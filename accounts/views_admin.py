import logging

from django.conf import settings
from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, IntegerField, Value, When
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from audit import services as audit
from audit.models import AuditEvent
from consultations.models import ClinicianSession
from consultations.services import finalize_session
from core.mail import DeliveryError, send_email

from .decorators import admin_required
from .forms import ClinicianRegistrationForm
from .models import ClinicianProfile, User

logger = logging.getLogger("clinicbook.accounts")

Status = ClinicianProfile.Status


def _notify(profile, subject, lines):
    try:
        send_email(to=profile.email, subject=subject, text_body="\n".join(lines))
        return True
    except DeliveryError as exc:
        logger.warning("Could not email clinician %s: %s", profile.email, exc)
        return False


def _safe_next(request, fallback):
    target = request.POST.get("next") or request.GET.get("next") or ""
    if target.startswith("/") and not target.startswith("//"):
        return target
    return fallback


@admin_required
def clinician_list(request):
    status = (request.GET.get("status") or "").strip()
    clinic_id = request.GET.get("clinic") or ""

    base = ClinicianProfile.objects.select_related("user", "clinic")
    counts = {row["status"]: row["n"] for row in base.values("status").annotate(n=Count("id"))}

    qs = base.annotate(
        status_order=Case(
            When(status=Status.PENDING, then=Value(0)),
            When(status=Status.SUSPENDED, then=Value(1)),
            default=Value(2),
            output_field=IntegerField(),
        )
    ).order_by("status_order", "-created_at")
    if status in Status.values:
        qs = qs.filter(status=status)
    if clinic_id.isdigit():
        qs = qs.filter(clinic_id=int(clinic_id))

    total = sum(counts.values())
    tabs = [{"value": "", "label": "All", "count": total, "active": status == ""}]
    for value, label in Status.choices:
        tabs.append(
            {
                "value": value,
                "label": label,
                "count": counts.get(value, 0),
                "active": status == value,
            }
        )

    from clinics.models import Clinic

    context = {
        "profiles": qs,
        "counts": counts,
        "tabs": tabs,
        "total": total,
        "status": status,
        "clinic_id": clinic_id,
        "status_choices": Status.choices,
        "clinics": Clinic.objects.order_by("name"),
        "next": request.get_full_path(),
    }
    return render(request, "manage/clinicians.html", context)


@admin_required
def clinician_create(request):
    form = ClinicianRegistrationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            with transaction.atomic():
                user = User(
                    username=data["login_id"],
                    email=data["email"],
                    first_name=data["full_name"],
                    role=User.Role.CLINICIAN,
                    is_active=True,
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
                    status=Status.APPROVED,
                    reviewed_by=request.user,
                    reviewed_at=timezone.now(),
                    approved_at=timezone.now(),
                    review_note="Added directly by administrator",
                )
                audit.log_event(
                    clinic=data["clinic"],
                    actor_type=AuditEvent.ActorType.ADMIN,
                    actor_label=request.user.username,
                    action="clinician.added",
                    description=f"Administrator added clinician {data['full_name']} (login ID {user.username}) to {data['clinic'].name}",
                    target_reference=f"clinician:{profile.pk}",
                )
        except IntegrityError:
            form.add_error("login_id", "That login ID was just taken. Please choose another.")
            return render(request, "manage/clinician_form.html", {"form": form})

        _notify(
            profile,
            f"Your clinician account — {data['clinic'].name}",
            [
                f"Hello {profile.full_name},",
                "",
                f"An account has been created for you at {data['clinic'].name} on {settings.PLATFORM_NAME}.",
                f"Login ID: {user.username}",
                f"Sign in here: {settings.BASE_URL}{reverse('accounts:login')}",
                "",
                "Use the password chosen by the administrator and change it if advised.",
            ],
        )
        messages.success(
            request,
            f"{profile.full_name} added and approved. Login ID: {user.username}",
        )
        return redirect("manage:clinicians")

    return render(request, "manage/clinician_form.html", {"form": form})


