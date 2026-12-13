# trade-sniper

A daily NSE watchlist with trade plans, paper-traded automatically, and a journal that learns from the results.

| Folder | What it is | Runs where |
|---|---|---|
| [`watchlist_pipeline/`](watchlist_pipeline/README.md) | Daily pipeline: bhavcopy, fundamentals, news, FII/DII, global indices, market regime → Top 15 + Fresh 5 → **trade plan** (entry / SL / T1 / T2, P(T1)) in `data/market_data/<date>/trade_plan.md`. Learns from closed trades (`steps/trade_feedback.py`) | your PC (`run_pipeline.py`) or the VM at 07:00 |
| [`tradelog/`](tradelog/README.md) | FastAPI + Postgres + React journal: your real Kite trades, the **paper executor** (OpenAlgo sandbox), external broker calls with Telegram approval, daily ledger, Telegram bot and reports | Docker (PC or VM) |
| [`deploy/`](deploy/GET_STARTED.md) | One GCP VM by Terraform (`deploy/terraform`) and its runtime (`deploy/vm`: compose, systemd timers, scripts). Runs on NSE trading days only | Google Cloud |

## How a trading day flows

```
07:00  watchlist_pipeline (previous trading day) ──► trade_plan.csv ──► GCS bucket
08:30  Telegram: Kite logins (tradelog: Personal app, OpenAlgo: Connect app)
09:00  Telegram: today's paper calls (watchlist: automatic; external CSVs: after your Approve)
09:15–15:30  tradelog executor ──► OpenAlgo (Analyzer mode only) ──► SL / T1 / T2 / expiry
15:40  daily ledger + reconcile   15:45  Telegram reports   ~15:50  backup, push to GCS, VM off
next morning  paper_outcomes.csv ──► trade_feedback calibrates P(T1) per market regime
```

## Start here

- **Deploy the VM and test it:** [`deploy/GET_STARTED.md`](deploy/GET_STARTED.md)
- **Seed the bucket with your data:** [`deploy/DATA_UPLOAD.md`](deploy/DATA_UPLOAD.md)
- **How the VM works:** [`deploy/terraform/README.md`](deploy/terraform/README.md)

## Local setup (Windows)

One Python environment at the repo root, used by the pipeline (`..\.venv` from `watchlist_pipeline\`):
```powershell
py -3.13 -m venv .venv
```
```powershell
.venv\Scripts\python.exe -m pip install -r watchlist_pipeline\requirements.txt
```
```powershell
.venv\Scripts\python.exe -m playwright install chromium
```
Then from `watchlist_pipeline\`: `..\.venv\Scripts\python.exe run_pipeline.py --date 2026-12-11`.

tradelog runs in Docker: copy `tradelog\.env.example` to `tradelog\.env`, then `docker compose up -d` in `tradelog\`.

## What is not in git

See `.gitignore`. Never committed: `.env` files and other secrets, `terraform.tfvars` and Terraform state,
`watchlist_pipeline/data/` (about 1 GB of market data: kept on your PC and in the GCS bucket),
`tradelog/data/` (Postgres, backups), virtual environments and `node_modules`.
Secrets for the VM live in Google Secret Manager only.

`.gitattributes` stores text with LF line endings: the VM bundles are zipped from this folder and run on
Linux, so shell scripts and systemd units must not get CRLF.

## Safety

Paper trading only. tradelog places an order only when OpenAlgo is in **Analyzer** (sandbox) mode **and**
`PAPER_ONLY=true`. Nothing here gives investment advice; the plans are a model's output for testing.
