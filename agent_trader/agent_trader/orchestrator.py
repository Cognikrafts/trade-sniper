"""A1 Orchestrator - one loop, fixed run IDs, crash-safe (RULEBOOK-IN v1.0 Section C/D).

    every loop_interval_sec:
      watchlist intake (every watchlist_poll_sec, any day - effective from the next PLAN)
      calendar guard (0a-0c) -> standby on non-trading days
      PLAN     08:30-09:10  once    Steps 0-4: data, reconcile, A6 engine -> draft plan (no orders)
      EXECUTE  09:45-10:30  once    Step 5: re-check, rebuild on live prices, keep only (isin, side)
                                     pairs in today's PLAN, A7 risk review, A8 execution
      MONITOR  09:15-15:35  60 s    order status sync, unknown-order resolution, KILL cancels
      CLOSE    16:00-17:00  once    fills, stop counters, dividends/CA, NAV, peak, drawdown -> state seq+1
      weekly   Saturday             Claude auditor (Phase 8, optional)

Run IDs are KIND-YYYY-MM-DD. DONE/FAILED/SKIPPED runs never repeat by themselves
(`agent_trader rerun` clears one). A run found RUNNING at start-up was interrupted by a crash:
it is marked INTERRUPTED and resumed once if still inside its window.

Broker access: this module holds a ReadOnlyBroker. The order-capable broker exists only inside
the Execution object (A8), which is the single place orders and cancels are sent from.
"""
from __future__ import annotations

import json
import logging
import traceback
from datetime import date, timedelta

from . import RULEBOOK_VERSION
from .agents import engine, reporter, risk
from .agents.bookkeeper import Bookkeeper
from .agents.market_data import MarketData
from .agents.reconcile import Reconciler
from .agents.reference import Reference
from .agents.reference import load as load_reference
from .broker.base import BrokerError, ReadOnlyBroker
from .clock import at, hm, in_window, iso

log = logging.getLogger("agent_trader.orchestrator")
KINDS = ("PLAN", "EXECUTE", "MONITOR", "CLOSE")


