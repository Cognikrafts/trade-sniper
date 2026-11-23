"""Reference snapshot (pipeline/refdata): parsers, fail-closed snapshot, retries, manual override,
CLI and the VM config. Fully offline: fake sources serve small synthetic NSE-style files."""
import io
import json
import os
import zipfile
from datetime import date

import pytest

from pipeline import cli
from pipeline.alerts import Alerts
from pipeline.config import Config, load_config
from pipeline.http import FetchError
from pipeline.refdata import DATASETS, RefDataBuilder, load_snapshot, status, trade_dates
from pipeline.refdata import parse, snapshot
from pipeline.schema_guard import SchemaDrift
from pipeline.sources.base import BoardMeeting
from pipeline.store import Store
from pipeline.timeutil import TradingCalendar
from tests.test_pipeline_e2e import t

TRADE = date(2026, 11, 23)          # Monday
EOD = date(2026, 11, 20)            # previous Friday
N = 3                               # synthetic rows per file


@pytest.fixture(autouse=True)
def small_min_rows(monkeypatch):
    """Real files have thousands of rows; the synthetic ones have N."""
    monkeypatch.setattr(snapshot, "MIN_ROWS", {k: (min(v, N) if v else 0) for k, v in snapshot.MIN_ROWS.items()})


def syms():
    return [f"S{i}" for i in range(N)]


# ----------------------------------------------------------- sample files --
def udiff_bhav(d=EOD, series="EQ"):
    head = ("TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,FininstrmActlXpryDt,"
            "StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,PrvsClsgPric,UndrlygPric,"
            "SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,SsnId,NewBrdLotQty,"
            "Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4")
    rows = [f"{d.isoformat()},{d.isoformat()},CM,NSE,STK,{i},INE00{i}A01010,S{i},{series},,,,,Name {i},"
            f"100,110,95,{105 + i},105,101,,105,,,1000,{1e8 + i},50,F1,1,,,,," for i in range(N)]
    rows.append(f"{d.isoformat()},{d.isoformat()},CM,NSE,STK,99,INE099A01010,BONDX,N1,,,,,Bond,1,1,1,1,1,1,,1,,,1,1,1,F1,1,,,,,")
    return (head + "\n" + "\n".join(rows) + "\n").encode()


def zipped(raw: bytes, name="bhav.csv") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, raw)
    return buf.getvalue()


def legacy_bhav():
    head = ("SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, CLOSE_PRICE, "
            "AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER")
    rows = [f"S{i}, EQ, 20-Nov-2026, 101, 100, 110, 95, 105, {105 + i}, 104, 1000, 1000.5, 50, 500, 50"
            for i in range(N)]
    return (head + "\n" + "\n".join(rows) + "\n").encode()


def high_low():
    lines = ['"Disclaimer - The Data provided in the adjusted 52 week high and adjusted 52 week low columns..."',
             '"Effective for 20-Nov-2026"',
             '"SYMBOL","SERIES","Adjusted 52_Week_High","52_Week_High_Date","Adjusted 52_Week_Low","52_Week_Low_DT"']
    lines += [f'"S{i}","EQ","{200 + i}","15-JAN-2026","{90 + i}","10-MAR-2026"' for i in range(N)]
    lines.append('"BONDX","N1","1","15-JAN-2026","1","10-MAR-2026"')
    return ("\n".join(lines) + "\n").encode()


def bands():
    rows = [f"S{i},EQ,Name {i},20," for i in range(N - 1)] + [f"S{N - 1},BE,Name,5,"]
    return ("Symbol,Series,Security Name,Band,Remarks\n" + "\n".join(rows) + "\nETFX,EQ,Etf,No Band,\n").encode()


def equity_list():
    rows = [f"S{i},Name {i},EQ,01-JAN-2000,10,1,INE00{i}A01010,10" for i in range(N)]
    return ("SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE\n"
            + "\n".join(rows) + "\n").encode()


def asm():
    return json.dumps({"longterm": {"data": [{"symbol": "S1", "isin": "INE001A01010", "asmSurvIndicator": "Stage I"}]},
                       "shortterm": {"data": [{"symbol": "S2", "isin": "INE002A01010", "asmSurvIndicator": "Stage II"}]}}
                      ).encode()


