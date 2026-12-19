# Requirements Specification
## CPR + Markov + Reinforcement Learning Stock Recommendation System (with Market Awareness)

| Item | Detail |
| --- | --- |
| Document version | 1.0 (Draft) |
| Date | 18 December 2026 |
| Market | NSE India, Cash / Equity segment (EQ series) |
| Primary input | NSE Bhavcopy (10 years) + user-supplied stock list |
| Output | Ranked daily trade recommendations with Entry, Stop Loss (SL), Target 1 (T1), Target 2 (T2) |

> **Disclaimer:** This system is for research and education only. It is not SEBI-registered investment advice. Past patterns do not guarantee future results.

---

## 1. Purpose

Build a system that:

1. **Selects stocks** from a user-supplied list that have high-quality setups.
2. **Calculates trade levels** (Entry, SL, T1, T2) using Central Pivot Range (CPR) techniques.
3. **Estimates the probability** of each level being reached, using Markov models trained on 10 years of history.
4. **Adapts to market conditions** using regime detection (HMM), global market data and news.
5. **Improves over time** using reinforcement learning (contextual bandit for entries, Q-learning for exits).
6. **Proves its value** with a strict walk-forward validation framework before any learning component is trusted.

---

## 2. Scope

### 2.1 In scope
- Ingesting and cleaning NSE bhavcopy files (old format and the newer UDiFF format)
- CPR calculation (daily, weekly, monthly)
- HMM regime detection
- Markov transition matrices and hit-rate tables
- Global market data and news integration
- Contextual bandit (entry selection) and Q-learning (exit management)
- Backtesting with realistic Indian transaction costs
- Walk-forward validation and statistical acceptance testing
- Daily recommendation report (Excel) and performance reports

### 2.2 Out of scope (v1)
- Automatic order placement or broker integration
- Intraday tick or minute-level data
- Futures & Options (F&O)
- Portfolio optimisation beyond fixed risk-per-trade position sizing

---

## 3. Glossary

| Term | Meaning |
| --- | --- |
| **CPR** | Central Pivot Range: a zone made of TC, Pivot and BC, calculated from the previous period's High, Low and Close |
| **TC / BC** | Top Central / Bottom Central levels of the CPR |
| **R1, R2 / S1, S2** | Resistance and support levels derived from the pivot |
| **Narrow / Wide CPR** | Small CPR width usually suggests a trending move; large width suggests a sideways move |
| **Virgin CPR** | A CPR zone that price never touched during its period |
| **Regime** | Market mood: Trending Up, Trending Down or Sideways |
| **HMM** | Hidden Markov Model: learns hidden regimes from data |
| **Markov transition matrix** | Table of probabilities of moving from one state today to another state tomorrow |
| **Contextual bandit** | A learning method that picks the best action for the current situation, based on past rewards |
| **Q-learning** | A reinforcement learning method that learns the value of actions over a sequence of steps (used for exits) |
| **R (R-multiple)** | Profit or loss expressed as a multiple of the initial risk (Entry − SL) |
| **Walk-forward test** | Train on past years, test on the following unseen year, then roll forward |
| **Look-ahead bias** | Using information in a backtest that would not have been available at that time |
| **Breadth** | Share of stocks rising vs falling, or above vs below their CPR |

---

## 4. System Overview

```mermaid
flowchart TD
    A[Bhavcopy + Stock List] --> B[Data Cleaning & Corporate Action Adjustment]
    G[Global Market Data] --> M[Market Mood Layer]
    N[News + Event Calendar] --> S[News Sentiment & Event Layer]
    B --> C[CPR Feature Engine]
    B --> M
    C --> H[HMM Regime Detector]
    M --> H
    H --> K[Markov Transition & Hit-Rate Tables]
    C --> K
    K --> E[Contextual Bandit - Entry Choice]
    M --> E
    S --> E
    E --> L[Trade Level Engine: Entry / SL / T1 / T2]
    L --> R[Risk & Event Rules]
    S --> R
    R --> Q[Q-learning - Exit Management]
    Q --> O[Ranked Recommendations - Excel]
    O --> F[Trade Outcome Logger]
    F -->|feedback| K
    F -->|feedback| E
    F -->|feedback| Q
```

