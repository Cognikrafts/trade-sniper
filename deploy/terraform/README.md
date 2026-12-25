# Paper-trading VM on Google Cloud (Terraform)

One VM, built by `terraform apply`, that runs on NSE trading days only:

- **watchlist_pipeline**: daily trade plan, data in a GCS bucket
- **OpenAlgo**: paper orders in *Analyzer* (sandbox) mode with live Kite prices
- **tradelog**: journal, paper executor, daily ledger, Telegram bot

You never run a script on the VM. It sets itself up from its boot script
(`startup-script.tftpl`, rendered by Terraform) on every start.

```
06:45  instance schedule starts the VM (Mon-Fri)
boot   mount /srv/data, deploy the code release (releases/current, published from master) + secrets, holiday gate:
         not an NSE trading day -> Telegram note -> power off
         trading day            -> Tailscale, `docker compose up -d --build`
07:00  stack-pipeline.timer: pipeline for the PREVIOUS trading day (GCS mode)
         success -> state/plan_ready_<date>     failure -> Telegram alert
08:30  Telegram login links (tradelog + OpenAlgo), paper calls, executor 09:15-15:30
14:15  stack-ipo.timer: IPO step again (late QIB bids) -> tradelog messages the IPOs that close today
15:40  tradelog writes the ledger and state/day_done_<date>
15:50  stack-day-end.timer: wait for day_done (up to 60 min) -> DB backup
         -> ledger to gs://<data>/ledger/<date>/ -> paper_outcomes.csv to gs://<data>/market_data/trade_model/
         -> power off
17:30  instance schedule stops the VM anyway (fallback)
16:30  daily snapshot of the data disk, kept 14 days
```

Rough cost: about 190 VM-hours a month on `e2-standard-2` (~$16) + 60 GB `pd-balanced` (~$7) + snapshots
and buckets (~$2), so **about $25/month** (check the GCP calculator), plus the paid Kite Connect app.

## What it creates

