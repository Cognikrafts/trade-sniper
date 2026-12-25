"""IPO step: page parsing, the GMP + QIB rule, and what happens when a site refuses us."""
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "steps"))
import ipo_recommend as gp  # noqa: E402
import ipo_sources as src  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "ipo"
LIVE = (FIX / "live.html").read_text(encoding="utf-8")
SUBS = (FIX / "subscription.html").read_text(encoding="utf-8")
ISSUES = (FIX / "issues.html").read_text(encoding="utf-8")
CONCEPTIA = (FIX / "conceptia.html").read_text(encoding="utf-8")
OSWAL = (FIX / "oswal.html").read_text(encoding="utf-8")
HISTORY = (FIX / "history.html").read_text(encoding="utf-8")
NOW = datetime(2026, 12, 25, 22, 0, tzinfo=gp.IST)


def ipo(**kw):
    return {"id": 1, "name": "X", "type": "IPO", "status": "U", "price": 100.0, "gmp_pct": 25.0, "gmp_rs": 25.0,
            "rating": 4, "subscription": 20.0, "open": "2026-12-28", "close": "2026-12-30",
            "updated": NOW.isoformat(), **kw}


def test_live_page_is_read_from_real_markup():
    rows = {r["name"]: r for r in src.parse_live(LIVE, NOW)}
    c = rows["Conceptia Technologies"]
    assert (c["gmp_pct"], c["gmp_rs"], c["rating"], c["price"], c["lot"]) == (61.73, 50.0, 5, 81.0, 1600.0)
    assert (c["close"], c["subscription"]) == ("2026-12-30", None)
    assert c["updated"].startswith("2026-12-25T21:37")
    assert rows["Shriram Food Industry"]["gmp_pct"] == 0.0


def test_site_rating_matches_our_bands():
    assert all(gp.fires_for(r["gmp_pct"]) == r["rating"] for r in src.parse_live(LIVE, NOW))


def test_ranking_keeps_only_ipos_you_can_still_apply_to():
    ranked = gp.rank(src.parse_live(LIVE, NOW), NOW)
    assert [(r["name"], r["verdict"]) for r in ranked] == [
        ("Conceptia Technologies", "APPLY"), ("Oswal Cables", "SKIP"),
        ("Transline Technologies", "SKIP"), ("Shriram Food Industry", "SKIP")]


def test_history_evidence():
    history = src.parse_history(HISTORY)
    assert not any("<" in h["name"] for h in history)
    verdicts, qib = gp.evidence(history, src.parse_subscription(SUBS))
    assert verdicts["APPLY"]["up"] == verdicts["APPLY"]["n"] > 0
    assert verdicts["SKIP"]["n"] > 0 and qib[("IPO", "strong")]["n"] > 0


def test_missing_gmp_is_never_zero_and_falls_back_to_the_rating():
    page = LIVE.replace("~gmp_percent_calc", "~gone")
    ranked = gp.rank(src.parse_live(page, NOW), NOW)
    assert ranked[0]["name"] == "Conceptia Technologies" and ranked[0]["verdict"] == "APPLY"
    assert ranked[0]["gmp_pct"] is None
    assert gp.judge(ipo(gmp_pct=None, rating=None), NOW)["verdict"] == "WAIT"


def test_layout_change_and_bot_check_are_errors():
    with pytest.raises(src.LayoutChanged):
        src.parse_live(LIVE.replace("~gmp_percent_calc", "~gone").replace("Rating", "Gone"), NOW)
    with pytest.raises(src.LayoutChanged):
        src.parse_live("<html></html>", NOW)
    with pytest.raises(src.SourceBlocked):
        src.check_not_blocked("<title>Just a moment...</title>", 200)


def test_old_gmp_is_not_acted_on():
    old = (NOW - timedelta(hours=40)).isoformat()
    assert gp.judge(ipo(updated=old), NOW)["verdict"] == "WAIT"


def test_last_day_cutoff():
    today = ipo(close="2026-12-25", subscription=1.2)
    assert not gp.is_actionable(today, NOW)
    noon = NOW.replace(hour=12)
    assert gp.is_actionable(today, noon)


def test_updated_on_crosses_new_year():
    assert src._updated_on("31-Dec 23:00", datetime(2027, 1, 1, 9, tzinfo=gp.IST)).startswith("2026-12-31")


def test_nse_only_ipo_is_listed_without_gmp():
    nse = [{"name": "Oswal Cables Limited", "type": "IPO", "open": "2026-12-28", "close": "2026-12-30"},
           {"name": "Brand New Limited", "type": "IPO", "open": "2026-12-28", "close": "2026-12-30",
            "price_band": "Rs.100 to Rs.106"}]
    ranked = gp.rank(gp.add_missing_from_nse([ipo(name="Oswal Cables")], nse), NOW)
    assert [(r["name"], r["verdict"], r["price"]) for r in ranked] == [
        ("Oswal Cables", "APPLY", 100.0), ("Brand New Limited", "WAIT", 106.0)]
    assert "NEW" in gp.report(ranked, ({}, {}), {"Brand New Limited"}, None, [], NOW)


