from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from audit.models import AuditEvent
from booking.models import Appointment, OtpChallenge
from booking.services import (
    clinic_next_available,
    generate_reference,
    next_available_for_clinician,
    slots_for_date,
    verify_otp,
)
from core.sms import LocMemSMSBackend
from core.testutils import (
    email_code,
    make_clinic,
    make_clinician,
    reset_outboxes,
    sms_codes,
)

LOCMEM = {
    "EMAIL_BACKEND": "django.core.mail.backends.locmem.EmailBackend",
    "SMS_BACKEND": "core.sms.LocMemSMSBackend",
    "PASSWORD_HASHERS": ["django.contrib.auth.hashers.MD5PasswordHasher"],
}


@override_settings(**LOCMEM)
class BookingFlowTests(TestCase):
    def setUp(self):
        cache.clear()
        reset_outboxes()
        self.clinic = make_clinic()
        self.profile = make_clinician(self.clinic, username="dr.book", full_name="Dr. Book")
        self.day = timezone.localdate() + timedelta(days=1)
        self.book_url = reverse("booking:book_slot", args=[self.clinic.slug, self.profile.user_id])

    # -- helpers -----------------------------------------------------------
    def _slots(self):
        slots = slots_for_date(self.clinic, self.profile.user_id, self.day)
        self.assertTrue(slots, "Test clinic should have free slots tomorrow")
        return slots

    def _booking_post(self, slot, **overrides):
        data = {
            "slot": slot.isoformat(),
            "date": self.day.isoformat(),
            "patient_name": "Ananya Sharma",
            "mobile": "+91 98410 22001",
            "email": "ananya@example.com",
            "age": "34",
            "gender": "female",
            "reason": "Fever for 2 days",
        }
        data.update(overrides)
        return data

    def _create_pending_booking(self, slot=None, **overrides):
        slot = slot or self._slots()[0]
        resp = self.client.post(self.book_url, self._booking_post(slot, **overrides))
        self.assertEqual(resp.status_code, 302)
        appt = Appointment.objects.order_by("-id").first()
        self.assertEqual(resp.url, reverse("booking:verify_otp", args=[appt.reference]))
        return appt

    # -- tests -------------------------------------------------------------
    def test_full_booking_otp_confirmation_calendar_and_cancel_flow(self):
        slot = self._slots()[0]
        page = self.client.get(self.book_url + f"?date={self.day.isoformat()}")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Dr. Book")
        self.assertContains(page, "Send verification code")

        # Submit booking form → pending appointment with a single email OTP challenge.
        reset_outboxes()
        appt = self._create_pending_booking(slot)
        self.assertEqual(appt.status, Appointment.Status.PENDING)
        self.assertEqual(appt.clinic, self.clinic)
        self.assertEqual(appt.clinician, self.profile.user)
        self.assertEqual(appt.scheduled_at, slot)
        self.assertEqual(appt.patient_name, "Ananya Sharma")
        self.assertEqual(appt.mobile, "+919841022001")
        self.assertEqual(appt.email, "ananya@example.com")
        self.assertEqual(appt.age, 34)
        self.assertEqual(appt.gender, "female")
        self.assertEqual(appt.reason, "Fever for 2 days")
        self.assertIsNone(appt.booked_at)
        self.assertRegex(appt.reference, r"^MS-[A-Z2-9]{4}-[A-Z2-9]{4}$")
        self.assertEqual(OtpChallenge.objects.filter(appointment=appt).count(), 1)
        self.assertEqual(
            list(OtpChallenge.objects.filter(appointment=appt).values_list("channel", flat=True)), ["email"]
        )

        # Slot is now held while pending.
        self.assertNotIn(slot, slots_for_date(self.clinic, self.profile.user_id, self.day))

        # Only the email OTP was sent — no SMS code is issued or sent.
        self.assertEqual(len(mail.outbox), 1)
        otp_mail = mail.outbox[0]
        self.assertEqual(otp_mail.to, ["ananya@example.com"])
        email_otp = email_code(otp_mail)
        self.assertEqual(sms_codes(), [])

        verify_url = reverse("booking:verify_otp", args=[appt.reference])
        page = self.client.get(verify_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Verify your email")
        self.assertNotContains(page, "Mobile code")

        wrong = "000000" if email_otp != "000000" else "111111"
        # Wrong email code: nothing verified yet.
        resp = self.client.post(verify_url, {"email_code": wrong})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Incorrect code")
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.Status.PENDING)
        self.assertFalse(appt.email_verified)

        # Missing email code: prompted to enter the code, still pending.
        resp = self.client.post(verify_url, {"email_code": ""})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Enter the code sent to")
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.Status.PENDING)

        # Correct email code verifies the email and confirms the booking in one step.
        reset_outboxes()
        resp = self.client.post(verify_url, {"email_code": email_otp})
        self.assertRedirects(resp, reverse("booking:booking_confirmed", args=[appt.reference]))
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.Status.BOOKED)
        self.assertTrue(appt.fully_verified)
        self.assertIsNotNone(appt.email_verified_at)
        self.assertIsNone(appt.mobile_verified_at)
        self.assertIsNotNone(appt.booked_at)
        self.assertNotIn(slot, slots_for_date(self.clinic, self.profile.user_id, self.day))

        booked_event = AuditEvent.objects.get(action="appointment.booked")
        self.assertEqual(booked_event.actor_type, "patient")
        self.assertEqual(booked_event.clinic, self.clinic)
        self.assertEqual(booked_event.target_reference, appt.reference)
        self.assertIn("email OTP verified", booked_event.description)

        # Confirmation email + best-effort SMS notice.
        self.assertEqual(len(mail.outbox), 1)
        confirmation = mail.outbox[0]
        self.assertEqual(confirmation.to, ["ananya@example.com"])
        self.assertIn("Appointment confirmed", confirmation.subject)
        self.assertIn(appt.reference, confirmation.body)
        self.assertIn("/calendar.ics", confirmation.body)
        self.assertIn("/cancel/", confirmation.body)
        self.assertEqual(sms_codes(), [])
        self.assertIn("confirmed", LocMemSMSBackend.outbox[0]["message"].lower())

        # Confirmed page with cancel + calendar links.
        confirmed_url = reverse("booking:booking_confirmed", args=[appt.reference])
        resp = self.client.get(confirmed_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Appointment confirmed")
        self.assertContains(resp, appt.reference)
        self.assertContains(resp, "Add to calendar")
        cancel_url = resp.context["cancel_url"]
        self.assertIn(reverse("booking:cancel_booking", args=[appt.reference]), cancel_url)
        self.assertIn(reverse("booking:booking_calendar", args=[appt.reference]), resp.context["calendar_url"])

        # Calendar download.
        resp = self.client.get(reverse("booking:booking_calendar", args=[appt.reference]))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp["Content-Type"].startswith("text/calendar"))
        body = resp.content.decode()
        self.assertIn("BEGIN:VEVENT", body)
        self.assertIn(appt.reference, body)

        # Cancellation with the signed link.
        parts = urlsplit(cancel_url)
        token = parse_qs(parts.query)["token"][0]
        resp = self.client.get(parts.path + "?token=" + token)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Cancel this appointment?")

        reset_outboxes()
        resp = self.client.post(reverse("booking:cancel_booking", args=[appt.reference]), {"token": token})
        self.assertRedirects(resp, confirmed_url)
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.Status.CANCELLED)
        self.assertEqual(appt.cancelled_by, "patient")
        self.assertIsNotNone(appt.cancelled_at)
        self.assertTrue(AuditEvent.objects.filter(action="appointment.cancelled", target_reference=appt.reference).exists())
        self.assertTrue(any("cancelled" in m.subject.lower() for m in mail.outbox))
        self.assertTrue(any("cancelled" in entry["message"].lower() for entry in LocMemSMSBackend.outbox))

        # The slot is bookable again.
        self.assertIn(slot, slots_for_date(self.clinic, self.profile.user_id, self.day))

        # Page now reflects the cancelled state; cancelling again is not possible.
        resp = self.client.get(confirmed_url)
        self.assertContains(resp, "Appointment cancelled")
        resp = self.client.get(parts.path + "?token=" + token)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "can't be cancelled online")

    def test_optional_fields_can_be_left_blank(self):
        slot = self._slots()[1]
        reset_outboxes()
        appt = self._create_pending_booking(slot, age="", gender="", reason="")
        self.assertIsNone(appt.age)
        self.assertEqual(appt.gender, "")
        self.assertEqual(appt.reason, "")

    def test_mandatory_fields_and_mobile_validation(self):
        slot = self._slots()[2]
        reset_outboxes()
        resp = self.client.post(
            self.book_url,
            {
                "slot": slot.isoformat(),
                "date": self.day.isoformat(),
                "patient_name": "",
                "mobile": "",
                "email": "",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Please enter the patient")
        self.assertContains(resp, "Please enter a mobile number.")
        self.assertContains(resp, "email address for verification")
        self.assertEqual(Appointment.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

        resp = self.client.post(
            self.book_url,
            self._booking_post(slot, mobile="12345", email="not-an-email"),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "valid mobile number")
        self.assertContains(resp, "Enter a valid email address")
        self.assertEqual(Appointment.objects.count(), 0)

        # A slot must be selected.
        data = self._booking_post(slot)
        data.pop("slot")
        resp = self.client.post(self.book_url, data)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Please choose an available time slot")
        self.assertEqual(Appointment.objects.count(), 0)

    def test_slot_held_by_pending_or_booked_appointment_is_rejected(self):
        slots = self._slots()
        pending_slot, booked_slot = slots[3], slots[4]
        Appointment.objects.create(
            reference=generate_reference(),
            clinic=self.clinic,
            clinician=self.profile.user,
            patient_name="Pending Holder",
            mobile="+919841022002",
            email="holder@example.com",
            scheduled_at=pending_slot,
            status=Appointment.Status.PENDING,
        )
        Appointment.objects.create(
            reference=generate_reference(),
            clinic=self.clinic,
            clinician=self.profile.user,
            patient_name="Booked Holder",
            mobile="+919841022003",
            email="booked@example.com",
            scheduled_at=booked_slot,
            status=Appointment.Status.BOOKED,
        )
        reset_outboxes()

        for slot in (pending_slot, booked_slot):
            resp = self.client.post(self.book_url, self._booking_post(slot))
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "no longer available")
        self.assertFalse(Appointment.objects.filter(email="ananya@example.com").exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_unique_constraint_prevents_double_booking_at_database_level(self):
        slot = self._slots()[5]
        common = dict(
            clinic=self.clinic,
            clinician=self.profile.user,
            scheduled_at=slot,
            status=Appointment.Status.BOOKED,
            mobile="+919841022004",
            email="double@example.com",
        )
        Appointment.objects.create(reference=generate_reference(), patient_name="First", **common)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Appointment.objects.create(reference=generate_reference(), patient_name="Second", **common)

    def test_pending_booking_expires_after_hold_window(self):
        reset_outboxes()
        appt = self._create_pending_booking(self._slots()[6])
        Appointment.objects.filter(pk=appt.pk).update(
            created_at=timezone.now() - timedelta(minutes=settings.PENDING_HOLD_MINUTES + 1)
        )
        resp = self.client.get(reverse("booking:verify_otp", args=[appt.reference]))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "booking/verify_unavailable.html")
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.Status.EXPIRED)
        self.assertTrue(AuditEvent.objects.filter(action="appointment.expired", target_reference=appt.reference).exists())
        self.assertIn(self._slots()[6], slots_for_date(self.clinic, self.profile.user_id, self.day))

    def test_verify_redirects_already_booked_booking(self):
        reset_outboxes()
        appt = self._create_pending_booking(self._slots()[0])
        Appointment.objects.filter(pk=appt.pk).update(status=Appointment.Status.BOOKED)
        resp = self.client.get(reverse("booking:verify_otp", args=[appt.reference]))
        self.assertRedirects(resp, reverse("booking:booking_confirmed", args=[appt.reference]))

    def test_resend_respects_cooldown_and_invalidates_old_code(self):
        reset_outboxes()
        appt = self._create_pending_booking(self._slots()[0])
        old_code = email_code(mail.outbox[0])
        first_challenge = OtpChallenge.objects.filter(appointment=appt, channel="email").get()

        resend_url = reverse("booking:resend_otp", args=[appt.reference, "email"])
        resp = self.client.get(resend_url)
        self.assertEqual(resp.status_code, 405)

        self.assertEqual(len(mail.outbox), 1)
        resp = self.client.post(resend_url)
        self.assertRedirects(resp, reverse("booking:verify_otp", args=[appt.reference]))
        self.assertEqual(len(mail.outbox), 2)

        # Old code no longer works.
        ok, error = verify_otp(appt, "email", old_code)
        if email_code(mail.outbox[1]) != old_code:
            self.assertFalse(ok)
            self.assertTrue("expired" in error or "Incorrect code" in error, error)
        first_challenge.refresh_from_db()
        self.assertLessEqual(first_challenge.expires_at, timezone.now())

        # Immediate second resend is blocked by the cooldown.
        resp = self.client.post(resend_url, follow=True)
        self.assertContains(resp, "Please wait")
        self.assertEqual(len(mail.outbox), 2)

        # Email is the only verification channel: SMS and unknown channels are 404.
        resp = self.client.post(reverse("booking:resend_otp", args=[appt.reference, "mobile"]))
        self.assertEqual(resp.status_code, 404)
        resp = self.client.post(reverse("booking:resend_otp", args=[appt.reference, "fax"]))
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(sms_codes(), [])

    def test_invalid_cancel_token_is_rejected(self):
        reset_outboxes()
        appt = self._create_pending_booking(self._slots()[0])
        Appointment.objects.filter(pk=appt.pk).update(status=Appointment.Status.BOOKED)
        resp = self.client.get(reverse("booking:cancel_booking", args=[appt.reference]) + "?token=not-a-real-token")
        self.assertEqual(resp.status_code, 403)
        self.assertContains(resp, "Link not valid", status_code=403)
        resp = self.client.post(reverse("booking:cancel_booking", args=[appt.reference]), {"token": "nope"})
        self.assertEqual(resp.status_code, 403)
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.Status.BOOKED)

    def _first_available(self):
        today = timezone.localdate()
        for day in (today, self.day):
            day_slots = slots_for_date(self.clinic, self.profile.user_id, day)
            if day_slots:
                return day_slots[0]
        return None

    def test_availability_helpers(self):
        self._slots()  # tomorrow must have free slots
        first = self._first_available()
        self.assertIsNotNone(first)
        self.assertEqual(next_available_for_clinician(self.clinic, self.profile.user_id), first)
        self.assertEqual(clinic_next_available(self.clinic), first)

        Appointment.objects.create(
            reference=generate_reference(),
            clinic=self.clinic,
            clinician=self.profile.user,
            patient_name="Occupant",
            mobile="+919841022005",
            email="occupant@example.com",
            scheduled_at=first,
            status=Appointment.Status.BOOKED,
        )
        today = timezone.localdate()
        booked_day = timezone.localdate(first)
        remaining = slots_for_date(self.clinic, self.profile.user_id, booked_day)
        self.assertNotIn(first, remaining)
        second = self._first_available()
        self.assertIsNotNone(second)
        self.assertGreater(second, first)
        self.assertEqual(next_available_for_clinician(self.clinic, self.profile.user_id), second)
        self.assertEqual(clinic_next_available(self.clinic), second)


