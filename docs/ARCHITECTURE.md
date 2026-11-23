# agent_trader (formerly "diprec-in"): Architecture of the always-on rule engine and agents

> **trade_sniper update (2026-11):** "diprec" is now **agent_trader**. The agents will be written
> from scratch using this document and the rulebook as the spec. Changes to the deployment:
> - It runs as `agent_trader.service` (systemd, **not** docker compose) on the trade-sniper GCP VM,
>   next to `openalgo.service` and nse_data. See `../infra/README.md`.
> - The VM runs 08:00–17:30 IST.
> - The watchlist comes from the GCS bucket (`WATCHLIST_SPEC.md`), not `data/inbox/`.
> - Reference data comes from nse_data's `reference_snapshot_<date>.json`. If the snapshot is
>   missing or incomplete, there are no buys.
> - Claude runs through Vertex AI.
>
> The rest of this document is the original design.

How the rulebook, the agents and your watchlist run together as **one system on one server** during market hours. It also covers how the system keeps its records and how you control it.

---

## 1. The big picture

```mermaid
flowchart LR
  subgraph YOU[You]
    W[Watchlist CSV]
    C[CLI / Telegram: pause, resume, kill, deposit]
    L[Daily 2FA login]
  end
  subgraph SERVER[Your server - static IP]
    subgraph SVC[diprec service - one Python process]
      A1[A1 Orchestrator loop]
      IN[Watchlist intake]
      A2[A2 Calendar guard]
      A3[A3 Market data]
      A4[A4 Reference data]
      A5[A5 Reconciliation]
      A6[A6 Rule engine]
      A7[A7 Risk gatekeeper]
      A8[A8 Execution]
      A9[A9 Bookkeeper]
      A10[A10 Reporter]
      DB[(SQLite: the records)]
    end
    OA[OpenAlgo server]
  end
  KITE[(Zerodha)]
  NSE[(NSE data)]
  W --> IN --> DB
  C --> DB
  L --> OA
  A1 --> A2 --> A3 --> A4 --> A5 --> A6 --> A7 --> A8
  A3 -. read only .-> OA
  A5 -. read only .-> OA
  A8 == only order path ==> OA --> KITE
  A4 -.-> NSE
  A8 --> A9 --> DB --> A10
```

**Key decision: a modular monolith.** All the agents are Python modules inside **one service**, driven by **one loop**, sharing **one database**. They are not separate microservices or separate AI bots. The reasons:
- There's one thing to start, monitor and restart, and a single point where every decision is logged.
- Transactions are atomic: fills, positions, cash and NAV update together or not at all.
- Each "agent" still has a strict boundary, enforced in code:

| Agent (module) | Can read | Can write | Broker access |
| --- | --- | --- | --- |
| A1 Orchestrator (`core.py`) | Clock, run table | Run table | none |
| A2 Calendar guard (`calendar_guard.py`) | Holiday file | — | none |
| A3 Market data (`market_data.py`) | Quotes, history | Snapshots | **read-only wrapper** |
| A4 Reference data (`reference.py`) | NSE lists | Snapshots | none |
| A5 Reconciliation (`reconcile.py`) | Broker and DB | Order status, freezes, incidents | **read-only wrapper** |
| A6 Rule engine (`engine.py`) | Data passed in | **Nothing.** A pure function that returns proposals. | none |
| A7 Risk gatekeeper (`risk.py`) | Fresh broker data | Approve or drop decisions | **read-only wrapper** |
| A8 Execution (`execution.py`) | Approved orders | Order records | **the only order-capable object** |
| A9 Bookkeeper (`bookkeeper.py`) | Fills, closes, capital register | Positions, lots, cash, NAV, state | **read-only wrapper** |
| A10 Reporter (`reporter.py`) | DB | Reports, alerts | none |

The `ReadOnlyBroker` wrapper raises `PermissionError` if any module other than execution tries to place an order. There's a test that proves it.