---

## 5. Data Requirements

| ID | Data | Frequency | History needed | Source | Mandatory |
| --- | --- | --- | --- | --- | --- |
| DR-01 | NSE Equity Bhavcopy (OHLC, volume, series) | Daily | 10 years | User / NSE archives | Yes |
| DR-02 | Stock list (symbols) | On change | n/a | User | Yes |
| DR-03 | Corporate actions (splits, bonuses, rights, symbol changes) | Event | 10 years | NSE | Yes |
| DR-04 | Delisted / renamed symbols list (to avoid survivorship bias) | Event | 10 years | NSE | Should |
| DR-05 | Nifty 50 and sector indices | Daily | 10 years | NSE / Yahoo Finance | Yes |
| DR-06 | India VIX | Daily | 10 years | NSE / Yahoo Finance | Yes |
| DR-07 | US indices (S&P 500, Nasdaq) | Daily | 10 years | Yahoo Finance | Should |
| DR-08 | Asian indices (Nikkei 225, Hang Seng) | Daily | 10 years | Yahoo Finance | Should |
| DR-09 | Crude oil (Brent), USD/INR, Dollar Index, US 10Y yield | Daily | 10 years | Yahoo Finance | Should |
| DR-10 | FII / DII net flows | Daily | As available | NSE | Should |
| DR-11 | GIFT Nifty (pre-open indication) | Daily (morning) | As available | NSE IX | Could |
| DR-12 | Stock and market news headlines with timestamps | Continuous | 3–5 years (minimum) | NSE announcements, RSS, GDELT, or paid feed | Should |
| DR-13 | Event calendar (results dates, RBI policy, Union Budget, US Fed) | Event | 10 years | NSE / RBI / public calendars | Yes |

### 5.1 Data quality rules

| ID | Rule |
| --- | --- |
| DQ-01 | Support both the old bhavcopy column layout and the newer UDiFF layout, and map both to one standard schema |
| DQ-02 | Keep only the EQ series (configurable) |
| DQ-03 | Adjust historical prices for splits and bonuses before any calculation |
| DQ-04 | Flag single-day price gaps above a threshold (default 20%) that have no matching corporate action, for manual review |
| DQ-05 | Handle missing days (holidays, suspensions) without filling forward prices into trade simulations |
| DQ-06 | Store all timestamps in IST, and record the time each piece of information became available |

---

## 6. Functional Requirements

Priority key: **M** = Must, **S** = Should, **C** = Could

### 6.1 Data ingestion (FR-DAT)

| ID | Requirement | Priority |
| --- | --- | --- |
| FR-DAT-01 | Read daily bhavcopy files (single-day files or a merged file) in CSV or ZIP form | M |
| FR-DAT-02 | Normalise to the standard schema: Date, Symbol, Series, Open, High, Low, Close, PrevClose, Volume, Turnover | M |
| FR-DAT-03 | Apply corporate-action adjustment (DQ-03) | M |
| FR-DAT-04 | Build daily, weekly and monthly OHLC bars from the daily data | M |
| FR-DAT-05 | Support incremental daily updates without reprocessing all history | S |

### 6.2 CPR feature engine (FR-CPR)

| ID | Requirement | Priority |
| --- | --- | --- |
| FR-CPR-01 | Calculate Pivot, BC, TC, R1, R2, S1, S2 from the **previous** period only (formulas in Appendix A) | M |
| FR-CPR-02 | Support daily, weekly and monthly CPR (configurable timeframe) | M |
| FR-CPR-03 | Calculate CPR width % and classify it as Narrow, Normal or Wide, using percentiles of that stock's own history | M |
| FR-CPR-04 | Classify the CPR relationship with the previous CPR: Higher, Lower, Overlapping, Inside, Outside | M |
| FR-CPR-05 | Flag Virgin CPRs and track untouched virgin CPR levels as future support or resistance | S |
| FR-CPR-06 | Record price position: Above TC, Inside CPR, Below BC | M |

### 6.3 Regime detection (FR-REG)

