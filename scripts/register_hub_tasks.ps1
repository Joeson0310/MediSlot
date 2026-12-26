# Registers Windows Scheduled Tasks so the MediSlot hub starts automatically at
# logon and backs up the SQLite database every night. Run from an elevated
# PowerShell (Run as Administrator):
#
#   powershell -ExecutionPolicy Bypass -File scripts\register_hub_tasks.ps1
#
# Tasks created:
#   MediSlot Web        -> scripts\run_web.ps1 (at logon)
#   MediSlot Scheduler  -> scripts\run_scheduler.ps1 (at logon)
#   MediSlot Backup     -> scripts\backup_db.py --keep 30 (daily 02:00)
#
# Remove with: Get-ScheduledTask -TaskName "MediSlot *" | Unregister-ScheduledTask -Confirm:$false
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"
$powershell = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Error "Please run this script from an elevated PowerShell (Run as Administrator)."
    exit 1
}

if (-not (Test-Path $python)) {
    Write-Error "Virtualenv python not found at $python"
    exit 1
}

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

$logonTrigger = New-ScheduledTaskTrigger -AtLogOn
$logonPrincipal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

$webAction = New-ScheduledTaskAction -Execute $powershell `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$(Join-Path $root 'scripts\run_web.ps1')`"" `
    -WorkingDirectory $root
$schedulerAction = New-ScheduledTaskAction -Execute $powershell `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$(Join-Path $root 'scripts\run_scheduler.ps1')`"" `
    -WorkingDirectory $root

Register-ScheduledTask -TaskName "MediSlot Web" -Action $webAction -Trigger $logonTrigger `
    -Principal $logonPrincipal -Settings $settings -Description "MediSlot web hub (Waitress on 127.0.0.1:8000)" -Force | Out-Null
Register-ScheduledTask -TaskName "MediSlot Scheduler" -Action $schedulerAction -Trigger $logonTrigger `
    -Principal $logonPrincipal -Settings $settings -Description "MediSlot background scheduler" -Force | Out-Null

$backupTrigger = New-ScheduledTaskTrigger -Daily -At 2:00am
$backupAction = New-ScheduledTaskAction -Execute $python `
    -Argument "scripts\backup_db.py --keep 30" -WorkingDirectory $root
$backupSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName "MediSlot Backup" -Action $backupAction -Trigger $backupTrigger `
    -Principal $logonPrincipal -Settings $backupSettings -Description "Nightly MediSlot SQLite backup to backups\" -Force | Out-Null

Write-Host "Registered scheduled tasks:" -ForegroundColor Green
Get-ScheduledTask -TaskName "MediSlot *" | Select-Object TaskName, State | Format-Table -AutoSize
Write-Host "Start them now with: Start-ScheduledTask -TaskName 'MediSlot Web','MediSlot Scheduler'"
Write-Host "For a stable public URL, install a named Cloudflare Tunnel as a service (README)."
