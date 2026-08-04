"""Tests for WordPress remediation job store and progress guidance."""

from __future__ import annotations

import time
from unittest.mock import patch

from app.config import Settings
from app.services.remediation_jobs import get_job, start_wordpress_remediation_job
from app.services.remediation_progress import emit_progress, guidance_for


def test_guidance_for_known_status():
    text = guidance_for("plugin_present_dry_run")
    assert "LIVE" in text
    assert "pending" in text


def test_guidance_for_unknown_status():
    assert "foobar" in guidance_for("foobar")


def test_emit_progress_noop_without_callback():
    emit_progress(None, "hello")


def test_emit_progress_forwards_event():
    seen = []
    emit_progress(seen.append, "stap 1", level="warning", site="example.nl", step="login")
    assert seen == [{
        "level": "warning",
        "message": "stap 1",
        "site": "example.nl",
        "step": "login",
    }]


def test_job_streams_progress_and_finishes():
    settings = Settings(_env_file=None, audit_db_host="127.0.0.1", audit_db_user="x", audit_db_password="y")

    def fake_run(s, on_progress=None, only_domains=None):
        assert s.dry_run is True
        assert only_domains == ["example.nl"]
        if on_progress:
            on_progress({"level": "info", "message": "Openen site", "site": "example.nl", "step": "open_login"})
            on_progress({
                "level": "info",
                "message": "→ " + guidance_for("plugin_present_dry_run"),
                "site": "example.nl",
                "status": "plugin_present_dry_run",
                "step": "guidance",
            })
        return {"checked": 1, "errors": 0, "run_id": 42}

    with patch(
        "app.services.wordpress_remediation_service.run_wordpress_remediation",
        side_effect=fake_run,
    ):
        job = start_wordpress_remediation_job(
            settings,
            dry_run=True,
            only_domains=["example.nl"],
        )
        deadline = time.time() + 3
        while job.status not in {"done", "failed"} and time.time() < deadline:
            time.sleep(0.05)

    assert job.status == "done"
    assert get_job(job.id) is job
    messages = [e["message"] for e in job.events]
    assert any("gestart" in m for m in messages)
    assert any("Openen site" in m for m in messages)
    assert any("LIVE remediatie" in m for m in messages)
    assert any("afgerond" in m for m in messages)
    assert job.totals["checked"] == 1


def test_domain_filter_helper():
    from app.services.wordpress_remediation_service import _normalize_domain_filter

    assert _normalize_domain_filter(None) is None
    assert _normalize_domain_filter([]) is None
    assert _normalize_domain_filter(["https://www.Example.nl/"]) == {"example.nl"}
