"""Pure parsers for NSE reference files (no network). Each returns a list of plain dicts.

!! Column / field names below are what NSE publishes at the time of writing. VERIFY them
!! against a downloaded file (archives) or DevTools > Network (www.nseindia.com/api/...).
!! Missing REQUIRED columns raise SchemaDrift, so a format change fails loudly (and the
!! dataset is marked failed -> agent_trader makes no buys), never silently.
"""
from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from datetime import datetime

from ..calendar import RESULTS_RE
from ..schema_guard import SchemaDrift
from ..sources._util import parse_d

_NA = {"", "-", "--", "na", "n/a", "nil", "null", "none"}


# ------------------------------------------------------------------ helpers --
def norm(h) -> str:
    """'Adjusted 52_Week_High ' -> 'adjusted52weekhigh' (case/space/punctuation-insensitive)."""
    return re.sub(r"[^a-z0-9]", "", str(h or "").lower())


def num(v):
    s = str(v if v is not None else "").strip().replace(",", "")
    if s.lower() in _NA:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def text(v) -> str:
    return str(v if v is not None else "").strip()


def iso_d(v):
    s = text(v)
    if s.lower() in _NA:
        return None
    d = parse_d(s)
    if d is None:                                   # NSE also uses two-digit years: 16-Jul-12
        for fmt in ("%d-%b-%y", "%d-%m-%y", "%d/%m/%y"):
            try:
                d = datetime.strptime(s, fmt).date()
                break
            except ValueError:
                continue
    return d.isoformat() if d else None


def decode(raw: bytes | str) -> str:
    """bytes -> text; unzips a single-file .zip (bhavcopy is published zipped)."""
    if isinstance(raw, str):
        return raw
    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            names = [n for n in zf.namelist() if not n.endswith("/")]
            if not names:
                raise SchemaDrift("empty zip archive")
            raw = zf.read(names[0])
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def csv_rows(raw, must: tuple[str, ...], name: str) -> list[dict]:
    """Rows with normalised keys. NSE files may start with disclaimer lines: the header is the
    first line that contains every column in `must` (normalised)."""
    lines = decode(raw).splitlines()
    want = {norm(m) for m in must}
    for i, line in enumerate(lines[:50]):
        cells = {norm(c) for c in next(csv.reader([line]), [])}
        if want <= cells:
            reader = csv.DictReader(lines[i:])
            out = []
            for r in reader:
                row = {norm(k): (v or "").strip() for k, v in r.items() if k is not None}
                if any(row.values()):
                    out.append(row)
            return out
    if lines and lines[0].lstrip().startswith("<"):
        raise SchemaDrift(f"{name}: got an HTML page instead of CSV (bot challenge or moved file)")
    raise SchemaDrift(f"{name}: header with {sorted(want)} not found. First line: {lines[0][:200] if lines else ''!r}")


def col(rows: list[dict], name: str, required: dict, optional: dict | None = None) -> dict:
    """logical field -> normalised column key (first candidate present wins)."""
    keys = set()
    for r in rows[:25]:
        keys.update(r)
    out, missing = {}, []
    for logical, cands in required.items():
        hit = next((norm(c) for c in cands if norm(c) in keys), None)
        if hit is None:
            missing.append(logical)
        out[logical] = hit
    if missing:
        raise SchemaDrift(f"{name}: required columns {missing} not found. Columns now: {sorted(keys)[:40]}")
    for logical, cands in (optional or {}).items():
        out[logical] = next((norm(c) for c in cands if norm(c) in keys), None)
    return out


def get(row: dict, key):
    return row.get(key) if key else None


def load_json(raw):
    try:
        return json.loads(decode(raw))
    except ValueError:
        head = decode(raw)[:200]
        raise SchemaDrift(f"non-JSON response (likely bot challenge): {head!r}") from None


def records_nested(payload, depth: int = 0, group: str = "") -> list[tuple[str, dict]]:
    """All dict records in lists anywhere in the payload (NSE nests lists under data/longterm/...),
    each with the key path it came from (used as the surveillance 'group', e.g. 'longterm')."""
    out: list[tuple[str, dict]] = []
    if depth > 4:
        return out
    if isinstance(payload, list):
        if payload and all(isinstance(x, dict) for x in payload):
            return [(group, x) for x in payload]
        for x in payload:
            out += records_nested(x, depth + 1, group)
    elif isinstance(payload, dict):
        for k, v in payload.items():
            if isinstance(v, (list, dict)):
                g = group if k.lower() in ("data", "rows", "table", "result") else (f"{group}.{k}" if group else k)
                out += records_nested(v, depth + 1, g)
    return out


