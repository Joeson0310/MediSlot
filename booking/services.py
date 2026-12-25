"""Booking domain logic: slot availability, OTP issue/verification, booking
confirmation, cancellation, expiry/no-show marking and retention purging.
"""
import hashlib
import hmac
import logging
import secrets
from datetime import datetime, time, timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from accounts.models import ClinicianProfile
from audit import services as audit
from audit.models import AuditEvent
from clinics.models import Clinic
from core.mail import DeliveryError, send_email, text_to_html
from core.ratelimit import hit
from core.sms import (
    SMSDeliveryError,
    is_valid_phone,
    mask_email,
    normalize_phone,
    send_sms,
)
from core.tokens import make_token

from .models import Appointment, OtpChallenge

logger = logging.getLogger("clinicbook.booking")

NO_SHOW_GRACE_MINUTES = 60
REFERENCE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


class SlotTaken(Exception):
    """Raised when the chosen slot is no longer available."""


# ---------------------------------------------------------------------------
# References & formatting
# ---------------------------------------------------------------------------
def _chunk(size=4):
    return "".join(secrets.choice(REFERENCE_ALPHABET) for _ in range(size))


def generate_reference():
    for _ in range(20):
        reference = f"MS-{_chunk()}-{_chunk()}"
        if not Appointment.objects.filter(reference=reference).exists():
            return reference
    raise RuntimeError("Could not allocate a unique booking reference")


def fmt_local(dt, pattern="%a, %d %b %Y · %I:%M %p"):
    return timezone.localtime(dt).strftime(pattern).replace(" 0", " ")


def fmt_time(dt):
    return timezone.localtime(dt).strftime("%I:%M %p").lstrip("0")


# ---------------------------------------------------------------------------
# Slot availability
# ---------------------------------------------------------------------------
def allowed_dates(clinic, now=None):
    """Dates (today .. today + max_advance_days - 1) a patient may book."""
    now = now or timezone.now()
    today = timezone.localdate(now)
    return [today + timedelta(days=offset) for offset in range(clinic.max_advance_days)]


def slot_starts_for_day(clinic, day):
    """All slot start datetimes on the clinic's grid for ``day``."""
    tz = timezone.get_current_timezone()
    grid = []
    cursor = datetime.combine(day, clinic.opening_time)
    closing = datetime.combine(day, clinic.closing_time)
    step = timedelta(minutes=clinic.slot_minutes)
    while cursor + step <= closing:
        grid.append(timezone.make_aware(cursor, tz))
        cursor += step
    return grid


def _held_q(now):
    """Statuses that occupy a slot: confirmed bookings, plus unverified
    bookings still inside their hold window."""
    hold_cutoff = now - timedelta(minutes=settings.PENDING_HOLD_MINUTES)
    return Q(status__in=Appointment.ACTIVE_STATUSES) | Q(
        status=Appointment.Status.PENDING, created_at__gte=hold_cutoff
    )


def taken_slots(clinician_id, day, now=None, exclude_pk=None):
    """Set of datetimes already occupied for a clinician on ``day``."""
    now = now or timezone.now()
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(day, time.min), tz)
    end = start + timedelta(days=1)
    qs = Appointment.objects.filter(
        clinician_id=clinician_id, scheduled_at__gte=start, scheduled_at__lt=end
    ).filter(_held_q(now))
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return set(qs.values_list("scheduled_at", flat=True))


def slots_for_date(clinic, clinician_id, day, now=None):
    """Bookable slot datetimes for one clinician on one date."""
    now = now or timezone.now()
    today = timezone.localdate(now)
    if day < today or day > today + timedelta(days=clinic.max_advance_days - 1):
        return []
    if not clinic.is_working_day(day):
        return []
    taken = taken_slots(clinician_id, day, now)
    return [slot for slot in slot_starts_for_day(clinic, day) if slot > now and slot not in taken]


def availability_calendar(clinic, clinician_id, now=None, limit=14):
    """List of ``{"date", "slots"}`` for the date picker (up to ``limit`` days)."""
    now = now or timezone.now()
    calendar = []
    for day in allowed_dates(clinic, now)[:limit]:
        slots = slots_for_date(clinic, clinician_id, day, now) if clinic.is_working_day(day) else []
        calendar.append({"date": day, "slots": slots, "is_today": day == timezone.localdate(now)})
    return calendar


def next_available_for_clinician(clinic, clinician_id, now=None, search_days=14):
    now = now or timezone.now()
    for day in allowed_dates(clinic, now)[:search_days]:
        if not clinic.is_working_day(day):
            continue
        slots = slots_for_date(clinic, clinician_id, day, now)
        if slots:
            return slots[0]
    return None


