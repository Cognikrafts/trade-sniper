"""
World index history: daily OHLC for the 15 indices of watchlist_pipeline/config/global.yaml (Dow, S&P 500, Nasdaq,
FTSE, CAC, DAX, GIFT Nifty, Nikkei, Hang Seng, Shanghai, KOSPI, Taiwan, Straits Times, Jakarta, SET), years back.

watchlist_pipeline/steps/global_indices.py reads moneycontrol's listing feed, which has today's price only. This step
reads the chart feed behind moneycontrol's index pages, which returns daily bars for a date range (one request per
index). Same browser session as the other steps (steps/nse_index_history.py): the global-indices page is opened
once for cookies, then each feed is fetched inside it.

For backtests every bar also gets:
    close_ist            the market's close time in IST on that date (summer time included)
    first_india_session  the first NSE session whose 09:15 open comes after that close: the first Indian session
                         that could have used the bar (US day D -> India D+1; Asia day D -> India D+1 too, since
                         Asian markets close after 09:15 IST)

Usage (from the cpr_markov_rl_pipeline folder):
    python steps/global_index_history.py                    # all indices in config/global_history.yaml
    python steps/global_index_history.py --only sp500 nikkei

Outputs (root = data/market_context/global_indices):
    <key>.csv            date, open, high, low, close, volume, ohlc_ok, close_ist, first_india_session, key, name,
                         bar_time_utc (the feed's own bar time, kept for audit)
    global_indices.csv   catalog: key, name, symbol, rows, first_date, last_date, bars without high/low
    global_history.log
A full re-run replaces the files (one request per index, about a minute in all).
"""
import argparse
import json
import logging
import random
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import numpy as np
import pandas as pd
import requests
import yaml
from playwright.sync_api import Error as PWError
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
import net  # noqa: E402,F401
from nse_index_history import Blocked, BrowserSession, check_block, rand_between  # noqa: E402

log = logging.getLogger("global_history")
HERE = Path(__file__).resolve().parents[1]
IST = "Asia/Kolkata"


