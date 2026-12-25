from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from audit import services as audit
from audit.models import AuditEvent
from core.mail import DeliveryError, send_email as real_send_email
from core.testutils import make_admin, make_clinic, reset_outboxes

LOCMEM = {
    "EMAIL_BACKEND": "django.core.mail.backends.locmem.EmailBackend",
    "SMS_BACKEND": "core.sms.LocMemSMSBackend",
    "PASSWORD_HASHERS": ["django.contrib.auth.hashers.MD5PasswordHasher"],
}


def _event(clinic, action, description, **extra):
    return audit.log_event(
        clinic=clinic,
        actor_type=extra.pop("actor_type", AuditEvent.ActorType.SYSTEM),
        actor_label=extra.pop("actor_label", "System"),
        action=action,
        description=description,
        target_reference=extra.pop("target_reference", ""),
    )


@override_settings(**LOCMEM)
class AuditDigestTests(TestCase):
    def setUp(self):
        cache.clear()
        reset_outboxes()
        self.alpha = make_clinic(name="Alpha Clinic", audit_recipients="audit-a@example.com")
        self.beta = make_clinic(name="Beta Clinic", audit_recipients="audit-b@example.com, audit-b2@example.com")
        self.admin1 = make_admin(username="admin1", email="admin1@example.com")
        self.admin2 = make_admin(username="admin2", email="admin2@example.com")

    def _seed_events(self):
        a1 = _event(self.alpha, "appointment.booked", "Appointment MS-AAAA-BBBB booked", actor_type="patient", actor_label="Ananya")
        a2 = _event(self.alpha, "consultation.completed", "Consultation completed for MS-AAAA-BBBB", target_reference="MS-AAAA-BBBB")
        b1 = _event(self.beta, "appointment.checked_in", "Patient checked in for MS-CCCC-DDDD")
        p1 = _event(None, "admin.login", "Administrator admin1 signed in", actor_type="admin", actor_label="admin1")
        return a1, a2, b1, p1

    def test_digest_is_grouped_per_clinic_plus_platform_and_marks_events(self):
        a1, a2, b1, p1 = self._seed_events()
        summary = audit.run_audit_digests()
        self.assertEqual(summary, "digests sent=3, failed=0, skipped=0")
        self.assertEqual(len(mail.outbox), 3)

        by_subject = {m.subject: m for m in mail.outbox}
        alpha_msgs = [m for m in mail.outbox if "Alpha Clinic" in m.subject]
        beta_msgs = [m for m in mail.outbox if "Beta Clinic" in m.subject]
        platform_msgs = [m for m in mail.outbox if "Platform audit digest" in m.subject]
        self.assertEqual((len(alpha_msgs), len(beta_msgs), len(platform_msgs)), (1, 1, 1))

        alpha_mail = alpha_msgs[0]
        self.assertTrue(alpha_mail.subject.startswith("[MediSlot] Audit digest — Alpha Clinic — "))
        # Clinic audit recipient + every administrator, de-duplicated.
        self.assertEqual(
            alpha_mail.to,
            ["audit-a@example.com", "admin1@example.com", "admin2@example.com"],
        )
        self.assertIn("Appointment MS-AAAA-BBBB booked", alpha_mail.body)
        self.assertIn("Consultation completed for MS-AAAA-BBBB", alpha_mail.body)
        self.assertIn("Appointment booked", alpha_mail.body)
        self.assertIn("Consultation recorded", alpha_mail.body)
        self.assertNotIn("MS-CCCC-DDDD", alpha_mail.body)
        self.assertNotIn("Administrator admin1 signed in", alpha_mail.body)
        self.assertTrue(any(content_type == "text/html" for _body, content_type in alpha_mail.alternatives))

        beta_mail = beta_msgs[0]
        self.assertEqual(
            beta_mail.to,
            ["audit-b@example.com", "audit-b2@example.com", "admin1@example.com", "admin2@example.com"],
        )
        self.assertIn("MS-CCCC-DDDD", beta_mail.body)
        self.assertNotIn("Alpha Clinic", beta_mail.body)

        platform_mail = platform_msgs[0]
        self.assertEqual(platform_mail.to, ["admin1@example.com", "admin2@example.com"])
        self.assertIn("Administrator admin1 signed in", platform_mail.body)
        self.assertIn("Platform", platform_mail.body)
        self.assertNotIn("MS-AAAA-BBBB", platform_mail.body)

        # Every event was marked digested and clinics recorded their digest time.
        for event in (a1, a2, b1, p1):
            event.refresh_from_db()
            self.assertIsNotNone(event.digested_at)
        self.alpha.refresh_from_db()
        self.beta.refresh_from_db()
        self.assertIsNotNone(self.alpha.last_digest_at)
        self.assertIsNotNone(self.beta.last_digest_at)

        # Re-running sends nothing and does not resend old events.
        reset_outboxes()
        self.assertEqual(audit.run_audit_digests(), "digests sent=0, failed=0, skipped=0")
        self.assertEqual(len(mail.outbox), 0)

    def test_old_events_are_not_resent_after_new_events_arrive(self):
        self._seed_events()
        audit.run_audit_digests()
        reset_outboxes()
        _event(self.alpha, "appointment.cancelled", "Appointment MS-EEEE-FFFF cancelled")
        self.assertEqual(audit.run_audit_digests(), "digests sent=1, failed=0, skipped=0")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["audit-a@example.com", "admin1@example.com", "admin2@example.com"])
        self.assertIn("MS-EEEE-FFFF", mail.outbox[0].body)
        self.assertNotIn("MS-AAAA-BBBB", mail.outbox[0].body)

    def test_failed_clinic_digest_keeps_events_and_is_retried(self):
        a1, a2, b1, p1 = self._seed_events()

        def flaky_send(to, **kwargs):
            recipients = [to] if isinstance(to, str) else list(to)
            if "audit-a@example.com" in recipients:
                raise DeliveryError("mailbox unavailable")
            return real_send_email(to=to, **kwargs)

        with patch("audit.services.send_email", side_effect=flaky_send):
            with self.assertRaises(audit.AuditDigestError) as ctx:
                audit.run_audit_digests()
        self.assertIn("failed=1", str(ctx.exception))
        self.assertIn("Alpha Clinic", str(ctx.exception))

        # Alpha's events stay pending and clinic.last_digest_at is untouched.
        a1.refresh_from_db()
        a2.refresh_from_db()
        b1.refresh_from_db()
        p1.refresh_from_db()
        self.assertIsNone(a1.digested_at)
        self.assertIsNone(a2.digested_at)
        self.assertIsNotNone(b1.digested_at)
        self.assertIsNotNone(p1.digested_at)
        self.alpha.refresh_from_db()
        self.assertIsNone(self.alpha.last_digest_at)

        # Only Alpha got an email this round.
        reset_outboxes()
        # Next run (normal) delivers only Alpha's digest.
        self.assertEqual(audit.run_audit_digests(), "digests sent=1, failed=0, skipped=0")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to[0], "audit-a@example.com")
        self.assertIn("MS-AAAA-BBBB", mail.outbox[0].body)
        a1.refresh_from_db()
        self.assertIsNotNone(a1.digested_at)

    def test_no_recipients_is_skipped_and_events_are_retained(self):
        self.admin1.delete()
        self.admin2.delete()
        self.beta.audit_recipients = ""
        self.beta.save(update_fields=["audit_recipients"])
        event = _event(self.beta, "appointment.booked", "Appointment at Beta")
        platform_event = _event(None, "admin.login", "Platform login with no admins")

        summary = audit.run_audit_digests()
        self.assertEqual(summary, "digests sent=0, failed=0, skipped=2")
        self.assertEqual(len(mail.outbox), 0)
        event.refresh_from_db()
        platform_event.refresh_from_db()
        self.assertIsNone(event.digested_at)
        self.assertIsNone(platform_event.digested_at)

        # As soon as an administrator exists both digests go out.
        make_admin(username="admin3", email="admin3@example.com")
        self.assertEqual(audit.run_audit_digests(), "digests sent=2, failed=0, skipped=0")
        by_subject = {m.subject: m for m in mail.outbox}
        beta_digest = next(m for s, m in by_subject.items() if "Beta Clinic" in s)
        platform_digest = next(m for s, m in by_subject.items() if "Platform audit digest" in s)
        # Beta has no clinic recipients, so the administrator is the only recipient.
        self.assertEqual(beta_digest.to, ["admin3@example.com"])
        self.assertIn("Appointment at Beta", beta_digest.body)
        self.assertEqual(platform_digest.to, ["admin3@example.com"])
        event.refresh_from_db()
        platform_event.refresh_from_db()
        self.assertIsNotNone(event.digested_at)
        self.assertIsNotNone(platform_event.digested_at)

    def test_action_label(self):
        self.assertEqual(audit.action_label("appointment.booked"), "Appointment booked")
        self.assertEqual(audit.action_label("clinic.updated"), "Clinic updated")
        self.assertEqual(audit.action_label("custom.some_event"), "Custom some event")


