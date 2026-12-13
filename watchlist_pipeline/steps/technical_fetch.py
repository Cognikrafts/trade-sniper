"""
Technical ranking of the fundamentally ranked stocks, using Tapetide price data.  (technical-only file)

Setup:
    pip install requests pandas numpy pyyaml
    set TAPETIDE_TOKEN=tpt_rt_xxxxxxxx           (the token goes ONLY in the environment, not in the config)

Usage (run from the folder that contains market_data/):
    python technical_fetch.py --discover RELIANCE      # 1) FIRST: shows the price response layout + probes for a native technicals endpoint
    python technical_fetch.py --limit 5                # 2) small test run
    python technical_fetch.py                          # 3) ALL fundamentally ranked stocks (1 API call each, cached)
    python technical_fetch.py --date 2026-11-27
    python technical_fetch.py --top 100                # only the 100 best fundamental ranks
    python technical_fetch.py --explain TRENT          # why does a stock get its technical score?

Input   market_data/<date>/fundamental_ranking.csv   (from rank_stocks.py; rows with rank_status == 'ranked')
        Used ONLY for the list of symbols, the company name and peer_group. No fundamental scores are copied.
Output  market_data/<date>/technical_ranking.csv     (technical data only; join to fundamental_ranking.csv on `symbol`)

How it works
  * Tapetide documents a daily price route (GET /v1/stocks/{symbol}/price?days=N) but no technicals route, so
    the daily bars are downloaded (1 API call per stock, cached on disk) and the indicators are computed here:
    SMA 20/50/200, RSI, MACD, Bollinger %B, ATR, ADX/DI, returns, 52-week position, volume trend, delivery %.
  * Four sub-scores (0-100): trend, momentum, volume, risk (calmness). Weights and scoring tables are in
    technical_config.yaml. technical_score = weighted average; technical_rank = 1 for the best.
  * technical_rank_in_sector / technical_sector_ranked: rank among the technically scored stocks of the same
    peer_group, and how many were scored in that group (blank for 'Unclassified'). Named with a technical_ prefix so
    they never collide with rank_in_sector / sector_ranked in fundamental_ranking.csv.
  * A plain trend_label (Strong uptrend ... Downtrend) and a tech_signals column (golden_cross_recent, rsi_overbought ...).
  * If the daily quota runs out the run saves a partial file; rerun tomorrow (cached stocks cost no calls).
  * Merging with the fundamental ranking is a separate step (merge_ranking.py -> rank.csv).
"""
import argparse
import json
import logging
import math
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import numpy as np
import pandas as pd
import requests
import yaml

ROOT = Path("market_data")
log = logging.getLogger("tech")
NAN = math.nan


# =============================================================== small helpers
def isnan(x):
    return x is None or (isinstance(x, float) and math.isnan(x))


def interp(x, table):
    """Piecewise-linear lookup on [[value, score], ...]; clamps outside the ends; NaN stays NaN."""
    if isnan(x):
        return NAN
    xs, ys = zip(*table)
    return float(np.interp(x, xs, ys))


INPUT_NAMES = ("fundamental_ranking.csv", "ranking.csv")     # ranking.csv = older name, accepted as a fallback


def find_input(folder):
    for n in INPUT_NAMES:
        if (folder / n).exists():
            return folder / n
    return None


def latest_date():
    ds = sorted(d.name for d in ROOT.iterdir()
                if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name) and find_input(d))
    return ds[-1] if ds else None


# =============================================================== API client
class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class Fatal(Exception):
    pass


class Client:
    def __init__(self, cfg):
        t = cfg["tapetide"]
        token = os.environ.get(t["token_env"])
        if not token:
            raise Fatal(f"Environment variable {t['token_env']} is not set (set it in the terminal; the config holds "
                        "only the variable's NAME).")
        self.base = t["base_url"].rstrip("/")
        self.timeout, self.retries = t.get("timeout_s", 30), t.get("max_retries", 3)
        self.gap = 60.0 / max(1, t.get("requests_per_minute", 50))
        self.last, self.calls = 0.0, 0
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"

    def get(self, path, **params):
        last_err = None
        for attempt in range(1, self.retries + 1):
            wait = self.gap - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            self.calls += 1
            try:
                r = self.s.get(self.base + path, params=params or None, timeout=self.timeout)
            except requests.RequestException as e:
                last_err = ApiError(0, type(e).__name__)
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 200:
                return r.json()
            msg = r.text[:200]
            try:
                msg = r.json().get("error", {}).get("message", msg)
            except Exception:
                pass
            if r.status_code in (401, 403):
                raise Fatal(f"{r.status_code} {msg} - check the token and that your plan includes API access")
            if r.status_code == 404:
                raise ApiError(404, msg)
            if r.status_code == 429:
                time.sleep(float(r.headers.get("Retry-After", 20)))
                last_err = ApiError(429, msg)
                continue
            last_err = ApiError(r.status_code, msg)
            if r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            raise last_err
        raise last_err or ApiError(0, "unknown error")


