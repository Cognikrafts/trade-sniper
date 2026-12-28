import os
import sys
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "steps"))
import daily_update as D  # noqa: E402
import global_index_history as G  # noqa: E402
import nse_corporate_history as H  # noqa: E402
import nse_index_history as N  # noqa: E402
import price_adjust as P  # noqa: E402
import watchlist_reuse as W  # noqa: E402


@pytest.fixture
def cal(tmp_path):
    (tmp_path / "NSE_holidays_2026.csv").write_text(
        "date,description,type\n2026-12-25,Christmas,\n2026-02-01,Budget,trading\n")
    return D.TradingCalendar(tmp_path)


@pytest.mark.parametrize("now, want", [
    (datetime(2026, 12, 28, 7), date(2026, 12, 24)),     # Monday morning after the Christmas Friday
    (datetime(2026, 12, 28, 19), date(2026, 12, 24)),    # evening, files not expected yet
    (datetime(2026, 12, 28, 20), date(2026, 12, 28)),
    (datetime(2026, 2, 2, 7), date(2026, 2, 1)),         # special Sunday session
])
def test_last_session(cal, now, want):
    assert D.last_session(cal, now, 20) == want


@pytest.mark.parametrize("day, last, state", [
    ("nse", "2026-12-24", "ok"), ("nse", "2026-12-23", "stale"),
    ("world", "2026-12-25", "ok"), ("world", "2026-12-24", "one day late"), ("world", "2026-12-23", "stale")])
def test_check_one(tmp_path, day, last, state):
    (tmp_path / "x.csv").write_text(f"date,close\n2026-12-01,1\n{last},2\n")
    now = datetime(2026, 12, 28, 7, tzinfo=D.IST)
    r = D.check_one("x", {"file": "x.csv", "day": day, "required": True}, date(2026, 12, 24), now, tmp_path)
    assert r["state"] == state
    assert D.check_one("y", {"file": "no.csv", "day": day, "required": True}, date(2026, 12, 24), now,
                       tmp_path)["state"] == "missing"


def test_members_due_on_change_day(tmp_path):
    f = tmp_path / "members_nifty500.csv"
    f.write_text("symbol\nA\n")
    (tmp_path / "changes_nifty500.csv").write_text("effective_date,symbol\n2026-12-31,A\n")
    t = datetime(2026, 12, 29, 7, tzinfo=D.IST).timestamp()
    os.utime(f, (t, t))
    assert not D.members_due(tmp_path, datetime(2026, 12, 30, 7, tzinfo=D.IST), 7)
    assert D.members_due(tmp_path, datetime(2026, 12, 31, 7, tzinfo=D.IST), 7)
    assert D.members_due(tmp_path, datetime(2027, 1, 7, 7, tzinfo=D.IST), 7)


def test_year_cache_is_refetched_in_january(tmp_path):
    f = tmp_path / "x_2026.json"
    f.write_text("{}")
    for saved, final in [(datetime(2026, 12, 31), False), (datetime(2027, 1, 5), False), (datetime(2027, 1, 11), True)]:
        os.utime(f, (saved.timestamp(), saved.timestamp()))
        assert G.year_is_final(f, 2026) is final
    assert not G.year_is_final(tmp_path / "none", 2020)


def raw(*days):
    return pd.DataFrame([{"EOD_TIMESTAMP": d, "EOD_OPEN_INDEX_VAL": v, "EOD_HIGH_INDEX_VAL": v, "EOD_LOW_INDEX_VAL": v,
                          "EOD_CLOSE_INDEX_VAL": v, "EOD_INDEX_NAME": "X"} for d, v in days])


def test_index_update_appends_and_keeps_history(tmp_path):
    out = tmp_path / "x.csv"
    N.clean([raw(("19-DEC-2016", 1), ("17-DEC-2026", 2), ("18-DEC-2026", 3))], "X").to_csv(out, index=False)
    N.append_update(out, "X", [raw(("18-DEC-2026", 4), ("21-DEC-2026", 5))])
    d = pd.read_csv(out)
    assert d["date"].tolist() == ["2016-12-19", "2026-12-17", "2026-12-18", "2026-12-21"]
    assert d["close"].tolist() == [1, 2, 4, 5]
    N.append_update(out, "X", [])                         # nothing new: file untouched
    assert len(pd.read_csv(out)) == 4


