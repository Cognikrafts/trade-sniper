# Refresh the CPR data on this PC and upload the files a cloud machine may not get itself (cpr/inbox/ in the data
# bucket). The VM's CPR run takes from them whatever is later than its own.
#
# Why: www.nseindia.com answers HTTP 403 to Google Cloud. Without this upload the VM still makes its list from NSE's
# archive files, but it misses results meetings announced after the evening bulletin (about 1 in 11 in Oct-Nov 2026).
#
# By hand:   powershell -ExecutionPolicy Bypass -File deploy\pc\cpr-data-upload.ps1
# Schedule:  powershell -ExecutionPolicy Bypass -File deploy\pc\register-daily-data.ps1
# Log:       cpr_markov_rl_pipeline\data\daily\pc_upload.log
$ErrorActionPreference = "Continue"   # Python logs to stderr; every step checks $LASTEXITCODE instead
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$py = Join-Path $repo ".venv\Scripts\python.exe"
Set-Location (Join-Path $repo "cpr_markov_rl_pipeline")
$env:PYTHONUTF8 = "1"
New-Item -ItemType Directory -Force "data\daily" | Out-Null
$log = "data\daily\pc_upload.log"
"===== {0:yyyy-MM-dd HH:mm}" -f (Get-Date) | Add-Content $log

& $py steps\daily_update.py 2>&1 | ForEach-Object { "$_" } | Add-Content $log
$data = $LASTEXITCODE
if ($data -eq 2) { Write-Host "another daily update is running"; exit 2 }
& $py steps\cloud.py inbox 2>&1 | ForEach-Object { "$_" } | Tee-Object -Variable out | Add-Content $log
$up = $LASTEXITCODE
Write-Host ("data {0}; {1}" -f $(if ($data -eq 0) { "READY" } else { "NOT READY (data\daily\status.md)" }), ($out | Select-Object -Last 1))
exit $(if ($up -ne 0) { $up } else { $data })
