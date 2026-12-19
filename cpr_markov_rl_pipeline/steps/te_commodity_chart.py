"""
Commodity price history from the charts on Trading Economics commodity pages (crude, Brent, natural gas, gasoline,
ethanol, gold, copper, silver, steel, coal).

Based on the scraper in watchlist_pipeline/steps/nse_scraper.py: the same browser session (installed Chrome, fresh
profile, user-agent rotation, retries) via steps/nse_index_history.py. For each page: open it, click a span button
on the chart (10Y, then 1Y), wait until the chart shows that span, and read the chart's own data points
(Highcharts series 1 = the actual price). Series 2, which runs past today, is the site's forecast line: not saved.

    10Y chart -> weekly points (about 520)      1Y chart -> daily points (about 250)
    The site has no daily 10-year chart.

Usage (from the cpr_markov_rl_pipeline folder):
    python steps/te_commodity_chart.py                     # every commodity in config/commodity.yaml
    python steps/te_commodity_chart.py --only gold coal    # page slugs
    python steps/te_commodity_chart.py --force             # re-read files already saved today
    python steps/te_commodity_chart.py --config config/exchange_rates.yaml   # INR and USD exchange rates
    Any Trading Economics page with the same chart works: list it under `pages:` in a config.

Outputs (root = data/market_context/commodity):
    <slug>_10y_weekly.csv / <slug>_1y_daily.csv   date, [week_start,] close, change, pct_change, commodity, symbol,
                                                  span, first_india_session, scraped_at (IST)
    Weekly dates are the week's Friday (the chart's Monday stamp holds the week's last close); see fix_dates().
    commodities.csv                               catalog: slug, label, symbol, file, rows, first_date, last_date
    commodity.log                                 log
"""
import argparse
import json
import logging
import random
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import yaml
from playwright.sync_api import Error as PWError
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from nse_index_history import Blocked, BrowserSession, check_block, rand_between  # noqa: E402
from global_index_history import IST, india_sessions  # noqa: E402

log = logging.getLogger("te_commodity")
HERE = Path(__file__).resolve().parents[1]

# series 1 of the first chart on the page: every point with its date and change
READ_JS = """() => {
  const c = (window.Highcharts && Highcharts.charts || []).filter(Boolean)[0];
  if (!c || !c.series.length) return null;
  const s = c.series[0];
  return (s.options.data || []).map(p => Array.isArray(p) ? {x: p[0], y: p[1]} :
                                     {x: p.x, y: p.y, change: p.change, pct: p.percentChange});
}"""


LOG_NAME = ["commodity.log"]
INDIA_CALENDAR = "data/market_context/index_history/indices_eligible_in_derivatives/nifty_50.csv"


def items(cfg) -> dict:
    """Pages to read: `pages` (any path under base) or, in the commodity config, `commodities`."""
    return cfg.get("pages") or cfg["commodities"]


def fname(slug: str) -> str:
    """File-name stem of a page path: crude-oil -> crude_oil, india/currency -> india_currency."""
    return re.sub(r"[^a-z0-9]+", "_", slug.lower()).strip("_")


