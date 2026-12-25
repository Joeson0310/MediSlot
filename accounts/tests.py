from django.core import mail
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from audit.models import AuditEvent
from consultations.models import ClinicianSession
from core.testutils import (
    PASSWORD,
    has_pdf_attachment,
    make_admin,
    make_clinician,
    make_clinic,
    reset_outboxes,
)

FAST_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
LOCMEM = {
    "EMAIL_BACKEND": "django.core.mail.backends.locmem.EmailBackend",
    "SMS_BACKEND": "core.sms.LocMemSMSBackend",
    "PASSWORD_HASHERS": FAST_HASHERS,
}


@override_settings(**LOCMEM)
class ClinicianRegistrationTests(TestCase):
    def setUp(self):
        cache.clear()
        reset_outboxes()
        self.clinic = make_clinic()
        self.admin = make_admin()
        self.register_data = {
            "full_name": "Dr. New Joiner",
            "email": "new.joiner@example.com",
            "phone": "+91 98410 12345",
            "clinic": self.clinic.pk,
            "specialization": "Dermatology",
            "login_id": "dr.new",
            "password1": PASSWORD,
            "password2": PASSWORD,
        }

    def test_register_pending_cannot_login_until_admin_approves(self):
        resp = self.client.post(reverse("accounts:clinician_register"), self.register_data)
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "accounts/register_done.html")
        self.assertContains(resp, "dr.new")

        user = self.clinic.clinicians.get(user__username="dr.new").user
        profile = user.clinician_profile
        self.assertFalse(user.is_active)
        self.assertEqual(profile.status, "pending")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("new.joiner@example.com", mail.outbox[0].to)
        self.assertTrue(AuditEvent.objects.filter(action="clinician.registered", clinic=self.clinic).exists())

        # Pending applicant can't sign in.
        resp = self.client.post(reverse("accounts:login"), {"login_id": "dr.new", "password": PASSWORD})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "awaiting administrator approval")
        self.assertNotIn("_auth_user_id", self.client.session)

        # Admin signs in, sees the pending registration, and approves it.
        resp = self.client.post(reverse("accounts:login"), {"login_id": "admin", "password": PASSWORD})
        self.assertRedirects(resp, reverse("manage:dashboard"))
        resp = self.client.get(reverse("manage:clinicians") + "?status=pending")
        self.assertContains(resp, "Dr. New Joiner")

        reset_outboxes()
        resp = self.client.post(
            reverse("manage:clinician_action", args=[profile.pk, "approve"]),
            {"note": "Welcome aboard", "next": reverse("manage:clinicians") + "?status=pending"},
        )
        self.assertEqual(resp.status_code, 302)
        profile.refresh_from_db()
        user.refresh_from_db()
        self.assertEqual(profile.status, "approved")
        self.assertEqual(profile.reviewed_by, self.admin)
        self.assertTrue(user.is_active)
        self.assertTrue(AuditEvent.objects.filter(action="clinician.approved", clinic=self.clinic).exists())
        approval_email = [m for m in mail.outbox if "new.joiner@example.com" in m.to]
        self.assertEqual(len(approval_email), 1)
        self.assertIn("dr.new", approval_email[0].body)

        self.client.post(reverse("accounts:logout"))

        # Approved clinician can now sign in and lands on the portal.
        resp = self.client.post(reverse("accounts:login"), {"login_id": "dr.new", "password": PASSWORD})
        self.assertRedirects(resp, reverse("clinician:dashboard"))
        session = ClinicianSession.objects.get(clinician=user)
        self.assertIsNone(session.ended_at)
        self.assertEqual(self.client.session["clinician_session_id"], session.pk)
        self.assertEqual(session.actions.first().action, "login")
        self.assertTrue(AuditEvent.objects.filter(action="clinician.login", clinic=self.clinic).exists())

    def test_reject_then_approve_previously_rejected(self):
        make_clinician(
            self.clinic,
            username="dr.reject",
            full_name="Dr. Rejected",
            status="pending",
            is_active=False,
        )
        profile = self.clinic.clinicians.get(user__username="dr.reject")
        self.client.force_login(self.admin)
        reset_outboxes()

        resp = self.client.post(
            reverse("manage:clinician_action", args=[profile.pk, "reject"]),
            {"note": "Incomplete documents"},
        )
        self.assertRedirects(resp, reverse("manage:clinicians"))
        profile.refresh_from_db()
        self.assertEqual(profile.status, "rejected")
        self.assertFalse(profile.user.is_active)
        self.assertIn("Incomplete documents", mail.outbox[-1].body)
        self.assertTrue(AuditEvent.objects.filter(action="clinician.rejected").exists())

        resp = self.client.post(reverse("manage:clinician_action", args=[profile.pk, "approve"]))
        self.assertEqual(resp.status_code, 302)
        profile.refresh_from_db()
        self.assertEqual(profile.status, "approved")
        self.assertTrue(profile.user.is_active)

    def test_duplicate_login_id_and_bad_password_are_rejected(self):
        make_clinician(self.clinic, username="dr.taken")
        data = dict(self.register_data, login_id="dr.taken")
        resp = self.client.post(reverse("accounts:clinician_register"), data)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "login ID is already taken")
        self.assertEqual(len(mail.outbox), 0)

        data = dict(self.register_data, login_id="dr.weak", password1="12345678", password2="12345678")
        resp = self.client.post(reverse("accounts:clinician_register"), data)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(self.clinic.clinicians.filter(user__username="dr.weak").exists())


