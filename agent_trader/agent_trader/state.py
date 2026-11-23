"""CONTROL (owner) and MACHINE STATE (CLOSE run only) - Rulebook Step 1a/1b, G13, G14.

MACHINE STATE is an append-only chain in `machine_state`; the CLOSE run writes state_seq+1 and
records the seq it wrote in meta.last_close_seq. Any other change to the chain (a hand edit)
without an OWNER_EDIT incident newer than the last CLOSE stops trading (G13).
"""
from __future__ import annotations

import json

from . import RULEBOOK_VERSION, SCHEMA_VERSION
from .clock import iso

STATES = ("ACTIVE", "CAUTION", "PAUSED", "KILL")


def genesis_state() -> dict:
    return {
        "schema_version": SCHEMA_VERSION, "rulebook_version": RULEBOOK_VERSION, "state_seq": 0,
        "written_by": "GENESIS", "written_at_ist": None, "strategy_state_seen": "PAUSED", "mode_seen": "PAPER",
        "last_close_date": None, "consecutive_missed_days": 0,
        "units_outstanding": 0.0, "nav_per_unit_eod": 100.0, "peak_nav_per_unit": None, "peak_date": None,
        "drawdown_pct": 0.0, "strategy_cash": 0.0, "total_value_eod": 0.0, "slots_n": 5, "slot_target": 0.0,
        "frozen_isins": [], "manual_holdings_excluded": [],
        "totals": {"net_capital_in": 0.0, "realized_pnl": 0.0, "charges_paid": 0.0,
                   "dividends_received": 0.0, "round_trips": 0},
    }


class StateStore:
    def __init__(self, db, clock):
        self.db, self.clock = db, clock

    def init(self) -> None:
        """Idempotent first-run setup: CONTROL=PAUSED, genesis MACHINE STATE (seq 0)."""
        with self.db.tx():
            if not self.db.one("SELECT 1 FROM control WHERE id=1"):
                self.db.x("INSERT INTO control VALUES(1,'PAUSED','initial setup - set ACTIVE when paper trading starts',"
                          "?, 'init')", iso(self.clock.now()))
            if not self.db.one("SELECT 1 FROM machine_state"):
                st = genesis_state()
                st["written_at_ist"] = iso(self.clock.now())
                self.db.x("INSERT INTO machine_state VALUES(0,'GENESIS',?,?)", st["written_at_ist"], json.dumps(st))
                self.db.set_meta("last_close_seq", 0)

    # ----------------------------------------------------------- CONTROL --
    def control(self) -> dict:
        r = self.db.one("SELECT * FROM control WHERE id=1")
        if not r:
            return {"strategy_state": "PAUSED", "raw": None, "owner_note": "control missing", "valid": False}
        raw = (r["strategy_state"] or "").strip().upper()
        valid = raw in STATES
        return {"strategy_state": raw if valid else "PAUSED", "raw": r["strategy_state"],
                "owner_note": r["owner_note"], "valid": valid}

    def set_control(self, state: str, note: str, by: str = "owner") -> None:
        state = state.strip().upper()
        if state not in STATES:
            raise ValueError(f"state must be one of {STATES}")
        self.db.x("UPDATE control SET strategy_state=?, owner_note=?, updated_at=?, updated_by=? WHERE id=1",
                  state, note, iso(self.clock.now()), by)

    # ----------------------------------------------------- MACHINE STATE --
    def latest(self) -> dict:
        r = self.db.one("SELECT state_seq, state_json FROM machine_state ORDER BY state_seq DESC LIMIT 1")
        if not r:
            raise StateError("no MACHINE STATE (run `agent_trader init`)")
        try:
            st = json.loads(r["state_json"])
        except ValueError as e:
            raise StateError(f"MACHINE STATE cannot be parsed: {e}") from e
        if st.get("state_seq") != r["state_seq"]:
            raise StateError(f"MACHINE STATE seq mismatch: row {r['state_seq']} vs json {st.get('state_seq')}")
        return st

    def check(self) -> list[str]:
        """Step 1b: problems that stop trading (empty list = ok)."""
        try:
            st = self.latest()
        except StateError as e:
            return [str(e)]
        problems = []
        if st.get("rulebook_version") != RULEBOOK_VERSION:
            problems.append(f"G14 rulebook_version {st.get('rulebook_version')!r} != {RULEBOOK_VERSION!r}")
        if st.get("schema_version") != SCHEMA_VERSION:
            problems.append(f"schema_version {st.get('schema_version')!r} != {SCHEMA_VERSION!r}")
        last = self.db.get_meta("last_close_seq")
        if st["state_seq"] != last:
            note = self.db.one("SELECT 1 FROM incidents WHERE code='OWNER_EDIT' AND ts >= "
                               "(SELECT written_at FROM machine_state WHERE state_seq=?)", last)
            if not note:
                problems.append(f"G13 state_seq {st['state_seq']} is not the value the last CLOSE wrote ({last}) "
                                "and no OWNER_EDIT incident explains it")
        return problems

    def write(self, st: dict, run_id: str) -> dict:
        """CLOSE run only: append state_seq+1 (Step 7b)."""
        prev = self.latest()
        st = dict(st, state_seq=prev["state_seq"] + 1, written_by=run_id, written_at_ist=iso(self.clock.now()),
                  rulebook_version=RULEBOOK_VERSION, schema_version=SCHEMA_VERSION)
        with self.db.tx():
            self.db.x("INSERT INTO machine_state VALUES(?,?,?,?)", st["state_seq"], run_id, st["written_at_ist"],
                      json.dumps(st, default=str))
            self.db.set_meta("last_close_seq", st["state_seq"])
        back = self.latest()                      # Step 7d read-back
        if back != json.loads(json.dumps(st, default=str)):
            raise StateError("MACHINE STATE read-back mismatch")
        return st


class StateError(Exception):
    pass
