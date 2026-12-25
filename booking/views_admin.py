from django.contrib import messages
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from accounts.decorators import admin_required
from audit import services as audit
from audit.models import AuditEvent
from clinics.models import Clinic

from .models import Appointment
from .services import cancel_appointment, send_cancellation_notice


def _safe_next(request, fallback):
    target = request.POST.get("next") or ""
    if target.startswith("/") and not target.startswith("//"):
        return target
    return fallback


@admin_required
def appointment_list(request):
    qs = Appointment.objects.select_related("clinic", "clinician__clinician_profile").order_by(
        "-scheduled_at", "-id"
    )
    clinic_id = request.GET.get("clinic") or ""
    status = request.GET.get("status") or ""
    if clinic_id.isdigit():
        qs = qs.filter(clinic_id=int(clinic_id))
    if status in Appointment.Status.values:
        qs = qs.filter(status=status)

    paginator = Paginator(qs, 40)
    page = paginator.get_page(request.GET.get("page"))
    querystring = request.GET.copy()
    querystring.pop("page", None)

    context = {
        "page": page,
        "total": paginator.count,
        "clinics": Clinic.objects.order_by("name"),
        "clinic_id": clinic_id,
        "status": status,
        "status_choices": Appointment.Status.choices,
        "querystring": querystring.urlencode(),
        "next": request.get_full_path(),
    }
    return render(request, "manage/appointments.html", context)


@admin_required
@require_POST
def appointment_cancel(request, pk):
    appointment = get_object_or_404(Appointment.objects.select_related("clinic", "clinician__clinician_profile"), pk=pk)
    back = _safe_next(request, reverse("manage:appointments"))
    if appointment.status not in (Appointment.Status.PENDING, Appointment.Status.BOOKED):
        messages.error(request, "Only pending or booked appointments can be cancelled.")
        return redirect(back)
    if cancel_appointment(
        appointment,
        by="admin",
        actor_type=AuditEvent.ActorType.ADMIN,
        actor_label=request.user.username,
    ):
        send_cancellation_notice(appointment)
        messages.success(
            request,
            f"Appointment {appointment.reference} cancelled. The patient was notified at {appointment.email} / {appointment.mobile}.",
        )
    else:
        messages.error(request, "The appointment could not be cancelled.")
    return redirect(back)
