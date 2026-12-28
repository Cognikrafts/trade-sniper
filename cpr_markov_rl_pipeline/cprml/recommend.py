"""The live recommendation list (spec 9.1) and its paper-trade log (FR-OUT-03). PAPER TRADING ONLY: the strategy failed
its tests (docs/CPR_Markov_RL_Findings.md).

    python -m cprml.recommend             # the list for the next session's week + the state of earlier picks

How the list is made. The coming session is added to the price panel as an empty bar, then the backtest's own functions
run on it (cpr.features, backtest.simulate_candidates, markov.hit_rates, events.flags, validate.b_rules,
backtest.select), so the list is what Variant B with the event rules would have picked. Only bars before that session
are used. Model: CPR + HMM regime + Markov tables + event rules. The RL agents (bandit, Q-learning) were not built,
because the layer they would learn from failed its gate; the spec's fallback in that case is Markov-only.

Weekly CPR = swing trades: new orders only on a week's first session, valid for 5 sessions, held at most 5 sessions from
the fill. On other days the same list is shown with the current state of each order.
A list is frozen at 09:15 of its first session. One made later is marked late and kept out of the score.

Differences from the backtest, all on the safe side: a stock with a split, bonus, rights issue or demerger inside the
trade's window is left out (its levels would be on the old price), and prices are rounded to NSE's price steps.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yaml

from . import backtest as B
from . import config as C
from . import cpr, data, events, levels, markov, mood, regime, sim
from . import report as Rp
from . import validate as V
from .phase2 import regimes_cached

log = logging.getLogger("cprml.recommend")
IST = ZoneInfo("Asia/Kolkata")
sys.path.insert(0, str(C.ROOT / "steps"))
sys.path.insert(0, str(C.ROOT.parent / "watchlist_pipeline" / "pipeline"))
WARNING = ("PAPER TRADING ONLY. These rules lost money after costs in testing (weekly rules about -0.19R per trade; the "
           "filtered version used here made too few trades to prove anything). Do not trade real money on this list.")


# =============================================================== sessions
def nse_calendar():
    from trading_calendar import TradingCalendar
    return TradingCalendar(C.ROOT.parent / "watchlist_pipeline/data/market_data/reference/holidays")


def future_sessions(cal, start: date, n: int) -> list[pd.Timestamp]:
    """The first n NSE sessions on or after start."""
    out, d = [], start
    while len(out) < n:
        if cal.is_trading_day(d)[0]:
            out.append(pd.Timestamp(d))
        d += timedelta(days=1)
    return out


def next_session(cal, now: datetime, ready_hour: int = 20) -> pd.Timestamp:
    """The session a list made now is for: today until its closing data is out, then the next one."""
    d = now.date() if now.hour < ready_hour else now.date() + timedelta(days=1)
    return future_sessions(cal, d, 1)[0]


def first_of_period(cal, day: pd.Timestamp, tf: str) -> pd.Timestamp:
    """The first session of the CPR period that day belongs to: the day its orders were placed."""
    start = cpr.period_key(pd.Series([day]), tf).iloc[0]
    return future_sessions(cal, start.date(), 1)[0]


# =============================================================== the panel with the coming session
def live_panel(cfg: dict, panel: pd.DataFrame, D: pd.Timestamp) -> pd.DataFrame:
    """Bars before D plus one empty bar on D per stock that traded in the last session, with the columns the panel
    has before D's open. The columns follow data.panel()."""
    h = panel[panel["date"] < D]
    last = h["sess"].max()
    h = h.assign(series=h["series"].astype(str))
    tail = h[h["sess"] == last]
    new = tail.assign(date=D, sess=last + 1, bar_gap=1.0)
    new[["close", "adj_open", "adj_high", "adj_low", "adj_close", "ret", "value"]] = np.nan
    new["volume"] = 0
    new["member"] = data.member_mask(new.reset_index(drop=True), data.members(cfg))
    v = h[h["symbol"].isin(set(tail["symbol"]))].groupby("symbol", sort=False)["value"]
    med = v.apply(lambda s: s.iloc[-20:].median() if s.iloc[-20:].notna().sum() >= 10 else np.nan) / 1e7
    new["turnover_cr"] = new["symbol"].map(med)
    d = cfg["data"]
    new["tradable"] = new["series"].isin(d["trade_series"]) & new["member"] & (new["turnover_cr"] >= d["min_turnover_cr"])
    return pd.concat([h, new], ignore_index=True).sort_values(["symbol", "date"], kind="stable").reset_index(drop=True)


