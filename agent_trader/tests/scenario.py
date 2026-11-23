"""Builder for engine / risk scenarios: a fully eligible baseline that each test perturbs."""
from __future__ import annotations

import copy
from datetime import date

from agent_trader.agents.calendar_guard import TradingCalendar
from agent_trader.agents.engine import EngineInput
from agent_trader.agents.reference import Reference

TODAY = date(2026, 11, 23)                       # Monday
CAL = TradingCalendar({date(2026, 12, 25), date(2027, 1, 26)})


def ref(**over) -> Reference:
    r = Reference(TODAY, True, eod_date="2026-11-20")
    names = {"AAA": "INE000A01011", "BBB": "INE000B01011", "CCC": "INE000C01011", "DDD": "INE000D01011",
             "HOLD": "INE000H01011"}
    for sym, isin in names.items():
        r.master[isin] = {"symbol": sym, "series": "EQ"}
        r.by_symbol[sym] = isin
        r.eod[sym] = {"symbol": sym, "series": "EQ", "close": 70.0}
        r.bands[(sym, "EQ")] = 20.0
    for k, v in over.items():
        setattr(r, k, v)
    return r


def mkt_entry(isin, sym, close=70.0, h52=100.0, ltp=None, **over):
    e = {"symbol": sym, "isin": isin, "ltp": ltp if ltp is not None else close, "open": close, "prev_close": close,
         "close_official": close, "upper_circuit": None, "lower_circuit": None, "high_52w_src1": h52,
         "high_52w_src2": h52, "candles_count": 300, "median_traded_value_20d": 5e9, "high_52w_xcheck": True,
         "close_xcheck": True, "issues": []}
    e.update(over)
    return e


def item(isin, sym, status="ACTIVE", score=0.8, sector="BANK", theme="CREDIT", **over):
    it = {"isin": isin, "symbol": sym, "sector": sector, "theme": theme, "status": status, "score": score, "pe": 10.0,
          "pe_basis": "FWD", "pe_5y_median": 12.0, "pe_data_date": "2026-11-20", "next_results_date": "2027-01-20",
          "last_results_date": "2026-10-20", "note": None}
    it.update(over)
    return it


def position(isin, sym, qty=100, avg=100.0, first="2026-06-01", first_px=100.0, sector="BANK", theme="CREDIT", **over):
    p = {"isin": isin, "symbol": sym, "sector": sector, "theme": theme, "qty_settled": qty, "qty_t1": 0,
         "avg_cost": avg, "first_entry_date": first, "first_entry_price": first_px, "ref_high_52w_at_entry": 140.0,
         "topups_used": 0, "last_buy_date": first, "partial_tp_done": 0, "stop_breach_count": 0, "status": "ACTIVE",
         "lots": [{"buy_date": first, "qty": qty, "price": avg}]}
    p.update(over)
    return p


def base(params, run="PLAN", tv=500000.0, cash=500000.0, items=None, positions=None, market=None, **over) -> EngineInput:
    items = items if items is not None else [item("INE000A01011", "AAA")]
    m = {"isins": {}, "nifty50_chg_pct": -0.005, "india_vix": 14.0}
    for it in items:
        m["isins"][it["isin"]] = mkt_entry(it["isin"], it["symbol"])
    for p in positions or []:
        m["isins"].setdefault(p["isin"], mkt_entry(p["isin"], p["symbol"]))
    for isin, e in (market or {}).items():
        m["isins"].setdefault(isin, {}).update(e)
    st = {"strategy_cash": cash, "total_value_eod": tv, "slots_n": 10, "slot_target": tv / 10,
          "peak_nav_per_unit": 100.0, "nav_per_unit_eod": 100.0}
    st.update(over.pop("state", {}))
    kw = dict(run=run, today=TODAY, params=copy.deepcopy(params), strategy_state="ACTIVE", state=st,
              positions=positions or [], watchlist={"as_of": "2026-11-20", "items": {i["isin"]: i for i in items}},
              market=m, reference=over.pop("reference", ref()), calendar=CAL, broker_cash=cash)
    kw.update(over)
    return EngineInput(**kw)
