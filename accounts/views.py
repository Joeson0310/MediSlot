import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from audit import services as audit
from audit.models import AuditEvent
from consultations.models import ClinicianSession
from consultations.services import finalize_session, start_session
from core.mail import DeliveryError, send_email
from core.ratelimit import blocked, clear, client_ip, hit
from core.tokens import make_token

from .forms import ClinicianRegistrationForm, LoginForm
from .models import ClinicianProfile, User

logger = logging.getLogger("clinicbook.accounts")

LOGIN_MAX_FAILURES = 8
LOGIN_LOCKOUT_SECONDS = 15 * 60
REGISTER_LIMIT_PER_HOUR = 5


def _home_for(user):
    return "manage:dashboard" if user.is_admin else "clinician:dashboard"


def login_view(request):
    if request.user.is_authenticated:
        return redirect(_home_for(request.user))

    form = LoginForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        login_id = form.cleaned_data["login_id"]
        password = form.cleaned_data["password"]
        ip = client_ip(request)
        throttle_key = f"login:{ip}:{login_id}"

        if blocked(throttle_key, LOGIN_MAX_FAILURES, LOGIN_LOCKOUT_SECONDS):
            messages.error(request, "Too many failed sign-in attempts. Please wait 15 minutes and try again.")
            return render(request, "accounts/login.html", {"form": form}, status=429)

        user = authenticate(request, username=login_id, password=password)
        if user is None:
            # A deactivated clinician may still carry an old session cookie.
            # Drop it so a suspended/rejected account never stays signed in.
            if request.session.get("_auth_user_id"):
                logout(request)
            allowed = hit(throttle_key, LOGIN_MAX_FAILURES, LOGIN_LOCKOUT_SECONDS)
            candidate = User.objects.filter(username__iexact=login_id).first()
            profile = getattr(candidate, "clinician_profile", None) if candidate else None
            if (
                candidate
                and candidate.role == User.Role.CLINICIAN
                and candidate.check_password(password)
                and profile is not None
                and profile.status == ClinicianProfile.Status.PENDING
            ):
                messages.error(request, "Your registration is still awaiting administrator approval.")
            elif (
                candidate
                and profile is not None
                and candidate.check_password(password)
                and profile.status == ClinicianProfile.Status.REJECTED
            ):
                messages.error(request, "Your registration was not approved. Please contact the clinic administrator.")
            elif (
                candidate
                and profile is not None
                and candidate.check_password(password)
                and profile.status == ClinicianProfile.Status.SUSPENDED
            ):
                messages.error(request, "Your account has been suspended. Please contact the clinic administrator.")
            elif not allowed:
                messages.error(request, "Too many failed sign-in attempts. Please wait 15 minutes and try again.")
            else:
                messages.error(request, "Invalid login ID or password.")
            return render(request, "accounts/login.html", {"form": form})

        if user.is_admin:
            login(request, user)
            clear(throttle_key)
            audit.log_event(
                clinic=None,
                actor_type=AuditEvent.ActorType.ADMIN,
                actor_label=user.username,
                action="admin.login",
                description=f"Administrator {user.username} signed in",
            )
            messages.success(request, f"Welcome back, {user.display_name}.")
            return redirect("manage:dashboard")

        profile = getattr(user, "clinician_profile", None)
        if profile is None or profile.status != ClinicianProfile.Status.APPROVED:
            messages.error(request, "Your clinician account is not active. Please contact the administrator.")
            return render(request, "accounts/login.html", {"form": form})

        login(request, user)
        session = start_session(user, profile, ip=ip, user_agent=request.META.get("HTTP_USER_AGENT", "")[:200])
        request.session["clinician_session_id"] = session.pk
        clear(throttle_key)
        started = timezone.localtime(session.login_at).strftime("%I:%M %p").lstrip("0")
        messages.success(
            request,
            f"Welcome, {profile.full_name}. Your session started at {started}. "
            f"Your session report will be emailed to you when you end your shift.",
        )
        return redirect("clinician:dashboard")

    return render(request, "accounts/login.html", {"form": form})


