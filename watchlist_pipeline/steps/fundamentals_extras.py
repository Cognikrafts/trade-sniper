"""
Extra Tapetide datasets for fundamentals_fetch.py: analyst forecasts, earnings-call summary,
events/news/results dates, and the point-in-time screener ratio set.

These come from the same REST API as the MCP tools (same token, same quota).
The response layouts are NOT confirmed yet, so every parser here is tolerant:
  - it looks for field names listed in config.yaml (extras.<dataset>.fields), first match wins;
  - anything it cannot find stays blank and is reported in `extras_status`;
  - the raw JSON is always cached, so a parser fix costs zero API calls.
Run  python fundamentals_fetch.py --discover-extras RELIANCE  to see the real layouts.
"""
import json
import logging
import math
import re
from datetime import date, datetime, timedelta
from pathlib import Path

log = logging.getLogger("fund")
NAN = math.nan


# ------------------------------------------------------------------ generic JSON helpers
def _num(x):
    if isinstance(x, bool) or x is None:
        return NAN
    try:
        v = float(str(x).replace(",", "").replace("%", "").strip())
        return v if math.isfinite(v) else NAN
    except (TypeError, ValueError):
        return NAN


def _isnan(x):
    return x is None or (isinstance(x, float) and math.isnan(x))


def unwrap(p):
    """Tapetide wraps most responses as {"data": ...}."""
    if isinstance(p, dict) and "data" in p and len(p) <= 4:
        return p["data"]
    return p


def records(p):
    """The largest list of dicts anywhere in the payload (period rows, event rows ...)."""
    best = []

    def walk(o):
        nonlocal best
        if isinstance(o, list):
            if o and all(isinstance(i, dict) for i in o) and len(o) > len(best):
                best = o
            for i in o:
                walk(i)
        elif isinstance(o, dict):
            for v in o.values():
                walk(v)
    walk(unwrap(p))
    return best


def flat_leaves(p):
    """{'a.b.c': value} for every scalar leaf (lists are indexed)."""
    out = {}

    def walk(o, path):
        if isinstance(o, dict):
            for k, v in o.items():
                walk(v, f"{path}.{k}" if path else str(k))
        elif isinstance(o, list):
            for i, v in enumerate(o[:50]):
                walk(v, f"{path}[{i}]")
        else:
            out[path] = o
    walk(unwrap(p), "")
    return out


def getf(d, keys):
    """First present, non-null key (case-insensitive) in dict d."""
    if not isinstance(d, dict):
        return None
    low = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        v = low.get(k.lower())
        if v is not None and v != "":
            return v
    return None


def first_leaf(p, keys):
    """First numeric leaf anywhere whose final key equals one of keys."""
    want = [k.lower() for k in keys]
    for path, v in flat_leaves(p).items():
        last = re.split(r"[.\[]", path)[-1].rstrip("]").lower()
        if last in want and not _isnan(_num(v)):
            return _num(v)
    return NAN


def to_date(v):
    if not v:
        return None
    s = str(v)[:10]
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def clip(s, n):
    s = re.sub(r"\s+", " ", str(s)).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def textify(v):
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):
        return " | ".join(textify(i) for i in v if i)
    if isinstance(v, dict):
        return " ".join(textify(i) for i in v.values() if i)
    return str(v)


# ------------------------------------------------------------------ cache with TTL (per dataset)
def cached_extra(client, cfg, refresh, symbol, dataset, path, ttl_days, **params):
    """Cache at raw_dir/extras/<dataset>/<SYMBOL>.json, reused while younger than ttl_days.
    Forecasts and earnings calls change slowly, so they are not re-bought every day."""
    folder = Path(cfg["output"]["raw_dir"]) / "extras" / dataset
    f = folder / (re.sub(r"[^A-Za-z0-9_.-]", "_", symbol) + ".json")
    if cfg["output"].get("cache", True) and not refresh and f.exists():
        age = (datetime.now() - datetime.fromtimestamp(f.stat().st_mtime)).days
        if age < ttl_days:
            return json.loads(f.read_text(encoding="utf-8"))
    data = client.get(path, **params)
    if not data or (isinstance(data, dict) and unwrap(data) in (None, [], {})):
        raise ValueError("empty payload")
    folder.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data), encoding="utf-8")
    return data


def is_cached(cfg, symbol, dataset, ttl_days):
    f = Path(cfg["output"]["raw_dir"]) / "extras" / dataset / (re.sub(r"[^A-Za-z0-9_.-]", "_", symbol) + ".json")
    return f.exists() and (datetime.now() - datetime.fromtimestamp(f.stat().st_mtime)).days < ttl_days


