from datetime import datetime, time, timedelta

from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.decorators import admin_required
from accounts.models import ClinicianProfile
from audit import services as audit
from audit.models import AuditEvent
from booking.models import Appointment
from clinics.models import Clinic
from consultations.models import Consultation
from core.jobs import get_jobs
from core.models import JobRun

Status = Appointment.Status
ProfileStatus = ClinicianProfile.Status

JOB_LABELS = {
    "send_audit_digests": "Email audit digests",
    "finalize_stale_sessions": "Auto-close stale clinician sessions",
    "retry_pending_deliveries": "Retry failed PDF deliveries",
    "expire_pending_appointments": "Expire unverified bookings",
    "mark_no_shows": "Mark no-shows",
    "purge_expired_data": "Purge data past retention",
}


def _today_bounds(now):
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(timezone.localdate(now), time.min), tz)
    return start, start + timedelta(days=1)


@admin_required
def dashboard(request):
    now = timezone.now()
    day_start, day_end = _today_bounds(now)

    clinics = list(Clinic.objects.all().order_by("name"))
    for clinic in clinics:
        clinic.approved_count = clinic.clinicians.filter(status=ProfileStatus.APPROVED).count()
        clinic.pending_count = clinic.clinicians.filter(status=ProfileStatus.PENDING).count()
        clinic.today_count = (
            clinic.appointments.filter(scheduled_at__gte=day_start, scheduled_at__lt=day_end)
            .exclude(status=Status.EXPIRED)
            .count()
        )
        clinic.next_digest = clinic.next_digest_due()

    undigested = AuditEvent.objects.filter(digested_at__isnull=True)
    pending_profiles = list(
        ClinicianProfile.objects.filter(status=ProfileStatus.PENDING)
        .select_related("clinic", "user")
        .order_by("created_at")[:5]
    )

    jobs = []
    for job in get_jobs():
        run = JobRun.objects.filter(name=job.name).first()
        if run and run.last_run_at:
            wait = job.retry if run.last_status == JobRun.Status.FAILED else job.interval
            next_due = run.last_run_at + wait
        else:
            next_due = now
        jobs.append(
            {
                "name": job.name,
                "label": JOB_LABELS.get(job.name, job.name),
                "interval_minutes": int(job.interval.total_seconds() // 60),
                "retry_minutes": int(job.retry.total_seconds() // 60),
                "run": run,
                "next_due": next_due,
                "is_due": next_due <= now,
            }
        )

    stats = {
        "clinics": len(clinics),
        "clinics_active": sum(1 for c in clinics if c.is_active),
        "clinicians_approved": ClinicianProfile.objects.filter(status=ProfileStatus.APPROVED).count(),
        "clinicians_pending": ClinicianProfile.objects.filter(status=ProfileStatus.PENDING).count(),
        "appointments_today": Appointment.objects.filter(scheduled_at__gte=day_start, scheduled_at__lt=day_end)
        .exclude(status=Status.EXPIRED)
        .count(),
        "consultations_retained": Consultation.objects.count(),
        "audit_pending": undigested.count(),
    }
    context = {
        "clinics": clinics,
        "pending_profiles": pending_profiles,
        "recent_events": list(undigested.select_related("clinic").order_by("-created_at", "-id")[:8]),
        "jobs": jobs,
        "stats": stats,
        "now": now,
        "audit_interval_minutes": settings.AUDIT_INTERVAL_MINUTES,
    }
    return render(request, "manage/dashboard.html", context)


@admin_required
def audit_log(request):
    clinics = list(Clinic.objects.order_by("name"))
    clinic_id = request.GET.get("clinic") or ""
    qs = AuditEvent.objects.filter(digested_at__isnull=True).select_related("clinic")
    if clinic_id.isdigit():
        qs = qs.filter(clinic_id=int(clinic_id))
    total = qs.count()
    events = list(qs.order_by("-created_at", "-id")[:500])
    context = {
        "events": events,
        "total": total,
        "clinics": clinics,
        "clinic_id": clinic_id,
        "truncated": total > len(events),
        "next": request.get_full_path(),
    }
    return render(request, "manage/audit.html", context)


@admin_required
@require_POST
def audit_send_now(request):
    try:
        summary = audit.run_audit_digests()
        messages.success(
            request,
            f"Audit digests processed ({summary}). Delivered events leave the in-app log immediately "
            f"and are deleted from the database by the next purge run.",
        )
    except audit.AuditDigestError as exc:
        messages.error(
            request,
            f"Some digests could not be delivered and will be retried automatically ({exc}). "
            f"Undelivered events stay in the in-app log.",
        )
    return redirect(f"{reverse('manage:audit')}{('?clinic=' + request.POST.get('clinic')) if (request.POST.get('clinic') or '').isdigit() else ''}")
