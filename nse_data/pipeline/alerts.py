from __future__ import annotations
import html
import logging

import requests

from .config import LEVELS
from .timeutil import now_ist

log = logging.getLogger("alerts")

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"
TELEGRAM_MAX_CHARS = 4096
_ICON = {"ERROR": "\U0001F534", "WARN": "\U0001F7E0", "INFO": "\U0001F535"}   # red / orange / blue circle


class TelegramNotifier:
    """Sends alerts through the Telegram Bot API (sendMessage). Never raises."""

    def __init__(self, cfg, poster=None):
        self.cfg = cfg
        self.poster = poster or (lambda url, payload, timeout: requests.post(url, json=payload, timeout=timeout))

    def wants(self, level: str) -> bool:
        return self.cfg.active and LEVELS.get(level, 0) >= LEVELS[self.cfg.min_level]

    @staticmethod
    def format(level, code, message, symbol=None, period_end=None) -> str:
        head = f"{_ICON.get(level, '')} <b>{html.escape(level)} {html.escape(code)}</b>"
        ctx = " ".join(html.escape(str(x)) for x in (symbol, period_end) if x)
        body = f"{head}\n{ctx}\n{html.escape(str(message))}" if ctx else f"{head}\n{html.escape(str(message))}"
        if len(body) > TELEGRAM_MAX_CHARS:
            body = body[:TELEGRAM_MAX_CHARS - 1] + "\u2026"
        return body

    def send(self, text: str) -> bool:
        url = TELEGRAM_API.format(token=self.cfg.bot_token)
        ok = True
        for chat in self.cfg.chat_ids():
            payload = {"chat_id": chat, "text": text, "parse_mode": "HTML",
                       "disable_web_page_preview": True, "disable_notification": self.cfg.disable_notification}
            try:
                r = self.poster(url, payload, self.cfg.timeout_s)
                status = getattr(r, "status_code", 200)
                if status != 200:
                    detail = ""
                    try:
                        detail = r.json().get("description", "")
                    except Exception:
                        pass
                    raise RuntimeError(f"HTTP {status} {detail}".strip())
            except Exception as e:      # alerting must never break the pipeline
                ok = False
                # never log the URL: it contains the bot token
                log.warning("telegram send to chat %s failed: %s", chat, _redact(str(e), self.cfg.bot_token))
        return ok


def _redact(s: str, secret: str) -> str:
    return s.replace(secret, "***") if secret else s


class Alerts:
    def __init__(self, store, webhook: str = "", poster=None, telegram: TelegramNotifier | None = None):
        self.store, self.webhook = store, webhook
        self.poster = poster or (lambda url, payload: requests.post(url, json=payload, timeout=10))
        self.telegram = telegram

    def emit(self, level, code, message, symbol=None, period_end=None, now=None, dedupe=True, key_extra=""):
        now = now or now_ist()
        key = f"{code}|{symbol}|{period_end}|{key_extra}|{now.date()}" if dedupe else None
        if not self.store.insert_alert(now, level, code, symbol, period_end, message, key):
            return False
        lvl = {"ERROR": logging.ERROR, "WARN": logging.WARNING}.get(level, logging.INFO)
        log.log(lvl, "[%s] %s %s: %s", code, symbol or "", period_end or "", message)
        if self.webhook and level in ("WARN", "ERROR"):
            try:
                self.poster(self.webhook, {"text": f"[{level}] {code} {symbol or ''} {period_end or ''}: {message}"})
            except Exception as e:  # alerting must never break the pipeline
                log.warning("webhook failed: %s", e)
        if self.telegram and self.telegram.wants(level):
            self.telegram.send(TelegramNotifier.format(level, code, message, symbol, period_end))
        return True
