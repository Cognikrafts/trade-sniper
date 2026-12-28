import io
import os
import sys
import zipfile
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "steps"))
import nse_archive as A  # noqa: E402
from price_adjust import classify  # noqa: E402

BM = """COMPANY NAME    SYMBOL     : BM DATE    : BM PURPOSE
Tata Consultancy Services Limited TCS : 12-JAN-2027 : Financial Results/Dividend To consider and approve
this is to inform you that a Meeting of the Board of Directors is scheduled
Transwind Infrastructures Limited TRANSWIND : 28-DEC-2026 : Fund Raising/Other business matters
"""
BC = """SERIES,SYMBOL,SECURITY,RECORD_DT,BC_STRT_DT,BC_END_DT,EX_DT,ND_STRT_DT,ND_END_DT,PURPOSE
EQ,CAMLINFINE,CAMLIN FINE,2026-12-18,,,2026-12-18,,,RGHTS 51:290 @PRM RS 73
EQ,OLD,OLD LTD,2026-12-30,,,2026-12-30,,,BONUS 1:1
SM,SMALL,SME LTD,2026-12-30,,,2026-12-30,,,BONUS 1:1
EQ,NEW,NEW LTD,2026-12-31,,,2026-12-31,,,FVSPLT FRM RS 10 TO RS 2
"""


class Session:
    def get(self, url, timeout):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("bm24122026.txt", BM)
            z.writestr("bc24122026.csv", BC)
        return type("R", (), {"status_code": 200, "content": buf.getvalue(), "raise_for_status": lambda s: None})()


def test_bulletin_wording_reads_like_the_website():
    for s in ("RGHTS 2:21 @PRM RS 748/-", "RIGHTS 2:25 @PRM RS 17/-", "RIGHTS97:1000@PRMRS140/-", "RIGHTS 5:12 @ PRM RS855"):
        assert [k for k, _, _ in classify(A.site_wording(s))] == ["rights"], s
    assert classify(A.site_wording("BONUS 1:1"))[0][:2] == ("bonus", "1:1")


def test_bulletins_continue_the_website_copy(tmp_path):
    f = tmp_path / "corporate_actions.csv"
    f.write_text("x")
    made = datetime(2026, 12, 24, 8, tzinfo=A.net.IST).timestamp()                 # morning of the 24th: holds the 23rd
    os.utime(f, (made, made))
    pd.DataFrame({"symbol": ["TCS"], "meeting_date": ["2026-10-09"], "announced": ["2026-09-25 17:00:00"]}).to_csv(
        tmp_path / "results_meetings.csv", index=False)
    for _ in range(2):                                                             # a second run adds nothing
        A.corporate(Session(), [date(2026, 12, 24)], tmp_path)
    m = A.results_meetings(tmp_path)
    assert m["symbol"].tolist() == ["TCS", "TCS"] and str(m["announced"].iloc[1]) == "2026-12-24 19:00:00"
    site = pd.DataFrame({"symbol": ["OLD"], "ex_date": [pd.Timestamp("2026-12-29")]})     # moved by a day since
    assert A.later_actions(tmp_path, site)["symbol"].tolist() == ["CAMLINFINE", "NEW"]
    late = datetime(2026, 12, 24, 21, tzinfo=A.net.IST).timestamp()                # fetched after the bulletin
    os.utime(f, (late, late))
    assert A.later_actions(tmp_path, site).empty


def test_index_rows_are_added_once_to_the_right_file(tmp_path):
    f = tmp_path / "index_history/broad/nifty_50.csv"
    f.parent.mkdir(parents=True)
    f.write_text("date,open,high,low,close,volume,turnover_cr,index\n2026-12-23,1.0,1.0,1.0,1.0,5,5,NIFTY 50\n")
    raw = ("Index Name,Index Date,Open Index Value,High Index Value,Low Index Value,Closing Index Value,Volume,"
           "Turnover (Rs. Cr.)\nNifty 50,24-12-2026,2,3,1,2.5,10,7\nNifty 500,24-12-2026,9,9,9,9,9,9\n").encode()
    assert A.add_indices(A.read_indices(raw), tmp_path) == 1 and A.add_indices(A.read_indices(raw), tmp_path) == 0
    assert f.read_text().splitlines()[-1] == "2026-12-24,2.0,3.0,1.0,2.5,10,7,NIFTY 50"
    d = pd.read_csv(f)
    assert d["date"].tolist() == ["2026-12-23", "2026-12-24"] and d["close"].tolist() == [1, 2.5]


def test_members_follow_nses_list():
    syms = [f"S{i}" for i in range(500)]
    mem = pd.DataFrame({"symbol": syms, "from_date": "2020-01-01", "to_date": None, "sector": "Energy", "industry": "Energy",
                        "industry_from_list": "2020-01-01", "isin": "I", "company": "C"})
    now = pd.DataFrame({"Symbol": ["RENAMED", "JOINED", *syms[2:]], "Industry": "Power", "ISIN Code": "J", "Company Name": "N"})
    m = A.sync_members(mem, now, {"S0": "RENAMED"}, date(2027, 1, 4)).set_index("symbol")
    assert m.loc["RENAMED", "from_date"] == "2020-01-01" and m.loc["S1", "to_date"] == "2027-01-03"
    assert m.loc["JOINED", ["from_date", "sector"]].tolist() == ["2027-01-04", "Power"] and len(m) == 501
    with pytest.raises(ValueError):
        A.sync_members(mem, now.head(100), {}, date(2027, 1, 4))
