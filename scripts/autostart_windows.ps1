<#
.SYNOPSIS
Register or unregister BuddyAI to auto-start at Windows logon in tray mode with lazy model loading.
#>
param(
    [ValidateSet("Install", "Uninstall", "Status")]
    [string]$Action = "Install"
)

$ErrorActionPreference = "Stop"
$TaskName = "BuddyAI_AutoStart"
$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $Python)) { $Python = Join-Path $Root ".venv\Scripts\python.exe" }
$MainPy = Join-Path $Root "main.py"

if ($Action -eq "Status") {
    $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($t) { Write-Host "Installed: $($t.State)" } else { Write-Host "Not installed" }
    exit 0
}

if ($Action -eq "Uninstall") {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed scheduled task $TaskName."
    exit 0
}

$act = New-ScheduledTaskAction -Execute $Python -Argument "`"$MainPy`" --tray --lazy-models" -WorkingDirectory $Root
$trig = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger $trig -Settings $settings -Force | Out-Null
Write-Host "Registered $TaskName (tray + lazy models at logon)." -ForegroundColor Green
