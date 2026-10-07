# Registers Meter Minder as a hidden background task that starts at user logon
# and restarts on failure. Re-run to update; remove with:
#   Unregister-ScheduledTask -TaskName MeterMinder -Confirm:$false
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$pythonw = Join-Path $root '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $pythonw)) { throw "Not found: $pythonw (create .venv first)" }

$action   = New-ScheduledTaskAction -Execute $pythonw -Argument 'server.py' -WorkingDirectory $root
$trigger  = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName 'MeterMinder' -Action $action -Trigger $trigger -Settings $settings `
    -Description 'Polls Tuya meters every 10 min into SQLite and serves http://localhost:8765' -Force | Out-Null
Start-ScheduledTask -TaskName 'MeterMinder'
Write-Host 'MeterMinder task installed and started: http://localhost:8765'
