"""Signed, expiring capability tokens used in emailed/SMS links.

Tokens let patients (who have no account) download their consultation record
and cancel a booking, and let clinicians fetch a session report after logout.
"""
from django.core import signing

_SALT_PREFIX = "medislot"


def make_token(purpose, **payload):
    return signing.dumps(payload, salt=f"{_SALT_PREFIX}.{purpose}", compress=True)


def read_token(purpose, token, max_age=None):
    """Return the token payload, or ``None`` if invalid/expired/tampered."""
    if not token:
        return None
    try:
        data = signing.loads(token, salt=f"{_SALT_PREFIX}.{purpose}", max_age=max_age)
    except signing.BadSignature:
        return None
    return data if isinstance(data, dict) else None
