"""
Fundamentals fetcher v2 (Tapetide API) for the symbols in universe.csv.

Setup:
    pip install requests pandas pyyaml
    set TAPETIDE_TOKEN=tpt_rt_xxxxxxxx            (the token goes ONLY in the environment, not in config.yaml)

Usage:
    python fundamentals_fetch.py --date 2026-12-03       # reads/writes market_data/<date>/...  (default: today)
    python fundamentals_fetch.py --discover RELIANCE     # confirm row names (esp. the annual sections)
    python fundamentals_fetch.py --limit 5               # small test run
    python fundamentals_fetch.py                         # full universe (resumes automatically)
    python fundamentals_fetch.py --symbols TCS INFY
    python fundamentals_fetch.py --refresh               # ignore the raw JSON cache

Calls per symbol = 1 quote + 1 per financial section (config) + 1 shareholding  (default 7)
  + 1 per enabled extras dataset (forecasts, earnings_call, events, screener_ratios; see config `extras:`).
Extras have their own cache with a per-dataset TTL, a scope (all / top-N of a ranking csv) and a monthly
call budget guard (`budget:` in config), because the Tapetide plan may allow only ~1,000 calls a month.
    python fundamentals_fetch.py --discover-extras RELIANCE   # probe the extra endpoints, show real layouts
    python fundamentals_fetch.py --calibrate RELIANCE         # units each endpoint really costs (reads /me/usage before/after)
Raw JSON is cached under raw_dir/store (one lasting file per symbol and dataset), so a stopped or quota-limited run
resumes without re-spending calls, and a stock is re-bought only when its cache is stale: quote after
output.cache_ttl_days.quote, statements / shareholding after their ttl OR when NSE shows a newer financial-results /
shareholding filing for the company (corporate_filings from nse_scraper). Statements change four times a year, so
most stocks cost only the daily quote call.

Layout of this file:  utils -> API client -> payload parsing -> calculations -> discover -> main.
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

import pandas as pd
import requests
import yaml

import fundamentals_extras as X

log = logging.getLogger("fund")
NAN = math.nan


# =============================================================== utils
def num(x):
    if x is None or isinstance(x, bool):
        return NAN
    if isinstance(x, (int, float)):
        return float(x)
    try:
        return float(re.sub(r"[,%₹\s]", "", str(x)))
    except ValueError:
        return NAN


def isnan(x):
    return x is None or (isinstance(x, float) and math.isnan(x))


def div(a, b):
    return NAN if isnan(a) or isnan(b) or b == 0 else a / b


def growth(new, old):
    """% change; NaN when the base is zero or negative (meaningless)."""
    return NAN if isnan(new) or isnan(old) or old <= 0 else (new / old - 1) * 100


def cagr(new, old, years):
    return NAN if isnan(new) or isnan(old) or new <= 0 or old <= 0 else ((new / old) ** (1 / years) - 1) * 100


def ttm(vals):
    tail = vals[-4:]
    return NAN if len(tail) < 4 or any(isnan(v) for v in tail) else sum(tail)


def at(vals, back):
    """Value `back` periods from the end (1 = latest), else NaN."""
    return vals[-back] if len(vals) >= back else NAN


def pick(d, keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return None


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
            raise Fatal(f"Environment variable {t['token_env']} is not set (set it in the terminal; "
                        "config.yaml must only contain the variable's NAME).")
        self.base = t["base_url"].rstrip("/")
        self.timeout = t.get("timeout_s", 30)
        self.retries = t.get("max_retries", 3)
        self.gap = 60.0 / max(1, t.get("requests_per_minute", 50))
        self.last = 0.0
        self.calls = 0                       # real HTTP calls made (cache hits are not counted)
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
                delay = float(r.headers.get("Retry-After", 20))
                log.warning("rate limited, sleeping %.0fs", delay)
                time.sleep(delay)
                last_err = ApiError(429, msg)
                continue
            last_err = ApiError(r.status_code, msg)
            if r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            raise last_err
        raise last_err or ApiError(0, "unknown error")


STORE = "store"        # raw_dir/store/<SYMBOL>__<name>.json: one lasting file per symbol and dataset


def cache_kind(name):
    """quote | shareholding | statements: the key used in output.cache_ttl_days."""
    return "statements" if name.startswith("fin_") else name


_DATED = {}


def cache_file(cfg, symbol, name):
    """Newest cached copy: the lasting store, or a dated folder (runs before the store wrote only there)."""
    raw = Path(cfg["output"]["raw_dir"])
    if str(raw) not in _DATED:
        _DATED[str(raw)] = sorted((d for d in raw.glob("????-??-??") if d.is_dir()), reverse=True)
    fname = re.sub(r"[^A-Za-z0-9_.-]", "_", symbol) + f"__{name}.json"
    hits = [p for p in [raw / STORE / fname] + [d / fname for d in _DATED[str(raw)]] if p.exists()]
    return max(hits, key=lambda p: p.stat().st_mtime) if hits else None


def is_fresh(cfg, f, name, filed_at=None):
    """A cached file is reused while it is younger than its ttl and was saved after the last NSE filing that changes
    it (financial results for statements, shareholding pattern for shareholding), plus refresh_lag_days so that
    Tapetide has time to load the new numbers."""
    if f is None:
        return False
    saved = datetime.fromtimestamp(f.stat().st_mtime)
    ttl = (cfg["output"].get("cache_ttl_days") or {}).get(cache_kind(name), 0)
    if (datetime.now() - saved).total_seconds() >= float(ttl) * 86400:
        return False
    if filed_at is not None:
        lag = float(cfg["output"].get("refresh_lag_days", 2))
        if datetime.now() >= filed_at and saved < filed_at + pd.Timedelta(days=lag):
            return False
    return True


def _norm_name(s):
    s = re.sub(r"[^a-z0-9 ]", " ", str(s).lower().replace("&", " and "))
    return " ".join(w for w in s.split() if w not in ("limited", "ltd", "the", "co", "company"))


def filing_times(day_dir: Path):
    """{SYMBOL: {"statements": time, "shareholding": time}}: the newest NSE financial-results and shareholding-pattern
    dissemination times, from the newest corporate_filings scraped up to this run date (nse_scraper). Companies are
    matched by name through reference/EQUITY_L.csv. Missing files (NSE blocked) -> {}: then only the ttl applies."""
    root = day_dir.parent
    eq = root / "reference" / "EQUITY_L.csv"
    if not eq.exists():
        return {}
    e = pd.read_csv(eq)
    e.columns = [c.strip() for c in e.columns]
    by_name = dict(zip(e["NAME OF COMPANY"].map(_norm_name), e["SYMBOL"].astype(str).str.upper()))
    out = {}
    for kind, sub, ncol, tcol in (("statements", "financial_results", "COMPANY NAME", "Exchange Dissemination Time"),
                                  ("shareholding", "shareholding_pattern", "COMPANY", "EXCHANGE DISSEMINATION TIME")):
        files = sorted((p for p in root.glob(f"*/corporate_filings/{sub}/equity.csv") if p.parent.parent.parent.name
                        <= day_dir.name), key=lambda p: p.parent.parent.parent.name)
        if not files:
            log.info("no NSE %s filings found: %s refresh by ttl only", sub, kind)
            continue
        try:
            f = pd.read_csv(files[-1], encoding="utf-8-sig")
            f.columns = [c.strip() for c in f.columns]
            t = pd.to_datetime(f[tcol], format="mixed", dayfirst=True, errors="coerce")
            f = f.assign(sym=f[ncol].map(_norm_name).map(by_name), t=t).dropna(subset=["sym", "t"])
            for sym, tt in f.groupby("sym")["t"].max().items():
                out.setdefault(sym, {})[kind] = tt.to_pydatetime()
            log.info("NSE %s filings (%s): %d companies matched", sub, files[-1].parent.parent.parent.name,
                     f["sym"].nunique())
        except Exception as ex:                              # a changed NSE layout must not stop the fetch
            log.warning("could not read %s (%s: %s): %s refresh by ttl only", files[-1], type(ex).__name__, ex, kind)
    return out


def cached_get(client, cfg, refresh, symbol, name, path, validate=None, soft=None, filed_at=None, **params):
    """GET with an on-disk JSON cache that lasts while is_fresh() says so (see output.cache_ttl_days).
    Empty / unexpected responses are NEVER cached: they are retried once, then saved under raw_dir/bad for
    inspection and reported as an error."""
    raw = Path(cfg["output"]["raw_dir"])
    fname = re.sub(r"[^A-Za-z0-9_.-]", "_", symbol) + f"__{name}.json"
    hit = cache_file(cfg, symbol, name)
    if cfg["output"].get("cache", True) and not refresh and is_fresh(cfg, hit, name, filed_at):
        data = json.loads(hit.read_text(encoding="utf-8"))
        if validate is None or validate(data):
            return data
        log.info("cached %s for %s is empty/invalid -> refetching", name, symbol)
    data = None
    for attempt in (1, 2):
        data = client.get(path, **params)
        if validate is None or validate(data):
            (raw / STORE).mkdir(parents=True, exist_ok=True)
            (raw / STORE / fname).write_text(json.dumps(data), encoding="utf-8")
            return data
        if soft is not None and soft(data):      # the API answered, the data is just not there yet: a retry cannot help
            log.info("%s %s: answered without values (not cached, not retried)", symbol, name)
            return data
        time.sleep(2)
    (raw / "bad").mkdir(parents=True, exist_ok=True)
    (raw / "bad" / fname).write_text(json.dumps(data, indent=2), encoding="utf-8")
    log.warning("%s %s: empty/unexpected response. Start of it: %s", symbol, name, json.dumps(data)[:250])
    raise ApiError(200, "empty or unexpected payload")


def soft_quote(p):
    """Quote found but with no price yet (e.g. no price update for the day): usable for name / 52-week range / market cap."""
    d = p.get("data", p) if isinstance(p, dict) else None
    return isinstance(d, dict) and d.get("found") is not False and bool(d.get("name") or d.get("symbol"))


def valid_quote(p):
    d = p.get("data", p) if isinstance(p, dict) else None
    return isinstance(d, dict) and d.get("found") is not False and d.get("price") is not None


# =============================================================== payload parsing
def find_table(obj):
    """First dict that looks like a statement table ({'periods': [...], 'data': {...}})."""
    if isinstance(obj, dict):
        if "periods" in obj and isinstance(obj.get("data"), dict):
            return obj
        for v in obj.values():
            t = find_table(v)
            if t:
                return t
    elif isinstance(obj, list):
        for v in obj:
            t = find_table(v)
            if t:
                return t
    return None


def find_named(obj, name):
    """Statement table stored under key `name` anywhere in the payload."""
    if isinstance(obj, dict):
        if isinstance(obj.get(name), dict) and "periods" in obj[name]:
            return obj[name]
        for v in obj.values():
            t = find_named(v, name)
            if t:
                return t
    elif isinstance(obj, list):
        for v in obj:
            t = find_named(v, name)
            if t:
                return t
    return None


def table_for(payload, section):
    return find_named(payload, section) or find_table(payload)


def series(table, patterns):
    """(row_name, [values oldest->newest]) for the first row matching any pattern."""
    if not table or not patterns:
        return None, []
    data = table.get("data") or {}
    periods = table.get("periods") or []
    rows = table.get("row_order") or list(data.keys())
    for pat in patterns:
        rx = re.compile(pat, re.I)
        for r in rows:
            if rx.search(str(r)) and isinstance(data.get(r), dict):
                return r, [num(data[r].get(p)) for p in periods]
    return None, []


def last_availability(table):
    """(available_from, basis) for the newest period."""
    av = (table or {}).get("availability")
    items = av if isinstance(av, list) else (list(av.values()) if isinstance(av, dict) else [])
    items = [i for i in items if isinstance(i, dict)]
    if not items:
        return None, None
    periods = (table or {}).get("periods") or []
    if periods:
        for i in items:
            if i.get("period") == periods[-1]:
                return i.get("available_from"), i.get("basis")
    return items[-1].get("available_from"), items[-1].get("basis")


# =============================================================== calculations
OUT_COLS = [
    "symbol", "name", "is_financial", "attention_count", "lists",
    "close", "close_source", "price_api", "market_cap_cr", "high_52w", "low_52w",
    "eps_ttm", "eps_basis", "pat_ttm_cr", "revenue_ttm_cr", "ebitda_ttm_cr",
    "implied_exceptional_ttm", "one_off_flag",
    "pe", "pe_api", "pe_vs_api_pct", "pb", "pb_api", "pb_vs_api_pct",
    "ev_cr", "ev_includes_cash", "ev_ebitda", "peg", "eps_cagr_3y", "rev_cagr_3y",
    "roe_ttm", "roe_3y", "roce_ttm", "roce_reported", "opm_latest", "opm_4q_ago",
    "de_ratio", "debt_latest", "debt_1y_ago", "interest_coverage", "cfo_to_pat",
    "promoter_pct", "promoter_chg_q", "fii_pct", "fii_chg_q", "dii_pct", "dii_chg_q",
    "pat_yoy_q0", "pat_yoy_q1", "pat_yoy_q2", "pat_yoy_q3", "rev_yoy_q0",
    "last_results_date", "last_results_basis", "quarters_available", "annual_periods_available",
    "source", "fetched_at", "api_errors", "missing_fields",
] + X.EXTRA_COLS
KEY_FIELDS = ["eps_ttm", "pe", "pb", "ev_ebitda", "peg", "roe_ttm", "roe_3y", "roce_ttm", "opm_latest",
              "de_ratio", "pat_yoy_q0", "cfo_to_pat", "promoter_pct", "last_results_date"]
FINANCIAL_BLANKED = ["ev_cr", "ev_ebitda", "de_ratio", "interest_coverage", "roce_ttm", "peg",
                     "implied_exceptional_ttm", "one_off_flag"]


def quote_block(out, quote_payload, uni, cfg):
    qf = cfg["quote_fields"]
    qd = (quote_payload or {}).get("data", quote_payload or {})
    out["name"] = pick(qd, qf["name"]) or uni.get("name", "")
    out["pe_api"] = num(pick(qd, qf["pe_ttm"]))
    out["pb_api"] = num(pick(qd, qf["pb"]))
    out["high_52w"] = num(pick(qd, qf["high_52w"]))
    out["low_52w"] = num(pick(qd, qf["low_52w"]))
    out["price_api"] = num(pick(qd, qf["price"]))
    out["market_cap_cr"] = num(pick(qd, qf["market_cap"])) * cfg.get("market_cap_to_crore", 1.0)
    p = num(uni.get("price"))
    out["close"], out["close_source"] = (p, "universe.csv") if not isnan(p) else (out["price_api"], "api quote")
    text = f"{out['name']} {pick(qd, qf['sector']) or ''} {pick(qd, qf['industry']) or ''}"
    out["is_financial"] = bool(re.search(cfg.get("financial_sector_regex", "$^"), text, re.I))


def quarterly_block(out, t, R, cfg):
    s = lambda k: series(t, R[k])[1]
    rev, op, opm, oi, intr, dep, pbt, pat, eps = (s(k) for k in (
        "revenue", "operating_profit", "opm_pct", "other_income", "interest",
        "depreciation", "pbt", "net_profit", "eps"))
    out["quarters_available"] = len((t or {}).get("periods", []))
    out["eps_ttm"], out["pat_ttm_cr"] = ttm(eps), ttm(pat)
    out["revenue_ttm_cr"], out["ebitda_ttm_cr"] = ttm(rev), ttm(op)
    for k in range(4):
        out[f"pat_yoy_q{k}"] = growth(at(pat, 1 + k), at(pat, 5 + k))
    out["rev_yoy_q0"] = growth(at(rev, 1), at(rev, 5))
    out["opm_latest"] = at(opm, 1) if opm else div(at(op, 1), at(rev, 1)) * 100
    out["opm_4q_ago"] = at(opm, 5) if opm else div(at(op, 5), at(rev, 5)) * 100
    out["last_results_date"], out["last_results_basis"] = last_availability(t)

    # No 'exceptional items' row exists, so derive it: PBT minus what the operating lines imply.
    n = min(len(x) for x in (op, oi, intr, dep, pbt)) if all((op, oi, intr, dep, pbt)) else 0
    implied = [pbt[-n + i] - (op[-n + i] + oi[-n + i] - intr[-n + i] - dep[-n + i]) for i in range(n)] if n else []
    out["implied_exceptional_ttm"] = ttm(implied)
    thr = cfg.get("one_off_threshold", 0.10)
    out["one_off_flag"] = bool(not isnan(out["implied_exceptional_ttm"]) and not isnan(out["pat_ttm_cr"])
                               and out["pat_ttm_cr"] != 0
                               and abs(out["implied_exceptional_ttm"]) > thr * abs(out["pat_ttm_cr"]))
    return pat, dep, intr, out["ebitda_ttm_cr"]


def annual_block(out, tables, R, pat_ttm, ebitda_ttm, dep, intr, price):
    pl, bs, cf, ra = (tables.get(k) for k in ("profit_loss", "balance_sheet", "cash_flow", "ratios"))
    _, a_rev = series(pl, R["profit_loss"]["revenue"])
    _, a_pat = series(pl, R["profit_loss"]["net_profit"])
    _, a_eps = series(pl, R["profit_loss"]["eps"])
    out["annual_periods_available"] = len((pl or {}).get("periods", []))
    out["eps_cagr_3y"] = cagr(at(a_eps, 1), at(a_eps, 4), 3)
    out["rev_cagr_3y"] = cagr(at(a_rev, 1), at(a_rev, 4), 3)

    _, eq = series(bs, R["balance_sheet"]["equity_capital"])
    _, res = series(bs, R["balance_sheet"]["reserves"])
    _, debt = series(bs, R["balance_sheet"]["borrowings"])
    _, cash = series(bs, R["balance_sheet"]["cash"])
    n = min(len(eq), len(res))
    networth = [eq[-n + i] + res[-n + i] for i in range(n)] if n else []
    nw, debt_now = at(networth, 1), at(debt, 1)
    out["debt_latest"], out["debt_1y_ago"] = debt_now, at(debt, 2)

    _, cfo = series(cf, R["cash_flow"]["cfo"])
    out["cfo_to_pat"] = div(at(cfo, 1), at(a_pat, 1))
    out["roce_reported"] = at(series(ra, R["ratios"]["roce_reported"])[1], 1)

    mcap = out["market_cap_cr"]
    cash_now = at(cash, 1)
    out["ev_includes_cash"] = not isnan(cash_now)
    out["ev_cr"] = mcap + (0 if isnan(debt_now) else debt_now) - (0 if isnan(cash_now) else cash_now)
    out["pb"] = div(mcap, nw) if not isnan(nw) and nw > 0 else NAN
    out["ev_ebitda"] = div(out["ev_cr"], ebitda_ttm) if not isnan(ebitda_ttm) and ebitda_ttm > 0 else NAN
    out["roe_ttm"] = div(pat_ttm, nw) * 100 if not isnan(nw) and nw > 0 else NAN
    k3 = len(a_pat) >= 3 and len(networth) >= 3
    roes = [div(a_pat[-1 - i], networth[-1 - i]) for i in range(3)] if k3 else []
    out["roe_3y"] = sum(roes) / 3 * 100 if roes and not any(isnan(x) for x in roes) else NAN
    dep_ttm, intr_ttm = ttm(dep), ttm(intr)
    ebit_ttm = ebitda_ttm - dep_ttm if not isnan(ebitda_ttm) and not isnan(dep_ttm) else NAN
    capital = nw + debt_now if not isnan(nw) and not isnan(debt_now) else NAN
    out["roce_ttm"] = div(ebit_ttm, capital) * 100
    out["de_ratio"] = div(debt_now, nw)
    out["interest_coverage"] = div(ebit_ttm, intr_ttm)


def ownership_block(out, t, R):
    for key, col in (("promoter", "promoter"), ("fii", "fii"), ("dii", "dii")):
        v = series(t, R["shareholding"][key])[1]
        out[f"{col}_pct"] = at(v, 1)
        out[f"{col}_chg_q"] = at(v, 1) - at(v, 2) if len(v) >= 2 else NAN


def compute(symbol, uni, cfg, quote_payload, tables, api_errors, extras=None):
    R = cfg["rows"]
    out = {c: NAN for c in OUT_COLS}
    out.update(symbol=symbol, source="tapetide", fetched_at=datetime.now().isoformat(timespec="seconds"),
               eps_basis=cfg.get("declared_basis", "unverified"), api_errors=";".join(api_errors),
               attention_count=uni.get("attention_count", NAN), lists=uni.get("lists", ""))
    quote_block(out, quote_payload, uni, cfg)
    pat, dep, intr, ebitda_ttm = quarterly_block(out, tables.get("quarterly"), R["quarterly"], cfg)
    ownership_block(out, tables.get("shareholding"), R)
    annual_block(out, tables, R, out["pat_ttm_cr"], ebitda_ttm, dep, intr, out["close"])

    eps, price = out["eps_ttm"], out["close"]
    out["pe"] = div(price, eps) if not isnan(eps) and eps > 0 else NAN
    out["peg"] = div(out["pe"], out["eps_cagr_3y"]) if out["eps_cagr_3y"] > 0 else NAN
    out["pe_vs_api_pct"] = (out["pe"] / out["pe_api"] - 1) * 100 if not isnan(out["pe"]) and out["pe_api"] else NAN
    out["pb_vs_api_pct"] = (out["pb"] / out["pb_api"] - 1) * 100 if not isnan(out["pb"]) and out["pb_api"] else NAN

    if out["is_financial"]:
        for c in FINANCIAL_BLANKED:
            out[c] = NAN if c != "one_off_flag" else False
    out["missing_fields"] = ";".join(f for f in KEY_FIELDS if isnan(out[f]) or out[f] in ("", None))
    if extras:
        out.update({k: v for k, v in extras.items() if k in out})
        # trailing-vs-forward cross checks, only when both sides exist
    out["extras_status"] = ";".join(e for e in api_errors if e.split(":")[0] in X.DATASETS or e.startswith(("forecasts", "earnings_call", "events", "screener")))
    return out


# =============================================================== discover
def discover(client, cfg, symbol):
    sym = quote(symbol, safe="")
    out_dir = Path(cfg["output"]["raw_dir"]) / "discover"
    out_dir.mkdir(parents=True, exist_ok=True)
    calls = {"quote": (f"/stocks/{sym}/quote", {}), "shareholding": (f"/stocks/{sym}/shareholding", {})}
    for s in cfg["financial_sections"]:
        calls[s] = (f"/stocks/{sym}/financials", {"section": s})

    payloads, tables = {}, {}
    for name, (path, params) in calls.items():
        try:
            payloads[name] = client.get(path, **params)
            (out_dir / f"{symbol}__{name}.json").write_text(json.dumps(payloads[name], indent=2), encoding="utf-8")
        except ApiError as e:
            print(f"\n[{name}] FAILED: {e}")
            continue
        tables[name] = table_for(payloads[name], name) if name != "quote" else None

    print("\n===== QUOTE =====")
    print(json.dumps((payloads.get("quote") or {}).get("data"), indent=2)[:1200])

    print("\n===== STATEMENTS: row names found =====")
    for name, t in tables.items():
        if name == "quote":
            continue
        if not t:
            top = list(payloads[name].keys()) if isinstance(payloads.get(name), dict) else type(payloads.get(name))
            print(f"\n[{name}] NO TABLE FOUND. Top-level keys of the response: {top}")
            continue
        per = t.get("periods", [])
        print(f"\n[{name}] {len(per)} periods ({per[:1]} ... {per[-1:]})")
        print("  rows:", t.get("row_order") or list((t.get("data") or {}).keys()))

    print("\n===== CONFIG PATTERN MATCHES =====")
    for sect, fields in cfg["rows"].items():
        for field, pats in fields.items():
            row, vals = series(tables.get(sect), pats)
            res = f"-> '{row}'  latest={vals[-1] if vals else None}" if row else "-> NOT FOUND (edit rows: in config.yaml)"
            print(f"  {sect}.{field:18s} {res}")
    print(f"\nRaw JSON saved in {out_dir}. Copy exact row names from there into config.yaml if anything is NOT FOUND.")


# =============================================================== main
def fill_date(o, date):
    """Replace {date} in every string of the config (paths, csv names)."""
    if isinstance(o, str):
        return o.replace("{date}", date)
    if isinstance(o, dict):
        return {k: fill_date(v, date) for k, v in o.items()}
    if isinstance(o, list):
        return [fill_date(v, date) for v in o]
    return o


def read_quota(client):
    """(remaining today, remaining this month) from the API's own /me/usage; None where it does not say."""
    try:
        raw = client.get("/me/usage")
    except ApiError as e:
        log.warning("Quota check skipped (%s)", e)
        return None, None
    data = raw.get("data") if isinstance(raw, dict) else None

    def left(block):
        if not isinstance(block, dict):
            return None
        if isinstance(block.get("remaining"), (int, float)):
            return block["remaining"]
        if isinstance(block.get("limit"), (int, float)) and isinstance(block.get("used"), (int, float)):
            return block["limit"] - block["used"]
        return None

    day = left(data.get("day")) if isinstance(data, dict) else None
    month = left(data.get("month")) if isinstance(data, dict) else None
    if day is None and month is None:
        log.warning("Could not read quota from /me/usage. Raw response: %s", json.dumps(raw)[:300])
    else:
        log.info("API quota remaining: today %s | this month %s", day, month)
    return day, month


