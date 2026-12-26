import json
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from audit import services as audit
from audit.models import AuditEvent
from booking.models import Appointment, OtpChallenge
from booking.services import generate_reference
from consultations.models import ClinicianSession, Consultation
from core import jobs as jobs_module
from core.jobs import Job, get_job, get_jobs, is_due, run_due_jobs, run_job
from core.mail import send_email
from core.maintenance import purge_expired_data
from core.models import JobRun
from core.sms import send_sms
from core.testutils import make_clinician, make_clinic, reset_outboxes
from core.tokens import make_token, read_token

LOCMEM = {
    "EMAIL_BACKEND": "django.core.mail.backends.locmem.EmailBackend",
    "SMS_BACKEND": "core.sms.LocMemSMSBackend",
    "PASSWORD_HASHERS": ["django.contrib.auth.hashers.MD5PasswordHasher"],
}


def _job_success():
    return "all good"


def _job_fail():
    raise RuntimeError("boom")


class TokenTests(TestCase):
    def test_round_trip_and_purpose_binding(self):
        token = make_token("consultation_pdf", consultation_id=7)
        self.assertEqual(read_token("consultation_pdf", token), {"consultation_id": 7})
        # A token for one purpose is rejected for every other purpose.
        self.assertIsNone(read_token("session_report", token))
        self.assertIsNone(read_token("cancel_booking", token))
        # Tampering is rejected.
        self.assertIsNone(read_token("consultation_pdf", token + "x"))
        self.assertIsNone(read_token("consultation_pdf", "garbage"))
        self.assertIsNone(read_token("consultation_pdf", ""))
        self.assertIsNone(read_token("consultation_pdf", None))

    def test_max_age(self):
        token = make_token("session_report", session_id=3)
        self.assertIsNotNone(read_token("session_report", token, max_age=3600))
        self.assertIsNone(read_token("session_report", token, max_age=-1))


