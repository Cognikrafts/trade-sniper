"""Value / quality / earnings-quality / growth / DCF metrics, valuation and the combined screen.
Expected values are hand-computed in the comments. Offline."""
from datetime import date

import pandas as pd
import pytest

from pipeline import cli
from pipeline.config import FundamentalsConfig, ScoreConfig, load_config
from pipeline.factview import View
from pipeline.metrics import compute, dcf
from pipeline.scores import Scorer
from pipeline.screen import eps_revisions, explain, fundamentals, latest_metrics, screen_all
from pipeline.store import Store
from tests.test_scores import CUR, CUR_BS, FY25, FY26, PREV, PREV_BS, U25, U26, put, rows, snap_of

FC = FundamentalsConfig()
EXTRA_CUR = dict(capex=-60, tax=30, eps_basic=10.0)
EXTRA_PREV = dict(capex=-50, tax=25, eps_basic=7.0)
BS_CUR = dict(cash=80, st_borrowings=50)
BS_PREV = dict(cash=60, st_borrowings=40)


def company(store, sym="GOOD", cur=None, prev=None, cur_bs=None, prev_bs=None):
    store.upsert_company(sym)
    put(store, rows(sym, FY25, {**PREV, **EXTRA_PREV, **(prev or {})}, {**PREV_BS, **BS_PREV, **(prev_bs or {})}, U25),
        rows(sym, FY26, {**CUR, **EXTRA_CUR, **(cur or {})}, {**CUR_BS, **BS_CUR, **(cur_bs or {})}, U26))


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "db.sqlite"))


# ------------------------------------------------------------------- formulas
def test_dcf_formula():
    # 5 years at 1/9 growth, r=12%, g=5%: sum FCF_t/1.12^t + FCF_5*1.05/0.07/1.12^5
    expected = sum(100 * (1 + 1 / 9) ** t / 1.12 ** t for t in range(1, 6)) \
        + 100 * (1 + 1 / 9) ** 5 * 1.05 / 0.07 / 1.12 ** 5
    assert dcf(100, 1 / 9, 0.12, 0.05, 5) == pytest.approx(expected)
    with pytest.raises(ValueError):
        dcf(100, 0.1, 0.05, 0.05, 5)


def test_metrics_match_hand_computation(store):
    company(store)
    m = compute(View(snap_of(store, "GOOD"), "consolidated"), FY26, FC)
    assert m["roe"] == pytest.approx(100 / 565, abs=1e-6)                   # 0.17699
    assert m["roic"] == pytest.approx(140 * (1 - 30 / 130) / 650, abs=1e-6) # 0.16568
    assert m["gross_profitability"] == pytest.approx(0.46)
    assert m["gross_margin"] == pytest.approx(0.46) and m["operating_margin"] == pytest.approx(0.14)
    assert m["net_margin"] == pytest.approx(0.10)
    assert m["accruals_ratio"] == pytest.approx(-50 / 975, abs=1e-6)        # Sloan
    assert m["revenue_growth"] == pytest.approx(1 / 9, abs=1e-6)
    assert m["eps_growth"] == pytest.approx(3 / 7, abs=1e-6)
    assert m["fcf"] == 90 and m["net_debt"] == 70 and m["ebitda"] == 180
    assert m["book_equity"] == 600 and m["shares"] == 10 and m["net_profit_ttm"] == 100
    assert m["dcf_value"] == pytest.approx(0.9 * dcf(100, 1 / 9, 0.12, 0.05, 5) - 70, abs=1e-3)   # 1666.67
    assert m["dcf_per_share"] == pytest.approx(m["dcf_value"] / 10, abs=1e-4)
    assert m["dcf_growth_used"] == pytest.approx(0.1111, abs=1e-4)


def test_dcf_growth_is_clamped_and_negative_fcf_skipped(store):
    company(store, "FAST", cur=dict(revenue=2000))                  # +122% growth -> capped at 20%
    m = compute(View(snap_of(store, "FAST"), "consolidated"), FY26, FC)
    assert m["dcf_growth_used"] == pytest.approx(0.20)
    company(store, "BURN", cur=dict(capex=-500))                    # FCF = 150 - 500 < 0
    m = compute(View(snap_of(store, "BURN"), "consolidated"), FY26, FC)
    assert m["dcf_value"] is None and "FCF <= 0" in m["dcf_note"]


def test_high_accruals_detected(store):
    company(store, "ACC", cur=dict(cash_from_ops=-100))             # profit 100, CFO -100
    m = compute(View(snap_of(store, "ACC"), "consolidated"), FY26, FC)
    assert m["accruals_ratio"] == pytest.approx(200 / 975, abs=1e-6)


