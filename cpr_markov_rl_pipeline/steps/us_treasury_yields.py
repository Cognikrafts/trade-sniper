"""
US Treasury daily par yield curve (1 Mo ... 30 Yr), years back, from the US Treasury's official yearly CSV files.

Usage (from the cpr_markov_rl_pipeline folder):
    python steps/us_treasury_yields.py              # 10 years (config/rates.yaml)
    python steps/us_treasury_yields.py --years 2

Outputs (root = data/market_context/rates):
    raw/us_treasury_<year>.csv    as published
    us_treasury_yields.csv        date, the maturity columns (percent; us_10y = 10 Yr), available_ist (publish time
                                  in IST), first_india_session (first NSE session after it)
    us_treasury_yields.log
Past years are kept; the current year is fetched again on every run.
"""
import argparse
import logging
import random
import re
import sys
import time
from datetime import date
from io import StringIO
from pathlib import Path

import pandas as pd
import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from global_index_history import india_sessions, year_is_final  # noqa: E402

log = logging.getLogger("us_treasury")
HERE = Path(__file__).resolve().parents[1]


def colname(c: str) -> str:
    """'10 Yr' -> 'us_10y', '1 Mo' -> 'us_1m', '1.5 Month' -> 'us_1_5m'."""
    m = re.match(r"\s*([\d.]+)\s*(Mo|Month|Yr|Year)", c, re.I)
    if not m:
        return c.strip().lower()
    n, u = m.group(1).replace(".", "_"), "m" if m.group(2).lower().startswith("mo") else "y"
    return f"us_{n}{u}"


def run(cfg, args):
    root = (HERE / cfg["root"]).resolve()
    (root / "raw").mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    for h in (logging.FileHandler(root / "us_treasury_yields.log", encoding="utf-8"), logging.StreamHandler()):
        h.setFormatter(fmt)
        log.addHandler(h)
    end = date.today()
    years = range(end.year - int(args.years or cfg["years"]), end.year + 1)
    sess = requests.Session()
    sess.headers["User-Agent"] = cfg["user_agent"]
    for n, y in enumerate(years):
        f = root / "raw" / f"us_treasury_{y}.csv"
        if year_is_final(f, y) and not args.force:
            continue
        if n:
            time.sleep(random.uniform(*cfg["gap_s"]))
        r = sess.get(cfg["url"].format(year=y), timeout=60)
        if r.status_code != 200 or not r.text.startswith("Date"):
            log.error("%d: HTTP %s %r", y, r.status_code, r.text[:80])
            continue
        f.write_text(r.text, encoding="utf-8")
        log.info("%d: %d days", y, r.text.count("\n") - 1)

    frames = [pd.read_csv(f) for f in sorted((root / "raw").glob("us_treasury_*.csv"))]
    df = pd.concat(frames, ignore_index=True)
    df["date"] = pd.to_datetime(df["Date"], format="%m/%d/%Y")
    df = df.drop(columns=["Date"]).rename(columns=colname)
    start = pd.Timestamp(end.year - int(args.years or cfg["years"]), end.month, end.day)
    df = df[df["date"] >= start].drop_duplicates("date").sort_values("date")
    hh, mm = (int(x) for x in cfg["publish_local"].split(":"))
    pub = (df["date"] + pd.Timedelta(hours=hh, minutes=mm)).dt.tz_localize(cfg["publish_tz"]).dt.tz_convert("Asia/Kolkata")
    opens = india_sessions(cfg, end)
    pos = opens.searchsorted(pub, side="right")
    df["available_ist"] = pub.dt.strftime("%Y-%m-%d %H:%M")
    df["first_india_session"] = [opens[i].strftime("%Y-%m-%d") if i < len(opens) else "" for i in pos]
    df["date"] = df["date"].dt.strftime("%Y-%m-%d")
    mats = sorted([c for c in df.columns if c.startswith("us_")],
                  key=lambda c: float(c[3:-1].replace("_", ".")) * (1 if c.endswith("m") else 12))
    df = df[["date"] + mats + ["available_ist", "first_india_session"]]
    df.to_csv(root / "us_treasury_yields.csv", index=False)
    log.info("us_treasury_yields.csv: %d days %s .. %s, 10Y missing on %d days", len(df), df["date"].iloc[0],
             df["date"].iloc[-1], int(df["us_10y"].isna().sum()))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="US Treasury daily par yield curve, years back")
    ap.add_argument("--config", default=str(HERE / "config" / "rates.yaml"))
    ap.add_argument("--years", type=int)
    ap.add_argument("--force", action="store_true", help="re-download past years too")
    a = ap.parse_args()
    run(yaml.safe_load(open(a.config, encoding="utf-8")), a)