def setup_logging(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    for h in (logging.FileHandler(root / "global_history.log", encoding="utf-8"), logging.StreamHandler()):
        h.setFormatter(fmt)
        log.addHandler(h)


def year_is_final(f: Path, year: int) -> bool:
    """A cached yearly download needs no refresh: it was saved at least 10 days after the year ended. (A file saved
    during its own year lacks the last days, so it is fetched again in January.)"""
    return f.exists() and datetime.fromtimestamp(f.stat().st_mtime) >= datetime(year + 1, 1, 11)


def india_sessions(cfg, last: date) -> pd.DatetimeIndex:
    """09:15 IST open of every NSE session: the NIFTY 50 history, then weekdays up to `last` + 10 days."""
    days = []
    f = HERE / cfg["india_calendar"]
    if f.exists():
        days = pd.to_datetime(pd.read_csv(f, usecols=["date"])["date"]).dt.normalize().tolist()
    else:
        log.warning("%s not found: weekdays used as NSE sessions", f)
    start = (max(days) + timedelta(days=1)) if days else pd.Timestamp(last) - pd.Timedelta(days=366 * 12)
    days += list(pd.bdate_range(start, pd.Timestamp(last) + pd.Timedelta(days=10)))
    hh, mm = (int(x) for x in cfg.get("india_open", "09:15").split(":"))
    idx = pd.DatetimeIndex(sorted(set(days))) + pd.Timedelta(hours=hh, minutes=mm)
    return idx.tz_localize(IST)


def nse_session_opens(cfg, last: date, since: str = "2010-01-01") -> pd.DatetimeIndex:
    """india_sessions() extended back in time: before the NIFTY 50 history starts, the bhavcopy dates
    (cfg bhavcopy_dir), and before those, weekdays from `since` (NSE holidays not known there)."""
    opens = india_sessions(cfg, last)
    first = opens[0].tz_localize(None).normalize()
    hh, mm = (int(x) for x in cfg.get("india_open", "09:15").split(":"))
    days = pd.DatetimeIndex([])
    bdir = HERE / cfg.get("bhavcopy_dir", "")
    if cfg.get("bhavcopy_dir") and bdir.exists():
        days = pd.to_datetime([f.stem[-8:] for f in bdir.glob("BhavCopy_NSE_CM_*.csv")], format="%Y%m%d")
        days = days[days < first]
    start = days.min() if len(days) else first
    days = days.append(pd.bdate_range(since, start - pd.Timedelta(days=1)))
    extra = (pd.DatetimeIndex(sorted(set(days))) + pd.Timedelta(hours=hh, minutes=mm)).tz_localize(opens.tz)
    return extra.append(opens).sort_values()


def to_frame(j, key, ic, opens, keep_live, drop_weekends=True) -> pd.DataFrame:
    df = pd.DataFrame({"t": j["t"], "open": j.get("o"), "high": j.get("h"), "low": j.get("l"),
                       "close": j.get("c"), "volume": j.get("v")})
    # Bar date = the UTC date of the feed's bar time: past bars are stamped 00:00 UTC of their date, the newest bar
    # its last-trade time on that date (FTSE 16:29 UTC, Nikkei 06:00 UTC)
    bt = pd.to_datetime(df["t"], unit="s", utc=True)
    df["bar_time_utc"] = bt.dt.strftime("%Y-%m-%d %H:%M")
    df["date"] = bt.dt.tz_localize(None).dt.normalize()
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["close"]).drop_duplicates("date", keep="last").sort_values("date")
    # Weekend bars are feed errors (no index here trades on a weekend): Nikkei has made-up Sat/Sun bars Aug-2018 to
    # Sep-2019, several indices a Sunday 15-Jan-2017 copy of Monday, GIFT Nifty a Saturday copy of Friday (same
    # open/high/low, later close from its overnight session) since Oct-2023.
    we = df["date"].dt.weekday >= 5
    df.attrs["weekend_dropped"] = int(we.sum())
    if drop_weekends:
        df = df[~we]
    df["ohlc_ok"] = (df["high"] > 0) & (df["low"] > 0) & (df["high"] >= df["low"])
    hh, mm = (int(x) for x in ic["close"].split(":"))
    local = (df["date"] + pd.Timedelta(hours=hh, minutes=mm)).dt.tz_localize(ic["tz"], ambiguous="NaT",
                                                                              nonexistent="shift_forward")
    df["close_ist"] = local.dt.tz_convert(IST)
    now = pd.Timestamp.now(tz=IST)
    if not keep_live and len(df) and df["close_ist"].iloc[-1] > now:
        log.info("[%s] dropped today's live bar %s (market closes %s)", key, df["date"].iloc[-1].date(),
                 df["close_ist"].iloc[-1].strftime("%d-%b %H:%M IST"))
        df = df.iloc[:-1]
    pos = np.searchsorted(opens.asi8, df["close_ist"].dt.tz_convert(IST).astype("int64").to_numpy(), side="right")
    df["first_india_session"] = [opens[i].strftime("%Y-%m-%d") if i < len(opens) else "" for i in pos]
    df["date"] = df["date"].dt.strftime("%Y-%m-%d")
    df["close_ist"] = df["close_ist"].dt.strftime("%Y-%m-%d %H:%M")
    df["key"], df["name"] = key, ic["name"]
    return df[["date", "open", "high", "low", "close", "volume", "ohlc_ok", "close_ist", "first_india_session",
               "key", "name", "bar_time_utc"]]


