import json
import os
from datetime import date, datetime

import pytest

from agent_trader.agents.calendar_guard import TradingCalendar
from agent_trader.alerts import Alerts
from agent_trader.clock import IST, FixedClock
from agent_trader.db import DB
from agent_trader.settings import load_params
from agent_trader.state import StateStore

MON = date(2026, 11, 23)          # Monday, trading day
HOLIDAYS = {date(2026, 12, 25), date(2027, 1, 26)}


def ist(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=IST)


@pytest.fixture
def params():
    return load_params()


@pytest.fixture
def clock():
    return FixedClock(ist(2026, 11, 23, 8, 0))


@pytest.fixture
def db(tmp_path):
    return DB(str(tmp_path / "agent_trader.sqlite"))


@pytest.fixture
def alerts(db, clock):
    return Alerts(db, clock)


@pytest.fixture
def state(db, clock):
    s = StateStore(db, clock)
    s.init()
    return s


@pytest.fixture
def cal():
    return TradingCalendar(HOLIDAYS)


# A small instrument master + reference snapshot in nse_data's format.
MASTER = [
    ("HDFCBANK", "INE040A01034", "EQ"), ("TATAPOWER", "INE245A01021", "EQ"), ("INFY", "INE009A01021", "EQ"),
    ("RELIANCE", "INE002A01018", "EQ"), ("SMALLCO", "INE999Z01011", "BE"),
]


def snapshot_doc(trade_date: date, complete=True, failed=(), eod="2026-11-20", **data_over):
    data = {
        "equity_list": [{"symbol": s, "isin": i, "series": ser, "name": s.title()} for s, i, ser in MASTER],
        "bhavcopy": [{"symbol": s, "series": ser, "isin": i, "date": eod, "close": 100.0 + n, "high": 101.0 + n,
                      "low": 99.0, "open": 100.0, "prev_close": 99.5, "traded_value": 2e9}
                     for n, (s, i, ser) in enumerate(MASTER)],
        "high_low_52w": [{"symbol": s, "series": ser, "high_52w": 150.0 + n} for n, (s, i, ser) in enumerate(MASTER)],
        "price_bands": [{"symbol": s, "series": ser, "band_pct": 20.0 if ser == "EQ" else 5.0} for s, _, ser in MASTER],
        "asm": [{"symbol": "SMALLCO", "stage": "Stage I"}], "gsm": [], "esm": [],
        "suspended": [{"symbol": "OLDCO"}],
        "corporate_actions": [{"symbol": "INFY", "kind": "BONUS", "blackout": True, "ex_date": "2026-11-25"}],
        "board_meetings": [{"symbol": "TATAPOWER", "date": "2026-11-26", "purpose": "Financial Results",
                            "results": True}],
    }
    data.update(data_over)
    return {"meta": {"version": 1, "trade_date": trade_date.isoformat(), "eod_date": eod, "complete": complete,
                     "failed": list(failed)},
            "datasets": {k: {"ok": k not in failed, "rows": len(v)} for k, v in data.items()},
            "data": data}


def write_snapshot(dirpath, trade_date: date, **kw):
    os.makedirs(dirpath, exist_ok=True)
    p = os.path.join(dirpath, f"reference_snapshot_{trade_date.isoformat()}.json")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(snapshot_doc(trade_date, **kw), fh)
    return p