def test_margin_stability_from_quarters():
    s, q = {}, [date(2025, 6, 30), date(2025, 9, 30), date(2025, 12, 31), date(2026, 3, 31)]
    for d, (rev, pbt) in zip(q, [(100, 20), (100, 20), (100, 22), (100, 18)]):
        s[("c", d, "revenue", "Q")], s[("c", d, "pbt", "Q")] = rev, pbt
    s[("c", date(2026, 3, 31), "net_profit", "Q")] = 15
    s.update({("c", d, "net_profit", "Q"): 15 for d in q})
    m = compute(View(s, "c"), date(2026, 3, 31), FC)
    # margins 0.20, 0.18, 0.22, 0.20 -> mean 0.20, pstdev 0.014142
    assert m["margin_std"] == pytest.approx(0.0141421, abs=1e-6)
    assert m["margin_stability"] == pytest.approx(0.20 / 0.0141421, rel=1e-4)
    assert m["margin_quarters"] == 4


def test_half_year_uses_latest_balance_sheet():
    s = {("c", date(2026, 3, 31), "total_assets", "I"): 1000, ("c", date(2026, 3, 31), "total_equity", "I"): 600}
    for d in (date(2025, 9, 30), date(2025, 12, 31), date(2026, 3, 31), date(2026, 6, 30)):
        s[("c", d, "revenue", "Q")], s[("c", d, "net_profit", "Q")] = 250, 25
    m = compute(View(s, "c"), date(2026, 6, 30), FC)                # Jun quarter: Mar balance sheet
    assert m["bs_date"] == "2026-03-31" and m["book_equity"] == 600


