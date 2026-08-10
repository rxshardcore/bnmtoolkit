"""Classify HostingIndustries domain statuses as usable / unusable / cancelled."""

from __future__ import annotations

from typing import Iterable

# Status text substrings that mean the domain was cancelled / terminated in HI,
# even when the exact portal status is not in UNUSABLE_DOMAIN_STATUSES.
CANCELLED_MARKERS = ("opgezegd", "cancel", "geannuleerd", "deleted", "verwijderd")


def status_has_cancelled_marker(status: str | None) -> bool:
    """True when HI status text indicates cancellation/termination."""
    status_l = (status or "").strip().lower()
    if not status_l:
        return False
    return any(marker in status_l for marker in CANCELLED_MARKERS)


def is_unusable_status(status: str | None, configured_statuses: Iterable[str] | None = None) -> bool:
    """Return True when a HostingIndustries status should be cleaned up.

    Matches:
    - exact status in ``configured_statuses`` (e.g. Quarantaine, Expiry, …)
    - OR status text containing a cancelled/opgezegd marker
    """
    raw = (status or "").strip()
    if not raw:
        return False
    configured = {s.strip() for s in (configured_statuses or []) if s and s.strip()}
    if raw in configured:
        return True
    return status_has_cancelled_marker(raw)


def cancelled_reason(status: str | None) -> str:
    """Human-readable reason for cleanup / email context."""
    raw = (status or "").strip()
    if not raw:
        return "onbekende status"
    if raw == "not_in_hostingindustries":
        return "niet meer aanwezig in HostingIndustries"
    if status_has_cancelled_marker(raw):
        return f"opgezegd in HostingIndustries ({raw})"
    return f"niet beschikbaar in HostingIndustries ({raw})"
