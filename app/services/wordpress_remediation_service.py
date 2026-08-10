"""Remediate failed-domain orders by removing a legacy WordPress plugin.

Also detects websites already cancelled / unavailable in HostingIndustries,
cleans them from Linkstatus (label 79 + open orders), and drafts admin emails
stating that the domain name is no longer available.
"""

from __future__ import annotations

from datetime import datetime
import logging
from typing import Any, Iterable

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app.clients.hostingindustries import DomainSnapshot, fetch_all_accounts
from app.clients.source_db import get_source_session
from app.config import Settings
from app.repositories import (
    admin_repository,
    audit_repository,
    customer_repository,
    domlabels_repository,
    openorders_repository,
)
from app.services.email_draft_service import build_drafts, save_drafts_to_disk
from app.services.remediation_progress import ProgressCallback, emit_progress, guidance_for
from app.services.wordpress_client import WordPressCheckResult, WordPressClient
from app.services.wordpress_credentials_service import (
    CredentialSchema,
    CredentialSchemaError,
    discover_wordpress_credentials_schema,
    get_wordpress_credentials,
)
from app.utils.linkstatus_crypto import PasswordDecryptionError, decrypt_linkstatus_password
from app.utils.domain_normalization import normalize_domain
from app.utils.domain_status import cancelled_reason, is_unusable_status

logger = logging.getLogger(__name__)


def _status_clause(statuses: list[str]) -> str:
    return " OR ".join(f"oo.status LIKE :status_{idx}" for idx, _ in enumerate(statuses))


def get_wordpress_remediation_orders(source_session, statuses: list[str]) -> list[dict[str, Any]]:
    if not statuses:
        return []

    params = {f"status_{idx}": f"%{status}%" for idx, status in enumerate(statuses)}
    result = source_session.execute(text(f"""
        SELECT
            oo.id AS order_id,
            oo.domainId,
            d.wp_domain,
            oo.status,
            GROUP_CONCAT(DISTINCT dl.labelId ORDER BY dl.labelId SEPARATOR ',') AS label_ids
        FROM openorder oo
        LEFT JOIN domains d ON oo.domainId = d.id
        LEFT JOIN domlabels dl ON dl.domId = d.id
        WHERE {_status_clause(statuses)}
        GROUP BY oo.id, oo.domainId, d.wp_domain, oo.status
        ORDER BY oo.id
    """), params)

    orders: list[dict[str, Any]] = []
    for row in result.fetchall():
        label_ids = {
            int(value)
            for value in str(row[4] or "").split(",")
            if value.strip().isdigit()
        }
        orders.append({
            "order_id": int(row[0]),
            "domainId": row[1],
            "wp_domain": row[2] or "",
            "status": row[3] or "",
            "label_ids": label_ids,
        })
    return orders


