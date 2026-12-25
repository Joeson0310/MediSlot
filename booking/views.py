import logging
from datetime import date, datetime, time, timedelta, timezone as dt_timezone

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.models import ClinicianProfile
from audit import services as audit
from audit.models import AuditEvent
from clinics.models import Clinic
from core.ratelimit import client_ip, hit
from core.sms import mask_email
from core.tokens import make_token, read_token

from .forms import BookingForm, VerifyOtpForm
from .models import Appointment, OtpChallenge
from .services import (
    SlotTaken,
    availability_calendar,
    cancel_appointment,
    clinic_next_available,
    confirm_booking,
    expire_appointment,
    fmt_local,
    fmt_time,
    generate_reference,
    masked_destination,
    next_available_for_clinician,
    request_resend,
    send_booking_confirmation,
    send_cancellation_notice,
    send_otp,
    taken_slots,
    verify_otp,
)

logger = logging.getLogger("clinicbook.booking")

APPROVED = ClinicianProfile.Status.APPROVED
EMAIL = OtpChallenge.Channel.EMAIL


def _active_clinician_or_404(clinic, clinician_id):
    return get_object_or_404(
        ClinicianProfile.objects.select_related("user", "clinic"),
        user_id=clinician_id,
        clinic=clinic,
        status=APPROVED,
        user__is_active=True,
    )


def clinic_list(request):
    clinics = list(Clinic.objects.filter(is_active=True).order_by("name"))
    for clinic in clinics:
        clinic.next_available = clinic_next_available(clinic)
        clinic.approved_count = clinic.clinicians.filter(status=APPROVED, user__is_active=True).count()
    return render(request, "booking/clinic_list.html", {"clinics": clinics})


def clinic_detail(request, slug):
    clinic = get_object_or_404(Clinic, slug=slug, is_active=True)
    now = timezone.now()
    clinicians = list(
        clinic.clinicians.filter(status=APPROVED, user__is_active=True)
        .select_related("user")
        .order_by("full_name")
    )
    for clinician in clinicians:
        clinician.next_available = next_available_for_clinician(clinic, clinician.user_id, now)
    return render(request, "booking/clinic_detail.html", {"clinic": clinic, "clinicians": clinicians})


def book_slot(request, slug, clinician_id):
    clinic = get_object_or_404(Clinic, slug=slug, is_active=True)
    profile = _active_clinician_or_404(clinic, clinician_id)
    now = timezone.now()

    calendar = availability_calendar(clinic, profile.user_id, now, limit=min(clinic.max_advance_days, 14))
    date_map = {entry["date"]: entry for entry in calendar}

    raw_date = request.POST.get("date") or request.GET.get("date")
    selected = None
    if raw_date:
        try:
            selected = date.fromisoformat(raw_date)
        except ValueError:
            selected = None
    if selected not in date_map:
        selected = next((entry["date"] for entry in calendar if entry["slots"]), calendar[0]["date"])

    slots = date_map[selected]["slots"]
    slot_choices = [(slot.isoformat(), fmt_time(slot)) for slot in slots]

    if request.method == "POST":
        ip = client_ip(request)
        if not hit(f"book:{ip}", 12, 3600):
            messages.error(request, "Too many booking attempts from this device. Please try again in a while.")
            return redirect(f"{reverse('booking:book_slot', args=[clinic.slug, profile.user_id])}?date={selected.isoformat()}")

        form = BookingForm(request.POST, slot_choices=slot_choices)
        if form.is_valid():
            data = form.cleaned_data
            slot_dt = data["slot"]
            slot_day = timezone.localdate(slot_dt)
            # Re-check availability right before creating the pending booking.
            if slot_dt in taken_slots(profile.user_id, slot_day, timezone.now()):
                form.add_error("slot", "That slot was just booked by someone else. Please choose another slot.")
            else:
                with transaction.atomic():
                    appointment = Appointment.objects.create(
                        reference=generate_reference(),
                        clinic=clinic,
                        clinician=profile.user,
                        patient_name=data["patient_name"],
                        mobile=data["mobile"],
                        email=data["email"],
                        age=data["age"],
                        gender=data["gender"],
                        reason=data["reason"],
                        scheduled_at=slot_dt,
                        status=Appointment.Status.PENDING,
                    )
                email_ok, _ = send_otp(appointment, EMAIL)
                if not email_ok:
                    messages.warning(
                        request,
                        f"We couldn't send the email code to {mask_email(appointment.email)}. "
                        f"Use \u201cResend email code\u201d on the next screen.",
                    )
                else:
                    messages.info(
                        request,
                        "We've sent a 6-digit verification code to your email. "
                        "Enter it to confirm your appointment.",
                    )
                return redirect("booking:verify_otp", reference=appointment.reference)
    else:
        form = BookingForm(slot_choices=slot_choices)

    calendar_view = [
        {
            "date": entry["date"],
            "is_today": entry["is_today"],
            "has_slots": bool(entry["slots"]),
            "count": len(entry["slots"]),
            "selected": entry["date"] == selected,
        }
        for entry in calendar
    ]
    context = {
        "clinic": clinic,
        "clinician": profile,
        "calendar": calendar_view,
        "selected_date": selected,
        "slots": slots,
        "form": form,
        "is_working_day": clinic.is_working_day(selected),
        "hold_minutes": settings.PENDING_HOLD_MINUTES,
    }
    return render(request, "booking/book_slot.html", context)


