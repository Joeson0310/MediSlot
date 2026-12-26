# Runs the MediSlot background scheduler (digests, stale sessions, retries, purge).
# Used by the scheduled task; logs go to logs\scheduler.log.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
New-Item -ItemType Directory -Force -Path (Join-Path $root "logs") | Out-Null
$env:PYTHONUNBUFFERED = "1"

$python = Join-Path $root ".venv\Scripts\python.exe"
$log = Join-Path $root "logs\scheduler.log"

& $python manage.py run_scheduler *>> $log
