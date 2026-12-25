# watchlist_pipeline

The daily stock-watchlist run as one command. It runs only on NSE trading days and keeps its data in a GCS bucket
(or in a local folder).

```
python run_pipeline.py            # today (IST). Exits quietly on weekends and exchange holidays.
```

## What runs

The order and arguments are in `config/pipeline.yaml` → `steps:`. They match the manual sequence:

| # | step | script |
|---|------|--------|
| 1 | nse_scraper | `nse_scraper.py --headless --date D` (includes page `fii_dii`) |
| 1b | global_indices | `global_indices.py --date D` (world indices, optional) |
| 2 | bhavcopy | `bhavcopy_downloader.py --date D` (retried until today's file is published) |
| 3 | build_universe | `build_universe.py --date D` |
| 4 | fundamentals_base | `fundamentals_fetch.py --date D --no-extras` |
| 5 | merge_bhavcopy_base | `merge_bhavcopy.py --date D --min-turnover-cr 10 --series EQ BE` |
| 6 | merge_reference_base | `merge_reference.py --date D --ipo-days 540` |
| 6b | history_metrics | `history_metrics.py --date D` (3-year bhavcopy metrics, optional) |
| 7 | rank_base | `rank_stocks.py --date D` (baseline) |
| 7a–7d | fundamentals_extras → merge_bhavcopy_final → merge_reference_final → rank_final | extras pass |
| 8 | technical | `technical_fetch.py --date D` |
| 9 | merge_ranking | `merge_ranking.py --date D` |
| 10 | news | `news_fetch.py --date D` |
| 11 | macro_regime | `macro_regime.py --date D` (market regime M, optional) |
| 12 | stage1_equation | `stage1_equation.py --date D` (Top 15 + Fresh list) |
| 13 | trade_plan | `trade_plan.py --date D` (Entry / SL / T1 / T2 + global verdict for Top 15 + Fresh, learning loop; optional) |
| 14 | ipo | `ipo_recommend.py` (IPOs open today: GMP + QIB verdict; optional, see the end of this file) |

`required: true` steps stop the run if they fail. `nse_scraper`, `global_indices`, `fundamentals_extras`, `news` and `macro_regime` are optional:
the run continues without them. Each run writes `market_data/<date>/pipeline_run.json` (status and time of every
step) and `market_data/logs/pipeline/<date>_<time>.log`.

## History metrics (3-year bhavcopy)

`steps/history_metrics.py` writes `market_data/<date>/history_metrics.csv` (every NSE EQ/BE stock) and
`market_regime.csv` (one row per session):

* **Relative strength.** 3/6/12-month and 12-1 returns, percentiles against every NSE stock, `hm_rs_rating`, and the
  distance from the 52-week high.
* **Risk.** 1- and 3-year max drawdown, volatility, downside volatility, and beta against an equal-weight index.
* **Liquidity quality.** 1-year median turnover, turnover trend, share of days traded, and days locked at a circuit.
* **Own-history P/E.** Adjusted close ÷ trailing-4-quarter Tapetide EPS. Each day uses only the quarters published by
  then (`available_from`).
* **Market regime.** % of stocks above their 50/200-day average, advance/decline, and the equal-weight index.

Prices are adjusted for splits and bonuses by snapping opening gaps to standard ratios, because NSE's previous-close
field is not adjusted. Each adjustment is listed in `hm_adjustments`, and gaps that match no ratio are counted in
`hm_unexplained_gaps`. Run `python steps/history_metrics.py --date D --explain SYMBOL` from `data/` to see one stock.

All `hm_*` columns reach `fundamental_ranking.csv` and `rank.csv`. They score nothing until you give them a weight:
`history_components` in `config/ranking.yaml`, and `technical.weights.relative_strength` in `config/tapetide.yaml`.
All of these start at 0. A parsed-bhavcopy cache lives in `<data_root>/.pipeline/cache/`. In GCS mode the run keeps
~3 years of NSE files on the machine (`bhavcopy/nse/`, keep_days 1100); they are downloaded once and then reused.

## Folder layout

```
watchlist_pipeline/
  run_pipeline.py         entry point
  config/
    pipeline.yaml         storage (local / GCS), calendar, bootstrap, the step list
    tapetide.yaml         ALL Tapetide settings: shared api + budget, fundamentals:, technical:
    scraper.yaml          NSE pages (nse_scraper)
    ranking.yaml          weights / thresholds (rank_stocks)
    news.yaml             NewsAPI (news_fetch)
    global.yaml           world indices + market regime M (global_indices, macro_regime)
    selection.yaml        Stage 1 equation, regime weights, macro fit X, Fresh list (stage1_equation)
    trade_plan.yaml       trade-plan agent: level rules, T1 target, after-T1 stop, macro overlay, learning loop
  steps/                  the step scripts (first copied from the nse_data_fetch prototype)
  pipeline/               runner, GCS sync, trading calendar, config rendering
  tools/gcs_upload.py     copy local files into the bucket
  deploy/                 Cloud Run Job + Scheduler script, Windows Task Scheduler script
  Dockerfile, requirements.txt, .env.example
```

The step scripts still read their own config layout. Before each run the pipeline writes one plain file per step
from `config/` into `<data_root>/.pipeline/config/` (tapetide.yaml is split into the fundamentals and technical
files, with `api:` merged into each). **Edit the files in `config/`, not the generated ones.**

## Holiday list (once a year)

Put one CSV per year in `market_data/reference/holidays/`, with the year in the file name:

```
market_data/reference/holidays/NSE_holidays_2027.csv
```

It needs a date column (`date`, `Date`, …). Common formats work: `2027-01-26`, `26-Jan-2027`, `26/01/2027`. Other
columns (Sr. No, Day, Description) are ignored, so NSE's list saved as CSV works as it is. To run on a special weekend
session (Muhurat, Budget day), add a row with a `type` column set to `trading`:

```csv
date,description,type
2027-01-26,Republic Day,
2027-11-07,Muhurat trading,trading
```

Copy it into the bucket from your PC:

```powershell
python tools/gcs_upload.py NSE_holidays_2027.csv --to reference/holidays/
```

or with gcloud: `gcloud storage cp NSE_holidays_2027.csv gs://<bucket>/market_data/reference/holidays/`.
If the current year's file is missing, the run logs a warning and treats every weekday as a trading day. Set
`calendar.on_missing_year: fail` to stop the run instead.

Other reference files (`EQUITY_L.csv`, `ind_*.csv`, `peer_overrides.csv`) go in the same `reference/` folder in the
bucket and are downloaded at the start of every run:

```powershell
python tools/gcs_upload.py data\market_data\reference --to reference/
```

## Storage

`config/pipeline.yaml` → `storage.mode`:

* **gcs**: `gs://<bucket>/<prefix>/market_data/` holds the data. A run downloads only what it needs (reference files,
  caches, the last 120 days of bhavcopy, the last 10 dated folders; see `storage.gcs.pull`) into `data_root`. It
  uploads every new or changed file after each step, so a crash loses at most one step. File times are kept, because
  the Tapetide/News caches decide freshness from them.
* **local**: everything stays in `data_root/market_data` (default `data/market_data`, git-ignored),
  or run `python run_pipeline.py --local`.

## One-time 3-year bhavcopy backfill

On the first run, if `market_data/bhavcopy/_BOOTSTRAP_DONE` is not in the bucket, the pipeline downloads NSE and BSE
bhavcopies for the last 3 years. It works one month at a time and uploads each month, then writes the marker. If the
backfill is interrupted, the next run continues where it stopped. It takes about 1–2 hours (around 1,500 files,
paced to be polite to NSE).

To spend less time on the backfill, upload the year of bhavcopy you already have first:

```powershell
python tools/gcs_upload.py data\market_data\bhavcopy --to bhavcopy/
python tools/gcs_upload.py data\market_data\raw --to raw/          # Tapetide/News caches: saves API quota
```

Other bootstrap options: `python run_pipeline.py --bootstrap-only` runs only the backfill, and `--skip-bootstrap`
skips it for one run.

## Secrets

`TAPETIDE_TOKEN` and `NEWSAPI_KEY` are read from the environment. For local runs, copy `.env.example` to `.env` and
fill them in. On Cloud Run they come from Secret Manager. They never go in `config/`.

## Running it every day

**Cloud Run Job + Cloud Scheduler** (recommended with GCS):

```powershell
gcloud auth login
"<token>"  | gcloud secrets create TAPETIDE_TOKEN --data-file=-
"<key>"    | gcloud secrets create NEWSAPI_KEY --data-file=-
.\deploy\deploy_cloud_run.ps1 -Project <project-id> -Bucket <bucket>
```

The scheduler fires **every day at 19:00 IST**. The pipeline checks the holiday files and exits within seconds when
the market was closed, so special weekend sessions are covered as well. If today's bhavcopy is not published yet,
the run retries 6 times, 15 minutes apart (`bhavcopy_wait`).

**This PC (Windows Task Scheduler)**: `.\deploy\register_windows_task.ps1` (daily at 19:00, uses `..\.venv`).

## Useful flags

```
--date 2026-12-09      a specific day          --dry-run           print the plan, run nothing
--resume               skip steps already OK   --from-step NAME    start at a step
--only NAME [NAME..]   only these steps        --force             run even on a holiday
--local                local storage this run
```

## Known limits

* `nse_scraper` runs headless Chromium. NSE may block cloud IP ranges. The step is optional, so the run continues
  from bhavcopy, but the gainers/most-active lists and corporate filings would be missing. Check
  `market_data/<date>/manifest.csv` after the first cloud runs. If NSE blocks it, run the scraper from this PC
  (Task Scheduler) with `storage.mode: gcs`.

## Stage 1: scoring equation -> Top 15 (`steps/stage1_equation.py`)

Implements critic_readme.md section 3 with fixed rules (a rerun on the same inputs gives byte-identical output).
All weights, gates and penalties are in `config/selection.yaml`. Runs as the last pipeline step (`stage1_equation`).

Outputs in `market_data/<date>/`:
- `stage1_top15.csv` – the selection in the `selection` format of `stock_selection.py` (slot, symbol, sector, source=EQUATION, model_rank, S_final, Q, V, G, T, N, C, R, thesis)
- `stage1_pool.csv` – stocks that passed the gates but were not picked (Stage 2 input)
- `stage1_scores.csv` – every stock with gate reasons, pillar sub-scores and raw inputs
- `stage1_data_gaps.csv` – which inputs were missing or partial

Explain one stock: `python ../steps/stage1_equation.py --date 2026-12-09 --config ../config/selection.yaml --ranking-config ../config/ranking.yaml --explain TECHM` (run from `data/`).

Surveillance: the `nse_scraper` step (page `surveillance` in `config/scraper.yaml`) saves NSE's current ASM long/short-term
and GSM lists plus 90 days of price-band changes to `market_data/<date>/surveillance/` every run. Stage 1 fails any stock on
ASM/GSM; if the day's files are missing it uses the newest folder up to 5 days old (STALE), else the gate is NOT CHECKED.
Price-band cuts of the last 30 days are listed in `band_cuts_recent` (information only).
Fetch on its own: `python ../steps/nse_scraper.py --config ../config/scraper.yaml --only surveillance --headless` (from `data/`).

Known gaps: bank GNPA/NNPA/NIM are not in Tapetide (banks use ROE 3y, ROCE 3y, ROA, promoter, pledge); news materiality comes from
tags; the "promoter selling" penalty uses net bulk/block selling because the deal files carry no promoter flag.

## Market regime and macro fit (FII/DII + world indices)

**Data.** `nse_scraper` page `fii_dii` saves NSE's FII/FPI and DII cash-market flows for the latest session to
`market_data/<date>/flows/fii_dii.csv` (provisional, Rs crore). `global_indices` saves US, Europe, Asia and GIFT Nifty
indices (day, week and month % change) from moneycontrol's feed to `market_data/<date>/global/global_indices.csv`.

**Regime (`steps/macro_regime.py`, `config/global.yaml`).** Each sub-score is 0-100, with 50 = neutral:
* breadth: % above the 50/200-day average, advance/decline, and the equal-weight index vs its 50-day average (from history_metrics)
* flows: FII 5- and 20-session net, DII 5-session net. Fixed crore bands until there are 20 sessions, then z-scores.
  With fewer than 3 sessions of history this part is neutral. NSE gives one day at a time, so history builds up in
  `market_context/fii_dii_history.csv`. To backfill, use `--import-fii-csv FILE` (a date column plus FII and DII net columns).
* global: weighted day and week change of the US and Asian indices

`M = 0.45 breadth + 0.30 flows + 0.25 global` (a missing part counts as 50). M >= 60 is risk_on and M <= 40 is risk_off.
The *effective* regime switches only after 2 sessions in a row with the same raw label. Output:
`market_data/<date>/market_regime_today.json`; history: `market_context/regime_history.csv`. To test, set `regime.force`.

**In the equation (`config/selection.yaml`).**
* `regime.weights`: the pillar weights for each effective regime (critic_readme 3.9 plus X).
* **X, macro fit (per stock)**: market-wide numbers are the same for every stock, so X measures how each stock fits
  them. `beta_fit` (high beta scores well in risk-on, low beta in risk-off), `global_link` (the sector's
  world indices, `macro_fit.global_link.sector_map`), and `inst_flow` (the stock's FII/DII holding change last quarter,
  tilted toward the side that is buying the market now).
* Risk rule `high_beta`: +5 points for beta >= 1.2 in risk_off.

## Top 15 vs. Fresh list

The Top 15 is meant to be stable: most of the score comes from quarterly results, and the buffer rule keeps holdings
in the list. `stage1_top15.csv` shows `days_in_top15` for each stock. `stage1_fresh.csv` lists up to 5 gate-passing
stocks **outside** the Top 15 (rank <= 40) whose S_final rose most over the last 5 sessions. A stock shown in the last 3
Fresh lists is skipped. Until there are 2 earlier score files, it falls back to the best T + N.
Settings are in `selection.yaml` -> `fresh`.

## Trade-plan agent: Entry / SL / T1 / T2 (`steps/trade_plan.py`)

Runs after Stage 1 for every stock in `stage1_top15.csv` and `stage1_fresh.csv`. Settings: `config/trade_plan.yaml`.
The engine (`steps/trade_engine.py`) is ported from `ml_factor/trade_levels.py`. It uses bhavcopy bars (3 years, split/bonus adjusted, all stocks, no API calls).

**Outputs**
- `market_data/<date>/trade_plan.csv`: one row per stock.
- `market_data/<date>/trade_plan.md`: the same, readable. It also shows the world indices, GIFT Nifty, the regime and the market light.
- `market_data/trade_model/trade_journal.csv`: every plan, with its full context (Stage-1 pillars, regime, world indices, GIFT, size). This is the dataset for the ML model later.

**How a plan is chosen.** The stock's own daily moves are bootstrapped into 3,000 paths of 25 days, with a drift from the factors.
Every candidate entry (market, pullback limit, breakout buy-stop), SL, T1 and T2 is played on those paths. The plan with the best risk-adjusted expectancy wins, subject to these rules:
- **T1 is easy:** calibrated P(T1 before SL) ≥ `min_p_t1` (starts at 0.70), and T1 is at least 0.35R and 1% above entry.
- **At T1, sell half.** The stop on the rest then follows the after-T1 rule:
  - `breakeven`: stop moves to entry
  - `t1`: stop moves to T1
  - `trail`: stop trails 2 ATR below the highest high, never below entry
  - `auto` (default): whichever rule the backtest and live outcomes show earns the most R per trade
- The rest exits at T2, at that stop, or after 20 sessions.
- `exp_days_t1` / `p75_days_t1` give the expected number of sessions from fill to T1.

**Global verdict** (`macro:` in the config). The market light comes from `market_regime_today.json`:
- GREEN when M ≥ 60 (or the regime is risk_on), RED when M ≤ 40 (or the regime is risk_off), otherwise AMBER.
- Size multiplier: GREEN 1.0, AMBER 0.75, RED 0.5.
- On a RED day, high-beta stocks (β ≥ 1.2) get a further ×0.5.
- A weak linked world index for the stock's sector (`x_global_link` < 35) gets a further ×0.75.

GIFT Nifty adjusts market orders:
- at or below −0.75%: wait 15 minutes, then a limit at entry;
- at or above +0.75%: don't chase above `max_buy`.

Verdicts:
- TAKE / TAKE_REDUCED: trade at full or reduced size.
- WAIT: RED day, very weak world markets, market order. Re-check tomorrow.
- WATCH: the plan is weak.
- SKIP: no plan passes the rules, or the size is too small after the macro cut.

**Learning loop** (`steps/trade_feedback.py`, run by `trade_plan` before each plan):
1. Replay every journal plan on the bars that came after it, with all three after-T1 rules. This gives the fill, T1, SL, T2, R, days to T1 and MFE/MAE.
   The fill day counts: a stop or T1 hit after the fill on that day is used, and a limit or market order that opens at or below its stop is cancelled.
   After a change to these rules, rerun `trade_feedback.py seed`: rows already in `trade_backtest.csv` keep the old scoring.
2. Refit the volatility multiplier, the drift coefficients and the Platt calibration of P(T1).
3. Set `min_p_t1` to the **smallest threshold whose plans really reached T1 ≥ 70%** of the time.
4. Pick the after-T1 rule.

Live outcomes count 3× a backtest plan. The report is in `trade_model/feedback_report.md`.

First time, and every few weeks, seed it from a 3-year backtest of the Stage-1 universe (about 20 minutes). Run from `data/`:

```powershell
..\..\.venv\Scripts\python.exe ..\steps\trade_feedback.py seed --config ..\config\trade_plan.yaml --technical-config .pipeline\config\technical.yaml --date 2026-12-11
```

To see why a stock got its plan: `..\..\.venv\Scripts\python.exe ..\steps\trade_plan.py --date 2026-12-11 --config ..\config\trade_plan.yaml --technical-config .pipeline\config\technical.yaml --explain NH --no-journal --skip-feedback`

**Limits.**
- Backtest rows have no fundamental, news or red-flag history, so those coefficients learn only from live outcomes.
- The backtest universe is today's Stage-1 list, which brings survivorship bias.
- Independent daily resampling ignores multi-day momentum.
- Model output for research, not investment advice.

### Learning from paper trades (tradelog + OpenAlgo)

tradelog paper-trades the TAKE / TAKE_REDUCED rows in OpenAlgo's sandbox. Each day after the close, its
`paper_outcomes.csv` is copied to `market_data/trade_model/paper_outcomes.csv`, and the next run uses it:
- **Real outcomes replace the replay.** In `resolve`, a paper-traded watchlist plan (matched on run date and
  symbol) takes its real intraday outcome instead of the daily-bar replay: T1/SL, which came first, R, and
  sessions to T1. These rows are reported as source `paper` and weighted `feedback.live_weight`.
- **P(T1) per market regime.** `calibrate` fits a Platt calibration per regime (risk_on / neutral / risk_off),
  shrunk toward the global fit by `feedback.regime_shrink`. A regime needs `regime_min_samples` filled plans
  before it gets its own fit. The fits are written as `platt_t1_by_regime`, and `trade_plan` uses today's
  regime's fit when one exists. `feedback_report.md` adds a table of T1 rate by regime and by M band.
- **External calls are reported separately.** Other brokers' calls that were paper-traded are listed per source,
  with real T1 rate and R, plus the model's own P(T1) at their levels. They train the model only if
  `feedback.use_external_outcomes: true`.

`tools/trading_day.py --market-data DIR [--date D] [--previous]` (stdlib only) is the VM's holiday gate:
exit 0 means a trading day. With `--previous` it prints the trading day before D, which the 07:00 pipeline run uses.

## IPO step (`steps/ipo_recommend.py`)

The last step. It works on the IPOs that are open or upcoming **today**, not on the run date, and writes
`market_data/ipo/<today>/ipo_recommendation.md` and `market_data/ipo/recommendation.json`. On the VM it runs again at
14:15 (`stack-ipo.timer`), and tradelog then sends a Telegram message for the IPOs that close that day.

Run it alone: `python run_pipeline.py --local --only ipo --skip-bootstrap --force`

It also writes `market_data/ipo/listings.json` (listing price and first-day close), which fills tradelog's IPO tab.

**The verdict** is about the listing day only.

| GMP % of issue price | QIB strong | QIB moderate | QIB weak | QIB not final yet |
|---|---|---|---|---|
| 20% or more, mainboard | APPLY | CONSIDER | CONSIDER | APPLY |
| 20% or more, SME | APPLY | – | APPLY | APPLY |
| 10–20% | APPLY | CONSIDER | CONSIDER | CONSIDER |
| under 10% | SKIP | SKIP | SKIP | SKIP |
| missing, or older than 36 h | APPLY | CONSIDER | SKIP | WAIT |

QIB is strong from 20x (mainboard) or 100x (SME) and moderate from 5x (mainboard only). A strong figure counts at once,
a low one only from 14:00 on the closing day, because QIBs bid late. The bands come from 343 listings of 2026 and held in
both halves of the year, but they were chosen on the data they are judged on. The report recomputes the hit rates.

**Shown, not part of the verdict:** NII and retail subscription, issue size, OFS, anchor, promoter holding, and a
fundamentals grade from the last full year: ROE and ROCE of 15% or more, debt/equity of 1 or less, revenue and profit
growth of 10% or more. These limits are conventional, not tested against listing gains.

**Sources.** InvestorGain (GMP), IPOJi (subscription), Chittorgarh (fundamentals), NSE (calendar). Since SEBI's advisory
of 23 Nov 2026 InvestorGain displays only a fire rating, but its page data still has the GMP %. If that goes, the rating
is used; if both go, QIB alone decides.

**When a site refuses us**
* A bot check is never worked around. The site is left alone for 6 hours and the last good data is used and labelled.
* GMP older than 36 hours is ignored, and running subscription figures are never reused from an earlier run.
* NSE refuses cloud addresses, and the others may too. `deploy/pc/nse-pages-upload.ps1` uploads the PC's copy of the IPO
  data every evening, so the VM has GMP and fundamentals to fall back on. QIB on the last day must come from IPOJi live.
* Exit code 2 = a site was unavailable (the pipeline logs it as an optional-step failure and continues).