def read_quota(client):
    try:
        raw = client.get("/me/usage")
    except ApiError as e:
        log.warning("Quota check skipped (%s)", e)
        return None
    data = raw.get("data") if isinstance(raw, dict) else None
    day = data.get("day") if isinstance(data, dict) and isinstance(data.get("day"), dict) else {}
    if "remaining" in day:
        log.info("API quota remaining today: %s", day["remaining"])
        return day["remaining"]
    log.warning("Could not read quota from /me/usage. Raw response: %s", json.dumps(raw)[:300])
    return None


# =============================================================== price bars: find them in whatever layout the API uses
def iter_tables(obj, depth=0):
    """Yield candidate tables: list-of-dicts, dict-of-equal-length-lists, or {columns: [...], rows: [[...]]}."""
    if depth > 6:
        return
    if isinstance(obj, list):
        if obj and all(isinstance(x, dict) for x in obj):
            yield pd.DataFrame(obj)
        for x in obj[:3]:
            yield from iter_tables(x, depth + 1)
    elif isinstance(obj, dict):
        cols = obj.get("columns") or obj.get("fields")
        rows = next((obj[k] for k in ("rows", "values", "bars", "data") if isinstance(obj.get(k), list)
                     and obj[k] and isinstance(obj[k][0], (list, tuple))), None)
        if isinstance(cols, list) and rows is not None and len(cols) == len(rows[0]):
            yield pd.DataFrame(rows, columns=cols)
        lists = {k: v for k, v in obj.items() if isinstance(v, list) and v and not isinstance(v[0], (dict, list, tuple))}
        if len(lists) >= 4 and len({len(v) for v in lists.values()}) == 1:
            yield pd.DataFrame(lists)
        for v in obj.values():
            yield from iter_tables(v, depth + 1)


def map_columns(df, fields):
    lookup = {str(c).lower(): c for c in df.columns}
    return {canon: next((lookup[c] for c in cands if c in lookup), None) for canon, cands in fields.items()}


def to_datetime(s):
    num = pd.to_numeric(s, errors="coerce")
    if num.notna().mean() > 0.9:
        med = num.median()
        if 1e7 <= med < 1e8:
            return pd.to_datetime(num.astype("Int64").astype(str), format="%Y%m%d", errors="coerce")
        return pd.to_datetime(num, unit="ms" if med > 1e11 else "s", errors="coerce")
    return pd.to_datetime(s, errors="coerce")


def parse_bars(payload, cfg):
    """Daily bars as a DataFrame (date, open, high, low, close, volume, delivery_pct), oldest first, or None."""
    best = None
    for df in iter_tables(payload):
        m = map_columns(df, cfg["price_fields"])
        if m["date"] and m["close"] and (best is None or len(df) > len(best[0])):
            best = (df, m)
    if best is None:
        return None
    df, m = best
    out = pd.DataFrame({"date": to_datetime(df[m["date"]])})
    for k in ("open", "high", "low", "close", "volume", "delivery_pct"):
        out[k] = pd.to_numeric(df[m[k]], errors="coerce") if m[k] else np.nan
    out = out.dropna(subset=["date", "close"])
    out = out[out["close"] > 0].drop_duplicates("date").sort_values("date").reset_index(drop=True)
    for k in ("open", "high", "low"):                 # only close given -> OHLC-based indicators fall back to close
        out[k] = out[k].fillna(out["close"]) if m[k] is None and k != "open" else out[k]
    return out if len(out) >= 5 else None