# ------------------------------------------------------------------ column set
EXTRA_COLS = [
    # forecasts
    "fc_next_eps_est", "fc_next_period", "fc_eps_growth_est_pct", "fc_fwd_pe", "fc_last_eps_surprise_pct",
    "fc_surprise_beats_4", "fc_next_rev_est_cr", "fc_rev_growth_est_pct", "fc_analyst_count",
    "fc_target_mean", "fc_target_upside_pct", "fc_eps_est_spread_pct",
    # earnings call
    "ec_period", "ec_highlights", "ec_risks", "ec_guidance", "ec_risk_mentions",
    # events / news
    "ev_next_result_date", "ev_days_to_result", "ev_next_board_meeting", "ev_count_30d",
    "ev_positive_30d", "ev_negative_30d", "ev_corp_actions_90d", "ev_latest_headline", "ev_latest_date",
    # screener ratio set (a few headline ratios; the full set goes to fundamentals_screener_full.csv)
    "sr_roe", "sr_roce", "sr_debt_equity", "sr_pe", "sr_pb", "sr_ev_ebitda", "sr_dividend_yield",
    "sr_sales_growth_3y", "sr_profit_growth_3y", "sr_piotroski", "sr_altman_z",
    "sr_pledged_pct", "sr_current_ratio", "sr_promoter_holding",
    "extras_status",
]


# ------------------------------------------------------------------ parsers
def parse_forecasts(p, fcfg, close):
    out, F = {}, fcfg["fields"]
    recs = records(p)
    if not recs:
        return out, "forecasts:no_records"
    freq_ok = [s.lower() for s in fcfg.get("annual_values", ["annual", "fy", "year", "yearly"])]
    rows = []
    for r in recs:
        rows.append({
            "period": str(getf(r, F["period"]) or ""),
            "freq": str(getf(r, F["freq"]) or "").lower(),
            "eps_est": _num(getf(r, F["eps_est"])), "eps_act": _num(getf(r, F["eps_actual"])),
            "rev_est": _num(getf(r, F["rev_est"])), "rev_act": _num(getf(r, F["rev_actual"])),
            "eps_hi": _num(getf(r, F["eps_high"])), "eps_lo": _num(getf(r, F["eps_low"])),
        })
    has_freq = any(r["freq"] for r in rows)
    annual = [r for r in rows if (r["freq"] in freq_ok)] if has_freq else rows
    allrows = rows
    # sort by period label (ISO-like labels sort correctly; otherwise original order is kept)
    key = (lambda r: r["period"]) if all(re.match(r"\d{4}", r["period"]) for r in rows) else (lambda r: 0)
    annual.sort(key=key)
    allrows.sort(key=key)

    nxt = next((r for r in annual if _isnan(r["eps_act"]) and not _isnan(r["eps_est"])), None)
    last = next((r for r in reversed(annual) if not _isnan(r["eps_act"])), None)
    if nxt:
        out["fc_next_eps_est"], out["fc_next_period"] = nxt["eps_est"], nxt["period"]
        if close and nxt["eps_est"] > 0:
            out["fc_fwd_pe"] = close / nxt["eps_est"]
        if last and last["eps_act"] > 0:
            out["fc_eps_growth_est_pct"] = (nxt["eps_est"] / last["eps_act"] - 1) * 100
        if not _isnan(nxt["eps_hi"]) and not _isnan(nxt["eps_lo"]) and nxt["eps_est"]:
            out["fc_eps_est_spread_pct"] = (nxt["eps_hi"] - nxt["eps_lo"]) / abs(nxt["eps_est"]) * 100
        if not _isnan(nxt["rev_est"]):
            out["fc_next_rev_est_cr"] = nxt["rev_est"]
            lr = next((r for r in reversed(annual) if not _isnan(r["rev_act"])), None)
            if lr and lr["rev_act"] > 0:
                out["fc_rev_growth_est_pct"] = (nxt["rev_est"] / lr["rev_act"] - 1) * 100
    # earnings surprise uses every period (quarterly included), newest first
    done = [r for r in reversed(allrows) if not _isnan(r["eps_act"]) and not _isnan(r["eps_est"]) and r["eps_est"]]
    if done:
        out["fc_last_eps_surprise_pct"] = (done[0]["eps_act"] / abs(done[0]["eps_est"]) - 1) * 100 \
            if done[0]["eps_est"] > 0 else NAN
        out["fc_surprise_beats_4"] = sum(1 for r in done[:4] if r["eps_act"] >= r["eps_est"])
    out["fc_analyst_count"] = first_leaf(p, fcfg.get("analyst_count_keys", ["analyst_count", "num_analysts", "n_analysts"]))
    tgt = first_leaf(p, fcfg.get("target_keys", ["target_price", "price_target", "target_mean", "price_estimate_mean"]))
    out["fc_target_mean"] = tgt
    if close and not _isnan(tgt):
        out["fc_target_upside_pct"] = (tgt / close - 1) * 100
    return out, ""


