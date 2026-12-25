"""Clinician session lifecycle, check-in, consultation recording, PDF
delivery (patient copy + session report), delivery retries and session purge.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from accounts.models import ClinicianProfile
from audit import services as audit
from audit.models import AuditEvent
from booking.models import Appointment
from core.mail import DeliveryError, send_email, text_to_html
from core.pdf import build_consultation_pdf, build_session_pdf
from core.sms import SMSDeliveryError, send_sms
from core.tokens import make_token

from .models import ClinicianSession, Consultation, SessionAction

logger = logging.getLogger("clinicbook.consultations")

RETRY_LIMIT = 20
EndReason = ClinicianSession.EndReason
Action = SessionAction.Action


def _label(user):
    profile = getattr(user, "clinician_profile", None)
    if profile:
        return f"{profile.full_name} ({user.username})"
    return user.get_username()


def _fmt(dt, pattern="%d %b %Y, %I:%M %p"):
    return timezone.localtime(dt).strftime(pattern).replace(" 0", " ")


# ---------------------------------------------------------------------------
# Session lifecycle
# ---------------------------------------------------------------------------
def record_action(session, action, description="", appointment_reference="", consultation=None):
    return SessionAction.objects.create(
        session=session,
        action=action,
        description=(description or "")[:255],
        appointment_reference=(appointment_reference or "")[:24],
        consultation=consultation,
    )


def start_session(user, profile, ip=None, user_agent=""):
    """Open a new working session for a clinician.

    Any session left open (e.g. another browser) is closed first so a
    clinician never has two active sessions and no actions go unrecorded.
    """
    for old in ClinicianSession.objects.filter(clinician=user, ended_at__isnull=True):
        finalize_session(old, EndReason.SYSTEM)

    session = ClinicianSession.objects.create(clinician=user, clinic=profile.clinic, login_at=timezone.now())
    detail = f"Signed in from {ip}" if ip else "Signed in"
    record_action(session, Action.LOGIN, detail)
    audit.log_event(
        clinic=profile.clinic,
        actor_type=AuditEvent.ActorType.CLINICIAN,
        actor_label=_label(user),
        action="clinician.login",
        description=f"{profile.full_name} signed in and started session #{session.pk}",
        target_reference=f"session:{session.pk}",
    )
    return session


def finalize_session(session, reason):
    """End a session (idempotent), record the closing action and email the
    session PDF to the clinician."""
    session = ClinicianSession.objects.select_related("clinician", "clinic").get(pk=session.pk)
    if session.ended_at:
        return session

    now = timezone.now()
    profile = session.clinician.clinician_profile
    descriptions = {
        EndReason.LOGOUT: "Shift ended — signed out by clinician",
        EndReason.TIMEOUT: "Shift ended — automatically closed after shift timeout",
        EndReason.SUSPENDED: "Shift ended — account suspended by administrator",
        EndReason.SYSTEM: "Shift ended — closed by system",
    }
    with transaction.atomic():
        session.ended_at = now
        session.end_reason = reason
        session.save(update_fields=["ended_at", "end_reason"])
        record_action(session, Action.SESSION_ENDED, descriptions.get(reason, "Shift ended"))

        consultation_count = session.consultations.count()
        is_timeout = reason == EndReason.TIMEOUT
        audit.log_event(
            clinic=session.clinic,
            actor_type=AuditEvent.ActorType.SYSTEM if reason != EndReason.LOGOUT else AuditEvent.ActorType.CLINICIAN,
            actor_label=_label(session.clinician) if reason == EndReason.LOGOUT else "System",
            action="session.auto_closed" if is_timeout else "session.ended",
            description=(
                f"Session #{session.pk} for {profile.full_name} ended ({session.get_end_reason_display()}); "
                f"{consultation_count} consultation(s) recorded"
            ),
            target_reference=f"session:{session.pk}",
        )

    deliver_session_pdf(session)
    return session


def _session_email(session, profile, link):
    clinic = session.clinic
    ended = session.ended_at or timezone.now()
    consultations = session.consultations.count()
    actions = session.actions.count()
    login = _fmt(session.login_at, "%d %b %Y, %I:%M %p")
    logout = _fmt(ended, "%I:%M %p")
    text_body = "\n".join(
        [
            f"Hello {profile.full_name},",
            "",
            f"Your session report for {clinic.name} is attached as a PDF.",
            "",
            f"Session           : #{session.pk}",
            f"Signed in         : {login}",
            f"Signed out        : {logout} ({session.get_end_reason_display()})",
            f"Consultations     : {consultations}",
            f"Actions logged    : {actions}",
            "",
            "The report lists every consultation (prescription, advice and notes) and every action recorded during this session.",
            "",
            f"Download a copy while the session data is retained ({settings.DATA_RETENTION_HOURS} hours):",
            link,
            "",
            f"Working data for this session is purged from the website {settings.DATA_RETENTION_HOURS} hours after the session ended. Keep this PDF for your records.",
            "",
            f"— {settings.PLATFORM_NAME}",
        ]
    )
    html_body = (
        f"<p>Hello {text_to_html(profile.full_name)},</p>"
        f"<p>Your session report for <strong>{text_to_html(clinic.name)}</strong> is attached as a PDF.</p>"
        f"<table cellpadding='6' style='border-collapse:collapse;font-size:14px'>"
        f"<tr><td style='color:#64748b'>Session</td><td>#{session.pk}</td></tr>"
        f"<tr><td style='color:#64748b'>Signed in</td><td>{text_to_html(login)}</td></tr>"
        f"<tr><td style='color:#64748b'>Signed out</td><td>{text_to_html(logout)} ({text_to_html(session.get_end_reason_display())})</td></tr>"
        f"<tr><td style='color:#64748b'>Consultations</td><td>{consultations}</td></tr>"
        f"<tr><td style='color:#64748b'>Actions logged</td><td>{actions}</td></tr>"
        f"</table>"
        f"<p>The report lists every consultation (prescription, advice and notes) and every action recorded during this session.</p>"
        f"<p><a href='{link}'>Download a copy</a> while the session data is retained ({settings.DATA_RETENTION_HOURS} hours).</p>"
        f"<p style='color:#64748b'>Working data for this session is purged from the website {settings.DATA_RETENTION_HOURS} hours after the session ended. Keep this PDF for your records.</p>"
    )
    subject = f"Session report — {profile.full_name} — {_fmt(ended, '%d %b %Y, %I:%M %p')}"
    return subject, text_body, html_body


def deliver_session_pdf(session):
    """Generate + email the session report. Returns True on success."""
    session = ClinicianSession.objects.select_related("clinician", "clinic").get(pk=session.pk)
    profile = session.clinician.clinician_profile
    recipient = (profile.email or session.clinician.email or "").strip()
    first_attempt = session.pdf_attempts == 0
    session.pdf_attempts += 1

    try:
        if not recipient:
            raise DeliveryError("No email address on file for this clinician")
        pdf = build_session_pdf(session)
        token = make_token("session_report", session_id=session.pk)
        link = f"{settings.BASE_URL}{reverse('records:session_closed', args=[session.pk])}?token={token}"
        subject, text_body, html_body = _session_email(session, profile, link)
        filename = f"session-report-{session.pk}-{timezone.localtime(session.login_at):%Y%m%d}.pdf"
        send_email(
            to=recipient,
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            attachments=[(filename, pdf, "application/pdf")],
        )
    except Exception as exc:  # noqa: BLE001 - record failure, retry job handles it
        session.pdf_last_error = str(exc)[:255]
        session.save(update_fields=["pdf_attempts", "pdf_last_error"])
        if first_attempt:
            audit.log_event(
                clinic=session.clinic,
                actor_type=AuditEvent.ActorType.SYSTEM,
                actor_label="System",
                action="session.pdf_failed",
                description=f"Session report #{session.pk} for {profile.full_name} could not be emailed; will retry",
                target_reference=f"session:{session.pk}",
            )
        logger.exception("Session report delivery failed for session %s", session.pk)
        return False

    session.pdf_sent_at = timezone.now()
    session.pdf_last_error = ""
    session.save(update_fields=["pdf_attempts", "pdf_sent_at", "pdf_last_error"])
    audit.log_event(
        clinic=session.clinic,
        actor_type=AuditEvent.ActorType.CLINICIAN,
        actor_label=_label(session.clinician),
        action="session.pdf_emailed",
        description=f"Session report #{session.pk} emailed to {recipient} "
        f"({session.consultations.count()} consultation(s), {session.actions.count()} action(s))",
        target_reference=f"session:{session.pk}",
    )
    return True


# ---------------------------------------------------------------------------
# Check-in & consultation
# ---------------------------------------------------------------------------
def check_in_appointment(appointment, session):
    """Move a booked appointment for today to ``checked_in``."""
    now = timezone.now()
    with transaction.atomic():
        appt = Appointment.objects.select_related("clinic").get(pk=appointment.pk)
        if appt.clinician_id != session.clinician_id:
            raise PermissionDenied("This appointment belongs to another clinician.")
        if appt.status != Appointment.Status.BOOKED:
            raise ValueError("Only booked appointments can be checked in.")
        if timezone.localtime(appt.scheduled_at).date() != timezone.localdate(now):
            raise ValueError("Check-in opens on the day of the appointment.")
        appt.status = Appointment.Status.CHECKED_IN
        appt.checked_in_at = now
        appt.save(update_fields=["status", "checked_in_at", "updated_at"])
        record_action(
            session,
            Action.CHECK_IN,
            f"Checked in {appt.reference} — {appt.patient_name}",
            appt.reference,
        )
        audit.log_event(
            clinic=appt.clinic,
            actor_type=AuditEvent.ActorType.CLINICIAN,
            actor_label=_label(session.clinician),
            action="appointment.checked_in",
            description=f"Patient {appt.patient_name} checked in for {appt.reference}",
            target_reference=appt.reference,
        )
    return appt


def create_consultation(appointment, session, prescription, advice="", notes=""):
    """Record the consultation, mark the appointment completed and log the
    action against the session. Caller then triggers PDF delivery."""
    now = timezone.now()
    with transaction.atomic():
        appt = Appointment.objects.select_related("clinic").get(pk=appointment.pk)
        if appt.clinician_id != session.clinician_id:
            raise PermissionDenied("This appointment belongs to another clinician.")
        if appt.status != Appointment.Status.CHECKED_IN:
            raise ValueError("The patient must be checked in before a consultation can be recorded.")
        if Consultation.objects.filter(appointment=appt).exists():
            raise ValueError("A consultation has already been recorded for this appointment.")
        consultation = Consultation.objects.create(
            appointment=appt,
            clinician=session.clinician,
            session=session,
            prescription=prescription.strip(),
            advice=advice.strip(),
            notes=notes.strip(),
            created_at=now,
        )
        appt.status = Appointment.Status.COMPLETED
        appt.completed_at = now
        appt.save(update_fields=["status", "completed_at", "updated_at"])
        record_action(
            session,
            Action.CONSULTATION_SAVED,
            f"Consultation recorded for {appt.reference} — {appt.patient_name}",
            appt.reference,
            consultation=consultation,
        )
        audit.log_event(
            clinic=appt.clinic,
            actor_type=AuditEvent.ActorType.CLINICIAN,
            actor_label=_label(session.clinician),
            action="consultation.completed",
            description=f"Consultation completed for {appt.reference} by {session.clinician.clinician_profile.full_name}",
            target_reference=appt.reference,
        )
    return consultation


# ---------------------------------------------------------------------------
# Patient consultation PDF
# ---------------------------------------------------------------------------
def _patient_email(consultation, link):
    appt = consultation.appointment
    clinic = appt.clinic
    profile = consultation.clinician.clinician_profile
    when = _fmt(consultation.created_at)
    note = (
        f"For your privacy, the web copy and download link are available for {settings.DATA_RETENTION_HOURS} hours. "
        f"Keep the attached PDF for your records."
    )
    text_body = "\n".join(
        [
            f"Hello {appt.patient_name},",
            "",
            f"Thank you for visiting {clinic.name}. Your consultation record from {when} is attached as a PDF.",
            "",
            f"Booking reference : {appt.reference}",
            f"Clinician         : {profile.full_name}" + (f" ({profile.specialization})" if profile.specialization else ""),
            f"Clinic            : {clinic.name}",
            "",
            "The attached record contains your prescription, advice and any notes from the consultation.",
            "",
            "You can also view or download your record here:",
            link,
            "",
            note,
            "",
            "If you have questions about your treatment or your condition worsens, please contact the clinic.",
            "",
            f"— {clinic.name} via {settings.PLATFORM_NAME}",
        ]
    )
    html_body = (
        f"<p>Hello {text_to_html(appt.patient_name)},</p>"
        f"<p>Thank you for visiting <strong>{text_to_html(clinic.name)}</strong>. Your consultation record from {text_to_html(when)} is attached as a PDF.</p>"
        f"<table cellpadding='6' style='border-collapse:collapse;font-size:14px'>"
        f"<tr><td style='color:#64748b'>Booking reference</td><td>{text_to_html(appt.reference)}</td></tr>"
        f"<tr><td style='color:#64748b'>Clinician</td><td>{text_to_html(profile.full_name)}</td></tr>"
        f"<tr><td style='color:#64748b'>Clinic</td><td>{text_to_html(clinic.name)}</td></tr>"
        f"</table>"
        f"<p>The attached record contains your <strong>prescription</strong>, <strong>advice</strong> and any <strong>notes</strong> from the consultation.</p>"
        f"<p><a href='{link}'>View or download your record online</a></p>"
        f"<p style='color:#64748b'>{text_to_html(note)}</p>"
        f"<p>If you have questions about your treatment or your condition worsens, please contact the clinic.</p>"
    )
    subject = f"Your consultation record — {clinic.name} ({appt.reference})"
    return subject, text_body, html_body


def deliver_patient_pdf(consultation):
    """Generate + email the patient's consultation copy. Returns True on success."""
    consultation = (
        Consultation.objects.select_related(
            "appointment__clinic",
            "appointment__clinician__clinician_profile",
            "clinician__clinician_profile",
            "session",
        ).get(pk=consultation.pk)
    )
    appt = consultation.appointment
    clinic = appt.clinic
    session = consultation.session
    profile = consultation.clinician.clinician_profile
    first_attempt = consultation.patient_pdf_attempts == 0
    session_active = session.ended_at is None
    consultation.patient_pdf_attempts += 1

    try:
        pdf = build_consultation_pdf(consultation)
        token = make_token("consultation_pdf", consultation_id=consultation.pk)
        link = f"{settings.BASE_URL}{reverse('records:patient_consultation_pdf', args=[consultation.pk])}?token={token}"
        subject, text_body, html_body = _patient_email(consultation, link)
        send_email(
            to=appt.email,
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            attachments=[(f"consultation-{appt.reference}.pdf", pdf, "application/pdf")],
        )
    except Exception as exc:  # noqa: BLE001 - recorded + retried by job
        consultation.patient_pdf_last_error = str(exc)[:255]
        consultation.save(update_fields=["patient_pdf_attempts", "patient_pdf_last_error"])
        if first_attempt:
            audit.log_event(
                clinic=clinic,
                actor_type=AuditEvent.ActorType.CLINICIAN,
                actor_label=_label(consultation.clinician),
                action="consultation.pdf_failed",
                description=f"Consultation copy for {appt.reference} could not be emailed to the patient; will retry",
                target_reference=appt.reference,
            )
            record_action(
                session,
                Action.PATIENT_PDF_FAILED,
                f"Could not email the consultation copy for {appt.reference} — will retry",
                appt.reference,
                consultation=consultation,
            )
        logger.exception("Patient consultation PDF delivery failed for %s", appt.reference)
        return False

    consultation.patient_pdf_sent_at = timezone.now()
    consultation.patient_pdf_last_error = ""
    consultation.save(update_fields=["patient_pdf_attempts", "patient_pdf_sent_at", "patient_pdf_last_error"])

    # SMS notification is best-effort and never invalidates the email delivery
    try:
        send_sms(
            appt.mobile,
            f"{clinic.name}: Consultation record {appt.reference} is ready. View/download (valid {settings.DATA_RETENTION_HOURS}h): {link}",
        )
    except SMSDeliveryError as exc:
        logger.warning("Consultation SMS notice failed for %s: %s", appt.reference, exc)

    audit.log_event(
        clinic=clinic,
        actor_type=AuditEvent.ActorType.CLINICIAN,
        actor_label=_label(consultation.clinician),
        action="consultation.pdf_emailed",
        description=f"Consultation copy for {appt.reference} emailed to the patient",
        target_reference=appt.reference,
    )
    if session_active:
        record_action(
            session,
            Action.PATIENT_PDF_SENT,
            f"Consultation copy for {appt.reference} emailed to {appt.email}",
            appt.reference,
            consultation=consultation,
        )
    return True


