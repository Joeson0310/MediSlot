from django.conf import settings
from django.db import models
from django.utils import timezone

from booking.models import Appointment
from clinics.models import Clinic


class ClinicianSession(models.Model):
    """One logged-in working session of a clinician.

    Everything the clinician does between sign-in and sign-out (or shift
    timeout) is tied to this row; when it ends a PDF report is generated and
    emailed, after which the data is purged once retention expires.
    """

    class EndReason(models.TextChoices):
        LOGOUT = "logout", "Signed out by clinician"
        TIMEOUT = "timeout", "Shift timeout (auto-closed)"
        SUSPENDED = "suspended", "Account suspended"
        SYSTEM = "system", "Closed by system"

    clinician = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="clinician_sessions")
    clinic = models.ForeignKey(Clinic, on_delete=models.PROTECT, related_name="clinician_sessions")
    login_at = models.DateTimeField(default=timezone.now)
    ended_at = models.DateTimeField(null=True, blank=True, db_index=True)
    end_reason = models.CharField(max_length=16, choices=EndReason.choices, blank=True)
    pdf_sent_at = models.DateTimeField(null=True, blank=True)
    pdf_attempts = models.PositiveSmallIntegerField(default=0)
    pdf_last_error = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-login_at"]
        indexes = [models.Index(fields=["clinician", "ended_at"])]

    def __str__(self):
        return f"Session #{self.pk} · {self.clinician.get_username()}"

    @property
    def is_active(self):
        return self.ended_at is None


class SessionAction(models.Model):
    """Audit trail of actions performed inside a clinician session."""

    class Action(models.TextChoices):
        LOGIN = "login", "Signed in"
        CHECK_IN = "check_in", "Patient checked in"
        CONSULTATION_SAVED = "consultation_saved", "Consultation recorded"
        PATIENT_PDF_SENT = "patient_pdf_sent", "Patient copy emailed"
        PATIENT_PDF_FAILED = "patient_pdf_failed", "Patient copy delivery failed"
        SESSION_ENDED = "session_ended", "Shift ended"

    session = models.ForeignKey(ClinicianSession, on_delete=models.CASCADE, related_name="actions")
    consultation = models.ForeignKey(
        "consultations.Consultation", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    action = models.CharField(max_length=24, choices=Action.choices)
    description = models.CharField(max_length=255, blank=True)
    appointment_reference = models.CharField(max_length=24, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.action} @ {self.created_at:%H:%M}"


class Consultation(models.Model):
    """Clinical note written during a consultation. Short-lived: purged after
    the retention window; the emailed PDF is the durable copy."""

    appointment = models.OneToOneField(Appointment, on_delete=models.CASCADE, related_name="consultation")
    clinician = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="consultations")
    session = models.ForeignKey(ClinicianSession, on_delete=models.CASCADE, related_name="consultations")
    prescription = models.TextField()
    advice = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    patient_pdf_sent_at = models.DateTimeField(null=True, blank=True)
    patient_pdf_attempts = models.PositiveSmallIntegerField(default=0)
    patient_pdf_last_error = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Consultation for {self.appointment.reference}"
