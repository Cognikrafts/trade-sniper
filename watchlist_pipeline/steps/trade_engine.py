"""trade_engine.py - shared engine for trade_plan.py (daily plans) and trade_feedback.py (learning loop).

Ported from ml_factor/trade_levels.py, with three changes:
  * bars come from the NSE bhavcopy history (split/bonus adjusted by history_metrics.adjust), so every stock in the
    Stage-1 lists has ~3 years of bars and no API calls are needed;
  * the stop on the remaining half after T1 follows `after_t1.mode` (breakeven | t1 | trail), simulated and replayed
    the same way, so the feedback loop can compare them and pick the best (`auto`);
  * every plan reports the expected number of sessions from fill to T1 (exp_days_t1).

Simulation (per stock): N bootstrapped paths of W + H days built from the stock's own daily OHLC moves (de-meaned,
rescaled to recent volatility x vol_mult) plus a drift  mu = sigma x sum_k beta_k x_k.  Every candidate
(Entry, SL, T1, T2) is played on the same paths; the plan with the lowest cost
    cost = -P(fill) x (E[R] - costs/R - risk_aversion x std[R] - penalties)
subject to the calibrated P(T1 before SL) >= min_p_t1 wins.
"""
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import history_metrics as HM  # noqa: E402  (bhavcopy panel + split/bonus adjustment)

ROOT = Path("market_data")
FEATURES = ["fundamental", "technical", "news", "red_flags", "downtrend", "below_sma200", "extension", "momentum"]
MODES = ("breakeven", "t1", "trail")


# ============================================================================================ config
def load_cfg(path):
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    cfg["P"] = {k: ROOT / v for k, v in cfg["paths"].items()}
    a1 = cfg["after_t1"]
    cal = {"version": "prior", "drift_coef": dict(cfg["model"]["drift_coef_prior"]), "vol_mult": 1.0,
           "platt_t1": {"a": 0.0, "b": 1.0}, "platt_sl": {"a": 0.0, "b": 1.0},
           "min_p_t1": cfg["levels"]["min_p_t1"],
           "after_t1_mode": a1["default"] if a1["mode"] == "auto" else a1["mode"]}
    f = cfg["P"]["calibration"]
    if f.exists():
        learned = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        for k in ("version", "vol_mult", "platt_t1", "platt_sl", "min_p_t1", "platt_t1_by_regime"):
            if k in learned:
                cal[k] = learned[k]
        locked = cfg["model"].get("drift_locked") or []            # these stay at the prior
        cal["drift_coef"].update({k: v for k, v in learned.get("drift_coef", {}).items() if k not in locked})
        if a1["mode"] == "auto" and learned.get("after_t1_mode") in MODES:
            cal["after_t1_mode"] = learned["after_t1_mode"]
    cfg["calib"] = cal
    return cfg


def platt(p, ab):
    p = np.clip(p, 1e-4, 1 - 1e-4)
    z = ab["a"] + ab["b"] * np.log(p / (1 - p))
    return 1 / (1 + np.exp(-z))


# ============================================================================================ bars (bhavcopy)
class BarStore:
    """Adjusted daily bars for a set of symbols from the cached bhavcopy panel (up to and including `day`)."""

    def __init__(self, day, symbols, max_sessions=760):
        panel = HM.load_panel(day, max_sessions)
        panel = panel[panel["symbol"].isin(set(symbols))]
        W = {c: panel.pivot(index="date", columns="symbol", values=c).sort_index()
             for c in ("open", "high", "low", "close", "prev", "volume")}
        mult, self.events, _ = HM.adjust(W)
        self.W = {c: W[c] * (mult if c != "volume" else 1 / mult) for c in ("open", "high", "low", "close", "volume")}
        self.last_date = W["close"].index[-1]

    def bars(self, sym):
        if sym not in self.W["close"]:
            return None
        df = pd.DataFrame({c: self.W[c][sym] for c in ("open", "high", "low", "close", "volume")})
        df = df[df["close"] > 0].dropna(subset=["close"]).copy()
        df["high"] = df["high"].fillna(df["close"])
        df["low"] = df["low"].fillna(df["close"])
        df["open"] = df["open"].where(df["open"] > 0).fillna(df["close"].shift()).fillna(df["close"])
        df["delivery_pct"] = np.nan
        df.index.name = "date"
        return df.reset_index()


# ============================================================================================ features
def clip1(x):
    return float(max(-1.0, min(1.0, x)))


