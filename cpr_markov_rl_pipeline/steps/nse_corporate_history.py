"""
NSE corporate filings history: board meetings, event calendar, financial results (old feed to early 2025 +
Integrated Filing from 2025) and corporate actions, years back, plus one results-dates table built from them.

Based on watchlist_pipeline/steps/nse_scraper.py (copied to steps/nse_scraper.py): nse_scraper saves each page's
default view (a few days); this step calls the data feed behind each page with a date range, the way the page
does when you pick "Custom". Same browser session, user-agent rotation and block handling (via
steps/nse_index_history.py). One request per calendar year per feed: these feeds have no row cap (a full year of
results, 10,000-14,000 rows, comes back in one reply). Integrated Filing is paged ({data, totalCount}).

Usage (from the cpr_markov_rl_pipeline folder):
    python steps/nse_corporate_history.py                         # every feed, 10 years
    python steps/nse_corporate_history.py --only board_meetings   # some feeds
    python steps/nse_corporate_history.py --years 1               # quick test
    python steps/nse_corporate_history.py --build-only            # rebuild merged files + results_dates from raw/
    python steps/nse_corporate_history.py --force                 # re-fetch every window

Outputs (root = data/market_context/corporate):
    raw/<feed>/<from>_<to>.csv     one file per feed per calendar-year window, as NSE sent it
    <feed>.csv                     all windows of a feed merged (duplicates dropped)
    results_dates.csv              one row per symbol + quarter: results_date (the results board meeting; else the
                                   first filing day), when that meeting date was announced (for backtests: an
                                   event counts only after the market knew of it), first / last filing time (old
                                   feed or Integrated Filing), consolidated / standalone filed
    results_meetings.csv           symbol, meeting_date, announced: every results meeting, also the ones to come
    manifest.csv / corporate_history.log

Safe to re-run: windows already saved are skipped, except windows that end within refresh_days of today (still
changing), which are fetched again.
"""
import argparse
import csv
import json
import logging
import random
import sys
import time
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path

import pandas as pd
import yaml
from playwright.sync_api import Error as PWError
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from nse_index_history import Blocked, BrowserSession, check_block, rand_between  # noqa: E402

log = logging.getLogger("nse_corporate")
HERE = Path(__file__).resolve().parents[1]


