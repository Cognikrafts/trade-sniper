# trade-sniper on GCP: OpenAlgo + nse_data + agent_trader on one VM

One `terraform.tfvars` file produces a Mumbai VM with a static IP for Kite. It is reachable
only through an SSH tunnel, runs **08:00–17:30 IST on weekdays**, and is monitored over Telegram.

What runs on the VM:

| Unit | What | Ports / data |
|---|---|---|
| `openalgo.service` | OpenAlgo (pinned release), gunicorn with 1 eventlet worker | 127.0.0.1:5000 / 8765 / 5555 |
| `openalgo-agent.service` | Telegram agent (`/stop`, auto-stops), plus the login-reminder and summary timers | — |
| `nse-data-tick.timer` | nse_data results pipeline, every 5 min from 08:05 to 17:25 | `/var/lib/nse_data` |
| `nse-data-refdata.timer` | Daily NSE reference snapshot at 08:05; retries at 08:12, 08:20 and 08:27 | `/var/lib/nse_data/refdata` |
| `agent_trader.service` | Rulebook engine: watchlist, PLAN, EXECUTE, MONITOR, CLOSE. Sends orders only when `ORDERS_ENABLED=true` (default false = shadow) | `/var/lib/agent_trader` |

## What gets created

| Resource | Purpose |
|---|---|
| Static IPv4 `trade-sniper-ip` (`prevent_destroy`) | Whitelist this IP in Kite. It stays attached, so it is billed ~$0.005/h even while the VM is stopped |
| VPC, subnet, firewall | SSH only from Google IAP (35.235.240.0/20); nothing else inbound |
| VM `trade-sniper-vm` | e2-medium (2 vCPU, 4 GB) + 2 GB swap, Ubuntu 24.04, pd-standard 30 GB, Shielded VM, OS Login, not Spot |
| Instance schedule | Starts 08:00, stops 17:30 IST, Mon–Fri |
| Snapshot policy | Daily at 18:00 IST, kept 14 days. Each SQLite database is first backed up consistently by `shutdown.sh` |
| Secret Manager | `trade-sniper-telegram-bot-token`, `trade-sniper-openalgo-api-key`, `trade-sniper-github-deploy-key` (you add the values) |
| GCS bucket `trade-sniper-watchlist` | Watchlist CSVs: `inbox/` → `accepted/` / `rejected/`. See [`../docs/WATCHLIST_SPEC.md`](../docs/WATCHLIST_SPEC.md) |
| Vertex AI API + `roles/aiplatform.user` | Lets agent_trader call Claude (report summary / auditor). Enable the Claude models once in Model Garden |
| Budget → Pub/Sub | Cost data feed only (no emails) |
| Cloud Function + 2 Scheduler jobs | 09:10 morning check and 17:40 evening check (plus Friday billing) |
| Bot function `trade-sniper-bot` + Pub/Sub `trade-sniper-vm-cmd` | Telegram `/start`, `/stop`, `/autostop`, `/status` |

## Daily timeline (IST, trading days)

| Time | What happens |
|---|---|
| 08:00 | VM boots and sends 🟢 **VM up**. On an NSE holiday (boot between 07:45 and 08:45) it powers off instead |
| 08:05–08:27 | nse_data reference snapshot: bhavcopy, adjusted 52-week high/low, price bands, EQUITY_L, ASM/GSM/ESM, suspended stocks, corporate actions, board meetings. Each run retries only the datasets that failed. If any dataset is still missing, a Telegram 🔴 REFDATA_INCOMPLETE alert says **no new buys today** |
| 08:20 / 08:40 / 09:05 | ⏰ Reminder to log in to Kite through OpenAlgo, or a one-time ✅ Kite session active. **Log in before 08:30**, when agent_trader's PLAN run starts |
| 08:30–09:10 | agent_trader PLAN: draft order plan (Telegram) |
| 09:10 | 🚨 Cloud Function alert if the VM is not running |
| 09:45–10:30 | agent_trader EXECUTE: re-check, risk gatekeeper, orders (paper via Analyzer, or shadow) |
| 15:31 | 📊 Summary: trades, P&L, positions, holdings, funds, and the nse_data health line |
| 16:00–17:00 | agent_trader CLOSE: fills, NAV, drawdown, MACHINE STATE (Telegram report) |
| 17:30 | 🔴 VM stopping (SQLite backups are taken first) |
| 17:40 | ✅ VM stopped successfully (Fridays: plus the 💸 weekly billing message) |