@require_POST
def logout_view(request):
    """Sign out. For clinicians this ends the shift, generates and emails the
    session report, and redirects to a page holding a short-lived download link."""
    if not request.user.is_authenticated:
        return redirect("core:home")
    user = request.user

    if user.role == User.Role.CLINICIAN and not user.is_admin:
        session_id = request.session.get("clinician_session_id")
        session = None
        if session_id:
            session = ClinicianSession.objects.filter(pk=session_id, clinician=user).first()
        if session is None:
            session = (
                ClinicianSession.objects.filter(clinician=user, ended_at__isnull=True).order_by("-login_at").first()
            )
        if session is not None and session.ended_at is None:
            session = finalize_session(session, ClinicianSession.EndReason.LOGOUT)
        logout(request)
        if session is not None:
            token = make_token("session_report", session_id=session.pk)
            return redirect(f"{reverse('records:session_closed', args=[session.pk])}?token={token}")
        messages.info(request, "You have been signed out.")
        return redirect("accounts:login")

    audit.log_event(
        clinic=None,
        actor_type=AuditEvent.ActorType.ADMIN,
        actor_label=user.username,
        action="admin.logout",
        description=f"Administrator {user.username} signed out",
    )
    logout(request)
    messages.info(request, "You have been signed out.")
    return redirect("accounts:login")


def _notify_applicant(email, subject, lines):
    try:
        send_email(to=email, subject=subject, text_body="\n".join(lines))
    except DeliveryError as exc:
        logger.warning("Could not email applicant %s: %s", email, exc)


def clinician_register(request):
    """Public registration for clinicians. Creates an inactive account that an
    administrator must approve before it can sign in."""
    if request.user.is_authenticated:
        return redirect("core:home")

    form = ClinicianRegistrationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        ip = client_ip(request)
        if not hit(f"register:{ip}", REGISTER_LIMIT_PER_HOUR, 3600):
            messages.error(request, "Too many registration attempts from this device. Please try again later.")
            return render(request, "accounts/register.html", {"form": form}, status=429)

        data = form.cleaned_data
        try:
            with transaction.atomic():
                user = User(
                    username=data["login_id"],
                    email=data["email"],
                    first_name=data["full_name"],
                    role=User.Role.CLINICIAN,
                    is_active=False,
                )
                user.set_password(data["password1"])
                user.save()
                profile = ClinicianProfile.objects.create(
                    user=user,
                    clinic=data["clinic"],
                    full_name=data["full_name"],
                    specialization=data["specialization"],
                    phone=data["phone"],
                    email=data["email"],
                    status=ClinicianProfile.Status.PENDING,
                )
                audit.log_event(
                    clinic=data["clinic"],
                    actor_type=AuditEvent.ActorType.CLINICIAN,
                    actor_label=f"{data['full_name']} ({user.username})",
                    action="clinician.registered",
                    description=(
                        f"New clinician registration: {data['full_name']} (login ID {user.username}) "
                        f"requested to join {data['clinic'].name}"
                    ),
                    target_reference=f"clinician:{profile.pk}",
                )
        except IntegrityError:
            form.add_error("login_id", "That login ID was just taken. Please choose another.")
            return render(request, "accounts/register.html", {"form": form})

        _notify_applicant(
            data["email"],
            f"Registration received — {data['clinic'].name}",
            [
                f"Hello {data['full_name']},",
                "",
                f"Thank you for registering with {data['clinic'].name} on {settings.PLATFORM_NAME}.",
                f"Your chosen login ID is: {user.username}",
                "",
                "Your account is not active yet. The clinic administrator must approve your registration first.",
                "You will receive another email as soon as a decision is made.",
                "",
                f"— {settings.PLATFORM_NAME}",
            ],
        )
        return render(
            request,
            "accounts/register_done.html",
            {"profile": profile, "clinic": data["clinic"], "login_id": user.username},
        )

    return render(request, "accounts/register.html", {"form": form})
