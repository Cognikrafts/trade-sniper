# Get started: deploy the paper-trading VM and test it

This takes you from nothing to a tested VM in three sittings:

| When | What | Time |
|---|---|---|
| **This weekend** | Parts A–D: tools, Terraform, Kite / Telegram / Tailscale, secrets, data upload | 2–3 h |
| **This weekend** | Part E: first boot with the VM kept on, OpenAlgo setup, logins, a pipeline run, an external-CSV test | 1–2 h, plus the pipeline run (40 min – 3 h) |
| **Monday 14 Dec** | Part F: the first real trading day, hands-off, checked against a timeline | glance at Telegram during the day |

Reference: `deploy\terraform\README.md` (how the VM works) and `deploy\DATA_UPLOAD.md` (data seeding).
Expected cost: about **$25/month** on GCP + **₹500/month** for the paid Kite Connect app.

**Safety:** everything here is paper trading. tradelog sends an order only when OpenAlgo is in **Analyzer**
(sandbox) mode **and** `PAPER_ONLY=true`. Keep both that way.

---

## Part A. Tools on your PC (once)

In PowerShell:
```powershell
winget install --id Hashicorp.Terraform -e
```
```powershell
winget install --id Google.CloudSDK -e
```
Open a **new** PowerShell window, then check:
```powershell
terraform version
```
```powershell
gcloud version
```
You also need **Git Bash** (comes with Git for Windows) for one secret-generator script.

## Part B. Google Cloud project and Terraform

### B1. Project and login
1. In console.cloud.google.com create a project (yours is `trade-sniper`) and link a **billing account**.
2. Log in from PowerShell (both commands open a browser):
   ```powershell
   gcloud auth login
   ```
   ```powershell
   gcloud auth application-default login
   ```
3. Set the project (use your project id):
   ```powershell
   gcloud config set project YOUR_PROJECT_ID
   ```
   ```powershell
   gcloud auth application-default set-quota-project YOUR_PROJECT_ID
   ```
4. Optional but recommended: a budget alert at $40/month (Billing → Budgets & alerts).

### B2. Terraform apply
```powershell
cd C:\Users\m10ar\Documents\trade-sniper\deploy\terraform
```
```powershell
Copy-Item terraform.tfvars.example terraform.tfvars
```
Edit `terraform.tfvars`: set `project_id = "YOUR_PROJECT_ID"`. Leave the rest at the defaults for now.
Optional: `billing_account_id = "XXXXXX-XXXXXX-XXXXXX"` (Console → Billing) adds a budget (e-mails at 50/90/100%
of `budget_amount`, default ₹3000) and a weekly cost message in Telegram on Fridays. It needs the Billing
Account Administrator role; leave it out if `apply` complains about billing permissions.
```powershell
terraform init
```
```powershell
terraform plan
```
Read the plan: about 75 resources (APIs, the VM's own network and firewall, the data, external-calls and
deploy buckets, five empty secrets, service accounts, VM, data disk, schedules, the off-VM monitor and control
bot: two Cloud Functions, three Cloud Scheduler jobs, a Pub/Sub topic, and the GitHub login for deploys).
Nothing should be **destroyed**. Then:
```powershell
terraform apply
```
Type `yes`. It takes 3–5 minutes.

What happens next on its own: the VM boots once. No code release exists yet (B3), so it installs Docker
and Tailscale and **powers itself off**. That's expected.
No Telegram messages yet: the bot token is in the `tradelog-env` secret, added in Part D. The monitor's
Cloud Function build takes a few minutes of the apply.

Save the outputs (they have your real names filled in):
```powershell
terraform output
```
### B3. Publish the code from GitHub (master)
The VM runs exactly what is on `master`. GitHub Actions packs it and publishes it to the deploy bucket; the VM
installs it at its **next boot** (06:45 on trading days). A running VM is never changed during the day.

1. **Get the code onto master** (once): commit the work, push the branch, open a PR, merge it.
2. **Protect master**: GitHub → Settings → Branches → add a rule for `master`: require a pull request and the
   **CI / checks** status check. From then on every change goes through a PR whose tests passed.
