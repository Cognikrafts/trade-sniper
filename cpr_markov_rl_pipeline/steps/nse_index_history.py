"""
NSE historical index data - downloads daily OHLC for every index in the chosen groups of NSE's
"Historical Index Data" page (reports-indices-historical-index-data), years back, using the page's Custom date range.

Based on watchlist_pipeline/steps/nse_scraper.py (same browser session, user-agent rotation and block handling,
copied here so this pipeline stands on its own). Like nse_scraper's `apis` pages, the page is opened once for its
cookies and the data feed the page itself uses is fetched inside it:
    /api/historicalOR/indicesHistory?indexType=<INDEX>&from=dd-mm-yyyy&to=dd-mm-yyyy
The page allows at most 366 days per request, so the history is split into one-year windows (config: years,
end_date). NSE also returns at most 70 rows per request (the OLDEST 70 of the range, no paging), so each year is
fetched in chunks of chunk_days (90 days = about 62 sessions); a chunk that still returns row_cap rows is split in
half until it doesn't.

Setup:
    pip install playwright pandas pyyaml
    playwright install chromium            (real Google Chrome is used if installed)

Usage (from the cpr_markov_rl_pipeline folder):
    python steps/nse_index_history.py --list                     # show groups and date windows, no browser
    python steps/nse_index_history.py                            # download everything in the config
    python steps/nse_index_history.py --only "NIFTY 50" "NIFTY BANK"
    python steps/nse_index_history.py --years 1 --only "NIFTY 50"   # quick test
    python steps/nse_index_history.py --update                   # daily: only the days since each file's last date
    python steps/nse_index_history.py --merge-only               # rebuild the per-index files from raw/
    python steps/nse_index_history.py --force                    # re-download windows already saved
    python steps/nse_index_history.py --config config/vix_history.yaml   # India VIX (same feed style, own page)

Outputs (root = data/market_context/index_history):
    raw/<index>/<from>_<to>.csv      one file per index per chunk, exactly as NSE sent it (an empty file = no
                                     data for that chunk, e.g. the index did not exist yet)
    <group>/<index>.csv              per index, all windows merged: date, open, high, low, close, volume,
                                     turnover_cr, index  (sorted by date, one row per date)
    indices.csv                      catalog: group, index, file, rows, first_date, last_date, windows ok/empty/failed
    manifest.csv                     one row per request (appended every run)
    index_history.log                log

Safe to re-run: windows already saved are skipped (use --force to redo), so an interrupted run just continues.
"""
import argparse
import csv
import json
import logging
import random
import re
import shutil
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import yaml
from playwright.sync_api import Error as PWError
from playwright.sync_api import sync_playwright

log = logging.getLogger("nse_index_history")
HERE = Path(__file__).resolve().parents[1]          # the cpr_markov_rl_pipeline folder

BLOCK_MARKERS = ("access denied", "request unsuccessful", "forbidden", "captcha")
COLS = {"EOD_TIMESTAMP": "date", "EOD_OPEN_INDEX_VAL": "open", "EOD_HIGH_INDEX_VAL": "high",
        "EOD_LOW_INDEX_VAL": "low", "EOD_CLOSE_INDEX_VAL": "close", "HIT_TRADED_QTY": "volume",
        "HIT_TURN_OVER": "turnover_cr", "EOD_INDEX_NAME": "index"}


class Blocked(Exception):
    """The site refused / blocked the request -> relaunch with the next user agent and retry."""


# =============================================================== small utilities (from nse_scraper.py)
def slug(text):
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_") or "default"


def rand_between(pair):
    return random.uniform(pair[0], pair[1])


