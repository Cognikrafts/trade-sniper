# register_windows_task.ps1 - run the pipeline every day at 19:00 on this PC (Windows Task Scheduler).
# The pipeline skips weekends and exchange holidays itself, so the task runs daily.
# Run from the watchlist_pipeline/ folder:   .\deploy\register_windows_task.ps1
param(
    [string] $Time = "19:00",
    [string] $TaskName = "WatchlistPipeline",
    [string] $Python = (Resolve-Path "..\.venv\Scripts\python.exe").Path
)
$ErrorActionPreference = "Stop"
$dir = (Get-Location).Path
$action = New-ScheduledTaskAction -Execute $Python -Argument "run_pipeline.py" -WorkingDirectory $dir
$trigger = New-ScheduledTaskTrigger -Daily -At $Time
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 8) `
    -RunOnlyIfNetworkAvailable
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host "Registered '$TaskName' daily at $Time -> $Python run_pipeline.py (in $dir)"
Write-Host "Secrets come from $dir\.env (copy .env.example). Remove with: Unregister-ScheduledTask -TaskName $TaskName"
