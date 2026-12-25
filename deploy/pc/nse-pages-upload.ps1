# Scrape the NSE pages on this PC and upload them to the data bucket for the VM's next morning run.
#
# Why: NSE answers HTTP 403 to Google Cloud IPs, so the VM cannot scrape nseindia.com. Without these files the VM
# still runs: it rebuilds the 7 attention lists from the bhavcopy, but FII/DII, board meetings, results,
# shareholding and pledges are then missing for that day.
#
# Which day: after 16:00 IST the pages show today's session; before that, the previous trading day's.
# The VM's 07:00 run is for the previous trading day and pulls market_data/<day>/ from the bucket, and its
# scraper skips every page whose files are already there.
#
# The IPO step runs here too: if the IPO sites also refuse the VM, it works from last evening's GMP and company
# details instead of having none.
#
# Run by hand:   powershell -ExecutionPolicy Bypass -File deploy\pc\nse-pages-upload.ps1
# Schedule it:   see deploy\GET_STARTED.md ("NSE pages from your PC")
param(
  [string]$Bucket = $(if ($env:WATCHLIST_GCS_BUCKET) { $env:WATCHLIST_GCS_BUCKET } else { "trade-sniper-watchlist-data" }),
  [string]$Day = ""
)
# "Continue", not "Stop": the Python tools log to stderr, and Windows PowerShell 5.1 would turn each such line
# into a fatal error under "Stop". Every step checks $LASTEXITCODE instead.
$ErrorActionPreference = "Continue"
$repo = Resolve-Path (Join-Path $PSScriptRoot "..\..")
$wp = Join-Path $repo "watchlist_pipeline"
$py = Join-Path $repo ".venv\Scripts\python.exe"
$md = Join-Path $wp "data\market_data"
$logDir = Join-Path $md "logs\pc_upload"
New-Item -ItemType Directory -Force $logDir | Out-Null
$log = Join-Path $logDir ("{0:yyyy-MM-dd_HHmm}.log" -f (Get-Date))
function Write-Log($m) { $line = "{0:HH:mm:ss} {1}" -f (Get-Date), $m; Write-Host $line; Add-Content $log $line }

Set-Location $wp
$env:PYTHONUTF8 = "1"
$ist = [System.TimeZoneInfo]::ConvertTimeBySystemTimeZoneId((Get-Date), "India Standard Time")

if (-not $Day) {
  $today = $ist.ToString("yyyy-MM-dd")
  & $py tools/trading_day.py --market-data $md --date $today *> $null
  $todayTrades = ($LASTEXITCODE -eq 0)
  if ($todayTrades -and $ist.Hour -ge 16) {
    $Day = $today
  } else {
    $Day = (& $py tools/trading_day.py --market-data $md --date $today --previous).Trim()
  }
}
if (-not $Day) { Write-Log "could not work out the trading day (holiday files in $md\reference\holidays?)"; exit 1 }
& $py run_pipeline.py --local --only ipo --date $Day --skip-bootstrap --force 2>&1 | ForEach-Object { "$_" } | Add-Content $log
# Only the site data. snapshots, seen and state (bot-check waiting time) belong to the machine that wrote them.
$ipo = @("latest", "history", "details", "subscription", "nse") | ForEach-Object { Join-Path $md "ipo\$_.json" } | Where-Object { Test-Path $_ }
if ($ipo) {
  & $py tools/gcs_upload.py @ipo --to "ipo/" --bucket $Bucket 2>&1 | ForEach-Object { "$_" } | Add-Content $log
  if ($LASTEXITCODE -ne 0) { Write-Log "IPO data upload FAILED (continuing with the NSE pages)" } else { Write-Log "IPO data uploaded" }
}

Write-Log "NSE pages for $Day -> gs://$Bucket/market_data/$Day/"

& $py run_pipeline.py --local --only nse_scraper --date $Day --skip-bootstrap --force 2>&1 | ForEach-Object { "$_" } | Add-Content $log
if ($LASTEXITCODE -ne 0) { Write-Log "scraper exited $LASTEXITCODE (uploading whatever it saved)" }

$dir = Join-Path $md $Day
if (-not (Test-Path (Join-Path $dir "gainers.csv"))) { Write-Log "no gainers.csv saved: NSE blocked this PC too? nothing uploaded"; exit 1 }
# pipeline_run.json is the VM's own step record for that day: never overwrite it from here, so it is moved
# aside during the upload. (gcloud storage rsync on Windows silently copied nothing here, hence gcs_upload.py.)
$run = Join-Path $dir "pipeline_run.json"
$aside = Join-Path $md "pipeline_run.$Day.pc.json"
if (Test-Path $run) { Move-Item $run $aside -Force }
try {
  & $py tools/gcs_upload.py $dir --to "$Day/" --bucket $Bucket 2>&1 | ForEach-Object { "$_" } | Add-Content $log
  $rc = $LASTEXITCODE
} finally {
  if (Test-Path $aside) { Move-Item $aside $run -Force }
}
if ($rc -ne 0) { Write-Log "upload FAILED (exit $rc; gcloud auth application-default login?)"; exit 1 }
Write-Log ((Get-Content $log | Select-String "^Uploaded.*/$Day/" | Select-Object -Last 1).Line + "; the VM's next run uses them")