def feature_table(cfg: dict, panel: pd.DataFrame) -> pd.DataFrame:
    df = cpr.features(panel, cfg)
    df["atr"] = cpr.atr(df, cfg["levels"]["atr_period"])
    return df


# =============================================================== regimes: one stored model per quarter
def quarter_model(cfg: dict, folder: Path, grid, periods, q: pd.Timestamp, mid: int) -> dict:
    f = folder / f"{C.config_hash({k: cfg[k] for k in ('cpr', 'data', 'regime')})}_{q.date()}.json"
    if f.exists():
        return {k: np.array(v) if isinstance(v, list) else v for k, v in json.loads(f.read_text()).items()}
    m = regime.fit_quarter(cfg, grid, periods, q, mid)
    if "means" not in m:
        raise RuntimeError(f"no regime model for {q.date()}: only {m['n_seq']} stocks have enough history")
    folder.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({k: v.tolist() if isinstance(v, np.ndarray) else v for k, v in m.items()}))
    log.info("regime model fitted for the quarter from %s", q.date())
    return m


def live_regimes(cfg: dict, folder: Path, feats: pd.DataFrame, period: pd.Timestamp) -> pd.DataFrame:
    """The regime of every period before `period`. Quarters the study has finished come from its cached table; from its
    last quarter on, each quarter's model is fitted once (about half a minute) and stored."""
    base, fits = regimes_cached(cfg, feats)
    q, mid = pd.Timestamp(fits[-1]["fit_at"]), int(fits[-1]["model_id"])
    parts = [base[base["period"] < min(q, period)]]
    if q < period:
        obs = regime.period_obs(cfg, feats, data.prices(cfg))
        syms, periods, grid = regime.obs_grid(obs[obs["period"] < period])
        while q <= pd.Timestamp(periods[-1]):
            nq = q + pd.DateOffset(months=cfg["regime"]["retrain_months"])
            m = quarter_model(cfg, folder, grid, periods, q, mid)
            t, p = regime.quarter_probs(m, grid, periods, q, nq)
            k = len(t)
            r = pd.DataFrame({"symbol": np.repeat(syms, k), "period": np.tile(periods[t], len(syms)),
                              "p_down": p[:, :, 0].ravel(), "p_side": p[:, :, 1].ravel(), "p_up": p[:, :, 2].ravel(),
                              "model_id": mid})
            r = r[r["p_up"].notna()]
            r["regime"] = regime.LABELS[np.argmax(r[["p_down", "p_side", "p_up"]].to_numpy(), 1)]
            parts.append(r)
            q, mid = nq, mid + 1
    reg = pd.concat(parts, ignore_index=True)
    # markov.attach gives each period the regime of the one before it, so `period` itself needs a row
    here = pd.DataFrame({"symbol": reg["symbol"].unique(), "period": period, "regime": None})
    return pd.concat([reg, here], ignore_index=True)


# =============================================================== what blocks a stock
def pending_actions(cfg: dict, first: pd.Timestamp, last: pd.Timestamp) -> set[str]:
    """Stocks whose price scale changes in [first, last]: split, bonus, consolidation, rights, demerger, ..."""
    from nse_archive import later_actions
    from price_adjust import classify
    ca = pd.read_csv(C.path(cfg, "market") / "corporate/corporate_actions.csv", dtype=str,
                     usecols=["symbol", "exDate", "subject"])
    ex = pd.to_datetime(ca["exDate"].str.strip(), format="%d-%b-%Y", errors="coerce")
    ca = ca.assign(ex_date=ex, symbol=ca["symbol"].str.strip())
    ca = ca[[bool(classify(t)) for t in ca["subject"]]]
    ca = pd.concat([ca, later_actions(C.path(cfg, "market") / "corporate", ca)], ignore_index=True)
    return {s for s, x, t in zip(ca["symbol"], ca["ex_date"], ca["subject"]) if first <= x <= last and classify(t)}


