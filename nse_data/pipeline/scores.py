"""Piotroski F-Score, Altman Z-Score and Beneish M-Score from the point-in-time fact store.

Runs after new filings are parsed (Pipeline.score_pending) and writes to the `scores` table.

When scores are computed
    All three scores are annual by design (trailing-twelve-month flows + balance sheets one
    year apart). Indian listed companies publish a balance sheet only with the half-yearly (Sep)
    and annual (Mar) results, so a score row exists for every period end that has a balance
    sheet, using TTM flows ending at that date and the balance sheet one year earlier.

Point-in-time
    Scores are rebuilt "as known at" every distinct `usable_from` of the company's facts, using
    only facts usable by then (latest version of each). A row is stored only when the result
    changes, with `usable_from` = that knowledge time. A revised filing therefore creates a new
    row and never rewrites what was knowable earlier.

TTM flows (fiscal-year aware, `companies.fy_end_month`)
    year end      -> FY value
    other dates   -> cumulative YTD now + last FY - cumulative YTD one year ago
    fallback      -> sum of 4 quarterly values (Q4 derived as FY - 9M YTD)

Models
    F-Score  Piotroski (2000), 9 binary tests. ROA uses period-end assets for both years
             (consistent and always available). Tests whose inputs are missing are skipped and
             counted in `f_tests`.
    Z-Score  Altman Z'' (1995, book-equity version for non-US / non-manufacturing firms; needs
             no share price): 6.56 X1 + 3.26 X2 + 6.72 X3 + 1.05 X4.
             Zones: > 2.60 safe, 1.10-2.60 grey, < 1.10 distress. `other_equity` (reserves) is
             the retained-earnings proxy. If market caps are loaded (`market_caps` table), the
             original Altman (1968) Z is also computed (> 2.99 safe, < 1.81 distress).
    M-Score  Beneish (1999) 8-variable model; if an input for SGAI / LVGI / TATA is missing,
             the 5-variable model is used instead (`m_model` = "8" or "5"). Higher = more likely
             earnings manipulation. Usual cut-offs: -1.78 (8-var), -2.22 (5-var).

Banks / NBFCs / insurers (detected by an `interest_earned` fact) are flagged `is_financial=1`:
these models are not meaningful for them and the screen excludes them by default.
"""
from __future__ import annotations

import json
import logging
from datetime import date

from .factview import (View, _div, _gt, _r, _sub, _sum_known, first_fiscal_quarter_month,  # noqa: F401
                       last_fy_end_before, shift_years)
from . import metrics
from .store import METRIC_COLUMNS, iso, to_d, to_dt
from .timeutil import now_ist

log = logging.getLogger(__name__)

BASIS_ORDER = ("consolidated", "standalone", "unknown")

FLOW = ("revenue", "net_profit", "pbt", "finance_costs", "depreciation", "cash_from_ops",
        "cost_of_materials", "purchases_stock", "inventory_change", "employee_expense", "other_expenses")
INSTANT = ("total_assets", "total_liabilities", "total_equity", "current_assets", "current_liabilities",
           "trade_receivables", "ppe", "lt_borrowings", "other_equity")

F_TESTS = ("roa_positive", "cfo_positive", "roa_improved", "cfo_exceeds_roa", "leverage_down",
           "current_ratio_up", "no_dilution", "gross_margin_up", "asset_turnover_up")

Z2_SAFE, Z2_DISTRESS = 2.60, 1.10            # Altman Z''
Z_SAFE, Z_DISTRESS = 2.99, 1.81              # Altman original (1968)


