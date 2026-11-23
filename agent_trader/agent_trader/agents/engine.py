"""A6 Strategy engine - a PURE function (no I/O, no broker): inputs -> proposals + blocked.

RULEBOOK-IN v1.0 Sections E (R1-R11), F (E1-E10), G (G1, G3, G4, G9 caps), H (priority), I (orders).
Every rule that fired AND every rule that blocked is returned with its numbers (Step 3).

Prices: signals (R2, R2b, R3, R8 context, E2) use the official previous close. Limit prices use
the previous close in PLAN (indicative) and the live LTP in EXECUTE (P23). EXECUTE also applies the
session checks: quote present, inside circuit, not at circuit, gap guard (P24).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date

from ..costs import charges, roundtrip_pct

PRIORITY = {"KILL": 1, "R8": 2, "R9": 2, "P13": 2, "R2": 3, "R10": 4, "R2b": 5, "R3": 6, "R1": 7, "R4": 8}
NEVER_DEFER = {"R8", "R9", "R10", "P13"}


@dataclass
class EngineInput:
    run: str                       # PLAN | EXECUTE
    today: date
    params: dict
    strategy_state: str            # ACTIVE | CAUTION | PAUSED | KILL
    state: dict                    # MACHINE STATE (strategy_cash, total_value_eod, slots_n, peak_nav_per_unit, ...)
    positions: list                # [{isin, symbol, sector, theme, qty_settled, qty_t1, avg_cost, first_entry_date,
                                   #   first_entry_price, ref_high_52w_at_entry, topups_used, last_buy_date,
                                   #   partial_tp_done, stop_breach_count, status, lots:[{buy_date, qty}]}]
    watchlist: dict | None         # {as_of, items{isin: item}, master_pending}
    market: dict                   # MarketData.snapshot()
    reference: object              # agents.reference.Reference
    calendar: object               # TradingCalendar (pure)
    broker_cash: float
    open_order_isins: set = field(default_factory=set)
    orders_today: list = field(default_factory=list)   # [{isin, side, rule, value}] already sent today
    ticks: dict = field(default_factory=dict)          # symbol -> tick size
    reconcile_only: bool = False
    cash_ok: bool = True
    extra_blocks: list = field(default_factory=list)   # global buy blocks found by the caller


# ------------------------------------------------------------------ helpers --
def months_between(a: date, b: date) -> float:
    return (b.year - a.year) * 12 + (b.month - a.month) + (b.day - a.day) / 31.0


def tick_round(x: float, tick: float, mode: str) -> float:
    k = x / tick
    k = math.floor(k + 1e-9) if mode == "down" else math.ceil(k - 1e-9)
    return round(k * tick, 2)


def circuits(sym: str, prev_close, quote: dict, ref) -> tuple[float | None, float | None]:
    up, lo = quote.get("upper_circuit"), quote.get("lower_circuit")
    if up and lo:
        return up, lo
    if not prev_close or ref is None:
        return None, None
    key = (sym, "EQ")
    if key not in ref.bands:
        return None, None
    band = ref.bands[key]
    if band is None:                      # "No Band" (F&O stocks): no static circuit
        return None, None
    return round(prev_close * (1 + band / 100), 2), round(prev_close * (1 - band / 100), 2)


def limit_price(side: str, base: float, tick: float, collar: float, up=None, lo=None) -> float:
    if side == "BUY":
        px = tick_round(base * (1 + collar), tick, "down")
        return min(px, tick_round(up, tick, "down")) if up else px
    px = tick_round(base * (1 - collar), tick, "up")
    return max(px, tick_round(lo, tick, "up")) if lo else px


def slots_for(tv: float, p: dict) -> int:
    n = 0
    for lim, k in p["slots"]["tiers"]:
        if lim is None or tv < lim:
            n = k
            break
    while n > 0 and tv / n < p["slots"]["min_slot_inr"]:
        n -= 1
    return n


def fifo_defer(lots: list, qty: int, today: date, window: int) -> tuple[bool, int | None]:
    """R11: True if any FIFO lot consumed by this sell is within `window` days BEFORE its 12-month mark."""
    remaining = qty
    for lot in sorted(lots, key=lambda x: x["buy_date"]):
        if remaining <= 0:
            break
        held = (today - date.fromisoformat(lot["buy_date"])).days
        if 365 - window <= held < 365:
            return True, held
        remaining -= lot["qty"]
    return False, None


def results_blackout(sym: str, item: dict | None, ref, cal, today: date, p: dict) -> str | None:
    """E4 / P26. Returns a failure reason or None."""
    b = p["blackouts"]
    dates = set()
    for m in (ref.board_meetings if ref else []):
        if m.get("symbol") == sym and m.get("results") and m.get("date"):
            dates.add(date.fromisoformat(m["date"]))
    if item and item.get("next_results_date"):
        dates.add(date.fromisoformat(item["next_results_date"]))
    for d in sorted(dates):
        start, end = cal.add_trading_days(d, -b["results_before"]), cal.add_trading_days(d, b["results_after"])
        if start <= today <= end:
            return f"E4 results blackout: meeting {d} (window {start}..{end})"
    if not any(d >= today for d in dates):
        last = item.get("last_results_date") if item else None
        age = (today - date.fromisoformat(last)).days if last else None
        if age is None or age > b["unknown_results_max_age_days"]:
            return f"E4 next results date unknown and last results {'unknown' if age is None else f'{age} days old'}"
    return None


def ca_blackout(sym: str, ref, cal, today: date, p: dict) -> str | None:
    """E10 / P27: +/- N trading days around a split/bonus/rights/merger/demerger ex-date."""
    n = p["blackouts"]["corporate_action_window"]
    for ca in (ref.corporate_actions if ref else []):
        if ca.get("symbol") != sym or not ca.get("blackout") or not ca.get("ex_date"):
            continue
        ex = date.fromisoformat(ca["ex_date"])
        if cal.add_trading_days(ex, -n) <= today <= cal.add_trading_days(ex, n):
            return f"E10 corporate-action blackout: {ca.get('kind')} ex {ex}"
    return None


# --------------------------------------------------------------------- engine --
class _Ctx:
    def __init__(self, inp: EngineInput):
        self.i, self.p = inp, inp.params
        st = inp.state
        self.tv = float(st.get("total_value_eod") or 0.0)
        self.n = int(st.get("slots_n") or slots_for(self.tv, self.p))
        self.slot = float(st.get("slot_target") or (self.tv / self.n if self.n else 0.0))
        self.held = {p["isin"]: p for p in inp.positions if (p["qty_settled"] + p["qty_t1"]) > 0}
        self.wl = (inp.watchlist or {}).get("items", {})
        self.blocked: list[dict] = []
        self.proposals: list[dict] = []

    def block(self, isin, sym, rule, reason, **numbers):
        self.blocked.append({"isin": isin, "symbol": sym, "rule": rule, "reason": reason,
                             "numbers": {k: (round(v, 4) if isinstance(v, float) else v) for k, v in numbers.items()}})

    def md(self, isin) -> dict:
        return (self.i.market.get("isins") or {}).get(isin) or {}

    def close(self, isin):
        s = self.md(isin)
        return s.get("close_official") or s.get("prev_close")

    def base_price(self, isin):
        s = self.md(isin)
        return s.get("ltp") if self.i.run == "EXECUTE" else self.close(isin)

    def tick(self, sym):
        return self.i.ticks.get(sym) or 0.05

    def value(self, isin) -> float:
        p = self.held[isin]
        px = self.close(isin) or p["avg_cost"]
        return (p["qty_settled"] + p["qty_t1"]) * px


def evaluate(inp: EngineInput) -> dict:
    c = _Ctx(inp)
    p, today = c.p, inp.today
    out = {"run": inp.run, "trade_date": today.isoformat(), "tv": c.tv, "slots_n": c.n, "slot_target": c.slot,
           "global_blocks": [], "proposals": [], "blocked": [], "deferred": []}
    state = inp.strategy_state
    if state in ("PAUSED", "KILL"):
        out["global_blocks"].append(f"{state}: report only, no orders (Step 1a)")
        return out
    if inp.reconcile_only:
        out["global_blocks"].append("reconcile-only mode today: no orders (G6 / Step 7d)")
        return out
    if c.held and inp.state.get("peak_nav_per_unit") is None:
        out["global_blocks"].append("peak NAV per unit missing: no orders until it is set at CLOSE (Step 1c)")
        return out

    _exits(c)
    buy_blocks = list(inp.extra_blocks)
    if state != "ACTIVE":
        buy_blocks.append(f"state {state}: no new buys or top-ups (G2)")
    if not inp.reference.ok:
        buy_blocks.append(f"reference data incomplete: {inp.reference.reason} (Step 2d)")
    if not inp.cash_ok:
        buy_blocks.append("strategy cash used outside the strategy (Step 1h)")
    if c.n < p["slots"]["min_n"]:
        buy_blocks.append(f"slots N={c.n} < {p['slots']['min_n']} (P02)")
    mg, m = p["market_gate"], inp.market
    chg, vix = m.get("nifty50_chg_pct"), m.get("india_vix")
    if chg is None or vix is None:
        buy_blocks.append("market gate data (Nifty 50 / India VIX) unavailable (P25)")
    elif chg <= mg["nifty_drop"] or vix >= mg["vix_max"]:
        buy_blocks.append(f"market gate: Nifty {100 * chg:+.2f}% / VIX {vix} (P25)")
    if inp.watchlist is None:
        buy_blocks.append("no accepted watchlist (E1)")
    out["global_blocks"] += buy_blocks
    if not buy_blocks:
        _buys(c)
    props = sorted(c.proposals, key=lambda x: (x["priority"], -x.get("rank_score", 0), x["symbol"]))
    _apply_caps(c, props, out)
    out["blocked"] = c.blocked
    return out


# ---------------------------------------------------------------------- exits --
def _exits(c: _Ctx):
    p, today, i = c.p, c.i.today, c.i
    e = p["exit"]
    for isin, pos in sorted(c.held.items()):
        sym = pos["symbol"]
        if str(pos["status"]).startswith("FROZEN"):
            c.block(isin, sym, "E8", f"{pos['status']}: no orders until resolved")
            continue
        if isin in i.open_order_isins:
            c.block(isin, sym, "E8", "open order exists (Step 1i)")
            continue
        settled = int(pos["qty_settled"])
        close = c.close(isin)
        if not close:
            c.block(isin, sym, "E5", "no official close for exit evaluation")
            continue
        item = c.wl.get(isin)
        value = c.value(isin)
        candidates = []                                   # (rule, qty, reason, numbers)
        if item and item["status"] == "EXIT":
            candidates.append(("R9", settled, "watchlist status EXIT", {}))
        if pos.get("stop_breach_count", 0) >= e["hard_stop_consecutive"]:
            candidates.append(("R8", settled, f"close <= {e['hard_stop']} x first entry on "
                               f"{pos['stop_breach_count']} consecutive closes",
                               {"close": close, "first_entry": pos["first_entry_price"]}))
        if c.tv and value > p["trim"]["stock_hard_cap"] * c.tv:
            target = min(c.slot, p["trim"]["stock_buy_cap"] * c.tv)
            q = min(settled, math.ceil((value - target) / close))
            candidates.append(("P13", q, f"position {100 * value / c.tv:.1f}% of TV > {100 * p['trim']['stock_hard_cap']}%",
                               {"value": value, "tv": c.tv}))
        h52, ref_h = c.md(isin).get("high_52w_src1"), pos.get("ref_high_52w_at_entry")
        rec_ref = min(x for x in (h52, ref_h) if x) if (h52 or ref_h) else None
        if rec_ref and close >= (1 - e["recovery_tol"]) * rec_ref:
            candidates.append(("R2", settled, f"close {close} >= {1 - e['recovery_tol']} x recovery ref {rec_ref}",
                               {"close": close, "recovery_ref": rec_ref}))
        if pos.get("first_entry_date"):
            held_m = months_between(date.fromisoformat(pos["first_entry_date"]), today)
            if held_m >= e["time_hard_months"]:
                candidates.append(("R10", settled, f"held {held_m:.1f} months >= {e['time_hard_months']}", {}))
            elif held_m >= e["time_review_months"]:
                if not i.reference.ok:          # exits only when the data they need is verified
                    c.block(isin, sym, "R10", f"18-month review needs complete reference data ({held_m:.1f} months)")
                else:
                    fails = _e3(item, today, p) or _e6(sym, isin, c, check_session=False)
                    if fails:
                        candidates.append(("R10", settled, f"held {held_m:.1f} months and fails {fails}", {}))
                    else:
                        c.block(isin, sym, "R10", f"held {held_m:.1f} months: STALE (no top-ups)", stale=True)
        if not pos.get("partial_tp_done") and pos["avg_cost"] and close >= pos["avg_cost"] * (1 + e["partial_tp_gain"]):
            q = max(1, int(settled * e["partial_tp_fraction"]))
            candidates.append(("R2b", q, f"close {close} >= avg cost {pos['avg_cost']:.2f} x {1 + e['partial_tp_gain']}",
                               {"close": close, "avg_cost": pos["avg_cost"]}))
        if c.slot and value > p["trim"]["trigger"] * c.slot:
            q = min(settled, math.floor((value - c.slot) / close))
            if q * close >= p["costs"]["min_trade_inr"]:
                candidates.append(("R3", q, f"value {value:,.0f} > {p['trim']['trigger']} x slot {c.slot:,.0f}",
                                   {"value": value, "slot": c.slot}))
            else:
                c.block(isin, sym, "R3", "trim below minimum trade value (P22)", trade_value=q * close)
        if not candidates:
            continue
        candidates.sort(key=lambda x: PRIORITY[x[0]])
        chosen = None
        for rule, qty, reason, nums in candidates:
            if rule not in NEVER_DEFER:
                d, held_days = fifo_defer(pos.get("lots") or [], qty, today, e["tax_defer_window_days"])
                if d:
                    c.block(isin, sym, "R11", f"{rule} deferred: FIFO lot held {held_days} days (12-month mark within "
                            f"{e['tax_defer_window_days']} days)", rule_deferred=rule)
                    continue
            chosen = (rule, qty, reason, nums)
            break
        if not chosen:
            continue
        rule, qty, reason, nums = chosen
        if qty < 1 or settled < 1:
            c.block(isin, sym, rule, f"{rule} fired but no settled shares to sell (T1 only)", qty_t1=pos["qty_t1"])
            continue
        qty = min(qty, settled)
        base = c.base_price(isin)
        if not base:
            c.block(isin, sym, "E5", f"{rule}: no live price for the limit (G5)")
            continue
        s = c.md(isin)
        up, lo = circuits(sym, s.get("prev_close") or close, s, i.reference)
        lp = limit_price("SELL", base, c.tick(sym), p["execution"]["limit_collar"], up, lo)
        c.proposals.append(_proposal(isin, sym, "SELL", qty, lp, rule, reason, nums, pos.get("sector"), pos.get("theme"),
                                     p, ref_price=base))


def _proposal(isin, sym, side, qty, lp, rule, reason, nums, sector, theme, p, ref_price, **extra):
    value = round(qty * lp, 2)
    return {"id": f"{side}-{isin}", "isin": isin, "symbol": sym, "side": side, "qty": int(qty), "limit_price": lp,
            "value": value, "rule": rule, "priority": PRIORITY[rule], "reason": reason, "numbers": nums,
            "sector": sector, "theme": theme, "ref_price": ref_price,
            "est_charges": charges(side, value, p["costs"]), **extra}


# ----------------------------------------------------------------- E checks --
def _e3(item, today, p) -> str | None:
    if not item or item.get("pe") is None or item.get("pe_5y_median") is None or not item.get("pe_data_date"):
        return "E3 P/E data missing"
    age = (today - date.fromisoformat(item["pe_data_date"])).days
    if age > p["entry"]["pe_max_age_days"]:
        return f"E3 P/E data {age} days old (> {p['entry']['pe_max_age_days']})"
    lim = p["entry"]["pe_mult"] * item["pe_5y_median"]
    if item["pe"] > lim:
        return f"E3 P/E {item['pe']} > {p['entry']['pe_mult']} x median {item['pe_5y_median']} = {lim:.2f}"
    return None


def _e6(sym, isin, c: _Ctx, check_session: bool) -> str | None:
    ref, p = c.i.reference, c.p
    m = ref.master.get(isin) if ref else None
    if not m or m.get("series") != "EQ":
        return f"E6 not EQ series ({(m or {}).get('series')})"
    eod = ref.eod.get(sym)
    if not eod or eod.get("series") != "EQ":
        return "E6 not traded in EQ series on the previous session"
    if sym in ref.surveillance:
        return f"E6 on surveillance list {ref.surveillance[sym]}"
    if sym in ref.suspended:
        return "E6 suspended"
    key = (sym, "EQ")
    if key not in ref.bands:
        return "E6 price band unknown"
    band = ref.bands[key]
    if band is not None and band < p["liquidity"]["min_price_band_pct"]:
        return f"E6 price band {band}% < {p['liquidity']['min_price_band_pct']}%"
    s = c.md(isin)
    mtv = s.get("median_traded_value_20d")
    if not mtv or mtv < p["liquidity"]["min_median_traded_value_20d"]:
        return f"E6 20d median traded value {mtv} < {p['liquidity']['min_median_traded_value_20d']:,}"
    px = c.close(isin)
    if c.slot and px and px > p["liquidity"]["max_share_price_frac_slot"] * c.slot:
        return f"E6 one share {px} > {p['liquidity']['max_share_price_frac_slot']} x slot {c.slot:,.0f}"
    if check_session:
        ltp = s.get("ltp")
        up, lo = circuits(sym, s.get("prev_close") or px, s, ref)
        if ltp and ((up and ltp >= up) or (lo and ltp <= lo)):
            return f"E6 at circuit (ltp {ltp}, band {lo}..{up})"
    return None


def _e5(isin, c: _Ctx) -> str | None:
    s, p = c.md(isin), c.p
    if (s.get("candles_count") or 0) < p["data"]["min_candles"]:
        return f"E5 only {s.get('candles_count')} candles (< {p['data']['min_candles']})"
    if s.get("high_52w_xcheck") is not True:
        return f"E5 52w-high cross-check failed (broker {s.get('high_52w_src1')} vs NSE {s.get('high_52w_src2')})"
    if s.get("close_xcheck") is not True:
        return f"E5 close cross-check failed (broker {s.get('prev_close')} vs NSE {s.get('close_official')})"
    if c.i.run == "EXECUTE":
        ltp = s.get("ltp")
        if not ltp:
            return "E5 no live quote today"
        up, lo = circuits(s.get("symbol"), s.get("prev_close"), s, c.i.reference)
        if (up and ltp > up) or (lo and ltp < lo):
            return f"E5 LTP {ltp} outside circuit {lo}..{up}"
    return None


def _buy_checks(c: _Ctx, isin, sym, item, order_value, new_position: bool) -> list[str]:
    i, p, today = c.i, c.p, c.i.today
    f = []
    # E1
    wl = i.watchlist
    age = (today - date.fromisoformat(wl["as_of"])).days
    if item is None or item["status"] != "ACTIVE":
        f.append(f"E1 watchlist status {(item or {}).get('status', 'missing')}")
    if age > p["watchlist"]["max_age_days"]:
        f.append(f"E1 watchlist {age} days old (> {p['watchlist']['max_age_days']})")
    m = i.reference.master.get(isin)
    if not m or m["symbol"] != sym:
        f.append(f"E1 symbol/ISIN not confirmed by the instrument master ({(m or {}).get('symbol')})")
    # E2 (new positions only; R4 uses the floor)
    close, h52 = c.close(isin), c.md(isin).get("high_52w_src1")
    if new_position:
        if not close or not h52:
            f.append("E2 close / 52w high unavailable")
        else:
            dip = 1 - close / h52
            if not (p["entry"]["dip_min"] <= dip <= p["entry"]["dip_max"]):
                f.append(f"E2 dip {100 * dip:.1f}% outside {100 * p['entry']['dip_min']:.0f}-"
                         f"{100 * p['entry']['dip_max']:.0f}%")
    for chk in (_e3(item, today, p), results_blackout(sym, item, i.reference, i.calendar, today, p), _e5(isin, c),
                _e6(sym, isin, c, check_session=i.run == "EXECUTE"), ca_blackout(sym, i.reference, i.calendar, today, p)):
        if chk:
            f.append(chk)
    # E7 concentration (after the buy)
    sector = item["sector"] if item else None
    theme = item["theme"] if item else None
    sec_cap = max(p["concentration"]["sector_cap_min"], math.floor(p["concentration"]["sector_cap_frac"] * c.n))
    sec_slots = sum(1 for x in c.held.values() if x.get("sector") == sector) + (1 if new_position else 0)
    if sec_slots > sec_cap:
        f.append(f"E7 sector {sector}: {sec_slots} slots > cap {sec_cap}")
    if c.tv:
        theme_val = sum(c.value(k) for k, x in c.held.items() if x.get("theme") == theme) + order_value
        if theme_val > p["concentration"]["theme_cap"] * c.tv:
            f.append(f"E7 theme {theme}: {100 * theme_val / c.tv:.1f}% > {100 * p['concentration']['theme_cap']:.0f}%")
        stock_val = (c.value(isin) if isin in c.held else 0) + order_value
        if stock_val > p["trim"]["stock_buy_cap"] * c.tv:
            f.append(f"E7 stock {100 * stock_val / c.tv:.1f}% of TV > {100 * p['trim']['stock_buy_cap']:.0f}%")
    # E8 ownership
    if isin in set(p.get("manual_holdings_excluded") or []):
        f.append("E8 held manually (R7)")
    pos = c.held.get(isin)
    if pos and str(pos["status"]).startswith("FROZEN"):
        f.append(f"E8 {pos['status']}")
    if isin in i.open_order_isins:
        f.append("E8 open order exists")
    # E9 costs
    if order_value < p["costs"]["min_trade_inr"]:
        f.append(f"E9 order value {order_value:,.0f} < {p['costs']['min_trade_inr']:,}")
    elif roundtrip_pct(order_value, p["costs"]) > p["costs"]["max_roundtrip_pct"]:
        f.append(f"E9 round-trip charges {100 * roundtrip_pct(order_value, p['costs']):.2f}% > "
                 f"{100 * p['costs']['max_roundtrip_pct']:.1f}%")
    # P24 gap guard (EXECUTE)
    if i.run == "EXECUTE":
        s = c.md(isin)
        op, pc = s.get("open"), s.get("prev_close")
        if op and pc and abs(op / pc - 1) > p["execution"]["gap_guard"]:
            f.append(f"P24 gap {100 * (op / pc - 1):+.1f}% > {100 * p['execution']['gap_guard']:.0f}%")
    return f


def _order_cap(c: _Ctx, isin) -> float:
    """G1: min(1.10 x slot, P20, 1% of 20d median traded value). Applied to BUYS only: capping sells
    could block risk exits (R8/R9/P13 must never be prevented by an order-size cap)."""
    mtv = c.md(isin).get("median_traded_value_20d") or 0
    return min(1.10 * c.slot, c.p["caps"]["max_order_inr"], c.p["liquidity"]["max_order_frac_adv"] * mtv)


def _buys(c: _Ctx):
    i, p, today = c.i, c.p, c.i.today
    if c.slot <= 0:
        c.block(None, None, "R1", "slot target is 0 (no capital yet)")
        return
    # R4 top-ups
    for isin, pos in sorted(c.held.items()):
        sym = pos["symbol"]
        if pos["status"] != "ACTIVE":
            continue
        if pos.get("first_entry_date") and months_between(date.fromisoformat(pos["first_entry_date"]), today) \
                >= p["exit"]["time_review_months"]:
            continue                                    # STALE after 18 months: no top-ups (R10)
        value, close = c.value(isin), c.close(isin)
        if value >= p["topup"]["trigger"] * c.slot:
            continue
        reasons = []
        if not close or close < p["topup"]["floor"] * pos["first_entry_price"]:
            reasons.append(f"R4 price {close} < floor {p['topup']['floor']} x first entry {pos['first_entry_price']}")
        if pos["topups_used"] >= p["topup"]["max"]:
            reasons.append(f"R4 top-ups used {pos['topups_used']} >= {p['topup']['max']}")
        if pos.get("last_buy_date"):
            td = i.calendar.trading_days_between(date.fromisoformat(pos["last_buy_date"]), today)
            if td < p["topup"]["cooldown_trading_days"]:
                reasons.append(f"R4 cooldown {td} < {p['topup']['cooldown_trading_days']} trading days")
        base = c.base_price(isin)
        target = min(c.slot - value, _order_cap(c, isin))
        lp = _buy_limit(c, isin, sym, base) if base else None
        qty = math.floor(target / lp) if lp else 0
        if not reasons:
            reasons = _buy_checks(c, isin, sym, c.wl.get(isin), qty * (lp or 0), new_position=False)
        if reasons:
            c.block(isin, sym, "R4", "; ".join(reasons), value=value, slot=c.slot)
            continue
        if qty < 1:
            c.block(isin, sym, "R4", "quantity < 1 at the limit price", target=target, limit=lp)
            continue
        c.proposals.append(_proposal(isin, sym, "BUY", qty, lp, "R4", f"value {value:,.0f} < "
                                     f"{p['topup']['trigger']} x slot {c.slot:,.0f}", {"value": value, "slot": c.slot},
                                     pos.get("sector"), pos.get("theme"), p, ref_price=base,
                                     rank_score=1 - value / c.slot, ref_high_52w=None))
    # R1 new positions
    free = c.n - len(c.held)
    cands = []
    for isin, item in (i.watchlist or {}).get("items", {}).items():
        if item["status"] != "ACTIVE" or isin in c.held:
            continue
        sym = item["symbol"]
        if free <= 0:
            c.block(isin, sym, "R1", f"no free slot ({len(c.held)}/{c.n})")
            continue
        base = c.base_price(isin)
        lp = _buy_limit(c, isin, sym, base) if base else None
        target = min(c.slot, _order_cap(c, isin))
        qty = math.floor(target / lp) if lp else 0
        fails = _buy_checks(c, isin, sym, item, qty * (lp or 0), new_position=True)
        if not lp:
            fails.insert(0, "E5 no price for the limit")
        if fails:
            c.block(isin, sym, "R1", "; ".join(fails))
            continue
        if qty < 1:
            c.block(isin, sym, "R1", "quantity < 1 at the limit price", target=target, limit=lp)
            continue
        close, h52 = c.close(isin), c.md(isin).get("high_52w_src1")
        cands.append(_proposal(isin, sym, "BUY", qty, lp, "R1", f"dip {100 * (1 - close / h52):.1f}% below 52w high, "
                               f"score {item['score']}", {"close": close, "high_52w": h52, "score": item["score"]},
                               item["sector"], item["theme"], p, ref_price=base,
                               rank_score=item["score"] + (1 - close / h52) / 1000, ref_high_52w=h52))
    cands.sort(key=lambda x: -x["rank_score"])
    for extra in cands[free:]:
        c.block(extra["isin"], extra["symbol"], "R1", f"eligible but no free slot (ranked below {free} free slot(s))")
    c.proposals += cands[:max(free, 0)]


def _buy_limit(c: _Ctx, isin, sym, base):
    s = c.md(isin)
    up, lo = circuits(sym, s.get("prev_close") or c.close(isin), s, c.i.reference)
    return limit_price("BUY", base, c.tick(sym), c.p["execution"]["limit_collar"], up, lo)


# ------------------------------------------------------------------ caps (G3/G4) --
def _apply_caps(c: _Ctx, props: list, out: dict):
    p, i = c.p, c.i
    caps = p["caps"]
    sent = i.orders_today
    n_orders = len(sent)
    n_new = sum(1 for o in sent if o["rule"] == "R1")
    deployed = sum(o["value"] for o in sent if o["side"] == "BUY")
    isins_today = {o["isin"] for o in sent}
    cash = min(float(i.state.get("strategy_cash") or 0.0), float(i.broker_cash or 0.0))
    spent = sum(o["value"] + charges("BUY", o["value"], p["costs"]) for o in sent if o["side"] == "BUY")
    buffer = p["cash"]["buffer_inr"]
    for x in props:
        why = None
        if n_orders >= caps["max_orders_day"]:
            why = f"daily order cap {caps['max_orders_day']} reached (G3)"
        elif x["isin"] in isins_today:
            why = "one order per ISIN per day (G3)"
        elif x["side"] == "BUY":
            if x["rule"] == "R1" and n_new >= caps["max_new_buys_day"]:
                why = f"new-position cap {caps['max_new_buys_day']} per day reached (G3)"
            elif c.tv and deployed + x["value"] > caps["max_deploy_frac_day"] * c.tv:
                why = f"daily deploy cap {100 * caps['max_deploy_frac_day']:.0f}% of TV reached (G3)"
            elif spent + x["value"] + x["est_charges"] + buffer > cash:
                why = (f"cash: needs {x['value'] + x['est_charges']:,.2f} + buffer {buffer}, available "
                       f"{cash - spent:,.2f} (G4)")
        if why:
            out["deferred"].append({**x, "deferred": why})
            continue
        n_orders += 1
        isins_today.add(x["isin"])
        if x["side"] == "BUY":
            deployed += x["value"]
            spent += x["value"] + x["est_charges"]
            n_new += x["rule"] == "R1"
        out["proposals"].append(x)


def line(x: dict) -> str:
    """Section I: SIDE SYMBOL(ISIN) qty @ limit | value | rule | reason."""
    return (f"{x['side']} {x['symbol']}({x['isin']}) {x['qty']} @ {x['limit_price']:.2f} | value ₹{x['value']:,.2f} | "
            f"{x['rule']} | {x['reason']}")