def corp_actions():
    return json.dumps([
        {"symbol": "S0", "series": "EQ", "subject": "Bonus 1:1", "exDate": "25-Nov-2026", "recDate": "25-Nov-2026",
         "isin": "INE000A01010"},
        {"symbol": "S1", "series": "EQ",
         "subject": "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Re 1/- Per Share",
         "exDate": "01-Dec-2026", "isin": "INE001A01010"},
        {"symbol": "S2", "series": "EQ", "subject": "Interim Dividend - Rs 5 Per Share", "exDate": "24-Nov-2026"},
    ]).encode()


class FakeRefSources:
    """Stands in for NseRefSources; each dataset can be made to fail."""

    def __init__(self):
        self.fail, self.calls = set(), []
        self.files = {"bhavcopy": zipped(udiff_bhav()), "high_low_52w": high_low(), "price_bands": bands(),
                      "equity_list": equity_list(), "asm": asm(), "gsm": b"[]", "esm": b'{"data": []}',
                      "suspended": b"Symbol,Company,Date of Suspension\r\nVIKASHMET,Vikash Metal,16-Jul-12\r\n",
                      "corporate_actions": corp_actions()}

    def _get(self, name, *a):
        self.calls.append(name)
        if name in self.fail:
            raise FetchError(f"{name}: HTTP 403")
        return self.files[name], f"https://fake/{name}"

    def bhavcopy(self, eod):
        assert eod == EOD
        return self._get("bhavcopy")

    def high_low_52w(self, eod):
        return self._get("high_low_52w")

    def price_bands(self, d):
        return self._get("price_bands")

    def equity_list(self, d):
        return self._get("equity_list")

    def surveillance(self, which, d):
        return self._get(which)

    def suspended(self, d):
        return self._get("suspended")

    def corporate_actions(self, d, back, ahead):
        return self._get("corporate_actions")


class FakeBoard:
    def __init__(self):
        self.fail = False

    def board_meetings(self, f, to):
        if self.fail:
            raise FetchError("board meetings: HTTP 401")
        return [BoardMeeting("S0", date(2026, 11, 26), "Financial Results", "nse"),
                BoardMeeting("S1", date(2026, 11, 27), "Fund raising", "nse")]


def builder(tmp_path, src=None, board=None, alerts=True):
    cfg = Config(db_path=str(tmp_path / "db.sqlite"))
    cfg.refdata.out_dir = str(tmp_path / "refdata")
    cfg.refdata.manual_dir = str(tmp_path / "refdata" / "manual")
    store = Store(cfg.db_path)
    cal = TradingCalendar([date(2026, 12, 25)])
    b = RefDataBuilder(cfg, cal, store=store, alerts=Alerts(store) if alerts else None,
                       sources=src or FakeRefSources(), board_source=board or FakeBoard(),
                       clock=lambda: t(2026, 11, 23, 8, 5))
    return b, cfg, store


# ------------------------------------------------------------------ parsers --
def test_udiff_bhavcopy_zip_filters_series_and_reads_values():
    rows = parse.parse_bhavcopy(zipped(udiff_bhav()))
    assert [r["symbol"] for r in rows] == syms()                       # N1 bond series dropped
    r = rows[1]
    assert r["close"] == 106 and r["prev_close"] == 101 and r["traded_value"] == 1e8 + 1
    assert r["isin"] == "INE001A01010" and r["date"] == "2026-11-20"


def test_legacy_bhavcopy_turnover_in_lakhs():
    rows = parse.parse_bhavcopy(legacy_bhav())
    assert rows[0]["traded_value"] == pytest.approx(1000.5e5) and rows[0]["date"] == "2026-11-20"


def test_52w_skips_disclaimer_lines():
    rows = parse.parse_52w(high_low())
    assert [r["symbol"] for r in rows] == syms()
    assert rows[2]["high_52w"] == 202 and rows[2]["high_52w_date"] == "2026-01-15"


