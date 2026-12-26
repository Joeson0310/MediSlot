# MediSlot — Clinic Appointment Booking Platform

A complete Django + SQLite platform for running multiple clinics, booking appointments, verifying patients by **email OTP**, recording consultations, and delivering **PDF copies** to patients and **session reports** to clinicians — while keeping as little data as possible in the database.

Three user types:

| Role | Signs in? | What they do |
| --- | --- | --- |
| **Administrator** | Yes (`/login/`) | Creates clinics, approves/rejects/suspends/reinstates clinicians, monitors appointments, receives 4-hourly audit digests + recent in-app audit log |
| **Clinician** | Yes (login ID + password) | Works a shift: checks patients in, records the consultation (prescription, advice, notes), gets a PDF of every consultation and action at shift end |
| **Patient** | No account | Books a slot, verifies their email with an OTP, receives the consultation as a PDF (email attachment + temporary web link), can cancel via signed link |

---

## Quick start

Requires **Python 3.12** (Django 5.2, ReportLab and python-dotenv are listed in `requirements.txt`).

```powershell
# from the project folder (C:\Users\ELCOT\Documents\Default Project)
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py seed_demo
.\.venv\Scripts\python.exe manage.py runserver
```

Open <http://127.0.0.1:8000/>.

To recreate the virtual environment from scratch:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Optional `.env`: copy `.env.example` to `.env` and adjust. Every setting has a development-friendly default, so the project runs without a `.env` file.

### Background scheduler (second terminal)

Emails, PDF retries, hold expiry, no-shows, the **4-hourly audit digest** and the **72-hour retention purge** are run by the built-in scheduler:

```powershell
.\.venv\Scripts\python.exe manage.py run_scheduler            # loops forever (tick = 30 s)
.\.venv\Scripts\python.exe manage.py run_scheduler --once     # run every due job once and exit
.\.venv\Scripts\python.exe manage.py run_job send_audit_digests
```

On a server, keep `run_scheduler` alive with a process manager (systemd, Supervisor, NSSM on Windows, or a container). Jobs store their last run in the `JobRun` table so schedules survive restarts and are visible on the admin dashboard.

### Public HTTPS with a Cloudflare Quick Tunnel

For a quick public URL while running on this PC, serve with **waitress** (WSGI) + **whitenoise** (static files) and expose it through `cloudflared`:

```powershell
.\.venv\Scripts\python.exe manage.py collectstatic --noinput
Start-Process .\.venv\Scripts\waitress-serve.exe -ArgumentList "--listen=127.0.0.1:8000","--trusted-proxy=127.0.0.1","--trusted-proxy-headers=x-forwarded-proto","clinicbook.wsgi:application" -WindowStyle Hidden
Start-Process .\.venv\Scripts\python.exe -ArgumentList "manage.py","run_scheduler" -WindowStyle Hidden
cloudflared tunnel --url http://127.0.0.1:8000   # prints https://<random>.trycloudflare.com
```

Set these in `.env` (then restart waitress + scheduler):

```dotenv
DJANGO_DEBUG=false
DEV_OUTBOX_VIEW=false
TRUST_PROXY_HEADERS=true
SECURE_SSL_REDIRECT=true
SECURE_HSTS_SECONDS=31536000
DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1,[::1],.trycloudflare.com
CSRF_TRUSTED_ORIGINS=https://*.trycloudflare.com
BASE_URL=https://<random>.trycloudflare.com
DJANGO_SECRET_KEY=<long random value>
```

Notes: `waitress` strips `X-Forwarded-Proto` unless the local tunnel is trusted (`--trusted-proxy=127.0.0.1 --trusted-proxy-headers=x-forwarded-proto`) — without it `SECURE_SSL_REDIRECT` loops. The Quick Tunnel URL changes on each run (update `BASE_URL` and restart); the PC must stay on; `/dev/outbox/` returns 404; change any demo passwords before sharing the URL. `manage.py test` automatically disables HTTPS-only redirects/cookies so the suite still runs over `http://testserver`.

## Admin-device hub + installable web app (PWA)

MediSlot can run as a **self-hosted hub**: an always-on administrator PC/mini PC runs the web app (Waitress), the scheduler, SQLite and backups, and a Cloudflare Tunnel publishes it at a stable HTTPS URL. Patients can book from anywhere; nothing is hosted on a large cloud app platform and no patient/clinician data leaves the admin device.

