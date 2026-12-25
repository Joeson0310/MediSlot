from functools import wraps

from django.contrib import messages
from django.contrib.auth import logout
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect


def admin_required(view):
    """Allow only signed-in administrators."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            messages.info(request, "Please sign in to continue.")
            return redirect("accounts:login")
        if not request.user.is_admin:
            raise PermissionDenied("Administrator access is required.")
        return view(request, *args, **kwargs)

    return wrapper


def clinician_required(view):
    """Allow only approved, active clinicians with an open login session.

    If the shift was already finalised (logout, timeout, suspension) the user
    is signed out so no work can be recorded outside a session.
    """

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        from consultations.models import ClinicianSession

        from .models import ClinicianProfile, User

        if not request.user.is_authenticated:
            messages.info(request, "Please sign in to continue.")
            return redirect("accounts:login")

        profile = getattr(request.user, "clinician_profile", None)
        if (
            request.user.role != User.Role.CLINICIAN
            or request.user.is_admin
            or profile is None
            or profile.status != ClinicianProfile.Status.APPROVED
            or not request.user.is_active
        ):
            logout(request)
            messages.error(request, "Your clinician account is not active. Please contact the administrator.")
            return redirect("accounts:login")

        session_id = request.session.get("clinician_session_id")
        session = None
        if session_id:
            session = (
                ClinicianSession.objects.select_related("clinic")
                .filter(pk=session_id, clinician=request.user, ended_at__isnull=True)
                .first()
            )
        if session is None:
            logout(request)
            messages.info(request, "Your shift was closed. Sign in again to start a new session.")
            return redirect("accounts:login")

        request.clinician_session = session
        request.clinician_profile = profile
        return view(request, *args, **kwargs)

    return wrapper