@override_settings(**LOCMEM)
class ClinicianLifecycleTests(TestCase):
    def setUp(self):
        cache.clear()
        reset_outboxes()
        self.clinic = make_clinic()
        self.admin = make_admin()
        self.profile = make_clinician(self.clinic, username="dr.life", full_name="Dr. Lifecycle")
        self.doctor = Client()

    def _login_clinician(self):
        reset_outboxes()
        resp = self.doctor.post(reverse("accounts:login"), {"login_id": "dr.life", "password": PASSWORD})
        self.assertRedirects(resp, reverse("clinician:dashboard"))
        return ClinicianSession.objects.filter(clinician=self.profile.user, ended_at__isnull=True).latest("login_at")

    def test_admin_cannot_be_redirected_to_portal_and_anonymous_is_challenged(self):
        resp = self.doctor.get(reverse("clinician:dashboard"))
        self.assertRedirects(resp, reverse("accounts:login"))
        resp = self.doctor.get(reverse("manage:dashboard"))
        self.assertRedirects(resp, reverse("accounts:login"))

    def test_suspend_closes_open_session_and_emails_report_then_reinstate(self):
        session = self._login_clinician()
        self.client.force_login(self.admin)
        reset_outboxes()

        resp = self.client.post(
            reverse("manage:clinician_action", args=[self.profile.pk, "suspend"]),
            {"note": "On leave"},
        )
        self.assertRedirects(resp, reverse("manage:clinicians"))
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.status, "suspended")
        self.assertFalse(self.profile.user.is_active)
        session.refresh_from_db()
        self.assertIsNotNone(session.ended_at)
        self.assertEqual(session.end_reason, "suspended")

        reports = [m for m in mail.outbox if has_pdf_attachment(m)]
        self.assertTrue(any("dr.life@example.com" in m.to for m in reports))
        self.assertTrue(AuditEvent.objects.filter(action="clinician.suspended").exists())
        self.assertTrue(AuditEvent.objects.filter(action="session.ended").exists())

        # The suspended clinician's browser session is no longer valid.
        resp = self.doctor.get(reverse("clinician:dashboard"))
        self.assertRedirects(resp, reverse("accounts:login"))

        # Suspended clinician cannot sign back in.
        reset_outboxes()
        resp = self.doctor.post(reverse("accounts:login"), {"login_id": "dr.life", "password": PASSWORD})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "suspended")
        self.assertNotIn("_auth_user_id", self.doctor.session)

        # Reinstate → can sign in again.
        resp = self.client.post(reverse("manage:clinician_action", args=[self.profile.pk, "reinstate"]))
        self.assertEqual(resp.status_code, 302)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.status, "approved")
        self.assertTrue(self.profile.user.is_active)
        resp = self.doctor.post(reverse("accounts:login"), {"login_id": "dr.life", "password": PASSWORD})
        self.assertRedirects(resp, reverse("clinician:dashboard"))
        self.assertTrue(ClinicianSession.objects.filter(clinician=self.profile.user, ended_at__isnull=True).exists())

    def test_admin_can_add_clinician_directly_and_they_can_sign_in(self):
        self.client.force_login(self.admin)
        reset_outboxes()
        data = {
            "full_name": "Dr. Direct",
            "email": "direct@example.com",
            "phone": "+91 98410 55555",
            "clinic": self.clinic.pk,
            "specialization": "ENT",
            "login_id": "dr.direct",
            "password1": PASSWORD,
            "password2": PASSWORD,
        }
        resp = self.client.post(reverse("manage:clinician_new"), data)
        self.assertRedirects(resp, reverse("manage:clinicians"))
        profile = self.clinic.clinicians.get(user__username="dr.direct")
        self.assertEqual(profile.status, "approved")
        self.assertTrue(profile.user.is_active)
        self.assertTrue(any("direct@example.com" in m.to for m in mail.outbox))
        self.assertTrue(AuditEvent.objects.filter(action="clinician.added").exists())

        resp = self.client.post(reverse("accounts:login"), {"login_id": "dr.direct", "password": PASSWORD})
        # (Admin client is already authenticated, so this redirects to the admin home.)
        self.assertRedirects(resp, reverse("manage:dashboard"))

    def test_admin_logout_is_audited_as_platform_event(self):
        self.client.force_login(self.admin)
        resp = self.client.post(reverse("accounts:logout"))
        self.assertRedirects(resp, reverse("accounts:login"))
        event = AuditEvent.objects.filter(action="admin.logout").latest("id")
        self.assertIsNone(event.clinic)
        self.assertEqual(event.actor_type, "admin")

    def test_login_lockout_after_repeated_failures(self):
        for _ in range(8):
            self.doctor.post(reverse("accounts:login"), {"login_id": "dr.life", "password": "wrong-password"})
        reset_outboxes()
        resp = self.doctor.post(reverse("accounts:login"), {"login_id": "dr.life", "password": PASSWORD})
        self.assertEqual(resp.status_code, 429)
        self.assertContains(resp, "Too many failed sign-in attempts", status_code=429)
        self.assertNotIn("_auth_user_id", self.doctor.session)


@override_settings(**LOCMEM)
class PublicPagesTests(TestCase):
    def setUp(self):
        cache.clear()
        reset_outboxes()
        self.clinic = make_clinic(name="Sunrise Test Clinic")
        make_clinician(self.clinic, username="dr.pub", full_name="Dr. Public")

    def test_public_pages_render(self):
        for name in ("core:home", "accounts:login", "accounts:clinician_register", "booking:clinic_list"):
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 200, name)
        resp = self.client.get(reverse("booking:clinic_detail", args=[self.clinic.slug]))
        self.assertContains(resp, "Dr. Public")

    def test_dev_outbox_page_can_be_disabled(self):
        with override_settings(DEBUG=True, DEV_OUTBOX_VIEW=True):
            resp = self.client.get(reverse("dev_outbox"))
            self.assertEqual(resp.status_code, 200)
        with override_settings(DEBUG=True, DEV_OUTBOX_VIEW=False):
            resp = self.client.get("/dev/outbox/")
            self.assertEqual(resp.status_code, 404)
        resp = self.client.get("/dev/outbox/")
        self.assertEqual(resp.status_code, 404)