def setup_logging(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    for h in (logging.FileHandler(root / LOG_NAME[0], encoding="utf-8"), logging.StreamHandler()):
        h.setFormatter(fmt)
        log.addHandler(h)


def span_years(points) -> float:
    if not points:
        return 0.0
    return (points[-1]["x"] - points[0]["x"]) / (365.25 * 86400 * 1000)


def read_span(page, cfg, button: str, min_years: float, max_years: float):
    """Click the span button (exact label) and wait until the chart shows between min_years and max_years."""
    page.locator("a, button").filter(has_text=re.compile(rf"^\s*{re.escape(button)}\s*$")).first.click()
    end = time.time() + cfg["timing"]["chart_wait_s"]
    pts = None
    while time.time() < end:
        time.sleep(1.5)
        pts = page.evaluate(READ_JS)
        if pts and min_years <= span_years(pts) <= max_years:
            return pts
    raise RuntimeError(f"chart did not show {button}: got {span_years(pts or []):.2f} years")


def to_frame(points, slug, label, symbol, span):
    df = pd.DataFrame(points)
    df["date"] = [datetime.fromtimestamp(x / 1000, tz=timezone.utc).date().isoformat() for x in df["x"]]
    df = df.rename(columns={"y": "close", "pct": "pct_change"})
    for c in ("change", "pct_change"):
        if c not in df:
            df[c] = None
    df = df[["date", "close", "change", "pct_change"]].dropna(subset=["close"])
    df = df.drop_duplicates("date", keep="last").sort_values("date")
    df["commodity"], df["slug"], df["symbol"], df["span"] = label, slug, symbol, span
    return df


def final_at(day: pd.Timestamp) -> pd.Timestamp:
    """A close dated `day` is final once every market has shut: next day 06:00 IST (US close is ~02:30 IST)."""
    return (day + pd.Timedelta(days=1, hours=6)).tz_localize(IST)


def fix_dates(df: pd.DataFrame, weekly: bool, scraped_at: pd.Timestamp, cfg) -> pd.DataFrame:
    """Leakage-safe dates (DQ-06).

    Weekly (10Y chart): the chart stamps each point with the week's Monday, but the value is that week's LAST close
    (Friday, or Thursday when Friday is a holiday). Re-date to the week's Friday, keep the Monday as week_start, and
    drop the newest point when the week was not finished at scrape time (its value is a mid-week price).
    Daily (1Y chart): the same rule drops a point saved before that day's close.
    Both spans: first_india_session = the first NSE session after the point's date. Every series here closes after
    the 15:30 IST equity close (US/Europe, onshore USD/INR and G-sec at 17:00), so a value dated D is usable from
    the next session only."""
    df = df.copy()
    if "scraped_at" in df:          # re-dating a file already fixed: its own scrape time wins over the file time
        scraped_at = pd.Timestamp(df["scraped_at"].iloc[0]).tz_localize(IST)
    df["scraped_at"] = scraped_at.strftime("%Y-%m-%d %H:%M")
    d = pd.to_datetime(df["date"])
    if weekly and "week_start" not in df:
        df.insert(1, "week_start", d.dt.strftime("%Y-%m-%d"))
        d = d - pd.to_timedelta(d.dt.day_of_week, unit="D") + pd.Timedelta(days=4)
        df["date"] = d.dt.strftime("%Y-%m-%d")
    done = d.map(final_at) <= scraped_at
    if (~done).any():
        log.info("dropped %d point(s) not final at scrape time %s: %s", (~done).sum(),
                 scraped_at.strftime("%Y-%m-%d %H:%M"), list(df.loc[~done, "date"]))
    df, d = df[done.values], d[done.values]
    sessions = india_sessions(cfg, d.max().date())
    pos = sessions.searchsorted((d + pd.Timedelta(days=1)).dt.tz_localize(IST))
    df["first_india_session"] = [sessions[i].strftime("%Y-%m-%d") if i < len(sessions) else "" for i in pos]
    return df.reset_index(drop=True)


def redate(cfg):
    """Re-date files saved before this fix, using each file's save time as the scrape time."""
    root = (HERE / cfg["root"]).resolve()
    for slug in items(cfg):
        for sp in cfg["spans"]:
            f = root / f"{fname(slug)}_{sp['suffix']}.csv"
            if not f.exists():
                continue
            scraped = pd.Timestamp(f.stat().st_mtime, unit="s", tz="UTC").tz_convert(IST)
            df = pd.read_csv(f)
            n = len(df)
            df = fix_dates(df, sp["suffix"].endswith("weekly"), scraped, cfg)
            df.to_csv(f, index=False)
            log.info("[%s] %s re-dated: %d -> %d rows, %s .. %s", slug, sp["button"], n, len(df),
                     df["date"].iloc[0], df["date"].iloc[-1])
    catalog(root, cfg)


def scrape_one(session, cfg, ua, slug, label, root, args):
    page = session.context(ua).new_page()
    symbols = []
    page.on("request", lambda r: symbols.append(r.url.split("/markets/")[1].split("?")[0])
            if "charts-api" in r.url and "/markets/" in r.url else None)
    out = []
    try:
        resp = page.goto(cfg["base"] + slug, wait_until="domcontentloaded", timeout=60000)
        check_block(page, resp)
        time.sleep(cfg["timing"]["load_wait_s"])
        for i, sp in enumerate(cfg["spans"]):
            f = root / f"{fname(slug)}_{sp['suffix']}.csv"
            if f.exists() and not args.force and date.fromtimestamp(f.stat().st_mtime) == date.today():
                log.info("[%s] %s already saved today -> skipped", slug, sp["button"])
                out.append(f)
                continue
            if i:
                time.sleep(rand_between(cfg["timing"]["span_gap_s"]))
            pts = read_span(page, cfg, sp["button"], sp["min_years"], sp.get("max_years", 99))
            df = to_frame(pts, slug, label, symbols[-1] if symbols else "", sp["button"])
            df = fix_dates(df, sp["suffix"].endswith("weekly"), pd.Timestamp.now(tz=IST), cfg)
            df.to_csv(f, index=False)
            log.info("[%s] %s: %d points %s .. %s (%s)", slug, sp["button"], len(df), df["date"].iloc[0],
                     df["date"].iloc[-1], df["symbol"].iloc[0])
            out.append(f)
        return out
    except PWError as e:
        raise Blocked(str(e).splitlines()[0])
    finally:
        try:
            page.close()
        except PWError:
            pass


def catalog(root: Path, cfg):
    rows = []
    for slug, label in items(cfg).items():
        for sp in cfg["spans"]:
            f = root / f"{fname(slug)}_{sp['suffix']}.csv"
            if not f.exists():
                rows.append(dict(slug=slug, label=label, span=sp["button"], symbol="", file="", rows=0,
                                 first_date="", last_date=""))
                continue
            d = pd.read_csv(f)
            rows.append(dict(slug=slug, label=label, span=sp["button"], symbol=d["symbol"].iloc[0] if len(d) else "",
                             file=f.name, rows=len(d), first_date=d["date"].min() if len(d) else "",
                             last_date=d["date"].max() if len(d) else ""))
    pd.DataFrame(rows).to_csv(root / cfg.get("catalog", "commodities.csv"), index=False)


def run(cfg, args):
    root = (HERE / cfg["root"]).resolve()
    LOG_NAME[0] = cfg.get("log", "commodity.log")
    setup_logging(root)
    cfg.setdefault("india_calendar", INDIA_CALENDAR)
    if args.redate:
        redate(cfg)
        return
    todo = {k: v for k, v in items(cfg).items() if not args.only or k in args.only}
    if args.only and len(todo) != len(args.only):
        sys.exit(f"unknown slugs {set(args.only) - set(todo)}; known: {list(items(cfg))}")
    failed, ua = [], random.randrange(len(cfg["user_agents"]))
    t = cfg["timing"]
    with sync_playwright() as p:
        session = BrowserSession(p, cfg, args.headless)
        try:
            for n, (slug, label) in enumerate(todo.items(), 1):
                for attempt in range(1, t["attempts"] + 1):
                    try:
                        scrape_one(session, cfg, ua, slug, label, root, args)
                        break
                    except (Blocked, RuntimeError, PWError) as e:
                        log.warning("[%s] attempt %d failed: %s", slug, attempt, str(e).splitlines()[0])
                        session.close()
                        ua += 1
                        time.sleep(min(60, 2 ** attempt * 3) + random.uniform(0, 3))
                else:
                    failed.append(slug)
                if n < len(todo):
                    time.sleep(rand_between(t["page_pause_s"]))
        finally:
            session.close()
    catalog(root, cfg)
    log.info("=== done: %d commodities, failed: %s | catalog: %s ===", len(todo), failed or "none",
             root / cfg.get("catalog", "commodities.csv"))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Commodity price history from Trading Economics charts")
    ap.add_argument("--config", default=str(HERE / "config" / "commodity.yaml"))
    ap.add_argument("--only", nargs="+", help="page slugs, e.g. gold coal")
    ap.add_argument("--force", action="store_true", help="re-read files already saved today")
    ap.add_argument("--headless", action="store_true", help="hide the browser")
    ap.add_argument("--redate", action="store_true", help="no download: re-date saved files (weekly -> week's Friday)")
    a = ap.parse_args()
    with open(a.config, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    run(cfg, a)