def test_price_bands_numeric_and_no_band():
    rows = {r["symbol"]: r for r in parse.parse_price_bands(bands())}
    assert rows["S0"]["band_pct"] == 20 and rows[f"S{N - 1}"]["band_pct"] == 5
    assert rows["ETFX"]["band_pct"] is None and rows["ETFX"]["no_band"]


def test_equity_list_tolerates_spaces_in_header():
    rows = parse.parse_equity_list(equity_list())
    assert rows[0] == {"symbol": "S0", "isin": "INE000A01010", "name": "Name 0", "series": "EQ",
                       "listed": "2000-01-01", "face_value": 10.0, "lot": 1.0}


def test_surveillance_nested_groups():
    rows = parse.parse_surveillance(asm(), "asm")
    assert {(r["symbol"], r["stage"], r["group"]) for r in rows} == {("S1", "Stage I", "longterm"),
                                                                     ("S2", "Stage II", "shortterm")}
    assert parse.parse_surveillance(b"[]", "gsm") == [] and parse.parse_surveillance(b'{"data": []}', "esm") == []


def test_corporate_action_kinds_and_blackout_flag():
    rows = {r["symbol"]: r for r in parse.parse_corporate_actions(corp_actions())}
    assert (rows["S0"]["kind"], rows["S0"]["blackout"], rows["S0"]["ex_date"]) == ("BONUS", True, "2026-11-25")
    assert (rows["S1"]["kind"], rows["S1"]["blackout"]) == ("SPLIT", True)
    assert (rows["S2"]["kind"], rows["S2"]["blackout"]) == ("DIVIDEND", False)


def test_format_changes_fail_loudly():
    with pytest.raises(SchemaDrift):
        parse.parse_bhavcopy(b"<html>Access Denied</html>")
    with pytest.raises(SchemaDrift):
        parse.parse_52w(b"SYMBOL,SERIES,Something\nA,EQ,1\n")              # adjusted high column gone
    with pytest.raises(SchemaDrift):
        parse.parse_corporate_actions(b"<html>challenge</html>")
    with pytest.raises(SchemaDrift):
        parse.parse_corporate_actions(json.dumps([{"sym": "A", "subject": "Bonus"}]).encode())


def test_52w_real_header_and_dash_values():
    raw = ('"Disclaimer - adjusted for corporate actions"\n"Effective for 20-Nov-2026"\n'
           '"SYMBOL","SERIES","Adjusted_52_Week_High","52_Week_High_Date","Adjusted_52_Week_Low","52_Week_Low_DT"\n'
           '"RELIANCE","EQ","1611.8","05-JAN-2026","1152.2","13-OCT-2026"\n"1STCUS$","EQ","-","-","-","-"\n').encode()
    rows = parse.parse_52w(raw)
    assert rows[0] == {"symbol": "RELIANCE", "series": "EQ", "high_52w": 1611.8, "high_52w_date": "2026-01-05",
                       "low_52w": 1152.2, "low_52w_date": "2026-10-13"}
    assert rows[1]["high_52w"] is None


def test_board_meeting_intimation_uses_description():
    from pipeline.config import HttpConfig
    from pipeline.sources.nse import NSESource

    class Sess:
        def get(self, url, params=None, expect="json", headers=None):
            return [{"bm_symbol": "AAA", "bm_date": "26-Nov-2026", "bm_purpose": "Board Meeting Intimation",
                     "bm_desc": "AAA Ltd has informed the Exchange about Board Meeting to be held on 26-Nov-2026 "
                                "to consider Financial Results"},
                    {"bm_symbol": "BBB", "bm_date": "26-Nov-2026", "bm_purpose": "Board Meeting Intimation",
                     "bm_desc": "BBB Ltd ... to consider Dividend."},
                    {"bm_symbol": "CCC", "bm_date": "27-Nov-2026", "bm_purpose": "Financial Results",
                     "bm_desc": "CCC Ltd ... results"}]

    meetings = NSESource(HttpConfig(), session=Sess()).board_meetings(date(2026, 11, 20), date(2026, 12, 20))
    rows = {r["symbol"]: r for r in parse.board_meeting_rows(meetings)}
    assert rows["AAA"]["results"] and not rows["BBB"]["results"] and rows["CCC"]["results"]
    assert rows["CCC"]["purpose"] == "Financial Results"


