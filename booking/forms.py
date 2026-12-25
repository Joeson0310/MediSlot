from datetime import datetime

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from core.sms import is_valid_phone, normalize_phone

from .models import Appointment


class BookingForm(forms.Form):
    """Patient booking form.

    Only name, mobile number and email are mandatory. The email address is
    OTP-verified on the next step; the mobile number is kept for contact and
    appointment updates. Age, gender and reason for visit are optional.
    """

    slot = forms.ChoiceField(
        widget=forms.RadioSelect,
        label="Choose a time slot",
        error_messages={
            "required": "Please choose an available time slot.",
            "invalid_choice": "That time slot is no longer available. Please choose another slot.",
        },
    )
    patient_name = forms.CharField(
        max_length=120,
        label="Full name",
        widget=forms.TextInput(attrs={"placeholder": "e.g. Ananya Sharma", "autocomplete": "name"}),
        error_messages={"required": "Please enter the patient's name."},
    )
    mobile = forms.CharField(
        max_length=20,
        label="Mobile number",
        widget=forms.TextInput(attrs={"placeholder": "+91 98765 43210", "autocomplete": "tel", "inputmode": "tel"}),
        error_messages={"required": "Please enter a mobile number."},
    )
    email = forms.EmailField(
        label="Email address",
        widget=forms.EmailInput(attrs={"placeholder": "you@example.com", "autocomplete": "email"}),
        error_messages={"required": "Please enter an email address for verification and your records."},
    )
    age = forms.IntegerField(
        required=False,
        min_value=0,
        max_value=120,
        label="Age",
        widget=forms.NumberInput(attrs={"placeholder": "e.g. 34", "min": 0, "max": 120}),
        error_messages={"invalid": "Enter age as a number between 0 and 120.", "min_value": "Enter age as a number between 0 and 120.", "max_value": "Enter age as a number between 0 and 120."},
    )
    gender = forms.ChoiceField(
        required=False,
        choices=[("", "Select (optional)")] + list(Appointment.Gender.choices),
        label="Gender",
    )
    reason = forms.CharField(
        required=False,
        max_length=255,
        label="Reason for visit",
        widget=forms.TextInput(attrs={"placeholder": "e.g. Fever and cough for 2 days"}),
    )

    def __init__(self, *args, slot_choices=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["slot"].choices = list(slot_choices or [])

    def clean_patient_name(self):
        name = " ".join((self.cleaned_data.get("patient_name") or "").split())
        if len(name) < 2:
            raise ValidationError("Please enter the patient's full name (at least 2 characters).")
        return name

    def clean_mobile(self):
        mobile = normalize_phone(self.cleaned_data.get("mobile"))
        if not is_valid_phone(mobile):
            raise ValidationError("Enter a valid mobile number with country code (10–15 digits).")
        return mobile

    def clean_email(self):
        return (self.cleaned_data.get("email") or "").strip().lower()

    def clean_gender(self):
        value = self.cleaned_data.get("gender") or ""
        return value if value in Appointment.Gender.values else ""

    def clean_reason(self):
        return " ".join((self.cleaned_data.get("reason") or "").split())

    def clean_slot(self):
        raw = self.cleaned_data.get("slot") or ""
        try:
            slot = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise ValidationError("Please choose an available time slot.") from exc
        if timezone.is_naive(slot):
            slot = timezone.make_aware(slot, timezone.get_current_timezone())
        return slot


class VerifyOtpForm(forms.Form):
    email_code = forms.CharField(
        label="Code sent to your email",
        max_length=6,
        required=False,
        widget=forms.TextInput(
            attrs={
                "inputmode": "numeric",
                "pattern": "[0-9]*",
                "maxlength": 6,
                "autocomplete": "one-time-code",
                "placeholder": "6-digit code",
                "class": "otp-input",
            }
        ),
    )
