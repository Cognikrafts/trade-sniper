"""Orchestrator. One `tick()` = one idempotent pass over all stages. Run it from cron / Task
Scheduler every 5 minutes (with a lock) or via `run`. All state lives in the DB, so any crash is
recovered on the next tick."""
from __future__ import annotations
import logging
from datetime import datetime, timedelta

from .calendar import apply_board_meetings, ensure_event
from .http import CircuitOpen
from .scores import Scorer
from .store import iso, to_d, to_dt
from .timeutil import active_period_ends, now_ist, quarter_end_for_meeting, quarter_end_on_or_before
from .tracker import POLLING, S, WAITING, plan
from .validate import validate

log = logging.getLogger(__name__)

_BOMS = (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")


def looks_like_xbrl(raw: bytes) -> bool:
    head = raw[:5000]
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):          # UTF-16 (with BOM)
        try:
            head = head.decode("utf-16", errors="ignore").encode("utf-8")
        except Exception:
            return False
    for bom in _BOMS:
        if head.startswith(bom):
            head = head[len(bom):]
            break
    head = head.lstrip().lower()
    return head.startswith(b"<") and b"xbrl" in head


def filing_period(row) -> "date | None":
    """Quarter a filing belongs to: the listing's period end if given, otherwise the last quarter
    that ended before it was filed (results are always filed after the quarter closes)."""
    pe = row["period_end"] if not hasattr(row, "period_end") else row.period_end
    fa = row["filed_at"] if not hasattr(row, "filed_at") else row.filed_at
    if pe:
        return quarter_end_on_or_before(to_d(pe) if isinstance(pe, str) else pe)
    if fa:
        return quarter_end_for_meeting((to_dt(fa) if isinstance(fa, str) else fa).date())
    return None