def num(x, default=0.0):
    try:
        x = float(x)
        return default if math.isnan(x) else x
    except (TypeError, ValueError):
        return default


def news_scores(articles, summary, cfg):
    """Recency-weighted, shrunk sentiment per symbol (-1..1) and the news risk flags."""
    nc = cfg["news"]
    out = {}
    if articles is not None and len(articles) and {"published_at", "sentiment", "symbol"} <= set(articles.columns):
        a = articles.copy()
        a["published_at"] = pd.to_datetime(a["published_at"], errors="coerce", utc=True)
        age = (a["published_at"].max() - a["published_at"]).dt.total_seconds() / 86400
        w = 0.5 ** (age / nc["half_life_days"])
        if "name_in_title" in a:
            w = w * np.where(a["name_in_title"].astype(str).str.lower() == "true", nc["title_boost"], 1.0)
        a["w"], a["ws"] = w, w * pd.to_numeric(a["sentiment"], errors="coerce").fillna(0)
        for sym, r in a.groupby("symbol")[["w", "ws"]].sum().iterrows():
            s = r.ws / r.w if r.w > 0 else 0.0
            out[sym] = {"news_sent": s * r.w / (r.w + nc["shrink"]), "news_risk": []}
    if summary is not None and "news_risk_flags" in summary:
        for _, r in summary.iterrows():
            flags = [t.strip() for t in str(r.get("news_risk_flags") or "").replace(",", ";").split(";")
                     if t.strip() and t.strip().lower() != "nan"]
            out.setdefault(r["symbol"], {"news_sent": 0.0})["news_risk"] = flags
    return out


def features(row, news, cfg):
    """Feature values (except `extension`, which depends on the entry price). Unknown -> 0 (no effect)."""
    m = cfg["model"]
    x = {k: 0.0 for k in FEATURES}
    if pd.notna(row.get("composite")):
        conf = num(row.get("confidence"), 100.0)
        x["fundamental"] = clip1((row["composite"] - m["fundamental_center"]) / m["fundamental_scale"]) \
            * (m["confidence_floor"] + (1 - m["confidence_floor"]) * conf / 100)
    if pd.notna(row.get("technical_score")):
        x["technical"] = clip1((row["technical_score"] - m["technical_center"]) / m["technical_scale"])
    nd = news.get(row["symbol"], {})
    risk = nd.get("news_risk", [])
    x["news"] = clip1(nd.get("news_sent", 0.0) - cfg["news"]["risk_flag_penalty"] * min(len(risk), 3))
    x["red_flags"] = num(row.get("red_flag_count"))
    x["downtrend"] = float(str(row.get("trend_label", "")).startswith("Downtrend"))
    x["below_sma200"] = float(num(row.get("dist_sma200_pct"), 1.0) < 0)
    x["momentum"] = clip1(num(row.get("mom_x")))          # momentum_rank.py: -1 (bottom) .. +1 (top of liquid NSE)
    return x, risk


def drift_score(x, coef):
    return sum(coef.get(k, 0.0) * x.get(k, 0.0) for k in FEATURES)


# ============================================================================================ price levels
def atr_wilder(df, n):
    pc = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    return float(tr.ewm(alpha=1 / n, adjust=False).mean().iloc[-1])


def cluster(levels, tol):
    out, grp = [], []
    for x in sorted(levels):
        if grp and x - grp[-1] > tol:
            out.append(float(np.mean(grp)))
            grp = []
        grp.append(x)
    if grp:
        out.append(float(np.mean(grp)))
    return out


def key_levels(df, atr, lc):
    """Swing highs/lows, moving averages and range extremes, merged when within cluster_atr x ATR."""
    w, lb = lc["pivot_window"], lc["pivot_lookback"]
    d = df.tail(lb + w).reset_index(drop=True)
    hi, lo = d["high"].values, d["low"].values
    lv = []
    for i in range(w, len(d) - w):
        if hi[i] == hi[i - w:i + w + 1].max():
            lv.append(hi[i])
        if lo[i] == lo[i - w:i + w + 1].min():
            lv.append(lo[i])
    c = df["close"]
    extra = {"sma20": c.tail(20).mean(), "sma50": c.tail(50).mean() if len(c) >= 50 else np.nan,
             "sma200": c.tail(200).mean() if len(c) >= 200 else np.nan,
             "high20": df["high"].tail(20).max(), "low20": df["low"].tail(20).min(),
             "high52": df["high"].tail(252).max(), "low52": df["low"].tail(252).min()}
    lv += [v for v in extra.values() if pd.notna(v)]
    return cluster(lv, lc["cluster_atr"] * atr), extra