def json_fields(recs: list[dict], name: str, required: dict, optional: dict | None = None) -> dict:
    keys = set()
    for r in recs[:25]:
        keys.update(r)
    lower = {k.lower(): k for k in keys}
    out, missing = {}, []
    for logical, cands in required.items():
        hit = next((lower[c.lower()] for c in cands if c.lower() in lower), None)
        if hit is None:
            missing.append(logical)
        out[logical] = hit
    if missing:
        raise SchemaDrift(f"{name}: required fields {missing} not found. Keys now: {sorted(keys)[:40]}")
    for logical, cands in (optional or {}).items():
        out[logical] = next((lower[c.lower()] for c in cands if c.lower() in lower), None)
    return out


# ---------------------------------------------------------------- archives --
def parse_bhavcopy(raw, series=("EQ", "BE", "BZ")) -> list[dict]:
    """End-of-day prices. Supports the UDiFF CM bhavcopy (BhavCopy_NSE_CM_0_0_0_<YYYYMMDD>_F_0000.csv,
    since Jul 2024) and the legacy sec_bhavdata_full_<DDMMYYYY>.csv."""
    text_ = decode(raw)
    first = text_.splitlines()[0] if text_ else ""
    udiff = "tckrsymb" in norm(first)
    rows = csv_rows(text_, ("TckrSymb", "ClsPric") if udiff else ("SYMBOL", "SERIES"), "bhavcopy")
    c = col(rows, "bhavcopy",
            required={"symbol": ["TckrSymb", "SYMBOL"], "series": ["SctySrs", "SERIES"],
                      "close": ["ClsPric", "CLOSE_PRICE", "CLOSE"]},
            optional={"isin": ["ISIN"], "open": ["OpnPric", "OPEN_PRICE", "OPEN"],
                      "high": ["HghPric", "HIGH_PRICE", "HIGH"], "low": ["LwPric", "LOW_PRICE", "LOW"],
                      "last": ["LastPric", "LAST_PRICE", "LAST"],
                      "prev_close": ["PrvsClsgPric", "PREV_CLOSE", "PREVCLOSE"],
                      "volume": ["TtlTradgVol", "TTL_TRD_QNTY", "TOTTRDQTY"],
                      "value_rs": ["TtlTrfVal", "TOTTRDVAL"], "value_lacs": ["TURNOVER_LACS"],
                      "date": ["TradDt", "DATE1", "TIMESTAMP"], "instr": ["FinInstrmTp"],
                      "trades": ["TtlNbOfTxsExctd", "NO_OF_TRADES", "TOTALTRADES"]})
    want = {s.upper() for s in series}
    out = []
    for r in rows:
        if c["instr"] and get(r, c["instr"]).upper() not in ("STK", ""):
            continue
        ser = text(get(r, c["series"])).upper()
        if ser not in want:
            continue
        value = num(get(r, c["value_rs"]))
        if value is None and c["value_lacs"]:
            lacs = num(get(r, c["value_lacs"]))
            value = lacs * 1e5 if lacs is not None else None
        out.append({"symbol": text(get(r, c["symbol"])).upper(), "series": ser,
                    "isin": text(get(r, c["isin"])).upper() or None,
                    "date": iso_d(get(r, c["date"])),
                    "open": num(get(r, c["open"])), "high": num(get(r, c["high"])),
                    "low": num(get(r, c["low"])), "close": num(get(r, c["close"])),
                    "last": num(get(r, c["last"])), "prev_close": num(get(r, c["prev_close"])),
                    "volume": num(get(r, c["volume"])), "traded_value": value,
                    "trades": num(get(r, c["trades"]))})
    return out


