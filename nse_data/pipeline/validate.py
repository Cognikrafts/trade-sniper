"""Data-quality rules. ERROR -> event NEEDS_REVIEW (facts stored but flagged). WARN -> alert only."""
from __future__ import annotations
from dataclasses import dataclass

from .parser.canonical import CORE_COVERAGE


@dataclass
class Issue:
    level: str
    code: str
    message: str


def _v(values, concept, *ptypes):
    for p in ptypes:
        if (concept, p) in values:
            return values[(concept, p)]
    return None


def validate(pf, prev_values: dict, vc, expected_period_end=None) -> list[Issue]:
    out = []
    vals = pf.values
    if pf.period_end is None:
        return [Issue("ERROR", "NO_PERIOD", "reporting period end not found")]
    if expected_period_end and pf.period_end != expected_period_end:
        out.append(Issue("WARN", "PERIOD_MISMATCH", f"listing said {expected_period_end}, XBRL says {pf.period_end}"))
    if _v(vals, "net_profit", "Q", "FY", "YTD") is None:
        out.append(Issue("ERROR", "MISSING_CORE", "net profit not found"))
    found = sum(1 for c in CORE_COVERAGE if _v(vals, c, "Q", "FY", "YTD") is not None)
    if found / len(CORE_COVERAGE) < vc.min_core_coverage and pf.fmt != "banking":
        out.append(Issue("WARN", "LOW_COVERAGE", f"only {found}/{len(CORE_COVERAGE)} core concepts (taxonomy drift?)"))
    rev = _v(vals, "revenue", "Q")
    if rev is not None and rev < 0:
        out.append(Issue("ERROR", "NEGATIVE_REVENUE", f"revenue={rev}"))
    a, l, e = (_v(vals, c, "I") for c in ("total_assets", "total_liabilities", "total_equity"))
    if a and l is not None and e is not None and abs(a - (l + e)) / abs(a) > vc.bs_identity_tol:
        out.append(Issue("WARN", "BS_IDENTITY", f"assets {a:.0f} != liabilities+equity {l + e:.0f}"))
    np_ = _v(vals, "net_profit_owners", "Q") or _v(vals, "net_profit", "Q")
    eps = _v(vals, "eps_basic", "Q")
    pu = _v(vals, "paid_up_capital", "Q", "I", "YTD", "FY")
    fv = _v(vals, "face_value", "Q", "I", "YTD", "FY")
    if np_ and eps and pu and fv and fv > 0:
        implied = np_ / (pu / fv)
        if abs(implied - eps) / max(abs(eps), 0.01) > vc.eps_tol:
            out.append(Issue("WARN", "EPS_MISMATCH", f"EPS {eps} vs implied {implied:.2f} (units / bonus issue?)"))
    prev_rev = _v(prev_values or {}, "revenue", "Q")
    if rev and prev_rev and prev_rev > 0 and rev > 0:
        ratio = rev / prev_rev
        if ratio > vc.qoq_change_limit or ratio < 1 / vc.qoq_change_limit:
            out.append(Issue("WARN", "QOQ_JUMP", f"revenue changed {ratio:.2f}x vs previous quarter"))
    out += [Issue("WARN", "PARSER_WARNING", w) for w in pf.warnings]
    return out