Set `confirm_success_messages = false` to get alerts only.

## Telegram commands

| Command | What it does |
|---|---|
| `/start` | Starts the VM on **trading days 08:00–15:30** only |
| `/start force` | Maintenance start at any time (asks for confirmation first). Auto-stops after 2 h, maximum 6 h. If started before 08:00 on a trading day, the normal day takes over at 08:00 |
| `/stop` | Stops the VM. If orders are open, it first offers **[Cancel stop] [Cancel orders & stop] [Stop anyway]** |
| `/autostop 14:25` | One-time auto-stop, allowed between 09:15 and 15:30 |
| `/status` | VM state, auto-stops, and OpenAlgo / Kite / open orders |

### Why the Kite login stays manual

Automating the Kite Connect login goes against Zerodha's and the exchange's rules: SEBI's
retail-algo framework expects a daily login with 2FA. Automating it would also mean keeping
your password and TOTP secret on the server.

## Cost (approximate, asia-south1, before GST)

| Item | Cost |
|---|---|
| e2-medium, ~9.5 h × 22 days | ~$7 |
| Static IP, 24×7 | ~$3.7 |
| 30 GB pd-standard + snapshots | ~$1.7 |
| **Total** | **≈ $12.5/month + 18% GST ≈ ₹1,250** |

The functions, Scheduler, Pub/Sub, Secret Manager and the bucket fit within the free tiers.
The Kite Connect subscription and Vertex AI (Claude) usage are billed separately.

## Files

```
main.tf               core infra (VM, IP, schedule, snapshots, metadata)
monitoring.tf         secrets, budget, functions, scheduler
storage.tf            watchlist bucket + Vertex AI access
variables.tf          inputs           outputs.tf   IP, commands, next steps
terraform.tfvars.example
scripts/startup.sh              every boot: ops files, holiday check, timers, nse_data env, "VM up"
scripts/shutdown.sh             SQLite backups, "VM stopping"
scripts/oa_ops.py               Telegram, daily summary, agent, nse-data-env, deploy-key (stdlib only)
scripts/install-openalgo.sh     OpenAlgo install (run once over SSH)
scripts/install-trade-sniper.sh nse_data + agent_trader install/update (run over SSH)
function/*.py                   morning/evening check, Telegram bot, shared rules
tests/test_rules.py             python -m unittest discover -s tests
```

## Prerequisites (on your PC)

1. Terraform ≥ 1.5: `winget install Hashicorp.Terraform`.
2. gcloud CLI. In PowerShell use `gcloud.cmd`, because script execution is disabled.
3. Log in with `gcloud.cmd auth login` and `gcloud.cmd auth application-default login`.
4. GCP project **`trade-sniper`** with billing linked. You need Owner on it, plus *Billing Account Costs Manager* for the budget (otherwise set `billing_enabled = false`).
5. A Telegram bot (from @BotFather) and your chat ID.
6. A **private GitHub repo** containing this `trade_sniper/` folder.

## Deploy

```powershell
cd trade_sniper\infra
copy terraform.tfvars.example terraform.tfvars   # edit: chat id, billing account, holidays, repo
terraform init
terraform fmt -check
terraform validate
terraform plan -out tf.plan
terraform apply tf.plan
terraform output
```

> **Bucket name already taken?** GCS names are global. Set
> `watchlist_bucket_name = "trade-sniper-watchlist-<project number>"` and apply again.
> First apply: if a resource fails with "API not enabled", wait 1–2 min and re-apply.

## After apply

1. **Telegram token → Secret Manager:**
   ```powershell
   'YOUR_BOT_TOKEN' | gcloud.cmd secrets versions add trade-sniper-telegram-bot-token --project trade-sniper --data-file=-
   ```
