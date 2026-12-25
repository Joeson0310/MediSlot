"""Background job registry and runner.

The scheduler is deliberately dependency-free: ``manage.py run_scheduler``
loops and calls :func:`run_due_jobs` every ``SCHEDULER_TICK_SECONDS``. Each
job records its last run in the ``JobRun`` table so schedules survive
restarts and the admin dashboard can display scheduler health.
"""
import logging
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from django.utils.module_loading import import_string

from .models import JobRun

logger = logging.getLogger("clinicbook.jobs")


@dataclass(frozen=True)
class Job:
    name: str
    handler: str
    interval: timedelta
    retry: timedelta


def _jobs():
    minutes = timedelta(minutes=1)
    return [
        Job(
            "send_audit_digests",
            "audit.services.run_audit_digests",
            timedelta(minutes=settings.AUDIT_INTERVAL_MINUTES),
            timedelta(minutes=settings.AUDIT_RETRY_MINUTES),
        ),
        Job("finalize_stale_sessions", "consultations.services.finalize_stale_sessions", 5 * minutes, 2 * minutes),
        Job("retry_pending_deliveries", "consultations.services.retry_pending_deliveries", 2 * minutes, 2 * minutes),
        Job("expire_pending_appointments", "booking.services.expire_pending_appointments", 5 * minutes, 2 * minutes),
        Job("mark_no_shows", "booking.services.mark_no_shows", 10 * minutes, 5 * minutes),
        Job("purge_expired_data", "core.maintenance.purge_expired_data", 15 * minutes, 5 * minutes),
    ]


def get_jobs():
    return _jobs()


def get_job(name):
    for job in _jobs():
        if job.name == name:
            return job
    return None


def run_job(job, now=None):
    """Execute one job now and record the result. Never raises."""
    now = now or timezone.now()
    handler = import_string(job.handler)
    try:
        detail = handler()
        status = JobRun.Status.SUCCESS
        detail = "" if detail is None else str(detail)
    except Exception as exc:  # noqa: BLE001 - jobs must never crash the scheduler
        logger.exception("Job %s failed", job.name)
        status = JobRun.Status.FAILED
        detail = f"{type(exc).__name__}: {exc}"
    JobRun.objects.update_or_create(
        name=job.name,
        defaults={
            "last_run_at": now,
            "last_status": status,
            "last_detail": detail[:500],
        },
    )
    return status, detail


def is_due(job, now=None):
    now = now or timezone.now()
    run = JobRun.objects.filter(name=job.name).first()
    if run is None or run.last_run_at is None:
        return True
    elapsed = now - run.last_run_at
    if run.last_status == JobRun.Status.FAILED:
        return elapsed >= job.retry
    return elapsed >= job.interval


def run_due_jobs(now=None):
    now = now or timezone.now()
    results = []
    for job in _jobs():
        if is_due(job, now):
            status, detail = run_job(job, now)
            results.append({"job": job.name, "status": status, "detail": detail})
    return results
