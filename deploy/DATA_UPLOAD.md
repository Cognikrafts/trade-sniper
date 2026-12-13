# Back up your pipeline data and seed the GCS bucket

Do this **once, after `terraform apply`** (GET_STARTED.md step 3) and **before the VM's first run**.
It copies what the pipeline needs from your PC to the bucket, so the VM doesn't spend hours downloading
3 years of bhavcopy again.

## What goes up, and what stays on your PC

From `watchlist_pipeline\data\market_data\`:

| Folder / file | Size today | Upload? | Why |
|---|---|---|---|
| `bhavcopy\` (nse + bse + `_BOOTSTRAP_DONE`) | ~950 MB | **yes, all of it** | ~3 years of history for history_metrics. **`_BOOTSTRAP_DONE` must go up too**, or the VM starts the multi-hour backfill |
| `reference\` (EQUITY_L, index lists, `holidays\NSE_holidays_2026.csv`) | 0.3 MB | **yes** | universe and company names; the VM's holiday gate reads `holidays\` at every boot |
| `market_context\` (FII/DII + regime history) | small | **yes** | the regime (M) needs its history |
| `trade_model\` (journal, outcomes, backtest, calibration.yaml) | 1.2 MB | **yes** | the learned calibration (min_p_t1 0.70, T1 71%). Without it the plan falls back to the priors |
| `2026-12-11\` | 3.7 MB | **yes, only this date** | the first day of the full flow; the next run reads "yesterday's" ranking and filings from it |
| `raw\tapetide\extras\`, `raw\tapetide\usage_month.json` | part of 41 MB | yes | fundamentals extras cache and this month's API usage counter |
| `raw\newsapi\` | 3 MB | yes | news cache and usage counter (saves API quota) |
| `raw\tapetide\<date>\`, `raw\tapetide\bad\`, `raw\tapetide_price\` | ~45 MB | no | same-day caches only; rebuilt on the VM |
| `2026-11-27` … `2026-12-10` | ~11 MB | no | before the full flow; not needed |
| `logs\`, `debug\` | 3 MB | no | local run logs; the VM writes its own |

Total upload is about 1 GB. Upload cost is nothing; storage is about $0.02/GB-month.

## 0. Before you start

- **Close Excel** (or anything that has `2026-12-11\trade_plan.csv` open). The last re-run couldn't write that file.
  Then refresh the 11 Dec plan once, so the uploaded copy uses the latest calibration. From `watchlist_pipeline\`:
  ```powershell
  ..\.venv\Scripts\python.exe run_pipeline.py --date 2026-12-11 --only trade_plan
  ```
- Run the steps below in **PowerShell**, starting in `watchlist_pipeline\`:
  ```powershell
  cd C:\Users\m10ar\Documents\trade-sniper\watchlist_pipeline
  ```

## 1. Local backup first (a zip on your PC)

This is your safety copy of everything, including the folders that don't go to the bucket.

```powershell
New-Item -ItemType Directory -Force "$HOME\Documents\trade-sniper-backup" | Out-Null
```
```powershell
Compress-Archive -Path data\market_data\* -DestinationPath "$HOME\Documents\trade-sniper-backup\market_data_2026-12-12.zip" -CompressionLevel Optimal
```
Takes a few minutes (about 1 GB in, roughly 250–400 MB out). Check it opened fine:
```powershell
Get-Item "$HOME\Documents\trade-sniper-backup\market_data_2026-12-12.zip" | Select-Object Name, Length
```
Optionally copy that zip to Google Drive or an external disk too.

## 2. Point the upload tool at the bucket

The bucket name comes from Terraform (`<project>-watchlist-data`):

```powershell
$env:WATCHLIST_GCS_BUCKET = (terraform -chdir=..\deploy\terraform output -raw data_bucket)
```
```powershell
$env:GOOGLE_CLOUD_PROJECT = (gcloud config get-value project)
```
```powershell
$env:WATCHLIST_GCS_BUCKET
```
The last command should print something like `your-project-watchlist-data`.

`tools\gcs_upload.py` is used instead of plain `gcloud storage cp` because it **keeps file times**; the
pipeline's cache rules rely on them. It uses your `gcloud auth application-default login` credentials.

## 3. See what would go up (dry run)

```powershell
..\.venv\Scripts\python.exe tools\gcs_upload.py data\market_data\bhavcopy --to bhavcopy/ --dry-run
```
It lists the first 50 files and a count (about 1,490 files plus `_BOOTSTRAP_DONE`).

## 4. Upload

One command per folder. Each prints `Uploaded N of M files to gs://…`. If one stops halfway (network),
run it again with `--skip-existing` added: only the missing files go up.

