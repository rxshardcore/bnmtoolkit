"""In-memory job store for WordPress remediation with live progress events."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import threading
import uuid
from typing import Any, Iterable

from app.config import Settings


@dataclass
class RemediationJob:
    id: str
    dry_run: bool
    only_domains: list[str] = field(default_factory=list)
    status: str = "queued"  # queued | running | done | failed
    created_at: datetime = field(default_factory=datetime.utcnow)
    finished_at: datetime | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    totals: dict[str, Any] | None = None
    error: str | None = None
    _cond: threading.Condition = field(default_factory=threading.Condition, repr=False)

    def append(self, event: dict[str, Any]) -> dict[str, Any]:
        with self._cond:
            payload = {
                "seq": len(self.events) + 1,
                "ts": datetime.utcnow().strftime("%H:%M:%S"),
                "level": event.get("level", "info"),
                "message": event.get("message", ""),
                "site": event.get("site"),
                "status": event.get("status"),
                "step": event.get("step"),
                "job_status": self.status,
            }
            self.events.append(payload)
            self._cond.notify_all()
            return payload

    def wait_for_events(self, after_seq: int, timeout: float = 1.0) -> list[dict[str, Any]]:
        with self._cond:
            if len(self.events) > after_seq:
                return list(self.events[after_seq:])
            self._cond.wait(timeout=timeout)
            return list(self.events[after_seq:])


_LOCK = threading.Lock()
_JOBS: dict[str, RemediationJob] = {}
_MAX_JOBS = 50


def get_job(job_id: str) -> RemediationJob | None:
    with _LOCK:
        return _JOBS.get(job_id)


def start_wordpress_remediation_job(
    settings: Settings,
    *,
    dry_run: bool,
    only_domains: Iterable[str] | None = None,
) -> RemediationJob:
    """Start remediation in a background thread and return the job handle."""
    from app.services.wordpress_remediation_service import run_wordpress_remediation

    domains = [d for d in (only_domains or []) if d]
    job = RemediationJob(
        id=uuid.uuid4().hex[:12],
        dry_run=dry_run,
        only_domains=domains,
    )

    with _LOCK:
        _JOBS[job.id] = job
        # Bound memory: drop oldest finished jobs
        if len(_JOBS) > _MAX_JOBS:
            finished = sorted(
                (j for j in _JOBS.values() if j.status in {"done", "failed"}),
                key=lambda j: j.created_at,
            )
            for old in finished[: max(0, len(_JOBS) - _MAX_JOBS)]:
                _JOBS.pop(old.id, None)

    def _run() -> None:
        job.status = "running"
        job.append({
            "level": "info",
            "message": f"Job {job.id} gestart ({'DRY-RUN' if dry_run else 'LIVE'})",
            "step": "job",
        })

        def on_progress(event: dict[str, Any]) -> None:
            job.append(event)

        try:
            # Copy settings so dry_run override does not mutate shared state.
            import copy
            s = copy.copy(settings)
            s.dry_run = dry_run
            totals = run_wordpress_remediation(
                s,
                on_progress=on_progress,
                only_domains=domains or None,
            )
            job.totals = totals
            job.status = "done"
            job.append({
                "level": "success",
                "message": f"Job {job.id} afgerond",
                "step": "job",
                "status": "done",
            })
        except Exception as exc:
            job.error = str(exc)
            job.status = "failed"
            job.append({
                "level": "error",
                "message": f"Job {job.id} mislukt: {exc}",
                "step": "job",
                "status": "failed",
            })
        finally:
            job.finished_at = datetime.utcnow()
            # Wake any waiting SSE clients with a terminal event
            with job._cond:
                job._cond.notify_all()

    threading.Thread(target=_run, name=f"wp-remediation-{job.id}", daemon=True).start()
    return job
