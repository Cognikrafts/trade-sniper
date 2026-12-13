"""External calls: other brokers' recommendations, paper-traded next to the watchlist for comparison.

CSV columns (header row, any order, case-insensitive):
  required  symbol, close, entry, max_buy, sl, t1, t2
  optional  source (default: file name), date, valid_days (default 5), after_t1 (default breakeven), qty
Two ways in:
  1. drop the CSV in gs://<EXTERNAL_CALLS_BUCKET>/inbox/  (checked 08:50 and every 5 min in market hours)
  2. send it to the Telegram bot as a document
Every file needs your approval on Telegram (Approve / Reject buttons) before anything is traded.
Bucket layout: inbox/ -> pending/<id>_<name> while waiting -> processed/<date>/ or rejected/<date>/.
"""
from __future__ import annotations

import csv
import io
import logging
import math
import os
import re
from html import escape

from sqlalchemy.orm import Session

from .config import settings
from .models import ExternalFile, PaperPlan
from .paper import LIVE, MODES, company_names, event, strategy_name
from .timeutil import now_ist

log = logging.getLogger("external")
REQUIRED = ["symbol", "close", "entry", "max_buy", "sl", "t1", "t2"]
MAX_BYTES = 512 * 1024


# ------------------------------------------------------------------ storage (GCS bucket or a local folder)

class LocalStore:
    def __init__(self, root: str):
        self.root = root

    def _p(self, name: str) -> str:
        return os.path.join(self.root, *name.split("/"))

    def list_inbox(self) -> list[str]:
        d = self._p("inbox")
        return sorted(f"inbox/{n}" for n in os.listdir(d) if n.lower().endswith(".csv")) if os.path.isdir(d) else []

    def read(self, name: str) -> bytes:
        with open(self._p(name), "rb") as f:
            return f.read()

    def put(self, name: str, data: bytes):
        os.makedirs(os.path.dirname(self._p(name)), exist_ok=True)
        with open(self._p(name), "wb") as f:
            f.write(data)

    def move(self, src: str, dst: str):
        os.makedirs(os.path.dirname(self._p(dst)), exist_ok=True)
        os.replace(self._p(src), self._p(dst))


class GcsStore:
    def __init__(self, bucket: str):
        from google.cloud import storage  # the VM's service account; no key files
        self.bucket = storage.Client().bucket(bucket)

    def list_inbox(self) -> list[str]:
        return sorted(b.name for b in self.bucket.list_blobs(prefix="inbox/") if b.name.lower().endswith(".csv"))

    def read(self, name: str) -> bytes:
        return self.bucket.blob(name).download_as_bytes()

    def put(self, name: str, data: bytes):
        self.bucket.blob(name).upload_from_string(data, content_type="text/csv")

    def move(self, src: str, dst: str):
        blob = self.bucket.blob(src)
        self.bucket.copy_blob(blob, self.bucket, dst)
        blob.delete()


_store = None


def store():
    global _store
    if _store is None:
        _store = GcsStore(settings.external_calls_bucket) if settings.external_calls_bucket \
            else LocalStore(settings.external_calls_dir)
    return _store


# ------------------------------------------------------------------ parsing + checks

def _num(v):
    try:
        f = float(str(v).replace(",", "").strip())
        return None if math.isnan(f) else f
    except (TypeError, ValueError):
        return None


def clean_symbol(s: str) -> str:
    s = (s or "").strip().upper()
    s = re.sub(r"^(NSE|BSE)[:_\-]", "", s)
    return re.sub(r"\.(NS|BO)$", "", s)


def source_from(filename: str) -> str:
    base = os.path.splitext(os.path.basename(filename or "external"))[0]
    base = re.sub(r"^\d+_", "", base)
    return re.sub(r"[^A-Za-z0-9_-]+", "_", base).strip("_")[:40] or "external"


def size_qty(entry: float, sl: float) -> int:
    risk_amt = settings.paper_capital * settings.paper_risk_pct / 100
    cap = settings.paper_capital * settings.paper_max_position_pct / 100
    return max(0, int(min(risk_amt / (entry - sl), cap / entry)))