# ---------------------------------------------------------------------------
# Scheduled jobs
# ---------------------------------------------------------------------------
def finalize_stale_sessions(now=None):
    """Auto-close sessions left open beyond the shift timeout so their PDF
    report is still generated and no working data is stranded."""
    now = now or timezone.now()
    cutoff = now - timedelta(hours=settings.SHIFT_TIMEOUT_HOURS)
    stale = list(ClinicianSession.objects.filter(ended_at__isnull=True, login_at__lt=cutoff))
    for session in stale:
        finalize_session(session, EndReason.TIMEOUT)
    return f"auto-closed {len(stale)} stale session(s)"


def retry_pending_deliveries(now=None):
    """Retry undelivered patient copies and session reports within retention."""
    now = now or timezone.now()
    cutoff = now - timedelta(hours=settings.DATA_RETENTION_HOURS)

    consultations = list(
        Consultation.objects.filter(
            patient_pdf_sent_at__isnull=True,
            created_at__gte=cutoff,
            patient_pdf_attempts__lt=RETRY_LIMIT,
        ).order_by("created_at")[:50]
    )
    delivered = 0
    for consultation in consultations:
        if deliver_patient_pdf(consultation):
            delivered += 1

    sessions = list(
        ClinicianSession.objects.filter(
            ended_at__isnull=False,
            pdf_sent_at__isnull=True,
            ended_at__gte=cutoff,
            pdf_attempts__lt=RETRY_LIMIT,
        ).order_by("ended_at")[:50]
    )
    for session in sessions:
        if deliver_session_pdf(session):
            delivered += 1

    return (
        f"retried {len(consultations)} consultation(s) and {len(sessions)} session report(s); "
        f"delivered {delivered}"
    )


def purge_sessions(now):
    """Hard-delete sessions past retention (finalised or abandoned)."""
    cutoff = now - timedelta(hours=settings.DATA_RETENTION_HOURS)
    qs = ClinicianSession.objects.filter(
        Q(ended_at__isnull=False, ended_at__lt=cutoff) | Q(ended_at__isnull=True, login_at__lt=cutoff)
    )
    count = qs.count()
    if count:
        qs.delete()
    return {"sessions": count}
