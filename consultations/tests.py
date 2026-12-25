from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ClinicianProfile
from audit.models import AuditEvent
from booking.models import Appointment
from booking.services import generate_reference
from consultations.models import ClinicianSession, Consultation, SessionAction
from consultations.services import finalize_stale_sessions, retry_pending_deliveries
from core.mail import DeliveryError
from core.sms import LocMemSMSBackend
from core.testutils import (
    PASSWORD,
    has_pdf_attachment,
    make_admin,
    make_clinician,
    make_clinic,
    reset_outboxes,
)

LOCMEM = {
    "EMAIL_BACKEND": "django.core.mail.backends.locmem.EmailBackend",
    "SMS_BACKEND": "core.sms.LocMemSMSBackend",
    "PASSWORD_HASHERS": ["django.contrib.auth.hashers.MD5PasswordHasher"],
}


class ClinicianPortalBase(TestCase):
    def setUp(self):
        cache.clear()
        reset_outboxes()
        self.clinic = make_clinic(name="Portal Clinic")
        self.admin = make_admin()
        self.profile = make_clinician(
            self.clinic, username="dr.portal", full_name="Dr. Portal", email="dr.portal@example.com"
        )
        self.doctor = Client()
        resp = self.doctor.post(reverse("accounts:login"), {"login_id": "dr.portal", "password": PASSWORD})
        self.assertRedirects(resp, reverse("clinician:dashboard"))
        self.session = ClinicianSession.objects.get(clinician=self.profile.user, ended_at__isnull=True)
        self.appointment = Appointment.objects.create(
            reference=generate_reference(),
            clinic=self.clinic,
            clinician=self.profile.user,
            patient_name="Ravi Kumar",
            mobile="+919841033001",
            email="ravi@example.com",
            age=45,
            gender="male",
            reason="Persistent cough",
            scheduled_at=timezone.now(),
            status=Appointment.Status.BOOKED,
            booked_at=timezone.now(),
        )

    def _check_in(self):
        resp = self.doctor.post(reverse("clinician:check_in", args=[self.appointment.pk]))
        self.assertRedirects(resp, reverse("clinician:dashboard"))
        self.appointment.refresh_from_db()
        self.assertEqual(self.appointment.status, Appointment.Status.CHECKED_IN)

    def _consult_post(self, **overrides):
        data = {
            "prescription": "Tab. Azithromycin 500 mg — 1 tablet once daily for 3 days.\nSteam inhalation twice daily.",
            "advice": "Rest, drink warm fluids, return if fever persists beyond 48 hours.",
            "notes": "Chest clear on auscultation. No known drug allergies.",
        }
        data.update(overrides)
        return self.doctor.post(reverse("clinician:consult", args=[self.appointment.pk]), data)