def tick_for(price, rules):
    for limit, tick in rules:
        if price < limit:
            return tick
    return rules[-1][1]


def rnd(x, tick, how="nearest"):
    f = {"nearest": round, "down": math.floor, "up": math.ceil}[how]
    return round(f(x / tick + (1e-9 if how != "nearest" else 0)) * tick, 2)


def position(cfg, entry, sl):
    """(qty, qty sold at T1)"""
    sz = cfg["sizing"]
    q = int(min(sz["capital"] * sz["risk_per_trade_pct"] / 100 / (entry - sl),
                sz["capital"] * sz["max_position_pct"] / 100 / entry))
    q1 = q if q <= 1 else int(math.ceil(q * cfg["levels"]["t1_exit_fraction"]))
    return q, q1


# ============================================================================================ simulation
class Simulator:
    """Bootstrapped OHLC paths in log space relative to the last close (zero drift; drift is added per entry)."""

    def __init__(self, df, sc, rng, vol_mult=1.0, n_paths=None):
        d = df.tail(sc["history_bars"] + 1)
        pc = d["close"].shift().values[1:]
        o = np.log(d["open"].values[1:] / pc)
        h = np.log(d["high"].values[1:] / pc)
        l = np.log(d["low"].values[1:] / pc)
        c = np.log(d["close"].values[1:] / pc)
        h, l = np.maximum(h, np.maximum(o, c)), np.minimum(l, np.minimum(o, c))
        ok = np.isfinite(c) & np.isfinite(o) & np.isfinite(h) & np.isfinite(l) & (np.abs(c) < sc["jump_threshold"])
        o, h, l, c = o[ok], h[ok], l[ok], c[ok]
        m = c.mean()
        o, h, l, c = o - m, h - m, l - m, c - m
        sl = float(c.std())
        recent = float(c[-60:].std()) if len(c) >= 60 else sl
        scale = (float(np.clip(recent / sl, *sc["vol_regime_clip"])) if sl > 0 else 1.0) * vol_mult
        o, h, l, c = o * scale, h * scale, l * scale, c * scale
        self.sigma = sl * scale
        self.W, self.H = sc["entry_window_days"], sc["horizon_days"]
        T = self.W + self.H
        idx = rng.integers(0, len(c), size=(n_paths or sc["n_paths"], T))
        cum = np.cumsum(c[idx], axis=1)
        prev = np.concatenate([np.zeros((len(idx), 1)), cum[:, :-1]], axis=1)
        self.O, self.Hh, self.L, self.C = prev + o[idx], prev + h[idx], prev + l[idx], cum
        self.t1 = np.arange(1, T + 1)

    def paths(self, mu):
        d = mu * self.t1
        return self.O + d, self.Hh + d, self.L + d, self.C + d


def first_hit(running, levels, below):
    """Index of the first day the running min (below=True) / max reaches each level; H if never. -> (N, len(levels))"""
    lv = np.asarray(levels)[None, None, :]
    miss = running[:, :, None] > lv if below else running[:, :, None] < lv
    return miss.sum(axis=1)


def protective_exit(mode, Op, Hp, Lp, tT, T, entry, atr, trail_atr):
    """Stop on the remaining half after T1, for every path and every T1 candidate.

    Op/Hp/Lp: (n, H) prices from the fill day; tT: (n, M) first day each target is touched (H = never).
    Returns (day of the protective exit, exit price), each (n, M); day = H when the stop is never hit.
    breakeven: stop at entry;  t1: stop at T1;  trail: max(entry, highest high since T1 day - trail_atr x ATR)
    (the high of day t moves the stop from day t + 1). A gap below the stop fills at the open.
    """
    n, H = Lp.shape
    days = np.arange(H)[None, :, None]
    after = days > tT[:, None, :]                                              # (n, H, M) strictly after T1 day
    if mode == "breakeven":
        level = np.full((1, 1, len(T)), entry)
    elif mode == "t1":
        level = T[None, None, :]
    else:
        hm = np.where(days >= tT[:, None, :], Hp[:, :, None], -np.inf)
        prev_hi = np.concatenate([np.full((n, 1, len(T)), -np.inf), np.maximum.accumulate(hm, axis=1)[:, :-1, :]], axis=1)
        level = np.maximum(entry, prev_hi - trail_atr * atr)
    level = np.broadcast_to(level, (n, H, len(T)))
    cond = after & (Lp[:, :, None] <= level)
    hit = cond.any(axis=1)
    tP = np.where(hit, cond.argmax(axis=1), H)
    tPc = np.minimum(tP, H - 1)
    o_p = np.take_along_axis(Op, tPc, axis=1)
    lv = np.take_along_axis(level, tPc[:, None, :], axis=1)[:, 0, :]
    return tP, np.minimum(lv, o_p)