### 1. Stable public URL (Cloudflare Named Tunnel)

A Quick Tunnel (above) is only for demos — its URL changes and expires. For real use, add a domain to Cloudflare (free plan is fine) and create a named tunnel:

```powershell
cloudflared tunnel login
cloudflared tunnel create medislot-hub
cloudflared tunnel route dns medislot-hub clinic.yourdomain.com
# copy scripts\cloudflared-config.example.yml to %USERPROFILE%\.cloudflared\config.yml
# and fill in the tunnel UUID + credentials path it printed
cloudflared tunnel run medislot-hub        # test
cloudflared service install                # run elevated: always-on Windows service
```

Then set in `.env` and restart web + scheduler:

```dotenv
BASE_URL=https://clinic.yourdomain.com
DJANGO_ALLOWED_HOSTS=clinic.yourdomain.com,localhost,127.0.0.1,[::1]
CSRF_TRUSTED_ORIGINS=https://clinic.yourdomain.com
TRUST_PROXY_HEADERS=true
DJANGO_DEBUG=false
DEV_OUTBOX_VIEW=false
SECURE_SSL_REDIRECT=true
SECURE_HSTS_SECONDS=31536000
```

### 2. Run the hub on the admin device

```powershell
.\.venv\Scripts\python.exe manage.py collectstatic --noinput
powershell -ExecutionPolicy Bypass -File scripts\start_hub.ps1            # Waitress + scheduler
powershell -ExecutionPolicy Bypass -File scripts\start_hub.ps1 -Tunnel    # + Quick Tunnel (testing only)
```

