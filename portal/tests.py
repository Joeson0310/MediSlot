from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from audit import services as audit
from audit.models import AuditEvent
from booking.models import Appointment
from booking.services import generate_reference
from consultations.models import ClinicianSession
from core.mail import DeliveryError
from core.sms import LocMemSMSBackend
from core.testutils import (
    PASSWORD,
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


@override_settings(**LOCMEM)
class AdminPortalTests(TestCase):
    def setUp(self):
        cache.clear()
        reset_outboxes()
        self.clinic = make_clinic(name="Central Clinic", audit_recipients="audit@central.example")
        self.other_clinic = make_clinic(name="Other Clinic", audit_recipients="")
        self.admin = make_admin(username="admin", email="admin@example.com")
        self.profile = make_clinician(self.clinic, username="dr.one", full_name="Dr. One")
        self.pending = make_clinician(
            self.clinic, username="dr.wait", full_name="Dr. Waiting", status="pending", is_active=False
        )
        self.pending_other = make_clinician(
            self.other_clinic, username="dr.other", full_name="Dr. Other Pending", status="pending", is_active=False
        )
        self.client.force_login(self.admin)
        now = timezone.now()
        self.appt = Appointment.objects.create(
            reference=generate_reference(),
            clinic=self.clinic,
            clinician=self.profile.user,
            patient_name="Meena Iyer",
            mobile="+919841044001",
            email="meena@example.com",
            scheduled_at=now,
            status=Appointment.Status.BOOKED,
            booked_at=now,
        )
        self.other_appt = Appointment.objects.create(
            reference=generate_reference(),
            clinic=self.other_clinic,
            clinician=self.pending_other.user,
            patient_name="Suresh Rao",
            mobile="+919841044002",
            email="suresh@example.com",
            scheduled_at=now + timedelta(days=1),
            status=Appointment.Status.BOOKED,
            booked_at=now,
        )

    # -- access control ----------------------------------------------------
    def test_admin_pages_require_an_administrator(self):
        anon = Client()
        for name in ("manage:dashboard", "manage:clinics", "manage:clinicians", "manage:appointments", "manage:audit"):
            url = reverse(name)
            self.assertRedirects(anon.get(url), reverse("accounts:login"))
            self.assertRedirects(anon.post(url), reverse("accounts:login"))
        self.assertRedirects(anon.post(reverse("manage:audit_send_now")), reverse("accounts:login"))
        self.assertRedirects(anon.post(reverse("manage:appointment_cancel", args=[self.appt.pk])), reverse("accounts:login"))

        doctor = Client()
        doctor.force_login(self.profile.user)
        for name in (
            "manage:dashboard",
            "manage:clinics",
            "manage:clinic_new",
            "manage:clinicians",
            "manage:clinician_new",
            "manage:appointments",
            "manage:audit",
        ):
            self.assertEqual(doctor.get(reverse(name)).status_code, 403, name)
        self.assertEqual(doctor.post(reverse("manage:audit_send_now")).status_code, 403)
        self.assertEqual(doctor.post(reverse("manage:appointment_cancel", args=[self.appt.pk])).status_code, 403)

    # -- dashboard ---------------------------------------------------------
    def test_dashboard_shows_stats_clinics_jobs_and_pending_approvals(self):
        audit.log_event(
            clinic=self.clinic,
            actor_type=AuditEvent.ActorType.SYSTEM,
            actor_label="System",
            action="appointment.booked",
            description="Appointment booked for Meena Iyer",
        )
        resp = self.client.get(reverse("manage:dashboard"))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "manage/base_manage.html")
        self.assertContains(resp, "Platform overview")
        self.assertContains(resp, "Central Clinic")
        self.assertContains(resp, "Dr. Waiting")
        self.assertContains(resp, "Email audit digests")  # job label
        self.assertContains(resp, "send_audit_digests")
        self.assertContains(resp, "purge_expired_data")
        self.assertContains(resp, "Send digests now")
        self.assertContains(resp, "Appointment booked for Meena Iyer")

        stats = resp.context["stats"]
        self.assertEqual(stats["clinics"], 2)
        self.assertEqual(stats["clinics_active"], 2)
        self.assertEqual(stats["clinicians_approved"], 1)
        self.assertEqual(stats["clinicians_pending"], 2)
        self.assertEqual(stats["appointments_today"], 1)
        self.assertEqual(stats["audit_pending"], 1)

        jobs = {job["name"]: job for job in resp.context["jobs"]}
        self.assertEqual(
            set(jobs),
            {
                "send_audit_digests",
                "finalize_stale_sessions",
                "retry_pending_deliveries",
                "expire_pending_appointments",
                "mark_no_shows",
                "purge_expired_data",
            },
        )
        self.assertEqual(jobs["send_audit_digests"]["interval_minutes"], 240)
        self.assertEqual(jobs["purge_expired_data"]["interval_minutes"], 15)
        self.assertTrue(jobs["send_audit_digests"]["is_due"])  # never run

        # Nav badges reflect pending work.
        self.assertContains(resp, 'title="Pending approvals">2</span>')
        self.assertContains(resp, 'title="Events awaiting digest">1</span>')

    # -- clinics -----------------------------------------------------------
    def _clinic_payload(self, **overrides):
        data = {
            "name": "New Town Clinic",
            "address": "12 Main Road\nNew Town",
            "phone": "+91 44 1234 5678",
            "email": "hello@newtown.example",
            "opening_time": "09:00",
            "closing_time": "17:30",
            "slot_minutes": "20",
            "working_days": ["1", "2", "3", "4", "5"],
            "max_advance_days": "10",
            "audit_recipients": "audit@newtown.example, owner@newtown.example",
            "is_active": "on",
        }
        data.update(overrides)
        return data

    def test_clinic_create_edit_and_public_visibility(self):
        resp = self.client.get(reverse("manage:clinic_new"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Create a clinic")

        # Invalid: closing before opening and a malformed audit recipient.
        bad = self._clinic_payload(opening_time="18:00", closing_time="09:00", audit_recipients="not-an-email")
        resp = self.client.post(reverse("manage:clinic_new"), bad)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Closing time must be after opening time")
        self.assertFalse(self.clinic.__class__.objects.filter(name="New Town Clinic").exists())

        resp = self.client.post(reverse("manage:clinic_new"), self._clinic_payload())
        self.assertRedirects(resp, reverse("manage:clinics"))
        new_clinic = self.clinic.__class__.objects.get(name="New Town Clinic")
        self.assertEqual(new_clinic.slug, "new-town-clinic")
        self.assertTrue(new_clinic.is_active)
        self.assertEqual(new_clinic.working_days, [1, 2, 3, 4, 5])
        self.assertEqual(new_clinic.audit_recipient_list(), ["audit@newtown.example", "owner@newtown.example"])
        event = AuditEvent.objects.get(action="clinic.created")
        self.assertEqual(event.clinic, new_clinic)
        self.assertEqual(event.actor_type, AuditEvent.ActorType.ADMIN)
        self.assertEqual(event.actor_label, "admin")

        # The public site now shows the clinic.
        public = Client()
        resp = public.get(reverse("booking:clinic_list"))
        self.assertContains(resp, "New Town Clinic")
        self.assertEqual(public.get(reverse("booking:clinic_detail", args=["new-town-clinic"])).status_code, 200)

        # Edit → deactivate it.
        edit_url = reverse("manage:clinic_edit", args=[new_clinic.pk])
        self.assertEqual(self.client.get(edit_url).status_code, 200)
        payload = self._clinic_payload(name="New Town Family Clinic", slot_minutes="30", max_advance_days="21")
        payload.pop("is_active")
        resp = self.client.post(edit_url, payload)
        self.assertRedirects(resp, reverse("manage:clinics"))
        new_clinic.refresh_from_db()
        self.assertEqual(new_clinic.name, "New Town Family Clinic")
        self.assertEqual(new_clinic.slug, "new-town-clinic")  # slug stays stable
        self.assertEqual(new_clinic.slot_minutes, 30)
        self.assertEqual(new_clinic.max_advance_days, 21)
        self.assertFalse(new_clinic.is_active)
        self.assertTrue(AuditEvent.objects.filter(action="clinic.updated", clinic=new_clinic).exists())

        # Inactive clinics disappear from public booking.
        resp = public.get(reverse("booking:clinic_list"))
        self.assertNotContains(resp, "New Town Family Clinic")
        self.assertEqual(public.get(reverse("booking:clinic_detail", args=["new-town-clinic"])).status_code, 404)

    def test_clinics_list_shows_counts(self):
        resp = self.client.get(reverse("manage:clinics"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Central Clinic")
        self.assertContains(resp, "Other Clinic")
        self.assertContains(resp, "1 approved")
        self.assertContains(resp, "1 pending approval")
        self.assertContains(resp, "audit@central.example")

    # -- clinicians --------------------------------------------------------
    def test_clinician_list_tabs_filters_and_state_rules(self):
        resp = self.client.get(reverse("manage:clinicians"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Dr. One")
        self.assertContains(resp, "Dr. Waiting")
        self.assertContains(resp, "Dr. Other Pending")
        self.assertEqual(resp.context["total"], 3)
        self.assertEqual(resp.context["counts"], {"approved": 1, "pending": 2})

        resp = self.client.get(reverse("manage:clinicians") + "?status=pending")
        self.assertContains(resp, "Dr. Waiting")
        self.assertContains(resp, "Dr. Other Pending")
        self.assertNotContains(resp, "Dr. One")
        self.assertEqual([p.user.username for p in resp.context["profiles"]], ["dr.wait", "dr.other"])

        resp = self.client.get(reverse("manage:clinicians") + f"?clinic={self.clinic.pk}&status=pending")
        self.assertContains(resp, "Dr. Waiting")
        self.assertNotContains(resp, "Dr. Other Pending")
        self.assertEqual(resp.context["next"], f"/manage/clinicians/?clinic={self.clinic.pk}&status=pending")

        # Only pending registration can be rejected; an invalid transition is refused.
        resp = self.client.post(
            reverse("manage:clinician_action", args=[self.profile.pk, "reject"]),
            {"next": "/manage/clinicians/?status=approved"},
            follow=True,
        )
        self.assertContains(resp, "Only pending registrations can be rejected")
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.status, "approved")

        resp = self.client.post(reverse("manage:clinician_action", args=[self.profile.pk, "bogus"]))
        self.assertRedirects(resp, reverse("manage:clinicians"))

        # Unknown profile → 404, GET not allowed.
        self.assertEqual(
            self.client.post(reverse("manage:clinician_action", args=[99999, "approve"])).status_code, 404
        )
        self.assertEqual(
            self.client.get(reverse("manage:clinician_action", args=[self.pending.pk, "approve"])).status_code, 405
        )

        # Rejecting with an open redirect target falls back to the list.
        resp = self.client.post(
            reverse("manage:clinician_action", args=[self.pending.pk, "reject"]),
            {"next": "https://evil.example/phish", "note": "Documents missing"},
        )
        self.assertRedirects(resp, reverse("manage:clinicians"))
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, "rejected")

    def test_add_clinician_page_renders(self):
        resp = self.client.get(reverse("manage:clinician_new"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Add a clinician")
        self.assertContains(resp, "Central Clinic")

    # -- appointments ------------------------------------------------------
    def test_appointments_list_filters_and_pagination(self):
        resp = self.client.get(reverse("manage:appointments"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Meena Iyer")
        self.assertContains(resp, "Suresh Rao")
        self.assertEqual(resp.context["total"], 2)
        self.assertEqual(resp.context["next"], "/manage/appointments/")

        resp = self.client.get(reverse("manage:appointments") + f"?clinic={self.clinic.pk}")
        self.assertContains(resp, "Meena Iyer")
        self.assertNotContains(resp, "Suresh Rao")
        self.assertEqual(resp.context["total"], 1)

        resp = self.client.get(reverse("manage:appointments") + "?status=cancelled")
        self.assertEqual(resp.context["total"], 0)
        self.assertContains(resp, "No appointments match these filters")

        # Bulk-create an extra 45 appointments for the other clinician → 47 total.
        start = timezone.now() - timedelta(days=2)
        Appointment.objects.bulk_create(
            [
                Appointment(
                    reference=generate_reference(),
                    clinic=self.other_clinic,
                    clinician=self.pending_other.user,
                    patient_name=f"Patient {i:02d}",
                    mobile=f"+91984105{i:04d}",
                    email=f"patient{i}@example.com",
                    scheduled_at=start + timedelta(minutes=i),
                    status=Appointment.Status.COMPLETED,
                    completed_at=start + timedelta(minutes=i),
                    booked_at=start + timedelta(minutes=i),
                )
                for i in range(45)
            ]
        )
        resp = self.client.get(reverse("manage:appointments"))
        self.assertEqual(resp.context["total"], 47)
        self.assertEqual(len(resp.context["page"].object_list), 40)
        resp = self.client.get(reverse("manage:appointments") + f"?clinic={self.other_clinic.pk}&page=2")
        self.assertEqual(resp.context["total"], 46)
        self.assertEqual(len(resp.context["page"].object_list), 6)
        self.assertEqual(resp.context["querystring"], f"clinic={self.other_clinic.pk}")
        # Out-of-range page falls back to the last page.
        resp = self.client.get(reverse("manage:appointments") + "?page=99")
        self.assertEqual(resp.context["page"].number, 2)

    def test_admin_cancels_booking_and_patient_is_notified(self):
        reset_outboxes()
        next_url = reverse("manage:appointments") + f"?clinic={self.clinic.pk}&status=booked"
        resp = self.client.post(
            reverse("manage:appointment_cancel", args=[self.appt.pk]),
            {"next": next_url},
        )
        self.assertRedirects(resp, next_url)
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.status, Appointment.Status.CANCELLED)
        self.assertEqual(self.appt.cancelled_by, "admin")
        self.assertIsNotNone(self.appt.cancelled_at)
        self.assertEqual(self.appt.scheduled_at, self.appt.scheduled_at)

        event = AuditEvent.objects.get(action="appointment.cancelled", target_reference=self.appt.reference)
        self.assertEqual(event.actor_type, AuditEvent.ActorType.ADMIN)
        self.assertEqual(event.actor_label, "admin")
        self.assertEqual(event.clinic, self.clinic)
        self.assertIn("cancelled by admin", event.description)

        self.assertEqual(len(mail.outbox), 1)
        self.appt.refresh_from_db()
        self.assertEqual(mail.outbox[0].to, ["meena@example.com"])
        self.assertIn("cancelled", mail.outbox[0].subject.lower())
        self.assertIn(self.appt.reference, mail.outbox[0].body)
        self.assertEqual(len(LocMemSMSBackend.outbox), 1)
        self.assertEqual(LocMemSMSBackend.outbox[0]["to"], "+919841044001")
        self.assertIn("cancelled", LocMemSMSBackend.outbox[0]["message"].lower())

        # Cancelling again does nothing and sends nothing new.
        reset_outboxes()
        resp = self.client.post(reverse("manage:appointment_cancel", args=[self.appt.pk]), follow=True)
        self.assertContains(resp, "Only pending or booked appointments can be cancelled")
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(AuditEvent.objects.filter(action="appointment.cancelled").count(), 1)

        # Unknown appointment → 404; GET not allowed.
        self.assertEqual(self.client.post(reverse("manage:appointment_cancel", args=[999999])).status_code, 404)
        self.assertEqual(self.client.get(reverse("manage:appointment_cancel", args=[self.other_appt.pk])).status_code, 405)

    # -- audit log ---------------------------------------------------------
    def test_audit_log_filters_and_send_now_removes_events_after_digest(self):
        audit.log_event(
            clinic=self.clinic,
            actor_type=AuditEvent.ActorType.SYSTEM,
            actor_label="System",
            action="appointment.booked",
            description="Clinic event for digest",
            target_reference="MS-TEST-0001",
        )
        audit.log_event(
            clinic=None,
            actor_type=AuditEvent.ActorType.ADMIN,
            actor_label="admin",
            action="admin.login",
            description="Platform sign-in event",
        )

        resp = self.client.get(reverse("manage:audit"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Clinic event for digest")
        self.assertContains(resp, "Platform sign-in event")
        self.assertContains(resp, "Appointment booked")
        self.assertContains(resp, "MS-TEST-0001")
        self.assertEqual(resp.context["total"], 2)
        self.assertFalse(resp.context["truncated"])

        resp = self.client.get(reverse("manage:audit") + f"?clinic={self.clinic.pk}")
        self.assertContains(resp, "Clinic event for digest")
        self.assertNotContains(resp, "Platform sign-in event")
        self.assertEqual(resp.context["total"], 1)

        reset_outboxes()
        resp = self.client.post(reverse("manage:audit_send_now"), {"clinic": self.clinic.pk})
        self.assertRedirects(resp, reverse("manage:audit") + f"?clinic={self.clinic.pk}")
        self.assertEqual(len(mail.outbox), 2)
        clinic_digest = next(m for m in mail.outbox if "Central Clinic" in m.subject)
        self.assertEqual(clinic_digest.to, ["audit@central.example", "admin@example.com"])
        self.assertIn("Clinic event for digest", clinic_digest.body)
        platform_digest = next(m for m in mail.outbox if "Platform audit digest" in m.subject)
        self.assertEqual(platform_digest.to, ["admin@example.com"])
        self.assertIn("Platform sign-in event", platform_digest.body)
        self.assertEqual(AuditEvent.objects.filter(digested_at__isnull=True).count(), 0)

        # Delivered events have left the in-app log.
        resp = self.client.get(reverse("manage:audit"), follow=True)
        self.assertEqual(resp.context["total"], 0)
        self.assertNotContains(resp, "Clinic event for digest")
        self.assertContains(resp, "No audit events are waiting")

        # The clinic filter tab stays active and the page renders with no events.
        resp = self.client.get(reverse("manage:audit") + f"?clinic={self.clinic.pk}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "No undigested audit events for this clinic")

    def test_audit_send_now_failure_keeps_events_and_reports_error(self):
        audit.log_event(
            clinic=self.clinic,
            actor_type=AuditEvent.ActorType.SYSTEM,
            actor_label="System",
            action="appointment.booked",
            description="Must stay pending",
        )
        reset_outboxes()
        with patch("audit.services.send_email", side_effect=DeliveryError("SMTP outage")):
            resp = self.client.post(reverse("manage:audit_send_now"), follow=True)
        self.assertContains(resp, "could not be delivered")
        self.assertContains(resp, "Must stay pending")
        self.assertEqual(AuditEvent.objects.filter(digested_at__isnull=True).count(), 1)
        self.assertEqual(len(mail.outbox), 0)

    def test_audit_send_now_rejects_non_post_and_sanitises_clinic_filter(self):
        self.assertEqual(self.client.get(reverse("manage:audit_send_now")).status_code, 405)
        resp = self.client.post(reverse("manage:audit_send_now"), {"clinic": "1; DROP"})
        self.assertRedirects(resp, reverse("manage:audit"))
