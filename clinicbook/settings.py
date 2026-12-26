"""
Django settings for the MediSlot clinic appointment platform.

Everything operationally important (retention window, audit interval, OTP
policy, email/SMS providers) is read from environment variables so the same
code runs locally with a file-based outbox and in production with real
providers.
"""
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# ``manage.py test`` talks to the test client over plain http://testserver, so
# HTTPS-only redirects, HSTS and secure-only cookies must be off while testing
# regardless of the production values in .env.
TESTING = sys.argv[1:2] == ["test"]


def env_bool(name, default=False):
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name, default):
    raw = os.getenv(name)
    try:
        return int(raw) if raw not in (None, "") else default
    except ValueError:
        return default


def env_list(name, default=""):
    raw = os.getenv(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


# ---------------------------------------------------------------------------
# Core
# ---------------------------------------------------------------------------
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "dev-insecure-secret-key-change-me")
DEBUG = env_bool("DJANGO_DEBUG", True)
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]")
CSRF_TRUSTED_ORIGINS = env_list("CSRF_TRUSTED_ORIGINS", "")

TIME_ZONE = os.getenv("TIME_ZONE", "Asia/Kolkata")
LANGUAGE_CODE = "en-us"
USE_I18N = True
USE_TZ = True

PLATFORM_NAME = os.getenv("PLATFORM_NAME", "MediSlot")
BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ---------------------------------------------------------------------------
# Applications
# ---------------------------------------------------------------------------
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "core",
    "accounts",
    "clinics",
    "booking",
    "consultations",
    "audit",
    "portal",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "clinicbook.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context_processors.site",
            ],
        },
    },
]

WSGI_APPLICATION = "clinicbook.wsgi.application"
ASGI_APPLICATION = "clinicbook.asgi.application"

# ---------------------------------------------------------------------------
# Database (SQLite: the database stays small because old records are purged)
# ---------------------------------------------------------------------------
# DATABASE_PATH lets the admin device keep its data on a separate disk/folder
# (absolute, or relative to the project folder).
_database_path = Path(os.getenv("DATABASE_PATH") or "db.sqlite3")
if not _database_path.is_absolute():
    _database_path = BASE_DIR / _database_path

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(_database_path),
        "OPTIONS": {"timeout": 20},
    }
}

AUTH_USER_MODEL = "accounts.User"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# ---------------------------------------------------------------------------
# Sessions & auth
# ---------------------------------------------------------------------------
SHIFT_TIMEOUT_HOURS = env_int("SHIFT_TIMEOUT_HOURS", 12)
SESSION_COOKIE_AGE = SHIFT_TIMEOUT_HOURS * 3600
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = env_bool("SESSION_COOKIE_SECURE", not DEBUG and not TESTING) and not TESTING
CSRF_COOKIE_SECURE = env_bool("CSRF_COOKIE_SECURE", not DEBUG and not TESTING) and not TESTING
SECURE_SSL_REDIRECT = env_bool("SECURE_SSL_REDIRECT", False) and not TESTING
SECURE_HSTS_SECONDS = 0 if TESTING else env_int("SECURE_HSTS_SECONDS", 0)
# Do not enable includeSubDomains by default (e.g. shared tunnel domains).
# Behind a TLS-terminating reverse proxy or Cloudflare Tunnel set
# TRUST_PROXY_HEADERS=true so Django recognises HTTPS requests.
if env_bool("TRUST_PROXY_HEADERS", False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
SECURE_REFERRER_POLICY = "same-origin"

LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "accounts:login"

# ---------------------------------------------------------------------------
# Static files
# ---------------------------------------------------------------------------
STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
# WhiteNoise serves compressed static files when DEBUG=False (run collectstatic).
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}
# Static URLs are unhashed, so keep the browser cache short enough that CSS/JS
# updates reach installed PWAs quickly (they still work offline via the SW cache).
WHITENOISE_MAX_AGE = env_int("WHITENOISE_MAX_AGE", 300)

# ---------------------------------------------------------------------------
# Email & SMS
# ---------------------------------------------------------------------------
_outbox_dir = Path(os.getenv("OUTBOX_DIR") or "outbox")
if not _outbox_dir.is_absolute():
    _outbox_dir = BASE_DIR / _outbox_dir
OUTBOX_DIR = _outbox_dir

EMAIL_BACKEND = os.getenv(
    "EMAIL_BACKEND",
    "django.core.mail.backends.smtp.EmailBackend"
    if not DEBUG
    else "core.mail_backends.OutboxEmailBackend",
)
EMAIL_HOST = os.getenv("EMAIL_HOST", "localhost")
EMAIL_PORT = env_int("EMAIL_PORT", 587)
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", True)
EMAIL_TIMEOUT = env_int("EMAIL_TIMEOUT", 15)
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "MediSlot <no-reply@medislot.local>")
SERVER_EMAIL = DEFAULT_FROM_EMAIL

SMS_BACKEND = os.getenv("SMS_BACKEND", "core.sms.OutboxSMSBackend")
SMS_SENDER_ID = os.getenv("SMS_SENDER_ID", "MEDISL")
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM_NUMBER = os.getenv("TWILIO_FROM_NUMBER", "")
SMS_HTTP_URL = os.getenv("SMS_HTTP_URL", "")
SMS_HTTP_API_KEY = os.getenv("SMS_HTTP_API_KEY", "")
SMS_HTTP_SENDER = os.getenv("SMS_HTTP_SENDER", "")

# ---------------------------------------------------------------------------
# Platform policies
# ---------------------------------------------------------------------------
DATA_RETENTION_HOURS = env_int("DATA_RETENTION_HOURS", 72)
AUDIT_INTERVAL_MINUTES = env_int("AUDIT_INTERVAL_MINUTES", 240)
AUDIT_RETRY_MINUTES = 5
PENDING_HOLD_MINUTES = env_int("PENDING_HOLD_MINUTES", 20)
OTP_TTL_MINUTES = env_int("OTP_TTL_MINUTES", 10)
OTP_MAX_ATTEMPTS = env_int("OTP_MAX_ATTEMPTS", 5)
OTP_RESEND_COOLDOWN_SECONDS = env_int("OTP_RESEND_COOLDOWN_SECONDS", 30)
OTP_MAX_RESENDS_PER_HOUR = env_int("OTP_MAX_RESENDS_PER_HOUR", 6)
SCHEDULER_TICK_SECONDS = env_int("SCHEDULER_TICK_SECONDS", 30)
DEV_OUTBOX_VIEW = env_bool("DEV_OUTBOX_VIEW", DEBUG)

# ---------------------------------------------------------------------------
# Caching (used for rate limiting)
# ---------------------------------------------------------------------------
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "medislot-ratelimit",
    }
}

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "simple": {"format": "{asctime} {levelname} {name}: {message}", "style": "{"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "simple"},
    },
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False},
        "clinicbook": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}