**Bhavcopy, all history (the big one, ~950 MB):**
```powershell
..\.venv\Scripts\python.exe tools\gcs_upload.py data\market_data\bhavcopy --to bhavcopy/
```

**Reference lists and the holiday files:**
```powershell
..\.venv\Scripts\python.exe tools\gcs_upload.py data\market_data\reference --to reference/
```

**Market context (FII/DII, regime history):**
```powershell
..\.venv\Scripts\python.exe tools\gcs_upload.py data\market_data\market_context --to market_context/
```

**Trade model (journal, outcomes, backtest, calibration):**
```powershell
..\.venv\Scripts\python.exe tools\gcs_upload.py data\market_data\trade_model --to trade_model/
```

**Market data for 11 Dec 2026 only:**
```powershell
..\.venv\Scripts\python.exe tools\gcs_upload.py data\market_data\2026-12-11 --to 2026-12-11/
```

**API caches (fundamentals extras, usage counters, news):**
```powershell
..\.venv\Scripts\python.exe tools\gcs_upload.py data\market_data\raw\tapetide\extras --to raw/tapetide/extras/
```
```powershell
..\.venv\Scripts\python.exe tools\gcs_upload.py data\market_data\raw\tapetide\usage_month.json --to raw/tapetide/
```
```powershell
..\.venv\Scripts\python.exe tools\gcs_upload.py data\market_data\raw\newsapi --to raw/newsapi/
```

## 5. Check the bucket

```powershell
gcloud storage ls "gs://$env:WATCHLIST_GCS_BUCKET/market_data/"
```
Expect exactly: `2026-12-11/`, `bhavcopy/`, `market_context/`, `raw/`, `reference/`, `trade_model/`.

```powershell
gcloud storage ls "gs://$env:WATCHLIST_GCS_BUCKET/market_data/bhavcopy/_BOOTSTRAP_DONE"
```
```powershell
gcloud storage ls "gs://$env:WATCHLIST_GCS_BUCKET/market_data/reference/holidays/"
```
```powershell
gcloud storage du "gs://$env:WATCHLIST_GCS_BUCKET/market_data" --summarize --readable-sizes
```
The first must list the file (not "matched no objects"), the second `NSE_holidays_2026.csv`, the last about 1 GB.

Compare file counts with your PC:
```powershell
(Get-ChildItem data\market_data\bhavcopy -Recurse -File).Count
```
```powershell
(gcloud storage ls "gs://$env:WATCHLIST_GCS_BUCKET/market_data/bhavcopy/**" | Measure-Object -Line).Lines
```
The two numbers should match.

## Later

- **Every January:** add the new year's NSE holiday list, or the gate treats every weekday as a trading day:
  ```powershell
  ..\.venv\Scripts\python.exe tools\gcs_upload.py NSE_holidays_2027.csv --to reference/holidays/
  ```
- **From now on the bucket is the master copy.** The VM pulls from it each morning and pushes results back.
  Don't re-upload old local folders over it. To get the VM's results onto your PC (read-only copy):
  ```powershell
  gcloud storage rsync --recursive "gs://$env:WATCHLIST_GCS_BUCKET/market_data/trade_model" data\market_data\trade_model
  ```
- **Ledgers** land in `gs://<bucket>/ledger/<date>/`. Download a day to check it by hand:
  ```powershell
  gcloud storage cp --recursive "gs://$env:WATCHLIST_GCS_BUCKET/ledger/2026-12-14" .
  ```
- **The bucket keeps old versions for 30 days**, so an accidental overwrite can be recovered:
  `gcloud storage ls --all-versions gs://<bucket>/market_data/trade_model/calibration.yaml`.
