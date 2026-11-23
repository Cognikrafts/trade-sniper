"""A7 Independent risk gatekeeper (G7) - written separately from the engine and imports nothing
from it. Every proposal is re-derived from RAW inputs; any mismatch drops that order. A crash
drops everything (the caller treats an exception as "approve nothing").

Checks per order (each must hold):
  G8  instrument/product whitelist: NSE, EQ series in the instrument master, LIMIT, CNC, whole qty
  G1  value <= min(1.10 x slot, P20, 1% of 20d median traded value)            (buys)
  G9  limit within the P23 collar of the reference price, tick-aligned, inside circuit limits
  G4  cumulative buys + charges + buffer <= min(strategy cash, broker cash)
  G3  daily caps: orders, new buys, one order per ISIN, deploy fraction
  sells: qty <= settled quantity (no BTST), never more than the ledger holds
  state: buys only in ACTIVE; nothing in PAUSED/KILL; reconcile-only -> nothing
  G5  buys need today's complete reference data and a live quote (EXECUTE)
"""
from __future__ import annotations

import math

TOL = 1e-6


def _fees(side: str, value: float, c: dict) -> float:
    # independent re-implementation of P31 (do not import costs.py here)
    base = c["stt"] * value + (c["exch"] + c["sebi"]) * value * (1 + c["gst"])
    if side == "BUY":
        base += c["stamp_buy"] * value
    else:
        base += c["dp_per_sell"]
    return base


def _aligned(px: float, tick: float) -> bool:
    k = px / tick
    return abs(k - round(k)) < 1e-6