def evaluate_entry(sim, mu, c0, entry, kind, stops, targets_fn, ctx, cfg, keep_all=False):
    """Best (T1, T2) for every stop of one entry. Returns list of plan dicts."""
    O, Hh, L, C = sim.paths(mu)
    N, W = O.shape[0], sim.W
    e = math.log(entry / c0)
    if kind == "market":
        f = np.full(N, -1)
        filled = np.ones(N, bool)
        ep = np.full(N, entry)
    else:
        win = (L[:, :W] <= e) if kind == "limit" else (Hh[:, :W] >= e)
        filled = win.any(axis=1)
        f = np.where(filled, win.argmax(axis=1), -1)
        o_f = O[np.arange(N), np.maximum(f, 0)]
        ep = c0 * np.exp(np.maximum(e, o_f) if kind == "stop" else np.minimum(e, o_f))
    p_touch = filled.mean()
    if p_touch < 0.02:
        return []
    sel = np.where(filled)[0]
    # day 0 = the fill day (market: the first session); a limit / stop order is then held for sim.H more sessions
    off = 0 if kind == "market" else 1
    H = sim.H + off                                                                # days in the window; H = "never"
    idx = f[sel, None] + 1 - off + np.arange(H)[None, :]
    Ow, Hw, Lw, Cw = (np.take_along_axis(a[sel], idx, axis=1) for a in (O, Hh, L, C))
    ep = ep[sel]
    open0 = Ow[:, 0].copy()
    if off:                                                                        # same rules as fill_day_bar()
        ep_l = np.log(ep / c0)
        after0 = np.minimum(ep_l, Cw[:, 0])                                        # low known to come after the fill
        Ow[:, 0] = ep_l
        if kind == "limit":
            Hw[:, 0] = np.where(open0 <= e, Hw[:, 0], np.maximum(ep_l, Cw[:, 0]))
    Op, Hp, Lp = c0 * np.exp(Ow), c0 * np.exp(Hw), c0 * np.exp(Lw)
    runmin, runmax = np.minimum.accumulate(Lw, axis=1), np.maximum.accumulate(Hw, axis=1)
    if kind == "stop":
        runmin_late = np.minimum.accumulate(np.concatenate([after0[:, None], Lw[:, 1:]], axis=1), axis=1)
    c_end = c0 * np.exp(Cw[:, -1])

    lc, cc, cal = cfg["levels"], cfg["costs"], cfg["calib"]
    mode, trail_atr, atr = cal["after_t1_mode"], cfg["after_t1"]["trail_atr"], ctx["atr"]
    plans = []
    for S in stops:
        risk = entry - S
        qty, q1 = position(cfg, entry, S)
        if qty < 1:
            continue
        f1 = q1 / qty
        T = np.array(targets_fn(entry, risk))
        if len(T) < 2:
            continue
        lt = np.log(T / c0)
        s_l = math.log(S / c0)
        tS = first_hit(runmin, [s_l], below=True)[:, 0]
        if kind == "stop":                                 # opened below SL, then rallied to the entry: that low is old
            tS = np.where(open0 <= s_l, first_hit(runmin_late, [s_l], below=True)[:, 0], tS)
        stop_px = np.minimum(S, Op[np.arange(len(sel)), np.minimum(tS, H - 1)])
        tT = first_hit(runmax, lt, below=False)                                    # (n, M)
        tP, prot_px = protective_exit(mode, Op, Hp, Lp, tT, T, entry, atr, trail_atr)

        t1, tp, t2 = tT[:, :, None], tP[:, :, None], tT[:, None, :]
        tSb = tS[:, None, None]
        stopped = (tSb < H) & (tSb <= t1)
        hit1 = ~stopped & (t1 < H)
        to_t2 = hit1 & (t2 < tp) & (t2 < H)
        to_p = hit1 & ~to_t2 & (tp < H)
        rem_px = np.where(to_t2, T[None, None, :], np.where(to_p, prot_px[:, :, None], c_end[:, None, None]))
        e3 = ep[:, None, None]
        pnl = np.where(stopped, stop_px[:, None, None] - e3,
                       np.where(hit1, f1 * (T[None, :, None] - e3) + (1 - f1) * (rem_px - e3), c_end[:, None, None] - e3))
        R = pnl / risk
        exit_day = np.maximum(np.where(stopped, tSb, np.where(to_t2, t2, np.where(to_p, tp, H))) - off, 0)
        p_fill = p_touch
        if kind != "stop":                                 # opens at / below SL: the order is cancelled, not filled
            keep = open0 > s_l
            if not keep.all():
                if keep.sum() < 0.02 * N:
                    continue
                p_fill = p_touch * keep.mean()
                R, stopped, hit1, to_t2, exit_day, tT = (a[keep] for a in (R, stopped, hit1, to_t2, exit_day, tT))
        ev, sd = R.mean(axis=0), R.std(axis=0)
        p_sl_raw, p_t1_raw, p_t2 = stopped.mean(axis=0), hit1.mean(axis=0), to_t2.mean(axis=0)
        p_t1 = platt(p_t1_raw, cal["platt_t1"])
        cost_R = cc["round_trip_pct"] / 100 * entry / risk
        pen = ctx["results_penalty"] + (cc["reach_penalty_R"] * np.maximum(0.0, cc["min_p_t2"] - p_t2) if f1 < 1 else 0.0)
        score = p_fill * (ev - cost_R - cc["risk_aversion"] * sd - pen)
        # break-even P(T1) of a plain "win at T1 / lose at SL" trade, costs included: the edge is how far the
        # calibrated P(T1) sits above it (a 0.4R target needs ~72%; a 1R target ~51%)
        rr = (T[:, None] - entry) / risk                                           # (M, 1)
        be = (1 + cost_R) / (1 + rr)
        edge = p_t1 - be
        valid = (T[None, :] >= T[:, None] + lc["min_t1_t2_gap_r"] * risk) \
            & (T[:, None] >= entry + lc["min_rr_t1"] * risk) \
            & (T[:, None] >= entry * (1 + lc["min_t1_pct"] / 100))
        if lc.get("selection", "p_t1") == "edge":
            valid = valid & (edge >= lc.get("min_edge_p_t1", 0.0))
            if kind == "limit" and lc.get("limit_t1_above_close", False):
                valid = valid & (T[:, None] > c0)          # a dip-buy whose T1 is below today's price is not a plan
        else:                                              # legacy: only plans with a high P(T1) (near targets)
            valid = valid & (p_t1 >= cal["min_p_t1"])
        score = np.where(valid, score, -np.inf)
        order = np.argsort(score, axis=None)[::-1]
        for flat in (order[:200] if keep_all else order[:1]):
            i, j = np.unravel_index(flat, score.shape)
            if not np.isfinite(score[i, j]):
                break
            h1 = hit1[:, i, 0]
            d1 = tT[h1, i] + 1 - off                                                     # sessions from fill to T1
            plans.append({"entry": entry, "sl": S, "t1": T[i], "t2": T[j], "kind": kind, "p_fill": p_fill,
                          "p_sl_raw": p_sl_raw[i, 0], "p_sl": float(platt(p_sl_raw[i, 0], cal["platt_sl"])),
                          "p_t1_raw": p_t1_raw[i, 0], "p_t1": float(p_t1[i, 0]), "p_t2": p_t2[i, j],
                          "be_p_t1": float(be[i, 0]), "edge_p_t1": float(edge[i, 0]),
                          "ev_R": ev[i, j], "std_R": sd[i, j], "cost_R": cost_R, "score": score[i, j],
                          "cost": -score[i, j], "exp_days": float(exit_day[:, i, j].mean()), "mu": mu,
                          "exp_days_t1": float(np.median(d1)) if len(d1) else np.nan,
                          "p75_days_t1": float(np.percentile(d1, 75)) if len(d1) else np.nan,
                          "qty": qty, "qty_t1": q1})
    return plans


