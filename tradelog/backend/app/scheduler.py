"""Background jobs (IST, Mon-Fri). Runs inside the single backend process (keep --workers 1).

  login_reminder  every 10 min from TELEGRAM_LOGIN_REMINDER to LOGIN_REMINDER_UNTIL (both Kite logins)
  plan_watch      every 2 min 07:30-14:58: load the pipeline's plan once ready, send "Today's paper calls"
  calls_deadline  PAPER_CALLS_DEADLINE (08:55): warn if the watchlist isn't loaded yet
  external_inbox  08:50 and every 5 min 09:00-15:25: external-calls CSVs in the bucket
  paper_tick      every minute 09:15-15:29: the paper executor
  ipo_watch       every 5 min 14:00-15:55: IPOs that close today, once the 14:15 IPO refresh is in
  ipo_results     every 15 min 08:00-15:45: listing prices for the IPO tab
  dividend_watch  every 5 min 07:00-15:55: the dividend message when one is due, and results for the Dividends tab
  accumulate      every 5 min 09:45-14:30: the dividend buyer (practice unless ACCUMULATE_LIVE=true)
  accumulate_end  every 5 min 15:20-15:35: record what it bought, cancel the rest, one message at 15:35
  paper_day_end   15:40: sync paper fills, close the day, ledger + outcomes
  eod             15:45: Kite sync, reports (weekly on Friday), then the day-done marker for the VM
  late            20:00: Kite safety sync
"""
import logging
import os
import time
from datetime import date, datetime

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from . import kite_service, openalgo_client, telegram_bot
from .config import settings
from .db import SessionLocal
from .sync import sync_kite
from .timeutil import now_ist

log = logging.getLogger("scheduler")
_sched: BackgroundScheduler | None = None
_last_ledger: dict = {}


def _job(name: str):
    db = SessionLocal()
    try:
        if not kite_service.current_session(db):
            log.info("%s: skipped, Kite not connected today", name)
            return
        log.info("%s: %s", name, sync_kite(db))
    except Exception as e:  # never crash the scheduler
        log.warning("%s failed: %s", name, e)
    finally:
        db.close()


# ------------------------------------------------------------------ markers (shared with the VM scripts)

def _marker(name: str, day: date | None = None) -> str:
    return os.path.join(settings.state_dir, f"{name}_{(day or now_ist().date()):%Y-%m-%d}")


def _touch(name: str, day: date | None = None):
    try:
        os.makedirs(settings.state_dir, exist_ok=True)
        with open(_marker(name, day), "w") as f:
            f.write(now_ist().isoformat())
    except Exception as e:
        log.warning("could not write marker %s: %s", name, e)


HEARTBEAT = "executor_heartbeat"


def heartbeat(result: dict | None = None):
    """Written after every finished executor tick; the VM watchdog alerts when it goes stale in market hours."""
    try:
        os.makedirs(settings.state_dir, exist_ok=True)
        with open(os.path.join(settings.state_dir, HEARTBEAT), "w") as f:
            f.write(f"{now_ist().isoformat()} {result or {}}")
    except Exception as e:
        log.warning("could not write heartbeat: %s", e)


def heartbeat_age() -> float | None:
    """Seconds since the last executor tick, or None if it never ran.
    Both sides are epoch seconds (file mtime vs time.time()), so the machine's timezone doesn't matter.
    (now_ist() is naive IST; its .timestamp() would be read as local time and be 5.5 h off on a UTC host.)"""
    try:
        return max(0.0, time.time() - os.path.getmtime(os.path.join(settings.state_dir, HEARTBEAT)))
    except OSError:
        return None


def mark_day_done():
    """Tell the host the day's work is finished (ledger, sync, reports tried) so the VM can power off."""
    _touch("day_done")


# ------------------------------------------------------------------ paper trading

def plan_watch():
    from . import paper
    today = now_ist().date()
    if os.path.exists(_marker("calls_sent")) or not paper.plan_ready(today):
        return
    db = SessionLocal()
    try:
        res = paper.load_watchlist(db, today)
        log.info("watchlist loaded: %s", res)
        if res["run_date"]:
            msg = paper.calls_message(db, today)
            if res["skipped"]:
                msg += "\n\nNot taken: " + "; ".join(res["skipped"][:8])
            telegram_bot.send(msg)
            _touch("calls_sent")
    except Exception as e:
        log.warning("plan_watch failed: %s", e)
    finally:
        db.close()