def pending_results(cfg: dict, before: pd.Timestamp, first: pd.Timestamp, last: pd.Timestamp) -> set[str]:
    """Stocks with an announced results meeting after the session `before`, up to `last` (results of the weekend
    before `first` move its open, so they count, as in the backtest). events.results_block alone cannot see these: its
    file (results_dates.csv) has a quarter only after its results were filed."""
    from nse_archive import results_meetings
    m = results_meetings(C.path(cfg, "market") / "corporate")
    known = m["announced"] < first + pd.Timedelta(cfg["events"]["decision_time"])
    return set(m.loc[known & (m["meeting_date"] > before) & (m["meeting_date"] <= last), "symbol"])


def mood_mask(d: pd.DataFrame, action: str) -> np.ndarray:
    """The mood part of validate.variant_g."""
    if action == "skip_risk_off":
        return (d["mood_class"] != "risk_off").values
    if action == "risk_on_only":
        return (d["mood_class"] == "risk_on").values
    if action == "skip_negative":
        return (d["mood"] >= 0).values
    if action not in ("none", "half_risk_off"):
        raise ValueError(action)
    return np.ones(len(d), bool)


# =============================================================== the list
def score(cfg: dict, rc: dict, D: pd.Timestamp, sessions: pd.DatetimeIndex) -> pd.DataFrame:
    """Every valid TC setup of session D with its Markov rates, regime, mood, events, and `pick` = its rank or 0.
    sessions: past sessions and enough future ones to place results and policy dates."""
    cfg = C.merge(cfg, {"levels": {"entry_types": ["tc"]}})
    feats = feature_table(cfg, live_panel(cfg, data.panel(cfg), D))
    period = feats.loc[feats["date"] == D, "period"].iloc[0]
    cand = B.simulate_candidates(cfg, feats)
    cand = markov.attach(cand, live_regimes(cfg, C.ROOT / rc["hmm_dir"], feats, period))
    cand = cand.join(markov.hit_rates(cand, cfg))
    d = cand[cand["date"] == D].copy()
    # the same kind of setup in the past, plainly counted (hit_rates weighs recent trades more)
    done = cand[cand["traded"] & (cand["sess"] + cand["exit_bar"] < d["sess"].max())]
    past = done.groupby(["cell", "rr_band"])["R_net"].agg(past_trades="size", past_avg_R="mean",
                                                          past_win=lambda r: (r > 0).mean())
    d = d.join(past, on=["cell", "rr_band"]).reset_index(drop=True)          # events.flags needs rows numbered from 0

    mt = mood.table(cfg, feats, sessions)
    d = d.join(events.flags(d, cfg, sessions, mt).drop(columns=["above_tc_pct", "below_bc_pct"]))
    i = sessions.get_loc(D)
    end = sessions[i + events.window_bars(cfg) - 1]
    d["action_block"] = d["symbol"].isin(pending_actions(cfg, D, end))
    d["results_block"] |= d["symbol"].isin(pending_results(cfg, sessions[i - 1], D, end))
    ok, sc = V.b_rules(d, cfg, rc["rules"])
    ok = ok & mood_mask(d, rc["mood_action"]) & ~d["action_block"].values
    if cfg["variant_g"]["events_on"]:
        ok &= ~d["results_block"].values
    d["passes"] = ok
    sel = B.select(d, ok, sc, cfg)
    d["pick"] = sel["rank"].reindex(d.index).fillna(0).astype(int)
    d["size_mult"] = d["event_size"] if cfg["variant_g"]["events_on"] else 1.0
    if rc["mood_action"] == "half_risk_off":
        d["size_mult"] *= np.where(d["mood_class"] == "risk_off", 0.5, 1.0)
    return d


def why_not(r, rules: dict) -> str:
    out = []
    if r["ev_R"] != r["ev_R"]:
        return "no regime or probability yet (short history)"
    if r["action_block"]:
        out.append("split / bonus / rights inside the trade window")
    if r["results_block"]:
        out.append("results due inside the trade window")
    if r["ev_R"] < rules["min_ev_R"]:
        out.append(f"expected result {r['ev_R']:+.2f}R after costs")
    if r["p_t1"] < rules["min_p_t1"]:
        out.append(f"P(T1) {r['p_t1']:.1%} below {rules['min_p_t1']:.0%}")
    if not out:
        out.append("list full or sector limit" if r["passes"] else "blocked by the mood or setup rule")
    return "; ".join(out)


def to_tick(p, ticks) -> np.ndarray:
    p = np.asarray(p, float)
    step = np.array([t[1] for t in ticks])[np.searchsorted([t[0] for t in ticks], p, side="left").clip(0, len(ticks) - 1)]
    return np.round(np.round(p / step) * step, 2)


