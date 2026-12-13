"""
Daily market regime score M (0-100) from breadth, FII/DII cash flows and world indices.

Usage (run from the folder that contains market_data/):
    python macro_regime.py --config global.yaml --date 2026-12-11
    python macro_regime.py ... --import-fii-csv fii_history.csv     # backfill flow history (date, fii net, dii net)

Inputs
    market_data/<date>/flows/fii_dii.csv            nse_scraper.py page 'fii_dii' (latest session, provisional)
    market_data/<date>/global/global_indices.csv    global_indices.py
    market_data/<date>/market_regime.csv            history_metrics.py (breadth, equal-weight index)
History (kept between runs, one row per date, re-running a day replaces its row)
    market_data/market_context/fii_dii_history.csv  date (of the NSE data), fii_net, dii_net, buy/sell
    market_data/market_context/regime_history.csv   date, M, sub-scores, raw_label, effective_label
Output
    market_data/<date>/market_regime_today.json     M, sub-scores and their parts, raw + effective regime, gaps

M = weighted sub-scores (a missing one counts as 50). raw_label from M; the effective label (what stage1_equation.py uses for
its weights) only changes after `persist_sessions` sessions in a row with the same raw label.
"""
import argparse
import json
import logging
import re
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

log = logging.getLogger("macro_regime")
ROOT = Path("market_data")
CTX = ROOT / "market_context"


def lin(x, lo, hi):
    """lo -> 0, hi -> 100, clipped."""
    return float(np.clip((x - lo) / (hi - lo) * 100, 0, 100))


def sym(x, full):
    """0 -> 50, +full -> 100, -full -> 0, clipped."""
    return float(50 + 50 * np.clip(x / full, -1, 1))


def blend(parts: dict, weights: dict):
    have = {k: v for k, v in parts.items() if v is not None and not pd.isna(v) and weights.get(k)}
    w = sum(weights[k] for k in have)
    return (sum(v * weights[k] for k, v in have.items()) / w) if w else None


def upsert(path: Path, rows: pd.DataFrame, key="date"):
    old = pd.read_csv(path, dtype={key: str}) if path.exists() else pd.DataFrame()
    df = pd.concat([old[~old[key].isin(rows[key])] if len(old) else old, rows], ignore_index=True)
    df = df.sort_values(key).reset_index(drop=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index=False)
    return df


# =============================================================== flows
def flows_row(path: Path):
    """The NSE feed (category FII/FPI and DII, one date) -> one history row, keyed by the data's own date."""
    t = pd.read_csv(path, dtype=str)
    t["cat"] = t["category"].str.upper()
    out = {}
    for who, pat in (("fii", "FII|FPI"), ("dii", "DII")):
        r = t[t["cat"].str.contains(pat)]
        if r.empty:
            return None
        r = r.iloc[0]
        for f, c in (("net", "netValue"), ("buy", "buyValue"), ("sell", "sellValue")):
            out[f"{who}_{f}"] = pd.to_numeric(str(r[c]).replace(",", ""), errors="coerce")
        out["date"] = pd.to_datetime(r["date"], format="%d-%b-%Y").date().isoformat()
    out["source"] = "nse"
    return pd.DataFrame([out])


def import_fii_csv(path: Path):
    """Backfill: any CSV with a date column and FII / DII net columns (names matched loosely)."""
    t = pd.read_csv(path)
    cols = {c.lower(): c for c in t.columns}
    dc = next(c for k, c in cols.items() if "date" in k)
    fc = next(c for k, c in cols.items() if re.search(r"fii|fpi", k) and "net" in k)
    ic = next(c for k, c in cols.items() if "dii" in k and "net" in k)
    num = lambda s: pd.to_numeric(s.astype(str).str.replace(",", ""), errors="coerce")
    out = pd.DataFrame({"date": pd.to_datetime(t[dc], dayfirst=True, errors="coerce").dt.date.astype(str),
                        "fii_net": num(t[fc]), "dii_net": num(t[ic]), "source": f"import:{path.name}"})
    return out[out["date"] != "NaT"].dropna(subset=["fii_net", "dii_net"])