def gather(view: View, pe: date) -> dict | None:
    """All model inputs at `pe` (TTM flows + balance sheet). None if there is no balance sheet."""
    if not view.has_balance_sheet(pe):
        return None
    d = {c: view.ttm(c, pe) for c in FLOW}
    d.update({c: view.v(c, pe, "I") for c in INSTANT})
    if d["total_liabilities"] is None:
        d["total_liabilities"] = _sub(d["total_assets"], d["total_equity"])
    pu = view.v("paid_up_capital", pe, "Q", "I", "YTD", "FY")
    fv = view.v("face_value", pe, "Q", "I", "YTD", "FY")
    d["shares"] = _div(pu, fv) if fv and fv > 0 else None
    d["cogs"] = _sum_known(d["cost_of_materials"], d["purchases_stock"], d["inventory_change"])
    d["sga"] = _sum_known(d["employee_expense"], d["other_expenses"])
    rev = d["revenue"]
    d["gross_margin"] = _div(_sub(rev, d["cogs"]), rev) if rev and rev > 0 else None
    d["ebit"] = None if d["pbt"] is None else d["pbt"] + (d["finance_costs"] or 0.0)
    return d


# ------------------------------------------------------------------ the models
def piotroski(c: dict, p: dict | None) -> tuple[int, int, dict]:
    p = p or {}
    roa_c, roa_p = _div(c["net_profit"], c["total_assets"]), _div(p.get("net_profit"), p.get("total_assets"))
    lev_c, lev_p = _div(c["lt_borrowings"], c["total_assets"]), _div(p.get("lt_borrowings"), p.get("total_assets"))
    cr_c = _div(c["current_assets"], c["current_liabilities"])
    cr_p = _div(p.get("current_assets"), p.get("current_liabilities"))
    at_c, at_p = _div(c["revenue"], c["total_assets"]), _div(p.get("revenue"), p.get("total_assets"))
    lev_down = None
    if lev_c is not None and lev_p is not None:
        lev_down = lev_c < lev_p or (lev_c == 0 and lev_p == 0)          # debt-free stays debt-free
    no_dil = None
    if c["shares"] is not None and p.get("shares") is not None:
        no_dil = c["shares"] <= p["shares"] * 1.001                       # 0.1% rounding tolerance
    tests = {
        "roa_positive": None if roa_c is None else roa_c > 0,
        "cfo_positive": None if c["cash_from_ops"] is None else c["cash_from_ops"] > 0,
        "roa_improved": _gt(roa_c, roa_p),
        "cfo_exceeds_roa": _gt(_div(c["cash_from_ops"], c["total_assets"]), roa_c),
        "leverage_down": lev_down,
        "current_ratio_up": _gt(cr_c, cr_p),
        "no_dilution": no_dil,
        "gross_margin_up": _gt(c["gross_margin"], p.get("gross_margin")),
        "asset_turnover_up": _gt(at_c, at_p),
    }
    tests = {k: (None if v is None else int(v)) for k, v in tests.items()}
    known = [v for v in tests.values() if v is not None]
    return sum(known), len(known), tests


def altman(c: dict, market_cap: float | None = None) -> dict:
    ta, tl = c["total_assets"], c["total_liabilities"]
    x1 = _div(_sub(c["current_assets"], c["current_liabilities"]), ta)
    x2 = _div(c["other_equity"], ta)
    x3 = _div(c["ebit"], ta)
    x4 = _div(c["total_equity"], tl)
    out = {"x1": _r(x1), "x2": _r(x2), "x3": _r(x3), "x4_book": _r(x4), "z2": None, "zone": None, "z_original": None}
    if None not in (x1, x2, x3, x4):
        z2 = 6.56 * x1 + 3.26 * x2 + 6.72 * x3 + 1.05 * x4
        out["z2"] = z2
        out["zone"] = "safe" if z2 > Z2_SAFE else ("distress" if z2 < Z2_DISTRESS else "grey")
    x4m, x5 = _div(market_cap, tl), _div(c["revenue"], ta)
    if None not in (x1, x2, x3, x4m, x5):
        out["z_original"] = 1.2 * x1 + 1.4 * x2 + 3.3 * x3 + 0.6 * x4m + 1.0 * x5
        out["x4_market"], out["x5"] = _r(x4m), _r(x5)
    return out