def calls_deadline():
    if os.path.exists(_marker("calls_sent")):
        return
    telegram_bot.send("⚠️ Today's watchlist isn't ready yet (pipeline still running or failed). "
                      "I'll send the paper calls as soon as it is; orders wait for it.")


def external_inbox():
    from . import external_calls
    db = SessionLocal()
    try:
        for f in external_calls.scan_inbox(db):
            telegram_bot.announce_external(db, f)
    except Exception as e:
        log.warning("external inbox failed: %s", e)
    finally:
        db.close()


def ipo_watch():
    from . import ipo_alert
    if os.path.exists(_marker("ipo_sent")):
        return
    try:
        data, now = ipo_alert.load(), now_ist()
        msg = ipo_alert.due_message(data, now)
        if not msg:
            return
        _ipo_save(data, now, sent=False)
        if telegram_bot.send(msg):
            _touch("ipo_sent")
            _ipo_save(data, now, sent=True)
    except Exception as e:
        log.warning("ipo_watch failed: %s", e)


def _ipo_save(data, now, sent):
    """Keep the message in the IPO tab. A database problem must not stop the message: applications close today."""
    from . import ipo_alert, ipo_tracker
    try:
        with SessionLocal() as db:
            ipo_tracker.save(db, ipo_alert.closing_today(data, now), ipo_alert.is_final(data, now), now, sent)
    except Exception as e:
        log.error("IPO recommendations not saved (sent=%s): %s", sent, e)


def ipo_results():
    from . import ipo_tracker
    try:
        with SessionLocal() as db:
            ipo_tracker.update_results(db, now_ist())
    except Exception as e:
        log.warning("ipo_results failed: %s", e)


def dividend_watch():
    """Send the dividend message once, save its picks, then bring every tracked pick up to date. The two markers are
    separate: a database problem neither stops the message nor loses the picks, they are saved on the next round."""
    from . import dividend_tracker as dt
    try:
        data, now = dt.load(), now_ist()
        if not data:
            return
        day = date.fromisoformat(data["date"])
        sent, saved = _marker("dividend_sent", day), _marker("dividend_saved", day)
        if dt.is_due(data, now) and not os.path.exists(sent):
            if telegram_bot.send(_dividend_text(dt, data)):
                _touch("dividend_sent", day)
        with SessionLocal() as db:
            if os.path.exists(sent) and not os.path.exists(saved):
                with open(sent) as f:
                    dt.save(db, data, datetime.fromisoformat(f.read().strip()))
                _touch("dividend_saved", day)
            dt.update(db, data)
    except Exception as e:
        log.warning("dividend_watch failed: %s", e)


def accumulate():
    from . import accumulator
    try:
        with SessionLocal() as db:
            accumulator.tick(db, now_ist())
    except Exception as e:
        log.error("dividend buyer failed: %s", e)
    try:
        with SessionLocal() as db:
            accumulator.cash_alert(db, now_ist(), telegram_bot.send)
    except Exception as e:
        log.error("dividend buyer: cash check failed: %s", e)


def accumulate_end():
    from . import accumulator
    now = now_ist()
    try:
        with SessionLocal() as db:
            accumulator.settle_today(db, now)
    except Exception as e:
        log.error("dividend buyer: today's orders not settled: %s", e)
    if (now.hour, now.minute) >= (15, 35):
        try:
            with SessionLocal() as db:
                accumulator.day_message(db, now, telegram_bot.send)
        except Exception as e:
            log.error("dividend buyer message failed: %s", e)


def _dividend_text(dt, data) -> str:
    try:
        with SessionLocal() as db:
            dt.update(db, data)
            return dt.message(db, data)
    except Exception as e:
        log.error("dividend track record left out of the message: %s", e)
        return dt.message(None, data)


def paper_tick():
    from .paper import Executor
    if not openalgo_client.enabled():
        return
    if not settings.paper_only:
        log.error("PAPER_ONLY is false: the paper executor does not run")
        return
    db = SessionLocal()
    try:
        res = Executor(db, openalgo_client.OpenAlgo()).tick()
        heartbeat(res)
        if res.get("blocked") and not os.path.exists(_marker("blocked_alert")):
            _touch("blocked_alert")
            telegram_bot.send(f"🛑 Paper orders stopped: {res['blocked']}. Turn Analyzer mode ON in OpenAlgo.")
    except Exception as e:
        log.warning("paper tick failed: %s", e)
    finally:
        db.close()


