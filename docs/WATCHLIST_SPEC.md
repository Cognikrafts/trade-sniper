# Watchlist interface (stock selection → agent_trader)

The strategy **never picks stocks**. It trades only the stocks listed in the latest accepted
watchlist, following RULEBOOK-IN v1.0 (E1, R1, R9, P14, P15, P26, P28).

## Where to put it

| | |
|---|---|
| Bucket | `gs://trade-sniper-watchlist` (or the `watchlist_bucket_name` you set in tfvars) |
| Upload to | `inbox/` |
| Processed files | `accepted/YYYY/<timestamp>_<file>` or `rejected/<timestamp>_<file>`, plus `<file>.errors.txt` |
| Command | `gcloud.cmd storage cp watchlist_2026-11-23.csv gs://trade-sniper-watchlist/inbox/` |

**File name:** `watchlist_<YYYY-MM-DD>.csv`. The date is the list's **as-of** date. Lists older
than **35 calendar days** are stale: no new buys, but exits still work (E1, P28).

**Each file is the complete list**, not a change. Any stock you hold that is left out of the
list is treated as `FREEZE` (R9).

**When it takes effect:** at the next PLAN run (08:30 IST). A file uploaded after 08:30 applies
from the next trading day. A watchlist never changes in the middle of a day.

## Format

CSV, UTF-8 (a BOM is fine), comma-separated, one header row, at most **200** rows.

```csv
symbol,isin,sector,theme,status,score,pe,pe_basis,pe_5y_median,pe_data_date,next_results_date,last_results_date,note
HDFCBANK,INE040A01034,BANK,CREDIT,ACTIVE,0.82,17.4,FWD,19.1,2026-11-20,2027-01-18,2026-10-18,
TATAPOWER,INE245A01021,POWER,AI_CAPEX,ACTIVE,0.74,28.9,TTM,26.0,2026-11-20,2027-02-05,2026-11-07,
INFY,INE009A01021,IT,DIGITAL,FREEZE,0.40,22.0,FWD,24.5,2026-11-20,2027-01-15,2026-10-16,valuation stretched
```

These rows are illustrative. Every symbol/ISIN pair is checked against NSE's `EQUITY_L.csv`.

| Column | Required | Rule | Used by |
|---|---|---|---|
| `symbol` | yes | NSE trading symbol (upper case). Must match the ISIN in the instrument master | E1 |
| `isin` | yes | 12 characters: `IN` + 9 letters/digits + 1 check digit. Unique within the file | E1 |
| `sector` | yes | Upper-case code `A-Z0-9_` (e.g. `BANK`) | P14 sector cap |
| `theme` | yes | Upper-case code. Groups stocks driven by the same story across sectors | P15 theme cap (≤ 40% of total value) |
| `status` | yes | `ACTIVE`: may be bought. `FREEZE`: no buys; exits only via R2/R8/R10. `EXIT`: sell all at the next EXECUTE | R1, R9 |
| `score` | yes | Number, higher is better. Only ranks candidates when there are more than the free slots | R1 |
| `pe` | no | Current P/E. If blank, E3 fails for that stock (no buy) | E3 |
| `pe_basis` | if `pe` | `FWD` or `TTM` | E3 |
| `pe_5y_median` | no | The stock's own 5-year median P/E. If blank, E3 fails | E3 (P/E ≤ 1.20 × median) |
| `pe_data_date` | if `pe` | `YYYY-MM-DD`. Must be ≤ 30 days old at PLAN, else E3 fails | E3 |
| `next_results_date` | no | `YYYY-MM-DD` board-meeting date for results. NSE board meetings (nse_data) are also checked | E4 / P26 blackout |
| `last_results_date` | no | `YYYY-MM-DD`. If both dates are unknown and the last results are > 80 days old, E4 fails | E4 |
| `note` | no | Free text, ignored by the engine | — |

## How a file is checked

| Problem | Result |
|---|---|
| Missing required column, bad ISIN, duplicate ISIN, bad `status` / `pe_basis`, bad date, more than 200 rows, symbol/ISIN mismatch with the instrument master | **Whole file REJECTED.** The previous list stays in force, and a Telegram alert lists the errors |
| Blank or stale P/E, unknown results date | **File ACCEPTED.** That stock simply fails E3/E4 that day, and the report says why |
| Instrument master unavailable (nse_data snapshot incomplete) | File accepted; symbol checks pending. **No buys** until a complete snapshot confirms the symbols |

Accepted lists are stored as numbered versions (append-only), together with the diff against
the previous version (stocks added, removed, and status changes). The diff is sent to Telegram.

## What the selection system must not do

- Send partial lists or "add these" files: every file replaces the whole list.
- Put stocks you hold manually into the list. The Zerodha account is dedicated to this strategy.
- Rely on a watchlist row to bypass a rule. Every buy still has to pass E1–E10 and the risk gatekeeper.