@override_settings(**LOCMEM)
class BookingPublicPagesTests(TestCase):
    def setUp(self):
        cache.clear()
        reset_outboxes()
        self.clinic = make_clinic(name="Harbour Test Clinic")
        self.profile = make_clinician(self.clinic, username="dr.harbour", full_name="Dr. Harbour")

    def test_clinic_list_and_detail_show_approved_clinicians_only(self):
        make_clinician(
            self.clinic,
            username="dr.pending",
            full_name="Dr. Pending Person",
            status="pending",
            is_active=False,
        )
        resp = self.client.get(reverse("booking:clinic_list"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Harbour Test Clinic")
        self.assertContains(resp, "1 clinician available")

        resp = self.client.get(reverse("booking:clinic_detail", args=[self.clinic.slug]))
        self.assertContains(resp, "Dr. Harbour")
        self.assertNotContains(resp, "Dr. Pending Person")
        self.assertContains(resp, "See times")

    def test_inactive_clinic_is_hidden(self):
        self.clinic.is_active = False
        self.clinic.save(update_fields=["is_active"])
        resp = self.client.get(reverse("booking:clinic_list"))
        self.assertNotContains(resp, "Harbour Test Clinic")
        resp = self.client.get(reverse("booking:clinic_detail", args=[self.clinic.slug]))
        self.assertEqual(resp.status_code, 404)

    def test_out_of_range_date_falls_back_to_an_available_day(self):
        # A day outside the booking window falls back to the first calendar date.
        resp = self.client.get(
            reverse("booking:book_slot", args=[self.clinic.slug, self.profile.user_id]) + "?date=2000-01-01"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Pick a date")
        self.assertContains(resp, "Send verification code")
        # A day the clinic is closed shows the empty state instead of a booking form.
        closed_day = timezone.localdate() + timedelta(days=1)
        self.clinic.working_days = [(closed_day.weekday() + 1) % 7]
        self.clinic.save(update_fields=["working_days"])
        resp = self.client.get(
            reverse("booking:book_slot", args=[self.clinic.slug, self.profile.user_id])
            + f"?date={closed_day.isoformat()}"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "No free times on")
        self.assertContains(resp, "is closed on")
        self.assertNotContains(resp, "Send verification code")