@admin_required
@require_POST
def clinician_action(request, pk, action):
    profile = get_object_or_404(ClinicianProfile.objects.select_related("user", "clinic"), pk=pk)
    user = profile.user
    admin = request.user
    now = timezone.now()
    note = (request.POST.get("note") or "").strip()[:255]
    back = _safe_next(request, reverse("manage:clinicians"))

    if action == "approve":
        if profile.status not in (Status.PENDING, Status.REJECTED):
            messages.error(request, "Only pending or rejected registrations can be approved.")
            return redirect(back)
        with transaction.atomic():
            profile.status = Status.APPROVED
            profile.reviewed_by = admin
            profile.reviewed_at = now
            profile.approved_at = profile.approved_at or now
            profile.review_note = note
            profile.save()
            user.is_active = True
            user.save(update_fields=["is_active"])
            audit.log_event(
                clinic=profile.clinic,
                actor_type=AuditEvent.ActorType.ADMIN,
                actor_label=admin.username,
                action="clinician.approved",
                description=f"Approved clinician {profile.full_name} (login ID {user.username}) for {profile.clinic.name}",
                target_reference=f"clinician:{profile.pk}",
            )
        emailed = _notify(
            profile,
            f"You're approved — {profile.clinic.name}",
            [
                f"Hello {profile.full_name},",
                "",
                f"Your registration for {profile.clinic.name} has been approved. You can now sign in.",
                f"Login ID: {user.username}",
                f"Sign in here: {settings.BASE_URL}{reverse('accounts:login')}",
                "",
                "Please keep your login ID and password safe. Each shift you work produces a session report PDF emailed to you when you sign out.",
                "",
                f"— {profile.clinic.name} via {settings.PLATFORM_NAME}",
            ],
        )
        messages.success(
            request,
            f"{profile.full_name} is approved and can sign in with login ID '{user.username}'. "
            + ("Approval email sent." if emailed else "The approval email could not be sent."),
        )

    elif action == "reject":
        if profile.status != Status.PENDING:
            messages.error(request, "Only pending registrations can be rejected.")
            return redirect(back)
        with transaction.atomic():
            profile.status = Status.REJECTED
            profile.reviewed_by = admin
            profile.reviewed_at = now
            profile.review_note = note
            profile.save()
            user.is_active = False
            user.save(update_fields=["is_active"])
            audit.log_event(
                clinic=profile.clinic,
                actor_type=AuditEvent.ActorType.ADMIN,
                actor_label=admin.username,
                action="clinician.rejected",
                description=f"Rejected clinician registration {profile.full_name} (login ID {user.username}) for {profile.clinic.name}",
                target_reference=f"clinician:{profile.pk}",
            )
        lines = [
            f"Hello {profile.full_name},",
            "",
            f"Your registration for {profile.clinic.name} was not approved at this time.",
        ]
        if note:
            lines += ["", f"Note from the administrator: {note}"]
        lines += ["", "You may contact the clinic administrator for more information.", "", f"— {settings.PLATFORM_NAME}"]
        _notify(profile, f"Registration update — {profile.clinic.name}", lines)
        messages.success(request, f"Registration for {profile.full_name} was rejected.")

    elif action == "suspend":
        if profile.status != Status.APPROVED:
            messages.error(request, "Only approved clinicians can be suspended.")
            return redirect(back)
        with transaction.atomic():
            profile.status = Status.SUSPENDED
            profile.reviewed_by = admin
            profile.reviewed_at = now
            profile.review_note = note
            profile.save()
            user.is_active = False
            user.save(update_fields=["is_active"])
            audit.log_event(
                clinic=profile.clinic,
                actor_type=AuditEvent.ActorType.ADMIN,
                actor_label=admin.username,
                action="clinician.suspended",
                description=f"Suspended clinician {profile.full_name} (login ID {user.username}) at {profile.clinic.name}",
                target_reference=f"clinician:{profile.pk}",
            )
        closed = 0
        for session in ClinicianSession.objects.filter(clinician=user, ended_at__isnull=True):
            finalize_session(session, ClinicianSession.EndReason.SUSPENDED)
            closed += 1
        _notify(
            profile,
            f"Account suspended — {profile.clinic.name}",
            [
                f"Hello {profile.full_name},",
                "",
                f"Your clinician account at {profile.clinic.name} has been suspended. Please contact the administrator.",
            ],
        )
        messages.success(
            request,
            f"{profile.full_name} has been suspended."
            + (f" {closed} open session(s) were closed and their reports emailed." if closed else ""),
        )

    elif action == "reinstate":
        if profile.status != Status.SUSPENDED:
            messages.error(request, "Only suspended clinicians can be reinstated.")
            return redirect(back)
        with transaction.atomic():
            profile.status = Status.APPROVED
            profile.reviewed_by = admin
            profile.reviewed_at = now
            profile.review_note = note
            profile.save()
            user.is_active = True
            user.save(update_fields=["is_active"])
            audit.log_event(
                clinic=profile.clinic,
                actor_type=AuditEvent.ActorType.ADMIN,
                actor_label=admin.username,
                action="clinician.reinstated",
                description=f"Reinstated clinician {profile.full_name} (login ID {user.username}) at {profile.clinic.name}",
                target_reference=f"clinician:{profile.pk}",
            )
        _notify(
            profile,
            f"Account reinstated — {profile.clinic.name}",
            [
                f"Hello {profile.full_name},",
                "",
                f"Your clinician account at {profile.clinic.name} has been reinstated. You can sign in again.",
                f"Sign in here: {settings.BASE_URL}{reverse('accounts:login')}",
            ],
        )
        messages.success(request, f"{profile.full_name} has been reinstated and can sign in again.")

    else:
        messages.error(request, "Unknown action.")

    return redirect(back)