def parse(content: bytes, filename: str) -> tuple[list[dict], list[str]]:
    """Returns (good rows, errors). Errors name the row number (header = row 1)."""
    if len(content) > MAX_BYTES:
        return [], [f"file too large ({len(content) // 1024} KB, max {MAX_BYTES // 1024} KB)"]
    text = content.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    cols = {(c or "").strip().lower() for c in (reader.fieldnames or [])}
    missing = [c for c in REQUIRED if c not in cols]
    if missing:
        return [], [f"missing column(s): {', '.join(missing)} (need {', '.join(REQUIRED)})"]
    names = company_names()
    good, errors, seen = [], [], set()
    for i, raw in enumerate(reader, start=2):
        r = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items() if k}
        if not any(r.values()):
            continue
        sym = clean_symbol(r.get("symbol"))
        v = {k: _num(r.get(k)) for k in ("close", "entry", "max_buy", "sl", "t1", "t2")}
        why = []
        if not sym:
            why.append("no symbol")
        elif names and sym not in names:
            why.append(f"{sym} is not an NSE equity symbol")
        for k in ("entry", "sl", "t1", "t2"):
            if v[k] is None or v[k] <= 0:
                why.append(f"{k} missing")
        if not why:
            mb = v["max_buy"] or v["entry"]
            if not v["sl"] < v["entry"]:
                why.append("sl must be below entry")
            if not v["entry"] <= mb:
                why.append("max_buy must be >= entry")
            if not v["entry"] < v["t1"] < v["t2"]:
                why.append("need entry < t1 < t2")
        if sym in seen:
            why.append(f"{sym} repeated in the file")
        if why:
            errors.append(f"row {i} {sym or '?'}: {'; '.join(why)}")
            continue
        seen.add(sym)
        after = (r.get("after_t1") or "breakeven").lower()
        qty = int(_num(r.get("qty")) or 0) or size_qty(v["entry"], v["sl"])
        if qty < 1:
            errors.append(f"row {i} {sym}: position size rounds to 0 at this risk")
            continue
        good.append({"symbol": sym, "name": names.get(sym), **v, "max_buy": v["max_buy"] or v["entry"],
                     "source": source_from(r.get("source") or filename), "date": r.get("date") or None,
                     "valid_days": int(_num(r.get("valid_days")) or 5), "qty": qty,
                     "after_t1": after if after in MODES else "breakeven"})
    return good, errors


# ------------------------------------------------------------------ intake

def ingest(db: Session, content: bytes, filename: str, via: str) -> ExternalFile:
    """Check a CSV, store it under pending/ (or rejected/), create AWAITING_APPROVAL plans."""
    today = now_ist().date()
    good, errors = parse(content, filename)
    open_keys = {(p.source, p.symbol) for p in db.query(PaperPlan).filter(
        PaperPlan.kind == "EXT", PaperPlan.status.in_(LIVE + ("AWAITING_APPROVAL",))).all()}
    keep = []
    for g in good:
        if (g["source"], g["symbol"]) in open_keys:
            errors.append(f"{g['symbol']}: {g['source']} already has an open call for it")
        else:
            keep.append(g)
    src = keep[0]["source"] if keep else source_from(filename)
    f = ExternalFile(source=src, filename=os.path.basename(filename or "external.csv")[:200], via=via,
                     received_at=now_ist(), status="AWAITING" if keep else "INVALID", n_valid=len(keep),
                     n_rejected=len(errors), errors=errors,
                     valid_days=max((g["valid_days"] for g in keep), default=5))
    db.add(f)
    db.flush()
    folder = "pending" if keep else f"rejected/{today}"
    f.stored_as = f"{folder}/{f.id}_{f.filename}"
    try:
        store().put(f.stored_as, content)
        if errors and not keep:
            store().put(f.stored_as + ".errors.txt", "\n".join(errors).encode())
    except Exception as e:
        log.warning("could not store %s: %s", f.stored_as, e)
    for g in keep:
        call_date = g["date"] or today.isoformat()
        pid = f"EXT:{g['source']}:{call_date}:{g['symbol']}"[:96]
        if db.get(PaperPlan, pid):
            pid = f"{pid}:{f.id}"[:96]
        db.add(PaperPlan(
            plan_id=pid, kind="EXT", source=g["source"], list="external",
            strategy=strategy_name("EXT", "external", g["source"], g["after_t1"]), run_date=today,
            created_at=now_ist(), external_file_id=f.id, symbol=g["symbol"], name=g["name"],
            exchange=settings.openalgo_exchange, order_type="MARKET", close=g["close"], entry=g["entry"],
            max_buy=g["max_buy"], sl=g["sl"], t1=g["t1"], t2=g["t2"], qty=g["qty"],
            qty_t1=max(1, math.ceil(g["qty"] / 2)) if g["qty"] > 1 else 1, after_t1=g["after_t1"],
            entry_window=g["valid_days"], status="AWAITING_APPROVAL", current_sl=g["sl"],
            context={"call_date": call_date, "file": f.filename}, updated_at=now_ist()))
        event(db, pid, "LOADED", f"external call from {g['source']} ({f.filename}), waiting for approval")
    db.commit()
    return f


