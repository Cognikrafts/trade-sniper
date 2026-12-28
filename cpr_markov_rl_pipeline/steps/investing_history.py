"""
Daily history from investing.com's historical-data API (the JSON feed behind its "Historical Data" pages): USD/INR
daily for every year, with Brent, the Dollar Index and the India 10Y yield (DR-09; Trading Economics gave weekly
points only before Y10) and GIFT Nifty futures (DR-11;
investing.com's series starts 29-Mar-2021 like the moneycontrol one, so it serves as a cross-check). Plain HTTPS, no
browser; one request per instrument and calendar year. For own research only: investing.com's terms do not allow
redistributing its data.

Usage (from the cpr_markov_rl_pipeline folder):
    python steps/investing_history.py                  # all instruments in config/investing.yaml
    python steps/investing_history.py --only usd_inr

Outputs (root = data/market_context/investing):
    <key>.csv           date, open, high, low, close, volume, pct_change, close_ist (when the bar is final),
                        first_india_session (first NSE session opening after close_ist), key, name
    investing.csv       catalog: key, name, id, rows, first_date, last_date
    raw/<key>_<year>.json   API replies (past years are not fetched again)
    investing.log
"""
import argparse
import json
import logging
import random
import sys
import time
from datetime import date
from pathlib import Path

import pandas as pd
import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from global_index_history import IST, nse_session_opens, year_is_final  # noqa: E402

log = logging.getLogger("investing")
HERE = Path(__file__).resolve().parents[1]


def setup_logging(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    for h in (logging.FileHandler(root / "investing.log", encoding="utf-8"), logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt)
        log.addHandler(h)


def num(s: pd.Series) -> pd.Series:
    return pd.to_numeric(s.astype(str).str.replace(",", "").str.replace("%", ""), errors="coerce")


def fetch_year(cfg, sess, raw: Path, key: str, iid: int, year: int) -> list:
    f = raw / f"{key}_{year}.json"
    if year_is_final(f, year):
        return json.loads(f.read_text(encoding="utf-8")).get("data") or []
    end = min(date(year, 12, 31), date.today())
    url = cfg["api"].format(id=iid, start=f"{year}-01-01", end=end.isoformat())
    for attempt in range(1, 4):
        try:
            r = sess.get(url, timeout=60)
            r.raise_for_status()
            j = r.json()
            if not j.get("data") and (f.exists() or (date.today() - date(year, 1, 1)).days > 10):
                raise ValueError("empty reply")          # never replace saved data with nothing
            f.write_text(json.dumps(j), encoding="utf-8")
            time.sleep(random.uniform(*cfg["gap_s"]))
            return j.get("data") or []
        except (requests.RequestException, ValueError) as e:
            log.warning("[%s] %d: attempt %d failed: %s", key, year, attempt, e)
            time.sleep(5 * attempt)
    raise RuntimeError(f"[{key}] {year}: no data after 3 attempts")


def to_frame(rows: list, key: str, spec: dict, cfg) -> pd.DataFrame:
    d = pd.DataFrame(rows)
    if d.empty:
        return d
    df = pd.DataFrame({"date": pd.to_datetime(d["rowDateTimestamp"].str[:10]),
                       "open": num(d["last_openRaw"] if "last_openRaw" in d else d["last_open"]),
                       "high": num(d["last_maxRaw"] if "last_maxRaw" in d else d["last_max"]),
                       "low": num(d["last_minRaw"] if "last_minRaw" in d else d["last_min"]),
                       "close": num(d["last_closeRaw"] if "last_closeRaw" in d else d["last_close"]),
                       "volume": num(d["volumeRaw"]) if "volumeRaw" in d else None,
                       "pct_change": num(d["change_precent"]) if "change_precent" in d else None})
    df = df.dropna(subset=["close"]).drop_duplicates("date", keep="last").sort_values("date")
    for c in ("open", "high", "low", "close"):
        df[c] = df[c].round(6)
    # when the bar is final, and the first NSE session that opens after that
    plus, hm = spec["close_ist"].split()
    hh, mm = (int(x) for x in hm.split(":"))
    final = (df["date"] + pd.Timedelta(days=int(plus), hours=hh, minutes=mm)).dt.tz_localize(IST)
    sessions = nse_session_opens(cfg, df["date"].max().date())
    pos = sessions.searchsorted(final, side="right")
    df["close_ist"] = final.dt.strftime("%Y-%m-%d %H:%M")
    df["first_india_session"] = [sessions[i].strftime("%Y-%m-%d") if i < len(sessions) else "" for i in pos]
    df["key"], df["name"] = key, spec["name"]
    live = final > pd.Timestamp.now(tz=IST)            # today's bar is still moving: not a final close
    if live.any():
        log.info("[%s] dropped %d bar(s) not final yet: %s", key, live.sum(), list(df.loc[live, "date"].dt.date))
    return df[~live.values].reset_index(drop=True)


def run(cfg, args):
    root = (HERE / cfg["root"]).resolve()
    setup_logging(root)
    raw = root / "raw"
    raw.mkdir(exist_ok=True)
    sess = requests.Session()
    sess.headers.update({"User-Agent": cfg["user_agent"], "domain-id": cfg["domain_id"],
                         "Referer": "https://in.investing.com/", "Origin": "https://in.investing.com",
                         "Accept": "application/json"})
    todo = {k: v for k, v in cfg["instruments"].items() if not args.only or k in args.only}
    cat = []
    for key, spec in todo.items():
        rows = []
        for y in range(cfg["first_year"], date.today().year + 1):
            got = fetch_year(cfg, sess, raw, key, spec["id"], y)
            log.info("[%s] %d: %d days", key, y, len(got))
            rows += got
        df = to_frame(rows, key, spec, cfg)
        df.to_csv(root / f"{key}.csv", index=False, date_format="%Y-%m-%d")
        log.info("[%s] %d days %s .. %s", key, len(df), df["date"].min().date(), df["date"].max().date())
        cat.append(dict(key=key, name=spec["name"], id=spec["id"], rows=len(df),
                        first_date=df["date"].min().date(), last_date=df["date"].max().date()))
    old = root / "investing.csv"
    if old.exists():
        prev = pd.read_csv(old)
        cat = prev[~prev["key"].isin([c["key"] for c in cat])].to_dict("records") + cat
    pd.DataFrame(cat).to_csv(old, index=False)
    log.info("=== done: %s", [c["key"] for c in cat])


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Daily history from investing.com")
    ap.add_argument("--config", default=str(HERE / "config" / "investing.yaml"))
    ap.add_argument("--only", nargs="+", help="instrument keys, e.g. usd_inr")
    a = ap.parse_args()
    with open(a.config, encoding="utf-8") as fh:
        run(yaml.safe_load(fh), a)
