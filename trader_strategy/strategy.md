# Project code

All the code in one file. `parser.py` turns it back into the original folders and files.

## How to unpack

1. Put `strategy.md` and `parser.py` in the same folder. If you only have this file, save the code under "parser.py" below as `parser.py`.
2. Run:

```
python parser.py --list
python parser.py --out D:\trading
```

3. Check the result:

```
cd D:\trading\nse-intraday
python -m unittest discover tests
```

Then follow `nse-intraday/GETTING_STARTED.md`.

Don't edit the code in this file: the parser checks each file and stops if one has changed. Edit the unpacked files instead. No keys, tokens or data are included.

## Files

| Path | What it does |
|---|---|
| `nse-intraday/GETTING_STARTED.md` | Setup and usage guide. Start here. |
| `nse-intraday/config.toml` | All settings: risk limits, strategy rules, costs, test period. Contains no keys. |
| `nse-intraday/requirements.txt` | Optional packages, for the Excel ledger and price recording. |
| `nse-intraday/.gitignore` | Keeps data, Terraform state and your private values out of git. |
| `nse-intraday/settings.py` | Loads config.toml and holds small shared helpers. |
| `nse-intraday/net.py` | Internet connections that try IPv4 first, for networks where IPv6 hangs. |
| `nse-intraday/strategy.py` | Trading rules: direction, pullback zone, rejection candle and second push. |
| `nse-intraday/orderflow.py` | Order-flow rules estimated from recordings, and a check of each recorded day. Doesn't affect trades yet. |
| `nse-intraday/engine.py` | Position size, charges, stops and trade handling. Shared by the backtest and paper trading. |
| `nse-intraday/shortlist.py` | Picks up to 15 liquid stocks per month from the bhavcopy files. |
| `nse-intraday/kite_data.py` | Kite login, minute candle download and live quotes. Read-only: it has no order code. |
| `nse-intraday/backtest.py` | Simulates the strategy on saved candles and prints the report. `--final` is the one-time test. |
| `nse-intraday/backtest_job.py` | Backtest run for the VM: shortlist, download, backtest, then report to Telegram and the bucket. |
| `nse-intraday/trade.py` | Paper trading for one day, with alerts, crash recovery and emergency stop. Live mode is refused. |
| `nse-intraday/recorder.py` | Records live prices and depth for later order-flow tests. Runs apart from paper trading and has no order code. |
| `nse-intraday/login.py` | Daily Kite login for paper trading and recording. |
| `nse-intraday/ledger.py` | Writes the CSV ledger and rebuilds ledger.xlsx, keeping your notes. |
| `nse-intraday/telegram.py` | Sends Telegram messages and files in the background, with retries. |
| `nse-intraday/cloud.py` | Google Cloud access from the VM: secrets and buckets. |
| `nse-intraday/terraform/variables.tf` | Every Terraform setting, with its default. |
| `nse-intraday/terraform/terraform.tfvars.example` | Copy to terraform.tfvars and fill in your values. |
| `nse-intraday/terraform/main.tf` | The VM, ledger bucket, empty secrets, network, permissions and weekday schedule. |
| `nse-intraday/terraform/startup.sh.tftpl` | Runs on every VM boot: installs the program and its commands. Needs Linux line endings. |
| `nse-intraday/terraform/outputs.tf` | Prints the ready-made commands for login, backtest, logs and emergency stop. |
| `nse-intraday/tests/test_pipeline.py` | Tests for the rules, sizing, charges, shortlist and backtest. |
| `nse-intraday/tests/test_paper.py` | Tests for paper trading, alerts, restarts and the ledger. |
| `nse-intraday/tests/test_vm.py` | Tests for the VM jobs with a simulated bucket. |
| `nse-intraday/tests/test_recorder.py` | Tests for recording and the order-flow rules, with a simulated price stream. |
| `orderflow-bot/README.md` | Guide for the original MNQ (US futures) bot. |
| `orderflow-bot/orderflow_bot.py` | The original bot, for reference. The NSE project doesn't use it. **Its `live --execute` mode can send orders to Interactive Brokers.** |
| `orderflow-bot/requirements.txt` | Packages for the original bot. |
| `orderflow-bot/test_orderflow_bot.py` | Tests for the original bot. |

## parser.py

The unpacking tool. It isn't unpacked itself.

``````python
"""Recreate every file stored in code_file.md. Needs only Python 3.8 or later.

    python parser.py --list                      show what is inside, write nothing
    python parser.py --out D:\\trading            recreate the files under D:\\trading
    python parser.py --out D:\\trading --force    also replace files that are different there

Each file is checked against its saved checksum before anything is written.
"""
import argparse
import hashlib
import re
from pathlib import Path

FENCE = "`" * 6
MARKER = re.compile(r"<!-- FILE: (.+) \| SHA256: ([0-9a-f]{64}) -->")


def read_files(text):
    """[(path, content, checksum matches)]"""
    lines, out, i = text.split("\n"), [], 0
    while i < len(lines):
        found = MARKER.fullmatch(lines[i].strip())
        i += 1
        if not found:
            continue
        path, saved = found.groups()
        if i >= len(lines) or not lines[i].startswith(FENCE):
            raise SystemExit(f"No code block found after the marker for {path}")
        try:
            end = lines.index(FENCE, i + 1)
        except ValueError:
            raise SystemExit(f"The code block for {path} is not closed: is the file cut off?")
        content = "\n".join(lines[i + 1:end]) + "\n"
        out.append((path, content, hashlib.sha256(content.encode("utf-8")).hexdigest() == saved))
        i = end + 1
    return out


def main():
    ap = argparse.ArgumentParser(description="Recreate the files stored in strategy.md")
    ap.add_argument("source", nargs="?", default=str(Path(__file__).with_name("strategy.md")))
    ap.add_argument("--out", default=".", help="folder to create the files in (default: here)")
    ap.add_argument("--list", action="store_true", help="show the files, write nothing")
    ap.add_argument("--force", action="store_true", help="replace existing files that differ")
    args = ap.parse_args()

    files = read_files(Path(args.source).read_text(encoding="utf-8-sig"))
    if not files:
        raise SystemExit("No files found in " + args.source)
    root = Path(args.out).resolve()
    damaged, existing = [], []
    for path, content, ok in files:
        target = (root / path).resolve()
        if root not in target.parents:
            raise SystemExit(f"Unsafe path, nothing written: {path}")
        if not ok:
            damaged.append(path)
        if target.exists() and target.read_bytes() != content.encode("utf-8"):
            existing.append(path)
        if args.list:
            print(f"{'ok     ' if ok else 'DAMAGED'}  {path}")
    if damaged:
        raise SystemExit("Changed since code_file.md was made, nothing written: " + ", ".join(damaged))
    if args.list:
        return
    if existing and not args.force:
        raise SystemExit("Already there with different content, nothing written: "
                         + ", ".join(existing) + "\nUse --force to replace them.")
    for path, content, _ in files:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))           # keeps Linux line endings for the VM
    print(f"{len(files)} files created in {root}")


if __name__ == "__main__":
    main()
``````

## nse-intraday/GETTING_STARTED.md

Setup and usage guide. Start here.

<!-- FILE: nse-intraday/GETTING_STARTED.md | SHA256: f083e0d6737c2afd8fba068fc89ff9f53be3afed523989f88534f9e2302aff58 -->
``````markdown
# Getting started

This project tests an intraday strategy on NSE stocks using past data. It picks liquid stocks, downloads their minute candles from Zerodha Kite, and simulates trades with charges and slippage. It can then paper trade on live prices, with Telegram alerts and a daily ledger.

> **Status: not proven profitable.** It has only been tested on made-up data. It cannot place real orders: live trading isn't built yet.

## What you need

- Python 3.11 or later. For the Excel ledger and price recording, also run `python -m pip install -r requirements.txt`.
- NSE equity bhavcopy files, as CSV, ZIP or `.csv.gz`, on your PC or in a GCS bucket. The default test needs September 2023 to November 2026.
- For paper trading: a Telegram account and, to run it on a VM, a personal GCP account with Terraform and the `gcloud` CLI.
- A paid Kite Connect app, with its API key, API secret and a redirect URL set in the Kite developer console.

Run every command below in PowerShell from the `strategy\nse-intraday` folder.

**Using GCP for everything?** Do steps 1 and 7, then go to "Run everything on one GCP VM".

## 1. Check the code works

```powershell
python -m unittest discover tests
```

The last line should be `OK`.

## 2. Set your bhavcopy folder

In `config.toml`, use single quotes around the path:

```toml
bhavcopy_dir = 'D:\bhavcopy'
```

Subfolders are included.

## 3. Pick the stocks

```powershell
python shortlist.py
```

This picks up to 50 stocks for each month, using only data from earlier months. The result is saved in `data\shortlist.csv`. Look into any warning about missing months before you continue.

## 4. Download minute candles

See how many requests are needed. This doesn't need a login:

```powershell
python kite_data.py --plan
```

Then enter your keys and start the download:

```powershell
$env:KITE_API_KEY = Read-Host "API key"
$env:KITE_API_SECRET = Read-Host "API secret"
python kite_data.py
```

1. Open the link it prints and log in to Kite.
2. Your browser goes to your redirect URL. The page may show an error, which is fine.
3. Copy the `request_token` value from the address bar: the text after `request_token=`, up to the next `&`.
4. Paste it into PowerShell and press Enter. Nothing shows as you paste. The token expires within minutes, so do this promptly.

You can stop with Ctrl-C and run the command again later. It continues where it left off, but you need to log in again.

**Keep your API secret and tokens private.** Don't put them in `config.toml`, in git or in a chat. The keys you typed are forgotten when you close the PowerShell window.

## 5. Run the backtest

```powershell
python backtest.py
```

This leaves out the last 6 months (June to November 2026), so you can run it as often as you like. Each trade is saved in `data\trades.csv`, which is replaced on every run.

### Reading the report

| Item | Meaning |
|---|---|
| Average R | Average result per trade, compared with the amount risked. `+0.20R` means a gain of 20% of the risk. |
| `(+/- ...)` | Uncertainty in the average. If it is larger than the average itself, the result could be luck. |
| Profit factor | Total wins divided by total losses. Below 1 means it lost money. |
| Max drawdown | Largest fall from a peak in trading profit. |
| Net | Profit after charges, slippage, the Kite subscription and the VM (`vm_per_month`). |
| Signal funnel | How many setups were found, and why some were skipped. |

## 6. Run the final test once

**Wait until you have finished changing the rules and settings.** Then run:

```powershell
python backtest.py --final
```

This adds the 6 held-back months. It passes only with at least 100 trades overall and a profit in the held-back months after all costs. The script won't test those months again, because changing the rules after seeing the result would make the test unfair.

- **If it fails:** don't trade it.
- **If it passes:** paper trade for 3 months with Rs 50,000 (steps 7 to 10). A pass is encouraging, but it doesn't guarantee future profit.

## 7. Set up Telegram

1. In Telegram, message **@BotFather**, send `/newbot` and follow the steps. It gives you a bot token.
2. Open your new bot and press **Start**. It can't message you until you do.
3. Find your chat ID. This asks for the token and prints the number:

```powershell
$env:TELEGRAM_BOT_TOKEN = Read-Host "Bot token"
(Invoke-RestMethod "https://api.telegram.org/bot$env:TELEGRAM_BOT_TOKEN/getUpdates").result.message.chat.id
```

If nothing prints, send your bot any message and run the second line again. Then send a test message:

```powershell
$env:TELEGRAM_CHAT_ID = "123456789"
python telegram.py
```

Keep the bot token private. Anyone who has it can send messages as your bot, but they can't trade: the program never reads Telegram messages.

## 8. Pick this month's stocks

Do this **once a month, before the first trading day**, after adding last month's bhavcopy files:

```powershell
python shortlist.py --live
```

To prepare next month early, on the last day of the month, add `--month 2027-01`.

## 9. Paper trade

### Option A: on your own PC

In a PowerShell window with the Kite and Telegram variables from steps 4 and 7 set, before 9:10:

```powershell
python login.py
python trade.py
```

Leave it running until the day summary arrives. To stop early and close the trade, run `python trade.py --stop` in a second window.

### Option B: on the VM

See "Run everything on one GCP VM" below.

### Telegram messages

| When | Message |
|---|---|
| 8:45 and 9:00 | Login reminder, if you haven't logged in |
| After login | Shortlist and directions |
| First trading day of the month | New shortlist, or the reason it couldn't be made |
| No login by 9:10, or no shortlist | NOT TRADING TODAY, with the reason |
| Trade opened | Stock, quantity, entry, stop, target and amount at risk |
| Trade closed | PROFIT BOOKED or LOSS BOOKED, with the net amount |
| 15:10 | SQUARED OFF, if a trade was still open |
| About 15:12 | "No open positions", the day summary and three CSV files |
| Any time | Lost prices, daily limit reached, emergency stop or program error |

Paper trades are checked at the end of each minute, like the backtest, so a close message can arrive about a minute after the price was hit.

## 10. Use the ledger

The files are in `data\ledger` on your PC, or in the `ledger` folder of your bucket.

| File | Contents |
|---|---|
| `trades.csv` | Every trade |
| `shortlist.csv` | Each day's stocks, direction and what happened to them |
| `daily.csv` | One line per day, with the running balance |
| `ledger.xlsx` | All of the above plus a summary, rebuilt after each trading day |

Don't type notes into `ledger.xlsx`, because it is rebuilt. Add them to `notes.csv` (`date, symbol, in, note`), copying the first three values exactly from `trades.csv`, with dates as `YYYY-MM-DD`. They appear in the Trades sheet after the next trading day. On the VM, `notes.csv` is at the top level of the bucket: download it, edit it and upload it again.

The balance includes trading charges, but not the Kite subscription or the VM.

## Record live prices

The video's entries depend on order flow: who is buying or selling aggressively. Kite has no history of this, so it must be recorded live. **A missed day can't be recovered**, so start recording early. It places no trades and doesn't wait for the backtest to pass.

On your PC, with this month's shortlist made (step 8) and the Kite and Telegram variables set, run this before 9:15:

```powershell
python login.py
python recorder.py
```

It records this month's shortlisted stocks until 15:30, then sends a summary. If you log in late, it records the rest of the day. On the VM, see "Turn on recording" below.

To check a recording:

```powershell
python orderflow.py
```

| Column | Meaning |
|---|---|
| Candles | 5-minute candles recorded. A full day has 75. |
| Damaged | Candles with missing data. The order-flow rules ignore these. |
| Unclear | Share of volume that couldn't be given to buyers or sellers |
| Delta | Estimated net buying (+) or selling (-), as a share of volume |
| Absorption candles | Where heavy selling or buying got no result |

Files are saved in `data\ticks`. Buyer and seller volume is an **estimate**, because Kite sends price snapshots, not every trade. It doesn't affect trading or the backtest yet.

## Run everything on one GCP VM

One small VM does the backtest, the monthly shortlist and paper trading. It reads your bhavcopy files straight from your existing bucket, so steps 2 to 6 and 8 aren't needed. Do step 7 (Telegram) first.

Use a **personal** GCP account. The estimated cost is about $3 a month with paper trading on, and well under $1 with it off. Check Google's current prices.

### Create it (once)

```powershell
gcloud auth login
gcloud auth application-default login
gcloud config set project YOUR_PROJECT_ID
gcloud services enable cloudresourcemanager.googleapis.com serviceusage.googleapis.com

cd terraform
Copy-Item terraform.tfvars.example terraform.tfvars     # then fill it in
terraform init
terraform validate
terraform plan -out nse.tfplan                          # read this before you continue
terraform apply nse.tfplan
cd ..
```

If the first apply says an API or service account isn't ready, wait a few minutes, then run `plan` and `apply` again.

Add your secrets. They go straight to Secret Manager, not into Terraform:

```powershell
Read-Host "Kite API key"       | gcloud secrets versions add kite-api-key --data-file=-
Read-Host "Kite API secret"    | gcloud secrets versions add kite-api-secret --data-file=-
Read-Host "Telegram bot token" | gcloud secrets versions add telegram-bot-token --data-file=-
```

### Run the backtest

The commands named below are shown by `terraform output`, run in the `terraform` folder.

1. If the VM is off, run `start_vm_command` and wait about 3 minutes.
2. Run `backtest_command`. Open the link it prints, log in to Kite and paste the `request_token`.
3. Close the window if you like. The report and `trades.csv` arrive on Telegram and are saved in the bucket under `backtest/`. The VM then switches itself off.

The first run downloads the candles, which takes at least 13 minutes. They are saved in the bucket, so later runs only fetch what is missing. Add `--no-login` to test only saved candles.

A run is stopped after 1 hour. If that happens, run it again: it continues with the candles it already has. If the VM is too slow, set `machine_type = "e2-small"`, then run `plan` and `apply`.

When the rules are finished, add `--final` to `backtest_command` for the one-time final test (see step 6).

### Turn on recording

Set `enable_recording = true` in `terraform.tfvars`, then run `plan` and `apply`. This works with paper trading on or off. The VM then runs every weekday, so expect about the same VM cost as paper trading.

- **Every trading morning before 9:15:** run `login_command`. The same login serves paper trading.
- **Every day after 15:30:** Telegram shows what was recorded, and the files are copied to the `ticks` folder of your bucket.

### Turn on paper trading

Only after the final test passes, set `enable_paper_trading = true` in `terraform.tfvars` and run `plan` and `apply`. The VM then starts every weekday between about 8:15 and 8:30 and stops after 15:45.

- **Every trading morning before 9:10:** wait for the Telegram reminder, then run `login_command`.
- **Every month:** nothing to do. On the first trading morning the VM picks the new stocks from your bhavcopy bucket. If last month's files are incomplete, it tells you, doesn't trade that day and tries again the next morning.
- **Backtests** are refused on weekdays from 7:00 to 16:00 while paper trading or recording is on.

`terraform output` also lists commands for the emergency stop, the log and the ledger download.

### Good to know

- A VM started outside the schedule switches itself off after 2 hours if you don't run a backtest.
- After changing the code or `config.toml`, run `plan` and `apply`. The change takes effect the next time the VM starts.
- To delete everything, download your ledger, empty the ledger bucket, then run `terraform destroy`. Your bhavcopy bucket is not touched.

## Settings you may want to change

All of these are in `config.toml`.

| Setting | Default | Meaning |
|---|---|---|
| `years` | 3 | Years of history to test |
| `end_month` | `2026-11` | Last month tested. Don't change it: a later month would expose the held-back months. |
| `size` | 50 | Stocks picked per month |
| `risk_per_trade` | 500 | Planned loss limit per trade, in Rs |
| `max_daily_loss` | 1250 | Planned daily loss limit, in Rs |
| `max_position_value` | 100000 | Largest position, in Rs. The default is twice the Rs 50,000 capital, so it needs intraday leverage. |
| `leg_start` | `"previous"` | Lets the move begin in the previous session. `"today"` only counts moves that begin after 9:15, as in the first baseline. |
| `zone_location` | `"discount"` | `"outside"` allows more setups, but moves further from the original bot |

After changing `years` or anything under `[shortlist]`, repeat steps 3 to 5. For other settings, just run the backtest again.

Avoid trying many settings and keeping the best one. That usually finds luck, not a strategy that works.

## Common problems

| Message | What to do |
|---|---|
| `Set bhavcopy_dir in config.toml...` | Check that the folder path is correct and exists. |
| `Skipped ... files with an unrecognised layout` | Those files aren't NSE equity bhavcopies in a format the script knows. This is fine for F&O files. |
| `No month could be shortlisted` | Check that the files cover the test period and the 3 months before it. |
| `Kite refused the request (403)` | The login failed or expired. Run `python kite_data.py` again and use a new `request_token`. |
| `not on Kite now` | The stock was delisted or renamed. It is left out, which can make results look better than they should. |
| `Kite had no candles for...` | Those months are saved as empty and won't be retried. To retry one, delete its file in `data\minute\<symbol>\`. |
| `No usable candles` | Finish step 4 first. |
| `MONTHLY SHORTLIST PROBLEM` | The message says what is missing. Last month's bhavcopy files must be complete. |
| `Unreadable file: ... (columns: ...)` | The file layout isn't one the code knows. The column names show what needs adding. |
| `Telegram rejected a message (401 or 404)` | The bot token is wrong. |
| `Telegram rejected a message (400 or 403)` | The chat ID is wrong, or you haven't pressed Start in the bot. |
| `PRICE DATA LOST` | No new trades are taken that day. An open trade is managed again when prices return. |
| `RECORDING INTERRUPTED` | It keeps trying by itself. The affected candles are marked as damaged. |
| `KITE REFUSED THE LOGIN` | Log in again. If another program uses the same Kite app, its login may have replaced this one. |
| No messages at all from the VM | Run the `log_command` from `terraform output`. Check that all three secrets have values. |

## Know the limits

- **It is not the original strategy.** Minute candles don't show whether buyers or sellers were the aggressors, so those checks are left out. So are the hourly and overnight trend checks.
- **Some thresholds are assumptions**, because the originals were made for US Nasdaq futures.
- **Paper results can look better than real trading.** Fills are simulated from price snapshots about once a second, with assumed slippage. Real orders can fill late, partly or not at all.
- **Losses can exceed Rs 500** if the price jumps past the stop.
- **Today's charges are applied to every year.** Update `[costs]` if Zerodha changes its rates.

This is for research and education, not financial advice.
``````

## nse-intraday/config.toml

All settings: risk limits, strategy rules, costs, test period. Contains no keys.

<!-- FILE: nse-intraday/config.toml | SHA256: 153406748f918906a9000093a4dc958378c5c56776b33735562fe164b1126708 -->
``````toml
# All settings. API keys do NOT go here: use the KITE_API_KEY and KITE_API_SECRET
# environment variables.

[data]
bhavcopy_dir = '../../watchlist_pipeline/data/market_data/bhavcopy/nse'   # or any folder, e.g. 'D:\bhavcopy'. Subfolders and .zip files are read too.
data_dir = "data"        # shortlist, candles and results; ignored by git
years = 3                # history to test, ending at end_month
end_month = "2026-11"    # keep this fixed: moving it would expose the held-back months

[shortlist]
size = 50                # stocks per month (was 15: too few trades to judge the rules)
lookback_months = 3      # uses only months BEFORE the one being traded
min_days_per_month = 15  # skip a month if the bhavcopy has bigger gaps than this
min_price = 100
max_price = 5000
min_range_pct = 1.5      # median daily high-low range, % of close

[risk]
capital = 50000
risk_per_trade = 500     # includes estimated charges and slippage
max_daily_loss = 1250
max_trades_per_day = 2
max_position_value = 100000

[session]                # IST
entry_start = "09:15"
entry_end = "10:45"
flat_time = "15:10"

[strategy]
# From the original strategy
fib_top = 0.705
fib_bottom = 0.886
min_rr = 1.5
value_area = 0.70
extreme_frac = 0.3333    # the part of the candle that counts as "the low"
extreme_vol_share = 0.40 # share of candle volume traded there
retest_bars = 2          # 5-minute candles allowed for the second push
# "discount" = longs only below value, shorts only above (as in the original bot)
# "outside"  = the zone may be on either side of the value area
zone_location = "discount"
# "previous" = the move may begin in the previous session (the MNQ bot includes the overnight session)
# "today"    = only moves that begin after 09:15 (the first baseline)
leg_start = "previous"
# Rescaled from MNQ to each stock. These are assumptions, not known-good values.
history_days = 10        # days used for normal range and volume
min_leg_range = 0.25     # smallest leg, as a fraction of the average daily range
min_volume_ratio = 1.2   # candle volume vs the median for the same time of day
min_pullback_range = 0.02
buffer_range = 0.01      # stop and target buffer

[costs]                  # Zerodha NSE intraday equity, checked 23 Dec 2026, applied to all years
brokerage_pct = 0.03
brokerage_max = 20
stt_sell_pct = 0.025
transaction_pct = 0.00307
sebi_pct = 0.0001
stamp_buy_pct = 0.003
gst_pct = 18
slippage_pct = 0.03      # per side, on entries, stops and timed exits
subscription_per_month = 500
vm_per_month = 500       # rough GCP cost with a static IP; use 0 if you run it on your own PC

[daily]                  # paper trading day, IST
login_reminders = ["08:45", "09:00"]
login_deadline = "09:10"
poll_seconds = 1         # Kite allows one quote request per second
data_loss_seconds = 60   # stop new trades for the day after this long without prices

[orderflow]              # estimated from recorded prices; does not affect trades yet
extreme_delta = -0.10    # from the MNQ bot: net selling needed at the candle's low
imbalance_ratio = 4.0    # from the video: 400%
min_imbalances = 2       # from the MNQ bot
# Rescaled from MNQ to stocks. These are assumptions, not known-good values.
row_pct = 0.02           # height of one price row, % of the price
imbalance_min_share = 0.005  # ignore imbalances smaller than this share of the candle's volume

[recorder]               # live price recording, IST
stop_time = "15:30"
alert_seconds = 60       # tell you after this long without prices

[validation]
holdout_months = 6
min_trades = 100
``````

## nse-intraday/requirements.txt

Optional packages, for the Excel ledger and price recording.

<!-- FILE: nse-intraday/requirements.txt | SHA256: 2d44dae672965dff5ff94d4b2ef72ca253c01eabbedfdbf9413eccb1506835a5 -->
``````text
openpyxl>=3.1             # only for ledger.xlsx
websocket-client>=1.2.3   # only for recorder.py
``````

## nse-intraday/.gitignore

Keeps data, Terraform state and your private values out of git.

<!-- FILE: nse-intraday/.gitignore | SHA256: e4fc228d9875d6191a52941dc7171a605455c7380ab9dc76f4ff36386be4d30f -->
``````text
data/
.env
__pycache__/
.terraform/
*.tfstate
*.tfstate.*
*.tfplan
terraform.tfvars
terraform/build/
``````

## nse-intraday/settings.py

Loads config.toml and holds small shared helpers.

<!-- FILE: nse-intraday/settings.py | SHA256: 694a387569a7e90bfee7320b84fe906319a772be46784c5a90ccba120ae89308 -->
``````python
"""Loads config.toml and holds small helpers shared by the scripts."""
import csv
import os
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent


def minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def load(path=HERE / "config.toml"):
    path = Path(path)
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    cfg = SimpleNamespace(**{k: SimpleNamespace(**v) for k, v in raw.items()})
    cfg.data.data_dir = Path(os.environ.get("NSE_DATA_DIR")
                             or path.resolve().parent / cfg.data.data_dir)
    cfg.daily.login_deadline = minutes(cfg.daily.login_deadline)
    cfg.daily.login_reminders = [minutes(t) for t in cfg.daily.login_reminders]
    cfg.recorder.stop_time = minutes(cfg.recorder.stop_time)
    for name in ("entry_start", "entry_end", "flat_time"):
        setattr(cfg.session, name, minutes(getattr(cfg.session, name)))
    if cfg.strategy.zone_location not in ("discount", "outside"):
        raise SystemExit('zone_location must be "discount" or "outside"')
    if cfg.strategy.leg_start not in ("previous", "today"):
        raise SystemExit('leg_start must be "previous" or "today"')
    return cfg


def replace(tmp, path):
    """os.replace, retried because Windows virus scanners briefly lock new files."""
    for attempt in range(20):
        try:
            return os.replace(tmp, path)
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def shift_month(month, n):
    """shift_month("2026-01", -1) -> "2025-12" """
    y, m = map(int, month.split("-"))
    total = y * 12 + m - 1 + n
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def read_shortlist(cfg):
    path = cfg.data.data_dir / "shortlist.csv"
    if not path.exists():
        raise SystemExit("No shortlist yet. Run: python shortlist.py")
    return read_picks(path)


def read_picks(path):
    """{month: [symbols, most liquid first]}"""
    out = {}
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            out.setdefault(r["month"], []).append(r["symbol"])
    return out


def candle_file(cfg, symbol, month):
    return cfg.data.data_dir / "minute" / symbol / f"{month}.csv"
``````

## nse-intraday/net.py

Internet connections that try IPv4 first, for networks where IPv6 hangs.

<!-- FILE: nse-intraday/net.py | SHA256: 0a2a03ec8e5c6a4f8735a0ed619fb9038d85fa5e8f9291a9f652822bd157252d -->
``````python
"""Internet connections that try IPv4 before IPv6.

On some networks IPv6 addresses never answer. Python tries them first and waits about
20 seconds for each, on every request. IPv6 is still used if IPv4 fails.
"""
import http.client
import socket
import urllib.request


def connect(address, timeout=30, source_address=None):
    """Like socket.create_connection, with IPv4 addresses first."""
    found = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
    error = None
    for family, kind, proto, _, where in sorted(found, key=lambda x: x[0] != socket.AF_INET):
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(where)
            return sock
        except OSError as e:
            sock.close()
            error = error or e                                # the IPv4 problem is the useful one
    raise error or OSError("no address found")


class _Connection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = connect


class _Handler(urllib.request.HTTPSHandler):
    def https_open(self, request):
        return self.do_open(_Connection, request, context=self._context)


urlopen = urllib.request.build_opener(_Handler).open
``````

## nse-intraday/strategy.py

Trading rules: direction, pullback zone, rejection candle and second push.

<!-- FILE: nse-intraday/strategy.py | SHA256: 3c1de5f4e0d5e54f61f350231a6791fdd4427f944a2f1e5bd51c6c8c94c3fe3a -->
``````python
"""Trading rules, adapted from orderflow_bot.py to one-minute candles.

Written once for longs. Shorts use the same code on mirrored (negated) prices.
Candles cannot show who was the aggressor, so the original's delta and 400%
imbalance checks, and its delta-based early exit, are left out.
"""
import math
from collections import defaultdict, namedtuple
from statistics import mean, median

Candle = namedtuple("Candle", "m o h l c v")          # m = minutes since midnight, IST
Value = namedtuple("Value", "val poc vah")
Signal = namedtuple("Signal", "side stop target")     # real prices
# value and before are mirrored for shorts. before = the previous session's candles, or empty
Context = namedtuple("Context", "side value adr slot_volume before", defaults=[()])


def mirror(c):
    return Candle(c.m, -c.o, -c.l, -c.h, -c.c, c.v)


def merge(candles):
    return Candle(candles[0].m, candles[0].o, max(c.h for c in candles),
                  min(c.l for c in candles), candles[-1].c, sum(c.v for c in candles))


def profile(candles, row):
    """Volume by price row, spreading each candle evenly over its range."""
    out = defaultdict(float)
    for c in candles:
        a, b = math.floor(c.l / row), math.floor(c.h / row)
        for k in range(a, b + 1):
            out[k] += c.v / (b - a + 1)
    return out


