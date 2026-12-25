"""Email backends.

``OutboxEmailBackend`` is the development default: every outgoing message is
written to ``./outbox/emails/`` as an ``.eml`` file plus a JSON sidecar (and
any attachments), so the whole platform can be exercised without real SMTP
credentials. The dev outbox page reads those sidecars.
"""
import json
import re
import uuid
from pathlib import Path

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend
from django.utils import timezone


class OutboxEmailBackend(BaseEmailBackend):
    def __init__(self, fail_silently=False, **kwargs):
        super().__init__(fail_silently=fail_silently)
        root = Path(settings.OUTBOX_DIR) / "emails"
        self.outbox_dir = root
        self.attachment_dir = root / "attachments"

    def send_messages(self, email_messages):
        if not email_messages:
            return 0
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        self.attachment_dir.mkdir(parents=True, exist_ok=True)
        sent = 0
        for message in email_messages:
            try:
                self._write(message)
                sent += 1
            except Exception:
                if not self.fail_silently:
                    raise
        return sent

    def _write(self, message):
        now = timezone.now()
        uid = f"{now.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        (self.outbox_dir / f"{uid}.eml").write_bytes(message.message().as_bytes())

        attachments = []
        for filename, content, mimetype in message.attachments:
            data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            safe = re.sub(r"[^A-Za-z0-9._-]+", "_", filename) or "attachment.bin"
            path = self.attachment_dir / f"{uid}-{safe}"
            path.write_bytes(data)
            attachments.append(
                {
                    "filename": filename,
                    "path": f"attachments/{path.name}",
                    "mimetype": mimetype,
                    "size": len(data),
                }
            )

        sidecar = {
            "uid": uid,
            "from": message.from_email,
            "to": list(message.to),
            "cc": list(getattr(message, "cc", []) or []),
            "subject": message.subject,
            "body": message.body,
            "alternatives": [
                {"mimetype": mimetype, "content": str(content)}
                for content, mimetype in getattr(message, "alternatives", [])
            ],
            "attachments": attachments,
            "created_at": now.isoformat(),
        }
        (self.outbox_dir / f"{uid}.json").write_text(
            json.dumps(sidecar, indent=2, ensure_ascii=False), encoding="utf-8"
        )