def usage_snapshot(client):
    """(remaining today, remaining this month) straight from /me/usage (a free call). None where unknown."""
    try:
        raw = client.get("/me/usage")
    except ApiError:
        return None, None
    data = raw.get("data") if isinstance(raw, dict) else None

    def left(block):
        if not isinstance(block, dict):
            return None
        if isinstance(block.get("remaining"), (int, float)):
            return block["remaining"]
        if isinstance(block.get("limit"), (int, float)) and isinstance(block.get("used"), (int, float)):
            return block["limit"] - block["used"]
        return None
    return (left(data.get("day")), left(data.get("month"))) if isinstance(data, dict) else (None, None)


def calibrate(client, cfg, symbol):
    """Call every endpoint once for one symbol and read /me/usage before and after each call, to see how many
    quota units each endpoint really costs (the dashboard counts units, not HTTP calls)."""
    sym = quote(symbol, safe="")
    X_cfg = cfg.get("extras", {})
    plan = [("quote", f"/stocks/{sym}/quote", {}), ("shareholding", f"/stocks/{sym}/shareholding", {})]
    plan += [(f"financials:{s}", f"/stocks/{sym}/financials", {"section": s}) for s in cfg["financial_sections"]]
    for name in X.DATASETS:
        dc = X_cfg.get(name) or {}
        if dc.get("path"):
            plan.append((f"extras:{name}", dc["path"].replace("{symbol}", sym), dc.get("params") or {}))
    d0, _ = usage_snapshot(client)
    if d0 is None:
        print("/me/usage did not report a daily 'remaining' figure - cannot calibrate.")
        return
    print(f"\nUnits remaining today before: {d0}\n{'endpoint':28} {'units charged':>14}   (a failed call should show 0)")
    total = 0
    for name, path, params in plan:
        before, _ = usage_snapshot(client)
        try:
            client.get(path, **params)
            status = ""
        except ApiError as e:
            status = f"  [{e.status}]"
        time.sleep(1.0)                                   # the counter may lag a moment
        after, _ = usage_snapshot(client)
        cost = (before - after) if before is not None and after is not None else None
        total += cost or 0
        print(f"{name:28} {cost if cost is not None else '?':>14}{status}")
    print(f"{'TOTAL':28} {total:>14}   for {len(plan)} calls on {symbol}")
    print("If a number is larger than 1, or the total is higher than the call count, the dashboard counts more units "
          "than HTTP calls. Anything else you do meanwhile (Claude/MCP queries, another script) also moves this counter.")


