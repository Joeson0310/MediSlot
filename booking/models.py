from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from clinics.models import Clinic


class Appointment(models.Model):
    """A patient booking. Patients have no account: the record holds only the
    mandatory contact details plus optional visit details, and is purged after
    the configured retention window."""

    class Status(models.TextChoices):
        PENDING = "pending_verification", "Awaiting OTP verification"
        BOOKED = "booked", "Booked"
        CHECKED_IN = "checked_in", "Checked in"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"
        NO_SHOW = "no_show", "No show"
        EXPIRED = "expired", "Expired"

    ACTIVE_STATUSES = ["booked", "checked_in", "completed"]

    class Gender(models.TextChoices):
        FEMALE = "female", "Female"
        MALE = "male", "Male"
        OTHER = "other", "Other"
        UNDISCLOSED = "undisclosed", "Prefer not to say"

    reference = models.CharField(max_length=24, unique=True)
    clinic = models.ForeignKey(Clinic, on_delete=models.PROTECT, related_name="appointments")
    clinician = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="appointments")

    # Mandatory patient details
    patient_name = models.CharField(max_length=120)
    mobile = models.CharField(max_length=20)
    email = models.EmailField()
    # Optional details
    age = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(0), MaxValueValidator(120)]
    )
    gender = models.CharField(max_length=12, choices=Gender.choices, blank=True)
    reason = models.CharField(max_length=255, blank=True)

    scheduled_at = models.DateTimeField(db_index=True)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.PENDING, db_index=True)

    email_verified_at = models.DateTimeField(null=True, blank=True)
    # Legacy column kept for schema compatibility; verification is email-only.
    mobile_verified_at = models.DateTimeField(null=True, blank=True)
    booked_at = models.DateTimeField(null=True, blank=True)
    checked_in_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.CharField(max_length=16, blank=True)
    expired_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["scheduled_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["clinician", "scheduled_at"],
                condition=Q(status__in=["booked", "checked_in", "completed"]),
                name="unique_active_clinician_slot",
            )
        ]

    def __str__(self):
        return f"{self.reference} · {self.patient_name} · {self.status}"

    @property
    def email_verified(self):
        return self.email_verified_at is not None

    @property
    def fully_verified(self):
        """Email is the single verification channel. Mobile is kept as a
        contact detail only (``mobile_verified_at`` is a legacy column)."""
        return self.email_verified

    @property
    def clinician_name(self):
        profile = getattr(self.clinician, "clinician_profile", None)
        return profile.full_name if profile else self.clinician.get_username()

    @property
    def is_active(self):
        return self.status in self.ACTIVE_STATUSES

    @property
    def can_cancel(self):
        from django.utils import timezone

        return self.status == self.Status.BOOKED and self.scheduled_at > timezone.now()


class OtpChallenge(models.Model):
    class Channel(models.TextChoices):
        EMAIL = "email", "Email"
        # Legacy choice kept so old rows stay readable; only EMAIL is issued.
        MOBILE = "mobile", "Mobile"

    appointment = models.ForeignKey(Appointment, on_delete=models.CASCADE, related_name="otp_challenges")
    channel = models.CharField(max_length=10, choices=Channel.choices)
    destination = models.CharField(max_length=254)
    code_hash = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    consumed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["appointment", "channel"])]

    def __str__(self):
        return f"{self.appointment.reference} · {self.channel}"
