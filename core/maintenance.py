"""Retention enforcement: the single place that deletes data older than the
configured retention window so the database only ever holds recent records.
"""
import logging

from django.conf import settings
from django.db import connection
from django.utils import timezone

from .models import JobRun

logger = logging.getLogger("clinicbook.maintenance")


def _maybe_vacuum(now):
    """Reclaim SQLite disk space once per day after purging."""
    run = JobRun.objects.filter(name="sqlite_vacuum").first()
    if run and run.last_run_at and (now - run.last_run_at).total_seconds() < 24 * 3600:
        return False
    try:
        with connection.cursor() as cursor:
            cursor.execute("VACUUM")
    except Exception as exc:  # noqa: BLE001 - VACUUM is best-effort
        logger.warning("VACUUM skipped: %s", exc)
        JobRun.objects.update_or_create(
            name="sqlite_vacuum",
            defaults={"last_run_at": now, "last_status": JobRun.Status.FAILED, "last_detail": str(exc)[:500]},
        )
        return False
    JobRun.objects.update_or_create(
        name="sqlite_vacuum",
        defaults={"last_run_at": now, "last_status": JobRun.Status.SUCCESS, "last_detail": "VACUUM completed"},
    )
    return True


def purge_expired_data():
    """Delete OTPs, appointments, sessions and audit events past retention."""
    from audit import services as audit_services
    from booking import services as booking_services
    from consultations import services as consultation_services

    now = timezone.now()
    counts = {}
    counts.update(booking_services.purge_appointments(now))
    counts.update(consultation_services.purge_sessions(now))
    counts["audit_events"] = audit_services.purge_audit_events(now)
    vacuumed = _maybe_vacuum(now)

    purged = {key: value for key, value in counts.items() if value}
    summary = ", ".join(f"{key}={value}" for key, value in purged.items()) or "nothing to purge"
    if vacuumed:
        summary += "; VACUUM completed"
    if purged:
        logger.info("Retention purge: %s", summary)
    return f"retention {settings.DATA_RETENTION_HOURS}h: {summary}"