def _verify_context(appointment, form):
    now = timezone.now()
    hold_expires = appointment.created_at + timedelta(minutes=settings.PENDING_HOLD_MINUTES)
    return {
        "appointment": appointment,
        "form": form,
        "email_verified": appointment.email_verified,
        "masked_email": mask_email(appointment.email),
        "expires_in_seconds": max(0, int((hold_expires - now).total_seconds())),
        "otp_valid_minutes": settings.OTP_TTL_MINUTES,
        "cooldown": settings.OTP_RESEND_COOLDOWN_SECONDS,
    }


def _expire_if_hold_passed(appointment, now):
    if appointment.status == Appointment.Status.PENDING and appointment.created_at < now - timedelta(
        minutes=settings.PENDING_HOLD_MINUTES
    ):
        return expire_appointment(appointment, now)
    return appointment


def verify_otp_view(request, reference):
    appointment = get_object_or_404(
        Appointment.objects.select_related("clinic", "clinician__clinician_profile"), reference=reference
    )
    if appointment.status == Appointment.Status.BOOKED:
        return redirect("booking:booking_confirmed", reference=reference)

    now = timezone.now()
    appointment = _expire_if_hold_passed(appointment, now)
    if appointment.status != Appointment.Status.PENDING:
        return render(request, "booking/verify_unavailable.html", {"appointment": appointment})

    form = VerifyOtpForm(request.POST or None)

    if request.method == "POST":
        if not hit(f"otp-verify-ip:{client_ip(request)}", 60, 900):
            messages.error(request, "Too many verification attempts. Please wait a few minutes and try again.")
            return render(request, "booking/verify_otp.html", _verify_context(appointment, form), status=429)

        if not appointment.email_verified:
            field = f"{EMAIL}_code"
            code = (request.POST.get(field) or "").strip()
            if not code:
                form.add_error(field, f"Enter the code sent to {masked_destination(appointment, EMAIL)}.")
            else:
                ok, error = verify_otp(appointment, EMAIL, code)
                if ok:
                    appointment.email_verified_at = timezone.now()
                    appointment.save(update_fields=["email_verified_at"])
                else:
                    form.add_error(field, error)

        if appointment.fully_verified:
            try:
                appointment = confirm_booking(appointment)
            except SlotTaken:
                cancel_appointment(
                    appointment,
                    by="system",
                    actor_type=AuditEvent.ActorType.SYSTEM,
                    actor_label="System",
                )
                messages.error(
                    request,
                    "Sorry — that time slot was taken while you were verifying your code. Please choose another slot.",
                )
                return redirect("booking:clinic_detail", slug=appointment.clinic.slug)

            audit.log_event(
                clinic=appointment.clinic,
                actor_type=AuditEvent.ActorType.PATIENT,
                actor_label=appointment.patient_name,
                action="appointment.booked",
                description=(
                    f"Appointment {appointment.reference} booked with {appointment.clinician_name} "
                    f"for {fmt_local(appointment.scheduled_at)} (email OTP verified)"
                ),
                target_reference=appointment.reference,
            )
            email_ok, _sms_ok = send_booking_confirmation(appointment)
            if not email_ok:
                messages.warning(
                    request,
                    "Your appointment is confirmed, but the confirmation email could not be sent. "
                    "Please save your booking reference.",
                )
            else:
                messages.success(request, "Email verified — your appointment is confirmed!")
            return redirect("booking:booking_confirmed", reference=appointment.reference)

    return render(request, "booking/verify_otp.html", _verify_context(appointment, form))


@require_POST
def resend_otp_view(request, reference, channel):
    if channel != EMAIL:
        raise Http404
    appointment = get_object_or_404(Appointment.objects.select_related("clinic"), reference=reference)
    if appointment.status == Appointment.Status.BOOKED:
        return redirect("booking:booking_confirmed", reference=reference)

    now = timezone.now()
    appointment = _expire_if_hold_passed(appointment, now)
    if appointment.status != Appointment.Status.PENDING:
        messages.error(request, "This booking attempt has expired. Please start a new booking.")
        return redirect("booking:verify_otp", reference=reference)

    if not hit(f"otp-resend-ip:{client_ip(request)}", 30, 3600):
        messages.error(request, "Too many code requests. Please try again later.")
        return redirect("booking:verify_otp", reference=reference)

    ok, message = request_resend(appointment, channel)
    (messages.success if ok else messages.error)(request, message)
    return redirect("booking:verify_otp", reference=reference)


