"""Holiday list and market status, from files in NSE's two date formats."""
import os
from datetime import date, datetime

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")
os.environ["ENABLE_SCHEDULER"] = "false"

from app import holidays as H  # noqa: E402
from app.config import settings  # noqa: E402


@pytest.fixture
def folder(tmp_path, monkeypatch):
    f = tmp_path / "reference" / "holidays"
    f.mkdir(parents=True)
    (f / "NSE_holidays_2026.csv").write_text("Sr. No,Date,Day,Description,type\n1,25-Dec-2026,Friday,Christmas\n", encoding="utf-8-sig")
    (f / "NSE_holidays_2027.csv").write_text("Sr. No,Date,Day,Description,type\n1,26-Jan-27,Tuesday,Republic Day,\n2,15-Aug-27,Sunday,Independence Day,\n"
                                             "3,29-Oct-27,Friday,Diwali Laxmi Pujan*,\n4,01-Feb-27,Monday,Budget session,trading\n,,,,\n")
    monkeypatch.setattr(settings, "watchlist_dir", str(tmp_path))
    return f


@pytest.mark.parametrize("now, state, reason, next_session", [
    ("2026-12-24T09:14", "before", None, "2026-12-24"), ("2026-12-24T09:15", "open", None, "2026-12-28"), ("2026-12-24T15:29", "open", None, "2026-12-28"),
    ("2026-12-24T15:30", "closed", None, "2026-12-28"), ("2026-12-25T11:00", "closed", "Christmas", "2026-12-28"),
    ("2026-12-26T11:00", "closed", "weekend", "2026-12-28"), ("2027-01-25T16:00", "closed", None, "2027-01-27"), ("2027-02-01T10:00", "open", None, "2027-02-02")])
def test_market_status(folder, now, state, reason, next_session):
    s = H.status(datetime.fromisoformat(now))
    assert (s["state"], s["reason"], s["next_session"]) == (state, reason, next_session)


def test_the_years_list_and_the_next_holiday(folder):
    assert H.overview(datetime(2026, 12, 29, 11))["year"] == 2027 and H.overview(datetime(2026, 12, 1, 11))["year"] == 2026
    v = H.overview(datetime(2026, 12, 29, 11), 2026)
    assert (v["year"], v["years"], v["missing"], [i["name"] for i in v["items"]]) == (2026, [2026, 2027], False, ["Christmas"]) and v["items"][0]["past"]
    n = v["status"]["next_holiday"]
    assert (n["date"], n["weekday"], n["in_days"]) == ("2027-01-26", "Tuesday", 28)
    items = {i["name"]: i for i in H.overview(datetime(2026, 12, 29), 2027)["items"]}
    assert items["Diwali Laxmi Pujan"]["evening"] and items["Independence Day"]["weekend"] and items["Budget session"]["special"]
    assert H.overview(datetime(2026, 12, 29), 2028)["missing"]


def test_no_files_and_a_changed_file(folder):
    f = folder / "NSE_holidays_2027.csv"
    assert not H.trading_day(date(2027, 1, 26))
    f.write_text("Date,Description\n2027-01-27,Moved\n")
    os.utime(f, ns=(1, 1))
    assert H.trading_day(date(2027, 1, 26)) and not H.trading_day(date(2027, 1, 27))
    for x in folder.glob("*.csv"):
        x.unlink()
    s = H.status(datetime(2027, 1, 26, 10))
    assert s["state"] == "open" and s["next_holiday"] is None


def test_api_needs_a_login(folder):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.security import require_auth
    c = TestClient(app)
    assert c.get("/api/holidays").status_code == c.get("/api/holidays/status").status_code == c.post("/api/dividends/money", json={"amount": 1}).status_code == 401
    app.dependency_overrides[require_auth] = lambda: None
    try:
        assert len(c.get("/api/holidays?year=2027").json()["items"]) == 4 and "state" in c.get("/api/holidays/status").json()
        assert c.get("/api/holidays?year=1").status_code == 422
    finally:
        app.dependency_overrides.clear()