| ID | Requirement | Priority |
| --- | --- | --- |
| FR-REG-01 | Fit a Hidden Markov Model with 3 regimes (Trending Up, Trending Down, Sideways) | M |
| FR-REG-02 | Inputs: stock returns, volatility, CPR features, plus market-level inputs from FR-MKT (VIX, breadth, global mood) | M |
| FR-REG-03 | Use **forward-filtered** regime probabilities only (no Viterbi or smoothed probabilities on test data) | M |
| FR-REG-04 | Retrain on a rolling window at a configurable frequency (default: quarterly) | M |
| FR-REG-05 | Map HMM states to readable labels consistently after each retrain (for example by average return and volatility) | M |
| FR-REG-06 | Support pooled models (all stocks) and grouped models (by sector or volatility band) | S |

### 6.4 Markov probability layer (FR-MKV)

| ID | Requirement | Priority |
| --- | --- | --- |
| FR-MKV-01 | Define discrete states from CPR position × CPR width (default about 6 states) | M |
| FR-MKV-02 | Build a transition matrix for **each regime** | M |
| FR-MKV-03 | Use exponentially decaying counts so recent data carries more weight (configurable half-life) | M |
| FR-MKV-04 | Use a smoothing prior so rare states do not produce extreme probabilities | M |
| FR-MKV-05 | Build hit-rate tables per state and regime: P(T1 before SL), P(T2 before SL), P(SL first) | M |
| FR-MKV-06 | Pool data across stocks when a single stock has too few observations in a state (minimum sample size configurable) | M |
| FR-MKV-07 | Update counts only with trades and days that are fully closed before the decision date | M |

### 6.5 Market awareness: global data (FR-MKT)

| ID | Requirement | Priority |
| --- | --- | --- |
| FR-MKT-01 | Collect the daily data in DR-05 to DR-11 | S |
| FR-MKT-02 | Calculate market breadth from the bhavcopy: % advancing, % above TC, % below BC | M |
| FR-MKT-03 | Calculate a **Market Mood Score** from signals scored +1 / 0 / −1 (S&P 500, crude, USD/INR, India VIX, FII flow, breadth) | S |
| FR-MKT-04 | Classify the mood as Risk-on (score ≥ +3), Neutral, or Risk-off (score ≤ −3). Thresholds configurable. | S |
| FR-MKT-05 | Align time zones: overseas data dated day D must only be used for Indian trading day D+1 or later, depending on its close time in IST | M |
| FR-MKT-06 | Allow the learning layers to learn the weight of each mood signal, replacing equal weights | C |

### 6.6 Market awareness: news and events (FR-NEWS / FR-EVT)

| ID | Requirement | Priority |
| --- | --- | --- |
| FR-NEWS-01 | Ingest headlines with publication timestamps | S |
| FR-NEWS-02 | Map each headline to a stock symbol, a sector, or the whole market | S |
| FR-NEWS-03 | Score sentiment from −1 to +1 using a finance sentiment model (for example FinBERT) or an LLM | S |
| FR-NEWS-04 | Classify event type: Results, Order win / Upgrade, Regulatory action, Promoter pledge, Block / Bulk deal, Macro policy | S |
| FR-NEWS-05 | Apply time decay to news impact (configurable half-life, default 2 trading days) | S |
| FR-NEWS-06 | News published after market close (3:30 PM IST) applies from the next trading day only | M |
| FR-NEWS-07 | Remove duplicate headlines about the same story | S |
| FR-EVT-01 | No new trade in a stock when its results are due the next trading day | M |
| FR-EVT-02 | Reduce position size (default 50%) or skip on RBI policy, Union Budget and US Fed decision days | M |
| FR-EVT-03 | When India VIX is above a configurable level, reduce size or widen SL | M |
| FR-EVT-04 | Cancel a recommendation when the expected opening gap (GIFT Nifty or pre-open) moves price past T1 or SL | S |
| FR-EVT-05 | Block buy signals when a stock has strongly negative news of the Regulatory action or Promoter pledge type | S |

### 6.7 Entry selection: contextual bandit (FR-ENT)

