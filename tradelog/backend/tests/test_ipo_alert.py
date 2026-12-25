"""The last-day IPO message: which IPOs, when it goes out, and that it goes out once."""
import json
import os
from datetime import datetime

os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")
os.environ["ENABLE_SCHEDULER"] = "false"

from app import ipo_alert, scheduler, telegram_bot  # noqa: E402
from app.config import settings  # noqa: E402


def ipo(name, verdict, close="2026-12-30", **kw):
    return {"name": name, "type": "SME", "verdict": verdict, "close": close, "price": 81.0, "lot": 1600.0,
            "gmp_pct": 61.7, "gmp_rs": 50.0, "qib": 120.0, "nii": 300.0, "retail": 80.0, "total_sub": 150.0,
            "qib_signal": "strong", "quality": ["Strong", 5, 5], "notes": ["SME: minimum application is normally 2 lots"],
            "details": {"roe": 32.9, "roce": 35.85, "debt_equity": 0.2, "profit": 6.03, "profit_prev": 1.79,
                        "pe_post": 17.88, "ofs_pct": 0.0, "anchor_cr": 5.96}, **kw}


def data(made="2026-12-30T14:17:00+05:30", **kw):
    return {"generated": made, "problems": [], "ipos": [
        ipo("Good & Co", "APPLY"), ipo("Flat Ltd", "SKIP", gmp_pct=2.0, qib=1.5), ipo("Later", "APPLY", "2026-12-31")], **kw}


def at(h, m, day=30):
    return datetime(2026, 12, day, h, m)


def test_message_covers_only_ipos_closing_today():
    msg = ipo_alert.due_message(data(), at(14, 20))
    assert "APPLY: Good &amp; Co" in msg and "SKIP: Flat Ltd" in msg and "Later" not in msg
    for part in ("GMP 61.7% (₹50)", "QIB 120x (strong)", "Fundamentals Strong (5/5)", "+237%", "₹259,200 (2 lots)"):
        assert part in msg
    assert "did not arrive" not in msg


def test_waits_for_the_refresh_then_falls_back():
    morning = data("2026-12-30T09:10:00+05:30")
    assert ipo_alert.due_message(morning, at(10, 0)) is None
    assert ipo_alert.due_message(morning, at(14, 40)) is None
    assert "did not arrive" in ipo_alert.due_message(morning, at(14, 45))


def test_nothing_to_say():
    assert ipo_alert.due_message(None, at(14, 50)) is None
    assert ipo_alert.due_message(data(), at(14, 50, day=29)) is None


def test_missing_values_do_not_break_it():
    bare = {"name": "Bare", "type": "IPO", "verdict": "WAIT", "close": "2026-12-30", "notes": ["no GMP available"]}
    msg = ipo_alert.due_message(data(ipos=[bare]), at(14, 20))
    assert "GMP –" in msg and "no GMP available" in msg


def test_sent_once_and_retried_when_telegram_fails(tmp_path, monkeypatch):
    (tmp_path / "ipo").mkdir()
    (tmp_path / "ipo" / "recommendation.json").write_text(json.dumps(data()), encoding="utf-8")
    monkeypatch.setattr(settings, "watchlist_dir", str(tmp_path))
    monkeypatch.setattr(settings, "state_dir", str(tmp_path / "state"))
    monkeypatch.setattr(scheduler, "now_ist", lambda: at(14, 20))
    sent, up = [], [False, True, True]
    monkeypatch.setattr(telegram_bot, "send", lambda text: sent.append(text) or up[len(sent) - 1])
    for _ in range(3):
        scheduler.ipo_watch()
    assert len(sent) == 2
