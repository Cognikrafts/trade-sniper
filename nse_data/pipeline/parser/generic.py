"""Taxonomy-agnostic XBRL instance reader (lxml) with explicit period logic:
only non-dimensional contexts ending on the reporting-period end are used, classified as
Q (<=100 days), YTD (<=300 days), FY (>300 days) or I (balance-sheet instant)."""
from __future__ import annotations
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from lxml import etree

from ..sources._util import norm_basis
from .canonical import CANDIDATES, META
from .model import ParsedFiling

XBRLI = "http://www.xbrl.org/2003/instance"
XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"


class UnsupportedDocument(ValueError):
    pass


@dataclass
class Ctx:
    id: str
    start: date | None
    end: date | None
    instant: date | None
    dimensional: bool

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1 if self.start and self.end else 0


def _d(s):
    try:
        return date.fromisoformat(str(s).strip()[:10])
    except (TypeError, ValueError):
        return None


def _num(s):
    try:
        return float(str(s).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def read_instance(raw: bytes):
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
    try:
        root = etree.fromstring(raw, parser)
    except etree.XMLSyntaxError as e:
        raise UnsupportedDocument(f"not well-formed XML: {e}") from e
    if etree.QName(root).localname.lower() == "html":
        raise UnsupportedDocument("inline-XBRL/HTML page; expected the XBRL instance document")
    ctxs = {}
    for c in root.iter(f"{{{XBRLI}}}context"):
        p = c.find(f"{{{XBRLI}}}period")

        def t(tag):
            e = p.find(f"{{{XBRLI}}}{tag}") if p is not None else None
            return _d(e.text) if e is not None and e.text else None
        dims = [x for x in (c.find(f".//{{{XBRLI}}}segment"), c.find(f".//{{{XBRLI}}}scenario"))
                if x is not None and len(x) > 0]
        ctxs[c.get("id")] = Ctx(c.get("id"), t("startDate"), t("endDate"), t("instant"), bool(dims))
    facts = defaultdict(list)
    for el in root.iter():
        if not isinstance(el.tag, str) or el.get("contextRef") is None:
            continue
        val = None if el.get(XSI_NIL) == "true" else (el.text or "").strip()
        facts[etree.QName(el).localname].append((el.get("contextRef"), val))
    return ctxs, facts


def classify(ctx: Ctx | None, period_end: date):
    if ctx is None or ctx.dimensional:
        return None
    if ctx.instant:
        return "I" if ctx.instant == period_end else None
    if ctx.end != period_end or not ctx.start:
        return None
    return "Q" if ctx.days <= 100 else ("YTD" if ctx.days <= 300 else "FY")


def parse(raw: bytes) -> ParsedFiling:
    ctxs, facts = read_instance(raw)

    def first_text(names):
        for n in names:
            for _, v in facts.get(n, []):
                if v:
                    return v
        return None

    period_end = _d(first_text(META["period_end"]))
    if period_end is None:   # fallback: latest end date among plain contexts
        ends = [c.instant or c.end for c in ctxs.values() if not c.dimensional and (c.instant or c.end)]
        period_end = max(ends) if ends else None
    pf = ParsedFiling(period_end=period_end, period_start=_d(first_text(META["period_start"])),
                      basis=norm_basis(first_text(META["basis"])), symbol=first_text(META["symbol"]),
                      fmt="banking" if "InterestEarned" in facts else "indas", parser="generic")
    if period_end is None:
        return pf
    for concept, names in CANDIDATES.items():
        for n in names:
            hit = False
            for cref, v in facts.get(n, []):
                ptype = classify(ctxs.get(cref), period_end)
                num = _num(v) if ptype else None
                if num is None:
                    continue
                pf.values.setdefault((concept, ptype), num)
                hit = True
            if hit:
                break
    return pf