def parse_earnings_call(p, ecfg):
    out, F = {}, ecfg["fields"]
    recs = records(p)
    d = recs[0] if recs else (unwrap(p) if isinstance(unwrap(p), dict) else None)
    if not d:
        return out, "earnings_call:no_data"
    out["ec_period"] = str(getf(d, F["period"]) or "")
    n = ecfg.get("max_chars", 500)
    out["ec_highlights"] = clip(textify(getf(d, F["highlights"])), n)
    risks = textify(getf(d, F["risks"]))
    out["ec_risks"] = clip(risks, n)
    out["ec_guidance"] = clip(textify(getf(d, F["guidance"])), n)
    words = [w.lower() for w in ecfg.get("risk_words", [])]
    blob = (risks + " " + textify(getf(d, F["highlights"]))).lower()
    out["ec_risk_mentions"] = sum(blob.count(w) for w in words) if words else NAN
    return out, ""


def parse_events(p, vcfg, today=None):
    out, F = {}, vcfg["fields"]
    today = today or date.today()
    recs = records(p)
    if not recs:
        return out, "events:no_records"
    ev = []
    for r in recs:
        ev.append({"date": to_date(getf(r, F["date"])), "type": str(getf(r, F["type"]) or "").lower(),
                   "sent": str(getf(r, F["sentiment"]) or "").lower(), "title": str(getf(r, F["title"]) or "")})
    d30, d90 = today - timedelta(days=30), today - timedelta(days=90)
    res_words = [w.lower() for w in vcfg.get("result_words", ["result", "earning"])]
    board_words = [w.lower() for w in vcfg.get("board_words", ["board"])]
    act_words = [w.lower() for w in vcfg.get("action_words", ["dividend", "split", "bonus", "buyback", "rights"])]

    fut_res = sorted(e["date"] for e in ev if e["date"] and e["date"] >= today and any(w in e["type"] + " " + e["title"].lower() for w in res_words))
    fut_brd = sorted(e["date"] for e in ev if e["date"] and e["date"] >= today and any(w in e["type"] for w in board_words))
    if fut_res:
        out["ev_next_result_date"] = fut_res[0].isoformat()
        out["ev_days_to_result"] = (fut_res[0] - today).days
    if fut_brd:
        out["ev_next_board_meeting"] = fut_brd[0].isoformat()
    past30 = [e for e in ev if e["date"] and d30 <= e["date"] <= today]
    out["ev_count_30d"] = len(past30)
    out["ev_positive_30d"] = sum(1 for e in past30 if e["sent"].startswith("pos") or e["sent"] == "bullish")
    out["ev_negative_30d"] = sum(1 for e in past30 if e["sent"].startswith("neg") or e["sent"] == "bearish")
    out["ev_corp_actions_90d"] = sum(1 for e in ev if e["date"] and d90 <= e["date"] <= today
                                     and any(w in e["type"] + " " + e["title"].lower() for w in act_words))
    past = sorted((e for e in ev if e["date"] and e["date"] <= today), key=lambda e: e["date"], reverse=True)
    if past:
        out["ev_latest_headline"] = clip(past[0]["title"], 200)
        out["ev_latest_date"] = past[0]["date"].isoformat()
    return out, ""


NAME_KEYS = ["name", "metric", "ratio", "ratio_name", "label", "key", "field", "id", "code", "title"]


def slug(x):
    return re.sub(r"[^a-z0-9]+", "_", str(x).lower()).strip("_")


def named_items(p):
    """{ratio name: item dict}. The ratio list comes as a list of items; the name sits in one string field
    (found automatically), or as dict keys. Returns {} when the layout is not a named list."""
    recs = records(p)
    if recs:
        nk = next((k for k in NAME_KEYS if all(isinstance(r.get(k), str) and r.get(k) for r in recs)), None)
        if nk is None:       # any string field whose values are all different
            for k in recs[0]:
                vals = [r.get(k) for r in recs]
                if all(isinstance(v, str) and v for v in vals) and len(set(vals)) == len(vals):
                    nk = k
                    break
        if nk:
            return {r[nk]: r for r in recs}
    d = unwrap(p)
    if isinstance(d, dict) and d and sum(isinstance(v, dict) and "value" in v for v in d.values()) >= len(d) / 2:
        return {k: v for k, v in d.items() if isinstance(v, dict)}
    return {}