def headlines(cfg: dict, syms, upto: datetime, days: int) -> dict[str, str]:
    f = C.path(cfg, "market") / "news/news_articles.csv"
    if not f.exists():
        return {}
    n = pd.read_csv(f, dtype=str, usecols=["symbol", "published_at", "title"])
    t = pd.to_datetime(n["published_at"], errors="coerce")
    n = n[n["symbol"].isin(set(syms)) & (t >= pd.Timestamp(upto.replace(tzinfo=None)) - pd.Timedelta(days=days))]
    n = n.sort_values("published_at").drop_duplicates("symbol", keep="last")
    return dict(zip(n["symbol"], n["published_at"].str[:10] + ": " + n["title"]))


def as_list(d: pd.DataFrame, cfg: dict, rc: dict, D: pd.Timestamp, sessions, now: datetime) -> pd.DataFrame:
    """Picks first, then the nearest setups that did not qualify, in the spec's columns and in traded prices."""
    order = d.assign(_g=np.where(d["pick"] > 0, d["pick"], 10 ** 6)).sort_values(["_g", "ev_R"], ascending=[True, False])
    x = order.head(int((d["pick"] > 0).sum()) + rc["watch_rows"]).copy()
    buy = (x["pick"] > 0).values
    f, lv = x["adj_factor"].values, cfg["levels"]
    p = {k: to_tick(x[k].values / f, rc["ticks"]) for k in ("entry", "sl", "t1", "t2")}
    qty, _, risk = levels.size(p["entry"], p["sl"], np.ones(len(x)), cfg, x["size_mult"].values)
    i, W, H = sessions.get_loc(D), lv.get("entry_window_days", 1), lv["max_hold_days"]
    news = headlines(cfg, x["symbol"], now, rc["news_days"])
    flags = [", ".join(n for n, c in (("results due", "results_block"), ("policy day: half size", "policy_day"),
                                      ("high VIX: half size", "high_vix"), ("price adjustment due", "action_block")) if r[c])
             for r in x.to_dict("records")]
    out = pd.DataFrame({
        "date": D.date().isoformat(), "rank": np.where(buy, x["pick"], 0), "symbol": x["symbol"].values,
        "sector": x["sector"].values, "signal": np.where(buy, "BUY (paper)", "WATCH"),
        "trade_type": "SWING" if H > 1 else "INTRADAY", "entry_type": "At TC",
        "entry": p["entry"], "sl": p["sl"], "t1": p["t1"], "t2": p["t2"],
        "rr_t1": (p["t1"] - p["entry"]) / (p["entry"] - p["sl"]), "rr_t2": (p["t2"] - p["entry"]) / (p["entry"] - p["sl"]),
        "qty": np.where(buy, qty, 0).astype(int), "risk_rs": np.where(buy, qty * risk, 0).round(0),
        "order_valid_till": sessions[i + W - 1].date().isoformat(), "exit_by": sessions[i + W + H - 2].date().isoformat(),
        "p_t1": x["p_t1"].values, "p_t2": x["p_t2"].values, "p_sl": x["p_sl"].values, "ev_R": x["ev_R"].values,
        "past_trades": x["past_trades"].values, "past_win": x["past_win"].values, "past_avg_R": x["past_avg_R"].values,
        "last_close": (x["prev_close"].values / f).round(2), "cpr_width_pct": x["width_pct"].values,
        "cpr_class": x["width_class"].values, "cpr_relation": x["relation"].values, "regime": x["prev_regime"].values,
        "mood": x["mood"].values, "mood_class": x["mood_class"].values, "event_flags": flags,
        "size_mult": x["size_mult"].values, "exit_plan": "all out at T1, SL, or the close of day " + str(H),
        "model": "Markov-only", "news": [news.get(s, "") for s in x["symbol"]],
        "reason": ["passes every rule" if b else why_not(r, rc["rules"]) for b, r in zip(buy, x.to_dict("records"))]})
    return out.reset_index(drop=True)


