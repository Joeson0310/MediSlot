"""Populate the database with demo data so the whole platform can be tried
immediately: an administrator, two clinics, approved clinicians, one pending
registration and a couple of sample appointments for today.

The command is idempotent: running it again refreshes the demo accounts and
only creates sample appointments when none exist for today yet.
"""
from datetime import datetime, time as dt_time, timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from accounts.models import ClinicianProfile, User
from booking.models import Appointment
from booking.services import generate_reference, slots_for_date
from clinics.models import Clinic

ADMIN = {"username": "admin", "password": "Admin@12345", "email": "admin@medislot.local", "name": "Clinic Administrator"}
DOCTOR_PASSWORD = "Doctor@123"


class Command(BaseCommand):
    help = "Seed demo data (admin, clinics, clinicians, pending registration, sample appointments)."

    def handle(self, *args, **options):
        now = timezone.now()

        with transaction.atomic():
            admin, _ = User.objects.update_or_create(
                username=ADMIN["username"],
                defaults={
                    "email": ADMIN["email"],
                    "first_name": ADMIN["name"],
                    "role": User.Role.ADMIN,
                    "is_staff": True,
                    "is_superuser": True,
                    "is_active": True,
                },
            )
            admin.set_password(ADMIN["password"])
            admin.save()

            sunrise = self._clinic(
                slug="sunrise-family-clinic",
                name="Sunrise Family Clinic",
                address="12, Anna Salai, Teynampet\nChennai 600018",
                phone="+91 44 4000 1234",
                email="frontdesk@sunriseclinic.example",
                opening_time=dt_time(9, 0),
                closing_time=dt_time(17, 0),
                slot_minutes=20,
                working_days=[0, 1, 2, 3, 4, 5],
                audit_recipients="frontdesk@sunriseclinic.example",
            )
            harbour = self._clinic(
                slug="harbour-care-clinic",
                name="Harbour Care Clinic",
                address="45, Beach Road\nPuducherry 605001",
                phone="+91 413 220 4455",
                email="care@harbourclinic.example",
                opening_time=dt_time(10, 0),
                closing_time=dt_time(18, 0),
                slot_minutes=30,
                working_days=[0, 1, 2, 3, 4, 5],
                audit_recipients="",
            )

            arun = self._clinician(
                "dr.arun", "Dr. Arun Kumar", "General Medicine", sunrise, "+91 98400 11001", "arun@sunriseclinic.example"
            )
            self._clinician(
                "dr.meera", "Dr. Meera Iyer", "Paediatrics", sunrise, "+91 98400 11002", "meera@sunriseclinic.example"
            )
            self._clinician(
                "dr.joseph", "Dr. Joseph Mathew", "General Medicine", harbour, "+91 98400 11003", "joseph@harbourclinic.example"
            )
            self._clinician(
                "dr.karthik",
                "Dr. Karthik Raja",
                "Dermatology",
                sunrise,
                "+91 98400 11004",
                "karthik.raja@example.com",
                status=ClinicianProfile.Status.PENDING,
            )

            created_samples = self._sample_appointments(sunrise, arun, now)

        self.stdout.write(self.style.SUCCESS("Demo data ready."))
        self.stdout.write("")
        self.stdout.write(f"  Administrator    : {ADMIN['username']} / {ADMIN['password']}    -> /manage/")
        self.stdout.write(f"  Clinician (Sunrise): dr.arun / {DOCTOR_PASSWORD}, dr.meera / {DOCTOR_PASSWORD}")
        self.stdout.write(f"  Clinician (Harbour): dr.joseph / {DOCTOR_PASSWORD}")
        self.stdout.write(f"  Pending approval : dr.karthik / {DOCTOR_PASSWORD}  -> approve from /manage/clinicians/")
        self.stdout.write(f"  Sample bookings  : {created_samples} created at Sunrise Family Clinic")
        self.stdout.write("")
        self.stdout.write("  Emails and SMS are written to ./outbox/ in development; open /dev/outbox/ to read them.")


    def _clinic(self, **fields):
        slug = fields.pop("slug")
        clinic, _ = Clinic.objects.update_or_create(slug=slug, defaults={**fields, "is_active": True, "max_advance_days": 14})
        return clinic

    def _clinician(self, login_id, full_name, specialization, clinic, phone, email, status=ClinicianProfile.Status.APPROVED):
        approved = status == ClinicianProfile.Status.APPROVED
        user, _ = User.objects.update_or_create(
            username=login_id,
            defaults={
                "email": email,
                "first_name": full_name,
                "role": User.Role.CLINICIAN,
                "is_active": approved,
            },
        )
        user.set_password(DOCTOR_PASSWORD)
        user.save()
        profile, _ = ClinicianProfile.objects.update_or_create(
            user=user,
            defaults={
                "clinic": clinic,
                "full_name": full_name,
                "specialization": specialization,
                "phone": phone,
                "email": email,
                "status": status,
                "approved_at": timezone.now() if approved else None,
            },
        )
        return profile

    def _sample_appointments(self, clinic, arun_profile, now):
        tz = timezone.get_current_timezone()
        today = timezone.localdate(now)
        day_start = timezone.make_aware(datetime.combine(today, dt_time.min), tz)
        day_end = day_start + timedelta(days=1)

        if Appointment.objects.filter(clinician=arun_profile.user, scheduled_at__gte=day_start, scheduled_at__lt=day_end).exists():
            return 0

        slots = slots_for_date(clinic, arun_profile.user_id, today, now)
        samples = [
            {
                "patient_name": "Lakshmi Narayanan",
                "mobile": "+91 98410 22001",
                "email": "lakshmi.narayanan@example.com",
                "age": 34,
                "gender": Appointment.Gender.FEMALE,
                "reason": "Fever and cough for 2 days",
                "status": Appointment.Status.BOOKED,
            },
            {
                "patient_name": "Rahul Verma",
                "mobile": "+91 98410 22002",
                "email": "rahul.verma@example.com",
                "age": 41,
                "gender": Appointment.Gender.MALE,
                "reason": "Follow-up for blood pressure",
                "status": Appointment.Status.BOOKED,
            },
        ]
        if len(slots) < len(samples):
            return 0

        created = 0
        for slot, sample in zip(slots[: len(samples)], samples):
            status = sample.pop("status")
            Appointment.objects.create(
                reference=generate_reference(),
                clinic=clinic,
                clinician=arun_profile.user,
                scheduled_at=slot,
                status=status,
                booked_at=now,
                email_verified_at=now,
                mobile_verified_at=now,
                **sample,
            )
            created += 1
        return created