2. **Install OpenAlgo:**
   ```powershell
   gcloud.cmd compute ssh trade-sniper-vm --zone asia-south1-a --tunnel-through-iap
   sudo tail -n 50 /var/log/openalgo-startup.log    # first-boot prep finished?
   sudo /opt/openalgo-ops/install-openalgo.sh
   sudo /opt/openalgo-ops/oa_ops.py test            # Telegram test
   ```
3. **Open the tunnel** (keep the window open), then browse to <http://127.0.0.1:5000>. Create the admin account and **enable TOTP**.
   ```powershell
   gcloud.cmd compute ssh trade-sniper-vm --zone asia-south1-a --tunnel-through-iap -- -N -L 5000:127.0.0.1:5000
   ```
4. **Kite developer console:**
   - Redirect URL: `http://127.0.0.1:5000/zerodha/callback`
   - Static IP: the value of `terraform output static_ip`
5. **In OpenAlgo:** Broker Configuration → Zerodha → enter the API key and secret, then *Login with Zerodha*.
6. **OpenAlgo API key → Secret Manager:**
   ```powershell
   'YOUR_OPENALGO_API_KEY' | gcloud.cmd secrets versions add trade-sniper-openalgo-api-key --project trade-sniper --data-file=-
   ```
7. **trade_sniper code (nse_data):**
   ```powershell
   ssh-keygen -t ed25519 -N '""' -C trade-sniper-vm -f trade_sniper_deploy_key
   # GitHub repo > Settings > Deploy keys > Add: paste trade_sniper_deploy_key.pub, read-only
   gcloud.cmd secrets versions add trade-sniper-github-deploy-key --project trade-sniper --data-file=trade_sniper_deploy_key
   Remove-Item trade_sniper_deploy_key        # the private key now lives only in Secret Manager
   # tfvars: trade_sniper_repo = "git@github.com:<you>/trade_sniper.git"  ->  terraform apply
   ```
   Then on the VM:
   ```bash
   sudo /opt/openalgo-ops/install-trade-sniper.sh
   ND=/opt/trade_sniper/nse_data
   sudo -u nse_data env PYTHONPATH=$ND $ND/.venv/bin/python -m pipeline.cli --config /etc/trade-sniper/nse_data.yaml refdata --dry-run
   ```
   The dry run shows whether NSE answers from the GCP IP (see *NSE from GCP* below).
   agent_trader starts in shadow mode with CONTROL=PAUSED:
   ```bash
   sudo agent-trader status
   sudo agent-trader deposit 100000 --note "initial capital"    # applied at the next CLOSE
   sudo agent-trader resume --yes                               # plans run; ORDERS_ENABLED=false -> nothing sent
   ```
8. **Telegram webhook** (once): `terraform output -raw telegram_webhook_command`, then run the command it prints.
9. **Claude** (needed only from Phase 8 on): Console → Vertex AI → Model Garden → Claude → Enable.
10. **Analyzer mode:** start OpenAlgo in Analyzer (sandbox) mode for the paper-trading phase.

## Watchlist upload

```powershell
gcloud.cmd storage cp watchlist_2026-11-23.csv gs://trade-sniper-watchlist/inbox/
```

The file format is in [`../docs/WATCHLIST_SPEC.md`](../docs/WATCHLIST_SPEC.md). agent_trader picks the file
up, validates it, and moves it to `accepted/YYYY/` or to `rejected/` (with an `.errors.txt`).

## NSE from GCP (check after the first install)

All 10 reference datasets were fetched and parsed live on 2026-11-22 from an Indian
residential IP. The 5 **archive** files (bhavcopy, 52-week, bands, EQUITY_L, suspended) are
plain downloads and are expected to work from GCP. The 5 **www.nseindia.com/api** sources
(ASM, GSM, ESM, corporate actions, board meetings) are often blocked from data-centre IPs.

If they fail on the VM:

- **What happens:** the snapshot is incomplete, and agent_trader makes no new buys that day.
  Exits still run. This is the intended fail-closed behaviour.
- **Workaround:** save the file manually as
  `/var/lib/nse_data/refdata/manual/<dataset>_<YYYY-MM-DD>.json` and run
  `sudo systemctl start nse-data-refdata.service`.
- **Longer term:** add a second source, for example a small fetcher on a home machine that
  uploads to the bucket.

## Changing things

