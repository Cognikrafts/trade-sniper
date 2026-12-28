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
| 15 | dividend | `dividend_picks.py --date D` (dividend stocks: checks, buy-below price, payout calendar; optional, see the end of this file) |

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

## Dividend step (`steps/dividend_picks.py`)

Finds NSE dividend stocks that can afford what they pay, says what price is reasonable, and shows which months they pay in. The last
step, optional, so the trading steps get their API calls first and a failure never holds back the trade plan. It stops downloading
after 10 minutes (`max_minutes`) and scores what it has. A rule-based screen, not investment advice.

Writes `market_data/<date>/dividend_picks.md` (read this) and `dividend_picks.csv` (every metric). Rules: `config/dividend.yaml`.

Run it alone: `python run_pipeline.py --local --only dividend --skip-bootstrap --force --date D`

**Telegram and the Dividends tab.** `market_data/dividend/recommendation.json` holds the list, the message, and the prices, dividends and
splits of every earlier pick. tradelog sends the message when it is due: the first run of a week, a stock joining the **shortlist**, or a stock of
any list reaching its next part. It then saves the day's picks from both buy lists and follows them in the Dividends tab. The message holds only what is
needed to buy: the shortlist with its part prices, and next parts reached. This step sends nothing itself. `dividend_telegram.txt` is a copy to read.

### How it works

1. **Screen.** About 750 NSE stocks: 5+ unbroken years of dividends and a safe yield of 2% or more. Dividends, splits and bonuses
   come from Tapetide's market-wide list (2018 onward), today's prices from the bhavcopy.
2. **Prices and fundamentals (Tapetide).** Only the stocks that pass: 1 call for 5 years of prices (saved for 45 days, the
   bhavcopy adds the days between) and 5 for the company accounts. Accounts are shared with `watchlist_pipeline` and renewed every 10 trading days: each
   day's run renews the oldest tenth.
3. **Checks.** One failure = REJECT, with the reason: payout, free cash flow, debt, return on capital, profit drop, size.
4. **Score 0-100.** Income 30, safety 25, quality 25, valuation 20.
5. **Price and calendar.** A buy-below price for each stock, and a basket that spreads payouts over the year.

| Signal | Meaning |
|---|---|
| **ACCUMULATE** | BUY ZONE, at most 10% above the lowest close of the last 52 weeks, quality 60+, and 15%+ under its 52-week high. The list that is sent and tracked |
| **STRONG** | BUY ZONE, priority 75+, quality 60+ and 15%+ under its 52-week high, but not near its low. The second list that is sent and tracked |
| BUY ZONE | Passes every check, score 60+, price at or under buy-below, but on neither list: `accumulate_below` is the price that would put it on one |
| NEAR | Same, but up to 10% above buy-below |
| WAIT | Sound, but dearer than that or a lower score |
| CAUTION | Passes, but look first: the dividends paid and the accounts disagree, the dividend is late, price and profit are both falling, or the price is 40%+ under its usual level |
| REJECT | Failed a check |

### Building monthly income

1. Buy only from ACCUMULATE and STRONG, each stock in 3 parts, at the prices of its plan (next section).
2. The planned basket (both lists, priority 60+) takes the highest priorities, at most 12 stocks and 2 per industry, and favours a stock that pays in a month still empty.
3. For each month still without income the report names sound stocks that pay then and their `accumulate_below` price (the first part
   price; with a priority under 75 also at most 10% over the 52-week low), and the REITs / InvITs that pay then.
4. Hold while the stock passes the checks. REJECT or a missed dividend means: look at it again.

### The priority equation

    Priority = Fundamentals^0.60 x FD^0.10 x Valuation^0.15 x Market^0.15          each factor 0-100, at least 10
    Buy now  = ACCUMULATE or STRONG, and price <= next part price, and 30+ days since the last part

| Factor | What it is |
|---|---|
| Fundamentals | Average of the safety and quality parts of the score: payout, cash cover, debt, return on capital, profit growth |
| FD | 10 years of dividends on today's price / 10 years of FD interest, at most 100. Growth as in "Against a fixed deposit"; unknown counts as none |
| Valuation | The valuation part of the score: yield and P/E against the stock's own 5 years |
| Market | The falling-knife check: 100 when the stock's 6-month return is level with the Nifty's or better, 0 when 30 points behind |

75+ is high, 60+ medium, lower is low. Priority orders the lists and picks the basket. It never lets a stock past a failed check: the
signal comes first. Settings: `priority` in `config/dividend.yaml`.

**Income or total gain.** `style: growth`, in use, is the equation above. `style: income` moves 0.20 of weight from Fundamentals to FD (0.40 / 0.30 / 0.15 / 0.15).
`fd_price_growth_pct` is the trade-off of one stock without any forecast: the FD rate less the yield = the price growth a year that makes
the stock equal to the FD, if the dividend only stays level.

**Test** (`tools/dividend_priority_test.py`, 186 payers, quarters 2015-2025). Fundamentals, the largest factor, is **untested**: old accounts are not available.
Top third of each quarter by each version:

