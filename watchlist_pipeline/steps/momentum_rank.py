"""
Price-momentum ranking of every liquid NSE stock, from the bhavcopy alone (no API calls).

Usage (run from the folder that contains market_data/):
    python momentum_rank.py --date 2026-12-11 --config momentum.yaml
    python momentum_rank.py --date 2026-12-11 --config momentum.yaml --calibrate --from 2016-01-01 --to 2023-11-30

Why: a 10-year study (2016-2026, all NSE stocks incl. delisted ones, next-open entry, non-overlapping periods)
found that stocks near their 52-week high, with strong 12-month momentum and calm prices did better over the
next 5-20 sessions, while today's big movers, volatile stocks and stocks at a new 52-week low did worse. The
combined score below was chosen on 2023-2026 and held up on 2016-2023 (rank IC +0.079 over 20 sessions, t 3.8).

Score (cross-sectional z-scores among liquid stocks, each clipped to +-3):
    score = z(close / 52w high) + z(12-month return skipping the last month) - z(60-day volatility)
            - 0.5 x z(5-day return)
    mom_pct = percentile of score (0..1);  mom_x = 2 x mom_pct - 1 (-1..+1, the engine's drift feature)
Avoid flags (a stock with any of them is not a buy candidate):
    new_52w_low   today's low is the lowest of the last 252 sessions
    high_vol      60-day volatility in the top `avoid.high_vol_top_pct` % of liquid stocks
    spike_5d      5-day return in the top `avoid.spike_5d_top_pct` %

Liquid = series EQ/BE, median 20-day traded value >= liquidity.min_median_value_20d_cr, close >= min_price,
at least 260 sessions of history; ETFs / funds (ISIN INF..., names like ...BEES) are left out.

Outputs:
    market_data/<date>/momentum_rank.csv          every liquid stock: score, components, flags, rank
    --calibrate: market_data/trade_model/momentum_calibration.yaml
        drift coefficient for trade_engine (E[20-session excess log return] = coef x mom_x x sigma x 20, the
        engine's drift form), fitted on the given date range only, plus the score-decile table.
"""
import argparse
import logging
import re
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import history_metrics as HM  # noqa: E402  (bhavcopy panel + split/bonus adjustment)

ROOT = Path("market_data")
ETF_PATTERN = re.compile(r"(ETF$|BEES$|IETF$)", re.I)   # plus every ISIN starting INF (funds)
log = logging.getLogger("momentum")

DEFAULTS = {
    "history_sessions": 300,
    "liquidity": {"min_median_value_20d_cr": 5.0, "min_price": 20.0},
    "weights": {"near_52w_high": 1.0, "mom_12_1": 1.0, "volatility_60d": -1.0, "ret_5d": -0.5},
    "avoid": {"new_52w_low": True, "high_vol_top_pct": 10, "spike_5d_top_pct": 5},
    "calibration": {"path": "trade_model/momentum_calibration.yaml", "horizon": 20, "vol_regime_clip": [0.7, 1.6]},
}


def load_cfg(path):
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    if path and Path(path).exists():
        user = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        for k, v in user.items():
            cfg[k] = {**cfg[k], **v} if isinstance(cfg.get(k), dict) and isinstance(v, dict) else v
    return cfg


# ============================================================================================ data
def wide(day, sessions, cache="nse_bhav_panel_momentum.pkl"):
    """Adjusted wide OHLCV frames (date x symbol) for the last `sessions` bhavcopy files up to `day`.
    Own panel cache: load_panel keeps only the files of its last call, so sharing history_metrics' cache would
    make each of the two steps re-parse the other's files every day."""
    HM.CACHE = HM.CACHE.parent / cache
    panel = HM.load_panel(day, sessions)
    W = {c: panel.pivot_table(index="date", columns="symbol", values=c, aggfunc="last").sort_index()
         for c in ("open", "high", "low", "close", "prev", "volume", "value")}
    isin = panel.drop_duplicates("symbol", keep="last").set_index("symbol")["isin"]
    mult, _, _ = HM.adjust({c: W[c] for c in ("open", "close", "prev")})
    out = {c: W[c] * mult for c in ("open", "high", "low", "close")}
    out["close"] = out["close"].where(out["close"] > 0)
    out["volume"], out["value_cr"] = W["volume"] / mult, W["value"] / 1e7
    fund = [s for s in out["close"].columns
            if str(isin.get(s, "")).upper().startswith("INF") or ETF_PATTERN.search(s)]
    return {k: v.drop(columns=fund, errors="ignore") for k, v in out.items()}


