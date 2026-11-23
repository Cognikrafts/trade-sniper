"""Regression tests for the review fixes (stuck FILED, period mapping, late XBRL links, download
retry, late-filer polling, empty-source fallback, BOM handling, locked CLI commands)."""
from datetime import date, timedelta

import pytest

from pipeline import cli
from pipeline.config import Config, DeadlineConfig, PollingConfig
from pipeline.runner import looks_like_xbrl
from pipeline.sources.base import BoardMeeting, FilingRef
from pipeline.store import Store
from pipeline.tracker import S, plan
from tests.test_pipeline_e2e import QE, FakeSource, build, t
from tests.xbrl_factory import make_xbrl

pc, dc = PollingConfig(), DeadlineConfig()
DL = date(2026, 11, 14)


# --------------------------------------------------------------- 1. FILED escape hatch
def test_filed_stalled_falls_back_to_deadline_logic():
    st, nxt = plan(S.FILED, None, DL, t(2026, 11, 15, 8), pc, dc, filed_stalled=True)
    assert st == S.OVERDUE and nxt is not None
    st, _ = plan(S.FILED, None, DL, t(2026, 11, 30, 8), pc, dc, filed_stalled=True)
    assert st == S.MISSED


def test_filed_times_out_and_waits_normally():
    since = t(2026, 11, 6, 18)
    assert plan(S.FILED, None, DL, t(2026, 11, 7, 9), pc, dc, filed_since=since)[0] == S.FILED
    st, _ = plan(S.FILED, date(2026, 11, 6), DL, t(2026, 11, 7, 19), pc, dc, filed_since=since)
    assert st == S.WATCHING


def test_dead_download_unsticks_event(tmp_path):
    nse = FakeSource("nse")
    pipe, store, clock = build(tmp_path, [nse])
    pipe.cfg.max_download_attempts, pipe.cfg.download_give_up_hours = 2, 0
    pipe.tick()
    nse.filings.append(FilingRef("nse", "AAA", t(2026, 11, 6, 17, 45), xbrl_url="fake://gone.xml",
                                 source_filing_id="G"))
    clock.now = t(2026, 11, 6, 18, 0)
    store.update_event("AAA", QE, next_poll_at=clock.now)
    pipe.tick()                                             # attempt 1 fails -> FILED
    assert store.get_event("AAA", QE)["status"] == S.FILED
    clock.now = t(2026, 11, 6, 19, 0)
    pipe.tick()                                             # attempt 2 -> DEAD -> stalled
    assert store.filings_by_status("DEAD")
    assert store.get_event("AAA", QE)["status"] != S.FILED
    assert store.alerts("FILED_STALLED")
    clock.now = t(2026, 11, 15, 8)
    pipe.tick()
    assert store.get_event("AAA", QE)["status"] == S.OVERDUE   # deadline logic applies again


def test_parse_failed_unsticks_event(tmp_path):
    nse = FakeSource("nse")
    pipe, store, clock = build(tmp_path, [nse])
    pipe.cfg.max_parse_attempts = 1
    pipe.tick()
    nse.filings.append(FilingRef("nse", "AAA", t(2026, 11, 6, 17, 45), xbrl_url="fake://p.xml", source_filing_id="P"))
    nse.files["fake://p.xml"] = b"<xbrli:xbrl xmlns:xbrli='http://www.xbrl.org/2003/instance'/>"   # no period
    clock.now = t(2026, 11, 6, 18, 0)
    store.update_event("AAA", QE, next_poll_at=clock.now)
    pipe.tick()
    assert store.filings_by_status("PARSE_FAILED")
    assert store.get_event("AAA", QE)["status"] != S.FILED


# --------------------------------------------------------- 2. period-less filing mapping
def test_periodless_filing_maps_to_quarter_before_filing(tmp_path):
    """Q4 and Q1 events both exist; a period-less Q4 listing (e.g. via backfill) must hit Q4,
    not the newest event (Q1)."""
    nse = FakeSource("nse")
    pipe, store, clock = build(tmp_path, [nse])
    clock.now = t(2026, 5, 20, 8)
    pipe.tick()                                             # seeds Q4 (Mar 31)
    clock.now = t(2026, 7, 2, 8)
    pipe.tick()                                             # seeds Q1 (Jun 30)
    q4, q1 = date(2026, 3, 31), date(2026, 6, 30)
    assert store.get_event("AAA", q4) and store.get_event("AAA", q1)
    nse.filings.append(FilingRef("nse", "AAA", t(2026, 5, 29, 17, 0), pdf_url="https://x/late.pdf",
                                 source_filing_id="L"))
    pipe.register(nse.filings, clock.now)
    assert store.get_event("AAA", q4)["status"] == S.FILED
    assert store.get_event("AAA", q1)["status"] == S.PENDING


