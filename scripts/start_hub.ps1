# Starts (or restarts) the MediSlot hub processes on this Windows PC:
#   - Waitress web app on http://127.0.0.1:8000
#   - background scheduler (manage.py run_scheduler)
#   - optionally a Cloudflare Quick Tunnel (-Tunnel)
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\start_hub.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\start_hub.ps1 -Tunnel
#
# Note: a Quick Tunnel URL is random and changes each run; for a stable URL use
# a named Cloudflare Tunnel (see README -> "Admin-device hub").
param(
    [switch]$Tunnel,
    [int]$Port = 8000
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
New-Item -ItemType Directory -Force -Path (Join-Path $root "logs") | Out-Null

$python = Join-Path $root ".venv\Scripts\python.exe"
$waitress = Join-Path $root ".venv\Scripts\waitress-serve.exe"

# Stop previously started hub processes (web, scheduler, and Quick Tunnel if asked).
$pattern = "waitress-serve|clinicbook\.wsgi|manage\.py\s+run_scheduler"
if ($Tunnel) { $pattern = "$pattern|cloudflared\.exe.*tunnel" }
Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='waitress-serve.exe' OR Name='cloudflared.exe'" |
    Where-Object { $_.CommandLine -match $pattern } |
    ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
        Write-Host "stopped $($_.Name) pid=$($_.ProcessId)"
    }
Start-Sleep -Milliseconds 800

$web = Start-Process -FilePath $waitress `
    -ArgumentList "--listen=127.0.0.1:$Port", "--threads=8", "--trusted-proxy=127.0.0.1", "--trusted-proxy-headers=x-forwarded-proto", "clinicbook.wsgi:application" `
    -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardOutput "logs\web.out.log" -RedirectStandardError "logs\web.err.log" -PassThru

$scheduler = Start-Process -FilePath $python `
    -ArgumentList "manage.py", "run_scheduler" `
    -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardOutput "logs\scheduler.out.log" -RedirectStandardError "logs\scheduler.err.log" -PassThru

Start-Sleep -Seconds 3
Write-Host "web:       pid=$($web.Id) running=$(-not $web.HasExited) http://127.0.0.1:$Port/"
Write-Host "scheduler: pid=$($scheduler.Id) running=$(-not $scheduler.HasExited)"

if ($Tunnel) {
    $cloudflared = (Get-Command cloudflared -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    if (-not $cloudflared) {
        $candidate = Join-Path $env:USERPROFILE ".local\bin\cloudflared.exe"
        if (Test-Path $candidate) { $cloudflared = $candidate }
    }
    if (-not $cloudflared) {
        Write-Warning "cloudflared not found; install it or add it to PATH. Web + scheduler are running."
        return
    }
    $cf = Start-Process -FilePath $cloudflared `
        -ArgumentList "tunnel", "--url", "http://127.0.0.1:$Port", "--no-autoupdate" `
        -WorkingDirectory $root -WindowStyle Hidden `
        -RedirectStandardOutput "logs\cloudflared.out.log" -RedirectStandardError "logs\cloudflared.err.log" -PassThru
    $url = $null
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Milliseconds 500
        $text = (Get-Content "logs\cloudflared.err.log" -Raw -ErrorAction SilentlyContinue) + "`n" +
                (Get-Content "logs\cloudflared.out.log" -Raw -ErrorAction SilentlyContinue)
        $m = [regex]::Match($text, "https://[a-z0-9-]+\.trycloudflare\.com")
        if ($m.Success) { $url = $m.Value; break }
    }
    Write-Host "tunnel:    pid=$($cf.Id) url=$url"
    if ($url) {
        Write-Host "Update BASE_URL in .env to $url and restart web + scheduler for emailed links to match." -ForegroundColor Yellow
    }
}