def setup_logging(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    for h in (logging.FileHandler(root / "corporate_history.log", encoding="utf-8"), logging.StreamHandler()):
        h.setFormatter(fmt)
        log.addHandler(h)


def year_windows(end: date, years: int, future_days: int = 0, first_year: int | None = None):
    """Calendar-year windows, oldest first; the newest runs to end + future_days."""
    out = []
    for y in range(max(end.year - years, first_year or 0), end.year + 1):
        a = date(y, 1, 1)
        b = date(y, 12, 31) if y < end.year else end + timedelta(days=future_days)
        out.append((a, b))
    return out


def raw_path(root: Path, feed: str, a: date, b: date) -> Path:
    return root / "raw" / feed / f"{a:%Y%m%d}_{b:%Y%m%d}.csv"


# =============================================================== browser page + feed requests
class FeedPage:
    def __init__(self, session, cfg):
        self.s, self.cfg = session, cfg
        self.page, self.path, self.ua, self.tries = None, None, random.randrange(len(cfg["user_agents"])), 0

    def open(self, path):
        base = self.cfg["bases"][self.tries % len(self.cfg["bases"])]
        if self.page is not None:
            try:
                self.page.close()
            except PWError:
                pass
        self.page = self.s.new_page(self.ua, base)
        resp = self.page.goto(base + path, wait_until="domcontentloaded", timeout=60000)
        check_block(self.page, resp)
        time.sleep(rand_between(self.cfg["timing"]["settle_s"]))
        self.path = path
        log.info("page open: %s%s (UA #%d)", base, path, self.ua % len(self.cfg["user_agents"]))

    def rotate(self):
        self.s.close()
        self.page, self.path, self.ua, self.tries = None, None, self.ua + 1, self.tries + 1

    def get(self, path, url):
        if self.page is None or self.path != path:
            self.open(path)
        res = self.page.evaluate("""async u => { const r = await fetch(u, {credentials: 'include'});
                                   return {status: r.status, text: await r.text()}; }""", url)
        if res["status"] in (401, 403, 429):
            raise Blocked(f"HTTP {res['status']} for {url}")
        if res["status"] != 200:
            raise RuntimeError(f"HTTP {res['status']} for {url}")
        try:
            return json.loads(res["text"])
        except ValueError:
            raise Blocked(f"not JSON from {url}: {res['text'][:80]!r}")


def records(payload) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        d = payload.get("data")
        return d if isinstance(d, list) else []
    return []


def fetch_window(fp, cfg, fcfg, a: date, b: date) -> pd.DataFrame:
    f, t = f"{a:%d-%m-%Y}", f"{b:%d-%m-%Y}"
    if not fcfg.get("paged"):
        return pd.json_normalize(records(fp.get(fcfg["page"], fcfg["api"].format(f=f, t=t))))
    # Pages until one comes back short. totalCount is not used: with a date range Integrated Filing reports the
    # number of PAGES there (14 for 2025), without one the number of rows.
    size, rows, page = int(fcfg.get("size", 1000)), [], 1
    while page <= int(fcfg.get("max_pages", 300)):
        got = records(fp.get(fcfg["page"], fcfg["api"].format(f=f, t=t, page=page, size=size)))
        rows += got
        if len(got) < size:
            break
        page += 1
        time.sleep(rand_between(cfg["timing"]["api_gap_s"]))
    else:
        log.warning("%s..%s: stopped at max_pages (%d rows)", a, b, len(rows))
    log.info("  %d pages", page)
    return pd.json_normalize(rows)


def with_saved(df: pd.DataFrame, folder: Path, a: date) -> pd.DataFrame:
    """The new rows plus those already saved for this year. NSE's paged feed re-orders while it is read, so one pass
    can miss a few filings (19,187 rows, then 19,143 four hours later): saved ones are kept."""
    old = [pd.read_csv(f, dtype=str) for f in sorted(folder.glob(f"{a:%Y%m%d}_*.csv")) if f.stat().st_size > 2]
    if not old:
        return df
    new = pd.read_csv(StringIO(df.to_csv(index=False)), dtype=str)          # the same text form as the saved rows
    return pd.concat([*old, new], ignore_index=True).drop_duplicates()


# =============================================================== merge + results table
def merge_feed(root: Path, feed: str) -> pd.DataFrame:
    frames = []
    for f in sorted((root / "raw" / feed).glob("*_*.csv")):
        try:
            frames.append(pd.read_csv(f, dtype=str))
        except pd.errors.EmptyDataError:
            continue
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True).drop_duplicates()
    df.to_csv(root / f"{feed}.csv", index=False)
    log.info("%s.csv: %d rows", feed, len(df))
    return df


def ts(s):
    return pd.to_datetime(s, format="mixed", dayfirst=True, errors="coerce")


def results_meetings(root: Path, cfg) -> pd.DataFrame:
    """results_meetings.csv: every announced board meeting about results, also the ones still to come. The daily list
    needs these: results_dates.csv knows a quarter only once its results have been filed."""
    bm = merge_feed(root, "board_meetings")
    if bm.empty:
        return bm
    bm = bm[bm["bm_purpose"].fillna("").str.lower().str.contains(cfg.get("results_meeting_purpose", "result"))]
    m = pd.DataFrame({"symbol": bm["bm_symbol"].str.strip().str.upper(), "md": ts(bm["bm_date"]),
                      "ann": ts(bm["bm_timestamp"])}).dropna(subset=["md"])
    m = m.sort_values("ann").drop_duplicates(["symbol", "md"])              # first notice of each meeting date
    out = m.rename(columns={"md": "meeting_date", "ann": "announced"})
    out["meeting_date"] = out["meeting_date"].dt.strftime("%Y-%m-%d")
    out.to_csv(root / "results_meetings.csv", index=False)
    log.info("results_meetings.csv: %d meetings to %s", len(out), out["meeting_date"].max())
    return m