def test_suspended_archive_csv_two_digit_year():
    rows = parse.parse_suspended(b"Symbol,Company,Date of Suspension\r\nVIKASHMET,Vikash Metal,16-Jul-12\r\n")
    assert rows == [{"symbol": "VIKASHMET", "isin": None, "date": "2012-07-16", "reason": None}]


def test_trade_and_eod_dates_skip_weekend_and_holiday():
    cal = TradingCalendar([date(2026, 11, 20)])
    assert trade_dates(cal, TRADE) == (TRADE, date(2026, 11, 19))           # Fri holiday -> Thu
    assert trade_dates(TradingCalendar(), date(2026, 11, 24)) == (date(2026, 11, 24), TRADE)


# ----------------------------------------------------------------- snapshot --
def test_complete_snapshot_written_atomically_with_status(tmp_path):
    b, cfg, store = builder(tmp_path)
    out = b.build(TRADE)
    assert out["complete"] and out["failed"] == []
    snap = load_snapshot(cfg.refdata.out_dir, TRADE)
    assert snap["meta"]["complete"] and snap["meta"]["eod_date"] == "2026-11-20"
    assert set(snap["datasets"]) == set(DATASETS) and all(s["ok"] for s in snap["datasets"].values())
    assert [m["results"] for m in snap["data"]["board_meetings"]] == [True, False]
    assert not os.path.exists(snapshot.snapshot_path(cfg.refdata.out_dir, TRADE) + ".tmp")
    rows = store.conn.execute("SELECT dataset, ok FROM refdata_status WHERE trade_date=?", ("2026-11-23",)).fetchall()
    assert len(rows) == len(DATASETS) and all(r["ok"] for r in rows)
    codes = [r["code"] for r in store.alerts(limit=10)]
    assert "REFDATA_COMPLETE" in codes


def test_any_failure_makes_snapshot_incomplete_then_retry_fetches_only_failed(tmp_path):
    src, board = FakeRefSources(), FakeBoard()
    src.fail, board.fail = {"asm", "corporate_actions"}, True
    b, cfg, store = builder(tmp_path, src, board)
    out = b.build(TRADE)
    assert not out["complete"] and out["failed"] == ["asm", "board_meetings", "corporate_actions"]
    snap = load_snapshot(cfg.refdata.out_dir, TRADE)
    assert snap["meta"]["complete"] is False and "403" in snap["datasets"]["asm"]["error"]
    alert = next(r for r in store.alerts(limit=10) if r["code"] == "REFDATA_INCOMPLETE")
    assert alert["level"] == "ERROR" and "no new buys" in alert["message"]

    src.fail, board.fail, src.calls = set(), False, []
    out = b.build(TRADE)                                              # next timer run
    assert out["complete"]
    assert sorted(src.calls) == ["asm", "corporate_actions"]            # ok datasets kept, not refetched
    assert b.build(TRADE)["skipped"] == "already complete"


def test_stale_bhavcopy_is_rejected(tmp_path):
    src = FakeRefSources()
    src.files["bhavcopy"] = zipped(udiff_bhav(d=date(2026, 11, 19)))   # yesterday's file served again
    b, cfg, _ = builder(tmp_path, src)
    out = b.build(TRADE)
    assert "bhavcopy" in out["failed"]
    assert "stale" in load_snapshot(cfg.refdata.out_dir, TRADE)["datasets"]["bhavcopy"]["error"]


def test_too_few_rows_is_a_failure(tmp_path, monkeypatch):
    monkeypatch.setitem(snapshot.MIN_ROWS, "equity_list", 500)
    b, cfg, _ = builder(tmp_path)
    assert "equity_list" in b.build(TRADE)["failed"]


