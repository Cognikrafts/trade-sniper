# LEDGER-IN v1 — Dip-Recovery Strategy, India (ACTIVE — use this one)

This is the live ledger for the automated dip-recovery runs on Zerodha account **[CLIENT ID — keep it masked, e.g. AB••••]**, with orders routed through the self-hosted OpenAlgo server on the whitelisted static IP.

- The rulebook (RULEBOOK-IN v1.0) holds the **rules**. This page holds **state and history**.
- This is a permanent record. **Never delete entries.** To correct something, append a dated note to the INCIDENT LOG.
- **Who writes what:**

| Section | Written by |
| --- | --- |
| 1 CONTROL | Owner only |
| 2 MACHINE STATE | CLOSE run only |
| 3 CAPITAL REGISTER | Owner adds rows. The CLOSE run marks them APPLIED. |
| 4 WATCHLIST | Your stock-selection system only |
| 5 CALENDAR | Owner (each December, from the NSE holiday circular) |
| 6–10 Registers | The runs append. Owner adds manual dividend or CA confirmations. |
| 11 PERFORMANCE | CLOSE run |
| 12 INCIDENT LOG | Anyone (append only) |
| 13 CHANGE LOG | Owner |
| 14 DAILY ENTRIES | PLAN, EXECUTE and CLOSE runs (append only) |

> Security: don't put API keys, passwords, TOTP secrets or the full client ID anywhere on this page.

---

## 1. CONTROL (owner-edited)

```
STRATEGY STATE: PAUSED (initial setup — set ACTIVE when Phase 3 starts)
MODE: PAPER
OWNER NOTE: none
```

- **States:** ACTIVE · CAUTION (set automatically at a 10% drawdown) · PAUSED · KILL
- **To halt:** set `STRATEGY STATE: PAUSED (yyyy-mm-dd manual halt)`.
- **Emergency stop:** set `STRATEGY STATE: KILL`. The next run cancels all open `DIPREC_IN_v1` orders and places nothing.
- **To resume:** set it back to `ACTIVE`. The runs never resume on their own, including after the 20% drawdown pause.
- **MODE:** PAPER (OpenAlgo analyzer/sandbox mode) or LIVE. Switching to LIVE needs a CHANGE LOG row.

---

## 2. MACHINE STATE (CLOSE run only — do not reformat)

The runs parse this JSON. Field names and types must stay exactly as they are. Every CLOSE run increments `state_seq`. If you edit it by hand, add an OWNER EDIT row to the INCIDENT LOG, or the next run will refuse to trade (G13).

```json
{
  "schema_version": "IN-1.0",
  "rulebook_version": "RULEBOOK-IN v1.0",
  "state_seq": 0,
  "written_by": "GENESIS",
  "written_at_ist": "YYYY-MM-DDTHH:MM:SS+05:30",
  "strategy_state_seen": "PAUSED",
  "mode_seen": "PAPER",
  "last_reconciled": null,
  "last_runs": { "PLAN": null, "EXECUTE": null, "CLOSE": null },
  "consecutive_missed_days": 0,

  "units_outstanding": 0.0,
  "nav_per_unit_eod": 100.0,
  "peak_nav_per_unit": 100.0,
  "peak_date": null,
  "drawdown_pct": 0.0,

  "strategy_cash": 0.00,
  "total_value_eod": 0.00,
  "slots_n": 5,
  "slot_target": 0.00,

  "positions": [],
  "open_orders": [],
  "frozen_isins": [],
  "manual_holdings_excluded": [],

  "totals": {
    "net_capital_in": 0.00,
    "realized_pnl": 0.00,
    "charges_paid": 0.00,
    "dividends_received": 0.00,
    "round_trips": 0
  }
}
```

**Position object** (one per managed ISIN). Lots are FIFO, which matters for India's 12-month STCG/LTCG boundary:

```json
{
  "symbol": "EXAMPLE",
  "isin": "INE000X01010",
  "sector": "SECTOR_CODE",
  "theme": "THEME_CODE",
  "qty_settled": 0,
  "qty_t1": 0,
  "avg_cost": 0.00,
  "first_entry_date": "YYYY-MM-DD",
  "first_entry_price": 0.00,
  "ref_high_52w_at_entry": 0.00,
  "topups_used": 0,
  "last_buy_date": "YYYY-MM-DD",
  "partial_tp_done": false,
  "stop_breach_count": 0,
  "status": "ACTIVE",
  "lots": [ { "date": "YYYY-MM-DD", "qty": 0, "price": 0.00 } ]
}
```
`status` is one of `ACTIVE`, `STALE`, `FROZEN_CA`, `FROZEN_UNEXPLAINED`, `FROZEN_WATCHLIST` or `EXITING`.

