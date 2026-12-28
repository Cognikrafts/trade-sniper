"""
Daily data refresh: one command that brings every input of the pipeline up to date and says whether it is READY.
Meant for the morning of a trading day (07:45 IST: US markets have closed, NSE's evening files
are out and the watchlist's own 07:00 run has finished).

What runs. Each input is compared with the day it must reach; one that is already there is skipped:
    1. from watchlist_pipeline (steps/watchlist_reuse.py): bhavcopy, FII/DII when it has the day, news
    2. downloaded here, because the watchlist does not have it in a usable form (sources in parallel, each source's
       own steps one after another so no site gets two at once):
         NIFTY / sector indices, India VIX, results meetings and corporate actions (NSE's archive files, and on the PC
         its website: the website refuses cloud machines) | world indices (moneycontrol) | Brent, USD/INR, dollar, GIFT Nifty (investing.com) | US yields, RBI / Fed / Budget dates
         and bhavcopy or FII/DII for the days the watchlist lacks
    3. symbol changes, price adjustment and the cached panel, when there is a new session; the Nifty 500 list weekly
       and when an announced change takes effect
    4. freshness check of every file against the last NSE session -> status.json / status.md
A failed step is tried once more; its old file stays in place.

Usage (from the cpr_markov_rl_pipeline folder):
    python steps/daily_update.py                 # refresh, then check
    python steps/daily_update.py --check-only    # only the freshness check
    python steps/daily_update.py --force         # download everything again and rebuild prices

Exit code: 0 = READY, 1 = NOT READY (a required input is behind), 2 = another run is in progress.
Outputs (root = data/daily): status.json, status.md, logs/<date>/<step>.log. steps/morning_run.py runs
this and then makes the CPR list (on the VM: deploy/vm/scripts/run-cpr.sh). On the PC, deploy/pc/cpr-data-upload.ps1 runs
it and uploads what the VM may not get itself.
"""
import argparse
import ctypes
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yaml

HERE = Path(__file__).resolve().parents[1]
WATCHLIST = HERE.parent / "watchlist_pipeline"
IST = ZoneInfo("Asia/Kolkata")
sys.path.insert(0, str(WATCHLIST / "pipeline"))
from trading_calendar import TradingCalendar  # noqa: E402

sys.path.insert(0, str(HERE / "steps"))
from net import browser_allowed  # noqa: E402
from nse_archive import site_day  # noqa: E402
from watchlist_reuse import Watchlist  # noqa: E402


# =============================================================== which day the data must reach
def last_session(cal: TradingCalendar, now: datetime, ready_hour: int) -> date:
    """The newest NSE session whose files should be out: today's from ready_hour on, else the one before."""
    today = now.date()
    return today if now.hour >= ready_hour and cal.is_trading_day(today)[0] else cal.previous_trading_day(today)


def last_weekday_before(d: date) -> date:
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def last_date(f: Path) -> date | None:
    if not f.exists():
        return None
    if f.suffix == ".json":
        return date.fromisoformat(json.loads(f.read_text(encoding="utf-8"))["last"])
    d = pd.read_csv(f, usecols=["date"])["date"].dropna()
    return date.fromisoformat(str(d.max())[:10]) if len(d) else None


def corporate_day(folder: Path) -> date | None:
    """The last day whose announcements are here: from the website copy or from the bulletins that continue it."""
    st = folder / "archive_state.json"
    days = [site_day(folder / "results_meetings.csv"),
            date.fromisoformat(json.loads(st.read_text())["last"]) if st.exists() else None]
    return max([d for d in days if d], default=None)