def test_manual_override_beats_blocked_source(tmp_path):
    src, board = FakeRefSources(), FakeBoard()
    src.fail, board.fail = {"asm"}, True
    b, cfg, _ = builder(tmp_path, src, board)
    os.makedirs(cfg.refdata.manual_dir)
    with open(os.path.join(cfg.refdata.manual_dir, "asm_2026-11-23.json"), "wb") as fh:
        fh.write(asm())
    with open(os.path.join(cfg.refdata.manual_dir, "board_meetings_2026-11-23.csv"), "w") as fh:
        fh.write("symbol,date,purpose\nS0,2026-11-26,Quarterly Results\n")
    out = b.build(TRADE)
    assert out["complete"] and "asm" not in src.calls
    snap = load_snapshot(cfg.refdata.out_dir, TRADE)
    assert snap["datasets"]["asm"]["source"] == "manual"
    assert snap["data"]["board_meetings"] == [{"symbol": "S0", "date": "2026-11-26",
                                               "purpose": "Quarterly Results", "results": True}]


def test_dry_run_writes_nothing(tmp_path):
    b, cfg, store = builder(tmp_path)
    out = b.build(TRADE, dry_run=True)
    assert out["complete"] and not os.path.exists(cfg.refdata.out_dir)
    assert store.conn.execute("SELECT COUNT(*) FROM refdata_status").fetchone()[0] == 0


def test_missing_holiday_year_is_flagged(tmp_path):
    b, cfg, store = builder(tmp_path)
    b.cal = TradingCalendar([date(2025, 12, 25)])
    b.build(TRADE)
    assert load_snapshot(cfg.refdata.out_dir, TRADE)["meta"]["holidays_missing_for_year"] is True
    assert "HOLIDAYS_MISSING" in [r["code"] for r in store.alerts(limit=10)]


def test_old_snapshots_cleaned_up(tmp_path):
    b, cfg, _ = builder(tmp_path)
    os.makedirs(cfg.refdata.out_dir)
    old = snapshot.snapshot_path(cfg.refdata.out_dir, date(2026, 9, 1))
    open(old, "w").write("{}")
    b.build(TRADE)
    assert not os.path.exists(old)


def test_status_helper(tmp_path):
    b, cfg, _ = builder(tmp_path)
    assert status(cfg, TRADE) == {"trade_date": "2026-11-23", "exists": False, "complete": False}
    b.build(TRADE)
    s = status(cfg, TRADE)
    assert s["complete"] and s["datasets"]["bhavcopy"]["rows"] == N


# ---------------------------------------------------------------------- CLI --
def test_cli_refdata_and_status(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr("pipeline.refdata.snapshot.NseRefSources", lambda http_cfg: FakeRefSources())
    monkeypatch.setattr("pipeline.refdata.snapshot.NSESource", lambda http_cfg, session=None: FakeBoard())
    monkeypatch.setattr("pipeline.cli.now_ist", lambda: t(2026, 11, 23, 8, 5))
    with pytest.raises(SystemExit, match="unknown dataset"):
        cli.main(["refdata", "--only", "nope"])
    with pytest.raises(SystemExit):
        cli.main(["refdata-status"])                                   # nothing yet -> exit 1
    cli.main(["refdata", "--date", "2026-11-23"])
    cli.main(["refdata-status", "--date", "2026-11-23"])               # complete -> no exit
    assert os.path.exists(tmp_path / "data" / "refdata" / "reference_snapshot_2026-11-23.json")


def test_cli_refdata_exits_nonzero_when_incomplete(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    src = FakeRefSources()
    src.fail = {"gsm"}
    monkeypatch.setattr("pipeline.refdata.snapshot.NseRefSources", lambda http_cfg: src)
    monkeypatch.setattr("pipeline.refdata.snapshot.NSESource", lambda http_cfg, session=None: FakeBoard())
    with pytest.raises(SystemExit) as e:
        cli.main(["refdata", "--date", "2026-11-23"])
    assert e.value.code == 1


# --------------------------------------------------------------- VM config --
def test_vm_config_loads_and_disables_scoring():
    path = os.path.join(os.path.dirname(__file__), "..", "config.vm.yaml")
    cfg = load_config(path)
    assert not cfg.scores.enabled and not cfg.fundamentals.enabled and not cfg.rank.enabled
    assert cfg.db_path.startswith("/var/lib/nse_data/") and cfg.refdata.out_dir == "/var/lib/nse_data/refdata"
    assert cfg.holidays_file == "/etc/trade-sniper/holidays.csv"
    assert tuple(cfg.polling.baseline_sweep_times) == ("08:05", "17:15")