| Resource | Purpose |
|---|---|
| `google_compute_instance.vm` | Debian 12, `e2-standard-2` (8 GB), 30 GB boot disk, Mumbai, Shielded VM, OS Login, no inbound app port |
| `google_compute_disk.data` | 30 GB disk mounted at `/srv/data` (`prevent_destroy`): Postgres, OpenAlgo, pipeline cache, ledgers |
| `google_storage_bucket.data` | `<project>-watchlist-data`: `market_data/...` (the pipeline's storage) and `ledger/<date>/`. Versioned, old versions deleted after 30 days, `prevent_destroy` |
| `google_storage_bucket.external` | `<project>-external-calls`: `inbox/`, `processed/<date>/`, `rejected/<date>/` (the app creates these as files arrive). Versioned |
| `google_storage_bucket.deploy` | code releases `releases/<commit>/{tradelog,watchlist_pipeline,vm}.zip` + `releases/current`, published by GitHub Actions from `master` (`deploy/release/`), and the monitor function's zip |
| `google_iam_workload_identity_pool.github` + `gh-deploy` SA (`github.tf`) | lets only `master` of `github_repo` log in from GitHub Actions (no key), with write access to the deploy bucket only. `github_repo = ""` turns it off |
| `google_secret_manager_secret` x5 | `tradelog-env`, `openalgo-env`, `watchlist-env`, `tailscale-authkey`, `control-bot-token`. **You add the values with gcloud, so they never enter Terraform state** |
| `google_service_account.vm` | reads the bundles and the secrets, `objectAdmin` on the two data buckets, writes logs, pulls the control bot's commands, may stop itself and write its own metadata (instance-level IAM); nothing else |
| `google_compute_resource_policy` x2 | start 06:45 / fallback stop 17:30 Mon-Fri; daily data-disk snapshots |
| `google_compute_network.vpc` + subnet | the VM's own network (`trade-sniper-vm-vpc`), so the project's `default` network rules (often SSH/RDP open to the internet) don't apply. Set `network` to use an existing one |
| `google_compute_firewall` x3 | SSH only from Google IAP; UDP 41641 for direct Tailscale links (`tailscale_direct_udp`); deny everything else |
| `google_cloudfunctions2_function.monitor` + 3 `google_cloud_scheduler_job` (`monitoring.tf`) | off-VM checks in Telegram: 07:20 VM up?, 09:25 pre-market report sent?, 18:00 VM off? (daily, weekends too; Fridays: weekly cost + holiday files). Source in `deploy/monitor/` |
| `google_cloudfunctions2_function.bot` + Pub/Sub `<name>-vm-cmd` (`monitoring.tf`) | the **control bot** (a second Telegram bot, webhook): `/start`, `/start force`, `/stop`, `/autostop`, `/status`. Commands for the running VM go over Pub/Sub to the VM agent (`vm/agent/agent.py`, `stack-agent.service`). Its URL is public; requests without the secret header or from another chat are rejected |
| `google_billing_budget.feed` + Pub/Sub (optional) | only with `billing_account_id`: e-mails at 50/90/100% of `budget_amount` and the weekly cost message |

On the VM: `/opt/stack/{tradelog,watchlist_pipeline,vm}` (code), `/srv/data` (data), `/usr/local/bin/stack`
(`stack ps`, `stack logs -f backend`, `stack restart openalgo`: docker compose for the one project).

## One-time steps

Step by step with a weekend test: `deploy/GET_STARTED.md`; data seeding: `deploy/DATA_UPLOAD.md`.

Prerequisites: Terraform >= 1.5, gcloud, a project with billing.

### 1. Terraform

```powershell
gcloud auth application-default login
```
From `deploy\terraform`:
```powershell
Copy-Item terraform.tfvars.example terraform.tfvars
```
Set `project_id` in `terraform.tfvars` (the file is git-ignored; it holds no secrets), then:
```powershell
terraform init
```
```powershell
terraform apply
```
`terraform output` prints every command below with your names filled in.

### 2. Two Kite apps (developers.kite.trade)

| App | Cost | Used by | Redirect URL |
|---|---|---|---|
| **Personal** | free | tradelog (your real trades, no market data) | tradelog's current URL, `<PUBLIC_BASE_URL>/api/kite/callback` |
| **Connect** | paid, about Rs 500/month | OpenAlgo (live quotes for the sandbox) | `https://trade-sniper-vm.<tailnet>.ts.net/zerodha/callback` |

### 3. Tailscale

1. Install Tailscale on your **phone** (and PC) and sign in to the same tailnet. The OpenAlgo login link only opens over Tailscale.
2. In the Tailscale admin console, turn on **MagicDNS** and **HTTPS Certificates** (needed for `tailscale serve`).
3. Create an auth key (Settings > Keys, reusable is fine), save it as `tskey.txt` and store it (step 4).

The VM then serves: OpenAlgo at `https://trade-sniper-vm.<tailnet>.ts.net/` and tradelog at
`https://trade-sniper-vm.<tailnet>.ts.net:8443/`.

### 4. Secrets

Create four files (anywhere; **do not commit them**) and store them. Terraform never sees the values.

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
Then register the control bot once: `terraform output -json control_bot` → run its `set_webhook` command.

| Secret | Contents |
|---|---|
| `tradelog-env` | tradelog's `.env` (see `tradelog\.env.example`): `POSTGRES_*`, `APP_PASSWORD`, `JWT_SECRET`, `FERNET_KEY`, `KITE_API_KEY`/`KITE_API_SECRET` (the **Personal** app), `PUBLIC_BASE_URL=https://trade-sniper-vm.<tailnet>.ts.net:8443`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, plus `OPENALGO_UI_URL=https://trade-sniper-vm.<tailnet>.ts.net/` (the OpenAlgo login link the bot sends), `OPENALGO_API_KEY` (after step 6), `PAPER_ONLY=true`, `PAPER_CAPITAL`, `SLIPPAGE_BPS`. The VM adds `OPENALGO_URL`, `STATE_DIR`, `LEDGER_DIR`, `WATCHLIST_DIR`, `EXTERNAL_CALLS_BUCKET` itself. The holiday and failure alerts use the Telegram values |
| `openalgo-env` | OpenAlgo's `.env`: `BROKER_API_KEY`/`BROKER_API_SECRET` of the **Connect** app, `APP_KEY`, `API_KEY_PEPPER`, `REDIRECT_URL=https://trade-sniper-vm.<tailnet>.ts.net/zerodha/callback`, `HOST_SERVER=https://trade-sniper-vm.<tailnet>.ts.net`, `FLASK_HOST_IP=0.0.0.0`, `FLASK_PORT=5000`. Start from OpenAlgo's `.sample.env` |
| `watchlist-env` | `TAPETIDE_TOKEN`, `NEWSAPI_KEY` |
| `tailscale-authkey` | the auth key |
| `control-bot-token` | token of a **second** bot from @BotFather (just the token). Same chat id as tradelog's. Empty = no control bot; the VM agent then still enforces auto-stops and sends its warnings through the tradelog bot, without buttons |

The boot script writes them to `/opt/stack/vm/*.env` (mode 600), appends the bucket names and the OpenAlgo image
to the tradelog one, and never prints them.

### 5. Upload your local pipeline data (once)

So the first morning run needs no multi-year bhavcopy backfill:
```powershell
gcloud storage rsync --recursive "<repo>\watchlist_pipeline\data\market_data" gs://<project>-watchlist-data/market_data
```
(`terraform output upload_market_data` has the exact command.) It must include `reference/` with the NSE holiday
list (`reference/holidays/`): the boot-time holiday gate reads it. If it is missing the gate cannot decide and the
VM stays up as on a trading day. Each January, add the new year's holiday file (`watchlist_pipeline\tools\gcs_upload.py`).
Check `trade_model/` holds the latest calibration before go-live.

### 6. OpenAlgo: admin account, API key, Analyzer mode ON

Start the VM (or rerun the boot script, below), open `https://trade-sniper-vm.<tailnet>.ts.net/` from a device on Tailscale:

1. Create the admin account.
2. **Generate the API key** and put it in `tradelog-env` as `OPENALGO_API_KEY` (new secret version, then rerun the boot script).
3. **Turn Analyzer mode ON** (set the starting capital). tradelog refuses to send an order unless Analyzer is ON, and `PAPER_ONLY=true` is a second guard. Keep it that way.
4. Log in to the broker (Zerodha) once to check the Connect app. Afterwards Telegram sends the login link every morning.

Then start it: either wait for 06:45, or
```powershell
gcloud compute instances start trade-sniper-vm --zone asia-south1-a
```
and, after changing secrets or code on a running VM, rerun the boot script:
```powershell
gcloud compute ssh trade-sniper-vm --zone asia-south1-a --tunnel-through-iap --command "sudo google_metadata_script_runner startup"
```

## Updating

| Change | Do |
|---|---|
| Code (tradelog, pipeline, `deploy/vm`) | merge into `master`: the Deploy workflow tests and publishes it, the VM installs it at the **next boot**. Rollback: run Deploy with `rollback_to`, or `python deploy/release/publish.py --bucket <deploy bucket> --rollback <commit>`. Without GitHub: `python deploy/release/package.py` then `publish.py` from a clean master checkout |
| Startup script, infrastructure, monitor/control-bot function | `terraform apply` |
| A secret | `gcloud secrets versions add <name> --data-file=...`, then rerun the boot script |
| Schedule, machine, disks, `pipeline_time`, `day_end_*`, `openalgo_image` | edit `terraform.tfvars`, `terraform apply` (the VM restarts if needed) |
| OpenAlgo version | Docker Hub `marketcalls/openalgo` publishes commit-hash tags (and `latest`); the default is the tag of 2026-12-11. Set `openalgo_image` to a newer hash and apply |

## What you hear in Telegram

Reports and alerts come from the tradelog bot (the control bot only answers your commands and sends the auto-stop warnings). The VM reports on itself; the off-VM monitor only speaks when the VM
can't (not started, silent, not stopped), plus a one-line "Day closed" each trading evening
(`monitor_confirm_success = false` turns that line off).

| When (IST) | Message | Sent by |
|---|---|---|
| every boot | 🟢 **VM up**: containers, tradelog, Kite login, OpenAlgo login + Analyzer, live paper plans, Tailscale URL, disk %, stay-on marker, notes (new code deployed, missing secret or holiday file, late boot → pipeline started now) | `vm/scripts/vm-up.sh` |
| boot on a holiday/weekend | 💤 not a trading day, powering off | startup script |
| 07:00 | ▶️ Pipeline started · ✅ Pipeline done (minutes, plan rows by action) · 🚨 Pipeline FAILED (log + rerun command) | `run-pipeline.sh` |
| 08:30–09:10 | login reminders, "Today's paper calls", "not ready by 08:55" | tradelog |
| 09:05 | ✅ **READY for 09:15** or ⚠️ **NOT ready: …** (pipeline, calls sent, both logins, Analyzer, PAPER_ONLY, containers) | `ready-check.sh` (`ready_check_time`) |
| 09:15–15:35, every 5 min | only on change: containers down/unhealthy, tradelog not answering, executor not ticking for `watchdog_stale_seconds`, OpenAlgo logged out, Analyzer OFF, disk > 85 %, memory > 95 %; then "✅ … again" | `watchdog.sh` |
| 14:15–14:50, only when an IPO closes today | 🏷 **IPO: last day to apply**: verdict, GMP, QIB/NII/retail, fundamentals (14:45 with the morning figures if the refresh failed) | tradelog |
| 15:45 | daily + paper reports, ledger CSV | tradelog |
| ~15:50 + wait | 🌙 **Day-end**: ledger / outcomes / tradelog DB / OpenAlgo DB → bucket (✅/❌ each), disk % | `day-end.sh` |
| every stop | 🔴 **VM stopping** (day-end, holiday) or ⚠️ (17:30 fallback stop, manual stop or GCP maintenance) | `vm-stopping.sh` (GCE shutdown script) |
| 07:20 | 🚨 VM NOT running on a trading day · ⚠️ running but no boot report · 🚨 running on a holiday | monitor |
| 09:25 | 🚨 no pre-market report (VM or tradelog down) | monitor |
| 18:00 daily | ✅ Day closed (VM stopped at, ledger ✅, backup ✅) · 🚨 still running · 🟡 still running with the stay-on marker | monitor |
| Fridays 18:00 | 📅 holiday file missing (this year, and next year from December) · 💸 weekly GCP cost (with `billing_account_id`) | monitor |

The VM also writes small status objects to `gs://<data bucket>/status/<date>/` (`boot`, `pipeline_ok`,
`ready`, `day_end`, `stopping`...; kept 30 days); the monitor reads them. Day-end database copies go to
`gs://<data bucket>/backups/<date>/` (kept 45 days).

## Control bot (VM on/off from Telegram)

| Command | What happens |
|---|---|
| `/start` | trading day, 06:00–15:30 (`start_window_open`): starts the VM. Weekend/holiday: "No market today"; other times: "Market closed" |
| `/start force` | maintenance start after a confirm button: skips the holiday power-off, auto-stops after `force_autostop_hours` (warning `autostop_warn_minutes` before, **+1 h** up to `force_max_hours`, **Stop now**, **Cancel stop**). Started before 06:45 on a trading day: the normal day takes over at 06:45 |
| `/stop` | the VM agent checks first: open/pending paper plans, ledger done, pipeline running. Nothing at risk: stops at once. Otherwise **Day-end & stop** (backups + uploads, then off) / **Stop anyway** / **Cancel** |
| `/autostop 14:25` | one-time stop between 09:15 and 15:30, any day ahead. Warning with **Postpone 15 min / Cancel / Day-end & stop now**; at the time a short day-end runs, then off. `/autostop` shows quick buttons, `/autostop off` clears it |
| `/status` | VM state, today's progress (boot → pipeline → pre-market → day-end), last start/stop with reason, auto-stops; when running, a second message from the VM: logins, Analyzer, paper plans, executor tick |

The stop reason (`telegram /stop`, `auto-stop 14:25`, `maintenance auto-stop`) is written to the instance
metadata, so the **VM stopping** message names it and the monitor stays quiet: no 07:20/09:25 alert after a
deliberate stop that day, no holiday alert while a maintenance session runs, a 🛠️ reminder instead of 🚨 at
18:00, and the day-closed line says why it stopped. Button presses expire after 2 minutes (warnings: at the
stop time); a command sent while the VM is off is dropped after 3 minutes, never replayed at the next boot.

## Everyday controls

| Want to | Do |
|---|---|
| Keep the VM up (debugging, or on a holiday) | on the VM: `sudo touch /srv/data/.no-auto-stop` (skips the holiday gate and the power-off; delete it afterwards). The 17:30 fallback stop still applies, so move `stop_schedule` for a long session |
| Start it on a holiday or weekend | from your PC: `gcloud storage cp <any file> gs://<data bucket>/control/no-auto-stop`, then `gcloud compute instances start trade-sniper-vm --zone asia-south1-a`. Remove the object (`gcloud storage rm ...`) and stop the VM when done: the 17:30 stop runs Mon-Fri only |
| Send a CSV of external calls | `gcloud storage cp my_calls.csv gs://<project>-external-calls/inbox/` (or send it to the Telegram bot) |
| Re-run today's pipeline | `sudo systemctl start stack-pipeline` |
| Send a report now | ready: `sudo systemctl start stack-ready`; watchdog: `sudo /opt/stack/vm/scripts/watchdog.sh`; VM up: `sudo /opt/stack/vm/scripts/vm-up.sh`; monitor: `terraform output monitor_test` |
| Restore a database | `gcloud storage cp gs://<data bucket>/backups/<date>/tradelog_db.sql.gz .` (plain `pg_dump`, gzip); OpenAlgo: `openalgo_db.tgz` holds `db/` and `keys/` |
| Logs | boot: `sudo journalctl -u google-startup-scripts -b`; pipeline: `sudo journalctl -u stack-pipeline`; day end: `sudo journalctl -u stack-day-end`; apps: `stack logs -f backend` |

## Notes

- **Data survives everything but `terraform destroy` of the disk/buckets**, which are `prevent_destroy` on purpose.
  Snapshots stay. To really delete them, remove the lifecycle blocks first.
- **State:** `terraform.tfstate` holds no secrets and no e-mail address; secret values and your address live only in
  Secret Manager / Telegram. Keep the file safe anyway. A commented `backend "gcs"` block is in `versions.tf`.
- **Holiday gate exit codes:** `tools/trading_day.py --date D` exit 0 = trading day, 1 = not. Any other failure is
  logged, sent to Telegram, and the VM carries on as if it were a trading day.
- **Moving an existing tradelog journal:** copy a backup into `/srv/data/tradelog/backups` and restore it with tradelog's `scripts/restore.sh` (check that
  it targets the `stack` compose project: run it with `COMPOSE_FILE=/opt/stack/vm/docker-compose.yml`).
- **OpenAlgo websocket port (8765)** is not published; the paper executor only uses REST.
