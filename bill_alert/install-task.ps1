<#
.SYNOPSIS
  Registers the TallyPrime bill-alert watcher to start with Windows.

.DESCRIPTION
  Run once, in PowerShell opened with "Run as administrator", from the project folder:

      powershell -ExecutionPolicy Bypass -File bill_alert\install-task.ps1

  Creates one scheduled task, \TallyAutomation\Tally Bill Alert, that runs as the current Windows
  user whether or not anyone is logged in (no password is stored: S4U logon), like the
  other Tally Automation tasks:

  * starts at system startup, after 1 minute so Tailscale is up
  * runs bill_alert\bill_alert.py with the project's own Python, no time limit
  * if it stops, Windows restarts it (3 times, 5 minutes apart)

  Its log is bill_alert\bill_alert.log. Remove it again with:  -Remove
#>
#Requires -RunAsAdministrator
param([switch]$Remove)
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$root = Split-Path -Parent $here
$taskPath = "\TallyAutomation\"
$taskName = "Tally Bill Alert"

if ($Remove) {
    Unregister-ScheduledTask -TaskPath $taskPath -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed '$taskName'."
    return
}

$python = Join-Path $root "tally_env\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "Python environment not found at $python" }
if (-not (Test-Path (Join-Path $here "alert.env"))) { throw "Create bill_alert\alert.env first (copy alert.env.example)." }

$user = "$env:USERDOMAIN\$env:USERNAME"
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
$trigger = New-ScheduledTaskTrigger -AtStartup
$trigger.Delay = "PT1M"
$action = New-ScheduledTaskAction -Execute $python -Argument "`"$here\bill_alert.py`"" -WorkingDirectory $root
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName $taskName -TaskPath $taskPath -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force `
    -Description "Emails an alert when TallyPrime generates an e-way bill or e-invoice. Project: $root" | Out-Null

Start-ScheduledTask -TaskPath $taskPath -TaskName $taskName
Write-Host "Registered and started '$taskName'. It runs at every Windows startup."
Write-Host "Check:  Get-ScheduledTask -TaskPath $taskPath -TaskName '$taskName' | Get-ScheduledTaskInfo"
Write-Host "Log:    $here\bill_alert.log"
