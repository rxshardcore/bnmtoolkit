"""Tests for HostingIndustries cancelled / unusable status helpers."""

from app.utils.domain_status import (
    cancelled_reason,
    is_unusable_status,
    status_has_cancelled_marker,
)


def test_configured_statuses_match_exactly():
    assert is_unusable_status("Quarantaine", ["Quarantaine", "Expiry"])
    assert is_unusable_status("Expiry", ["Quarantaine", "Expiry"])
    assert not is_unusable_status("Active", ["Quarantaine", "Expiry"])


def test_opgezegd_is_unusable_even_without_config():
    assert status_has_cancelled_marker("Opgezegd")
    assert is_unusable_status("Opgezegd", ["Quarantaine", "Expiry"])
    assert is_unusable_status("Domain cancelled", [])
    assert is_unusable_status("geannuleerd", None)


def test_deleted_and_verwijderd_markers():
    assert is_unusable_status("Deleted", ["Quarantaine"])
    assert is_unusable_status("Verwijderd door registrar", [])


def test_empty_status_not_unusable():
    assert not is_unusable_status("", ["Quarantaine"])
    assert not is_unusable_status(None, ["Quarantaine"])
    assert not status_has_cancelled_marker("")


def test_cancelled_reason_wording():
    assert "opgezegd" in cancelled_reason("Opgezegd").lower()
    assert "niet meer aanwezig" in cancelled_reason("not_in_hostingindustries")
    assert "niet beschikbaar" in cancelled_reason("Quarantaine")