def cached_bars(client, cfg, refresh, symbol, day):
    raw = Path(cfg["output_raw_dir"]) / day
    f = raw / (re.sub(r"[^A-Za-z0-9_.-]", "_", symbol) + ".json")
    if not refresh and f.exists():
        payload = json.loads(f.read_text(encoding="utf-8"))
        bars = parse_bars(payload, cfg)
        if bars is not None:
            return bars, payload
    t = cfg["tapetide"]
    path = t["price_path"].format(symbol=quote(symbol, safe=""))
    payload = client.get(path, days=t["price_days"])
    bars = parse_bars(payload, cfg)
    if bars is None:
        (raw / "bad").mkdir(parents=True, exist_ok=True)
        (raw / "bad" / f.name).write_text(json.dumps(payload, indent=2)[:200000], encoding="utf-8")
        raise ApiError(200, "price response has no recognisable bars (see raw/bad; run --discover)")
    raw.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(payload), encoding="utf-8")
    return bars, payload


def flatten_numbers(obj, prefix=""):
    """Numeric leaves of a JSON object as {path: value} (bools and lists skipped)."""
    out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(flatten_numbers(v, f"{prefix}{k}_"))
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        out[prefix.rstrip("_")] = float(obj)
    return out


def fetch_native(client, cfg, symbol):
    """Numeric fields of Tapetide's own technicals route (only if technicals_path is set in the config)."""
    path = cfg["tapetide"].get("technicals_path")
    if not path:
        return {}
    payload = client.get(path.format(symbol=quote(symbol, safe="")))
    body = payload.get("data", payload) if isinstance(payload, dict) else payload
    return {f"tt_{re.sub(r'[^A-Za-z0-9_]+', '_', k)}": v for k, v in flatten_numbers(body).items()}


# =============================================================== indicators
def rsi_wilder(close, n):
    d = close.diff()
    ru = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    rd = (-d).clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    out = 100 - 100 / (1 + ru / rd)
    out = out.where(rd != 0, 100.0)
    return out.where(~((ru == 0) & (rd == 0)), 50.0)


def true_range(h, l, c):
    pc = c.shift(1)
    return pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)


def atr_wilder(h, l, c, n):
    return true_range(h, l, c).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def adx_wilder(h, l, c, n):
    up, dn = h.diff(), -l.diff()
    plus_dm = up.where((up > dn) & (up > 0), 0.0)
    minus_dm = dn.where((dn > up) & (dn > 0), 0.0)
    atr = atr_wilder(h, l, c, n)
    pdi = 100 * plus_dm.ewm(alpha=1 / n, adjust=False, min_periods=n).mean() / atr
    mdi = 100 * minus_dm.ewm(alpha=1 / n, adjust=False, min_periods=n).mean() / atr
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi)
    return dx.ewm(alpha=1 / n, adjust=False, min_periods=n).mean(), pdi, mdi


def last(s, back=1):
    return float(s.iloc[-back]) if len(s) >= back and pd.notna(s.iloc[-back]) else NAN