# --------------------------------------------------------- 3. XBRL link appears later
def test_xbrl_link_added_after_first_sighting(tmp_path):
    nse = FakeSource("nse")
    pipe, store, clock = build(tmp_path, [nse])
    pipe.tick()
    ref = FilingRef("nse", "AAA", t(2026, 11, 6, 17, 45), xbrl_url=None, source_filing_id="N7")
    nse.filings.append(ref)
    clock.now = t(2026, 11, 6, 18, 0)
    store.update_event("AAA", QE, next_poll_at=clock.now)
    pipe.tick()
    assert store.filings_by_status("AWAITING_XBRL")
    ref.xbrl_url = "fake://late.xml"                        # NSE fills the link in later
    nse.files["fake://late.xml"] = make_xbrl("AAA")
    clock.now = t(2026, 11, 6, 19, 0)
    store.update_event("AAA", QE, next_poll_at=clock.now)
    out = pipe.tick()
    assert out["sweep"]["new"] == 1 and out["parsed"] == 1
    assert store.get_event("AAA", QE)["status"] == S.DONE


def test_insert_filing_fills_gaps_without_overwriting(tmp_path):
    store = Store(str(tmp_path / "db.sqlite"))
    ref = FilingRef("nse", "AAA", t(2026, 11, 6, 17), source_filing_id="Z", filed_at_estimated=True)
    assert store.insert_filing(ref, t(2026, 11, 6, 17)) == "new"
    assert store.insert_filing(ref, t(2026, 11, 6, 17)) is None
    ref2 = FilingRef("nse", "AAA", t(2026, 11, 6, 16, 30), source_filing_id="Z", basis="consolidated")
    store.insert_filing(ref2, t(2026, 11, 6, 18))
    row = store.filing(ref.key)
    assert row["basis"] == "consolidated" and row["filed_at"].startswith("2026-11-06T16:30")
    assert row["filed_at_estimated"] == 0


# ------------------------------------------------------- 4. download retry / counters
def test_download_backoff_and_time_based_dead(tmp_path):
    nse = FakeSource("nse")
    pipe, store, clock = build(tmp_path, [nse])
    pipe.tick()
    nse.filings.append(FilingRef("nse", "AAA", t(2026, 11, 6, 17, 45), xbrl_url="fake://slow.xml",
                                 source_filing_id="SL"))
    clock.now = t(2026, 11, 6, 18, 0)
    store.update_event("AAA", QE, next_poll_at=clock.now)
    for _ in range(20):                                     # many ticks in quick succession
        pipe.tick()
        clock.now += timedelta(minutes=5)
    row = store.filings_by_status("DISCOVERED")[0]
    assert row["attempts"] < 8                              # backoff: not one attempt per tick
    nse.files["fake://slow.xml"] = make_xbrl("AAA")         # file arrives hours later
    clock.now = t(2026, 11, 7, 2, 0)
    pipe.tick()
    assert store.get_event("AAA", QE)["status"] == S.DONE
    assert not store.filings_by_status("DEAD")


def test_parse_counter_independent_of_download_counter(tmp_path):
    store = Store(str(tmp_path / "db.sqlite"))
    ref = FilingRef("nse", "AAA", t(2026, 11, 6, 17), source_filing_id="C")
    store.insert_filing(ref, t(2026, 11, 6, 17))
    for _ in range(5):
        store.bump_attempts(ref.key, "dl")
    assert store.bump_attempts(ref.key, "parse", column="parse_attempts") == 1


def test_old_database_is_migrated(tmp_path):
    import sqlite3
    p = str(tmp_path / "old.sqlite")
    con = sqlite3.connect(p)
    con.executescript("CREATE TABLE events(symbol TEXT, period_end TEXT, status TEXT, meeting_date TEXT, "
                      "expected_date TEXT, deadline TEXT, next_poll_at TEXT, partial_since TEXT, "
                      "last_change TEXT, note TEXT, PRIMARY KEY(symbol, period_end));"
                      "CREATE TABLE filings(filing_key TEXT PRIMARY KEY, source TEXT, symbol TEXT, "
                      "period_end TEXT, basis TEXT, filed_at TEXT, filed_at_estimated INTEGER, xbrl_url TEXT, "
                      "pdf_url TEXT, is_revision INTEGER, source_filing_id TEXT, raw_sha TEXT, status TEXT, "
                      "attempts INTEGER DEFAULT 0, last_error TEXT, parser TEXT, discovered_at TEXT, meta TEXT);")
    con.close()
    s = Store(p)
    cols = {r["name"] for r in s.conn.execute("PRAGMA table_info(filings)")}
    assert {"parse_attempts", "next_attempt_at"} <= cols
    assert "filed_since" in {r["name"] for r in s.conn.execute("PRAGMA table_info(events)")}


