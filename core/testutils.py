"""Shared helpers for the test suite."""
import re
from datetime import time

from django.core import mail
from django.utils import timezone

from accounts.models import ClinicianProfile, User
from clinics.models import Clinic
from core.sms import LocMemSMSBackend

PASSWORD = "Str0ng-pass-123"


def make_clinic(name="Test Clinic", **overrides):
    defaults = dict(
        name=name,
        address="1 Test Street\nTest City",
        phone="+91 44 4000 0000",
        email="clinic@example.com",
        opening_time=time(0, 0),
        closing_time=time(23, 59),
        slot_minutes=20,
        working_days=[0, 1, 2, 3, 4, 5, 6],
        max_advance_days=7,
        audit_recipients="audit@example.com",
    )
    defaults.update(overrides)
    return Clinic.objects.create(**defaults)


def make_admin(username="admin", email="admin@example.com", password=PASSWORD, **extra):
    defaults = dict(
        username=username,
        email=email,
        password=password,
        first_name="Clinic Administrator",
        role=User.Role.ADMIN,
        is_staff=True,
        is_superuser=True,
        is_active=True,
    )
    defaults.update(extra)
    return User.objects.create_user(**defaults)


def make_clinician(
    clinic,
    username="dr.test",
    full_name="Dr. Test Clinician",
    specialization="General Medicine",
    status=ClinicianProfile.Status.APPROVED,
    email=None,
    password=PASSWORD,
    is_active=None,
    phone="+91 98400 00000",
):
    if email is None:
        email = f"{username}@example.com"
    approved = status == ClinicianProfile.Status.APPROVED
    user = User.objects.create_user(
        username=username,
        email=email,
        password=password,
        first_name=full_name,
        role=User.Role.CLINICIAN,
        is_active=approved if is_active is None else is_active,
    )
    profile = ClinicianProfile.objects.create(
        user=user,
        clinic=clinic,
        full_name=full_name,
        specialization=specialization,
        phone=phone,
        email=email,
        status=status,
        approved_at=timezone.now() if approved else None,
    )
    return profile


def reset_outboxes():
    mail.outbox = []
    LocMemSMSBackend.outbox.clear()


def email_code(message):
    """Extract the 6-digit OTP from an OTP email body."""
    match = re.search(r"^\s*(\d{6})\s*$", message.body, re.MULTILINE)
    if not match:
        raise AssertionError(f"No 6-digit code found in email:\n{message.body}")
    return match.group(1)


def sms_codes():
    codes = []
    for entry in LocMemSMSBackend.outbox:
        match = re.match(r"^(\d{6})\b", entry["message"])
        if match:
            codes.append(match.group(1))
    return codes


def pdf_attachments(message):
    result = []
    for filename, content, mimetype in message.attachments:
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        result.append((filename, data, mimetype))
    return result


def has_pdf_attachment(message):
    return any(data[:4] == b"%PDF" and mimetype == "application/pdf" for _name, data, mimetype in pdf_attachments(message))
