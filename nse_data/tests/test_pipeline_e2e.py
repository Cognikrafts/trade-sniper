from datetime import date, datetime
import pandas as pd
import pytest
from pipeline.alerts import Alerts
from pipeline.config import Config
from pipeline.http import FetchError, NotFound
from pipeline.normalize import load_facts, point_in_time
from pipeline.parser import CompositeParser
from pipeline.rawstore import RawStore
from pipeline.runner import Pipeline
from pipeline.sources.base import BoardMeeting, FilingRef, Source
from pipeline.store import Store
from pipeline.timeutil import IST, TradingCalendar
from pipeline.tracker import S
from tests.xbrl_factory import make_xbrl

QE = date(2026, 9, 30)


def t(*a):
    return datetime(*a, tzinfo=IST)


class FakeSource(Source):
    def __init__(self, name):
        self.name, self.meetings, self.filings, self.files, self.fail = name, [], [], {}, False

    def board_meetings(self, f, to):
        if self.fail:
            raise FetchError(f"{self.name} down")
        return [m for m in self.meetings if f <= m.meeting_date <= to]

    def result_filings(self, f, to):
        if self.fail:
            raise FetchError(f"{self.name} down")
        return [r for r in self.filings if f <= r.filed_at.date() <= to]

    def download(self, url):
        if url not in self.files:
            raise NotFound(url)
        return self.files[url]


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def build(tmp_path, sources):
    cfg = Config(db_path=str(tmp_path / "db.sqlite"), raw_dir=str(tmp_path / "raw"), use_jugaad=False)
    store = Store(cfg.db_path)
    for s in ("AAA", "BBB"):
        store.upsert_company(s)
    clock = Clock(t(2026, 11, 4, 8))
    pipe = Pipeline(cfg, store, RawStore(cfg.raw_dir), sources, CompositeParser(False), TradingCalendar(),
                    Alerts(store), clock=clock)
    return pipe, store, clock


def test_full_results_season(tmp_path):
    nse = FakeSource("nse")
    nse.meetings.append(BoardMeeting("AAA", date(2026, 11, 6), "Financial Results", "nse"))
    pipe, store, clock = build(tmp_path, [nse])

    pipe.tick()                                                         # Nov 4: calendar built
    ev = store.get_event("AAA", QE)
    assert ev["status"] == S.SCHEDULED and ev["next_poll_at"] == "2026-11-06T09:00:00+05:30"
    assert store.get_event("BBB", QE)["status"] == S.PENDING

    nse.filings.append(FilingRef("nse", "AAA", t(2026, 11, 6, 17, 45), xbrl_url="fake://aaa1.xml",
                                 source_filing_id="AAA-1"))
    nse.files["fake://aaa1.xml"] = make_xbrl("AAA")
    clock.now = t(2026, 11, 6, 18, 0)                                   # meeting day, results out
    out = pipe.tick()
    assert out["sweep"]["new"] == 1 and out["parsed"] == 1
    assert store.get_event("AAA", QE)["status"] == S.DONE
    pit = point_in_time(load_facts(store), "2026-11-09 10:00")
    npq = pit[(pit.concept == "net_profit") & (pit.period_type == "Q")]
    assert npq["value"].tolist() == [1e9]
    assert npq["usable_from"].iloc[0] == pd.Timestamp("2026-11-09 09:15", tz="Asia/Kolkata")   # Fri eve -> Mon open
    n_facts = len(load_facts(store))

    assert pipe.sweep(clock.now)["new"] == 0                            # idempotent re-sweep
    pipe.download_pending(clock.now); pipe.parse_pending(clock.now)
    assert len(load_facts(store)) == n_facts

    clock.now = t(2026, 11, 15, 8)                                      # past deadline (Nov 14)
    pipe.tick()
    assert store.get_event("BBB", QE)["status"] == S.OVERDUE
    assert store.alerts("OVERDUE")

    nse.filings.append(FilingRef("nse", "AAA", t(2026, 11, 20, 10, 0), xbrl_url="fake://aaa2.xml",
                                 source_filing_id="AAA-2", is_revision=True))
    nse.files["fake://aaa2.xml"] = make_xbrl("AAA", pat=1.1e9, eps=11.0)
    clock.now = t(2026, 11, 20, 23, 45)                                 # revised filing
    pipe.tick()
    assert store.alerts("REVISED_FILING") and not store.alerts("LATE_FILING")
    f = load_facts(store)
    assert point_in_time(f, "2026-11-20 12:00").query("concept=='net_profit' and period_type=='Q'")["value"].tolist() == [1e9]
    assert point_in_time(f, "2026-11-23 10:00").query("concept=='net_profit' and period_type=='Q'")["value"].tolist() == [1.1e9]

    clock.now = t(2026, 11, 30, 8)                                      # deadline + 16 days
    pipe.tick()
    assert store.get_event("BBB", QE)["status"] == S.MISSED
    assert store.alerts("MISSED")