def run(cfg, args):
    root = (HERE / cfg["root"]).resolve()
    setup_logging(root)
    todo = {k: v for k, v in cfg["indices"].items() if not args.only or k in args.only}
    if args.only and len(todo) != len(args.only):
        sys.exit(f"unknown keys {set(args.only) - set(todo)}; known: {list(cfg['indices'])}")
    end = date.today()
    start = date(end.year - int(args.years or cfg["years"]), end.month, end.day)
    frm = int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp())
    to = int(datetime(end.year, end.month, end.day, 23, 59, tzinfo=timezone.utc).timestamp())
    opens = india_sessions(cfg, end)
    t = cfg["timing"]
    rows, failed, ua = [], [], random.randrange(len(cfg["user_agents"]))
    plain = requests.Session()
    plain.headers.update({"User-Agent": cfg["user_agents"][ua], "Referer": cfg["warm_page"]})
    page = session = pw = None                              # the browser starts only when the plain request fails
    try:
        for n, (key, ic) in enumerate(todo.items()):
            url = cfg["api"].format(market=ic["market"], symbol=quote(ic["symbol"]), frm=frm, to=to,
                                    countback=cfg.get("countback", 4000), ccy=ic.get("ccy", ""))
            for attempt in range(1, t["attempts"] + 1):
                try:
                    res = None
                    if attempt == 1 or not net.browser_allowed():      # no browser needed as long as this works
                        r = plain.get(url, timeout=30)
                        if n:
                            time.sleep(0.5)
                        res = {"status": r.status_code, "text": r.text}
                    elif page is None:
                        if session is None:
                            pw = sync_playwright().start()
                            session = BrowserSession(pw, cfg, args.headless)
                        page = session.context(ua).new_page()
                        resp = page.goto(cfg["warm_page"], wait_until="domcontentloaded", timeout=60000)
                        check_block(page, resp)
                        time.sleep(rand_between(t["settle_s"]))
                    elif n:
                        time.sleep(rand_between(t["api_gap_s"]))
                    res = res or page.evaluate("""async u => { const r = await fetch(u);
                                           return {status: r.status, text: await r.text()}; }""", url)
                    if res["status"] in (401, 403, 429):
                        raise Blocked(f"HTTP {res['status']}")
                    j = json.loads(res["text"])
                    if j.get("s") != "ok" or not j.get("t"):
                        raise RuntimeError(f"no data: {res['text'][:120]}")
                    df = to_frame(j, key, ic, opens, cfg.get("keep_live", False), cfg.get("drop_weekends", True))
                    dropped = df.attrs.get("weekend_dropped", 0)
                    df = df[df["date"] >= start.isoformat()]
                    df.to_csv(root / f"{key}.csv", index=False)
                    bad = int((~df["ohlc_ok"]).sum())
                    log.info("[%s] %d bars %s .. %s%s%s", key, len(df), df["date"].iloc[0], df["date"].iloc[-1],
                             f", {bad} without high/low" if bad else "",
                             f", {dropped} weekend bars dropped" if dropped else "")
                    rows.append(dict(key=key, name=ic["name"], symbol=ic["symbol"], region=ic["region"],
                                     rows=len(df), first_date=df["date"].iloc[0], last_date=df["date"].iloc[-1],
                                     bars_without_high_low=bad, weekend_bars_dropped=dropped, close_local=f"{ic['close']} {ic['tz']}",
                                     note=ic.get("note", "")))
                    break
                except (Blocked, RuntimeError, PWError, ValueError, requests.RequestException) as e:
                    log.warning("[%s] attempt %d failed: %s", key, attempt, str(e).splitlines()[0])
                    if session is not None:
                        session.close()
                    page, ua = None, ua + 1
                    time.sleep(min(60, 2 ** attempt * 3) + random.uniform(0, 3))
            else:
                failed.append(key)
    finally:
        if session is not None:
            session.close()
            pw.stop()
    cat = root / "global_indices.csv"
    if rows:
        if cat.exists():                                    # keep catalog rows of indices not in this run
            old = pd.read_csv(cat)
            rows = [r for r in old.to_dict("records") if r["key"] not in {x["key"] for x in rows}] + rows
        pd.DataFrame(rows).to_csv(cat, index=False)
    log.info("=== done: %d indices, failed: %s | catalog: %s ===", len(todo), failed or "none", cat)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="World index daily history from moneycontrol's chart feed")
    ap.add_argument("--config", default=str(HERE / "config" / "global_history.yaml"))
    ap.add_argument("--only", nargs="+", help="index keys, e.g. sp500 nikkei")
    ap.add_argument("--years", type=int, help="years back (default: config)")
    ap.add_argument("--headless", action="store_true", help="hide the browser")
    a = ap.parse_args()
    run(yaml.safe_load(open(a.config, encoding="utf-8")), a)