@override_settings(**LOCMEM)
class AuditPurgeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.clinic = make_clinic()

    def test_purge_removes_digested_and_old_events_only(self):
        now = timezone.now()
        old = now - timedelta(hours=audit.settings.DATA_RETENTION_HOURS + 1)

        digested_recent = _event(self.clinic, "appointment.booked", "digested recent")
        AuditEvent.objects.filter(pk=digested_recent.pk).update(digested_at=now)
        digested_old = _event(self.clinic, "appointment.booked", "digested old")
        AuditEvent.objects.filter(pk=digested_old.pk).update(digested_at=now, created_at=old)
        undigested_old = _event(self.clinic, "appointment.booked", "undigested old")
        AuditEvent.objects.filter(pk=undigested_old.pk).update(created_at=old)
        undigested_recent = _event(self.clinic, "appointment.booked", "undigested recent")

        removed = audit.purge_audit_events(now)
        self.assertEqual(removed, 3)
        self.assertEqual(list(AuditEvent.objects.values_list("pk", flat=True)), [undigested_recent.pk])

    def test_purge_audit_events_keeps_event_exactly_inside_retention(self):
        now = timezone.now()
        fresh = _event(self.clinic, "appointment.booked", "fresh")
        recently_old = _event(self.clinic, "appointment.booked", "recently old")
        AuditEvent.objects.filter(pk=recently_old.pk).update(created_at=now - timedelta(hours=audit.settings.DATA_RETENTION_HOURS - 1))
        self.assertEqual(audit.purge_audit_events(now), 0)
        self.assertEqual(AuditEvent.objects.count(), 2)
        self.assertTrue(AuditEvent.objects.filter(pk=fresh.pk).exists())