| | Dividends, 5 years, per Rs 100 | Total gain, 5 years | Beat an FD over 5 years | Cut 20%+ within a year |
|---|--:|--:|--:|--:|
| FD and valuation only (before) | 32 | 104% | 69% | 31% |
| With Market, style income | 31 | 104% | 72% | **25%** |
| **With Market, style growth (in use)** | 28 | 119% | 73% | 25% |
| Bottom third of style income | 19 | 165% | 73% | 24% |

* **Market** earns its place on dividend safety: the third furthest behind the Nifty cut dividends in 31% of cases, the third level or ahead in
  17%, lower in 10 of 11 years. It did not reduce later price drops or raise returns.
* **No version finds the largest price gains.** Low-yield payers gained more. A "total return" factor (yield + dividend growth) was tested for this,
  did not find higher returns either, and was left out.
* **Near the 52-week low or not** made no reliable difference among good-value stocks 15%+ under their high in the better half: 12-month return
  -1.3 points for the ones not near it (t -0.2, better in 6 of 11 years), 5-year gain +20 (t 0.4). Hence the STRONG list beside ACCUMULATE.
* **The Nifty itself is not a reason to wait.** Stocks 15%+ under their high bought while the Nifty fell returned 49% in 12 months against 9% otherwise,
  but that is only 8 quarters. So Market compares a stock with the Nifty and never punishes a fall of the whole market.
* The first version had the part price as a factor. Stocks deeper under their high cut twice as often (32% against 16%, in all 11 years), so
  the depth of a fall adds no points: it only decides when to buy. Market took over its weight; the weights were not tuned.
* Today's index members only, so all results look better than they were.

### The shortlist

The best of both buy lists, first in the message and in the tab. A stock must pass all of these (`shortlist` in `config/dividend.yaml`):

1. Priority 75+ (`priority.high`).
2. 9+ unbroken years of dividends (the records start in 2018) and a 3-year payout of at most 75% of profit.
3. Dividend not down 20% or more, both over 12 months and against the same number of earlier payments. Ex-dates move: a window can catch
   one payment more or less, which is not a cut.
4. **Core** = the best of each industry, at most 6. **Reserve** = passes too, but its industry already has a core stock, at most 2.

High-priority stocks that fail are named with the reason. The shortlist does not change the buy lists or the income plan. A stock joining it sends a message. These limits are a judgement, chosen while looking at one day's list. Only step 3 could be tested (same tool, top half by growth
style, 131 cases): stocks whose dividend had just fallen returned 2.7 points less in 12 months (t -1.4) and cut again slightly more often
(27% against 23%). The direction fits, but it is not a reliable difference.

### The price plan

* On the day a stock joins a buy list it gets 3 prices: **15%, 25% and 35% under its 52-week high**. If buy-below is under the first one,
  all three move down with it. They stay fixed for a year; only a split or bonus changes them.
* Buy a third when a price is reached, at least 30 days after the part before. No price reached = no purchase; that money stays in cash.
* A stock in CAUTION, REJECT, WAIT or NEAR buys no further part. A demerger stops its plan.
* Plans live in `market_data/dividend/state.json`. The step does not know what you really bought.
* Volume and delivered shares (last 10 sessions against the 120 before) are shown, not used. The study below says why.
* The Nifty line is information too: a falling market needs no extra rule, the lower prices take care of it.

**Study** (`tools/dividend_fall_study.py`, 421 dividend payers, 2021-2026, rules set before the run):

| Stock is down | under 10% | 10-15% | 15-20% | 20-25% | 25-30% | 30-40% | 40%+ |
|---|--:|--:|--:|--:|--:|--:|--:|
| Volume, x usual | 0.97 | 0.80 | 0.77 | 0.75 | 0.75 | 0.77 | 0.81 |
| Delivered shares, x usual | 1.00 | 0.86 | 0.82 | 0.81 | 0.81 | 0.82 | 0.87 |

* Volume does dry up in a fall, most at 20-30% down. The sharp drop itself is busy (1.08x after 15%+ in 10 sessions); the quiet follows.
* Quiet volume is not a dependable buy signal: against heavy volume at the same depth and quarter, 12-month return +0.8 points (t 0.4).
  Against normal volume +5.0 (t 2.6), but better in only 9 of 17 quarters, and the price fell a little further first.

| 918 falls of 15%+, 12 months, idle cash at 6% | Median | Average | Lost money | Worst tenth | Money used |
|---|--:|--:|--:|--:|--:|
| All at once | 18.4% | 38.4% | 32% | -22.7% | 100% |
| 3 monthly parts | 15.5% | 35.9% | 33% | -21.7% | 100% |
| **15 / 25 / 35% steps** | 14.2% | 23.1% | **19%** | **-9.7%** | 60% |
| Wait for quiet volume | 12.3% | 24.7% | 25% | -15.7% | 71% |
| 60% at once, rest in cash | 13.5% | 25.5% | 28% | -11.2% | 60% |