| ID | Requirement | Priority |
| --- | --- | --- |
| FR-ENT-01 | Actions: {Skip, Buy at TC, Buy on breakout above previous high, Short below BC} | M |
| FR-ENT-02 | Context: CPR state, regime, Markov probabilities, mood score, news score, sector trend | M |
| FR-ENT-03 | Reward: R-multiple of the closed trade **after costs** | M |
| FR-ENT-04 | Exploration settings must be configurable and turned off for live recommendations (exploration in backtest and paper trading only) | M |
| FR-ENT-05 | Support long-only mode (Short action disabled) | M |

### 6.8 Trade level engine (FR-LVL)

| ID | Requirement | Priority |
| --- | --- | --- |
| FR-LVL-01 | Long: Entry at or above TC (or breakout level), SL below BC with a buffer, or ATR-based SL, whichever is tighter (configurable), T1 = R1, T2 = R2 | M |
| FR-LVL-02 | Short: mirror of FR-LVL-01 using BC, TC, S1, S2 | M |
| FR-LVL-03 | Calculate risk-to-reward for T1 and T2 | M |
| FR-LVL-04 | Reject trades below the minimum risk-to-reward (default 1:1.5 to T1) | M |
| FR-LVL-05 | Attach P(T1 before SL) and P(T2 before SL) from FR-MKV-05 to every recommendation | M |
| FR-LVL-06 | Calculate position size from fixed risk per trade (default 1% of capital = 1R) | M |

### 6.9 Exit management: Q-learning (FR-EXT)

| ID | Requirement | Priority |
| --- | --- | --- |
| FR-EXT-01 | Actions after the trade is open: {Exit at T1, Hold for T2, Trail SL} | M |
| FR-EXT-02 | State: regime, mood score, distance to T1 / T2 / SL, days in trade, VIX band | M |
| FR-EXT-03 | Keep the state space small (target: under 50 states) to avoid overfitting | M |
| FR-EXT-04 | Maximum holding period configurable (default: 1 day for daily CPR, 5 for weekly, 20 for monthly) | M |

### 6.10 Scoring and ranking (FR-RANK)

| ID | Requirement | Priority |
| --- | --- | --- |
| FR-RANK-01 | Expected value per trade = P(T1) × reward(T1) − P(SL) × risk, after costs | M |
| FR-RANK-02 | Final score combines expected value, CPR quality, regime support, mood score and news score | M |
| FR-RANK-03 | Output the top N recommendations per day (default N = 5); "no trade" is a valid output | M |
| FR-RANK-04 | Limit the number of recommendations from one sector (default maximum 2) | S |

### 6.11 Transaction cost model (FR-COST)

| ID | Requirement | Priority |
| --- | --- | --- |
| FR-COST-01 | Include brokerage, STT, exchange transaction charges, SEBI fee, stamp duty, GST and slippage | M |
| FR-COST-02 | Separate cost settings for intraday and delivery trades | M |
| FR-COST-03 | All rates held in configuration, since regulatory rates change (current rates must be checked before go-live) | M |
| FR-COST-04 | Support cost stress testing at 1.0×, 1.5× and 2.0× | M |

### 6.12 Backtest engine (FR-BT)

| ID | Requirement | Priority |
| --- | --- | --- |
| FR-BT-01 | Simulate trades using daily OHLC only | M |
| FR-BT-02 | When SL and a target both fall inside the same day's range, assume **SL hit first** (conservative) | M |
| FR-BT-03 | When the day opens beyond SL or target (a gap), fill at the open price | M |
| FR-BT-04 | Produce daily portfolio returns (marked to market) and a trade-level log | M |
| FR-BT-05 | Every run is reproducible: fixed random seeds, data version and config saved with results | M |

---

## 7. Learning and Adaptation Requirements (FR-LRN)

| ID | Requirement | Priority |
| --- | --- | --- |
| FR-LRN-01 | After each trade closes, log state, action, outcome (in R) and costs to the Trade Outcome Logger | M |
| FR-LRN-02 | Update Markov counts daily with decay (FR-MKV-03) | M |
| FR-LRN-03 | Retrain the HMM on a rolling window (FR-REG-04) | M |
| FR-LRN-04 | Update the bandit and the Q-learning agent from closed trades only, with a small learning rate (slow learning) | M |
| FR-LRN-05 | **Monthly check-up:** compare the RL system with the Markov-only system over a rolling window | M |
| FR-LRN-06 | **Automatic fallback:** when the RL system underperforms Markov-only for a configurable period (default: 3 months), switch recommendations to Markov-only and raise an alert | M |
| FR-LRN-07 | Keep versioned snapshots of all models so any past recommendation can be explained and reproduced | M |

