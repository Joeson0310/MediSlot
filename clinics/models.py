from datetime import time

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
DEFAULT_WORKING_DAYS = [0, 1, 2, 3, 4, 5]


def default_working_days():
    return list(DEFAULT_WORKING_DAYS)


class Clinic(models.Model):
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=150, unique=True, blank=True)
    address = models.TextField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    email = models.EmailField(blank=True)

    # Schedule configuration used to generate bookable slots
    opening_time = models.TimeField(default=time(9, 0))
    closing_time = models.TimeField(default=time(17, 0))
    slot_minutes = models.PositiveSmallIntegerField(
        default=20, validators=[MinValueValidator(5), MaxValueValidator(180)]
    )
    working_days = models.JSONField(default=default_working_days, help_text="Weekdays the clinic is open (0=Monday … 6=Sunday)")
    max_advance_days = models.PositiveSmallIntegerField(
        default=14, validators=[MinValueValidator(1), MaxValueValidator(60)]
    )

    # Audit digest configuration
    audit_recipients = models.TextField(
        blank=True,
        help_text="Comma-separated email addresses for the 4-hourly audit digest. Administrator emails always receive it.",
    )
    last_digest_at = models.DateTimeField(null=True, blank=True)

    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.name)[:130] or "clinic"
            candidate = base
            index = 2
            while Clinic.objects.filter(slug=candidate).exclude(pk=self.pk).exists():
                candidate = f"{base}-{index}"
                index += 1
            self.slug = candidate
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse("booking:clinic_detail", args=[self.slug])

    def clean(self):
        super().clean()
        if self.opening_time and self.closing_time:
            opening = self.opening_time.hour * 60 + self.opening_time.minute
            closing = self.closing_time.hour * 60 + self.closing_time.minute
            if closing <= opening:
                raise ValidationError({"closing_time": "Closing time must be after opening time."})
            if self.slot_minutes and (closing - opening) < self.slot_minutes:
                raise ValidationError({"slot_minutes": "The opening window must be at least one slot long."})
        days = self.working_days or []
        if not days:
            raise ValidationError({"working_days": "Select at least one working day."})
        if any(not isinstance(day, int) or day < 0 or day > 6 for day in days):
            raise ValidationError({"working_days": "Invalid working day value."})

    # -- Convenience helpers -------------------------------------------------
    @property
    def working_day_set(self):
        result = set()
        for day in self.working_days or []:
            try:
                result.add(int(day))
            except (TypeError, ValueError):
                continue
        return result

    @property
    def working_days_display(self):
        days = sorted(self.working_day_set)
        if not days:
            return "—"
        if days == [0, 1, 2, 3, 4]:
            return "Mon–Fri"
        if days == [0, 1, 2, 3, 4, 5]:
            return "Mon–Sat"
        if len(days) == 7:
            return "Every day"
        return ", ".join(DAY_NAMES[day][:3] for day in days)

    def is_working_day(self, day):
        return day.weekday() in self.working_day_set

    @property
    def hours_display(self):
        return f"{self.opening_time.strftime('%I:%M %p').lstrip('0')} – {self.closing_time.strftime('%I:%M %p').lstrip('0')}"

    @property
    def card_address(self):
        return " · ".join(part.strip() for part in (self.address or "").splitlines() if part.strip())

    def audit_recipient_list(self):
        raw = (self.audit_recipients or "").replace(";", ",").replace("\n", ",")
        return [addr.strip() for addr in raw.split(",") if addr.strip() and "@" in addr]

    def next_digest_due(self):
        if not self.last_digest_at:
            return timezone.now()
        from datetime import timedelta

        from django.conf import settings

        return self.last_digest_at + timedelta(minutes=settings.AUDIT_INTERVAL_MINUTES)
