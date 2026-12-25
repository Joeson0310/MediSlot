from django.conf import settings
from django.utils import timezone


def site(request):
    """Template helpers available everywhere (branding, retention window,
    current clinician session, and admin navigation counters)."""
    context = {
        "PLATFORM_NAME": settings.PLATFORM_NAME,
        "DATA_RETENTION_HOURS": settings.DATA_RETENTION_HOURS,
        "current_clinician_session": getattr(request, "clinician_session", None),
        "current_clinician_profile": getattr(request, "clinician_profile", None),
        "DEV_OUTBOX_VIEW": settings.DEV_OUTBOX_VIEW,
        "SHIFT_TIMEOUT_HOURS": settings.SHIFT_TIMEOUT_HOURS,
        "AUDIT_INTERVAL_MINUTES": settings.AUDIT_INTERVAL_MINUTES,
        "OTP_TTL_MINUTES": settings.OTP_TTL_MINUTES,
        "now": timezone.now(),
        "pending_clinician_count": 0,
        "pending_audit_count": 0,
    }
    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated and getattr(user, "is_admin", False):
        from accounts.models import ClinicianProfile
        from audit.models import AuditEvent

        context["pending_clinician_count"] = ClinicianProfile.objects.filter(
            status=ClinicianProfile.Status.PENDING
        ).count()
        context["pending_audit_count"] = AuditEvent.objects.filter(digested_at__isnull=True).count()
    return context