def booking_confirmed(request, reference):
    appointment = get_object_or_404(
        Appointment.objects.select_related("clinic", "clinician__clinician_profile"), reference=reference
    )
    if appointment.status == Appointment.Status.PENDING:
        return redirect("booking:verify_otp", reference=reference)

    cancel_url = None
    if appointment.can_cancel:
        token = make_token("cancel_booking", appointment_id=appointment.pk, reference=appointment.reference)
        cancel_url = f"{reverse('booking:cancel_booking', args=[appointment.reference])}?token={token}"

    calendar_url = None
    if appointment.status in (Appointment.Status.BOOKED, Appointment.Status.CHECKED_IN):
        calendar_url = reverse("booking:booking_calendar", args=[appointment.reference])

    consultation_link = None
    consultation = getattr(appointment, "consultation", None) if appointment.status == Appointment.Status.COMPLETED else None
    if consultation is not None and consultation.patient_pdf_sent_at is not None:
        token = make_token("consultation_pdf", consultation_id=consultation.pk)
        consultation_link = f"{reverse('records:patient_consultation_pdf', args=[consultation.pk])}?token={token}"

    context = {
        "appointment": appointment,
        "cancel_url": cancel_url,
        "calendar_url": calendar_url,
        "consultation": consultation,
        "consultation_link": consultation_link,
        "retention_hours": settings.DATA_RETENTION_HOURS,
    }
    return render(request, "booking/confirmed.html", context)


def _ics_escape(value):
    return (
        (value or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def booking_calendar(request, reference):
    appointment = get_object_or_404(
        Appointment.objects.select_related("clinic", "clinician__clinician_profile"), reference=reference
    )
    if appointment.status not in (Appointment.Status.BOOKED, Appointment.Status.CHECKED_IN):
        raise Http404

    def stamp(dt):
        return dt.astimezone(dt_timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    start = appointment.scheduled_at
    end = start + timedelta(minutes=appointment.clinic.slot_minutes)
    location = appointment.clinic.card_address or appointment.clinic.name
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//MediSlot//Appointment//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{appointment.reference}@medislot.local",
        f"DTSTAMP:{stamp(timezone.now())}",
        f"DTSTART:{stamp(start)}",
        f"DTEND:{stamp(end)}",
        f"SUMMARY:{_ics_escape('Appointment with ' + appointment.clinician_name + ' — ' + appointment.clinic.name)}",
        f"LOCATION:{_ics_escape(location)}",
        f"DESCRIPTION:{_ics_escape('Booking reference: ' + appointment.reference + '. Please arrive 10 minutes early.')}",
        "END:VEVENT",
        "END:VCALENDAR",
        "",
    ]
    response = HttpResponse("\r\n".join(lines), content_type="text/calendar; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="appointment-{appointment.reference}.ics"'
    return response


def cancel_booking(request, reference):
    appointment = get_object_or_404(
        Appointment.objects.select_related("clinic", "clinician__clinician_profile"), reference=reference
    )
    token = request.POST.get("token") or request.GET.get("token") or ""
    payload = read_token("cancel_booking", token)
    valid = bool(payload) and payload.get("appointment_id") == appointment.pk and payload.get("reference") == appointment.reference
    if not valid:
        return render(
            request,
            "booking/cancel_booking.html",
            {"appointment": appointment, "invalid_token": True, "can_cancel": False},
            status=403,
        )

    if request.method == "POST":
        appointment = Appointment.objects.select_related("clinic", "clinician__clinician_profile").get(pk=appointment.pk)
        if appointment.status == Appointment.Status.BOOKED and appointment.can_cancel:
            cancelled = cancel_appointment(
                appointment,
                by="patient",
                actor_type=AuditEvent.ActorType.PATIENT,
                actor_label=appointment.patient_name,
            )
            if cancelled:
                send_cancellation_notice(appointment)
                messages.success(
                    request,
                    f"Appointment {appointment.reference} has been cancelled. "
                    f"A cancellation confirmation has been sent to {appointment.email}.",
                )
            else:
                messages.warning(request, "This appointment could not be cancelled. Please contact the clinic.")
        else:
            messages.warning(
                request, "This appointment can no longer be cancelled online. Please contact the clinic for help."
            )
        return redirect("booking:booking_confirmed", reference=appointment.reference)

    return render(
        request,
        "booking/cancel_booking.html",
        {
            "appointment": appointment,
            "token": token,
            "invalid_token": False,
            "can_cancel": appointment.status == Appointment.Status.BOOKED and appointment.can_cancel,
        },
    )
