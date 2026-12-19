# CPR + Markov + RL: findings and stop-or-continue recommendation

Companion to `CPR_Markov_RL_Recommendation_eng.md`. Written 19-Dec-2026 after spec phases 1–3 plus two extra tests.
Code and reports: `cpr_markov_rl_pipeline/` (`cprml/` package, reports in `data/model/reports/`).

## Recommendation

**Stop the CPR + Markov + RL build as specified. Do not build phase 4 (bandit, Q-learning).**

On ten years of Nifty 500 data, after realistic costs, CPR levels gave no usable edge in any form tested:
- as trade rules;
- filtered by probability tables, regimes and market mood;
- under about 150 entry, stop, target and timeframe designs;
- as a monthly stock ranking.

Phase 4 learns from the same inputs, so it can only learn to trade less. The Y10 holdout has since been spent on Variant B (see the update below), so a new hypothesis needs fresh data from 19-Dec-2026 onward to get a clean test.

## Update, 19-Dec-2026: the Y10 holdout has been spent

At your request, Variant B (weekly) was run once on Y10, against the recommendation above.
- **Settings:** chosen on Y9 only, training on Y4–Y8. The best Y9 Sharpe was still negative (−0.85).
- **Data:** prices refreshed to 18-Dec-2026, and the HMM refitted.
- **Y10 is locked:** `data/model/HOLDOUT_USED.json`.

The full report is `data/model/reports/holdout_y10_weekly.md`.

| | Trades | R per trade after costs | Return | Max drawdown | Percentile vs random |
|---|---|---|---|---|---|
| B | 3 | −0.15 | −0.08% | −0.7% | 65 |
| A | 194 | −0.41 | −23.5% | −24.0% | – |

**B "beats" A only by hardly trading.** Three trades say nothing about skill. A's Y10 was its worst year, which confirms the phases 1–3 result.

**B is not accepted.** Gate checks failed:
- Deflated Sharpe 0.43;
- stocks won 50% of 2;
- random percentile 65.

Phase 2 had already failed on the fold test years. No clean year is left for testing any variant of this strategy.

## What was tested

Common setup:
- **Universe:** point-in-time Nifty 500. Long only.
- **Prices:** end-of-day, adjusted.
- **Costs:** intraday and delivery cost tables with slippage. When a stop and a target fall in the same bar, the stop is assumed to come first.
- **Walk-forward folds:** train Y1–5, validate Y6, test Y7, then rolled forward to test Y8 and Y9. Settings were chosen on validation years only.
- **Y10** (19-Dec-2025 to 18-Dec-2026) was not read during phases 1–3 or the extra tests. It was later run once for Variant B (see the update above).

**Acceptance gate:** a new variant must pass every check that applies:
- the bootstrap interval of its daily return gain is above 0;
- the Deflated Sharpe is at least 0.95;
- it wins all test years;
- it beats the simpler variant on at least 60% of stocks;
- its drawdown is no more than 20% worse;
- it still wins at 1.5× costs;
- it beats 95% of random-entry runs.

| Step | What it adds | Result |
|---|---|---|
| Phase 1, daily CPR | Plain CPR rules (Variant A): buy at TC, stop below BC, target R1, 1-day hold | Loses 0.43–0.57R a trade every year, about −50% a year. Worse than random entries (percentiles 0.1–6). |
| Phase 1, weekly CPR | The same rules, orders live all week, 5-day hold | Negative in all 9 years, −78% over Y1–Y9. Loses 0.06R per trade before costs and 0.19R after; 60% of trades hit the stop. No better than random. |
| Phase 2 (B) | HMM market regime and Markov hit-rate tables, by state × regime × R:R band | The probabilities are accurate (P(T1) within about 0.01 in every cell), but all 18 state × regime cells lose after costs (−0.07 to −0.32R). Ranking by expected R has no link to results. Gate: 3 of 7 checks pass; B looks better only because it trades less (16–113 trades a year). |
| Phase 3 (B+G) | Mood score (S&P 500, Brent, USD/INR, VIX, FII flow, breadth) and event rules (results, RBI/Budget/FOMC, high VIX) | Mood separates outcomes before costs: risk-on +0.06R, risk-off −0.16R. But no mood class is positive after costs. Event rules make no difference. Gate vs B: 2 of 7 checks pass. |
| Entry research (Y1–Y6 only) | Entry at TC, at the open, or on a breakout; ATR or BC stops; R1/R2/no target; weekly and monthly | Weekly: about 0 before costs everywhere, so costs make every design a loser. Monthly: positive in Y1–Y5, but buying the same stocks at the open with no CPR entry does just as well. Every design turns negative in Y6. |
| Monthly stock ranking | Top 20 Nifty 500 stocks by CPR state, judged against the equal-weight universe | CPR model: +0.06% a month over the universe (t 0.17) across 36 test months. Momentum alone: +0.12% (t 0.16). No CPR feature keeps its in-sample sign out of sample. |

## Why it fails

1. **The trades lose before costs.** TC entries with stops near BC have a T1 hit rate of about 27% at an average R:R of about 2. That is roughly break-even before costs.
2. **Costs are large relative to the risk taken.** Weekly delivery costs about 0.3% a round trip, which is 0.13R at a 2.2% stop. Wider stops reduce costs per R, but the gross return stays at about 0.
3. **Filters can't create an edge.** Regimes, Markov tables, mood and events all pick subsets of the same losing entries. The best subsets reach only about 0 after costs.
4. **What looked like edge was the market.** Monthly long-only results moved with the market: positive in the rising years Y1–Y5, negative in Y6. Variant A's filter (higher or inside CPR, narrow, close above TC) behaves like a high-beta momentum tilt.

## Caveats

- **End-of-day data only.** With daily CPR, 15% of fills had the stop and T1 inside the same bar, and these were scored as stop-outs. Even if every one of them were a win, daily Variant A would net only +0.06R. Minute data is unlikely to change the conclusion.
- **Long only, Nifty 500 only, one cost model.** Brokerage, STT and slippage rates should be rechecked against a live broker before anything is used.
- **The fold test years have been seen.** Diagnostics in phases 2–3 used Y1–Y9, so Y7–Y9 are no longer clean, and Y10 is now spent. This weakens the results that looked positive; it does not weaken the negative ones.
- **News (DR-12) was never tested.** No archive exists. A news layer would be another filter on the same entries.

## If work continues

Each option is a new hypothesis. Write it down before testing and run it on the folds. Then judge it on data from 19-Dec-2026 onward, collected forward, since no clean past year is left.
- **Momentum ranking with low turnover.** 12-1 month momentum was the only feature whose sign held in both periods (rank correlation with next-month return 0.05, then 0.03). The existing `watchlist_pipeline` momentum ranking is the natural place for it. Judge it against the equal-weight universe, not against cash.
- **CPR as a secondary feature only.** For example, avoid buying stocks far above their weekly TC (distance to TC was weakly negative in both periods). Test it only as an addition to a ranking that already works.
- **Not recommended:** bandit or Q-learning on the current entries, more mood signals, or the news layer on the current entries.

## Reports

All in `cpr_markov_rl_pipeline/data/model/reports/`:
- `phase1_variant_a_daily.*`, `phase1_variant_a_weekly.*`
- `phase2_variant_b_weekly.*`
- `phase3_variant_bg_weekly.*`
- `entry_research.md` / `.csv`
- `ranking_monthly.md` / `.xlsx`