AI language models fit in as **optional** add-ons: a plain-English summary above the code-generated report, and a weekly auditor that reads the database. They never get broker access.

---

## 2. How it "keeps running during market hours"

The service runs **24x7**. Every 20 seconds the loop wakes up, checks the IST clock and does only what the current time window allows:

```
every 20 s:
  ingest any new watchlist file in data/inbox/
  if holiday list missing      -> alert once, do nothing (fail closed)
  if weekend / NSE holiday     -> standby
  08:30-09:10  PLAN     (once per day)
  09:45-10:30  EXECUTE  (once per day, only if today's PLAN succeeded)
  09:15-15:35  MONITOR  (every 60 s: order status, fills, KILL check, heartbeat ping)
  16:00-18:00  CLOSE    (once per day)
```

**Why it survives crashes and restarts:**
- **Every run has a fixed ID** (e.g. `EXECUTE-2026-11-24`), stored in the `runs` table. A finished run never runs twice. A run interrupted by a crash is marked INTERRUPTED and **resumes once**, but only if it's still inside its window. A FAILED run doesn't retry by itself; you clear it with `cli rerun`.
- **Every order has a fixed tag**: `DR` + date + a hash of the ISIN. Before placing anything, the execution agent checks both the database and the broker's order book for that tag. A restart therefore **can't create a duplicate order**, and the "one order per stock per day" rule is enforced by the structure itself.
- Docker `restart: unless-stopped` (or systemd `Restart=always`) brings the process back after a crash or reboot.
- A **heartbeat URL** (dead-man switch) is pinged every minute during market hours. If the pings stop, the external service alerts you.

---

## 3. "If I share the watchlist, it keeps the records and does the trading"

```
you: cli watchlist my_list_2026-12-01.csv   (or copy the file into data/inbox/)
 └─> intake: check columns, ISIN format, status values, duplicates, symbol↔ISIN against the instrument master
      ├─ invalid  -> REJECTED, previous list stays in force, alert with the errors
      └─ valid    -> ACCEPTED as version N (append-only), alert with the diff (added / removed / status changed)
           └─> used from the next PLAN run (never in the middle of a day)
```

**The watchlist is the only input from your stock selection.** Its `status` column is how your selection system steers the engine:
- `ACTIVE`: the stock may be bought if every check passes.
- `FREEZE`: no more buys. It's sold only through the recovery exit, the hard stop or the time stop.
- `EXIT`: sold at the next EXECUTE run.

A stock you hold that disappears from the list is treated as FREEZE.

### The records it keeps (SQLite = source of truth)

| Table | What's in it |
| --- | --- |
| `watchlists`, `watchlist_items` | Every version you shared, with errors and diffs |
| `runs`, `reports`, `snapshots` | Every run, its report, and the exact inputs it used (so any decision can be replayed) |
| `orders` | Every order: tag, rule that triggered it, limit price, status, fills, charges, the broker's message exactly as given |
| `positions`, `lots` | What the strategy owns, with FIFO lots for India's 12-month tax boundary |
| `realized` | Every completed sale, per lot, with holding days and short/long term |
| `capital_flows` | Your deposits and withdrawals, with the units issued or redeemed |
| `nav_history` | Daily total value, cash, units, NAV per unit, peak, drawdown |
| `incidents` | Every warning or critical event, and every owner action |

`cli export` writes all of these to CSV for Excel. Notion or Google Sheets can be added later as a **read-only copy**. They never become the source of truth.

---

## 4. One trading day, end to end

