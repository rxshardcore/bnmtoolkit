"""Playwright-based WordPress admin checks and plugin removal."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlparse

from app.services.remediation_progress import emit_progress
from app.utils.domain_normalization import normalize_domain

logger = logging.getLogger(__name__)

ProgressCallback = Optional[Callable[[dict[str, Any]], None]]

MAC_CHROME_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

BROWSER_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "nl-NL,nl;q=0.9,en-US;q=0.8,en;q=0.7",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"macOS"',
    "Upgrade-Insecure-Requests": "1",
}


@dataclass(frozen=True)
class WordPressCheckResult:
    status: str
    message: str = ""
    http_status: int | None = None
    plugin_present: bool = False
    plugin_removed: bool = False
    plugin_was_active: bool | None = None
    newspaper_theme: bool = False
    theme_name: str = ""


class WordPressClient:
    def __init__(
        self,
        timeout_seconds: int = 30,
        headless: bool = True,
        plugin_name: str = "Google Analytics Insertion",
        newspaper_theme_name: str = "Newspaper",
    ):
        self.timeout_ms = timeout_seconds * 1000
        self.headless = headless
        self.plugin_name = plugin_name
        self.newspaper_theme_name = newspaper_theme_name

    def remediate(
        self,
        domain: str,
        username: str,
        password: str,
        dry_run: bool = False,
        on_progress: ProgressCallback = None,
    ) -> WordPressCheckResult:
        try:
            from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError("Playwright is not installed. Run `pip install -r requirements.txt`.") from exc

        base_url = self._base_url(domain)
        login_url = urljoin(base_url, "/wp-login.php")
        site = normalize_domain(domain) or domain

        def progress(message: str, **kwargs) -> None:
            emit_progress(on_progress, message, site=site, **kwargs)

        progress(f"Openen {login_url}", step="open_login")

        with sync_playwright() as playwright:
            browser = self._launch_browser(playwright)
            context = browser.new_context(
                user_agent=MAC_CHROME_USER_AGENT,
                extra_http_headers=BROWSER_HEADERS,
                locale="nl-NL",
                timezone_id="Europe/Amsterdam",
                viewport={"width": 1440, "height": 900},
                device_scale_factor=2,
                is_mobile=False,
                has_touch=False,
            )
            context.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                Object.defineProperty(navigator, 'platform', { get: () => 'MacIntel' });
                Object.defineProperty(navigator, 'languages', { get: () => ['nl-NL', 'nl', 'en-US', 'en'] });
            """)
            page = context.new_page()
            page.set_default_timeout(self.timeout_ms)
            try:
                try:
                    response = page.goto(login_url, wait_until="domcontentloaded")
                except PlaywrightTimeoutError:
                    progress("Timeout bij laden wp-login.php", level="error", step="open_login", status="site_unreachable")
                    return WordPressCheckResult(status="site_unreachable", message="Timed out loading wp-login.php")
                except Exception as exc:
                    progress(f"Site niet bereikbaar: {exc}", level="error", step="open_login", status="site_unreachable")
                    return WordPressCheckResult(status="site_unreachable", message=str(exc))

                http_status = response.status if response else None
                progress(f"Loginpagina HTTP {http_status or '-'}", step="open_login")
                site_error = self._classify_http_status(http_status)
                if site_error:
                    progress(f"Sitefout: {site_error}", level="error", step="open_login", status=site_error)
                    return WordPressCheckResult(status=site_error, http_status=http_status)

                progress(f"Inloggen als {username}…", step="login")
                try:
                    page.fill("#user_login", username)
                    page.fill("#user_pass", password)
                    page.click("#wp-submit")
                    page.wait_for_load_state("domcontentloaded")
                except PlaywrightTimeoutError:
                    progress("Login time-out (mogelijk captcha/WAF)", level="warning", step="login", status="login_blocked")
                    return WordPressCheckResult(status="login_blocked", http_status=http_status, message="Login timed out")
                except Exception as exc:
                    progress(f"Login geblokkeerd: {exc}", level="warning", step="login", status="login_blocked")
                    return WordPressCheckResult(status="login_blocked", http_status=http_status, message=str(exc))

                if self._has_login_error(page):
                    progress("Login ongeldig — credentials kloppen niet", level="error", step="login", status="login_invalid")
                    return WordPressCheckResult(status="login_invalid", http_status=http_status, message="Website = login klopt niet")

                progress("Login gelukt — wp-admin openen…", level="success", step="admin")
                admin_response = page.goto(urljoin(base_url, "/wp-admin/"), wait_until="domcontentloaded")
                admin_status = admin_response.status if admin_response else None
                site_error = self._classify_http_status(admin_status)
                if site_error:
                    progress(f"wp-admin sitefout: {site_error}", level="error", step="admin", status=site_error)
                    return WordPressCheckResult(status=site_error, http_status=admin_status)
                if self._looks_like_login_page(page):
                    progress("Terug op loginpagina — sessie/credentials ongeldig", level="error", step="admin", status="login_invalid")
                    return WordPressCheckResult(status="login_invalid", http_status=admin_status, message="Website = login klopt niet")

                progress("Thema detecteren…", step="theme")
                theme_name, newspaper_theme = self._detect_theme(page, base_url)
                if theme_name:
                    level = "warning" if newspaper_theme else "info"
                    progress(
                        f"Actief thema: {theme_name}" + (" (Newspaper)" if newspaper_theme else ""),
                        level=level,
                        step="theme",
                    )

                plugin_result = self._remove_plugin(page, base_url, dry_run=dry_run, on_progress=on_progress, site=site)
                return WordPressCheckResult(
                    status=plugin_result["status"],
                    message=plugin_result.get("message", ""),
                    http_status=admin_status,
                    plugin_present=plugin_result["plugin_present"],
                    plugin_removed=plugin_result["plugin_removed"],
                    plugin_was_active=plugin_result["plugin_was_active"],
                    newspaper_theme=newspaper_theme,
                    theme_name=theme_name,
                )
            finally:
                context.close()
                browser.close()

    def _base_url(self, domain: str) -> str:
        value = (domain or "").strip()
        if not value:
            return "https:///"
        parsed = urlparse(value if "://" in value else f"https://{value}")
        host = parsed.netloc or parsed.path.split("/")[0]
        if not host:
            host = normalize_domain(value)
        return f"{parsed.scheme or 'https'}://{host.rstrip('/')}/"

    def _launch_browser(self, playwright):
        launch_kwargs = {
            "headless": self.headless,
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-sandbox",
            ],
        }
        try:
            return playwright.chromium.launch(**launch_kwargs)
        except Exception as exc:
            logger.warning("Bundled Chromium launch failed, trying system Chrome: %s", exc)
            return playwright.chromium.launch(channel="chrome", **launch_kwargs)

    def _classify_http_status(self, status: int | None) -> str | None:
        if status == 404:
            return "site_404"
        if status and status >= 500:
            return "site_500"
        return None

    def _has_login_error(self, page) -> bool:
        try:
            return page.locator("#login_error").count() > 0
        except Exception:
            return False

    def _looks_like_login_page(self, page) -> bool:
        if "wp-login.php" not in page.url:
            return False
        try:
            return page.locator("#user_login").count() > 0 and page.locator("#user_pass").count() > 0
        except Exception:
            return True

    def _detect_theme(self, page, base_url: str) -> tuple[str, bool]:
        try:
            response = page.goto(urljoin(base_url, "/wp-admin/themes.php"), wait_until="domcontentloaded")
            if response and response.status >= 400:
                return "", False
            active_theme = page.locator(".theme.active .theme-name").first
            theme_name = active_theme.inner_text(timeout=3000).strip() if active_theme.count() else ""
            content = page.content()
            newspaper_theme = self.newspaper_theme_name.lower() in theme_name.lower()
            if not newspaper_theme:
                newspaper_theme = f"theme-name\">{self.newspaper_theme_name.lower()}" in content.lower()
            return theme_name, newspaper_theme
        except Exception as exc:
            logger.warning("Could not detect WordPress theme: %s", exc)
            return "", False

    def _remove_plugin(
        self,
        page,
        base_url: str,
        dry_run: bool,
        on_progress: ProgressCallback = None,
        site: str = "",
    ) -> dict:
        def progress(message: str, **kwargs) -> None:
            emit_progress(on_progress, message, site=site or None, **kwargs)

        progress(f"Plugin zoeken: “{self.plugin_name}”…", step="plugin_scan")
        response = page.goto(urljoin(base_url, "/wp-admin/plugins.php"), wait_until="domcontentloaded")
        if response and response.status >= 500:
            progress("plugins.php geeft 500", level="error", step="plugin_scan", status="site_500")
            return {
                "status": "site_500",
                "plugin_present": False,
                "plugin_removed": False,
                "plugin_was_active": None,
            }
        if response and response.status == 404:
            progress("plugins.php geeft 404", level="error", step="plugin_scan", status="site_404")
            return {
                "status": "site_404",
                "plugin_present": False,
                "plugin_removed": False,
                "plugin_was_active": None,
            }

        plugin_row = page.locator("tr").filter(has_text=self.plugin_name).first
        if not plugin_row.count():
            progress("Plugin niet gevonden — hoeft niet verwijderd te worden", level="success", step="plugin_scan", status="plugin_not_found")
            return {
                "status": "plugin_not_found",
                "plugin_present": False,
                "plugin_removed": False,
                "plugin_was_active": None,
            }

        deactivate = self._first_action(plugin_row, ("Deactivate", "Deactiveren"))
        activate = self._first_action(plugin_row, ("Activate", "Activeren"))
        plugin_was_active = deactivate.count() > 0
        state = "actief" if plugin_was_active else "inactief"
        progress(f"Plugin gevonden ({state})", level="warning", step="plugin_scan")

        if dry_run:
            progress(
                "Dry-run: zou deactiveren + verwijderen (geen wijzigingen)",
                level="info",
                step="plugin_remove",
                status="plugin_present_dry_run",
            )
            return {
                "status": "plugin_present_dry_run",
                "plugin_present": True,
                "plugin_removed": False,
                "plugin_was_active": plugin_was_active,
                "message": "Dry-run: plugin would be removed",
            }

        try:
            if plugin_was_active:
                progress("Plugin deactiveren…", step="plugin_deactivate")
                deactivate.click()
                page.wait_for_load_state("domcontentloaded")
                plugin_row = page.locator("tr").filter(has_text=self.plugin_name).first
            elif activate.count() == 0:
                logger.info("Plugin row found but active state could not be determined")

            delete_link = self._first_action(plugin_row, ("Delete", "Verwijderen"))
            if not delete_link.count():
                progress("Verwijder-actie niet beschikbaar in wp-admin", level="error", step="plugin_remove", status="plugin_remove_failed")
                return {
                    "status": "plugin_remove_failed",
                    "plugin_present": True,
                    "plugin_removed": False,
                    "plugin_was_active": plugin_was_active,
                    "message": "Delete action not available",
                }

            progress("Plugin verwijderen…", step="plugin_remove")
            page.once("dialog", lambda dialog: dialog.accept())
            delete_link.click()
            page.wait_for_load_state("domcontentloaded")
            confirmed = self._confirm_plugin_delete_if_needed(page)
            if confirmed:
                progress("Verwijdering bevestigd", step="plugin_remove")
            page.goto(urljoin(base_url, "/wp-admin/plugins.php"), wait_until="domcontentloaded")
            remaining = page.locator("tr").filter(has_text=self.plugin_name).count()
            if remaining:
                page.wait_for_timeout(1000)
                page.goto(urljoin(base_url, "/wp-admin/plugins.php"), wait_until="domcontentloaded")
                remaining = page.locator("tr").filter(has_text=self.plugin_name).count()
            removed = remaining == 0
            if removed:
                progress("Plugin succesvol verwijderd", level="success", step="plugin_remove", status="plugin_removed")
            else:
                progress(
                    f"Plugin nog aanwezig na delete-flow (confirm={confirmed})",
                    level="error",
                    step="plugin_remove",
                    status="plugin_remove_failed",
                )
            return {
                "status": "plugin_removed" if removed else "plugin_remove_failed",
                "plugin_present": not removed,
                "plugin_removed": removed,
                "plugin_was_active": plugin_was_active,
                "message": "" if removed else f"Plugin still present after delete flow (confirm_clicked={confirmed})",
            }
        except Exception as exc:
            progress(f"Plugin verwijderen mislukt: {exc}", level="error", step="plugin_remove", status="plugin_remove_failed")
            return {
                "status": "plugin_remove_failed",
                "plugin_present": True,
                "plugin_removed": False,
                "plugin_was_active": plugin_was_active,
                "message": str(exc),
            }

    def _first_action(self, row, labels: tuple[str, ...]):
        links = row.locator("a")
        for label in labels:
            candidate = links.filter(has_text=label).first
            if candidate.count() > 0:
                return candidate
        return links.filter(has_text=labels[0]).first

    def _confirm_plugin_delete_if_needed(self, page) -> bool:
        labels = (
            "Ja, verwijder deze bestanden",
            "Ja, verwijder deze plugins",
            "Yes, delete these files",
            "Yes, delete these plugins",
            "Delete Plugin",
            "Delete Plugins",
            "Verwijderen",
        )
        controls = page.locator("input[type=submit], button, a")
        for idx in range(controls.count()):
            control = controls.nth(idx)
            value = control.get_attribute("value") or ""
            text = control.inner_text().strip() if control.evaluate("el => el.tagName.toLowerCase()") != "input" else ""
            title = control.get_attribute("title") or ""
            aria = control.get_attribute("aria-label") or ""
            haystack = " ".join([value, text, title, aria]).lower()
            if any(label.lower() in haystack for label in labels):
                control.click()
                page.wait_for_load_state("domcontentloaded")
                return True

        fallback = page.locator("#submit, input.button-primary, button.button-primary").first
        if fallback.count() > 0:
            fallback.click()
            page.wait_for_load_state("domcontentloaded")
            return True

        return False