# =============================================================== paper log
def outcomes(plan: pd.DataFrame, cfg: dict, px: pd.DataFrame, cal: pd.DatetimeIndex) -> pd.DataFrame:
    """What happened to a list's BUY rows on the bars since, by the backtest's simulator and cost model. Levels are in
    the prices of the day they were made; a split since then rescales them with the bars."""
    lv = cfg["levels"]
    W, H = lv.get("entry_window_days", 1), lv["max_hold_days"]
    K = W + H - 1
    p = plan[plan["rank"] > 0].reset_index(drop=True)
    D = pd.Timestamp(p["date"].iloc[0])
    days = cal[cal >= D][:K]
    n = len(days)
    b = px[px["symbol"].isin(set(p["symbol"])) & (px["date"] < (days[-1] + pd.Timedelta(days=1) if n else D))]
    b = b.assign(symbol=b["symbol"].astype(str))
    f0 = b[b["date"] < D].sort_values("date").groupby("symbol")["adj_factor"].last().reindex(p["symbol"]).values
    bars = []
    for c in ("adj_open", "adj_high", "adj_low", "adj_close"):
        m = b.pivot_table(index="symbol", columns="date", values=c).reindex(index=p["symbol"], columns=days)
        bars.append(np.c_[m.to_numpy(float), np.full((len(p), K - n), np.nan)])
    r = sim.simulate(*(p[k].values * f0 for k in ("entry", "sl", "t1", "t2")), np.full(len(p), "tc"), *bars,
                     t1_fraction=lv["t1_fraction"], cancel_on_gap=lv["cancel_on_gap"], window=W, hold=H)
    s = pd.DataFrame({"entry": p["entry"] * f0, "sl": p["sl"] * f0, "adj_factor": f0,
                      **{k: r[k] for k in ("status", "fill", "gross", "exit_avg", "exit_reason", "days_held", "fill_bar",
                                           "exit_bar", "sell_orders")},
                      **{f"mtm{k}": r["mtm"][:, k] for k in range(K)}})
    s = B.finish(s, cfg, size_mult=p["size_mult"].values)
    filled = (s["status"] == sim.FILLED).values
    still = filled & (s["exit_reason"] == "time").values & (s["fill_bar"].values + H > n)     # not a real exit yet
    state = np.select([(s["status"] == sim.CANCELLED).values, still, filled, np.full(len(p), n < W)],
                      ["cancelled (opened past SL or T1)", "open", "closed", "waiting"], "expired (never filled)")
    day = lambda k: days[int(k)].date().isoformat() if 0 <= k < n else ""                              # noqa: E731
    closed = state == "closed"
    return pd.DataFrame({
        "list_date": p["date"], "symbol": p["symbol"], "late_list": p["late"], "state": state, "qty": p["qty"],
        "entry": p["entry"], "sl": p["sl"], "t1": p["t1"],
        "filled_on": [day(k) if x else "" for k, x in zip(s["fill_bar"], filled)],
        "closed_on": [day(k) if x else "" for k, x in zip(s["exit_bar"], closed)],
        "exit_reason": np.where(closed, s["exit_reason"], ""),
        "exit_price": np.where(closed, (s["exit_avg"] / f0).round(2), np.nan),
        "pnl_rs": np.where(closed, (s["pnl"] - s["cost"]).round(0), np.nan),
        "R_net": np.where(closed, s["R_net"], np.nan),
        "open_R": np.where(still, s["R_gross"], np.nan)})


def paper_log(cfg: dict, root: Path) -> pd.DataFrame:
    """Rebuilt from the frozen lists and the price files every time, so it cannot drift from either."""
    px = data.prices(cfg)
    cal = data.sessions(px)
    out = []
    for f in sorted(root.glob("????-??-??/cpr_recommendations.csv")):
        p = pd.read_csv(f)
        if (p["rank"] > 0).any():
            out.append(outcomes(p, cfg, px, cal))
    df = pd.concat(out, ignore_index=True) if out else pd.DataFrame(
        columns=["list_date", "symbol", "late_list", "state", "R_net", "pnl_rs"])
    df.to_csv(root / "paper_log.csv", index=False)
    return df


def paper_score(lg: pd.DataFrame) -> str:
    done = lg[(lg["state"] == "closed") & ~lg["late_list"].astype(bool)]
    if not len(done):
        return "No paper trade has closed yet."
    return (f"{len(done)} closed: {(done['R_net'] > 0).mean():.0%} won, average {done['R_net'].mean():+.2f}R, "
            f"total Rs {done['pnl_rs'].sum():+,.0f} after costs.")