Auto-start at logon + nightly backup (run elevated once):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\register_hub_tasks.ps1
```

This registers **MediSlot Web** (Waitress on `127.0.0.1:8000`, 8 threads, trusted local proxy headers), **MediSlot Scheduler** (`run_scheduler`) and **MediSlot Backup** (daily 02:00). Check the browser from another network; reboot the PC once to confirm the URL comes back.

Backups use SQLite's online backup API, integrity-check at each run, and keep the last 30 copies in `backups\` (gitignored; may contain patient data — copy them to a USB/second disk too):

```powershell
.\.venv\Scripts\python.exe scripts\backup_db.py --keep 30
```

Set `DATABASE_PATH` / `OUTBOX_DIR` in `.env` if you want the data on a dedicated folder or disk. Keep the PC on mains power (UPS recommended) — if it sleeps or loses internet, public booking stops.

### 3. Installable app (PWA)

The site is installable straight from a browser (Android Chrome/Edge: address-bar install icon or the in-app banner; iPhone/iPad Safari: **Share → Add to Home Screen**). There is no app-store build and no separate backend:

- `/manifest.webmanifest` — app name, standalone display, theme colour, 192/512 + maskable icons, Apple touch icon.
- `/sw.js` — service worker registered at root scope. It is **network-first**: only public static assets (`/static/css`, `/static/js`, icons) are cached as an offline fallback. Pages, booking/OTP forms, login, admin, records and PDFs are **never cached**. Offline navigation shows a plain "You're offline" page; booking always needs the network.
- Mobile layout: scrollable primary nav, full-width forms/tables inside horizontal scrollers, 16px inputs (no iOS zoom), larger touch targets.
- When updating CSS/JS after a release, restart/reload is enough — static cache is 5 minutes (`WHITENOISE_MAX_AGE`), and the service worker re-fetches static files network-first.

### Development outbox (no SMTP/SMS needed)

In development (`DEBUG=True`) all email and SMS traffic is written to `./outbox/`:

- `outbox/emails/*.eml` + `*.json` sidecar + `attachments/` — OTP codes, confirmations, patient PDF copies, session reports, audit digests
- `outbox/sms/messages.jsonl` — SMS messages including OTP codes and download links

Open **<http://127.0.0.1:8000/dev/outbox/>** (also linked in the site footer while enabled) to read every message and download attachments. This page only exists while `DEBUG` and `DEV_OUTBOX_VIEW` are enabled, so it is unavailable in production.

### Demo accounts (`seed_demo`)

| Role | Login ID | Password | Notes |
| --- | --- | --- | --- |
| Administrator | `admin` | `Admin@12345` | email `admin@medislot.local` |
| Clinician — Sunrise Family Clinic | `dr.arun` | `Doctor@123` | 2 sample appointments booked for today |
| Clinician — Sunrise Family Clinic | `dr.meera` | `Doctor@123` | |
| Clinician — Harbour Care Clinic | `dr.joseph` | `Doctor@123` | |
| Pending registration | `dr.karthik` | `Doctor@123` | cannot sign in until approved at `/manage/clinicians/` |

---

## What each user can do

### Patients (no login)

1. `/` or `/book/` → choose an active clinic → choose an approved clinician → pick a free slot from the date pill calendar.
2. Booking form: **name, mobile and email are mandatory**; age, gender and reason for visit are optional.
3. The slot is held for `PENDING_HOLD_MINUTES` (20 min) while pending. A 6-digit verification code is emailed to the address entered. The mobile number is kept as a contact detail for optional SMS notices; it is not OTP-verified.
4. `/book/<reference>/verify/` → the emailed code must be entered. Codes expire after 10 minutes, allow 5 attempts, can be resent after a 30-second cooldown (max 6 per hour), and a resend invalidates the previous code.
5. On success the booking is confirmed (guarded by a database-level unique constraint so a slot can never be double-booked), and the patient gets a confirmation email (plus a best-effort SMS notice if an SMS backend is configured) with:
   - an `Add to calendar` `.ics` link (`/book/<reference>/calendar.ics`),
   - a signed cancel / view link (`/book/cancel/<reference>/?token=…`).
6. After the consultation: a **PDF copy** is emailed as an attachment (and an SMS carries a temporary web link). Links use signed, expiring tokens valid for the retention window and are scoped to one record.
7. If a pending booking is not verified within 20 minutes it expires and releases the slot.

Rate limits (Django cache): booking attempts per IP (12/hour), OTP verification attempts per IP (60/15 min), OTP sends per booking (6/hour), registration attempts per IP (5/hour), failed sign-ins per IP+login ID (8 per 15 min → 429).

### Clinicians

- **Register** at `/register/`: full name, email, phone, clinic, optional specialization, login ID, password. The account stays inactive until an administrator approves it.
- **Sign in** with login ID + password. Each sign-in opens a `ClinicianSession`. Signing in again from another browser closes the previous open session first and produces its report.
- **Dashboard** lists today's appointments (with actions to check in / open consultation), upcoming bookings, consultations recorded this session, and recent session actions.
- **Check-in**: only for booked appointments on the day of the appointment.
- **Consultation form**: prescription (required), advice (optional), notes (optional). Saving marks the appointment completed and immediately generates and emails the patient's PDF copy. A consultation cannot be edited after saving (it is a medical record; a failed email is retried automatically and the PDF can be downloaded from the consultation page).
- **End shift / Sign out** (POST): closes the session, generates a **session report PDF** listing every consultation (prescription, advice, notes) and every action performed in that session (sign-in, check-ins, consultations, patient PDF deliveries/failures, shift end), emails it to the clinician as an attachment, signs them out, and shows a token-protected page to view/download the report online.
- **Stale sessions**: the `finalize_stale_sessions` job auto-closes any session open longer than `SHIFT_TIMEOUT_HOURS` (12 h) with the same report process and signs the browser out on its next request.
- A clinician's email delivery failures for both patient copies and session reports are recorded and retried by `retry_pending_deliveries` (up to 20 attempts, within the retention window).

### Administrators

Sign in at `/login/` → lands on `/manage/`.

- **Dashboard**: platform stats, pending clinician approvals, clinic table, scheduler job health (last run, result, next due), recent undigested audit events, and a **Send digests now** button.
- **Clinics** (`/manage/clinics/`): create and edit unlimited clinics. Per clinic: name, address, phone, email, opening/closing time, slot length, working days, how many days ahead patients can book, audit digest recipients, active/inactive. Inactive clinics disappear from public booking. Each clinic keeps its slug stable across renames.
- **Clinicians** (`/manage/clinicians/`): filter by status tabs and clinic; **approve / reject** pending registrations (with an optional note included in the email), **suspend** approved clinicians (closes any open session, emails the session report, blocks sign-in) and **reinstate** suspended ones; previously rejected applicants can be approved later. Administrators can also add an already-approved clinician directly (`/manage/clinicians/new/`). Each decision emails the clinician and is audited.
- **Appointments** (`/manage/appointments/`): all appointments across clinics, filter by clinic/status, paginated; admin-cancel a pending or booked appointment (notifies the patient by email + SMS and releases the slot).
- **Audit log** (`/manage/audit/`): recent **undigested** audit events only, filterable by clinic; **Send digests now**; see the audit design below.

No administrator account is created by migrations — use `seed_demo`, or create one with:

```powershell
.\.venv\Scripts\python.exe manage.py create_admin --username admin --email admin@example.com
```

---

## Audit digests (every 4 hours)

- Every meaningful action writes an `AuditEvent` (`audit/services.py: log_event`): admin sign-in/out, clinic created/updated, clinician registered/added/approved/rejected/suspended/reinstated, clinician sign-in, appointment booked/cancelled/expired/no-show/checked-in, consultation recorded, consultation PDF emailed/failed, session ended/auto-closed, session report emailed/failed.
- **Events contain no clinical content** — no prescriptions, advice or notes.
- Events are **clinic-scoped** (`clinic` FK) except platform-level events (administrator sign-in/out; new clinics are also recorded under the clinic). Each digest groups pending events by clinic. A clinic's digest goes to **that clinic's audit recipients + every active administrator's email**. Platform-level events go in a separate **platform digest** to administrator emails only.
- The `send_audit_digests` job runs every `AUDIT_INTERVAL_MINUTES` (240 = 4 hours); failed digests retry after 5 minutes and are never marked digested on failure.
- **After delivery, events are marked `digested_at` and leave the in-app log immediately.** The `purge_expired_data` job then hard-deletes digested events (and any undigested event older than the retention window). The email is the lasting audit record.
- `manage.py run_job send_audit_digests` or the admin **Send digests now** button triggers a digest immediately (still grouped per clinic, platform digest included).

---

## Data minimisation & retention

| Data | Lifetime in the database |
| --- | --- |
| Appointments | Purged `DATA_RETENTION_HOURS` (72 h) after completion / cancellation / expiry, or after the scheduled time for no-shows; stale pending bookings are expired after 20 min and purged 72 h later |
| Consultations (prescription, advice, notes) | Purged 72 h after the appointment is completed (cascade) / session deletion |
| Clinician sessions, session actions and reports | Purged 72 h after the session ended (or 72 h after sign-in if abandoned) |
| OTP challenges | Codes expire after 10 min; consumed/expired rows are deleted within an hour |
| PDF downloads / cancel links | Signed tokens expire after `DATA_RETENTION_HOURS` (72 h) via `max_age` |
| Audit events | Marked digested on delivery and deleted by the next purge; undigested events are purged after 72 h |
| Patients | Never have accounts. Only mandatory name/mobile/email + optional age/gender/reason are stored on the short-lived appointment |
| PDFs | Never stored on disk by the platform — generated on demand from the short-lived rows and emailed (the dev outbox stores copies of sent mail only for local development) |

`purge_expired_data` runs every 15 minutes and issues SQLite `VACUUM` at most once per 24 hours to reclaim disk space. All windows are configurable through environment variables (see `.env.example`).

---

## Configuration

Copy `.env.example` to `.env`. The most important variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | dev key | Set a long random value in production (also signs PDF/cancel tokens) |
| `DJANGO_DEBUG` | `true` | Set `false` in production |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1,[::1]` | Comma-separated hosts |
| `CSRF_TRUSTED_ORIGINS` | empty | e.g. `https://clinic.example.com` in production |
| `TIME_ZONE` | `Asia/Kolkata` | Display/booking timezone |
| `PLATFORM_NAME` | `MediSlot` | Brand name in emails, PDFs and pages |
| `BASE_URL` | `http://127.0.0.1:8000` | Public URL used inside emailed/SMS links |
| `DATA_RETENTION_HOURS` | `72` | Retention window and PDF/cancel token lifetime |
| `AUDIT_INTERVAL_MINUTES` | `240` | Audit digest period (4 hours) |
| `SHIFT_TIMEOUT_HOURS` | `12` | Auto-close stale clinician sessions; browser session age |
| `PENDING_HOLD_MINUTES` | `20` | Slot hold while OTP verification is pending |
| `OTP_TTL_MINUTES` / `OTP_MAX_ATTEMPTS` / `OTP_RESEND_COOLDOWN_SECONDS` / `OTP_MAX_RESENDS_PER_HOUR` | `10` / `5` / `30` / `6` | OTP policy |
| `SCHEDULER_TICK_SECONDS` | `30` | Poll interval for `run_scheduler` |
| `DEV_OUTBOX_VIEW` | `= DEBUG` | Enable `/dev/outbox/` |
| `EMAIL_BACKEND` | outbox when DEBUG, SMTP otherwise | `core.mail_backends.OutboxEmailBackend` or `django.core.mail.backends.smtp.EmailBackend` |
| `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`, `DEFAULT_FROM_EMAIL` | — | SMTP settings |
| `SMS_BACKEND` | `core.sms.OutboxSMSBackend` | Optional SMS notices: `OutboxSMSBackend` (no real sends), `TwilioSMSBackend` or `HttpSMSBackend` |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER` | — | Twilio SMS |
| `SMS_HTTP_URL`, `SMS_HTTP_API_KEY`, `SMS_HTTP_SENDER`, `SMS_SENDER_ID` | — | Generic HTTP SMS gateway (JSON POST `{"to", "message", "sender"}`) |
| `DATABASE_PATH` | `db.sqlite3` | SQLite file location (absolute, or relative to the project) |
| `OUTBOX_DIR` | `outbox` | Outbox folder location |
| `TRUST_PROXY_HEADERS` | `false` | Trust `X-Forwarded-Proto: https` from Cloudflare Tunnel / TLS proxy |
| `SECURE_SSL_REDIRECT` | `false` | Redirect HTTP → HTTPS (leave `false` for local dev) |
| `SECURE_HSTS_SECONDS` | `0` | HSTS max-age (e.g. `31536000` in production) |
| `WHITENOISE_MAX_AGE` | `300` | Browser cache lifetime for unhashed static files |

### Moving to real email (required) / SMS (optional)

Patient verification uses **email OTP only**, so real SMTP delivery is all that is needed for the booking flow:

```dotenv
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=smtp.yourprovider.com
EMAIL_PORT=587
EMAIL_HOST_USER=…
EMAIL_HOST_PASSWORD=…
EMAIL_USE_TLS=true
DEFAULT_FROM_EMAIL=MediSlot <no-reply@yourdomain.com>
```

SMS notices (booking confirmation, cancellation, consultation-ready link) are best-effort and optional. Leave `SMS_BACKEND=core.sms.OutboxSMSBackend` (default) to keep them in the local outbox and disable real SMS sends, or configure one of:

```dotenv
SMS_BACKEND=core.sms.TwilioSMSBackend
TWILIO_ACCOUNT_SID=…
TWILIO_AUTH_TOKEN=…
TWILIO_FROM_NUMBER=+1…
```

…or `SMS_BACKEND=core.sms.HttpSMSBackend` with `SMS_HTTP_URL` for a local gateway. Both providers use only the Python standard library (`urllib`), so no extra packages are required.

### Production checklist

- Set `DJANGO_DEBUG=false`, a strong `DJANGO_SECRET_KEY`, real `DJANGO_ALLOWED_HOSTS`, `BASE_URL`, `CSRF_TRUSTED_ORIGINS`, `TRUST_PROXY_HEADERS=true` (behind the tunnel/proxy) and `SECURE_SSL_REDIRECT=true`.
- Use a persistent cache (Redis/Memcached) for rate limits when running multiple processes — the default `LocMemCache` is per-process.
- Run `manage.py collectstatic` and serve `staticfiles/` (Waitress + WhiteNoise does this).
- Run `manage.py run_scheduler` as a supervised background process (`register_hub_tasks.ps1` does this on Windows).
- Keep `DEV_OUTBOX_VIEW=false` so `/dev/outbox/` is not served.
- Replace the demo seed with real accounts (`create_admin`, admin-created clinicians) and rotate any credentials shared during setup.
- Back up SQLite regularly (`scripts\backup_db.py`; copy `backups\` off the device too) — remembering that the platform intentionally keeps only recent data.

---

## Scheduler jobs

| Job | Interval | Retry on failure | What it does |
| --- | --- | --- | --- |
| `send_audit_digests` | 240 min | 5 min | Emails per-clinic and platform audit digests, marks events digested |
| `finalize_stale_sessions` | 5 min | 2 min | Auto-closes clinician sessions open beyond `SHIFT_TIMEOUT_HOURS`, emails their reports |
| `retry_pending_deliveries` | 2 min | 2 min | Retries patient consultation PDFs and session report PDFs whose email failed (max 20 attempts, within retention) |
| `expire_pending_appointments` | 5 min | 2 min | Expires unverified bookings after `PENDING_HOLD_MINUTES`, releases slots |
| `mark_no_shows` | 10 min | 5 min | Marks booked appointments as no-show 60 min after their scheduled time if not checked in |
| `purge_expired_data` | 15 min | 5 min | Deletes everything past retention (appointments, consultations, sessions, OTPs, audit events) and VACUUMs SQLite daily |

Every run is recorded in `core.JobRun` and shown on the admin dashboard (`/manage/`).

---

## Tests

```powershell
.\.venv\Scripts\python.exe manage.py test
```

The suite (66 tests) covers:

- `booking/tests.py` — full book → OTP → confirm → calendar → cancel flow, mandatory/optional fields, slot holding and database uniqueness, hold expiry, resend cooldown/limits, invalid cancel tokens, public pages.
- `accounts/tests.py` — clinician registration + admin approval/rejection/suspension/reinstatement, direct add, login lockout, stale-session handling, public pages, dev outbox toggle.
- `consultations/tests.py` — check-in rules, consultation validation/saving, patient PDF email + link permissions/expiry/scoping, failure + retry delivery, end-shift session report PDF and landing page, stale session auto-close, cross-clinician isolation.
- `audit/tests.py` — per-clinic + platform digest grouping, recipient lists, failure retention/retry, no-recipient skipping, purge rules.
- `portal/tests.py` — admin access control, dashboard stats/jobs/badges, clinic CRUD + public visibility, clinician filters/actions, appointments filters/pagination/admin cancel, audit log filter + send-now (success and failure).
- `core/tests.py` — signed tokens, outbox email/SMS backends and dev outbox serving attachments, job runner scheduling/retry intervals, 72-hour retention purge + VACUUM, PWA manifest + service worker + install banner.

Tests use in-memory email/SMS backends and never touch `db.sqlite3` or `./outbox/`.

---

## Project layout

```
clinicbook/          Django project settings, URLs, WSGI/ASGI
core/                home, dev outbox, email/SMS backends, signed tokens, rate limiting,
                     job registry + run_scheduler/run_job, PDF generation, retention purge,
                     seed_demo / create_admin, shared test helpers
accounts/            custom User (admin/clinician), ClinicianProfile, auth views,
                     registration, admin clinician management, decorators
clinics/             Clinic model + admin CRUD
booking/             Appointment, OtpChallenge, slot/OTP/confirmation/cancel services,
                     public booking views, calendar .ics, admin appointment list/cancel
consultations/       ClinicianSession, SessionAction, Consultation, session lifecycle,
                     patient PDF delivery, clinician portal views, token-protected PDF views
audit/               AuditEvent, digest builder/sender, purge
portal/              Administrator dashboard, audit log, send-now views (/manage/)
templates/           Server-rendered templates (public, clinician portal, admin, records)
static/              Hand-written CSS and small JS (no external CDN dependencies)
static/js/sw.js      PWA service worker (network-first; caches public static assets only)
static/icons/        Generated app icons (scripts/make_icons.py)
scripts/             Hub operations: start_hub.ps1, run_web/run_scheduler.ps1,
                     register_hub_tasks.ps1, backup_db.py, make_icons.py,
                     cloudflared-config.example.yml
outbox/              Generated at runtime in development (gitignored)
backups/             SQLite backups from backup_db.py (gitignored)
```

## Notes & design choices

- **No external frontend dependencies**: plain server-rendered Django templates, one CSS file and a small progressive-enhancement JS file (flash auto-dismiss, confirm dialogs, OTP digit filtering/auto-submit, hold countdown, PWA install prompt). Works fully offline.
- **Installable web app, not a native app**: the PWA shares the exact same Django views and keeps patient data out of browser caches — the service worker caches only public static assets.
- **Patients are not users**: no accounts or passwords for patients; identity is proven per booking with an email OTP, and records are accessed through signed, expiring capability links.
- **Suspended/rejected accounts**: deactivated immediately; any stale browser session is cleared on the next sign-in attempt or clinician request, and open sessions are finalised with a report.
- **Append-only consultation**: once saved, a consultation cannot be edited through the UI (audit-friendly). The PDF is regenerated from the stored record until retention purges it.
- **Time zone**: all times are stored in UTC and rendered in `TIME_ZONE`; slot grids are generated from each clinic's opening/closing time and `slot_minutes`.
- **Admin `/manage/` is separate from Django's built-in admin site** (which is not enabled); access is controlled by `role="admin"` or superuser via the `admin_required` decorator.
