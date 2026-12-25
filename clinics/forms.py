import re

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from .models import DAY_NAMES, Clinic


class ClinicForm(forms.ModelForm):
    working_days = forms.MultipleChoiceField(
        choices=[(str(i), name) for i, name in enumerate(DAY_NAMES)],
        widget=forms.CheckboxSelectMultiple,
        label="Working days",
    )
    audit_recipients = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 2, "placeholder": "frontdesk@clinic.example, owner@clinic.example"}),
        label="Audit digest recipients",
        help_text="Comma-separated emails that receive the 4-hourly audit digest. Administrator emails always receive it.",
    )

    class Meta:
        model = Clinic
        fields = [
            "name",
            "address",
            "phone",
            "email",
            "opening_time",
            "closing_time",
            "slot_minutes",
            "working_days",
            "max_advance_days",
            "audit_recipients",
            "is_active",
        ]
        widgets = {
            "address": forms.Textarea(attrs={"rows": 2, "placeholder": "Street, area, city"}),
            "opening_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "closing_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "slot_minutes": forms.NumberInput(attrs={"min": 5, "max": 180, "step": 5}),
            "max_advance_days": forms.NumberInput(attrs={"min": 1, "max": 60}),
        }
        help_texts = {
            "max_advance_days": "How many days ahead (including today) patients can book.",
            "slot_minutes": "Length of each appointment slot in minutes.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["opening_time"].input_formats = ["%H:%M", "%H:%M:%S"]
        self.fields["closing_time"].input_formats = ["%H:%M", "%H:%M:%S"]
        if self.instance.pk:
            self.initial["working_days"] = [str(day) for day in self.instance.working_days or []]

    def clean_working_days(self):
        days = sorted(int(day) for day in self.cleaned_data.get("working_days") or [])
        if not days:
            raise ValidationError("Select at least one working day.")
        return days

    def clean_audit_recipients(self):
        raw = self.cleaned_data.get("audit_recipients") or ""
        parts = [part.strip() for part in re.split(r"[,;\n]+", raw) if part.strip()]
        cleaned = []
        for part in parts:
            try:
                validate_email(part)
            except ValidationError as exc:
                raise ValidationError(f"'{part}' is not a valid email address.") from exc
            cleaned.append(part)
        return ", ".join(cleaned)