---

## 3. CAPITAL REGISTER (owner adds rows; CLOSE run applies them)

Money moves into or out of the strategy **only** through this table. Moving cash in the broker account isn't enough by itself. The CLOSE run issues or redeems units at that day's NAV per unit, so deposits and withdrawals never distort the drawdown.

| Date requested | Type | Amount ₹ | Status | Applied date | NAV/unit used | Units ± | Note |
| --- | --- | --- | --- | --- | --- | --- | --- |
| YYYY-MM-DD | DEPOSIT | 0.00 | PENDING | | | | Initial capital |

Rules:
- A DEPOSIT is applied only if broker available cash ≥ strategy cash + the amount.
- A WITHDRAWAL is applied only if strategy cash ≥ the amount. The strategy never sells shares to fund a withdrawal.

---

## 4. WATCHLIST (written by your stock-selection system — interface contract)

The strategy **never picks stocks**. It only trades ISINs listed here with status ACTIVE. It treats the whole list as stale after 35 days (E1).

```
WATCHLIST AS_OF: YYYY-MM-DD
WATCHLIST SOURCE: <selection system name/version>
```

| Symbol | ISIN | Sector | Theme | Status | Score | P/E | P/E basis | P/E 5y median | P/E data date | Next results date | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| EXAMPLE | INE000X01010 | SECTOR_CODE | THEME_CODE | ACTIVE | 0.00 | 0.0 | FWD/TTM | 0.0 | YYYY-MM-DD | YYYY-MM-DD | |

- `Status`: **ACTIVE** (buys allowed) · **FREEZE** (no buys, exits only through R2, R8 or R10) · **EXIT** (sell at the next EXECUTE run). If a managed ISIN disappears from the list, it's treated as FREEZE.
- `Theme` groups stocks that are driven by the same story, even across sectors (for example, power utilities and semiconductors both driven by AI capex). It's used for the 40% theme cap.
- `Score`: higher is better. It's only used to rank candidates when there are more than the free slots.

---

## 5. CALENDAR (owner — fill from the official NSE holiday circular)

```
HOLIDAYS_2026: [paste NSE trading-holiday dates for 2026, YYYY-MM-DD, comma-separated]
HOLIDAYS_2027: [add when NSE publishes the 2027 list]
SPECIAL_SESSIONS: [Muhurat / special Saturday / mock sessions — the strategy stands by on these days]
```
If the current year's line is empty, every run stops at Step 0a.

---

## 6. ORDER & TRADE REGISTER (append only)

| Date | Run ID | Order ID | Side | Symbol | ISIN | Qty | Limit ₹ | Rule | Status | Filled qty | Avg fill ₹ | Charges ₹ | Broker message (verbatim) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |

`Status`: PLACED · COMPLETE · PARTIAL · REJECTED · CANCELLED · EXPIRED. Charges come from the broker's contract note or charges data where available, otherwise the P31 estimate (labelled EST).

---

## 7. CORPORATE ACTION REGISTER

| ISIN | Symbol | Type | Ratio / amount | Ex-date | Record date | Expected credit | Shares before | Expected after | Confirmed after | Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |

`Type`: SPLIT · BONUS · RIGHTS · DEMERGER · MERGER · SYMBOL_CHANGE · ISIN_CHANGE. `Status`: UPCOMING · FROZEN · CONFIRMED (owner or broker quantity matches).

---

## 8. DIVIDEND REGISTER (dividends go to your bank account, not the trading account)

| ISIN | Symbol | Ex-date | ₹ per share | Shares on record | Gross ₹ | TDS ₹ (if known) | Credited to bank (owner ✔) |
| --- | --- | --- | --- | --- | --- | --- | --- |

The CLOSE run on the ex-date adds the gross amount to the NAV's "distributed" figure, so the ex-date price drop doesn't show up as a loss.

---

## 9. LOT & REALISED P&L REGISTER (FIFO, for tax)

| Sell date | Symbol | ISIN | Lot buy date | Qty | Buy ₹ | Sell ₹ | Holding days | Term (ST ≤ 365 / LT > 365) | Gain ₹ | Charges ₹ |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |

> Tax rates aren't stored here. Check the current STCG/LTCG rates with a tax adviser or your broker's tax P&L report. The strategy only uses the **12-month holding boundary** (R11).

---

## 10. FROZEN & UNKNOWN HOLDINGS

| Date | ISIN | Symbol | Reason (CA / UNEXPLAINED QTY / UNKNOWN HOLDING / SYMBOL-ISIN CHANGE) | Broker qty | Ledger qty | Owner decision | Resolved date |
| --- | --- | --- | --- | --- | --- | --- | --- |

---

## 11. PERFORMANCE (CLOSE run)