def compute_features(bars, cfg):
    ic, sg = cfg["indicators"], cfg["signals"]
    c, h, l, v = bars["close"], bars["high"], bars["low"], bars["volume"]
    f = {"bars": len(bars), "last_bar_date": bars["date"].iloc[-1].strftime("%Y-%m-%d"), "close": last(c)}
    for n in ic["sma"]:
        f[f"sma{n}"] = last(c.rolling(n).mean())
    sma50, sma200 = c.rolling(50).mean(), c.rolling(200).mean()
    f["dist_sma50_pct"] = (f["close"] / f["sma50"] - 1) * 100 if f["sma50"] == f["sma50"] else NAN
    f["dist_sma200_pct"] = (f["close"] / f["sma200"] - 1) * 100 if f["sma200"] == f["sma200"] else NAN
    s50_now, s50_prev = last(sma50), last(sma50, 21)
    f["sma50_slope_pct"] = (s50_now / s50_prev - 1) * 100 if s50_prev == s50_prev and s50_now == s50_now else NAN

    f["rsi14"] = last(rsi_wilder(c, ic["rsi_period"]))
    fast, slow, sig = ic["macd"]
    macd = c.ewm(span=fast, adjust=False).mean() - c.ewm(span=slow, adjust=False).mean()
    hist = macd - macd.ewm(span=sig, adjust=False).mean()
    f["macd"], f["macd_hist"], f["macd_hist_3ago"] = last(macd), last(hist), last(hist, 4)
    if len(c) < slow + sig:                              # not enough bars for a settled MACD
        f["macd"] = f["macd_hist"] = f["macd_hist_3ago"] = NAN

    bn, bk = ic["bollinger"]
    mid, sd = c.rolling(int(bn)).mean(), c.rolling(int(bn)).std(ddof=0)
    upper, lower = mid + bk * sd, mid - bk * sd
    f["bb_pctb"] = last((c - lower) / (upper - lower))
    f["bb_width_pct"] = last((upper - lower) / mid * 100)

    atr = atr_wilder(h, l, c, ic["atr_period"])
    f["atr_pct"] = last(atr) / f["close"] * 100 if last(atr) == last(atr) else NAN
    adx, pdi, mdi = adx_wilder(h, l, c, ic["adx_period"])
    f["adx14"], f["di_plus"], f["di_minus"] = last(adx), last(pdi), last(mdi)

    for name, n in (("ret_1m_pct", 21), ("ret_3m_pct", 63), ("ret_6m_pct", 126)):
        f[name] = (f["close"] / last(c, n + 1) - 1) * 100 if len(c) > n else NAN
    win = bars.tail(ic["sessions_52w"])
    hi, lo = win["high"].max(), win["low"].min()
    f["high_52w"], f["low_52w"] = float(hi), float(lo)
    f["pct_from_52w_high"], f["pct_above_52w_low"] = (f["close"] / hi - 1) * 100, (f["close"] / lo - 1) * 100

    vol20, vol60 = v.rolling(20).mean(), v.rolling(60).mean()
    f["vol_ratio_20_60"] = last(vol20) / last(vol60) if last(vol60) == last(vol60) and last(vol60) > 0 else NAN
    prev20 = v.iloc[-21:-1].mean() if len(v) > 21 else NAN
    f["vol_today_x"] = last(v) / prev20 if prev20 == prev20 and prev20 > 0 else NAN
    dl = bars["delivery_pct"].tail(20).dropna()
    f["delivery_pct_20d"] = float(dl.mean()) if len(dl) >= 10 else NAN

    # events
    both = (sma50 > sma200) & sma200.notna()
    lb = sg["cross_lookback"]
    flips = both.astype(int).diff().tail(lb)
    f["golden_cross_recent"] = bool((flips == 1).any())
    f["death_cross_recent"] = bool((flips == -1).any())
    mb = sg["macd_cross_lookback"]
    sgn = np.sign(hist).diff().tail(mb)
    f["macd_bull_cross"] = bool(((sgn > 0) & (hist.tail(mb) > 0)).any()) if len(c) >= slow + sig else False
    f["macd_bear_cross"] = bool(((sgn < 0) & (hist.tail(mb) < 0)).any()) if len(c) >= slow + sig else False
    f["max_daily_move"] = float(c.pct_change().abs().tail(260).max())
    return f


# =============================================================== scoring
def trend_score(f, cfg):
    pts, near = cfg["trend_points"], cfg["near_high_pct"]
    rules = {
        "above_sma200": None if isnan(f["sma200"]) else f["close"] > f["sma200"],
        "above_sma50": None if isnan(f["sma50"]) else f["close"] > f["sma50"],
        "sma50_above_sma200": None if isnan(f["sma50"]) or isnan(f["sma200"]) else f["sma50"] > f["sma200"],
        "sma50_rising": None if isnan(f["sma50_slope_pct"]) else f["sma50_slope_pct"] > 0,
        "adx_trend": None if isnan(f["adx14"]) or isnan(f["di_plus"]) else (f["adx14"] >= cfg["adx_min"] and f["di_plus"] > f["di_minus"]),
        "near_52w_high": None if isnan(f["pct_from_52w_high"]) else f["pct_from_52w_high"] >= -near,
    }
    avail = sum(p for k, p in pts.items() if rules.get(k) is not None)
    earned = sum(p for k, p in pts.items() if rules.get(k))
    cov = avail / sum(pts.values())
    return (earned / avail * 100 if avail and cov >= cfg["min_trend_coverage"] else NAN), rules