def check_one(name: str, spec: dict, nse_day: date, now: datetime, root: Path = HERE) -> dict:
    f = root / spec["file"]
    out = {"name": name, "required": bool(spec["required"]), "last": None, "expected": None, "state": "ok"}
    if not f.exists():
        return {**out, "state": "missing"}
    if "max_age_days" in spec:
        made = datetime.fromtimestamp(f.stat().st_mtime, IST)
        out.update(last=made.date().isoformat(), expected=f"rebuilt within {spec['max_age_days']} day(s)")
        if now - made > timedelta(days=spec["max_age_days"]):
            out["state"] = "stale"
        return out
    got = corporate_day(f.parent) if name == "corporate" else last_date(f)
    want = nse_day if spec["day"] == "nse" else last_weekday_before(now.date())
    out.update(last=got.isoformat() if got else None, expected=want.isoformat())
    if got is None or got < want:
        late_ok = spec["day"] == "world" and got is not None and got >= last_weekday_before(want)
        out["state"] = "one day late" if late_ok else "stale"
    return out


def check_all(cfg: dict, nse_day: date, now: datetime) -> tuple[bool, list[dict]]:
    rows = [check_one(k, v, nse_day, now) for k, v in cfg["checks"].items()]
    return all(r["state"] in ("ok", "one day late") for r in rows if r["required"]), rows


def members_due(universe: Path, now: datetime, max_age: int) -> bool:
    """The Nifty 500 list is old, or a change announced earlier has taken effect since it was built."""
    f, ch = universe / "members_nifty500.csv", universe / "changes_nifty500.csv"
    if not f.exists() or not ch.exists():
        return True
    made = datetime.fromtimestamp(f.stat().st_mtime, IST)
    if now - made > timedelta(days=max_age):
        return True
    eff = pd.read_csv(ch, usecols=["effective_date"])["effective_date"].astype(str)
    return bool(((eff > made.date().isoformat()) & (eff <= now.date().isoformat())).any())


# =============================================================== running the steps
class Runner:
    def __init__(self, cfg: dict, logs: Path):
        self.cfg, self.logs, self.results = cfg, logs, []
        logs.mkdir(parents=True, exist_ok=True)
        self.env = {**os.environ, "PYTHONUTF8": "1"}
        git = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "mingw64" / "bin"
        if git.exists():                                  # pdftotext, for the index announcements
            self.env["PATH"] = self.env.get("PATH", "") + os.pathsep + str(git)

    def step(self, name: str, args: list, browser=False, minutes=15, cwd: Path = HERE) -> bool:
        t0, ok = time.time(), False
        for attempt in (1, 2):
            if attempt == 2:
                time.sleep(self.cfg["retry_wait_s"])
            extra = ["--headless"] if browser and self.cfg["headless"] and attempt == 1 else []
            with open(self.logs / f"{name}.log", "a", encoding="utf-8") as fh:
                fh.write(f"\n##### {datetime.now():%Y-%m-%d %H:%M:%S} try {attempt}: {' '.join(map(str, args + extra))}\n")
                fh.flush()
                try:
                    rc = subprocess.run([sys.executable, *map(str, args), *extra], cwd=cwd, env=self.env, stdout=fh,
                                        stderr=subprocess.STDOUT, timeout=minutes * 60).returncode
                except subprocess.TimeoutExpired:
                    rc = f"stopped after {minutes} min"
            ok = rc == 0
            if ok:
                break
            print(f"  {name}: try {attempt} failed ({rc})", flush=True)
        secs = round(time.time() - t0)
        self.results.append({"step": name, "ok": ok, "seconds": secs})
        print(f"  {name}: {'ok' if ok else 'FAILED'} in {secs}s", flush=True)
        return ok

    def lanes(self, *lanes):
        """Run each lane (a list of step() arguments, or a function) at the same time; a lane's steps run in order."""
        if not lanes:
            return
        with ThreadPoolExecutor(len(lanes)) as ex:
            for job in [ex.submit(lambda ln: ln() if callable(ln) else [self.step(**s) for s in ln], lane) for lane in lanes]:
                job.result()