def test_block_uses_last_good_data_then_leaves_the_site_alone(tmp_path, monkeypatch):
    gp.get_gmp(tmp_path, NOW, LIVE, HISTORY)
    calls = []

    def blocked(urls):
        calls.append(urls)
        raise src.SourceBlocked("bot check")
    monkeypatch.setattr(src, "fetch_pages", blocked)
    assert gp.get_gmp(tmp_path, NOW + timedelta(minutes=5))[3] is None       # recent data reused, no fetch
    assert calls == []
    for hours in (1, 2):
        ipos, fetched, history, problem = gp.get_gmp(tmp_path, NOW + timedelta(hours=hours))
        assert ipos and history and problem and fetched == NOW.isoformat()
    assert len(calls) == 1


def test_new_year_does_not_wipe_past_listings(tmp_path):
    gp.get_gmp(tmp_path, NOW, LIVE, HISTORY)
    before = gp.load(tmp_path / "history.json", {})["rows"]
    rows = gp.merge_rows(before, [{"id": -1}], "id")
    assert len(rows) == len(before) + 1


def test_subscription_page():
    s = gp.find("Supreet Chemicals", src.parse_subscription(SUBS), "2026-12-24")
    assert (s["qib"], s["nii"], s["retail"], s["total"], s["close"]) == (29.01, 125.59, 20.07, 45.24, "2026-12-24")
    with pytest.raises(src.LayoutChanged):
        src.parse_subscription("<html><body></body></html>")


def test_issue_list_gives_the_right_page_and_ofs():
    issues = src.parse_issues(ISSUES)
    o = gp.find("Oswal Cables", issues, "2026-12-30")
    assert o["url"].endswith("/oswal-cables-ipo/2677/") and (o["issue_cr"], o["ofs_pct"]) == (435.0, 31.03)
    assert gp.find("Transline Technologies", issues, "2026-12-30")["ofs_pct"] == 100.0


def test_details_use_full_years_not_part_years():
    c = src.parse_details(CONCEPTIA)
    assert (c["year"], c["roe"], c["roce"], c["debt_equity"]) == ("2026-03-31", 32.9, 35.85, 0.2)
    assert (c["revenue"], c["revenue_prev"], c["profit"], c["profit_prev"]) == (92.34, 63.44, 6.03, 1.79)
    assert (c["pe_post"], c["promoter_post"], c["anchor_cr"], c["anchor_mf_pct"]) == (17.88, 39.79, 5.96, 0.0)
    o = src.parse_details(OSWAL)
    assert (o["roe"], o["debt_equity"], o["anchor_cr"], o["anchor_mf_pct"]) == (21.05, 1.7, 130.5, 53.64)
    assert gp.quality({"details": c}) == ("Strong", 5, 5)
    assert gp.quality({"details": o})[1:] == (2, 5)
    assert gp.quality({})[0] is None


@pytest.mark.parametrize("qib,kind,band", [(20, "IPO", "strong"), (19.9, "IPO", "moderate"), (4.9, "IPO", "weak"),
                                           (99, "SME", "weak"), (100, "SME", "strong"), (None, "SME", "weak")])
def test_qib_bands(qib, kind, band):
    assert gp.qib_band(qib, kind) == band


def test_qib_changes_the_verdict_only_when_it_can_be_trusted():
    noon, three = NOW.replace(hour=12), NOW.replace(hour=15)

    def verdict(now, **kw):
        return gp.judge(ipo(close="2026-12-25", updated=noon.isoformat(), total_sub=5.0, **kw), now)["verdict"]
    assert verdict(noon, qib=2) == "APPLY"                                  # low, but QIBs have not bid yet
    assert verdict(three, qib=2) == "CONSIDER"                              # still low near the end
    assert verdict(noon, gmp_pct=12, rating=3, qib=2) == "CONSIDER"
    assert verdict(noon, gmp_pct=12, rating=3, qib=60) == "APPLY"           # strong counts at once
    assert verdict(three, gmp_pct=2, rating=1, qib=60) == "SKIP"
    assert verdict(three, gmp_pct=None, rating=None, qib=60) == "APPLY"     # QIB stands in for missing GMP
    assert verdict(three, gmp_pct=None, rating=None, qib=2) == "SKIP"


def test_find_refuses_wrong_dates_and_ambiguous_names():
    rows = [{"name": "Acme Foods Limited", "close": "2026-12-30"}]
    assert gp.find("Acme Foods", rows, "2026-12-30")
    assert gp.find("Acme Foods", rows, "2026-10-30") is None
    assert gp.find("Acme Foods", rows * 2, "2026-12-30") is None


