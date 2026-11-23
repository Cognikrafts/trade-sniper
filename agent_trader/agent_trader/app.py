"""Wiring: settings -> DB, clock, alerts, state, calendar, broker (read-only), watchlist intake."""
from __future__ import annotations

import logging
import logging.handlers
import os
from dataclasses import dataclass

from .agents import reference
from .agents.calendar_guard import TradingCalendar
from .agents.execution import Execution
from .agents.watchlist import DirSource, GcsSource, WatchlistIntake
from .alerts import Alerts, telegram_poster
from .broker import ReadOnlyBroker, make_broker
from .clock import Clock
from .db import DB
from .orchestrator import Orchestrator
from .settings import Settings, load_settings
from .state import StateStore


@dataclass
class App:
    settings: Settings
    db: DB
    clock: Clock
    alerts: Alerts
    state: StateStore
    calendar: TradingCalendar
    broker_rw: object          # order-capable: handed ONLY to execution (A8)
    broker: ReadOnlyBroker
    intake: WatchlistIntake
    orchestrator: Orchestrator


def setup_logging(path: str | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if path:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(path, maxBytes=5_000_000, backupCount=5))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=handlers, force=True)


def build(settings: Settings | None = None, clock: Clock | None = None, broker=None, watch_source=None) -> App:
    s = settings or load_settings()
    clock = clock or Clock()
    os.makedirs(s.data_dir, exist_ok=True)
    db = DB(s.db_path)
    poster = telegram_poster(s.telegram_bot_token, s.telegram_chat_id) if s.telegram_bot_token and s.telegram_chat_id \
        else None
    alerts = Alerts(db, clock, poster)
    state = StateStore(db, clock)
    state.init()
    cal = TradingCalendar.from_csv(s.holidays_file)
    rw = broker or make_broker(s)
    ro = ReadOnlyBroker(rw)
    if watch_source is None:
        if s.watchlist_source == "gcs":
            from .gcp import GcsBucket
            watch_source = GcsSource(GcsBucket(s.watchlist_bucket))
        else:
            watch_source = DirSource(s.watchlist_dir)
    intake = WatchlistIntake(db, clock, alerts, s.params, watch_source, reference.master_loader(s.refdata_dir, clock))
    # A8: the ONLY holder of the order-capable broker
    execution = Execution(db, rw, s.params, alerts, clock, s.mode, orders_enabled=s.orders_enabled)
    claude = None
    if s.claude_enabled:
        from .llm import Claude
        claude = Claude(s.gcp_project, s.claude_model, s.claude_region)
    orch = Orchestrator(s, db, clock, alerts, state, cal, ro, intake, execution=execution, claude=claude)
    return App(s, db, clock, alerts, state, cal, rw, ro, intake, orch)