class Pipeline:
    def __init__(self, cfg, store, raw, sources, parser, calendar, alerts, clock=now_ist):
        self.cfg, self.store, self.raw, self.parser = cfg, store, raw, parser
        self.cal, self.alerts, self.clock = calendar, alerts, clock
        self.sources = list(sources)
        self.by_name = {s.name: s for s in self.sources}
        self._sweep_failed = False
        self._to_score: set[str] = set()          # symbols with newly stored facts
        self.scorer = Scorer(store, cfg.scores, cfg.fundamentals) if cfg.scores.enabled else None

    # ------------------------------------------------------------------ tick
    def tick(self) -> dict:
        now = self.clock()
        out = {"now": iso(now), "seeded": self.ensure_periods(now)}
        if self._due("last_calendar_refresh", now, self.cfg.polling.calendar_refresh_min):
            out["calendar"] = self.refresh_calendar(now)
        if self.store.any_poll_due(now):
            out["sweep"] = self.sweep(now)
        out["downloaded"] = self.download_pending(now)
        out["parsed"] = self.parse_pending(now)
        out["scored"] = self.score_pending(now)
        out["prices"] = self.load_prices_dir(now)      # after fundamentals, before ranking
        out["rank"] = self.rank_pending(now)
        out["status_changes"] = self.replan(now)
        return out

    # ----------------------------------------------------------------- prices + ranking
    def load_prices_dir(self, now: datetime) -> dict:
        """Load new or changed *.csv files from rank.prices_dir (tracked by SHA-256 in price_files).
        A bad file is rejected whole, alerted once, and retried only when its content changes."""
        import glob
        import hashlib
        import os
        from .rank import load_prices_csv
        d = getattr(self.cfg, "rank", None) and self.cfg.rank.prices_dir
        if not d:
            return {"files": 0, "rows": 0}
        if not os.path.isdir(d):
            self.alerts.emit("WARN", "PRICES_DIR_MISSING", f"rank.prices_dir {d!r} does not exist", now=now)
            return {"files": 0, "rows": 0}
        out = {"files": 0, "rows": 0, "failed": 0}
        for path in sorted(glob.glob(os.path.join(d, "*.csv"))):
            key = os.path.abspath(path)
            try:
                with open(path, "rb") as fh:
                    sha = hashlib.sha256(fh.read()).hexdigest()
            except OSError as e:
                log.warning("cannot read %s: %s", path, e)
                continue
            known = self.store.price_file(key)
            if known and known["sha"] == sha:
                continue
            try:
                n = load_prices_csv(self.store, path, source="prices_dir")
                self.store.record_price_file(key, sha, n, now)
                out["files"] += 1
                out["rows"] += n
            except Exception as e:
                self.store.record_price_file(key, sha, 0, now, str(e)[:1000])
                out["failed"] += 1
                self.alerts.emit("WARN", "PRICES_LOAD_FAILED", str(e)[:500], now=now,
                                 key_extra=f"{os.path.basename(path)}|{sha[:8]}")
        return out

    def rank_pending(self, now: datetime) -> dict | None:
        """On (or within rank.catchup_days after) a rebalance date, rank once and save the run.
        as_of is the scheduled rebalance time, so a late run gives the same result. Waits for
        prices up to the trading day before as_of. Errors are alerted, never fatal."""
        rc = getattr(self.cfg, "rank", None)
        if rc is None or not rc.enabled:
            return None
        from .rank import config_hash, format_summary, previous_trading_day, rank_due, run_rank
        due = rank_due(now, rc, self.cal)
        if due is None:
            return None
        h = config_hash(rc)
        if self.store.rank_run_exists(due, h):
            return None
        latest = self.store.latest_price_date(exclude_symbol=rc.benchmark_symbol)
        if latest is None and not rc.prices_dir:
            return None                                  # ranking not set up (no prices at all): stay quiet
        need = previous_trading_day(due.date(), self.cal)
        if (now - due) > timedelta(days=rc.catchup_days):
            skip_key = f"rank_skipped|{iso(due)}|{h}"
            if not self.store.get_meta(skip_key):     # alert once, on the first tick after the window
                self.store.set_meta(skip_key, now)
                no_prices = latest is None or latest < need
                why = f"prices end {latest or 'never'}, need {need}" if no_prices \
                    else "no tick ran inside the catch-up window"
                self.alerts.emit("WARN", "RANK_NO_PRICES" if no_prices else "RANK_SKIPPED",
                                 f"rebalance {due:%Y-%m-%d %H:%M} skipped after {rc.catchup_days} catch-up day(s): "
                                 f"{why}", now=now, key_extra=iso(due))
                return {"as_of": iso(due), "status": "skipped"}
            return None
        if latest is None or latest < need:
            return {"as_of": iso(due), "status": "waiting_for_prices", "latest_price": iso(latest), "need": iso(need)}
        try:
            df = run_rank(self.store, due, rc, save=True, now=now)
        except Exception as e:
            log.exception("ranking %s failed", due)
            self.alerts.emit("ERROR", "RANK_FAILED", repr(e), now=now, key_extra=iso(due))
            return {"as_of": iso(due), "status": "failed"}
        self.store.set_meta("last_rank_as_of", due)
        held = int(df["in_portfolio"].sum())
        res = {"as_of": iso(due), "status": "ranked", "eligible": int(df["rank"].notna().sum()), "held": held,
               "buys": int((df["action"] == "BUY").sum()), "sells": int((df["action"] == "SELL").sum())}
        if rc.telegram_summary and self.alerts.telegram is not None:
            try:
                self.alerts.telegram.send(format_summary(df, rc, html_mode=True))
            except Exception as e:                       # notification must never break the tick
                log.warning("rank telegram summary failed: %s", e)
        return res

    def score_pending(self, now: datetime) -> dict:
        """Recompute F/Z/M scores and fundamental metrics for symbols whose facts changed.
        A scoring error is alerted but never stops the pipeline (facts are already stored)."""
        if not self.scorer or not self._to_score:
            return {"symbols": 0, "rows": 0}
        syms, self._to_score = sorted(self._to_score), set()
        out = {"symbols": 0, "rows": 0}
        for s in syms:
            try:
                r = self.scorer.rebuild([s], now)
                out["symbols"] += r["symbols"]
                out["rows"] += r["rows"]
                if r.get("metric_rows"):
                    out["metric_rows"] = out.get("metric_rows", 0) + r["metric_rows"]
            except Exception as e:
                log.exception("scoring %s failed", s)
                self.alerts.emit("WARN", "SCORE_FAILED", repr(e), s, now=now)
        return out

    def _due(self, key, now, minutes) -> bool:
        last = self.store.get_meta(key)
        return last is None or now - to_dt(last) >= timedelta(minutes=minutes)

    def _source_failed(self, src, op, err, now):
        self.store.health(now, src.name, op, False, repr(err))
        self.alerts.emit("WARN", "SOURCE_FAILED", f"{src.name}.{op}: {err}", now=now, key_extra=f"{src.name}.{op}")

    # ------------------------------------------------------------- calendar
    def ensure_periods(self, now: datetime) -> int:
        n = 0
        for qe in active_period_ends(now.date(), self.cfg.deadlines.annual_days, self.cfg.deadlines.missed_after_days):
            for c in self.store.companies():
                if self.store.get_event(c["symbol"], qe) is None:
                    ensure_event(self.store, self.cfg, c["symbol"], qe, now)
                    n += 1
        return n

    def refresh_calendar(self, now: datetime) -> dict:
        today = now.date()
        result = {"source": None, "meetings": 0}
        for src in self.sources:
            try:
                meetings = src.board_meetings(today - timedelta(days=1), today + timedelta(days=21))
            except Exception as e:
                self._source_failed(src, "board_meetings", e, now)
                continue
            self.store.health(now, src.name, "board_meetings", True, f"{len(meetings)} meetings")
            if meetings:
                n = apply_board_meetings(self.store, self.alerts, self.cfg, meetings, now)
                result = {"source": src.name, "meetings": len(meetings), "applied": n}
                break
        self.store.set_meta("last_calendar_refresh", now)
        return result

    # ---------------------------------------------------------------- sweep
    def sweep(self, now: datetime) -> dict:
        today = now.date()
        frm = today - timedelta(days=self.cfg.polling.lookback_days)
        # Universe board meetings that already happened inside the window: results should exist.
        expected = self.store.meetings_between(frm, today)
        empty = None
        for src in self.sources:              # primary first, then fallbacks
            try:
                refs = src.result_filings(frm, today)
            except Exception as e:
                self._source_failed(src, "result_filings", e, now)
                continue
            self.store.health(now, src.name, "result_filings", True, f"{len(refs)} refs")
            if not refs and expected:
                # An exchange-wide empty list while our own companies had meetings is suspicious
                # (changed params / silent block): say so and try the next source.
                self.alerts.emit("WARN", "SOURCE_EMPTY",
                                 f"{src.name}.result_filings returned 0 filings for {frm}..{today} "
                                 f"although {expected} universe board meeting(s) fell in that window",
                                 now=now, key_extra=src.name)
                empty = empty or {"source": src.name, "seen": 0, "new": 0}
                continue
            new = self.register(refs, now)
            self._sweep_failed = False
            self.store.set_meta("last_sweep", now)
            return {"source": src.name, "seen": len(refs), "new": new}
        if empty:                             # sources answered, just with nothing: not an outage
            self._sweep_failed = False
            self.store.set_meta("last_sweep", now)
            return empty
        self._sweep_failed = True
        self.alerts.emit("ERROR", "ALL_SOURCES_DOWN", "no source could list result filings", now=now)
        return {"source": None, "seen": 0, "new": 0}

    def reconcile(self, now: datetime) -> dict:
        """Daily: read every secondary source and register anything the primary missed."""
        frm = now.date() - timedelta(days=self.cfg.polling.lookback_days)
        out = {}
        for src in self.sources[1:]:
            try:
                out[src.name] = self.register(src.result_filings(frm, now.date()), now)
            except Exception as e:
                self._source_failed(src, "reconcile", e, now)
        return out

    def register(self, refs, now: datetime) -> int:
        """Store listings. Returns how many need work: new filings plus known filings whose XBRL
        link has just appeared."""
        n = 0
        for r in refs:
            if self.store.company(r.symbol) is None:
                continue                                         # not in universe
            if self.store.insert_filing(r, now) is None:
                continue                                         # already known, nothing new
            n += 1
            qe = filing_period(r)
            ev = self.store.get_event(r.symbol, qe) if qe else None
            if ev and ev["status"] in WAITING:
                self.store.update_event(ev["symbol"], ev["period_end"], status=S.FILED,
                                        filed_since=now, last_change=now)
        return n

    # -------------------------------------------------------------- download
    def _retry_at(self, n: int, now: datetime) -> datetime:
        mins = min(self.cfg.download_retry_cap_min, self.cfg.download_retry_base_min * 2 ** max(n - 1, 0))
        return now + timedelta(minutes=mins)

    def download_pending(self, now: datetime) -> int:
        done = 0
        for row in self.store.filings_due_download(now):
            key = row["filing_key"]
            if not row["xbrl_url"]:
                qe = filing_period(row)
                ev = self.store.get_event(row["symbol"], qe) if qe else None
                st = "SUPERSEDED" if ev and ev["status"] in (S.DONE, S.PARTIAL) else "AWAITING_XBRL"
                self.store.update_filing(key, status=st)
                continue
            src = self.by_name.get(row["source"])
            try:
                if src is None:
                    raise ValueError(f"source {row['source']!r} is not configured")
                raw = src.download(row["xbrl_url"])
                if not looks_like_xbrl(raw):
                    raise ValueError("downloaded file is not an XBRL instance")
                self.store.update_filing(key, status="DOWNLOADED", raw_sha=self.raw.save(raw), last_error=None,
                                         next_attempt_at=None)
                done += 1
            except CircuitOpen:
                break
            except Exception as e:      # NotFound is common: the listing appears before the file
                n = self.store.bump_attempts(key, repr(e))
                age = now - (to_dt(row["discovered_at"]) or now)
                if n >= self.cfg.max_download_attempts and age >= timedelta(hours=self.cfg.download_give_up_hours):
                    self.store.update_filing(key, status="DEAD", next_attempt_at=None)
                    self.alerts.emit("ERROR", "DOWNLOAD_DEAD", f"{row['xbrl_url']}: {e}", row["symbol"], now=now)
                else:
                    self.store.update_filing(key, next_attempt_at=self._retry_at(n, now))
        return done

    # ----------------------------------------------------------------- parse
    def parse_pending(self, now: datetime) -> int:
        done = 0
        for row in self.store.filings_by_status("DOWNLOADED"):
            key, sym = row["filing_key"], row["symbol"]
            try:
                pf = self.parser.parse(self.raw.load(row["raw_sha"]))
                if pf.period_end is None:
                    raise ValueError("no reporting period in XBRL")
            except Exception as e:
                n = self.store.bump_attempts(key, repr(e), column="parse_attempts")
                if n >= self.cfg.max_parse_attempts:
                    self.store.update_filing(key, status="PARSE_FAILED")
                    self.alerts.emit("ERROR", "PARSE_FAILED", repr(e), sym, now=now)
                continue
            self._store_parsed(row, pf, now)
            done += 1
        return done

    def _store_parsed(self, row, pf, now):
        key, sym = row["filing_key"], row["symbol"]
        pe, basis = pf.period_end, pf.basis or row["basis"] or "unknown"
        filed_at = to_dt(row["filed_at"])
        if pf.symbol and pf.symbol.upper() != sym:
            self.alerts.emit("WARN", "SYMBOL_MISMATCH", f"listing {sym} vs XBRL {pf.symbol}", sym, pe, now=now)
        ev = ensure_event(self.store, self.cfg, sym, pe, now)
        prev_q = quarter_end_on_or_before(pe.replace(day=1) - timedelta(days=1))
        issues = validate(pf, self.store.latest_values(sym, prev_q, basis), self.cfg.validation,
                          to_d(row["period_end"]))
        prior = self.store.count_prior_versions(sym, pe, basis, filed_at, key)
        usable = self.cal.usable_from(filed_at)
        rows = [(key, sym, iso(pe), basis, c, p, v, iso(filed_at), iso(usable), prior + 1, iso(now))
                for (c, p), v in pf.values.items()]
        self.store.replace_facts(key, rows)
        self._to_score.add(sym)
        self.store.update_filing(key, status="PARSED", period_end=pe, basis=basis, parser=pf.parser, last_error=None)
        for i in issues:
            self.alerts.emit(i.level, i.code, i.message, sym, pe, now=now)
        if prior:
            self.alerts.emit("INFO", "REVISED_FILING", f"version {prior + 1} ({basis})", sym, pe, now=now)
        if not prior and filed_at.date() > to_d(ev["deadline"]):
            self.alerts.emit("WARN", "LATE_FILING", f"filed {filed_at.date()} after deadline {ev['deadline']}",
                             sym, pe, now=now)
        if any(i.level == "ERROR" for i in issues):
            new = S.REVIEW
        elif basis == "standalone" and ev["status"] != S.DONE:
            new = S.PARTIAL
        else:
            new = S.DONE
        upd = {"status": new, "last_change": now}
        if new == S.PARTIAL and not ev["partial_since"]:
            upd["partial_since"] = now
        self.store.update_event(sym, pe, **upd)
        for f in self.store.live_filings(sym):       # PDF-only sightings of this same quarter
            if f["status"] == "AWAITING_XBRL" and filing_period(f) == pe:
                self.store.update_filing(f["filing_key"], status="SUPERSEDED")

    def _filed_stalled(self, ev) -> bool:
        """FILED, but no filing for this quarter can still turn into facts."""
        qe = to_d(ev["period_end"])
        return not any(filing_period(f) == qe for f in self.store.live_filings(ev["symbol"]))

    # ---------------------------------------------------------------- replan
    def replan(self, now: datetime) -> int:
        changed = 0
        pc, dc = self.cfg.polling, self.cfg.deadlines
        for ev in self.store.events():
            if ev["next_poll_at"] is None and ev["status"] in (S.DONE, S.MISSED):
                continue                                   # finished and out of the watch window
            stalled = ev["status"] == S.FILED and self._filed_stalled(ev)
            st, nxt = plan(ev["status"], to_d(ev["meeting_date"]), to_d(ev["deadline"]), now, pc, dc,
                           to_dt(ev["partial_since"]), to_d(ev["expected_date"]),
                           filed_since=to_dt(ev["filed_since"]), filed_stalled=stalled)
            if self._sweep_failed and nxt and st in POLLING:
                nxt = min(nxt, now + timedelta(minutes=pc.retry_min))
            extra = {}
            if st != ev["status"]:
                changed += 1
                extra["last_change"] = now
                if ev["status"] == S.FILED:
                    why = "no parseable filing left (DEAD / PARSE_FAILED / other period)" if stalled \
                        else f"nothing parsed within {pc.filed_wait_hours}h"
                    self.alerts.emit("WARN", "FILED_STALLED", f"filing seen but {why}; back to {st}",
                                     ev["symbol"], ev["period_end"], now=now)
                if st == S.OVERDUE:
                    self.alerts.emit("WARN", "OVERDUE", f"no results by deadline {ev['deadline']}",
                                     ev["symbol"], ev["period_end"], now=now)
                elif st == S.MISSED:
                    self.alerts.emit("ERROR", "MISSED", f"no results {dc.missed_after_days}d after deadline",
                                     ev["symbol"], ev["period_end"], now=now)
            self.store.update_event(ev["symbol"], ev["period_end"], status=st, next_poll_at=nxt, **extra)
        return changed