# =============================================================== output
def short(x: pd.DataFrame, meta: dict, lg: pd.DataFrame, notes: list[str]) -> str:
    """The list in a few lines, for the phone (cpr_short.txt, sent by deploy/vm/scripts/run-cpr.sh)."""
    buy = x[x["rank"] > 0]
    out = [f"Weekly swing, week from {date.fromisoformat(meta['list_for']):%a %d-%b}, PAPER ONLY"
           + (" (late list)" if meta["late"] else "")]
    if len(buy):
        out += [f"{r['rank']}. {r['symbol']}: entry {r['entry']:.2f}, SL {r['sl']:.2f}, T1 {r['t1']:.2f}, qty {r['qty']}, "
                f"P(T1) {r['p_t1']:.0%}" for r in buy.to_dict("records")]
        out.append(f"Cancel if unfilled by {date.fromisoformat(buy['order_valid_till'].iloc[0]):%a %d-%b}.")
    else:
        out.append("NO TRADE this week.")
    out.append(f"{meta['setups']} setups, {meta['passed']} passed. Mood: {meta['mood_class']}.")
    now_open = lg[lg["state"].isin(["open", "waiting"])] if len(lg) else lg
    return "\n".join(out + ([f"Paper trades running: {', '.join(now_open['symbol'])}"] if len(now_open) else []) + notes)


def markdown(x: pd.DataFrame, meta: dict, lg: pd.DataFrame, notes: list[str]) -> str:
    day = lambda s: f"{date.fromisoformat(s):%a %d-%b-%Y}"                                              # noqa: E731
    md = [f"# CPR weekly swing list: week from {day(meta['list_for'])}", "", f"**{WARNING}**", ""]
    md += [f"> {n}" for n in notes] + ([""] if notes else [])
    md += [f"Made {meta['made_at'][:16].replace('T', ' ')} IST from prices up to {day(meta['prices_to'])}."
           + (" **Late:** made after the open, so it does not count in the paper score." if meta["late"] else ""),
           f"Market mood: {meta['mood_class']} ({meta['mood']:+.0f}). Model: CPR + regime + Markov tables + event rules "
           f"(no RL). {meta['setups']} valid setups, {meta['passed']} passed the rules.", ""]
    buy = x[x["rank"] > 0]
    if len(buy):
        md += ["## Paper trades", "", Rp.md_table(pd.DataFrame({
            "#": buy["rank"], "stock": buy["symbol"], "type": buy["trade_type"], "entry": buy["entry"], "SL": buy["sl"],
            "T1": buy["t1"], "T2": buy["t2"], "qty": buy["qty"], "P(T1)": (100 * buy["p_t1"]).map("{:.0f}%".format),
            "P(SL)": (100 * buy["p_sl"]).map("{:.0f}%".format), "expected R": buy["ev_R"], "regime": buy["regime"],
            "flags": buy["event_flags"].fillna("")}), "{:.2f}"), "",
            f"- Entry is at the CPR's top (TC). Place it from {day(meta['list_for'])}; cancel it if unfilled by "
            f"{day(buy['order_valid_till'].iloc[0])}.",
            "- Before it fills, cancel it if the stock opens at or below SL, or at or above T1.",
            f"- Sell everything at T1 or SL, else at the close of the 5th session counting the fill day "
            f"(latest {day(buy['exit_by'].iloc[0])}). T2 is for information.", ""]
        md += [f"- {s}: {t}" for s, t in zip(buy["symbol"], buy["news"].fillna("")) if t]
    else:
        md += ["## NO TRADE this week", "", "No setup passed every rule. That is a normal result: the rules are strict "
               "and took only 3 trades in the last test year.", ""]
    w = x[x["rank"] == 0]
    if len(w):
        md += ["", "## Nearest setups that did not qualify (not recommendations)", "", Rp.md_table(pd.DataFrame({
            "stock": w["symbol"], "entry": w["entry"], "SL": w["sl"], "T1": w["t1"],
            "P(T1)": (100 * w["p_t1"]).map("{:.0f}%".format), "expected R": w["ev_R"], "why not": w["reason"]}), "{:.2f}")]
    md += ["", "## Paper trades so far", "", paper_score(lg)]
    live = lg[lg["state"].isin(["waiting", "open"])] if len(lg) else lg
    if len(live):
        md += ["", Rp.md_table(live[["list_date", "symbol", "state", "entry", "sl", "t1", "filled_on", "open_R"]], "{:.2f}")]
    return "\n".join(md) + "\n"