def setup_logging(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    for h in (logging.FileHandler(root / "index_history.log", encoding="utf-8"), logging.StreamHandler()):
        h.setFormatter(fmt)
        log.addHandler(h)


# =============================================================== browser (from nse_scraper.py)
def open_context(p, cfg, headless, ua_index, profile_dir):
    b = cfg.get("browser", {})
    launch = dict(
        user_data_dir=str(profile_dir),
        headless=headless,
        user_agent=cfg["user_agents"][ua_index % len(cfg["user_agents"])],
        viewport={"width": 1440, "height": 900},
        locale="en-IN",
        timezone_id="Asia/Kolkata",
        accept_downloads=True,
        args=["--disable-blink-features=AutomationControlled"] + list(b.get("extra_args") or []),
    )
    if b.get("executable_path"):
        return p.chromium.launch_persistent_context(executable_path=b["executable_path"], **launch)
    try:   # prefer the real installed Chrome
        return p.chromium.launch_persistent_context(channel=b.get("channel", "chrome"), **launch)
    except PWError:
        return p.chromium.launch_persistent_context(**launch)


class BrowserSession:
    """ONE Chrome for the whole run, with a fresh temporary profile; relaunched only after a failure."""

    def __init__(self, p, cfg, headless):
        self.p, self.cfg, self.headless = p, cfg, headless
        self.ctx, self.ua_index, self.warmed, self.profile = None, None, None, None

    def context(self, ua_index):
        if self.ctx is not None and self.ua_index == ua_index:
            return self.ctx
        self.close()
        self.profile = Path(tempfile.mkdtemp(prefix="nse_chrome_"))
        self.ctx = open_context(self.p, self.cfg, self.headless, ua_index, self.profile)
        self.ua_index, self.warmed = ua_index, None
        return self.ctx

    def new_page(self, ua_index, base):
        """A fresh tab; the home page is visited once per browser launch + domain to collect cookies."""
        page = self.context(ua_index).new_page()
        if self.warmed != base:
            page.goto(base, wait_until="domcontentloaded", timeout=60000)
            time.sleep(rand_between(self.cfg["timing"].get("warmup_s", [2, 4])))
            self.warmed = base
        return page

    def close(self):
        if self.ctx is not None:
            try:
                self.ctx.close()
            except PWError:
                pass
            self.ctx, self.warmed = None, None
            time.sleep(1)
            if self.profile:
                shutil.rmtree(self.profile, ignore_errors=True)


def check_block(page, resp=None):
    if resp is not None and resp.status in (401, 403, 429):
        raise Blocked(f"HTTP {resp.status}")
    try:
        text = page.inner_text("body", timeout=5000).lower()[:2000]
    except PWError:
        raise Blocked("empty body")
    if any(m in text for m in BLOCK_MARKERS):
        raise Blocked("block page detected")


# =============================================================== date windows
def minus_years(d: date, n: int) -> date:
    try:
        return d.replace(year=d.year - n)
    except ValueError:                                   # 29 Feb
        return d.replace(year=d.year - n, day=28)


def windows(end: date, years: int):
    """[(from, to)], newest first: (end-1y+1d, end), (end-2y+1d, end-1y), ...; the oldest starts at end-years."""
    out = []
    for i in range(1, years + 1):
        to = minus_years(end, i - 1)
        frm = minus_years(end, i) + (timedelta(days=1) if i < years else timedelta(0))
        out.append((frm, to))
    return out


def chunks(frm: date, to: date, days: int):
    """Split [frm, to] into consecutive ranges of at most `days` days."""
    out, a = [], frm
    while a <= to:
        b = min(to, a + timedelta(days=days - 1))
        out.append((a, b))
        a = b + timedelta(days=1)
    return out


def raw_path(root: Path, index: str, frm: date, to: date) -> Path:
    return root / "raw" / slug(index) / f"{frm:%Y%m%d}_{to:%Y%m%d}.csv"


# =============================================================== page: index list + data feed
class IndexPage:
    """The historical-index page, opened in the browser; re-opened after `reopen_every` requests or a failure."""

    def __init__(self, session, cfg):
        self.s, self.cfg, self.page, self.n, self.ua = session, cfg, None, 0, random.randrange(len(cfg["user_agents"]))
        self.attempt_base = 0

    def open(self):
        base = self.cfg["bases"][self.attempt_base % len(self.cfg["bases"])]
        if self.page is not None:
            try:
                self.page.close()
            except PWError:
                pass
        self.page = self.s.new_page(self.ua, base)
        resp = self.page.goto(base + self.cfg["page_path"], wait_until="domcontentloaded", timeout=60000)
        check_block(self.page, resp)
        time.sleep(rand_between(self.cfg["timing"]["settle_s"]))
        self.n = 0
        log.info("page open: %s (UA #%d)", base, self.ua % len(self.cfg["user_agents"]))

    def rotate(self):
        """After a failure: new browser, next user agent, next domain."""
        self.s.close()
        self.page, self.ua, self.attempt_base = None, self.ua + 1, self.attempt_base + 1

    def ensure(self):
        if self.page is None or self.n >= int(self.cfg["timing"].get("reopen_every", 60) or 10 ** 9):
            self.open()

    def groups(self) -> dict:
        """{optgroup label: [index names]} from the page's index dropdown, or the config's fixed_indices (pages
        without a dropdown, e.g. India VIX)."""
        self.ensure()
        if self.cfg.get("fixed_indices"):
            return {g: list(v) for g, v in self.cfg["fixed_indices"].items()}
        return self.page.evaluate("""() => {
            const out = {};
            document.querySelectorAll('#hpReportIndexTypeSearchInput optgroup').forEach(g => {
                out[g.label] = [...g.querySelectorAll('option')].map(o => o.value).filter(v => v && v !== 'select');
            });
            return out; }""")

    def fetch(self, index: str, frm: date, to: date) -> list:
        self.ensure()
        url = self.cfg["api"].format(index=quote(index.strip().upper()), from_dmy=f"{frm:%d-%m-%Y}",
                                     to_dmy=f"{to:%d-%m-%Y}")
        self.n += 1
        res = self.page.evaluate("""async u => { const r = await fetch(u, {credentials: 'include'});
                                   return {status: r.status, text: await r.text()}; }""", url)
        if res["status"] in (401, 403, 429):
            raise Blocked(f"HTTP {res['status']} for {url}")
        if res["status"] != 200:
            raise RuntimeError(f"HTTP {res['status']} for {url}")
        try:
            payload = json.loads(res["text"])
        except ValueError:
            raise Blocked(f"not JSON from {url}: {res['text'][:80]!r}")
        data = payload.get("data") if isinstance(payload, dict) else payload
        if data is None:
            data = []
        if not isinstance(data, list):
            raise RuntimeError(f"unexpected payload from {url}: {str(payload)[:120]}")
        return data


# =============================================================== merge raw windows -> one file per index
def merge_index(root: Path, group: str, index: str, wins) -> dict:
    frames = []
    ok = empty = missing = 0
    lo, hi = min(w[0] for w in wins), max(w[1] for w in wins)
    files = []
    for f in sorted((root / "raw" / slug(index)).glob("*_*.csv")):
        try:
            a, b = (datetime.strptime(x, "%Y%m%d").date() for x in f.stem.split("_"))
        except ValueError:
            continue
        if a >= lo and b <= hi:
            files.append(f)
    for f in files:
        try:
            df = pd.read_csv(f)
        except pd.errors.EmptyDataError:
            df = pd.DataFrame()
        if df.empty:
            empty += 1
            continue
        ok += 1
        frames.append(df)
    row = dict(group=group, index=index, file="", rows=0, first_date="", last_date="",
               chunks_ok=ok, chunks_empty=empty)
    if not frames:
        return row
    df = clean(frames, index)
    out = root / slug(group) / f"{slug(index)}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out, index=False)
    row.update(file=str(out.relative_to(root)).replace("\\", "/"), rows=len(df),
               first_date=df["date"].iloc[0], last_date=df["date"].iloc[-1])
    return row


def clean(frames: list, index: str) -> pd.DataFrame:
    """NSE's raw rows -> the per-index file layout, one row per date."""
    df = pd.concat(frames, ignore_index=True)
    df = df[[c for c in COLS if c in df.columns]].rename(columns=COLS)
    df["date"] = pd.to_datetime(df["date"], format="%d-%b-%Y", errors="coerce")
    df = df.dropna(subset=["date"]).sort_values("date").drop_duplicates("date", keep="last")
    for c in ("open", "high", "low", "close", "volume", "turnover_cr"):
        if c in df:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df["index"] = index
    df["date"] = df["date"].dt.strftime("%Y-%m-%d")
    return df


# =============================================================== daily update: only the days a file is missing
def update_ranges(last: date, end: date, size: int):
    """From the 1st of the last saved day's month to `end`. The month start keeps the raw file name's first date
    fixed, so each day's download replaces the previous one instead of adding a file."""
    return chunks(last.replace(day=1), end, size)


def save_update(root: Path, index: str, frm: date, to: date, df: pd.DataFrame) -> Path:
    f = raw_path(root, index, frm, to)
    f.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(f, index=False)
    for old in f.parent.glob(f"{frm:%Y%m%d}_*.csv"):           # an earlier, shorter copy of the same range
        if old.stem.split("_")[1] < f"{to:%Y%m%d}":
            old.unlink()
    return f


def append_update(out: Path, index: str, frames: list) -> pd.DataFrame:
    """Add new rows to a per-index file. Saved history is never dropped; a re-sent day takes NSE's latest figures."""
    df = pd.read_csv(out)
    if frames:
        df = pd.concat([df, clean(frames, index)], ignore_index=True)
        df = df.drop_duplicates("date", keep="last").sort_values("date")
        tmp = out.with_suffix(".tmp")
        df.to_csv(tmp, index=False)
        tmp.replace(out)
    return df


def write_catalog(root: Path, rows):
    pd.DataFrame(rows).to_csv(root / "indices.csv", index=False)


# =============================================================== main
def load_config(path):
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def run(cfg, args):
    root = (HERE / cfg["root"]).resolve()
    end = date.fromisoformat(args.end or cfg.get("end_date") or date.today().isoformat())
    wins = windows(end, int(args.years or cfg["years"]))
    groups_wanted = args.groups or cfg.get("groups") or list(cfg.get("fixed_indices") or {})
    if args.list:
        print(f"\nOutput: {root}\nGroups: {groups_wanted}\nWindows ({len(wins)}):")
        for i, (f, t) in enumerate(wins, 1):
            print(f"  {i:2}  {f:%d-%b-%Y}  {t:%d-%b-%Y}")
        return
    setup_logging(root)
    catalog_file = root / "indices.csv"

    if args.merge_only:
        if not catalog_file.exists():
            sys.exit(f"{catalog_file} not found: run a download first")
        cat = pd.read_csv(catalog_file)
        rows = [merge_index(root, r.group, r.index, wins) for r in cat.itertuples()]
        write_catalog(root, rows)
        log.info("merged %d indices -> %s", len(rows), catalog_file)
        return

    manifest_f = root / "manifest.csv"
    new_manifest = not manifest_f.exists()
    mf = open(manifest_f, "a", newline="", encoding="utf-8")
    mw = csv.writer(mf)
    if new_manifest:
        mw.writerow(["timestamp", "group", "index", "from", "to", "rows", "status", "message"])
    t = cfg["timing"]
    rows, failed = [], []
    with sync_playwright() as p:
        session = BrowserSession(p, cfg, args.headless)
        pg = IndexPage(session, cfg)
        try:
            for attempt in range(1, t["attempts"] + 1):
                try:
                    found = pg.groups()
                    break
                except (Blocked, PWError) as e:
                    log.warning("opening the page failed: %s", str(e).splitlines()[0])
                    pg.rotate()
                    time.sleep(min(60, 2 ** attempt * 3))
            else:
                sys.exit("could not open the historical index page (blocked?)")
            log.info("dropdown groups on the page: %s", {g: len(v) for g, v in found.items()})
            todo, seen = [], set()
            for g in groups_wanted:
                if g not in found:
                    log.error("group '%s' not on the page (has: %s)", g, list(found))
                    continue
                for ix in found[g]:
                    if ix not in seen and (not args.only or ix.upper() in {o.upper() for o in args.only}):
                        seen.add(ix)
                        todo.append((g, ix))
            if args.only:
                for o in args.only:
                    if o.upper() not in {ix.upper() for _, ix in todo}:
                        log.error("index '%s' not found in groups %s", o, groups_wanted)
            log.info("=== %d indices x %d windows (%s .. %s) -> %s ===", len(todo), len(wins),
                     wins[-1][0], wins[0][1], root)

            cap, size = int(cfg.get("row_cap", 70)), int(cfg.get("chunk_days", 90))
            for n_ix, (g, ix) in enumerate(todo, 1):
                fetched = 0
                done_file, new = root / slug(g) / f"{slug(ix)}.csv", []
                if args.update and not done_file.exists():
                    log.warning("%s has no history file yet: run without --update once to get it", ix)
                    continue
                queue = update_ranges(date.fromisoformat(pd.read_csv(done_file, usecols=["date"])["date"].max()),
                                      end, size) if args.update else [
                    c for w in reversed(wins) for c in chunks(w[0], w[1], size)]   # oldest first
                while queue:
                    frm, to = queue.pop(0)
                    f = raw_path(root, ix, frm, to)
                    if f.exists() and not args.force and not args.update:
                        continue
                    if fetched:
                        time.sleep(rand_between(t["api_gap_s"]))
                    fetched += 1
                    for attempt in range(1, t["attempts"] + 1):
                        try:
                            data = pg.fetch(ix, frm, to)
                            if len(data) >= cap and to > frm:          # maybe cut off at the cap: split in half
                                mid = frm + (to - frm) // 2
                                log.info("%s %s..%s hit the %d-row cap -> split", ix, frm, to, cap)
                                queue[:0] = [(frm, mid), (mid + timedelta(days=1), to)]
                                break
                            f.parent.mkdir(parents=True, exist_ok=True)
                            df = pd.DataFrame(data)
                            if args.update:
                                if len(df):
                                    save_update(root, ix, frm, to, df)
                                    new.append(df)
                            else:
                                df.to_csv(f, index=False) if len(df) else f.write_text("", encoding="utf-8")
                            status = "ok" if len(df) else "empty"
                            log.info("[%d/%d] %s %s..%s: %d rows", n_ix, len(todo), ix, frm, to, len(df))
                            mw.writerow([datetime.now().isoformat(timespec="seconds"), g, ix, frm, to, len(df),
                                         status, ""])
                            break
                        except (Blocked, RuntimeError, PWError) as e:
                            msg = str(e).splitlines()[0]
                            log.warning("%s %s..%s attempt %d failed: %s", ix, frm, to, attempt, msg)
                            pg.rotate()
                            time.sleep(min(60, 2 ** attempt * 3) + random.uniform(0, 3))
                    else:
                        failed.append(f"{ix} {frm}..{to}")
                        mw.writerow([datetime.now().isoformat(timespec="seconds"), g, ix, frm, to, 0, "failed",
                                     msg])
                    mf.flush()
                if args.update:
                    df = append_update(done_file, ix, new)
                    rows.append(dict(group=g, index=ix, file=str(done_file.relative_to(root)).replace("\\", "/"),
                                     rows=len(df), first_date=df["date"].iloc[0], last_date=df["date"].iloc[-1]))
                else:
                    rows.append(merge_index(root, g, ix, wins))
                if fetched:
                    time.sleep(rand_between(t["api_gap_s"] if args.update else t["index_pause_s"]))
        finally:
            session.close()
            mf.close()
            if rows:
                # keep catalog rows of indices not in this run (e.g. a run with --only)
                if catalog_file.exists():
                    old = pd.read_csv(catalog_file)
                    done = {r["index"] for r in rows}
                    rows = [r for r in old.to_dict("records") if r["index"] not in done] + rows
                write_catalog(root, rows)
    log.info("=== done: %d indices, failed windows: %s | catalog: %s ===", len(rows), failed or "none",
             catalog_file)
    if args.update and failed:
        sys.exit(1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Download NSE historical index data (daily OHLC), years back")
    ap.add_argument("--config", default=str(HERE / "config" / "index_history.yaml"))
    ap.add_argument("--only", nargs="+", help="index names, e.g. \"NIFTY 50\" \"NIFTY BANK\"")
    ap.add_argument("--groups", nargs="+", help="dropdown groups (default: from the config)")
    ap.add_argument("--years", type=int, help="years back (default: from the config)")
    ap.add_argument("--end", help="last date YYYY-MM-DD (default: config end_date, else today)")
    ap.add_argument("--list", action="store_true", help="show groups and date windows, then exit")
    ap.add_argument("--update", action="store_true", help="only add the days since each saved file's last date")
    ap.add_argument("--merge-only", action="store_true", help="rebuild the per-index files from raw/ only")
    ap.add_argument("--force", action="store_true", help="re-download windows already saved")
    ap.add_argument("--headless", action="store_true", help="hide the browser (more likely to be blocked)")
    run(load_config(ap.parse_args().config), ap.parse_args())