def flows_score(hist: pd.DataFrame, day: str, fc: dict):
    h = hist[hist["date"] <= day].sort_values("date")
    n = len(h)
    info = {"sessions": n, "latest_date": h["date"].iloc[-1] if n else None,
            "fii_20d_net_cr": round(float(h["fii_net"].astype(float).iloc[-20:].sum()), 1) if n else None}
    if n < fc["min_sessions"]:
        info["note"] = f"only {n} session(s) of FII/DII history (need {fc['min_sessions']}) -> neutral"
        return None, info
    series = {"FII": h["fii_net"].astype(float).reset_index(drop=True),
              "DII": h["dii_net"].astype(float).reset_index(drop=True)}
    series["BOTH"] = series["FII"] + series["DII"]
    parts, weights = {}, {}
    use_z = n >= fc["zscore_min_sessions"]
    for name, p in fc["parts"].items():
        s = series[p["who"]]
        roll = s.rolling(p["window"], min_periods=1).sum()
        cur = float(roll.iloc[-1])
        info[f"{name}_cr"] = round(cur, 1)
        if use_z:
            ref = roll.iloc[-fc["zscore_lookback"]:]
            sd = float(ref.std())
            z = (cur - float(ref.mean())) / sd if sd > 0 else 0.0
            parts[name] = sym(z, 2.0)
            info[f"{name}_z"] = round(z, 2)
        else:
            parts[name] = sym(cur, p["full_scale_cr"])
        weights[name] = p["weight"]
    info["method"] = "z-score" if use_z else "fixed crore bands"
    info["parts"] = {k: round(v, 1) for k, v in parts.items()}
    return blend(parts, weights), info


# =============================================================== global
def global_score(day: str, gc: dict):
    p = ROOT / day / "global" / "global_indices.csv"
    if not p.exists():
        return None, {"note": "no global_indices.csv"}
    g = pd.read_csv(p)
    g = g[g["weight"] > 0]
    if g.empty:
        return None, {"note": "no weighted index"}
    w = g["weight"] / g["weight"].sum()
    day_chg = float((g["change_pct"].fillna(0) * w).sum())
    week_chg = float((g["week_change_pct"].fillna(0) * w).sum())
    parts = {"day": sym(day_chg, gc["day_full_scale_pct"]), "week": sym(week_chg, gc["week_full_scale_pct"])}
    regions = {r: round(float((x["change_pct"] * x["weight"]).sum() / x["weight"].sum()), 2)
               for r, x in g.groupby("region")}
    return blend(parts, gc["blend"]), {"day_change_pct": round(day_chg, 2), "week_change_pct": round(week_chg, 2),
                                       "by_region_day_pct": regions, "parts": {k: round(v, 1) for k, v in parts.items()},
                                       "us_state": ",".join(sorted(set(g.loc[g["region"] == "US", "state"].astype(str))))}


# =============================================================== breadth
def breadth_score(day: str, bc: dict):
    p = ROOT / day / "market_regime.csv"
    if not p.exists():
        return None, {"note": "no market_regime.csv (history_metrics)"}
    r = pd.read_csv(p, dtype={"date": str}).sort_values("date")
    r = r[r["date"] <= day]
    if r.empty:
        return None, {"note": "no row on or before the run date"}
    last = r.iloc[-1]
    ew = pd.to_numeric(r["ew_index"], errors="coerce")
    vals = {"pct_above_200dma": last.get("pct_above_200dma"), "pct_above_50dma": last.get("pct_above_50dma"),
            "adv_dec_ratio_10d": last.get("adv_dec_ratio_10d"),
            "ew_vs_50d_pct": (ew.iloc[-1] / ew.iloc[-50:].mean() - 1) * 100 if ew.notna().sum() >= 50 else None}
    parts = {k: lin(float(v), bc[k]["lo"], bc[k]["hi"]) for k, v in vals.items() if v is not None and not pd.isna(v)}
    return blend(parts, {k: c["weight"] for k, c in bc.items()}), {
        "as_of": last["date"], **{k: (round(float(v), 2) if v is not None and not pd.isna(v) else None) for k, v in vals.items()},
        "parts": {k: round(v, 1) for k, v in parts.items()}}


# =============================================================== regime label
def label(M, rc):
    if M is None:
        return "neutral"
    return "risk_on" if M >= rc["risk_on_at"] else "risk_off" if M <= rc["risk_off_at"] else "neutral"