def momentum_score(f, cfg):
    parts = {}
    parts["rsi"] = interp(f["rsi14"], cfg["rsi_score"])
    if not isnan(f["macd_hist"]):
        hist_up = f["macd_hist"] > f["macd_hist_3ago"] if not isnan(f["macd_hist_3ago"]) else False
        parts["macd"] = 50 * (f["macd_hist"] > 0) + 30 * hist_up + 20 * (f["macd"] > 0)
    rets = [x for x in (f["ret_3m_pct"], f["ret_6m_pct"]) if not isnan(x)]
    if rets:
        parts["returns"] = interp(sum(rets) / len(rets), cfg["returns_score"])
    w = {k: cfg["momentum_weights"][k] for k in parts if not isnan(parts[k])}
    return (sum(parts[k] * w[k] for k in w) / sum(w.values()) if w else NAN), parts


def volume_score(f, cfg):
    parts = [x for x in (interp(f["vol_ratio_20_60"], cfg["vol_ratio_score"]),
                         interp(f["delivery_pct_20d"], cfg["delivery_score"])) if not isnan(x)]
    if not parts:
        return NAN
    s = sum(parts) / len(parts)
    if not isnan(f["ret_1m_pct"]) and f["ret_1m_pct"] < 0 and not isnan(f["vol_ratio_20_60"]) and f["vol_ratio_20_60"] > 1.2:
        s *= cfg["volume_distribution_factor"]               # rising volume while the price falls = selling pressure
    return s


def risk_score(f, cfg):
    parts = [x for x in (interp(f["atr_pct"], cfg["atr_pct_score"]), interp(f["bb_pctb"], cfg["bb_pctb_score"])) if not isnan(x)]
    return sum(parts) / len(parts) if parts else NAN


def trend_label(f, cfg):
    c, s50, s200 = f["close"], f["sma50"], f["sma200"]
    if isnan(s50):
        return "Insufficient history"
    if isnan(s200):                                      # 50-day only
        return "Uptrend (short history)" if c > s50 else "Downtrend (short history)"
    adx = f["adx14"] if not isnan(f["adx14"]) else 0
    if c > s50 > s200 and adx >= 25:
        label = "Strong uptrend"
    elif c > s200 and s50 > s200:
        label = "Uptrend" if c >= s50 else "Pullback in uptrend"
    elif c > s50 and c < s200:
        label = "Recovering (below 200-day)"
    elif c < s200 and s50 < s200:
        label = "Downtrend"
    else:
        label = "Sideways / mixed"
    if not isnan(f["rsi14"]):
        if f["rsi14"] >= cfg["signals"]["overbought_rsi"]:
            label += ", overbought"
        elif f["rsi14"] <= cfg["signals"]["oversold_rsi"]:
            label += ", oversold"
    return label


def signal_tokens(f, cfg, short_history, stale):
    sg = cfg["signals"]
    t = []
    for key in ("golden_cross_recent", "death_cross_recent", "macd_bull_cross", "macd_bear_cross"):
        if f[key]:
            t.append(key)
    if not isnan(f["rsi14"]):
        if f["rsi14"] >= sg["overbought_rsi"]:
            t.append("rsi_overbought")
        elif f["rsi14"] <= sg["oversold_rsi"]:
            t.append("rsi_oversold")
    if not isnan(f["pct_from_52w_high"]) and f["pct_from_52w_high"] >= -sg["near_high_pct"]:
        t.append("near_52w_high")
    if not isnan(f["pct_above_52w_low"]) and f["pct_above_52w_low"] <= sg["near_low_pct"]:
        t.append("near_52w_low")
    if not isnan(f["vol_today_x"]) and f["vol_today_x"] >= sg["volume_surge_x"]:
        t.append("volume_surge")
    if not isnan(f["bb_pctb"]):
        if f["bb_pctb"] > 1:
            t.append("above_upper_band")
        elif f["bb_pctb"] < 0:
            t.append("below_lower_band")
    if f["max_daily_move"] > cfg["indicators"]["jump_threshold"]:
        t.append("price_jump_check_split_bonus")
    if short_history:
        t.append("short_history")
    if stale:
        t.append("stale_data")
    return ";".join(t)


