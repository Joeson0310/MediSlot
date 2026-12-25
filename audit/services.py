"""Audit trail: event logging, 4-hourly digest emails and purging.

Events never contain clinical content. Each event belongs to a clinic (or is
platform-level when ``clinic`` is None). The digest job groups undigested
events per clinic, emails them to the clinic's audit recipients plus every
administrator, marks them digested and lets the retention purge delete them.
"""
import html
import logging
from collections import Counter
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Q
from django.utils import timezone

from accounts.models import User
from clinics.models import Clinic
from core.mail import DeliveryError, send_email

from .models import AuditEvent

logger = logging.getLogger("clinicbook.audit")

ACTION_LABELS = {
    "clinic.created": "Clinic created",
    "clinic.updated": "Clinic updated",
    "clinician.registered": "Clinician registration received",
    "clinician.added": "Clinician added by admin",
    "clinician.approved": "Clinician approved",
    "clinician.rejected": "Clinician rejected",
    "clinician.suspended": "Clinician suspended",
    "clinician.reinstated": "Clinician reinstated",
    "clinician.login": "Clinician signed in",
    "session.ended": "Clinician session ended",
    "session.auto_closed": "Session auto-closed after timeout",
    "session.pdf_emailed": "Session report emailed",
    "session.pdf_failed": "Session report delivery failed",
    "admin.login": "Administrator signed in",
    "admin.logout": "Administrator signed out",
    "appointment.booked": "Appointment booked",
    "appointment.cancelled": "Appointment cancelled",
    "appointment.checked_in": "Patient checked in",
    "appointment.no_show": "Appointment marked no-show",
    "appointment.expired": "Unverified booking expired",
    "consultation.completed": "Consultation recorded",
    "consultation.pdf_emailed": "Consultation copy emailed to patient",
    "consultation.pdf_failed": "Consultation copy delivery failed",
}


class AuditDigestError(RuntimeError):
    """Raised when at least one digest email could not be delivered."""


def action_label(action):
    return ACTION_LABELS.get(action, action.replace(".", " ").replace("_", " ").capitalize())


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def log_event(*, clinic, actor_type, actor_label, action, description, target_reference=""):
    return AuditEvent.objects.create(
        clinic=clinic,
        actor_type=actor_type,
        actor_label=(actor_label or "")[:150],
        action=action[:64],
        description=(description or "")[:300],
        target_reference=(target_reference or "")[:64],
    )


# ---------------------------------------------------------------------------
# Digest
# ---------------------------------------------------------------------------
def _valid_email(value):
    try:
        validate_email(value)
        return True
    except ValidationError:
        return False


def _admin_emails():
    emails = []
    admins = User.objects.filter(Q(role=User.Role.ADMIN) | Q(is_superuser=True), is_active=True)
    for username, email in admins.values_list("username", "email"):
        candidate = (email or "").strip()
        if not candidate and "@" in username:
            candidate = username.strip()
        if candidate and _valid_email(candidate):
            emails.append(candidate)
    return emails


def _unique(values):
    return list(dict.fromkeys(value for value in values if value))


def _fmt(dt):
    return timezone.localtime(dt).strftime("%d %b %Y, %I:%M %p")


