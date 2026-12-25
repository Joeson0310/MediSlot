import logging
from datetime import datetime, time, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.decorators import clinician_required
from booking.models import Appointment
from core.pdf import build_consultation_pdf, build_session_pdf
from core.tokens import make_token, read_token

from .forms import ConsultationForm
from .models import ClinicianSession, Consultation
from .services import (
    check_in_appointment,
    create_consultation,
    deliver_patient_pdf,
    finalize_session,
)

logger = logging.getLogger("clinicbook.consultations")

Status = Appointment.Status


# ---------------------------------------------------------------------------
# Clinician portal (login + active session required)
# ---------------------------------------------------------------------------
def _consultation_download_url(consultation):
    token = make_token("consultation_pdf", consultation_id=consultation.pk)
    return f"{reverse('records:patient_consultation_pdf', args=[consultation.pk])}?token={token}"


@clinician_required
def dashboard(request):
    session = request.clinician_session
    profile = request.clinician_profile
    now = timezone.now()
    today = timezone.localdate(now)
    tz = timezone.get_current_timezone()
    day_start = timezone.make_aware(datetime.combine(today, time.min), tz)
    day_end = day_start + timedelta(days=1)

    todays = list(
        Appointment.objects.filter(
            clinician=request.user, scheduled_at__gte=day_start, scheduled_at__lt=day_end
        )
        .exclude(status__in=[Status.EXPIRED, Status.PENDING])
        .select_related("clinic")
        .order_by("scheduled_at")
    )
    waiting = [appt for appt in todays if appt.status == Status.CHECKED_IN]
    upcoming = list(
        Appointment.objects.filter(clinician=request.user, scheduled_at__gte=day_end, status=Status.BOOKED)
        .select_related("clinic")
        .order_by("scheduled_at")[:8]
    )
    session_consultations = list(
        Consultation.objects.filter(session=session)
        .select_related("appointment")
        .order_by("-created_at", "-id")
    )
    session_actions = list(session.actions.order_by("-created_at", "-id")[:12])

    counts = {
        "total": len(todays),
        "booked": sum(1 for a in todays if a.status == Status.BOOKED),
        "waiting": len(waiting),
        "completed": sum(1 for a in todays if a.status == Status.COMPLETED),
        "cancelled": sum(1 for a in todays if a.status == Status.CANCELLED),
        "no_show": sum(1 for a in todays if a.status == Status.NO_SHOW),
    }
    context = {
        "session": session,
        "profile": profile,
        "today": today,
        "todays": todays,
        "waiting": waiting,
        "upcoming": upcoming,
        "counts": counts,
        "session_consultations": session_consultations,
        "session_actions": session_actions,
        "retention_hours": settings.DATA_RETENTION_HOURS,
        "shift_timeout_hours": settings.SHIFT_TIMEOUT_HOURS,
    }
    return render(request, "consultations/dashboard.html", context)


@clinician_required
@require_POST
def check_in(request, pk):
    appointment = get_object_or_404(
        Appointment.objects.select_related("clinic"), pk=pk, clinician=request.user
    )
    try:
        check_in_appointment(appointment, request.clinician_session)
        messages.success(request, f"{appointment.patient_name} is checked in. Open the consultation when you are ready.")
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect("clinician:dashboard")


@clinician_required
def consult(request, pk):
    appointment = get_object_or_404(
        Appointment.objects.select_related("clinic", "clinician__clinician_profile"),
        pk=pk,
        clinician=request.user,
    )

    if appointment.status == Status.COMPLETED:
        consultation = getattr(appointment, "consultation", None)
        if consultation is not None:
            return redirect("clinician:consultation_detail", pk=consultation.pk)
        messages.info(request, "This appointment has already been completed.")
        return redirect("clinician:dashboard")

    if appointment.status != Status.CHECKED_IN:
        messages.warning(request, "Please check the patient in before starting the consultation.")
        return redirect("clinician:dashboard")

    if request.method == "POST":
        form = ConsultationForm(request.POST)
        if form.is_valid():
            try:
                consultation = create_consultation(
                    appointment,
                    request.clinician_session,
                    form.cleaned_data["prescription"],
                    form.cleaned_data["advice"],
                    form.cleaned_data["notes"],
                )
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect("clinician:dashboard")

            delivered = deliver_patient_pdf(consultation)
            appointment.refresh_from_db()
            if delivered:
                messages.success(
                    request,
                    f"Consultation saved and emailed to {appointment.patient_name} at {appointment.email}. "
                    f"An SMS with a download link was also sent to {appointment.mobile}.",
                )
            else:
                messages.warning(
                    request,
                    "Consultation saved, but the patient's copy could not be emailed right now. "
                    "It will be retried automatically. You can download the copy below in the meantime.",
                )
            context = {
                "appointment": appointment,
                "consultation": consultation,
                "delivered": delivered,
                "download_url": _consultation_download_url(consultation),
            }
            return render(request, "consultations/consult_saved.html", context)
    else:
        form = ConsultationForm()

    return render(request, "consultations/consult.html", {"appointment": appointment, "form": form})