def test_index_update_replaces_only_its_shorter_raw_copy(tmp_path):
    df = raw(("18-DEC-2026", 3))
    keep = N.save_update(tmp_path, "X", date(2026, 11, 1), date(2026, 11, 30), df)
    old = N.save_update(tmp_path, "X", date(2026, 12, 1), date(2026, 12, 27), df)
    new = N.save_update(tmp_path, "X", date(2026, 12, 1), date(2026, 12, 28), df)
    assert keep.exists() and new.exists() and not old.exists()
    assert N.update_ranges(date(2026, 12, 18), date(2027, 1, 4), 90) == [(date(2026, 12, 1), date(2027, 1, 4))]


def test_only_one_run_at_a_time(tmp_path):
    f = tmp_path / "running.lock"
    assert D.take_lock(f) and not D.take_lock(f)
    old = datetime(2020, 1, 1).timestamp()
    os.utime(f, (old, old))
    assert D.take_lock(f)


def test_announced_split_waits_for_its_ex_date():
    acts = pd.DataFrame({"symbol": ["A", "B"], "ex_date": pd.to_datetime(["2026-12-24", "2027-01-08"])})
    assert P.in_effect(acts, pd.Timestamp("2026-12-24"))["symbol"].tolist() == ["A"]
    assert P.in_effect(acts, pd.Timestamp("2027-01-08"))["symbol"].tolist() == ["A", "B"]


def test_missing_sessions_skips_holidays_and_weekends(cal):
    got = D.missing_sessions(cal, date(2026, 12, 23), date(2026, 12, 28))
    assert got == [date(2026, 12, 24), date(2026, 12, 28)]
    assert D.missing_sessions(cal, date(2026, 12, 28), date(2026, 12, 28)) == []


def save_flows(root, folder, shown):
    f = root / folder / "flows" / "fii_dii.csv"
    f.parent.mkdir(parents=True)
    f.write_text("fetched_at,buyValue,category,date,netValue,sellValue\n"
                 f"x,15,DII,{shown},5,10\nx,20,FII/FPI,{shown},-4,24\n")


def test_watchlist_fii_used_only_for_its_own_day(tmp_path, cal):
    save_flows(tmp_path, "2026-12-23", "23-Dec-2026")
    save_flows(tmp_path, "2026-12-24", "23-Dec-2026")          # the page still showed the day before
    w = W.Watchlist(tmp_path, tmp_path / "cache", None)
    new = w.fii_dii([date(2026, 12, 23), date(2026, 12, 24)])
    assert new["date"].tolist() == ["2026-12-23"] and new["fii_net"].tolist() == [-4]
    f = tmp_path / "daily.csv"
    f.write_text("date,fii_buy,fii_sell,fii_net,dii_buy,dii_sell,dii_net,available_ist,first_india_session,source\n"
                 "2026-12-22,1,1,0,1,1,0,2026-12-22 19:00,2026-12-23,moneycontrol\n")
    D.add_fii_rows(f, w.fii_dii([date(2026, 12, 23)]).assign(date="2026-12-24"), cal)
    d = pd.read_csv(f)
    assert d["first_india_session"].tolist() == ["2026-12-23", "2026-12-28"] and d["dii_sell"].iloc[1] == 10


def test_watchlist_news_is_added_once(tmp_path):
    for day, urls in (("2026-12-10", ["a"]), ("2026-12-11", ["a", "b"])):
        (tmp_path / day).mkdir()
        (tmp_path / day / "news_articles.csv").write_text(
            "symbol,published_at,url\n" + "".join(f"X,2026-12-09 01:00:00,{u}\n" for u in urls))
        t = datetime.fromisoformat(day + "T20:00").timestamp()
        os.utime(tmp_path / day / "news_articles.csv", (t, t))
    w, out = W.Watchlist(tmp_path, tmp_path / "cache", None), tmp_path / "news" / "all.csv"
    assert w.news(out, date(2026, 12, 14)) == {"days_added": ["2026-12-10", "2026-12-11"], "articles": 2}
    assert pd.read_csv(out)["first_seen_ist"].tolist() == ["2026-12-10 20:00", "2026-12-11 20:00"]
    assert w.news(out, date(2026, 12, 14)) == {"days_added": [], "articles": 2}


def test_a_short_reply_from_the_paged_feed_loses_nothing(tmp_path):
    one = pd.DataFrame({"symbol": ["A", "B"], "v": [1.0, None]})
    one.to_csv(tmp_path / "20260101_20261227.csv", index=False)
    two = pd.DataFrame({"symbol": ["A", "C"], "v": [1.0, 3.0]})
    assert H.with_saved(two, tmp_path, date(2026, 1, 1))["symbol"].tolist() == ["A", "B", "C"]
    assert len(H.with_saved(two, tmp_path, date(2025, 1, 1))) == 2