def paper_day_end():
    from . import ledger
    global _last_ledger
    db = SessionLocal()
    try:
        client = openalgo_client.OpenAlgo() if openalgo_client.enabled() else None
        res = ledger.day_end(db, client)
        _last_ledger = res.get("ledger") or {}
        log.info("paper day end: %s", {k: v for k, v in res.items() if k != "ledger"})
    except Exception as e:
        log.warning("paper day end failed: %s", e)
    finally:
        db.close()


def _eod():
    """15:45 Kite sync, then the Telegram reports (so they include today's fills).
    Reports go out even if Kite isn't connected; they say so."""
    _job("eod")
    friday = now_ist().weekday() == 4
    try:
        telegram_bot.send_reports(include_weekly=friday)
    except Exception as e:
        log.warning("reports failed: %s", e)
    if openalgo_client.enabled():
        try:
            telegram_bot.send_paper_reports(_last_ledger or None, include_weekly=friday)
        except Exception as e:
            log.warning("paper reports failed: %s", e)
    mark_day_done()


def _hm(text: str, default: str) -> tuple[int, int]:
    hh, mm = (text or default).strip().split(":")
    return int(hh), int(mm)


def start():
    global _sched
    if _sched:
        return
    _sched = BackgroundScheduler(timezone="Asia/Kolkata")
    wd = "mon-fri"
    add = _sched.add_job
    add(_eod, CronTrigger(day_of_week=wd, hour=15, minute=45), id="eod")
    add(_job, CronTrigger(day_of_week=wd, hour=20, minute=0), args=["late"], id="late")
    if settings.sync_intraday:
        add(_job, CronTrigger(day_of_week=wd, hour="9-15", minute="*/5"), args=["intraday"], id="intraday")

    reminder = (settings.telegram_login_reminder or "").strip()
    if telegram_bot.can_send() and reminder:
        h0, m0 = _hm(reminder, "08:30")
        h1, m1 = _hm(settings.login_reminder_until, "09:10")
        for h in range(h0, h1 + 1):  # one cron per hour so the window can cross an hour boundary
            lo = m0 if h == h0 else 0
            hi = m1 if h == h1 else 59
            if lo <= hi:
                add(telegram_bot.login_reminder, CronTrigger(day_of_week=wd, hour=h, minute=f"{lo}-{hi}/10"),
                    id=f"login_reminder_{h}")

    if openalgo_client.enabled() or settings.watchlist_dir:
        add(plan_watch, CronTrigger(day_of_week=wd, hour="7-14", minute="*/2"), id="plan_watch")
        dh, dm = _hm(settings.paper_calls_deadline, "08:55")
        add(calls_deadline, CronTrigger(day_of_week=wd, hour=dh, minute=dm), id="calls_deadline")
        add(external_inbox, CronTrigger(day_of_week=wd, hour=8, minute=50), id="external_inbox_0850")
        add(external_inbox, CronTrigger(day_of_week=wd, hour="9-15", minute="*/5"), id="external_inbox")
        add(paper_tick, CronTrigger(day_of_week=wd, hour="9-15", minute="*"), id="paper_tick",
            max_instances=1, coalesce=True)
        add(paper_day_end, CronTrigger(day_of_week=wd, hour=15, minute=40), id="paper_day_end")
    if settings.watchlist_dir:
        add(ipo_watch, CronTrigger(day_of_week=wd, hour="14-15", minute="*/5"), id="ipo_watch")
        add(dividend_watch, CronTrigger(day_of_week=wd, hour="7-15", minute="*/5"), id="dividend_watch",
            max_instances=1, coalesce=True)
        add(accumulate, CronTrigger(day_of_week=wd, hour="9-14", minute="*/5"), id="accumulate", max_instances=1, coalesce=True)
        add(accumulate_end, CronTrigger(day_of_week=wd, hour=15, minute="20-35/5"), id="accumulate_end", max_instances=1, coalesce=True)
        add(ipo_results, CronTrigger(day_of_week=wd, hour="8-15", minute="*/15"), id="ipo_results")
    _sched.start()


def stop():
    if _sched:
        _sched.shutdown(wait=False)