def clinic_next_available(clinic, now=None):
    """Earliest free slot across the clinic's approved clinicians."""
    now = now or timezone.now()
    clinician_ids = list(
        clinic.clinicians.filter(status=ClinicianProfile.Status.APPROVED, user__is_active=True).values_list(
            "user_id", flat=True
        )
    )
    if not clinician_ids:
        return None
    tz = timezone.get_current_timezone()
    for day in allowed_dates(clinic, now):
        if not clinic.is_working_day(day):
            continue
        start = timezone.make_aware(datetime.combine(day, time.min), tz)
        end = start + timedelta(days=1)
        taken_by = {}
        rows = (
            Appointment.objects.filter(
                clinician_id__in=clinician_ids, scheduled_at__gte=start, scheduled_at__lt=end
            )
            .filter(_held_q(now))
            .values_list("clinician_id", "scheduled_at")
        )
        for clinician_id, scheduled_at in rows:
            taken_by.setdefault(clinician_id, set()).add(scheduled_at)
        for slot in slot_starts_for_day(clinic, day):
            if slot <= now:
                continue
            if any(slot not in taken_by.get(cid, set()) for cid in clinician_ids):
                return slot
    return None


# ---------------------------------------------------------------------------
# OTP handling
# ---------------------------------------------------------------------------
def generate_otp_code():
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp_code(channel, destination, code):
    message = f"{channel}|{destination}|{code}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


def invalidate_otps(appointment, channel=None):
    qs = OtpChallenge.objects.filter(appointment=appointment, consumed_at__isnull=True)
    if channel:
        qs = qs.filter(channel=channel)
    qs.update(expires_at=timezone.now())


def issue_otp(appointment, channel):
    """Create a fresh OTP challenge for ``channel`` and return (challenge, code).

    Any previous unconsumed code for that channel is invalidated.
    """
    now = timezone.now()
    invalidate_otps(appointment, channel)
    destination = appointment.email if channel == OtpChallenge.Channel.EMAIL else appointment.mobile
    code = generate_otp_code()
    challenge = OtpChallenge.objects.create(
        appointment=appointment,
        channel=channel,
        destination=destination,
        code_hash=hash_otp_code(channel, destination, code),
        expires_at=now + timedelta(minutes=settings.OTP_TTL_MINUTES),
    )
    return challenge, code


def _otp_email_body(appointment, code):
    clinic = appointment.clinic
    when = fmt_local(appointment.scheduled_at)
    lines = [
        f"Hello {appointment.patient_name},",
        "",
        f"Your email verification code for the appointment at {clinic.name} is:",
        "",
        f"    {code}",
        "",
        f"Appointment: {when} with {appointment.clinician_name}",
        f"Booking reference: {appointment.reference}",
        "",
        f"Enter this code on the verification page to confirm your booking. The code expires in {settings.OTP_TTL_MINUTES} minutes.",
        "",
        "If you did not request this booking, you can ignore this email.",
        "",
        f"— {settings.PLATFORM_NAME}",
    ]
    text_body = "\n".join(lines)
    html_body = (
        f"<p>Hello {text_to_html(appointment.patient_name)},</p>"
        f"<p>Your email verification code for the appointment at <strong>{text_to_html(clinic.name)}</strong> is:</p>"
        f"<p style='font-size:28px;font-weight:700;letter-spacing:6px'>{code}</p>"
        f"<p>Appointment: {text_to_html(when)} with {text_to_html(appointment.clinician_name)}<br>"
        f"Booking reference: <strong>{appointment.reference}</strong></p>"
        f"<p>Enter this code on the verification page to confirm your booking. The code expires in {settings.OTP_TTL_MINUTES} minutes.</p>"
        f"<p style='color:#64748b'>If you did not request this booking, you can ignore this email.</p>"
    )
    return f"Your {settings.PLATFORM_NAME} verification code ({appointment.reference})", text_body, html_body


def send_otp(appointment, channel=OtpChallenge.Channel.EMAIL):
    """Issue and send the email OTP. Returns ``(ok, error_message)``.

    Email is the only verification channel; mobile numbers are kept as a
    contact detail and are never OTP-verified.
    """
    if channel != OtpChallenge.Channel.EMAIL:
        return False, "Only email verification is supported."
    if not hit(f"otp-send:{appointment.pk}:{channel}", settings.OTP_MAX_RESENDS_PER_HOUR, 3600):
        return False, "Too many codes requested for this booking. Please try again later."
    challenge, code = issue_otp(appointment, channel)
    try:
        subject, text_body, html_body = _otp_email_body(appointment, code)
        send_email(to=appointment.email, subject=subject, text_body=text_body, html_body=html_body)
    except DeliveryError as exc:
        logger.error("Could not send %s OTP for %s: %s", channel, appointment.reference, exc)
        return False, str(exc)
    return True, ""


