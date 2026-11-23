# nse_data (trade_sniper): NSE reference data + quarterly results pipeline

This is a copy of `nse_results_pipeline`, adapted to run on the trade-sniper VM next to OpenAlgo.
It has two jobs:

1. **Reference snapshot** (new, `pipeline/refdata/`). Every trading day before 08:30 it writes the
   NSE data that agent_trader's rulebook needs (see [Reference snapshot](#reference-snapshot-trade_sniper)).
2. **Quarterly results pipeline** (unchanged). Results calendar, filings and point-in-time facts.
   Scoring, fundamentals and ranking are **switched off on the VM** (`config.vm.yaml`). They stay
   in the code for offline analysis in your separate `nse_results_pipeline` copy.

> **Status:** 156 offline tests pass (`pytest -q`): the 132 original tests plus 24 refdata tests.
> On 2026-11-22 all 10 reference datasets were fetched and parsed **live** from an Indian
> residential IP. They have not been tried from GCP yet. The results-pipeline adapters
> (integrated filings, XBRL) are still unverified live; see Step 3.

## Reference snapshot (trade_sniper)

```bash
python -m pipeline.cli --config config.vm.yaml refdata              # build/complete today's snapshot
python -m pipeline.cli --config config.vm.yaml refdata --dry-run    # fetch + parse, write nothing
python -m pipeline.cli --config config.vm.yaml refdata-status       # exit 1 if missing/incomplete
python -m pipeline.cli refdata --only asm --force                   # refetch one dataset
```

**Output:** `<refdata.out_dir>/reference_snapshot_<trade date>.json`, written atomically. The run also
records a `refdata_status` row per dataset in the database.

```json
{"meta": {"version": 1, "trade_date": "2026-11-23", "eod_date": "2026-11-20", "complete": true,
          "failed": [], "trading_day": true, "holidays_missing_for_year": false, "generated_at": "..."},
 "datasets": {"bhavcopy": {"ok": true, "rows": 2980, "source": "nse", "url": "...", "error": null}, "...": {}},
 "data": {"bhavcopy": [{"symbol": "RELIANCE", "series": "EQ", "isin": "INE002A01018", "date": "2026-11-20",
                        "open": 1369.0, "high": 1383.0, "low": 1356.1, "close": 1377.5, "prev_close": 1375.6,
                        "volume": 13167730, "traded_value": 17998974119.9, "trades": 203963}], "...": []}}
```

| Dataset | Source | Rows (2026-11-22) | Rulebook use |
|---|---|---|---|
| `bhavcopy` | archives, UDiFF CM bhavcopy for the EOD date (zip); falls back to the legacy file | 2980 (EQ/BE/BZ) | Official close (Step 2e), second LTP/close source (P29), traded value (P21) |
| `high_low_52w` | archives `CM_52_wk_High_low_<DDMMYYYY>.csv`, **corporate-action adjusted** | 4800 | Second 52-week-high source (Step 2b, P29, E5) |
| `price_bands` | archives `sec_list.csv` | 3621 | Price band ≥ 10% (E6), circuit width |
| `equity_list` | archives `EQUITY_L.csv` | 2631 | Instrument master symbol↔ISIN (E1, watchlist check) |
| `asm` / `gsm` / `esm` | www API `reportASM` / `reportGSM` / `reportESM` | 180 / 76 / 226 | Surveillance exclusions (E6) |
| `suspended` | archives `suspension.csv` | 152 | Suspended stocks (E6) |
| `corporate_actions` | www API `corporates-corporateActions`, ex-dates from −10 to +30 days | 70 | P27 blackout (`blackout: true` for split/bonus/rights/merger/demerger), dividend register, FROZEN_CA |
| `board_meetings` | www API `corporate-board-meetings`, −7 to +30 days | 95 | P26 results blackout (`results: true`) |

Rules the snapshot follows:

- **Fail closed:** `meta.complete` is true only when **every** dataset is ok. agent_trader must make no
  new buys or top-ups if today's snapshot is missing or incomplete; sells are still allowed (Step 2d).
  A `REFDATA_INCOMPLETE` ERROR alert is sent to Telegram.
- **Sanity checks:** each dataset needs a minimum row count. The bhavcopy must carry exactly the
  expected EOD date, so a stale file fails rather than passing silently. A changed format raises
  `SchemaDrift`, which fails that dataset.
- **Retries:** a second run on the same day refetches only the failed datasets. On the VM the timer
  runs at 08:05, 08:12, 08:20 and 08:27; once the snapshot is complete, later runs exit at once.
- **Manual override:** if NSE blocks a source, put the file in `refdata.manual_dir` as
  `<dataset>_<YYYY-MM-DD>.csv|json`, in the same format as the source. Board meetings use
  `symbol,date,purpose`. Then run `refdata` again.
- **Housekeeping:** snapshot files older than `keep_days` (30) are deleted.
- **What is not included:** live LTP, today's open, circuit limits and Nifty/VIX come from OpenAlgo
  in agent_trader. Daily candle history for the 252-day 52-week high also comes from OpenAlgo
  `/history`; this snapshot provides the second source.

---

# Original documentation: NSE/BSE Quarterly Results Pipeline

A date-driven pipeline that **finds Indian listed companies' quarterly results as soon as they are released**. It downloads the official XBRL file, parses it into a **point-in-time fundamentals database**, checks the data, and raises alerts for anything late, missing, revised or inconsistent.

