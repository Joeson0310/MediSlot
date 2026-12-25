import json
from pathlib import Path

from django.conf import settings
from django.http import FileResponse, Http404
from django.shortcuts import render
from django.views.decorators.http import require_GET

from booking.services import clinic_next_available
from clinics.models import Clinic


@require_GET
def home(request):
    clinics = list(Clinic.objects.filter(is_active=True).order_by("name"))
    for clinic in clinics:
        clinic.next_available = clinic_next_available(clinic)
        clinic.approved_count = clinic.clinicians.filter(status="approved").count()
    return render(request, "core/home.html", {"clinics": clinics})


def _outbox_enabled():
    return bool(settings.DEBUG and settings.DEV_OUTBOX_VIEW)


@require_GET
def dev_outbox(request):
    if not _outbox_enabled():
        raise Http404

    emails_dir = Path(settings.OUTBOX_DIR) / "emails"
    emails = []
    if emails_dir.exists():
        for path in sorted(emails_dir.glob("*.json"), reverse=True)[:30]:
            try:
                emails.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue

    sms = []
    sms_path = Path(settings.OUTBOX_DIR) / "sms" / "messages.jsonl"
    if sms_path.exists():
        try:
            lines = sms_path.read_text(encoding="utf-8").splitlines()[-30:]
        except OSError:
            lines = []
        for line in reversed(lines):
            try:
                sms.append(json.loads(line))
            except ValueError:
                continue

    return render(request, "core/dev_outbox.html", {"emails": emails, "sms": sms})


@require_GET
def dev_outbox_attachment(request, name):
    if not _outbox_enabled():
        raise Http404
    safe_name = Path(name).name
    path = Path(settings.OUTBOX_DIR) / "emails" / "attachments" / safe_name
    if not path.is_file():
        raise Http404
    content_type = "application/pdf" if path.suffix.lower() == ".pdf" else "application/octet-stream"
    return FileResponse(path.open("rb"), content_type=content_type, filename=safe_name)