# ============================================================================================ per stock
def plan_stock(row, df, news, cfg, rng, explain=False, n_paths=None):
    lc, sc, m, cal = cfg["levels"], cfg["simulation"], cfg["model"], cfg["calib"]
    out = {"symbol": row["symbol"], "name": row.get("name"), "notes": [], "after_t1": cal["after_t1_mode"],
           "min_p_t1": cal["min_p_t1"]}
    x, risk_flags = features(row, news, cfg)
    if risk_flags:
        out["notes"].append("news risk: " + ",".join(risk_flags))
    if df is None or len(df) < 60:
        out.update(action="AVOID")
        out["notes"].append("no / too few price bars")
        return out, []

    c0 = float(df["close"].iloc[-1])
    atr = atr_wilder(df, lc["atr_period"])
    sim = Simulator(df, sc, rng, vol_mult=cal["vol_mult"], n_paths=n_paths)
    levels, extra = key_levels(df, atr, lc)
    tick = tick_for(c0, lc["tick_rules"])
    coef = cal["drift_coef"]
    x["extension"] = max(0.0, (c0 - extra["sma20"]) / atr - m["extension_free_atr"])
    conv = clip1(drift_score(x, coef) / m["drift_ref"])
    out.update(conviction=round(conv, 3), close=c0, last_bar=pd.Timestamp(df["date"].iloc[-1]).date().isoformat(),
               atr=round(atr, 2), atr_pct=round(atr / c0 * 100, 2), sigma_used=sim.sigma, vol_mult=cal["vol_mult"],
               drift_20d_pct=round(drift_score(x, coef) * sim.sigma * sc["horizon_days"] * 100, 2),
               coef_version=cal["version"], **{f"x_{k}": round(v, 4) for k, v in x.items()})

    dtr = row.get("days_to_results")
    results_penalty = 0.0
    if pd.notna(dtr) and dtr <= (sc["entry_window_days"] + sc["horizon_days"]) * 7 / 5:
        results_penalty = cfg["costs"]["results_gap_penalty_R"]
        out["notes"].append(f"results in {int(dtr)}d")
    if x["extension"] > 0:
        out["notes"].append(f"extended {x['extension'] + m['extension_free_atr']:.1f} ATR above SMA20")

    entries = [(c0, "market", "market")]
    for s in levels:
        if 0.25 * atr <= c0 - s <= lc["pullback_max_atr"] * atr:
            entries.append((s + lc["entry_buffer_atr"] * atr, "limit", "pullback to support"))
        if 0 < s - c0 <= lc["breakout_max_atr"] * atr:
            entries.append((s + lc["entry_buffer_atr"] * atr, "stop", "breakout above resistance"))
    for k in lc["pullback_atr_steps"]:
        entries.append((c0 - k * atr, "limit", f"pullback {k} ATR"))
    kinds = set(lc.get("entry_kinds") or ("market", "limit", "stop"))   # e.g. [market, stop]: no dip-buy plans
    entries = [e for e in entries if e[1] in kinds and e[0] > 0]   # ATR > price (bad split data): no level <= 0
    seen, cand = set(), []
    for E, kind, why in entries:
        E = c0 if kind == "market" else rnd(E, tick)
        if (E, kind) not in seen:
            seen.add((E, kind))
            cand.append((E, kind, why))

    def stops_for(E):
        st = [s - lc["stop_buffer_atr"] * atr for s in levels if s < E - lc["min_stop_atr"] * atr]
        st += [E - k * atr for k in lc["stop_atr_steps"]]
        st = {rnd(s, tick, "down") for s in st if s > 0}
        max_stop = lc.get("max_stop_atr") or float("inf")         # support-based stops are capped too
        return sorted(s for s in st if lc["min_risk_pct"] <= (E - s) / E * 100 <= lc["max_risk_pct"]
                      and lc["min_stop_atr"] * atr <= E - s <= max_stop * atr + 1e-9)

    def targets_for(E, risk):
        t = [r - lc["target_buffer_atr"] * atr for r in levels]
        t += [E + r * risk for r in lc["target_r_steps"]] + [E + k * atr for k in lc["target_atr_steps"]]
        return sorted({rnd(v, tick, "down") for v in t if v >= E + lc["min_rr_t1"] * risk})

    plans = []
    ctx = {"results_penalty": results_penalty, "atr": atr}
    for E, kind, why in cand:
        xe = dict(x, extension=max(0.0, (E - extra["sma20"]) / atr - m["extension_free_atr"]))
        mu = drift_score(xe, coef) * sim.sigma
        for p in evaluate_entry(sim, mu, c0, E, kind, stops_for(E), targets_for, ctx, cfg, keep_all=explain):
            p["setup"] = why
            plans.append(p)
    plans.sort(key=lambda p: -p["score"])
    if not plans:
        out.update(action="AVOID")
        if lc.get("selection", "p_t1") == "edge":
            out["notes"].append(f"no plan with T1 >= {lc['min_rr_t1']}R, stop <= {lc.get('max_stop_atr')} ATR / "
                                f"{lc['max_risk_pct']}% and an edge >= {lc.get('min_edge_p_t1', 0):.0%} over break-even")
        else:
            out["notes"].append(f"no plan with P(T1) >= {cal['min_p_t1']:.0%} and the risk rules")
        return out, []
    best = plans[0]
    E, S = best["entry"], best["sl"]
    out.update(setup=best["setup"], order={"market": "MARKET", "limit": "LIMIT", "stop": "BUY-STOP"}[best["kind"]],
               entry=round(E, 2), sl=S, t1=best["t1"], t2=best["t2"], risk_pct=round((E - S) / E * 100, 2),
               t1_pct=round((best["t1"] / E - 1) * 100, 2), t2_pct=round((best["t2"] / E - 1) * 100, 2),
               rr_t1=round((best["t1"] - E) / (E - S), 2), rr_t2=round((best["t2"] - E) / (E - S), 2),
               qty=best["qty"], qty_t1=best["qty_t1"], qty_t2=best["qty"] - best["qty_t1"],
               p_fill=round(best["p_fill"], 3), p_t1=round(best["p_t1"], 3), p_t1_raw=round(best["p_t1_raw"], 3),
               p_sl=round(best["p_sl"], 3), p_sl_raw=round(best["p_sl_raw"], 3), p_t2=round(best["p_t2"], 3),
               be_p_t1=round(best["be_p_t1"], 3), edge_p_t1=round(best["edge_p_t1"], 3),
               ev_R=round(best["ev_R"], 3), cost_R=round(best["cost_R"], 3), score_R=round(best["score"], 3),
               cost=round(best["cost"], 3), exp_days=round(best["exp_days"], 1),
               exp_days_t1=best["exp_days_t1"], p75_days_t1=best["p75_days_t1"])
    if out["qty_t2"] == 0:
        out["notes"].append("1 share: all sold at T1")
    if best["kind"] == "limit":
        out["notes"].append(f"only if it dips to {E:.2f} (now {c0:.2f})")
    elif best["kind"] == "stop":
        out["notes"].append(f"only if it rises to {E:.2f} (now {c0:.2f})")

    d = cfg["decision"]
    liq = row.get("avg_traded_value_20d_cr")
    if pd.notna(liq) and liq < d["min_liquidity_cr"]:
        out["action"] = "AVOID"
        out["notes"].append(f"illiquid ({liq:.1f} cr/day)")
    elif d.get("rule", "score") == "edge":
        # buy on the edge over break-even alone: in the backtest neither score_R nor conviction ranked trades
        # (buys by score_R >= 0.05 averaged -0.11R); edge >= 0.05 averaged +0.03R. The rest stay WATCH.
        if best["edge_p_t1"] >= d["min_edge_buy"]:
            out["action"] = {"market": "BUY_NOW", "limit": "BUY_LIMIT", "stop": "BUY_ABOVE"}[best["kind"]]
        else:
            out["action"] = "WATCH"
            out["notes"].append(f"edge {best['edge_p_t1']:.1%} < {d['min_edge_buy']:.0%} over break-even")
    elif conv < d["min_conviction"]:
        out["action"] = "AVOID"
        out["notes"].append("low conviction")
    elif best["score"] <= 0:
        out["action"] = "AVOID"
        out["notes"].append("no positive-expectancy plan")
    elif best["score"] < d["min_score_R"]:
        out["action"] = "WATCH"
    else:
        out["action"] = {"market": "BUY_NOW", "limit": "BUY_LIMIT", "stop": "BUY_ABOVE"}[best["kind"]]
    return out, plans