> **Status (original):** the 132 original offline tests pass. The results adapters (integrated filings and XBRL download) have **not yet been run against the live NSE/BSE websites**. Read [Step 3: verify the endpoints](#step-3--verify-the-exchange-endpoints-mandatory) before your first live run.

---

## Table of contents

1. [What it does](#1-what-it-does)
2. [Architecture](#2-architecture)
3. [Getting started](#3-getting-started)
4. [Running in production](#4-running-in-production)
5. [CLI reference](#5-cli-reference)
6. [Functionality in detail](#6-functionality-in-detail)
7. [Configuration reference](#7-configuration-reference)
8. [Database schema](#8-database-schema)
9. [Alert catalogue](#9-alert-catalogue)
10. [Using the data (Python API)](#10-using-the-data-python-api)
11. [Test scenarios](#11-test-scenarios)
12. [Troubleshooting and operations runbook](#12-troubleshooting-and-operations-runbook)
13. [Known limitations and extension points](#13-known-limitations-and-extension-points)
14. [Compliance](#14-compliance)

---

## 1. What it does

| Capability | Summary |
| --- | --- |
| Earnings calendar | Reads Reg 29 board-meeting notices, estimates expected dates from each company's filing history, and tracks SEBI deadlines (45 days for quarters, 60 days for annual results) |
| Adaptive polling | Per-company, per-quarter state machine. Checks every 10 minutes on meeting day and twice a day otherwise |
| Filing detection | NSE Integrated Filing feed (primary) with BSE announcements as fallback |
| Robust fetching | Throttling with jitter, retries with backoff, cookie refresh, circuit breaker |
| Raw archive | Every XBRL file is stored compressed under its SHA-256 hash, using atomic writes, so it can be re-parsed at any time |
| XBRL parsing | Generic lxml parser with explicit period logic (Q / YTD / FY / balance-sheet date), cross-checked by jugaad-xbrl (optional) |
| Validation | Missing core items, negative revenue, balance-sheet identity, EPS consistency, QoQ jumps, parser disagreement, taxonomy-drift check |
| Point-in-time store | Each fact records `available_at` and a conservative `usable_from`. Revisions become new versions; nothing is overwritten |
| Normalization | Consolidated preferred over standalone, Q4 derived as FY minus 9-month YTD, TTM over 4 consecutive quarters |
| Quality scores | Piotroski F, Altman Z'' and Beneish M computed after every parse, stored point-in-time in `scores`, plus a `screen` for "good" stocks |
| Fundamental metrics | ROE, ROIC, gross profitability, margin stability, Sloan accruals, revenue/EPS growth and DCF value in `metrics`; P/E, EV/EBITDA, book-to-market, FCF yield and margin of safety from loaded market caps; combined ranked `screen-all` |
| Alerting | Alerts deduplicated in the database, plus optional Slack/Teams webhook and Telegram bot notifications |
| Operations | File lock, long-running loop mode, backfill, reparse, reconcile, status, point-in-time CSV export |

---

## 2. Architecture

```
 Reg 29 notices ─► CALENDAR (every 2 h) ─► per-company/quarter STATE MACHINE
 (NSE board meetings)   + history estimate      decides WHEN to look (next_poll_at)
                        + SEBI deadlines                     │
                                                             ▼
 NSE (primary) ──► SWEEP: list all filings in [today-3d, today] (idempotent)
 BSE (fallback)          │ register only universe symbols
                         ▼
                 filings: DISCOVERED ──► DOWNLOAD (retry ≤8) ──► raw archive (SHA-256)
                         │ no XBRL? → AWAITING_XBRL / SUPERSEDED     │
                         ▼                                           ▼
                 PARSE (generic + jugaad cross-check, retry ≤3) ─► VALIDATE
                         ▼
                 facts (point-in-time, versioned) ──► events: DONE / PARTIAL / NEEDS_REVIEW
                         ▼
                 REPLAN: next poll times, OVERDUE / MISSED alerts
```

**Design principles**

- **One `tick()` is one idempotent pass** over every stage. All state lives in the database, so a crash at any point is recovered on the next tick.
- **Polling cost doesn't grow with universe size.** One sweep lists every filing in a date window, and per-company state only decides *when* to sweep.
- **Trust the document, not the listing.** Period, basis (standalone/consolidated) and values come from the XBRL itself. Listing metadata is only a hint.
- **Fail loudly.** Changed API fields, dead downloads, parse failures and missing deadlines all raise alerts.

### Project layout

```
nse_results_pipeline/
├── README.md
├── requirements.txt
├── pytest.ini
├── .gitignore             # keeps config.yaml (secrets) and data/ out of git
├── config.example.yaml
├── universe.example.csv
├── holidays.example.csv
├── pipeline/
│   ├── config.py          # dataclass config + YAML/JSON override
│   ├── timeutil.py        # IST, quarter maths, SEBI deadlines, trading calendar
│   ├── http.py            # RobustSession, CircuitBreaker, FetchError/NotFound/CircuitOpen
│   ├── schema_guard.py    # SchemaDrift detection, field-name resolution
│   ├── sources/
│   │   ├── base.py        # BoardMeeting, FilingRef, Source interface
│   │   ├── _util.py       # tolerant date parsing, basis/URL normalisation, day chunks
│   │   ├── nse.py         # NSE adapter (board meetings, integrated-filing results, download)
│   │   └── bse.py         # BSE adapter (result announcements, fallback detection)
│   ├── rawstore.py        # content-addressed gzip archive
│   ├── store.py           # SQLite schema + data access
│   ├── tracker.py         # state machine: statuses + pure plan() function
│   ├── calendar.py        # board-meeting application, expected dates, event creation
│   ├── parser/
│   │   ├── canonical.py   # canonical concept → XBRL element names
│   │   ├── generic.py     # lxml XBRL instance reader + period classification
│   │   ├── composite.py   # generic + jugaad-xbrl cross-check
│   │   └── model.py       # ParsedFiling
│   ├── validate.py        # data-quality rules
│   ├── normalize.py       # point-in-time view, Q4 derivation, TTM
│   ├── factview.py        # shared point-in-time fact view: quarters, YTD, TTM
│   ├── scores.py          # Piotroski F, Altman Z'', Beneish M -> scores table
│   ├── metrics.py         # ROE, ROIC, gross profitability, margins, accruals, growth, DCF
│   ├── screen.py          # F/Z/M screen, valuation ratios, combined ranked screen
│   ├── rank.py            # value + quality + momentum ranking, buffer rule, backtest
│   ├── alerts.py          # deduplicated alerts + webhook + Telegram
│   ├── runner.py          # Pipeline orchestrator (tick, sweep, download, parse, replan)
│   └── cli.py             # command-line interface + file lock
└── tests/
    ├── xbrl_factory.py    # synthetic NSE-style XBRL builder
    ├── test_timeutil.py
    ├── test_tracker.py
    ├── test_parser.py
    ├── test_schema_guard.py
    ├── test_normalize.py
    ├── test_pipeline_e2e.py
    ├── test_fixes.py      # regression tests for the review fixes
    ├── test_telegram.py   # Telegram notification tests (offline)
    ├── test_scores.py     # F/Z/M formulas, TTM, point-in-time, screen, CLI
    ├── test_metrics.py    # value/quality/accruals/growth/DCF, valuation, combined screen
    └── test_rank.py       # ranking, prices, buffer rule, backtest, no look-ahead, tick integration
```

---

## 3. Getting started

### Prerequisites
- Python **3.10+** (uses `zoneinfo` and modern type hints)
- Internet access to `nseindia.com` / `bseindia.com` for live runs. Tests run offline.

### Step 1: Install

```bash
cd nse_results_pipeline
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt    # jugaad-xbrl is optional (and off by default)
```

### Step 2: Run the offline tests

```bash
pytest -q
# expected: 132 passed
```

### Step 3: Verify the exchange endpoints (mandatory)

NSE and BSE have **no official public API**. The adapters use the JSON endpoints the websites call internally, and these can change without notice.

1. Open the NSE **"Integrated Filing – Financials"** page and the **"Board Meetings"** page in Chrome or Edge.
2. Press **F12**, go to **Network**, filter by **Fetch/XHR**, and reload.
3. Find the JSON requests and note the **URL**, **query parameters** and **field names** in the response.
4. Update these in `pipeline/sources/nse.py`:
   - `ENDPOINTS`: URLs
   - `PARAMS`: query parameters (date format, `index`, `type`)
   - `FIELDS`: add the real field names to the candidate lists
5. Do the same on bseindia.com (**Corporate Announcements → Result**) for `pipeline/sources/bse.py`.
6. Download one XBRL file manually and compare its element names with `pipeline/parser/canonical.py`. Banks, NBFCs and insurers need extra names.

> If a field is renamed later, `SchemaDrift` raises a `SOURCE_FAILED` alert instead of silently loading wrong data.

### Step 4: Configure

```bash
cp config.example.yaml config.yaml
cp universe.example.csv universe.csv      # your universe, e.g. Nifty 500
cp holidays.example.csv holidays.csv      # add NSE trading holidays (YYYY-MM-DD)
```

`universe.csv` columns:

| Column | Required | Notes |
| --- | --- | --- |
| `symbol` | Yes | NSE trading symbol |
| `isin` | No | For cross-referencing |
| `bse_code` | Recommended | Needed for the BSE fallback to map announcements to symbols |
| `name` | No | Display only |
| `fy_end_month` | No (default 3) | Use 12 for calendar-year companies; drives the annual 60-day deadline |

`holidays.csv` columns: `date,description`, with dates in ISO format. Without this file, only weekends are skipped when computing `usable_from`.

### Step 5: Initialise and load the universe

```bash
python -m pipeline.cli init
python -m pipeline.cli load-universe universe.csv
```

### Step 6: Backfill history (recommended)

This gives you historical fundamentals and teaches the pipeline each company's usual filing lag, which it uses for expected dates.

```bash
python -m pipeline.cli backfill --from 2025-04-01 --to 2026-11-10
```

### Step 7: First live tick

```bash
python -m pipeline.cli tick
python -m pipeline.cli status
```

---

## 4. Running in production

### Option A: Scheduler + `tick` (recommended)

**Linux/macOS cron**
```cron
*/5 * * * *  cd /path/nse_results_pipeline && .venv/bin/python -m pipeline.cli tick      >> data/cron.log 2>&1
45 22 * * *  cd /path/nse_results_pipeline && .venv/bin/python -m pipeline.cli reconcile >> data/cron.log 2>&1
```

**Windows Task Scheduler**: see [4.1](#41-scheduling-on-windows) below.

### Option B: Long-running loop

```bash
python -m pipeline.cli run --max-sleep 300
```
The loop sleeps until the earliest `next_poll_at` (minimum 30 s, maximum `--max-sleep`). It logs crashes and keeps running. Use systemd, NSSM (Windows, see 4.1) or Docker to restart it on reboot.

Both options use a **file lock** (`data/tick.lock`), so ticks never overlap. A lock older than 30 minutes is treated as stale and removed.

Logs go to the console and to `data/pipeline.log` (rotating, 10 MB × 5 files).

### 4.1 Scheduling on Windows

The pipeline uses **relative paths** (`config.yaml`, `data\`, `holidays.csv`), so every scheduled command must run **from the project folder**. `schtasks` has no "Start in" option, so the simplest approach is a small wrapper script.

**Step 1: create the wrapper.** Save this as `pipeline.cmd` in the project folder (next to `config.yaml`):

```bat
@echo off
rem Runs "python -m pipeline.cli <args>" from the project folder and appends output to data\cron.log
cd /d "%~dp0"
if not exist data mkdir data
".venv\Scripts\python.exe" -m pipeline.cli %* >> "data\cron.log" 2>&1
```

Test it once by hand: `pipeline.cmd status`, then check `data\cron.log`.

**Step 2: create the tasks with `schtasks`.** Run in a normal (or, for `/RU`, an elevated) Command Prompt. Replace `C:\path\to\nse_results_pipeline` with your folder:

```bat
rem tick every 5 minutes, indefinitely
schtasks /Create /TN "NSE Pipeline\Tick" /SC MINUTE /MO 5 /F ^
  /TR "C:\path\to\nse_results_pipeline\pipeline.cmd tick"

rem reconcile (BSE catch-up) once a day at 22:45
schtasks /Create /TN "NSE Pipeline\Reconcile" /SC DAILY /ST 22:45 /F ^
  /TR "C:\path\to\nse_results_pipeline\pipeline.cmd reconcile"
```

| Option | Use |
| --- | --- |
| `/TN "NSE Pipeline\Tick"` | Task name; the part before `\` becomes a folder in Task Scheduler |
| `/SC MINUTE /MO 5` | Every 5 minutes. A tick that finds nothing due finishes in about a second |
| `/SC DAILY /ST 22:45` | Daily at 22:45 **local machine time**. The pipeline itself always works in IST, so if the machine is not on IST, convert the time |
| `/F` | Overwrite an existing task with the same name |
| `/RU DOMAIN\user /RP *` | Optional: run whether or not the user is logged on (prompts for the password). Without it, the task runs only while you are logged on |
| Path with spaces | Quote the script: `/TR "\"C:\My Folder\nse_results_pipeline\pipeline.cmd\" tick"` (`/TR` is limited to 261 characters) |

**Step 3: harden the settings (PowerShell).** `schtasks` cannot set these, but `Set-ScheduledTask` can:

```powershell
$s = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
       -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -StartWhenAvailable `
       -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Set-ScheduledTask -TaskPath "\NSE Pipeline\" -TaskName "Tick"      -Settings $s
Set-ScheduledTask -TaskPath "\NSE Pipeline\" -TaskName "Reconcile" -Settings $s
```

- `IgnoreNew` = "If the task is already running: **Do not start a new instance**" (the default for new tasks, set here explicitly). The file lock protects against overlap anyway.
- `ExecutionTimeLimit 30 min` matches the stale-lock timeout: a hung tick is stopped before its lock would be taken over.
- `StartWhenAvailable` runs a missed start after sleep or shutdown. Missed **rebalances** are handled by `rank.catchup_days` (see 10.3).

**Managing the tasks**

| Command | Does |
| --- | --- |
| `schtasks /Query /TN "NSE Pipeline\Tick" /V /FO LIST` | Last run time and "Last Result" (0 = success) |
| `schtasks /Run /TN "NSE Pipeline\Tick"` | Run now |
| `schtasks /End /TN "NSE Pipeline\Tick"` | Stop a running instance |
| `schtasks /Change /TN "NSE Pipeline\Tick" /DISABLE` | Pause (`/ENABLE` to resume) |
| `schtasks /Delete /TN "NSE Pipeline\Tick" /F` | Remove |

**Is it working?**

| Check | Expected |
| --- | --- |
| `data\cron.log` | One JSON line per tick (see [6.7](#67-orchestrator-runnerpy-one-tick)), plus the console log lines |
| `data\pipeline.log` | INFO lines from every stage; errors with tracebacks |
| `pipeline.cmd status` | Event and filing counts change during results season; recent alerts listed |
| "another tick is running; exiting" in `cron.log` | Normal while a `backfill`, `reparse` or slow tick holds the lock. That run exits with code `1` |
| `schtasks /Query ... /V` "Last Result" | `0` normally. `1` means the command failed or found the lock held (check `cron.log` to tell which); a task stopped by the 30-minute limit shows a different non-zero code |

**Alternative: run the loop as a Windows service with [NSSM](https://nssm.cc/)** (instead of the `Tick` task; keep the `Reconcile` task):

```bat
nssm install NSEPipeline "C:\path\to\nse_results_pipeline\.venv\Scripts\python.exe" -m pipeline.cli run --max-sleep 300
nssm set NSEPipeline AppDirectory "C:\path\to\nse_results_pipeline"
nssm set NSEPipeline AppStdout "C:\path\to\nse_results_pipeline\data\service.log"
nssm set NSEPipeline AppStderr "C:\path\to\nse_results_pipeline\data\service.log"
nssm start NSEPipeline
```

Don't run both the `Tick` task and the service: the lock keeps them safe, but one of them will keep exiting with "another tick is running".

---

## 5. CLI reference

All commands accept `--config <path>` (default `config.yaml`; built-in defaults are used if it's missing).

| Command | What it does |
| --- | --- |
| `init` | Creates the SQLite database and schema |
| `load-universe <csv>` | Inserts or updates companies from a CSV file |
| `tick` | Runs one full pass: seed periods → refresh calendar (if due) → sweep (if due) → download → parse → scores/metrics → load prices from `rank.prices_dir` → rank (rebalance days only) → replan. Prints JSON stats |
| `run [--max-sleep N]` | Runs `tick` in a loop, sleeping until the next due poll |
| `reconcile` | Reads secondary sources (BSE) and registers filings the primary missed. Run daily. Takes the lock |
| `status` | Event counts by quarter and status, filing counts by status, last 20 alerts |
| `reparse` | Resets parsed and failed filings to `DOWNLOADED` and re-parses them from the raw archive (use after improving the parser). Takes the lock |
| `backfill --from YYYY-MM-DD --to YYYY-MM-DD` | Lists historical filings in 7-day chunks, then downloads and parses them. Holds the lock for the whole run (scheduled ticks exit cleanly meanwhile) |
| `export-pit --as-of "YYYY-MM-DD HH:MM" [--out pit.csv]` | Exports the point-in-time fact snapshot as of that IST timestamp |
| `test-telegram` | Sends a test message to the configured Telegram chat(s) |
| `scores [--symbol S ...]` | Recomputes F/Z/M scores from stored facts (runs automatically after each parse) |
| `screen [--as-of ...] [--min-f N] [--min-f-tests N] [--min-z X] [--max-age-days N] [--allow-missing-m] [--include-financials] [--out file.csv]` | Lists stocks with good F/Z/M scores (see [10.1](#101-f-score-z-score-and-m-score-scorespy-screenpy)) |
| `explain SYMBOL [--as-of ...]` | Full score breakdown for one stock |
| `load-market-caps <csv>` | Loads `symbol,as_of,market_cap` (INR) for valuation ratios and the original Altman Z |
| `load-estimates <csv>` | Loads `symbol,as_of,fiscal_period,eps_estimate[,revenue_estimate,source]` for estimate revisions |
| `screen-all [--as-of ...] [--max-pe X] [--max-ev-ebitda X] [--min-roe X] [--min-roic X] [--max-accruals X] [--min-revenue-growth X] [--min-margin-of-safety X] [--min-eps-revision X] [--min-f N] [--min-z X] [--require-valuation] [--no-fzm] [--out file.csv]` | Combined F/Z/M + value + quality + accruals + growth (+ DCF) screen with a composite rank (see [10.2](#102-value-quality-earnings-quality-growth-and-dcf-metricspy-screenpy)) |
| `export-fundamentals [--as-of ...] [--out fundamentals.csv]` | Latest metrics and valuation for every stock |
| `load-prices <csv> [--source kite]` | Loads or updates `symbol,date,close,traded_value` (split/bonus-adjusted closes, traded value in INR). All-or-nothing per file (see [10.3](#103-simple-ranking-rankpy)) |
| `rank [--as-of ...] [--top N] [--buffer N] [--out f.csv] [--save] [--telegram] [--show-excluded]` | Value + quality + momentum ranking with BUY/HOLD/SELL. `--save` stores the run (the buffer rule reads it next time) |
| `rank-explain SYMBOL [--as-of ...]` | One stock's raw values, scores, rank or exclusion reason, and the dates of every input |
| `rank-backtest --from YYYY-MM-DD --to YYYY-MM-DD [--top N] [--cost-bps X] [--out bt.csv]` | Simple backtest over the configured rebalance dates; warns when there are fewer than 20 periods |

Example `tick` output:
```json
{"now": "2026-11-06T18:00:00+05:30", "seeded": 0,
 "calendar": {"source": "nse", "meetings": 42, "applied": 3},
 "sweep": {"source": "nse", "seen": 118, "new": 7},
 "downloaded": 7, "parsed": 7, "scored": {"symbols": 7, "rows": 7},
 "prices": {"files": 1, "rows": 212, "failed": 0}, "rank": null, "status_changes": 9}
```

---

## 6. Functionality in detail

### 6.1 Time and calendar rules (`timeutil.py`)

| Function | Behaviour |
| --- | --- |
| `quarter_end_on_or_before(d)` | Latest quarter end (Mar/Jun/Sep/Dec) on or before `d` |
| `quarter_end_for_meeting(d)` | Quarter approved by a board meeting on `d`: the last quarter ended **before** `d` |
| `results_deadline(qe)` | `qe + 45` days, or `+ 60` days if `qe.month == fy_end_month` |
| `fiscal_label(qe)` | For example `2026-09-30 → Q2FY27`; supports non-March year ends |
| `active_period_ends(today)` | Quarters whose results season is still open: the current one, plus the previous one if `today ≤ prev + 75 days` |
| `TradingCalendar.usable_from(ts)` | **Point-in-time rule:** released on a trading day before 09:00 → usable at 09:15 that day. Otherwise → 09:15 on the next trading day (weekends and holidays skipped) |

### 6.2 State machine (`tracker.py`)

One **event** exists per (company, quarter end).

| Status | Meaning | Next poll |
| --- | --- | --- |
| `PENDING` | Quarter open, no board-meeting notice | Next baseline sweep (08:00 / 23:30). **Hourly** if today is within ±2 days of the history-estimated date and between 09:00 and 23:59 |
| `SCHEDULED` | Board-meeting date known | Before the meeting: the meeting day at 09:00. On the meeting day: **every 10 min** until 23:59 |
| `WATCHING` | Meeting passed, nothing seen | **Hourly** until meeting date + 2 days, then baseline |
| `FILED` | Filing listed, not yet parsed | Hourly. If no filing for that quarter can still be parsed (all `DEAD` / `PARSE_FAILED`), or nothing is parsed within `filed_wait_hours` (24 h), it falls back to the waiting logic (`WATCHING` / `OVERDUE` / `MISSED`) with a `FILED_STALLED` alert |
| `PARTIAL` | Standalone parsed, waiting for consolidated | Hourly; becomes `DONE` after 48 h |
| `DONE` | Parsed and validated | Baseline until deadline + 30 days (to catch revisions), then stops |
| `NEEDS_REVIEW` | A validation ERROR occurred | Baseline; a later clean filing moves it to `DONE` |
| `OVERDUE` | Past the deadline, nothing filed | Baseline, with a `OVERDUE` alert. If a board meeting is known (even after the deadline), it gets the same meeting-day schedule as `SCHEDULED` |
| `MISSED` | More than 15 days past the deadline | Baseline until deadline + 60 days, then stops; `MISSED` alert. A known late meeting still gets meeting-day polling |

A filing for an event in a waiting state (`PENDING / SCHEDULED / WATCHING / OVERDUE / MISSED`) moves it to `FILED`. The filing is matched to its quarter by the listing's period end, or, if the listing has none, by the last quarter that ended before the filing time (never just "the newest event").

`plan()` is a **pure function** of (status, meeting date, deadline, clock, configuration), which makes it fully unit-tested.

### 6.3 Earnings calendar (`calendar.py`)

- Refreshed every **120 minutes**, covering meetings from yesterday to +21 days. Sources are tried in order; the first non-empty result is used.
- Meetings whose purpose doesn't match `financial results | quarterly results | audited | unaudited | results` are ignored (dividend-only or fund-raising meetings).
- If a meeting date changes, a `RESCHEDULED` alert is raised and the new date applies. This also covers `OVERDUE`, `MISSED` and `FILED` events (a `FILED` event keeps its status but records the new date).
- **Expected date** = quarter end + median filing lag of the company's past parsed filings for the same quarter-of-year. This is a safety net if a notice is missed.
- `ensure_periods` runs every tick and creates `PENDING` events for every active company and active quarter.

### 6.4 HTTP layer (`http.py`)

| Feature | Detail |
| --- | --- |
| Throttle | At least `min_delay_s` (1 s) plus random jitter (up to 0.5 s) between requests per source |
| Retries | Up to `max_retries` (5), with exponential backoff and full jitter (base 2 s, cap 60 s) |
| 401/403 or HTML instead of JSON | Treated as expired cookies or a bot challenge: re-visits the home page for cookies, then retries |
| 429 / 5xx / network errors | Backoff, then retry |
| 404 | Raises `NotFound` immediately (normal when the listing appears before the file) |
| Circuit breaker | After 5 consecutive failed calls the source is paused for 600 s (`CircuitOpen`); a half-open trial follows |

### 6.5 Schema-drift guard (`schema_guard.py`)

- `records_from()` accepts a list, or a dict with `data` / `Table` / `rows` / `result`. Any other shape raises `SchemaDrift`.
- `resolve_fields()` maps logical fields to the **first matching candidate key**. A missing required field raises `SchemaDrift`, listing the keys that are actually present.

### 6.6 Source adapters (`sources/`)

All adapters return the same contracts:
- `BoardMeeting(symbol, meeting_date, purpose, source, announced_at)`
- `FilingRef(source, symbol, filed_at, xbrl_url, pdf_url, period_end, basis, is_revision, source_filing_id, filed_at_estimated, meta)`. The `key` is the SHA-1 of source + symbol + (ID, or URL, or timestamp).

| Adapter | Board meetings | Result filings | Notes |
| --- | --- | --- | --- |
| `NSESource` | Yes | Yes, queried **one day at a time** to avoid paging | Cookie warm-up; relative URLs prefixed with the NSE archive host; `…/null` links treated as missing; if `filed_at` is missing, the discovery time is used and `filed_at_estimated=1` is set |
| `BSESource` | Returns `[]` (extension point) | Yes, paged up to 50 pages, filtered by a results keyword | Maps `SCRIP_CD` to a symbol via `companies.bse_code`; provides a PDF link but **no XBRL** |

Tolerant date parsing accepts ISO formats, `dd-Mon-yyyy [HH:MM[:SS]]`, `dd-mm-yyyy`, `dd/mm/yyyy` and `dd Mon yyyy`, all interpreted as IST.

### 6.7 Orchestrator (`runner.py`): one tick

`Pipeline.tick()` (`runner.py:59`) reads the clock **once** and passes the same `now` to every stage, in this fixed order. Every stage is idempotent and keeps its state in the database, so running a tick twice in a row is harmless and a crash is repaired by the next tick.

| # | Stage | Runs when | Output key in the JSON | What it does |
| --- | --- | --- | --- | --- |
| 1 | `ensure_periods` | Always | `seeded` | Creates a `PENDING` event for every active company × open quarter that has none yet |
| 2 | `refresh_calendar` | `polling.calendar_refresh_min` (120) since `meta.last_calendar_refresh` | `calendar` (missing if not due) | Board meetings from yesterday to +21 days; first source with a non-empty answer wins |
| 3 | `sweep` | At least one event has `next_poll_at ≤ now` | `sweep` (missing if nothing due) | Lists filings for the last `lookback_days` (3) and registers new ones |
| 4 | `download_pending` | Always (no-op if nothing due) | `downloaded` | Fetches XBRL for `DISCOVERED` filings whose retry time has come |
| 5 | `parse_pending` | Always | `parsed` | Parses `DOWNLOADED` filings, validates, writes point-in-time facts, updates events |
| 6 | `score_pending` | Some symbol got new facts in **this** tick (step 5) | `scored` | Rebuilds F/Z/M `scores` and `metrics` for those symbols only |
| 7 | `load_prices_dir` | `rank.prices_dir` is set | `prices` | Loads new or changed `*.csv` files (tracked by SHA-256 in `price_files`) |
| 8 | `rank_pending` | `rank.enabled` and a rebalance is due | `rank` (`null` most of the time) | Ranks once per rebalance date and saves the run (see [10.3](#103-simple-ranking-rankpy)) |
| 9 | `replan` | Always | `status_changes` | Recomputes each live event's status and `next_poll_at`; raises `OVERDUE` / `MISSED` / `FILED_STALLED` |

The order matters: prices are loaded **after** fundamentals and **before** ranking, so a price file dropped in the folder and a rebalance date can be handled in the same tick. Replan runs last so it sees everything the earlier stages changed.

**What a failing stage does**

| Failure | Effect on this tick |
| --- | --- |
| One source fails (calendar or sweep) | `SOURCE_FAILED`; the next source is tried |
| Every source fails in the sweep | `ALL_SOURCES_DOWN`; replan caps all next polls at `polling.retry_min` (5 min) |
| A download fails | Retry scheduled with backoff; other filings continue. `CircuitOpen` stops downloads until the next tick |
| A parse fails | `parse_attempts` + 1; `PARSE_FAILED` alert at 3; other filings continue |
| Scoring fails for a symbol | `SCORE_FAILED`; other symbols continue (facts are already stored) |
| A price file has a bad row | Whole file rejected, `PRICES_LOAD_FAILED`; retried only when the file content changes |
| Ranking raises | `RANK_FAILED`, `rank.status = "failed"`; replan still runs |
| Uncaught exception (bug) | `tick` exits with a traceback; `run` logs it and retries next cycle. The lock is released either way |

**Possible values of `rank` in the tick output**

| Value | Meaning |
| --- | --- |
| `null` | Ranking disabled, no rebalance date in the last ~13 months, already ranked for this rebalance, or no prices at all (and no `prices_dir`), so the stage stays quiet |
| `{"status": "waiting_for_prices", "latest_price": ..., "need": ...}` | Rebalance is due but prices don't reach the trading day before it yet. Retried every tick |
| `{"status": "ranked", "eligible": N, "held": N, "buys": N, "sells": N}` | Run saved to `rank_scores`; optional Telegram summary sent |
| `{"status": "skipped"}` | `catchup_days` passed without a ranking: `RANK_NO_PRICES` or `RANK_SKIPPED` alert (once) |
| `{"status": "failed"}` | Exception during ranking: `RANK_FAILED` alert |

**Stage details**

1. **ensure_periods**: create missing events for active quarters.
2. **refresh_calendar** (if due).
3. **sweep** (only if any event's `next_poll_at ≤ now`):
   - Tries the sources in order. On failure it raises a `SOURCE_FAILED` alert and moves to the next source. If every source fails, it raises `ALL_SOURCES_DOWN` and caps all next polls at **5 minutes** so recovery is quick.
   - If a source answers with **zero** filings while universe board meetings fell inside the window, it raises `SOURCE_EMPTY` and also tries the next source. Empty answers from every source are not treated as an outage.
   - Look-back window: the last **3 days**, so late-appearing listings are caught.
   - `register()`: symbols outside the universe are skipped and duplicates are never created. A known filing that is seen again only **fills gaps** (XBRL link, period, basis, a real `filed_at` replacing an estimated one). If its XBRL link has just appeared, an `AWAITING_XBRL` filing goes back to `DISCOVERED`. Waiting events move to `FILED`.
4. **download_pending**:
   - No XBRL URL → `AWAITING_XBRL`, or `SUPERSEDED` if that quarter's event is already `DONE/PARTIAL`.
   - Checks the file looks like XBRL (a UTF-8 BOM or UTF-16 is accepted); saves it to the raw archive → `DOWNLOADED`.
   - Errors increment `attempts` and schedule the next try with backoff (`download_retry_base_min` 5 min, doubling, capped at `download_retry_cap_min` 120 min). A filing goes `DEAD` (with a `DOWNLOAD_DEAD` alert) only after **8 attempts and 72 hours** since discovery.
   - `CircuitOpen` stops the loop; it resumes next tick.
5. **parse_pending**:
   - Parses from the raw archive. At **3** parse failures (counted in `parse_attempts`, separate from download attempts) → `PARSE_FAILED` with an alert (the raw file is kept for `reparse`).
   - Basis = XBRL value, then listing value, then `unknown`.
   - Validates against the **previous quarter's facts on the same basis**.
   - `version` = number of earlier parsed filings for the same symbol, period and basis, plus 1.
   - Writes facts with `available_at = filed_at` and `usable_from = TradingCalendar.usable_from(filed_at)`.
   - Alerts: validation issues, `REVISED_FILING` (version > 1), `LATE_FILING` (first version filed after the deadline), `SYMBOL_MISMATCH`.
   - Event → `NEEDS_REVIEW` (any ERROR), or `PARTIAL` (standalone, not yet `DONE`), or `DONE`.
   - Marks the symbol's `AWAITING_XBRL` filings **for the same quarter** as `SUPERSEDED`.
6. **score_pending**: for each symbol parsed in this tick, rebuilds `scores` and `metrics` (see [10.1](#101-f-score-z-score-and-m-score-scorespy-screenpy) and [10.2](#102-value-quality-earnings-quality-growth-and-dcf-metricspy-screenpy)).
7. **load_prices_dir**: loads new or changed price CSVs from `rank.prices_dir` (all-or-nothing per file).
8. **rank_pending**: ranks on rebalance days (see [10.3](#103-simple-ranking-rankpy)).
9. **replan**: computes the status and `next_poll_at` for every live event, and raises `OVERDUE` / `MISSED` / `FILED_STALLED` alerts when those statuses are entered.

### 6.8 Raw archive (`rawstore.py`)

- Path: `data/raw/ab/cd/<sha256>.xml.gz`. Writes go to a temporary file followed by `os.replace` (atomic).
- `load()` re-checks the SHA-256 and raises on corruption.
- Saving identical content twice is a no-op.

### 6.9 XBRL parsing (`parser/`)

**Generic parser (`generic.py`, authoritative)**
- Secure lxml parsing (`resolve_entities=False`, `no_network=True`, `huge_tree=True`).
- Rejects HTML / inline-XBRL pages (`UnsupportedDocument`); the pipeline needs the XBRL instance document.
- Reads contexts (start, end, instant, dimensional flag) and facts (local name, context, value). `xsi:nil` facts are skipped.
- **Period end** = `DateOfEndOfReportingPeriod`, falling back to the latest non-dimensional context end.
- **Period classification**: only *non-dimensional* contexts that end on the period end are used:

| Context | Type |
| --- | --- |
| Duration ≤ 100 days | `Q` |
| Duration 101–300 days | `YTD` |
| Duration > 300 days | `FY` |
| Instant = period end | `I` (balance sheet) |
| Segment/scenario dimensions, or prior-period comparatives | ignored |

- **Canonical concepts** (`canonical.py`); the first matching candidate element wins:
  `revenue, other_income, total_income, total_expenses, finance_costs, depreciation, exceptional_items, pbt, tax, net_profit, net_profit_owners, eps_basic, eps_diluted, paid_up_capital, face_value, total_assets, total_equity, total_liabilities, cash_from_ops, interest_earned, interest_expended`.
- Metadata read from the file: period start/end, basis (`NatureOfReportStandaloneConsolidated`), symbol. Format is `banking` if `InterestEarned` is present, otherwise `indas`.

**Composite parser (`composite.py`)**
- Runs the generic parser, then (if `jugaad-xbrl` is installed and `use_jugaad: true`) cross-checks: format detection, reporting-period match, and net profit agreement. Any disagreement becomes a `PARSER_WARNING`. A failed cross-check **never blocks ingestion**.
- The parser name (e.g. `generic-1.0+jugaad`) is stored on each filing for traceability.

### 6.10 Validation rules (`validate.py`)

| Code | Level | Rule |
| --- | --- | --- |
| `NO_PERIOD` | ERROR | No reporting-period end found |
| `MISSING_CORE` | ERROR | Net profit missing (Q, FY and YTD) |
| `NEGATIVE_REVENUE` | ERROR | Quarterly revenue < 0 |
| `PERIOD_MISMATCH` | WARN | Listing period end ≠ XBRL period end |
| `LOW_COVERAGE` | WARN | Fewer than 50% of core concepts found (`total_income, total_expenses, pbt, tax, net_profit, eps_basic`); skipped for banking. Signals taxonomy drift |
| `BS_IDENTITY` | WARN | \|Assets − (Liabilities + Equity)\| / Assets > 2% |
| `EPS_MISMATCH` | WARN | EPS differs from net profit ÷ (paid-up capital ÷ face value) by more than 30%. Catches unit and bonus-issue errors |
| `QOQ_JUMP` | WARN | Revenue more than 3× or less than ⅓ of the previous quarter |
| `PARSER_WARNING` | WARN | Any cross-check warning from the composite parser |

An ERROR sends the event to `NEEDS_REVIEW`. Facts are still stored, but flagged for review.

### 6.11 Normalization (`normalize.py`)

| Function | Behaviour |
| --- | --- |
| `load_facts(store)` | All facts as a DataFrame |
| `point_in_time(facts, as_of)` | Keeps facts with `usable_from ≤ as_of` (naive timestamps are read as IST), takes the **latest version** of each fact, then the **best basis per company-period**: consolidated, then standalone, then unknown |
| `quarterly(pit, concept)` | Quarterly values; a missing Q4 is derived as **FY − 9-month YTD** (from the Q3 filing), with `derived=True` |
| `ttm(qdf)` | Trailing-twelve-month sum, emitted only when **4 consecutive quarters** exist |

### 6.12 Alerts (`alerts.py`)

- Stored in the `alerts` table and **deduplicated** per (code, symbol, period, sub-key, day).
- Logged at INFO, WARNING or ERROR.
- WARN and ERROR alerts are posted to `alert_webhook` (Slack/Teams format `{"text": ...}`) if one is configured. A webhook failure never breaks the pipeline.
- **Telegram** (optional): alerts at or above `telegram.min_level` (default `WARN`) are sent through the Telegram Bot API to every configured chat. Messages are HTML-formatted, escaped and capped at 4096 characters. Because alerts are deduplicated first, each alert is sent once. A failed send is logged (with the bot token redacted) and never breaks the pipeline.

#### Setting up Telegram

1. In Telegram, message **@BotFather**, send `/newbot` and follow the prompts. It replies with the bot's **API token** (`123456789:AA...`).
2. Get the **chat_id**:
   - Personal chat: send any message to your new bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and read `"chat":{"id": ...}`.
   - Group: add the bot to the group, send a message there, and use the same `getUpdates` call (group ids are negative, e.g. `-1001234567890`).
   - Channel: add the bot as an admin and use `@channelname` or the numeric id.
3. Configure it in `config.yaml`:
   ```yaml
   telegram:
     enabled: true
     bot_token: "123456789:AA..."   # secret
     chat_id: "123456789"           # several: "111,-1002222"
     min_level: WARN                # INFO / WARN / ERROR
   ```
   Or keep the token out of files with environment variables, which override the file: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, and optionally `TELEGRAM_ENABLED`. Setting `TELEGRAM_BOT_TOKEN` enables Telegram unless `TELEGRAM_ENABLED=false`.
4. Check it: `python -m pipeline.cli test-telegram`, which sends a test message.

> `config.yaml` holds the token, so it is listed in `.gitignore`. Never commit it. If the token leaks, revoke it in @BotFather (`/revoke`).

---

## 7. Configuration reference

Every key is optional; defaults are in `pipeline/config.py`. Unknown keys raise an error, which catches typos.

| Key | Default | Purpose |
| --- | --- | --- |
| `db_path` | `data/pipeline.db` | SQLite database |
| `raw_dir` | `data/raw` | Raw XBRL archive |
| `log_file` | `data/pipeline.log` | Rotating log |
| `lock_file` | `data/tick.lock` | Prevents overlapping ticks |
| `holidays_file` | `holidays.csv` | NSE trading holidays |
| `use_jugaad` | `false` | Enables the jugaad-xbrl cross-check. Turn on only after checking its API matches `composite.py` |
| `max_download_attempts` | `8` | `DEAD` needs this many attempts **and** `download_give_up_hours` |
| `download_give_up_hours` | `72` | Minimum time since discovery before `DEAD` |
| `download_retry_base_min` / `download_retry_cap_min` | `5` / `120` | Download retry backoff (doubling) |
| `max_parse_attempts` | `3` | Then `PARSE_FAILED` |
| `alert_webhook` | `""` | Slack/Teams webhook URL |
| `telegram.enabled` | `false` | Turns Telegram notifications on |
| `telegram.bot_token` | `""` | Bot API token from @BotFather (secret; env `TELEGRAM_BOT_TOKEN` overrides) |
| `telegram.chat_id` | `""` | Target chat id(s), comma-separated (env `TELEGRAM_CHAT_ID` overrides) |
| `telegram.min_level` | `WARN` | Lowest level sent: `INFO`, `WARN` or `ERROR` |
| `telegram.disable_notification` | `false` | Deliver silently |
| `telegram.timeout_s` | `10` | Per-request timeout |
| `scores.enabled` | `true` | Compute F/Z/M scores after every parse |
| `scores.m_max` / `m5_max` | `-1.78` / `-2.22` | Beneish threshold (8-var / 5-var): above = flagged |
| `scores.min_f` / `min_f_tests` | `7` / `7` | Screen: minimum F-Score, and minimum number of F tests with data |
| `scores.min_z` | `2.60` | Screen: minimum Altman Z'' (safe zone) |
| `scores.require_m` | `true` | Screen: drop stocks without an M-Score |
| `scores.max_age_days` | `400` | Screen: ignore scores for period ends older than this |
| `scores.exclude_financials` | `true` | Screen: drop banks/NBFCs/insurers |
| `fundamentals.enabled` | `true` | Compute metrics after every parse |
| `fundamentals.discount_rate` / `terminal_growth` / `forecast_years` | `0.12` / `0.05` / `5` | DCF r, g, N (r must exceed g) |
| `fundamentals.growth_floor` / `growth_cap` | `0.0` / `0.20` | Clamp for the FCF growth rate (TTM revenue growth) |
| `fundamentals.default_tax_rate` | `0.25` | ROIC tax rate when the effective rate is unusable |
| `fundamentals.margin_quarters` / `min_margin_quarters` | `8` / `4` | Quarters used for margin stability |
| `fundamentals.market_cap_max_age_days` | `10` | Valuation ignores older market caps |
| `fundamentals.max_pe` / `max_ev_ebitda` | `40` / `25` | screen-all value limits |
| `fundamentals.min_roe` / `min_roic` | `0.12` / `0.10` | screen-all quality limits |
| `fundamentals.max_accruals` / `min_revenue_growth` | `0.10` / `0.0` | screen-all earnings-quality and growth limits |
| `fundamentals.min_margin_of_safety` / `min_eps_revision` | `null` / `null` | Optional DCF and revision filters |
| `fundamentals.revision_lookback_days` | `90` | Estimate revision window |
| `fundamentals.require_valuation` / `apply_fzm` | `false` / `true` | Drop stocks without a market cap / start from the F/Z/M screen |
| `rank.enabled` | `true` | Tick ranks once per rebalance date (quiet until prices exist) |
| `rank.prices_dir` | `""` | Tick loads new/changed `*.csv` price files from this folder (`""` = off) |
| `rank.catchup_days` | `5` | A missed rebalance is still ranked up to N days late, with the scheduled `as_of` |
| `rank.top_n` / `buffer_n` | `20` / `40` | Portfolio size; a held stock stays while its rank ≤ `buffer_n` (must be ≥ `top_n`) |
| `rank.universe_top_by_mcap` | `200` | Keep only the N largest by market cap (`0` = off) |
| `rank.min_traded_value_cr` / `liquidity_days` | `5` / `63` | Average daily traded value (₹ crore) over N trading days |
| `rank.exclude_financials` / `safety_filter` | `true` / `true` | Drop banks/NBFCs/insurers; drop Z'' distress or `m_flag = 1` (unscored stocks kept) |
| `rank.weights.value` / `quality` / `momentum` | `1` / `1` / `1` | Subject weights (≥ 0, positive sum); override one without losing the others |
| `rank.momentum_months` / `skip_months` | `12` / `1` | Momentum window (12-1) |
| `rank.price_max_gap_days` | `10` | Max staleness of the prices used for momentum / derived market cap |
| `rank.market_cap_max_age_days` / `derive_market_cap` | `10` / `true` | Loaded market caps older than this are ignored; then use last close × `metrics.shares` |
| `rank.rebalance_dates` / `rebalance_time` | `["08-20","11-20","02-20","06-05"]` / `09:30` | MM-DD (moved to the next trading day) and IST time used as `as_of` |
| `rank.cost_bps` | `40` | Backtest round-trip cost per unit of turnover |
| `rank.benchmark_symbol` | `NIFTY500_TRI` | Benchmark series in `prices` (total return index) |
| `rank.min_reliable_periods` | `20` | Backtests with fewer periods are flagged `reliable: false` |
| `rank.telegram_summary` | `false` | Send the top-N summary after each scheduled ranking |
| `http.min_delay_s` / `jitter_s` | `1.0` / `0.5` | Throttle |
| `http.max_retries` | `5` | Per request |
| `http.timeout_s` | `20` | Per request |
| `http.backoff_base_s` / `backoff_cap_s` | `2` / `60` | Backoff |
| `http.circuit_fail_threshold` / `circuit_cooldown_s` | `5` / `600` | Circuit breaker |
| `polling.meeting_day_start` / `meeting_day_end` | `09:00` / `23:59` | Fast-poll window (IST) |
| `polling.meeting_day_interval_min` | `10` | Meeting-day cadence |
| `polling.watch_interval_min` | `60` | WATCHING / FILED / PARTIAL cadence |
| `polling.baseline_sweep_times` | `["08:00","23:30"]` | Daily sweeps |
| `polling.calendar_refresh_min` | `120` | Board-meeting refresh |
| `polling.revision_watch_days` | `30` | Watch after deadline for revisions |
| `polling.lookback_days` | `3` | Sweep window |
| `polling.partial_wait_hours` | `48` | Wait for consolidated results |
| `polling.expected_window_days` | `2` | ± days around the estimated date |
| `polling.retry_min` | `5` | Poll cap after a failed sweep |
| `polling.filed_wait_hours` | `24` | `FILED` with nothing parsed for this long → back to waiting logic |
| `deadlines.quarterly_days` / `annual_days` | `45` / `60` | SEBI LODR Reg 33 |
| `deadlines.missed_after_days` | `15` | OVERDUE → MISSED |
| `deadlines.give_up_after_days` | `60` | Stop polling MISSED events |
| `validation.qoq_change_limit` | `3.0` | QoQ jump threshold |
| `validation.bs_identity_tol` | `0.02` | Balance-sheet tolerance |
| `validation.eps_tol` | `0.30` | EPS consistency tolerance |
| `validation.min_core_coverage` | `0.5` | Taxonomy-drift threshold |

---

## 8. Database schema

| Table | Key | Contents |
| --- | --- | --- |
| `companies` | `symbol` | ISIN, BSE code, name, `fy_end_month`, active flag |
| `events` | (`symbol`, `period_end`) | Status, meeting date, expected date, deadline, `next_poll_at`, `partial_since`, `filed_since`, `last_change` |
| `filings` | `filing_key` | Source, symbol, period, basis, `filed_at` (+ estimated flag), XBRL/PDF URLs, revision flag, `raw_sha`, status, `attempts` (download), `parse_attempts`, `next_attempt_at`, last error, parser, listing metadata |

Existing databases are upgraded in place when opened (new columns are added automatically).
| `facts` | (`filing_key`, `concept`, `period_type`) | Value, `available_at`, `usable_from`, `version`, `ingested_at` |
| `alerts` | `id` (unique `dedupe_key`) | Timestamp, level, code, symbol, period, message |
| `meta` | `key` | `last_calendar_refresh`, `last_sweep` |
| `scores` | (`symbol`, `period_end`, `usable_from`) | Basis, `is_financial`, `f_score`, `f_tests`, `z_score` (Z''), `z_zone`, `z_original`, `m_score`, `m_model`, `m_flag`, `detail` (JSON breakdown), `computed_at` |
| `market_caps` | (`symbol`, `as_of`) | Market capitalisation (INR) for valuation ratios and the original Altman Z |
| `metrics` | (`symbol`, `period_end`, `usable_from`) | Basis, `is_financial`, ROE, ROIC, gross profitability, gross/operating/net margin, margin stability and std, accruals ratio, revenue/EPS growth, 3-year revenue CAGR, FCF, net debt, EBITDA, book equity, shares, TTM EPS/profit/revenue, DCF value and per share, `detail` (JSON: balance-sheet date, tax rate, DCF assumptions) |
| `estimates` | (`symbol`, `as_of`, `fiscal_period`) | Optional consensus EPS / revenue estimates for revision metrics |
| `prices` | (`symbol`, `date`) | Adjusted `close`, `traded_value` (INR), `source` — for momentum, liquidity, derived market caps and backtest returns |
| `price_files` | `path` | Files loaded from `rank.prices_dir`: SHA-256, rows, loaded time, error (a file is reloaded only when its content changes) |
| `rank_scores` | (`as_of`, `symbol`, `config_hash`) | Raw subjects, market cap (+ `market_cap_source`), scores, `rank` (NULL = excluded), `reason`, `action`, `in_portfolio`, `computed_at` |
| `source_health` | — | Timestamp, source, operation, ok flag, detail (one row per call) |

**Filing statuses:** `DISCOVERED → DOWNLOADED → PARSED`, plus `AWAITING_XBRL`, `SUPERSEDED`, `DEAD`, `PARSE_FAILED`.

Useful queries:
```sql
-- What is still outstanding this season?
SELECT symbol, status, meeting_date, deadline FROM events
WHERE period_end='2026-09-30' AND status NOT IN ('DONE') ORDER BY deadline;

-- Is a source failing?
SELECT source, op, SUM(ok=0) fails, COUNT(*) calls FROM source_health
WHERE ts >= date('now','-1 day') GROUP BY 1,2;

-- Revisions
SELECT symbol, period_end, basis, MAX(version) v FROM facts GROUP BY 1,2,3 HAVING v > 1;
```

---

## 9. Alert catalogue

| Code | Level | Raised when | Typical action |
| --- | --- | --- | --- |
| `SOURCE_FAILED` | WARN | A source call failed (including `SchemaDrift`) | If repeated, check the endpoints and fields in DevTools |
| `ALL_SOURCES_DOWN` | ERROR | No source could list filings | Check network / bot blocking; polls retry every 5 min |
| `SOURCE_EMPTY` | WARN | A source returned 0 filings although universe meetings fell in the window | Check endpoint parameters in DevTools (likely changed) |
| `SCORE_FAILED` | WARN | F/Z/M scoring raised an error for a symbol | Run `explain`/`scores --symbol` and check the facts |
| `FILED_STALLED` | WARN | A filing was seen but nothing could be parsed from it | Check the `DEAD` / `PARSE_FAILED` filings for that symbol |
| `RESCHEDULED` | INFO | Board-meeting date changed | None |
| `DOWNLOAD_DEAD` | ERROR | 8 failed downloads over at least 72 h | Open the URL manually; fix the URL pattern |
| `PARSE_FAILED` | ERROR | 3 failed parses | Inspect the raw file; fix the parser; run `reparse` |
| `SYMBOL_MISMATCH` | WARN | Listing symbol ≠ XBRL symbol | Check for a symbol change or corporate action |
| `REVISED_FILING` | INFO | Version > 1 stored | Re-check signals for that stock |
| `LATE_FILING` | WARN | First filing after the SEBI deadline | Possible negative governance signal |
| `OVERDUE` | WARN | Deadline passed with no filing | Watch for postponement news |
| `MISSED` | ERROR | Deadline + 15 days with no filing | Consider excluding the stock |
| `PRICES_LOAD_FAILED` | WARN | A file in `rank.prices_dir` had a bad row (nothing from it was loaded) | Fix the file; it is reloaded when its content changes |
| `PRICES_DIR_MISSING` | WARN | `rank.prices_dir` does not exist | Create the folder or fix the path |
| `RANK_NO_PRICES` | WARN | Catch-up window passed and prices never reached the day before the rebalance | Load prices, then run `rank --as-of ... --save` manually |
| `RANK_SKIPPED` | WARN | No tick ran inside the catch-up window of a rebalance | Run `rank --as-of ... --save` manually if needed |
| `RANK_FAILED` | ERROR | Ranking raised an error | Check the log; run `rank --as-of ...` to reproduce |
| Validation codes | ERROR/WARN | See [6.10](#610-validation-rules-validatepy) | Review the data; fix canonical mappings |

---

## 10. Using the data (Python API)

```python
from pipeline.store import Store
from pipeline.normalize import load_facts, point_in_time, quarterly, ttm

store = Store("data/pipeline.db")
facts = load_facts(store)

# What did the market know at 09:15 IST on 20 Nov 2026?
pit = point_in_time(facts, "2026-11-20 09:15")

# Quarterly net profit (with derived Q4) and TTM
q_np = quarterly(pit, "net_profit")
ttm_np = ttm(q_np)

# Latest balance-sheet total assets per company (only in Sep/Mar filings)
assets = (pit[(pit.concept == "total_assets") & (pit.period_type == "I")]
          .sort_values("period_end").groupby("symbol").tail(1))
```

Or export a snapshot:
```bash
python -m pipeline.cli export-pit --as-of "2026-11-20 09:15" --out pit_2026-11-20.csv
```

> For backtests, always filter on `usable_from` (as `point_in_time` does), never on `period_end`.

### 10.1 F-Score, Z-Score and M-Score (`scores.py`, `screen.py`)

Scores are computed **automatically after every parse** (`tick`, `backfill`, `reparse`) for the symbols whose facts changed, and stored in the `scores` table. A scoring error raises a `SCORE_FAILED` alert and never stops the pipeline.

**When a score exists:** all three models are annual. Indian companies publish a balance sheet only with the **September (half-year) and March (annual)** results, so there is one score per company for each Sep/Mar period end. Each uses trailing-twelve-month (TTM) flows ending on that date and the balance sheet one year earlier. Quarters without a balance sheet (Jun/Dec) produce no score.

**TTM** (uses `fy_end_month`): year end → FY value; otherwise YTD now + last FY − YTD a year ago; fallback → 4 quarters (Q4 derived as FY − 9M YTD).

| Score | Model | "Good" by default |
| --- | --- | --- |
| **F-Score** (0-9) | Piotroski (2000): ROA > 0, CFO > 0, ΔROA > 0, CFO > net profit, lower long-term debt/assets, higher current ratio, no new shares, higher gross margin, higher asset turnover. Tests without data are skipped and counted in `f_tests` | `f_score ≥ 7` with `f_tests ≥ 7` |
| **Z-Score** | Altman **Z''** (1995, book-equity, no share price needed): 6.56·WC/TA + 3.26·Reserves/TA + 6.72·EBIT/TA + 1.05·Equity/Liabilities. Zones: > 2.60 safe, 1.10-2.60 grey, < 1.10 distress. If you load market caps, the original 1968 Z (`z_original`) is also stored | `z_score ≥ 2.60` (safe) |
| **M-Score** | Beneish (1999) 8-variable model (DSRI, GMI, AQI, SGI, DEPI, SGAI, LVGI, TATA). If SG&A or leverage inputs are missing, the 5-variable model is used (`m_model`) | `m_flag = 0` (M ≤ −1.78 for 8-var, ≤ −2.22 for 5-var) |

**Point-in-time:** a score row is stored for every moment its inputs became known (`usable_from`). A revised filing adds a new row and never changes what was knowable earlier, so `screen(as_of=...)` is backtest-safe.

**Basis:** each basis (consolidated / standalone) is scored and the **most complete** is kept (ties → consolidated).

**Banks / NBFCs / insurers** (detected by an `interest_earned` fact) are flagged `is_financial = 1` and excluded from the screen by default, because these models don't fit their balance sheets.

**Input concepts** added to `parser/canonical.py`: `current_assets`, `current_liabilities`, `trade_receivables`, `ppe`, `lt_borrowings`, `other_equity` (reserves, used as the retained-earnings proxy), and the expense lines `cost_of_materials`, `purchases_stock`, `inventory_change` (COGS) and `employee_expense`, `other_expenses` (SG&A proxy).

> **Verify these element names against a real NSE XBRL file** (same as Step 3) before trusting the scores, then run `reparse` (which also rescores). Missing elements don't break anything: they lower `f_tests`, leave Z or M empty, and the screen then excludes the stock.

**Get the "good" list for the next stage:**

```bash
python -m pipeline.cli screen                                  # today, config thresholds
python -m pipeline.cli screen --out good_stocks.csv            # save for the next stage
python -m pipeline.cli screen --as-of "2026-11-20 09:15" --min-f 8 --min-z 3
python -m pipeline.cli screen --allow-missing-m --include-financials
python -m pipeline.cli explain RELIANCE                        # every F test, Z ratio, M index, input
python -m pipeline.cli scores                                  # recompute all scores manually
python -m pipeline.cli load-market-caps mcaps.csv              # optional: symbol,as_of,market_cap (INR)
```

```python
from pipeline.store import Store
from pipeline.screen import screen, latest_scores, explain

store = Store("data/pipeline.db")
good = screen(store)                                   # passes F, Z and M; best first
good = screen(store, as_of="2026-11-20 09:15", min_f=8, min_z=3.0, require_m=True)
symbols = good["symbol"].tolist()                      # -> next stage

all_scores = latest_scores(store)                      # latest score per stock, unfiltered
custom = all_scores.query("f_score >= 6 and z_zone != 'distress'")
detail = explain(store, "RELIANCE")                    # dict with the full breakdown
```

`screen()` returns `symbol, period_end, basis, usable_from, f_score, f_tests, z_score, z_zone, z_original, m_score, m_model, m_flag, is_financial, reason`, sorted by F (high), then Z (high), then M (low).

### 10.2 Value, quality, earnings quality, growth and DCF (`metrics.py`, `screen.py`)

Computed in the same pass as the F/Z/M scores (after every parse) and stored point-in-time in the `metrics` table, for **every period end that has TTM flows** (quarterly, not just Sep/Mar). Jun/Dec periods use the latest balance sheet within ~6 months (recorded as `bs_date`). Price-dependent ratios are worked out **at query time** from `metrics` plus the `market_caps` table, so loading new prices never requires recomputing anything.

| Category | Metric | Definition |
| --- | --- | --- |
| Value | P/E | market cap / TTM owners' net profit (only if profit > 0) |
| | EV/EBITDA | (market cap + net debt) / TTM EBITDA (EBITDA = PBT + finance costs + depreciation) |
| | Book-to-market | book equity / market cap |
| | FCF yield | TTM free cash flow (CFO − capex) / market cap |
| Quality | ROE | TTM owners' profit / average equity |
| | ROIC | NOPAT / average invested capital; NOPAT = EBIT × (1 − effective tax), invested capital = equity + borrowings − cash |
| | Gross profitability (Novy-Marx) | (revenue − COGS) / total assets |
| | Stable margins | `margin_stability` = mean / std of the last 8 quarterly operating margins (`margin_std` also stored) |
| Health | F / Z / M | See 10.1 |
| Earnings quality | Accruals ratio (Sloan) | (net profit − CFO) / average total assets. High accruals predict lower future returns |
| Growth | Revenue / EPS growth | TTM vs TTM a year earlier; `revenue_cagr_3y` when 3 years exist |
| | Estimate revisions | Change in consensus EPS over `revision_lookback_days` (90). **Exchange filings contain no analyst estimates**: load them with `load-estimates` |
| Intrinsic value | DCF | V = Σ FCF_t/(1+r)^t + TV/(1+r)^N, TV = FCF_N(1+g)/(r−g). FCF₀ = TTM FCF, growing at TTM revenue growth clamped to [0%, 20%]; r = 12%, g = 5%, N = 5 (configurable). Equity value = V − net debt; `dcf_per_share`; **margin of safety** = equity value / market cap − 1. Skipped when FCF ≤ 0 |

**New input concepts** (`canonical.py`, verify like the others): `capex` (purchase of PPE, an outflow), `cash`, `st_borrowings`. ROE prefers `net_profit_owners` when reported. Capex and CFO come from the cash-flow statement, which Indian companies file half-yearly, so FCF, accruals and DCF are usually available for Sep/Mar periods.

**Market data:** P/E, EV/EBITDA, B/M, FCF yield and margin of safety need market caps. Load them daily (or at least near each screen date) with `load-market-caps` (`symbol,as_of,market_cap` in INR). Market caps older than `market_cap_max_age_days` (10) are ignored.

**Combined screen (`screen-all`):** starts from the F/Z/M "good" list (unless `--no-fzm`), then applies `max_pe`, `max_ev_ebitda`, `min_roe`, `min_roic`, `max_accruals`, `min_revenue_growth`, and optionally `min_margin_of_safety` and `min_eps_revision`. **Missing data passes a filter** (e.g. no market cap → P/E unknown), unless `--require-valuation`. Survivors get a `rank_score`: the average percentile of low P/E, low EV/EBITDA, high B/M, high FCF yield, high ROIC, high gross profitability, low accruals and high revenue growth.

```bash
python -m pipeline.cli load-market-caps mcaps.csv           # symbol,as_of,market_cap
python -m pipeline.cli load-estimates estimates.csv         # symbol,as_of,fiscal_period,eps_estimate
python -m pipeline.cli screen-all --out next_stage.csv      # F/Z/M + value + quality, ranked
python -m pipeline.cli screen-all --max-pe 25 --min-roic 0.15 --min-margin-of-safety 0.2 --require-valuation
python -m pipeline.cli screen-all --no-fzm --as-of "2026-11-20 09:15"
python -m pipeline.cli export-fundamentals --out fundamentals.csv   # every stock, every metric
python -m pipeline.cli explain RELIANCE                     # now includes "fundamentals"
```

```python
from pipeline.screen import fundamentals, screen_all
fund = fundamentals(store, as_of="2026-11-20 09:15")         # all metrics + valuation per stock
picks = screen_all(store, max_pe=25, min_roe=0.15, min_f=8)  # combined, ranked
symbols = picks["symbol"].tolist()
cheap_quality = fund.query("roic > 0.15 and fcf_yield > 0.05 and accruals_ratio < 0")
```

> The DCF is a simple, mechanical model with one discount rate for every company. Use the margin of safety to rank and filter, not as a price target.

### 10.3 Simple ranking (`rank.py`)

Full design: [`rank_readme.md`](../rank_readme.md). Each eligible stock gets a 0-100 percentile score in three subjects, and the weighted average gives the rank:

| Subject | Measure | Source |
| --- | --- | --- |
| Value | Earnings yield = `metrics.net_profit_ttm` / market cap (loss makers rank lowest, not dropped) | `metrics` + `market_caps`, or last close × `metrics.shares` (`market_cap_source = derived`) |
| Quality | `metrics.roe` | `metrics` |
| Momentum | 12-1: close 1 month ago / close 12 months ago − 1 | `prices` |

#### Step 1: Market cap

Per stock, in this order (`rank.py:180`):
1. The latest **loaded** market cap dated strictly before the `as_of` date, if it is at most `market_cap_max_age_days` (10) old and > 0 → `market_cap_source = loaded`.
2. Otherwise, if `derive_market_cap` is on: last close before the `as_of` date (at most `price_max_gap_days` old) × `metrics.shares` → `market_cap_source = derived`.
3. Otherwise no market cap.

#### Step 2: Eligibility

Every active company in `companies` is checked against these rules **in this order**. The first rule that fails is stored in `reason`, and the stock gets no rank (`rank.py:237-249`):

| # | `reason` | Fails when | Setting |
| --- | --- | --- | --- |
| 1 | `financial` | `metrics.is_financial = 1` (bank, NBFC, insurer) | `exclude_financials` (true) |
| 2 | `no_market_cap` | No market cap from step 1 | `market_cap_max_age_days`, `derive_market_cap` |
| 3 | `too_small` | Not among the `universe_top_by_mcap` largest **of the stocks still eligible after rules 1–2** | `universe_top_by_mcap` (200, `0` = off) |
| 4 | `illiquid` | Mean `traded_value` of the last `liquidity_days` price rows < `min_traded_value_cr` × ₹1 crore, or no traded value | `min_traded_value_cr` (5), `liquidity_days` (63) |
| 5 | `short_history` | No momentum (step 3): missing or stale price at either end | `momentum_months`, `skip_months`, `price_max_gap_days` |
| 6 | `safety_filter` | Altman Z'' zone `distress`, or Beneish `m_flag = 1`. **Unscored stocks pass** | `safety_filter` (true) |
| 7 | `missing_value` / `missing_quality` / `missing_momentum` | Earnings yield, ROE or momentum is missing | — |

> Because the size cut (rule 3) runs after rules 1–2, the "largest 200" are counted among non-financial stocks with a market cap, not across the whole universe.

#### Step 3: The three subjects

| Subject | Raw value | Notes |
| --- | --- | --- |
| Value | `earnings_yield = metrics.net_profit_ttm / market_cap` | Loss makers get a negative yield and rank lowest on value; they are not dropped |
| Quality | `metrics.roe` | Latest metrics row with `usable_from ≤ as_of` |
| Momentum | `P(as_of − skip_months) / P(as_of − momentum_months) − 1` (12-1) | `P(x)` = last close on or before `x`, rejected if more than `price_max_gap_days` before `x`. Only prices dated before the `as_of` date are used |

#### Step 4: Scores and total

- Each subject becomes a **percentile score from 0 to 100 among the eligible stocks only** (`rank(pct=True) × 100`). Higher raw value = higher score; ties get the average.
- `total_score = (w_v·value + w_q·quality + w_m·momentum) / (w_v + w_q + w_m)`, with `rank.weights` (default 1/1/1).
- Sorted by `total_score` (high first), then by `symbol` for equal totals. `rank` = 1, 2, 3 …

#### Step 5: Portfolio with the buffer rule

`select_portfolio` (`rank.py:280`), with `previous` = the holdings of the **latest saved run before `as_of` with the same `config_hash`**:

1. **Keep**: previous holdings that are still ranked with `rank ≤ buffer_n`, best first, at most `top_n` → `HOLD`.
2. **Fill**: the best-ranked stocks **not** previously held, until there are `top_n` holdings → `BUY`.
3. **Drop**: every other previous holding → `SELL`. This includes holdings that are now excluded (e.g. became illiquid) and holdings no longer in `companies` (a row with `reason = not_in_universe` is added).

Worked example (`top_n = 20`, `buffer_n = 40`), previous holdings {X, Y, Z}:

| Stock | Rank today | Previously held | Action |
| --- | --- | --- | --- |
| X | 35 | yes | `HOLD`: outside the top 20 but within the buffer of 40 |
| Y | 45 | yes | `SELL`: outside the buffer |
| Z | excluded (`illiquid`) | yes | `SELL` |
| Ranks 1–19 (not held) | 1–19 | no | `BUY`: 19 free places after keeping X |
| Rank 20 | 20 | no | Not bought: the portfolio already has 20 |

The first run (no saved history) is all `BUY`. Holdings are equal-weighted.

#### Config hash: which runs count as "previous"

`config_hash` is a SHA-1 of every `rank` setting **except** `enabled`, `prices_dir`, `catchup_days`, `telegram_summary`, `cost_bps`, `benchmark_symbol`, `min_reliable_periods`, `rebalance_dates` and `rebalance_time`, which don't change the ranking at a given `as_of`. Changing any other setting (e.g. `top_n`, weights, liquidity limits) starts a **new history**: the next run has no previous holdings and is all `BUY`. Overrides on the CLI (`rank --top 10`) also change the hash.

#### Rebalance timing (inside `tick`)

- **Dates**: `rebalance_dates` (`08-20`, `11-20`, `02-20`, `06-05`, about a week after each SEBI deadline), moved forward to the next trading day using `holidays.csv`, at `rebalance_time` (09:30 IST). That timestamp is the run's `as_of`.
- **Due**: the latest scheduled rebalance at or before `now` that has no saved run with the current `config_hash`.
- **Prices**: the run waits (`waiting_for_prices`) until the latest non-benchmark price is at least the **trading day before** `as_of`.
- **Catch-up**: if the machine was off or prices were late, the rebalance is still ranked up to `catchup_days` (5) later, **with the scheduled `as_of`**, so a late run gives the same result as an on-time one. After that, `RANK_NO_PRICES` (prices never arrived) or `RANK_SKIPPED` (no tick ran) is raised once, and that rebalance is not ranked automatically.
- With `telegram_summary: true` the top-N summary is sent after each scheduled run.

Manual `rank` from the CLI does **not** save unless `--save` is given, and only saved runs feed the buffer rule.

#### Point-in-time

Metrics and scores with `usable_from ≤ as_of`; prices and market caps dated **strictly before** the `as_of` date. Test R21 changes all later data and checks that the ranking is unchanged.

#### Backtest (`rank-backtest`)

For each pair of consecutive rebalance dates (d₀, d₁) in `[--from, --to]`, stopping when prices don't reach d₁:

1. Rank as of d₀ with the buffer rule (previous = the backtest's own previous period; nothing is saved).
2. Entry = close on or before d₀ (rejected if older than `price_max_gap_days`); exit = close on or before d₁. A held stock whose last price is before the market's last price is counted in `stale_exits`.
3. Per period: `top_return_gross` = equal-weight mean of the holdings; `turnover` = BUYs ÷ holdings (first period 100%); `top_return_net = gross − turnover × cost_bps / 10,000`; `bottom_return` = mean of the worst `top_n` eligible; `universe_return`; `benchmark_return` (`benchmark_symbol`); `score_ic` = Spearman correlation of `total_score` with the period return.
4. Summary: CAGR (top net / gross, universe, benchmark), hit rate (top > bottom), average top − bottom, mean score IC, max drawdown of the net equity curve, average turnover, stale exits, and `reliable = periods ≥ min_reliable_periods` (20).

```bash
python -m pipeline.cli load-prices prices.csv                 # symbol,date,close,traded_value (adjusted)
python -m pipeline.cli rank                                   # today
python -m pipeline.cli rank --as-of "2026-11-20 09:30" --save --out ranks.csv
python -m pipeline.cli rank --show-excluded --out all.csv
python -m pipeline.cli rank-explain INFY --as-of "2026-11-20 09:30"
python -m pipeline.cli rank-backtest --from 2025-06-01 --to 2026-11-13 --out bt.csv
```

```python
from pipeline.rank import run_rank, explain_rank, backtest
ranks = run_rank(store, "2026-11-20 09:30", cfg.rank)
top = ranks[ranks.in_portfolio == 1].sort_values("rank")
periods, summary = backtest(store, "2025-06-01", "2026-11-13", cfg.rank)
```

> **Backtest length:** fundamentals start with the 2025 XBRL backfill, so only about 5 quarterly periods can be tested. The summary reports `periods` and `reliable` (≥ `min_reliable_periods`, default 20), and the CLI prints a warning. Momentum also needs ~13 months of prices before the first ranking date, and past dates need historical market caps (or `derive_market_cap`).

---

## 11. Test scenarios

Run the tests with `pytest -q` (expected result: **132 passed**: `test_rank.py` 46, `test_fixes.py` 20, `test_metrics.py` 17, `test_scores.py` 17, `test_telegram.py` 9, `test_tracker.py` 7, `test_timeutil.py` 4, `test_parser.py` 4, `test_pipeline_e2e.py` 4, `test_normalize.py` 2, `test_schema_guard.py` 2; regression tests for the review fixes are in `tests/test_fixes.py`, Telegram tests in `tests/test_telegram.py`, F/Z/M score tests in `tests/test_scores.py`, value/quality/DCF tests in `tests/test_metrics.py`, ranking tests R1-R21 and tick-integration tests in `tests/test_rank.py`). They are fully offline: the end-to-end tests use a `FakeSource` (in-memory board meetings, filings and files), a controllable clock, and synthetic NSE-style XBRL from `tests/xbrl_factory.py`. The factory builds quarter, YTD and instant contexts, a segment (dimensional) context, a nil fact, metadata, and an optional balance sheet.

### 11.1 Time and calendar (`test_timeutil.py`, 4 tests)

| Test | Scenario | Expected |
| --- | --- | --- |
| `test_quarter_math` | Quarter end on or before various dates; quarter approved by a meeting | 11 Nov 2026 → 30 Sep 2026; a meeting on 30 Sep approves Q1 (30 Jun) |
| `test_labels_and_deadlines` | Fiscal labels and SEBI deadlines | 30 Sep 2026 = Q2FY27, deadline 14 Nov; 31 Mar 2027 = Q4FY27, deadline 30 May; Dec year-end deadline 1 Mar |
| `test_active_periods` | Which seasons are open | 11 Nov → [Sep 30]; 10 Jun → [Mar 31]; 2 Jul → [Jun 30] |
| `test_usable_from` | Point-in-time release rule | Fri 17:45 → next trading day 09:15 (skips weekend and holiday); 08:00 on a trading day → same day 09:15; 13:00 → next day 09:15 |

### 11.2 State machine (`test_tracker.py`, 7 tests)

| Test | Scenario | Expected |
| --- | --- | --- |
| `test_scheduled_before_meeting_waits_until_meeting_day` | Notice received 2 days before the meeting | Stays `SCHEDULED`; next poll = meeting day 09:00 |
| `test_meeting_day_fast_polling` | 13:00 on meeting day | Next poll 13:10 |
| `test_meeting_passed_goes_watching` | Day after the meeting, nothing filed | `WATCHING`, next poll +1 h |
| `test_overdue_and_missed` | Past the deadline / deadline + 15 / far past | `OVERDUE` → `MISSED` → polling stops |
| `test_done_watches_for_revisions_then_stops` | `DONE` during and after the revision window | Next baseline sweep (23:30), then `None` |
| `test_partial_becomes_done_after_wait` | Standalone only, before and after 48 h | `PARTIAL` → `DONE` |
| `test_history_estimate_safety_net` | No notice, but within ±2 days of the estimated date | Hourly polling while `PENDING` |

### 11.3 Parser (`test_parser.py`, 4 tests)

| Test | Scenario | Expected |
| --- | --- | --- |
| `test_parse_periods_and_dimensions` | Q2 consolidated filing with a segment fact and a nil fact | Period, basis and symbol read correctly; revenue Q=10 bn, YTD=20 bn; **segment value ignored**; net profit Q; total assets `I`; nil fact skipped |
| `test_q1_has_no_balance_sheet` | Q1 filing without a balance sheet | No `total_assets`; P&L still parsed |
| `test_annual_filing_classified_fy` | Q4 filing with a 12-month context | Both `FY` and `Q` net profit present |
| `test_rejects_html` | HTML bot-challenge page instead of XBRL | `UnsupportedDocument` raised |

### 11.4 Schema-drift guard (`test_schema_guard.py`, 2 tests)

| Test | Scenario | Expected |
| --- | --- | --- |
| `test_resolves_renamed_fields` | API uses `sm_symbol` / `xbrlFile` | Resolved through the candidate lists; missing optional field → `None` |
| `test_drift_is_loud` | Required field missing; unexpected payload shape | `SchemaDrift` raised; `{"data": []}` → empty list |

### 11.5 Normalization (`test_normalize.py`, 2 tests)

| Test | Scenario | Expected |
| --- | --- | --- |
| `test_pit_versions_and_basis` | Standalone and consolidated, plus a later consolidated revision | Before release → empty; after the first release → consolidated v1 (10); after the revision → v2 (11) |
| `test_q4_derivation_and_ttm` | Q1–Q3 quarterly values, Q3 YTD = 300, FY = 420 | Q4 derived = 120 (`derived=True`); TTM = 420 |

### 11.6 End-to-end pipeline (`test_pipeline_e2e.py`, 4 tests)

**`test_full_results_season`: one complete season for two companies (AAA reports, BBB never does)**

| Step | Clock (IST) | Event | Expected |
| --- | --- | --- | --- |
| 1 | Wed 4 Nov 08:00 | First tick; NSE shows an AAA board meeting on 6 Nov | Events seeded for Q2; AAA `SCHEDULED`, next poll 6 Nov 09:00; BBB `PENDING` |
| 2 | Fri 6 Nov 18:00 | AAA consolidated XBRL filed at 17:45 | Sweep finds 1 new filing → downloaded → parsed → AAA `DONE`; net profit 1 bn usable from **Mon 9 Nov 09:15** |
| 3 | Same time | Sweep, download and parse run again | 0 new filings; fact count unchanged (**idempotent**) |
| 4 | Sun 15 Nov 08:00 | Past the 14 Nov deadline | BBB `OVERDUE`; `OVERDUE` alert |
| 5 | Fri 20 Nov 23:45 | AAA revised filing (net profit 1.1 bn) filed at 10:00 | `REVISED_FILING` alert, **no** `LATE_FILING`; as of 20 Nov 12:00 → 1.0 bn; as of Mon 23 Nov 10:00 → 1.1 bn |
| 6 | Mon 30 Nov 08:00 | Deadline + 16 days | BBB `MISSED`; `MISSED` alert |

**`test_fallback_source_and_late_xbrl`: NSE outage, then BSE fallback, then NSE recovery**

| Step | Event | Expected |
| --- | --- | --- |
| 1 | NSE down on the first tick | Separate `SOURCE_FAILED` alerts for `nse.board_meetings` and `nse.result_filings` |
| 2 | BSE lists AAA results (PDF only) | AAA `FILED`; BSE filing `AWAITING_XBRL` |
| 3 | NSE recovers and lists the filing, but the XBRL file isn't on the archive yet | Filing stays `DISCOVERED` (retried); event still `FILED` |
| 4 | XBRL becomes available | AAA `DONE`; BSE filing `SUPERSEDED` |

**`test_standalone_then_consolidated`**

| Step | Event | Expected |
| --- | --- | --- |
| 1 | Standalone XBRL filed | AAA `PARTIAL` |
| 2 | Consolidated XBRL filed 45 min later | AAA `DONE`; point-in-time view returns **only consolidated** rows |

**`test_bad_data_goes_to_review`**

| Step | Event | Expected |
| --- | --- | --- |
| 1 | Filing with no recognisable net-profit element | `MISSING_CORE` alert; event `NEEDS_REVIEW` |

### 11.7 Recommended manual and live checks (not automated)

Do these after verifying the endpoints (Step 3):

| # | Check | How | Pass criteria |
| --- | --- | --- | --- |
| L1 | Calendar smoke test | `tick` during results season | `calendar.meetings > 0`; some events `SCHEDULED` |
| L2 | Filing smoke test | `backfill` for a recent 7-day window | New filings > 0; `status` shows `PARSED` |
| L3 | Numbers match the source | Compare 5 companies' revenue, net profit and EPS with the results PDFs | Exact match (XBRL values are in rupees, PDFs often in lakhs/crores) |
| L4 | Bank mapping | Parse one bank (e.g. HDFCBANK) | `net_profit` found; no `MISSING_CORE`. Extend `canonical.py` if needed |
| L5 | Meeting-day behaviour | Watch a company on its meeting day | Picked up within about 10–20 min of NSE publishing |
| L6 | Network outage drill | Disconnect the network and run `tick` | `SOURCE_FAILED` / `ALL_SOURCES_DOWN`; recovers on reconnect, nothing lost |
| L7 | Crash drill | Kill the process during `tick`, then run `tick` again | Pipeline resumes; no duplicates |
| L8 | Reparse drill | Change a candidate name in `canonical.py`, run `reparse` | Facts rebuilt from the raw archive |
| L9 | Deadline monitor | After the deadline (e.g. 15 Nov for Q2) | Non-filers flagged `OVERDUE` |
| L10 | Lock | Start two `tick` processes together | Second exits with "another tick is running" |

---

## 12. Troubleshooting and operations runbook

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `SOURCE_FAILED … SchemaDrift: required fields [...] not found` | NSE/BSE renamed fields | Re-inspect in DevTools; add the new names to `FIELDS` |
| Repeated 401/403 or "non-JSON response" | Bot protection | Increase `http.min_delay_s`; update headers in the adapter; avoid running from data-centre IPs |
| `CircuitOpen` in logs | Source failing repeatedly | Wait for the cooldown (10 min); check `source_health` |
| Many `LOW_COVERAGE` warnings | Taxonomy changed | Update `canonical.py` from the latest NSE taxonomy, then run `reparse` |
| Many `EPS_MISMATCH` warnings | Bonus/split issues or units | Check corporate actions; adjust `eps_tol` if it's a false positive |
| Filings stuck in `AWAITING_XBRL` | Only BSE saw the filing | Check the NSE adapter; run `reconcile` |
| Filings `DEAD` | URL pattern changed | Fix `ARCHIVE_BASE` / `clean_url`; reset status to `DISCOVERED` |
| `usable_from` wrong around holidays | `holidays.csv` missing or incomplete | Add NSE holidays for the year |

Reset a filing to retry it:
```sql
UPDATE filings SET status='DISCOVERED', attempts=0, next_attempt_at=NULL WHERE filing_key='<key>';
```

---

## 13. Known limitations and extension points

| Area | Current state | Suggested extension |
| --- | --- | --- |
| Live endpoints | Best-known values, **not verified live** | Verify (Step 3) and keep them under version control |
| BSE board meetings | `board_meetings()` returns `[]` | Add BSE's forthcoming-meetings feed as a second calendar |
| BSE XBRL | Not downloaded (PDF link only) | Add BSE XBRL as a second XBRL source |
| PDF-only filings | Stored as `AWAITING_XBRL`, not parsed | Add a PDF table extractor with `parser='pdf'` and lower trust |
| NSE paging | Avoided by one-day query windows | Add explicit paging if a single day exceeds the page size |
| Reconcile | Separate CLI command | Schedule it daily (see section 4) |
| Version ordering | Based on filings already parsed | Recompute versions by `filed_at` if files are parsed out of order |
| Other disclosures | Results only | Shareholding pattern (Reg 31, promoter pledge), insider trading, credit ratings, auditor resignations: add a source method + table using the same pattern |
| Storage | SQLite (fine for ~2,000 stocks) | Port `store.py` to Postgres; orchestrate `tick` with Airflow/Prefect |
| Bank/NBFC/insurer metrics | Only a few bank concepts | Add NPAs, NIM, CASA, capital adequacy from the banking taxonomy |

---

## 14. Compliance

- Scrape **politely** and for **personal research** only. For production or commercial use, license data from NSE/BSE or an authorised vendor, and review the exchanges' terms of use.
- **Sharing recommendations** with others (publicly, for a fee, or with a group) may require **SEBI Research Analyst** registration. Confirm with a compliance professional.
- Use **public data only**. Run this on approved or personal infrastructure, and follow your employer's policies on personal trading and use of company systems.
- This software is not investment advice.