def parse_screener(p, scfg):
    """Headline ratios -> sr_* columns, matched by ratio NAME. Also returns every ratio for the wide side file
    (one column per ratio name, e.g. sr_piotroski_score, sr_pledged_percentage)."""
    items = named_items(p)
    full = {}
    if items:
        for name, it in items.items():
            v = _num(it.get("value"))
            if _isnan(v):
                continue
            full[f"sr_{slug(name)}"] = v
            adj = _num(it.get("eps_adjusted"))
            if not _isnan(adj) and adj != v:            # EPS-type ratios restated for splits/bonuses
                full[f"sr_{slug(name)}_adj"] = adj
    else:                                              # unknown layout: keep numeric leaves (names may be lost)
        full = {f"sr_{slug(k)}": _num(v) for k, v in flat_leaves(p).items() if not _isnan(_num(v))}
    out = {}
    for col, keys in scfg["keys"].items():
        want = [slug(k) for k in keys]
        hit = next((full[f"sr_{w}"] for w in want if f"sr_{w}" in full), NAN)
        out[f"sr_{col}"] = hit
    if not items:
        status = "screener:unnamed_layout"
    else:
        status = "" if any(not _isnan(v) for v in out.values()) else "screener:no_match"
    return out, full, status


# ------------------------------------------------------------------ dispatcher
DATASETS = ["forecasts", "earnings_call", "events", "screener_ratios"]


def fetch_extras(client, cfg, refresh, symbol, sym_q, close, errs):
    """Returns (columns dict, full-screener dict). Each dataset is independent and fails soft."""
    X = cfg.get("extras", {})
    out, full = {}, {}
    for name in DATASETS:
        dc = X.get(name) or {}
        if not dc.get("enabled"):
            continue
        path = dc["path"].replace("{symbol}", sym_q)
        try:
            p = cached_extra(client, cfg, refresh, symbol, name, path, dc.get("ttl_days", 7), **(dc.get("params") or {}))
        except Exception as e:
            code = getattr(e, "status", "err")
            errs.append(f"{name}:{code}")
            continue
        if name == "forecasts":
            o, s = parse_forecasts(p, dc, close)
        elif name == "earnings_call":
            o, s = parse_earnings_call(p, dc)
        elif name == "events":
            o, s = parse_events(p, dc)
        else:
            o, full, s = parse_screener(p, dc)
        out.update(o)
        if s:
            errs.append(s)
    return out, full


def extras_cost(cfg):
    return sum(1 for n in DATASETS if (cfg.get("extras", {}).get(n) or {}).get("enabled"))


def extras_cached(cfg, symbol):
    """True when every enabled dataset is already fresh in the cache (so the symbol costs no extra calls)."""
    X = cfg.get("extras", {})
    return all(is_cached(cfg, symbol, n, (X.get(n) or {}).get("ttl_days", 7))
               for n in DATASETS if (X.get(n) or {}).get("enabled"))


# ------------------------------------------------------------------ monthly budget counter
def _month_file(cfg):
    return Path(cfg["output"]["raw_dir"]) / "usage_month.json"


def month_used(cfg):
    f = _month_file(cfg)
    try:
        return int(json.loads(f.read_text()).get(datetime.now().strftime("%Y-%m"), 0))
    except Exception:
        return 0


def add_month_used(cfg, n):
    f = _month_file(cfg)
    try:
        d = json.loads(f.read_text())
    except Exception:
        d = {}
    k = datetime.now().strftime("%Y-%m")
    d[k] = int(d.get(k, 0)) + int(n)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(d))
    return d[k]


# ------------------------------------------------------------------ discover
def discover_extras(client, cfg, symbol):
    from urllib.parse import quote
    sym = quote(symbol, safe="")
    X = cfg.get("extras", {})
    out_dir = Path(cfg["output"]["raw_dir"]) / "discover"
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in DATASETS:
        dc = X.get(name) or {}
        if not dc.get("path"):
            continue
        path = dc["path"].replace("{symbol}", sym)
        print(f"\n===== {name}  GET {path} {dc.get('params') or ''} =====")
        try:
            p = client.get(path, **(dc.get("params") or {}))
        except Exception as e:
            print(f"  FAILED: {e}\n  -> the path is probably different. Open https://tapetide.com/developers (API reference),")
            print(f"     find the endpoint for this dataset and put its path under extras.{name}.path in config.yaml.")
            continue
        (out_dir / f"{symbol}__x_{name}.json").write_text(json.dumps(p, indent=2), encoding="utf-8")
        recs = records(p)
        print(f"  top-level keys: {list(p.keys()) if isinstance(p, dict) else type(p).__name__}")
        print(f"  largest list of records: {len(recs)} rows; first row keys: {list(recs[0].keys()) if recs else '-'}")
        print("  first 600 chars:", json.dumps(unwrap(p))[:600])
        if name == "screener_ratios":
            it = named_items(p)
            print(f"  named ratios found: {len(it)}" + (f" -> {list(it)[:60]}" if it else "  (NO NAME FIELD FOUND - send me the first 600 chars above)"))
    print(f"\nRaw JSON saved in {out_dir}. Send me the printed output (or those files) and I will set the field names exactly.")