def parse_52w(raw, series=("EQ", "BE", "BZ")) -> list[dict]:
    """CM_52_wk_High_low_<DDMMYYYY>.csv: NSE's corporate-action-ADJUSTED 52-week high/low
    (second source for the 52-week high, rulebook P29 / E5). Starts with disclaimer lines."""
    rows = csv_rows(raw, ("SYMBOL", "SERIES"), "high_low_52w")
    c = col(rows, "high_low_52w",
            required={"symbol": ["SYMBOL"], "series": ["SERIES"],
                      "high": ["Adjusted 52_Week_High", "Adjusted_52_Week_High", "52_Week_High"]},
            optional={"high_date": ["52_Week_High_Date", "52_Week_High_DT"],
                      "low": ["Adjusted 52_Week_Low", "Adjusted_52_Week_Low", "52_Week_Low"],
                      "low_date": ["52_Week_Low_DT", "52_Week_Low_Date"]})
    want = {s.upper() for s in series}
    out = []
    for r in rows:
        ser = text(get(r, c["series"])).upper()
        if ser not in want:
            continue
        out.append({"symbol": text(get(r, c["symbol"])).upper(), "series": ser,
                    "high_52w": num(get(r, c["high"])), "high_52w_date": iso_d(get(r, c["high_date"])),
                    "low_52w": num(get(r, c["low"])), "low_52w_date": iso_d(get(r, c["low_date"]))})
    return out


def parse_price_bands(raw) -> list[dict]:
    """sec_list_<DDMMYYYY>.csv: price band per symbol/series ('2','5','10','20' or 'No Band')."""
    rows = csv_rows(raw, ("Symbol", "Series"), "price_bands")
    c = col(rows, "price_bands", required={"symbol": ["Symbol"], "series": ["Series"], "band": ["Band", "Price Band"]},
            optional={"remarks": ["Remarks"], "name": ["Security Name"]})
    out = []
    for r in rows:
        band_raw = text(get(r, c["band"]))
        pct = num(band_raw.replace("%", ""))
        out.append({"symbol": text(get(r, c["symbol"])).upper(), "series": text(get(r, c["series"])).upper(),
                    "band_pct": pct, "no_band": pct is None and "no" in band_raw.lower(),
                    "band_raw": band_raw, "remarks": text(get(r, c["remarks"])) or None})
    return out


def parse_equity_list(raw) -> list[dict]:
    """EQUITY_L.csv: instrument master (symbol <-> ISIN, series, face value)."""
    rows = csv_rows(raw, ("SYMBOL", "ISIN NUMBER"), "equity_list")
    c = col(rows, "equity_list", required={"symbol": ["SYMBOL"], "isin": ["ISIN NUMBER", "ISIN"]},
            optional={"name": ["NAME OF COMPANY"], "series": ["SERIES"], "listed": ["DATE OF LISTING"],
                      "face_value": ["FACE VALUE"], "lot": ["MARKET LOT"]})
    return [{"symbol": text(get(r, c["symbol"])).upper(), "isin": text(get(r, c["isin"])).upper(),
             "name": text(get(r, c["name"])) or None, "series": text(get(r, c["series"])).upper() or None,
             "listed": iso_d(get(r, c["listed"])), "face_value": num(get(r, c["face_value"])),
             "lot": num(get(r, c["lot"]))}
            for r in rows if text(get(r, c["symbol"]))]


# --------------------------------------------------------------------- APIs --
SURV_STAGE = ["asmSurvIndicator", "survDesc", "gsmStage", "stage", "survCode", "esmStage", "remarks"]


def parse_surveillance(raw, name: str) -> list[dict]:
    """ASM / GSM / ESM lists (www.nseindia.com/api/reportASM|reportGSM|...). Tolerant of nesting
    (e.g. {"longterm": {"data": [...]}, "shortterm": {"data": [...]}})."""
    payload = load_json(raw)
    pairs = records_nested(payload)
    recs = [r for _, r in pairs]
    if not recs:
        if isinstance(payload, (list, dict)):
            return []
        raise SchemaDrift(f"{name}: unexpected payload type {type(payload).__name__}")
    f = json_fields(recs, name, required={"symbol": ["symbol"]},
                    optional={"isin": ["isin"], "stage": SURV_STAGE, "name": ["companyName", "name"]})
    out = []
    for group, r in pairs:
        sym = text(r.get(f["symbol"])).upper()
        if not sym:
            continue
        out.append({"symbol": sym, "isin": text(r.get(f["isin"])).upper() or None if f["isin"] else None,
                    "stage": text(r.get(f["stage"])) or None if f["stage"] else None,
                    "group": group or None})
    return out


_CA_KINDS = [  # order matters: first match wins
    ("DEMERGER", re.compile(r"de-?merger", re.I)),
    ("MERGER", re.compile(r"amalgamation|merger|scheme\s+of\s+arrangement", re.I)),
    ("SPLIT", re.compile(r"split|sub-?division|face\s*value", re.I)),
    ("BONUS", re.compile(r"bonus", re.I)),
    ("RIGHTS", re.compile(r"rights", re.I)),
    ("BUYBACK", re.compile(r"buy\s*-?back", re.I)),
    ("DIVIDEND", re.compile(r"dividend|distribution", re.I)),
]
# P27 corporate-action blackout: split, bonus, rights, demerger, merger
BLACKOUT_KINDS = {"SPLIT", "BONUS", "RIGHTS", "DEMERGER", "MERGER"}