def value_area(candles, pct):
    """Expand from the most-traded price until `pct` of the volume is covered."""
    row = candles[-1].c * 0.0005
    prof = profile(candles, row)
    lo = hi = poc = max(prof, key=prof.get)
    kmin, kmax = min(prof), max(prof)
    need, got = pct * sum(prof.values()), prof[poc]
    while got < need and (lo > kmin or hi < kmax):
        up = prof.get(hi + 1, 0.0) if hi < kmax else -1.0
        dn = prof.get(lo - 1, 0.0) if lo > kmin else -1.0
        if up >= dn:
            hi, got = hi + 1, got + up
        else:
            lo, got = lo - 1, got + dn
    return Value(lo * row, (poc + 0.5) * row, (hi + 1) * row)


def make_context(days, s):
    """Direction and normal activity from PRIOR days only. None = no trade today."""
    if len(days) < s.history_days:
        return None
    days = days[-s.history_days:]
    a, b = value_area(days[-2], s.value_area), value_area(days[-1], s.value_area)
    if b.val > a.val and b.vah > a.vah:
        side = 1
    elif b.val < a.val and b.vah < a.vah:
        side, b = -1, Value(-b.vah, -b.poc, -b.val)
    else:
        return None
    slots = defaultdict(list)
    for day in days:
        total = defaultdict(float)
        for c in day:
            total[c.m // 5] += c.v
        for k, v in total.items():
            slots[k].append(v)
    adr = mean(max(c.h for c in d) - min(c.l for c in d) for d in days)
    before = ()
    if s.leg_start == "previous":                             # minutes before midnight are negative
        before = tuple((c if side > 0 else mirror(c))._replace(m=c.m - 1440) for c in days[-1])
    return Context(side, b, adr, {k: median(v) for k, v in slots.items()}, before)


class Setup:
    """Follows one stock for one day. Feed it each closed minute candle in order."""

    def __init__(self, ctx, s):
        self.ctx, self.s = ctx, s
        self.run_min, self.hi, self.lo = math.inf, -math.inf, None
        self.top = self.bottom = self.hi_m = self.touch_m = None
        self.dead = False
        self.five, self.bars = [], []
        self.reset()
        for c in ctx.before:                                  # the move may begin in this session,
            self._track(c)                                    # but a setup can only confirm today
            if self.five and self.five[0].m // 5 != c.m // 5:
                self.bars.append(merge(self.five))
                self.five = []
            self.five.append(c)
        if self.five:
            self.bars.append(merge(self.five))
            self.five = []

    def reset(self):
        self.absorb = self.retest = None
        self.retest_count = 0

    def on_minute(self, candle):
        """Return a Signal if this candle completes the setup, else None."""
        c = candle if self.ctx.side > 0 else mirror(candle)
        if self.five and self.five[0].m // 5 != c.m // 5:     # missing minute at the boundary
            self._close_bar()
        self._track(c)
        signal = self._retest(c) if self.absorb else None
        self.five.append(c)
        if c.m % 5 == 4:
            self._close_bar()
        return signal

    def _track(self, c):
        """The leg (today's, or since the previous session), pullback zone and invalidation."""
        self.run_min = min(self.run_min, c.l)
        if c.h > self.hi:                                     # new extreme = new leg
            self.hi, self.lo, self.hi_m = c.h, self.run_min, c.m
            leg = self.hi - self.lo
            self.top = self.hi - self.s.fib_top * leg
            self.bottom = self.hi - self.s.fib_bottom * leg
            self.touch_m, self.dead = None, False
            self.reset()
            return
        if self.touch_m is None and c.l <= self.top:
            self.touch_m = c.m
        if not self.dead and c.l < self.bottom:
            self.dead = True
            self.reset()

    def _in_zone(self, low):
        if self.touch_m is None:                              # no pullback since the latest high
            return False
        if self.dead or self.hi - self.lo < self.s.min_leg_range * self.ctx.adr:
            return False
        v = self.ctx.value
        outside = self.top < v.val
        if self.s.zone_location == "outside":
            outside = outside or self.bottom > v.vah
        return outside and self.bottom <= low <= self.top

    def _internal_swing(self):
        """A swing low between the leg's high and the first touch of the zone."""
        lows = [b.l for b in self.bars
                if b.m // 5 >= self.hi_m // 5 and b.m // 5 <= self.touch_m // 5]
        return any(lows[i - 1] > lows[i] < lows[i + 1] for i in range(1, len(lows) - 1))

    def _close_bar(self):
        parts, self.five = self.five, []
        bar = merge(parts)
        self.bars.append(bar)
        if self.absorb:
            self.retest_count += 1
            self.retest = None
            if self.retest_count >= self.s.retest_bars:
                self.reset()
            return
        if len(parts) == 5 and self._in_zone(bar.l) and self._rejected(bar, parts):
            self.absorb = bar

    def _rejected(self, bar, parts):
        """Busy candle, heavy trade at its low, and it closed up."""
        normal = self.ctx.slot_volume.get(bar.m // 5)
        if not normal or bar.v < self.s.min_volume_ratio * normal or bar.c <= bar.o:
            return False
        if not self._internal_swing():
            return False
        row = (bar.h - bar.l) / 30
        prof = profile(parts, row)
        edge = bar.l + self.s.extreme_frac * (bar.h - bar.l)
        at_low = sum(v for k, v in prof.items() if (k + 0.5) * row <= edge)
        poc = (max(prof, key=prof.get) + 0.5) * row
        return at_low >= self.s.extreme_vol_share * bar.v and poc <= (bar.h + bar.l) / 2

    def _retest(self, c):
        """A second push down that holds above the first low, then turns up."""
        if c.l <= self.absorb.l:
            self.reset()
            return None
        if self.retest is None:
            self.retest = [c.o, c.l]
        self.retest[1] = min(self.retest[1], c.l)
        start, low = self.retest
        if c.c > start and c.c > c.o and start - low >= self.s.min_pullback_range * self.ctx.adr:
            buffer, side = self.s.buffer_range * self.ctx.adr, self.ctx.side
            signal = Signal(side, side * (self.absorb.l - buffer), side * (self.hi - buffer))
            self.reset()
            return signal
        return None
``````

## nse-intraday/orderflow.py

Order-flow rules estimated from recordings, and a check of each recorded day. Doesn't affect trades yet.

<!-- FILE: nse-intraday/orderflow.py | SHA256: becf027da1c4fd0f61b8c12c5bb4f0884e7bb052111549be3e470b701ba6fd75 -->
``````python
"""Order flow estimated from recorded Kite prices, ported from the MNQ order-flow bot.

    python orderflow.py                 check the newest recorded day
    python orderflow.py 2026-12-28      check one day

IMPORTANT: Kite sends price snapshots, not every trade. All volume between two snapshots
is given to one side, so delta and imbalances here are ESTIMATES. Nothing in this file
affects trading or the backtest yet.

Written once for longs. For shorts, use the same rules on bar.mirror().
"""
import argparse
import csv
import gzip
import re
import zlib
from collections import namedtuple

import settings

OPEN = 555                                            # 09:15
GAP_MS = 15_000                                       # silence from ALL stocks = lost connection
FIELDS = (["received_ms", "symbol", "exchange_ts", "trade_ts", "price", "last_qty", "volume",
           "total_buy_qty", "total_sell_qty"]
          + [f"{side}{i}_{x}" for side in ("bid", "ask") for i in range(1, 6)
             for x in ("price", "qty", "orders")])

# m = minute of the day, side: 1 buyer, -1 seller, 0 unknown. gap = some data before it was lost
Tick = namedtuple("Tick", "symbol m price size side gap")


def minute_of(ts):
    """Minutes since midnight in India, from epoch seconds."""
    return (int(ts) + 19800) % 86400 // 60


class TickClassifier:
    """Was the aggressor a buyer (+1) or a seller (-1)?"""

    def __init__(self):
        self.bid = self.ask = self.last = None
        self.prev_side = 0

    def quote(self, bid, ask):
        """The best prices BEFORE the next trade. Zero means that side is empty."""
        self.bid, self.ask = bid or None, ask or None

    def side(self, price):
        if self.ask is not None and price >= self.ask:
            s = 1
        elif self.bid is not None and price <= self.bid:
            s = -1
        elif self.last is None or price == self.last:
            s = self.prev_side
        else:
            s = 1 if price > self.last else -1
        self.last, self.prev_side = price, s
        return s


class FlowBar:
    """Candle plus footprint: aggressive sell and buy volume in every price row."""

    def __init__(self, m, row, partial=False):
        self.m, self.row, self.partial = m, row, partial
        self.o = self.h = self.l = self.c = None
        self.v = self.delta = self.unknown = 0.0
        self.fp = {}                                  # row number -> [sell, buy]

    def add(self, price, size, side):
        if self.o is None:
            self.o = self.h = self.l = price
        self.h, self.l, self.c = max(self.h, price), min(self.l, price), price
        self.v += size
        self.delta += side * size
        cell = self.fp.setdefault(round(price / self.row), [0.0, 0.0])
        if side == 0:                                 # unknown aggressor: split it
            self.unknown += size
            cell[0] += size / 2
            cell[1] += size / 2
        else:
            cell[side > 0] += size

    def mirror(self):
        b = FlowBar(self.m, self.row, self.partial)
        b.o, b.h, b.l, b.c = -self.o, -self.l, -self.h, -self.c
        b.v, b.delta, b.unknown = self.v, -self.delta, self.unknown
        b.fp = {-k: [buy, sell] for k, (sell, buy) in self.fp.items()}
        return b

    def poc(self):
        return max(self.fp, key=lambda k: sum(self.fp[k])) * self.row

    def low_extreme(self, frac):
        """(volume, delta) traded in the lowest `frac` of the candle."""
        top = self.l + frac * (self.h - self.l)
        cells = [c for k, c in self.fp.items() if k * self.row <= top]
        sell, buy = sum(c[0] for c in cells), sum(c[1] for c in cells)
        return sell + buy, buy - sell

    def buy_imbalances(self, ratio, min_vol):
        """Diagonal imbalances: buyers in a row vs sellers one row below."""
        return sum(1 for k, (_, b) in self.fp.items()
                   if b >= min_vol and b >= ratio * max(self.fp.get(k - 1, (0, 0))[0], 1))


# -- the video's rules -------------------------------------------------------- #
def absorbed(bar, strategy, flow):
    """Heavy, aggressive selling at the candle's low that got no result."""
    if bar.partial or not bar.v:
        return False
    vol, delta = bar.low_extreme(strategy.extreme_frac)
    return (vol >= strategy.extreme_vol_share * bar.v
            and delta <= flow.extreme_delta * vol
            and bar.poc() <= (bar.h + bar.l) / 2)


def buyers_took_over(since_low, candle_volume, flow):
    """After the second push fails: net buying with strong imbalances since that low."""
    return (since_low.delta > 0
            and since_low.buy_imbalances(flow.imbalance_ratio,
                                         flow.imbalance_min_share * candle_volume)
            >= flow.min_imbalances)


def effort_result(bar, prev, entry, value_low, reclaimed):
    """Manage an open trade. Returns (what to do, whether price has regained value).

    "exit" or "breakeven" when buyers push without result, "trail" when they succeed.
    """
    effort, progress = bar.delta > 0, bar.c > prev.c
    reclaimed = reclaimed or bar.c > value_low
    if effort and not reclaimed and (bar.h >= value_low or not progress):
        return ("breakeven" if bar.c > entry else "exit"), reclaimed
    if effort and progress and reclaimed:
        return "trail", reclaimed
    return None, reclaimed


# -- recordings ---------------------------------------------------------------- #
def tick_folder(cfg):
    return cfg.data.data_dir / "ticks"


def day_files(cfg, day):
    """A day has one file per program start: DAY.1.csv.gz, DAY.2.csv.gz, ..."""
    return sorted(tick_folder(cfg).glob(f"{day}.*.csv.gz"), key=lambda p: int(p.name.split(".")[1]))


def read_rows(path):
    """Rows of one file. A file cut off by a crash gives everything before the damage."""
    with gzip.open(path, "rt", newline="") as f:
        try:
            for r in csv.DictReader(f):
                if None in r.values():
                    return
                yield r
        except (EOFError, zlib.error, gzip.BadGzipFile):
            return


def ticks(paths):
    """Turn snapshots into trades: size is the rise in the day's volume."""
    flow, volume, waiting, last = {}, {}, set(), None
    for path in paths:
        last = None                                   # the program restarted: data was lost
        for r in read_rows(path):
            sym, now, price = r["symbol"], int(r["received_ms"]), float(r["price"])
            m, total = minute_of(r["trade_ts"]), int(r["volume"])
            if last is None or now - last > GAP_MS:
                waiting = set(flow)                   # every stock may have missed trades
            last = now
            c = flow.get(sym)
            size = total - volume.get(sym, 0)
            if c is None:
                c = flow[sym] = TickClassifier()
                gap = True                            # joined late: size covers the whole day
                size = 0
                if m >= OPEN:
                    waiting.add(sym)
            else:
                gap = sym in waiting
            if m >= OPEN and size > 0:
                side = c.side(price)
                yield Tick(sym, m, price, size, 0 if gap else side, gap)
                waiting.discard(sym)
            volume[sym] = max(total, volume.get(sym, 0))
            c.quote(float(r["bid1_price"]), float(r["ask1_price"]))


def flow_bars(trades, flow, minutes=5):
    """{symbol: [FlowBar]}"""
    out = {}
    for t in trades:
        bars = out.setdefault(t.symbol, [])
        start = t.m - t.m % minutes
        if t.gap and bars:                            # the loss may have begun in this candle
            bars[-1].partial = True
        if not bars or start > bars[-1].m:
            row = bars[-1].row if bars else max(0.05, round(t.price * flow.row_pct / 5) * 0.05)
            bars.append(FlowBar(start, row))
        if t.gap:
            bars[-1].partial = True
        bars[-1].add(t.price, t.size, t.side)
    return out


def report(cfg, day):
    paths = day_files(cfg, day)
    if not paths:
        raise SystemExit(f"Nothing recorded for {day}.")
    print(f"{day}: {len(paths)} file(s). Buyer/seller split is an estimate.\n")
    print(f"{'Stock':<14}{'Candles':>8}{'Damaged':>9}{'Unclear':>9}{'Delta':>8}  Absorption candles")
    for sym, bars in sorted(flow_bars(ticks(paths), cfg.orderflow).items()):
        total = sum(b.v for b in bars)
        found = [f"{b.m // 60:02d}:{b.m % 60:02d} {name}" for b in bars
                 for name, x in (("sellers", b), ("buyers", b.mirror()))
                 if absorbed(x, cfg.strategy, cfg.orderflow)]
        print(f"{sym:<14}{len(bars):>8}{sum(b.partial for b in bars):>9}"
              f"{sum(b.unknown for b in bars) / total:>9.0%}{sum(b.delta for b in bars) / total:>+8.0%}"
              f"  {', '.join(found[:6])}{' ...' if len(found) > 6 else ''}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("day", nargs="?", help="YYYY-MM-DD (default: the newest)")
    args = ap.parse_args()
    cfg = settings.load()
    days = sorted({p.name[:10] for p in tick_folder(cfg).glob("*.csv.gz")})
    if args.day and not re.fullmatch(r"\d{4}-\d\d-\d\d", args.day):
        raise SystemExit("Write the day as YYYY-MM-DD.")
    if not args.day and not days:
        raise SystemExit("Nothing recorded yet. Run: python recorder.py")
    report(cfg, args.day or days[-1])


if __name__ == "__main__":
    main()
``````

## nse-intraday/engine.py

Position size, charges, stops and trade handling. Shared by the backtest and paper trading.

<!-- FILE: nse-intraday/engine.py | SHA256: fd4612b97f9ed0f25cd48d2d94c056accc125fb37da48d52557ff1e4c966203c -->
``````python
"""Trade handling shared by the backtest and paper trading, so both follow the same rules."""
from collections import Counter

from strategy import Setup, merge, mirror

TRADE_FIELDS = ["date", "symbol", "side", "in", "out", "qty", "entry", "stop", "target", "exit",
                "reason", "charges", "pnl", "r"]


def hhmm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


# -- costs and size --------------------------------------------------------- #
def charges(buy_value, sell_value, c):
    """All Zerodha and statutory charges for one intraday round trip."""
    turnover = buy_value + sell_value
    brokerage = sum(min(v * c.brokerage_pct / 100, c.brokerage_max) for v in (buy_value, sell_value))
    exchange, sebi = turnover * c.transaction_pct / 100, turnover * c.sebi_pct / 100
    return (brokerage + exchange + sebi + (brokerage + exchange + sebi) * c.gst_pct / 100
            + sell_value * c.stt_sell_pct / 100 + buy_value * c.stamp_buy_pct / 100)


def net_pnl(side, qty, entry, exit_, costs):
    buy, sell = (entry, exit_) if side > 0 else (exit_, entry)
    fees = charges(buy * qty, sell * qty, costs)
    return (exit_ - entry) * side * qty - fees, fees


def size(side, entry, stop, risk, costs):
    """Largest quantity whose loss at the stop, with costs, stays inside the limit."""
    stop_fill = stop - side * stop * costs.slippage_pct / 100
    qty = int(risk.max_position_value / entry)
    while qty > 0:
        loss = -net_pnl(side, qty, entry, stop_fill, costs)[0]
        if loss <= risk.risk_per_trade:
            return qty
        qty = min(qty - 1, int(qty * risk.risk_per_trade / loss))
    return 0


# -- one open trade --------------------------------------------------------- #
class Position:
    """Prices are mirrored for shorts, so 'up' is always profit."""

    def __init__(self, symbol, ctx, qty, entry, signal, minute, cfg):
        self.symbol, self.ctx, self.qty, self.minute, self.cfg = symbol, ctx, qty, minute, cfg
        self.side = ctx.side
        self.entry = entry * self.side
        self.stop = self.first_stop = signal.stop * self.side
        self.target = signal.target * self.side
        self.stop_note = "stop"
        self.five, self.prev, self.last = [], None, None

    def step(self, candle):
        """Return (real exit price, reason) or None. The stop is checked before the target."""
        x = candle if self.side > 0 else mirror(candle)
        self.last = x
        if x.m >= self.cfg.session.flat_time:
            return self._slipped(x.o), "end of day"
        if x.l <= self.stop:
            return self._slipped(min(x.o, self.stop)), self.stop_note
        if x.h > self.target:
            return self.target * self.side, "target"
        self._manage(x)
        return None

    def close_at_last(self):
        return self._slipped(self.last.c if self.last else self.entry), "data ended"

    def _slipped(self, p):
        return (p - abs(p) * self.cfg.costs.slippage_pct / 100) * self.side

    def _raise(self, level, note):
        if level > self.stop:
            self.stop, self.stop_note = level, note

    def _manage(self, x):
        """New stop levels apply from the next minute."""
        v = self.ctx.value
        if v.poc > self.entry and x.h > v.poc:
            self._raise(self.entry, "breakeven")
        if self.five and self.five[0].m // 5 != x.m // 5:
            self._bar(merge(self.five))
            self.five = []
        self.five.append(x)
        if x.m % 5 == 4:
            self._bar(merge(self.five))
            self.five = []

    def _bar(self, bar):
        whole = bar.m // 5 > self.minute // 5                 # began after the entry
        if whole and self.prev and bar.c > self.prev.c and bar.c > self.ctx.value.val:
            self._raise(min(bar.l - self.cfg.strategy.buffer_range * self.ctx.adr, bar.c), "trail")
        self.prev = bar


# -- one day across all shortlisted stocks ---------------------------------- #
class DayEngine:
    """Feed it each closed minute. stocks = [(symbol, context)], most liquid first."""

    def __init__(self, day, stocks, cfg, stats=None, on_open=None, on_close=None):
        self.day, self.cfg = day, cfg
        self.stats = Counter() if stats is None else stats
        self.on_open, self.on_close = on_open, on_close
        self.setups = [(sym, ctx, Setup(ctx, cfg.strategy)) for sym, ctx in stocks]
        self.trades, self.pos, self.pending = [], None, None
        self.halted = None                                    # reason, once entries are blocked
        self.outcome = {}                                     # symbol -> what happened to it

    def __getstate__(self):
        """Saved to disk every minute for crash recovery, without the callbacks."""
        return {**self.__dict__, "on_open": None, "on_close": None}

    def _skip(self, sym, reason):
        self.stats["skipped: " + reason] += 1
        if self.outcome.get(sym) != "traded":
            self.outcome[sym] = "skipped: " + reason

    def limit_reached(self):
        risk = self.cfg.risk
        lost = -sum(t["pnl"] for t in self.trades)
        return (len(self.trades) >= risk.max_trades_per_day
                or lost + risk.risk_per_trade > risk.max_daily_loss)

    def fill(self, m, price):
        """Enter the pending signal at the opening price of minute m."""
        sym, ctx, sig, at = self.pending
        self.pending = None
        cfg = self.cfg
        if m != at + 1:
            return self._skip(sym, "no next candle")
        if self.halted:
            return self._skip(sym, "trading halted")
        entry = price * (1 + sig.side * cfg.costs.slippage_pct / 100)
        risk_pts = (entry - sig.stop) * sig.side
        reward = (sig.target - entry) * sig.side
        qty = size(sig.side, entry, sig.stop, cfg.risk, cfg.costs) if risk_pts > 0 else 0
        if risk_pts <= 0 or reward < cfg.strategy.min_rr * risk_pts:
            return self._skip(sym, "reward/risk too low")
        if qty < 1:
            return self._skip(sym, "stop too wide")
        self.stats["taken"] += 1
        self.outcome[sym] = "traded"
        self.pos = Position(sym, ctx, qty, entry, sig, m, cfg)
        if self.on_open:
            self.on_open(self.pos)

    def close_minute(self, m, candles):
        """candles = {symbol: Candle} for the minute that just ended."""
        if self.pending and self.pending[3] < m:
            self._skip(self.pending[0], "no next candle")
            self.pending = None
        if self.pos and self.pos.symbol in candles:
            result = self.pos.step(candles[self.pos.symbol])
            if result:
                self.record(result, m)
        ses = self.cfg.session
        if m >= ses.entry_end:
            return
        for sym, ctx, setup in self.setups:
            sig = setup.on_minute(candles[sym]) if sym in candles else None
            if sig is None or not ses.entry_start <= m + 1 < ses.entry_end:
                continue
            self.stats["signals"] += 1
            if self.pos or self.pending:
                self._skip(sym, "already in a trade")
            elif self.limit_reached():
                self._skip(sym, "daily limit")
            elif self.halted:
                self._skip(sym, "trading halted")
            else:
                self.pending = (sym, ctx, sig, m)

    def record(self, result, minute):
        """Close the open position at result = (real price, reason)."""
        pos, self.pos = self.pos, None
        price, reason = result
        entry = pos.entry * pos.side
        pnl, fees = net_pnl(pos.side, pos.qty, entry, price, self.cfg.costs)
        planned = (pos.entry - pos.first_stop) * pos.qty
        trade = {
            "date": self.day, "symbol": pos.symbol, "side": "LONG" if pos.side > 0 else "SHORT",
            "in": hhmm(pos.minute), "out": hhmm(minute), "qty": pos.qty,
            "entry": round(entry, 2), "stop": round(pos.first_stop * pos.side, 2),
            "target": round(pos.target * pos.side, 2), "exit": round(price, 2), "reason": reason,
            "charges": round(fees, 2), "pnl": round(pnl, 2), "r": round(pnl / planned, 2)}
        self.trades.append(trade)
        if self.on_close:
            self.on_close(trade)
``````

## nse-intraday/shortlist.py

Picks up to 15 liquid stocks per month from the bhavcopy files.

<!-- FILE: nse-intraday/shortlist.py | SHA256: cc675791bdfba19a3407e1ab5c41e5bc1b5a92e3a9463bb0982d2e4590bf41d9 -->
``````python
"""Step 1: pick liquid stocks for each month, using only earlier bhavcopy data.

    python shortlist.py                            past months, for the backtest
    python shortlist.py --live                     this month, for paper trading
    python shortlist.py --live --month 2027-01     a chosen month
"""
import argparse
import calendar
import csv
import gzip
import io
import os
import re
import traceback
import zipfile
from array import array
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from statistics import median

import cloud
import settings

# The three NSE equity bhavcopy layouts:
# (symbol, series, date, high, low, close, turnover, turnover multiplier)
LAYOUTS = [
    ("SYMBOL", "SERIES", "TIMESTAMP", "HIGH", "LOW", "CLOSE", "TOTTRDVAL", 1),
    ("TCKRSYMB", "SCTYSRS", "TRADDT", "HGHPRIC", "LWPRIC", "CLSPRIC", "TTLTRFVAL", 1),
    ("SYMBOL", "SERIES", "DATE1", "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE", "TURNOVER_LACS", 1e5),
]
DATE_FORMATS = ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%y")


def parse_date(text):
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"unknown date format: {text!r}")


MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def file_month(name):
    """"YYYY-MM" from the date in a file name, or None if it has no clear date."""
    name = name.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for pattern, order in ((r"(?<!\d)(20\d\d)[-_]?(\d\d)[-_]?(\d\d)(?!\d)", (0, 1)),
                           (r"(?<!\d)(\d\d)[-_]?(\d\d)[-_]?(20\d\d)(?!\d)", (2, 1)),
                           (rf"(?<!\d)(\d\d)[-_]?({'|'.join(MONTHS)})[-_]?(20\d\d)(?!\d)", (2, 1))):
        for found in re.findall(pattern, name):
            year, month = (found[i] for i in order)
            month = MONTHS.index(month) + 1 if month in MONTHS else int(month)
            if 1 <= month <= 12:
                return f"{year}-{month:02d}"
    return None


def in_range(name, first_month, last_month):
    """False only when the file name clearly shows another period."""
    month = file_month(name)
    return month is None or first_month <= month <= last_month


def open_texts(folder, first_month, last_month):
    """Yield (name, text stream) for every CSV, including those inside zips."""
    for path in sorted(Path(folder).rglob("*")):
        if not in_range(path.name, first_month, last_month):
            continue
        if path.name.lower().endswith(".csv.gz"):
            with gzip.open(path, "rt", newline="", encoding="utf-8-sig", errors="replace") as f:
                yield str(path), f
        elif path.suffix.lower() == ".csv":
            with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
                yield str(path), f
        elif path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as z:
                for name in z.namelist():
                    if name.lower().endswith(".csv"):
                        with z.open(name) as raw:
                            yield f"{path}/{name}", io.TextIOWrapper(
                                raw, encoding="utf-8-sig", errors="replace", newline="")


def by_day(packed):
    """{day number: (turnover, range %, close)}"""
    return {packed[i]: tuple(packed[i + 1:i + 4]) for i in range(0, len(packed), 4)}


def join_renamed(data, seen):
    """Move days saved under an old symbol to the company's newest one, matched by ISIN.

    seen = {symbol: (last day, ISIN)}. Kite only knows the newest symbol.
    """
    newest = {}
    for symbol, (day, isin) in seen.items():
        if isin and day > newest.get(isin, (0, ""))[0]:
            newest[isin] = (day, symbol)
    for old, (day, isin) in seen.items():
        new = newest[isin][1] if isin else old
        if new != old:
            for symbols in data.values():
                if old in symbols:
                    symbols[new].extend(symbols.pop(old))


def read_bhavcopy(folder, first_month, last_month):
    """Return ({month: {symbol: packed days}}, unreadable files with their columns).

    Days are packed into arrays so that years of data fit in a 1 GB VM.
    """
    seen = {}
    out = defaultdict(lambda: defaultdict(lambda: array("d")))
    bad, dates = [], {}
    for name, stream in open_texts(folder, first_month, last_month):
        rows = csv.reader(stream)
        head = {h.strip().upper(): i for i, h in enumerate(next(rows, []))}
        layout = next((x for x in LAYOUTS if all(c in head for c in x[:7])), None)
        if layout is None:
            bad.append(f"{name} (columns: {', '.join(head)[:300]})")
            continue
        sym, ser, day, hi, lo, close, value = (head[c] for c in layout[:7])
        isin = head.get("ISIN")
        for r in rows:
            if len(r) <= max(sym, ser, day, hi, lo, close, value) or r[ser].strip() != "EQ":
                continue
            text = r[day].strip()
            if text not in dates:
                dates[text] = parse_date(text)
            d = dates[text]
            month = f"{d:%Y-%m}"
            if not first_month <= month <= last_month:
                continue
            try:
                h, l, c, v = float(r[hi]), float(r[lo]), float(r[close]), float(r[value])
            except ValueError:
                continue
            if c > 0:
                name = r[sym].strip()
                out[month][name].extend((d.toordinal(), v * layout[7], 100 * (h - l) / c, c))
                if isin is not None and d.toordinal() >= seen.get(name, (0, ""))[0]:
                    seen[name] = (d.toordinal(), r[isin].strip())
    join_renamed(out, seen)
    return out, bad


def pick(data, month, s):
    """Most-traded qualifying symbols for `month`, or None if the history is too thin."""
    before = [settings.shift_month(month, -i) for i in range(1, s.lookback_months + 1)]
    days = 0
    rows = defaultdict(dict)
    for m in before:
        seen = {d for packed in data.get(m, {}).values() for d in packed[::4]}
        if len(seen) < s.min_days_per_month:
            return None
        days += len(seen)
        for symbol, packed in data[m].items():
            rows[symbol].update(by_day(packed))
    ranked = []
    for symbol, history in rows.items():
        if len(history) < 0.9 * days:
            continue
        price = history[max(history)][2]
        if (s.min_price <= price <= s.max_price
                and median(v[1] for v in history.values()) >= s.min_range_pct):
            ranked.append((-median(v[0] for v in history.values()), symbol))
    return [symbol for _, symbol in sorted(ranked)[:s.size]]


def last_completed_month(today=None):
    return settings.shift_month(f"{today or date.today():%Y-%m}", -1)


def bhavcopy_folder(cfg, first_month, last_month):
    """The local folder, or on the VM a copy of the needed files from the bhavcopy bucket."""
    bucket = os.environ.get("BHAVCOPY_BUCKET")
    if bucket and cloud.enabled():
        folder = cfg.data.data_dir / "bhavcopy"
        folder.mkdir(parents=True, exist_ok=True)
        n = cloud.sync(os.environ.get("BHAVCOPY_PREFIX", ""), folder,
                       lambda name: in_range(name, first_month, last_month), bucket)
        print(f"{n} new bhavcopy files copied from the bucket", flush=True)
        return folder
    folder = cfg.data.bhavcopy_dir
    if not folder or not Path(folder).is_dir():
        raise SystemExit("Set bhavcopy_dir in config.toml to your bhavcopy folder first.")
    return folder


def write_picks(path, picks):
    """Replaces the file in one step, because the recorder may be reading it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["month", "rank", "symbol"])
        for m, symbols in sorted(picks.items()):
            w.writerows((m, i, x) for i, x in enumerate(symbols, 1))
    settings.replace(tmp, path)


def build_live(cfg, month=None):
    """Pick one month's stocks for paper trading, keeping months picked earlier."""
    month = month or f"{date.today():%Y-%m}"
    back = settings.shift_month(month, -cfg.shortlist.lookback_months)
    last = settings.shift_month(month, -1)
    data, bad = read_bhavcopy(bhavcopy_folder(cfg, back, last), back, last)
    newest = max((d for p in data.get(last, {}).values() for d in p[::4]), default=0)
    y, m = map(int, last.split("-"))
    month_end = date(y, m, calendar.monthrange(y, m)[1]).toordinal()
    chosen = pick(data, month, cfg.shortlist) if newest >= month_end - 5 else None
    if not chosen:
        raise SystemExit(f"Cannot pick stocks for {month}: complete bhavcopy data is needed "
                         f"from {back} to {last}."
                         + (f" Newest day found: {date.fromordinal(int(newest))}." if newest else "")
                         + (f" Unreadable file: {bad[0]}" if bad else ""))
    path = cfg.data.data_dir / "live_shortlist.csv"
    picks = settings.read_picks(path) if path.exists() else {}
    write_picks(path, {**picks, month: chosen})
    print(f"{month}: {', '.join(chosen)}\n-> {path}")
    return chosen


def for_month(cfg, month, tg):
    """This month's stocks, picked now from the bhavcopy files if that isn't done yet."""
    path = cfg.data.data_dir / "live_shortlist.csv"
    cloud.download("live_shortlist.csv", path)
    picks = settings.read_picks(path).get(month) if path.exists() else None
    if picks:
        return picks
    try:
        picks = build_live(cfg, month)
        tg.send(f"New shortlist for {month}: {', '.join(picks)}")
        cloud.upload(path, "live_shortlist.csv")
    except (Exception, SystemExit) as e:
        traceback.print_exc()
        tg.send(f"MONTHLY SHORTLIST PROBLEM: {str(e)[:1000]}")
    return picks


def build(cfg, today=None):
    last = last_completed_month(today)
    end = min(cfg.data.end_month or last, last)
    months = [settings.shift_month(end, -i) for i in range(cfg.data.years * 12 - 1, -1, -1)]
    first = settings.shift_month(months[0], -cfg.shortlist.lookback_months)
    data, bad = read_bhavcopy(bhavcopy_folder(cfg, first, end), first, end)
    if bad:
        print(f"Skipped {len(bad)} files with an unrecognised layout, e.g. {bad[0]}")
    picks, skipped = {}, []
    for m in months:
        chosen = pick(data, m, cfg.shortlist)
        if chosen:
            picks[m] = chosen
        else:
            skipped.append(m)
    if skipped:
        print(f"WARNING: no shortlist for {len(skipped)} months (missing bhavcopy data or no "
              f"qualifying stock): {', '.join(skipped)}")
    if not picks:
        raise SystemExit("No month could be shortlisted. Check the bhavcopy files and dates."
                         + (f" Unreadable file: {bad[0]}" if bad else ""))
    path = cfg.data.data_dir / "shortlist.csv"
    write_picks(path, picks)
    print(f"{len(picks)} months, {len({x for v in picks.values() for x in v})} different stocks "
          f"-> {path}")
    return picks


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="pick stocks for paper trading")
    ap.add_argument("--month", help="YYYY-MM, with --live")
    args = ap.parse_args()
    if args.live:
        build_live(settings.load(), args.month)
    else:
        build(settings.load())
``````

## nse-intraday/kite_data.py

Kite login, minute candle download and live quotes. Read-only: it has no order code.

<!-- FILE: nse-intraday/kite_data.py | SHA256: 0f7fff89e8f7a1f95cf4cae38ee56812703d2e6afe7b69808d3d4f89ec1ff05c -->
``````python
"""Step 2: log in to Kite yourself, then download minute candles for the shortlist.

    python kite_data.py --plan     show how many requests are needed, no login
    python kite_data.py            log in and download (safe to stop and re-run)

Needs the KITE_API_KEY and KITE_API_SECRET environment variables. The access token
is kept in memory only. This script only reads data; it cannot place orders.
"""
import argparse
import calendar
import csv
import getpass
import gzip
import hashlib
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

import cloud
import net
import settings

API = "https://api.kite.trade"
SPACING = 0.36            # seconds between requests; Kite allows 3 per second


class KiteError(SystemExit):
    """Ends a command-line script with a clear message; the trading program catches it."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.status = code


class Kite:
    def __init__(self, key, token=None):
        self.key, self.token, self.last = key, token, 0.0

    def request(self, path, form=None, tries=5, timeout=30):
        headers = {"X-Kite-Version": "3"}
        if self.token:
            headers["Authorization"] = f"token {self.key}:{self.token}"
        body = urllib.parse.urlencode(form).encode() if form else None
        for attempt in range(tries):
            time.sleep(max(0, self.last + SPACING - time.monotonic()))
            self.last = time.monotonic()
            try:
                req = urllib.request.Request(API + path, body, headers)
                with net.urlopen(req, timeout=timeout) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code != 429 and e.code < 500:
                    try:
                        message = json.loads(e.read()).get("message", "")
                    except ValueError:
                        message = ""
                    hint = " Log in to Kite again." if e.code == 403 else ""
                    raise KiteError(f"Kite refused the request ({e.code}): {message}{hint}", e.code)
                error = e
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                error = e
            if attempt + 1 < tries:
                time.sleep(2 ** attempt)
        raise KiteError(f"Kite is not reachable: {error}")

    def login(self, secret, request_token):
        checksum = hashlib.sha256((self.key + request_token + secret).encode()).hexdigest()
        reply = self.request("/session/token", {
            "api_key": self.key, "request_token": request_token, "checksum": checksum})
        self.token = json.loads(reply)["data"]["access_token"]

    def instruments(self):
        """{symbol: instrument token} for NSE shares."""
        raw = self.request("/instruments/NSE")
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return {r["tradingsymbol"]: r["instrument_token"]
                for r in csv.DictReader(io.StringIO(raw.decode()))
                if r["segment"] == "NSE" and r["instrument_type"] == "EQ"}

    def candles(self, token, month):
        y, m = map(int, month.split("-"))
        return self.candles_between(token, f"{month}-01", f"{month}-{calendar.monthrange(y, m)[1]}")

    def candles_between(self, token, first_day, last_day, tries=5):
        query = urllib.parse.urlencode({
            "from": f"{first_day} 00:00:00", "to": f"{last_day} 23:59:59"})
        reply = self.request(f"/instruments/historical/{token}/minute?{query}", tries=tries)
        return json.loads(reply)["data"]["candles"]

    def quotes(self, symbols):
        """{symbol: quote}. One quick try: the caller polls every second."""
        query = urllib.parse.urlencode([("i", f"NSE:{s}") for s in symbols])
        data = json.loads(self.request(f"/quote?{query}", tries=1, timeout=10))["data"]
        return {k.split(":", 1)[1]: v for k, v in data.items()}

    def check_login(self):
        self.request("/user/profile")


def sign_in():
    """Ask the user to log in through their own browser. Returns a logged-in Kite."""
    key = cloud.secret("kite-api-key", "KITE_API_KEY")
    secret = cloud.secret("kite-api-secret", "KITE_API_SECRET")
    if not key or not secret:
        raise SystemExit("Set KITE_API_KEY and KITE_API_SECRET first.")
    print("\n1. Open this link and log in:\n"
          f"   https://kite.zerodha.com/connect/login?v=3&api_key={urllib.parse.quote(key)}\n"
          "2. Copy the request_token value from the address you are sent to.")
    kite = Kite(key)
    kite.login(secret, getpass.getpass("3. Paste it here (hidden): ").strip())
    return kite


def needed(cfg):
    """(symbol, month) pairs not downloaded yet: each traded month and the one before it."""
    want = {(s, m) for month, symbols in settings.read_shortlist(cfg).items()
            for s in symbols for m in (settings.shift_month(month, -1), month)}
    return sorted(x for x in want if not settings.candle_file(cfg, *x).exists())


def restore(cfg):
    """On a new VM, fetch the candles that were downloaded earlier from the bucket."""
    if cloud.enabled():
        want = {f"{s}/{m}.csv" for s, m in needed(cfg)}
        if want:
            cloud.sync("minute/", cfg.data.data_dir / "minute", want.__contains__)


def save(path, candles):
    """Write to a temporary file first, so a stopped run never leaves half a month."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ts", "open", "high", "low", "close", "volume"])
        w.writerows([c[0][:19], *c[1:6]] for c in candles)
    settings.replace(tmp, path)


