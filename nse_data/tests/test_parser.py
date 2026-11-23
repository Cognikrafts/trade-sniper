from datetime import date
import pytest
from pipeline.parser.generic import UnsupportedDocument, parse
from tests.xbrl_factory import make_xbrl


def test_parse_periods_and_dimensions():
    pf = parse(make_xbrl())
    assert pf.period_end == date(2026, 9, 30) and pf.basis == "consolidated" and pf.symbol == "AAA"
    assert pf.values[("revenue", "Q")] == 10e9            # dimensional (segment) fact ignored
    assert pf.values[("revenue", "YTD")] == 20e9
    assert pf.values[("net_profit", "Q")] == 1e9
    assert pf.values[("total_assets", "I")] == 5e10
    assert ("exceptional_items", "Q") not in pf.values    # xsi:nil skipped


def test_q1_has_no_balance_sheet():
    pf = parse(make_xbrl(q_start="2026-04-01", end="2026-06-30", ytd_start="2026-04-01", assets=None))
    assert ("total_assets", "I") not in pf.values and pf.values[("net_profit", "Q")] == 1e9


def test_annual_filing_classified_fy():
    pf = parse(make_xbrl(q_start="2027-01-01", end="2027-03-31", ytd_start="2026-04-01"))
    assert ("net_profit", "FY") in pf.values and ("net_profit", "Q") in pf.values


def test_rejects_html():
    with pytest.raises(UnsupportedDocument):
        parse(b"<html><body>blocked</body></html>")
