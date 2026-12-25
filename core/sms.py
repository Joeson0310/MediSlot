"""SMS providers.

Selected with ``SMS_BACKEND``:

* ``core.sms.OutboxSMSBackend`` (default/dev) - appends messages to
  ``./outbox/sms/messages.jsonl``.
* ``core.sms.TwilioSMSBackend`` - Twilio REST API (no extra dependency).
* ``core.sms.HttpSMSBackend`` - generic JSON webhook for local gateways.
* ``core.sms.LocMemSMSBackend`` - in-memory list used by the test suite.
"""
import base64
import importlib
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger("clinicbook.sms")


class SMSDeliveryError(Exception):
    """Raised when an SMS could not be handed to the provider."""


def normalize_phone(raw):
    """Return a compact phone string (digits, optional leading '+').

    Accepts spaces, dashes, dots and brackets around the number.
    """
    raw = (raw or "").strip()
    has_plus = raw.startswith("+")
    digits = re.sub(r"\D", "", raw)
    return ("+" + digits) if has_plus and digits else digits


def is_valid_phone(raw):
    phone = normalize_phone(raw)
    digits = phone.lstrip("+")
    return digits.isdigit() and 10 <= len(digits) <= 15


def mask_email(email):
    email = email or ""
    if "@" not in email:
        return email
    name, domain = email.split("@", 1)
    if len(name) <= 2:
        shown = name[0] + "*"
    else:
        shown = name[0] + "*" * (len(name) - 2) + name[-1]
    return f"{shown}@{domain}"


def mask_phone(phone):
    digits = normalize_phone(phone)
    if len(digits) <= 4:
        return digits
    return "•" * max(0, len(digits) - 4) + digits[-4:]


class OutboxSMSBackend:
    def send(self, to, message):
        path = Path(settings.OUTBOX_DIR) / "sms"
        path.mkdir(parents=True, exist_ok=True)
        entry = {
            "uid": uuid.uuid4().hex[:12],
            "to": to,
            "message": message,
            "created_at": timezone.now().isoformat(),
        }
        with (path / "messages.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return True


class LocMemSMSBackend:
    outbox = []

    def send(self, to, message):
        LocMemSMSBackend.outbox.append({"to": to, "message": message, "created_at": timezone.now()})
        return True


class TwilioSMSBackend:
    def send(self, to, message):
        sid = settings.TWILIO_ACCOUNT_SID
        token = settings.TWILIO_AUTH_TOKEN
        sender = settings.TWILIO_FROM_NUMBER
        if not (sid and token and sender):
            raise SMSDeliveryError("Twilio credentials are not configured")
        number = to if to.startswith("+") else "+" + to.lstrip("+")
        url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
        payload = urllib.parse.urlencode({"To": number, "From": sender, "Body": message}).encode()
        request = urllib.request.Request(url, data=payload, method="POST")
        auth = base64.b64encode(f"{sid}:{token}".encode()).decode()
        request.add_header("Authorization", f"Basic {auth}")
        request.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                if response.status // 100 != 2:
                    raise SMSDeliveryError(f"Twilio responded with HTTP {response.status}")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise SMSDeliveryError(f"Twilio HTTP {exc.code}: {detail}") from exc
        except SMSDeliveryError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SMSDeliveryError(f"Twilio request failed: {exc}") from exc
        return True


class HttpSMSBackend:
    def send(self, to, message):
        url = settings.SMS_HTTP_URL
        if not url:
            raise SMSDeliveryError("SMS_HTTP_URL is not configured")
        payload = json.dumps(
            {"to": to, "message": message, "sender": settings.SMS_HTTP_SENDER or settings.SMS_SENDER_ID}
        ).encode()
        request = urllib.request.Request(url, data=payload, method="POST")
        request.add_header("Content-Type", "application/json")
        if settings.SMS_HTTP_API_KEY:
            request.add_header("Authorization", f"Bearer {settings.SMS_HTTP_API_KEY}")
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                if response.status // 100 != 2:
                    raise SMSDeliveryError(f"SMS gateway responded with HTTP {response.status}")
        except urllib.error.HTTPError as exc:
            raise SMSDeliveryError(f"SMS gateway HTTP {exc.code}") from exc
        except SMSDeliveryError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SMSDeliveryError(f"SMS gateway request failed: {exc}") from exc
        return True


def send_sms(to, message):
    module_path, class_name = settings.SMS_BACKEND.rsplit(".", 1)
    backend = getattr(importlib.import_module(module_path), class_name)()
    try:
        return backend.send(normalize_phone(to), message)
    except SMSDeliveryError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("SMS delivery failed for %s", to)
        raise SMSDeliveryError(str(exc)) from exc