def build_results_dates(root: Path, cfg):
    parts = []
    fr = merge_feed(root, "financial_results")
    if len(fr):
        parts.append(pd.DataFrame({
            "symbol": fr["symbol"].str.strip().str.upper(), "quarter_end": ts(fr["toDate"]),
            "results_time": ts(fr["exchdisstime"]).fillna(ts(fr["broadCastDate"])),
            "consolidated": fr["consolidated"], "audited": fr["audited"], "source": "financial_results"}))
    ir = merge_feed(root, "integrated_results")
    if len(ir):
        t = ts(ir["broadcast_Date"]) if "broadcast_Date" in ir else pd.Series(pd.NaT, index=ir.index)
        parts.append(pd.DataFrame({
            "symbol": ir["symbol"].str.strip().str.upper(), "quarter_end": ts(ir["qe_Date"]),
            "results_time": t.fillna(ts(ir["creation_Date"])),
            "consolidated": ir["consolidated"], "audited": ir["audited"], "source": "integrated_results"}))
    if not parts:
        log.warning("no results feeds saved: results_dates.csv not built")
        return
    r = pd.concat(parts, ignore_index=True).dropna(subset=["symbol", "quarter_end", "results_time"])
    cons = r["consolidated"].fillna("").str.lower()
    r["is_cons"], r["is_stand"] = cons.str.startswith("consolidated"), cons.str.startswith("non") | cons.str.startswith("stand")
    g = r.sort_values("results_time").groupby(["symbol", "quarter_end"])
    out = g.agg(results_time=("results_time", "first"), source=("source", "first"), audited=("audited", "first"),
                filings=("results_time", "size"), consolidated_filed=("is_cons", "any"),
                standalone_filed=("is_stand", "any"), last_filing_time=("results_time", "last")).reset_index()

    # The results meeting of each quarter: a board meeting whose purpose mentions results, after the quarter end
    # and on or before the first filing (+ match_days). Its date is the results date: the old feed's times are
    # XBRL FILING times, which in 2016-2018 often came days or weeks after the results (RELIANCE Mar-2018 results:
    # meeting 27-Apr, first filing 13-Jun). When a meeting was moved, the latest one before the filing is used.
    out = out.rename(columns={"results_time": "first_filing_time"})
    m = results_meetings(root, cfg)
    out["meeting_date"], out["meeting_announced_time"] = pd.NaT, pd.NaT
    if len(m):
        j = out[["symbol", "quarter_end", "first_filing_time"]].merge(m, on="symbol")
        lim = j["first_filing_time"].dt.normalize() + pd.Timedelta(days=int(cfg.get("match_days", 3)))
        j = j[(j["md"] > j["quarter_end"]) & (j["md"] <= lim) &
              (j["md"] <= j["quarter_end"] + pd.Timedelta(days=int(cfg.get("max_results_days", 150))))]
        j = j.sort_values("md").drop_duplicates(["symbol", "quarter_end"], keep="last")
        out = out.drop(columns=["meeting_date", "meeting_announced_time"]).merge(
            j[["symbol", "quarter_end", "md", "ann"]].rename(columns={"md": "meeting_date", "ann": "meeting_announced_time"}),
            on=["symbol", "quarter_end"], how="left")
    has = out["meeting_date"].notna()
    out["results_date"] = out["meeting_date"].where(has, out["first_filing_time"].dt.normalize())
    out["results_date_source"] = has.map({True: "board_meeting", False: "first_filing"})
    out["filing_lag_days"] = (out["first_filing_time"].dt.normalize() - out["results_date"]).dt.days
    out["notice_days"] = (out["results_date"] - out["meeting_announced_time"].dt.normalize()).dt.days
    out = out[["symbol", "quarter_end", "results_date", "results_date_source", "meeting_announced_time",
               "notice_days", "first_filing_time", "filing_lag_days", "last_filing_time", "filings",
               "consolidated_filed", "standalone_filed", "audited", "source"]]
    out = out.rename(columns={"source": "filing_source"})
    out = out.sort_values(["results_date", "symbol"])
    for c in ("quarter_end", "results_date"):
        if c in out:
            out[c] = out[c].dt.strftime("%Y-%m-%d")
    out.to_csv(root / "results_dates.csv", index=False)
    log.info("results_dates.csv: %d symbol-quarters, %d symbols, %s .. %s, date from a board meeting for %.0f%%",
             len(out), out["symbol"].nunique(), out["results_date"].min(), out["results_date"].max(),
             100 * (out["results_date_source"] == "board_meeting").mean())


