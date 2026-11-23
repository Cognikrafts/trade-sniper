"""F-Score / Z-Score / M-Score: formulas against hand-computed values, TTM assembly,
point-in-time behaviour, the screen, the pipeline hook and the CLI. Offline."""
from datetime import date

import pandas as pd
import pytest

from pipeline import cli
from pipeline.config import ScoreConfig
from pipeline.scores import Scorer, View, altman, beneish, gather, piotroski, score_period
from pipeline.screen import explain, latest_scores, screen
from pipeline.store import Store

FY26, FY25 = date(2026, 3, 31), date(2025, 3, 31)
U26, U25 = "2026-05-20T09:15:00+05:30", "2025-05-20T09:15:00+05:30"

# Worked example (all values hand-checked in the comments below).
CUR = dict(revenue=1000, net_profit=100, pbt=130, finance_costs=10, depreciation=40, cash_from_ops=150,
           cost_of_materials=500, purchases_stock=50, inventory_change=-10, employee_expense=100,
           other_expenses=80)
CUR_BS = dict(total_assets=1000, total_liabilities=400, total_equity=600, current_assets=500,
              current_liabilities=200, trade_receivables=150, ppe=400, lt_borrowings=100, other_equity=500)
PREV = dict(revenue=900, net_profit=70, pbt=95, finance_costs=12, depreciation=36, cash_from_ops=80,
            cost_of_materials=470, purchases_stock=50, inventory_change=0, employee_expense=95,
            other_expenses=75)
PREV_BS = dict(total_assets=950, total_liabilities=420, total_equity=530, current_assets=450,
               current_liabilities=210, trade_receivables=140, ppe=380, lt_borrowings=120, other_equity=430)
SHARES = dict(paid_up_capital=100, face_value=10)


def rows(sym, pe, flows, bs, usable, basis="consolidated", version=1, key=None, ptype="FY"):
    key = key or f"{sym}-{pe}-{basis}-{version}"
    out = [(key, sym, pe.isoformat(), basis, c, ptype, float(v), usable, usable, version, usable)
           for c, v in flows.items()]
    out += [(key, sym, pe.isoformat(), basis, c, "I", float(v), usable, usable, version, usable)
            for c, v in bs.items()]
    out += [(key, sym, pe.isoformat(), basis, c, ptype, float(v), usable, usable, version, usable)
            for c, v in SHARES.items()]
    return key, out


def put(store, *specs):
    for key, rs in specs:
        store.replace_facts(key, rs)


def two_years(store, sym="GOOD", cur=None, cur_bs=None, prev=None, prev_bs=None, basis="consolidated"):
    store.upsert_company(sym)
    put(store, rows(sym, FY25, prev or PREV, prev_bs or PREV_BS, U25, basis),
        rows(sym, FY26, cur or CUR, cur_bs or CUR_BS, U26, basis))


def snap_of(store, sym):
    return {(f["basis"], date.fromisoformat(f["period_end"]), f["concept"], f["period_type"]): f["value"]
            for f in store.facts_for(sym)}


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "db.sqlite"))


# ------------------------------------------------------------------- formulas
def test_formulas_match_hand_computation(store):
    two_years(store)
    v = View(snap_of(store, "GOOD"), "consolidated")
    c, p = gather(v, FY26), gather(v, FY25)
    assert c["cogs"] == 540 and c["sga"] == 180 and c["ebit"] == 140 and c["shares"] == 10
    assert c["gross_margin"] == pytest.approx(0.46)

    f, n, tests = piotroski(c, p)
    assert (f, n) == (9, 9) and all(tests.values())

    z = altman(c)
    # X1=0.3 X2=0.5 X3=0.14 X4=1.5 -> 1.968 + 1.63 + 0.9408 + 1.575
    assert z["z2"] == pytest.approx(6.1138) and z["zone"] == "safe" and z["z_original"] is None

    m = beneish(c, p)
    assert m["model"] == "8"
    assert m["dsri"] == pytest.approx(0.9643, abs=1e-4) and m["gmi"] == pytest.approx(0.9179, abs=1e-4)
    assert m["aqi"] == pytest.approx(0.7917, abs=1e-4) and m["sgi"] == pytest.approx(1.1111, abs=1e-4)
    assert m["depi"] == pytest.approx(0.9519, abs=1e-4) and m["sgai"] == pytest.approx(0.9529, abs=1e-4)
    assert m["lvgi"] == pytest.approx(0.8636, abs=1e-4) and m["tata"] == pytest.approx(-0.05)
    assert m["m"] == pytest.approx(-2.7281, abs=1e-3)


def test_original_altman_with_market_cap(store):
    two_years(store)
    c = gather(View(snap_of(store, "GOOD"), "consolidated"), FY26)
    z = altman(c, market_cap=2000)          # X4 = 2000/400 = 5, X5 = 1.0
    # 1.2*0.3 + 1.4*0.5 + 3.3*0.14 + 0.6*5 + 1.0*1.0 = 0.36+0.7+0.462+3+1
    assert z["z_original"] == pytest.approx(5.522)