3. **Tell the workflow where to publish.** The values come from:
   ```powershell
   terraform output github_actions
   ```
   GitHub → Settings → Secrets and variables → Actions → **Variables** tab → add `GCP_WIF_PROVIDER`,
   `GCP_DEPLOY_SA`, `DEPLOY_BUCKET`. They are not secret; there is no key: GitHub logs in to Google with a
   short-lived token that only `master` of this repository can get, and it can only write to the deploy bucket.
4. **First publish:** GitHub → Actions → **Deploy** → **Run workflow** (branch `master`). About 3 minutes:
   tests, then the three zips go to `gs://<deploy bucket>/releases/<commit>/` and `releases/current` points at it.

Check:
```powershell
gcloud storage cat "gs://trade-sniper-trade-sniper-vm-deploy/releases/current"
```
→ the commit hash of master. Until a release exists the VM powers off right after booting.

From now on: **merge a PR into master → it's live the next morning.** The "VM up" message shows
`Code: master@<commit> (<date>) <subject>`, and "new code deployed" in its notes on the morning it changed.
Rollback: Actions → Deploy → Run workflow → `rollback_to` = an earlier commit (list them with
`python deploy\release\publish.py --bucket <deploy bucket> --list`), or revert the PR.

## Part C. Kite, Telegram, Tailscale

### C1. Tailscale (do this first: the other two need its address)
1. Install Tailscale on your **phone** and **PC**, sign in to the same account (tailnet).
2. Admin console (login.tailscale.com/admin) → **DNS**: turn on **MagicDNS** and **HTTPS Certificates**.
   Note your tailnet name, e.g. `tail1234.ts.net`.
3. **Settings → Keys → Generate auth key**: reusable, not ephemeral. Save the key text in a file `tskey.txt`
   (Part D).
4. After the VM's first boot (Part E), open **Machines → trade-sniper-vm → ⋯ → Disable key expiry**. Otherwise
   the VM drops off the tailnet after 180 days and the OpenAlgo login link (and Kite redirect) stops working.
   The VM keeps its Tailscale identity on the data disk, so a rebuilt VM keeps the same name and URL.

The VM will be reachable only over Tailscale, at:
- OpenAlgo: `https://trade-sniper-vm.tail1234.ts.net/`
- tradelog: `https://trade-sniper-vm.tail1234.ts.net:8443/`

### C2. Two Kite apps (developers.kite.trade)
| App | Type | Redirect URL |
|---|---|---|
| tradelog | **Personal** (free) | `https://trade-sniper-vm.tail1234.ts.net:8443/api/kite/callback` |
| OpenAlgo | **Connect** (paid, ₹500/month: live prices for the sandbox) | `https://trade-sniper-vm.tail1234.ts.net/zerodha/callback` |