def scan_inbox(db: Session) -> list[ExternalFile]:
    out = []
    try:
        names = store().list_inbox()
    except Exception as e:
        log.warning("inbox scan failed: %s", e)
        return out
    for name in names:
        try:
            data = store().read(name)
            f = ingest(db, data, os.path.basename(name), "gcs")
            _drop(name)
            out.append(f)
        except Exception as e:
            log.warning("external file %s failed: %s", name, e)
    return out


def _drop(name: str):
    """The file was copied to pending/ or rejected/ by ingest; remove it from inbox/."""
    s = store()
    if isinstance(s, LocalStore):
        os.remove(s._p(name))
    else:
        s.bucket.blob(name).delete()


def decide(db: Session, file_id: int, approve: bool) -> str:
    f = db.get(ExternalFile, file_id)
    if not f:
        return "That file is unknown."
    if f.status != "AWAITING":
        return f"File #{f.id} ({escape(f.filename)}) is already {f.status.lower()}."
    plans = db.query(PaperPlan).filter(PaperPlan.external_file_id == f.id,
                                       PaperPlan.status == "AWAITING_APPROVAL").all()
    f.status, f.decided_at = ("APPROVED" if approve else "REJECTED"), now_ist()
    for p in plans:
        p.status = "PENDING" if approve else "CANCELLED"
        p.status_reason = None if approve else "rejected by you"
        p.updated_at = now_ist()
        event(db, p.plan_id, "APPROVED" if approve else "CANCELLED",
              "approved on Telegram" if approve else "rejected on Telegram")
    dest = f"{'processed' if approve else 'rejected'}/{now_ist().date()}/{f.id}_{f.filename}"
    try:
        if f.stored_as:
            store().move(f.stored_as, dest)
            f.stored_as = dest
    except Exception as e:
        log.warning("could not move %s: %s", f.stored_as, e)
    db.commit()
    when = f"{f.decided_at:%H:%M}"
    if approve:
        return (f"✅ Approved at {when}: {len(plans)} call(s) from <b>{escape(f.source)}</b> "
                f"will be paper-traded{' from 09:15' if now_ist().time().hour < 9 else ''}.")
    return f"❌ Rejected at {when}: {escape(f.filename)} ({len(plans)} call(s)) will not be traded."


# ------------------------------------------------------------------ Telegram text

def approval_message(db: Session, f: ExternalFile) -> str:
    plans = db.query(PaperPlan).filter(PaperPlan.external_file_id == f.id).order_by(PaperPlan.symbol).all()
    lines = [f"📥 <b>External calls #{f.id}</b> · {escape(f.source)} · {escape(f.filename)} (via {f.via})"]
    if f.status == "INVALID":
        lines.append("No usable rows, nothing to approve.")
    for p in plans:
        name = f" · {escape(p.name)}" if p.name else ""
        lines.append(f"<b>{escape(p.symbol)}</b>{name}\n   buy ≤ {p.max_buy:,.2f} (entry {p.entry:,.2f}) · "
                     f"SL {p.sl:,.2f} · T1 {p.t1:,.2f} · T2 {p.t2:,.2f} · qty {p.qty}")
    if f.errors:
        lines += ["", f"<b>Rejected rows ({len(f.errors)})</b>"] + [f"• {escape(e)}" for e in f.errors[:15]]
    if f.status == "AWAITING":
        lines += ["", f"Approve to paper-trade these (valid {f.valid_days} sessions). "
                      f"Or send /approve {f.id} · /reject {f.id}"]
    return "\n".join(lines)


def buttons(f: ExternalFile) -> dict | None:
    if f.status != "AWAITING":
        return None
    return {"inline_keyboard": [[{"text": "✅ Approve", "callback_data": f"ext:approve:{f.id}"},
                                 {"text": "❌ Reject", "callback_data": f"ext:reject:{f.id}"}]]}


def status_message(db: Session) -> str:
    today = now_ist().date()
    files = db.query(ExternalFile).order_by(ExternalFile.id.desc()).limit(10).all()
    lines = ["<b>External calls</b>",
             "CSV columns: <code>symbol, close, entry, max_buy, sl, t1, t2</code> "
             "(optional: source, date, valid_days, after_t1, qty).",
             "Send the CSV here, or put it in the bucket's <code>inbox/</code>. Each file needs your approval.", ""]
    if not files:
        lines.append("No files yet.")
    for f in files:
        mark = " (today)" if f.received_at.date() == today else ""
        lines.append(f"#{f.id} {escape(f.source)} · {escape(f.filename)} · {f.status.lower()} · "
                     f"{f.n_valid} ok / {f.n_rejected} rejected{mark}")
    return "\n".join(lines)
