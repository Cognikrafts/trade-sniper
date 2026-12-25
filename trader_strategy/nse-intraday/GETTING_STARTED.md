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
