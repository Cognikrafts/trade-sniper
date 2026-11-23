"""Owner controls:  python -m agent_trader.cli <command>

  init                         create DB, CONTROL=PAUSED, genesis MACHINE STATE
  status                       state, control, last runs, watchlist, open incidents
  pause "reason" | resume --yes | kill --yes        CONTROL (Step 1a)
  watchlist [--poll] [--submit FILE]                show the active list / ingest now / submit a local file
  deposit AMOUNT [--note] | withdraw AMOUNT          CAPITAL REGISTER row (applied at the next CLOSE)
  run PLAN|CLOSE [--date YYYY-MM-DD]                 run one job now (ignores the time window)
  rerun RUN_ID                                       clear a FAILED/SKIPPED/DONE run so it can run again
  report [RUN_ID]                                    print a report (default: latest)
  incidents [--limit N]
  positions
  owner-edit "note"                                  record an OWNER_EDIT (G13) after editing MACHINE STATE
  confirm-position ISIN QTY "note"                   accept the broker quantity for a FROZEN_UNEXPLAINED ISIN
  export DIR                                         all tables to CSV
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from datetime import date

from .app import build
from .clock import iso


def _confirm(a, what):
    if not a.yes:
        raise SystemExit(f"{what}: add --yes to confirm")


def main(argv=None, app=None) -> int:
    ap = argparse.ArgumentParser(prog="agent_trader")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    sub.add_parser("status")
    p = sub.add_parser("pause")
    p.add_argument("reason")
    for name in ("resume", "kill"):
        x = sub.add_parser(name)
        x.add_argument("--yes", action="store_true")
        x.add_argument("--note", default="")
    w = sub.add_parser("watchlist")
    w.add_argument("--poll", action="store_true")
    w.add_argument("--submit")
    for name in ("deposit", "withdraw"):
        x = sub.add_parser(name)
        x.add_argument("amount", type=float)
        x.add_argument("--note", default="")
    r = sub.add_parser("run")
    r.add_argument("kind", choices=["PLAN", "CLOSE"])
    r.add_argument("--date")
    rr = sub.add_parser("rerun")
    rr.add_argument("run_id")
    rp = sub.add_parser("report")
    rp.add_argument("run_id", nargs="?")
    i = sub.add_parser("incidents")
    i.add_argument("--limit", type=int, default=30)
    sub.add_parser("positions")
    oe = sub.add_parser("owner-edit")
    oe.add_argument("note")
    cp = sub.add_parser("confirm-position")
    cp.add_argument("isin")
    cp.add_argument("qty", type=int)
    cp.add_argument("note")
    ex = sub.add_parser("export")
    ex.add_argument("dir")
    a = ap.parse_args(argv)
    app = app or build()
    db, st, now = app.db, app.state, app.clock.now()

    if a.cmd == "init":
        st.init()
        print(f"ready: {app.settings.db_path} (CONTROL={st.control()['strategy_state']})")
    elif a.cmd == "status":
        m, c = st.latest(), st.control()
        wl = app.intake.latest()
        print(json.dumps({
            "control": c, "mode": app.settings.mode, "state_seq": m["state_seq"], "nav_per_unit": m["nav_per_unit_eod"],
            "peak": m["peak_nav_per_unit"], "drawdown_pct": m["drawdown_pct"], "strategy_cash": m["strategy_cash"],
            "units": m["units_outstanding"], "last_close_date": m.get("last_close_date"),
            "state_check": st.check() or "ok",
            "watchlist": None if not wl else {"version": wl["version"], "as_of": wl["as_of"], "items": len(wl["items"])},
            "last_runs": [dict(r) for r in db.q("SELECT run_id, status, finished_at FROM runs ORDER BY started_at DESC "
                                                "LIMIT 6")],
        }, indent=2, default=str))
    elif a.cmd == "pause":
        st.set_control("PAUSED", a.reason)
        app.alerts.incident("WARN", "OWNER_PAUSE", a.reason)
        print("PAUSED")
    elif a.cmd in ("resume", "kill"):
        _confirm(a, a.cmd)
        new = "ACTIVE" if a.cmd == "resume" else "KILL"
        st.set_control(new, a.note or f"owner {a.cmd}")
        app.alerts.incident("CRITICAL" if new == "KILL" else "WARN", f"OWNER_{a.cmd.upper()}", a.note or new)
        print(new)
    elif a.cmd == "watchlist":
        if a.submit:
            with open(a.submit, "rb") as fh:
                data = fh.read()
            name = os.path.basename(a.submit)
            app.intake.src.write(f"inbox/{name}", data)
            print(json.dumps(app.intake.ingest(f"inbox/{name}"), indent=2))
        elif a.poll:
            print(json.dumps(app.intake.poll(), indent=2))
        else:
            wl = app.intake.latest()
            if not wl:
                print("no accepted watchlist")
            else:
                print(f"v{wl['version']} as of {wl['as_of']} ({wl['source']})")
                for it in sorted(wl["items"].values(), key=lambda x: -x["score"]):
                    print(f"  {it['symbol']:<12} {it['isin']} {it['status']:<6} score {it['score']:.2f} "
                          f"{it['sector']}/{it['theme']}")
    elif a.cmd in ("deposit", "withdraw"):
        if a.amount <= 0:
            raise SystemExit("amount must be positive")
        db.x("INSERT INTO capital_flows(requested_date,kind,amount,status,note) VALUES(?,?,?,'PENDING',?)",
             now.date().isoformat(), "DEPOSIT" if a.cmd == "deposit" else "WITHDRAWAL", a.amount, a.note)
        print(f"{a.cmd} ₹{a.amount:,.2f} recorded as PENDING (applied at the next CLOSE run)")
    elif a.cmd == "run":
        d = date.fromisoformat(a.date) if a.date else now.date()
        fn = app.orchestrator.run_plan if a.kind == "PLAN" else app.orchestrator.run_close
        out = app.orchestrator._execute(a.kind, d, fn)
        print(out.get("report") or json.dumps(out, default=str, indent=2))
    elif a.cmd == "rerun":
        n = db.x("DELETE FROM runs WHERE run_id=? AND status != 'RUNNING'", a.run_id).rowcount
        print(f"cleared {a.run_id}" if n else f"{a.run_id} not found or still RUNNING")
    elif a.cmd == "report":
        r = db.one("SELECT * FROM reports WHERE run_id=?", a.run_id) if a.run_id else \
            db.one("SELECT * FROM reports ORDER BY created_at DESC LIMIT 1")
        print(r["body"] if r else "no report")
    elif a.cmd == "incidents":
        for r in db.q("SELECT * FROM incidents ORDER BY id DESC LIMIT ?", a.limit):
            print(f"{r['ts']} {r['level']:<8} {r['code']:<22} {r['isin'] or '':<12} {r['message']}")
    elif a.cmd == "positions":
        for r in db.q("SELECT * FROM positions WHERE status != 'CLOSED' ORDER BY symbol"):
            print(f"{r['symbol']:<12} {r['isin']} avg {r['avg_cost']:.2f} first {r['first_entry_date']} "
                  f"@ {r['first_entry_price']} topups {r['topups_used']} {r['status']}")
    elif a.cmd == "owner-edit":
        app.alerts.incident("WARN", "OWNER_EDIT", a.note, dedupe=False)
        print("OWNER_EDIT recorded")
    elif a.cmd == "confirm-position":
        pos = db.one("SELECT * FROM positions WHERE isin=?", a.isin)
        if not pos or pos["status"] not in ("FROZEN_UNEXPLAINED", "FROZEN_CA"):
            raise SystemExit("ISIN is not frozen")
        held = db.one("SELECT COALESCE(SUM(qty),0) q FROM lots WHERE isin=?", a.isin)["q"]
        diff = a.qty - held
        with db.tx():
            if diff:
                db.x("INSERT INTO lots(isin,buy_date,qty,price,order_id) VALUES(?,?,?,?,?)", a.isin,
                     now.date().isoformat(), diff, 0.0 if diff > 0 else pos["avg_cost"], "OWNER_CONFIRM")
            db.x("UPDATE positions SET status='ACTIVE', updated_at=? WHERE isin=?", iso(now), a.isin)
            app.alerts.incident("WARN", "OWNER_CONFIRM", f"{a.isin}: quantity set to {a.qty} ({diff:+d}). {a.note}",
                                isin=a.isin, dedupe=False)
        print(f"{a.isin} confirmed at {a.qty} (lots adjusted by {diff:+d}); status ACTIVE")
    elif a.cmd == "export":
        os.makedirs(a.dir, exist_ok=True)
        for (t,) in db.q("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            rows = db.q(f"SELECT * FROM {t}")
            with open(os.path.join(a.dir, f"{t}.csv"), "w", newline="", encoding="utf-8") as fh:
                w_ = csv.writer(fh)
                if rows:
                    w_.writerow(rows[0].keys())
                    w_.writerows([tuple(r) for r in rows])
        print(f"exported to {a.dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