@override_settings(**LOCMEM)
class ConsultationWorkflowTests(ClinicianPortalBase):
    def test_check_in_consultation_patient_pdf_and_session_report(self):
        # Dashboard lists today's appointment.
        resp = self.doctor.get(reverse("clinician:dashboard"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Ravi Kumar")
        self.assertContains(resp, "Portal Clinic")

        # A consultation cannot start before check-in.
        resp = self.doctor.get(reverse("clinician:consult", args=[self.appointment.pk]), follow=True)
        self.assertContains(resp, "check the patient in")

        reset_outboxes()
        self._check_in()
        self.assertTrue(
            SessionAction.objects.filter(session=self.session, action="check_in", appointment_reference=self.appointment.reference).exists()
        )
        self.assertTrue(AuditEvent.objects.filter(action="appointment.checked_in", clinic=self.clinic).exists())
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(len(LocMemSMSBackend.outbox), 0)

        resp = self.doctor.get(reverse("clinician:consult", args=[self.appointment.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Record consultation for Ravi Kumar")
        self.assertContains(resp, "Prescription")

        # Empty prescription is rejected and nothing is saved / sent.
        reset_outboxes()
        resp = self._consult_post(prescription="   ")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Consultation.objects.exists())
        self.assertEqual(len(mail.outbox), 0)
        self.appointment.refresh_from_db()
        self.assertEqual(self.appointment.status, Appointment.Status.CHECKED_IN)

        # Valid submission → consultation saved, appointment completed, patient PDF emailed.
        resp = self._consult_post()
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "consultations/consult_saved.html")
        self.assertContains(resp, "Consultation recorded")
        self.assertContains(resp, "PDF sent")

        self.appointment.refresh_from_db()
        self.assertEqual(self.appointment.status, Appointment.Status.COMPLETED)
        self.assertIsNotNone(self.appointment.completed_at)
        consultation = Consultation.objects.get(appointment=self.appointment)
        self.assertEqual(consultation.clinician, self.profile.user)
        self.assertEqual(consultation.session, self.session)
        self.assertIn("Azithromycin", consultation.prescription)
        self.assertIn("warm fluids", consultation.advice)
        self.assertIn("Chest clear", consultation.notes)
        self.assertIsNotNone(consultation.patient_pdf_sent_at)
        self.assertEqual(consultation.patient_pdf_attempts, 1)
        self.assertEqual(consultation.patient_pdf_last_error, "")

        # Patient email: PDF attachment + web link.
        self.assertEqual(len(mail.outbox), 1)
        patient_mail = mail.outbox[0]
        self.assertEqual(patient_mail.to, ["ravi@example.com"])
        self.assertIn("consultation record", patient_mail.subject.lower())
        self.assertIn(self.appointment.reference, patient_mail.body)
        self.assertTrue(has_pdf_attachment(patient_mail))
        mime = patient_mail.message()
        pdf_parts = [part for part in mime.walk() if part.get_content_type() == "application/pdf"]
        self.assertEqual(len(pdf_parts), 1)
        self.assertTrue(pdf_parts[0].get_payload(decode=True).startswith(b"%PDF"))

        # SMS download link.
        self.assertEqual(len(LocMemSMSBackend.outbox), 1)
        self.assertEqual(LocMemSMSBackend.outbox[0]["to"], "+919841033001")
        self.assertIn("Consultation record", LocMemSMSBackend.outbox[0]["message"])

        # Session actions and audit events.
        actions = list(self.session.actions.values_list("action", flat=True))
        self.assertIn("consultation_saved", actions)
        self.assertIn("patient_pdf_sent", actions)
        self.assertTrue(AuditEvent.objects.filter(action="consultation.completed", target_reference=self.appointment.reference).exists())
        self.assertTrue(AuditEvent.objects.filter(action="consultation.pdf_emailed").exists())

        # The PDF download link from the page works without login.
        parts = urlsplit(resp.context["download_url"])
        self.assertEqual(parts.path, reverse("records:patient_consultation_pdf", args=[consultation.pk]))
        self.assertIn("token", parse_qs(parts.query))
        patient_client = Client()
        resp = patient_client.get(resp.context["download_url"])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")
        self.assertIn("inline", resp["Content-Disposition"])
        self.assertTrue(resp.content.startswith(b"%PDF"))
        self.assertIn("no-store", resp["Cache-Control"])

        resp = patient_client.get(resp.wsgi_request.get_full_path() + "&download=1")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("attachment", resp["Content-Disposition"])
        self.assertIn(self.appointment.reference, resp["Content-Disposition"])

        # Clinician consultation detail page shows content and delivery status.
        detail_url = reverse("clinician:consultation_detail", args=[consultation.pk])
        resp = self.doctor.get(detail_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Azithromycin")
        self.assertContains(resp, "warm fluids")
        self.assertContains(resp, "Chest clear")
        self.assertContains(resp, "Emailed")

        # Re-opening the consult URL redirects to the saved consultation.
        resp = self.doctor.get(reverse("clinician:consult", args=[self.appointment.pk]))
        self.assertRedirects(resp, detail_url)
        resp = self.doctor.post(
            reverse("clinician:consult", args=[self.appointment.pk]), {"prescription": "Duplicate attempt"}
        )
        self.assertRedirects(resp, detail_url)
        self.assertEqual(Consultation.objects.count(), 1)

        # ----- End shift: report PDF generated, emailed, downloadable -----
        reset_outboxes()
        resp = self.doctor.post(reverse("clinician:end_shift"))
        self.assertEqual(resp.status_code, 302)
        self.session.refresh_from_db()
        self.assertIsNotNone(self.session.ended_at)
        self.assertEqual(self.session.end_reason, ClinicianSession.EndReason.LOGOUT)
        self.assertIsNotNone(self.session.pdf_sent_at)
        self.assertEqual(self.session.pdf_attempts, 1)

        # Signed out.
        self.assertNotIn("_auth_user_id", self.doctor.session)
        resp = self.doctor.get(reverse("clinician:dashboard"))
        self.assertRedirects(resp, reverse("accounts:login"))

        # Session report email to the clinician with PDF attachment and a link.
        self.assertEqual(len(mail.outbox), 1)
        report_mail = mail.outbox[0]
        self.assertEqual(report_mail.to, ["dr.portal@example.com"])
        self.assertIn("Session report", report_mail.subject)
        self.assertTrue(has_pdf_attachment(report_mail))
        self.assertIn("/clinician/session-closed/", report_mail.body)

        # Session closed landing page (token protected).
        closed_url = resp_url = None
        # Follow the redirect from end_shift: re-run with a fresh login would be
        # heavy, so build the URL from the emailed link instead.
        for line in report_mail.body.splitlines():
            if "/clinician/session-closed/" in line:
                closed_url = line.strip()
                break
        self.assertIsNotNone(closed_url)
        resp = Client().get(closed_url)
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "records/session_closed.html")
        self.assertContains(resp, "Shift ended")
        self.assertContains(resp, "Dr. Portal")
        self.assertContains(resp, "Signed out by clinician")
        self.assertContains(resp, "1")  # consultation count / actions
        download_url = resp.context["download_url"]
        self.assertTrue(download_url.startswith(reverse("records:session_report_pdf", args=[self.session.pk])))
        resp_pdf = Client().get(download_url)
        self.assertEqual(resp_pdf.status_code, 200)
        self.assertTrue(resp_pdf.content.startswith(b"%PDF"))
        self.assertIn("inline", resp_pdf["Content-Disposition"])
        resp_pdf = Client().get(download_url + "&download=1")
        self.assertEqual(resp_pdf.status_code, 200)
        self.assertIn("attachment", resp_pdf["Content-Disposition"])

        # Session closed page rejects a missing / tampered token.
        self.assertEqual(Client().get(reverse("records:session_closed", args=[self.session.pk])).status_code, 403)
        self.assertEqual(Client().get(download_url.replace("token=", "token=x")).status_code, 403)

        self.assertTrue(AuditEvent.objects.filter(action="session.ended", clinic=self.clinic).exists())
        self.assertTrue(AuditEvent.objects.filter(action="session.pdf_emailed").exists())

    def test_patient_pdf_failure_is_retried_by_job(self):
        self._check_in()
        reset_outboxes()
        with patch("consultations.services.send_email", side_effect=DeliveryError("SMTP down")):
            resp = self._consult_post()
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "consultations/consult_saved.html")
        self.assertContains(resp, "Retry pending")

        consultation = Consultation.objects.get(appointment=self.appointment)
        self.assertIsNone(consultation.patient_pdf_sent_at)
        self.assertEqual(consultation.patient_pdf_attempts, 1)
        self.assertIn("SMTP down", consultation.patient_pdf_last_error)
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(AuditEvent.objects.filter(action="consultation.pdf_failed").exists())
        self.assertTrue(SessionAction.objects.filter(session=self.session, action="patient_pdf_failed").exists())
        self.appointment.refresh_from_db()
        self.assertEqual(self.appointment.status, Appointment.Status.COMPLETED)

        # Consultation detail shows the pending state.
        resp = self.doctor.get(reverse("clinician:consultation_detail", args=[consultation.pk]))
        self.assertContains(resp, "Pending")

        # Retry job delivers without another SMS hiccup.
        summary = retry_pending_deliveries()
        self.assertIn("delivered 1", summary)
        consultation.refresh_from_db()
        self.assertIsNotNone(consultation.patient_pdf_sent_at)
        self.assertEqual(consultation.patient_pdf_attempts, 2)
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(has_pdf_attachment(mail.outbox[0]))

        # Second retry does nothing.
        self.assertIn("delivered 0", retry_pending_deliveries())

    def test_session_report_failure_is_retried_and_page_still_works(self):
        self._check_in()
        self._consult_post()
        reset_outboxes()
        with patch("consultations.services.send_email", side_effect=DeliveryError("SMTP down")):
            resp = self.doctor.post(reverse("clinician:end_shift"))
        self.assertEqual(resp.status_code, 302)
        self.session.refresh_from_db()
        self.assertIsNone(self.session.pdf_sent_at)
        self.assertEqual(self.session.pdf_attempts, 1)
        self.assertIn("SMTP down", self.session.pdf_last_error)
        self.assertTrue(AuditEvent.objects.filter(action="session.pdf_failed").exists())

        # Landing page warns that the email is pending but still offers the PDF.
        page = Client().get(resp.url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "being prepared")
        pdf = Client().get(page.context["download_url"])
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.content.startswith(b"%PDF"))

        summary = retry_pending_deliveries()
        self.assertIn("delivered 1", summary)
        self.session.refresh_from_db()
        self.assertIsNotNone(self.session.pdf_sent_at)
        self.assertEqual(self.session.pdf_attempts, 2)
        self.assertTrue(any(has_pdf_attachment(m) for m in mail.outbox))

    def test_patient_pdf_link_expires_after_retention(self):
        self._check_in()
        self._consult_post()
        consultation = Consultation.objects.get(appointment=self.appointment)
        resp = self.doctor.get(reverse("clinician:consultation_detail", args=[consultation.pk]))
        url = resp.context["download_url"]
        self.assertEqual(Client().get(url).status_code, 200)

        # Tokens are signed with the retention window as max_age.
        from core.tokens import read_token

        token = parse_qs(urlsplit(url).query)["token"][0]
        self.assertIsNotNone(read_token("consultation_pdf", token, max_age=settings.DATA_RETENTION_HOURS * 3600))
        self.assertIsNone(read_token("consultation_pdf", token, max_age=-1))

        # Simulate the clock moving beyond the retention window.
        import django.core.signing as signing

        real_time = signing.time.time
        future = real_time() + settings.DATA_RETENTION_HOURS * 3600 + 60
        with patch("django.core.signing.time.time", return_value=future):
            expired = Client().get(url)
        self.assertEqual(expired.status_code, 403)
        self.assertContains(expired, "invalid or has expired", status_code=403)

    def test_patient_pdf_link_is_scoped_to_one_consultation(self):
        self._check_in()
        self._consult_post()
        first = Consultation.objects.get(appointment=self.appointment)
        resp = self.doctor.get(reverse("clinician:consultation_detail", args=[first.pk]))
        first_url = resp.context["download_url"]

        second_appt = Appointment.objects.create(
            reference=generate_reference(),
            clinic=self.clinic,
            clinician=self.profile.user,
            patient_name="Second Patient",
            mobile="+919841033002",
            email="second@example.com",
            scheduled_at=timezone.now(),
            status=Appointment.Status.CHECKED_IN,
            checked_in_at=timezone.now(),
            booked_at=timezone.now(),
        )
        self.doctor.post(
            reverse("clinician:consult", args=[second_appt.pk]),
            {"prescription": "Paracetamol 650 mg as needed."},
        )
        second = Consultation.objects.get(appointment=second_appt)
        token = parse_qs(urlsplit(first_url).query)["token"][0]

        # A token issued for consultation 1 cannot download consultation 2.
        resp = Client().get(reverse("records:patient_consultation_pdf", args=[second.pk]) + f"?token={token}")
        self.assertEqual(resp.status_code, 403)

        # Tampered token and unknown consultation.
        resp = Client().get(reverse("records:patient_consultation_pdf", args=[first.pk]) + "?token=abc")
        self.assertEqual(resp.status_code, 403)
        detail = self.doctor.get(reverse("clinician:consultation_detail", args=[second.pk]))
        second_token = parse_qs(urlsplit(detail.context["download_url"]).query)["token"][0]
        self.assertEqual(
            Client().get(reverse("records:patient_consultation_pdf", args=[second.pk]) + f"?token={second_token}").status_code,
            200,
        )
        second_pk = second.pk
        second.delete()
        resp = Client().get(reverse("records:patient_consultation_pdf", args=[second_pk]) + f"?token={second_token}")
        self.assertEqual(resp.status_code, 404)
        self.assertContains(resp, "no longer stored", status_code=404)
        # A token for a deleted record still cannot unlock the other record.
        self.assertEqual(
            Client().get(reverse("records:patient_consultation_pdf", args=[first.pk]) + f"?token={second_token}").status_code,
            403,
        )

    def test_other_clinician_cannot_see_appointment_or_consultation(self):
        self._check_in()
        self._consult_post()
        consultation = Consultation.objects.get(appointment=self.appointment)
        other = make_clinician(self.clinic, username="dr.other", full_name="Dr. Other")
        self.assertEqual(other.status, ClinicianProfile.Status.APPROVED)
        other_client = Client()
        other_client.post(reverse("accounts:login"), {"login_id": "dr.other", "password": PASSWORD})

        resp = other_client.post(reverse("clinician:check_in", args=[self.appointment.pk]))
        self.assertEqual(resp.status_code, 404)
        resp = other_client.get(reverse("clinician:consult", args=[self.appointment.pk]))
        self.assertEqual(resp.status_code, 404)
        resp = other_client.get(reverse("clinician:consultation_detail", args=[consultation.pk]))
        self.assertEqual(resp.status_code, 404)

    def test_check_in_only_on_the_day_and_only_booked(self):
        tomorrow = self.appointment
        Appointment.objects.filter(pk=tomorrow.pk).update(scheduled_at=timezone.now() + timedelta(days=1))
        resp = self.doctor.post(reverse("clinician:check_in", args=[tomorrow.pk]), follow=True)
        self.assertContains(resp, "Check-in opens on the day of the appointment")
        tomorrow.refresh_from_db()
        self.assertEqual(tomorrow.status, Appointment.Status.BOOKED)

        # Cannot check in a cancelled appointment.
        Appointment.objects.filter(pk=tomorrow.pk).update(status=Appointment.Status.CANCELLED)
        resp = self.doctor.post(reverse("clinician:check_in", args=[tomorrow.pk]), follow=True)
        self.assertContains(resp, "Only booked appointments can be checked in")
        self.assertFalse(SessionAction.objects.filter(session=self.session, action="check_in").exists())

    def test_anonymous_and_admin_cannot_use_clinician_portal(self):
        anon = Client()
        for url in (
            reverse("clinician:dashboard"),
            reverse("clinician:consult", args=[self.appointment.pk]),
            reverse("clinician:consultation_detail", args=[1]),
        ):
            resp = anon.get(url)
            self.assertRedirects(resp, reverse("accounts:login"))
        anon_resp = anon.post(reverse("clinician:end_shift"))
        self.assertEqual(anon_resp.status_code, 302)
        self.assertEqual(AuditEvent.objects.filter(action="session.ended").count(), 0)

        admin_client = Client()
        admin_client.force_login(self.admin)
        resp = admin_client.get(reverse("clinician:dashboard"))
        # An admin has no ClinicianSession → decorator logs them out / redirects to login.
        self.assertEqual(resp.status_code, 302)


@override_settings(**LOCMEM)
class StaleSessionTests(TestCase):
    def setUp(self):
        cache.clear()
        reset_outboxes()
        self.clinic = make_clinic(name="Stale Clinic")
        self.profile = make_clinician(self.clinic, username="dr.stale", full_name="Dr. Stale")
        self.doctor = Client()
        self.doctor.post(reverse("accounts:login"), {"login_id": "dr.stale", "password": PASSWORD})
        self.session = ClinicianSession.objects.get(clinician=self.profile.user, ended_at__isnull=True)

    def test_stale_session_is_auto_closed_with_report_and_user_signed_out(self):
        old = timezone.now() - timedelta(hours=settings.SHIFT_TIMEOUT_HOURS, minutes=5)
        ClinicianSession.objects.filter(pk=self.session.pk).update(login_at=old)
        reset_outboxes()

        summary = finalize_stale_sessions()
        self.assertIn("auto-closed 1", summary)
        self.session.refresh_from_db()
        self.assertIsNotNone(self.session.ended_at)
        self.assertEqual(self.session.end_reason, ClinicianSession.EndReason.TIMEOUT)
        self.assertIsNotNone(self.session.pdf_sent_at)
        self.assertTrue(any(has_pdf_attachment(m) for m in mail.outbox))
        event = AuditEvent.objects.get(action="session.auto_closed")
        self.assertEqual(event.actor_type, AuditEvent.ActorType.SYSTEM)
        self.assertEqual(event.clinic, self.clinic)

        # The clinician's browser session can no longer reach the portal.
        resp = self.doctor.get(reverse("clinician:dashboard"))
        self.assertRedirects(resp, reverse("accounts:login"))
        self.assertNotIn("_auth_user_id", self.doctor.session)

        # Running again is a no-op.
        self.assertIn("auto-closed 0", finalize_stale_sessions())

    def test_recent_session_is_left_open(self):
        self.assertIn("auto-closed 0", finalize_stale_sessions())
        self.session.refresh_from_db()
        self.assertIsNone(self.session.ended_at)

    def test_new_login_closes_previous_open_session(self):
        reset_outboxes()
        second_client = Client()
        resp = second_client.post(reverse("accounts:login"), {"login_id": "dr.stale", "password": PASSWORD})
        self.assertRedirects(resp, reverse("clinician:dashboard"))
        self.session.refresh_from_db()
        self.assertIsNotNone(self.session.ended_at)
        self.assertEqual(self.session.end_reason, ClinicianSession.EndReason.SYSTEM)
        self.assertEqual(ClinicianSession.objects.filter(clinician=self.profile.user, ended_at__isnull=True).count(), 1)

        # The first browser can't use the portal any more; the second can.
        resp = self.doctor.get(reverse("clinician:dashboard"))
        self.assertRedirects(resp, reverse("accounts:login"))
        self.assertEqual(second_client.get(reverse("clinician:dashboard")).status_code, 200)
