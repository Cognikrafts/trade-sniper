"""INCIDENT LOG (append-only, deduplicated per day) + Telegram notifications.

Levels: INFO, WARN, CRITICAL. WARN and CRITICAL go to Telegram; INFO only when send=True.
Alerting never raises: a failing Telegram must never stop a run.
"""
from __future__ import annotations

import html
import json
import logging
import urllib.request

from .clock import Clock, iso

log = logging.getLogger("agent_trader.alerts")
LEVELS = ("INFO", "WARN", "CRITICAL")
_ICON = {"INFO": "\U0001F535", "WARN": "\U0001F7E0", "CRITICAL": "\U0001F534"}


def telegram_poster(token: str, chat_id: str, timeout: int = 10):
    def post(text: str) -> bool:
        body = json.dumps({"chat_id": chat_id, "text": text[:4000], "parse_mode": "HTML",
                           "disable_web_page_preview": True}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read()).get("ok", False)
    return post


class Alerts:
    def __init__(self, db, clock: Clock, poster=None, prefix: str = "agent_trader"):
        self.db, self.clock, self.poster, self.prefix = db, clock, poster, prefix
        self.sent: list[str] = []          # what went out (tests / reports)

    def incident(self, level: str, code: str, message: str, isin: str | None = None, run_id: str | None = None,
                 dedupe: bool = True, send: bool | None = None) -> bool:
        """Record an incident. Returns False if the same (code, isin, message-key) was already logged today."""
        if level not in LEVELS:
            raise ValueError(level)
        now = self.clock.now()
        key = f"{code}|{isin or ''}|{now.date()}|{message[:80]}" if dedupe else None
        cur = self.db.x("INSERT OR IGNORE INTO incidents(ts,level,code,isin,message,run_id,dedupe_key) "
                        "VALUES(?,?,?,?,?,?,?)", iso(now), level, code, isin, message, run_id, key)
        if cur.rowcount == 0:
            return False
        log.log({"INFO": logging.INFO, "WARN": logging.WARNING}.get(level, logging.ERROR),
                "[%s] %s %s", code, isin or "", message)
        if send if send is not None else level != "INFO":
            self.notify(f"{_ICON[level]} <b>{html.escape(self.prefix)} {level} {html.escape(code)}</b>"
                        + (f" {html.escape(isin)}" if isin else "") + f"\n{html.escape(message)}")
        return True

    def notify(self, text: str) -> bool:
        self.sent.append(text)
        if not self.poster:
            return False
        try:
            return bool(self.poster(text))
        except Exception as e:  # noqa: BLE001 - alerting must never break a run
            log.warning("telegram send failed: %s", type(e).__name__)
            return False
