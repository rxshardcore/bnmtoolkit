"""Shared progress helpers and human-readable fix guidance for WordPress remediation."""

from __future__ import annotations

from typing import Any, Callable, Optional

ProgressCallback = Optional[Callable[[dict[str, Any]], None]]

# Short Dutch guidance shown in the live log after each site result.
FIX_GUIDANCE: dict[str, str] = {
    "skipped_jg_label": (
        "Historisch: JG-label werd overgeslagen. Nieuwe runs doen een REST login-check (jg_login_ok / login_invalid)."
    ),
    "jg_login_ok": (
        "JG Webmarketing: REST login werkt. Geen automatische plugin-fix — meld login/orders aan JG indien nodig."
    ),
    "login_ok": (
        "REST login werkt."
    ),
    "deleted_label79": (
        "Domein heeft expired-label: open orders worden verwijderd (live) of zouden worden verwijderd (dry-run)."
    ),
    "cancelled_hostingindustries": (
        "Domein is opgezegd/niet bruikbaar in HostingIndustries. Linkstatus wordt opgeruimd "
        "(label 79 + orders) en er wordt een mailconcept opgesteld: domeinnaam niet meer beschikbaar."
    ),
    "not_in_hostingindustries": (
        "Domein staat niet meer in HostingIndustries. Linkstatus wordt opgeruimd "
        "(label 79 + orders) en er wordt een mailconcept opgesteld: domeinnaam niet meer beschikbaar."
    ),
    "missing_credentials": (
        "Geen WordPress-credentials in Linkstatus. Voeg login toe of corrigeer het domein, daarna opnieuw proberen."
    ),
    "credential_schema_missing": (
        "Credential-tabel niet gevonden in bron-DB1. Controleer of de WordPress-login tabel bestaat."
    ),
    "credential_decryption_failed": (
        "Wachtwoord kon niet worden ontsleuteld. Controleer LINKSTATUS_DECRYPTION_KEY in .env."
    ),
    "site_unreachable": (
        "Website niet bereikbaar (timeout/netwerk). Later opnieuw proberen of handmatig controleren of het domein online is."
    ),
    "site_404": (
        "REST endpoint geeft 404. Domein mogelijk offline of WordPress elders gehost — overweeg handmatige cleanup."
    ),
    "site_500": (
        "Website geeft 500-fout. Serverprobleem bij de klant; later opnieuw proberen."
    ),
    "login_invalid": (
        "REST Basic Auth login klopt niet. Update WordPress-gebruikersnaam/wachtwoord in Linkstatus en probeer opnieuw."
    ),
    "login_blocked": (
        "REST API geblokkeerd (WAF/403 zonder auth-challenge). Controleer of de Basic Auth plugin actief is, of probeer later opnieuw."
    ),
    "plugin_present_dry_run": (
        "Plugin gevonden. Start LIVE remediatie om te deactiveren + verwijderen en orders op pending te zetten."
    ),
    "plugin_not_found": (
        "Plugin staat er al niet meer. Live-run zet orders terug op pending; dry-run doet niets aan de DB."
    ),
    "plugin_removed": (
        "Plugin verwijderd. Orders zijn (live) teruggezet naar pending — klaar."
    ),
    "plugin_remove_failed": (
        "Plugin kon niet worden verwijderd. Handmatig verwijderen in wp-admin → Plugins, daarna opnieuw proberen."
    ),
}


def emit_progress(on_progress: ProgressCallback, message: str, **kwargs: Any) -> None:
    if not on_progress:
        return
    event: dict[str, Any] = {"level": kwargs.pop("level", "info"), "message": message}
    event.update(kwargs)
    on_progress(event)


def guidance_for(status: str) -> str:
    return FIX_GUIDANCE.get(status, f"Resultaat: {status}. Beoordeel handmatig of een retry nodig is.")