---

## 8. Validation Requirements (FR-VAL)

### 8.1 Variant ladder
Every component must prove its value against the simpler version below it.

| Variant | Contents |
| --- | --- |
| R | Random entries with the same SL / T1 / T2 rules and the same trade count |
| A | Plain CPR rules |
| B | A + HMM regime + Markov filter |
| B+G | B + global market mood |
| B+G+N | B+G + news and event rules |
| C | Best of the above + contextual bandit (entries) |
| D | C + Q-learning (exits) |

### 8.2 Walk-forward folds

| Fold | Train | Validate (tuning) | Test |
| --- | --- | --- | --- |
| 1 | Y1–Y5 | Y6 | Y7 |
| 2 | Y2–Y6 | Y7 | Y8 |
| 3 | Y3–Y7 | Y8 | Y9 |
| Final holdout | Y4–Y8 | Y9 | **Y10, run once only** |

- FR-VAL-01: Leave a gap of at least the maximum holding period (default 10 trading days) between train and test periods. **(M)**
- FR-VAL-02: Settings may only be tuned on validation years. **(M)**
- FR-VAL-03: The final holdout may be run once. Re-tuning after viewing it is not allowed. **(M)**
- FR-VAL-04: News-based variants may be tested on a shorter period if 10 years of news history is not available. Report this clearly. **(M)**

### 8.3 Metrics

| Type | Metric |
| --- | --- |
| Primary (fixed before testing) | Daily portfolio return after costs, compared day by day |
| Secondary | Expected R per trade, profit factor, win rate, maximum drawdown, trade count, % of days in the market, Sharpe ratio |
| Breakdowns | By year, by regime, by stock, by sector, by mood (Risk-on / Neutral / Risk-off) |

### 8.4 Statistical tests

| ID | Test | Purpose |
| --- | --- | --- |
| FR-VAL-05 | Paired block bootstrap on the daily return difference (block length about 20 days, 10,000 resamples) | Is the improvement real, or noise? |
| FR-VAL-06 | Random-entry Monte Carlo (1,000 runs) | Is the edge better than luck? |
| FR-VAL-07 | Deflated Sharpe Ratio, using the Sharpe ratios of all configurations tried | Corrects for testing many settings |
| FR-VAL-08 | Seed stability: 20+ random seeds for RL variants | Results must not depend on one lucky seed |
| FR-VAL-09 | Sample size check: about 900+ paired trades to detect a 0.1R improvement | Ensures enough trades for a reliable result |

### 8.5 Acceptance gate
A more complex variant replaces a simpler one **only if all** of these pass:

| # | Check | Pass level |
| --- | --- | --- |
| 1 | Bootstrap 95% confidence interval of the daily return difference | Above 0 |
| 2 | Deflated Sharpe probability | ≥ 0.95 |
| 3 | Median seed vs simpler variant | Beats it |
| 4 | Test years won | ≥ 3 of 4 |
| 5 | Stocks won | ≥ 60% |
| 6 | Maximum drawdown | No more than 20% worse |
| 7 | At 1.5× costs | Still beats the simpler variant |
| 8 | vs random entries | Above the 95th percentile |
| 9 | Final holdout (Y10) | Beats the simpler variant |

**If any check fails, the simpler variant is kept.**

### 8.6 Leakage checklist (must all be confirmed before results are accepted)
- [ ] CPR uses the previous period only
- [ ] HMM uses forward-filtered probabilities only
- [ ] Markov and RL updates use only trades closed before the decision date
- [ ] Overseas market data is shifted to the correct Indian trading day
- [ ] News is used only from its publication time (after-close news applies the next day)
- [ ] Prices are adjusted for corporate actions
- [ ] Stock list includes delisted and removed stocks for historical periods
- [ ] Settings tuned on validation years only

---

## 9. Output Requirements (FR-OUT)