def test_config_validation(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("fundamentals:\n  discount_rate: 0.04\n  terminal_growth: 0.05\n")
    with pytest.raises(ValueError, match="discount_rate"):
        load_config(str(p))


# ------------------------------------------------------------------- scorer / point-in-time
def test_scorer_writes_point_in_time_metrics(store):
    company(store)
    r = Scorer(store, ScoreConfig(), FC).rebuild()
    assert r["metric_rows"] >= 2
    assert latest_metrics(store, "2025-04-01").empty
    m = latest_metrics(store, "2026-06-01").set_index("symbol").loc["GOOD"]
    assert m["period_end"] == "2026-03-31" and m["roe"] == pytest.approx(0.176991, abs=1e-5)
    assert Scorer(store, ScoreConfig(), None).rebuild()["metric_rows"] == 0   # metrics disabled
    assert not latest_metrics(store, "2026-06-01").empty                      # ... and left untouched


# ------------------------------------------------------------------- valuation
def test_valuation_ratios(store):
    company(store)
    Scorer(store, ScoreConfig(), FC).rebuild()
    store.upsert_market_cap("GOOD", date(2026, 5, 29), 1500)
    f = fundamentals(store, "2026-06-01").set_index("symbol").loc["GOOD"]
    assert f["pe"] == pytest.approx(15.0)                           # 1500 / 100
    assert f["ev_ebitda"] == pytest.approx((1500 + 70) / 180)       # 8.722
    assert f["book_to_market"] == pytest.approx(0.4)                # 600 / 1500
    assert f["fcf_yield"] == pytest.approx(0.06)                    # 90 / 1500
    assert f["margin_of_safety"] == pytest.approx(f["dcf_value"] / 1500 - 1)   # +11%
    stale = fundamentals(store, "2026-07-15").set_index("symbol").loc["GOOD"]
    assert pd.isna(stale["market_cap"]) and pd.isna(stale["pe"])    # market cap older than 10 days


def test_pe_not_meaningful_for_losses(store):
    company(store, "LOSS", cur=dict(net_profit=-40))
    Scorer(store, ScoreConfig(), FC).rebuild()
    store.upsert_market_cap("LOSS", date(2026, 5, 29), 1500)
    assert pd.isna(fundamentals(store, "2026-06-01").set_index("symbol").loc["LOSS"]["pe"])


def test_eps_revisions(store):
    store.upsert_estimate("GOOD", date(2026, 1, 15), "FY27", 12.0)
    store.upsert_estimate("GOOD", date(2026, 5, 20), "FY27", 13.2)
    store.upsert_estimate("GOOD", date(2026, 5, 25), "FY28", 15.0)      # no old estimate -> ignored
    r = eps_revisions(store, "2026-06-01", 90).set_index("symbol").loc["GOOD"]
    assert r["eps_revision"] == pytest.approx(0.10) and r["revision_period"] == "FY27"
    assert eps_revisions(store, "2026-03-01", 90).empty


# ------------------------------------------------------------------- combined screen
def _universe(store):
    company(store, "GOOD")
    company(store, "PRICEY")
    company(store, "LOWROE", cur=dict(net_profit=50))
    company(store, "ACCR", cur=dict(cash_from_ops=-100))
    Scorer(store, ScoreConfig(), FC).rebuild()
    for s, mc in (("GOOD", 1500), ("PRICEY", 6000), ("LOWROE", 800), ("ACCR", 1500)):
        store.upsert_market_cap(s, date(2026, 5, 29), mc)


def test_screen_all_value_quality_filters(store):
    _universe(store)
    out = screen_all(store, "2026-06-01", apply_fzm=False)
    assert set(out["symbol"]) == {"GOOD"}           # PRICEY P/E 60, LOWROE ROE 9%, ACCR accruals 20%
    assert out.iloc[0]["pe"] == pytest.approx(15.0) and out.iloc[0]["rank_score"] > 0
    # PRICEY: P/E 60 and EV/EBITDA (6000+70)/180 = 33.7 -> both limits must be relaxed
    assert set(screen_all(store, "2026-06-01", apply_fzm=False, max_pe=100)["symbol"]) == {"GOOD"}
    assert set(screen_all(store, "2026-06-01", apply_fzm=False, max_pe=100,
                          max_ev_ebitda=40)["symbol"]) == {"GOOD", "PRICEY"}
    assert screen_all(store, "2026-06-01", apply_fzm=False, min_margin_of_safety=0.5).empty   # MoS ~ +11%
    with pytest.raises(TypeError):
        screen_all(store, max_p_e=10)


def test_screen_all_combines_with_fzm(store):
    _universe(store)
    out = screen_all(store, "2026-06-01")                     # GOOD passes F=9, Z safe, M ok
    assert out["symbol"].tolist() == ["GOOD"] and out.iloc[0]["f_score"] == 9
    assert screen_all(store, "2026-06-01", min_f=10).empty    # ScoreConfig overrides pass through


def test_missing_market_cap_passes_unless_required(store):
    company(store)
    Scorer(store, ScoreConfig(), FC).rebuild()
    assert screen_all(store, "2026-06-01", apply_fzm=False)["symbol"].tolist() == ["GOOD"]
    assert screen_all(store, "2026-06-01", apply_fzm=False, require_valuation=True).empty


def test_explain_includes_fundamentals(store):
    _universe(store)
    r = explain(store, "GOOD", "2026-06-01")
    assert r["f_score"] == 9 and r["fundamentals"]["pe"] == pytest.approx(15.0)
    assert r["fundamentals"]["detail"]["bs_date"] == "2026-03-31"


# ------------------------------------------------------------------- pipeline hook + CLI
def test_metrics_computed_after_parse(tmp_path):
    from pipeline.sources.base import FilingRef
    from tests.test_pipeline_e2e import QE, FakeSource, build, t
    from tests.xbrl_factory import make_xbrl
    nse = FakeSource("nse")
    pipe, store, clock = build(tmp_path, [nse])
    pipe.tick()
    # A lone Q2 filing has no TTM (needs the prior year) -> no metrics, and no error
    nse.filings.append(FilingRef("nse", "AAA", t(2026, 11, 6, 17, 45), xbrl_url="fake://a.xml", source_filing_id="A"))
    nse.files["fake://a.xml"] = make_xbrl("AAA")
    clock.now = t(2026, 11, 6, 18, 0)
    store.update_event("AAA", QE, next_poll_at=clock.now)
    out = pipe.tick()
    assert out["scored"]["symbols"] == 1 and not out["scored"].get("metric_rows")
    # An annual filing (12-month context) gives TTM = FY -> metrics row
    nse.filings.append(FilingRef("nse", "AAA", t(2026, 11, 6, 18, 30), xbrl_url="fake://fy.xml", source_filing_id="F"))
    nse.files["fake://fy.xml"] = make_xbrl("AAA", q_start="2026-01-01", end="2026-03-31", ytd_start="2025-04-01")
    clock.now = t(2026, 11, 6, 19, 0)
    store.update_event("AAA", QE, next_poll_at=clock.now)
    out = pipe.tick()
    assert out["scored"]["metric_rows"] >= 1
    row = store.conn.execute("SELECT * FROM metrics WHERE symbol='AAA'").fetchone()
    assert row["period_end"] == "2026-03-31" and row["usable_from"] == "2026-11-09T09:15:00+05:30"
    assert row["revenue_ttm"] == 20e9 and row["net_profit_ttm"] == 2e9


def test_cli_screen_all_estimates_export(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    s = Store("data/pipeline.db")
    _universe(s)
    (tmp_path / "est.csv").write_text("symbol,as_of,fiscal_period,eps_estimate\n"
                                      "GOOD,2026-01-15,FY27,12\nGOOD,2026-05-20,FY27,11\n")
    cli.main(["load-estimates", "est.csv"])
    cli.main(["scores"])
    cli.main(["screen-all", "--as-of", "2026-06-01 10:00", "--no-fzm", "--out", "all.csv"])
    assert pd.read_csv(tmp_path / "all.csv")["symbol"].tolist() == ["GOOD"]
    cli.main(["screen-all", "--as-of", "2026-06-01 10:00", "--no-fzm", "--min-eps-revision", "0", "--out", "rev.csv"])
    assert pd.read_csv(tmp_path / "rev.csv").empty                 # GOOD's EPS estimate was cut 8.3%
    cli.main(["export-fundamentals", "--as-of", "2026-06-01 10:00", "--out", "f.csv"])
    f = pd.read_csv(tmp_path / "f.csv").set_index("symbol")
    assert len(f) == 4 and f.loc["GOOD", "pe"] == pytest.approx(15.0)
    capsys.readouterr()
    cli.main(["screen-all", "--as-of", "2026-06-01 10:00"])
    assert "GOOD" in capsys.readouterr().out
