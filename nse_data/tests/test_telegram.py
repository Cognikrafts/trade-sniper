"""Telegram notifications: config loading, level filter, formatting, failure isolation. Offline."""
import logging

import pytest

from pipeline import cli
from pipeline.alerts import Alerts, TelegramNotifier
from pipeline.config import Config, TelegramConfig, _apply_env, load_config
from pipeline.store import Store
from tests.test_pipeline_e2e import t

TOKEN = "123456:TESTTOKEN"


class Resp:
    def __init__(self, status=200, desc=""):
        self.status_code, self._desc = status, desc

    def json(self):
        return {"ok": self.status_code == 200, "description": self._desc}


class Recorder:
    def __init__(self, resp=None, exc=None):
        self.calls, self.resp, self.exc = [], resp or Resp(), exc

    def __call__(self, url, payload, timeout):
        self.calls.append((url, payload))
        if self.exc:
            raise self.exc
        return self.resp


def tg(**kw):
    base = dict(enabled=True, bot_token=TOKEN, chat_id="111")
    base.update(kw)
    return TelegramConfig(**base)


def test_config_from_yaml(tmp_path, monkeypatch):
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    p = tmp_path / "c.yaml"
    p.write_text(f"telegram:\n  enabled: true\n  bot_token: '{TOKEN}'\n  chat_id: -1001234567890\n"
                 f"  min_level: error\n")
    cfg = load_config(str(p))
    assert cfg.telegram.active and cfg.telegram.chat_ids() == ["-1001234567890"]   # int -> str
    assert cfg.telegram.min_level == "ERROR"


def test_env_overrides_file():
    cfg = Config()
    _apply_env(cfg, {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": "111, 222"})
    assert cfg.telegram.active and cfg.telegram.chat_ids() == ["111", "222"]
    _apply_env(cfg, {"TELEGRAM_ENABLED": "false"})
    assert not cfg.telegram.active


def test_bad_level_rejected():
    cfg = Config()
    cfg.telegram.min_level = "LOUD"
    with pytest.raises(ValueError):
        _apply_env(cfg, {})


def test_inactive_without_token_or_chat():
    assert not TelegramConfig(enabled=True, chat_id="1").active
    assert not TelegramConfig(enabled=True, bot_token=TOKEN).active
    assert not TelegramConfig(enabled=False, bot_token=TOKEN, chat_id="1").active


def test_alert_sent_to_every_chat_with_level_filter(tmp_path):
    rec = Recorder()
    alerts = Alerts(Store(str(tmp_path / "db.sqlite")), telegram=TelegramNotifier(tg(chat_id="111,222"), rec))
    alerts.emit("INFO", "REVISED_FILING", "version 2", "AAA", "2026-09-30", now=t(2026, 11, 20, 10))
    assert rec.calls == []                                   # below min_level WARN
    alerts.emit("ERROR", "MISSED", "no results <15d> & late", "AAA", "2026-09-30", now=t(2026, 11, 30, 8))
    assert [p["chat_id"] for _, p in rec.calls] == ["111", "222"]
    url, p = rec.calls[0]
    assert url == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert p["parse_mode"] == "HTML" and "&lt;15d&gt; &amp; late" in p["text"]     # escaped
    assert "MISSED" in p["text"] and "AAA" in p["text"]


def test_deduplicated_alerts_are_not_resent(tmp_path):
    rec = Recorder()
    alerts = Alerts(Store(str(tmp_path / "db.sqlite")), telegram=TelegramNotifier(tg(), rec))
    for _ in range(3):
        alerts.emit("WARN", "OVERDUE", "late", "AAA", "2026-09-30", now=t(2026, 11, 15, 8))
    assert len(rec.calls) == 1


def test_failures_never_break_pipeline_and_hide_token(tmp_path, caplog):
    rec = Recorder(exc=ConnectionError(f"cannot reach https://api.telegram.org/bot{TOKEN}/sendMessage"))
    alerts = Alerts(Store(str(tmp_path / "db.sqlite")), telegram=TelegramNotifier(tg(), rec))
    with caplog.at_level(logging.WARNING):
        assert alerts.emit("ERROR", "PARSE_FAILED", "x", "AAA", now=t(2026, 11, 6, 18)) is True
    assert "telegram send" in caplog.text and TOKEN not in caplog.text
    bad = TelegramNotifier(tg(), Recorder(resp=Resp(400, "Bad Request: chat not found")))
    assert bad.send("hi") is False


def test_long_message_truncated():
    text = TelegramNotifier.format("WARN", "X", "a" * 10000)
    assert len(text) <= 4096


def test_test_telegram_command(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(SystemExit, match="not configured"):
        cli.main(["test-telegram"])
    sent = []
    monkeypatch.setattr(TelegramNotifier, "send", lambda self, text: sent.append(text) or True)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111")
    cli.main(["test-telegram"])
    assert sent and "TEST" in sent[0]