def effective(raw: str, day: str, rc: dict):
    p = CTX / "regime_history.csv"
    prev = pd.read_csv(p, dtype={"date": str}) if p.exists() else \
        pd.DataFrame(columns=["date", "raw_label", "effective_label"])
    prev = prev[prev["date"] < day].sort_values("date")
    cur = prev["effective_label"].iloc[-1] if len(prev) else "neutral"
    if raw == cur:
        return cur, "unchanged"
    persist = max(1, int(rc["persist_sessions"]))
    streak = 1                                           # today + earlier sessions with the same raw label
    for x in reversed(prev["raw_label"].tolist()):
        if x != raw:
            break
        streak += 1
    if streak >= persist:
        return raw, f"switched {cur} -> {raw} ({streak} session(s) in a row)"
    return cur, f"raw {raw} for {streak} session(s); keeps {cur} until {persist} in a row"


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Market regime score M -> market_regime_today.json")
    ap.add_argument("--config", default="global.yaml")
    ap.add_argument("--date", required=True)
    ap.add_argument("--import-fii-csv", type=Path)
    a = ap.parse_args()
    cfg = yaml.safe_load(open(a.config, encoding="utf-8"))
    rc = cfg["regime"]
    day = a.date
    date.fromisoformat(day)
    gaps = []

    hist_path = CTX / "fii_dii_history.csv"
    if a.import_fii_csv:
        imp = import_fii_csv(a.import_fii_csv)
        upsert(hist_path, imp)
        log.info("imported %d FII/DII rows from %s", len(imp), a.import_fii_csv)
    fpath = ROOT / day / "flows" / "fii_dii.csv"
    if fpath.exists():
        row = flows_row(fpath)
        if row is not None:
            upsert(hist_path, row)
            if row["date"].iloc[0] != day:
                gaps.append(f"FII/DII file holds {row['date'].iloc[0]}, not {day} (NSE not updated yet?)")
    else:
        gaps.append("no flows/fii_dii.csv today (nse_scraper page fii_dii)")
    hist = pd.read_csv(hist_path, dtype={"date": str}) if hist_path.exists() else \
        pd.DataFrame(columns=["date", "fii_net", "dii_net"])

    scores, details = {}, {}
    scores["flows"], details["flows"] = flows_score(hist, day, rc["flows"])
    scores["global"], details["global"] = global_score(day, rc["global"])
    scores["breadth"], details["breadth"] = breadth_score(day, rc["breadth"])
    for k, v in scores.items():
        if v is None:
            gaps.append(f"{k}: {details[k].get('note', 'missing')}")
    if details["breadth"].get("as_of") and details["breadth"]["as_of"] != day:
        gaps.append(f"breadth is from {details['breadth']['as_of']}, not {day}")
    # a missing sub-score counts as neutral 50 (re-weighting would let one input decide M alone)
    tot = sum(rc["weights"].values())
    M = sum(w * (scores[k] if scores.get(k) is not None else 50.0) for k, w in rc["weights"].items()) / tot
    raw = label(M, rc)
    eff, why = effective(raw, day, rc)
    if rc.get("force"):
        eff, why = rc["force"], f"forced by config (regime.force = {rc['force']})"

    out = {"date": day, "M": round(M, 1), "raw_label": raw, "effective_label": eff,
           "effective_reason": why, "signal": round((M - 50) / 50, 3),
           "sub_scores": {k: (round(v, 1) if v is not None else None) for k, v in scores.items()},
           "weights": rc["weights"], "details": details, "gaps": gaps,
           "fii_20d_net_cr": details["flows"].get("fii_20d_net_cr")}
    (ROOT / day).mkdir(parents=True, exist_ok=True)
    (ROOT / day / "market_regime_today.json").write_text(json.dumps(out, indent=2, default=str), encoding="utf-8")
    if not rc.get("force"):
        upsert(CTX / "regime_history.csv", pd.DataFrame([{
            "date": day, "M": out["M"], **{k: out["sub_scores"][k] for k in scores},
            "raw_label": raw, "effective_label": eff}]))
    log.info("M = %s (%s) | breadth %s, flows %s, global %s | regime: raw %s, effective %s (%s)",
             out["M"], ", ".join(f"{k} {v}" for k, v in rc["weights"].items()),
             *(out["sub_scores"][k] for k in ("breadth", "flows", "global")), raw, eff, why)
    for g in gaps:
        log.warning("gap: %s", g)


if __name__ == "__main__":
    main()
