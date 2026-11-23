"""Composite parser: the generic lxml reader is authoritative (explicit period logic);
jugaad-xbrl (if installed) adds format detection and an independent cross-check."""
from __future__ import annotations
import logging
import re

from . import generic
from .model import ParsedFiling

log = logging.getLogger(__name__)
VERSION = "1.0"


class CompositeParser:
    def __init__(self, use_jugaad: bool = True):
        self.jugaad = None
        if use_jugaad:
            try:
                import jugaad_xbrl
                self.jugaad = jugaad_xbrl
            except ImportError:
                log.info("jugaad-xbrl not installed; using the generic parser only")

    @property
    def name(self) -> str:
        return f"generic-{VERSION}" + ("+jugaad" if self.jugaad else "")

    def parse(self, raw: bytes) -> ParsedFiling:
        pf = generic.parse(raw)
        pf.parser = self.name
        if self.jugaad:
            try:
                self._cross_check(raw, pf)
            except Exception as e:     # a cross-check must never block ingestion
                pf.warnings.append(f"jugaad cross-check failed: {e!r}")
        return pf

    def _cross_check(self, raw: bytes, pf: ParsedFiling):
        f = self.jugaad.parse(raw)
        pf.fmt = getattr(f, "format", None) or pf.fmt
        rp = re.findall(r"\d{4}-\d{2}-\d{2}", str(getattr(f, "reporting_period", "")))
        if rp and pf.period_end and rp[-1] != pf.period_end.isoformat():
            pf.warnings.append(f"period mismatch: generic={pf.period_end} jugaad={rp[-1]}")
        jnp = getattr(f.canonical(), "net_profit", None)
        ours = [v for (c, _), v in pf.values.items() if c == "net_profit"]
        if jnp is not None and ours and not any(abs(v - jnp) <= max(1.0, abs(jnp) * 1e-6) for v in ours):
            pf.warnings.append(f"net_profit disagreement: generic={ours} jugaad={jnp}")
        if jnp is not None and not ours:
            pf.warnings.append("generic parser missed net_profit (extend canonical.CANDIDATES)")
