from django.contrib.auth.models import AbstractUser
from django.db import models

from clinics.models import Clinic


class User(AbstractUser):
    """Administrators and clinicians sign in. Patients never have accounts."""

    class Role(models.TextChoices):
        ADMIN = "admin", "Administrator"
        CLINICIAN = "clinician", "Clinician"

    role = models.CharField(max_length=16, choices=Role.choices, default=Role.CLINICIAN)

    @property
    def is_admin(self):
        return self.role == self.Role.ADMIN or self.is_superuser

    @property
    def display_name(self):
        full = self.get_full_name().strip()
        return full or self.username


class ClinicianProfile(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending approval"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        SUSPENDED = "suspended", "Suspended"

    user = models.OneToOneField("accounts.User", on_delete=models.CASCADE, related_name="clinician_profile")
    clinic = models.ForeignKey(Clinic, on_delete=models.PROTECT, related_name="clinicians")
    full_name = models.CharField(max_length=120)
    specialization = models.CharField(max_length=100, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    email = models.EmailField()
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING, db_index=True)
    reviewed_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="clinician_reviews"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    review_note = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.full_name} ({self.user.username})"

    @property
    def login_id(self):
        return self.user.username

    @property
    def is_approved(self):
        return self.status == self.Status.APPROVED
