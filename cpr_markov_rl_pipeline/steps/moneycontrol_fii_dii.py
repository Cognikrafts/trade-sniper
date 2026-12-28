"""
FII / DII daily cash-market flows (DR-10) for every session since 2014, from the API behind moneycontrol's FII & DII
page (markets/fii-dii-data/cash). It fills the NSE gap of 27-Apr-2023 .. 3-Nov-2025 (Y7-Y9).

The API answers in protobuf (FiiDiiPackage.FiiDiiCashResponse). No schema is needed: the reply is
    1 status, 2 message, 3 { repeated record { 1 date (yyyy-mm-dd), 2 FII gross purchase, 3 FII gross sales,
    4 FII net, 5 DII gross purchase, 6 DII gross sales, 7 DII net, 8 Nifty close, 9 Nifty previous close,
    10 Nifty change %, 11-13 date labels } }      (amounts in Rs crore, as text with commas)
and a small wire-format reader decodes it. Plain HTTPS, no browser; one request per calendar year.

Usage (from the cpr_markov_rl_pipeline folder):
    python steps/moneycontrol_fii_dii.py

Outputs (root = data/market_context/FII_DII):
    fii_dii_daily.csv     date, fii_buy, fii_sell, fii_net, dii_buy, dii_sell, dii_net (Rs crore), available_ist,
                          first_india_session (NSE releases the figures after the close: day D is usable from the
                          next session), source
    fii_dii_check.csv     every overlapping day vs the NSE files already on disk (net FII and DII, difference)
    raw/fii_dii_<year>.bin  the API replies (past years are not fetched again)
    fii_dii.log
"""
import argparse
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

log = logging.getLogger("fii_dii")
HERE = Path(__file__).resolve().parents[1]
FIELDS = {1: "date", 2: "fii_buy", 3: "fii_sell", 4: "fii_net", 5: "dii_buy", 6: "dii_sell", 7: "dii_net"}