@override_settings(
    DEBUG=True,
    DEV_OUTBOX_VIEW=True,
    EMAIL_BACKEND="core.mail_backends.OutboxEmailBackend",
    SMS_BACKEND="core.sms.OutboxSMSBackend",
)
class DevOutboxTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.override = override_settings(OUTBOX_DIR=self.tmp.name)
        self.override.enable()
        self.addCleanup(self.override.disable)

    def test_outbox_email_backend_writes_files_and_dev_outbox_serves_them(self):
        send_email(
            to="patient@example.com",
            subject="Your record is ready",
            text_body="Hello,\nYour PDF is attached.",
            html_body="<p>Hello,<br>Your PDF is attached.</p>",
            attachments=[("consultation-MS-AAAA-BBBB.pdf", b"%PDF-1.4 test payload", "application/pdf")],
        )

        emails_dir = Path(self.tmp.name) / "emails"
        eml_files = list(emails_dir.glob("*.eml"))
        json_files = list(emails_dir.glob("*.json"))
        self.assertEqual(len(eml_files), 1)
        self.assertEqual(len(json_files), 1)
        sidecar = json.loads(json_files[0].read_text(encoding="utf-8"))
        self.assertEqual(sidecar["to"], ["patient@example.com"])
        self.assertEqual(sidecar["subject"], "Your record is ready")
        self.assertEqual(len(sidecar["attachments"]), 1)
        attachment = sidecar["attachments"][0]
        self.assertEqual(attachment["filename"], "consultation-MS-AAAA-BBBB.pdf")
        self.assertTrue(attachment["path"].startswith("attachments/"))
        self.assertEqual(attachment["mimetype"], "application/pdf")
        self.assertEqual(attachment["size"], len(b"%PDF-1.4 test payload"))
        self.assertTrue(any(alt["mimetype"] == "text/html" for alt in sidecar["alternatives"]))
        stored = emails_dir / attachment["path"]
        self.assertEqual(stored.read_bytes(), b"%PDF-1.4 test payload")

        resp = self.client.get(reverse("dev_outbox"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Your record is ready")
        self.assertContains(resp, "patient@example.com")
        self.assertContains(resp, "consultation-MS-AAAA-BBBB.pdf")
        self.assertContains(resp, f'/dev/outbox/{attachment["path"]}')

        resp = self.client.get(f'/dev/outbox/{attachment["path"]}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")
        self.assertEqual(b"".join(resp.streaming_content), b"%PDF-1.4 test payload")

        # Path traversal / missing attachments are 404s.
        self.assertEqual(self.client.get("/dev/outbox/attachments/..%2F..%2Femails%2Fx.json").status_code, 404)
        self.assertEqual(self.client.get("/dev/outbox/attachments/missing.pdf").status_code, 404)

    def test_outbox_sms_backend_and_page(self):
        self.assertTrue(send_sms("+91 98410 12345", "Your verification code is 123456"))
        sms_path = Path(self.tmp.name) / "sms" / "messages.jsonl"
        self.assertTrue(sms_path.is_file())
        entries = [json.loads(line) for line in sms_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["to"], "+919841012345")
        self.assertIn("123456", entries[0]["message"])

        resp = self.client.get(reverse("dev_outbox"))
        self.assertContains(resp, "+919841012345")
        self.assertContains(resp, "Your verification code is 123456")

    def test_empty_outbox_renders(self):
        resp = self.client.get(reverse("dev_outbox"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "No emails yet")
        self.assertContains(resp, "No SMS yet")


@override_settings(
    DEBUG=True,
    DEV_OUTBOX_VIEW=True,
    EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend",
)
class FailingBackendTests(TestCase):
    def test_smtp_backend_failure_is_wrapped_as_delivery_error(self):
        # No SMTP server is running for localhost:1025 in the test environment.
        with override_settings(
            EMAIL_HOST="127.0.0.1", EMAIL_PORT=1, EMAIL_TIMEOUT=1, EMAIL_USE_TLS=False, EMAIL_USE_SSL=False
        ):
            from core.mail import DeliveryError

            with self.assertRaises(DeliveryError):
                send_email(to="someone@example.com", subject="Test", text_body="Body")


@override_settings(**LOCMEM)
class JobRunnerTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_registered_jobs_have_expected_intervals(self):
        by_name = {job.name: job for job in get_jobs()}
        self.assertEqual(
            set(by_name),
            {
                "send_audit_digests",
                "finalize_stale_sessions",
                "retry_pending_deliveries",
                "expire_pending_appointments",
                "mark_no_shows",
                "purge_expired_data",
            },
        )
        self.assertEqual(by_name["send_audit_digests"].interval, timedelta(minutes=240))
        self.assertEqual(by_name["send_audit_digests"].retry, timedelta(minutes=5))
        self.assertEqual(by_name["retry_pending_deliveries"].interval, timedelta(minutes=2))
        self.assertEqual(by_name["purge_expired_data"].interval, timedelta(minutes=15))
        self.assertEqual(get_job("mark_no_shows"), by_name["mark_no_shows"])
        self.assertIsNone(get_job("does-not-exist"))

    def test_run_job_records_success_and_failure_and_schedules_retries(self):
        now = timezone.now()
        good = Job("test_good", "core.tests._job_success", timedelta(minutes=10), timedelta(minutes=2))
        bad = Job("test_bad", "core.tests._job_fail", timedelta(minutes=10), timedelta(minutes=2))

        status, detail = run_job(good, now)
        self.assertEqual((status, detail), ("success", "all good"))
        run = JobRun.objects.get(name="test_good")
        self.assertEqual(run.last_status, "success")
        self.assertEqual(run.last_detail, "all good")
        self.assertTrue(is_due(good, now + timedelta(minutes=10, seconds=1)))
        self.assertFalse(is_due(good, now + timedelta(minutes=9)))

        status, detail = run_job(bad, now)
        self.assertEqual(status, "failed")
        self.assertIn("RuntimeError: boom", detail)
        run = JobRun.objects.get(name="test_bad")
        self.assertEqual(run.last_status, "failed")
        # Failed jobs retry on the shorter retry interval.
        self.assertFalse(is_due(bad, now + timedelta(minutes=1, seconds=59)))
        self.assertTrue(is_due(bad, now + timedelta(minutes=2, seconds=1)))

    def test_run_due_jobs_only_runs_due_jobs(self):
        now = timezone.now()
        # Pretend the scheduler already ran a moment ago for all jobs except none.
        results = run_due_jobs(now)
        self.assertEqual({r["job"] for r in results}, {job.name for job in get_jobs()})
        self.assertTrue(all(r["status"] == "success" for r in results), results)
        self.assertEqual(JobRun.objects.filter(last_run_at=now).count(), len(get_jobs()))

        # Nothing is due immediately afterwards.
        self.assertEqual(run_due_jobs(now + timedelta(seconds=30)), [])

        # After 5 minutes: 2-min and 5-min jobs are due, the rest are not.
        due = run_due_jobs(now + timedelta(minutes=5, seconds=1))
        due_names = {r["job"] for r in due}
        self.assertEqual(due_names, {"retry_pending_deliveries", "finalize_stale_sessions", "expire_pending_appointments"})

        # After 10 more minutes: mark_no_shows is due; purge (15 min) is not yet.
        due = run_due_jobs(now + timedelta(minutes=10, seconds=2))
        self.assertIn("mark_no_shows", {r["job"] for r in due})
        self.assertNotIn("purge_expired_data", {r["job"] for r in due})
        # The audit digest is a 4-hourly job and must not run early.
        self.assertNotIn("send_audit_digests", {r["job"] for r in due})

        due = run_due_jobs(now + timedelta(minutes=15, seconds=2))
        self.assertIn("purge_expired_data", {r["job"] for r in due})
        self.assertNotIn("send_audit_digests", {r["job"] for r in due})

        due = run_due_jobs(now + timedelta(hours=4, seconds=2))
        self.assertIn("send_audit_digests", {r["job"] for r in due})


@override_settings(**LOCMEM)
class RetentionPurgeTests(TransactionTestCase):
    reset_sequences = False

    def setUp(self):
        cache.clear()
        reset_outboxes()
        self.clinic = make_clinic(name="Retention Clinic")
        self.profile = make_clinician(self.clinic, username="dr.keep", full_name="Dr. Keep")
        self.user = self.profile.user
        self.now = timezone.now()
        retention = timedelta(hours=audit.settings.DATA_RETENTION_HOURS)
        self.old = self.now - retention - timedelta(hours=1)

    def _appt(self, status, when, **extra):
        defaults = dict(
            reference=generate_reference(),
            clinic=self.clinic,
            clinician=self.user,
            patient_name="Patient",
            mobile="+919841099999",
            email="patient@example.com",
            scheduled_at=when,
            status=status,
        )
        defaults.update(extra)
        return Appointment.objects.create(**defaults)

    def _otp(self, appointment, **extra):
        defaults = dict(
            appointment=appointment,
            channel=OtpChallenge.Channel.EMAIL,
            destination="patient@example.com",
            code_hash="0" * 64,
            expires_at=self.now + timedelta(minutes=10),
        )
        defaults.update(extra)
        return OtpChallenge.objects.create(**defaults)

    def _event(self, description, **extra):
        defaults = dict(
            clinic=self.clinic,
            actor_type=AuditEvent.ActorType.SYSTEM,
            actor_label="System",
            action="appointment.booked",
            description=description,
        )
        defaults.update(extra)
        return AuditEvent.objects.create(**defaults)

    def test_purge_removes_only_data_past_retention_or_digested(self):
        old_completed = self._appt("completed", self.old, completed_at=self.old, booked_at=self.old)
        old_cancelled = self._appt("cancelled", self.old, cancelled_at=self.old, cancelled_by="patient")
        old_expired = self._appt("expired", self.old, expired_at=self.old)
        old_no_show = self._appt("no_show", self.old)
        old_pending = self._appt("pending_verification", self.old)
        Appointment.objects.filter(pk=old_pending.pk).update(created_at=self.old)
        recent_completed = self._appt("completed", self.now, completed_at=self.now, booked_at=self.now)
        recent_booked = self._appt("booked", self.now + timedelta(hours=2), booked_at=self.now)
        recent_pending = self._appt("pending_verification", self.now + timedelta(hours=3))

        # Sessions + consultations -------------------------------------------------
        old_session = ClinicianSession.objects.create(
            clinician=self.user, clinic=self.clinic, login_at=self.old, ended_at=self.old, end_reason="logout"
        )
        old_abandoned = ClinicianSession.objects.create(clinician=self.user, clinic=self.clinic, login_at=self.old)
        recent_session = ClinicianSession.objects.create(
            clinician=self.user, clinic=self.clinic, login_at=self.now, ended_at=self.now, end_reason="logout"
        )
        recent_open = ClinicianSession.objects.create(clinician=self.user, clinic=self.clinic, login_at=self.now)
        old_consult = Consultation.objects.create(
            appointment=old_completed, clinician=self.user, session=old_session, prescription="Old Rx", created_at=self.old
        )
        recent_consult = Consultation.objects.create(
            appointment=recent_completed, clinician=self.user, session=recent_session, prescription="Recent Rx", created_at=self.now
        )

        # OTPs --------------------------------------------------------------------
        old_otp_expired = self._otp(recent_pending, expires_at=self.now - timedelta(hours=2))
        old_otp_consumed = self._otp(recent_booked, consumed_at=self.now - timedelta(hours=2))
        fresh_otp = self._otp(recent_pending)
        recently_consumed_otp = self._otp(recent_booked, consumed_at=self.now - timedelta(minutes=10))

        # Audit events -------------------------------------------------------------
        digested_recent = self._event("digested recent", digested_at=self.now)
        digested_old = self._event("digested old", digested_at=self.now, created_at=self.old)
        undigested_old = self._event("undigested old", created_at=self.old)
        undigested_recent = self._event("undigested recent")

        summary = purge_expired_data()
        self.assertIn(f"retention {audit.settings.DATA_RETENTION_HOURS}h:", summary)
        self.assertIn("appointments=5", summary)
        self.assertIn("otp_challenges=2", summary)
        self.assertIn("sessions=2", summary)
        self.assertIn("audit_events=3", summary)

        # Appointments
        self.assertEqual(
            set(Appointment.objects.values_list("pk", flat=True)),
            {recent_completed.pk, recent_booked.pk, recent_pending.pk},
        )
        for gone in (old_completed, old_cancelled, old_expired, old_no_show, old_pending):
            self.assertFalse(Appointment.objects.filter(pk=gone.pk).exists())

        # Consultations + sessions
        self.assertEqual(list(Consultation.objects.values_list("pk", flat=True)), [recent_consult.pk])
        self.assertEqual(set(ClinicianSession.objects.values_list("pk", flat=True)), {recent_session.pk, recent_open.pk})
        self.assertFalse(ClinicianSession.objects.filter(pk=old_abandoned.pk).exists())

        # OTPs
        self.assertEqual(set(OtpChallenge.objects.values_list("pk", flat=True)), {fresh_otp.pk, recently_consumed_otp.pk})

        # Audit events
        self.assertEqual(list(AuditEvent.objects.values_list("pk", flat=True)), [undigested_recent.pk])
        for gone in (digested_recent, digested_old, undigested_old):
            self.assertFalse(AuditEvent.objects.filter(pk=gone.pk).exists())

        # The vacuum ran once and is recorded; a second run within 24h skips it.
        vacuum = JobRun.objects.get(name="sqlite_vacuum")
        self.assertEqual(vacuum.last_status, "success")
        second = purge_expired_data()
        self.assertIn("nothing to purge", second)
        self.assertNotIn("VACUUM", second)
        self.assertTrue(JobRun.objects.filter(name="sqlite_vacuum").exists())

    def test_recent_records_survive_purge(self):
        appt = self._appt("booked", self.now + timedelta(hours=1), booked_at=self.now)
        event = self._event("fresh event")
        summary = purge_expired_data()
        self.assertIn("nothing to purge", summary)
        self.assertTrue(Appointment.objects.filter(pk=appt.pk).exists())
        self.assertTrue(AuditEvent.objects.filter(pk=event.pk).exists())


class PwaTests(TestCase):
    def test_manifest_is_served_and_installable(self):
        resp = self.client.get("/manifest.webmanifest")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("application/manifest+json", resp["Content-Type"])
        data = json.loads(resp.content)
        self.assertEqual(data["start_url"], "/")
        self.assertEqual(data["scope"], "/")
        self.assertEqual(data["display"], "standalone")
        self.assertEqual(data["name"], settings.PLATFORM_NAME)
        sources = {icon["src"] for icon in data["icons"]}
        self.assertIn("/static/icons/icon-192.png", sources)
        self.assertIn("/static/icons/icon-512.png", sources)
        self.assertTrue(any(icon.get("purpose") == "maskable" for icon in data["icons"]))
        for src in sources:
            self.assertTrue((settings.BASE_DIR / src.lstrip("/")).is_file(), src)

    def test_service_worker_is_served_at_root_scope(self):
        resp = self.client.get("/sw.js")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp["Content-Type"].startswith("application/javascript"))
        self.assertEqual(resp["Service-Worker-Allowed"], "/")
        self.assertIn("no-cache", resp["Cache-Control"])
        body = resp.content.decode("utf-8")
        self.assertIn("medislot-", body)
        self.assertIn('request.mode === "navigate"', body)
        # Only GET requests are intercepted, and clinical/HTML responses are never cached.
        self.assertIn('request.method !== "GET"', body)
        self.assertNotIn("cache.put(request, response)", body)

    def test_pages_link_manifest_and_install_banner(self):
        resp = self.client.get(reverse("core:home"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'rel="manifest" href="/manifest.webmanifest"')
        self.assertContains(resp, 'name="theme-color"')
        self.assertContains(resp, 'rel="apple-touch-icon"')
        self.assertContains(resp, 'name="apple-mobile-web-app-capable"')
        self.assertContains(resp, "data-pwa-banner")
        self.assertContains(resp, "data-pwa-install")
        self.assertContains(resp, "/static/js/app.js")