def beneish(c: dict, p: dict | None) -> dict:
    out = {"m": None, "model": None}
    if not p:
        return out

    def aq(d):
        s = _sum_known(d["current_assets"], d["ppe"]) if d["current_assets"] is not None and d["ppe"] is not None else None
        return _sub(1.0, _div(s, d["total_assets"]))

    def dep_rate(d):
        return _div(d["depreciation"], _sum_known(d["depreciation"], d["ppe"])) \
            if d["depreciation"] is not None and d["ppe"] is not None else None

    def lev(d):
        return _div(_sum_known(d["current_liabilities"], d["lt_borrowings"]), d["total_assets"]) \
            if d["current_liabilities"] is not None and d["lt_borrowings"] is not None else None

    v = {
        "dsri": _div(_div(c["trade_receivables"], c["revenue"]), _div(p["trade_receivables"], p["revenue"])),
        "gmi": _div(p["gross_margin"], c["gross_margin"]),
        "aqi": _div(aq(c), aq(p)),
        "sgi": _div(c["revenue"], p["revenue"]),
        "depi": _div(dep_rate(p), dep_rate(c)),
        "sgai": _div(_div(c["sga"], c["revenue"]), _div(p["sga"], p["revenue"])),
        "lvgi": _div(lev(c), lev(p)),
        "tata": _div(_sub(c["net_profit"], c["cash_from_ops"]), c["total_assets"]),
    }
    out.update({k: _r(x) for k, x in v.items()})
    core5 = ("dsri", "gmi", "aqi", "sgi", "depi")
    if all(v[k] is not None for k in v):
        out["m"] = (-4.84 + 0.920 * v["dsri"] + 0.528 * v["gmi"] + 0.404 * v["aqi"] + 0.892 * v["sgi"]
                    + 0.115 * v["depi"] - 0.172 * v["sgai"] + 4.679 * v["tata"] - 0.327 * v["lvgi"])
        out["model"] = "8"
    elif all(v[k] is not None for k in core5):
        out["m"] = (-6.065 + 0.823 * v["dsri"] + 0.906 * v["gmi"] + 0.593 * v["aqi"] + 0.717 * v["sgi"]
                    + 0.107 * v["depi"])
        out["model"] = "5"
    return out


def score_period(view: View, pe: date, market_cap=None, m_max=-1.78, m5_max=-2.22) -> dict | None:
    cur = gather(view, pe)
    if cur is None:
        return None
    prior_pe = shift_years(pe, -1)
    prev = gather(view, prior_pe)
    f, f_tests, f_detail = piotroski(cur, prev)
    z = altman(cur, market_cap)
    m = beneish(cur, prev)
    m_flag = None
    if m["m"] is not None:
        m_flag = int(m["m"] > (m_max if m["model"] == "8" else m5_max))
    return {
        "basis": view.basis, "f_score": f, "f_tests": f_tests,
        "z_score": _r(z["z2"]), "z_zone": z["zone"], "z_original": _r(z["z_original"]),
        "m_score": _r(m["m"]), "m_model": m["model"], "m_flag": m_flag,
        "detail": {"prior_period": prior_pe.isoformat() if prev else None, "f": f_detail,
                   "z": {k: v for k, v in z.items() if k not in ("z2", "zone", "z_original")},
                   "m": {k: v for k, v in m.items() if k not in ("m", "model")},
                   "inputs": {k: _r(v, 2) for k, v in cur.items()},
                   "market_cap": market_cap},
    }


def _completeness(res: dict) -> tuple:
    return (res["f_tests"], res["z_score"] is not None, res["m_score"] is not None)


