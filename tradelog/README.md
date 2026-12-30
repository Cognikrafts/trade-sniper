# TradeLog India: a private trading journal for Zerodha Kite

A lightweight, self-hosted journal for Indian markets. It pulls your daily orders, fills, positions,
holdings and funds from **Kite Connect** and turns fills into round-trip trades. You review each trade
(strategy, stop loss, emotion, mistakes, notes, screenshot), write a daily review, and analyse your edge
on a dashboard. It runs in Docker on your own computer and works in your phone's browser like an app.

```
Phone / PC browser ──► frontend (nginx + React PWA) :8080
                            │  /api/*
                            ▼
                       backend (FastAPI + scheduler) ──► Kite Connect API
                            │
                ┌───────────┴───────────┐
                ▼                       ▼
         db (Postgres 16 sidecar)   backup sidecar (daily pg_dump)
                │                       │
        ./data/postgres          ./data/backups       ./data/uploads  ./data/imports
        └──────────── all on YOUR disk (bind mounts) ─────────────┘
```

---

## Contents
1. [What's inside](#1-whats-inside)
2. [Prerequisites](#2-prerequisites)
3. [Step 1 - Create the Kite Connect app](#step-1---create-the-kite-connect-app)
4. [Step 2 - Configure `.env`](#step-2---configure-env)
5. [Step 3 - Build and start](#step-3---build-and-start)
6. [Step 4 - First login and Kite connection](#step-4---first-login-and-kite-connection)
7. [Step 5 - Backfill your history](#step-5---backfill-your-history-from-console)
8. [Step 6 - Set up strategies and mistake tags](#step-6---set-up-strategies-and-mistake-tags)
9. [Step 7 - Use it from your phone](#step-7---use-it-from-your-phone)
10. [Daily routine](#daily-routine)
11. [Data persistence and backups](#data-persistence-and-backups)
12. [Updating the app](#updating-the-app)
13. [How it works](#how-it-works)
14. [Developing without Docker](#developing-without-docker)
15. [Troubleshooting](#troubleshooting)
16. [Roadmap](#roadmap)

---

## 1. What's inside

| Folder | What it is |
|---|---|
| `backend/` | FastAPI (Python 3.12), SQLAlchemy, `pykiteconnect`, APScheduler |
| `frontend/` | React 18 + Vite + TypeScript + Recharts; mobile-first, installable (PWA manifest) |
| `scripts/` | `backup.sh` (runs in the backup sidecar), `backup-now.sh`, `restore.sh`, `gen-secrets.sh` |
| `data/` | **Everything that must survive**: database files, backups, screenshots, imported CSVs |
| `docker-compose.yml` | 4 services: `db`, `backend`, `frontend`, `backup` |

**Features**

- **Kite sync**: orders, fills (trades), positions, holdings and funds. Runs automatically Mon–Fri at 15:45 and 20:00 IST, on demand with "Sync now", and optionally every 5 minutes during market hours.
- **Round-trip builder**: handles scale-ins, partial exits, position flips, F&O shorts and multi-day swing trades.
- **Trade review**: strategy with rule checklist, stop loss and target (gives you the **R-multiple**), charges, emotion, mistake tags, 1–5 rating, notes and a chart screenshot.
- **Dashboard**: net P&L, win rate, expectancy, profit factor, avg R, max drawdown, equity curve and a P&L calendar, a **strategy comparison table** (trades, win rate, expectancy, profit factor, avg R, max drawdown, plan adherence, last 30 days) with an **equity curve per strategy**, and breakdowns by strategy, mistake, time of day, weekday, emotion, segment, intraday vs positional, and symbol.
- **Daily review**: pre-market plan, market bias, mood, discipline score, lessons.
- **Portfolio**: holdings with unrealised P&L, open positions, available cash and margin used.
- **Backfill** from the Zerodha Console tradebook CSV.

---

## 2. Prerequisites

- **Docker Desktop** (Windows/Mac) or Docker Engine + Compose v2 (Linux).
  On **Windows**, use the WSL2 backend and keep this project **inside the WSL filesystem**
  (e.g. `\\wsl$\Ubuntu\home\<you>\tradelog-india`). Postgres data on a Windows-drive bind mount can fail with permission errors.
- A **Kite Connect** app with an active subscription (developers.kite.trade).
- About 1 GB of disk space.
- *(Recommended)* **Tailscale**, free for personal use, for secure phone access away from home.

---

## Step 1 - Create the Kite Connect app

1. Go to **developers.kite.trade** → *Create new app*.
2. Choose **Connect** (the paid app, with market data).
3. **Zerodha Client ID**: your own client ID.
4. **Redirect URL**: `<PUBLIC_BASE_URL>/api/kite/callback`. Pick the base URL now (see Step 7):
   - PC only: `http://localhost:8080/api/kite/callback`
   - PC + phone via Tailscale (recommended): `http://<your-pc-name>.<tailnet>.ts.net:8080/api/kite/callback`
   - PC + phone on home Wi-Fi only: `http://192.168.1.50:8080/api/kite/callback` (use your PC's fixed LAN IP)
5. **Postback URL**: leave empty. It isn't needed, because the app pulls data instead.
6. Save, then copy the **API key** and **API secret**.

> The redirect URL must match `PUBLIC_BASE_URL` **exactly**, including `http`/`https` and the port.
> You can edit it later in the Kite developer console.

---

## Step 2 - Configure `.env`

```bash
cd tradelog-india
cp .env.example .env
sh scripts/gen-secrets.sh      # prints POSTGRES_PASSWORD, JWT_SECRET, FERNET_KEY
```

Open `.env` and fill in:

| Variable | Value |
|---|---|
| `POSTGRES_PASSWORD` | from `gen-secrets.sh` (letters/digits only) |
| `APP_PASSWORD` | the password you'll type on the login screen; make it strong |
| `JWT_SECRET`, `FERNET_KEY` | from `gen-secrets.sh` |
| `KITE_API_KEY`, `KITE_API_SECRET` | from Step 1 |
| `PUBLIC_BASE_URL` | the base of your redirect URL, **without** `/api/kite/callback` |
| `APP_PORT` | `8080` unless that port is taken |

No `openssl`? Generate the keys with Docker instead:
`docker run --rm python:3.12-slim sh -c "pip -q install cryptography && python -c 'from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())'"`

Keep comments on their own lines in `.env`, not after a value.

> **Important:** `.env` holds your API secret. Never commit it or share it. It is already in `.gitignore`.

---

## Step 3 - Build and start

```bash
docker compose up -d --build
docker compose ps            # all 4 services should be "running" (db "healthy")
docker compose logs -f backend
```

The first build takes a few minutes. When the backend log shows `Application startup complete`, open
**http://localhost:8080**.

What happens on first start:
- Postgres initialises its files in `./data/postgres`.
- The backend creates its tables and seeds 11 common mistake tags and 2 example strategies.
- The backup sidecar writes its first dump to `./data/backups` after start-up, then one every 24 hours.

API docs (handy while developing): http://localhost:8080/api/docs

---

## Step 4 - First login and Kite connection

1. Open the app → log in with `APP_PASSWORD`.
2. Go to **Settings → Connect Kite**. You're sent to `kite.zerodha.com`. Log in there with your usual Zerodha credentials and 2FA.
3. Kite redirects back to `/api/kite/callback`. The backend exchanges the one-time `request_token` for an
   `access_token` (using your secret, server-side), stores it **encrypted**, and runs the first sync.
4. You land on Settings with "Kite connected". Check **Sync log** for counts.

Kite access tokens expire **around 6 AM every day**, so you'll repeat "Connect Kite" once per trading day.
A yellow banner reminds you. Zerodha does not allow automating its login, so this one tap is intentional.

---

## Step 5 - Backfill your history from Console

The Kite API only returns **today's** orders and trades. For anything older:

1. **console.zerodha.com → Reports → Tradebook**.
2. Choose a **segment** (Equity, then F&O, and so on) and a date range (up to a year per download), then **Download CSV**.
3. In the app: **Settings → Backfill history → choose file**. Repeat for each file/segment.

Duplicates (same exchange + trade id) are skipped, so overlapping ranges are safe. A copy of every
imported file is kept in `./data/imports`.

Tips:
- Import far enough back that every position you later sell was **bought** inside the history.
  Otherwise the sale shows up as an **UNMATCHED** trade with no P&L.
- The tradebook has no product type (MIS/CNC). Trades from it are labelled **intraday** or **positional**
  based on whether they opened and closed on the same day.

---

## Step 6 - Set up strategies and mistake tags

**Settings → Strategies**: add each setup you trade, with a **rule checklist** (one rule per line), e.g.

```
Opening Range Breakout
- Waited for the 15-min range to form
- Breakout candle volume > 20-day avg
- Stop below the range
- Risk <= 1% of capital
```

The checklist appears when you review a trade, so you can tick which rules you actually followed.
Archive strategies you no longer use, so old trades keep their label.

**Settings → Tags**: add or remove mistakes (e.g. "Traded in first 5 minutes"), setups or context tags
(e.g. "Expiry day", "Gap up", "Result day").

---

## Step 7 - Use it from your phone

### Option A - Same Wi-Fi only (simplest)
1. Give your PC a fixed LAN IP (router DHCP reservation), e.g. `192.168.1.50`.
2. Allow port 8080 through the PC firewall (Windows: *Windows Defender Firewall → Inbound rule → TCP 8080, Private network*).
3. On the phone, open `http://192.168.1.50:8080`.
4. Set `PUBLIC_BASE_URL=http://192.168.1.50:8080` and the Kite redirect URL to match, then run `docker compose up -d`.

### Option B - Anywhere, securely, with Tailscale (recommended)
1. Install Tailscale on the PC and the phone and sign in to both with the same account.
2. In the Tailscale admin console, enable **MagicDNS**. Your PC gets a name like `my-pc.tail1234.ts.net`.
3. On the phone, open `http://my-pc.tail1234.ts.net:8080`. This works on mobile data too, and the app is **not** exposed to the internet.
4. Set `PUBLIC_BASE_URL=http://my-pc.tail1234.ts.net:8080`, update the Kite redirect URL to match, and run `docker compose up -d`.
5. *(Optional, gives HTTPS)* `tailscale serve --bg 8080` → use `https://my-pc.tail1234.ts.net`
   as `PUBLIC_BASE_URL` and in the Kite redirect URL.

> **Do not** forward port 8080 on your router to the internet. Your journal holds a live broker session.

### Install it like an app
- **Android (Chrome):** menu ⋮ → *Add to Home screen* / *Install app*.
- **iPhone (Safari):** Share → *Add to Home Screen*.

It opens full-screen with the bottom tab bar. The PC must be on (and not sleeping) for the phone to reach it.

---

## Telegram: Kite login from anywhere + reports

Optional. The bot uses long polling, so it needs no public address or open port: the backend only calls `api.telegram.org`.

**Set up (once)**
1. In Telegram, open **@BotFather** → `/newbot` → copy the token into `TELEGRAM_BOT_TOKEN` in `.env`.
2. `docker compose up -d` → send `/start` to your bot. It replies with your **chat id**.
3. Put it in `TELEGRAM_CHAT_ID`, then `docker compose up -d` again. From now on the bot answers only that chat.
4. Test: `/status`, or `POST /api/telegram/test?kind=ping|daily|weekly|login` from the API docs.

**Logging in to Kite away from home**
1. Send `/login` (or tap the link in the 08:45 reminder) → log in on kite.zerodha.com.
2. Kite redirects to `<PUBLIC_BASE_URL>/api/kite/callback`. If your phone can reach the app (home Wi-Fi or Tailscale), you're done and the bot confirms.
3. If that page doesn't open, copy the **whole address** from the browser bar (it contains `request_token=…`) and send it to the bot within a couple of minutes. The bot finishes the login on the server and syncs.

The request token is single-use and worthless without your API secret, which never leaves the server.

| Message | When |
|---|---|
| Login reminder with the Kite link | Mon–Fri at `TELEGRAM_LOGIN_REMINDER` (08:45), only if not connected |
| Daily report: P&L, win rate, each closed trade, open positions, trades to review | Mon–Fri right after the 15:45 sync |
| Weekly summary: P&L and win rate vs last week, expectancy, profit factor, avg win/loss, avg R, drawdown, best/worst day, **best and weakest strategy**, per-strategy lines, cost of mistakes, plan adherence | Friday, right after the daily report |

Commands: `/login`, `/status`, `/sync`, `/today`, `/week`, `/help`.
If Kite wasn't connected at 15:45, the reports still go out but say so. Log in, `/sync`, then `/today` or `/week`.

## Paper trading with OpenAlgo

TradeLog can paper-trade the watchlist pipeline's daily plans, and other brokers' calls, in
[OpenAlgo](https://docs.openalgo.in)'s Analyzer (sandbox) mode. You get a ledger you can check every day.
Paper trades live in their own **paper** account, so they never mix with your real trades: the Dashboard
and Trades pages have a *Real / Paper* switch, and the **Paper** page shows plan-vs-reality numbers.

**Two Kite apps, two logins each morning**
- *tradelog*: a free **Kite Connect Personal** app (`KITE_API_KEY`). It reads your real orders and holdings.
- *OpenAlgo*: a paid **Kite Connect** app (live prices are needed for paper fills), set in OpenAlgo's own config.
- From `TELEGRAM_LOGIN_REMINDER` the bot sends whichever login link is missing, every 10 minutes, until both are done.

**What happens each trading day**

| time | step |
|---|---|
| when the plan is ready (by 09:00) | `<WATCHLIST_DIR>/<run date>/trade_plan.csv`: TAKE / TAKE_REDUCED rows become paper plans automatically, with no approval. Telegram sends **Today's paper calls**: symbol, company name, levels, qty, P(T1). If it isn't ready by 08:55 you get a warning instead. |
| 09:15–15:29 | The executor checks LTP every minute. **Entry:** MARKET (up to max_buy, one session), LIMIT (LTP ≤ entry), or BUY-STOP (entry ≤ LTP ≤ cap); limit and stop entries stay valid for `PAPER_ENTRY_WINDOW` sessions. **Exits:** SL sells all; T1 sells `qty_t1`; T2 sells the rest; a time exit after `PAPER_MAX_HOLD` sessions. After T1, the stop moves from the next session by the plan's rule: `breakeven` (entry), `t1` (T1) or `trail` (high − 2×ATR, never below entry). The other two rules are replayed on the same prices as "shadows", so you can compare them. Every order is a MARKET CNC order and first checks that OpenAlgo is in Analyzer mode. |
| 15:40 | Paper fills are synced from OpenAlgo's tradebook, the day is closed, and the **ledger** is written. |
| 14:15–14:50 | Only when an IPO closes today: verdict (APPLY / CONSIDER / SKIP) with GMP, QIB, NII, retail and fundamentals, from the pipeline's IPO step. |
| After the pipeline | Dividend shortlist with buy prices, on the first run of a week, when a stock joins the shortlist or when one reaches its next part, with the track record of earlier picks. |
| 15:45 | Real-trade report, then the paper report with `ledger.csv` attached (Friday: weekly paper summary by strategy, by market regime, and watchlist vs external). |

**Ledger** (`LEDGER_DIR/<date>/`)
- `ledger.csv`: every plan's levels, fills, P&L (after `SLIPPAGE_BPS` and `ROUND_TRIP_COST_PCT`) and R.
- `events.csv`: every action, with LTP and order id.
- `reconcile.csv`: shares per symbol, executor vs synced fills vs OpenAlgo; mismatches are marked `CHECK`.
- `ledger.md`
- `LEDGER_DIR/paper_outcomes.csv`: every finished plan. The pipeline reads it (via the bucket) to learn T1 odds from real outcomes.

**External calls (optional)**
- **Format:** a CSV with columns `symbol, close, entry, max_buy, sl, t1, t2`. Optional columns: `source, date, valid_days, after_t1, qty`.
- **How to add one:** send the CSV to the bot, or drop it in `gs://<EXTERNAL_CALLS_BUCKET>/inbox/` (checked at 08:50 and every 5 minutes).
- **Checks and approval:** symbols are checked against NSE `EQUITY_L.csv`, and prices must satisfy sl < entry ≤ max_buy and entry < t1 < t2. The bot then shows the rows with **Approve / Reject** buttons (or `/approve N`, `/reject N`).
- **Rules:** nothing is traded before you approve. A file not approved within `valid_days` sessions expires. Approved calls trade as strategy `EXT-<source>`, next to the watchlist's `WL-<list>-<rule>`.

**Bot commands:** `/calls`, `/positions`, `/ledger`, `/paperweek`, `/external`, `/approve N`, `/reject N`.

## IPO tab

**Open now** lists the IPOs you can still apply for, with the verdict so far from the pipeline's latest run. It is not saved,
and verdicts can change until the closing day. Everything below it is the track record.

Every IPO in the last-day Telegram message is saved in the `ipo_recommendations` table: verdict, date, GMP, QIB, NII,
retail and fundamentals as they were when it was sent. That part never changes afterwards. SKIPs are saved too, so you can
see whether the rule misses good IPOs.

The listing price, gain and first-day close are filled in from the pipeline's `ipo/listings.json`: from InvestorGain on
listing day, then from the exchange's bhavcopy the next trading morning. A row is marked *check* when the two differ by
more than 1%, and *not found* when no listing turns up a week after the due date (for example a withdrawn IPO).

The tab compares each verdict with the same rule on past listings. ₹ gain assumes you were allotted the smallest
application. If an IPO's closing date is extended and it is sent twice, the first recommendation is the one that counts.

## Dividends tab

Every stock a dividend message puts on the STRONG list (high priority, not near its low) or the ACCUMULATE list (sound, good value, within 10% of its
52-week low) is saved in the `dividend_recommendations` table with its price, buy-below,
yield, score and payout as sent. That part never changes. A message that could not be sent recommends nothing and is retried.

Each pipeline run then updates the result from `dividend/recommendation.json`:

- **Total return** = price change + dividends since the price quoted in the message, before tax. Splits and bonuses are counted.
  A demerger or a dividend without an amount is marked *check*.
- **Nifty 50** = the NIFTYBEES ETF over the same days. It reinvests its dividends, so the comparison is fair.
- **Review** = the stock now fails a check (REJECT) or missed a dividend. The next message lists these with the reason.
- **OFF LIST** = no longer in the dividend screen, often only because the price rose and the yield fell under 2%.

The Shortlist card on top holds the best of both lists (rules: `watchlist_pipeline/README.md`). Click a stock for its price plan: the three part prices and the day each was reached. Returns are measured from the price in the first
message, not from your own average. A stock keeps its first recommendation. It counts as a new one only after 90 days off the list. The tab also shows today's
full list, the estimated income by month, and which stock at what price would fill an empty month. It does not know what you bought.

**The shortlist has its own record** (table `dividend_shortlist`), kept from every pipeline run, message or not. Each stay on the shortlist saves the
day and close the stock joined at, and the day and reason it left. It is followed after it leaves too, so bad ones are not hidden. Back within 90 days = the same
stay. *Track record* compares the shortlist with the other picks (those not on the shortlist when they were sent) and the Nifty, and can show the shortlist only.
The groups start on different days, so compare *Against Nifty*. A stock sent first and shortlisted later counts in both.

## Holidays tab

NSE's holidays, whether the market is open now (also in the top bar of every page) and the next session. It reads the yearly files the pipeline uses,
`reference/holidays/NSE_holidays_<year>.csv`; add next year's file when NSE publishes it, or the tab says it is missing. API (needs the app login):
`GET /api/holidays?year=2027` for the list, `GET /api/holidays/status` for the market state. Other exchanges and special timings are not covered.

## Dividend buyer

Buys a little every trading day from the two dividend buy lists and never sells. Rules and amounts: `backend/app/accumulate.yaml`; code: `accumulator.py`.
**Practice is the default.** Nothing is sent; each order is checked the next morning against that day's real low and high.

- **Money.** You add any amount at any time: `/addmoney 15000` on Telegram or *Add money* in the Dividends tab. It must be free in Kite and not added before, and needs
  real orders on and the day's Kite login. It does not move money: put it in Kite first. A minus amount takes money out again; `/addmoney` alone shows how much can be added.
- **Daily amount.** 30% of what you add (`dip_share_pct`) goes to the dip fund. The rest waits and reaches the pot in equal parts: *waiting money ÷ trading days left in
  the month*, holidays left out, worked out again every day. With fewer than 5 trading days left (`spread_min_days`) it is spread to the end of the next month.
  Unspent pot money carries over. `monthly_budget` is only your plan: a reminder in the first message of a month without money, and the pretend money in practice.
- **Dip fund.** Only spent on a stock that reached part 2 or 3 of its price plan (a third of the fund, at most ₹9,000 an order, once per part, one order a day).
  So savings of several months go into a fall over a few stocks. It does not wait for a 52-week low. Above 6 months' worth moves to the pot.
- **`max_month`**: pot and dip fund together buy at most ₹25,000 in a calendar month, whatever was added. The last order is made smaller to fit; the rest waits for the next month.
- **Money history** (Dividends tab): every amount added, taken out and spent with what was left after it, and a total per month. Added − spent − charges = left, and
  left = waiting money + pot + dip fund. `/buyer` shows the totals. Dividends are not in it: they go to your bank account, not to Kite.
- **Kite balance.** *Free in Kite* in the Dividends tab, `/buyer` and the 15:35 message. It is read when the tab opens and every 5 minutes in the buying window, also in
  practice, and needs the day's Kite login; without one the last known amount is shown with its time. It warns when Kite holds less than the money
  you added here. It is never added by itself: that cash may be meant for other trades.
- **Money returned to your bank.** Zerodha pays unused money back around the first Friday of January, April, July and October (monthly after 30 days without a trade, or if you
  chose that). Telegram then says how much is missing, once a day until it fits: put exactly that amount back in Kite, without `/addmoney`, or lower the plan with
  `/addmoney -AMOUNT`. Kite's API does not say why money left, so another trade that used the cash gives the same message.
- **Which stock.** Up to 8 from the ACCUMULATE and STRONG lists: priority 60+, at most 2 per industry, at or under part 1's price. Shortlist core gets a double
  share, reserve 1.5, others 1. It buys the one furthest below its share. If the pot is too small for that one it saves up, it does not take a cheaper one.
- **Order.** 09:45, one a day and one more from the dip fund, at least ₹1,000 and at most ₹3,000 (₹9,000 from the dip fund). CNC limit order, at most 0.5% over the previous close and never
  above the part price. What is not filled by 15:20 is cancelled and the money stays in the pot.
- **It does not buy** when paused, when the list is not from the previous trading day, without a Kite login, with too little free cash, or over a limit.
  Telegram says why.
- **Never twice.** The order is saved before it is sent and carries a tag (`DIVBUY<id>`). After an unclear answer (timeout) it is looked up in Kite, and
  nothing more is bought until it is clear. If that fails, the message asks you to look in Kite and send `/resolve ID bought QTY PRICE` or `/resolve ID none`.
- **Tracking** (Dividends tab, *My dividend purchases*): real purchases only. Per stock: shares, average price, dividends since you bought, and the yearly yield on
  the price you paid (a normal year's dividend, the pipeline's careful estimate, on the shares you own). Splits and bonuses are counted. Dividends are counted
  from the ex-date, before tax; the money reaches your bank some weeks later. Practice results are only in Telegram.
- **Telegram:** `/buyer`, `/pause`, `/resume`. One message at 15:35, only on days with something to say. With real orders also last month's total and charges.
- **Journal:** these purchases get the account *Dividend buyer* and stay out of the trading results. If you sell such shares yourself, the sale shows
  as *UNMATCHED*, and the buyer still counts them, and their dividends, as owned.

**Real orders.** Try practice for about a month first. Then, in this order: add the VM's fixed IP (`terraform output static_ip`) to your Kite developer account,
which API orders need; put the money in; set `ACCUMULATE_LIVE=true` in `tradelog.env`. Real money and orders start from zero, the practice record is kept apart.
Kite has one cash balance: other trades in the same account can use up the buyer's money, and then it stops and says so. `PAPER_ONLY` belongs to paper
trading and does not matter here.

## Running it on a cloud VM

tradelog now runs on a single Google Cloud VM together with the watchlist pipeline and OpenAlgo (paper trading). The VM is on only on NSE trading days (starts 06:45 IST, powers off after the day's ledger). The Terraform and VM setup live in the repo root: see [../deploy/terraform/README.md](../deploy/terraform/README.md).

## Daily routine

| When | Where | What |
|---|---|---|
| Before 9:15 | Review tab | Write the pre-market plan: bias, levels, max trades, max loss |
| Morning (once) | Settings | **Connect Kite** (one tap and a Zerodha login) |
| 15:45 | automatic | End-of-day sync builds the day's trades |
| Evening, 10–15 min | Trades tab → filter "Needs review" | For each trade: strategy, stop loss, charges, emotion, mistakes, notes, screenshot |
| Evening | Review tab | Mood, discipline score, lessons for tomorrow |
| Weekly | Dashboard | Check strategy and mistake cost, time-of-day and weekday breakdowns. Cut what loses and do more of what works |

**Charges:** enter the per-trade charges (from the contract note, or Kite's brokerage calculator) to see true
net P&L. Leave it blank and the dashboard shows gross P&L.

**Stop loss:** always enter it. It's what makes **R-multiples** work, which compare trades fairly across different position sizes.

---

## Data persistence and backups

All state lives in **`./data` on your disk** through **bind mounts**, not inside containers and not in Docker-managed volumes:

| Path on your disk | Mounted into | Contains |
|---|---|---|
| `data/postgres/` | `db:/var/lib/postgresql/data` | the live database |
| `data/backups/` | `backup:/backups` | daily `tradelog_YYYYMMDD_HHMM.sql.gz` dumps (30 days by default) |
| `data/uploads/` | `backend:/data/uploads` | trade screenshots |
| `data/imports/` | `backend:/data/imports` | copies of imported tradebook CSVs |

What survives what:

| Action | Data kept? |
|---|---|
| `docker compose restart` / `stop` / `down` | ✅ yes |
| `docker compose down -v` (removes *named* volumes) | ✅ yes, because bind mounts aren't volumes |
| `docker compose up -d --build` / new images | ✅ yes |
| `docker system prune -a` | ✅ yes |
| Deleting the `data/` folder | ❌ **no**, so restore from an off-machine backup |

**Manual backup** (e.g. before an upgrade): `./scripts/backup-now.sh`

**Restore** from a dump (replaces the current DB; asks you to type YES):
```bash
./scripts/restore.sh data/backups/tradelog_20261210_1545.sql.gz
```

**Keep an off-machine copy.** A disk failure takes `data/` with it. Point Google Drive, OneDrive or Dropbox
sync at `data/backups/` (not `data/postgres/`, which is a live database), or copy it to a USB drive weekly.

**Move to a new PC:** copy the whole project folder including `data/` and `.env`, then `docker compose up -d`.
(Or: fresh install, then `restore.sh` the latest dump and copy `data/uploads`.)

> Keep `image: postgres:16-alpine` pinned. A new major version (17, 18…) cannot read version 16 data files
> directly. To upgrade later: `backup-now.sh` → change the image → move `data/postgres` aside → `up -d` → `restore.sh`.

---

## Updating the app

```bash
./scripts/backup-now.sh
git pull                          # or copy in the new code
docker compose up -d --build
```

### Changing the schema
On start-up the backend runs `create_all`, which **creates new tables** but does **not** alter existing
ones. When you add or change columns, add **Alembic** migrations:
```bash
pip install alembic && cd backend && alembic init migrations
# set sqlalchemy.url from DATABASE_URL and target_metadata = app.db.Base.metadata in migrations/env.py
alembic revision --autogenerate -m "add column x" && alembic upgrade head
```
Then add `alembic upgrade head &&` before `uvicorn` in the backend `CMD`.

---

## How it works

### Data layers
1. **Raw broker data** (`orders`, `fills`, `*_snapshots`) is written only by sync or import and never edited.
2. **Journal trades** (`journal_trades`) are rebuilt from all fills after every sync. Each has a deterministic
   `key` (`<exchange>:<symbol>:<first fill uid>`).
3. **Your input** (`trade_reviews`, `trade_tags`, `strategies`, `tags`, `daily_reviews`) is keyed by that trade
   `key`, so **rebuilding never loses your notes**.

### Round-trip rules (`backend/app/matcher.py`)
- Fills are grouped by exchange and symbol, in time order.
- A trade **opens** when the position leaves 0 and **closes** when it returns to 0. Adds and partial exits stay in the same trade.
- A fill that crosses zero (long 50 → sell 75) closes the trade and opens a **new short** trade for 25.
- An equity sell from a flat position that isn't MIS means **selling old holdings** → `UNMATCHED`.
  An F&O or MIS sell from flat is a normal **short** (e.g. option writing).
- Gross P&L uses average cost within the trade. From flat to flat, this equals FIFO.

### Key tables
`kite_session` (encrypted token) · `orders` · `fills` · `journal_trades` · `trade_reviews` · `trade_tags` · `tags` ·
`strategies` · `daily_reviews` · `holding_snapshots` · `position_snapshots` · `funds_snapshots` · `cash_flows` · `sync_log`

### API (all under `/api`, Bearer token except login and callback)
| Method | Path | Purpose |
|---|---|---|
| POST | `/auth/login` | password → token (valid 30 days) |
| GET | `/kite/status` · `/kite/login-url` | connection state / Kite login link |
| GET | `/kite/callback` | Kite redirect target |
| POST | `/sync` · `/kite/disconnect` · `/journal/rebuild` | actions |
| GET | `/trades?start&end&segment&status&outcome&strategy_id&tag_id&holding&symbol&reviewed` | journal |
| PUT | `/trades/{key}/review` · POST `/trades/{key}/screenshot` | review a trade |
| GET | `/dashboard?start&end&segment&strategy_id` | KPIs + breakdowns |
| GET/PUT | `/daily-reviews/{date}` · GET `/daily-reviews` | daily review |
| GET | `/portfolio` | latest holdings/positions/funds |
| GET/POST/PUT | `/strategies` · GET/POST/DELETE `/tags` | setup |
| POST | `/import/tradebook` | Console CSV |

### Security
- The Kite `api_secret` stays in the backend only. The access token is encrypted at rest (Fernet).
- The database has no published port. Only the backend can reach it.
- The app is behind a password plus a signed token. Keep it on your LAN or Tailscale, never port-forwarded.
- Screenshots use random file names and are served without a token, so only people who can reach the app can see them.

---

## Developing without Docker

```bash
# backend
cd backend && python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest httpx
DATABASE_URL=sqlite:///./dev.db APP_PASSWORD=pw pytest -q   # tests
DATABASE_URL=sqlite:///./dev.db APP_PASSWORD=pw uvicorn app.main:app --reload --port 8000

# frontend (proxies /api to :8000)
cd frontend && npm install && npm run dev   # http://localhost:5173
```

---

## Troubleshooting

| Problem | Fix |
|---|---|
| "Kite login failed" after redirect | API key/secret wrong, or the redirect URL in the Kite console ≠ `PUBLIC_BASE_URL/api/kite/callback`. Check `docker compose logs backend` |
| Redirect goes to `localhost` on the phone | `PUBLIC_BASE_URL` is `localhost`. Use the LAN IP or Tailscale name (Step 7) and update Kite |
| "Kite session expired" | Normal after about 6 AM. Tap Connect Kite again |
| Phone can't open the app | PC asleep, firewall blocking 8080, or different Wi-Fi. Try Tailscale |
| `db` keeps restarting on Windows | Project is on a Windows drive. Move it into the WSL filesystem |
| Sells show as UNMATCHED | The buy is older than your imported history. Import an older tradebook |
| Trade P&L looks off for F&O | Make sure every leg is imported. One missing CSV breaks the matching. Then **Rebuild journal** |
| Changed `.env` but nothing changed | `docker compose up -d` (re-creates containers with the new env) |
| Login page loops | `JWT_SECRET` changed; just log in again |

---

## Roadmap

- **Charges auto-calculation**: brokerage, STT, exchange txn, SEBI fee, stamp duty and GST per trade, using Kite's contract-note charges API or a rates table.
- **Trade replay chart**: candles from the Kite historical API with entry/exit markers (TradingView Lightweight Charts).
- **MAE / MFE**: how far price went against and for you during each trade.
- **Capital and % returns**: use the `cash_flows` table (deposits and withdrawals) for a true return %.
- **Risk alerts**: daily loss limit, max trades per day, 3 losses in a row.
- **Tax view**: STCG/LTCG on delivery, intraday as speculative business income, F&O as non-speculative.
- **Weekly/monthly PDF report.**