def group_orders_by_website(orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse remediation candidates to one attempt per website."""
    grouped: dict[str, dict[str, Any]] = {}
    for order in orders:
        key = normalize_domain(order.get("wp_domain", ""))
        if not key:
            key = f"domain-id:{order.get('domainId') or order['order_id']}"

        group = grouped.setdefault(
            key,
            {
                **order,
                "order_ids": [],
                "statuses": set(),
                "label_ids": set(),
            },
        )
        group["order_ids"].append(order["order_id"])
        group["statuses"].add(order.get("status", ""))
        group["label_ids"].update(order.get("label_ids", set()))

    result = []
    for group in grouped.values():
        statuses = sorted(s for s in group["statuses"] if s)
        group["status"] = ", ".join(statuses)
        group["order_count"] = len(group["order_ids"])
        result.append(group)
    return result


def _record_attempt(audit_session, run_id: int, db_name: str, order: dict[str, Any], result: WordPressCheckResult) -> None:
    from app.clients.audit_db import WordPressRemediationAttempt, WordPressNewspaperSite

    attempt = WordPressRemediationAttempt(
        run_id=run_id,
        source_db=db_name,
        openorder_id=order["order_id"],
        domain_id=order.get("domainId"),
        wp_domain=order.get("wp_domain", ""),
        old_status=order.get("status", ""),
        result_status=result.status,
        result_message=_result_message_with_order_count(result.message, order),
        http_status=result.http_status,
        plugin_present=result.plugin_present,
        plugin_removed=result.plugin_removed,
        plugin_was_active=result.plugin_was_active,
        newspaper_theme=result.newspaper_theme,
        theme_name=result.theme_name,
        created_at=datetime.utcnow(),
    )
    audit_session.add(attempt)

    if result.newspaper_theme:
        audit_session.add(WordPressNewspaperSite(
            run_id=run_id,
            source_db=db_name,
            openorder_id=order["order_id"],
            domain_id=order.get("domainId"),
            wp_domain=order.get("wp_domain", ""),
            theme_name=result.theme_name or "Newspaper",
            detected_at=datetime.utcnow(),
        ))


def _result_message_with_order_count(message: str, order: dict[str, Any]) -> str:
    count = int(order.get("order_count") or 1)
    if count <= 1:
        return message
    suffix = f"{count} orders op deze website"
    return f"{message} ({suffix})" if message else suffix


def _static_result(status: str, message: str = "", **kwargs) -> WordPressCheckResult:
    return WordPressCheckResult(status=status, message=message, **kwargs)


def classify_label_preflight(label_ids: set[int], jg_label_id: int, expired_label_id: int) -> str | None:
    """Return a preflight action for special labels.

    JG sites are no longer skipped: they get a REST Basic Auth login check only
    (no plugin removal). Expired label 79 still deletes open orders.
    """
    if expired_label_id in label_ids:
        return "deleted_label79"
    if jg_label_id in label_ids:
        return "jg_rest_login_check"
    return None


def build_hi_domain_index(
    snapshots: list[DomainSnapshot],
    configured_statuses: list[str],
) -> dict[str, dict[str, Any]]:
    """Map normalized domain → HI snapshot + unusable flag."""
    index: dict[str, dict[str, Any]] = {}
    for snap in snapshots:
        norm = normalize_domain(snap.full_domain)
        if not norm:
            continue
        index[norm] = {
            "snapshot": snap,
            "status": snap.status,
            "is_unusable": is_unusable_status(snap.status, configured_statuses),
        }
    return index


def classify_hi_availability(
    wp_domain: str,
    label_ids: set[int],
    hi_index: dict[str, dict[str, Any]] | None,
    *,
    jg_label_id: int,
    hi_fetch_ok: bool,
) -> tuple[str | None, str]:
    """Return (action, reason) when HI says the domain is no longer available.

    action is ``cancelled_hostingindustries`` or ``not_in_hostingindustries``,
    or ``(None, "")`` when the site may continue to WordPress remediation.
    """
    if not hi_fetch_ok or hi_index is None:
        return None, ""

    norm = normalize_domain(wp_domain)
    if not norm:
        return None, ""

    entry = hi_index.get(norm)
    if entry is None:
        # Externally managed (JG) sites are often absent from our HI accounts.
        if jg_label_id in label_ids:
            return None, ""
        return "not_in_hostingindustries", cancelled_reason("not_in_hostingindustries")

    if entry["is_unusable"]:
        status = entry["status"]
        return "cancelled_hostingindustries", cancelled_reason(status)

    return None, ""


def _enrich_orders_for_email(
    source: Session,
    domain_id: int | None,
    wp_domain: str,
    db_name: str,
    status_patterns: list[str],
    fallback_order_ids: list[int],
) -> list[dict[str, Any]]:
    """Build email rows for orders on a cancelled / unavailable domain."""
    orders = []
    if domain_id:
        orders = openorders_repository.get_affected_orders(source, [domain_id], status_patterns)

    if not orders and fallback_order_ids:
        result = source.execute(
            text("""
                SELECT
                    oo.id, oo.domainId, oo.customerId, oo.addedBy, oo.status,
                    oo.addedOn, oo.deliveryDate,
                    oo.anchor1, oo.anchor2, oo.anchor3,
                    oo.link1, oo.link2, oo.link3
                FROM openorder oo
                WHERE oo.id IN :order_ids
            """).bindparams(bindparam("order_ids", expanding=True, value=fallback_order_ids))
        )

        class _Row:
            pass

        for row in result.fetchall():
            o = _Row()
            o.id, o.domainId, o.customerId, o.addedBy, o.status = row[0], row[1], row[2], row[3], row[4]
            o.addedOn, o.deliveryDate = row[5], row[6]
            o.anchor1, o.anchor2, o.anchor3 = row[7], row[8], row[9]
            o.link1, o.link2, o.link3 = row[10], row[11], row[12]
            orders.append(o)

    if not orders:
        return []

    admin_ids = list({o.addedBy for o in orders if o.addedBy})
    customer_ids = list({o.customerId for o in orders if o.customerId})
    admins = admin_repository.get_admins_by_ids(source, admin_ids)
    customers = customer_repository.get_customers_by_ids(source, customer_ids)

    enriched: list[dict[str, Any]] = []
    for o in orders:
        adm = admins.get(o.addedBy) if o.addedBy else None
        cust = customers.get(o.customerId) if o.customerId else None
        enriched.append({
            "order_id": o.id,
            "added_on": o.addedOn or "",
            "delivery_date": o.deliveryDate or "",
            "wp_domain": wp_domain,
            "customer_name": cust.name if cust else "",
            "customer_id": o.customerId,
            "added_by": o.addedBy or 0,
            "addedby_name": adm.Name if adm else "",
            "addedby_email": adm.email if adm else "",
            "anchor1": o.anchor1 or "",
            "anchor2": o.anchor2 or "",
            "anchor3": o.anchor3 or "",
            "link1": o.link1 or "",
            "link2": o.link2 or "",
            "link3": o.link3 or "",
            "order_status": o.status or "",
            "domain_id": o.domainId,
            "source_db": db_name,
        })
    return enriched


def cleanup_cancelled_domain(
    source: Session,
    order: dict[str, Any],
    *,
    expired_label_id: int,
    status_patterns: list[str],
    dry_run: bool,
    db_name: str,
    hi_status: str,
    reason: str,
) -> tuple[WordPressCheckResult, list[dict[str, Any]], int]:
    """Set expired label, collect email rows, delete open orders (live only)."""
    domain_id = order.get("domainId")
    wp_domain = order.get("wp_domain", "")
    email_rows = _enrich_orders_for_email(
        source,
        domain_id,
        wp_domain,
        db_name,
        status_patterns,
        order.get("order_ids") or [order["order_id"]],
    )

    deleted = 0
    if not dry_run and domain_id:
        changes = domlabels_repository.update_label(source, domain_id, expired_label_id)
        deleted = openorders_repository.delete_orders_by_domain_and_status(
            source, [domain_id], status_patterns
        )
        if not deleted and order.get("order_ids"):
            # Fallback: delete the concrete failed-domain order ids we scanned.
            source.execute(
                text("DELETE FROM openorder WHERE id IN :order_ids").bindparams(
                    bindparam("order_ids", expanding=True, value=order["order_ids"])
                )
            )
            deleted = len(order["order_ids"])
        source.commit()
        logger.info(
            "[%s] HI cleanup %s: label_changes=%d deleted_orders=%d (%s)",
            db_name, wp_domain, len(changes), deleted, reason,
        )
    elif dry_run:
        deleted = len(email_rows) or len(order.get("order_ids") or [])

    message = (
        f"Domeinnaam niet meer beschikbaar — {reason}. "
        f"{'Zou opruimen' if dry_run else 'Opgeruimd'} in Linkstatus "
        f"({deleted} order(s), label {expired_label_id})."
    )
    result = _static_result(hi_status, message)
    return result, email_rows, deleted


def _normalize_domain_filter(only_domains: Iterable[str] | None) -> set[str] | None:
    if not only_domains:
        return None
    normalized = {normalize_domain(d) for d in only_domains if d and normalize_domain(d)}
    return normalized or None


def _emit_result(
    on_progress: ProgressCallback,
    *,
    site: str,
    db_name: str,
    result: WordPressCheckResult,
) -> None:
    level = "success" if result.status in {
        "plugin_removed", "plugin_not_found", "deleted_label79", "plugin_present_dry_run",
        "jg_login_ok", "login_ok",
        "cancelled_hostingindustries", "not_in_hostingindustries",
    } else ("warning" if result.status in {"skipped_jg_label", "login_blocked"} else "error")
    if result.status in {"missing_credentials"}:
        level = "warning"
    msg = result.message or result.status
    emit_progress(
        on_progress,
        f"[{db_name}] Resultaat {site}: {result.status}" + (f" — {msg}" if result.message else ""),
        level=level,
        site=site,
        status=result.status,
        step="result",
    )
    emit_progress(
        on_progress,
        f"→ {guidance_for(result.status)}",
        level="info",
        site=site,
        status=result.status,
        step="guidance",
    )


def run_wordpress_remediation(
    settings: Settings,
    on_progress: ProgressCallback = None,
    only_domains: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Run WordPress remediation across configured source databases.

    ``on_progress`` receives dict events for the live dashboard log.
    ``only_domains`` limits the run to specific websites (normalized match).
    """
    from app.clients.audit_db import get_audit_session, ensure_wordpress_remediation_tables

    audit = get_audit_session(settings.audit_db_url)
    ensure_wordpress_remediation_tables(audit)
    run = audit_repository.create_run(audit, dry_run=settings.dry_run)
    audit.commit()
    run_id = run.id
    domain_filter = _normalize_domain_filter(only_domains)

    totals = {
        "checked": 0,
        "deleted_label79": 0,
        "cancelled_hi": 0,
        "hi_cleaned_orders": 0,
        "email_drafts": 0,
        "skipped_jg": 0,
        "pending": 0,
        "login_invalid": 0,
        "site_errors": 0,
        "newspaper": 0,
        "errors": 0,
        "run_id": run_id,
    }

    mode = "DRY-RUN" if settings.dry_run else "LIVE"
    audit_repository.log_entry(audit, run_id, "INFO", f"WordPress remediation started in {mode} mode")
    emit_progress(
        on_progress,
        f"WordPress remediation gestart ({mode})"
        + (f" — filter: {', '.join(sorted(domain_filter))}" if domain_filter else " — alle failed-domain websites"),
        level="info",
        step="start",
        run_id=run_id,
    )

    if not settings.wp_remediation_enabled:
        audit_repository.log_entry(audit, run_id, "INFO", "WordPress remediation is disabled")
        emit_progress(on_progress, "Remediatie staat uit (WP_REMEDIATION_ENABLED=false)", level="warning", step="disabled")
        run.status = "success"
        run.summary_json = totals
        run.finished_at = datetime.utcnow()
        audit.commit()
        audit.close()
        return totals

    source_dbs = settings.source_db_urls
    if not source_dbs:
        audit_repository.log_entry(audit, run_id, "ERROR", "No source databases configured")
        emit_progress(on_progress, "Geen bron-databases geconfigureerd in .env", level="error", step="config")
        run.status = "failed"
        audit.commit()
        audit.close()
        return totals

    # HostingIndustries: detect already-cancelled / unavailable domains up front.
    hi_index: dict[str, dict[str, Any]] | None = None
    hi_fetch_ok = False
    if settings.hi_accounts:
        emit_progress(
            on_progress,
            "HostingIndustries ophalen om opgezegde / niet-beschikbare domeinen te detecteren…",
            step="hi_fetch",
        )
        try:
            snapshots = fetch_all_accounts(
                settings.hi_accounts,
                timeout=settings.hi_request_timeout,
                max_retries=settings.hi_max_retries,
            )
            hi_index = build_hi_domain_index(snapshots, settings.unusable_statuses_list)
            hi_fetch_ok = True
            unusable_count = sum(1 for v in hi_index.values() if v["is_unusable"])
            emit_progress(
                on_progress,
                f"HostingIndustries: {len(hi_index)} domein(en), waarvan {unusable_count} opgezegd/niet bruikbaar",
                level="success",
                step="hi_fetch",
            )
            audit_repository.log_entry(
                audit, run_id, "INFO",
                f"HI fetch for WP remediation: {len(hi_index)} domains, {unusable_count} unusable",
            )
        except Exception as exc:
            logger.exception("HostingIndustries fetch failed during WordPress remediation")
            audit_repository.log_entry(audit, run_id, "WARNING", f"HI fetch failed: {exc}")
            emit_progress(
                on_progress,
                f"HostingIndustries ophalen mislukt — WP-fix gaat door zonder HI-check: {exc}",
                level="warning",
                step="hi_fetch",
            )
    else:
        emit_progress(
            on_progress,
            "Geen HostingIndustries-accounts geconfigureerd — HI-opzegcheck overgeslagen",
            level="warning",
            step="hi_fetch",
        )

    email_orders: list[dict[str, Any]] = []
    credential_schema: CredentialSchema | None = None
    credential_source = get_source_session(source_dbs[0]["url"])
    try:
        emit_progress(on_progress, "Credential-schema ontdekken in bron-DB1…", step="credentials")
        credential_schema = discover_wordpress_credentials_schema(credential_source)
        emit_progress(
            on_progress,
            f"Schema: {credential_schema.table_name}."
            f"{credential_schema.domain_column}/"
            f"{credential_schema.username_column}/"
            f"{credential_schema.password_column}",
            level="success",
            step="credentials",
        )
    except CredentialSchemaError as exc:
        audit_repository.log_entry(audit, run_id, "ERROR", str(exc))
        emit_progress(on_progress, str(exc), level="error", step="credentials", status="credential_schema_missing")
        totals["errors"] += 1
    finally:
        credential_source.close()

    client = WordPressClient(
        timeout_seconds=settings.wp_request_timeout,
        headless=settings.wp_remediation_headless,
        plugin_name=settings.wp_plugin_name,
        newspaper_theme_name=settings.wp_newspaper_theme_name,
        rest_login_path=settings.wp_rest_login_path,
    )

    try:
        for db_info in source_dbs:
            db_name = db_info["name"]
            source = get_source_session(db_info["url"])
            credential_source = get_source_session(source_dbs[0]["url"])
            try:
                orders = group_orders_by_website(
                    get_wordpress_remediation_orders(source, settings.wp_failed_statuses_list)
                )
                if domain_filter is not None:
                    orders = [
                        o for o in orders
                        if normalize_domain(o.get("wp_domain", "")) in domain_filter
                    ]
                logger.info("[%s] WordPress remediation candidate websites: %d", db_name, len(orders))
                emit_progress(
                    on_progress,
                    f"[{db_name}] {len(orders)} website(s) te controleren",
                    step="scan",
                )

                for order in orders:
                    totals["checked"] += 1
                    site = normalize_domain(order.get("wp_domain", "")) or order.get("wp_domain", "")
                    label_ids = order.get("label_ids", set())
                    emit_progress(
                        on_progress,
                        f"[{db_name}] Start {site} "
                        f"({order.get('order_count', 1)} order(s), status={order.get('status', '')})",
                        site=site,
                        step="site_start",
                    )

                    preflight_status = classify_label_preflight(
                        label_ids,
                        settings.jg_label_id,
                        settings.expired_label_id,
                    )

                    if preflight_status == "deleted_label79":
                        if not settings.dry_run:
                            source.execute(
                                text("DELETE FROM openorder WHERE id IN :order_ids").bindparams(
                                    bindparam("order_ids", expanding=True, value=order["order_ids"])
                                )
                            )
                            source.commit()
                        totals["deleted_label79"] += len(order["order_ids"])
                        result = _static_result("deleted_label79", f"Order removed because domain has label {settings.expired_label_id}")
                        _record_attempt(audit, run_id, db_name, order, result)
                        _emit_result(on_progress, site=site, db_name=db_name, result=result)
                        audit.commit()
                        continue

                    hi_action, hi_reason = classify_hi_availability(
                        order.get("wp_domain", ""),
                        label_ids,
                        hi_index,
                        jg_label_id=settings.jg_label_id,
                        hi_fetch_ok=hi_fetch_ok,
                    )
                    if hi_action:
                        emit_progress(
                            on_progress,
                            f"[{db_name}] {site}: {hi_reason} — opruimen uit Linkstatus",
                            level="warning",
                            site=site,
                            step="hi_cancelled",
                            status=hi_action,
                        )
                        result, rows, deleted = cleanup_cancelled_domain(
                            source,
                            order,
                            expired_label_id=settings.expired_label_id,
                            status_patterns=settings.affected_statuses_list,
                            dry_run=settings.dry_run,
                            db_name=db_name,
                            hi_status=hi_action,
                            reason=hi_reason,
                        )
                        if db_info.get("send_emails", True):
                            email_orders.extend(rows)
                        totals["cancelled_hi"] += 1
                        totals["hi_cleaned_orders"] += deleted
                        totals["deleted_label79"] += deleted
                        _record_attempt(audit, run_id, db_name, order, result)
                        _emit_result(on_progress, site=site, db_name=db_name, result=result)
                        audit.commit()
                        continue

                    is_jg_site = preflight_status == "jg_rest_login_check"
                    if is_jg_site:
                        emit_progress(
                            on_progress,
                            f"[{db_name}] JG Webmarketing-site — alleen REST login-check (geen plugin-fix)",
                            site=site,
                            step="jg",
                        )

                    if not credential_schema:
                        result = _static_result("credential_schema_missing", "Credential schema was not discovered")
                        _record_attempt(audit, run_id, db_name, order, result)
                        _emit_result(on_progress, site=site, db_name=db_name, result=result)
                        totals["errors"] += 1
                        audit.commit()
                        continue

                    emit_progress(on_progress, f"[{db_name}] Credentials ophalen voor {site}…", site=site, step="credentials")
                    credentials = get_wordpress_credentials(
                        credential_source,
                        order["wp_domain"],
                        schema=credential_schema,
                    )
                    if not credentials:
                        result = _static_result("missing_credentials", "No WordPress credentials found")
                        if is_jg_site:
                            result = _static_result("missing_credentials", "[JG] No WordPress credentials found")
                        _record_attempt(audit, run_id, db_name, order, result)
                        _emit_result(on_progress, site=site, db_name=db_name, result=result)
                        audit.commit()
                        continue

                    try:
                        decrypted = decrypt_linkstatus_password(
                            credentials.encrypted_password,
                            settings.linkstatus_decryption_key,
                        )
                        password = decrypted.value
                    except PasswordDecryptionError as exc:
                        msg = str(exc)
                        if is_jg_site:
                            msg = f"[JG] {msg}"
                        result = _static_result("credential_decryption_failed", msg)
                        _record_attempt(audit, run_id, db_name, order, result)
                        _emit_result(on_progress, site=site, db_name=db_name, result=result)
                        totals["errors"] += 1
                        audit.commit()
                        continue

                    result = client.remediate(
                        domain=order["wp_domain"],
                        username=credentials.username,
                        password=password,
                        dry_run=settings.dry_run,
                        on_progress=on_progress,
                        jg_site=is_jg_site,
                    )
                    if is_jg_site:
                        totals["skipped_jg"] += 1  # counted as JG login-check (no plugin mutation)

                    if result.status in {"site_404", "site_500", "site_unreachable"}:
                        totals["site_errors"] += 1
                    if result.status == "login_invalid":
                        totals["login_invalid"] += 1
                    if result.newspaper_theme:
                        totals["newspaper"] += 1

                    if result.status in {"plugin_removed", "plugin_not_found"} and not settings.dry_run:
                        source.execute(
                            text("UPDATE openorder SET status = 'pending' WHERE id IN :order_ids").bindparams(
                                bindparam("order_ids", expanding=True, value=order["order_ids"])
                            ),
                        )
                        source.commit()
                        totals["pending"] += len(order["order_ids"])
                        emit_progress(
                            on_progress,
                            f"[{db_name}] {len(order['order_ids'])} order(s) → pending",
                            level="success",
                            site=site,
                            step="db_update",
                        )

                    _record_attempt(audit, run_id, db_name, order, result)
                    _emit_result(on_progress, site=site, db_name=db_name, result=result)
                    audit.commit()
            except Exception as exc:
                source.rollback()
                totals["errors"] += 1
                logger.exception("[%s] WordPress remediation failed", db_name)
                audit_repository.log_entry(audit, run_id, "ERROR", f"[{db_name}] WordPress remediation failed: {exc}")
                emit_progress(on_progress, f"[{db_name}] Fout: {exc}", level="error", step="error")
            finally:
                source.close()
                credential_source.close()

        # Email drafts for domains that are no longer available (HI cancelled / orphaned).
        if email_orders:
            drafts = build_drafts(email_orders, dry_run=settings.dry_run)
            save_drafts_to_disk(drafts, settings.output_dir, run_id)
            totals["email_drafts"] = len(drafts)
            for d in drafts:
                audit_repository.log_email_draft(
                    audit, run_id=run_id,
                    added_by=d.added_by, addedby_name=d.admin_name,
                    addedby_email=d.admin_email, subject=d.subject,
                    body_html=d.body_html, body_json=d.body_json,
                    order_count=d.order_count, send_status="draft",
                )
            emit_progress(
                on_progress,
                f"{len(drafts)} e-mailconcept(en) opgesteld — domeinnaam niet meer beschikbaar",
                level="success",
                step="email_drafts",
            )
            audit_repository.log_entry(
                audit, run_id, "INFO",
                f"Generated {len(drafts)} unavailable-domain email drafts from WP remediation",
            )
            audit.commit()

        run.total_affected_orders = totals["checked"]
        run.total_deleted_orders = totals["deleted_label79"]
        run.total_email_drafts = totals["email_drafts"]
        run.summary_json = totals
        run.error_count = totals["errors"]
        run.warning_count = totals["login_invalid"] + totals["site_errors"]
        run.status = "failed" if totals["errors"] else "success"
        run.finished_at = datetime.utcnow()
        audit_repository.log_entry(audit, run_id, "INFO", f"WordPress remediation finished: {totals}")
        emit_progress(
            on_progress,
            f"Klaar — checked={totals['checked']} pending={totals['pending']} "
            f"deleted={totals['deleted_label79']} cancelled_hi={totals['cancelled_hi']} "
            f"email_drafts={totals['email_drafts']} login_invalid={totals['login_invalid']} "
            f"site_errors={totals['site_errors']} errors={totals['errors']}",
            level="success" if not totals["errors"] else "error",
            step="finish",
            status=run.status,
        )
        audit.commit()
        return totals
    finally:
        audit.close()