### 9.1 Daily recommendation file (Excel)

| Column | Description |
| --- | --- |
| Date | Trading date the recommendation applies to |
| Symbol | NSE symbol |
| Sector | Sector name |
| Signal | BUY / SELL / NO TRADE |
| Entry type | At TC / Breakout / Below BC |
| Entry | Entry price |
| SL | Stop loss |
| T1 | Target 1 |
| T2 | Target 2 |
| R:R (T1) / R:R (T2) | Risk-to-reward ratios |
| P(T1) / P(T2) / P(SL) | Historical probabilities |
| Expected value (R) | After costs |
| CPR width % / class | Width and Narrow / Normal / Wide |
| CPR relation | Higher / Lower / Overlapping / Inside / Outside |
| Regime | Trending Up / Trending Down / Sideways |
| Market mood | Risk-on / Neutral / Risk-off (with score) |
| News score | −1 to +1, with the main headline |
| Event flags | Results due, policy day, high VIX |
| Exit plan | Exit at T1 / Hold for T2 / Trail SL |
| Position size | Quantity for the configured risk per trade |
| Model used | Markov-only or RL (after fallback logic) |
| Backtest win % | Historical win rate of this setup |
| Rank | Daily rank |

### 9.2 Reports

| ID | Report | Frequency |
| --- | --- | --- |
| FR-OUT-01 | Daily recommendation file (9.1) | Daily |
| FR-OUT-02 | Morning go / no-go update after the global and pre-open check | Daily |
| FR-OUT-03 | Trade outcome log (all closed trades with R results) | Daily |
| FR-OUT-04 | Monthly check-up report: RL vs Markov, fallback status | Monthly |
| FR-OUT-05 | Validation report: variant ladder table, equity curves, drawdowns, statistical tests, acceptance gate result | On each validation run |

---

## 10. Non-Functional Requirements

| ID | Category | Requirement |
| --- | --- | --- |
| NFR-01 | Correctness | No look-ahead bias (Section 8.6 checklist enforced by automated tests) |
| NFR-02 | Reproducibility | Same data + config + seed always gives the same output |
| NFR-03 | Configurability | All parameters in one config file (YAML); no hard-coded thresholds |
| NFR-04 | Modularity | Each layer (CPR, HMM, Markov, Mood, News, Bandit, Q-learning) can be switched on or off independently |
| NFR-05 | Performance | Evening run for 500 stocks finishes within 15 minutes; full 10-year backtest within 2 hours on a standard workstation |
| NFR-06 | Auditability | Every recommendation stores its inputs, model version and reasons |
| NFR-07 | Logging | Errors, missing data and fallback events are logged and alerted |
| NFR-08 | Testing | Unit tests for CPR formulas, cost model, fill rules and time alignment |
| NFR-09 | Technology | Python 3.10+ (pandas, numpy, scipy, hmmlearn, scikit-learn, openpyxl; transformers for FinBERT if used) |

---

## 11. Default Configuration

| Parameter | Default | Notes |
| --- | --- | --- |
| CPR timeframe | Daily | Options: Daily / Weekly / Monthly |
| Trade direction | Long only | Options: Long only / Long and Short |
| Narrow CPR threshold | Below the stock's 30th percentile of width | Per-stock percentile |
| Wide CPR threshold | Above the stock's 70th percentile of width | Per-stock percentile |
| HMM regimes | 3 | |
| HMM retrain frequency | Quarterly | |
| Markov decay half-life | 250 trading days | About 1 year |
| Minimum observations per state | 30 | Below this, use pooled data |
| Markov probability threshold | 0.60 | |
| Minimum R:R to T1 | 1.5 | |
| Risk per trade | 1% of capital | |
| Top N recommendations | 5 | |
| Maximum per sector | 2 | |
| Mood thresholds | +3 / −3 | Risk-on / Risk-off |
| News decay half-life | 2 trading days | |
| Policy-day size factor | 0.5 | |
| Same-day SL/target rule | SL first | Conservative |
| Bootstrap block length | 20 days | |
| RL seeds | 20 | |
| Fallback trigger | 3 months of underperformance | |

---

## 12. Daily Operating Schedule (IST)