| Time (IST) | Agents in order | Output |
| --- | --- | --- |
| before 08:30 | **You** log in to the broker through OpenAlgo (daily 2FA) | Valid session |
| 08:30 PLAN | Calendar guard → session and version check → sync orders → continuity check → reference data → reconciliation → market data (previous close) → **rule engine** | Draft plan with every rule that fired or blocked, plus the PLAN report |
| 09:15–15:35 | Monitor every 60 s | Fill alerts. KILL cancels open orders. Heartbeat. |
| 09:45 EXECUTE | Session check → paper interlock → KILL check → market data (live price) → **rule engine again** → keep only trades that were also in today's PLAN → **independent risk gatekeeper** → **execution** (LIMIT, CNC, DAY, ≥ 1 s apart, no retries) | Orders placed, EXECUTE report |
| 15:30 | Unfilled DAY orders expire at the exchange | — |
| 16:00 CLOSE | Sync orders → **bookkeeper** (fills → positions, lots, cash; capital flows → units; NAV, peak, drawdown → CAUTION/PAUSED; stop counters; STALE flags) → reconciliation → report | CLOSE report, `state_seq` + 1 |

The simulation included in the starter runs exactly this across 4 trading days:
- Day 1: the deposit is booked.
- Day 2: 2 buys. Five stocks are blocked, each with its reason (dip too deep, too close to its high, illiquid, P/E too high, results due).
- Day 3: the market gate (Nifty down 3.5%) blocks all buys.
- Day 4: 2 more buys.

Records match the broker exactly at every close.

---

## 5. Deployment

```
VPS (static IP whitelisted with Zerodha)
├── docker compose
│   ├── diprec    (this repo)   - restart: unless-stopped, volume ./data
│   └── openalgo  (self-hosted) - bound to 127.0.0.1 only, its UI reached through an SSH tunnel or VPN
├── ./data        - SQLite DB, inbox, reports, logs, exports  (nightly encrypted backup off the server)
└── .env          - API keys (chmod 600, never committed)
```

**Security basics:**
- Firewall: allow SSH only, with key login.
- OpenAlgo is never exposed to the internet.
- Secrets live only in `.env`.
- Telegram alerts are restricted to your chat ID.
- The service runs as a non-root user.

**Owner controls** (CLI now; a Telegram bot or small web page can call the same functions later):
`status`, `pause`, `resume --yes`, `kill --yes`, `watchlist FILE`, `deposit`, `withdraw`, `report`, `incidents`, `positions`, `export`, `rerun`.

---

## 6. Safety interlocks built in

| Interlock | Where |
| --- | --- |
| LIVE mode locked until you deliberately unlock it | `config.py` (`LIVE_ENABLED = False`) |
| PAPER mode refuses to place orders unless the broker confirms simulation (OpenAlgo analyzer) mode | `jobs.run_execute` |
| Missing holiday list → no runs | `calendar_guard.py` |
| Missing reference data → no buys (exits still allowed) | `reference.py` + engine |
| No PLAN today → EXECUTE skipped | `core._maybe_run` |
| EXECUTE can only place trades that were also in today's PLAN | `jobs.run_execute` |
| Independent re-check of every order (risk gatekeeper) | `risk.py` |
| Quantity mismatch with the broker → that stock is frozen and you're asked to confirm | `reconcile.py` |
| Drawdown ≥ 10% → CAUTION. ≥ 20% → PAUSED. Only you can resume. | `bookkeeper.py` |
| 2 or more missed trading days → PAUSED | `jobs.run_plan` |
| Rulebook version mismatch → stop | `jobs._preflight` |

---

## 7. What's done vs. what's next

**Done and tested in the starter (16 tests, synthetic market):**
- orchestrator loop
- watchlist intake
- calendar guard
- reconciliation
- rule engine (R1–R11, E2–E10 core)
- independent risk gatekeeper
- idempotent execution
- bookkeeping: units, NAV, FIFO lots, realised P&L
- reports
- CLI
- Docker setup

**Next build tasks, in order:**
1. `reference.py`: NSE surveillance lists, board meetings, corporate actions.
2. `broker/openalgo.py`: verify against your OpenAlgo version; implement history (cached), Nifty 50 and VIX, a second source for the 52-week high, and official closing prices.
3. Corporate-action freeze logic and the dividend register.
4. The remaining golden scenarios as tests.
5. Optional: Telegram command bot, Notion mirror, AI summary and weekly auditor.
6. Paper phase (3 months) → live with small capital.
