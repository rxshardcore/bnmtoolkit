"""CSV export helpers for WordPress remediation dashboard."""

from datetime import datetime
from types import SimpleNamespace

from app.repositories.audit_repository import WP_ERROR_STATUSES, wordpress_attempts_to_csv_rows


def test_wordpress_attempts_to_csv_rows():
    attempt = SimpleNamespace(
        id=1,
        created_at=datetime(2026, 8, 4, 15, 0, 0),
        run_id=9,
        source_db="linkstatus_blauwemonsters",
        wp_domain="https://www.example.nl/",
        openorder_id=100,
        domain_id=55,
        old_status="failed_domain",
        result_status="login_invalid",
        result_message="Website = login klopt niet",
        http_status=401,
        plugin_present=False,
        plugin_removed=False,
        plugin_was_active=None,
        newspaper_theme=False,
        theme_name="",
    )
    rows = wordpress_attempts_to_csv_rows([attempt])
    assert len(rows) == 1
    assert rows[0]["wp_domain"] == "https://www.example.nl/"
    assert rows[0]["result_status"] == "login_invalid"
    assert rows[0]["http_status"] == 401
    assert rows[0]["plugin_was_active"] == ""
    assert "created_at" in rows[0]


def test_error_statuses_include_login_problems():
    assert "login_invalid" in WP_ERROR_STATUSES
    assert "login_blocked" in WP_ERROR_STATUSES
    assert "jg_login_ok" not in WP_ERROR_STATUSES
    assert "plugin_removed" not in WP_ERROR_STATUSES
