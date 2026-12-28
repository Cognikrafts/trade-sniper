# The CPR list on the VM

`cpr_markov_rl_pipeline` runs on the paper-trading VM every trading morning, **after** `watchlist_pipeline`, and
sends its weekly swing list to Telegram. **Paper trading only:** these rules lost money after costs in testing.

| Time | What |
|---|---|
| 07:00 | `stack-pipeline`: the watchlist, unchanged |
| 07:10 | `stack-cpr` starts and waits for the watchlist to finish (usually 07:33-07:40). It never runs next to a watchlist run. When there is none by 08:15 (or an hour after CPR started, if later), it goes ahead without it |
| then a few minutes | reads its data from the bucket, downloads what is missing, makes the list, saves back what changed |

Nothing waits for this job. If it fails, you get one Telegram message; the watchlist's plan and the paper trading go on.
It is kept apart from the rest of the VM:
- its own compose file (`docker-compose.cpr.yml`) and network: it cannot stop the stack from starting, or reach Postgres,
  tradelog or OpenAlgo; its own folder on the disk (`/srv/data/cpr`) and in the bucket (`cpr/`)
- at most 3.5 GB of memory, lowest CPU priority, and first to be stopped when the VM runs out of memory
- stopped after 45 minutes; not started when a disk is 85% full
- a failing CPR test in GitHub Actions does not hold back a release

## Where the data is

Bucket `trade-sniper-watchlist-data`:

| Folder | Who writes | What |
|---|---|---|
| `market_data/` | the watchlist | CPR only reads it: bhavcopies, holiday lists, FII/DII, news |
| `cpr/state/` | the VM | CPR's market data, the study's regime table, the lists (`recommendations/`), the paper log |
| `cpr/inbox/` | your PC | copies of what a cloud machine may be refused |

Prices and the panel are not in the bucket. The VM's disk keeps them, and a new disk rebuilds them from the bhavcopies.

**NSE.** www.nseindia.com answers HTTP 403 to Google Cloud, so the VM uses NSE's archive site instead. Index and VIX
values there were identical on all 70 days compared. Results meetings come from the evening bulletin, which misses
what is announced after it: on five Mondays of Oct-Nov 2026 it had 502 of the 550 meetings the website knew. The PC upload
(step 4) closes that gap.

## Set it up (once, in this order)

**1. Upload the starting data** (about 70 MB). From `cpr_markov_rl_pipeline`:
```powershell
..\.venv\Scripts\python.exe steps\cloud.py seed
```

**2. Publish the code.** Merge the branch to `master`; the Deploy workflow uploads the release, now with a fourth bundle.

**3. Update the VM's startup script.** It has to learn about the new bundle and timer:
```powershell
cd C:\Users\m10ar\Documents\trade-sniper\deploy\terraform
```
```powershell
terraform plan
```
The plan should show **one change, in place, on the VM** (`metadata`). If it wants to replace or destroy anything, stop.
```powershell
terraform apply
```
The VM uses both at its next boot.

**4. Upload from your PC every day** (recommended): weekdays at 20:15 and 07:00.
```powershell
powershell -ExecutionPolicy Bypass -File deploy\pc\register-daily-data.ps1
```

## Try it before a trading day

With the VM up (GET_STARTED.md part E keeps it on at a weekend), on the VM:
```bash
sudo systemctl start --no-block stack-cpr && sudo journalctl -u stack-cpr -f
```
The first run also downloads 1 GB of bhavcopies and builds the image. Look at the `ok` / `FAILED` lines: they show which
sites answer the VM. moneycontrol, investing.com, US Treasury, RBI and the Fed have not been tried from a cloud machine yet.
A site that refuses is covered by the PC upload.

## Everyday

| To | Do |
|---|---|
| read the full list | `gcloud storage cat gs://trade-sniper-watchlist-data/cpr/state/recommendations/cpr_latest.md` |
| see why it was not made | `sudo journalctl -u stack-cpr -n 100`, then `cpr/state/daily/status.md` in the bucket |
| make it again | `sudo rm -f /srv/data/cpr/done_*` and `sudo systemctl start --no-block stack-cpr` (a list is frozen after 09:15 of its first day) |
| see what the bucket holds | `..\.venv\Scripts\python.exe steps\cloud.py show` |
| switch it off | on the VM: `sudo systemctl disable --now stack-cpr.timer` until the next boot. For good: remove `deploy/vm/systemd/stack-cpr.*` and merge |
| run it on the PC | `..\.venv\Scripts\python.exe steps\morning_run.py`: everything stays local |
