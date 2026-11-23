"""Service entry point (systemd agent_trader.service):  python -m agent_trader.main"""
from __future__ import annotations

import logging
import signal
import time

from .app import build, setup_logging
from .orchestrator import describe

log = logging.getLogger("agent_trader")
_STOP = False


def _stop(*_):
    global _STOP
    _STOP = True


def main() -> int:
    app = build()
    setup_logging(app.settings.log_path)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log.info("%s | mode %s | broker %s | watchlist %s", describe(), app.settings.mode, app.settings.broker,
             app.settings.watchlist_source)
    resumed = app.orchestrator.recover()
    if resumed:
        log.warning("interrupted runs: %s", resumed)
    interval = app.settings.params["schedule"]["loop_interval_sec"]
    while not _STOP:
        try:
            done = app.orchestrator.tick()
            if done and done != ["standby"]:
                log.info("tick: %s", done)
        except Exception:  # noqa: BLE001 - the loop must survive anything; runs record their own failures
            log.exception("tick crashed")
        for _ in range(interval):
            if _STOP:
                break
            time.sleep(1)
    log.info("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