class Orchestrator:
    def __init__(self, settings, db, clock, alerts, state, calendar, broker, intake, execution=None, claude=None):
        if not isinstance(broker, ReadOnlyBroker):
            raise TypeError("the orchestrator must be given a ReadOnlyBroker")
        self.s, self.p, self.db, self.clock = settings, settings.params, db, clock
        self.alerts, self.state, self.cal, self.b, self.intake = alerts, state, calendar, broker, intake
        self.exe, self.claude = execution, claude
        self.md = MarketData(db, broker, self.p, calendar)
        self.recon = Reconciler(db, broker, self.p, calendar, alerts, clock)
        self.books = Bookkeeper(db, self.p, alerts, clock)
        self._last_watchlist_poll = None
        self._last_monitor = None
        self._standby_noted = None

    @property
    def orders_enabled(self) -> bool:
        return bool(self.exe is not None and self.s.orders_enabled)

    # ------------------------------------------------------------- runs ---
    def recover(self) -> list[str]:
        rows = self.db.q("SELECT run_id FROM runs WHERE status='RUNNING'")
        for r in rows:
            self.db.x("UPDATE runs SET status='INTERRUPTED', finished_at=? WHERE run_id=?", iso(self.clock.now()),
                      r["run_id"])
            self.alerts.incident("WARN", "RUN_INTERRUPTED", f"{r['run_id']} was interrupted (crash/restart); it resumes "
                                 "once if still inside its window", run_id=r["run_id"])
        return [r["run_id"] for r in rows]

    def _run_row(self, run_id):
        return self.db.one("SELECT * FROM runs WHERE run_id=?", run_id)

    def _due(self, run_id) -> bool:
        r = self._run_row(run_id)
        return r is None or r["status"] == "INTERRUPTED"

    def _start(self, run_id, kind, today):
        r = self._run_row(run_id)
        if r and r["status"] == "INTERRUPTED":
            self.db.x("UPDATE runs SET status='RUNNING', started_at=?, error=? WHERE run_id=?", iso(self.clock.now()),
                      "resumed after interruption", run_id)
        else:
            self.db.x("INSERT INTO runs(run_id,kind,trade_date,status,started_at) VALUES(?,?,?,'RUNNING',?)", run_id,
                      kind, today.isoformat(), iso(self.clock.now()))

    def _finish(self, run_id, status, result=None, error=None):
        self.db.x("UPDATE runs SET status=?, finished_at=?, result_json=?, error=? WHERE run_id=?", status,
                  iso(self.clock.now()), json.dumps(result, default=str) if result is not None else None, error, run_id)

    def _execute(self, kind, today, fn):
        run_id = f"{kind}-{today.isoformat()}"
        self._start(run_id, kind, today)
        try:
            result = fn(run_id, today)
            status = result.pop("_status", "DONE")
            self._finish(run_id, status, {k: v for k, v in result.items() if k in ("headline", "summary", "orders")})
            return result
        except Exception as e:  # noqa: BLE001 - a failed run is recorded, reported and never retried by itself
            log.exception("%s failed", run_id)
            self._finish(run_id, "FAILED", error=f"{type(e).__name__}: {e}\n{traceback.format_exc()[-1500:]}")
            self.alerts.incident("CRITICAL", "RUN_FAILED", f"{run_id}: {type(e).__name__}: {e}", run_id=run_id)
            return {"run_id": run_id, "status": "FAILED", "error": str(e)}

    # ------------------------------------------------------------- loop ---
    def tick(self) -> list[str]:
        """One pass of the loop. Returns the actions taken (for logs/tests)."""
        now = self.clock.now()
        today = now.date()
        done = []
        poll_every = self.p["schedule"]["watchlist_poll_sec"]
        if self._last_watchlist_poll is None or (now - self._last_watchlist_poll).total_seconds() >= poll_every:
            self._last_watchlist_poll = now
            if self.intake.poll():
                done.append("watchlist")
        if self.claude is not None and now.weekday() == 5 and self._due(f"AUDIT-{today.isoformat()}"):
            self._execute("AUDIT", today, self.run_audit)
            done.append("AUDIT")
        day = self.cal.status(today)
        if not day.trading:
            if self._standby_noted != today:
                self._standby_noted = today
                level = "CRITICAL" if "missing" in day.reason else "INFO"
                self.alerts.incident(level, "STANDBY", f"{today}: {day.reason}")
            return done + ["standby"]
        sch = self.p["schedule"]
        for kind, fn in (("PLAN", self.run_plan), ("EXECUTE", self.run_execute), ("CLOSE", self.run_close)):
            run_id = f"{kind}-{today.isoformat()}"
            if in_window(now, sch[kind.lower()]) and self._due(run_id):
                if kind == "EXECUTE" and not self._plan_done(today):
                    continue
                self._execute(kind, today, fn)
                done.append(kind)
        if in_window(now, sch["monitor"]) and (self._last_monitor is None or
                                               (now - self._last_monitor).total_seconds() >= sch["monitor_interval_sec"]):
            self._last_monitor = now
            self.run_monitor(today)
            done.append("MONITOR")
        return done

    def _plan_done(self, today) -> bool:
        r = self._run_row(f"PLAN-{today.isoformat()}")
        return bool(r and r["status"] == "DONE")

    # ------------------------------------------------------------ shared --
    def _preflight(self, run_id, kind, today) -> dict:
        """Step 0d + 1a + 1b. Returns ctx with `stop` (str|None)."""
        ctx = {"run_id": run_id, "kind": kind, "trade_date": today.isoformat(), "mode": self.s.mode,
               "shadow": not self.orders_enabled, "flags": [], "stop": None}
        problems = self.state.check()
        if problems:
            ctx["stop"] = "STOPPED: MACHINE STATE check failed"
            for p in problems:
                self.alerts.incident("CRITICAL", "STATE_CHECK", p, run_id=run_id)
            ctx["flags"] += problems
        ctl = self.state.control()
        ctx["strategy_state"] = ctl["strategy_state"]
        if not ctl["valid"]:
            ctx["flags"].append(f"CONTROL state {ctl['raw']!r} is not ACTIVE/CAUTION/PAUSED/KILL -> treated as PAUSED")
        ok, why = self.b.session_ok()
        ctx["session_ok"] = ok
        if not ok:
            ctx["stop"] = ctx["stop"] or "LOGIN NEEDED — no orders today until the owner logs in"
            self.alerts.incident("CRITICAL", "LOGIN_NEEDED", f"{kind}: Kite session not active through OpenAlgo ({why})",
                                 run_id=run_id)
        ctx["state"] = self.state.latest() if not problems else {}
        return ctx

    def _report(self, ctx: dict) -> dict:
        headline, text = reporter.build(ctx)
        if self.claude is not None and ctx["kind"] in ("PLAN", "CLOSE"):
            from .llm import checked_summary
            summary, status = checked_summary(self.claude, text)
            ctx["summary_status"] = status
            if summary:
                text = f"SUMMARY (Claude, numbers checked against the report below):\n{summary}\n\n{text}"
        reporter.save(self.db, ctx["run_id"], headline, text, self.clock.now())
        if ctx["kind"] in ("PLAN", "EXECUTE", "CLOSE") or ctx.get("stop"):
            self.alerts.notify(f"<b>{ctx['run_id']}</b>: {headline}\n<pre>{_html(text[:3500])}</pre>")
        ctx["report"] = text
        ctx["headline"] = headline
        return ctx

    def _universe(self, wl) -> list[dict]:
        items = {}
        for isin, it in (wl or {}).get("items", {}).items():
            items[isin] = {"isin": isin, "symbol": it["symbol"]}
        for p in self.db.q("SELECT isin, symbol FROM positions WHERE status != 'CLOSED'"):
            items[p["isin"]] = {"isin": p["isin"], "symbol": p["symbol"]}
        return sorted(items.values(), key=lambda x: x["symbol"])

    def _ticks(self, universe) -> dict:
        out = {}
        for it in universe:
            try:
                out[it["symbol"]] = self.b.instrument(it["symbol"])["tick_size"]
            except BrokerError:
                out[it["symbol"]] = 0.05
        return out

    def _orders_today(self, today) -> list[dict]:
        return [dict(r) for r in self.db.q(
            "SELECT isin, side, rule, qty*limit_price AS value FROM orders WHERE trade_date=? AND status NOT IN "
            "('NOT_SENT')", today.isoformat())]

    def _open_order_isins(self) -> set:
        rows = self.db.q("SELECT isin FROM orders WHERE status IN ('INTENT','PLACED','OPEN','UNKNOWN')")
        return {r["isin"] for r in rows}

    def _inputs(self, run_kind, run_id, today, ctx) -> tuple:
        """Gather everything A6/A7 need. Returns (EngineInput, ref, wl, recon, universe)."""
        st = ctx["state"]
        ref = load_reference(self.s.refdata_dir, today)
        ctx["reference"] = {"ok": ref.ok, "reason": ref.reason, "failed": ref.failed, "eod_date": ref.eod_date}
        plan_start = at(today, hm(self.p["schedule"]["plan"][0]))
        wl = self.intake.latest(effective_before=plan_start)
        extra = []
        if wl:
            age = self.intake.age_days(wl, today)
            counts = {s: sum(1 for i in wl["items"].values() if i["status"] == s) for s in ("ACTIVE", "FREEZE", "EXIT")}
            ctx["watchlist"] = {"version": wl["version"], "as_of": wl["as_of"], "age_days": age, "counts": counts,
                                "stale": age > self.p["watchlist"]["max_age_days"]}
            if ctx["watchlist"]["stale"]:
                ctx["flags"].append(f"watchlist v{wl['version']} is {age} days old (> "
                                    f"{self.p['watchlist']['max_age_days']}): no new buys (E1)")
        recon = self.recon.run(today, ref if ref.master else None, st["strategy_cash"], st.get("last_close_date"), run_id)
        ctx["recon"] = recon.as_dict()
        if recon.missed_days >= self.p["schedule"]["missed_days_pause"] and ctx["strategy_state"] not in ("PAUSED", "KILL"):
            self.state.set_control("PAUSED", f"auto: {recon.missed_days} trading days without CLOSE (G6)", by=run_id)
            ctx["strategy_state"] = "PAUSED"
            self.alerts.incident("CRITICAL", "AUTO_PAUSED", f"{recon.missed_days} trading days missed -> PAUSED (G6)",
                                 run_id=run_id)
        if recon.unknown_holdings:
            extra.append("unknown holdings in the account (Step 1g): owner must classify them")
        if self.db.get_meta("ledger_write_failed_on") == self.cal.prev_trading_day(today).isoformat():
            extra.append("previous CLOSE had a ledger write failure: reconcile-only (Step 7d)")
        universe = self._universe(wl)
        snap = self.md.snapshot(universe, ref if ref.master else None, run_kind, today)
        ctx["market"] = snap
        ticks = self._ticks(universe)
        positions = self.books.engine_positions(self.cal, today)
        reconcile_only = recon.reconcile_only or any("reconcile-only" in x for x in extra)
        broker_cash = (recon.cash or {}).get("broker_available") or 0.0
        inp = engine.EngineInput(
            run=run_kind, today=today, params=self.p, strategy_state=ctx["strategy_state"], state=st,
            positions=positions, watchlist=wl, market=snap, reference=ref, calendar=self.cal,
            broker_cash=broker_cash, open_order_isins=self._open_order_isins(), orders_today=self._orders_today(today),
            ticks=ticks, reconcile_only=reconcile_only, cash_ok=bool((recon.cash or {}).get("ok", False)),
            extra_blocks=[x for x in extra if "reconcile-only" not in x])
        return inp, ref, wl, recon, universe

    # -------------------------------------------------------------- PLAN --
    def run_plan(self, run_id: str, today: date) -> dict:
        ctx = self._preflight(run_id, "PLAN", today)
        if ctx["stop"]:
            ctx["headline"] = ctx["stop"]
            return self._report(ctx)
        if self.s.mode == "PAPER" and self.orders_enabled:
            try:
                am = self.b.analyzer_mode()
            except BrokerError as e:
                am = None
                ctx["flags"].append(f"analyzer status unavailable: {e}")
            if am is not True:
                ctx["flags"].append("MODE=PAPER but OpenAlgo is not in Analyzer mode: EXECUTE will refuse to place orders")
                self.alerts.incident("WARN", "PAPER_INTERLOCK", ctx["flags"][-1], run_id=run_id)
        inp, ref, wl, recon, _ = self._inputs("PLAN", run_id, today, ctx)
        if not ref.ok:
            self.alerts.incident("WARN", "REFDATA_MISSING", f"{today}: {ref.reason} -> no new buys or top-ups today "
                                 "(Step 2d)", run_id=run_id)
        plan = engine.evaluate(inp)
        ctx["plan"] = plan
        now = iso(self.clock.now())
        with self.db.tx():
            self.db.save_snapshot(run_id, "market", ctx["market"], now)
            self.db.save_snapshot(run_id, "recon", ctx["recon"], now)
            self.db.save_snapshot(run_id, "reference_meta", ctx["reference"], now)
            self.db.save_snapshot(run_id, "watchlist", {"version": wl["version"] if wl else None}, now)
            self.db.save_snapshot(run_id, "plan", plan, now)
        _, ctx["positions"] = self.books.positions_value({})
        self._plan_ctx(ctx, plan)
        ctx["ledger_status"] = "snapshots + plan saved"
        return self._report(ctx)

    def _plan_ctx(self, ctx, plan):
        ctx["actions"] = [("PROPOSED " if ctx["kind"] == "PLAN" else "") + engine.line(x) for x in plan["proposals"]]
        ctx["blocked"] = ([f"GLOBAL: {g}" for g in plan["global_blocks"]]
                          + [f"{b['symbol'] or '-'}: {b['rule']} {b['reason']}" for b in plan["blocked"]]
                          + [f"{d['symbol']}: deferred {d['rule']} - {d['deferred']}" for d in plan["deferred"]])
        n = len(plan["proposals"])
        if ctx["strategy_state"] in ("PAUSED", "KILL"):
            ctx["headline"] = f"{ctx['strategy_state']}. Report only."
        elif ctx["kind"] == "PLAN":
            ctx["headline"] = f"{n} order(s) planned." if n else "No action today."
            if n and not self.orders_enabled:
                ctx["headline"] += " (shadow: orders disabled)"

    # ----------------------------------------------------------- EXECUTE --
    def run_execute(self, run_id: str, today: date) -> dict:
        ctx = self._preflight(run_id, "EXECUTE", today)
        if ctx["stop"]:
            ctx["headline"] = ctx["stop"]
            return self._report(ctx)
        if ctx["strategy_state"] == "KILL":
            if self.exe:
                out = self.exe.cancel_all_open(today, run_id)
                ctx["flags"].append(f"KILL: cancelled {sum(1 for o in out if o['cancelled'])} open order(s)")
            ctx["headline"] = "KILL. Open strategy orders cancelled; nothing placed."
            return self._report(ctx)
        plan_run = f"PLAN-{today.isoformat()}"
        planned = self.db.snapshot(plan_run, "plan") or {"proposals": []}
        planned_keys = {(x["isin"], x["side"]) for x in planned["proposals"]}
        inp, ref, wl, recon, _ = self._inputs("EXECUTE", run_id, today, ctx)
        rebuilt = engine.evaluate(inp)
        keep = [x for x in rebuilt["proposals"] if (x["isin"], x["side"]) in planned_keys]
        dropped = [x for x in rebuilt["proposals"] if (x["isin"], x["side"]) not in planned_keys]
        for x in dropped:
            rebuilt["blocked"].append({"isin": x["isin"], "symbol": x["symbol"], "rule": x["rule"],
                                       "reason": "not in today's PLAN - never placed (Step 5a)", "numbers": {}})
        for k in planned_keys - {(x["isin"], x["side"]) for x in rebuilt["proposals"]}:
            sym = next((x["symbol"] for x in planned["proposals"] if (x["isin"], x["side"]) == k), k[0])
            rebuilt["blocked"].append({"isin": k[0], "symbol": sym, "rule": "STEP5A",
                                       "reason": "planned at 08:30 but fails the re-check on live data", "numbers": {}})
        positions = {p["isin"]: p for p in inp.positions}
        try:
            decisions = risk.review(keep, params=self.p, run="EXECUTE", strategy_state=ctx["strategy_state"],
                                    state=ctx["state"], positions=positions, market=ctx["market"], reference=ref,
                                    broker_cash=inp.broker_cash, orders_today=inp.orders_today, ticks=inp.ticks,
                                    reconcile_only=inp.reconcile_only)
        except Exception as e:  # noqa: BLE001 - G7: a crash drops everything
            self.alerts.incident("CRITICAL", "RISK_CRASH", f"risk gatekeeper crashed: {e} - all orders dropped",
                                 run_id=run_id)
            decisions = [{"proposal_id": x["id"], "decision": "DROP", "reason": f"risk crash: {e}"} for x in keep]
        by_id = {d["proposal_id"]: d for d in decisions}
        approved = [x for x in keep if by_id.get(x["id"], {}).get("decision") == "APPROVE"]
        for x in keep:
            d = by_id.get(x["id"])
            if d and d["decision"] == "DROP":
                rebuilt["blocked"].append({"isin": x["isin"], "symbol": x["symbol"], "rule": "G7",
                                           "reason": f"risk gatekeeper dropped: {d['reason']}", "numbers": {}})
                self.alerts.incident("WARN", "RISK_DROP", f"{x['symbol']} {x['side']}: {d['reason']}", isin=x["isin"],
                                     run_id=run_id)
        results = []
        if approved and self.orders_enabled:
            results = self.exe.place(approved, run_id, today)
        ctx["plan"] = rebuilt
        rebuilt["proposals"] = approved
        self._plan_ctx(ctx, rebuilt)
        ctx["actions"] = []
        for x in approved:
            r = next((r for r in results if r["proposal_id"] == x["id"]), None)
            status = r["status"] if r else "SHADOW (orders disabled)"
            msg = f" | broker: {r.get('broker_message_verbatim') or r.get('message')}" if r else ""
            ctx["actions"].append(f"{status}: {engine.line(x)}{msg}")
        placed = sum(1 for r in results if r["status"] == "PLACED")
        ctx["headline"] = (f"{placed} order(s) placed." if placed else
                           f"{len(approved)} order(s) approved (shadow, not sent)." if approved and not self.orders_enabled
                           else "No orders placed." if approved else "No action today.")
        if ctx["strategy_state"] in ("PAUSED",):
            ctx["headline"] = "PAUSED. Report only."
        now = iso(self.clock.now())
        with self.db.tx():
            self.db.save_snapshot(run_id, "market", ctx["market"], now)
            self.db.save_snapshot(run_id, "plan", rebuilt, now)
            self.db.save_snapshot(run_id, "risk", decisions, now)
            self.db.save_snapshot(run_id, "execution", results, now)
        _, ctx["positions"] = self.books.positions_value({})
        ctx["orders"] = results
        ctx["ledger_status"] = "orders + snapshots saved"
        return self._report(ctx)

    # ----------------------------------------------------------- MONITOR --
    def run_monitor(self, today: date) -> dict:
        """Order status sync for the strategy's own orders, unknown-order resolution, KILL cancels. Never raises."""
        out = {"synced": 0, "open": 0, "resolved": 0, "cancelled": 0}
        try:
            if self.exe:
                out["resolved"] = self.exe.resolve_unknown(today)
            rows = self.db.q("SELECT intent_id, broker_order_id, status FROM orders WHERE trade_date=? AND "
                             "broker_order_id IS NOT NULL AND status IN ('PLACED','OPEN','UNKNOWN')", today.isoformat())
            book = {o["order_id"]: o for o in self.b.orderbook()} if rows else {}
        except BrokerError as e:
            self.alerts.incident("WARN", "MONITOR_BROKER", f"order book unavailable: {e}")
            return out
        for r in rows:
            o = book.get(r["broker_order_id"])
            if o and o["status"] != r["status"]:
                self.db.x("UPDATE orders SET status=?, updated_at=? WHERE intent_id=?", o["status"],
                          iso(self.clock.now()), r["intent_id"])
                out["synced"] += 1
                if o["status"] == "REJECTED":
                    self.alerts.incident("WARN", "ORDER_REJECTED_LATER", f"{r['broker_order_id']} rejected by the exchange")
            if o and o["status"] == "OPEN":
                out["open"] += 1
        if self.state.control()["strategy_state"] == "KILL" and out["open"]:
            if self.exe:
                res = self.exe.cancel_all_open(today, f"MONITOR-{today}")
                out["cancelled"] = sum(1 for x in res if x["cancelled"])
                self.alerts.incident("CRITICAL", "KILL_CANCELLED", f"KILL: {out['cancelled']} of {len(res)} open "
                                     "order(s) cancelled")
            else:
                self.alerts.incident("CRITICAL", "KILL_OPEN_ORDERS", f"KILL is set and {out['open']} strategy order(s) "
                                     "are open, but execution is not enabled: cancel them in OpenAlgo now")
        return out

    # ------------------------------------------------------------- CLOSE --
    def run_close(self, run_id: str, today: date) -> dict:
        ctx = self._preflight(run_id, "CLOSE", today)
        if ctx["stop"]:
            ctx["headline"] = ctx["stop"] + " - CLOSE not booked (tomorrow runs reconcile-only, G6)"
            ctx["_status"] = "FAILED"
            return self._report(ctx)
        st = ctx["state"]
        if self.exe:
            try:
                self.exe.resolve_unknown(today)
            except BrokerError as e:
                ctx["flags"].append(f"unknown-order resolution failed: {e}")
        unresolved = self.db.q("SELECT symbol FROM orders WHERE trade_date=? AND status='UNKNOWN' AND "
                               "broker_order_id IS NULL", today.isoformat())
        if unresolved:
            ctx["flags"].append(f"orders with unknown outcome (reply lost): {[r['symbol'] for r in unresolved]}")
        tb = self.b.tradebook()
        fills = self.books.book_fills(tb, today, run_id)
        self.db.x("UPDATE orders SET status=CASE WHEN filled_qty>=qty THEN 'COMPLETE' WHEN filled_qty>0 THEN "
                  "'PARTIAL_EXPIRED' ELSE 'EXPIRED' END WHERE trade_date=? AND status IN ('PLACED','OPEN')",
                  today.isoformat())
        funds = self.b.funds()
        ref = load_reference(self.s.refdata_dir, today)
        ca = self.books.record_corporate_actions(ref if ref.master else None, today, run_id)
        ctx["flags"] += ca["events"]
        held = [dict(r) for r in self.db.q("SELECT isin, symbol FROM positions WHERE status != 'CLOSED'")]
        closes, unofficial = {}, []
        for p in held:
            try:
                cs = self.md.candles(p["symbol"], today)
            except BrokerError as e:
                ctx["flags"].append(f"{p['symbol']}: close unavailable ({e})")
                continue
            if cs and cs[-1]["date"] == today.isoformat():
                closes[p["isin"]] = cs[-1]["close"]
            else:
                unofficial.append(p["symbol"])
        if unofficial:
            ctx["flags"].append(f"no daily candle for today yet: {unofficial} (valued at average cost)")
        ctx["flags"] += [f"R8 watch: {h}" for h in self.books.update_stop_counters(closes)]
        res = self.books.close_day(st, self.books.ca_adjusted_closes(closes), funds["available_cash"], fills, today,
                                   run_id, dividends=ca["dividends"])
        new = res["state"]
        ctl = self.state.control()
        dd, dcfg = new["drawdown_pct"], self.p["drawdown"]
        new_state = ctl["strategy_state"]
        if new["units_outstanding"] > 0:
            if dd >= dcfg["pause"] and new_state in ("ACTIVE", "CAUTION"):
                new_state = "PAUSED"
            elif dd >= dcfg["caution"] and new_state == "ACTIVE":
                new_state = "CAUTION"
        if new_state != ctl["strategy_state"]:
            self.state.set_control(new_state, f"auto G2: drawdown {100 * dd:.2f}% at CLOSE {today}", by=run_id)
            self.alerts.incident("CRITICAL", f"DRAWDOWN_{new_state}", f"drawdown {100 * dd:.2f}% -> {new_state}. Only the "
                                 "owner can return the state to ACTIVE.", run_id=run_id)
        new["strategy_state_seen"], new["mode_seen"] = new_state, self.s.mode
        new["frozen_isins"] = [r["isin"] for r in self.db.q("SELECT isin FROM positions WHERE status LIKE 'FROZEN%'")]
        if res["peak_initialised"]:
            ctx["flags"].append("peak NAV initialised at today's CLOSE (Step 1c)")
        try:
            written = self.state.write(new, run_id)
            ctx["ledger_status"] = f"MACHINE STATE seq {written['state_seq']} written and read back"
            ctx["state"] = written
        except Exception as e:  # noqa: BLE001 - Step 7d
            ctx["ledger_write_failed"] = f"MACHINE STATE: {e}"
            ctx["ledger_status"] = "FAILED"
            self.db.set_meta("ledger_write_failed_on", today.isoformat())
            self.alerts.incident("CRITICAL", "LEDGER_WRITE_FAILED", str(e), run_id=run_id)
            ctx["state"] = new
        ctx["strategy_state"] = new_state
        ctx["positions"] = res["positions"]
        ctx["recon"] = {"cash": {"broker_available": funds["available_cash"]}}
        ctx["fills"] = fills
        if res["applied_flows"]:
            ctx["flags"] += [f"capital {f['kind']} ₹{f['amount']:,.2f} applied at NAV {f['nav']:.4f} "
                             f"({f['units']:+.4f} units)" for f in res["applied_flows"]]
        ctx["actions"] = [f"{o['side']} {o['symbol']} filled {o['filled_qty']}/{o['qty']} @ "
                          f"{o['avg_price'] or 0:.2f} ({o['rule']}, {o['status']})"
                          for o in self.db.q("SELECT * FROM orders WHERE trade_date=?", today.isoformat())]
        ctx["shadow"] = not self.orders_enabled and not ctx["actions"]
        ctx["headline"] = (f"{fills['booked']} fill(s) booked." if fills["booked"] else "No action today.")
        self.db.save_snapshot(run_id, "close", {"closes": closes, "fills": fills, "flows": res["applied_flows"],
                                                "dividends": ca["dividends"]}, iso(self.clock.now()))
        return self._report(ctx)

    # ------------------------------------------------------------- AUDIT --
    def run_audit(self, run_id: str, today: date) -> dict:
        from .llm import weekly_audit
        since = iso(at(today - timedelta(days=7), hm("00:00")))
        text, status = weekly_audit(self.claude, self.db, since)
        if text and text.strip() != "NO FINDINGS":
            self.alerts.incident("WARN", "AUDIT_FINDINGS", text[:3000], run_id=run_id)
        reporter.save(self.db, run_id, f"weekly audit: {status}", text or status, self.clock.now())
        return {"headline": f"audit {status}", "_status": "DONE" if status == "ok" else "SKIPPED"}


def _html(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def describe() -> str:
    return f"agent_trader orchestrator ({RULEBOOK_VERSION})"


__all__ = ["Orchestrator", "describe", "Reference"]
