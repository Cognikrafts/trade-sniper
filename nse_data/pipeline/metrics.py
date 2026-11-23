"""Price-independent fundamental metrics: quality, earnings quality, growth and DCF intrinsic value.

Computed after every parse (together with the F/Z/M scores) for every period end that has
TTM flows, point-in-time, into the `metrics` table. Price-dependent valuation ratios (P/E,
EV/EBITDA, book-to-market, FCF yield, DCF margin of safety) are derived at query time in
`screen.valuation()` from these rows plus the `market_caps` table, so a new price never
requires recomputing fundamentals.

Balance-sheet items: Indian results include a balance sheet only in Sep and Mar, so Jun / Dec
periods use the latest balance sheet within ~6 months (`bs_date` records which one).

Quality
    roe                  TTM net profit (owners if reported) / average equity
    roic                 NOPAT / average invested capital;  NOPAT = EBIT x (1 - tax rate),
                         invested capital = equity + borrowings - cash
    gross_profitability  Novy-Marx (2013): (revenue - COGS) / total assets
    *_margin, margin_stability
                         stability = mean / std of the last `margin_quarters` quarterly
                         operating margins (higher = steadier), with the std as `margin_std`
Earnings quality
    accruals_ratio       Sloan (1996), cash-flow version: (net profit - CFO) / average total assets.
                         High (positive) accruals predict lower future returns.
Growth
    revenue_growth, eps_growth   TTM vs TTM one year earlier (EPS growth only if prior EPS > 0)
    revenue_cagr_3y              3-year CAGR of TTM revenue (if available)
Intrinsic value (DCF)
    V = sum_{t=1..N} FCF_t / (1+r)^t + TV / (1+r)^N,  TV = FCF_N (1+g) / (r - g)  (Gordon)
    FCF_0 = TTM CFO - capex; FCF grows at the TTM revenue growth clamped to
    [growth_floor, growth_cap] for N years. Equity value = V - net debt;
    per share = equity value / shares. Not computed when FCF_0 <= 0 (`dcf_note` says why).
"""
from __future__ import annotations

import statistics
from datetime import date

from .factview import View, _div, _r, _sub, _sum_known, shift_years
from .timeutil import previous_quarter_end

FLOWS = ("revenue", "net_profit", "net_profit_owners", "pbt", "tax", "finance_costs", "depreciation",
         "cash_from_ops", "capex", "cost_of_materials", "purchases_stock", "inventory_change",
         "eps_basic", "total_income", "total_expenses", "other_income")
BS = ("total_assets", "total_equity", "total_liabilities", "lt_borrowings", "st_borrowings", "cash",
      "current_assets", "current_liabilities")

COLUMNS = ("roe", "roic", "gross_profitability", "gross_margin", "operating_margin", "net_margin",
           "margin_stability", "margin_std", "accruals_ratio", "revenue_growth", "eps_growth",
           "revenue_cagr_3y", "fcf", "net_debt", "ebitda", "book_equity", "shares", "eps_ttm",
           "dcf_value", "dcf_per_share", "net_profit_ttm", "revenue_ttm")


def dcf(fcf0: float, growth: float, r: float, g: float, years: int) -> float:
    """Present value of `years` of FCF growing at `growth` plus a Gordon terminal value."""
    if r <= g:
        raise ValueError(f"discount rate {r} must exceed terminal growth {g}")
    pv, fcf = 0.0, fcf0
    for t in range(1, years + 1):
        fcf *= 1 + growth
        pv += fcf / (1 + r) ** t
    tv = fcf * (1 + g) / (r - g)
    return pv + tv / (1 + r) ** years


def _avg(a, b):
    if a is None:
        return b
    return a if b is None else (a + b) / 2


def _ttm_block(view: View, pe: date) -> dict:
    d = {c: view.ttm(c, pe) for c in FLOWS}
    d["cogs"] = _sum_known(view.ttm("cost_of_materials", pe), view.ttm("purchases_stock", pe),
                           view.ttm("inventory_change", pe))
    d["ebit"] = None if d["pbt"] is None else d["pbt"] + (d["finance_costs"] or 0.0)
    return d


def _bs_block(view: View, pe: date) -> tuple[date | None, dict]:
    bd = view.balance_sheet_date(pe)
    if bd is None:
        return None, {c: None for c in BS}
    d = {c: view.instant(c, bd) for c in BS}
    if d["total_liabilities"] is None:
        d["total_liabilities"] = _sub(d["total_assets"], d["total_equity"])
    return bd, d


def _shares(view: View, pe: date):
    for q in (pe, previous_quarter_end(pe)):
        pu = view.v("paid_up_capital", q, "Q", "I", "YTD", "FY")
        fv = view.v("face_value", q, "Q", "I", "YTD", "FY")
        if pu and fv and fv > 0:
            return pu / fv
    return None


def _margin_series(view: View, pe: date, n: int) -> list[float]:
    """Quarterly operating margins (EBIT / revenue) for the last `n` quarters (newest first)."""
    out, q = [], pe
    for _ in range(n):
        rev = view.quarter("revenue", q)
        pbt = view.quarter("pbt", q)
        fin = view.quarter("finance_costs", q)
        if rev and rev > 0 and pbt is not None:
            out.append((pbt + (fin or 0.0)) / rev)
        q = previous_quarter_end(q)
    return out