The steps are **protection, not extra return**: most of it comes from holding cash. Steps taken from each stock's own earlier falls did no
better (median 7.8% against 13.8% on the same falls). For a stock found when already 25% down, parts a month apart lost money in 29% of cases, two
parts at once in 31%. Not tested: the quality checks, the buy-below limit and the exact rule for stocks near their low. The payers are
today's, so all results look better than they were, and the falls start in only 13 quarters of a mostly strong market.

### Metrics worth knowing

| Metric | Meaning | Good |
|---|---|---|
| `yield_safe_pct` | Yield on the lower of the last 12 months' dividend and the 3-year median. Specials do not lift it; cuts lower it | 3%+ |
| `payout_3y_pct` | Share of profit paid out | 35-60% |
| `fcf_cover_3y` | Free cash flow / dividends (not for financials) | 1.5+ |
| `dps_cagr_5y_pct` | Yearly growth of the dividend | 8%+ |
| `chowder` | Safe yield + dividend growth | 12+ |
| `buy_below` | Highest price at which both yield and P/E are no dearer than the stock's own 5-year median | price under it |
| `pe_on_5y_avg_eps` | P/E on average profits, so a cyclical at peak profit does not look cheap | under 20 |

### Against a fixed deposit

`fd_income_year` = the first year the dividend on today's price passes the interest of a 7% FD. `fd_total_year` = the year all dividends so
far pass all interest so far, usually much later. Growth is the stock's own 5-year rate, at most 8%; the rate and the cap are in
`config/dividend.yaml` (`fd`). Tax is left out because both are taxed at the same slab rate. No growth on record shows as `-`, a shrinking
dividend as `no`. Information only: it does not change the score or the signal, and it leaves out the share price, where most of the
return came from. The cap is there because fast growth rarely lasts: of 353 cases yielding 1.5-2.5% at the end of 2012-2017, 31% grew their
dividend 15%+ a year over 9 years, 28% matched the FD's income by year 9, and 79% cut by 20%+ at least once (today's survivors only).

### Does the timing work? Tested: no

`tools/dividend_timing_test.py` checks "buy when the yield is above its own 5-year median" using only what was known at each date (215 stocks,
2015-2025, next 12 months including dividends):

* Those stocks returned **10.6 points a year less** than dividend payers under their median, and did better in 2 of 11 years.
* They cut the dividend by 20%+ more often: **30% against 13%**.

**Near the 52-week low** (within 10%, set before the test was run), same data: 4.5 points a year less than other dividend payers, better in
5 of 11 years, t -0.3. Among stocks already cheap on yield: 1.8 points less, better in 4 of 11 years. That is no reliable effect either way.
Dividends were cut a little more often (30% against 23%). So near-the-low is an entry preference here, not an edge, and a stock that is
low because profit is falling goes to CAUTION instead.

**Falling knife** (stocks cheap on yield and near the low, 1,395 stock-months; definitions set before the run):

* Waiting until a stock settles did not reduce the worst drop of the next 6 months (0.1 points, better in 4 of 10 years) and gave lower
  returns in 8 of 10 years, though not by a reliable margin. So there is no such rule.
* Buying while the Nifty fell did better, not worse: median 12-month return 31% against 2%, drop over 20% in 21% against 37% of cases. But
  that is 24 months, mostly before sharp recoveries such as 2020. It is a reason not to stop buying, not a promise.
* 3 monthly parts returned 25.5% against 27.8% for buying at once: the price of the protection.

So a high yield is more often a warning than a bargain, and `buy_below` is a **ceiling against overpaying**, not a signal that the
price is about to rise. The full rule (with the payout, cash and debt checks) could not be tested fairly: the saved statements are
restated and today's survivors are the only stocks we have. The test itself uses today's index members, which also bends it.

### Tapetide calls

| Day | Most calls per run |
|---|---|
| Weekend / NSE holiday | 2,500 |
| Trading day | 800 (leaves 1,700 for the pipeline) |

Never more than the account has left. The first fill is about 570 calls (57 dividend history, 85 prices, 425
fundamentals less what the pipeline already saved), which can take two runs because of the 10-minute cap. After that about 65 a day:
45 to renew the accounts of a tenth of the stocks, 14 for volumes, a few for new dividends. Prices are renewed every 45 days. A run that stops early keeps what it bought.
The token is read from the environment, `.env`, or `Documents\.env.txt` (`token_files` in `config/dividend.yaml`).

### Limits

* A next ex-date in bold is announced. One with `~` is an estimate from the last 3 years; companies move them.
* The dividend list misses about 1 payment in 160. When that alone would drop a stock, the amount comes from the accounts and the note
  says so. Payments the list repeats are counted once.
* After a demerger, old prices are adjusted but old dividends are not, so the stock's usual yield looks higher and buy-below lower.
* Bank bad-loan figures are not in Tapetide: check GNPA / NNPA yourself. REITs and InvITs are listed, not scored.
* Income is shown before tax.
* Yahoo is used only by the by-hand timing and priority tests, which need dividends from before 2018.
