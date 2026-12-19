"""Indian transaction cost model (FR-COST-01..04). All rates come from config: check them before go-live."""
from __future__ import annotations

import numpy as np


def kind_for(cfg: dict) -> str:
    """Same-day square-off is an intraday trade; anything held overnight is delivery (FR-COST-02)."""
    return "intraday" if cfg["levels"]["max_hold_days"] == 1 else "delivery"


def trade_cost(buy_value, sell_value, cfg: dict, kind: str | None = None, stress: float | None = None,
               sell_orders=1):
    """Rupee cost of one round trip: brokerage, STT, exchange charge, SEBI fee, stamp duty, GST, DP charge and
    slippage. Values are arrays or scalars in rupees. stress multiplies the whole cost (FR-COST-04)."""
    r = cfg["costs"][kind or kind_for(cfg)]
    k = cfg["costs"]["stress"] if stress is None else stress
    b, s = np.asarray(buy_value, float), np.asarray(sell_value, float)
    so = np.asarray(sell_orders, float)
    pct = lambda v, p: v * p / 100.0                                    # noqa: E731
    if r["brokerage_max"] > 0:
        brok = np.minimum(pct(b, r["brokerage_pct"]), r["brokerage_max"]) \
            + np.minimum(pct(s / so, r["brokerage_pct"]), r["brokerage_max"]) * so
    else:
        brok = pct(b + s, r["brokerage_pct"])
    stt = pct(b, r["stt_buy_pct"]) + pct(s, r["stt_sell_pct"])
    exch = pct(b + s, r["exchange_pct"])
    sebi = pct(b + s, r["sebi_pct"])
    stamp = pct(b, r["stamp_buy_pct"])
    gst = pct(brok + exch + sebi, r["gst_pct"])
    dp = np.where(s > 0, r["dp_per_sell"], 0.0)
    slip = pct(b + s, r["slippage_pct"])
    return k * (brok + stt + exch + sebi + stamp + gst + dp + slip)