# =============================================================== what is missing, and where to get it
def missing_sessions(cal: TradingCalendar, last: date | None, upto: date) -> list[date]:
    """NSE sessions after `last`, up to and including `upto`."""
    d, out = (last or upto - timedelta(days=1)) + timedelta(days=1), []
    while d <= upto:
        if cal.is_trading_day(d)[0]:
            out.append(d)
        d += timedelta(days=1)
    return out


def add_fii_rows(f: Path, new: pd.DataFrame, cal: TradingCalendar):
    """Add the watchlist's days to fii_dii_daily.csv; like the rest of the file, usable from the next session."""
    old = pd.read_csv(f)
    new = new.assign(available_ist=new["date"] + " 19:00", source="nse_watchlist", first_india_session=[
        next_session(cal, date.fromisoformat(d)).isoformat() for d in new["date"]])
    df = pd.concat([old, new[old.columns]], ignore_index=True).drop_duplicates("date", keep="last").sort_values("date")
    tmp = f.with_suffix(".tmp")
    df.to_csv(tmp, index=False)
    tmp.replace(f)


def next_session(cal: TradingCalendar, d: date) -> date:
    d += timedelta(days=1)
    while not cal.is_trading_day(d)[0]:
        d += timedelta(days=1)
    return d


def bhav_days(folder: Path) -> list[date]:
    return sorted(datetime.strptime(f.stem[-8:], "%Y%m%d").date() for f in folder.glob("BhavCopy_NSE_CM_*.csv"))


