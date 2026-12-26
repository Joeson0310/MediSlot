# Runs the MediSlot web app (Waitress WSGI + WhiteNoise static files).
# Used by the scheduled task; logs go to logs\web.log.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
New-Item -ItemType Directory -Force -Path (Join-Path $root "logs") | Out-Null
$env:PYTHONUNBUFFERED = "1"

$waitress = Join-Path $root ".venv\Scripts\waitress-serve.exe"
$log = Join-Path $root "logs\web.log"

# The trusted-proxy flags let Waitress pass Cloudflare's X-Forwarded-Proto header
# to Django (needed for SECURE_SSL_REDIRECT / secure cookies behind a tunnel).
& $waitress --listen=127.0.0.1:8000 --threads=8 `
  --trusted-proxy=127.0.0.1 --trusted-proxy-headers=x-forwarded-proto `
  clinicbook.wsgi:application *>> $log
