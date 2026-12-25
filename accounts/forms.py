import re

from django import forms
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError

from clinics.models import Clinic
from core.sms import is_valid_phone, normalize_phone

from .models import ClinicianProfile, User

LOGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{3,29}$")


class LoginForm(forms.Form):
    login_id = forms.CharField(
        label="Login ID",
        max_length=150,
        widget=forms.TextInput(
            attrs={"autocomplete": "username", "autofocus": True, "placeholder": "e.g. dr.arun or admin"}
        ),
    )
    password = forms.CharField(
        label="Password",
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password", "placeholder": "Your password"}),
    )

    def clean_login_id(self):
        return self.cleaned_data["login_id"].strip().lower()


class ClinicianRegistrationForm(forms.Form):
    """Used both by clinicians applying to join a clinic (account stays
    inactive until an administrator approves it) and by the administrator to
    add a clinician directly (activated immediately)."""

    full_name = forms.CharField(
        max_length=120,
        label="Full name",
        widget=forms.TextInput(attrs={"placeholder": "e.g. Dr. Ananya Rao", "autocomplete": "name"}),
    )
    email = forms.EmailField(
        label="Email address",
        widget=forms.EmailInput(attrs={"placeholder": "you@example.com", "autocomplete": "email"}),
    )
    phone = forms.CharField(
        max_length=20,
        label="Mobile number",
        widget=forms.TextInput(attrs={"placeholder": "+91 98765 43210", "autocomplete": "tel"}),
    )
    clinic = forms.ModelChoiceField(
        queryset=Clinic.objects.none(),
        label="Clinic",
        empty_label="Select a clinic",
    )
    specialization = forms.CharField(
        max_length=100, required=False, label="Specialization (optional)", widget=forms.TextInput(attrs={"placeholder": "e.g. General Medicine, Paediatrics"})
    )
    login_id = forms.CharField(
        max_length=30,
        label="Choose a login ID",
        help_text="4–30 characters: lowercase letters, numbers, dots, dashes or underscores.",
        widget=forms.TextInput(attrs={"placeholder": "e.g. dr.ananya", "autocomplete": "off"}),
    )
    password1 = forms.CharField(
        label="Password",
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text="At least 8 characters; avoid common or all-numeric passwords.",
    )
    password2 = forms.CharField(
        label="Confirm password",
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["clinic"].queryset = Clinic.objects.filter(is_active=True).order_by("name")

    def clean_full_name(self):
        name = " ".join((self.cleaned_data.get("full_name") or "").split())
        if len(name) < 2:
            raise ValidationError("Enter the clinician's full name.")
        return name

    def clean_email(self):
        email = (self.cleaned_data.get("email") or "").strip().lower()
        existing = ClinicianProfile.objects.filter(
            email__iexact=email,
            status__in=[ClinicianProfile.Status.PENDING, ClinicianProfile.Status.APPROVED],
        ).exists()
        if existing:
            raise ValidationError("A clinician with this email already has an active or pending registration.")
        return email

    def clean_phone(self):
        phone = normalize_phone(self.cleaned_data.get("phone"))
        if not is_valid_phone(phone):
            raise ValidationError("Enter a valid mobile number (10–15 digits, including country code).")
        return phone

    def clean_login_id(self):
        login_id = (self.cleaned_data.get("login_id") or "").strip().lower()
        if not LOGIN_ID_RE.match(login_id):
            raise ValidationError(
                "Login ID must be 4–30 characters: lowercase letters, numbers, dots, dashes or underscores, starting with a letter or number."
            )
        if User.objects.filter(username__iexact=login_id).exists():
            raise ValidationError("That login ID is already taken. Please choose another.")
        return login_id

    def clean(self):
        cleaned = super().clean()
        password1 = cleaned.get("password1")
        password2 = cleaned.get("password2")
        if password1 and password2 and password1 != password2:
            self.add_error("password2", "The two passwords do not match.")
        elif password1:
            probe = User(
                username=cleaned.get("login_id") or "clinician",
                email=cleaned.get("email") or "",
                first_name=cleaned.get("full_name") or "",
            )
            try:
                validate_password(password1, user=probe)
            except ValidationError as exc:
                self.add_error("password1", exc)
        return cleaned