def zs(df, mask):
    x = df.where(mask)
    return x.sub(x.mean(axis=1), axis=0).div(x.std(axis=1), axis=0).clip(-3, 3)


def signals(W, cfg, last_only=False):
    """Wide frames of every component, the score, mom_x and the avoid flags. last_only: only the last date
    (cheaper for the daily run; rolling windows still use the history)."""
    O, H, L, C, V, VAL = W["open"], W["high"], W["low"], W["close"], W["volume"], W["value_cr"]
    lq = cfg["liquidity"]
    ret = np.log(C / C.shift())
    hist_ok = C.notna().rolling(260, min_periods=1).sum() >= 260
    liquid = (VAL.rolling(20, min_periods=15).median() >= lq["min_median_value_20d_cr"]) & (C >= lq["min_price"]) & hist_ok
    comp = {
        "near_52w_high": C / H.rolling(252, min_periods=200).max(),
        "mom_12_1": np.log(C.shift(21) / C.shift(252)),
        "volatility_60d": ret.rolling(60, min_periods=50).std(),
        "ret_5d": np.log(C / C.shift(5)),
    }
    new_low = L <= L.shift().rolling(251, min_periods=200).min()
    if last_only:
        sl = slice(len(C) - 1, len(C))
        comp = {k: v.iloc[sl] for k, v in comp.items()}
        liquid, new_low, C = liquid.iloc[sl], new_low.iloc[sl], C.iloc[sl]
    w = cfg["weights"]
    score = sum(wt * zs(comp[k], liquid) for k, wt in w.items() if wt)
    score = score.where(liquid)
    pct = score.rank(axis=1, pct=True)
    av = cfg["avoid"]
    vol_cut = comp["volatility_60d"].where(liquid).quantile(1 - av["high_vol_top_pct"] / 100, axis=1)
    spike_cut = comp["ret_5d"].where(liquid).quantile(1 - av["spike_5d_top_pct"] / 100, axis=1)
    flags = {
        "new_52w_low": (new_low & liquid) if av.get("new_52w_low", True) else liquid & False,
        "high_vol": comp["volatility_60d"].ge(vol_cut, axis=0) & liquid,
        "spike_5d": comp["ret_5d"].ge(spike_cut, axis=0) & liquid,
    }
    return {"liquid": liquid, "comp": comp, "score": score, "pct": pct, "x": 2 * pct - 1, "flags": flags,
            "close": C, "ret": ret}


# ============================================================================================ daily ranking
def rank_day(day, cfg):
    W = wide(day, cfg["history_sessions"])
    last = W["close"].index[-1]
    if last.date().isoformat() != day:
        log.warning("latest bhavcopy is %s, not %s: ranking as of %s", last.date(), day, last.date())
    S = signals(W, cfg, last_only=True)
    t = S["score"].index[-1]
    liq = S["liquid"].loc[t]
    d = pd.DataFrame({
        "mom_score": S["score"].loc[t], "mom_pct": S["pct"].loc[t], "mom_x": S["x"].loc[t],
        "close": S["close"].loc[t],
        "near_52w_high": S["comp"]["near_52w_high"].loc[t], "mom_12_1_pct": S["comp"]["mom_12_1"].loc[t] * 100,
        "vol_60d_pct": S["comp"]["volatility_60d"].loc[t] * 100, "ret_5d_pct": S["comp"]["ret_5d"].loc[t] * 100,
        "median_value_20d_cr": W["value_cr"].rolling(20, min_periods=15).median().iloc[-1],
    })[liq]
    for k, f in S["flags"].items():
        d[k] = f.loc[t][liq].astype(bool)
    d["avoid"] = d[list(S["flags"])].any(axis=1)
    d["avoid_reason"] = [";".join(k for k in S["flags"] if r[k]) for _, r in d.iterrows()]
    d = d.sort_values("mom_score", ascending=False)
    d["mom_rank"] = range(1, len(d) + 1)
    d.index.name = "symbol"
    return d.round(4), t.date().isoformat()


# ============================================================================================ history (backtest)
def history(day, sessions, cfg):
    """{symbol: Series(date -> mom_x)} for every liquid stock-day in the last `sessions` sessions."""
    S = signals(wide(day, sessions, cache="nse_bhav_panel_backtest.pkl"), cfg)
    x = S["x"].where(S["liquid"])
    return {s: x[s].dropna() for s in x.columns if x[s].notna().any()}


