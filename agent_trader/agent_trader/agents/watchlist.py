"""A12 interface - watchlist intake (docs/WATCHLIST_SPEC.md, RULEBOOK-IN v1.0 E1/R1/R9/P28).

Flow: list inbox/ -> for each new file: parse + validate -> REJECTED (previous list stays) or
ACCEPTED as version N (append-only, with diff) -> move file to accepted/YYYY/ or rejected/
(+ .errors.txt) -> alert. A version becomes effective at the next PLAN run (never mid-day).

Structural problems reject the whole file; data gaps (blank P/E, unknown results date) are
accepted - the engine fails E3/E4 for that stock. Symbol<->ISIN is checked against nse_data's
EQUITY_L when the reference snapshot is available; otherwise the check is recorded as pending
and E1 fails until a complete snapshot confirms it.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import date, datetime

from ..clock import IST, iso

ISIN_RE = re.compile(r"^IN[A-Z0-9]{9}[0-9]$")
CODE_RE = re.compile(r"^[A-Z0-9_]{1,32}$")
SYMBOL_RE = re.compile(r"^[A-Z0-9&\-_.]{1,20}$")
NAME_RE = re.compile(r"^watchlist_(\d{4}-\d{2}-\d{2})(?:[_-][A-Za-z0-9_-]*)?\.csv$", re.I)
REQUIRED = ("symbol", "isin", "sector", "theme", "status", "score")
OPTIONAL = ("pe", "pe_basis", "pe_5y_median", "pe_data_date", "next_results_date", "last_results_date", "note")
STATUSES = ("ACTIVE", "FREEZE", "EXIT")
ITEM_FIELDS = ("symbol", "sector", "theme", "status", "score", "pe", "pe_basis", "pe_5y_median", "pe_data_date",
               "next_results_date", "last_results_date", "note")


@dataclass
class Parsed:
    items: dict[str, dict] = field(default_factory=dict)       # isin -> item
    errors: list[str] = field(default_factory=list)            # -> REJECTED
    warnings: list[str] = field(default_factory=list)          # accepted, reported


def _num(v: str, what: str, line: int, errors: list, required=False):
    v = (v or "").strip()
    if not v:
        if required:
            errors.append(f"line {line}: {what} is required")
        return None
    try:
        x = float(v)
    except ValueError:
        errors.append(f"line {line}: {what} '{v}' is not a number")
        return None
    if x != x or x in (float("inf"), float("-inf")):
        errors.append(f"line {line}: {what} '{v}' is not a finite number")
        return None
    return x


def _date(v: str, what: str, line: int, errors: list):
    v = (v or "").strip()
    if not v:
        return None
    try:
        return date.fromisoformat(v).isoformat()
    except ValueError:
        errors.append(f"line {line}: {what} '{v}' is not YYYY-MM-DD")
        return None


def parse(raw: bytes, max_items: int) -> Parsed:
    out = Parsed()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        out.errors.append("file is not UTF-8")
        return out
    reader = csv.DictReader(io.StringIO(text))
    header = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
    if not header:
        out.errors.append("file is empty")
        return out
    missing = [c for c in REQUIRED if c not in header]
    if missing:
        out.errors.append(f"missing required columns: {missing}")
        return out
    unknown = [h for h in header if h not in REQUIRED + OPTIONAL]
    if unknown:
        out.warnings.append(f"ignored unknown columns: {unknown}")
    if len(set(header)) != len(header):
        out.errors.append("duplicate column names in header")
        return out
    reader.fieldnames = header
    rows = list(reader)
    if not rows:
        out.errors.append("no data rows")
        return out
    if len(rows) > max_items:
        out.errors.append(f"{len(rows)} rows > maximum {max_items}")
    symbols: dict[str, int] = {}
    for i, r in enumerate(rows, start=2):
        r = {k: (v or "").strip() for k, v in r.items() if k}
        if not any(r.values()):
            continue
        e: list[str] = []
        isin, sym = r.get("isin", "").upper(), r.get("symbol", "").upper()
        status, basis = r.get("status", "").upper(), r.get("pe_basis", "").upper() or None
        sector, theme = r.get("sector", "").upper(), r.get("theme", "").upper()
        if not ISIN_RE.match(isin):
            e.append(f"line {i}: bad ISIN '{isin}'")
        elif isin in out.items:
            e.append(f"line {i}: duplicate ISIN {isin}")
        if not SYMBOL_RE.match(sym):
            e.append(f"line {i}: bad symbol '{sym}'")
        elif sym in symbols:
            e.append(f"line {i}: duplicate symbol {sym} (also line {symbols[sym]})")
        for what, v in (("sector", sector), ("theme", theme)):
            if not CODE_RE.match(v):
                e.append(f"line {i}: {what} '{v}' must be an upper-case code A-Z0-9_")
        if status not in STATUSES:
            e.append(f"line {i}: status '{status}' must be one of {'/'.join(STATUSES)}")
        score = _num(r.get("score"), "score", i, e, required=True)
        pe = _num(r.get("pe"), "pe", i, e)
        pe_med = _num(r.get("pe_5y_median"), "pe_5y_median", i, e)
        if basis not in (None, "FWD", "TTM"):
            e.append(f"line {i}: pe_basis '{basis}' must be FWD or TTM")
        pe_date = _date(r.get("pe_data_date"), "pe_data_date", i, e)
        if pe is not None and (basis is None or pe_date is None):
            e.append(f"line {i}: pe given without pe_basis and pe_data_date")
        nrd = _date(r.get("next_results_date"), "next_results_date", i, e)
        lrd = _date(r.get("last_results_date"), "last_results_date", i, e)
        if e:
            out.errors += e
            continue
        symbols[sym] = i
        if pe is None or pe_med is None:
            out.warnings.append(f"{sym}: P/E or 5y median missing -> E3 fails (no buy)")
        out.items[isin] = {"isin": isin, "symbol": sym, "sector": sector, "theme": theme, "status": status,
                           "score": score, "pe": pe, "pe_basis": basis, "pe_5y_median": pe_med,
                           "pe_data_date": pe_date, "next_results_date": nrd, "last_results_date": lrd,
                           "note": r.get("note") or None}
    return out


def check_master(items: dict, master: dict | None) -> tuple[list[str], bool]:
    """Symbol<->ISIN against the instrument master {isin: {symbol, series}}. Returns (errors, checked)."""
    if master is None:
        return [], False
    errs = []
    by_symbol = {v["symbol"]: k for k, v in master.items()}
    for isin, it in items.items():
        m = master.get(isin)
        if m is None:
            other = by_symbol.get(it["symbol"])
            hint = f" (symbol {it['symbol']} has ISIN {other})" if other else ""
            errs.append(f"{it['symbol']}: ISIN {isin} not in the NSE instrument master{hint}")
        elif m["symbol"] != it["symbol"]:
            errs.append(f"{it['symbol']}: ISIN {isin} belongs to symbol {m['symbol']} in the instrument master")
    return errs, True


def diff(prev: dict | None, items: dict) -> dict:
    prev = prev or {}
    return {"added": sorted(items[i]["symbol"] for i in items if i not in prev),
            "removed": sorted(prev[i]["symbol"] for i in prev if i not in items),
            "status_changed": sorted(f"{items[i]['symbol']}:{prev[i]['status']}->{items[i]['status']}"
                                     for i in items if i in prev and prev[i]["status"] != items[i]["status"])}


# ------------------------------------------------------------------ sources --
class DirSource:
    """Local folder with the same layout as the bucket (dev / tests / manual drop)."""

    def __init__(self, root: str):
        self.root = root

    def list_inbox(self) -> list[str]:
        d = os.path.join(self.root, "inbox")
        os.makedirs(d, exist_ok=True)
        return sorted(f"inbox/{n}" for n in os.listdir(d) if os.path.isfile(os.path.join(d, n)))

    def read(self, name: str) -> bytes:
        with open(os.path.join(self.root, name), "rb") as fh:
            return fh.read()

    def write(self, name: str, data: bytes) -> None:
        p = os.path.join(self.root, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(data)

    def move(self, src: str, dst: str) -> None:
        p = os.path.join(self.root, dst)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        shutil.move(os.path.join(self.root, src), p)


class GcsSource:
    def __init__(self, bucket):
        self.b = bucket          # gcp.GcsBucket

    def list_inbox(self) -> list[str]:
        return sorted(o["name"] for o in self.b.list("inbox/") if not o["name"].endswith("/"))

    def read(self, name: str) -> bytes:
        return self.b.read(name)

    def write(self, name: str, data: bytes) -> None:
        self.b.write(name, data)

    def move(self, src: str, dst: str) -> None:
        self.b.move(src, dst)


# ------------------------------------------------------------------- intake --
class WatchlistIntake:
    def __init__(self, db, clock, alerts, params: dict, source, master_loader=None):
        self.db, self.clock, self.alerts, self.p, self.src = db, clock, alerts, params, source
        self.master_loader = master_loader or (lambda: None)

    # ---- queries ----
    def latest(self, effective_before: datetime | None = None) -> dict | None:
        """Latest ACCEPTED version (optionally only those submitted before a moment, e.g. today's PLAN)."""
        sql, args = "SELECT * FROM watchlists WHERE status='ACCEPTED'", []
        if effective_before is not None:
            sql += " AND submitted_at < ?"
            args.append(iso(effective_before))
        w = self.db.one(sql + " ORDER BY version DESC LIMIT 1", *args)
        if not w:
            return None
        items = {r["isin"]: dict(r) for r in self.db.q("SELECT * FROM watchlist_items WHERE version=?", w["version"])}
        return {"version": w["version"], "as_of": w["as_of"], "source": w["source"], "items": items,
                "warnings": json.loads(w["warnings_json"] or "[]")}

    def age_days(self, wl: dict | None, today: date) -> int | None:
        return None if not wl else (today - date.fromisoformat(wl["as_of"])).days

    # ---- intake ----
    def poll(self) -> list[dict]:
        results = []
        try:
            names = self.src.list_inbox()
        except Exception as e:  # noqa: BLE001
            self.alerts.incident("WARN", "WATCHLIST_SOURCE", f"cannot list watchlist inbox: {e}")
            return results
        for name in names:
            try:
                results.append(self.ingest(name))
            except Exception as e:  # noqa: BLE001 - one bad file must not block the others
                self.alerts.incident("WARN", "WATCHLIST_INTAKE_ERROR", f"{name}: {type(e).__name__}: {e}")
        return results

    def ingest(self, name: str) -> dict:
        base = os.path.basename(name)
        now = self.clock.now()
        raw = self.src.read(name)
        sha = hashlib.sha256(raw).hexdigest()
        dup = self.db.one("SELECT version, status FROM watchlists WHERE sha256=?", sha)
        stamp = now.astimezone(IST).strftime("%Y%m%dT%H%M%S")
        if dup:                                     # same bytes again (re-upload / crash before move)
            dest = f"rejected/{stamp}_{base}"
            self.src.move(name, dest)
            self.alerts.incident("INFO", "WATCHLIST_DUPLICATE",
                                 f"{base} is identical to version {dup['version']} ({dup['status']}); ignored",
                                 send=True)
            return {"file": base, "status": "DUPLICATE", "version": dup["version"], "moved_to": dest}

        m = NAME_RE.match(base)
        parsed = parse(raw, self.p["watchlist"]["max_items"])
        as_of = None
        if not m:
            parsed.errors.insert(0, f"file name '{base}' must be watchlist_YYYY-MM-DD.csv")
        else:
            try:
                as_of = date.fromisoformat(m.group(1))
                if as_of > now.date():
                    parsed.errors.insert(0, f"as-of date {as_of} is in the future")
            except ValueError:
                parsed.errors.insert(0, f"file name date '{m.group(1)}' is not a valid date")
        master = None
        try:
            master = self.master_loader()
        except Exception as e:  # noqa: BLE001
            parsed.warnings.append(f"instrument master unavailable ({e})")
        merr, checked = check_master(parsed.items, master)
        parsed.errors += merr
        if not checked:
            parsed.warnings.append("instrument master unavailable: symbol/ISIN check pending (E1 fails until confirmed)")
        status = "REJECTED" if parsed.errors else "ACCEPTED"
        prev = self.latest()
        d = diff(prev["items"] if prev else None, parsed.items) if status == "ACCEPTED" else {}
        if as_of and status == "ACCEPTED":
            age = (now.date() - as_of).days
            if age > self.p["watchlist"]["max_age_days"]:
                parsed.warnings.append(f"as-of {as_of} is {age} days old (> {self.p['watchlist']['max_age_days']}): "
                                       "stale on arrival - no new buys (E1)")
        with self.db.tx():
            cur = self.db.x("INSERT INTO watchlists(as_of,source,sha256,submitted_at,status,errors_json,warnings_json,"
                            "diff_json) VALUES(?,?,?,?,?,?,?,?)", as_of.isoformat() if as_of else None, base, sha,
                            iso(now), status, json.dumps(parsed.errors), json.dumps(parsed.warnings), json.dumps(d))
            version = cur.lastrowid
            if status == "ACCEPTED":
                for it in parsed.items.values():
                    self.db.x(f"INSERT INTO watchlist_items(version,isin,{','.join(ITEM_FIELDS)}) "
                              f"VALUES(?,?,{','.join('?' * len(ITEM_FIELDS))})",
                              version, it["isin"], *[it[f] for f in ITEM_FIELDS])
                self.db.x("UPDATE watchlists SET warnings_json=? WHERE version=?",
                          json.dumps(parsed.warnings + ([] if checked else ["master_pending"])), version)
        if status == "ACCEPTED":
            dest = f"accepted/{now.astimezone(IST):%Y}/{stamp}_{base}"
            self.src.move(name, dest)
            counts = {s: sum(1 for i in parsed.items.values() if i["status"] == s) for s in STATUSES}
            self.alerts.incident(
                "INFO", "WATCHLIST_ACCEPTED",
                f"v{version} {base}: {len(parsed.items)} names {counts}, as of {as_of}. Added {d['added']} "
                f"removed {d['removed']} changed {d['status_changed']}. Effective from the next PLAN run."
                + (f" Warnings: {parsed.warnings[:5]}" if parsed.warnings else ""), send=True)
        else:
            dest = f"rejected/{stamp}_{base}"
            self.src.move(name, dest)
            self.src.write(dest + ".errors.txt", ("\n".join(parsed.errors) + "\n").encode())
            self.alerts.incident("WARN", "WATCHLIST_REJECTED",
                                 f"{base}: {len(parsed.errors)} error(s) - previous list stays in force. "
                                 f"{parsed.errors[:5]}")
        return {"file": base, "status": status, "version": version, "errors": parsed.errors,
                "warnings": parsed.warnings, "diff": d, "moved_to": dest}
