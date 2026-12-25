"""Outgoing email helper.

Every email in the platform goes through :func:`send_email`, which raises
:class:`DeliveryError` on failure so callers can record/retry the delivery.
"""
import html
import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives

logger = logging.getLogger("clinicbook.mail")


class DeliveryError(Exception):
    """Raised when the email backend could not hand the message over."""


def text_to_html(text):
    """Turn a plain-text body into minimal safe HTML (escaped + line breaks)."""
    return html.escape(str(text)).replace("\n", "<br>\n")


def send_email(to, subject, text_body, html_body=None, attachments=None):
    """Send an email.

    ``attachments`` is a list of ``(filename, content_bytes, mimetype)``.
    Raises :class:`DeliveryError` when the backend fails or reports 0 sent.
    """
    recipients = [to] if isinstance(to, str) else list(to or [])
    recipients = [addr.strip() for addr in recipients if addr and addr.strip()]
    if not recipients:
        raise DeliveryError("No recipient address supplied")

    message = EmailMultiAlternatives(
        subject=subject,
        body=text_body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=recipients,
    )
    if html_body:
        message.attach_alternative(html_body, "text/html")
    for filename, content, mimetype in attachments or []:
        message.attach(filename, content, mimetype)

    try:
        sent = message.send(fail_silently=False)
    except Exception as exc:  # noqa: BLE001 - backend specific errors
        logger.exception("Email delivery failed for %s", recipients)
        raise DeliveryError(str(exc)) from exc
    if not sent:
        raise DeliveryError("Email backend reported 0 messages sent")
    return True