# ============================================================================================ calibration
def calibrate(day, cfg, start, end):
    """Drift coefficient: pooled OLS through the origin of y = excess 20-session log return / (sigma x 20) on mom_x,
    over non-overlapping dates in [start, end]. sigma = 250-day std of daily log returns, scaled by the 60/250
    ratio clipped like the engine's simulator."""
    cc = cfg["calibration"]
    h = int(cc["horizon"])
    files = sorted((ROOT / "bhavcopy" / "nse").glob("BhavCopy_NSE_CM_*.csv"))
    n_sessions = sum(1 for p in files if re.search(r"(\d{8})", p.name).group(1) <= day.replace("-", ""))
    W = wide(day, n_sessions, cache="nse_bhav_panel_10y.pkl")
    S = signals(W, cfg)
    C, O = W["close"], W["open"]
    fwd = np.log(C.shift(-h) / O.shift(-1))                 # buy next open, sell close h sessions later
    sd250 = S["ret"].rolling(250, min_periods=200).std()
    lo, hi = cc["vol_regime_clip"]
    sigma = sd250 * (S["ret"].rolling(60, min_periods=50).std() / sd250).clip(lo, hi)
    dates = S["x"].index
    idx = [i for i in range(0, len(dates) - h - 1, h) if pd.Timestamp(start) <= dates[i] <= pd.Timestamp(end)]
    xs, ys, rows = [], [], []
    for i in idx:
        t = dates[i]
        m = S["liquid"].loc[t] & S["x"].loc[t].notna() & fwd.loc[t].notna() & sigma.loc[t].gt(0)
        if m.sum() < 100:
            continue
        f = fwd.loc[t][m]
        ex = f - f.mean()
        x = S["x"].loc[t][m]
        xs.append(x.values)
        ys.append((ex / (sigma.loc[t][m] * h)).values)
        q = pd.qcut(x.rank(method="first"), 10, labels=False)
        rows.append(ex.groupby(q).mean() * 100)
    X, Y = np.concatenate(xs), np.concatenate(ys)
    Y = np.clip(Y, -3, 3)                                     # a few crashes / takeovers must not drive the fit
    coef = float((X * Y).sum() / (X * X).sum())
    # t-stat from the per-date slopes (dates are independent, stocks within a date are not)
    per = np.array([(a * np.clip(b, -3, 3)).sum() / (a * a).sum() for a, b in zip(xs, ys)])
    t = float(per.mean() / per.std() * np.sqrt(len(per)))
    dec = pd.DataFrame(rows).mean()
    out = {
        "fitted_on": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "date_range": [str(dates[idx[0]].date()), str(dates[idx[-1]].date())],
        "horizon_sessions": h, "periods": len(per), "stock_periods": int(len(X)),
        "drift_coef_momentum": round(coef, 4), "t_stat": round(t, 2),
        "meaning": f"top-ranked stock (mom_x=+1): expected excess {coef:.3f} x sigma per session over the universe",
        "excess_return_pct_by_decile": {f"D{int(k) + 1}": round(float(v), 3) for k, v in dec.items()},
    }
    p = ROOT / cc["path"]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(out, sort_keys=False), encoding="utf-8")
    log.info("calibration %s -> %s: coef %.4f (t %.2f, %d periods, %d stock-periods); wrote %s",
             out["date_range"][0], out["date_range"][1], coef, t, len(per), len(X), p)
    print(yaml.safe_dump(out, sort_keys=False))
    return out


def main():
    ap = argparse.ArgumentParser(description="Momentum ranking of every liquid NSE stock from the bhavcopy")
    ap.add_argument("--date", required=True, help="YYYY-MM-DD")
    ap.add_argument("--config", help="momentum.yaml")
    ap.add_argument("--calibrate", action="store_true", help="fit the engine's momentum drift coefficient")
    ap.add_argument("--from", dest="start", default="2016-01-01")
    ap.add_argument("--to", dest="end", default="2023-11-30")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_cfg(a.config)
    if a.calibrate:
        calibrate(a.date, cfg, a.start, a.end)
        return
    d, asof = rank_day(a.date, cfg)
    day_dir = ROOT / a.date
    day_dir.mkdir(parents=True, exist_ok=True)
    d.to_csv(day_dir / "momentum_rank.csv")
    ok = d[~d["avoid"]]
    log.info("momentum rank as of %s: %d liquid stocks, %d flagged avoid (%s); top 10 not flagged: %s",
             asof, len(d), int(d["avoid"].sum()),
             ", ".join(f"{k} {int(d[k].sum())}" for k in ("new_52w_low", "high_vol", "spike_5d")),
             ", ".join(ok.index[:10]))
    log.info("Saved %s", day_dir / "momentum_rank.csv")


if __name__ == "__main__":
    main()