def compute(view: View, pe: date, fc) -> dict | None:
    """All price-independent metrics at `pe`. None if there are no TTM revenue/profit figures."""
    cur = _ttm_block(view, pe)
    if cur["revenue"] is None or cur["net_profit"] is None:
        return None
    prev = _ttm_block(view, shift_years(pe, -1))
    bd, bs = _bs_block(view, pe)
    bd_p, bs_p = _bs_block(view, shift_years(pe, -1))
    rev, np_ = cur["revenue"], cur["net_profit"]
    np_owners = cur["net_profit_owners"] if cur["net_profit_owners"] is not None else np_
    m = {"bs_date": bd.isoformat() if bd else None, "net_profit_ttm": np_owners, "revenue_ttm": rev}

    # --- quality
    eq, eq_p = bs["total_equity"], bs_p["total_equity"]
    m["book_equity"] = eq
    m["roe"] = _div(np_owners, _avg(eq, eq_p)) if eq and eq > 0 else None
    tax_rate = _div(cur["tax"], cur["pbt"]) if cur["pbt"] and cur["pbt"] > 0 else None
    tax_rate = fc.default_tax_rate if tax_rate is None or not 0 <= tax_rate <= 0.6 else tax_rate
    nopat = None if cur["ebit"] is None else cur["ebit"] * (1 - tax_rate)

    def invested(b):
        if b["total_equity"] is None:
            return None
        return b["total_equity"] + (b["lt_borrowings"] or 0.0) + (b["st_borrowings"] or 0.0) - (b["cash"] or 0.0)
    ic = _avg(invested(bs), invested(bs_p))
    m["roic"] = _div(nopat, ic) if ic and ic > 0 else None
    m["tax_rate"] = _r(tax_rate)
    gp = _sub(rev, cur["cogs"]) if cur["cogs"] is not None else None
    m["gross_profitability"] = _div(gp, bs["total_assets"])
    m["gross_margin"] = _div(gp, rev) if rev > 0 else None
    m["operating_margin"] = _div(cur["ebit"], rev) if rev > 0 else None
    m["net_margin"] = _div(np_, rev) if rev > 0 else None
    margins = _margin_series(view, pe, fc.margin_quarters)
    if len(margins) >= fc.min_margin_quarters:
        sd = statistics.pstdev(margins)
        mean = statistics.fmean(margins)
        m["margin_std"] = sd
        m["margin_stability"] = mean / sd if sd > 1e-9 else (999.0 if mean > 0 else None)
    else:
        m["margin_std"] = m["margin_stability"] = None
    m["margin_quarters"] = len(margins)

    # --- earnings quality (Sloan, cash-flow accruals)
    avg_ta = _avg(bs["total_assets"], bs_p["total_assets"])
    m["accruals_ratio"] = _div(_sub(np_, cur["cash_from_ops"]), avg_ta)

    # --- growth
    m["revenue_growth"] = _div(_sub(rev, prev["revenue"]), prev["revenue"]) \
        if prev["revenue"] and prev["revenue"] > 0 else None
    eps, eps_p = cur["eps_basic"], prev["eps_basic"]
    m["eps_ttm"] = eps
    m["eps_growth"] = _div(_sub(eps, eps_p), eps_p) if eps is not None and eps_p and eps_p > 0 else None
    rev_3y = view.ttm("revenue", shift_years(pe, -3))
    m["revenue_cagr_3y"] = (rev / rev_3y) ** (1 / 3) - 1 if rev_3y and rev_3y > 0 and rev > 0 else None

    # --- enterprise-value building blocks
    m["ebitda"] = None if cur["ebit"] is None else cur["ebit"] + (cur["depreciation"] or 0.0)
    debt = None
    if bs["lt_borrowings"] is not None or bs["st_borrowings"] is not None:
        debt = (bs["lt_borrowings"] or 0.0) + (bs["st_borrowings"] or 0.0)
    m["net_debt"] = None if debt is None else debt - (bs["cash"] or 0.0)
    shares = _shares(view, pe)
    m["shares"] = shares

    # --- DCF
    capex = cur["capex"]
    fcf = None
    if cur["cash_from_ops"] is not None and capex is not None:
        fcf = cur["cash_from_ops"] - abs(capex)            # capex is reported as an outflow
    m["fcf"] = fcf
    m["dcf_value"] = m["dcf_per_share"] = None
    if fcf is None:
        m["dcf_note"] = "no FCF (needs cash_from_ops and capex)"
    elif fcf <= 0:
        m["dcf_note"] = "FCF <= 0: DCF not meaningful"
    else:
        growth = m["revenue_growth"] if m["revenue_growth"] is not None else fc.terminal_growth
        growth = min(max(growth, fc.growth_floor), fc.growth_cap)
        firm = dcf(fcf, growth, fc.discount_rate, fc.terminal_growth, fc.forecast_years)
        equity = firm - (m["net_debt"] or 0.0)
        m["dcf_value"] = equity
        m["dcf_per_share"] = _div(equity, shares)
        m["dcf_growth_used"] = _r(growth)
        m["dcf_note"] = (f"r={fc.discount_rate}, g={fc.terminal_growth}, N={fc.forecast_years}, "
                         f"growth={growth:.4f}")
    return {k: (_r(v, 6) if isinstance(v, float) else v) for k, v in m.items()}


def flow_periods(snap: dict, basis: str) -> list[date]:
    """Period ends on `basis` that have a revenue flow fact."""
    return sorted({k[1] for k in snap if k[0] == basis and k[2] == "revenue" and k[3] in ("Q", "YTD", "FY")})


def completeness(m: dict) -> int:
    return sum(1 for c in COLUMNS if m.get(c) is not None)