# =============================================================== main
def run(cfg, args):
    root = (HERE / cfg["root"]).resolve()
    setup_logging(root)
    end = date.fromisoformat(args.end or cfg.get("end_date") or date.today().isoformat())
    years = int(args.years or cfg["years"])
    feeds = {k: v for k, v in cfg["feeds"].items() if not args.only or k in args.only}
    if args.only and len(feeds) != len(args.only):
        sys.exit(f"unknown feeds {set(args.only) - set(feeds)}; known: {list(cfg['feeds'])}")
    if args.build_only:
        for k in feeds:
            merge_feed(root, k)
        return build_results_dates(root, cfg)

    refresh_after = date.today() - timedelta(days=int(cfg.get("refresh_days", 45)))
    mpath = root / "manifest.csv"
    new = not mpath.exists()
    t = cfg["timing"]
    failed = []
    with open(mpath, "a", newline="", encoding="utf-8") as mf, sync_playwright() as p:
        mw = csv.writer(mf)
        if new:
            mw.writerow(["timestamp", "feed", "from", "to", "rows", "status", "message"])
        session = BrowserSession(p, cfg, args.headless)
        fp = FeedPage(session, cfg)
        try:
            for n, (feed, fcfg) in enumerate(feeds.items()):
                if n:
                    time.sleep(rand_between(t["feed_pause_s"]))
                wins = year_windows(end, years, int(fcfg.get("future_days", 0)), fcfg.get("first_year"))
                log.info("=== %s: %d windows %s .. %s ===", feed, len(wins), wins[0][0], wins[-1][1])
                first = True
                for a, b in wins:
                    out = raw_path(root, feed, a, b)
                    if out.exists() and not args.force and b < refresh_after:
                        continue
                    if not first:
                        time.sleep(rand_between(t["api_gap_s"]))
                    first = False
                    msg = ""
                    for attempt in range(1, t["attempts"] + 1):
                        try:
                            df = fetch_window(fp, cfg, fcfg, a, b)
                            out.parent.mkdir(parents=True, exist_ok=True)
                            if df.empty and any(o.stat().st_size for o in out.parent.glob(f"{a:%Y%m%d}_*.csv")):
                                raise RuntimeError("empty reply, saved copy kept")
                            if fcfg.get("paged"):
                                df = with_saved(df, out.parent, a)
                            for old in out.parent.glob(f"{a:%Y%m%d}_*.csv"):   # an older copy of this year
                                old.unlink()
                            df.to_csv(out, index=False) if len(df) else out.write_text("", encoding="utf-8")
                            log.info("%s %s..%s: %d rows", feed, a, b, len(df))
                            mw.writerow([datetime.now().isoformat(timespec="seconds"), feed, a, b, len(df),
                                         "ok" if len(df) else "empty", ""])
                            break
                        except (Blocked, RuntimeError, PWError) as e:
                            msg = str(e).splitlines()[0]
                            log.warning("%s %s..%s attempt %d failed: %s", feed, a, b, attempt, msg)
                            fp.rotate()
                            time.sleep(min(60, 2 ** attempt * 3) + random.uniform(0, 3))
                    else:
                        failed.append(f"{feed} {a}..{b}")
                        mw.writerow([datetime.now().isoformat(timespec="seconds"), feed, a, b, 0, "failed", msg])
                    mf.flush()
        finally:
            session.close()
    for k in cfg["feeds"]:
        if k not in ("financial_results", "integrated_results", "board_meetings"):
            merge_feed(root, k)
    build_results_dates(root, cfg)
    log.info("=== done | failed windows: %s ===", failed or "none")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="NSE corporate filings history (board meetings, results, actions)")
    ap.add_argument("--config", default=str(HERE / "config" / "corporate_history.yaml"))
    ap.add_argument("--only", nargs="+", help="feed names from the config")
    ap.add_argument("--years", type=int, help="calendar years back (default: config)")
    ap.add_argument("--end", help="last date YYYY-MM-DD (default: config end_date, else today)")
    ap.add_argument("--build-only", action="store_true", help="rebuild merged files and results_dates from raw/")
    ap.add_argument("--force", action="store_true", help="re-fetch every window")
    ap.add_argument("--headless", action="store_true", help="hide the browser")
    a = ap.parse_args()
    run(yaml.safe_load(open(a.config, encoding="utf-8")), a)