# ------------------------------------------------------------------ orchestration
class Scorer:
    """Rebuilds the point-in-time `scores` (F/Z/M) and `metrics` (quality, accruals, growth, DCF)
    rows of a company in one pass over its facts.

    `cfg` is the ScoreConfig; `fcfg` the FundamentalsConfig (None or enabled=False -> no metrics)."""

    def __init__(self, store, cfg, fcfg=None):
        self.store, self.cfg = store, cfg
        self.fcfg = fcfg if fcfg is not None and getattr(fcfg, "enabled", True) else None

    def rebuild(self, symbols=None, now=None) -> dict:
        """Recompute all point-in-time rows for `symbols` (default: every symbol with facts)."""
        now = now or now_ist()
        syms = sorted(set(symbols)) if symbols else self.store.symbols_with_facts()
        rows = mrows = 0
        for s in syms:
            a, b = self._rebuild_symbol(s, now)
            rows, mrows = rows + a, mrows + b
        return {"symbols": len(syms), "rows": rows, "metric_rows": mrows}

    def _rebuild_symbol(self, sym: str, now) -> tuple[int, int]:
        facts = sorted(self.store.facts_for(sym), key=lambda f: (to_dt(f["usable_from"]), f["version"] or 0))
        comp = self.store.company(sym)
        fyem = int(comp["fy_end_month"] or 3) if comp else 3
        financial = int(any(f["concept"] == "interest_earned" for f in facts))
        snap, last, mlast, out, mout, i = {}, {}, {}, [], [], 0
        times = sorted({to_dt(f["usable_from"]) for f in facts})
        for t in times:
            while i < len(facts) and to_dt(facts[i]["usable_from"]) <= t:
                f = facts[i]
                snap[(f["basis"], to_d(f["period_end"]), f["concept"], f["period_type"])] = f["value"]
                i += 1
            # ---- F / Z / M: period ends with a balance sheet
            periods = sorted({k[1] for k in snap if k[2] == "total_assets" and k[3] == "I"})
            for pe in periods:
                res = self._best(snap, pe, fyem, sym)
                if res is None:
                    continue
                res["is_financial"] = financial
                sig = json.dumps(res, sort_keys=True, default=str)
                if last.get(pe) == sig:
                    continue                                  # nothing new became known
                last[pe] = sig
                out.append((sym, iso(pe), res["basis"], iso(t), iso(now), financial, res["f_score"],
                            res["f_tests"], res["z_score"], res["z_zone"], res["z_original"], res["m_score"],
                            res["m_model"], res["m_flag"], json.dumps(res["detail"], default=str)))
            # ---- quality / earnings quality / growth / DCF: every period end with flows
            if self.fcfg is not None:
                mperiods = sorted({k[1] for k in snap if k[2] == "revenue" and k[3] in ("Q", "YTD", "FY")})
                for pe in mperiods:
                    best = self._best_metrics(snap, pe, fyem)
                    if best is None:
                        continue
                    basis, m = best
                    sig = json.dumps([basis, m], sort_keys=True, default=str)
                    if mlast.get(pe) == sig:
                        continue
                    mlast[pe] = sig
                    detail = {k: v for k, v in m.items() if k not in METRIC_COLUMNS}
                    mout.append((sym, iso(pe), basis, iso(t), iso(now), financial,
                                 *[m.get(c) for c in METRIC_COLUMNS], json.dumps(detail, default=str)))
        self.store.replace_scores(sym, out)
        if self.fcfg is not None:
            self.store.replace_metrics(sym, mout)
        return len(out), len(mout)

    def _best(self, snap, pe, fyem, sym):
        """Score on each basis that has a balance sheet at `pe`; keep the most complete
        (ties: consolidated, then standalone)."""
        mcap = self.store.market_cap_at(sym, pe)
        best = None
        for basis in BASIS_ORDER:
            res = score_period(View(snap, basis, fyem), pe, mcap, self.cfg.m_max, self.cfg.m5_max)
            if res is not None and (best is None or _completeness(res) > _completeness(best)):
                best = res
        return best

    def _best_metrics(self, snap, pe, fyem):
        """Metrics on each basis; keep the most complete (ties: consolidated, then standalone)."""
        best = None
        for basis in BASIS_ORDER:
            m = metrics.compute(View(snap, basis, fyem), pe, self.fcfg)
            if m is not None and (best is None or metrics.completeness(m) > metrics.completeness(best[1])):
                best = (basis, m)
        return best