def technical_score(f, cfg):
    tr, rules = trend_score(f, cfg)
    mo, parts = momentum_score(f, cfg)
    vo, ri = volume_score(f, cfg), risk_score(f, cfg)
    rs = f.get("hm_rs_rating", NAN)                 # 0-100 percentile vs all NSE stocks (history_metrics.py)
    subs = {"trend": tr, "momentum": mo, "volume": vo, "risk": ri,
            "relative_strength": NAN if rs is None or isnan(rs) else float(rs)}
    w = {k: cfg["weights"].get(k, 0) for k, v in subs.items() if not isnan(v) and cfg["weights"].get(k, 0)}
    total = sum(subs[k] * w[k] for k in w) / sum(w.values()) if len(w) >= cfg["min_subscores"] else NAN
    return total, subs, {"trend_rules": rules, "momentum_parts": parts}


# =============================================================== discover
def discover(client, cfg, symbol):
    t = cfg["tapetide"]
    sym = quote(symbol, safe="")
    print(f"\n===== DISCOVER {symbol} =====\n\n-- price route: GET {t['price_path'].format(symbol=sym)}?days=30 --")
    payload = client.get(t["price_path"].format(symbol=sym), days=30)
    print("top-level keys:", list(payload.keys()) if isinstance(payload, dict) else type(payload))
    if isinstance(payload, dict) and isinstance(payload.get("meta"), dict):
        print("meta:", json.dumps(payload["meta"])[:300])
    shown = False
    for df in iter_tables(payload):
        print(f"table found: {len(df)} rows, columns = {list(df.columns)}")
        print(df.head(2).to_string())
        shown = True
        break
    if not shown:
        print("NO TABLE FOUND. Start of response:", json.dumps(payload)[:600])
    bars = parse_bars(payload, cfg)
    if bars is None:
        print("\nbars could NOT be parsed with price_fields in technical_config.yaml -> add the real column names there.")
    else:
        m = map_columns(next(iter_tables(payload)), cfg["price_fields"])
        print("\ncolumn mapping:", {k: v for k, v in m.items()})
        print(f"parsed {len(bars)} bars {bars['date'].iloc[0].date()} -> {bars['date'].iloc[-1].date()}")
        print("has volume:", bars["volume"].notna().any(), "| has high/low:", bars["high"].notna().any(),
              "| has delivery %:", bars["delivery_pct"].notna().any())
        print("(a 30-day request returns ~21 sessions; the real run requests", t["price_days"], "days)")

    print("\n-- probing for a native technicals route (errors are not charged) --")
    found = []
    for path in ("/stocks/{s}/technicals", "/stocks/{s}/technical", "/stocks/{s}/indicators", "/stocks/{s}/technical-indicators"):
        try:
            r = client.get(path.format(s=sym))
            print(f"  {path:42} -> 200  keys: {list(r.keys()) if isinstance(r, dict) else type(r)}")
            found.append(path)
        except ApiError as e:
            print(f"  {path:42} -> {e.status}")
    for url in ("/openapi.json", "/openapi.yaml", "/docs/openapi.json"):
        try:
            spec = client.get(url)
            paths = [p for p in (spec.get("paths") or {}) if re.search(r"technic|indicator", p, re.I)]
            print(f"  {url:42} -> 200  technical-looking paths: {paths or 'none'}")
        except ApiError as e:
            print(f"  {url:42} -> {e.status}")
        except Exception as e:                           # not JSON
            print(f"  {url:42} -> not JSON ({type(e).__name__})")
    print("\nIf a technicals route was found, set tapetide.technicals_path in technical_config.yaml "
          "(its numeric fields will be saved as tt_<name> columns for cross-checking)." if found else
          "\nNo native technicals route found: indicators are computed from the daily bars (this script's default).")


# =============================================================== main
OUT_COLS = ["symbol", "name", "peer_group", "technical_rank", "technical_rank_in_sector", "technical_sector_ranked",
            "technical_score", "trend_label", "trend_score", "momentum_score",
            "volume_score", "risk_score", "relative_strength_score", "tech_signals", "tech_close", "last_bar_date", "rsi14", "macd_hist", "adx14",
            "atr_pct", "sma50", "sma200", "dist_sma50_pct", "dist_sma200_pct", "sma50_slope_pct", "bb_pctb",
            "pct_from_52w_high", "pct_above_52w_low", "ret_1m_pct", "ret_3m_pct", "ret_6m_pct", "vol_ratio_20_60",
            "vol_today_x", "delivery_pct_20d", "bars", "tech_status"]