def test_fallback_source_and_late_xbrl(tmp_path):
    nse, bse = FakeSource("nse"), FakeSource("bse")
    nse.fail = True
    pipe, store, clock = build(tmp_path, [nse, bse])
    pipe.tick()
    codes = {a["message"].split(":")[0] for a in store.alerts("SOURCE_FAILED")}
    assert codes == {"nse.board_meetings", "nse.result_filings"}

    bse.filings.append(FilingRef("bse", "AAA", t(2026, 11, 6, 17, 40), pdf_url="https://x/aaa.pdf",
                                 source_filing_id="B1"))
    clock.now = t(2026, 11, 6, 18, 0)
    # make sure a sweep is due
    store.update_event("AAA", QE, next_poll_at=clock.now)
    pipe.tick()
    assert store.get_event("AAA", QE)["status"] == S.FILED                     # detected via BSE
    assert store.filings_by_status("AWAITING_XBRL")

    nse.fail = False                                                           # NSE recovers
    nse.filings.append(FilingRef("nse", "AAA", t(2026, 11, 6, 17, 45), xbrl_url="fake://a.xml",
                                 source_filing_id="N1"))
    clock.now = t(2026, 11, 6, 19, 5)
    pipe.tick()                                    # listing seen, file not yet on archive -> retry later
    assert store.filings_by_status("DISCOVERED") and store.get_event("AAA", QE)["status"] == S.FILED
    nse.files["fake://a.xml"] = make_xbrl("AAA")
    clock.now = t(2026, 11, 6, 20, 10)
    pipe.tick()
    assert store.get_event("AAA", QE)["status"] == S.DONE
    assert store.filings_by_status("SUPERSEDED")


def test_standalone_then_consolidated(tmp_path):
    nse = FakeSource("nse")
    pipe, store, clock = build(tmp_path, [nse])
    pipe.tick()
    nse.filings.append(FilingRef("nse", "AAA", t(2026, 11, 6, 17, 45), xbrl_url="fake://s.xml", source_filing_id="S"))
    nse.files["fake://s.xml"] = make_xbrl("AAA", basis="Standalone", pat=8e8, eps=8.0)
    clock.now = t(2026, 11, 6, 18, 0)
    store.update_event("AAA", QE, next_poll_at=clock.now)
    pipe.tick()
    assert store.get_event("AAA", QE)["status"] == S.PARTIAL
    nse.filings.append(FilingRef("nse", "AAA", t(2026, 11, 6, 18, 30), xbrl_url="fake://c.xml", source_filing_id="C"))
    nse.files["fake://c.xml"] = make_xbrl("AAA")
    clock.now = t(2026, 11, 6, 19, 5)
    pipe.tick()
    assert store.get_event("AAA", QE)["status"] == S.DONE
    pit = point_in_time(load_facts(store), "2026-11-09 10:00")
    assert set(pit["basis"]) == {"consolidated"}


def test_bad_data_goes_to_review(tmp_path):
    nse = FakeSource("nse")
    pipe, store, clock = build(tmp_path, [nse])
    pipe.tick()
    nse.filings.append(FilingRef("nse", "AAA", t(2026, 11, 6, 17, 45), xbrl_url="fake://bad.xml", source_filing_id="X"))
    nse.files["fake://bad.xml"] = make_xbrl("AAA", eps=0.0001)        # EPS inconsistent with profit/shares
    nse.files["fake://bad.xml"] = nse.files["fake://bad.xml"].replace(b"ProfitLossForPeriod", b"SomethingElse")
    clock.now = t(2026, 11, 6, 18, 0)
    store.update_event("AAA", QE, next_poll_at=clock.now)
    pipe.tick()
    assert store.get_event("AAA", QE)["status"] == S.REVIEW
    assert store.alerts("MISSING_CORE")