@clinician_required
def consultation_detail(request, pk):
    consultation = get_object_or_404(
        Consultation.objects.select_related(
            "appointment__clinic", "appointment__clinician__clinician_profile", "session"
        ),
        pk=pk,
        clinician=request.user,
    )
    context = {
        "consultation": consultation,
        "appointment": consultation.appointment,
        "download_url": _consultation_download_url(consultation),
    }
    return render(request, "consultations/consultation_detail.html", context)


@clinician_required
@require_POST
def end_shift(request):
    """End the shift early (same effect as signing out): generate and email
    the session report, sign out, and show a page with a download link."""
    session = finalize_session(request.clinician_session, ClinicianSession.EndReason.LOGOUT)
    logout(request)
    token = make_token("session_report", session_id=session.pk)
    return redirect(f"{reverse('records:session_closed', args=[session.pk])}?token={token}")


# ---------------------------------------------------------------------------
# Public, token-protected record downloads (no login — patients have none)
# ---------------------------------------------------------------------------
def _pdf_response(pdf_bytes, filename, download=False):
    disposition = "attachment" if download else "inline"
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'{disposition}; filename="{filename}"'
    response["Cache-Control"] = "private, no-store"
    return response


def _problem(request, title, detail, status):
    return render(request, "records/link_problem.html", {"title": title, "detail": detail}, status=status)


def _retention_note():
    return (
        f"For privacy, consultation records, session reports and their download links are kept for "
        f"{settings.DATA_RETENTION_HOURS} hours from the consultation or end of the shift. "
        f"The PDF emailed to you is the permanent copy."
    )


def patient_consultation_pdf(request, pk):
    max_age = settings.DATA_RETENTION_HOURS * 3600
    payload = read_token("consultation_pdf", request.GET.get("token"), max_age=max_age)
    if not payload or payload.get("consultation_id") != pk:
        return _problem(
            request,
            "This download link is invalid or has expired",
            _retention_note(),
            403,
        )

    consultation = (
        Consultation.objects.filter(pk=pk)
        .select_related(
            "appointment__clinic",
            "appointment__clinician__clinician_profile",
            "clinician__clinician_profile",
        )
        .first()
    )
    if consultation is None:
        return _problem(
            request,
            "This consultation record is no longer stored on the web",
            _retention_note(),
            404,
        )

    pdf = build_consultation_pdf(consultation)
    filename = f"consultation-{consultation.appointment.reference}.pdf"
    return _pdf_response(pdf, filename, download=request.GET.get("download") == "1")


def _session_from_token(request, pk):
    max_age = settings.DATA_RETENTION_HOURS * 3600
    payload = read_token("session_report", request.GET.get("token"), max_age=max_age)
    if not payload or payload.get("session_id") != pk:
        return None, _problem(request, "This session link is invalid or has expired", _retention_note(), 403)
    session = (
        ClinicianSession.objects.filter(pk=pk)
        .select_related("clinic", "clinician__clinician_profile")
        .first()
    )
    if session is None:
        return None, _problem(
            request,
            "This session report is no longer stored on the web",
            _retention_note(),
            404,
        )
    return session, None


def session_closed(request, pk):
    """Landing page shown after a clinician ends their shift."""
    session, problem = _session_from_token(request, pk)
    if problem is not None:
        return problem
    token = request.GET.get("token", "")
    download_url = f"{reverse('records:session_report_pdf', args=[session.pk])}?token={token}"
    context = {
        "session": session,
        "profile": session.clinician.clinician_profile,
        "download_url": download_url,
        "consultation_count": session.consultations.count(),
        "action_count": session.actions.count(),
        "retention_hours": settings.DATA_RETENTION_HOURS,
    }
    return render(request, "records/session_closed.html", context)


def session_report_pdf(request, pk):
    session, problem = _session_from_token(request, pk)
    if problem is not None:
        return problem
    pdf = build_session_pdf(session)
    filename = f"session-report-{session.pk}.pdf"
    return _pdf_response(pdf, filename, download=request.GET.get("download") == "1")