def explain(row_f, scores, detail, symbol):
    print(f"\n===== {symbol} technical breakdown =====")
    print(f"technical score {scores['total']:.1f}   trend {scores['trend']:.1f} | momentum {scores['momentum']:.1f} | "
          f"volume {scores['volume']:.1f} | risk {scores['risk']:.1f}")
    print("\nTREND rules (points earned / not met / no data):")
    for k, v in detail["trend_rules"].items():
        print(f"   {k:22} {'+ met' if v else ('- not met' if v is False else '? no data')}")
    print("\nMOMENTUM parts:", {k: round(v, 1) for k, v in detail["momentum_parts"].items() if not isnan(v)})
    keys = ["close", "sma50", "sma200", "rsi14", "macd_hist", "adx14", "atr_pct", "bb_pctb", "pct_from_52w_high",
            "ret_1m_pct", "ret_3m_pct", "ret_6m_pct", "vol_ratio_20_60", "delivery_pct_20d", "bars"]
    print("\nINDICATORS:", {k: (round(row_f[k], 2) if isinstance(row_f[k], float) else row_f[k]) for k in keys})


def load_history(cfg, day):
    """{symbol: hm_rs_rating} from history_metrics.csv when it exists (else empty: the sub-score stays blank)."""
    p = Path(((cfg.get("history_metrics") or {}).get("csv") or "market_data/{date}/history_metrics.csv")
             .replace("{date}", day))
    if not p.exists():
        log.info("no %s -> relative_strength sub-score blank", p)
        return {}
    h = pd.read_csv(p, usecols=["symbol", "hm_rs_rating"])
    return dict(zip(h["symbol"].astype(str).str.upper(), pd.to_numeric(h["hm_rs_rating"], errors="coerce")))