def test_weak_company_scores_low_and_flags_manipulation(store):
    bad = dict(CUR, net_profit=-50, cash_from_ops=-80, revenue=1600, cost_of_materials=1300)
    bad_bs = dict(CUR_BS, trade_receivables=700, lt_borrowings=300, current_assets=300,
                  current_liabilities=400, other_equity=-100, total_equity=200, total_liabilities=800)
    two_years(store, "BAD", cur=bad, cur_bs=bad_bs)
    res = score_period(View(snap_of(store, "BAD"), "consolidated"), FY26)
    assert res["f_score"] <= 3
    assert res["z_zone"] == "distress"
    assert res["m_flag"] == 1                                # receivables & sales jump


def test_five_variable_fallback_when_sga_missing(store):
    cur = {k: v for k, v in CUR.items() if k not in ("employee_expense", "other_expenses")}
    prev = {k: v for k, v in PREV.items() if k not in ("employee_expense", "other_expenses")}
    two_years(store, cur=cur, prev=prev)
    res = score_period(View(snap_of(store, "GOOD"), "consolidated"), FY26)
    assert res["m_model"] == "5" and res["m_score"] is not None


def test_missing_prior_year_gives_partial_f_and_no_m(store):
    store.upsert_company("NEW")
    put(store, rows("NEW", FY26, CUR, CUR_BS, U26))
    res = score_period(View(snap_of(store, "NEW"), "consolidated"), FY26)
    assert res["f_tests"] == 3 and res["f_score"] == 3       # roa>0, cfo>0, cfo>roa
    assert res["m_score"] is None and res["z_score"] is not None


# ------------------------------------------------------------------- TTM
def test_ttm_half_year_from_ytd_and_last_fy(store):
    s = {("c", date(2026, 9, 30), "revenue", "YTD"): 600, ("c", FY26, "revenue", "FY"): 1000,
         ("c", date(2025, 9, 30), "revenue", "YTD"): 450}
    assert View(s, "c").ttm("revenue", date(2026, 9, 30)) == 1150


def test_ttm_from_quarters_with_derived_q4(store):
    s = {("c", date(2026, 6, 30), "revenue", "Q"): 300, ("c", FY26, "revenue", "FY"): 1000,
         ("c", date(2025, 12, 31), "revenue", "YTD"): 760, ("c", date(2025, 12, 31), "revenue", "Q"): 260,
         ("c", date(2025, 9, 30), "revenue", "Q"): 250}
    # Q1FY27 300 + Q4FY26 (1000-760=240) + Q3 260 + Q2 250
    assert View(s, "c").ttm("revenue", date(2026, 6, 30)) == 1050


def test_ttm_respects_calendar_fiscal_year():
    s = {("c", date(2026, 12, 31), "revenue", "FY"): 800}
    assert View(s, "c", fy_end_month=12).ttm("revenue", date(2026, 12, 31)) == 800
    s = {("c", date(2026, 6, 30), "revenue", "YTD"): 500, ("c", date(2025, 12, 31), "revenue", "FY"): 900,
         ("c", date(2025, 6, 30), "revenue", "YTD"): 400}
    assert View(s, "c", fy_end_month=12).ttm("revenue", date(2026, 6, 30)) == 1000


# ------------------------------------------------------------------- scorer / point-in-time
def test_rebuild_writes_point_in_time_rows_and_revisions(store):
    two_years(store)
    sc = Scorer(store, ScoreConfig())
    assert sc.rebuild()["rows"] >= 2                         # FY25 (alone) + FY26
    # a later revision of FY26 net profit -> new row, old row kept
    put(store, rows("GOOD", FY26, dict(CUR, net_profit=60), CUR_BS, "2026-06-15T09:15:00+05:30",
                    version=2, key="GOOD-FY26-rev"))
    total = sc.rebuild(["GOOD"])["rows"]
    fy26 = store.conn.execute("SELECT * FROM scores WHERE symbol='GOOD' AND period_end='2026-03-31' "
                              "ORDER BY usable_from").fetchall()
    assert len(fy26) == 2 and fy26[0]["usable_from"] < fy26[1]["usable_from"]
    before = latest_scores(store, "2026-06-01 10:00").set_index("symbol").loc["GOOD"]
    after = latest_scores(store, "2026-06-20 10:00").set_index("symbol").loc["GOOD"]
    assert before["usable_from"] == fy26[0]["usable_from"] and after["usable_from"] == fy26[1]["usable_from"]
    assert total == 3                                        # FY25 + FY26 v1 + FY26 revised
    assert sc.rebuild(["GOOD"])["rows"] == total             # idempotent
    assert before["f_score"] == 9 and after["f_score"] < 9   # revision lowered the score