# ============================================================================================ replay (real bars)
def fill_day_bar(order, o, h, l, c, E, S):
    """(open, high, low) of the fill day as the position saw it: only prices that came after the fill.
    LIMIT      the low always follows the fill. The high does only if the bar opened at / below the entry; otherwise
               it may be the morning high from before the dip, so only the close counts.
    BUY-STOP   the high always follows the fill. The low may have come first; SL counts first, as everywhere here,
               unless the bar opened at / below SL: then that low is known to be old and only the close counts."""
    if order == "LIMIT":
        ep = min(o, E)
        return ep, (h if o <= E else max(ep, c)), l
    ep = max(o, E)
    return ep, h, (l if o > S else min(ep, c))


def replay(p, fut, W, H, cost_pct, mode, trail_atr=2.0):
    """Apply the trade rules to real bars after the plan date (fut = later bars, oldest first).
    Same rules as the simulation, with the given after-T1 stop mode. The fill day counts (fill_day_bar): a stop hit on
    it is a loss with days_held 0. A LIMIT / MARKET order whose fill bar opens at / below SL is cancelled, like the
    paper executor does (exit_reason "cancelled", not filled). Also returns days to T1 and MFE/MAE in R."""
    r = {"filled": False, "fill_day": np.nan, "hit_t1": False, "hit_sl": False, "hit_t2": False,
         "exit_reason": "open", "R_gross": np.nan, "R_net": np.nan, "days_held": np.nan, "days_to_t1": np.nan,
         "mfe_R": np.nan, "mae_R": np.nan, "t1_known": False, "complete": False}
    o, h, l, c = (fut[k].to_numpy(dtype=float, copy=True) for k in ("open", "high", "low", "close"))
    n = len(fut)
    E, S, T1, T2 = p["entry"], p["sl"], p["t1"], p["t2"]
    atr = p.get("atr") or 0.0
    qty, q1 = p.get("qty") or 1, p.get("qty_t1") or 1
    f1 = q1 / qty if qty else 1.0
    risk = E - S
    if not (risk > 0) or n == 0:
        return r
    order = p["order"]
    if order == "MARKET":
        ep, start, fill, end = o[0], 0, 0, H - 1
    else:
        fill = None
        for i in range(min(W, n)):
            if (order == "LIMIT" and l[i] <= E) or (order == "BUY-STOP" and h[i] >= E):
                fill = i
                break
        if fill is None:
            if n >= W:
                r.update(exit_reason="unfilled", complete=True, t1_known=True)
            return r
        start, end = fill, fill + H
    if order != "BUY-STOP" and o[fill] <= S:
        r.update(exit_reason="cancelled", complete=True, t1_known=True)
        return r
    if order != "MARKET":
        o[fill], h[fill], l[fill] = fill_day_bar(order, o[fill], h[fill], l[fill], c[fill], E, S)
        ep = o[fill]
    day1 = 1 if order == "MARKET" else 0                   # days are counted from the fill day = 0 (market: 1)
    r.update(filled=True, fill_day=fill)
    seg = slice(start, min(end + 1, n))
    if n > start:
        r["mfe_R"], r["mae_R"] = (h[seg].max() - ep) / risk, (l[seg].min() - ep) / risk
    booked, phase, hi_since = 0.0, 1, -np.inf
    for t in range(start, min(end + 1, n)):
        if phase == 1:
            if l[t] <= S:
                booked = min(o[t], S) - ep
                r.update(hit_sl=True, exit_reason="sl", days_held=t - start + day1)
                break
            if h[t] >= T1:
                r.update(hit_t1=True, days_to_t1=t - start + day1)
                booked = f1 * (T1 - ep)
                if f1 >= 1:
                    r.update(exit_reason="t1", days_held=t - start + day1)
                    break
                if h[t] >= T2:
                    booked += (1 - f1) * (T2 - ep)
                    r.update(hit_t2=True, exit_reason="t2", days_held=t - start + day1)
                    break
                phase, hi_since = 2, h[t]
        else:
            stop = E if mode == "breakeven" else T1 if mode == "t1" else max(E, hi_since - trail_atr * atr)
            if l[t] <= stop:
                booked += (1 - f1) * (min(o[t], stop) - ep)
                r.update(exit_reason=f"{mode}_stop", days_held=t - start + day1)
                break
            if h[t] >= T2:
                booked += (1 - f1) * (T2 - ep)
                r.update(hit_t2=True, exit_reason="t2", days_held=t - start + day1)
                break
            hi_since = max(hi_since, h[t])
        if t == end:
            booked += (1 if phase == 1 else 1 - f1) * (c[t] - ep)
            r.update(exit_reason="time", days_held=H)
    if r["exit_reason"] == "open":
        r["t1_known"] = r["hit_t1"]
        return r
    r.update(complete=True, t1_known=True, R_gross=booked / risk, R_net=booked / risk - cost_pct / 100 * E / risk)
    return r


def forward(c0, fut, H):
    if len(fut) >= H:
        return math.log(fut["close"].iloc[H - 1] / c0), True
    return np.nan, False
