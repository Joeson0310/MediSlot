from django.db import models
from django.utils import timezone

from clinics.models import Clinic


class AuditEvent(models.Model):
    """Operational audit event. Contains no clinical content (no
    prescriptions/notes). Events are emailed in the 4-hourly digest and then
    removed; they never accumulate into a long-term log."""

    class ActorType(models.TextChoices):
        ADMIN = "admin", "Administrator"
        CLINICIAN = "clinician", "Clinician"
        PATIENT = "patient", "Patient"
        SYSTEM = "system", "System"

    clinic = models.ForeignKey(Clinic, null=True, blank=True, on_delete=models.SET_NULL, related_name="audit_events")
    actor_type = models.CharField(max_length=12, choices=ActorType.choices, default=ActorType.SYSTEM)
    actor_label = models.CharField(max_length=150, blank=True)
    action = models.CharField(max_length=64, db_index=True)
    description = models.CharField(max_length=300)
    target_reference = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    digested_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["digested_at", "clinic"])]

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} · {self.action} · {self.description[:60]}"

    @property
    def action_label(self):
        from .services import action_label

        return action_label(self.action)