If you already have a Personal app for tradelog on your PC, change its redirect URL to the VM one (an app
has one redirect URL, so the PC copy's Kite login stops working). Note each app's **API key** and **secret**.

### C3. Telegram
Use your existing tradelog bot (token + chat id from your local `tradelog\.env`).

**Stop the tradelog on your PC before the VM starts** (from the `tradelog` folder: `docker compose down`).
Two copies reading the same bot fight over its messages, and you'd miss approvals.

### C3b. A second bot for VM control (/start, /stop, /autostop, /status)
In Telegram, open **@BotFather** → `/newbot` → name it e.g. *trade-sniper control* → copy the token.
Save it as `control_bot_token.txt` in `$HOME\stack-secrets` (D1). Then open the new bot and press **Start**
once (a bot can't message you before you do). It uses the same `TELEGRAM_CHAT_ID`, and only answers that chat.

Why a second bot: tradelog's bot polls Telegram from the VM, and a bot can't poll and use a webhook at the same
time. The control bot is a Cloud Function, so it works while the VM is off (that's how `/start` can start it).

## Part D. Secrets and data

### D1. Make the four secret files
Keep them **outside the repo**, e.g. `$HOME\stack-secrets\`:
```powershell
New-Item -ItemType Directory -Force "$HOME\stack-secrets" | Out-Null
```

**Random values.** In Git Bash, from the `trade-sniper` folder:
```
sh tradelog/scripts/gen-secrets.sh
```
It prints `POSTGRES_PASSWORD`, `JWT_SECRET` and `FERNET_KEY`. For OpenAlgo's two keys, run in PowerShell:
```powershell
..\.venv\Scripts\python.exe -c "import secrets; print('APP_KEY', secrets.token_hex(32)); print('API_KEY_PEPPER', secrets.token_hex(32)); print('FERNET_SALT', secrets.token_hex(16))"
```
(from the `trade-sniper\watchlist_pipeline` folder).

**`tradelog.env`**: copy `tradelog\.env.example` and set:
```
POSTGRES_PASSWORD=<generated>
APP_PASSWORD=<what you type on the tradelog login screen>
JWT_SECRET=<generated>
FERNET_KEY=<generated>
KITE_API_KEY=<Personal app key>
KITE_API_SECRET=<Personal app secret>
PUBLIC_BASE_URL=https://trade-sniper-vm.tail1234.ts.net:8443
TELEGRAM_BOT_TOKEN=<bot token>
TELEGRAM_CHAT_ID=<your chat id>
OPENALGO_UI_URL=https://trade-sniper-vm.tail1234.ts.net/
OPENALGO_API_KEY=
PAPER_ONLY=true
PAPER_CAPITAL=1000000
```
Leave `OPENALGO_API_KEY` empty for now (you make it in Part E). Leave `OPENALGO_URL`, `WATCHLIST_DIR` and
`EXTERNAL_CALLS_BUCKET` out: the VM sets them.

**`openalgo.env`**: start from OpenAlgo's own sample, `.sample.env` in github.com/marketcalls/openalgo
(it uses `KEY = 'value'` lines; keep that format and its default paths). Change only:
```
BROKER_API_KEY = '<Connect app key>'
BROKER_API_SECRET = '<Connect app secret>'
REDIRECT_URL = 'https://trade-sniper-vm.tail1234.ts.net/zerodha/callback'
HOST_SERVER = 'https://trade-sniper-vm.tail1234.ts.net'
APP_KEY = '<generated>'
API_KEY_PEPPER = '<generated>'
FERNET_SALT = '<generated>'
FLASK_HOST_IP = '0.0.0.0'
FLASK_PORT = '5000'
```
and make sure `VALID_BROKERS` includes `zerodha`.
**Set all three generated values once and never change them**: OpenAlgo encrypts its database with them.
If `FERNET_SALT` keeps the sample's `OPENALGO_PLACEHOLDER_…` value, OpenAlgo generates one on its first start;
the boot script then keeps it (and saves a copy on the data disk), but put a real one in the secret anyway.

**`watchlist.env`**: copy from your local `watchlist_pipeline\.env` (`TAPETIDE_TOKEN`, `NEWSAPI_KEY`).

**`tskey.txt`**: the Tailscale auth key from C1.

### D2. Store them in Secret Manager
```powershell
cd "$HOME\stack-secrets"
```
```powershell
gcloud secrets versions add tradelog-env --data-file=tradelog.env
```
```powershell
gcloud secrets versions add openalgo-env --data-file=openalgo.env
```
```powershell
gcloud secrets versions add watchlist-env --data-file=watchlist.env
```
```powershell
gcloud secrets versions add tailscale-authkey --data-file=tskey.txt
```
```powershell
gcloud secrets versions add control-bot-token --data-file=control_bot_token.txt
```
```powershell
Remove-Item tskey.txt, control_bot_token.txt
```
Register the control bot's webhook (once; again only if you change its token):
```powershell
gcloud functions call trade-sniper-vm-monitor --gen2 --region asia-south1 --data '{\"action\":\"set_webhook\"}'
```
→ `setWebhook: Webhook was set`. Send `/help` to the control bot: it answers with the command list.

Keep the three `.env` files somewhere safe (a password manager is best): you edit and re-add them later.
Terraform never sees these values.

### D3. Upload your data
Follow **`deploy\DATA_UPLOAD.md`**: a local zip backup, then bhavcopy (all), reference + holidays,
market context, trade model, API caches and the **11 Dec 2026** folder only.

**Holiday file for 2027 (before 1 Jan).** Only `NSE_holidays_2026.csv` exists. Without a 2027 file the VM treats
every weekday as a trading day (26 Jan included). When NSE publishes the 2027 list, save it as CSV with a
`Date` column (same layout as the 2026 file) and upload it:
```powershell
gcloud storage cp NSE_holidays_2027.csv "gs://$B/market_data/reference/holidays/"
```
Until then the "VM up" message and the Friday evening check remind you.

### D4. NSE pages from your PC (recommended)
NSE's website answers **HTTP 403 to Google Cloud IPs**, so the VM cannot scrape nseindia.com (bhavcopy from
nsearchives still works). Without help the VM rebuilds the 7 attention lists (gainers, losers, volume, upper band,
52-week high/low, most active) from the bhavcopy, and the plan is still made, but **FII/DII, board meetings,
results, shareholding and pledges are missing** that day. Your home IP is allowed, so let the PC scrape the pages
every trading evening and upload them; the VM's next 07:00 run finds them and skips its own scraper.

Test once by hand (needs `gcloud auth login` and the repo's `.venv`):
```powershell
powershell -ExecutionPolicy Bypass -File "$HOME\Documents\trade-sniper\deploy\pc\nse-pages-upload.ps1"
```
Then schedule it at 19:30 Mon-Fri. `StartWhenAvailable` runs it later if the PC was off at 19:30; before 16:00 it
scrapes the previous trading day, so a morning catch-up before 07:00 still helps:
```powershell
$a = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$HOME\Documents\trade-sniper\deploy\pc\nse-pages-upload.ps1`""
$t = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At 19:30
$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName "trade-sniper NSE pages" -Action $a -Trigger $t -Settings $s
```
The same script also runs the IPO step and uploads its site data, in case those sites refuse the VM as well.

Logs: `watchlist_pipeline\data\market_data\logs\pc_upload\`. The VM's pipeline log says which lists came
from NSE and which from the bhavcopy (`build_universe ... list sources`).

---

## Part E. First boot on the weekend (VM kept on)

On a weekend the VM normally powers off at boot. A marker in the bucket keeps it on:
```powershell
cd C:\Users\m10ar\Documents\trade-sniper\deploy\terraform
```
```powershell
$B = terraform output -raw data_bucket
```
```powershell
Set-Content -Path "$env:TEMP\keep-on.txt" -Value "testing"; gcloud storage cp "$env:TEMP\keep-on.txt" "gs://$B/control/no-auto-stop"
```

### E1. Start it and watch the boot
```powershell
gcloud compute instances start trade-sniper-vm --zone asia-south1-a
```
Wait 2 minutes, then follow the boot log (the first full boot builds the containers: 5–10 minutes):
```powershell
gcloud compute ssh trade-sniper-vm --zone asia-south1-a --tunnel-through-iap --command "sudo journalctl -u google-startup-scripts -b -f"
```
The first SSH asks to create a key; accept. Good signs, in order:
`no-auto-stop exists: VM stays on` → `joined tailnet as trade-sniper-vm` → containers built and started.
Press Ctrl+C when it goes quiet. Telegram gets a **🟢 VM up** report: containers, tradelog, both Kite
logins, Analyzer mode, Tailscale URL, disk, plus any notes (missing secret, holiday file...).

Check the containers:
```powershell
gcloud compute ssh trade-sniper-vm --zone asia-south1-a --tunnel-through-iap --command "sudo stack ps"
```
Expect `db`, `backend`, `frontend`, `backup` and `openalgo` all **running** (`db` healthy).

### E2. Open the two UIs over Tailscale
On your PC (Tailscale on), open both:
- `https://trade-sniper-vm.tail1234.ts.net:8443/`: tradelog login screen (your `APP_PASSWORD`).
- `https://trade-sniper-vm.tail1234.ts.net/`: OpenAlgo.

If they don't load, see Troubleshooting.

### E3. Set up OpenAlgo (once)
In the OpenAlgo UI:
1. Create the **admin account**.
2. **Log in to Zerodha** (broker login). This tests the Connect app and its redirect URL.
3. **Turn Analyzer mode ON** and check the sandbox capital.
4. **Generate an API key** and copy it.

Put the key in `$HOME\stack-secrets\tradelog.env` (`OPENALGO_API_KEY=...`), store it, and redeploy:
```powershell
gcloud secrets versions add tradelog-env --data-file="$HOME\stack-secrets\tradelog.env"
```
```powershell
gcloud compute ssh trade-sniper-vm --zone asia-south1-a --tunnel-through-iap --command "sudo google_metadata_script_runner startup"
```

### E4. Telegram and the tradelog Kite login
In Telegram, send your bot:
- `/status`: should show tradelog's Kite state and **OpenAlgo (paper): broker connected**. (It doesn't show
  Analyzer mode: check that in the OpenAlgo UI.)
- `/login`: tap the link, log in with Kite (the **Personal** app). If the browser can't open the redirect
  page, paste its full URL back to the bot, as you do today. `/status` should then show Kite connected.

### E5. Run the pipeline once (for 11 Dec)
```powershell
gcloud compute ssh trade-sniper-vm --zone asia-south1-a --tunnel-through-iap --command "sudo systemctl start --no-block stack-pipeline"
```
Follow it (40 minutes to 3 hours; you can close the window and come back):
```powershell
gcloud compute ssh trade-sniper-vm --zone asia-south1-a --tunnel-through-iap --command "sudo journalctl -u stack-pipeline -f"
```
When it ends:
- The log says `plan_ready_2026-12-12 written`. On failure you get a Telegram alert.
- The output is in the bucket:
  ```powershell
  gcloud storage ls "gs://$B/market_data/2026-12-11/trade_plan.md"
  ```
- Read the plan (download and open it):
  ```powershell
  gcloud storage cp "gs://$B/market_data/2026-12-11/trade_plan.md" "$env:TEMP\trade_plan.md"; notepad "$env:TEMP\trade_plan.md"
  ```
- Check that the bhavcopy backfill did **not** run: the log should not mention a bootstrap.

### E6. Test an external CSV (approval flow)
Make `test_calls.csv` with a real NSE symbol and sensible levels, for example:
```
symbol,close,entry,max_buy,sl,t1,t2
TCS,3200,3190,3215,3120,3290,3380
```
Send it to the bot as a **file** (or `gcloud storage cp test_calls.csv gs://<external bucket>/inbox/`).
The bot replies with the valid rows, company name, and **Approve / Reject** buttons. Press **Reject**
(it's a test): the message updates and `/external` lists it as rejected. Approve on a weekday if you want it traded.

### E6b. Test the reports and the off-VM monitor
Each sends its Telegram message now:
```powershell
gcloud compute ssh trade-sniper-vm --zone asia-south1-a --tunnel-through-iap --command "sudo systemctl start stack-ready"
```
→ **READY / NOT ready** with a ✅/❌ per item (on a weekend expect ❌ for the logins).
```powershell
gcloud compute ssh trade-sniper-vm --zone asia-south1-a --tunnel-through-iap --command "sudo /opt/stack/vm/scripts/watchdog.sh"
```
→ silent if all is fine. To see an alert and the "recovered" message, stop OpenAlgo for a minute:
`sudo stack stop openalgo`, run the watchdog, `sudo stack start openalgo`, run it again.
```powershell
gcloud scheduler jobs run trade-sniper-vm-monitor-evening --location asia-south1
```
→ the VM is running with the stay-on marker, so: **🟡 VM still RUNNING because the stay-on marker is set**.
That proves the function, its permissions and the Telegram token work. Logs:
`gcloud functions logs read trade-sniper-vm-monitor --region asia-south1 --gen2 --limit 20`.

### E6c. Test the control bot
Send these to the **control bot**:
- `/status` → VM 🟢 running, today's progress, then a second message from the VM agent (Kite, OpenAlgo login,
  Analyzer, live paper plans, executor). The second one proves Pub/Sub and the agent work.
- `/autostop` → buttons with quick times. Don't pick one now; `/autostop off` if you did.
- `/stop` → "Checking paper plans…", then either it stops at once (nothing open, day closed) or asks
  **Day-end & stop / Stop anyway / Cancel**. Press **Cancel** for now (you stop it in E7).
If the second `/status` message never comes: `sudo journalctl -u stack-agent -n 50` on the VM.

### E7. Stop the VM and remove the marker
```powershell
gcloud storage rm "gs://$B/control/no-auto-stop"
```
Then `/stop` to the control bot → **Stop anyway** (or `gcloud compute instances stop trade-sniper-vm --zone asia-south1-a`).
Telegram: **🔴 VM stopping** with the reason ("telegram /stop"; a gcloud stop shows ⚠️ "manual stop").
Next time on a weekend use `/start force` instead of the marker: it skips the holiday power-off and stops
itself after 2 h (warning first, **+1 h** button).
**Don't forget this**: the 17:30 automatic stop runs Mon–Fri only, so a VM started on a weekend stays on
(and costs money) until you stop it; the 18:00 monitor check reminds you every evening while it runs.
The marker must be gone before Monday, or the VM won't power off by itself.

---

## Part F. Monday 14 Dec: first real trading day

Do nothing; check Telegram against this timeline:

| Time (IST) | Expect | If not |
|---|---|---|
| 06:45–07:00 | VM starts → **🟢 VM up** (containers, logins, Analyzer, notes) | 07:20 monitor: **🚨 VM NOT running** or **no boot report** |
| 07:00 | **▶️ Pipeline started** for **Fri 11 Dec** | |
| ~07:40–10:15 | **✅ Pipeline done** (minutes, plan rows by action) or **🚨 Pipeline FAILED** with the log and rerun commands | |
| 08:30, every 10 min until 09:10 | Login reminders: tradelog (Kite Personal) and OpenAlgo (Zerodha via Connect). Do both from your phone **with Tailscale on** | `/status`, `/login` |
| by 09:00 | **"Today's paper calls"**: symbols, company names, levels, qty. If the plan isn't ready by 08:55, a "not ready" note, then the calls when it is | `/calls` |
| 09:05 | **✅ READY for 09:15** or **⚠️ NOT ready: …** (pipeline, calls sent, both logins, Analyzer, PAPER_ONLY, containers) | 09:25 monitor: **🚨 no pre-market report** |
| 09:15–15:35 | Quiet unless something breaks: the watchdog checks every 5 min and sends each problem once, then **✅ … again** when it clears: containers down, tradelog not answering, **executor not ticking** (positions unwatched), OpenAlgo logged out, **Analyzer OFF**, disk > 85%. Look in with `/positions` or the tradelog **Paper** page | |
| 14:15–14:50, only when an IPO closes today | **🏷 IPO: last day to apply** with the verdict and its figures | `sudo journalctl -u stack-ipo -n 50` |
| 15:45 | Daily report (real trades) + paper report + `ledger_2026-12-14.csv` attached | `/ledger` |
| ~15:50–16:50 | **🌙 Day-end**: ledger, outcomes, tradelog DB and OpenAlgo DB copied to the bucket (✅/❌ each), then **🔴 VM stopping** (reason: day-end) | a **⚠️ VM stopping** at 17:30 = fallback stop (day-end hung) |
| 18:00 | Monitor: **✅ Day closed**: VM stopped at hh:mm, ledger ✅, backup ✅ | **🚨 VM still RUNNING** with the stop command |

Then check by hand:
```powershell
gcloud storage ls "gs://$B/ledger/2026-12-14/"
```
Expect `ledger.csv`, `events.csv`, `reconcile.csv`, `ledger.md`. Open `reconcile.csv`: any row marked
**CHECK** means the executor, the synced fills and OpenAlgo disagree on a quantity; compare with OpenAlgo's
tradebook in its UI (sandbox). Also confirm the VM stopped:
```powershell
gcloud compute instances describe trade-sniper-vm --zone asia-south1-a --format="value(status)"
```
Expect `TERMINATED`.

Note: the 14 Dec plan may well be all SKIP/WATCH (11 Dec's was). Then there are no paper
calls that day; the flow is still tested end to end.

---

## Everyday commands

| Want to | Command |
|---|---|
| SSH in | `gcloud compute ssh trade-sniper-vm --zone asia-south1-a --tunnel-through-iap` |
| App logs | on the VM: `sudo stack logs -f backend` (or `openalgo`) |
| Ship a code change | PR into `master` → merged → Deploy workflow publishes → live at the **next morning's boot** |
| Roll back the code | Actions → Deploy → Run workflow → `rollback_to` = earlier commit (live at the next boot) |
| Which code is live / published | "VM up" message `Code:` line · `gcloud storage cat gs://<deploy bucket>/releases/current` |
| Apply new secrets now (or a new release on a VM kept on) | `gcloud compute ssh trade-sniper-vm --zone asia-south1-a --tunnel-through-iap --command "sudo google_metadata_script_runner startup"` (outside market hours) |
| Change the infrastructure or the startup script | `terraform apply` from your PC (`deploy/terraform`, `deploy/monitor`); code is not part of it any more |
| Keep it on today | upload the `control/no-auto-stop` marker (Part E), start the VM; remove the marker after |
| Start it (trading day, 06:00–15:30) | `/start` to the control bot |
| Start it for maintenance (holiday, weekend, night) | `/start force` → **Yes, start**; auto-stops after 2 h (+1 h button, up to 6 h) |
| Stop it now | `/stop` to the control bot (checks open paper positions and the ledger first) or `gcloud compute instances stop trade-sniper-vm --zone asia-south1-a` |
| Stop it early today, at a set time | `/autostop 14:25` (one-time; warning 5 min before with Postpone/Cancel; runs a short day-end first). `/autostop off` |
| See everything at once | `/status` to the control bot |
| Pause everything for a while | stop the VM; in the console remove the instance schedule from it (or `terraform apply` after setting `start_schedule` to a date that never comes); the disk and buckets keep everything |

## Troubleshooting

| Symptom | Check |
|---|---|
| SSH fails with an IAP error | `gcloud services enable iap.googleapis.com`; your account needs **IAP-secured Tunnel User** and **OS Login** roles (you have them as project owner) |
| Tailscale URLs don't open | phone/PC on Tailscale? Admin console → Machines shows `trade-sniper-vm`? HTTPS Certificates on? Boot log has `tailscale serve ... failed`? |
| OpenAlgo login says redirect mismatch | Connect app redirect must be exactly `https://trade-sniper-vm.<tailnet>.ts.net/zerodha/callback`, same as `REDIRECT_URL` in `openalgo.env` |
| Bot silent | is tradelog still running on your PC with the same bot? `sudo stack logs backend` on the VM |
| "Paper orders stopped … Turn Analyzer mode ON" | turn it on in the OpenAlgo UI. No orders are sent until you do |
| Pipeline ran the 3-year backfill | `market_data/bhavcopy/_BOOTSTRAP_DONE` wasn't uploaded (DATA_UPLOAD.md step 5) |
| Pipeline: `nse_scraper` pages all fail (ERR_HTTP2_PROTOCOL_ERROR / 403) | expected on the VM: NSE blocks cloud IPs. The scraper gives up after 2 pages and the lists come from the bhavcopy; set up D4 for the full data |
| VM powers off on a weekday | holiday file missing for the year, or the day is in it: `sudo journalctl -u google-startup-scripts -b` |

## Undo

- Stop the costs but keep everything: stop the VM (disk ~$7/month, buckets cents).
- Delete everything: the data disk and data bucket are protected (`prevent_destroy`). Remove those lifecycle
  blocks in `main.tf` first, then `terraform destroy`. Your local zip backup (DATA_UPLOAD.md step 1) stays.
- The Kite Connect app is billed by Zerodha separately; cancel it there.