def save_excel(path: Path, sheets: dict) -> Path:
    try:
        Rp.to_excel(path, sheets)
    except PermissionError:                              # open in Excel: keep the morning run going
        path = path.with_name(f"{path.stem}_{datetime.now(IST):%H%M%S}.xlsx")
        Rp.to_excel(path, sheets)
    return path


def run(now: datetime, rc: dict, problem: str = "") -> int:
    """Make or refresh the list of the coming session's week. problem: why no new list may be made (data not ready).
    0 = done, 1 = the list this week needs could not be made."""
    t0 = time.time()
    cfg = C.load(None, C.load(C.ROOT / rc["overlay"]))
    root = C.ROOT / rc["out_dir"]
    root.mkdir(parents=True, exist_ok=True)
    cal = nse_calendar()
    coming = next_session(cal, now)
    D = first_of_period(cal, coming, cfg["cpr"]["timeframe"])
    if D <= C.year_bounds(cfg, cfg["years"]["count"])[1]:
        raise V.HoldoutError(f"{D.date()} is inside the study's years: only live weeks may be listed")
    folder = root / f"{D.date()}"
    f, fm = folder / "cpr_recommendations.csv", folder / "meta.json"
    frozen_at = datetime.combine(D.date(), datetime.strptime(rc["freeze_time"], "%H:%M").time(), IST)
    notes = []
    if not (fm.exists() and now >= frozen_at):
        past = data.calendar(cfg)
        before = past[past < D]
        want = pd.Timestamp(cal.previous_trading_day(D.date()))
        if not problem and before[-1] != want:
            problem = f"prices end {before[-1].date()}, but {want.date()} is needed"
        if problem and not fm.exists():
            msg = f"# CPR list: NOT MADE for the week from {D.date()}\n\n{problem}\n\nSee data/daily/status.md.\n"
            (root / "cpr_latest.md").write_text(msg, encoding="utf-8")
            (root / "cpr_short.txt").write_text(problem, encoding="utf-8")
            print(msg)
            return 1
        if problem:
            notes.append(f"Not refreshed today: {problem}. This is the list made earlier.")
        else:
            sessions = pd.DatetimeIndex([*before, *future_sessions(cal, D.date(), 40)])
            d = score(cfg, rc, D, sessions)
            late = now >= frozen_at
            x = as_list(d, cfg, rc, D, sessions, now).assign(late=late)
            folder.mkdir(exist_ok=True)
            x.to_csv(f, index=False)
            meta = {"list_for": str(D.date()), "made_at": now.isoformat(timespec="seconds"), "late": bool(late),
                    "prices_to": str(before[-1].date()), "setups": len(d), "passed": int(d["passes"].sum()),
                    "picks": int((d["pick"] > 0).sum()), "mood": float(d["mood"].iloc[0]),
                    "mood_class": str(d["mood_class"].iloc[0]), "rules": rc["rules"], "mood_action": rc["mood_action"],
                    "config_hash": C.config_hash(cfg)}
            fm.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    elif problem:
        notes.append(f"Today's data is not complete ({problem}): the state of the trades may be behind.")
    x, meta = pd.read_csv(f), json.loads(fm.read_text(encoding="utf-8"))
    lg = paper_log(cfg, root)
    text = markdown(x, meta, lg, notes)
    (root / "cpr_latest.md").write_text(text, encoding="utf-8")
    (root / "cpr_short.txt").write_text(short(x, meta, lg, notes), encoding="utf-8")
    xl = save_excel(root / "cpr_latest.xlsx", {
        "READ FIRST": pd.DataFrame({"note": [WARNING, *notes, paper_score(lg)]}),
        "paper trades": x[x["rank"] > 0], "watch only": x[x["rank"] == 0], "paper log": lg})
    print(text)
    print(f"Saved {root / 'cpr_latest.md'} and {xl.name} in {time.time() - t0:.0f}s")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="CPR recommendation list (paper trading only)")
    ap.add_argument("--config", default=str(C.ROOT / "config" / "recommend.yaml"))
    ap.add_argument("--problem", default="", help="why the data is not ready: no new list is made")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    return run(datetime.now(IST), yaml.safe_load(Path(a.config).read_text(encoding="utf-8")), a.problem)


if __name__ == "__main__":
    sys.exit(main())