def setup_logging(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    for h in (logging.FileHandler(root / "fii_dii.log", encoding="utf-8"), logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt)
        log.addHandler(h)


# ---------------------------------------------------------------- protobuf wire format (no schema)
def _varint(b: bytes, i: int):
    shift = out = 0
    while True:
        x = b[i]
        i += 1
        out |= (x & 0x7F) << shift
        shift += 7
        if x < 0x80:
            return out, i


def pb_fields(b: bytes):
    """[(field number, wire type, value)] of one message; length-delimited values stay bytes."""
    i, out = 0, []
    while i < len(b):
        key, i = _varint(b, i)
        f, w = key >> 3, key & 7
        if w == 0:
            v, i = _varint(b, i)
        elif w == 2:
            n, i = _varint(b, i)
            v, i = b[i:i + n], i + n
        elif w == 1:
            v, i = b[i:i + 8], i + 8
        elif w == 5:
            v, i = b[i:i + 4], i + 4
        else:
            raise ValueError(f"wire type {w} at byte {i}")
        out.append((f, w, v))
    return out


def decode(blob: bytes) -> pd.DataFrame:
    top = pb_fields(blob)
    status = next((v for f, w, v in top if f == 1 and w == 0), None)
    msg = next((v.decode() for f, w, v in top if f == 2 and w == 2), "")
    if status != 1:
        raise RuntimeError(f"API status {status}: {msg}")
    data = next((v for f, w, v in top if f == 3 and w == 2), b"")
    rows = []
    for f, w, v in pb_fields(data):
        if w != 2:
            continue
        rec = {FIELDS[k]: x.decode() for k, ww, x in pb_fields(v) if ww == 2 and k in FIELDS}
        if len(rec.get("date", "")) == 10:          # skips the trailing non-record entry
            rows.append(rec)
    df = pd.DataFrame(rows, columns=list(FIELDS.values()))
    for c in list(FIELDS.values())[1:]:
        df[c] = pd.to_numeric(df[c].str.replace(",", ""), errors="coerce")
    df["date"] = pd.to_datetime(df["date"])
    return df


# ---------------------------------------------------------------- download
def fetch_year(cfg, sess, raw: Path, year: int) -> pd.DataFrame:
    f = raw / f"fii_dii_{year}.bin"
    if year_is_final(f, year):
        return decode(f.read_bytes())
    url = cfg["api"].format(start=f"{year}-01-01", end=f"{year}-12-31")
    for attempt in range(1, 4):
        try:
            r = sess.get(url, timeout=60)
            r.raise_for_status()
            df = decode(r.content)
            if df.empty and f.exists():
                raise ValueError("empty reply")          # never replace saved data with nothing
            f.write_bytes(r.content)
            time.sleep(random.uniform(*cfg["gap_s"]))
            return df
        except (requests.RequestException, RuntimeError, ValueError) as e:
            log.warning("%d: attempt %d failed: %s", year, attempt, e)
            time.sleep(5 * attempt)
    if (date.today() - date(year, 1, 1)).days <= 10 and not f.exists():
        log.warning("%d: nothing published yet", year)
        return pd.DataFrame(columns=list(FIELDS.values()))
    raise RuntimeError(f"{year}: no data after 3 attempts")


def check(cfg, root: Path, mc: pd.DataFrame) -> pd.DataFrame:
    """Net FII/DII vs the NSE files on disk, on every overlapping day."""
    parts = []
    cf = cfg.get("check_files", {})
    f = root / cf.get("nse_2014_2023", "")
    if f.is_file():
        a = pd.read_csv(f)
        parts.append(pd.DataFrame({"date": pd.to_datetime(a["Date"], format="%d-%b-%Y"), "nse_fii_net": a["Fii"],
                                   "nse_dii_net": a["Dii"], "nse_file": f.name}))
    f = root / cf.get("nse_recent", "")
    if f.is_file():
        b = pd.read_csv(f, encoding="utf-8-sig")
        fc = next(c for c in b.columns if c.startswith("FII net"))
        dc = next(c for c in b.columns if c.startswith("DII net"))
        parts.append(pd.DataFrame({"date": pd.to_datetime(b["Date"]), "nse_fii_net": b[fc], "nse_dii_net": b[dc],
                                   "nse_file": f.name}))
    if not parts:
        return pd.DataFrame()
    n = pd.concat(parts).drop_duplicates("date", keep="last")
    m = mc[["date", "fii_net", "dii_net"]].merge(n, on="date")
    m["fii_diff"] = (m["fii_net"] - m["nse_fii_net"]).round(2)
    m["dii_diff"] = (m["dii_net"] - m["nse_dii_net"]).round(2)
    return m


def run(cfg, args):
    root = (HERE / cfg["root"]).resolve()
    setup_logging(root)
    raw = root / "raw"
    raw.mkdir(exist_ok=True)
    sess = requests.Session()
    sess.headers.update({"User-Agent": cfg["user_agent"], "Referer": cfg["referer"],
                         "Origin": "https://www.moneycontrol.com", "Accept": "application/x-protobuf"})
    frames = []
    for y in range(cfg["first_year"], date.today().year + 1):
        df = fetch_year(cfg, sess, raw, y)
        log.info("%d: %d days%s", y, len(df), f" ({df['date'].min().date()} .. {df['date'].max().date()})" if len(df) else "")
        frames.append(df)
    mc = pd.concat([x for x in frames if len(x)]).drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)
    bad = mc[["fii_net", "dii_net"]].isna().any(axis=1)
    if bad.any():
        log.warning("%d days without a net figure dropped: %s", bad.sum(), list(mc.loc[bad, "date"].dt.date)[:10])
        mc = mc[~bad]

    # leakage: the figures come out after the close (release_ist), so day D is usable from the next session
    hh, mm = (int(x) for x in cfg["release_ist"].split(":"))
    avail = (mc["date"] + pd.Timedelta(hours=hh, minutes=mm)).dt.tz_localize(IST)
    sessions = nse_session_opens(cfg, mc["date"].max().date())
    pos = sessions.searchsorted(avail)
    mc["available_ist"] = avail.dt.strftime("%Y-%m-%d %H:%M")
    mc["first_india_session"] = [sessions[i].strftime("%Y-%m-%d") if i < len(sessions) else "" for i in pos]
    mc["source"] = "moneycontrol"
    mc.to_csv(root / "fii_dii_daily.csv", index=False, date_format="%Y-%m-%d")

    ck = check(cfg, root, mc)
    if len(ck):
        ck.to_csv(root / "fii_dii_check.csv", index=False, date_format="%Y-%m-%d")
        ok = (ck["fii_diff"].abs() <= 1) & (ck["dii_diff"].abs() <= 1)
        log.info("check vs NSE files: %d overlapping days, %d within Rs 1 crore (%.1f%%)", len(ck), ok.sum(),
                 100 * ok.mean())
    log.info("=== done: %d days, %s .. %s -> %s", len(mc), mc["date"].min().date(), mc["date"].max().date(),
             root / "fii_dii_daily.csv")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="FII/DII daily cash flows from moneycontrol")
    ap.add_argument("--config", default=str(HERE / "config" / "fii_dii.yaml"))
    a = ap.parse_args()
    with open(a.config, encoding="utf-8") as fh:
        run(yaml.safe_load(fh), a)
