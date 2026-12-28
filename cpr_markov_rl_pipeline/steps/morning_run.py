"""
The CPR morning run in one command: wait for the watchlist, refresh the data, make the CPR recommendation list.

On the VM (CPR_STORAGE_MODE=gcs, see steps/cloud.py) it first reads this pipeline's data from the bucket and at the end
writes back what changed; deploy/vm/scripts/run-cpr.sh does the waiting there. On the PC everything stays local.

    1. wait until the watchlist's own run for the last session has finished (its pipeline_run.json, read only, from the
       local folder or the bucket). After `wait_until` (config/recommend.yaml) it goes on without it: whatever the
       watchlist has not saved is then downloaded by step 2.
    2. steps/daily_update.py
    3. python -m cprml.recommend. If the data is NOT READY no new list is made, and the output says why.

Nothing of watchlist_pipeline is run or changed, except that a bhavcopy missing from the shared folder is added to it
(as steps/daily_update.py does).

    python steps/morning_run.py              # on a trading morning, from about 07:40
    python steps/morning_run.py --no-wait    # do not wait for the watchlist

Output: data/recommendations/cpr_latest.md and .xlsx, run.json (timings). Exit 0 = list ready, 1 = not made.
Schedule: deploy/vm/systemd/stack-cpr.timer (VM)
"""
import argparse
import json
import logging
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "steps"))
import daily_update as U  # noqa: E402
from cloud import Cloud  # noqa: E402
from watchlist_reuse import Watchlist  # noqa: E402


def finished(run: dict, today: date) -> str:
    """The result of a pipeline_run.json that ended today, else ''. (Its day folder is the session it worked on.)"""
    return str(run.get("result") or "") if str(run.get("finished_at") or "")[:10] == today.isoformat() else ""


def read_run(wl: Watchlist, day: date, tmp: Path) -> list[dict]:
    """The watchlist's run record for `day`, local and in the bucket. Always asked again: it changes while it runs."""
    rel = f"{day}/pipeline_run.json"
    files = [wl.local / rel] + ([tmp] if wl._remote(rel, tmp) else [])
    return [json.loads(f.read_text(encoding="utf-8")) for f in files if f.exists()]


def wait_for_watchlist(wl: Watchlist, day: date, until: datetime, poll: float, tmp: Path, clock=None, sleep=time.sleep) -> str:
    clock = clock or (lambda: datetime.now(U.IST))
    while True:
        got = [x for x in (finished(r, clock().date()) for r in read_run(wl, day, tmp)) if x]
        if got:
            return f"watchlist finished ({got[0]})"
        if wl.error:
            return f"went on without the watchlist: its bucket cannot be reached ({wl.error})"
        if clock() >= until:
            return f"went on without the watchlist: not finished by {until:%H:%M}"
        sleep(poll)


def main() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Wait for the watchlist, refresh the data, make the CPR list")
    ap.add_argument("--no-wait", action="store_true", help="do not wait for the watchlist's run")
    args = ap.parse_args()
    cfg = yaml.safe_load((HERE / "config/daily.yaml").read_text(encoding="utf-8"))
    rc = yaml.safe_load((HERE / "config/recommend.yaml").read_text(encoding="utf-8"))
    store, t0 = Cloud(cfg), time.time()
    if store.on:
        print(f"[bucket] read: {store.pull(datetime.now(U.IST).date())} in {time.time() - t0:.0f}s", flush=True)
    try:
        return make_list(args, cfg, rc)
    finally:
        if store.on:
            t0 = time.time()
            print(f"[bucket] {store.push()} file(s) saved in {time.time() - t0:.0f}s", flush=True)


def make_list(args, cfg: dict, rc: dict) -> int:
    out = HERE / rc["out_dir"]
    out.mkdir(parents=True, exist_ok=True)
    md = (HERE / cfg["market_data"]).resolve()
    cal = U.TradingCalendar(md / "reference" / "holidays")
    start = datetime.now(U.IST)
    t, wait = {}, "not waited for"
    U.keep_awake(True)
    try:
        t0 = time.time()
        if not args.no_wait and cal.is_trading_day(start.date())[0]:
            until = datetime.combine(start.date(), datetime.strptime(rc["wait_until"], "%H:%M").time(), U.IST)
            wl = Watchlist(md, HERE / "data/watchlist", cfg.get("watchlist_bucket"))
            wait = wait_for_watchlist(wl, cal.previous_trading_day(start.date()), until, rc["wait_poll_s"],
                                      out / "watchlist_run.json")
        print(f"[1/3] {wait}", flush=True)
        t["wait_s"] = round(time.time() - t0)
        print("[2/3] refreshing the data", flush=True)
        t0 = time.time()
        code = subprocess.run([sys.executable, "steps/daily_update.py"], cwd=HERE).returncode
        t["data_s"] = round(time.time() - t0)
        problem = []
        if code == 2:
            problem = ["another daily update is still running"]
        elif code != 0:
            st = json.loads((HERE / cfg["status_dir"] / "status.json").read_text(encoding="utf-8"))
            bad = [r["name"] for r in st["checks"] if r["required"] and r["state"] not in ("ok", "one day late")]
            problem = ["data not ready: " + (", ".join(bad) or "the update failed, see data/daily/logs")]
        print("[3/3] making the CPR list", flush=True)
        t0 = time.time()
        code = subprocess.run([sys.executable, "-m", "cprml.recommend", *(["--problem", problem[0]] if problem else [])],
                              cwd=HERE).returncode
        t["list_s"] = round(time.time() - t0)
    finally:
        U.keep_awake(False)
    end = datetime.now(U.IST)
    (out / "run.json").write_text(json.dumps({
        "started_at": start.isoformat(timespec="seconds"), "finished_at": end.isoformat(timespec="seconds"),
        "watchlist": wait, "problem": problem[0] if problem else None, "ok": code == 0, **t}, indent=2), encoding="utf-8")
    print(f"Finished {end:%H:%M:%S}: wait {t['wait_s']}s, data {t['data_s']}s, list {t['list_s']}s", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