def ca_kind(subject: str) -> str:
    return next((k for k, rx in _CA_KINDS if rx.search(subject or "")), "OTHER")


def parse_corporate_actions(raw) -> list[dict]:
    """www.nseindia.com/api/corporates-corporateActions?index=equities&from_date=..&to_date=.."""
    payload = load_json(raw)
    recs = [r for _, r in records_nested(payload)]
    if not recs:
        return []
    f = json_fields(recs, "corporate_actions",
                    required={"symbol": ["symbol"], "subject": ["subject", "purpose"],
                              "ex_date": ["exDate", "ex_date", "exdate"]},
                    optional={"isin": ["isin"], "series": ["series"], "record_date": ["recDate", "recordDate"],
                              "face_value": ["faceVal", "faceValue"]})
    out = []
    for r in recs:
        sym, subj = text(r.get(f["symbol"])).upper(), text(r.get(f["subject"]))
        if not sym:
            continue
        kind = ca_kind(subj)
        out.append({"symbol": sym, "isin": (text(r.get(f["isin"])).upper() or None) if f["isin"] else None,
                    "series": (text(r.get(f["series"])).upper() or None) if f["series"] else None,
                    "subject": subj, "kind": kind, "blackout": kind in BLACKOUT_KINDS,
                    "ex_date": iso_d(r.get(f["ex_date"])),
                    "record_date": iso_d(r.get(f["record_date"])) if f["record_date"] else None})
    return out


def parse_suspended(raw) -> list[dict]:
    """Suspended securities: JSON (API) or CSV. VERIFY the source (see sources.py)."""
    s = decode(raw).lstrip()
    if s.startswith(("[", "{")):
        recs = [r for _, r in records_nested(load_json(s))]
        if not recs:
            return []
        f = json_fields(recs, "suspended", required={"symbol": ["symbol"]},
                        optional={"isin": ["isin"], "date": ["suspensionDate", "date", "effectiveDate"],
                                  "reason": ["reason", "remarks", "purpose"]})
        return [{"symbol": text(r.get(f["symbol"])).upper(),
                 "isin": (text(r.get(f["isin"])).upper() or None) if f["isin"] else None,
                 "date": iso_d(r.get(f["date"])) if f["date"] else None,
                 "reason": text(r.get(f["reason"])) or None if f["reason"] else None}
                for r in recs if text(r.get(f["symbol"]))]
    rows = csv_rows(s, ("Symbol",), "suspended")
    c = col(rows, "suspended", required={"symbol": ["Symbol"]},
            optional={"isin": ["ISIN"], "date": ["Date of Suspension", "Suspension Date", "Date"],
                      "reason": ["Reason", "Remarks"], "name": ["Company"]})
    return [{"symbol": text(get(r, c["symbol"])).upper(), "isin": text(get(r, c["isin"])).upper() or None,
             "date": iso_d(get(r, c["date"])), "reason": text(get(r, c["reason"])) or None}
            for r in rows if text(get(r, c["symbol"]))]


def board_meeting_rows(meetings) -> list[dict]:
    """pipeline.sources.base.BoardMeeting -> dicts (results meetings flagged for the P26 blackout)."""
    return [{"symbol": m.symbol, "date": m.meeting_date.isoformat(), "purpose": m.purpose or "",
             "results": bool(RESULTS_RE.search(m.purpose or "")) if m.purpose else True}
            for m in meetings]


def parse_manual_board_meetings(raw) -> list[dict]:
    """Manual override CSV: symbol,date,purpose."""
    rows = csv_rows(raw, ("symbol", "date"), "board_meetings")
    c = col(rows, "board_meetings", required={"symbol": ["symbol"], "date": ["date", "meeting_date"]},
            optional={"purpose": ["purpose"]})
    out = []
    for r in rows:
        purpose = text(get(r, c["purpose"]))
        out.append({"symbol": text(get(r, c["symbol"])).upper(), "date": iso_d(get(r, c["date"])),
                    "purpose": purpose, "results": bool(RESULTS_RE.search(purpose)) if purpose else True})
    return out
