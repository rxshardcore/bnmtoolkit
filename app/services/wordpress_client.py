"""WordPress login check and plugin removal via REST API + Basic Auth.

Uses the Basic Auth plugin on target sites (no Playwright / wp-login.php),
so WAF/captcha on the admin login form does not block remediation.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any, Callable, Optional
from urllib.parse import quote, urlparse

import httpx

from app.services.remediation_progress import emit_progress
from app.utils.domain_normalization import normalize_domain

logger = logging.getLogger(__name__)

ProgressCallback = Optional[Callable[[dict[str, Any]], None]]

DEFAULT_REST_LOGIN_PATH = "/wp-json/wp/v2/users/me"
PLUGINS_PATH = "/wp-json/wp/v2/plugins"
THEMES_PATH = "/wp-json/wp/v2/themes"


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
        headless: bool = True,  # kept for settings compat; unused (no browser)
        plugin_name: str = "Google Analytics Insertion",
        newspaper_theme_name: str = "Newspaper",
        rest_login_path: str = DEFAULT_REST_LOGIN_PATH,
    ):
        self.timeout_seconds = timeout_seconds
        self.headless = headless
        self.plugin_name = plugin_name
        self.newspaper_theme_name = newspaper_theme_name
        path = (rest_login_path or DEFAULT_REST_LOGIN_PATH).strip() or DEFAULT_REST_LOGIN_PATH
        self.rest_login_path = path if path.startswith("/") else f"/{path}"

    def check_login(
        self,
        domain: str,
        username: str,
        password: str,
        on_progress: ProgressCallback = None,
        *,
        jg_site: bool = False,
    ) -> WordPressCheckResult:
        """Test WP REST API connectivity with Basic Auth (no plugin changes)."""
        base_url = self._base_url(domain)
        site = normalize_domain(domain) or domain
        login_url = f"{base_url.rstrip('/')}{self.rest_login_path}"

        def progress(message: str, **kwargs) -> None:
            emit_progress(on_progress, message, site=site, **kwargs)

        owner = "JG Webmarketing" if jg_site else "site"
        progress(
            f"REST login-check ({owner}) {login_url} (Basic Auth als {username})",
            step="login",
        )

        try:
            with httpx.Client(
                timeout=self.timeout_seconds,
                auth=(username, password),
                headers={
                    "Accept": "application/json",
                    "User-Agent": "DomainCleanupBot/1.0 (+wordpress-remediation)",
                },
                follow_redirects=True,
            ) as client:
                login_error = self._rest_check_login(client, login_url, progress)
                if login_error is not None:
                    if jg_site and login_error.message:
                        return WordPressCheckResult(
                            status=login_error.status,
                            message=f"[JG] {login_error.message}",
                            http_status=login_error.http_status,
                        )
                    if jg_site:
                        return WordPressCheckResult(
                            status=login_error.status,
                            message="[JG] REST login failed",
                            http_status=login_error.http_status,
                        )
                    return login_error

                progress("Login OK via REST Basic Auth", level="success", step="login")
                if jg_site:
                    progress(
                        "JG-site: geen automatische plugin-fix — alleen REST login getest",
                        level="info",
                        step="jg",
                        status="jg_login_ok",
                    )
                    return WordPressCheckResult(
                        status="jg_login_ok",
                        message="JG Webmarketing: REST login OK (geen auto-fix)",
                        http_status=200,
                    )
                return WordPressCheckResult(
                    status="login_ok",
                    message="REST login OK",
                    http_status=200,
                )
        except httpx.TimeoutException:
            progress("REST time-out", level="error", step="login", status="site_unreachable")
            return WordPressCheckResult(status="site_unreachable", message="REST API timed out")
        except httpx.RequestError as exc:
            progress(f"Site niet bereikbaar: {exc}", level="error", step="login", status="site_unreachable")
            return WordPressCheckResult(status="site_unreachable", message=str(exc))

    def remediate(
        self,
        domain: str,
        username: str,
        password: str,
        dry_run: bool = False,
        on_progress: ProgressCallback = None,
        *,
        login_only: bool = False,
        jg_site: bool = False,
    ) -> WordPressCheckResult:
        """Remediate via REST. For JG sites / login_only: only test REST Basic Auth login."""
        if login_only or jg_site:
            return self.check_login(
                domain,
                username,
                password,
                on_progress=on_progress,
                jg_site=jg_site,
            )

        base_url = self._base_url(domain)
        site = normalize_domain(domain) or domain

        def progress(message: str, **kwargs) -> None:
            emit_progress(on_progress, message, site=site, **kwargs)

        login_url = f"{base_url.rstrip('/')}{self.rest_login_path}"

        progress(f"REST login-check {login_url} (Basic Auth als {username})", step="login")

        try:
            with httpx.Client(
                timeout=self.timeout_seconds,
                auth=(username, password),
                headers={
                    "Accept": "application/json",
                    "User-Agent": "DomainCleanupBot/1.0 (+wordpress-remediation)",
                },
                follow_redirects=True,
            ) as client:
                login_error = self._rest_check_login(client, login_url, progress)
                if login_error is not None:
                    return login_error

                progress("Login OK via REST Basic Auth", level="success", step="login")

                progress("Thema detecteren via REST…", step="theme")
                theme_name, newspaper_theme = self._rest_detect_theme(client, base_url, progress)
                if theme_name:
                    level = "warning" if newspaper_theme else "info"
                    progress(
                        f"Actief thema: {theme_name}" + (" (Newspaper)" if newspaper_theme else ""),
                        level=level,
                        step="theme",
                    )

                plugin_result = self._rest_remove_plugin(
                    client,
                    base_url,
                    dry_run=dry_run,
                    progress=progress,
                )
                return WordPressCheckResult(
                    status=plugin_result["status"],
                    message=plugin_result.get("message", ""),
                    http_status=plugin_result.get("http_status"),
                    plugin_present=plugin_result["plugin_present"],
                    plugin_removed=plugin_result["plugin_removed"],
                    plugin_was_active=plugin_result["plugin_was_active"],
                    newspaper_theme=newspaper_theme,
                    theme_name=theme_name,
                )
        except httpx.TimeoutException:
            progress("REST time-out", level="error", step="login", status="site_unreachable")
            return WordPressCheckResult(status="site_unreachable", message="REST API timed out")
        except httpx.RequestError as exc:
            progress(f"Site niet bereikbaar: {exc}", level="error", step="login", status="site_unreachable")
            return WordPressCheckResult(status="site_unreachable", message=str(exc))

    def _rest_check_login(
        self,
        client: httpx.Client,
        login_url: str,
        progress,
    ) -> WordPressCheckResult | None:
        """Return an error result if login fails; None if credentials are valid."""
        try:
            response = client.get(login_url)
        except httpx.TimeoutException:
            progress("REST login time-out", level="error", step="login", status="site_unreachable")
            return WordPressCheckResult(status="site_unreachable", message="REST login timed out")
        except httpx.RequestError as exc:
            progress(f"REST login netwerkfout: {exc}", level="error", step="login", status="site_unreachable")
            return WordPressCheckResult(status="site_unreachable", message=str(exc))

        http_status = response.status_code
        progress(f"REST login HTTP {http_status}", step="login")

        if http_status == 200:
            return None

        if http_status in (401, 403):
            # 401 = invalid credentials; 403 often means Basic Auth rejected / no capability
            # Treat both as login_invalid for remediation purposes (credentials don't work for API).
            # Pure WAF blocks without WWW-Authenticate are still reported clearly in the message.
            www_auth = response.headers.get("www-authenticate", "")
            if http_status == 403 and not www_auth and "json" not in (response.headers.get("content-type") or "").lower():
                progress(
                    "REST geblokkeerd (HTTP 403, mogelijk WAF) — geen Basic Auth challenge",
                    level="warning",
                    step="login",
                    status="login_blocked",
                )
                return WordPressCheckResult(
                    status="login_blocked",
                    http_status=http_status,
                    message="REST API blocked (HTTP 403)",
                )
            progress(
                "Login ongeldig — Basic Auth geweigerd / credentials kloppen niet",
                level="error",
                step="login",
                status="login_invalid",
            )
            return WordPressCheckResult(
                status="login_invalid",
                http_status=http_status,
                message="Website = login klopt niet",
            )

        site_error = self._classify_http_status(http_status)
        if site_error:
            progress(f"REST sitefout: {site_error}", level="error", step="login", status=site_error)
            return WordPressCheckResult(status=site_error, http_status=http_status)

        progress(
            f"Onverwachte REST login-status {http_status}",
            level="error",
            step="login",
            status="login_blocked",
        )
        return WordPressCheckResult(
            status="login_blocked",
            http_status=http_status,
            message=f"Unexpected REST status {http_status}",
        )

    def _rest_detect_theme(self, client: httpx.Client, base_url: str, progress) -> tuple[str, bool]:
        url = f"{base_url.rstrip('/')}{THEMES_PATH}"
        try:
            response = client.get(url, params={"status": "active"})
        except Exception as exc:
            logger.warning("Could not detect WordPress theme via REST: %s", exc)
            return "", False

        if response.status_code >= 400:
            # Themes endpoint may be unavailable for some roles; non-fatal
            progress(f"Thema-endpoint HTTP {response.status_code} (overslaan)", level="warning", step="theme")
            return "", False

        try:
            data = response.json()
        except Exception:
            return "", False

        themes = data if isinstance(data, list) else []
        if not themes and isinstance(data, dict):
            themes = [data]

        theme_name = ""
        for theme in themes:
            if not isinstance(theme, dict):
                continue
            # Prefer stylesheet/name fields from wp/v2/themes
            theme_name = (
                str(theme.get("name") or theme.get("stylesheet") or theme.get("template") or "")
            ).strip()
            if theme_name:
                break

        newspaper_theme = self.newspaper_theme_name.lower() in theme_name.lower() if theme_name else False
        return theme_name, newspaper_theme

    def _rest_remove_plugin(
        self,
        client: httpx.Client,
        base_url: str,
        dry_run: bool,
        progress,
    ) -> dict:
        progress(f"Plugin zoeken via REST: “{self.plugin_name}”…", step="plugin_scan")
        list_url = f"{base_url.rstrip('/')}{PLUGINS_PATH}"

        try:
            response = client.get(list_url)
        except httpx.TimeoutException:
            progress("Plugin-lijst time-out", level="error", step="plugin_scan", status="site_unreachable")
            return {
                "status": "site_unreachable",
                "plugin_present": False,
                "plugin_removed": False,
                "plugin_was_active": None,
                "message": "Plugin list timed out",
            }
        except httpx.RequestError as exc:
            progress(f"Plugin-lijst fout: {exc}", level="error", step="plugin_scan", status="site_unreachable")
            return {
                "status": "site_unreachable",
                "plugin_present": False,
                "plugin_removed": False,
                "plugin_was_active": None,
                "message": str(exc),
            }

        if response.status_code >= 500:
            progress("plugins REST geeft 500", level="error", step="plugin_scan", status="site_500")
            return {
                "status": "site_500",
                "http_status": response.status_code,
                "plugin_present": False,
                "plugin_removed": False,
                "plugin_was_active": None,
            }
        if response.status_code == 404:
            progress("plugins REST geeft 404", level="error", step="plugin_scan", status="site_404")
            return {
                "status": "site_404",
                "http_status": 404,
                "plugin_present": False,
                "plugin_removed": False,
                "plugin_was_active": None,
            }
        if response.status_code in (401, 403):
            progress(
                f"Geen rechten voor plugins REST (HTTP {response.status_code})",
                level="error",
                step="plugin_scan",
                status="login_invalid",
            )
            return {
                "status": "login_invalid",
                "http_status": response.status_code,
                "plugin_present": False,
                "plugin_removed": False,
                "plugin_was_active": None,
                "message": "No permission for plugins REST endpoint",
            }
        if response.status_code >= 400:
            progress(
                f"Plugin-lijst HTTP {response.status_code}",
                level="error",
                step="plugin_scan",
                status="plugin_remove_failed",
            )
            return {
                "status": "plugin_remove_failed",
                "http_status": response.status_code,
                "plugin_present": False,
                "plugin_removed": False,
                "plugin_was_active": None,
                "message": f"Plugin list HTTP {response.status_code}",
            }

        try:
            plugins = response.json()
        except Exception as exc:
            return {
                "status": "plugin_remove_failed",
                "plugin_present": False,
                "plugin_removed": False,
                "plugin_was_active": None,
                "message": f"Invalid plugins JSON: {exc}",
            }

        if not isinstance(plugins, list):
            plugins = []

        match = self._find_plugin(plugins)
        if not match:
            progress(
                "Plugin niet gevonden — hoeft niet verwijderd te worden",
                level="success",
                step="plugin_scan",
                status="plugin_not_found",
            )
            return {
                "status": "plugin_not_found",
                "http_status": response.status_code,
                "plugin_present": False,
                "plugin_removed": False,
                "plugin_was_active": None,
            }

        plugin_id = str(match.get("plugin") or "")
        plugin_status = str(match.get("status") or "")
        plugin_was_active = plugin_status == "active"
        state = "actief" if plugin_was_active else "inactief"
        progress(
            f"Plugin gevonden ({state}): {plugin_id or self.plugin_name}",
            level="warning",
            step="plugin_scan",
        )

        if dry_run:
            progress(
                "Dry-run: zou deactiveren + verwijderen via REST (geen wijzigingen)",
                level="info",
                step="plugin_remove",
                status="plugin_present_dry_run",
            )
            return {
                "status": "plugin_present_dry_run",
                "http_status": response.status_code,
                "plugin_present": True,
                "plugin_removed": False,
                "plugin_was_active": plugin_was_active,
                "message": "Dry-run: plugin would be removed via REST",
            }

        if not plugin_id:
            progress("Plugin-id ontbreekt in REST-response", level="error", step="plugin_remove", status="plugin_remove_failed")
            return {
                "status": "plugin_remove_failed",
                "plugin_present": True,
                "plugin_removed": False,
                "plugin_was_active": plugin_was_active,
                "message": "Plugin REST object missing 'plugin' id",
            }

        plugin_url = f"{base_url.rstrip('/')}/wp-json/wp/v2/plugins/{quote(plugin_id, safe='')}"

        try:
            if plugin_was_active:
                progress("Plugin deactiveren via REST…", step="plugin_deactivate")
                deactivate = client.post(plugin_url, json={"status": "inactive"})
                if deactivate.status_code >= 400:
                    progress(
                        f"Deactiveren mislukt HTTP {deactivate.status_code}",
                        level="error",
                        step="plugin_deactivate",
                        status="plugin_remove_failed",
                    )
                    return {
                        "status": "plugin_remove_failed",
                        "http_status": deactivate.status_code,
                        "plugin_present": True,
                        "plugin_removed": False,
                        "plugin_was_active": plugin_was_active,
                        "message": f"Deactivate failed HTTP {deactivate.status_code}",
                    }

            progress("Plugin verwijderen via REST…", step="plugin_remove")
            delete = client.delete(plugin_url)
            if delete.status_code >= 400 and delete.status_code != 404:
                progress(
                    f"Verwijderen mislukt HTTP {delete.status_code}",
                    level="error",
                    step="plugin_remove",
                    status="plugin_remove_failed",
                )
                return {
                    "status": "plugin_remove_failed",
                    "http_status": delete.status_code,
                    "plugin_present": True,
                    "plugin_removed": False,
                    "plugin_was_active": plugin_was_active,
                    "message": f"Delete failed HTTP {delete.status_code}",
                }

            # Confirm gone
            verify = client.get(list_url)
            still_there = False
            if verify.status_code == 200:
                try:
                    payload = verify.json()
                    remaining = payload if isinstance(payload, list) else []
                    still_there = self._find_plugin(remaining) is not None
                except Exception:
                    still_there = False

            if still_there:
                progress("Plugin nog aanwezig na REST delete", level="error", step="plugin_remove", status="plugin_remove_failed")
                return {
                    "status": "plugin_remove_failed",
                    "http_status": delete.status_code,
                    "plugin_present": True,
                    "plugin_removed": False,
                    "plugin_was_active": plugin_was_active,
                    "message": "Plugin still present after REST delete",
                }

            progress("Plugin succesvol verwijderd via REST", level="success", step="plugin_remove", status="plugin_removed")
            return {
                "status": "plugin_removed",
                "http_status": delete.status_code,
                "plugin_present": False,
                "plugin_removed": True,
                "plugin_was_active": plugin_was_active,
            }
        except httpx.RequestError as exc:
            progress(f"Plugin verwijderen mislukt: {exc}", level="error", step="plugin_remove", status="plugin_remove_failed")
            return {
                "status": "plugin_remove_failed",
                "plugin_present": True,
                "plugin_removed": False,
                "plugin_was_active": plugin_was_active,
                "message": str(exc),
            }

    def _find_plugin(self, plugins: list) -> dict | None:
        target = self.plugin_name.lower().strip()
        for plugin in plugins:
            if not isinstance(plugin, dict):
                continue
            name = str(plugin.get("name") or "").lower()
            plugin_id = str(plugin.get("plugin") or "").lower()
            if target and (target == name or target in name or target in plugin_id):
                return plugin
        return None

    def _base_url(self, domain: str) -> str:
        value = (domain or "").strip()
        if not value:
            return "https:///"
        parsed = urlparse(value if "://" in value else f"https://{value}")
        host = parsed.netloc or parsed.path.split("/")[0]
        if not host:
            host = normalize_domain(value)
        return f"{parsed.scheme or 'https'}://{host.rstrip('/')}/"

    def _classify_http_status(self, status: int | None) -> str | None:
        if status == 404:
            return "site_404"
        if status and status >= 500:
            return "site_500"
        return None