def test_details_are_loaded_once_per_company(tmp_path, monkeypatch):
    calls = []

    def pages(urls):
        calls.append(urls)
        return {u: ISSUES if u == src.ISSUES_URL else OSWAL for u in urls}
    monkeypatch.setattr(src, "fetch_pages", pages)
    one = [ipo(name="Oswal Cables")]
    details, problem = gp.get_details(tmp_path, one, NOW)
    assert problem is None and details["Oswal Cables"]["ofs_pct"] == 31.03
    assert gp.get_details(tmp_path, one, NOW + timedelta(days=2))[0] == details
    assert len(calls) == 2


def test_step_writes_the_files_tradelog_and_gcs_use(tmp_path, monkeypatch):
    def refused(*_):
        raise src.SourceBlocked("refused")
    monkeypatch.setattr(src, "fetch_pages", refused)
    monkeypatch.setattr(src, "fetch_nse_calendar", refused)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW
    monkeypatch.setattr(gp, "datetime", Clock)
    live = FIX / "live.html"
    assert gp.main(["--data", str(tmp_path), "--live-html", str(live)]) == 2     # GMP is there, the rest is refused
    data = json.loads((tmp_path / "recommendation.json").read_text(encoding="utf-8"))
    assert [(i["name"], i["verdict"]) for i in data["ipos"]][0] == ("Conceptia Technologies", "APPLY")
    assert len(data["problems"]) == 2 and data["generated"].startswith("2026-12-25T22:00")
    assert (tmp_path / "2026-12-25" / "ipo_recommendation.md").exists()


def test_nothing_from_any_site_is_a_failure(tmp_path, monkeypatch):
    def refused(*_):
        raise src.SourceBlocked("refused")
    monkeypatch.setattr(src, "fetch_pages", refused)
    monkeypatch.setattr(src, "fetch_nse_calendar", refused)
    assert gp.main(["--data", str(tmp_path)]) == 1


HEAD = "TckrSymb,FinInstrmNm,OpnPric,ClsPric\n"


def bhavcopy(tmp_path, ex, day, *rows):
    p = tmp_path / "bhavcopy" / ex.lower() / f"BhavCopy_{ex}_CM_{day}.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(HEAD + "".join(r + "\n" for r in rows), encoding="utf-8")


def listings(store):
    return json.loads((store / "listings.json").read_text(encoding="utf-8"))["rows"]


def test_listing_prices_come_from_the_live_page_then_the_exchange(tmp_path):
    store, live = tmp_path / "ipo", src.parse_live((FIX / "live.html").read_text(encoding="utf-8"), NOW)
    oyo = next(i for i in live if i["name"] == "OYO")
    assert oyo["listing_price"] == 13.5
    assert next(i for i in live if i["name"].startswith("Conceptia"))["listing_price"] is None

    gp.update_listings(store, live, [], NOW)
    row = listings(store)[str(oyo["id"])]
    assert (row["listing_price"], row["source"], row["listed"]) == (13.5, "InvestorGain", "2026-12-18")

    bhavcopy(tmp_path, "NSE", "20261218", "OYO,OYO LIMITED,14.00,15.20", "OTHER,OTHER LTD,1,1")
    gp.update_listings(store, live, [], NOW)
    gp.update_listings(store, live, [], NOW)                                     # a rerun keeps the exchange figures
    row = listings(store)[str(oyo["id"])]
    assert (row["listing_price"], row["day_close"], row["symbol"], row["source"]) == (14.0, 15.2, "OYO", "NSE bhavcopy")
    assert "InvestorGain shows ₹13.5" in row["check"]


def test_symbol_from_past_listings_finds_a_different_company_name(tmp_path):
    past = src.parse_history((FIX / "history.html").read_text(encoding="utf-8"))
    harit = next(h for h in past if h["symbol"] == "HARITIND")
    assert (harit["listing_price"], harit["day_close"], harit["price"]) == (114.0, 109.5, 120.0)
    bhavcopy(tmp_path, "NSE", "20261224", "HARITIND,SOME OTHER NAME,114.00,109.50")
    gp.update_listings(tmp_path / "ipo", [], [harit], NOW)
    row = listings(tmp_path / "ipo")[str(harit["id"])]
    assert row["source"] == "NSE bhavcopy" and "check" not in row


def test_ambiguous_exchange_names_are_not_used(tmp_path):
    bhavcopy(tmp_path, "NSE", "20261218", "A,LONGNAME INDUSTRIES LTD,5,5", "B,LONGNAME INDUSTRIES LTD PP,6,6")
    assert gp.exchange_day(tmp_path / "bhavcopy", "Longname Industries", None, "2026-12-18") is None