def run(cfg, args):
    client = Client(cfg)
    if args.discover:
        return discover(client, cfg, args.discover)

    day = args.date or latest_date()
    if not day:
        sys.exit("No market_data/<date>/fundamental_ranking.csv found. Run rank_stocks.py first.")
    rk_path = Path(args.input) if args.input else find_input(ROOT / day)
    if not rk_path or not rk_path.exists():
        sys.exit(f"Not found: {rk_path}")
    rk = pd.read_csv(rk_path)
    rk["symbol"] = rk["symbol"].astype(str).str.strip().str.upper()
    ranked = rk[rk["rank_status"] == "ranked"] if "rank_status" in rk.columns else rk
    if "rank" in ranked.columns:
        ranked = ranked.sort_values("rank")
    ranked = ranked.drop_duplicates("symbol")
    if args.symbols:
        ranked = ranked[ranked["symbol"].isin([s.upper() for s in args.symbols])]
    top = args.top or (cfg.get("input") or {}).get("top_n")        # None = every fundamentally ranked stock
    if top:
        ranked = ranked.head(top)
    if args.limit:
        ranked = ranked.head(args.limit)
    log.info("%d fundamentally ranked stocks from %s (1 API call each, cached)", len(ranked), rk_path)
    remaining = read_quota(client)
    client.calls = 0
    cfg["output_raw_dir"] = str(ROOT / "raw" / "tapetide_price")

    feats, status, stopped = {}, {}, False
    per_symbol = 2 if cfg["tapetide"].get("technicals_path") else 1
    for i, sym in enumerate(ranked["symbol"], 1):
        if isinstance(remaining, (int, float)) and client.calls + per_symbol > remaining:
            log.warning("Daily quota used up after %d stocks. Rerun tomorrow (cached stocks are free).", len(feats))
            stopped = True
            break
        try:
            log.info("[%d/%d] %s", i, len(ranked), sym)
            bars, _ = cached_bars(client, cfg, args.refresh, sym, datetime.now().strftime("%Y-%m-%d"))
            feats[sym] = compute_features(bars, cfg)
            try:
                feats[sym].update(fetch_native(client, cfg, sym))
            except ApiError as e:
                log.warning("%s: native technicals route failed (%s)", sym, e)
            status[sym] = "ok"
        except ApiError as e:
            status[sym] = f"fetch failed: {e}"
            log.warning("%s: %s", sym, e)
    if not feats:
        sys.exit("No price data could be downloaded - run --discover first.")

    hist = load_history(cfg, day)
    for sym, f in feats.items():
        f["hm_rs_rating"] = hist.get(sym, NAN)
    newest = max(pd.Timestamp(f["last_bar_date"]) for f in feats.values())
    rows = []
    for sym, f in feats.items():
        short = f["bars"] < cfg["indicators"]["min_bars"]
        stale = (newest - pd.Timestamp(f["last_bar_date"])).days > cfg["indicators"]["stale_days"]
        total, subs, detail = technical_score(f, cfg)
        r = {**f, "symbol": sym, "technical_score": total, "trend_score": subs["trend"], "momentum_score": subs["momentum"],
             "volume_score": subs["volume"], "risk_score": subs["risk"],
             "relative_strength_score": subs["relative_strength"], "trend_label": trend_label(f, cfg),
             "tech_signals": signal_tokens(f, cfg, short, stale), "tech_close": f.get("close"),
             "tech_status": "ok" if not short else f"short history ({f['bars']} bars): long-term indicators blank"}
        rows.append(r)
        if args.explain and sym == args.explain.upper():
            explain(f, {"total": total, **subs}, detail, sym)
    for sym, s in status.items():
        if s != "ok":
            rows.append({"symbol": sym, "tech_status": s})
    t = pd.DataFrame(rows)

    keep = [c for c in ("symbol", "name", "peer_group") if c in ranked.columns]     # labels only, no fundamental scores
    t = t.merge(ranked[keep], on="symbol", how="left")
    t["technical_rank"] = t["technical_score"].rank(ascending=False, method="min")
    if "peer_group" in t.columns:          # same idea as rank_in_sector / sector_ranked in fundamental_ranking.csv
        grp = t["peer_group"].where(t["peer_group"].notna() & (t["peer_group"] != "Unclassified"))
        t["technical_rank_in_sector"] = t["technical_score"].groupby(grp).rank(ascending=False, method="min")
        t["technical_sector_ranked"] = t["technical_score"].groupby(grp).transform("count").where(grp.notna())
    t = t.sort_values(["technical_rank", "symbol"], na_position="last")
    out = Path(args.out) if args.out else rk_path.parent / "technical_ranking.csv"
    cols_out = [c for c in OUT_COLS if c in t.columns] + sorted(c for c in t.columns if c.startswith("tt_"))
    t[cols_out].round(2).to_csv(out, index=False)

    ok = t["technical_score"].notna()
    log.info("Saved %d rows -> %s | scored: %d | failed: %d%s", len(t), out, int(ok.sum()), int((~ok).sum()),
             " | PARTIAL (quota)" if stopped else "")
    labels = t.loc[ok, "trend_label"].str.replace(r",.*", "", regex=True).value_counts()
    log.info("trend mix: %s", "; ".join(f"{n} {k}" for k, n in labels.items()))
    pd.set_option("display.width", 250)
    pd.set_option("display.max_colwidth", 44)
    cols = ["technical_rank", "symbol", "technical_score", "trend_label", "rsi14", "tech_signals"]
    print("\nTop technical:\n", t.loc[ok, [c for c in cols if c in t.columns]].head(15).round(1).to_string(index=False))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Technical ranking of the fundamentally ranked stocks (Tapetide price data)")
    ap.add_argument("--config", default="technical_config.yaml")
    ap.add_argument("--date", help="folder date YYYY-MM-DD (default: latest folder with fundamental_ranking.csv)")
    ap.add_argument("--input", help="fundamental ranking CSV (default market_data/<date>/fundamental_ranking.csv)")
    ap.add_argument("--out", help="output CSV (default market_data/<date>/technical_ranking.csv)")
    ap.add_argument("--top", type=int, help="only the N best fundamental ranks (default: all ranked stocks)")
    ap.add_argument("--limit", type=int, help="test run: only the first N")
    ap.add_argument("--symbols", nargs="+", help="only these symbols (must be in fundamental_ranking.csv)")
    ap.add_argument("--refresh", action="store_true", help="ignore the on-disk cache of today's downloads")
    ap.add_argument("--discover", metavar="SYMBOL", help="inspect the price response and probe for a technicals route")
    ap.add_argument("--explain", metavar="SYMBOL", help="print the score breakdown for one stock of this run")
    a = ap.parse_args()
    with open(a.config, encoding="utf-8") as fh:
        config = yaml.safe_load(fh)
    try:
        run(config, a)
    except Fatal as e:
        sys.exit(f"ERROR: {e}")