- **Holidays, times, repo, ref:** edit `terraform.tfvars`, run `terraform apply`, then reboot (or wait for the next boot).
  `nse_holidays` is also written to nse_data's `/etc/trade-sniper/holidays.csv`.
- **nse_data code update:** push to GitHub, then on the VM run `sudo /opt/openalgo-ops/install-trade-sniper.sh` again (safe to re-run).
- **nse_data settings:** `/etc/trade-sniper/nse_data.yaml`. A re-install keeps your edits.
- **A changed install script without a reboot:** after `terraform apply`, run
  ```bash
  curl -fsS -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/attributes/oa-install-ts-sh | sudo tee /opt/openalgo-ops/install-trade-sniper.sh >/dev/null
  ```
- **Upgrading OpenAlgo:** change `openalgo_ref`, then follow OpenAlgo's upgrade guide in `/opt/openalgo`. Back up `.env` and `db/` first.

## Troubleshooting

| Symptom | Check |
|---|---|
| No "VM up" message | `sudo cat /var/log/openalgo-startup.log`; `sudo /opt/openalgo-ops/oa_ops.py test` |
| VM never starts on schedule | IAM `compute.instanceAdmin.v1` for `service-<num>@compute-system...`; schedule attached |
| OpenAlgo not running | `sudo journalctl -u openalgo -n 100` |
| Tunnel opens but the page doesn't load | On the VM: `curl -sI http://127.0.0.1:5000/`. On the PC: use `gcloud.cmd`, keep the window open, browse `127.0.0.1` |
| Kite rejects orders (IP) | The Kite app's static IP must equal `terraform output static_ip` |
| `install-trade-sniper.sh`: deploy key secret empty | Step 7 above; `gcloud.cmd secrets versions list trade-sniper-github-deploy-key` |
| `git clone` permission denied | The deploy key was added to the wrong repo, or `trade_sniper_repo` is wrong |
| Reference snapshot incomplete | `sudo journalctl -u nse-data-refdata -n 100`; status with `... pipeline.cli --config /etc/trade-sniper/nse_data.yaml refdata-status` |
| No nse_data Telegram alerts | `sudo cat /run/trade-sniper/nse_data.env` (rewritten each boot); `sudo /opt/openalgo-ops/oa_ops.py nse-data-env` |
| nse_data timers not running | `systemctl list-timers 'nse-data-*'` |
| No 17:40 message | `gcloud scheduler jobs run trade-sniper-evening-check --location asia-south1` |
| Stop message says "manual" at 17:30 | `schedule_stop_time` must match `schedule_stop_cron` |
| Bot doesn't answer | Run `telegram_webhook_command` again; Cloud Run → `trade-sniper-bot` → Logs |
| `terraform apply` fails on `bot_public` (allUsers) | An org policy blocks public Cloud Run. Use a personal project |

## Security notes

- **Network:** no inbound ports except SSH via IAP. OpenAlgo, WebSocket and ZeroMQ bind to 127.0.0.1.
- **Secrets:** stored only in Secret Manager. Nothing secret is in tfvars, Terraform state or VM metadata.
  - The nse_data Telegram token is written to `/run` (tmpfs, `root:nse_data 0640`) at each boot.
  - The deploy key is written to `/root/.ssh` (0600). It is read-only on GitHub.
- **Separation:**
  - OpenAlgo, nse_data and agent_trader run as separate system users, with systemd `ProtectSystem=strict` (nse_data and agent_trader) and memory caps.
  - The code in `/opt/trade_sniper` is root-owned and read-only for the service users.
  - agent_trader is in the `nse_data` group, so it can read the reference snapshots.
- **IAM scope:** the VM's service account can read and write only the watchlist bucket, read its three secrets, start and stop only this VM, and call Vertex AI.
- **Encryption keys:** `/opt/openalgo/.env` holds OpenAlgo's encryption keys. It is in the daily snapshot; keep a private offline copy too.

## Removing everything

1. Set `deletion_protection = false` in tfvars, then run `terraform apply`.
2. Remove `prevent_destroy = true` from `google_compute_address.static`. The watchlist bucket has `force_destroy = false`, so empty it first.
3. Run `terraform destroy`. Snapshots are kept (`KEEP_AUTO_SNAPSHOTS`).
