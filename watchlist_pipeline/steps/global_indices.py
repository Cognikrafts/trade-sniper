"""
World indices (US, Europe, Asia, GIFT Nifty) from the JSON feed behind moneycontrol's global-indices page.

Usage (run from the folder that contains market_data/):
    python global_indices.py --config global.yaml --date 2026-12-11

Output: market_data/<date>/global/global_indices.csv
    key, symbol, name, region, weight, price, change, change_pct, week_change_pct, month_change_pct, state,
    last_updated (IST), fetched_at
Only the indices listed in global.yaml -> indices are kept. A listed index missing from the feed is logged.
"""
import argparse
import logging
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests
import yaml

log = logging.getLogger("global_indices")
IST = timezone(timedelta(hours=5, minutes=30))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")
FIELDS = {"price": "price", "net_change": "change", "percent_change": "change_pct",
          "weekly_per_change": "week_change_pct", "monthly_per_change": "month_change_pct", "state": "state",
          "last_updated": "last_updated", "name": "name"}


def fetch(src):
    headers = {"User-Agent": UA, "Referer": src["referer"], "Accept": "application/json"}
    err = None
    for attempt in range(1, int(src.get("attempts", 3)) + 1):
        try:
            r = requests.get(src["url"], headers=headers, timeout=src.get("timeout_s", 30))
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            err = e
            log.warning("attempt %d failed: %s", attempt, e)
            time.sleep(src.get("retry_wait_s", 10))
    raise SystemExit(f"global indices feed failed: {err}")


def parse(payload):
    """{symbol: {field: value}} from the feed's header + dataList layout."""
    cols = [h["name"] for h in payload["header"]]
    out = {}
    for block in payload.get("dataList") or []:
        for row in block.get("data") or []:
            rec = dict(zip(cols, row))
            rec["heading"] = block.get("heading")
            out[rec["symbol"]] = rec
    return out


def to_num(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="World indices -> market_data/<date>/global/global_indices.csv")
    ap.add_argument("--config", default="global.yaml")
    ap.add_argument("--date", default=date.today().isoformat())
    a = ap.parse_args()
    cfg = yaml.safe_load(open(a.config, encoding="utf-8"))
    date.fromisoformat(a.date)

    feed = parse(fetch(cfg["source"]))
    fetched = datetime.now(IST).isoformat(timespec="seconds")
    rows, missing = [], []
    for key, ic in cfg["indices"].items():
        rec = feed.get(ic["symbol"])
        if rec is None:
            missing.append(f"{key} ({ic['symbol']})")
            continue
        r = {"key": key, "symbol": ic["symbol"], "region": ic["region"], "weight": float(ic.get("weight", 0))}
        for src, dst in FIELDS.items():
            r[dst] = rec.get(src)
        for c in ("price", "change", "change_pct", "week_change_pct", "month_change_pct"):
            r[c] = to_num(r[c])
        ts = to_num(r["last_updated"])
        r["last_updated"] = datetime.fromtimestamp(ts / 1000, IST).isoformat(timespec="seconds") if ts else ""
        r["fetched_at"] = fetched
        rows.append(r)
    if missing:
        log.warning("not in the feed: %s", ", ".join(missing))
    if not rows:
        sys.exit("no configured index found in the feed")

    cols = ["key", "symbol", "name", "region", "weight", "price", "change", "change_pct", "week_change_pct",
            "month_change_pct", "state", "last_updated", "fetched_at"]
    df = pd.DataFrame(rows)[cols]
    out = Path(cfg.get("root", "market_data")) / a.date / "global" / "global_indices.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out, index=False, encoding="utf-8")
    log.info("Saved %s (%d indices)", out, len(df))
    print(df[["key", "region", "price", "change_pct", "week_change_pct", "state"]].to_string(index=False))


if __name__ == "__main__":
    main()