| Time | Step |
| --- | --- |
| After about 6:00 PM | Load bhavcopy, FII/DII and news. Update CPR, Markov counts, outcome log. Build draft recommendation list. |
| About 1:30–2:30 AM | US markets close. Data stored for the morning mood score. |
| 5:30–7:00 AM | Japanese and Hong Kong markets open. Overnight news scored. |
| 8:30–9:08 AM | Calculate final mood score. Check GIFT Nifty and NSE pre-open. Apply event rules. |
| Before 9:15 AM | Publish final go / no-go list (FR-OUT-02). |
| After market close | Log closed trades and update learning layers. |

---

## 13. Risks and Limitations

| Risk | Mitigation |
| --- | --- |
| Overfitting to 10 years of history | Walk-forward folds, acceptance gate, Deflated Sharpe, small state spaces |
| Not enough trades for reliable learning | Pool stocks; group by sector or volatility |
| Market regime change | Decaying counts, rolling HMM retrain, monthly check-up, fallback |
| End-of-day data cannot show the order of intraday moves | Conservative SL-first rule |
| Limited history of time-stamped news | Test news layer on a shorter period; report separately |
| Sentiment model errors | Manual sample checks; event type weighted above tone |
| Sudden news shocks | Event rules; position sizing; system cannot predict news |
| Changes in regulatory costs | Costs held in config; checked before go-live |

---

## 14. Open Questions (to be confirmed by user)

| # | Question | Options |
| --- | --- | --- |
| 1 | Trading style / CPR timeframe | Next-day (daily) / Swing (weekly) / Positional (monthly) |
| 2 | Trade direction | Long only / Long and Short |
| 3 | Stock universe | Number of stocks, and list file |
| 4 | Bhavcopy format | One file per day / merged; old format / UDiFF / both |
| 5 | News source | Free (NSE announcements, RSS, GDELT) / Paid feed |
| 6 | Capital and risk per trade | Amount, and % risk |
| 7 | Minimum risk-to-reward and probability threshold | Confirm defaults or change |
| 8 | Corporate action data | User-provided / sourced from NSE |

---

## 15. Delivery Phases

| Phase | Deliverable | Exit criterion |
| --- | --- | --- |
| 1 | Data ingestion, cleaning, CPR engine, plain CPR backtest (Variant A) | Unit tests pass; Variant A report produced |
| 2 | HMM + Markov layer (Variant B) | B vs A ladder result |
| 3 | Global market mood (B+G) | Acceptance gate result |
| 4 | News + event rules (B+G+N) | Acceptance gate result |
| 5 | Contextual bandit (C) and Q-learning (D) | Acceptance gate result |
| 6 | Daily operation: recommendation file, morning check, monthly check-up, fallback | Successful paper trading for at least 3 months |

---

## Appendix A: Formulas

```
Pivot (P)       = (High + Low + Close) / 3
BC              = (High + Low) / 2
TC              = 2 × P − BC          (if TC < BC, swap them)
R1              = 2 × P − Low
S1              = 2 × P − High
R2              = P + (High − Low)
S2              = P − (High − Low)
CPR width %     = |TC − BC| / P × 100

Risk (1R)       = Entry − SL                 (long)
R:R to T1       = (T1 − Entry) / (Entry − SL)
Expected value  = P(T1) × (T1 − Entry) − P(SL) × (Entry − SL) − Costs
Position size   = (Capital × Risk %) / (Entry − SL)
```

High, Low and Close are from the **previous** period (day, week or month, depending on the CPR timeframe).

## Appendix B: Example Recommendation (illustrative only)

Previous day: High 520, Low 500, Close 511

| Field | Value |
| --- | --- |
| Pivot / BC / TC | 510.33 / 510.00 / 510.67 |
| CPR width | 0.13% (Narrow) |
| Signal | BUY (Entry at TC) |
| Entry | 511.00 |
| SL | 507.00 |
| T1 (R1) | 520.67 (about 2.4R) |
| T2 (R2) | 530.33 (about 4.8R) |
| P(T1) / P(T2) | Calculated from the Markov hit-rate tables |
| Exit plan | Chosen by the Q-learning agent, depending on regime and mood |