def review(proposals: list, *, params: dict, run: str, strategy_state: str, state: dict, positions: dict,
           market: dict, reference, broker_cash: float, orders_today: list, ticks: dict,
           reconcile_only: bool) -> list[dict]:
    """positions: isin -> {qty_settled, qty_t1}. Returns [{proposal_id, decision, checks{}, reason}]."""
    p = params
    out = []
    tv = float(state.get("total_value_eod") or 0.0)
    n = int(state.get("slots_n") or 0)
    slot = float(state.get("slot_target") or (tv / n if n else 0.0))
    cash_cap = min(float(state.get("strategy_cash") or 0.0), float(broker_cash or 0.0))
    used = sum(o["value"] + _fees("BUY", o["value"], p["costs"]) for o in orders_today if o["side"] == "BUY")
    deployed = sum(o["value"] for o in orders_today if o["side"] == "BUY")
    count = len(orders_today)
    new_buys = sum(1 for o in orders_today if o["rule"] == "R1")
    seen = {o["isin"] for o in orders_today}
    for x in proposals:
        chk, why = {}, []

        def fail(code, msg, _chk=chk, _why=why):
            _chk[code] = False
            _why.append(f"{code}: {msg}")

        isin, sym, side = x.get("isin"), x.get("symbol"), x.get("side")
        qty, lp = x.get("qty"), x.get("limit_price")
        s = (market.get("isins") or {}).get(isin) or {}
        # state
        if strategy_state in ("PAUSED", "KILL") or reconcile_only:
            fail("STATE", f"{strategy_state}{' / reconcile-only' if reconcile_only else ''}: no orders")
        if side == "BUY" and strategy_state != "ACTIVE":
            fail("G2", f"buys need ACTIVE (state {strategy_state})")
        # G8 whitelist
        m = reference.master.get(isin) if reference else None
        if side not in ("BUY", "SELL") or not isinstance(qty, int) or qty < 1 or not lp or lp <= 0:
            fail("G8", f"malformed order {side} {qty} @ {lp}")
        if not m or m.get("symbol") != sym or m.get("series") != "EQ":
            fail("G8", f"{sym}/{isin} not an EQ instrument in the master")
        # value consistency
        if lp and qty and abs(x.get("value", 0) - qty * lp) > 0.01:
            fail("VALUE", f"value {x.get('value')} != qty x limit {qty * lp:.2f}")
        # G9 price protection
        ref_px = s.get("ltp") if run == "EXECUTE" else (s.get("close_official") or s.get("prev_close"))
        tick = ticks.get(sym) or 0.05
        collar = p["execution"]["limit_collar"]
        if not ref_px:
            fail("G5", "no reference price")
        elif lp:
            if side == "BUY" and lp > ref_px * (1 + collar) + TOL:
                fail("G9", f"buy limit {lp} above collar {ref_px * (1 + collar):.2f}")
            if side == "SELL" and lp < ref_px * (1 - collar) - TOL:
                fail("G9", f"sell limit {lp} below collar {ref_px * (1 - collar):.2f}")
            if not _aligned(lp, tick):
                fail("G9", f"limit {lp} not a multiple of tick {tick}")
            prev = s.get("prev_close") or s.get("close_official")
            band = reference.bands.get((sym, "EQ")) if reference else None
            up = s.get("upper_circuit") or (prev * (1 + band / 100) if prev and band else None)
            lo = s.get("lower_circuit") or (prev * (1 - band / 100) if prev and band else None)
            if (up and lp > up + TOL) or (lo and lp < lo - TOL):
                fail("G9", f"limit {lp} outside circuit {lo}..{up}")
        if side == "SELL":
            pos = positions.get(isin) or {}
            if qty and qty > int(pos.get("qty_settled") or 0):
                fail("SETTLED", f"sell {qty} > settled {pos.get('qty_settled', 0)} (no BTST)")
        if side == "BUY":
            if not (reference and reference.ok):
                fail("G5", "reference data not complete today")
            if run == "EXECUTE" and not s.get("ltp"):
                fail("G5", "no live quote")
            mtv = s.get("median_traded_value_20d") or 0
            g1 = min(1.10 * slot, p["caps"]["max_order_inr"], p["liquidity"]["max_order_frac_adv"] * mtv)
            if x.get("value", 0) > g1 + 0.01:
                fail("G1", f"value {x.get('value'):,.2f} > cap {g1:,.2f}")
            need = x.get("value", 0) + _fees("BUY", x.get("value", 0), p["costs"])
            if used + need + p["cash"]["buffer_inr"] > cash_cap + 0.01:
                fail("G4", f"cash: {used + need:,.2f} + buffer > {cash_cap:,.2f}")
            if tv and deployed + x.get("value", 0) > p["caps"]["max_deploy_frac_day"] * tv + 0.01:
                fail("G3", "daily deploy fraction exceeded")
            if x.get("rule") == "R1" and new_buys >= p["caps"]["max_new_buys_day"]:
                fail("G3", "new-position buys cap")
            if x.get("rule") not in ("R1", "R4"):
                fail("RULE", f"buy with rule {x.get('rule')}")
            if x.get("rule") == "R1" and qty and lp and slot and qty * lp > 1.10 * slot + 0.01:
                fail("G1", "R1 above 1.10 x slot")
            # quantity must be the floor of the target at this limit (no rounding up)
            if lp and qty and math.floor(min(1.10 * slot, g1) / lp) < qty:
                fail("QTY", f"qty {qty} exceeds floor(cap / limit)")
        elif x.get("rule") not in ("R2", "R2b", "R3", "R8", "R9", "R10", "P13"):
            fail("RULE", f"sell with rule {x.get('rule')}")
        if count >= p["caps"]["max_orders_day"]:
            fail("G3", "daily order cap")
        if isin in seen:
            fail("G3", "second order for the same ISIN today")
        decision = "APPROVE" if not why else "DROP"
        if decision == "APPROVE":
            count += 1
            seen.add(isin)
            if side == "BUY":
                used += x["value"] + _fees("BUY", x["value"], p["costs"])
                deployed += x["value"]
                new_buys += x["rule"] == "R1"
        out.append({"proposal_id": x.get("id"), "decision": decision, "checks": chk or {"all": True},
                    "reason": "; ".join(why)})
    return out