def masked_destination(appointment, channel=OtpChallenge.Channel.EMAIL):
    return mask_email(appointment.email)


def request_resend(appointment, channel=OtpChallenge.Channel.EMAIL):
    """Resend the email OTP respecting cooldown and hourly limits."""
    if channel != OtpChallenge.Channel.EMAIL:
        return False, "Only email verification is supported."
    if appointment.email_verified:
        return False, "Your email is already verified."
    if appointment.status != Appointment.Status.PENDING:
        return False, "This booking can no longer be verified."
    if appointment.created_at < timezone.now() - timedelta(minutes=settings.PENDING_HOLD_MINUTES):
        return False, "This booking attempt has expired. Please start a new booking."

    cooldown_key = f"otp-cooldown:{appointment.pk}:{channel}"
    if not cache.add(cooldown_key, 1, timeout=settings.OTP_RESEND_COOLDOWN_SECONDS):
        return False, f"Please wait {settings.OTP_RESEND_COOLDOWN_SECONDS} seconds before requesting another code."

    ok, _error = send_otp(appointment, channel)
    if not ok:
        return False, "We couldn't send a new code right now. Please try again shortly."
    return True, f"A new code was sent to {masked_destination(appointment, channel)}."


def verify_otp(appointment, channel, code):
    """Check a submitted code against the newest active challenge.

    Returns ``(ok, message)``. A correct code is consumed immediately.
    """
    code = (code or "").strip()
    now = timezone.now()
    if not code:
        return False, "Enter the code you received."
    if channel != OtpChallenge.Channel.EMAIL:
        return False, "Only email verification is supported."
    challenge = (
        OtpChallenge.objects.filter(appointment=appointment, channel=channel, consumed_at__isnull=True)
        .order_by("-created_at")
        .first()
    )
    if challenge is None:
        return False, "No active code. Request a new one."
    if challenge.expires_at <= now:
        return False, "That code has expired. Request a new one."
    if challenge.attempts >= settings.OTP_MAX_ATTEMPTS:
        challenge.expires_at = now
        challenge.save(update_fields=["expires_at"])
        return False, "Too many incorrect attempts. Request a new code."

    challenge.attempts += 1
    if hmac.compare_digest(challenge.code_hash, hash_otp_code(channel, challenge.destination, code)):
        challenge.consumed_at = now
        challenge.save(update_fields=["attempts", "consumed_at"])
        return True, ""

    remaining = settings.OTP_MAX_ATTEMPTS - challenge.attempts
    if remaining <= 0:
        challenge.expires_at = now
        challenge.save(update_fields=["attempts", "expires_at"])
        return False, "Too many incorrect attempts. Request a new code."
    challenge.save(update_fields=["attempts"])
    return False, f"Incorrect code. {remaining} attempt{'s' if remaining != 1 else ''} remaining."


# ---------------------------------------------------------------------------
# Confirmation & cancellation
# ---------------------------------------------------------------------------
def confirm_booking(appointment):
    """Promote a fully verified pending booking to ``booked``.

    Raises :class:`SlotTaken` when the slot was taken by someone else.
    """
    now = timezone.now()
    with transaction.atomic():
        appt = Appointment.objects.select_related("clinic", "clinician").get(pk=appointment.pk)
        if appt.status == Appointment.Status.BOOKED:
            return appt
        if appt.status != Appointment.Status.PENDING:
            raise SlotTaken()
        if not appt.email_verified:
            raise ValueError("The email OTP must be verified first.")
        day = timezone.localtime(appt.scheduled_at).date()
        if appt.scheduled_at in taken_slots(appt.clinician_id, day, now, exclude_pk=appt.pk):
            raise SlotTaken()
        appt.status = Appointment.Status.BOOKED
        appt.booked_at = now
        try:
            appt.save(update_fields=["status", "booked_at", "updated_at"])
        except IntegrityError as exc:
            raise SlotTaken() from exc
    return appt