# ------------------------------------------------------- 5. late filer fast polling
def test_meeting_after_deadline_still_fast_polls():
    meeting = date(2026, 11, 20)                            # after the Nov 14 deadline
    st, nxt = plan(S.OVERDUE, meeting, DL, t(2026, 11, 20, 13, 0), pc, dc)
    assert st == S.OVERDUE and nxt == t(2026, 11, 20, 13, 10)
    st, nxt = plan(S.OVERDUE, meeting, DL, t(2026, 11, 18, 8, 0), pc, dc)
    assert nxt == t(2026, 11, 20, 9, 0)                     # wakes up for the meeting day
    st, nxt = plan(S.MISSED, date(2026, 12, 5), DL, t(2026, 12, 5, 13, 0), pc, dc)
    assert st == S.MISSED and nxt == t(2026, 12, 5, 13, 10)


def test_rescheduled_meeting_applies_to_missed_and_filed(tmp_path):
    nse = FakeSource("nse")
    pipe, store, clock = build(tmp_path, [nse])
    pipe.tick()
    store.update_event("AAA", QE, status=S.MISSED)
    nse.meetings.append(BoardMeeting("AAA", date(2026, 11, 6), "Financial Results", "nse"))
    store.set_meta("last_calendar_refresh", t(2026, 1, 1))
    pipe.tick()
    assert store.get_event("AAA", QE)["meeting_date"] == "2026-11-06"


# ------------------------------------------------------- 6. empty primary -> fallback
def test_empty_primary_on_meeting_day_alerts_and_falls_back(tmp_path):
    nse, bse = FakeSource("nse"), FakeSource("bse")
    nse.meetings.append(BoardMeeting("AAA", date(2026, 11, 5), "Financial Results", "nse"))
    pipe, store, clock = build(tmp_path, [nse, bse])
    pipe.tick()
    bse.filings.append(FilingRef("bse", "AAA", t(2026, 11, 5, 17, 40), pdf_url="https://x/a.pdf",
                                 source_filing_id="B9"))
    clock.now = t(2026, 11, 6, 8, 0)
    store.update_event("AAA", QE, next_poll_at=clock.now)
    out = pipe.tick()
    assert store.alerts("SOURCE_EMPTY")
    assert out["sweep"]["source"] == "bse" and out["sweep"]["new"] == 1
    assert not store.alerts("ALL_SOURCES_DOWN")


def test_empty_everywhere_is_not_an_outage(tmp_path):
    nse = FakeSource("nse")
    pipe, store, clock = build(tmp_path, [nse])
    out = pipe.tick()                                       # no meetings -> empty is normal
    assert out["sweep"]["source"] == "nse"
    assert not store.alerts("SOURCE_EMPTY") and not store.alerts("ALL_SOURCES_DOWN")


# ------------------------------------------------------------------- 7. BOM handling
def test_xbrl_sniff_tolerates_bom_and_utf16():
    x = make_xbrl("AAA")
    assert looks_like_xbrl(b"\xef\xbb\xbf" + x)
    assert looks_like_xbrl(x.decode().encode("utf-16"))
    assert not looks_like_xbrl(b"\xef\xbb\xbf<html>blocked</html>")


def test_csv_with_bom(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "u.csv").write_bytes(b"\xef\xbb\xbfsymbol,isin,bse_code,name,fy_end_month\r\nAAA,,500001,A,\r\n")
    (tmp_path / "h.csv").write_bytes(b"\xef\xbb\xbfdate,description\r\n2026-11-09,Holiday\r\n")
    cli.main(["load-universe", "u.csv"])
    assert Store("data/pipeline.db").company("AAA")["bse_code"] == "500001"
    assert cli.load_holidays("h.csv") == [date(2026, 11, 9)]


# ------------------------------------------------------------------- 8. locked commands
@pytest.mark.parametrize("argv", [["reparse"], ["reconcile"],
                                  ["backfill", "--from", "2026-11-01", "--to", "2026-11-02"]])
def test_maintenance_commands_respect_lock(tmp_path, monkeypatch, argv):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "tick.lock").write_text("123")
    with pytest.raises(SystemExit, match="another tick is running"):
        cli.main(argv)


# --------------------------------------------------------------------- 9. jugaad default
def test_jugaad_off_by_default():
    assert Config().use_jugaad is False