def test_most_complete_basis_wins(store):
    store.upsert_company("MIX")
    put(store, rows("MIX", FY25, PREV, PREV_BS, U25, "standalone"),
        rows("MIX", FY26, CUR, CUR_BS, U26, "standalone"),
        rows("MIX", FY26, CUR, CUR_BS, U26, "consolidated"))      # consolidated has no prior year
    Scorer(store, ScoreConfig()).rebuild()
    assert latest_scores(store, "2026-06-01").iloc[0]["basis"] == "standalone"


def test_financials_flagged(store):
    two_years(store, "BANK")
    store.replace_facts("BANK-ie", [("BANK-ie", "BANK", FY26.isoformat(), "consolidated", "interest_earned",
                                     "FY", 500.0, U26, U26, 1, U26)])
    Scorer(store, ScoreConfig()).rebuild()
    assert latest_scores(store, "2026-06-01").iloc[0]["is_financial"] == 1


# ------------------------------------------------------------------- screen
def _universe(store):
    two_years(store, "GOOD")
    bad = dict(CUR, net_profit=-50, cash_from_ops=-80)
    two_years(store, "WEAK", cur=bad)
    two_years(store, "NOM", cur={k: v for k, v in CUR.items() if k != "depreciation"},
              prev={k: v for k, v in PREV.items() if k != "depreciation"})   # M unknown
    two_years(store, "BANK")
    store.replace_facts("BANK-ie", [("BANK-ie", "BANK", FY26.isoformat(), "consolidated", "interest_earned",
                                     "FY", 500.0, U26, U26, 1, U26)])
    Scorer(store, ScoreConfig()).rebuild()


def test_screen_defaults(store):
    _universe(store)
    df = screen(store, "2026-06-01 10:00")
    assert df["symbol"].tolist() == ["GOOD"]
    assert df.iloc[0]["reason"].startswith("F=9/9 Z''=6.11 (safe) M=-2.73")


def test_screen_options(store):
    _universe(store)
    assert set(screen(store, "2026-06-01", require_m=False)["symbol"]) == {"GOOD", "NOM"}
    assert set(screen(store, "2026-06-01", exclude_financials=False)["symbol"]) == {"GOOD", "BANK"}
    assert screen(store, "2026-06-01", min_z=7.0).empty
    assert screen(store, "2025-04-01").empty                         # nothing knowable yet
    assert screen(store, "2028-01-01").empty                         # scores too old (max_age_days)
    with pytest.raises(TypeError):
        screen(store, min_fscore=8)


def test_explain(store):
    _universe(store)
    r = explain(store, "good", "2026-06-01")
    assert r["f_score"] == 9 and r["detail"]["f"]["roa_improved"] == 1
    assert r["detail"]["inputs"]["revenue"] == 1000 and explain(store, "NOPE") is None


# ------------------------------------------------------------------- pipeline hook + CLI
def test_scores_computed_after_parse(tmp_path):
    from pipeline.sources.base import FilingRef
    from tests.test_pipeline_e2e import QE, FakeSource, build, t
    from tests.xbrl_factory import make_xbrl
    nse = FakeSource("nse")
    pipe, store, clock = build(tmp_path, [nse])
    pipe.tick()
    nse.filings.append(FilingRef("nse", "AAA", t(2026, 11, 6, 17, 45), xbrl_url="fake://a.xml", source_filing_id="A"))
    nse.files["fake://a.xml"] = make_xbrl("AAA")
    clock.now = t(2026, 11, 6, 18, 0)
    store.update_event("AAA", QE, next_poll_at=clock.now)
    out = pipe.tick()
    assert out["scored"]["symbols"] == 1 and out["scored"]["rows"] >= 1
    row = store.conn.execute("SELECT * FROM scores WHERE symbol='AAA'").fetchone()
    assert row["period_end"] == "2026-09-30" and row["usable_from"] == "2026-11-09T09:15:00+05:30"
    assert pipe.tick()["scored"] == {"symbols": 0, "rows": 0}          # nothing new -> no work


def test_scoring_error_is_alerted_not_fatal(tmp_path, monkeypatch):
    from tests.test_pipeline_e2e import build
    pipe, store, clock = build(tmp_path, [])
    pipe._to_score = {"AAA"}
    monkeypatch.setattr(pipe.scorer, "rebuild", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    pipe.score_pending(clock.now)
    assert store.alerts("SCORE_FAILED")


def test_cli_scores_screen_explain_market_caps(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    s = Store("data/pipeline.db")
    _universe(s)
    (tmp_path / "mc.csv").write_text("symbol,as_of,market_cap\nGOOD,2026-03-31,2000\n")
    cli.main(["load-market-caps", "mc.csv"])
    cli.main(["scores"])
    cli.main(["screen", "--as-of", "2026-06-01 10:00", "--out", "good.csv"])
    assert pd.read_csv(tmp_path / "good.csv")["symbol"].tolist() == ["GOOD"]
    capsys.readouterr()
    cli.main(["explain", "GOOD", "--as-of", "2026-06-01 10:00"])
    assert '"z_original": 5.522' in capsys.readouterr().out