def download(cfg, kite):
    todo = needed(cfg)
    tokens = kite.instruments()
    missing = sorted({s for s, _ in todo if s not in tokens})
    todo = [x for x in todo if x[0] in tokens]
    empty = []
    for i, (symbol, month) in enumerate(todo, 1):
        candles = kite.candles(tokens[symbol], month)
        path = settings.candle_file(cfg, symbol, month)
        save(path, candles)
        cloud.upload(path, f"minute/{symbol}/{month}.csv")
        if not candles:
            empty.append(f"{symbol} {month}")
        if i % 25 == 0 or i in (1, len(todo)):
            print(f"{i}/{len(todo)} downloaded", flush=True)
    if missing:
        print(f"WARNING: not on Kite now (delisted or renamed), so left out of the test: "
              f"{', '.join(missing)}")
    if empty:
        print(f"WARNING: Kite had no candles for {len(empty)} stock-months, "
              f"e.g. {', '.join(empty[:5])}")
    return missing, empty


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true", help="only count the requests")
    args = ap.parse_args()
    cfg = settings.load()
    n = len(needed(cfg))
    print(f"{n} requests needed, at least {n * SPACING / 60:.1f} minutes at Kite's rate limit.")
    if args.plan or not n:
        return
    download(cfg, sign_in())


if __name__ == "__main__":
    main()
``````

## nse-intraday/backtest.py

Simulates the strategy on saved candles and prints the report. `--final` is the one-time test.

<!-- FILE: nse-intraday/backtest.py | SHA256: c34c0336d7190f493c33620dfb7256d7a7ba3f74dfc306c63811d9e9d62cf9d4 -->
``````python
"""Step 3: simulate the strategy on the downloaded candles.

    python backtest.py            development months only; run as often as you like
    python backtest.py --final    adds the held-back months. ONE USE, after rules are fixed.
"""
import argparse
import csv
import json
from collections import Counter
from statistics import mean, stdev

import cloud
import settings
from engine import TRADE_FIELDS, DayEngine, Position, charges, net_pnl, size  # noqa: F401
from strategy import Candle, make_context


# -- one day ----------------------------------------------------------------- #
def run_day(day, stocks, cfg, stats):
    """stocks = [(symbol, context, today's candles)], most liquid first."""
    engine = DayEngine(day, [(sym, ctx) for sym, ctx, _ in stocks], cfg, stats)
    by_minute = {}
    for sym, _, candles in stocks:
        for c in candles:
            by_minute.setdefault(c.m, {})[sym] = c
    for m in sorted(by_minute):
        candles = by_minute[m]
        if engine.pending and engine.pending[0] in candles:
            engine.fill(m, candles[engine.pending[0]].o)
        engine.close_minute(m, candles)
        if m >= cfg.session.entry_end and engine.pos is None:
            break
    if engine.pos:
        pos = engine.pos
        engine.record(pos.close_at_last(), pos.last.m if pos.last else pos.minute)
    return engine.trades


# -- all months ------------------------------------------------------------- #
def sessions(rows, complete=True):
    """{date: [candles]} from (ts, o, h, l, c, v) rows. Part-day sessions are dropped."""
    days = {}
    for ts, o, h, l, c, v in rows:
        m = settings.minutes(ts[11:16])
        if 555 <= m < 930:                                    # 09:15 to 15:30
            days.setdefault(ts[:10], []).append(
                Candle(m, float(o), float(h), float(l), float(c), float(v)))
    return {d: x for d, x in days.items() if not complete or (len(x) >= 300 and x[0].m == 555)}


def load_month(cfg, symbol, month):
    """One month's sessions, or None if never downloaded."""
    path = settings.candle_file(cfg, symbol, month)
    if not path.exists():
        return None
    with open(path, newline="") as f:
        rows = csv.reader(f)
        next(rows, None)
        return sessions(rows)


def run(cfg, shortlist, months):
    trades, stats, gaps = [], Counter(), []
    for month in months:
        loaded = {}
        for sym in shortlist[month]:
            before = load_month(cfg, sym, settings.shift_month(month, -1))
            now = load_month(cfg, sym, month)
            if not before or not now:
                gaps.append(f"{sym} {month}")
            else:
                loaded[sym] = {**before, **now}
        market = sorted({d for days in loaded.values() for d in days})
        for i, day in enumerate(market):
            if day[:7] != month:
                continue
            prior = market[max(0, i - cfg.strategy.history_days):i]
            stocks = []
            for sym, days in loaded.items():
                if day not in days or any(d not in days for d in prior):
                    continue
                stats["stock-days checked"] += 1
                ctx = make_context([days[d] for d in prior], cfg.strategy)
                if ctx:
                    stats["stock-days with a direction"] += 1
                    stocks.append((sym, ctx, days[day]))
            if stocks:
                trades += run_day(day, stocks, cfg, stats)
    return trades, stats, gaps


# -- report ----------------------------------------------------------------- #
def summarise(name, trades, n_months, cfg):
    """Print one period's results and return its net profit after every cost."""
    fees = n_months * (cfg.costs.subscription_per_month + cfg.costs.vm_per_month)
    net = sum(t["pnl"] for t in trades) - fees
    print(f"\n{name}: {n_months} months, {len(trades)} trades")
    if trades:
        wins = [t["pnl"] for t in trades if t["pnl"] > 0]
        losses = -sum(t["pnl"] for t in trades if t["pnl"] <= 0)
        equity = peak = drawdown = streak = worst = 0
        for t in trades:
            equity += t["pnl"]
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
            streak = streak + 1 if t["pnl"] <= 0 else 0
            worst = max(worst, streak)
        rs = [t["r"] for t in trades]
        error = f" (+/- {1.96 * stdev(rs) / len(rs) ** 0.5:.2f})" if len(rs) > 1 else ""
        print(f"  Win rate {len(wins) / len(trades):.0%} | average {mean(rs):+.2f}R{error}"
              f" | profit factor {sum(wins) / losses if losses else float('inf'):.2f}")
        print(f"  Trades Rs {sum(t['pnl'] for t in trades):+,.0f} after "
              f"Rs {sum(t['charges'] for t in trades):,.0f} charges"
              f" | max drawdown Rs {drawdown:,.0f} | longest losing run {worst}")
    print(f"  Net after Rs {fees:,.0f} Kite and VM costs: Rs {net:+,.0f} "
          f"({net / cfg.risk.capital / n_months:+.1%} of capital per month)")
    return net


def main(argv=None, cfg=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--final", action="store_true", help="use the held-back months (once)")
    args = ap.parse_args(argv)
    cfg = cfg or settings.load()
    shortlist = settings.read_shortlist(cfg)
    months = sorted(shortlist)
    n = cfg.validation.holdout_months
    if len(months) <= n:
        raise SystemExit(f"Need more than {n} shortlisted months; found {len(months)}.")
    develop, held = months[:-n], months[-n:]
    marker = cfg.data.data_dir / "holdout_used.json"
    if args.final and not marker.exists():
        cloud.download("backtest/holdout_used.json", marker)
    if args.final and marker.exists():
        used = json.loads(marker.read_text())
        if set(used["months"]) & set(held):
            raise SystemExit("These held-back months were already used, so they are no longer a "
                             "fair test. Paper trading is the next honest check.")

    trades, stats, gaps = run(cfg, shortlist, months if args.final else develop)
    if not stats["stock-days checked"]:
        raise SystemExit("No usable candles. Run: python kite_data.py")
    if args.final and gaps and {g.split()[-1] for g in gaps} & set(held):
        print("WARNING: some held-back stock-months have no data (listed below).")
    path = cfg.data.data_dir / "trades.csv"
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, TRADE_FIELDS)
        w.writeheader()
        w.writerows(trades)

    summarise("DEVELOPMENT", [t for t in trades if t["date"][:7] in develop], len(develop), cfg)
    passed = None
    if args.final:
        net = summarise("HELD BACK", [t for t in trades if t["date"][:7] in held], len(held), cfg)
        passed = len(trades) >= cfg.validation.min_trades and net > 0
        marker.write_text(json.dumps({"months": held, "net": round(net), "passed": passed}))
        cloud.upload(marker, "backtest/holdout_used.json")
        print(f"\n{'PASS' if passed else 'FAIL'}: needs {cfg.validation.min_trades}+ trades "
              f"(got {len(trades)}) and a held-back profit after all costs (Rs {net:+,.0f}).")
    print("\nSignal funnel:")
    for k, v in stats.items():
        print(f"  {k}: {v:,}")
    if gaps:
        print(f"\nWARNING: {len(gaps)} stock-months had no data and were left out, which can "
              f"flatter results: {', '.join(gaps[:8])}{' ...' if len(gaps) > 8 else ''}")
    print(f"\nTrades saved to {path}")
    return passed


if __name__ == "__main__":
    main()
``````

## nse-intraday/backtest_job.py

Backtest run for the VM: shortlist, download, backtest, then report to Telegram and the bucket.

<!-- FILE: nse-intraday/backtest_job.py | SHA256: 5bb2aebf658620da5b6500f1bd26ba15d6eb4ba542b2a6be0e784e991bb9cbdd -->
``````python
"""Backtest run for the VM: shortlist, missing candles, backtest, report to Telegram and bucket.

On the VM, use:  sudo nse-backtest            (add --final for the one-time final test)
It runs in the background, and the VM switches itself off when it ends.
"""
import argparse
import contextlib
import io
import os
import signal
import sys
import traceback
from datetime import datetime

import backtest
import cloud
import kite_data
import login
import settings
import shortlist
import telegram

# With paper trading or recording on, a run (1 hour at most) must never overlap the trading day.
BLOCKED = (7 * 60, 16 * 60)


class Tee(io.StringIO):
    """Keeps the output for the report and also prints it to the log."""

    def write(self, text):
        sys.__stdout__.write(text)
        return super().write(text)


def blocked(now):
    busy = "true" in (os.environ.get("PAPER_TRADING"), os.environ.get("RECORD_TICKS"))
    return (busy and now.weekday() < 5
            and BLOCKED[0] <= now.hour * 60 + now.minute < BLOCKED[1])


def check(cfg, now, final, need_login):
    """Questions for the user, asked before the background run starts."""
    if blocked(now):
        raise SystemExit("Not on weekdays from 07:00 to 16:00: it could disturb paper trading or recording.")
    if final:
        print("The final test uses the held-back months. It works only ONCE, so the rules and\n"
              "settings must be finished.")
        if input("Type FINAL to continue: ").strip() != "FINAL":
            raise SystemExit("Cancelled.")
    day = f"{now:%Y-%m-%d}"
    if need_login and not login.read(cfg, day):
        login.save(cfg, kite_data.sign_in().token, day)


def work(cfg, now, final, kite=None):
    """Everything that is printed here ends up in the report."""
    shortlist.build(cfg)
    kite_data.restore(cfg)
    todo = kite_data.needed(cfg)
    if todo:
        token = login.read(cfg, f"{now:%Y-%m-%d}")
        if token:
            kite = kite or kite_data.Kite(cloud.secret("kite-api-key", "KITE_API_KEY"), token)
            kite_data.download(cfg, kite)
        elif final:
            raise SystemExit("The final test needs a Kite login, because candles are missing.")
        else:
            print(f"WARNING: {len(todo)} stock-months are not downloaded and there is no Kite "
                  "login today, so only saved candles were tested.")
    backtest.main(["--final"] if final else [], cfg)


def run(cfg, tg, now, final=False, kite=None):
    """Returns True if the backtest finished."""
    name = "final test" if final else "backtest"
    tg.send(f"Started the {name}.")
    out, problem = Tee(), None
    with contextlib.redirect_stdout(out):
        try:
            work(cfg, now, final, kite)
        except SystemExit as e:                               # a clear message for the user
            problem = str(e)
        except Exception as e:
            traceback.print_exc()
            problem = f"{type(e).__name__}: {e}"
        if problem:
            print(f"\nSTOPPED: {problem}")
    folder = cfg.data.data_dir / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    report = folder / f"{'final' if final else 'backtest'}_{now:%Y-%m-%d_%H%M}.txt"
    report.write_text(out.getvalue(), encoding="utf-8")
    files = [report] if problem else [report, cfg.data.data_dir / "trades.csv"]
    if problem:
        tg.send(f"The {name} STOPPED: {problem[:1500]}")
    else:
        text = out.getvalue()
        tg.send(f"The {name} finished.\n{text[max(0, text.find('DEVELOPMENT:')):][:3500]}")
    for path in files:
        tg.send_file(path)
    try:
        for path in files:
            cloud.upload(path, f"backtest/{report.stem}{'' if path == report else '_trades'}"
                               f"{path.suffix}")
    except Exception as e:
        print(f"Report upload failed: {e}", flush=True)
        tg.send("WARNING: the report could not be saved to the bucket.")
    return not problem


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="ask questions only; run nothing")
    ap.add_argument("--no-login", action="store_true", help="use only the saved candles")
    ap.add_argument("--final", action="store_true")
    ap.add_argument("--mode", choices=["normal", "final"], default="normal")
    args = ap.parse_args()
    cfg, now = settings.load(), datetime.now(login.IST)
    final = args.final or args.mode == "final"
    if args.check:
        return check(cfg, now, final, not args.no_login)
    if blocked(now):
        raise SystemExit("Not during trading hours.")

    def time_up(*_):
        raise SystemExit("it reached the 1-hour limit or was stopped. Downloaded candles are kept.")

    signal.signal(signal.SIGTERM, time_up)
    tg = telegram.connect("backtest")
    ok = run(cfg, tg, now, final)
    tg.flush(60)
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
``````

## nse-intraday/trade.py

Paper trading for one day, with alerts, crash recovery and emergency stop. Live mode is refused.

<!-- FILE: nse-intraday/trade.py | SHA256: d338b23fd8cb84a1044237b48fa24512df91bab33d855317dd2f9605bc112f99 -->
``````python
"""Paper trading on live Kite prices. It cannot place real orders.

    python trade.py           run one trading day (start it before 9:15)
    python trade.py --stop    emergency stop: close the open trade, take no more today
"""
import argparse
import os
import pickle
import time
import traceback
from datetime import datetime, timedelta

import cloud
import ledger
import login
import settings
import shortlist
import telegram
from backtest import sessions
from engine import DayEngine, net_pnl
from kite_data import Kite, KiteError
from strategy import Candle, make_context

OPEN = 555                                                    # 09:15
CLOSED_CHECK = 560                                            # no trades by 09:20 = holiday


class Clock:
    def now(self):
        return datetime.now(login.IST)

    def sleep(self, seconds):
        time.sleep(seconds)


def rs(x):
    return f"Rs {x:,.2f}"


