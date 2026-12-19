"""Event rules (FR-EVT-01..04), as flags and size factors on candidate rows.

A candidate decided on session D can be in the market from D to D + K - 1 (K = entry window + hold - 1 bars), so
"due the next trading day" (spec, daily CPR) becomes "falls inside that window" for longer CPR periods.
- FR-EVT-01 results_block: the stock's results (board meeting) date falls in the window AND the meeting had been
  announced before D's decision time. Meetings announced later were not knowable and do not block.
- FR-EVT-02 policy_day: an RBI MPC decision, Union Budget or FOMC decision reaches Indian trading in the window.
  Only scheduled meetings count: the off-cycle ones in config were not known in advance. Size x policy_size.
- FR-EVT-03 high_vix: India VIX (last close before D) above vix_high. Size x vix_size.
- FR-EVT-04 (gap past T1 or SL) is already in the simulator: orders are cancelled on the actual open
  (levels.cancel_on_gap), which is what GIFT Nifty / the pre-open estimate in live use.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from . import config as C


def window_bars(cfg: dict) -> int:
    lv = cfg["levels"]
    return lv.get("entry_window_days", 1) + lv["max_hold_days"] - 1


def _sess_of(dates: pd.Series, cal: pd.DatetimeIndex) -> np.ndarray:
    """Session number of each date; a non-session date maps to the next session."""
    return cal.searchsorted(pd.to_datetime(dates).values, side="left")


def results_block(cand: pd.DataFrame, cfg: dict, cal: pd.DatetimeIndex) -> np.ndarray:
    ev = cfg["events"]
    K = window_bars(cfg)
    r = pd.read_csv(C.path(cfg, "market") / "corporate/results_dates.csv",
                    usecols=["symbol", "results_date", "meeting_announced_time"],
                    parse_dates=["results_date", "meeting_announced_time"])
    r = r.dropna(subset=["meeting_announced_time"]).drop_duplicates(["symbol", "results_date"])
    r["r_sess"] = _sess_of(r["results_date"], cal)
    q = cand[["symbol", "sess", "date"]].reset_index().rename(columns={"index": "_i"})
    m = q.merge(r[["symbol", "r_sess", "meeting_announced_time"]], on="symbol")
    decide = pd.to_datetime(m["date"]) + pd.Timedelta(ev["decision_time"])
    hit = (m["r_sess"] >= m["sess"]) & (m["r_sess"] <= m["sess"] + K - 1) & (m["meeting_announced_time"] < decide)
    out = np.zeros(len(cand), bool)
    out[m.loc[hit, "_i"].unique()] = True
    return out


def policy_days(cfg: dict, cal: pd.DatetimeIndex) -> np.ndarray:
    """Session numbers on which a scheduled policy decision first reaches Indian trading."""
    ev = cfg["events"]
    m = pd.read_csv(C.path(cfg, "market") / "macro_events/macro_events.csv", parse_dates=["date"])
    m = m[m["event"].isin(ev["policy_events"])]
    off = {(pd.Timestamp(d), e) for e, ds in ev["unscheduled"].items() for d in ds}
    m = m[[(d, e) not in off for d, e in zip(m["date"], m["event"])]]
    return np.unique(_sess_of(m["first_india_session"], cal))


def flags(cand: pd.DataFrame, cfg: dict, cal: pd.DatetimeIndex, mood_t: pd.DataFrame) -> pd.DataFrame:
    """results_block, policy_day, high_vix, the size factor, plus the mood columns of the decision session."""
    ev = cfg["events"]
    K = window_bars(cfg)
    pdays = policy_days(cfg, cal)
    s = cand["sess"].to_numpy()
    first = np.searchsorted(pdays, s, side="left")                 # first policy session >= D
    nxt = np.where(first < len(pdays), pdays[np.minimum(first, len(pdays) - 1)], 10 ** 9)
    out = pd.DataFrame(index=cand.index)
    out["results_block"] = results_block(cand, cfg, cal)
    out["policy_day"] = nxt <= s + K - 1
    mt = mood_t.set_index("date")
    d = pd.to_datetime(cand["date"])
    for c in ("mood", "mood_class", "vix", *[f"s_{x}" for x in ("sp500", "brent", "usd_inr", "vix", "fii", "breadth")],
              "adv_pct", "above_tc_pct", "below_bc_pct"):
        out[c] = mt[c].reindex(d).values
    out["high_vix"] = out["vix"].astype(float) > ev["vix_high"]
    out["event_size"] = np.where(out["policy_day"], ev["policy_size"], 1.0) * \
        np.where(out["high_vix"], ev["vix_size"], 1.0)
    return out