def run(cfg, args):
    client = Client(cfg)
    remaining, month_remaining = read_quota(client)
    client.calls = 0
    keep_today = int((cfg.get("budget") or {}).get("daily_reserve", 0) or 0)
    if isinstance(remaining, (int, float)) and keep_today and not (args.discover or args.discover_extras or args.calibrate):
        log.info("daily reserve: %d calls kept for later steps (technical) -> %d usable now", keep_today,
                 max(0, remaining - keep_today))
        remaining = max(0, remaining - keep_today)
    if args.discover:
        return discover(client, cfg, args.discover)
    if args.discover_extras:
        return X.discover_extras(client, cfg, args.discover_extras)
    if args.calibrate:
        return calibrate(client, cfg, args.calibrate)

    inp = cfg["input"]
    uni = pd.read_csv(inp["universe_csv"])
    scol = inp["symbol_column"]
    if scol not in uni.columns:
        sys.exit(f"Column '{scol}' not in {inp['universe_csv']}: {list(uni.columns)}")
    uni[scol] = uni[scol].astype(str).str.strip().str.upper()
    uni = uni.drop_duplicates(scol)
    if args.symbols:
        uni = uni[uni[scol].isin([s.upper() for s in args.symbols])]
    if args.limit:
        uni = uni.head(args.limit)
    sections = cfg["financial_sections"]
    xc = cfg.get("extras", {})
    per_symbol = 2 + len(sections) + (X.extras_cost(cfg) if xc.get("enabled") else 0)
    extras_on = bool(xc.get("enabled")) and X.extras_cost(cfg) > 0 and not args.no_extras
    extras_scope = None
    if extras_on and xc.get("scope_csv") and xc.get("scope_top_n"):
        scope_path = Path(xc["scope_csv"])
        if not scope_path.exists():
            # today's ranking does not exist yet (it is built from this script's output). Use the newest earlier ranking.
            older = sorted(scope_path.parent.parent.glob(f"*/{scope_path.name}"), key=lambda q: q.parent.name)
            older = [q for q in older if q.parent.name < scope_path.parent.name] or older
            if older:
                log.warning("%s not found -> extras use the most recent earlier ranking: %s", scope_path, older[-1])
                scope_path = older[-1]
            else:
                log.warning("%s not found and no earlier ranking exists -> extras SKIPPED this run (spending them on the whole "
                            "universe would burn the monthly budget). Run merge_bhavcopy.py, merge_reference.py and "
                            "rank_stocks.py first, then run this script again.", scope_path)
                extras_on = False
        if extras_on:
            sc = pd.read_csv(scope_path)
            extras_scope = set(sc[scol if scol in sc.columns else "symbol"].astype(str).str.upper().head(int(xc["scope_top_n"])))
            log.info("extras limited to the top %d symbols of %s", len(extras_scope), scope_path)
    bud = cfg.get("budget", {})
    month_limit = bud.get("monthly_limit")
    month_reserve = bud.get("reserve", 20)
    base_used = X.month_used(cfg)
    # The API's own monthly figure is the authority. The local counter + monthly_limit are only a fallback for when
    # /me/usage does not report a monthly number.
    if month_remaining is not None:
        month_avail = month_remaining - month_reserve
        log.info("Monthly budget from the API: %s left (reserve %d)", month_remaining, month_reserve)
    elif month_limit:
        month_avail = month_limit - month_reserve - base_used
        log.info("Monthly budget (local counter): %d used of %d (reserve %d)", base_used, month_limit, month_reserve)
    else:
        month_avail = None
    pcol = inp.get("price_column")
    log.info("%d symbols x up to %d calls = up to %d calls (cached symbols are free)",
             len(uni), per_symbol, len(uni) * per_symbol)

    filed = filing_times(Path(inp["universe_csv"]).parent) if cfg["output"].get("refresh_on_filings", True) else {}
    rows, full_rows, stopped_early = [], [], False
    try:
        for i, (_, r) in enumerate(uni.iterrows(), 1):
            sym, sq = r[scol], quote(r[scol], safe="")
            if isinstance(remaining, (int, float)) and client.calls + per_symbol > remaining:
                log.warning("Daily quota nearly used up after %d symbols. Stopping; rerun tomorrow "
                            "(finished symbols are cached and cost nothing).", len(rows))
                stopped_early = True
                break
            errs = []
            do_extras = extras_on and (extras_scope is None or sym in extras_scope)
            base_cached = all(is_fresh(cfg, cache_file(cfg, sym, n), n, filed.get(sym, {}).get(cache_kind(n)))
                              for n in ["quote", "shareholding"] + [f"fin_{s}" for s in sections])
            if month_avail is not None and not (base_cached and (not do_extras or X.extras_cached(cfg, sym))):
                need = per_symbol if do_extras else 2 + len(sections)
                if client.calls + need > month_avail:
                    log.warning("Monthly call budget reached (%d calls this run, %d available after the reserve). Stopping; "
                                "cached symbols stay free.", client.calls, month_avail)
                    stopped_early = True
                    break

            def safe(name, path, validate=None, **params):
                try:
                    return cached_get(client, cfg, args.refresh, sym, name, path, validate,
                                      filed_at=filed.get(sym, {}).get(cache_kind(name)), **params)
                except ApiError as e:
                    errs.append(f"{name}:{'empty' if e.status == 200 else e.status}")
                    return None

            log.info("[%d/%d] %s", i, len(uni), sym)
            quote_payload = safe("quote", f"/stocks/{sq}/quote", valid_quote, soft=soft_quote)
            if quote_payload is not None and not valid_quote(quote_payload):
                errs.append("quote:no_price")
            tables = {s: table_for(safe(f"fin_{s}", f"/stocks/{sq}/financials",
                                        lambda p, s=s: table_for(p, s) is not None, section=s), s)
                      for s in sections}
            tables["shareholding"] = find_table(safe("shareholding", f"/stocks/{sq}/shareholding",
                                                     lambda p: find_table(p) is not None))
            uni_row = {"attention_count": r.get("attention_count", NAN), "lists": r.get("lists", ""),
                       "name": r.get("name", ""), "price": r.get(pcol, NAN) if pcol else NAN}
            xcols = {}
            if do_extras:
                close_px = uni_row["price"]
                if isnan(num(close_px)) and isinstance(quote_payload, dict):
                    close_px = pick(quote_payload.get("data", quote_payload), cfg["quote_fields"]["price"])
                xcols, full = X.fetch_extras(client, cfg, args.refresh, sym, sq, num(close_px), errs)
                if full:
                    full_rows.append({"symbol": sym, **full})
            rows.append(compute(sym, uni_row, cfg, quote_payload, tables, errs, xcols))
    except KeyboardInterrupt:
        log.warning("Interrupted - saving what has been fetched so far.")

    if not rows:
        sys.exit("No rows produced.")
    df = pd.DataFrame(rows, columns=OUT_COLS)
    outp = Path(cfg["output"]["csv"])
    outp.parent.mkdir(parents=True, exist_ok=True)
    df.round(2).to_csv(outp, index=False)
    log.info("Saved %d rows -> %s%s", len(df), outp, " (PARTIAL: quota/budget stop)" if stopped_early else "")
    if full_rows:
        fp = outp.with_name("fundamentals_screener_full.csv")
        new = pd.DataFrame(full_rows)
        if fp.exists():                                   # keep symbols from earlier runs (e.g. a --limit test run)
            old = pd.read_csv(fp)
            new = pd.concat([old[~old["symbol"].isin(new["symbol"])], new], ignore_index=True)
        new.round(4).to_csv(fp, index=False)
        log.info("Saved full screener ratio set (%d symbols) -> %s", len(full_rows), fp)
    day_end, month_end = usage_snapshot(client)
    if remaining is not None and day_end is not None:
        log.info("Tapetide quota used by this run: %s units (this script made %d HTTP calls; other use of the same token "
                 "- Claude/MCP, other scripts - is counted too)", remaining - day_end, client.calls)
    used = X.add_month_used(cfg, client.calls)
    log.info("API calls this run: %d | this month (counted by this script): %d%s", client.calls, used,
             f" of {month_limit}" if month_limit else "")

    print("\nField coverage (% of symbols with a value):")
    print(df[KEY_FIELDS].notna().mean().mul(100).round(0).astype(int).to_string())
    bad = df[df["api_errors"] != ""][["symbol", "api_errors"]]
    if len(bad):
        print("\nSymbols with API errors (':empty' = HTTP 200 but no usable data):\n", bad.to_string(index=False))
        print(f"\nEmpty responses are saved in {Path(cfg['output']['raw_dir']) / 'bad'} - open one and send me its start.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Fetch fundamentals from Tapetide for universe.csv")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"),
                    help="run date YYYY-MM-DD; fills {date} in config paths (default: today)")
    ap.add_argument("--discover", metavar="SYMBOL", help="inspect the API response for one symbol and exit")
    ap.add_argument("--limit", type=int, help="only the first N symbols (test run)")
    ap.add_argument("--symbols", nargs="+", help="only these symbols")
    ap.add_argument("--refresh", action="store_true", help="ignore the raw JSON cache")
    ap.add_argument("--discover-extras", metavar="SYMBOL", help="probe forecasts/earnings-call/events/screener endpoints and exit")
    ap.add_argument("--calibrate", metavar="SYMBOL", help="measure the quota units each endpoint really costs for one symbol and exit")
    ap.add_argument("--no-extras", action="store_true", help="skip the extra datasets this run")
    a = ap.parse_args()
    with open(a.config, encoding="utf-8") as fh:
        config = yaml.safe_load(fh)
    try:
        datetime.strptime(a.date, "%Y-%m-%d")
    except ValueError:
        sys.exit(f"--date must be YYYY-MM-DD, got '{a.date}'")
    config = fill_date(config, a.date)
    try:
        run(config, a)
    except Fatal as e:
        sys.exit(f"ERROR: {e}")