def _booking_links(appointment):
    cancel_token = make_token("cancel_booking", appointment_id=appointment.pk, reference=appointment.reference)
    cancel_url = f"{settings.BASE_URL}{reverse('booking:cancel_booking', args=[appointment.reference])}?token={cancel_token}"
    calendar_url = f"{settings.BASE_URL}{reverse('booking:booking_calendar', args=[appointment.reference])}"
    return cancel_url, calendar_url


def send_booking_confirmation(appointment):
    """Best-effort confirmation email + SMS. Returns ``(email_ok, sms_ok)``."""
    clinic = appointment.clinic
    when = fmt_local(appointment.scheduled_at)
    cancel_url, calendar_url = _booking_links(appointment)
    email_ok = sms_ok = False
    try:
        text_body = "\n".join(
            [
                f"Hello {appointment.patient_name},",
                "",
                "Your appointment is confirmed.",
                "",
                f"Booking reference : {appointment.reference}",
                f"Clinic            : {clinic.name}",
                f"Clinician         : {appointment.clinician_name}",
                f"Date & time       : {when}",
                f"Patient           : {appointment.patient_name}",
                "",
                "Please arrive 10 minutes before your appointment and carry any previous prescriptions or reports.",
                "",
                f"Add to calendar: {calendar_url}",
                f"Cancel or view booking: {cancel_url}",
                "",
                "After your consultation, your prescription, advice and notes will be emailed to this address as a PDF.",
                f"Records on the website are kept for {settings.DATA_RETENTION_HOURS} hours; keep the PDF copy we email you.",
                "",
                f"— {clinic.name} via {settings.PLATFORM_NAME}",
            ]
        )
        html_body = (
            f"<p>Hello {text_to_html(appointment.patient_name)},</p>"
            f"<p>Your appointment at <strong>{text_to_html(clinic.name)}</strong> is confirmed.</p>"
            f"<table cellpadding='6' style='border-collapse:collapse;font-size:14px'>"
            f"<tr><td style='color:#64748b'>Booking reference</td><td><strong>{appointment.reference}</strong></td></tr>"
            f"<tr><td style='color:#64748b'>Clinician</td><td>{text_to_html(appointment.clinician_name)}</td></tr>"
            f"<tr><td style='color:#64748b'>Date &amp; time</td><td>{text_to_html(when)}</td></tr>"
            f"<tr><td style='color:#64748b'>Patient</td><td>{text_to_html(appointment.patient_name)}</td></tr>"
            f"</table>"
            f"<p>Please arrive 10 minutes early and carry any previous prescriptions or reports.</p>"
            f"<p><a href='{calendar_url}'>Add to calendar</a> &nbsp;·&nbsp; <a href='{cancel_url}'>View or cancel booking</a></p>"
            f"<p>After your consultation your prescription, advice and notes will be emailed to you as a PDF. "
            f"Records on the website are kept for {settings.DATA_RETENTION_HOURS} hours, so keep the PDF copy.</p>"
        )
        send_email(
            to=appointment.email,
            subject=f"Appointment confirmed — {clinic.name} — {appointment.reference}",
            text_body=text_body,
            html_body=html_body,
        )
        email_ok = True
    except DeliveryError as exc:
        logger.error("Confirmation email failed for %s: %s", appointment.reference, exc)

    try:
        send_sms(
            appointment.mobile,
            f"{clinic.name}: Appointment {appointment.reference} confirmed with {appointment.clinician_name} on {when}. "
            f"Arrive 10 min early. Manage booking: {cancel_url}",
        )
        sms_ok = True
    except SMSDeliveryError as exc:
        logger.error("Confirmation SMS failed for %s: %s", appointment.reference, exc)
    return email_ok, sms_ok


def cancel_appointment(appointment, by, actor_type, actor_label):
    """Cancel a pending/booked appointment. Returns True if it was cancelled."""
    with transaction.atomic():
        appt = Appointment.objects.select_related("clinic", "clinician").get(pk=appointment.pk)
        if appt.status not in (Appointment.Status.PENDING, Appointment.Status.BOOKED):
            return False
        appt.status = Appointment.Status.CANCELLED
        appt.cancelled_at = timezone.now()
        appt.cancelled_by = by
        appt.save(update_fields=["status", "cancelled_at", "cancelled_by", "updated_at"])
    invalidate_otps(appt)
    audit.log_event(
        clinic=appt.clinic,
        actor_type=actor_type,
        actor_label=actor_label,
        action="appointment.cancelled",
        description=f"Appointment {appt.reference} ({appt.patient_name}) was cancelled by {by}",
        target_reference=appt.reference,
    )
    return True