| Metric | Value |
| --- | --- |
| Net capital in (₹) | 0.00 |
| Units outstanding | 0.0000 |
| NAV per unit (EOD) | 100.00 |
| Peak NAV per unit / date | 100.00 / — |
| Current drawdown | 0.00% |
| Max drawdown to date | 0.00% |
| Strategy total value (₹) | 0.00 |
| Realised P&L (₹) | 0.00 |
| Unrealised P&L (₹) | 0.00 |
| Dividends (₹) | 0.00 |
| Charges paid (₹) | 0.00 |
| Round trips completed | 0 |
| Strategy return since inception (NAV/unit) | 0.00% |
| Benchmark: Nifty 50 TRI, same period | 0.00% |
| Benchmark: Nifty 500 TRI, same period | 0.00% |
| Excess vs Nifty 50 TRI | 0.00% |

---

## 12. INCIDENT LOG (append only)

| Date/time IST | Severity (INFO/WARN/CRITICAL) | Source (run ID / OWNER EDIT) | What happened | Action taken | Resolved? |
| --- | --- | --- | --- | --- | --- |

---

## 13. CHANGE LOG (owner)

| Date | Rulebook version | Parameter / rule | Old | New | Reason | Shadow-test days |
| --- | --- | --- | --- | --- | --- | --- |
| YYYY-MM-DD | RULEBOOK-IN v1.0 | — | — | — | Initial version | — |

---

## 14. DAILY ENTRIES (newest at the bottom; one entry per trading day)

### Template — copy for each trading day

#### YYYY-MM-DD — <headline: No action today. / n orders placed. / PAUSED. / LOGIN NEEDED.>

**PLAN (08:30 IST) · run ID PLAN-YYYY-MM-DD**
- **STEP 0:** trading day ✔ · session ✔/✖
- **CONTROL:** <state> · MODE <PAPER/LIVE> · state_seq read <n> ✔
- **CONTINUITY:** previous CLOSE entry ✔/✖ · missed days <n>
- **RECONCILE:** per ISIN, expected vs broker quantity (settled / T1) ✔/✖ · cash: broker ₹ vs strategy ₹ ✔/✖ · unknown holdings: none/list
- **REFERENCE DATA:** surveillance lists ✔/✖ · board meetings ✔/✖ · corporate actions ✔/✖ · 52-week highs cross-checked ✔/✖
- **MARKET GATE:** Nifty 50 prev-close change <%> · India VIX <x>
- **SIGNALS** (each rule fired or blocked, with numbers): R8 … R9 … R2 … R10 … R2b … R3 … R1 … R4 …
- **DRAFT PLAN:** `SIDE SYMBOL(ISIN) qty @ ~price | ₹ | rule` or "none"

**EXECUTE (09:45 IST) · run ID EXEC-YYYY-MM-DD**
- **RE-CHECKS:** session ✔ · route ✔ · control ✔ · open orders ✔ · gap guard (open vs prev close per ISIN) · market gate
- **G7 INDEPENDENT CHECK:** approved n / dropped n (reasons)
- **ORDERS PLACED:** `order ID · SIDE SYMBOL qty @ limit · rule · status`
- **REJECTIONS** (broker message verbatim): none / list

**CLOSE (16:00 IST) · run ID CLOSE-YYYY-MM-DD**
- **FILLS:** list with average price and charges, or "none"
- **CAPITAL REGISTER:** rows applied / none
- **CA / DIVIDENDS:** events applied / none
- **POSITIONS AFTER:**

| Symbol | ISIN | Qty settled | Qty T1 | Avg cost | Close | Value ₹ | % TV | % below 52w high | Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |

- **STRATEGY CASH:** ₹ · **TV:** ₹ · **UNITS:** · **NAV/unit:** · **PEAK:** · **DRAWDOWN:** %
- **GUARDRAILS:** G1 · G2 · G3 x/5 · G4 · G5 · G6 · G7 · G8 · G9 · G10 · G11 · G12 · G13 · G14 · G15 (one word each)
- **FLAGS:** concentration (sector/theme %), frozen ISINs, stale data, upcoming results or CA within 10 days, STALE positions
- **LEDGER WRITES:** daily entry ✔/✖ · MACHINE STATE (state_seq n → n+1) ✔/✖ · registers ✔/✖ · read-back verified ✔/✖
- **HONESTY:** Backtest returns are not expected returns. Parameters P03–P12, P16 and P25, including the P/E limit, are unproven. This output is the mechanical result of a rule, not investment advice.

---

### GENESIS — YYYY-MM-DD — ledger created
Ledger initialised with state_seq 0, NAV per unit 100.00, no positions, STRATEGY STATE PAUSED, MODE PAPER. No runs have happened yet.
