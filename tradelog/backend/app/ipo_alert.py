"""Last-day IPO message. The pipeline's IPO step writes <watchlist>/ipo/recommendation.json (GMP + QIB verdict,
fundamentals); this turns the IPOs that close today into one Telegram message.

QIBs bid late on the last day, so the message waits for the 14:15 refresh. If that has not arrived by FALLBACK, it
goes out with the older data and says so: a late message is useless, applications close today.
"""
import json
import os
from datetime import datetime, time
from html import escape

from .config import settings
from .ipo_tracker import lots as min_lots

FINAL_FROM = time(14, 0)   # the pipeline treats QIB figures as final from here on
FALLBACK = time(14, 45)
ICON = {"APPLY": "✅", "CONSIDER": "🤔", "WAIT": "❔", "SKIP": "⏭"}


def load() -> dict | None:
    try:
        with open(os.path.join(settings.watchlist_dir, "ipo", "recommendation.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def closing_today(data: dict | None, now: datetime) -> list[dict]:
    return [i for i in (data or {}).get("ipos", []) if i.get("close") == now.date().isoformat()]


def is_final(data: dict, now: datetime) -> bool:
    """Made by today's afternoon refresh, so late QIB bids are in."""
    made = datetime.fromisoformat(data["generated"]).replace(tzinfo=None)
    return made.date() == now.date() and made.time() >= FINAL_FROM


def due_message(data: dict | None, now: datetime) -> str | None:
    """The message to send at `now` (naive IST), or None: nothing closes today, or the refresh is still expected."""
    closing = closing_today(data, now)
    if not closing or now.time() < FINAL_FROM:
        return None
    final = is_final(data, now)
    if not final and now.time() < FALLBACK:
        return None

    lines = [f"🏷 <b>IPO: last day to apply</b> ({now:%a %d %b})"]
    if not final:
        made = datetime.fromisoformat(data["generated"])
        lines.append(f"⚠️ The 14:15 refresh did not arrive. These figures are from {made:%d %b %H:%M}: "
                     "check QIB subscription yourself before applying.")
    lines += [f"⚠️ {escape(p)}" for p in data.get("problems", [])]
    for i in closing:
        lines += ["", *(_short(i) if i["verdict"] == "SKIP" else _full(i))]
    lines += ["", "Apply before 5 pm; many brokers and banks stop earlier. This is about the listing day only. GMP is "
                  "unofficial and can be manipulated. A rule-based screen, not investment advice."]
    return "\n".join(lines)


def _n(v, pattern="{:g}") -> str:
    return pattern.format(v) if v is not None else "–"


def _growth(new, old) -> float | None:
    return 100 * (new / old - 1) if new is not None and old and old > 0 else None


def _head(i: dict) -> str:
    kind = "SME" if i.get("type") == "SME" else "Mainboard"
    return f"{ICON.get(i['verdict'], '')} <b>{i['verdict']}: {escape(i['name'])}</b> ({kind})"


def _short(i: dict) -> list[str]:
    return [_head(i), f"GMP {_n(i.get('gmp_pct'), '{:.1f}%')} · QIB {_n(i.get('qib'), '{:g}x')} · "
                      f"total {_n(i.get('total_sub'), '{:g}x')}"]


def _full(i: dict) -> list[str]:
    d = i.get("details") or {}
    signal = i.get("qib_signal") or "not final"
    out = [_head(i),
           f"GMP {_n(i.get('gmp_pct'), '{:.1f}%')} (₹{_n(i.get('gmp_rs'))})",
           f"QIB {_n(i.get('qib'), '{:g}x')} ({signal}) · NII {_n(i.get('nii'), '{:g}x')} · "
           f"Retail {_n(i.get('retail'), '{:g}x')} · Total {_n(i.get('total_sub'), '{:g}x')}"]
    grade, passed, known = i.get("quality") or (None, 0, 0)
    if grade:
        out.append(f"Fundamentals {grade} ({passed}/{known}): ROE {_n(d.get('roe'), '{:.0f}%')}, "
                   f"ROCE {_n(d.get('roce'), '{:.0f}%')}, D/E {_n(d.get('debt_equity'))}, "
                   f"profit growth {_n(_growth(d.get('profit'), d.get('profit_prev')), '{:+.0f}%')}, "
                   f"P/E {_n(d.get('pe_post'))}")
    if d:
        out.append(f"OFS {_n(d.get('ofs_pct'), '{:.0f}%')} of the issue · anchor ₹{_n(d.get('anchor_cr'))} Cr")
    if i.get("price") and i.get("lot"):
        lots = min_lots(i.get("type"))
        out.append(f"Price ₹{_n(i['price'])} · smallest application about ₹{i['price'] * i['lot'] * lots:,.0f} "
                   f"({lots} lot{'s' if lots > 1 else ''})")
    notes = [n for n in i.get("notes", []) if not n.startswith(("SME: minimum", "QIB not final"))]
    return out + [f"Note: {escape(n)}" for n in notes]