def send_cancellation_notice(appointment):
    """Best-effort email/SMS after a patient cancels their own booking."""
    clinic = appointment.clinic
    when = fmt_local(appointment.scheduled_at)
    try:
        send_email(
            to=appointment.email,
            subject=f"Appointment cancelled — {clinic.name} — {appointment.reference}",
            text_body=(
                f"Hello {appointment.patient_name},\n\n"
                f"Your appointment {appointment.reference} at {clinic.name} with {appointment.clinician_name} "
                f"on {when} has been cancelled.\n\nYou can book a new appointment any time.\n\n— {clinic.name} via {settings.PLATFORM_NAME}"
            ),
        )
    except DeliveryError as exc:
        logger.warning("Cancellation email failed for %s: %s", appointment.reference, exc)
    try:
        send_sms(
            appointment.mobile,
            f"{clinic.name}: Appointment {appointment.reference} on {when} has been cancelled.",
        )
    except SMSDeliveryError as exc:
        logger.warning("Cancellation SMS failed for %s: %s", appointment.reference, exc)


# ---------------------------------------------------------------------------
# Scheduled jobs (called by core.jobs)
# ---------------------------------------------------------------------------
def _expire(appointment, now):
    appointment.status = Appointment.Status.EXPIRED
    appointment.expired_at = now
    appointment.save(update_fields=["status", "expired_at", "updated_at"])
    invalidate_otps(appointment)
    audit.log_event(
        clinic=appointment.clinic,
        actor_type=AuditEvent.ActorType.SYSTEM,
        actor_label="System",
        action="appointment.expired",
        description=f"Booking {appointment.reference} expired — OTP verification was not completed",
        target_reference=appointment.reference,
    )


def expire_appointment(appointment, now=None):
    """Expire one pending booking (used when the hold window has passed)."""
    now = now or timezone.now()
    with transaction.atomic():
        appt = Appointment.objects.select_related("clinic").get(pk=appointment.pk)
        if appt.status != Appointment.Status.PENDING:
            return appt
        _expire(appt, now)
    return appt


def expire_pending_appointments(now=None):
    now = now or timezone.now()
    cutoff = now - timedelta(minutes=settings.PENDING_HOLD_MINUTES)
    pending = list(
        Appointment.objects.filter(status=Appointment.Status.PENDING, created_at__lt=cutoff).select_related("clinic")
    )
    for appt in pending:
        with transaction.atomic():
            _expire(appt, now)
    return f"expired {len(pending)} pending booking(s)"


def mark_no_shows(now=None):
    now = now or timezone.now()
    cutoff = now - timedelta(minutes=NO_SHOW_GRACE_MINUTES)
    booked = list(
        Appointment.objects.filter(status=Appointment.Status.BOOKED, scheduled_at__lt=cutoff).select_related("clinic")
    )
    for appt in booked:
        appt.status = Appointment.Status.NO_SHOW
        appt.save(update_fields=["status", "updated_at"])
        audit.log_event(
            clinic=appt.clinic,
            actor_type=AuditEvent.ActorType.SYSTEM,
            actor_label="System",
            action="appointment.no_show",
            description=f"Appointment {appt.reference} marked as no-show (patient was not checked in)",
            target_reference=appt.reference,
        )
    return f"marked {len(booked)} no-show(s)"


def purge_appointments(now):
    """Hard-delete appointments and OTPs past the retention window."""
    cutoff = now - timedelta(hours=settings.DATA_RETENTION_HOURS)
    eligible = Appointment.objects.filter(
        Q(status=Appointment.Status.COMPLETED, completed_at__lt=cutoff)
        | Q(status=Appointment.Status.CANCELLED, cancelled_at__lt=cutoff)
        | Q(status=Appointment.Status.EXPIRED, expired_at__lt=cutoff)
        | Q(status=Appointment.Status.NO_SHOW, scheduled_at__lt=cutoff)
        | Q(status=Appointment.Status.PENDING, created_at__lt=cutoff)
    )
    appointments = eligible.count()
    if appointments:
        eligible.delete()

    otp_cutoff = now - timedelta(hours=1)
    stale_otps = OtpChallenge.objects.filter(Q(expires_at__lt=otp_cutoff) | Q(consumed_at__lt=otp_cutoff))
    otp_count = stale_otps.count()
    if otp_count:
        stale_otps.delete()
    return {"appointments": appointments, "otp_challenges": otp_count}


def phone_is_valid(raw):
    return is_valid_phone(raw)


def normalize_mobile(raw):
    return normalize_phone(raw)