def refresh(cfg: dict, args, now: datetime, r: Runner, cal: TradingCalendar, plan: list):
    md = (HERE / cfg["market_data"]).resolve()
    mc = HERE / "data/market_context"
    nse_day, world_day = last_session(cal, now, cfg["nse_ready_hour"]), last_weekday_before(now.date())
    s, web = "steps/", browser_allowed()

    def note(what, how, why):
        plan.append({"input": what, "how": how, "why": why})
        print(f"  {what:14} {how:10} {why}", flush=True)

    def behind(names, day) -> list:
        """Which of these checks end before `day`."""
        return [n for n in names if args.force or (last_date(HERE / cfg["checks"][n]["file"]) or date.min) < day]

    def older(f: Path, hours: float) -> bool:
        return args.force or not f.exists() or time.time() - f.stat().st_mtime > hours * 3600

    # ---- 1. from the watchlist
    wl = Watchlist(md, HERE / "data/watchlist", cfg.get("watchlist_bucket"))
    bdir = md / "bhavcopy" / "nse"
    gap = missing_sessions(cal, bhav_days(bdir)[-1], nse_day)
    got = wl.bhavcopy(gap)
    web_bhav = [d for d in gap if d not in got]
    if not web_bhav:
        note("bhavcopy", "watchlist", f"{len(got)} day(s) from its bucket" if got else f"shared folder has {nse_day}")

    fii_f = HERE / cfg["checks"]["fii_dii"]["file"]
    gap = missing_sessions(cal, last_date(fii_f), nse_day)
    rows = wl.fii_dii(gap) if gap else pd.DataFrame()
    web_fii = args.force or len(rows) < len(gap)
    if not web_fii:
        if gap:
            add_fii_rows(fii_f, rows, cal)
        note("fii_dii", "watchlist" if gap else "skipped", f"{len(gap)} day(s)" if gap else f"has {nse_day}")

    n = wl.news(mc / "news" / "news_articles.csv", now.date())
    note("news", "watchlist", f"{len(n['days_added'])} new day(s), {n['articles']} articles in all")
    if wl.error:
        note("(bucket)", "unreachable", wl.error)

    # ---- 2. the rest, only where something is missing
    mcl, inv, gov, arch = [], [], [], []
    if web_bhav:
        note("bhavcopy", "download", f"watchlist lacks {web_bhav[0]} .. {web_bhav[-1]}")
        arch.append(dict(name="bhavcopy", cwd=md.parent, args=[
            WATCHLIST / "steps" / "bhavcopy_downloader.py", "--sources", "nse", "--from", web_bhav[0], "--to",
            web_bhav[-1], "--include-weekends"]))
    ix_gap = missing_sessions(cal, min(last_date(HERE / cfg["checks"][n]["file"]) for n in ("nifty_50", "india_vix")),
                              nse_day)
    corp = mc / "corporate"
    st = corp / "archive_state.json"
    since = date.fromisoformat(json.loads(st.read_text())["last"]) if st.exists() else (
        site_day(corp / "results_meetings.csv") or nse_day) - timedelta(days=5)
    bulletins = missing_sessions(cal, max(since, nse_day - timedelta(days=60)), nse_day)
    site = web and older(corp / "results_meetings.csv", 12)
    if ix_gap:
        note("indices, VIX", "download", f"{len(ix_gap)} day(s); not in the watchlist (no open / high / low)")
    else:
        note("indices, VIX", "skipped", f"has {nse_day}")
    if site or bulletins:
        note("corporate", "download", " and ".join(["NSE's website"] * site + [f"{len(bulletins)} evening bulletin(s)"] * bool(
            bulletins)) + "; the watchlist has only a few days' meetings")
    else:
        note("corporate", "skipped", f"has {nse_day}")

    def nse():
        if ix_gap and not r.step("indices", [s + "nse_archive.py", "indices", "--days", *ix_gap]) and web:
            r.step("indices_site", [s + "nse_index_history.py", "--update"], browser=True)
            r.step("india_vix_site", [s + "nse_index_history.py", "--update", "--config", "config/vix_history.yaml"],
                   browser=True)
        if bulletins:
            r.step("bulletins", [s + "nse_archive.py", "corporate", "--days", *bulletins])
        if site:
            r.step("corporate", [s + "nse_corporate_history.py"], browser=True)

    if behind(["sp500", "nasdaq"], world_day):
        note("world_indices", "download", "the watchlist's prices are not final closes")
        # 11 years: this file and the US yields are rebuilt from today back, and 10 would cut the study's first year
        mcl.append(dict(name="world_indices", args=[s + "global_index_history.py", "--years", "11"], browser=True))
    else:
        note("world_indices", "skipped", f"has {world_day}")
    if web_fii:
        note("fii_dii", "download", f"watchlist has {len(rows)} of {len(gap)} missing day(s)")
        mcl.append(dict(name="fii_dii", args=[s + "moneycontrol_fii_dii.py"]))
    keys = {"brent": "brent", "usd_inr": "usd_inr", "gift_nifty": "gift_nifty", "dollar_index": "dxy"}
    late = [keys[k] for k in behind(keys, world_day)]
    if late:
        note("investing", "download", "not in the watchlist: " + ", ".join(late))
        inv.append(dict(name="investing", args=[s + "investing_history.py", "--only", *late, "india_10y"]))
    else:
        note("investing", "skipped", f"has {world_day}")
    if behind(["us_10y"], world_day):
        note("us_yields", "download", "not in the watchlist")
        gov.append(dict(name="us_yields", args=[s + "us_treasury_yields.py", "--years", "11"]))
    else:
        note("us_yields", "skipped", f"has {world_day}")
    if older(mc / "macro_events" / "macro_events.csv", 24 * cfg["events_max_age_days"]):
        note("events", "download", "not in the watchlist")
        gov.append(dict(name="macro_events", args=[s + "macro_events.py"]))
    else:
        note("events", "skipped", f"refreshed every {cfg['events_max_age_days']} days")
    r.lanes(nse, *[x for x in (arch, mcl, inv, gov) if x])

    # ---- 3. what is built from them
    have = last_date(HERE / cfg["checks"]["prices"]["file"])
    new = args.force or have is None or have < bhav_days(bdir)[-1]
    if new:
        r.step("symbols", [s + "nse_symbols.py"])
    if not web:
        if new:                                                     # NSE's current list, no browser needed
            r.step("nifty500_list", [s + "nse_archive.py", "members"])
    elif args.force or members_due(mc / "universe", now, cfg["members_max_age_days"]):
        r.step("nifty500_list", [s + "nifty_universe.py", "--only", "nifty500", "--no-archive"], minutes=30)
    if not new:
        note("prices", "skipped", f"adjusted up to {have}, no new session")
    elif r.step("prices", [s + "price_adjust.py"], minutes=30):
        r.step("panel", ["-c", "from cprml import config, data; data.panel(config.load())"])