class Trader:
    def __init__(self, cfg, kite, tg, clock=None, mode="paper"):
        self.cfg, self.kite, self.tg, self.mode = cfg, kite, tg, mode
        self.clock = clock or Clock()
        self.day = f"{self.clock.now():%Y-%m-%d}"
        self.run_dir = cfg.data.data_dir / "run"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.run_dir / f"{mode}_{self.day}.state"
        self.done_file = self.run_dir / f"{mode}_{self.day}.done"
        self.engine = None
        self.tokens, self.rows = {}, []                       # rows = today's shortlist
        self.done = OPEN - 1                                  # last minute given to the engine
        self.partial = 0                                      # minute we joined halfway through
        self.bars, self.seen = {}, {}
        self.last_trade = ""                                  # newest trade time in any quote
        self.last_good = None
        self.failing = self.limit_told = self.login_told = False

    def minute(self):
        now = self.clock.now()
        return now.hour * 60 + now.minute

    # -- the day ------------------------------------------------------------- #
    def run(self):
        if self.done_file.exists() or self.clock.now().weekday() >= 5:
            print("Nothing to do: weekend, or today is already finished.", flush=True)
            return
        ledger.restore(self.cfg)
        self._load_state()
        if not self.engine and self.minute() >= self.cfg.session.entry_end:
            return self._no_trading("started after the entry window")
        if not self.engine and not shortlist.for_month(self.cfg, self.day[:7], self.tg):
            return self._no_trading(f"no shortlist for {self.day[:7]}")
        if not self._wait_for_login():
            if self.engine:
                return self._finish()
            return self._no_trading("no Kite login")
        if self.engine:
            self.tg.send("Restarted. Catching up on missed prices.")
        else:
            problem = self._prepare()
            if problem:
                return self._no_trading(problem)
        if self._watch():
            self._finish()
        else:
            self.tg.send("Market looks closed today (no trades by 09:20). Not trading.")
            self._mark_done()

    def _wait_for_login(self):
        d = self.cfg.daily
        deadline = self.cfg.session.flat_time if self.engine else d.login_deadline
        now = self.minute()                                   # one now if any were missed
        reminders = sorted({max(m, now) for m in d.login_reminders})
        while True:
            token = login.read(self.cfg, self.day)
            if token and token != self.kite.token:
                self.kite.token = token
                try:
                    self.kite.check_login()
                    return True
                except KiteError as e:
                    if e.status != 403:
                        self.kite.token = None                # network trouble: try again
            m = self.minute()
            if m >= deadline:
                return False
            if reminders and m >= reminders[0]:
                reminders = [x for x in reminders if x > m]
                self.tg.send("Please log in to Kite for today. No login by "
                             f"{deadline // 60:02d}:{deadline % 60:02d} means no trading.")
            self.clock.sleep(5)

    def _prepare(self):
        """Load this month's stocks and decide directions. Returns a problem, or None."""
        picks = settings.read_picks(self.cfg.data.data_dir / "live_shortlist.csv")[self.day[:7]]
        known = self.kite.instruments()
        self.tokens = {s: known[s] for s in picks if s in known}
        today = self.clock.now().date()
        history = {s: sessions(self.kite.candles_between(
            t, today - timedelta(days=30), today - timedelta(days=1))) for s, t in self.tokens.items()}
        market = sorted({d for days in history.values() for d in days})
        prior = market[-self.cfg.strategy.history_days:]
        if len(prior) < self.cfg.strategy.history_days or \
                prior[-1] < f"{today - timedelta(days=7)}":
            return "Kite returned too little recent price history"
        stocks = []
        for rank, s in enumerate(picks, 1):
            days = history.get(s, {})
            ctx = None
            direction = "no data"
            if all(d in days for d in prior):
                ctx = make_context([days[d] for d in prior], self.cfg.strategy)
                direction = {1: "LONG", -1: "SHORT"}[ctx.side] if ctx else "none"
            if ctx:
                stocks.append((s, ctx))
            self.rows.append({"rank": rank, "symbol": s, "direction": direction})
        self.engine = DayEngine(self.day, stocks, self.cfg)
        self._save_state()
        names = {k: [r["symbol"] for r in self.rows if r["direction"] == k]
                 for k in ("LONG", "SHORT", "none", "no data")}
        self.tg.send(f"Shortlist for {self.day}\n"
                     + "\n".join(f"{label}: {', '.join(names[k]) or '-'}" for k, label in (
                         ("LONG", "Long only"), ("SHORT", "Short only"), ("none", "No direction")))
                     + (f"\nNo data: {', '.join(names['no data'])}" if names["no data"] else ""))
        return None

    def _watch(self):
        """Follow prices until square-off. Returns False if the market never opened."""
        e, ses = self.engine, self.cfg.session
        e.on_open, e.on_close = self._opened, self._closed
        self.last_good = self.clock.now()
        while True:
            m = self.minute()
            if m >= ses.flat_time + 2:
                return True
            if (self.run_dir / f"{self.day}.stop").exists() and e.halted != "stopped by you":
                e.halted = "stopped by you"
                self.tg.send("EMERGENCY STOP: no more trades today.")
                if e.pos:
                    e.record((e.pos.close_at_last()[0], "emergency stop"), m)
                self._save_state()
            if m < OPEN:
                self.last_good = self.clock.now()
                self.clock.sleep(1)
                continue
            if not e.pos and not e.pending and (self.done >= ses.entry_end - 1 or (
                    e.halted == "stopped by you")):
                self.clock.sleep(20)                          # nothing left to follow
                continue
            try:
                self._poll(m)
                self.failing = False
            except KiteError as err:
                self._poll_failed(err)
            if not self.last_trade and not self.failing and m >= CLOSED_CHECK:
                return False
            quiet = (self.clock.now() - self.last_good).total_seconds()
            if quiet > self.cfg.daily.data_loss_seconds and not e.halted \
                    and (self.last_trade or self.failing):
                e.halted = "price data lost"
                self.tg.send(f"PRICE DATA LOST for {quiet:.0f} seconds. No new trades today."
                             + (f" {e.pos.symbol} is still open and is managed again as soon as "
                                "prices return." if e.pos else ""))
                self._save_state()
            self.clock.sleep(self.cfg.daily.poll_seconds)

    # -- prices to candles ---------------------------------------------------- #
    def _needed(self):
        """Stocks still being followed."""
        if self.done >= self.cfg.session.entry_end - 1:
            return [self.engine.pos.symbol] if self.engine.pos else []
        return list(self.tokens)

    def _poll(self, m):
        quotes = self.kite.quotes(self._needed())
        newest = self.last_trade
        for sym, q in quotes.items():
            newest = max(newest, self._add_quote(sym, q))
        e = self.engine
        if newest:
            if (not self.last_trade and m > OPEN) or self.done < m - 2:
                self.partial = m                              # late start, restart or data gap
            if self.done < m - 1 and (self.done < m - 2 or self.partial > self.done):
                self._catch_up(m - 1)
            elif self.done == m - 2:
                self._close_minute(m - 1, {s: Candle(m - 1, *b.pop(m - 1))
                                           for s, b in self.bars.items() if m - 1 in b})
            if e.pending and e.pending[3] == m - 1 and m in self.bars.get(e.pending[0], {}):
                e.fill(m, quotes[e.pending[0]]["last_price"])
                self._save_state()
        if newest > self.last_trade:
            self.last_trade, self.last_good = newest, self.clock.now()

    def _add_quote(self, sym, q):
        """Add one price snapshot to its minute. Returns the trade time, or '' if not today's."""
        when = q.get("last_trade_time") or ""
        if when[:10] != self.day or when[11:16] < "09:15":
            return ""
        m, p, day = settings.minutes(when[11:16]), q["last_price"], q["ohlc"]
        if m <= self.done:
            return when
        first = day["open"] if m == OPEN and sym not in self.seen else p
        volume, high, low = self.seen.get(sym, (0, float("-inf"), float("inf")))
        self.seen[sym] = (q["volume"], day["high"], day["low"])
        b = self.bars.setdefault(sym, {}).setdefault(m, [first, first, first, first, 0])
        b[1], b[2], b[3] = max(b[1], p), min(b[2], p), p
        if day["high"] > high:                                # a new high between two snapshots
            b[1] = max(b[1], day["high"])
        if day["low"] < low:
            b[2] = min(b[2], day["low"])
        b[4] += max(0, q["volume"] - volume)
        return when

    def _close_minute(self, m, candles):
        self.engine.close_minute(m, candles)
        self.done = m
        self._save_state()

    def _catch_up(self, last):
        """Rebuild missed minutes from Kite's candles. Old signals are never traded."""
        e = self.engine
        today = self.clock.now().date()
        missed = {}
        for s in self._needed():
            raw = self.kite.candles_between(self.tokens[s], today, today, tries=2)
            for c in sessions(raw, complete=False).get(self.day, []):
                if self.done < c.m <= last:
                    missed.setdefault(c.m, {})[s] = c
        if last not in missed and self.clock.now().second < 30:
            return                                            # Kite has not published it yet
        halted, e.halted = e.halted, e.halted or "missed while offline"
        for m in range(self.done + 1, last + 1):
            e.close_minute(m, missed.get(m, {}))
        e.halted = halted
        self.done = last
        for b in self.bars.values():
            for m in [m for m in b if m <= last]:
                del b[m]
        self._save_state()

    def _poll_failed(self, err):
        self.failing = True
        print(f"Price request failed: {err}", flush=True)
        if err.status == 403:
            token = login.read(self.cfg, self.day)
            if token and token != self.kite.token:
                self.kite.token = token
            elif not self.login_told:
                self.login_told = True
                self.tg.send("KITE LOGIN ENDED EARLY. Please log in again.")

    # -- alerts and records ---------------------------------------------------- #
    def _opened(self, pos):
        self._save_state()
        c, side = self.cfg.costs, pos.side
        entry, stop = pos.entry * side, pos.stop * side
        at_risk = -net_pnl(side, pos.qty, entry, stop * (1 - side * c.slippage_pct / 100), c)[0]
        self.tg.send(f"TRADE OPENED: {'LONG' if side > 0 else 'SHORT'} {pos.symbol}\n"
                     f"Quantity {pos.qty} @ {entry:,.2f}\n"
                     f"Stop {stop:,.2f} | Target {pos.target * side:,.2f}\n"
                     f"At risk {rs(at_risk)} including costs")

    def _closed(self, t):
        ledger.put_day(self.cfg, "trades.csv", self.mode, self.day, self.engine.trades)
        result = "PROFIT BOOKED" if t["pnl"] > 0 else "LOSS BOOKED"
        if t["reason"] == "end of day":
            result = "SQUARED OFF, " + result
        self.tg.send(f"{result}: {t['side']} {t['symbol']}\n"
                     f"{t['qty']} @ {t['entry']:,.2f} -> {t['exit']:,.2f} ({t['reason']})\n"
                     f"Net {rs(t['pnl'])} ({t['r']:+.2f}R) after {rs(t['charges'])} charges\n"
                     f"Today {rs(sum(x['pnl'] for x in self.engine.trades))}")
        if self.engine.limit_reached() and not self.limit_told:
            self.limit_told = True
            self.tg.send("Daily limit reached. No more trades today.")

    def _finish(self):
        e = self.engine
        e.on_close = self._closed
        if e.pos:                                             # prices never came back
            self.tg.send(f"WARNING: no recent price for {e.pos.symbol}. "
                         "Closing the paper trade at its last known price.")
            e.record(e.pos.close_at_last(), self.minute())
        self.tg.send("SQUARED OFF: no open positions.")
        for r in self.rows:
            r["result"] = e.outcome.get(r["symbol"]) or (
                "no setup" if r["direction"] in ("LONG", "SHORT") else "not watched")
        self._report("traded" if not e.halted else f"halted: {e.halted}", e.trades)

    def _no_trading(self, why):
        self.tg.send(f"NOT TRADING TODAY: {why}.")
        self._report(f"not traded: {why}", [])

    def _report(self, status, trades):
        """Write the ledger, back it up and share it."""
        cfg = self.cfg
        wins, net = sum(t["pnl"] > 0 for t in trades), sum(t["pnl"] for t in trades)
        ledger.put_day(cfg, "trades.csv", self.mode, self.day, trades)
        ledger.put_day(cfg, "shortlist.csv", self.mode, self.day, self.rows)
        row = {"status": status, "watched": len(self.rows),
               "with_direction": sum(r["direction"] in ("LONG", "SHORT") for r in self.rows),
               "signals": self.engine.stats["signals"] if self.engine else 0,
               "trades": len(trades), "wins": wins, "losses": len(trades) - wins,
               "charges": round(sum(t["charges"] for t in trades), 2), "net": round(net, 2),
               "balance": round(ledger.balance(cfg, self.mode), 2)}
        ledger.put_day(cfg, "daily.csv", self.mode, self.day, [row])
        self.tg.send(f"DAY SUMMARY {self.day}\nStatus: {status}\n"
                     f"Signals {row['signals']} | Trades {len(trades)} "
                     f"({wins} won, {row['losses']} lost)\n"
                     f"Charges {rs(row['charges'])}\nNet {rs(net)}\nBalance {rs(row['balance'])}")
        for path in ledger.day_files(cfg, self.mode, self.day):
            self.tg.send_file(path)
        try:
            book = ledger.workbook(cfg)
            ledger.backup(cfg, [book] if book else [])
        except Exception as e:
            print(f"Ledger backup failed: {e}", flush=True)
            self.tg.send("WARNING: the Excel ledger or its backup failed. The CSV files are safe.")
        self._mark_done()

    # -- crash recovery -------------------------------------------------------- #
    def _save_state(self):
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_bytes(pickle.dumps((self.done, self.tokens, self.rows, self.engine)))
        settings.replace(tmp, self.state_file)

    def _load_state(self):
        if self.state_file.exists():
            self.done, self.tokens, self.rows, self.engine = pickle.loads(self.state_file.read_bytes())

    def _mark_done(self):
        self.done_file.touch()
        self.state_file.unlink(missing_ok=True)
        if not self.tg.flush(600):
            print("Some Telegram messages could not be sent.", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stop", action="store_true", help="emergency stop for today")
    ap.add_argument("--live", action="store_true", help="not available yet")
    args = ap.parse_args()
    if args.live or os.environ.get("TRADING_MODE", "paper") != "paper":
        raise SystemExit("Live trading is not built yet. It stays locked until the final backtest "
                         "passes and paper trading is finished.")
    cfg = settings.load()
    if args.stop:
        path = cfg.data.data_dir / "run" / f"{Clock().now():%Y-%m-%d}.stop"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        print("Emergency stop requested. Watch Telegram for confirmation.")
        return
    tg = telegram.connect("paper")
    try:
        key = cloud.secret("kite-api-key", "KITE_API_KEY")
        if not key:
            raise SystemExit("Set KITE_API_KEY first.")
        Trader(cfg, Kite(key), tg).run()
    except (Exception, KiteError) as e:
        traceback.print_exc()
        tg.send(f"PROGRAM ERROR ({type(e).__name__}). On the VM it restarts by itself; "
                "check the log if this repeats.")
        tg.flush(30)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
``````

## nse-intraday/recorder.py

Records live prices and depth for later order-flow tests. Runs apart from paper trading and has no order code.

<!-- FILE: nse-intraday/recorder.py | SHA256: d58417a939bccc135cea32492cd8f3d4c35d8e5c2c320aaa55bcc77d9def80e9 -->
``````python
"""Records live Kite prices for this month's stocks, for later order-flow tests.

    python recorder.py        run one trading day (start it before 9:15)

Kite doesn't sell this data for past days, so a missed day cannot be recovered.
It runs apart from trade.py: a problem here never affects paper trading. It only
reads prices and has no order code.
"""
import csv
import gzip
import io
import json
import os
import signal
import ssl
import struct
import time
import traceback
import urllib.parse
from collections import Counter

import cloud
import login
import net
import settings
import shortlist
import telegram
from kite_data import Kite, KiteError
from orderflow import FIELDS, OPEN, day_files, minute_of, tick_folder
from trade import CLOSED_CHECK, Clock

URL = "wss://ws.kite.trade"
SILENCE = 15                                                  # Kite sends a heartbeat every few seconds


class FeedError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class Feed:
    """One connection to Kite's price stream."""

    def __init__(self, key, token, instruments, url=URL):
        import websocket                                      # only this class needs the package
        query = urllib.parse.urlencode({"api_key": key, "access_token": token})
        place = urllib.parse.urlsplit(url)
        secure = place.scheme == "wss"
        try:                                                  # connect here, so IPv4 is tried first
            sock = net.connect((place.hostname, place.port or 443), SILENCE)
            if secure:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=place.hostname)
            self.ws = websocket.create_connection(f"{url}?{query}", timeout=SILENCE, socket=sock,
                                                  header=["X-Kite-Version: 3"])
            self.ws.send(json.dumps({"a": "subscribe", "v": instruments}))
            self.ws.send(json.dumps({"a": "mode", "v": ["full", instruments]}))
        except Exception as e:                                # the address holds the login: hide it
            raise FeedError(type(e).__name__, getattr(e, "status_code", None)) from None

    def receive(self):
        """The next message, or b"" for anything that isn't prices."""
        try:
            message = self.ws.recv()
        except Exception as e:
            raise FeedError(type(e).__name__) from None
        if isinstance(message, bytes):
            return message
        if not message:
            raise FeedError("connection closed")
        try:
            reply = json.loads(message)
        except ValueError:
            return b""
        if reply.get("type") == "error":
            print(f"Kite says: {reply.get('data')}", flush=True)
        return b""

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def parse(message):
    """Yield (instrument token, trade time, row without time and symbol) for each full packet."""
    if len(message) < 4:                                      # heartbeat
        return
    count, at = struct.unpack_from(">H", message)[0], 2
    for _ in range(count):
        size = struct.unpack_from(">H", message, at)[0]
        p, at = message[at + 2:at + 2 + size], at + 2 + size
        if len(p) != 184:
            continue
        x = struct.unpack_from(">16I", p)
        depth = []
        for i in range(10):                                   # 5 bids, then 5 asks
            qty, price, orders = struct.unpack_from(">IIH", p, 64 + 12 * i)
            depth += [price / 100, qty, orders]
        yield x[0], x[11], [x[15], x[11], x[1] / 100, x[2], x[4], x[5], x[6], *depth]


class Recorder:
    def __init__(self, cfg, kite, tg, clock=None, connect=Feed):
        self.cfg, self.kite, self.tg, self.connect = cfg, kite, tg, connect
        self.clock = clock or Clock()
        self.day = f"{self.clock.now():%Y-%m-%d}"
        self.folder = tick_folder(cfg)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.with_trader = os.environ.get("PAPER_TRADING") == "true"
        self.path, self.buffer, self.buffer_minute = None, [], None
        self.rows, self.gaps = Counter(), []                  # gaps = seconds lost, each time
        self.names = {}
        self.last_row = None                                  # when today's last price arrived
        self.opened = self.old_prices = self.alerted = self.login_told = False

    def minute(self):
        now = self.clock.now()
        return now.hour * 60 + now.minute

    # -- the day ------------------------------------------------------------- #
    def run(self):
        end = self.cfg.recorder.stop_time
        if self.clock.now().weekday() >= 5 or self.minute() >= end:
            print("Nothing to record: weekend, or the market has closed.", flush=True)
            return
        self._upload()                                        # anything left from an earlier day
        picks = self._picks()
        if not picks:
            return self.tg.send(f"NOT RECORDING TODAY: no shortlist for {self.day[:7]}.")
        if not self._wait_for_login() or not self._find(picks):
            return self.tg.send("NOT RECORDING TODAY: no working Kite login.")
        try:
            traded = self._follow(end)
        finally:
            self._flush()
        if not traded:
            return self.tg.send("Market looks closed today (no trades by 09:20). Nothing recorded.")
        self._upload()
        self._summary()

    def _picks(self):
        """With paper trading on, trade.py picks the month's stocks, so wait for it."""
        month, path = self.day[:7], self.cfg.data.data_dir / "live_shortlist.csv"
        if not self.with_trader:
            return shortlist.for_month(self.cfg, month, self.tg)
        while True:
            picks = settings.read_picks(path).get(month) if path.exists() else None
            if picks or self.minute() >= OPEN:
                return picks
            self.clock.sleep(5)

    def _wait_for_login(self, old=None):
        """Wait for a login other than `old`. A late one still records the rest of the day."""
        now = self.minute()
        reminders = [] if self.with_trader or old else sorted(
            {max(m, now) for m in self.cfg.daily.login_reminders})
        while self.minute() < self.cfg.recorder.stop_time:
            token = login.read(self.cfg, self.day)
            if token and token != old:
                self.kite.token = token
                return True
            if reminders and self.minute() >= reminders[0]:
                reminders = [x for x in reminders if x > self.minute()]
                self.tg.send("Please log in to Kite for today, before 09:15. "
                             "Prices are only recorded after you log in.")
            self.clock.sleep(5)
        return False

    def _find(self, picks):
        while self.minute() < self.cfg.recorder.stop_time:
            try:
                known = self.kite.instruments()
            except KiteError as e:
                print(f"Stock list not available: {e}", flush=True)
                if e.status == 403:
                    self._login_ended()
                    if not self._wait_for_login(self.kite.token):
                        return False
                else:
                    self.clock.sleep(30)
                continue
            self.names = {int(known[s]): s for s in picks if s in known}
            missing = [s for s in picks if s not in known]
            if missing:
                self.tg.send(f"Not on Kite, so not recorded: {', '.join(missing)}")
            return bool(self.names)
        return False

    def _login_ended(self):
        if not self.login_told:
            self.login_told = True
            self.tg.send("KITE REFUSED THE LOGIN. Please log in again to keep recording.")

    # -- prices -------------------------------------------------------------- #
    def _follow(self, end):
        """Record until `end`, reconnecting as needed. False if the market never opened."""
        delay = 1
        while self.minute() < end:
            feed, before = None, sum(self.rows.values())
            try:
                feed = self.connect(self.kite.key, self.kite.token, list(self.names))
                self.connected = self.clock.now()
                while self.minute() < end:
                    self._take(feed.receive())
                    if not self.opened and self.old_prices and self.minute() >= CLOSED_CHECK:
                        return False
                    self._check_silence(reconnect=True)
            except FeedError as e:
                print(f"Price stream: {e}", flush=True)
                if e.status == 403:
                    self._login_ended()
                    if not self._wait_for_login(self.kite.token):
                        break
                    self.login_told = False
            finally:
                if feed:
                    feed.close()
            if self.minute() >= end:
                break
            self._flush()
            self._check_silence()
            delay = 1 if sum(self.rows.values()) > before else min(delay * 2, 30)
            self.clock.sleep(delay)
        return self.opened

    def _take(self, message):
        now = self.clock.now()
        for token, traded, values in parse(message):
            name = self.names.get(token)
            if not name:
                continue
            if time.strftime("%Y-%m-%d", time.gmtime(traded + 19800)) != self.day:
                self.old_prices = True                        # last price of an earlier day
                continue
            if minute_of(traded) >= self.cfg.recorder.stop_time:
                continue
            if minute_of(traded) >= OPEN:
                self._resumed(now)
                self.opened = True
            self.last_row = now
            self.rows[name] += 1
            self.buffer.append([int(now.timestamp() * 1000), name, *values])
        if self.buffer_minute != self.minute():
            self._flush()
            self.buffer_minute = self.minute()

    def _quiet(self, since):
        """Seconds without prices, counted only while the market is open."""
        now = self.clock.now()
        start = now.replace(hour=OPEN // 60, minute=OPEN % 60, second=0, microsecond=0)
        return (now - max(since or start, start)).total_seconds()

    def _resumed(self, now):
        lost = self._quiet(self.last_row)
        if lost > SILENCE:
            self.gaps.append(lost)
        if self.alerted:
            self.alerted = False
            self.tg.send(f"RECORDING RESUMED after {lost:.0f} seconds.")

    def _check_silence(self, reconnect=False):
        limit = self.cfg.recorder.alert_seconds
        if self._quiet(self.last_row) <= limit:
            return
        if not self.alerted and (self.opened or self.minute() >= CLOSED_CHECK):
            self.alerted = True
            self.tg.send(f"RECORDING INTERRUPTED: no prices for {limit} seconds. Still trying.")
        if reconnect and self._quiet(self.connected) > limit:
            raise FeedError("no prices, reconnecting")

    # -- files ---------------------------------------------------------------- #
    def _flush(self):
        """Add the buffered minute as one complete gzip block, so a crash loses little."""
        if not self.buffer:
            return
        rows, self.buffer = self.buffer, []                   # first, so nothing is saved twice
        text = io.StringIO()
        w = csv.writer(text, lineterminator="\n")
        if self.path is None:                                 # a new file for every start
            used = [int(p.name.split(".")[1]) for p in day_files(self.cfg, self.day)]
            self.path = self.folder / f"{self.day}.{max(used, default=0) + 1}.csv.gz"
            w.writerow(FIELDS)
        w.writerows(rows)
        with open(self.path, "ab") as f:
            f.write(gzip.compress(text.getvalue().encode()))
            f.flush()
            os.fsync(f.fileno())

    def _upload(self):
        """Copy every recording that the bucket doesn't have in full."""
        if not cloud.enabled():
            return
        try:
            saved = dict(cloud.list_files("ticks/"))
            for path in sorted(self.folder.glob("*.csv.gz")):
                if saved.get(f"ticks/{path.name}") != path.stat().st_size:
                    cloud.upload(path, f"ticks/{path.name}")
        except Exception as e:
            print(f"Upload failed: {e}", flush=True)
            self.tg.send("WARNING: recordings could not be copied to the bucket. They are safe on "
                         "the VM and are copied at the next start.")

    def _summary(self):
        silent = [s for s in self.names.values() if not self.rows[s]]
        size = sum(p.stat().st_size for p in day_files(self.cfg, self.day)) / 1e6
        self.tg.send(f"RECORDED {self.day}\n{len(self.names) - len(silent)} stocks, "
                     f"{sum(self.rows.values()):,} price updates, {size:.1f} MB\n"
                     f"Interruptions: {len(self.gaps)} ({sum(self.gaps):.0f} seconds lost)"
                     + (f"\nNo prices for: {', '.join(silent)}" if silent else ""))


def main():
    cfg = settings.load()
    try:
        import websocket  # noqa: F401
    except ImportError:
        raise SystemExit("Run this first: python -m pip install -r requirements.txt")

    def stopped(*_):
        raise SystemExit("Stopped. Prices recorded so far are saved.")

    signal.signal(signal.SIGTERM, stopped)
    signal.signal(signal.SIGINT, stopped)
    tg = telegram.connect("recorder")
    try:
        key = cloud.secret("kite-api-key", "KITE_API_KEY")
        if not key:
            raise SystemExit("Set KITE_API_KEY first.")
        Recorder(cfg, Kite(key), tg).run()
        tg.flush(60)
    except (Exception, KiteError) as e:
        traceback.print_exc()
        tg.send(f"RECORDER ERROR ({type(e).__name__}). On the VM it restarts by itself.")
        tg.flush(30)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
``````

## nse-intraday/login.py

Daily Kite login for paper trading and recording.

<!-- FILE: nse-intraday/login.py | SHA256: 9f9d181ae7fd59648e69a27ad693eb2462a3e84bebd1d1343b5f0fa752b3c60c -->
``````python
"""Daily Kite login for the trading program. Kite ends every login at 6 AM.

    python login.py
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import kite_data
import settings

IST = timezone(timedelta(hours=5, minutes=30))


def token_file(cfg):
    return Path(os.environ.get("NSE_TOKEN_FILE") or cfg.data.data_dir / "token.json")


def save(cfg, token, day):
    path = token_file(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)    # only this user can read it
    with os.fdopen(fd, "w") as f:
        json.dump({"day": day, "token": token}, f)


def read(cfg, day):
    """Today's access token, or None."""
    try:
        saved = json.loads(token_file(cfg).read_text())
    except (FileNotFoundError, ValueError):
        return None
    return saved["token"] if saved["day"] == day else None


if __name__ == "__main__":
    config = settings.load()
    save(config, kite_data.sign_in().token, f"{datetime.now(IST):%Y-%m-%d}")
    print("Logged in for today.")
``````

## nse-intraday/ledger.py

Writes the CSV ledger and rebuilds ledger.xlsx, keeping your notes.

<!-- FILE: nse-intraday/ledger.py | SHA256: d46d1b2a977a29f017a8bd89ff5de72dc41bfaf9783ae6da42d1866e9f5dcf2d -->
``````python
"""Trading ledger: CSV files are the record, and ledger.xlsx is rebuilt from them.

Put your own notes in notes.csv (date, symbol, in, note). It is never overwritten.
"""
import csv

import cloud
import settings
from engine import TRADE_FIELDS

TRADES = ["mode"] + TRADE_FIELDS
SHORTLIST = ["mode", "date", "rank", "symbol", "direction", "result"]
DAILY = ["mode", "date", "status", "watched", "with_direction", "signals", "trades", "wins",
         "losses", "charges", "net", "balance"]
NOTES = ["date", "symbol", "in", "note"]
FILES = {"trades.csv": TRADES, "shortlist.csv": SHORTLIST, "daily.csv": DAILY}


def folder(cfg):
    path = cfg.data.data_dir / "ledger"
    path.mkdir(parents=True, exist_ok=True)
    return path


def read(path):
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def write(path, fields, rows):
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fields)
        w.writeheader()
        w.writerows(rows)
    settings.replace(tmp, path)


def put_day(cfg, name, mode, day, rows):
    """Replace one day's rows, so writing the same day twice never duplicates anything."""
    path = folder(cfg) / name
    kept = [r for r in read(path) if (r["mode"], r["date"]) != (mode, day)]
    rows = [{"mode": mode, "date": day, **r} for r in rows]
    write(path, FILES[name], sorted(kept + rows, key=lambda r: r["date"]))


def balance(cfg, mode):
    return cfg.risk.capital + sum(
        float(t["pnl"]) for t in read(folder(cfg) / "trades.csv") if t["mode"] == mode)


def restore(cfg):
    """On a new VM, fetch the existing ledger from the bucket before adding to it."""
    for name in FILES:
        path = folder(cfg) / name
        if not path.exists():
            cloud.download(f"ledger/{name}", path)


def day_files(cfg, mode, day):
    """The CSVs to share: every trade so far, plus this day's shortlist and summary."""
    out = [folder(cfg) / "trades.csv"]
    if not out[0].exists():
        write(out[0], TRADES, [])
    for name in ("shortlist.csv", "daily.csv"):
        rows = [r for r in read(folder(cfg) / name) if (r["mode"], r["date"]) == (mode, day)]
        path = folder(cfg) / f"{name[:-4]}_{day}.csv"
        write(path, FILES[name], rows)
        out.append(path)
    return out


