from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from accounts.decorators import admin_required
from accounts.models import ClinicianProfile
from audit import services as audit
from audit.models import AuditEvent

from .forms import ClinicForm
from .models import DEFAULT_WORKING_DAYS, Clinic


@admin_required
def clinic_list(request):
    clinics = list(Clinic.objects.all().order_by("name"))
    for clinic in clinics:
        clinic.approved_count = clinic.clinicians.filter(status=ClinicianProfile.Status.APPROVED).count()
        clinic.pending_count = clinic.clinicians.filter(status=ClinicianProfile.Status.PENDING).count()
        clinic.next_digest = clinic.next_digest_due()
    return render(request, "manage/clinics.html", {"clinics": clinics, "now": timezone.now()})


@admin_required
def clinic_create(request):
    initial = {
        "working_days": [str(day) for day in DEFAULT_WORKING_DAYS],
        "slot_minutes": 20,
        "max_advance_days": 14,
        "opening_time": "09:00",
        "closing_time": "17:00",
        "is_active": True,
    }
    form = ClinicForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        clinic = form.save()
        audit.log_event(
            clinic=clinic,
            actor_type=AuditEvent.ActorType.ADMIN,
            actor_label=request.user.username,
            action="clinic.created",
            description=f"Clinic '{clinic.name}' created ({clinic.hours_display}, {clinic.slot_minutes}-minute slots, {clinic.working_days_display})",
            target_reference=f"clinic:{clinic.pk}",
        )
        messages.success(
            request,
            f"Clinic '{clinic.name}' created. Clinicians can now register for it and patients can book appointments.",
        )
        return redirect("manage:clinics")
    return render(request, "manage/clinic_form.html", {"form": form, "clinic": None})


@admin_required
def clinic_edit(request, pk):
    clinic = get_object_or_404(Clinic, pk=pk)
    before = f"{clinic.hours_display}, {clinic.slot_minutes}-minute slots, {clinic.working_days_display}, max {clinic.max_advance_days} days ahead"
    form = ClinicForm(request.POST or None, instance=clinic)
    if request.method == "POST" and form.is_valid():
        clinic = form.save()
        audit.log_event(
            clinic=clinic,
            actor_type=AuditEvent.ActorType.ADMIN,
            actor_label=request.user.username,
            action="clinic.updated",
            description=f"Clinic '{clinic.name}' updated ({clinic.hours_display}, {clinic.slot_minutes}-minute slots, {clinic.working_days_display}, {'active' if clinic.is_active else 'inactive'})",
            target_reference=f"clinic:{clinic.pk}",
        )
        messages.success(request, f"Clinic '{clinic.name}' updated. (Previously: {before}.)")
        return redirect("manage:clinics")
    return render(request, "manage/clinic_form.html", {"form": form, "clinic": clinic})
