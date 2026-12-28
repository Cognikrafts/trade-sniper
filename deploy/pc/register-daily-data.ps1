# Run deploy\pc\cpr-data-upload.ps1 on this PC (Windows Task Scheduler): weekdays at 20:15, after NSE's evening files,
# and at 07:00, for what was announced overnight or on the weekend. The VM's CPR run (about 07:40) uses the upload.
#
# Register:   powershell -ExecutionPolicy Bypass -File deploy\pc\register-daily-data.ps1
# Try it now: Start-ScheduledTask -TaskName "trade-sniper CPR data"
# Remove:     Unregister-ScheduledTask -TaskName "trade-sniper CPR data"
#
# The task runs only while you are signed in (a locked screen is fine): NSE sometimes blocks a hidden browser, and the
# retry then needs to show Chrome. It wakes a sleeping PC if Windows allows wake timers, and runs late if the start
# time was missed.
param(
  [string[]]$Time = @("20:15", "07:00"),
  [string]$TaskName = "trade-sniper CPR data"
)
$ErrorActionPreference = "Stop"
$script = (Resolve-Path (Join-Path $PSScriptRoot "cpr-data-upload.ps1")).Path
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
  -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
$trigger = $Time | ForEach-Object {
  New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday -At $_
}
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host "Registered '$TaskName': weekdays at $($Time -join ' and ')"