def number(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return text


def summary(trades, capital):
    """[(mode, trades, win rate, net, average R, max drawdown, balance)]"""
    out = []
    for mode in ("paper", "live"):
        mine = [t for t in trades if t["mode"] == mode]
        if not mine:
            continue
        pnl = [float(t["pnl"]) for t in mine]
        equity = peak = drawdown = 0
        for p in pnl:
            equity += p
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
        out.append((mode, len(mine), sum(p > 0 for p in pnl) / len(pnl), equity,
                    sum(float(t["r"]) for t in mine) / len(mine), drawdown, capital + equity))
    return out


def workbook(cfg):
    """Rebuild ledger.xlsx. Returns its path, or None if openpyxl is not installed."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
        from openpyxl.utils import get_column_letter
    except ImportError:
        return None
    base = folder(cfg)
    cloud.download("notes.csv", base / "notes.csv")
    if not (base / "notes.csv").exists():
        write(base / "notes.csv", NOTES, [])
        cloud.upload(base / "notes.csv", "notes.csv")
    notes = {(r["date"], r["symbol"], r["in"]): r["note"] for r in read(base / "notes.csv")}
    trades = read(base / "trades.csv")
    book = Workbook()
    book.remove(book.active)

    def sheet(title, head, rows):
        ws = book.create_sheet(title)
        ws.append(head)
        for row in rows:
            ws.append(list(row))
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for i, name in enumerate(head, 1):
            ws.column_dimensions[get_column_letter(i)].width = max(12, len(name) + 2)
        ws.freeze_panes = "A2"
        return ws

    ws = sheet("Summary", ["Mode", "Trades", "Win rate", "Net Rs", "Average R", "Max drawdown Rs",
                           "Balance Rs"], summary(trades, cfg.risk.capital))
    for row in ws.iter_rows(min_row=2):
        row[2].number_format = "0%"
        for cell in row[3:]:
            cell.number_format = "#,##0.00"
    for title, name in (("Daily", "daily.csv"), ("Shortlist", "shortlist.csv")):
        sheet(title, FILES[name], ([number(r[k]) for k in FILES[name]] for r in read(base / name)))
    sheet("Trades", TRADES + ["note"],
          ([number(t[k]) for k in TRADES] + [notes.get((t["date"], t["symbol"], t["in"]), "")]
           for t in trades))
    path = base / "ledger.xlsx"
    tmp = base / "ledger.tmp.xlsx"
    book.save(tmp)
    try:
        settings.replace(tmp, path)
    except PermissionError:                                   # open in Excel on this PC
        print(f"ledger.xlsx is open, so the new version was saved as {tmp.name}", flush=True)
        return tmp
    return path


def backup(cfg, extra=()):
    for path in [folder(cfg) / name for name in FILES] + list(extra):
        if path.exists():
            cloud.upload(path, f"ledger/{path.name}")
``````

## nse-intraday/telegram.py

Sends Telegram messages and files in the background, with retries.

<!-- FILE: nse-intraday/telegram.py | SHA256: 5afbe27897d16ffc3ffc9e37bd7ca06db5fdf4392d8cb7e44cb855c07095ad79 -->
``````python
"""Sends Telegram messages from a background thread, so a slow network never delays trading.

It only sends. It never reads messages, so nobody can control trading through Telegram.
Test your setup with:  python telegram.py
"""
import json
import os
import queue
import threading
import time
import urllib.error
import urllib.request
import uuid

import cloud
import net


class Telegram:
    def __init__(self, token, chat_id, mode, api="https://api.telegram.org", wait=2):
        self.base, self.chat, self.mode = f"{api}/bot{token}", str(chat_id), mode.upper()
        self.on, self.wait = bool(token and chat_id), wait
        self.queue = queue.Queue()
        if self.on:
            threading.Thread(target=self._work, daemon=True).start()
        else:
            print("Telegram is not set up: messages are only printed here.", flush=True)

    def send(self, text):
        text = f"[{self.mode}] {text}"
        print(text, flush=True)
        if self.on:
            body = json.dumps({"chat_id": self.chat, "text": text}).encode()
            self.queue.put(("sendMessage", body, "application/json"))

    def send_file(self, path):
        if not self.on:
            return
        mark = uuid.uuid4().hex
        body = (f"--{mark}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{self.chat}\r\n"
                f"--{mark}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n"
                f"[{self.mode}] {path.name}\r\n"
                f"--{mark}\r\nContent-Disposition: form-data; name=\"document\"; "
                f"filename=\"{path.name}\"\r\nContent-Type: text/csv\r\n\r\n").encode()
        body += path.read_bytes() + f"\r\n--{mark}--\r\n".encode()
        self.queue.put(("sendDocument", body, f"multipart/form-data; boundary={mark}"))

    def flush(self, seconds=120):
        """Wait for queued messages. Returns False if some are still unsent."""
        end = time.monotonic() + seconds
        while self.on and self.queue.unfinished_tasks and time.monotonic() < end:
            time.sleep(0.05)
        return not self.queue.unfinished_tasks

    def _work(self):
        while True:
            item = self.queue.get()
            delay = self.wait
            while not self._deliver(*item):
                time.sleep(delay)
                delay = min(delay * 2, 60)
            self.queue.task_done()

    def _deliver(self, method, body, kind):
        """True when sent, or when Telegram rejects it for good. The token is never printed."""
        try:
            req = urllib.request.Request(f"{self.base}/{method}", body, {"Content-Type": kind})
            with net.urlopen(req, timeout=30):
                return True
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                return False
            print(f"Telegram rejected a message ({e.code}). Check the bot token and chat ID.",
                  flush=True)
            return True
        except Exception as e:                                # network trouble: try again
            print(f"Telegram not reachable ({type(e).__name__}), retrying.", flush=True)
            return False


def connect(mode):
    return Telegram(cloud.secret("telegram-bot-token", "TELEGRAM_BOT_TOKEN"),
                    os.environ.get("TELEGRAM_CHAT_ID", ""), mode)


if __name__ == "__main__":
    t = connect("test")
    t.send("Telegram alerts are working.")
    print("Finished." if t.flush(30) else "Not sent within 30 seconds.")
``````

## nse-intraday/cloud.py

Google Cloud access from the VM: secrets and buckets.

<!-- FILE: nse-intraday/cloud.py | SHA256: 6ec09ee1a848f7b88f0e8156abbae49c53799886b981b8ad231b1fd0968b6137 -->
``````python
"""Google Cloud access for the VM. Does nothing unless GCP_PROJECT is set.

Uses the VM's own service account, so no key files are needed.
"""
import base64
import json
import os
import shutil
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import settings

METADATA = ("http://metadata.google.internal/computeMetadata/v1/instance/"
            "service-accounts/default/token")
STORAGE = "https://storage.googleapis.com"


def enabled():
    return bool(os.environ.get("GCP_PROJECT"))


def _open(url, body=None, headers=None):
    req = urllib.request.Request(METADATA, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(req, timeout=10) as r:
        token = json.loads(r.read())["access_token"]
    req = urllib.request.Request(url, body, {**(headers or {}), "Authorization": f"Bearer {token}"})
    return urllib.request.urlopen(req, timeout=60)


def secret(name, env):
    """From Secret Manager on the VM, or from an environment variable elsewhere."""
    if not enabled():
        return os.environ.get(env, "").strip()
    project = os.environ["GCP_PROJECT"]
    with _open(f"https://secretmanager.googleapis.com/v1/projects/{project}/secrets/{name}"
               "/versions/latest:access") as r:
        return base64.b64decode(json.loads(r.read())["payload"]["data"]).decode().strip()


def upload(path, name):
    if enabled():
        query = urllib.parse.urlencode({"uploadType": "media", "name": name})
        with _open(f"{STORAGE}/upload/storage/v1/b/{os.environ['GCS_BUCKET']}/o?{query}",
                   path.read_bytes(), {"Content-Type": "application/octet-stream"}):
            pass


def download(name, path, bucket=None):
    """True if the file was in the bucket. Other failures raise."""
    if not enabled():
        return False
    try:
        with _open(f"{STORAGE}/storage/v1/b/{bucket or os.environ['GCS_BUCKET']}/o/"
                   f"{urllib.parse.quote(name, safe='')}?alt=media") as r:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".part")
            with open(tmp, "wb") as f:
                shutil.copyfileobj(r, f)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise
    settings.replace(tmp, path)
    return True


def list_files(prefix="", bucket=None):
    """[(name, size)] of everything under the prefix."""
    out, page = [], ""
    while True:
        query = urllib.parse.urlencode({"prefix": prefix, "pageToken": page,
                                        "fields": "nextPageToken,items(name,size)"})
        with _open(f"{STORAGE}/storage/v1/b/{bucket or os.environ['GCS_BUCKET']}/o?{query}") as r:
            reply = json.loads(r.read())
        out += [(x["name"], int(x["size"])) for x in reply.get("items", [])]
        page = reply.get("nextPageToken")
        if not page:
            return out


def sync(prefix, folder, wanted, bucket=None):
    """Copy wanted files that are missing here or have changed size. Returns how many."""
    todo = []
    for name, size in list_files(prefix, bucket):
        relative = name[len(prefix):].lstrip("/")
        if not relative or name.endswith("/") or ".." in relative.split("/") or not wanted(relative):
            continue
        path = folder / relative
        if not path.exists() or path.stat().st_size != size:
            todo.append((name, path))
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda x: download(*x, bucket), todo))
    return len(todo)
``````

## nse-intraday/terraform/variables.tf

Every Terraform setting, with its default.

<!-- FILE: nse-intraday/terraform/variables.tf | SHA256: a56a0354b5dca932231689718a6a1fe7a8d4a09eaa04ea249a5653042a0fbe95 -->
``````hcl
# Set your values in terraform.tfvars (copy terraform.tfvars.example).
# API keys and the Telegram bot token are NOT variables: Terraform would save them
# in its state file. Add them to Secret Manager as shown in GETTING_STARTED.md.

variable "project_id" {
  description = "Your personal GCP project ID"
  type        = string
}

variable "bucket_name" {
  description = "Name for the private ledger bucket. Must be unique across all of Google Cloud."
  type        = string
}

variable "bhavcopy_bucket" {
  description = "Your existing bucket with the daily NSE bhavcopy files. Access is read-only."
  type        = string
}

variable "bhavcopy_prefix" {
  description = "Folder inside that bucket, such as bhavcopy/. Empty means the whole bucket."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^[A-Za-z0-9._/=-]*$", var.bhavcopy_prefix))
    error_message = "Use only letters, digits and . _ / = - in bhavcopy_prefix."
  }
}

variable "enable_paper_trading" {
  description = "Turns on the weekday schedule and paper trading. Leave false until the backtest passes."
  type        = bool
  default     = false
}

variable "enable_recording" {
  description = "Turns on the weekday schedule and price recording. Independent of paper trading."
  type        = bool
  default     = false
}

variable "admin_email" {
  description = "Google account allowed to log in to the VM"
  type        = string
}

variable "telegram_chat_id" {
  description = "Telegram chat that receives the alerts"
  type        = string

  validation {
    condition     = can(regex("^-?[0-9]+$", var.telegram_chat_id))
    error_message = "telegram_chat_id must be a number, such as 123456789."
  }
}

variable "region" {
  type    = string
  default = "asia-south1"
}

variable "zone" {
  type    = string
  default = "asia-south1-a"
}

variable "machine_type" {
  type    = string
  default = "e2-micro"
}

variable "disk_size_gb" {
  type    = number
  default = 10
}

variable "start_schedule" {
  description = "Cron, IST. GCP can start the VM up to 15 minutes late."
  type        = string
  default     = "15 8 * * 1-5"
}

variable "stop_schedule" {
  description = "Cron, IST. Keep this after 15:30."
  type        = string
  default     = "45 15 * * 1-5"
}

variable "enable_static_ip" {
  description = "Only needed for live orders. Billed all month, even while the VM is off."
  type        = bool
  default     = false
}

variable "trading_mode" {
  description = "Only paper is available. Live trading is not built yet."
  type        = string
  default     = "paper"

  validation {
    condition     = var.trading_mode == "paper"
    error_message = "Only \"paper\" is available. Live trading is not built yet."
  }
}
``````

## nse-intraday/terraform/terraform.tfvars.example

Copy to terraform.tfvars and fill in your values.

<!-- FILE: nse-intraday/terraform/terraform.tfvars.example | SHA256: 2b86c942b64e3a9e74b71844b81d01c191e6144b4e077efa0fe120e9bdbf3675 -->
``````hcl
# Copy this file to terraform.tfvars and fill it in.
# Never put API keys or the Telegram bot token here.

project_id       = "your-personal-project-id"
bucket_name      = "your-unique-ledger-bucket"
admin_email      = "you@gmail.com"
bhavcopy_bucket  = "your-existing-bhavcopy-bucket"
bhavcopy_prefix  = ""       # folder in that bucket, such as "bhavcopy/"
telegram_chat_id = "123456789"

# Records live prices on weekdays, for later order-flow tests. Places no trades.
# Needs your Kite login every trading morning.
enable_recording = false

# Leave false until the final backtest passes.
enable_paper_trading = false

# Optional: these are the defaults.
# region           = "asia-south1"
# zone             = "asia-south1-a"
# machine_type     = "e2-micro"
# disk_size_gb     = 10
# start_schedule   = "15 8 * * 1-5"
# stop_schedule    = "45 15 * * 1-5"
# enable_static_ip = false
# trading_mode     = "paper"
``````

## nse-intraday/terraform/main.tf

The VM, ledger bucket, empty secrets, network, permissions and weekday schedule.

<!-- FILE: nse-intraday/terraform/main.tf | SHA256: b4e8fc465f23211cf4110ed6bba881afbfa8718bef1495a9e2e0e2643f7d1de2 -->
``````hcl
terraform {
  required_version = ">= 1.5"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.4"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
  zone    = var.zone
}

locals {
  secrets = toset(["kite-api-key", "kite-api-secret", "telegram-bot-token"])

  # Either one needs the VM on every weekday.
  scheduled = var.enable_paper_trading || var.enable_recording
}

data "google_project" "this" {}

resource "google_project_service" "apis" {
  for_each = toset([
    "compute.googleapis.com",
    "iam.googleapis.com",
    "iap.googleapis.com",
    "secretmanager.googleapis.com",
    "storage.googleapis.com",
  ])
  service            = each.value
  disable_on_destroy = false
}

# -- Private bucket: program code, shortlist and ledger backups ----------------

resource "google_storage_bucket" "ledger" {
  name                        = var.bucket_name
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      days_since_noncurrent_time = 30
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.apis]
}

data "archive_file" "app" {
  type        = "zip"
  output_path = "${path.module}/build/app.zip"

  dynamic "source" {
    for_each = setunion(fileset("${path.module}/..", "*.py"), ["config.toml"])
    content {
      filename = source.value
      content  = file("${path.module}/../${source.value}")
    }
  }
}

resource "google_storage_bucket_object" "app" {
  name   = "app/${data.archive_file.app.output_md5}.zip"
  bucket = google_storage_bucket.ledger.name
  source = data.archive_file.app.output_path
}

# -- Secrets: created empty, you add the values --------------------------------

resource "google_secret_manager_secret" "this" {
  for_each  = local.secrets
  secret_id = each.value

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

# -- The VM's identity: may read these secrets, use this bucket
# and read the bhavcopy bucket, nothing else

resource "google_service_account" "vm" {
  account_id   = "nse-trader"
  display_name = "NSE paper trading VM"
  depends_on   = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "vm" {
  for_each  = local.secrets
  secret_id = google_secret_manager_secret.this[each.value].id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.vm.member
}

resource "google_storage_bucket_iam_member" "vm" {
  bucket = google_storage_bucket.ledger.name
  role   = "roles/storage.objectUser"
  member = google_service_account.vm.member
}

resource "google_storage_bucket_iam_member" "bhavcopy" {
  bucket = var.bhavcopy_bucket
  role   = "roles/storage.objectViewer"
  member = google_service_account.vm.member
}

# -- Network: nothing is reachable from the internet. SSH only through Google IAP

resource "google_compute_network" "this" {
  name                    = "nse-trader"
  auto_create_subnetworks = false
  depends_on              = [google_project_service.apis]
}

resource "google_compute_subnetwork" "this" {
  name          = "nse-trader"
  network       = google_compute_network.this.id
  ip_cidr_range = "10.10.0.0/28"
  region        = var.region
}

resource "google_compute_firewall" "iap_ssh" {
  name          = "nse-trader-iap-ssh"
  network       = google_compute_network.this.id
  source_ranges = ["35.235.240.0/20"]

  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
}

resource "google_compute_address" "static" {
  count      = var.enable_static_ip ? 1 : 0
  name       = "nse-trader"
  region     = var.region
  depends_on = [google_project_service.apis]
}

# -- Your access to the VM -----------------------------------------------------

resource "google_project_iam_member" "admin" {
  for_each = toset(["roles/compute.osAdminLogin", "roles/compute.viewer", "roles/iap.tunnelResourceAccessor"])
  project  = var.project_id
  role     = each.value
  member   = "user:${var.admin_email}"
}

resource "google_service_account_iam_member" "admin" {
  service_account_id = google_service_account.vm.name
  role               = "roles/iam.serviceAccountUser"
  member             = "user:${var.admin_email}"
}

# -- Weekday schedule ----------------------------------------------------------

resource "google_project_iam_member" "scheduler" {
  project    = var.project_id
  role       = "roles/compute.instanceAdmin.v1"
  member     = "serviceAccount:service-${data.google_project.this.number}@compute-system.iam.gserviceaccount.com"
  depends_on = [google_project_service.apis]
}

resource "google_compute_resource_policy" "weekdays" {
  name   = "nse-trader-weekdays"
  region = var.region

  instance_schedule_policy {
    time_zone = "Asia/Kolkata"
    vm_start_schedule {
      schedule = var.start_schedule
    }
    vm_stop_schedule {
      schedule = var.stop_schedule
    }
  }

  depends_on = [google_project_iam_member.scheduler]
}

# -- The VM --------------------------------------------------------------------

resource "google_compute_instance" "trader" {
  name                      = "nse-trader"
  machine_type              = var.machine_type
  zone                      = var.zone
  allow_stopping_for_update = true
  resource_policies         = local.scheduled ? [google_compute_resource_policy.weekdays.id] : []

  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
      size  = var.disk_size_gb
      type  = "pd-standard"
    }
  }

  network_interface {
    subnetwork = google_compute_subnetwork.this.id
    access_config {
      nat_ip = var.enable_static_ip ? google_compute_address.static[0].address : null
    }
  }

  service_account {
    email  = google_service_account.vm.email
    scopes = ["cloud-platform"]
  }

  shielded_instance_config {
    enable_secure_boot = true
  }

  # Runs on every boot, so code changes take effect the next time the VM starts.
  metadata = {
    enable-oslogin = "TRUE"
    startup-script = templatefile("${path.module}/startup.sh.tftpl", {
      project = var.project_id
      bucket  = google_storage_bucket.ledger.name
      app     = google_storage_bucket_object.app.name
      chat_id = var.telegram_chat_id
      mode    = var.trading_mode
      paper   = var.enable_paper_trading
      record  = var.enable_recording
      daily   = local.scheduled
      source  = var.bhavcopy_bucket
      prefix  = var.bhavcopy_prefix
    })
  }

  # A newer Debian image or a manual stop must not make Terraform rebuild or restart the VM.
  lifecycle {
    ignore_changes = [boot_disk[0].initialize_params[0].image]
  }

  depends_on = [
    google_secret_manager_secret_iam_member.vm,
    google_storage_bucket_iam_member.vm,
    google_storage_bucket_iam_member.bhavcopy,
  ]
}
``````

## nse-intraday/terraform/startup.sh.tftpl

Runs on every VM boot: installs the program and its commands. Needs Linux line endings.

<!-- FILE: nse-intraday/terraform/startup.sh.tftpl | SHA256: 4c45911361deb7e803a9336fd5a7cc8a2ab2149b352012f667dd044be2752a64 -->
``````bash
#!/bin/bash
# Installs the program and starts today's run. Runs as root on every boot.
set -euo pipefail

# Outside the weekday schedule, never stay on (and billed) for more than 2 hours.
# A running backtest cancels this and switches the VM off itself.
day=$(TZ=Asia/Kolkata date +%u)
hour=$(TZ=Asia/Kolkata date +%-H)
if [ "${daily}" != "true" ] || [ "$day" -gt 5 ] || [ "$hour" -lt 8 ] || [ "$hour" -ge 16 ]; then
  shutdown -h +120
fi

if ! python3 -c "import openpyxl, websocket" 2>/dev/null; then
  apt-get update -q
  DEBIAN_FRONTEND=noninteractive apt-get install -yq python3-openpyxl python3-websocket
fi

id nse >/dev/null 2>&1 || useradd --system --home-dir /var/lib/nse --shell /usr/sbin/nologin nse
install -d -o nse -g nse -m 700 /var/lib/nse

cat > /etc/nse.env <<'EOF'
GCP_PROJECT=${project}
GCS_BUCKET=${bucket}
TELEGRAM_CHAT_ID=${chat_id}
TRADING_MODE=${mode}
PAPER_TRADING=${paper}
RECORD_TICKS=${record}
BHAVCOPY_BUCKET=${source}
BHAVCOPY_PREFIX=${prefix}
NSE_DATA_DIR=/var/lib/nse
EOF

# Download the code with the VM's own identity.
rm -rf /opt/nse.new
python3 - <<'EOF'
import io, json, urllib.parse, urllib.request, zipfile
req = urllib.request.Request(
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
    headers={"Metadata-Flavor": "Google"})
token = json.load(urllib.request.urlopen(req, timeout=10))["access_token"]
url = "https://storage.googleapis.com/storage/v1/b/${bucket}/o/" + urllib.parse.quote("${app}", safe="") + "?alt=media"
req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
zipfile.ZipFile(io.BytesIO(urllib.request.urlopen(req, timeout=60).read())).extractall("/opt/nse.new")
EOF
chmod -R a+rX /opt/nse.new
rm -rf /opt/nse
mv /opt/nse.new /opt/nse

# Commands for you: sudo nse-login, sudo nse-stop, sudo nse-backtest
for name in login stop; do
  if [ "$name" = login ]; then args="login.py"; else args="trade.py --stop"; fi
  cat > "/usr/local/bin/nse-$name" <<EOF
#!/bin/bash
set -a
. /etc/nse.env
set +a
cd /opt/nse
exec runuser -u nse -- python3 $args
EOF
  chmod 755 "/usr/local/bin/nse-$name"
done

cat > /usr/local/bin/nse-backtest <<'EOF'
#!/bin/bash
# Options: --no-login (saved candles only), --final (one-time final test)
set -euo pipefail
if systemctl is-active --quiet 'nse-backtest@*'; then
  echo "A backtest is already running."
  exit 1
fi
set -a
. /etc/nse.env
set +a
cd /opt/nse
runuser -u nse -- python3 backtest_job.py --check "$@"
mode=normal
for arg in "$@"; do
  if [ "$arg" = "--final" ]; then mode=final; fi
done
shutdown -c || true
systemctl start --no-block "nse-backtest@$mode"
echo "Started. You can close this window: the report comes by Telegram, then the VM switches off."
EOF
chmod 755 /usr/local/bin/nse-backtest

cat > /etc/systemd/system/nse-backtest@.service <<'EOF'
[Unit]
Description=NSE backtest (%i)

[Service]
User=nse
WorkingDirectory=/opt/nse
EnvironmentFile=/etc/nse.env
ExecStart=/usr/bin/python3 backtest_job.py --mode %i
ExecStopPost=+/sbin/shutdown -h now
RuntimeMaxSec=3600
TimeoutStopSec=180
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/var/lib/nse
PrivateTmp=true
EOF

cat > /etc/systemd/system/nse-trader.service <<'EOF'
[Unit]
Description=NSE paper trading
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=3600
StartLimitBurst=10

[Service]
User=nse
WorkingDirectory=/opt/nse
EnvironmentFile=/etc/nse.env
ExecStart=/usr/bin/python3 trade.py
Restart=on-failure
RestartSec=30
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/var/lib/nse
PrivateTmp=true
EOF

cat > /etc/systemd/system/nse-recorder.service <<'EOF'
[Unit]
Description=NSE price recorder
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=3600
StartLimitBurst=30

[Service]
User=nse
WorkingDirectory=/opt/nse
EnvironmentFile=/etc/nse.env
ExecStart=/usr/bin/python3 recorder.py
Restart=on-failure
RestartSec=10
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/var/lib/nse
PrivateTmp=true
EOF

systemctl daemon-reload
if [ "${paper}" = "true" ]; then
  systemctl start --no-block nse-trader
fi
if [ "${record}" = "true" ]; then
  systemctl start --no-block nse-recorder
fi
``````

## nse-intraday/terraform/outputs.tf

Prints the ready-made commands for login, backtest, logs and emergency stop.

<!-- FILE: nse-intraday/terraform/outputs.tf | SHA256: 83aad43a5f628f32d5d1b87bf4ea8a45a5c15cb992c82616569515aa6ef70573 -->
``````hcl
locals {
  ssh = "gcloud compute ssh ${google_compute_instance.trader.name} --project ${var.project_id} --zone ${var.zone} --tunnel-through-iap"
}

output "login_command" {
  description = "Run every trading morning before 9:10"
  value       = "${local.ssh} -- -t sudo nse-login"
}

output "emergency_stop_command" {
  value = "${local.ssh} -- -t sudo nse-stop"
}

output "log_command" {
  value = "${local.ssh} -- -t sudo journalctl -u nse-trader -n 100"
}

output "recorder_log_command" {
  value = "${local.ssh} -- -t sudo journalctl -u nse-recorder -n 100"
}

output "download_recordings_command" {
  value = "gcloud storage cp --recursive gs://${google_storage_bucket.ledger.name}/ticks ."
}

output "start_vm_command" {
  description = "For a backtest on an evening or weekend. Wait about 3 minutes before connecting."
  value       = "gcloud compute instances start ${google_compute_instance.trader.name} --project ${var.project_id} --zone ${var.zone}"
}

output "backtest_command" {
  description = "Switches the VM off when it ends. Add --final only for the one-time final test."
  value       = "${local.ssh} -- -t sudo nse-backtest"
}

output "backtest_log_command" {
  value = "${local.ssh} -- -t sudo journalctl -u 'nse-backtest@*' -n 100"
}

output "download_reports_command" {
  value = "gcloud storage cp --recursive gs://${google_storage_bucket.ledger.name}/backtest ."
}

output "download_ledger_command" {
  value = "gcloud storage cp gs://${google_storage_bucket.ledger.name}/ledger/ledger.xlsx ."
}

output "static_ip" {
  description = "Add this to your Kite developer profile before live trading"
  value       = var.enable_static_ip ? google_compute_address.static[0].address : "not enabled"
}
``````

## nse-intraday/tests/test_pipeline.py

Tests for the rules, sizing, charges, shortlist and backtest.

<!-- FILE: nse-intraday/tests/test_pipeline.py | SHA256: 5724319edfded3d8b281247bc0280a299534f3e8b57b997a27dc2af9321f33ca -->
``````python
"""Run with:  python -m unittest discover tests

All data here is invented. It checks the code, not whether the strategy makes money.
"""
import contextlib
import io
import sys
import tempfile
import unittest
import zipfile
from array import array
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import backtest
import kite_data
import settings
import shortlist
from strategy import Candle, Context, Setup, Signal, Value, make_context, mirror


def path_day(points, start=555):
    """Candles from [(close, volume), ...], each opening at the previous close."""
    out, prev = [], points[0][0]
    for i, (p, v) in enumerate(points):
        out.append(Candle(start + i, prev, max(prev, p), min(prev, p), p, v))
        prev = p
    return out


def quiet_day(base, start=555):
    """Swings between base and base + 10 until 15:30."""
    return path_day([(base + abs((i % 20) - 10), 1000) for i in range(930 - start)], start)


def setup_day(base, after=None, volume=3000):
    """Leg up, pullback with an internal swing, rejection at 09:40, retest, then a rally."""
    p = [980, 987, 994, 1000, 1006,      1005, 1004, 1003, 1001, 1000,
         999, 997, 994, 995, 996,        997, 998, 998, 998, 998,
         997, 996, 994, 992, 989]
    points = [(x, 1000) for x in p]
    points += [(985.5, volume), (984.5, volume), (985, volume), (985.5, volume), (990, 500)]
    points += [(988, 800), (987, 800), (989, 800), (991, 800)]           # signal at 09:48
    points += [(x, 1000) for x in (after or [993, 996, 1000, 1003, 1007])]
    points = [(x + base - 1000, v) for x, v in points]
    head = path_day(points)
    return head + quiet_day(base + 2, 555 + len(head))


HISTORY = [quiet_day(1000 - 2 * i) for i in range(9, -1, -1)]


def flip(day):
    """Upside-down prices around 1000, kept positive."""
    return [Candle(c.m, 2000 - c.o, 2000 - c.l, 2000 - c.h, 2000 - c.c, c.v) for c in day]


def quietly(fn, *args, **kw):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        result = fn(*args, **kw)
    return result, out.getvalue()


class Rules(unittest.TestCase):
    def setUp(self):
        self.cfg = settings.load()
        self.cfg.strategy.leg_start = "today"        # the invented days hold a whole move

    def signals(self, history, day):
        ctx = make_context(history, self.cfg.strategy)
        s = Setup(ctx, self.cfg.strategy)
        return [(c.m, sig) for c in day if c.m < 645 and (sig := s.on_minute(c))]

    def test_long_signal(self):
        (m, sig), = self.signals(HISTORY, setup_day(1000))
        self.assertEqual((m, sig.side), (588, 1))
        self.assertTrue(984 < sig.stop < 984.5 and 1005.5 < sig.target < 1006)

    def test_short_is_the_mirror_image(self):
        (m, sig), = self.signals([flip(d) for d in HISTORY], flip(setup_day(1000)))
        (m2, long), = self.signals(HISTORY, setup_day(1000))
        self.assertEqual((m, sig.side), (m2, -1))
        self.assertAlmostEqual(sig.stop, 2000 - long.stop)
        self.assertAlmostEqual(sig.target, 2000 - long.target)

    def test_no_signal_on_low_volume(self):
        self.assertEqual(self.signals(HISTORY, setup_day(1000, volume=300)), [])

    def test_no_signal_when_zone_breaks(self):
        day = setup_day(1000)
        day[26] = day[26]._replace(l=982)                    # beyond 88.6%
        self.assertEqual(self.signals(HISTORY, day), [])

    def test_no_signal_when_first_low_breaks(self):
        day = setup_day(1000)
        day[31] = day[31]._replace(l=984.4)
        self.assertEqual(self.signals(HISTORY, day), [])

    def previous(self, last_day):
        """Setup at today's open, with the move allowed to begin in last_day."""
        self.cfg.strategy.leg_start = "previous"
        return Setup(make_context(HISTORY[:-1] + [last_day], self.cfg.strategy), self.cfg.strategy)

    def test_move_can_begin_in_the_previous_session(self):
        rise = path_day([(1000 + i * 40 / 374, 1000) for i in range(375)])
        s = self.previous(rise)
        self.assertEqual((s.lo, s.hi, s.hi_m), (1000, 1040, 929 - 1440))
        self.assertAlmostEqual(s.top, 1040 - 0.705 * 40)
        self.assertEqual((len(s.bars), s.five, s.touch_m, s.absorb), (75, [], None, None))
        s.on_minute(Candle(555, 1010, 1011, 1009, 1010, 1000))   # opens inside the zone
        self.assertEqual((s.touch_m, s.dead), (555, False))
        s.on_minute(Candle(556, 1010, 1010, 1004, 1005, 1000))   # beyond 88.6%
        self.assertTrue(s.dead)
        s.on_minute(Candle(557, 1005, 1041, 1005, 1041, 1000))   # a new high starts a new move
        self.assertEqual((s.hi, s.dead, s.touch_m), (1041, False, None))

    def test_short_mirrors_the_previous_session(self):
        rise = path_day([(1000 + i * 40 / 374, 1000) for i in range(375)])
        s = self.cfg.strategy
        s.leg_start = "previous"
        ctx = make_context([flip(d) for d in HISTORY[:-1] + [rise]], s)
        self.assertEqual(ctx.side, -1)
        self.assertAlmostEqual(Setup(ctx, s).top + 2000, self.previous(rise).top)

    def test_today_setting_ignores_the_previous_session(self):
        self.assertEqual(make_context(HISTORY, self.cfg.strategy).before, ())

    def test_new_high_after_the_low_is_not_a_pullback(self):
        """A candle can dip and then make the day's high. Its low came before that high."""
        s = settings.load().strategy
        setup = Setup(Context(1, Value(200, 210, 220), 10, {k: 1 for k in range(111, 187)}), s)
        lows = [100, 95, 96, 97, 98]                          # dips, then the last minute spikes
        highs = [101, 99, 100, 101, 170]
        for m in range(555, 560):
            setup.on_minute(Candle(m, 99, 101, 80, 100, 10))
        for i, m in enumerate(range(560, 565)):
            self.assertIsNone(setup.on_minute(Candle(m, lows[i], highs[i], lows[i], highs[i], 100)))
        self.assertTrue(setup.bottom <= 95 <= setup.top)      # the dip is inside the new zone
        self.assertIsNone(setup.absorb)

    def test_no_direction_when_value_is_flat(self):
        self.assertIsNone(make_context([quiet_day(1000)] * 10, self.cfg.strategy))

    def test_signals_do_not_see_the_future(self):
        a = setup_day(1000)
        b = a[:34] + [c._replace(o=1, h=9999, l=1, c=1, v=1) for c in a[34:]]
        self.assertEqual(self.signals(HISTORY, a)[0], self.signals(HISTORY, b)[0])


class Execution(unittest.TestCase):
    def setUp(self):
        self.cfg = settings.load()
        self.cfg.strategy.leg_start = "today"        # the invented days hold a whole move

    def day(self, today, history=HISTORY, n=1):
        ctx = make_context(history, self.cfg.strategy)
        self.stats = Counter()
        return backtest.run_day("2026-01-01", [(f"S{i}", ctx, today) for i in range(n)],
                                self.cfg, self.stats)

    def position(self, side=1, entry=100, stop=98, target=104):
        value = Value(50, 60, 70) if side > 0 else Value(-170, -160, -150)
        return backtest.Position("X", Context(side, value, 5, {}), 10, entry,
                                 Signal(side, stop, target), 600, self.cfg)

    def test_charges_for_one_lakh(self):
        self.assertAlmostEqual(backtest.charges(1e5, 1e5, self.cfg.costs), 82.7, delta=0.1)

    def test_size_respects_both_limits(self):
        for side in (1, -1):
            for entry in (105.0, 990.0, 4800.0):
                for pct in (0.1, 0.5, 2, 5):
                    stop = entry * (1 - side * pct / 100)
                    q = backtest.size(side, entry, stop, self.cfg.risk, self.cfg.costs)
                    fill = stop * (1 - side * self.cfg.costs.slippage_pct / 100)
                    loss = -backtest.net_pnl(side, q, entry, fill, self.cfg.costs)[0]
                    self.assertGreater(q, 0)
                    self.assertLessEqual(loss, 500)
                    self.assertLessEqual(q * entry, 100000)

    def test_fills_at_next_open_and_hits_target(self):
        t, = self.day(setup_day(1000))
        self.assertEqual((t["in"], t["reason"]), ("09:49", "target"))
        self.assertAlmostEqual(t["entry"], 991 * 1.0003, places=2)
        self.assertGreater(t["pnl"], 0)

    def test_short_trade_wins_too(self):
        t, = self.day(flip(setup_day(1000)), [flip(d) for d in HISTORY])
        self.assertEqual((t["side"], t["reason"]), ("SHORT", "target"))
        self.assertGreater(t["pnl"], 0)

    def test_losing_trade_stays_near_limit(self):
        t, = self.day(setup_day(1000, after=[988, 985, 983, 981]))
        self.assertEqual(t["reason"], "stop")
        self.assertTrue(-500.5 <= t["pnl"] < -300)

    def test_one_position_at_a_time(self):
        self.assertEqual(len(self.day(setup_day(1000), n=3)), 1)
        self.assertEqual(self.stats["skipped: already in a trade"], 2)

    def test_stop_wins_when_both_are_hit(self):
        for side, stop, target in ((1, 98, 104), (-1, 102, 96)):
            result = self.position(side, stop=stop, target=target).step(
                Candle(600, 100, 105, 95, 100, 1))
            self.assertEqual(result[1], "stop")

    def test_gap_through_stop_fills_at_the_open(self):
        price, _ = self.position().step(Candle(600, 95, 96, 94, 95, 1))
        self.assertAlmostEqual(price, 95 * 0.9997)

    def test_closed_by_flat_time(self):
        price, reason = self.position().step(Candle(910, 101, 101, 101, 101, 1))
        self.assertEqual(reason, "end of day")


class Shortlist(unittest.TestCase):
    OLD = ("SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP\n"
           "AAA,EQ,1,110,100,105,1,1,1,5000,01-JAN-2024\nBBB,BE,1,2,1,1,1,1,1,1,01-JAN-2024\n")
    NEW = ("TradDt,TckrSymb,SctySrs,HghPric,LwPric,ClsPric,TtlTrfVal\n"
           "2024-01-02,AAA,EQ,110,100,105,5000\n")
    FULL = ("SYMBOL, SERIES, DATE1, HIGH_PRICE, LOW_PRICE, CLOSE_PRICE, TURNOVER_LACS\n"
            "AAA, EQ, 03-Jan-2024, 110, 100, 105, 0.05\n")

    def test_reads_all_layouts_and_zips(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "new.csv").write_text(self.NEW)
            Path(d, "full.csv").write_text(self.FULL)
            Path(d, "junk.csv").write_text("a,b\n1,2\n")
            with zipfile.ZipFile(Path(d, "old.zip"), "w") as z:
                z.writestr("old.csv", self.OLD)
            data, bad = shortlist.read_bhavcopy(d, "2024-01", "2024-01")
        self.assertEqual(list(data["2024-01"]), ["AAA"])
        days = shortlist.by_day(data["2024-01"]["AAA"])
        self.assertEqual({v[0] for v in days.values()}, {5000})
        self.assertEqual(len(days), 3)
        self.assertEqual(len(bad), 1)
        self.assertIn("(columns: A, B)", bad[0])

    def test_renamed_stock_keeps_its_history(self):
        def row(day, symbol, isin, price):
            return f"{day},{symbol},EQ,{price + 5},{price - 5},{price},5000,{isin}\n"
        head = "TradDt,TckrSymb,SctySrs,HghPric,LwPric,ClsPric,TtlTrfVal,ISIN\n"
        with tempfile.TemporaryDirectory() as d:
            # OLD becomes NEW halfway through January. KEEP only gets a new ISIN, as after a split.
            Path(d, "2024-01-03.csv").write_text(head + row("2024-01-03", "OLD", "IN1", 100)
                                                 + row("2024-01-03", "KEEP", "IN2", 200))
            Path(d, "2024-01-20.csv").write_text(head + row("2024-01-20", "NEW", "IN1", 110)
                                                 + row("2024-01-20", "KEEP", "IN3", 100))
            data, _ = shortlist.read_bhavcopy(d, "2024-01", "2024-01")
        self.assertEqual(set(data["2024-01"]), {"NEW", "KEEP"})
        for symbol in ("NEW", "KEEP"):
            self.assertEqual(len(shortlist.by_day(data["2024-01"][symbol])), 2)

    def test_month_from_file_name(self):
        for name, month in (
                ("cm05JAN2024bhav.csv.zip", "2024-01"), ("a/2019/cm31DEC2020bhav.csv", "2020-12"),
                ("BhavCopy_NSE_CM_0_0_0_20240708_F_0000.csv.zip", "2024-07"),
                ("sec_bhavdata_full_20122023.csv", "2023-12"), ("2023-05-31.csv", "2023-05"),
                ("bhav_010124.csv", None), ("2024.csv", None), ("all.csv", None)):
            self.assertEqual(shortlist.file_month(name), month, name)

    def test_uses_only_earlier_months(self):
        s = settings.load().shortlist
        def month(m, a, b):
            return {x: array("d", [n for d in range(1, 21) for n in
                                     (date(2024, m, d).toordinal(), v, 2.0, 500)])
                    for x, v in (("A", a), ("B", b))}
        data = {f"2024-0{m}": month(m, 100, 50) for m in (1, 2, 3)}
        self.assertEqual(shortlist.pick(data, "2024-04", s), ["A", "B"])
        data["2024-04"] = month(4, 1, 10**9)
        self.assertEqual(shortlist.pick(data, "2024-04", s), ["A", "B"])
        self.assertIsNone(shortlist.pick(data, "2024-03", s))


class FakeKite:
    """Rising quiet days with a full setup every third day."""

    def __init__(self):
        self.calls = 0

    def instruments(self):
        return {"AAA": "1"}

    def candles(self, token, month):
        self.calls += 1
        out, d = [], date.fromisoformat(month + "-01")
        while f"{d:%Y-%m}" == month:
            if d.weekday() < 5:
                n = d.toordinal() - 738000
                day = setup_day(1000 + 2 * n) if n % 3 == 0 else quiet_day(1000 + 2 * n)
                out += [[f"{d}T{c.m // 60:02d}:{c.m % 60:02d}:00+0530", c.o, c.h, c.l, c.c, c.v]
                        for c in day]
            d += timedelta(days=1)
        return out


class EndToEnd(unittest.TestCase):
    def test_whole_pipeline_and_single_use_holdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = settings.load()
            cfg.strategy.leg_start = "today"        # the invented days hold a whole move
            bhav = Path(tmp, "bhav")
            bhav.mkdir()
            cfg.data.bhavcopy_dir, cfg.data.data_dir = str(bhav), Path(tmp, "data")
            cfg.data.years, cfg.validation.holdout_months = 1, 3
            rows = ["TradDt,TckrSymb,SctySrs,HghPric,LwPric,ClsPric,TtlTrfVal"]
            d = date(2024, 9, 1)
            while d < date(2026, 1, 1):
                if d.weekday() < 5:
                    rows += [f"{d},AAA,EQ,1030,1000,1010,900", f"{d},GONE,EQ,1030,1000,1010,800"]
                d += timedelta(days=1)
            Path(bhav, "all.csv").write_text("\n".join(rows))

            picks, _ = quietly(shortlist.build, cfg, date(2026, 1, 15))
            self.assertEqual((min(picks), max(picks), len(picks)), ("2025-01", "2025-12", 12))
            kite = FakeKite()
            (missing, _), _ = quietly(kite_data.download, cfg, kite)
            self.assertEqual((missing, kite.calls), (["GONE"], 13))
            quietly(kite_data.download, cfg, kite)
            self.assertEqual(kite.calls, 13)                 # re-running fetches nothing

            _, text = quietly(backtest.main, [], cfg)
            self.assertIn("DEVELOPMENT: 9 months", text)
            self.assertNotIn("HELD BACK", text)
            self.assertIn("GONE", text)
            saved = Path(cfg.data.data_dir, "trades.csv").read_text().splitlines()
            self.assertGreater(len(saved), 5)
            self.assertTrue(all(x[:7] < "2025-10" for x in saved[1:]))

            _, text = quietly(backtest.main, ["--final"], cfg)
            self.assertIn("HELD BACK: 3 months", text)
            with self.assertRaises(SystemExit):
                quietly(backtest.main, ["--final"], cfg)


if __name__ == "__main__":
    unittest.main()
``````

## nse-intraday/tests/test_paper.py

Tests for paper trading, alerts, restarts and the ledger.

<!-- FILE: nse-intraday/tests/test_paper.py | SHA256: ca51fb17be42490da255365f0b14155f1271a2fadaccdf9256560d97cb62d169 -->
``````python
"""Paper trading against a simulated market, clock and Telegram. Nothing leaves this PC."""
import contextlib
import csv
import io
import json
import sys
import tempfile
import threading
import unittest
from collections import Counter
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import backtest
import ledger
import login
import settings
import shortlist
import trade
from kite_data import KiteError
from strategy import make_context
from telegram import Telegram
from test_pipeline import HISTORY, flip, quiet_day, setup_day

TODAY = date(2026, 1, 15)                                     # a Thursday


class SimClock:
    def __init__(self, hhmm="08:40", day=TODAY):
        self.t = datetime.combine(day, datetime.strptime(hhmm, "%H:%M").time(), login.IST)
        self.events = []                                      # [(minute, function)]

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += timedelta(seconds=seconds)
        for event in [e for e in self.events if self.t.hour * 60 + self.t.minute >= e[0]]:
            self.events.remove(event)
            event[1]()


class Market:
    """A fake Kite. Each minute shows its open, high, low, then close."""

    def __init__(self, clock, today, history=HISTORY):
        self.clock, self.token, self.down, self.requests = clock, None, (0, 0), 0
        self.today, self.past = today, {}
        d, days = TODAY, list(history)
        while days:
            d -= timedelta(days=1)
            if d.weekday() < 5:
                self.past[str(d)] = days.pop()

    def instruments(self):
        return {s: s for s in self.today}

    def check_login(self):
        if self.token != "good":
            raise KiteError("bad token", 403)

    @staticmethod
    def rows(day, candles):
        return [[f"{day}T{c.m // 60:02d}:{c.m % 60:02d}:00+0530", c.o, c.h, c.l, c.c, c.v]
                for c in candles]

    def candles_between(self, token, first, last, tries=5):
        out = []
        for d, candles in sorted(self.past.items()):
            if str(first) <= d <= str(last):
                out += self.rows(d, candles)
        if str(first) <= str(TODAY) <= str(last):
            m = self.clock.now().hour * 60 + self.clock.now().minute
            out += self.rows(TODAY, [c for c in self.today[token] if c.m <= m])
        return out

    def quotes(self, symbols):
        self.requests += 1
        now = self.clock.now()
        m = now.hour * 60 + now.minute
        if self.down[0] <= m < self.down[1]:
            raise KiteError("offline")
        out = {}
        for s in symbols:
            past = [c for c in self.today[s] if c.m < m]
            cur = next((c for c in self.today[s] if c.m == m), None)
            when = now
            prices = [cur.o, cur.h, cur.l, cur.c][:1 + now.second // 15] if cur else []
            if not prices and past:
                when = now.replace(hour=past[-1].m // 60, minute=past[-1].m % 60, second=59)
            if not prices and not past:
                out[s] = {"last_trade_time": "2026-01-14 15:29:59", "last_price": 1, "volume": 9,
                          "ohlc": {"open": 1, "high": 1, "low": 1}}
                continue
            seen = prices or [past[-1].c]
            out[s] = {
                "last_trade_time": f"{when:%Y-%m-%d %H:%M:%S}", "last_price": seen[-1],
                "volume": sum(c.v for c in past) + (cur.v * len(prices) / 4 if cur else 0),
                "ohlc": {"open": self.today[s][0].o,
                         "high": max([c.h for c in past] + prices),
                         "low": min([c.l for c in past] + prices)}}
        return out


class FakeTelegram:
    def __init__(self):
        self.sent, self.files = [], {}

    def send(self, text):
        self.sent.append(text)

    def send_file(self, path):
        self.files[path.name] = path.read_text(encoding="utf-8")

    def flush(self, seconds=0):
        return True


class Paper(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = settings.load()
        self.cfg.strategy.leg_start = "today"        # the invented days hold a whole move
        self.cfg.data.data_dir = Path(tmp.name)
        self.tg = FakeTelegram()

    def start(self, today, history=HISTORY, at="08:40", login_at=526):
        self.clock = SimClock(at)
        self.market = Market(self.clock, today, history)
        shortlist.write_picks(self.cfg.data.data_dir / "live_shortlist.csv",
                              {"2026-01": list(today)})
        if login_at:
            self.clock.events.append(
                (login_at, lambda: login.save(self.cfg, "good", str(TODAY))))
        return self.trader()

    def trader(self):
        self.market.token = None
        return trade.Trader(self.cfg, self.market, self.tg, self.clock)

    def run_quietly(self, trader):
        with contextlib.redirect_stdout(io.StringIO()):
            trader.run()

    def rows(self, name):
        return ledger.read(self.cfg.data.data_dir / "ledger" / name)

    def expected(self, today, history=HISTORY):
        ctx = make_context(history, self.cfg.strategy)
        return backtest.run_day(str(TODAY), [(s, ctx, c) for s, c in today.items()],
                                self.cfg, Counter())

    def said(self, text):
        return [m for m in self.tg.sent if text in m]

    def test_paper_matches_backtest(self):
        flipped = [flip(d) for d in HISTORY]
        for day, history, word in (
                (setup_day(1000), HISTORY, "PROFIT BOOKED"),
                (setup_day(1000, after=[988, 985, 983, 981]), HISTORY, "LOSS BOOKED"),
                (flip(setup_day(1000)), flipped, "PROFIT BOOKED")):
            with self.subTest(word=word):
                self.setUp()
                self.run_quietly(self.start({"AAA": day}, history))
                want, = self.expected({"AAA": day}, history)
                got, = self.rows("trades.csv")
                self.assertEqual({k: str(v) for k, v in want.items()},
                                 {k: got[k] for k in want})
                self.assertEqual(len(self.said("TRADE OPENED")), 1)
                self.assertEqual(len(self.said(word)), 1)
                self.assertEqual(len(self.said("no open positions")), 1)

    def test_messages_and_files(self):
        self.run_quietly(self.start({"AAA": setup_day(1000), "BBB": setup_day(1000)}))
        self.assertIn("log in", self.tg.sent[0])
        self.assertIn("Long only: AAA, BBB", self.tg.sent[1])
        self.assertIn("DAY SUMMARY", self.tg.sent[-1])
        self.assertEqual(list(self.tg.files), [
            "trades.csv", f"shortlist_{TODAY}.csv", f"daily_{TODAY}.csv"])
        results = {r["symbol"]: r["result"] for r in self.rows("shortlist.csv")}
        self.assertEqual(results, {"AAA": "traded", "BBB": "skipped: already in a trade"})
        day, = self.rows("daily.csv")
        self.assertEqual((day["trades"], day["wins"], day["watched"]), ("1", "1", "2"))
        self.assertAlmostEqual(float(day["balance"]), 50000 + float(day["net"]), places=2)

    def test_square_off_at_end_of_day(self):
        day = setup_day(1000)[:34]
        day += [c._replace(m=589 + i, o=991, h=991.2, l=990.8, c=991)
                for i, c in enumerate(quiet_day(1000, 589))]
        self.run_quietly(self.start({"AAA": day}))
        self.assertEqual(self.rows("trades.csv")[0]["reason"], "end of day")
        self.assertEqual(self.rows("trades.csv")[0]["out"], "15:10")
        self.assertEqual(len(self.said("SQUARED OFF, LOSS BOOKED")), 1)

    def test_no_login_means_no_trading(self):
        self.run_quietly(self.start({"AAA": setup_day(1000)}, login_at=None))
        self.assertEqual(len(self.said("Please log in")), 2)
        self.assertEqual(len(self.said("NOT TRADING TODAY: no Kite login")), 1)
        self.assertEqual(self.rows("trades.csv"), [])
        self.assertEqual(len(self.tg.files), 3)

    def test_holiday(self):
        self.run_quietly(self.start({"AAA": []}))
        self.assertEqual(len(self.said("Market looks closed")), 1)
        self.assertEqual(self.said("TRADE OPENED"), [])

    def crash_at(self, minute, today):
        def boom():
            raise RuntimeError("crash")
        trader = self.start(today)
        self.clock.events.append((minute, boom))
        with self.assertRaises(RuntimeError):
            self.run_quietly(trader)

    def test_restart_with_open_trade_gives_the_same_result(self):
        today = {"AAA": setup_day(1000)}
        self.crash_at(591, today)
        self.clock.sleep(75)
        self.run_quietly(self.trader())
        want, = self.expected(today)
        got, = self.rows("trades.csv")
        self.assertEqual((got["exit"], got["out"]), (str(want["exit"]), want["out"]))
        self.assertEqual(len(self.said("TRADE OPENED")), 1)

    def test_trades_again_after_an_early_restart(self):
        today = {"AAA": setup_day(1000)}
        self.crash_at(565, today)
        self.clock.sleep(130)
        self.run_quietly(self.trader())
        self.assertEqual(self.rows("trades.csv")[0]["in"], self.expected(today)[0]["in"])

    def test_late_start_still_works(self):
        today = {"AAA": setup_day(1000)}
        trader = self.start(today, at="09:22", login_at=None)
        login.save(self.cfg, "good", str(TODAY))
        self.run_quietly(trader)
        self.assertEqual(self.rows("trades.csv")[0]["in"], self.expected(today)[0]["in"])

    def test_signal_missed_while_offline_is_not_traded(self):
        trader = self.start({"AAA": setup_day(1000)})
        self.market.down = (587, 590)
        self.run_quietly(trader)
        self.assertEqual(self.rows("trades.csv"), [])
        self.assertEqual(len(self.said("PRICE DATA LOST")), 1)

    def test_open_trade_survives_lost_prices(self):
        today = {"AAA": setup_day(1000)}
        trader = self.start(today)
        self.market.down = (590, 600)
        self.run_quietly(trader)
        self.assertEqual(self.rows("trades.csv")[0]["exit"], str(self.expected(today)[0]["exit"]))
        self.assertIn("AAA is still open", self.said("PRICE DATA LOST")[0])

    def test_emergency_stop(self):
        trader = self.start({"AAA": setup_day(1000)})
        stop = self.cfg.data.data_dir / "run" / f"{TODAY}.stop"
        self.clock.events.append((591, stop.touch))
        self.run_quietly(trader)
        self.assertEqual(self.rows("trades.csv")[0]["reason"], "emergency stop")
        self.assertEqual(len(self.said("EMERGENCY STOP")), 1)

    def test_finished_day_does_not_run_twice(self):
        self.run_quietly(self.start({"AAA": setup_day(1000)}))
        n = len(self.tg.sent)
        self.run_quietly(self.trader())
        self.assertEqual(len(self.tg.sent), n)

    def test_excel_keeps_notes(self):
        try:
            from openpyxl import load_workbook
        except ImportError:
            self.skipTest("openpyxl is not installed")
        self.run_quietly(self.start({"AAA": setup_day(1000)}))
        base = self.cfg.data.data_dir / "ledger"
        t, = self.rows("trades.csv")
        ledger.write(base / "notes.csv", ledger.NOTES, [
            {"date": t["date"], "symbol": "AAA", "in": t["in"], "note": "good entry"}])
        book = load_workbook(ledger.workbook(self.cfg))
        self.assertEqual(book.sheetnames, ["Summary", "Daily", "Shortlist", "Trades"])
        self.assertEqual([c.value for c in book["Trades"][2]][-1], "good entry")
        self.assertEqual(book["Summary"]["A2"].value, "paper")

    def test_live_mode_is_refused(self):
        old, sys.argv = sys.argv, ["trade.py", "--live"]
        try:
            with self.assertRaises(SystemExit):
                trade.main()
        finally:
            sys.argv = old


class TelegramSending(unittest.TestCase):
    def test_retries_in_order_and_sends_files(self):
        got, fail = [], [500, 429]

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                code = fail.pop() if fail else 200
                if code == 200:
                    got.append((self.path, body))
                self.send_response(code)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()) as out:
            path = Path(d, "trades.csv")
            path.write_text("a,b\n1,2\n")
            tg = Telegram("SECRET", 42, "paper", f"http://127.0.0.1:{server.server_port}", wait=0.01)
            tg.send("first")
            tg.send("second")
            tg.send_file(path)
            self.assertTrue(tg.flush(10))
        self.assertEqual([p for p, _ in got], [
            "/botSECRET/sendMessage", "/botSECRET/sendMessage", "/botSECRET/sendDocument"])
        self.assertEqual(json.loads(got[0][1]), {"chat_id": "42", "text": "[PAPER] first"})
        self.assertIn(b'filename="trades.csv"', got[2][1])
        self.assertIn(b"1,2", got[2][1])
        self.assertNotIn("SECRET", out.getvalue())


class LiveShortlist(unittest.TestCase):
    def test_picks_current_month_and_keeps_old_ones(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = settings.load()
            cfg.strategy.leg_start = "today"        # the invented days hold a whole move
            cfg.data.data_dir, cfg.data.bhavcopy_dir = Path(d, "data"), str(Path(d, "b"))
            Path(d, "b").mkdir()
            rows = [["TradDt", "TckrSymb", "SctySrs", "HghPric", "LwPric", "ClsPric", "TtlTrfVal"]]
            day = date(2025, 9, 1)
            while day < date(2026, 1, 1):
                if day.weekday() < 5:
                    rows.append([day, "AAA", "EQ", 1030, 1000, 1010, 900])
                day += timedelta(days=1)
            with open(Path(d, "b", "x.csv"), "w", newline="") as f:
                csv.writer(f).writerows(rows)
            with contextlib.redirect_stdout(io.StringIO()):
                shortlist.build_live(cfg, "2025-12")
                shortlist.build_live(cfg, "2026-01")
                with self.assertRaises(SystemExit):
                    shortlist.build_live(cfg, "2026-02")
            picks = settings.read_picks(cfg.data.data_dir / "live_shortlist.csv")
        self.assertEqual(picks, {"2025-12": ["AAA"], "2026-01": ["AAA"]})


if __name__ == "__main__":
    unittest.main()
``````

## nse-intraday/tests/test_vm.py

Tests for the VM jobs with a simulated bucket.

<!-- FILE: nse-intraday/tests/test_vm.py | SHA256: 773807e1fa06b513e3d5ba03acc7c546fa72a5505591d3265090d15a6a119642 -->
``````python
"""The VM jobs against a simulated bucket, Kite and Telegram. Nothing leaves this PC."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import backtest_job
import cloud
import login
import settings
import trade
from test_paper import TODAY, FakeTelegram, Market, SimClock
from test_pipeline import FakeKite, setup_day

SATURDAY = datetime(2026, 1, 17, 10, 0, tzinfo=login.IST)


class Bucket:
    """Stands in for cloud._open. Lists two files per page."""

    def __init__(self):
        self.files = {}                                       # (bucket, name) -> bytes
        self.reads = []

    def open(self, url, body=None, headers=None):
        u = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        parts = u.path.split("/")
        bucket = parts[parts.index("b") + 1]
        if body is not None:
            self.files[bucket, q["name"]] = body
            return io.BytesIO(b"{}")
        if q.get("alt") == "media":
            name = urllib.parse.unquote(parts[-1])
            if (bucket, name) not in self.files:
                raise urllib.error.HTTPError(url, 404, "missing", {}, io.BytesIO())
            self.reads.append(name)
            return io.BytesIO(self.files[bucket, name])
        names = sorted(n for b, n in self.files if b == bucket and n.startswith(q.get("prefix", "")))
        at = int(q.get("pageToken") or 0)
        reply = {"items": [{"name": n, "size": str(len(self.files[bucket, n]))}
                           for n in names[at:at + 2]]}
        if at + 2 < len(names):
            reply["nextPageToken"] = str(at + 2)
        return io.BytesIO(json.dumps(reply).encode())

    def add_bhavcopies(self, first, last):
        d = first
        while d <= last:
            if d.weekday() < 5:
                self.files["bhav", f"daily/{d.year}/cm{d:%d%b%Y}bhav.csv".replace(
                    f"{d:%b}", f"{d:%b}".upper())] = (
                    "TradDt,TckrSymb,SctySrs,HghPric,LwPric,ClsPric,TtlTrfVal\n"
                    f"{d},AAA,EQ,1030,1000,1010,900\n").encode()
            d += timedelta(days=1)


class Vm(unittest.TestCase):
    def setUp(self):
        self.bucket, self.tg = Bucket(), FakeTelegram()
        env = {"GCP_PROJECT": "p", "GCS_BUCKET": "ledger", "BHAVCOPY_BUCKET": "bhav",
               "BHAVCOPY_PREFIX": "daily/", "PAPER_TRADING": "true"}
        for patch in (mock.patch.dict(os.environ, env), mock.patch.object(cloud, "_open", self.bucket.open)):
            patch.start()
            self.addCleanup(patch.stop)
        self.cfg = self.new_disk()

    def new_disk(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = settings.load()
        cfg.strategy.leg_start = "today"        # the invented days hold a whole move
        cfg.data.data_dir = Path(tmp.name)
        cfg.data.years, cfg.data.end_month, cfg.validation.holdout_months = 1, "2025-12", 3
        return cfg

    def job(self, cfg=None, final=False, kite=None):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(sys, "__stdout__", io.StringIO()):
            return backtest_job.run(cfg or self.cfg, self.tg, SATURDAY, final, kite)

    def test_downloads_reports_and_reuses_candles(self):
        self.bucket.add_bhavcopies(date(2024, 6, 3), date(2025, 12, 31))
        login.save(self.cfg, "good", "2026-01-17")
        kite = FakeKite()
        self.assertTrue(self.job(kite=kite), self.tg.sent)
        self.assertEqual(kite.calls, 13)
        self.assertIn("DEVELOPMENT: 9 months", self.tg.sent[-1])
        self.assertNotIn("HELD BACK", self.tg.sent[-1])
        self.assertIn("trades.csv", self.tg.files)
        saved = [n for b, n in self.bucket.files if b == "ledger"]
        self.assertEqual(sum(n.startswith("minute/AAA/") for n in saved), 13)
        self.assertEqual(sum(n.startswith("backtest/") for n in saved), 2)
        self.assertFalse(any("JUN2024" in n for n in self.bucket.reads))    # before the period

        fresh = self.new_disk()                               # new VM, no login: uses the bucket
        self.assertTrue(self.job(fresh), self.tg.sent)
        self.assertIn("DEVELOPMENT: 9 months", self.tg.sent[-1])

        self.assertTrue(self.job(final=True), self.tg.sent)
        self.assertIn("HELD BACK: 3 months", self.tg.sent[-1])
        self.assertFalse(self.job(self.new_disk(), final=True))    # remembered on another disk
        self.assertIn("already used", self.tg.sent[-1])

    def test_unreadable_files_are_explained(self):
        self.bucket.files["bhav", "daily/all.csv"] = b"Ticker,Px\nAAA,1\n"
        self.assertFalse(self.job())
        self.assertIn("TICKER, PX", self.tg.sent[-1])

    def test_never_during_trading_hours(self):
        def at(day, hour):
            return datetime(2026, 1, day, hour, 30, tzinfo=login.IST)
        self.assertTrue(backtest_job.blocked(at(16, 9)))
        self.assertFalse(backtest_job.blocked(at(16, 18)))
        self.assertFalse(backtest_job.blocked(at(17, 9)))
        with mock.patch.dict(os.environ, {"PAPER_TRADING": "false"}):
            self.assertFalse(backtest_job.blocked(at(16, 9)))
        with mock.patch.dict(os.environ, {"PAPER_TRADING": "false", "RECORD_TICKS": "true"}):
            self.assertTrue(backtest_job.blocked(at(16, 9)))
        with self.assertRaises(SystemExit):
            backtest_job.check(self.cfg, at(16, 9), False, True)

    def paper(self):
        clock = SimClock("08:20")
        clock.events.append((526, lambda: login.save(self.cfg, "good", str(TODAY))))
        market = Market(clock, {"AAA": setup_day(1000)})
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            trade.Trader(self.cfg, market, self.tg, clock).run()

    def test_paper_builds_the_monthly_shortlist_itself(self):
        self.bucket.add_bhavcopies(date(2025, 9, 1), date(2025, 12, 31))
        self.paper()
        self.assertEqual(self.tg.sent[0], "New shortlist for 2026-01: AAA")
        self.assertIn(b"2026-01,1,AAA", self.bucket.files["ledger", "live_shortlist.csv"])
        self.assertTrue(any("PROFIT BOOKED" in m for m in self.tg.sent))
        self.assertIn(("ledger", "ledger/trades.csv"), self.bucket.files)

    def test_incomplete_last_month_means_no_trading(self):
        self.bucket.add_bhavcopies(date(2025, 9, 1), date(2025, 12, 23))
        self.paper()
        self.assertIn("Newest day found: 2025-12-23", self.tg.sent[0])
        self.assertIn("NOT TRADING TODAY: no shortlist", self.tg.sent[1])


if __name__ == "__main__":
    unittest.main()
``````

## nse-intraday/tests/test_recorder.py

Tests for recording and the order-flow rules, with a simulated price stream.

<!-- FILE: nse-intraday/tests/test_recorder.py | SHA256: 7da9c659b736caf1a7269d749e421fbc62de4a470f4b5030edd162af11a01312 -->
``````python
"""Price recording and order flow, with a simulated price stream. Nothing leaves this PC."""
import base64
import contextlib
import gzip
import hashlib
import importlib.util
import io
import os
import socket
import struct
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cloud
import login
import net
import orderflow
import recorder
import settings
import shortlist
from orderflow import FlowBar, absorbed, buyers_took_over, effort_result
from test_paper import TODAY, FakeTelegram, SimClock

TOKEN = 408065


def packet(when, price, volume, token=TOKEN, bid=99.95, ask=100.05, traded=None):
    head = struct.pack(">16I", token, round(price * 100), 5, 0, volume, 700, 800, 0, 0, 0, 0,
                       int((traded or when).timestamp()), 0, 0, 0, int(when.timestamp()))
    depth = b"".join(struct.pack(">IIHxx", 10 + i, round((bid - i * 0.05) * 100), 1) for i in range(5))
    depth += b"".join(struct.pack(">IIHxx", 20 + i, round((ask + i * 0.05) * 100), 2) for i in range(5))
    return head + depth


def message(*packets):
    return struct.pack(">H", len(packets)) + b"".join(struct.pack(">H", len(p)) + p for p in packets)


class FakeFeed:
    """One update every 5 seconds. Trades swing between the bid and the ask."""
    clock = None
    down = (0, 0)                                             # minutes when nothing connects
    silent = (0, 0)                                           # minutes with heartbeats only
    good = "good"
    holiday = False
    crash_at = None

    def __init__(self, key, token, instruments):
        if token != self.good:
            raise recorder.FeedError("WebSocketBadStatusException", 403)
        if self.down[0] <= self.now() < self.down[1]:
            raise recorder.FeedError("ConnectionRefusedError")
        assert instruments == [TOKEN]

    @classmethod
    def now(cls):
        t = cls.clock.now()
        return t.hour * 60 + t.minute

    def receive(self):
        self.clock.sleep(5)
        t, m = self.clock.now(), self.now()
        if self.crash_at == m:
            type(self).crash_at = None
            raise RuntimeError("crash")
        if self.down[0] <= m < self.down[1]:
            raise recorder.FeedError("connection closed")
        if self.silent[0] <= m < self.silent[1]:
            return b"\x00"
        if self.holiday or m < 548:
            return message(packet(t, 100, 5000, traded=t - timedelta(days=1)))
        if m < 555:                                           # the opening auction
            return message(packet(t, 100, 1000, traded=t.replace(hour=9, minute=7)))
        n = (t.hour * 3600 + t.minute * 60 + t.second - 33300) // 5
        return message(packet(t, 100.05 if n % 2 else 99.95, 1000 + 10 * (n + 1)))

    def close(self):
        pass


class FakeKite:
    key, token = "k", None

    def instruments(self):
        return {"AAA": str(TOKEN)}


class Recording(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = settings.load()
        self.cfg.data.data_dir = Path(tmp.name)
        self.cfg.recorder.stop_time = 600                     # a short day, 10:00
        self.tg = FakeTelegram()
        shortlist.write_picks(self.cfg.data.data_dir / "live_shortlist.csv", {"2026-01": ["AAA"]})

    def record(self, at="08:40", login_at=526, clock=None, **feed):
        self.clock = clock or SimClock(at)
        if login_at:
            self.clock.events.append((login_at, lambda: login.save(self.cfg, "good", str(TODAY))))
        self.feed = type("F", (FakeFeed,), {"clock": self.clock, **feed})
        return self.again()

    def again(self):
        with contextlib.redirect_stdout(io.StringIO()):
            r = recorder.Recorder(self.cfg, FakeKite(), self.tg, self.clock, self.feed)
            r.run()
        return r

    def bars(self):
        found = orderflow.ticks(orderflow.day_files(self.cfg, str(TODAY)))
        return orderflow.flow_bars(found, self.cfg.orderflow)["AAA"]

    def test_full_day(self):
        self.record()
        self.assertIn("1 stocks", self.tg.sent[-1])
        self.assertIn("Interruptions: 0", self.tg.sent[-1])
        bars = self.bars()
        self.assertEqual([b.m for b in bars], list(range(555, 600, 5)))
        self.assertFalse(any(b.partial for b in bars))
        self.assertEqual(bars[1].v, 600)                      # 60 updates of 10 shares
        self.assertEqual((bars[1].delta, bars[1].unknown), (0, 0))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            orderflow.report(self.cfg, str(TODAY))
        self.assertRegex(out.getvalue(), r"AAA +9 +0 +0% +\+0%")

    def test_disconnect_is_counted_and_marks_candles(self):
        r = self.record(down=(568, 572))                      # 09:28 to 09:32
        self.assertTrue(any("INTERRUPTED" in x for x in self.tg.sent))
        self.assertTrue(any("RESUMED" in x for x in self.tg.sent))
        self.assertEqual(len(r.gaps), 1)
        self.assertEqual([b.m for b in self.bars() if b.partial], [565, 570])

    def test_reconnects_when_only_heartbeats_arrive(self):
        self.record(silent=(570, 574))
        self.assertEqual(sum("INTERRUPTED" in x for x in self.tg.sent), 1)
        self.assertIn("Interruptions: 1", self.tg.sent[-1])

    def test_crash_keeps_earlier_minutes_and_starts_a_new_file(self):
        with self.assertRaises(RuntimeError):
            self.record(crash_at=570)
        self.again()
        self.assertEqual(len(orderflow.day_files(self.cfg, str(TODAY))), 2)
        self.assertEqual(self.bars()[-1].m, 595)
        self.assertEqual(self.bars()[0].v, 600)

    def test_damaged_file_gives_the_rows_before_the_damage(self):
        self.record()
        path = orderflow.day_files(self.cfg, str(TODAY))[0]
        whole = len(list(orderflow.read_rows(path)))
        path.write_bytes(path.read_bytes()[:-40])
        self.assertTrue(whole - 20 < len(list(orderflow.read_rows(path))) < whole)

    def test_holiday(self):
        self.record(holiday=True)
        self.assertIn("Market looks closed", self.tg.sent[-1])
        self.assertEqual(orderflow.day_files(self.cfg, str(TODAY)), [])

    def test_late_login_still_records(self):
        self.record(login_at=575)
        self.assertEqual(sum("Please log in" in x for x in self.tg.sent), 2)
        self.assertEqual([b.m for b in self.bars()][-1], 595)
        self.assertTrue(self.bars()[0].partial)

    def test_new_login_after_refusal(self):
        clock = SimClock("08:40")
        clock.events.append((520, lambda: login.save(self.cfg, "stale", str(TODAY))))
        self.record(clock=clock, login_at=550)
        self.assertEqual(sum("REFUSED" in x for x in self.tg.sent), 1)
        self.assertIn("RECORDED", self.tg.sent[-1])

    def test_no_login(self):
        self.record(login_at=None)
        self.assertIn("no working Kite login", self.tg.sent[-1])

    def test_waits_for_the_trader_to_pick_stocks(self):
        path = self.cfg.data.data_dir / "live_shortlist.csv"
        path.unlink()
        clock = SimClock("08:20")
        clock.events.append((530, lambda: shortlist.write_picks(path, {"2026-01": ["AAA"]})))
        with mock.patch.dict(os.environ, {"PAPER_TRADING": "true"}):
            self.record(clock=clock)
        self.assertEqual(len(self.tg.sent), 1)                # trade.py sends the reminders
        self.assertIn("RECORDED", self.tg.sent[0])

    def test_uploads_only_what_the_bucket_lacks(self):
        folder = orderflow.tick_folder(self.cfg)
        folder.mkdir()
        for day in ("2026-01-13", "2026-01-14"):
            (folder / f"{day}.1.csv.gz").write_bytes(gzip.compress(b"x"))
        size = (folder / "2026-01-13.1.csv.gz").stat().st_size
        with mock.patch.dict(os.environ, {"GCP_PROJECT": "p"}), \
                mock.patch.object(cloud, "download", return_value=False), \
                mock.patch.object(cloud, "list_files",
                                  return_value=[("ticks/2026-01-13.1.csv.gz", size)]), \
                mock.patch.object(cloud, "upload") as upload:
            self.record()
        names = {c.args[1] for c in upload.call_args_list}
        self.assertEqual(names, {"ticks/2026-01-14.1.csv.gz", "ticks/2026-01-15.1.csv.gz"})


class Flow(unittest.TestCase):
    def setUp(self):
        cfg = settings.load()
        self.s, self.f = cfg.strategy, cfg.orderflow

    def candle(self, low_side=-1):
        """Falls from 101 to 100 on heavy trade at the low, then closes at 101.2."""
        b = FlowBar(570, 0.1)
        for price, size, side in ((101, 100, 1), (100.5, 100, -1), (100, 600, low_side),
                                  (100.1, 200, low_side), (100.6, 100, 1), (101.2, 100, 1)):
            b.add(price, size, side)
        return b

    def test_absorption_needs_aggressive_sellers(self):
        self.assertTrue(absorbed(self.candle(), self.s, self.f))
        self.assertFalse(absorbed(self.candle(low_side=1), self.s, self.f))
        self.assertFalse(absorbed(self.candle(low_side=0), self.s, self.f))
        damaged = self.candle()
        damaged.partial = True
        self.assertFalse(absorbed(damaged, self.s, self.f))

    def test_mirror(self):
        b, m = self.candle(), self.candle().mirror()
        self.assertFalse(absorbed(m, self.s, self.f))
        self.assertEqual((m.h, m.l, m.delta, m.v), (-b.l, -b.h, -b.delta, b.v))
        self.assertEqual(m.mirror().fp, b.fp)

    def test_buyers_took_over(self):
        b = FlowBar(575, 0.1)
        for price, size, side in ((100, 10, -1), (100.1, 50, 1), (100.2, 60, 1)):
            b.add(price, size, side)
        self.assertTrue(buyers_took_over(b, 1000, self.f))
        self.assertFalse(buyers_took_over(b, 100_000, self.f))    # too small to matter
        self.assertFalse(buyers_took_over(b.mirror(), 1000, self.f))

    def test_effort_and_result(self):
        def bar(low, high, close, side):
            b = FlowBar(0, 0.1)
            for p in (low, high, close):
                b.add(p, 10, side)
            return b
        prev = bar(100, 101, 100.5, 1)
        self.assertEqual(effort_result(bar(100, 103, 102.5, 1), prev, 100, 102, False), ("trail", True))
        self.assertEqual(effort_result(bar(100, 102, 101, 1), prev, 100, 102, False), ("breakeven", False))
        self.assertEqual(effort_result(bar(99, 101, 99.5, 1), prev, 100, 102, False), ("exit", False))
        self.assertEqual(effort_result(bar(99, 101, 99.5, -1), prev, 100, 102, False), (None, False))

    def test_parse_reads_every_field(self):
        when = datetime(2026, 1, 15, 9, 30, tzinfo=login.IST)
        other = b"\x00" * 44                                  # a shorter packet is ignored
        (token, traded, row), = recorder.parse(message(other, packet(when, 1234.55, 999)))
        self.assertEqual((token, traded), (TOKEN, int(when.timestamp())))
        named = dict(zip(orderflow.FIELDS[2:], row))
        self.assertEqual(len(row), len(orderflow.FIELDS) - 2)
        self.assertEqual((named["price"], named["last_qty"], named["volume"]), (1234.55, 5, 999))
        self.assertEqual((named["total_buy_qty"], named["total_sell_qty"]), (700, 800))
        self.assertEqual((named["bid1_price"], named["bid1_qty"], named["bid1_orders"]), (99.95, 10, 1))
        self.assertEqual((named["ask5_price"], named["ask5_qty"], named["ask5_orders"]), (100.25, 24, 2))
        self.assertEqual(list(recorder.parse(b"\x00")), [])


class Network(unittest.TestCase):
    def test_ipv4_is_tried_first_and_ipv6_still_works(self):
        found = [(socket.AF_INET6, 1, 6, "", ("::1", 443, 0, 0)),
                 (socket.AF_INET, 1, 6, "", ("127.0.0.1", 443))]
        for refuse, tried in (((), ["127.0.0.1"]), (("127.0.0.1",), ["127.0.0.1", "::1"])):
            seen = []

            def connect(where):
                seen.append(where[0])
                if where[0] in refuse:
                    raise TimeoutError("no answer")

            with mock.patch.object(net.socket, "getaddrinfo", return_value=found), \
                    mock.patch.object(net.socket, "socket") as sock:
                sock.return_value.connect.side_effect = connect
                net.connect(("example.test", 443), 5)
            self.assertEqual(seen, tried)


@unittest.skipUnless(importlib.util.find_spec("websocket"), "websocket-client is not installed")
class RealConnection(unittest.TestCase):
    """The real client against a tiny WebSocket server on this PC."""

    def serve(self, status):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        self.got = []

        def work():
            conn, _ = server.accept()
            with conn, conn.makefile("rb") as f:
                lines = []
                while (line := f.readline().strip()):
                    lines.append(line.decode())
                self.got.append(lines)
                if status != 101:
                    conn.sendall(f"HTTP/1.1 {status} No\r\nContent-Length: 0\r\n\r\n".encode())
                    return
                key = next(x.split(": ")[1] for x in lines if x.startswith("Sec-WebSocket-Key"))
                accept = base64.b64encode(hashlib.sha1(
                    (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
                conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                              f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n").encode())
                for _ in range(2):
                    size = f.read(2)[1] & 127
                    if size == 126:
                        size = struct.unpack(">H", f.read(2))[0]
                    mask = f.read(4)
                    self.got.append(bytes(b ^ mask[i % 4] for i, b in enumerate(f.read(size))).decode())
                when = datetime(2026, 1, 15, 9, 30, tzinfo=login.IST)
                for kind, body in ((2, b"\x00"), (1, b'{"type":"message","data":"hi"}'),
                                   (2, message(packet(when, 100, 1)))):
                    size = bytes([len(body)]) if len(body) < 126 else b"\x7e" + struct.pack(">H", len(body))
                    conn.sendall(bytes([128 | kind]) + size + body)

        self.thread = threading.Thread(target=work, daemon=True)
        self.thread.start()
        return f"ws://127.0.0.1:{server.getsockname()[1]}"

    def test_subscribes_and_receives(self):
        feed = recorder.Feed("key", "secret", [TOKEN], self.serve(101))
        found = [list(recorder.parse(feed.receive())) for _ in range(3)]
        self.assertEqual([len(x) for x in found], [0, 0, 1])
        with self.assertRaises(recorder.FeedError):
            feed.receive()                                    # the server hung up
        feed.close()
        self.thread.join(5)
        self.assertIn("api_key=key&access_token=secret", self.got[0][0])
        self.assertIn("X-Kite-Version: 3", self.got[0])
        self.assertEqual(self.got[1:], ['{"a": "subscribe", "v": [408065]}',
                                        '{"a": "mode", "v": ["full", [408065]]}'])

    def test_refused_login_does_not_show_the_token(self):
        with self.assertRaises(recorder.FeedError) as caught:
            recorder.Feed("key", "secret", [TOKEN], self.serve(403))
        self.assertEqual(caught.exception.status, 403)
        self.assertNotIn("secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
``````

## orderflow-bot/README.md

Guide for the original MNQ (US futures) bot.

<!-- FILE: orderflow-bot/README.md | SHA256: e5ffab04a0dda459d05d720dba2fded7af4c751d7f5a04ee972cf7f59562e3dd -->
``````markdown
# Order-Flow Trading Bot (MNQ)

A Python bot that reads live trades in MNQ (Micro Nasdaq-100 futures), looks for one specific order-flow setup, and manages the trade from entry to exit.

The rules are based on the four-step process Chris Creamer explains in [this IQCapital video](https://www.youtube.com/watch?v=PL7LKUsCgIQ).

> **Status: not proven profitable.** The bot has only been tested on simulated data built to contain the setup. The order code has only run against a mock broker, never a real Interactive Brokers (IBKR) connection. Use a paper account first.

> **Kept for reference only.** The version for Indian stocks is `../nse-intraday`, and new work goes there.

## Quick start

Needs Python 3.9 or later. The demo and replay modes have no other dependencies.

```bash
python orderflow_bot.py demo
python orderflow_bot.py demo --short
```

On Windows, also run `pip install tzdata` if you see a time zone error.

## The strategy

Described for a long trade. Shorts are the mirror image.

| Step | Rule |
| --- | --- |
| 1. Environment | Value areas of the last two cash sessions are rising, and the overnight point of control (most-traded price) is higher again. No trade if the hourly chart clearly disagrees. |
| 2. Location | Price pulls back 70.5-88.6% of the day's up-leg, outside the overnight value area, after making a swing low on the way. Trading beyond 88.6% cancels the setup. |
| 3. Confirmation | A 5-minute candle with at least 20,000 contracts shows heavy selling absorbed at its low and closes up. Then a second push down fails at a higher price, with 400% buy imbalances. |
| 4. Execution | Buy as price turns up. Stop goes below the absorption low, target just before the swing high. |

**While in a trade**, the bot:
- moves the stop to breakeven when price passes the point of control or the gamma wall
- trails the stop behind candles where buyers make progress, once price is back inside value
- exits, or moves to breakeven, if buyers push but cannot get back inside value
- closes any position still open at 15:55 New York time

**Limits:** entries 9:30-11:00 New York time, 2 trades a day, stop after 2 straight losses or a $250 daily loss.

## Running it

| Mode | Command | Orders sent? |
| --- | --- | --- |
| Demo | `python orderflow_bot.py demo` | No |
| Replay your data | `python orderflow_bot.py replay --csv ticks.csv` | No |
| Live data, simulated fills | `python orderflow_bot.py live` | No |
| IBKR paper account | `python orderflow_bot.py live --execute` | Yes, paper |
| IBKR real account | `python orderflow_bot.py live --execute --real-money` | **Yes, real money** |

### Options

| Option | Purpose |
| --- | --- |
| `--gamma-flip`, `--call-wall`, `--put-wall` | Today's gamma levels, in MNQ prices |
| `--news 08:30 10:00` | Block entries around these New York times |
| `--risk 100` | Dollars risked per trade, before slippage |
| `--journal trades.csv` | Where closed trades are saved |
| `--host`, `--port`, `--client-id` | IBKR connection (default `127.0.0.1`, `7497`, `17`) |

Gamma levels are optional. The flip level is only displayed; it does not block trades. The walls only affect when the stop moves to breakeven.

### Replay file format

| Column | Required | Meaning |
| --- | --- | --- |
| `ts` | Yes | ISO time or epoch seconds. No time zone means UTC. |
| `price` | Yes | Trade price |
| `size` | Yes | Contracts traded |
| `side` | No | `1` aggressive buyer, `-1` aggressive seller |
| `bid`, `ask` | No | Used to work out the side if `side` is missing |

Rows must be in time order. Include overnight trades and at least two full cash sessions before the first day you want traded. Without `side` or `bid`/`ask`, the side is guessed from price changes, which is less accurate.

### Live setup

1. Run `pip install -r requirements.txt`.
2. Subscribe to CME real-time market data at IBKR.
3. Start TWS or IB Gateway and enable API access. Turn off its read-only API setting if you will use `--execute`.
4. Start the bot before 9:30 New York time.

Press Ctrl-C to stop. This closes any open position.

## Settings

All settings are in the `Config` class at the top of `orderflow_bot.py`. Each strategy and risk setting is marked `[video]` (stated in the video) or `[mine]` (chosen for this bot, so test it).

| Setting | Default | Source |
| --- | --- | --- |
| `fib_top` / `fib_bottom` | 0.705 / 0.886 | video |
| `min_bar_volume` | 20,000 | video |
| `imbalance_ratio` | 4.0 | video |
| `min_rr` | 1.5 | video |
| `extreme_vol_share` | 0.40 | chosen |
| `extreme_delta` | -0.10 | chosen |
| `min_leg_pts` | 60 | chosen |
| `risk_usd` | 100 | chosen |
| `max_contracts` | 5 | chosen |
| `commission_side` | 0.75 | chosen; use your own rate |

## Known limits

- **Early-close days are not handled.** The bot expects a normal session and would try to exit at 15:55, after the market has shut. Do not run it on those days, or set `flat_time` earlier.
- **No automatic reconnect.** If the connection drops, the bot stops. With `--execute`, the stop and target stay at the broker but no longer trail. Check TWS.
- **It will not take over an open position.** With `--execute`, it refuses to start if you already hold the contract.
- **Orders last for the day only**, so never leave a position open overnight.
- **History is approximate.** Live mode rebuilds past volume profiles from 1-minute bars, so levels can differ slightly from a tick-based chart.
- **Futures only.** It does not trade options.

## Before using real money

1. Replay several months of real MNQ ticks. Look at the number of trades, average R and worst losing run.
2. Run `live` and compare its levels with your own chart.
3. Run `live --execute` on a paper account for a few weeks. Check every order in TWS.
4. Start with one contract (`max_contracts = 1`).

## Tests

```bash
python test_orderflow_bot.py
```

The 12 tests cover long and short entries, rejected setups, stops, risk limits and order handling with a mock broker.

## Files

| File | Purpose |
| --- | --- |
| `orderflow_bot.py` | Strategy, brokers, data sources and command line |
| `test_orderflow_bot.py` | Tests |
| `requirements.txt` | Packages for live mode |

## Disclaimer

Educational code, not financial advice. Futures trading can lose more than you deposit. You are responsible for any orders this software sends.
``````

## orderflow-bot/orderflow_bot.py

The original bot, for reference. The NSE project doesn't use it. **Its `live --execute` mode can send orders to Interactive Brokers.**

<!-- FILE: orderflow-bot/orderflow_bot.py | SHA256: b314ca650529b63d9dbfb8eb0bc9fc6829dabac717acc58c191f581f2af3da3e -->
``````python
#!/usr/bin/env python3
"""
orderflow_bot.py - real-time order-flow strategy for MNQ (Micro Nasdaq-100 futures)

Rules follow the four steps Chris Creamer describes in the IQCapital video:
  1 ENVIRONMENT   is value building higher or lower? positive or negative gamma?
  2 LOCATION      70.5-88.6% pullback of the day's leg, outside the value area
  3 CONFIRMATION  sellers absorbed at the low, then a second push fails higher up
  4 EXECUTION     stop beyond the failed sellers, target the swing, trail behind buyers
Shorts are the exact mirror image.

USAGE
  python orderflow_bot.py demo                         simulated data, no account needed
  python orderflow_bot.py replay --csv ticks.csv       your own historical ticks
  python orderflow_bot.py live                         live IBKR data, simulated fills
  python orderflow_bot.py live --execute               sends orders to an IBKR PAPER account
  python orderflow_bot.py live --execute --real-money  sends orders to a REAL account

  Gamma levels, read off your GEX platform before the open (in MNQ prices):
      --gamma-flip 20150 --call-wall 20300 --put-wall 19900
  Skip entries around scheduled news (New York time):  --news 10:00

REPLAY CSV COLUMNS
  ts (ISO time or epoch seconds; no timezone = UTC), price, size,
  and optionally side (1 = aggressive buyer, -1 = aggressive seller) or bid, ask.
  Needs at least two full prior sessions before the first tradable day.

LIVE REQUIREMENTS
  pip install ib_async ; TWS or IB Gateway running with API access enabled ;
  a CME real-time market data subscription.

Educational code, not financial advice. Futures can lose more than you deposit.
"""
from __future__ import annotations

import argparse
import csv
import math
import os
import time as clock
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")


# --------------------------------------------------------------------------- #
# Settings.  [video] = stated in the video.  [mine] = a number I had to choose. #
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Config:
    symbol: str = "MNQ"
    tick: float = 0.25
    point_value: float = 2.0            # USD per point per MNQ contract
    bar_sec: int = 300                  # [video] 5-minute candles

    # Session (New York time; keep these on 5-minute boundaries)
    entry_start: time = time(9, 30)     # [video] New York open
    entry_end: time = time(11, 0)       # [video] first 90 minutes only
    flat_time: time = time(15, 55)      # [mine] never hold past the cash close
    news: tuple = ()                    # times to avoid
    news_pad_min: int = 5               # [mine]

    # Location
    fib_top: float = 0.705              # [video]
    fib_bottom: float = 0.886           # [video] a trade beyond this kills the setup
    value_area: float = 0.70            # [mine] standard value-area definition
    profile_row: float = 1.0            # [mine] volume-profile row, in points
    min_leg_pts: float = 60.0           # [mine] ignore tiny legs
    zone_fully_outside_value: bool = True  # False = use only the part outside value

    # Confirmation
    min_bar_volume: float = 20_000      # [video] contracts per 5-minute candle
    extreme_frac: float = 1 / 3         # [mine] how much of the candle is "the extreme"
    extreme_vol_share: float = 0.40     # [mine] share of volume traded there
    extreme_delta: float = -0.10        # [mine] delta / volume there (sellers aggressive)
    retest_bars: int = 2                # [mine] candles allowed for the second attempt
    min_pullback_pts: float = 3.0       # [mine]
    imbalance_ratio: float = 4.0        # [video] 400%
    imbalance_min_vol: float = 20       # [mine] ignore imbalances on tiny volume
    min_imbalances: int = 2             # [mine]

    # Execution and risk
    stop_buffer_pts: float = 1.0        # [mine]
    target_buffer_pts: float = 1.0      # [mine] exit just in front of the swing
    min_rr: float = 1.5                 # [video] typical result is 1.5-2R
    risk_usd: float = 100.0             # [mine] max loss per trade before slippage
    max_contracts: int = 5              # [mine]
    max_trades_day: int = 2             # [video] normally 0-2 trades
    max_consec_losses: int = 2          # [video]
    max_daily_loss_usd: float = 250.0   # [mine]
    commission_side: float = 0.75       # [mine] USD per contract per side, check yours
    slippage_ticks: int = 1             # [mine] simulated fills only
    entry_limit_ticks: int = 8          # [mine] worst entry accepted on real orders


# --------------------------------------------------------------------------- #
# Market data structures                                                      #
# --------------------------------------------------------------------------- #
class TickClassifier:
    """Was the aggressor a buyer (+1) or a seller (-1)?"""

    def __init__(self):
        self.bid = self.ask = self.last = None
        self.prev_side = 0

    def quote(self, bid, ask):
        if bid and ask and bid > 0 and ask >= bid:
            self.bid, self.ask = bid, ask

    def side(self, price):
        if self.ask is not None and price >= self.ask:
            s = 1
        elif self.bid is not None and price <= self.bid:
            s = -1
        elif self.last is None or price == self.last:
            s = self.prev_side
        else:
            s = 1 if price > self.last else -1
        self.last, self.prev_side = price, s
        return s


class Bar:
    """Candle plus footprint: aggressive sell and buy volume at every price."""
    __slots__ = ("start", "tick", "o", "h", "l", "c", "vol", "delta", "fp", "partial")

    def __init__(self, start, tick, partial=False):
        self.start, self.tick, self.partial = start, tick, partial
        self.o = self.h = self.l = self.c = None
        self.vol = self.delta = 0.0
        self.fp = {}                                  # price index -> [sell, buy]

    def add(self, price, size, side):
        if self.o is None:
            self.o = self.h = self.l = price
        elif price > self.h:
            self.h = price
        elif price < self.l:
            self.l = price
        self.c = price
        self.vol += size
        self.delta += side * size
        cell = self.fp.setdefault(round(price / self.tick), [0.0, 0.0])
        if side > 0:
            cell[1] += size
        elif side < 0:
            cell[0] += size
        else:                                         # unknown aggressor: split it
            cell[0] += size / 2
            cell[1] += size / 2

    def mirror(self):
        m = Bar(self.start, self.tick, self.partial)
        m.o, m.h, m.l, m.c = -self.o, -self.l, -self.h, -self.c
        m.vol, m.delta = self.vol, -self.delta
        m.fp = {-k: [b, s] for k, (s, b) in self.fp.items()}
        return m

    def poc(self):
        return max(self.fp, key=lambda k: sum(self.fp[k])) * self.tick

    def low_extreme(self, frac):
        """(volume, delta) traded in the lowest `frac` of the candle."""
        top = self.l + frac * (self.h - self.l)
        sell = buy = 0.0
        for k, (s, b) in self.fp.items():
            if k * self.tick <= top:
                sell += s
                buy += b
        return sell + buy, buy - sell

    def buy_imbalances(self, ratio, min_vol):
        """Diagonal imbalances: buyers at a price vs sellers one tick below."""
        return sum(1 for k, (_, b) in self.fp.items()
                   if b >= min_vol and b >= ratio * max(self.fp.get(k - 1, (0, 0))[0], 1))


@dataclass(frozen=True)
class Value:
    val: float
    poc: float
    vah: float

    def mirror(self):
        return Value(-self.vah, -self.poc, -self.val)


def value_area(profile, row, pct):
    """Expand from the point of control until `pct` of volume is covered."""
    if not profile:
        return None
    poc = max(profile, key=profile.get)
    lo = hi = poc
    kmin, kmax = min(profile), max(profile)
    need, got = pct * sum(profile.values()), profile[poc]
    while got < need and (lo > kmin or hi < kmax):
        up = profile.get(hi + 1, 0.0) if hi < kmax else -1.0
        dn = profile.get(lo - 1, 0.0) if lo > kmin else -1.0
        if up >= dn:
            hi += 1
            got += up
        else:
            lo -= 1
            got += dn
    return Value(lo * row, poc * row, hi * row)


# --------------------------------------------------------------------------- #
# Setup logic, written once for longs. Shorts feed it mirrored (negated) data. #
# --------------------------------------------------------------------------- #
class Setup:
    def __init__(self, d, cfg):
        self.d, self.cfg = d, cfg
        self.new_day()

    def new_day(self):
        self.run_min, self.hi, self.lo = math.inf, -math.inf, None
        self.top = self.bottom = None
        self.hi_ts = self.touch_ts = None
        self.dead = False
        self.note = "no leg yet"
        self.reset()

    def reset(self):
        self.absorb = None
        self.retest = None
        self.retest_count = 0

    # -- location ----------------------------------------------------------- #
    def track(self, p, ts):
        if p < self.run_min:
            self.run_min = p
        if p > self.hi:                               # new swing extreme = new leg
            self.hi, self.lo, self.hi_ts = p, self.run_min, ts
            rng = self.hi - self.lo
            self.top = self.hi - self.cfg.fib_top * rng
            self.bottom = self.hi - self.cfg.fib_bottom * rng
            self.touch_ts, self.dead = None, False
            self.note = "waiting for pullback into zone"
            self.reset()
            return
        if self.touch_ts is None and p <= self.top:
            self.touch_ts = ts
        if not self.dead and p < self.bottom:
            self.dead = True
            self.note = "invalid: traded beyond 88.6%"
            self.reset()

    def zone(self, value):
        """(top, bottom) in mirrored coordinates, or None with the reason noted."""
        c = self.cfg
        if self.dead or self.lo is None:
            return None
        if self.hi - self.lo < c.min_leg_pts:
            self.note = "leg too small"
            return None
        top = self.top
        if top >= value.val:
            if c.zone_fully_outside_value or self.bottom >= value.val:
                self.note = "zone overlaps the value area"
                return None
            top = value.val - c.tick
        return top, self.bottom

    def has_internal_swing(self, bars):
        """A swing low between the leg high and the first touch of the zone."""
        b = [x for x in bars if x.start + self.cfg.bar_sec > self.hi_ts and x.start <= self.touch_ts]
        lows = [(-x.h if self.d < 0 else x.l) for x in b]
        return any(lows[i - 1] > lows[i] < lows[i + 1] for i in range(1, len(lows) - 1))

    # -- confirmation part 1: absorption, judged on the closed candle -------- #
    def on_bar_close(self, m, bars, value):
        c = self.cfg
        if self.absorb is not None:                   # already waiting for the retest
            self.retest_count += 1
            self.retest = None
            if self.retest_count >= c.retest_bars:
                self.reset()
                self.note = "no second failure in time"
            return
        z = self.zone(value)
        if z is None:
            return
        top, bottom = z
        if not bottom <= m.l <= top:
            self.note = "waiting for pullback into zone"
            return
        if m.partial:
            self.note = "candle incomplete (data gap)"
            return
        if m.vol < c.min_bar_volume:
            self.note = f"participation too low ({m.vol:,.0f})"
            return
        if not self.has_internal_swing(bars):
            self.note = "no internal swing before the zone"
            return
        vol, delta = m.low_extreme(c.extreme_frac)
        absorbed = (vol >= c.extreme_vol_share * m.vol
                    and delta <= c.extreme_delta * vol
                    and m.poc() <= (m.h + m.l) / 2)
        if not absorbed:
            self.note = "in zone, no absorption"
        elif m.c <= m.o:
            self.note = "absorption, but candle did not flip"
        else:
            self.absorb = m
            self.note = "absorption seen, waiting for second failure"

    # -- confirmation part 2: second failure and flip, judged tick by tick --- #
    def on_tick(self, p, size, side, bar_start):
        a = self.absorb
        if a is None:
            return None
        c = self.cfg
        if p <= a.l:                                  # sellers got through after all
            self.reset()
            self.note = "sellers broke the absorption low"
            return None
        r = self.retest
        if r is None:
            r = self.retest = {"o": p, "l": p, "delta": 0.0, "sold": 0.0,
                               "since": Bar(bar_start, c.tick)}
        r["delta"] += side * size
        if p < r["l"]:
            r["l"], r["sold"] = p, r["delta"]
            r["since"] = Bar(bar_start, c.tick)       # restart the count from this low
            return None
        r["since"].add(p, size, side)
        if (p > r["o"]
                and r["o"] - r["l"] >= c.min_pullback_pts
                and r["sold"] < 0
                and r["since"].delta > 0
                and r["since"].buy_imbalances(c.imbalance_ratio, c.imbalance_min_vol)
                >= c.min_imbalances):
            sig = (p, a.l - c.stop_buffer_pts, self.hi - c.target_buffer_pts)
            self.reset()
            self.note = "signal fired"
            return sig
        return None


# --------------------------------------------------------------------------- #
# Brokers                                                                     #
# --------------------------------------------------------------------------- #
@dataclass
class Position:
    d: int
    qty: int
    entry: float
    stop: float
    target: float
    risk: float                     # initial risk in points
    ts: float
    reclaimed: bool = False         # price has closed back inside value
    stop_note: str = "stop"


def close_out(cfg, pos, price, ts, reason):
    pnl = ((price - pos.entry) * pos.d * cfg.point_value - 2 * cfg.commission_side) * pos.qty
    return {"opened": iso(pos.ts), "closed": iso(ts), "side": "LONG" if pos.d > 0 else "SHORT",
            "qty": pos.qty, "entry": pos.entry, "exit": price, "pnl_usd": round(pnl, 2),
            "r": round(pnl / (pos.risk * cfg.point_value * pos.qty), 2), "reason": reason}


class PaperBroker:
    """Simulated fills: slippage on entries and stops, targets need a trade-through."""

    def __init__(self, cfg):
        self.cfg, self.pos = cfg, None

    def enter(self, d, qty, price, stop, target, ts):
        fill = price + d * self.cfg.slippage_ticks * self.cfg.tick
        self.pos = Position(d, qty, fill, stop, target, abs(fill - stop), ts)
        return self.pos

    def move_stop(self, stop, note):
        self.pos.stop, self.pos.stop_note = stop, note

    def close(self, price, ts, reason):
        fill = price - self.pos.d * self.cfg.slippage_ticks * self.cfg.tick
        trade = close_out(self.cfg, self.pos, fill, ts, reason)
        self.pos = None
        return trade

    def poll(self, price, ts):
        p = self.pos
        if p is None:
            return None
        if (price - p.stop) * p.d <= 0:
            return self.close(price, ts, p.stop_note)
        if (price - p.target) * p.d > 0:
            self.pos = None
            return close_out(self.cfg, p, p.target, ts, "target")
        return None


class IBKRBroker:
    """Bracket orders, so the stop and target always rest at the broker."""
    DONE = {"Filled", "Cancelled", "ApiCancelled", "Inactive"}

    def __init__(self, cfg, ib, contract):
        self.cfg, self.ib, self.contract, self.pos = cfg, ib, contract, None
        self.parent = self.tp = self.sl = None

    def _wait(self, test, seconds):
        end = clock.monotonic() + seconds
        while not test() and clock.monotonic() < end:
            self.ib.sleep(0.05)
        return test()

    def _done(self, trade):
        return trade.orderStatus.status in self.DONE

    def _net(self):
        return int(self.parent.filled() - self.tp.filled() - self.sl.filled())

    def _cancel_all(self):
        for t in (self.parent, self.tp, self.sl):
            if not self._done(t):
                self.ib.cancelOrder(t.order)
        if not self._wait(lambda: all(map(self._done, (self.parent, self.tp, self.sl))), 5):
            raise RuntimeError("Orders did not cancel. CHECK YOUR POSITION IN TWS NOW.")

    def _market_out(self, d, qty):
        from ib_async import MarketOrder
        t = self.ib.placeOrder(self.contract, MarketOrder("SELL" if d > 0 else "BUY", qty))
        if not self._wait(lambda: t.orderStatus.status == "Filled", 10):
            raise RuntimeError("Exit order not filled. CHECK YOUR POSITION IN TWS NOW.")
        return t.orderStatus.avgFillPrice

    def enter(self, d, qty, price, stop, target, ts):
        limit = price + d * self.cfg.entry_limit_ticks * self.cfg.tick
        orders = self.ib.bracketOrder("BUY" if d > 0 else "SELL", qty, limit, target, stop)
        for o in orders:
            o.tif, o.outsideRth = "DAY", True
        self.parent, self.tp, self.sl = [self.ib.placeOrder(self.contract, o) for o in orders]
        if not self._wait(lambda: self.parent.orderStatus.status == "Filled", 5):
            self._cancel_all()                        # unfilled or partial: back out
            if self._net():
                self._market_out(d, self._net())
            log("ENTRY NOT FULLY FILLED - cancelled, position flat")
            return None
        fill = self.parent.orderStatus.avgFillPrice
        self.pos = Position(d, qty, fill, stop, target, abs(fill - stop), ts)
        return self.pos

    def move_stop(self, stop, note):
        self.sl.order.auxPrice = stop
        self.ib.placeOrder(self.contract, self.sl.order)
        self.pos.stop, self.pos.stop_note = stop, note

    def close(self, price, ts, reason):
        self._cancel_all()
        pos, net = self.pos, self._net()
        if net == 0:                                  # stop or target filled first
            return self.poll(price, ts)
        fill = self._market_out(pos.d, net)
        self.pos = None
        return close_out(self.cfg, pos, fill, ts, reason)

    def poll(self, price, ts):
        if self.pos is None:
            return None
        for t, reason in ((self.sl, self.pos.stop_note), (self.tp, "target")):
            if t.orderStatus.status == "Filled":
                pos, self.pos = self.pos, None
                return close_out(self.cfg, pos, t.orderStatus.avgFillPrice, ts, reason)
        if self._done(self.sl):                       # stop vanished: never run naked
            return self.close(price, ts, "stop order lost")
        return None


# --------------------------------------------------------------------------- #
# Engine                                                                      #
# --------------------------------------------------------------------------- #
def iso(ts):
    return datetime.fromtimestamp(ts, NY).isoformat(timespec="seconds")


def log(msg):
    print(msg, flush=True)


class Engine:
    def __init__(self, cfg, broker, gamma_flip=None, call_wall=None, put_wall=None,
                 journal=None, verbose=True):
        self.cfg, self.broker, self.journal, self.verbose = cfg, broker, journal, verbose
        self.gamma_flip, self.call_wall, self.put_wall = gamma_flip, call_wall, put_wall
        self.setups = {1: Setup(1, cfg), -1: Setup(-1, cfg)}
        self.trades = []
        self.bucket = self.bar = self.day = self.segment = None
        self.bars = []                                # this trading day's 5-minute candles
        self.hours = []                               # [start, high, low]
        self.profile = defaultdict(float)
        self.rth_values = deque(maxlen=2)             # last two cash-session value areas
        self.value = None                             # overnight value area, frozen at open
        self.bias = 0
        self.can_enter = self.must_flat = False
        self.gap = False
        self.halted = False                           # set to stop new entries
        self._reset_risk()

    def _reset_risk(self):
        self.n_trades = self.losses_in_row = 0
        self.day_pnl = 0.0

    def restore(self, rows):
        """Re-apply today's limits after a restart."""
        for r in rows:
            self._count(float(r["pnl_usd"]), float(r["r"]))

    def _count(self, pnl, r):
        self.n_trades += 1
        self.day_pnl += pnl
        if r <= -0.25:
            self.losses_in_row += 1
        elif r >= 0.25:                               # scratches do not break a streak
            self.losses_in_row = 0

    def mark_gap(self):
        """Data was interrupted: do not judge the current candle."""
        self.gap = True
        if self.bar:
            self.bar.partial = True
        for s in self.setups.values():
            s.reset()

    # -- main entry point ---------------------------------------------------- #
    def on_tick(self, ts, price, size, side, warmup=False):
        b = int(ts // self.cfg.bar_sec)
        if self.bucket is None or b > self.bucket:
            self._roll(b, warmup)
        self.bar.add(price, size, side)
        if self.segment != "post":
            self.profile[math.floor(price / self.cfg.profile_row)] += size
        hour = self.hours[-1]
        if price > hour[1]:
            hour[1] = price
        if price < hour[2]:
            hour[2] = price
        for d, s in self.setups.items():
            s.track(d * price, ts)
        if warmup:
            return

        closed = self.broker.poll(price, ts)
        if closed:
            self._record(closed)
        pos = self.broker.pos
        if pos is not None:
            if self.must_flat:
                self._record(self.broker.close(price, ts, "end of day"))
            else:
                self._milestones(pos, price)
        elif self.bias and self.can_enter:
            s = self.setups[self.bias]
            sig = s.on_tick(self.bias * price, size, side * self.bias, self.bar.start)
            if sig:
                self._enter(ts, *sig)

    # -- candle and session changes ------------------------------------------ #
    def _roll(self, b, warmup):
        c = self.cfg
        if self.bar is not None:
            self._bar_closed(self.bar, warmup)
        self.bucket = b
        start = b * c.bar_sec
        t = datetime.fromtimestamp(start, NY)
        tm = t.time()
        day = (t + timedelta(hours=6)).date()         # futures day starts 18:00 NY
        seg = ("rth" if time(9, 30) <= tm < time(16) else
               "post" if time(16) <= tm < time(18) else "overnight")
        if self.day is not None and (day, seg) != (self.day, self.segment):
            va = value_area(self.profile, c.profile_row, c.value_area)
            if self.segment == "rth" and va:
                self.rth_values.append(va)
            if self.segment == "overnight" and seg == "rth" and day == self.day and va:
                self._cash_open(va, start, warmup)
            self.profile.clear()
        if day != self.day:
            self.bars.clear()
            self.value, self.bias = None, 0
            self._reset_risk()
            for s in self.setups.values():
                s.new_day()
        self.day, self.segment = day, seg
        if not self.hours or start - self.hours[-1][0] >= 3600:
            self.hours.append([start - start % 3600, -math.inf, math.inf])
            del self.hours[:-120]
        minute = tm.hour * 60 + tm.minute
        near_news = any(n.hour * 60 + n.minute - c.news_pad_min < minute + c.bar_sec / 60
                        and minute < n.hour * 60 + n.minute + c.news_pad_min for n in c.news)
        self.can_enter = c.entry_start <= tm < c.entry_end and not near_news
        self.must_flat = tm >= c.flat_time or seg != "rth"
        self.bar = Bar(start, c.tick, partial=self.gap)
        self.gap = False

    def _hourly_structure(self):
        """+1 higher highs and lows, -1 lower highs and lows, 0 mixed."""
        h = self.hours[:-1]
        hi = [h[i][1] for i in range(1, len(h) - 1) if h[i - 1][1] < h[i][1] >= h[i + 1][1]]
        lo = [h[i][2] for i in range(1, len(h) - 1) if h[i - 1][2] > h[i][2] <= h[i + 1][2]]
        if len(hi) < 2 or len(lo) < 2:
            return 0
        if hi[-1] > hi[-2] and lo[-1] > lo[-2]:
            return 1
        if hi[-1] < hi[-2] and lo[-1] < lo[-2]:
            return -1
        return 0

    def _cash_open(self, va, ts, warmup):
        """Step 1: freeze the overnight value area and decide the bias."""
        self.value = va
        if len(self.rth_values) == 2:
            a, b = self.rth_values
            if b.val > a.val and b.vah > a.vah and va.poc > b.poc:
                self.bias = 1
            elif b.val < a.val and b.vah < a.vah and va.poc < b.poc:
                self.bias = -1
        if self._hourly_structure() == -self.bias:    # hourly chart disagrees
            self.bias = 0
        if self.verbose and not warmup:
            self.describe(ts)

    def describe(self, ts):
        if self.value is None:
            log("No overnight value area for today yet.")
            return
        v = self.value
        log(f"\n=== {iso(ts)[:16]} CASH SESSION | bias "
            f"{ {1: 'LONG', -1: 'SHORT', 0: 'NONE - stand aside'}[self.bias]} | "
            f"overnight value {v.val:.0f}-{v.vah:.0f}, POC {v.poc:.0f}")

    def _gamma(self, price):
        if self.gamma_flip is None:
            return "n/a"
        return "positive (choppy)" if price > self.gamma_flip else "negative (fast)"

    def _bar_closed(self, bar, warmup):
        prev = self.bars[-1] if self.bars else None
        self.bars.append(bar)
        if warmup or self.segment != "rth" or self.value is None or not self.bias:
            return
        d, pos = self.bias, self.broker.pos
        if pos is not None:
            if prev and pos.ts < bar.start:
                self._manage(pos, bar, prev)
            return
        if not self.can_enter:
            return
        s = self.setups[d]
        m = bar if d > 0 else bar.mirror()
        s.on_bar_close(m, self.bars, self.value if d > 0 else self.value.mirror())
        if self.verbose:
            edges = sorted((d * s.top, d * s.bottom))
            log(f"{iso(bar.start)[11:16]} C {bar.c:.2f} vol {bar.vol:>7,.0f} delta {bar.delta:>+7,.0f}"
                f" | gamma {self._gamma(bar.c)} | zone {edges[0]:.0f}-{edges[1]:.0f} | {s.note}")

    # -- execution ----------------------------------------------------------- #
    def _enter(self, ts, p, stop, target):
        c, d = self.cfg, self.bias
        risk, reward = p - stop, target - p
        qty = min(c.max_contracts, int(c.risk_usd / (risk * c.point_value)))
        block = None
        if self.halted:
            block = "trading halted"
        elif self.n_trades >= c.max_trades_day:
            block = "daily trade limit"
        elif self.losses_in_row >= c.max_consec_losses:
            block = "consecutive loss limit"
        elif self.day_pnl <= -c.max_daily_loss_usd:
            block = "daily loss limit"
        elif reward < c.min_rr * risk:
            block = f"reward/risk only {reward / risk:.1f}"
        elif qty < 1:
            block = f"stop needs ${risk * c.point_value:.0f} risk per contract"
        side = "LONG" if d > 0 else "SHORT"
        if block:
            log(f"{iso(ts)[11:19]} {side} signal skipped: {block}")
            return
        rnd = lambda x: round(d * x / c.tick) * c.tick
        pos = self.broker.enter(d, qty, rnd(p), rnd(stop), rnd(target), ts)
        if pos:
            log(f"{iso(ts)[11:19]} >>> {side} {qty} {c.symbol} @ {pos.entry:.2f}  stop {pos.stop:.2f}"
                f"  target {pos.target:.2f}  ({reward / risk:.1f}R)")

    def _raise_stop(self, pos, level, note):
        """Tighten only, never loosen."""
        level = round(level / self.cfg.tick) * self.cfg.tick
        if (level - pos.stop) * pos.d > 0:
            self.broker.move_stop(level, note)
            log(f"         stop -> {level:.2f} ({note})")

    def _milestones(self, pos, price):
        """At the POC or the gamma wall, stop risking the original amount."""
        wall = self.call_wall if pos.d > 0 else self.put_wall
        for lvl in (self.value.poc, wall):
            if (lvl is not None and (lvl - pos.entry) * pos.d > 0 and (price - lvl) * pos.d > 0
                    and (pos.entry - pos.stop) * pos.d > 0):
                self._raise_stop(pos, pos.entry, "breakeven")

    def _manage(self, pos, bar, prev):
        """Effort versus result on each closed candle."""
        d, c = pos.d, self.cfg
        edge = self.value.val if d > 0 else self.value.vah
        inside = (bar.c - edge) * d > 0
        effort = bar.delta * d > 0
        progress = (bar.c - prev.c) * d > 0
        pos.reclaimed |= inside
        tested = ((bar.h if d > 0 else bar.l) - edge) * d >= 0
        if effort and not pos.reclaimed and (tested or not progress):
            if (bar.c - pos.entry) * d > 0:
                self._raise_stop(pos, pos.entry, "breakeven")
            else:
                self._record(self.broker.close(bar.c, bar.start + c.bar_sec, "failed to reclaim value"))
        elif effort and progress and pos.reclaimed:
            self._raise_stop(pos, (bar.l if d > 0 else bar.h) - d * c.stop_buffer_pts, "trail")

    def _record(self, trade):
        if not trade:
            return
        self.trades.append(trade)
        self._count(trade["pnl_usd"], trade["r"])
        log(f"{trade['closed'][11:19]} <<< EXIT @ {trade['exit']:.2f}  {trade['reason']}  "
            f"{trade['r']:+.2f}R  ${trade['pnl_usd']:+.2f}")
        if self.journal:
            new = not os.path.exists(self.journal)
            with open(self.journal, "a", newline="") as f:
                w = csv.DictWriter(f, trade.keys())
                if new:
                    w.writeheader()
                w.writerow(trade)


def summary(trades):
    if not trades:
        log("\nNo trades.")
        return
    wins = [t["pnl_usd"] for t in trades if t["pnl_usd"] > 0]
    loss = -sum(t["pnl_usd"] for t in trades if t["pnl_usd"] <= 0)
    log(f"\n{len(trades)} trades | win rate {len(wins) / len(trades):.0%} | "
        f"net ${sum(t['pnl_usd'] for t in trades):+,.2f} | "
        f"avg {sum(t['r'] for t in trades) / len(trades):+.2f}R | "
        f"profit factor {sum(wins) / loss if loss else float('inf'):.2f}")


# --------------------------------------------------------------------------- #
# Data sources                                                                #
# --------------------------------------------------------------------------- #
def demo_ticks(short=False, case="win"):
    """Three simulated days containing one textbook setup. Proves logic, not profit."""
    out = []

    def seg(t, secs, p0, p1, vol, buy=0.5, n=400):
        for i in range(n):
            p = round((p0 + (p1 - p0) * i / (n - 1)) * 4) / 4
            side = 1 if (i * 0.6180339887) % 1 < buy else -1
            out.append((t + secs * i / n, 40_000 - p if short else p, vol / n, -side if short else side))

    def at(day, h, m):
        return datetime(2026, 3, day, h, m, tzinfo=NY).timestamp()

    def balance(t0, t1, lo, hi, vol):
        t, up = t0, True
        while t < t1:
            seg(t, 300, lo if up else hi, hi if up else lo, vol, n=130)
            t, up = t + 300, not up

    balance(at(16, 9, 30), at(16, 16, 0), 19_900, 19_960, 25_000)
    balance(at(17, 9, 30), at(17, 16, 0), 20_000, 20_060, 25_000)
    seg(at(17, 18, 0), 1500, 20_060, 20_180, 4_000)                  # fast overnight push
    balance(at(17, 18, 25), at(18, 9, 30), 20_180, 20_240, 3_000)    # value builds higher
    v = 8_000 if case == "low_volume" else 26_000
    t = at(18, 9, 30)
    seg(t, 300, 20_200, 20_165, v, 0.4)
    seg(t + 300, 150, 20_165, 20_150, v / 2, 0.4)
    seg(t + 450, 150, 20_150, 20_160, v / 2, 0.6)
    seg(t + 600, 300, 20_160, 20_175, v, 0.6)
    seg(t + 900, 300, 20_175, 20_110, v, 0.3)                        # drops into the zone
    low = 20_070 if case == "breaks_886" else 20_095
    seg(t + 1200, 200, 20_110, low, v * 0.7, 0.2)                    # aggressive sellers...
    seg(t + 1400, 100, low, 20_118, v * 0.3, 0.7)                    # ...absorbed, flips up
    if case == "no_retest":
        seg(t + 1500, 600, 20_118, 20_235, v * 2, 0.9)
        return out
    seg(t + 1500, 120, 20_118, 20_105, v * 0.4, 0.2)                 # second attempt, higher
    seg(t + 1620, 180, 20_105, 20_150, v * 0.6, 0.9)                 # fails, buyers take over
    if case == "loss":
        seg(t + 1800, 300, 20_150, 20_085, v, 0.2)
        return out
    if case == "no_reclaim":
        seg(t + 1800, 150, 20_150, 20_190, v / 2, 0.8)
        seg(t + 1950, 150, 20_190, 20_160, v / 2, 0.5)
        seg(t + 2100, 300, 20_160, 20_100, v, 0.2)
        return out
    seg(t + 1800, 300, 20_150, 20_200, v, 0.8)
    seg(t + 2100, 300, 20_200, 20_245, v, 0.8)
    return out


def csv_ticks(path):
    cls = TickClassifier()
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            try:
                ts = float(row["ts"])
            except ValueError:
                dt = datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
                ts = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
            price = float(row["price"])
            if row.get("bid") and row.get("ask"):
                cls.quote(float(row["bid"]), float(row["ask"]))
            side = int(float(row["side"])) if row.get("side") else cls.side(price)
            yield ts, price, float(row["size"]), side


def bar_to_ticks(ts, o, h, l, c, vol, step=1.0, secs=60):
    """Approximate a 1-minute bar as a price path. Used only to warm up profiles."""
    path, prices = ([o, l, h, c] if c >= o else [o, h, l, c]), []
    for a, b in zip(path, path[1:]):
        n = max(1, int(abs(b - a) / step))
        prices += [a + (b - a) * i / n for i in range(n)]
    prices.append(c)
    for i, p in enumerate(prices):
        yield ts + secs * i / len(prices), p, vol / len(prices), 0


def run_live(args, cfg):
    from ib_async import IB, ContFuture, Future
    ib = IB()
    ib.connect(args.host, args.port, clientId=args.client_id)
    account = ib.managedAccounts()[0]
    paper_account = account.startswith("D")
    if args.execute and not paper_account and not args.real_money:
        ib.disconnect()
        raise SystemExit(f"{account} is a REAL account. Add --real-money if you truly intend this.")
    front = ib.qualifyContracts(ContFuture(cfg.symbol, "CME"))[0]
    contract = ib.qualifyContracts(Future(conId=front.conId, exchange="CME"))[0]
    if args.execute and any(p.contract.conId == contract.conId and p.position for p in ib.positions()):
        ib.disconnect()
        raise SystemExit("You already hold this contract. Flatten it first.")

    broker = IBKRBroker(cfg, ib, contract) if args.execute else PaperBroker(cfg)
    journal = args.journal or ("trades_ibkr.csv" if args.execute else "trades_simulated.csv")
    eng = Engine(cfg, broker, args.gamma_flip, args.call_wall, args.put_wall, journal)
    log(f"{contract.localSymbol} | account {account} | "
        + ("ORDERS ON, " + ("paper account" if paper_account else "REAL MONEY") if args.execute
           else "simulated fills only"))

    cls, queue = TickClassifier(), deque()

    def on_update(ticker):
        for t in ticker.tickByTicks:
            if hasattr(t, "bidPrice"):
                cls.quote(t.bidPrice, t.askPrice)
            else:
                queue.append((t.time.timestamp(), t.price, float(t.size), cls.side(t.price)))

    quotes = ib.reqTickByTickData(contract, "BidAsk")
    quotes.updateEvent += on_update
    log("Loading history...")
    hist = ib.reqHistoricalData(contract, "", "7 D", "1 min", "TRADES", useRTH=False, formatDate=2)
    if not hist:
        ib.disconnect()
        raise SystemExit("No historical data. Check your CME data subscription.")
    for b in hist:
        for tick in bar_to_ticks(b.date.timestamp(), b.open, b.high, b.low, b.close, b.volume):
            eng.on_tick(*tick, warmup=True)
    if os.path.exists(journal):
        with open(journal, newline="") as f:
            eng.restore([r for r in csv.DictReader(f)
                         if (datetime.fromisoformat(r["closed"]) + timedelta(hours=6)).date() == eng.day])
    eng.mark_gap()
    ib.sleep(16)                                      # IBKR: one tick request per 15 s
    trades = ib.reqTickByTickData(contract, "Last")
    if trades is not quotes:
        trades.updateEvent += on_update
    if eng.segment == "rth":
        eng.describe(clock.time())
    log("Live. Press Ctrl-C to stop (closes any open position).")

    last_tick, stale = clock.monotonic(), False
    try:
        while ib.isConnected():
            ib.sleep(0.02)
            if queue:
                last_tick, stale = clock.monotonic(), False
            elif not stale and clock.monotonic() - last_tick > 30:
                stale = True
                eng.mark_gap()
                log("No trades received for 30 s: current candle ignored.")
            while queue:
                eng.on_tick(*queue.popleft())
        log("DISCONNECTED. Any open position still has its stop and target at the broker. Check TWS.")
    except KeyboardInterrupt:
        if broker.pos and eng.bar and eng.bar.c:
            eng._record(broker.close(eng.bar.c, clock.time(), "manual stop"))
    finally:
        summary(eng.trades)
        ib.disconnect()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Order-flow strategy bot for MNQ")
    ap.add_argument("mode", choices=["demo", "replay", "live"])
    ap.add_argument("--csv")
    ap.add_argument("--short", action="store_true", help="demo: show the short version")
    ap.add_argument("--gamma-flip", type=float)
    ap.add_argument("--call-wall", type=float)
    ap.add_argument("--put-wall", type=float)
    ap.add_argument("--news", nargs="*", default=[], metavar="HH:MM")
    ap.add_argument("--risk", type=float, default=Config.risk_usd, help="USD risked per trade")
    ap.add_argument("--journal", help="CSV file for closed trades")
    ap.add_argument("--execute", action="store_true", help="send orders to IBKR")
    ap.add_argument("--real-money", action="store_true")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7497, help="7497 = TWS paper default")
    ap.add_argument("--client-id", type=int, default=17)
    args = ap.parse_args(argv)
    cfg = replace(Config(), risk_usd=args.risk, news=tuple(time.fromisoformat(n) for n in args.news))
    if args.mode == "live":
        return run_live(args, cfg)
    if args.mode == "replay" and not args.csv:
        ap.error("replay needs --csv")
    eng = Engine(cfg, PaperBroker(cfg), args.gamma_flip, args.call_wall, args.put_wall, args.journal)
    for tick in (demo_ticks(args.short) if args.mode == "demo" else csv_ticks(args.csv)):
        eng.on_tick(*tick)
    if eng.broker.pos:
        eng._record(eng.broker.close(tick[1], tick[0], "end of data"))
    summary(eng.trades)


if __name__ == "__main__":
    main()
``````

## orderflow-bot/requirements.txt

Packages for the original bot.

<!-- FILE: orderflow-bot/requirements.txt | SHA256: df5cb40f8d059638703434be74ea31488dc97b073c6bc634c3f8b69320d21c35 -->
``````text
# Only needed for live mode
ib_async
tzdata; sys_platform == 'win32'
``````

## orderflow-bot/test_orderflow_bot.py

Tests for the original bot.

<!-- FILE: orderflow-bot/test_orderflow_bot.py | SHA256: 2fce32230fd9bfb17716e3ea9034970a4596d326ae25d7397fdd2a500092726f -->
``````python
"""Run with:  pytest test_orderflow_bot.py   (or: python test_orderflow_bot.py)"""
import sys
import types
from dataclasses import replace

import orderflow_bot as bot


def run(case="win", short=False, cfg=None, **kw):
    cfg = cfg or bot.Config()
    e = bot.Engine(cfg, bot.PaperBroker(cfg), verbose=False, **kw)
    for t in bot.demo_ticks(short, case):
        e.on_tick(*t)
    return e


def test_long_and_short_are_mirror_images():
    a, b = run().trades, run(short=True).trades
    assert len(a) == len(b) == 1
    assert (a[0]["side"], b[0]["side"]) == ("LONG", "SHORT")
    assert a[0]["reason"] == b[0]["reason"] == "target"
    assert a[0]["pnl_usd"] == b[0]["pnl_usd"] > 0


def test_no_trade_when_a_rule_fails():
    for case in ("low_volume", "breaks_886", "no_retest"):
        for short in (False, True):
            e = run(case, short)
            assert not e.trades and e.broker.pos is None, case


def test_stop_limits_loss():
    t = run("loss").trades[0]
    assert t["reason"] == "stop" and -1.2 < t["r"] < -0.9


def test_failed_reclaim_moves_to_breakeven():
    t = run("no_reclaim").trades[0]
    assert t["reason"] == "breakeven" and abs(t["r"]) < 0.1


def test_risk_gates():
    base = bot.Config()
    for change in ({"max_trades_day": 0}, {"max_consec_losses": 0}, {"risk_usd": 10.0},
                   {"min_rr": 50.0}, {"news": (bot.time(9, 55),)}, {"entry_end": bot.time(9, 50)}):
        assert not run(cfg=replace(base, **change)).trades, change


def test_restart_restores_limits():
    e = bot.Engine(bot.Config(), None)
    e.restore([{"pnl_usd": "-50", "r": "-1"}, {"pnl_usd": "-50", "r": "-1"}])
    assert (e.n_trades, e.losses_in_row, e.day_pnl) == (2, 2, -100)


def test_value_area():
    v = bot.value_area({1: 5, 2: 20, 3: 50, 4: 20, 5: 5}, 1.0, 0.7)
    assert v.poc == 3 and v.val >= 2 and v.vah <= 4


def test_aggressor_classification():
    c = bot.TickClassifier()
    c.quote(100, 100.25)
    assert c.side(100.25) == 1 and c.side(100) == -1


# ---- mock Interactive Brokers ---------------------------------------------- #
class Obj:
    def __init__(self, **k):
        self.__dict__.update(k)


class FakeTrade:
    def __init__(self, order):
        self.order, self.qty = order, 0
        self.orderStatus = Obj(status="Submitted", avgFillPrice=0.0)

    def filled(self):
        return self.qty

    def fill(self, price):
        self.qty = self.order.totalQuantity
        self.orderStatus.status, self.orderStatus.avgFillPrice = "Filled", price


class FakeIB:
    def __init__(self, fill_entry=True):
        self.fill_entry, self.trades, self.price = fill_entry, [], 100.0

    def sleep(self, s):
        bot.clock.sleep(min(s, 0.001))

    def bracketOrder(self, action, qty, limit, tp, sl):
        other = "SELL" if action == "BUY" else "BUY"
        return [Obj(action=action, totalQuantity=qty, lmtPrice=limit, kind="entry"),
                Obj(action=other, totalQuantity=qty, lmtPrice=tp, kind="tp"),
                Obj(action=other, totalQuantity=qty, auxPrice=sl, kind="sl")]

    def placeOrder(self, contract, order):
        for t in self.trades:
            if t.order is order:
                return t
        t = FakeTrade(order)
        self.trades.append(t)
        if order.kind == "market" or (order.kind == "entry" and self.fill_entry):
            t.fill(self.price)
        return t

    def cancelOrder(self, order):
        next(t for t in self.trades if t.order is order).orderStatus.status = "Cancelled"


sys.modules.setdefault("ib_async", types.SimpleNamespace(
    MarketOrder=lambda action, qty: Obj(action=action, totalQuantity=qty, kind="market")))


def make(fill=True):
    ib = FakeIB(fill)
    return ib, bot.IBKRBroker(bot.Config(), ib, None)


def test_ibkr_entry_stop_move_and_stop_fill():
    ib, b = make()
    assert b.enter(1, 2, 100.0, 90.0, 120.0, 0).entry == 100.0
    b.move_stop(100.0, "breakeven")
    assert b.sl.order.auxPrice == 100.0 and len(ib.trades) == 3
    assert b.poll(105, 1) is None
    b.sl.fill(100.0)
    b.tp.orderStatus.status = "Cancelled"
    assert b.poll(100, 2)["reason"] == "breakeven" and b.pos is None


def test_ibkr_close_cancels_children_then_flattens():
    ib, b = make()
    b.enter(-1, 1, 100.0, 110.0, 80.0, 0)
    ib.price = 95.0
    t = b.close(95.0, 1, "end of day")
    assert t["pnl_usd"] == 8.5 and b.pos is None
    assert ib.trades[-1].order.action == "BUY" and ib.trades[-1].order.kind == "market"
    assert {b.tp.orderStatus.status, b.sl.orderStatus.status} == {"Cancelled"}


def test_ibkr_lost_stop_forces_exit():
    ib, b = make()
    b.enter(1, 1, 100.0, 90.0, 120.0, 0)
    b.sl.orderStatus.status = "Cancelled"
    assert b.poll(101, 1)["reason"] == "stop order lost" and b.pos is None


def test_ibkr_unfilled_and_partial_entries_end_flat():
    real, bot.clock = bot.clock, types.SimpleNamespace(
        monotonic=lambda c=iter(range(10**6)): next(c), sleep=lambda s: None, time=bot.clock.time)
    try:
        ib, b = make(fill=False)
        assert b.enter(1, 2, 100.0, 90.0, 120.0, 0) is None and b.pos is None
        assert all(t.order.kind != "market" for t in ib.trades)
        ib, b = make(fill=False)
        place = ib.placeOrder

        def partial(contract, order):
            t = place(contract, order)
            if order.kind == "entry":
                t.qty = 1
            return t
        ib.placeOrder = partial
        assert b.enter(1, 2, 100.0, 90.0, 120.0, 0) is None
        assert ib.trades[-1].order.kind == "market" and ib.trades[-1].order.totalQuantity == 1
    finally:
        bot.clock = real


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok  ", name)
``````