def write_status(root: Path, ready: bool, rows: list, steps: list, nse_day: date, now: datetime, notes: list,
                 plan: list):
    st = {"ready": ready, "checked_at": now.isoformat(timespec="seconds"), "nse_session": nse_day.isoformat(),
          "checks": rows, "plan": plan, "steps": steps, "notes": notes}
    (root / "status.json").write_text(json.dumps(st, indent=2), encoding="utf-8")
    md = [f"# Data {'READY' if ready else 'NOT READY'}", "",
          f"Checked {now:%d-%b-%Y %H:%M} IST. Last NSE session: {nse_day:%a %d-%b-%Y}.", "",
          "| input | last | expected | state | required |", "|---|---|---|---|---|"]
    md += [f"| {r['name']} | {r['last'] or '-'} | {r['expected'] or '-'} | {r['state']} | "
           f"{'yes' if r['required'] else 'no'} |" for r in rows]
    if plan:
        md += ["", "| data | where from | why |", "|---|---|---|"]
        md += [f"| {p['input']} | {p['how']} | {p['why']} |" for p in plan]
    bad = [s["step"] for s in steps if not s["ok"]]
    md += [""] + ([f"Failed steps: {', '.join(bad)} (see logs/)."] if bad else []) + notes
    (root / "status.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))


def keep_awake(on: bool):
    """Ask Windows not to sleep while the run is going (an idle laptop slept through half of the first run)."""
    if sys.platform == "win32":
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))


def take_lock(f: Path) -> bool:
    if f.exists() and time.time() - f.stat().st_mtime > 3 * 3600:       # left by a run that was killed
        f.unlink()
    try:
        with open(f, "x") as fh:
            fh.write(str(os.getpid()))
        return True
    except FileExistsError:
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="Refresh every input of the pipeline and check it is up to date")
    ap.add_argument("--config", default=str(HERE / "config" / "daily.yaml"))
    ap.add_argument("--check-only", action="store_true", help="download nothing, only check the files")
    ap.add_argument("--force", action="store_true", help="skip nothing: download and rebuild everything")
    args = ap.parse_args()
    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    root = HERE / cfg["status_dir"]
    root.mkdir(parents=True, exist_ok=True)
    now = datetime.now(IST)
    steps, plan = [], []
    cal = TradingCalendar((HERE / cfg["market_data"]).resolve() / "reference" / "holidays")
    if not args.check_only:
        lock = root / "running.lock"
        if not take_lock(lock):
            print("another daily update is running")
            return 2
        keep_awake(True)
        try:
            r = Runner(cfg, root / "logs" / f"{now:%Y-%m-%d}")
            steps = r.results
            refresh(cfg, args, now, r, cal, plan)
        finally:
            keep_awake(False)
            lock.unlink(missing_ok=True)
    now = datetime.now(IST)
    nse_day = last_session(cal, now, cfg["nse_ready_hour"])
    notes = [] if now.year in cal.years else [
        f"NSE_holidays_{now.year}.csv is missing: every weekday counts as a session, so the day after a holiday "
        "will wrongly show NOT READY."]
    ready, rows = check_all(cfg, nse_day, now)
    write_status(root, ready, rows, steps, nse_day, now, notes, plan)
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(main())