def _build_digest(clinic, events, now, platform=False):
    local_now = timezone.localtime(now)
    retention_note = (
        f"These events are removed from the web database once this digest is delivered. "
        f"Keep this email as the audit record. Digest policy: every {settings.AUDIT_INTERVAL_MINUTES} minutes."
    )
    scope = "all clinics (platform-level events)" if platform else f"clinic: {clinic.name}"
    counts = Counter(event.action for event in events)

    if platform:
        subject = f"[{settings.PLATFORM_NAME}] Platform audit digest — {local_now:%d %b %Y, %H:%M}"
        heading = f"{settings.PLATFORM_NAME} — Platform activity digest"
    else:
        subject = f"[{settings.PLATFORM_NAME}] Audit digest — {clinic.name} — {local_now:%d %b %Y, %H:%M}"
        heading = f"{settings.PLATFORM_NAME} — Audit digest for {clinic.name}"

    # Plain text ---------------------------------------------------------
    lines = [
        heading,
        f"Period ending: {local_now:%d %b %Y, %I:%M %p} ({settings.TIME_ZONE})",
        f"Events in this digest: {len(events)}",
        "",
        "Summary by action:",
    ]
    for action, count in sorted(counts.items(), key=lambda item: (-item[1], action_label(item[0]))):
        lines.append(f"  - {action_label(action)}: {count}")
    lines.append("")
    lines.append("Events:")
    for event in events:
        ref = f" [ref {event.target_reference}]" if event.target_reference else ""
        clinic_part = f"[{event.clinic.name if event.clinic else 'Platform'}] " if platform else ""
        lines.append(
            f"{_fmt(event.created_at)} | {clinic_part}{event.get_actor_type_display()}: {event.actor_label or '-'} | "
            f"{action_label(event.action)} | {event.description}{ref}"
        )
    lines += ["", retention_note]
    text_body = "\n".join(lines)

    # HTML ---------------------------------------------------------------
    esc = html.escape
    summary_rows = "".join(
        f"<tr><td style='padding:4px 10px 4px 0'>{esc(action_label(action))}</td>"
        f"<td style='padding:4px 0;text-align:right;font-weight:600'>{count}</td></tr>"
        for action, count in sorted(counts.items(), key=lambda item: (-item[1], action_label(item[0])))
    )
    event_rows = []
    for event in events:
        clinic_td = (
            f"<td style='padding:6px 8px;border-bottom:1px solid #e2e8f0'>{esc(event.clinic.name if event.clinic else 'Platform')}</td>"
            if platform
            else ""
        )
        event_rows.append(
            "<tr>"
            f"{clinic_td}"
            f"<td style='padding:6px 8px;border-bottom:1px solid #e2e8f0;white-space:nowrap'>{esc(_fmt(event.created_at))}</td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #e2e8f0'>{esc(event.get_actor_type_display())}<br>"
            f"<span style='color:#64748b'>{esc(event.actor_label or '—')}</span></td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #e2e8f0'>{esc(action_label(event.action))}</td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #e2e8f0'>{esc(event.description)}"
            + (f"<br><span style='color:#64748b'>ref: {esc(event.target_reference)}</span>" if event.target_reference else "")
            + "</td></tr>"
        )
    clinic_th = "<th style='text-align:left;padding:6px 8px'>Clinic</th>" if platform else ""
    html_body = f"""<!doctype html>
<html><body style="margin:0;padding:24px;background:#f8fafc;font-family:Segoe UI,Arial,sans-serif;color:#0f172a">
  <div style="max-width:820px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;overflow:hidden">
    <div style="background:#0f766e;color:#ffffff;padding:18px 24px">
      <div style="font-size:18px;font-weight:700">{esc(heading)}</div>
      <div style="font-size:13px;opacity:.9;margin-top:4px">Period ending {esc(local_now.strftime('%d %b %Y, %I:%M %p'))} ({esc(settings.TIME_ZONE)}) · scope: {esc(scope)}</div>
    </div>
    <div style="padding:20px 24px">
      <p style="margin:0 0 12px"><strong>{len(events)}</strong> event(s) recorded since the last digest.</p>
      <table style="border-collapse:collapse;font-size:13px;margin-bottom:18px">{summary_rows}</table>
      <table style="border-collapse:collapse;width:100%;font-size:12.5px">
        <thead><tr style="background:#f1f5f9;text-align:left">{clinic_th}<th style="padding:6px 8px">Time</th><th style="padding:6px 8px">Actor</th><th style="padding:6px 8px">Action</th><th style="padding:6px 8px">Description</th></tr></thead>
        <tbody>{''.join(event_rows)}</tbody>
      </table>
      <p style="font-size:12px;color:#64748b;margin:18px 0 0">{esc(retention_note)}</p>
    </div>
  </div>
</body></html>"""
    return subject, text_body, html_body


def run_audit_digests(now=None):
    """Send every pending audit digest. Raises AuditDigestError if any
    delivery failed (delivered events are still marked and not resent)."""
    now = now or timezone.now()
    admin_emails = _admin_emails()
    sent = 0
    failed = 0
    skipped = 0
    errors = []

    for clinic in Clinic.objects.all().order_by("name"):
        events = list(
            AuditEvent.objects.filter(clinic=clinic, digested_at__isnull=True).order_by("created_at", "id")[:2000]
        )
        if not events:
            continue
        recipients = _unique(clinic.audit_recipient_list() + admin_emails)
        if not recipients:
            skipped += 1
            logger.warning("No audit digest recipients configured for clinic %s; events retained.", clinic.name)
            continue
        subject, text_body, html_body = _build_digest(clinic, events, now)
        try:
            send_email(to=recipients, subject=subject, text_body=text_body, html_body=html_body)
        except DeliveryError as exc:
            failed += 1
            errors.append(f"{clinic.name}: {exc}")
            logger.error("Audit digest for clinic %s failed: %s", clinic.name, exc)
            continue
        stamp = timezone.now()
        AuditEvent.objects.filter(pk__in=[event.pk for event in events], digested_at__isnull=True).update(
            digested_at=stamp
        )
        clinic.last_digest_at = stamp
        clinic.save(update_fields=["last_digest_at", "updated_at"])
        sent += 1

    platform_events = list(
        AuditEvent.objects.filter(clinic__isnull=True, digested_at__isnull=True).order_by("created_at", "id")[:2000]
    )
    if platform_events:
        if not admin_emails:
            skipped += 1
            logger.warning("No administrator email configured for the platform audit digest; events retained.")
        else:
            subject, text_body, html_body = _build_digest(None, platform_events, now, platform=True)
            try:
                send_email(to=admin_emails, subject=subject, text_body=text_body, html_body=html_body)
                AuditEvent.objects.filter(
                    pk__in=[event.pk for event in platform_events], digested_at__isnull=True
                ).update(digested_at=timezone.now())
                sent += 1
            except DeliveryError as exc:
                failed += 1
                errors.append(f"platform: {exc}")
                logger.error("Platform audit digest failed: %s", exc)

    summary = f"digests sent={sent}, failed={failed}, skipped={skipped}"
    if failed:
        raise AuditDigestError(f"{summary} — {'; '.join(errors)[:260]}")
    return summary


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------
def purge_audit_events(now):
    """Remove delivered audit events and anything older than retention."""
    cutoff = now - timedelta(hours=settings.DATA_RETENTION_HOURS)
    qs = AuditEvent.objects.filter(Q(digested_at__isnull=False) | Q(created_at__lt=cutoff))
    count = qs.count()
    if count:
        qs.delete()
    return count
