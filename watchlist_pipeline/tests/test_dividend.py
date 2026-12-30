"""Dividend picker: safe dividend, streaks, point-in-time medians, gates, signals, quota rules. No network."""
import json
import math
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "steps"), str(ROOT / "tools")]
import dividend_data as D  # noqa: E402
import dividend_picks as P  # noqa: E402

CFG = yaml.safe_load((ROOT / "config" / "dividend.yaml").read_text(encoding="utf-8"))
T = pd.Timestamp("2026-12-24")


def divs(**by_date):
    return pd.Series({pd.Timestamp(k[1:].replace("_", "-")): v for k, v in by_date.items()}, dtype=float).sort_index()


def yearly(amounts, month=7, last=2026):
    n = len(amounts)
    return pd.Series({pd.Timestamp(last - n + 1 + i, month, 10): a for i, a in enumerate(amounts)}, dtype=float)


def prices(value=100.0, start="2015-01-01"):
    ix = pd.bdate_range(start, T)
    return pd.Series(value, index=ix, dtype=float)


def fund(payout=50, profit=1000, eps=10.0, price=100.0, **over):
    fy = [f"Mar {y}" for y in range(2015, 2027)]
    row = lambda v: dict.fromkeys(fy, v)
    f = {"quote": {"price": price, "market_cap": 10000, "last_trade_date": "2026-12-24", "name": "X"},
         "profit_loss": {"data": {"Net Profit": {**row(profit), "TTM": profit}, "Dividend Payout %": row(payout),
                                  "EPS in Rs": {**row(eps), "TTM": eps}, "Interest": {"TTM": 10},
                                  "Profit before tax": {"TTM": 1300}}},
         "balance_sheet": {"data": {"Equity Capital": row(100), "Reserves": row(4900), "Borrowings": row(500)}},
         "cash_flow": {"data": {"Free Cash Flow": row(900), "Cash from Operating Activity": row(1100)}},
         "ratios": {"data": {"ROCE %": row(25)}}}
    f.update(over)
    return f


def ev(close=None, d=None, f=None, industry="IT", **kw):
    return P.evaluate(prices() if close is None else close, yearly([5.0] * 11) if d is None else d, f or fund(),
                      industry, CFG, **kw)


# ---------------------------------------------------------------- dividends
def test_safe_dividend_ignores_a_special_but_not_a_cut():
    assert P.safe_dps(yearly([10, 10, 10]), T) == 10
    assert P.safe_dps(yearly([10, 10, 40]), T) == 10          # special this year
    assert P.safe_dps(yearly([10, 40, 10]), T) == 10          # special last year
    assert P.safe_dps(yearly([10, 10, 4]), T) == 4            # cut


def test_ex_date_slipping_by_three_weeks_is_not_a_cut():
    d = divs(d2024_12_05=10, d2025_12_05=10)
    assert P.safe_dps(d, T) == 10


def test_years_paid_counts_an_unbroken_run():
    assert P.years_paid(yearly([1] * 5), T) == 5
    assert P.years_paid(divs(d2021_07_01=1, d2022_07_01=1, d2025_07_01=1, d2026_07_01=1), T) == 2
    assert P.years_paid(yearly([1] * 5, last=2024), T) == 0   # stopped paying


def test_median_yield_uses_only_past_data():
    c, d = prices(), yearly([5.0] * 11)
    before = P.median_yield(c, d, pd.Timestamp("2024-06-28"))
    c2, d2 = c.copy(), pd.concat([d[d.index < "2024-07-01"], divs(d2024_07_10=50, d2025_07_10=50)])
    c2[c2.index > "2024-07-01"] = 7
    assert before == pytest.approx(5.0) and P.median_yield(c2, d2, pd.Timestamp("2024-06-28")) == before


def test_pay_months_need_a_repeat_and_shares_sum_to_one():
    d = divs(d2024_02_10=2, d2024_07_10=6, d2025_02_10=2, d2025_07_10=6, d2026_02_10=2, d2026_07_10=6, d2026_11_05=9)
    m = P.pay_months(d, T, 2)
    assert set(m) == {2, 7} and sum(m.values()) == pytest.approx(1)
    assert P.next_ex_date(d, m, T) == pd.Timestamp("2027-02-10")
    assert P.cash_months({12: 1.0}, 25) == {1: 1.0}


# ---------------------------------------------------------------- fundamentals
def test_metrics_of_a_plain_company():
    m = ev()
    assert m["payout_3y_pct"] == 50 and m["fcf_cover_3y"] == pytest.approx(1.8)
    assert m["debt_equity"] == pytest.approx(0.1) and m["interest_cover"] == pytest.approx(131)
    assert m["pe"] == 10 and m["pe_median_5y"] == 10 and m["yield_median_5y_pct"] == pytest.approx(5)
    assert m["buy_below"] == pytest.approx(100) and m["signal"] == "BUY ZONE" and "only 0% under" in m["why"] and m["dividend_cuts_5y"] == 0


def test_split_after_the_saved_copy_is_put_on_one_basis():
    """BOSCHLTD split 1:5 after its statements were saved: the whole price series is already restated."""
    f = fund(eps=50.0, price=500.0)
    m = ev(f=f)
    assert m["split_adjust"] == pytest.approx(0.2) and m["pe"] == pytest.approx(10)
    assert m["market_cap_cr"] == pytest.approx(10000) and m["dividend_sources_ratio"] == pytest.approx(1)


def test_bank_skips_cash_flow_and_debt_checks():
    f = fund()
    f["profit_loss"]["data"]["Financing Profit"] = {}
    f["cash_flow"]["data"]["Free Cash Flow"] = dict.fromkeys(f["cash_flow"]["data"]["Free Cash Flow"], -9999)
    f["balance_sheet"]["data"]["Borrowings"] = dict.fromkeys(f["balance_sheet"]["data"]["Borrowings"], 99999)
    m = ev(f=f, industry="Financial Services")
    assert m["gate_failures"] == [] and math.isnan(m["debt_equity"]) and m["score_coverage"] == 1


# ---------------------------------------------------------------- gates and signals
@pytest.mark.parametrize("change, reason", [
    (dict(payout=120), "pays out 120%"),
    (dict(balance_sheet={"data": {"Equity Capital": {"Mar 2026": 100}, "Reserves": {"Mar 2026": 900},
                                  "Borrowings": {"Mar 2026": 2500}}}), "high debt (2.5x"),
    (dict(cash_flow={"data": {"Free Cash Flow": {"Mar 2024": 1, "Mar 2025": 1, "Mar 2026": 1}}}), "free cash covers"),
    (dict(cash_flow={"data": {}}), "fcf_cover_3y unknown"),
])
def test_gates_reject_with_a_reason(change, reason):
    m = ev(f=fund(**change))
    assert m["signal"] == "REJECT" and reason in m["why"]


def test_power_companies_may_carry_more_debt():
    bs = {"data": {"Equity Capital": {"Mar 2026": 100}, "Reserves": {"Mar 2026": 900}, "Borrowings": {"Mar 2026": 2500}}}
    assert ev(f=fund(balance_sheet=bs), industry="Power")["gate_failures"] == []


def last_price(value):
    c = prices()
    c.iloc[-1] = value
    return c


@pytest.mark.parametrize("px, sig", [(90, "ACCUMULATE"), (108, "NEAR"), (130, "WAIT")])
def test_price_decides_between_buy_near_and_wait(px, sig):
    m = ev(close=last_price(px), f=fund(price=px))
    assert P.signal({**m, "part_prices": [95.0, 85.0, 75.0]}, CFG)[0] == sig        # far enough under its high: only the price decides


def test_years_until_the_dividend_beats_a_deposit():
    fd = lambda y, g, cap=8: P.against_fd(y, g, {"fd": {"rate_pct": 7, "max_growth_pct": cap, "max_years": 40}})
    r = fd(2, 15, cap=15)                                                            # 2% growing 15%: income in year 9, total in 15
    assert (r["fd_income_year"], r["fd_total_year"]) == (9, 15)
    assert fd(2, 15)["fd_income_year"] == 17 and fd(2, 15)["fd_growth_pct"] == 8     # capped
    assert fd(7.5, 0)["fd_income_year"] == 0 and fd(7.5, 0)["fd_total_year"] == 1
    for y, g, text in ((2, -8, "past growth"), (2, 1, "within 40 years"), (2, float("nan"), "no 5-year")):
        assert np.isnan(fd(y, g)["fd_income_year"]) and text in fd(y, g)["fd_note"]


def test_priority_multiplies_so_a_weak_factor_shows():
    base = {"score_safety": 90.0, "score_quality": 70.0, "score_valuation": 80.0, "yield_safe_pct": 7.0, "fd_growth_pct": 0.0, "vs_nifty_6m": 5.0}
    income, growth = ({**CFG, "priority": {**CFG["priority"], "style": s}} for s in ("income", "growth"))
    p = lambda cfg=income, **kw: P.priority({**base, **kw}, cfg)
    assert all(sum(w.values()) == pytest.approx(1) for w in CFG["priority"]["weights"].values())
    r = p()
    assert (r["f_fundamentals"], r["f_fd"], r["f_valuation"], r["f_market"]) == (80, pytest.approx(100), 80, 100)
    assert r["priority"] == pytest.approx(80 ** 0.40 * 100 ** 0.30 * 80 ** 0.15 * 100 ** 0.15)
    assert p(yield_safe_pct=2.0)["priority"] < 65 < r["priority"]                     # good company, little income
    assert p(fd_growth_pct=float("nan"), yield_safe_pct=3.5)["f_fd"] == pytest.approx(50)      # unknown growth counts as none
    assert p(yield_safe_pct=6.0, fd_growth_pct=8.0)["f_fd"] == 100 and np.isnan(p(score_valuation=float("nan"))["priority"])
    assert p(score_valuation=0.0)["priority"] == p(score_valuation=10.0)["priority"] > 0
    assert p(growth)["priority"] == pytest.approx(80 ** 0.60 * 100 ** 0.10 * 80 ** 0.15 * 100 ** 0.15)
    assert p(growth, yield_safe_pct=2.0)["priority"] > p(yield_safe_pct=2.0)["priority"]


def test_a_stock_falling_more_than_the_nifty_loses_priority():
    fell = prices(100.0)
    fell[fell.index > T - pd.Timedelta(days=60)] = 80.0                               # -20% in 6 months
    alone, with_market, unknown = (ev(close=fell, nifty_6m=n) for n in (10.0, -20.0, float("nan")))
    assert alone["f_market"] == pytest.approx(0) and with_market["f_market"] == 100   # the whole market fell: not the stock's fault
    assert alone["priority"] == pytest.approx(with_market["priority"] * 0.1 ** 0.15)
    assert unknown["priority"] == pytest.approx((with_market["priority"] / 100 ** 0.15) ** (1 / 0.85))
    assert P.price_change(fell, 182) == pytest.approx(-20) and np.isnan(P.price_change(None, 182)) and np.isnan(P.price_change(fell.tail(5), 182))


def test_buy_below_needs_both_yield_and_pe():
    m = {"yield_median_5y_pct": 5.0, "dps_safe": 5.0, "pe_median_5y": 8.0, "eps_ttm": 10.0}
    assert P.buy_below(m) == 80
    assert math.isnan(P.buy_below({**m, "pe_median_5y": float("nan")}))


def test_falling_price_with_falling_profit_is_a_caution():
    f = fund(price=60)
    f["profit_loss"]["data"]["Net Profit"]["TTM"] = 900
    m = ev(close=last_price(60), f=f)
    assert m["signal"] == "CAUTION" and "trap" in m["why"]


def test_doubtful_data_is_a_caution():
    assert "disagree" in ev(d=yearly([10.0] * 11))["why"]
    assert "split" in ev(suspect=True)["why"]
    assert "no amount" in ev(no_amount=[pd.Timestamp("2026-07-01")])["why"]


def test_an_announced_ex_date_replaces_the_estimate():
    assert ev()["next_ex"] == pd.Timestamp("2027-07-10") and ev()["announced"] is None
    m = ev(announced=(pd.Timestamp("2026-12-30"), 3.0))
    assert m["next_ex"] == pd.Timestamp("2026-12-30")


# ---------------------------------------------------------------- basket
def test_basket_limits_an_industry_and_fills_empty_months():
    row = lambda s, i, sc, m, sig="ACCUMULATE": {"symbol": s, "industry": i, "priority": sc, "months": m, "signal": sig,
                                               "yield_safe_pct": 4.0}
    rows = [row("A", "IT", 80, {7: 1.0}), row("B", "IT", 79, {7: 1.0}), row("C", "IT", 78, {7: 1.0}),
            row("D", "Oil", 77, {2: 1.0}), row("E", "Oil", 99, {3: 1.0}, "WAIT"), row("F", "Gas", 99, {4: 1.0}, "BUY ZONE"),
            row("G", "Steel", 59, {5: 1.0}), row("H", "Tea", float("nan"), {6: 1.0})]        # low or unknown priority: not planned
    b = P.pick_basket(rows, CFG)
    assert [r["symbol"] for r in b] == ["A", "D", "B"]          # D's new month beats B's extra 2 points
    cal = P.income_calendar(b, CFG)
    assert sum(cal.values()) == pytest.approx(4000) and cal[8] == pytest.approx(4000 * 2 / 3)


def test_good_value_far_from_the_low_is_not_accumulate():
    c = prices(100.0)
    c[c.index <= T - pd.Timedelta(days=60)] = 60.0                                  # doubled since: low 60, now 90
    c.iloc[-1] = 90.0
    m = ev(close=c, d=yearly([5.0] * 11))
    assert m["low_52w"] == 60 and m["above_low_pct"] == pytest.approx(50) and m["signal"] != "ACCUMULATE"
    base = {**ev(prices(90.0)), "buy_below": 100.0, "close": 90.0, "part_prices": [95.0, 85.0, 75.0], "priority": 74.9}
    for above, want in ((10.0, "ACCUMULATE"), (10.1, "BUY ZONE"), (float("nan"), "BUY ZONE")):
        assert P.signal({**base, "above_low_pct": above}, CFG)[0] == want
    trap = {**base, "above_low_pct": 0.0, "return_6m_pct": -30, "profit_vs_last_year_pct": -5}
    assert P.signal(trap, CFG)[0] == "CAUTION"                                      # near the low because profit falls
    assert P.accumulate_below({"priority": 74.9, "score_quality": 80, "buy_below": 100.0, "part_prices": [100.0], "low_52w": 80.0}, CFG) == pytest.approx(88)
    assert P.accumulate_below({"priority": 74.9, "score_quality": 80, "buy_below": 85.0, "part_prices": [85.0], "low_52w": 80.0}, CFG) == 85


def test_strong_stocks_have_their_own_list_away_from_the_low():
    base = {**ev(prices(90.0)), "buy_below": 100.0, "close": 90.0, "above_low_pct": 30.0, "part_prices": [95.0, 85.0, 75.0], "priority": 75.0}
    sig = lambda **kw: P.signal({**base, **kw}, CFG)[0]
    assert sig() == "STRONG" and sig(above_low_pct=5.0) == "ACCUMULATE"                    # near the low: the first list, as before
    assert sig(priority=74.9) == sig(part_prices=[89.0, 80.0, 70.0]) == sig(score_quality=59) == sig(priority=float("nan")) == "BUY ZONE"
    assert sig(gate_failures=["x"]) == "REJECT"
    assert P.accumulate_below({"priority": 75.0, "score_quality": 80, "buy_below": 100.0, "part_prices": [95.0], "low_52w": 60.0}, CFG) == 95
    st, r = plan_run({}, "2026-01-05", 140.0, "STRONG")
    assert P.due_now(r) and plan_run(st, "2026-02-04", 140.0)[0]["A"]["reached"][1]          # moving between the lists keeps the plan
    both = lambda s: [{"symbol": "A", "signal": s, "shortlist": "core", "plan": st["A"]}]
    _, _, state = P.message_due(both("STRONG"), {}, "2026-12-21", date(2026, 12, 21))
    assert not P.message_due(both("ACCUMULATE"), state, "2026-12-22", date(2026, 12, 22))[0]


def test_a_moved_ex_date_is_not_a_dividend_cut():
    moved = divs(**{"d2024-07-18": 6, "d2025-01-27": 6, "d2025-04-30": 6, "d2025-10-27": 6, "d2026-04-30": 6, "d2026-11-02": 6})
    assert P.dividend_drop(moved, T) == 0                                             # 18 then 12, but every payment is 6
    cut = divs(**{"d2025-01-28": 6, "d2025-07-28": 5, "d2026-01-27": 6, "d2026-07-27": 2})
    assert P.dividend_drop(cut, T) == pytest.approx(300 / 11)
    assert P.dividend_drop(yearly([4, 5, 6]), T) == 0 and np.isnan(P.dividend_drop(yearly([5]), T))


def test_shortlist_takes_the_best_of_each_industry_that_passes():
    row = lambda s, pr, i, sig="STRONG", **kw: {"symbol": s, "priority": pr, "industry": i, "signal": sig, "years_paid": 9, "payout_3y_pct": 50.0,
                                                "dividend_drop_pct": 0.0, **kw}
    rows = [row("A", 80, "IT"), row("B", 90, "IT"), row("C", 85, "Metal", "ACCUMULATE"), row("D", 95, "Oil", years_paid=5),
            row("E", 88, "Food", payout_3y_pct=91.0), row("F", 87, "IT", dividend_drop_pct=27.0), row("G", 74.9, "Bank"),
            row("H", 99, "Gas", "BUY ZONE"), row("I", 79, "IT"), row("J", 78, "IT"), row("K", 77, "Tea", payout_3y_pct=float("nan"))]
    core, reserve = P.set_shortlist(rows, CFG)
    assert [r["symbol"] for r in core] == ["B", "C"] and [r["symbol"] for r in reserve] == ["A", "I"]
    why = {r["symbol"]: r["shortlist_why"] for r in P.left_out(rows)}
    assert set(why) == {"D", "E", "F", "J", "K"} and "5 unbroken" in why["D"] and "91%" in why["E"] and "27%" in why["F"] and "unknown" in why["K"]


def test_a_weak_business_or_a_small_fall_is_not_accumulate():
    base = {**ev(prices(90.0)), "buy_below": 100.0, "close": 90.0, "above_low_pct": 5.0, "part_prices": [95.0, 85.0, 75.0]}
    sig = lambda **kw: P.signal({**base, **kw}, CFG)[0]
    assert sig() == "ACCUMULATE" and sig(score_quality=59) == "WAIT" and sig(part_prices=[89.0, 80.0, 70.0]) == "BUY ZONE"


def test_nifty_trend():
    up = prices(100.0)
    up.iloc[-1] = 110.0
    down = up.copy()
    down.iloc[-1] = 90.0
    assert not P.nifty_trend(up)["falling"] and P.nifty_trend(down)["falling"]
    assert "Stay with the plan" in P.market_text(P.nifty_trend(down), CFG)
    dip = prices(80.0)
    dip.iloc[-200:-70], dip.iloc[-1] = 120.0, 85.0                       # under its average, but up on 3 months ago
    assert not P.nifty_trend(dip)["falling"]
    assert P.nifty_trend(up.tail(50)) is None and "unknown" in P.market_text(None, CFG)


def test_part_prices_follow_the_high_but_never_pass_buy_below():
    assert P.part_prices({"high_52w": 200.0, "buy_below": 190.0}, CFG) == pytest.approx([170, 150, 130])
    assert P.part_prices({"high_52w": 200.0, "buy_below": 85.0}, CFG) == pytest.approx([85, 75, 65])


def plan_run(old, day, close, signal="ACCUMULATE", acts=()):
    r = {"symbol": "A", "signal": signal, "close": close, "part_prices": [170.0, 150.0, 130.0]}
    return P.update_plans([r], old, D.Dividends(list(acts), day), CFG), r


def test_a_plan_keeps_its_prices_and_buys_one_part_a_month():
    st, r = plan_run({}, "2026-01-05", 140.0)
    assert st["A"]["reached"] == ["2026-01-05", None, None] and P.due_now(r)         # part 2's price is reached too, but waits
    assert P.buy_text(st["A"], 140.0, CFG) == "Part 1 of 3: buy up to ₹170. Next part: ₹150 or less, from 04 Feb"
    assert plan_run(st, "2026-01-05", 140.0)[0] == st                                # same date again
    st, r = plan_run(st, "2026-02-03", 140.0)
    assert st["A"]["reached"][1] is None and not P.due_now(r) and "wait for ₹170 or less" in P.buy_text(st["A"], 171.0, CFG)
    assert plan_run(st, "2026-02-04", 140.0, "CAUTION")[0]["A"]["reached"][1] is None      # a doubt stops buying
    assert plan_run(st, "2026-02-04", 151.0)[0]["A"]["reached"][1] is None
    st, r = plan_run(st, "2026-02-04", 140.0, "BUY ZONE")
    assert st["A"]["reached"][1] == "2026-02-04" and st["A"]["prices"] == [170, 150, 130]
    split = [{"s": "A", "ex": "2026-03-02", "k": "split", "n": 10, "d": 5}]
    st, _ = plan_run(st, "2026-03-10", 66.0, acts=split)
    assert st["A"]["prices"] == [85, 75, 65] and st["A"]["reached"][2] is None
    assert plan_run(st, "2026-03-11", 66.0, acts=split)[0]["A"]["prices"] == [85, 75, 65]      # counted once
    assert P.update_plans([], st, D.Dividends([], "2026-04-01"), CFG) == st                  # no data today: kept
    assert plan_run(st, "2027-01-05", 160.0)[0]["A"]["start"] == "2027-01-05"                # a year later: a new plan
    assert "A" not in plan_run(st, "2027-01-05", 160.0, "WAIT")[0]


def test_a_reached_part_is_news_on_or_off_the_shortlist():
    row = lambda n, sig="ACCUMULATE": [{"symbol": "A", "signal": sig, "plan": {"reached": ["x"] * n + [None] * (3 - n)}}]
    due = lambda rows, st, day: P.message_due(rows, st, day, date.fromisoformat(day))
    _, _, st = due(row(1), {}, "2026-12-21")
    ok, _, st = due(row(1, "BUY ZONE"), st, "2026-12-22")
    assert not ok
    ok, text, st = due(row(2, "BUY ZONE"), st, "2026-12-23")
    assert ok and text == ""                                                          # the message has a section for it
    ok, _, st = due(row(2), st, "2026-12-24")
    assert not ok


def test_activity_compares_ten_sessions_with_the_120_before():
    bars = [{"date": f"{d:%Y-%m-%d}", "volume": 100, "delivery_pct": 50} for d in pd.bdate_range(end="2026-12-24", periods=140)]
    for b in bars[-10:]:
        b.update(volume=60, delivery_pct=75)
    div = D.Dividends([], "2026-12-24")
    assert D.activity(FakeApi(bars={"A": bars}), "A", div) == pytest.approx((0.6, 0.9))
    assert np.isnan(D.activity(FakeApi(bars={"A": bars[:100]}), "A", div)).all() and np.isnan(D.activity(FakeApi(), "A", div)).all()


def test_nifty_comes_from_the_bhavcopy_and_a_split_is_not_a_crash(store):
    for i, v in enumerate((280, 281, 282)):
        bhav(store, f"2026122{i}", NIFTYBEES=v)
    assert D.etf_closes("NIFTYBEES", "2026-12-21").tolist() == [280, 281]
    bhav(store, "20261223", NIFTYBEES=28.2)
    assert D.etf_closes("NIFTYBEES", "2026-12-23") is None


def test_empty_months_name_the_stock_and_price_to_wait_for():
    row = lambda s, sig, m, now, below, score=80: {"symbol": s, "signal": sig, "months": m, "close": now, "accumulate_below": below,
                                                   "score": score, "score_quality": 80, "yield_safe_pct": 4.0, "industry": s}
    held = row("H", "ACCUMULATE", {k: 1 / 11 for k in range(1, 13) if k != 5}, 90, 95)     # ex-date in May pays in June
    rows = [held, row("FAR", "BUY ZONE", {5: 1.0}, 150, 100), row("CLOSE", "NEAR", {5: 1.0}, 105, 100),
            row("WEAK", "WAIT", {5: 1.0}, 90, 100, 50), row("TRAP", "CAUTION", {5: 1.0}, 90, 100)]
    fill = P.months_to_fill(rows, [held], [{"symbol": "PGINVIT", "months": {5: 1.0}}], CFG)
    assert [(m, [r["symbol"] for r in s], t) for m, s, t in fill] == [(6, ["CLOSE", "FAR"], ["PGINVIT"])]


# ---------------------------------------------------------------- quota
def test_call_budget_by_day_type(tmp_path, monkeypatch):
    (tmp_path / "NSE_holidays_2026.csv").write_text("Sr. No,Date,Day\n1,26-Jan-2026,Monday\n")
    assert not D.is_trading_day(date(2026, 12, 26), tmp_path)   # Saturday
    assert not D.is_trading_day(date(2026, 1, 26), tmp_path)    # holiday
    assert D.is_trading_day(date(2026, 12, 24), tmp_path)
    for trading, day, month, want in [(True, 2500, 9000, 800), (False, 2500, 9000, 2500), (False, 2496, 9000, 2496),
                                      (True, 300, 9000, 300), (False, 2500, 40, 40), (True, None, None, 800)]:
        monkeypatch.setattr(D, "is_trading_day", lambda d, t=trading: t)
        assert D.call_budget(CFG["data"], date(2026, 12, 26), day, month) == want


def test_empty_token_line_does_not_hide_the_next_file(tmp_path, monkeypatch):
    monkeypatch.setenv("TT_TOKEN", "")
    (tmp_path / "a").write_text("TT_TOKEN=\n")
    (tmp_path / "b").write_text("TT_TOKEN=abc\n")
    assert D.load_token({"token_files": [str(tmp_path / "a"), str(tmp_path / "b")]}, "TT_TOKEN")
    assert os.environ["TT_TOKEN"] == "abc"


def test_fast_safe_dividend_matches_the_plain_one():
    d = divs(d2019_03_05=3, d2020_08_01=9, d2021_02_01=2, d2021_07_20=40, d2022_08_11=5, d2024_07_01=6, d2025_07_28=7,
             d2026_02_10=1)
    c, fast = P.safe_series(prices(), d)
    assert fast.tolist() == pytest.approx([P.safe_dps(d, t) for t in c.index])


def test_a_huge_discount_or_a_late_dividend_is_a_caution_not_a_buy():
    m = ev(close=last_price(55), f=fund(price=55))
    assert m["signal"] == "CAUTION" and "marked it down" in m["why"]
    late = divs(d2022_12_05=5, d2023_12_05=5, d2024_12_05=5, d2025_12_05=5)       # Dec 2026 payment not seen yet
    m = ev(d=late)
    assert m["signal"] == "CAUTION" and "late or cut" in m["why"]


# ---------------------------------------------------------------- pipeline step
def rows_of(*buy, wait=()):
    return [{"symbol": s, "signal": "ACCUMULATE", "shortlist": "core"} for s in buy] + [{"symbol": s, "signal": "WAIT"} for s in wait]


def test_the_message_has_only_what_is_needed_to_buy():
    plan = lambda *reached: {"prices": [615.0, 542.0, 470.0], "asof": "2026-12-24", "reached": [*reached, None, None, None][:3]}
    row = lambda s, kind, pr, pl, sig="STRONG", close=549.0: {"symbol": s, "signal": sig, "shortlist": kind, "priority": pr, "close": close, "plan": pl,
                                                              "yield_safe_pct": 2.4, "asof": T}
    rows = [row("LOW", "core", 80, plan("2026-12-24")), row("TOP", "core", 90, plan("2026-12-24")), row("RES", "reserve", 95, plan("2026-11-01")),
            row("OTHER", None, 70, plan("2026-12-24")), row("PART2", None, 60, plan("2026-11-01", "2026-12-24"), "BUY ZONE", 540.0)]
    text = P.telegram_text(rows, CFG)
    assert text.index("TOP") < text.index("LOW") < text.index("RES") < text.index("PART2") and "OTHER" not in text
    assert "Part 1 of 3: buy up to ₹615. Next part: ₹542 or less, from 23 Jan" in text
    assert "Part 1 of 3: buy up to ₹615. Next part: ₹542 or less\n" in text                # its 30 days are over
    assert "Part 2 of 3: buy up to ₹542. Next part: ₹470 or less, from 23 Jan" in text
    assert "None today." in P.telegram_text(rows[3:4], CFG)


def test_message_weekly_and_on_change_only():
    d = date
    due, text, st = P.message_due(rows_of("A", "B"), {}, "2026-12-24", d(2026, 12, 25))
    assert due and text == ""                                                     # first ever: no "new" list
    due, _, st = P.message_due(rows_of("A", "B"), st, "2026-12-25", d(2026, 12, 26))
    assert not due                                                                # same week, same list
    due, text, st = P.message_due(rows_of("A", "C", wait=["B"]), st, "2026-12-26", d(2026, 12, 27))
    assert due and "New on the shortlist: C" in text and "Left the shortlist: B" in text
    assert not P.message_due(rows_of("A", wait=["B", "C"]), st, "2026-12-27", d(2026, 12, 27))[0]     # leaving alone can wait
    again = P.message_due(rows_of("A", "C", wait=["B"]), st, "2026-12-26", d(2026, 12, 27))
    assert again == (due, text, st)                                               # rerun of the same date
    due, _, st = P.message_due(rows_of("A", "C"), st, "2026-12-28", d(2026, 12, 29))
    assert due                                                                    # new week
    assert not P.message_due(rows_of("Z"), st, "2026-11-02", d(2026, 12, 29))[0]  # old date by hand


def test_a_stock_without_data_today_has_not_left_the_list():
    _, _, st = P.message_due(rows_of("A", "B"), {}, "2026-12-24", date(2026, 12, 24))
    due, _, st = P.message_due(rows_of("A"), st, "2026-12-25", date(2026, 12, 25))
    assert not due
    assert not P.message_due(rows_of("A", "B"), st, "2026-12-26", date(2026, 12, 26))[0]


# ---------------------------------------------------------------- Tapetide actions and prices
class FakeApi:
    """Serves corporate actions and prices from memory; `fail_after` simulates the call limit."""

    def __init__(self, acts=(), bars=None, fail_after=10**9):
        self.acts, self.bars, self.left, self.calls, self.log = list(acts), bars or {}, fail_after, 0, []

    def can(self, n=1):
        return self.left >= n

    def get(self, path, **q):
        if self.left <= 0:
            return None
        self.left -= 1
        self.calls += 1
        self.log.append((path, q))
        if path.startswith("/stocks/"):
            return {"data": self.bars.get(path.split("/")[2], [])}
        hit = [a for a in self.acts if a["action_type"] == q["type"] and q["from"] <= a["ex_date"] <= q["to"]]
        i = int(q.get("cursor", 0))
        return {"data": hit[i:i + 2], "meta": {"has_more": i + 2 < len(hit), "next_cursor": str(i + 2)}}


def act(sym, ex, kind="dividend", amount=None, num=None, den=None, dtype=None, **kw):
    return {"symbol": sym, "ex_date": ex, "action_type": kind, "dividend_per_share_inr": amount, "dividend_type": dtype,
            "ratio_numerator": num, "ratio_denominator": den, "series": "EQ", **kw}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "STORE", tmp_path / "store")
    monkeypatch.setattr(D, "MARKET", tmp_path)
    return tmp_path


TODAY = date(2026, 12, 26)


def test_actions_pages_duplicates_specials_and_nameless_rows(store):
    api = FakeApi([act("ACC", "2018-02-14", amount=14), act("ACC", "2018-02-14", amount=14),            # repeated record
                   act("TCS", "2026-01-16", amount=11, dtype="interim"), act("TCS", "2026-01-16", amount=46, dtype="special"),
                   act(None, "2026-03-01", amount=9), act("X", "2026-08-01"), act("IOC", "2026-12-30", amount=3)])
    d = D.Dividends(D.actions(api, TODAY), "2026-12-24")
    assert d.series("ACC").tolist() == [14] and d.series("TCS").tolist() == [57]
    assert d.series("X").empty and d.without_amount("X") == [pd.Timestamp("2026-08-01")]
    assert d.series("IOC").empty and d.announced("IOC") == (pd.Timestamp("2026-12-30"), 3)


def test_splits_and_bonuses_restate_earlier_dividends():
    rows = [{"s": "A", "ex": "2020-07-01", "k": "dividend", "a": 100}, {"s": "A", "ex": "2021-07-01", "k": "split", "n": 10, "d": 2},
            {"s": "A", "ex": "2022-07-01", "k": "dividend", "a": 20}, {"s": "A", "ex": "2023-07-01", "k": "bonus", "n": 1, "d": 1},
            {"s": "A", "ex": "2024-07-01", "k": "dividend", "a": 10}, {"s": "A", "ex": "2027-01-10", "k": "split", "n": 2, "d": 1}]
    assert D.Dividends(rows, "2026-12-24").series("A").tolist() == pytest.approx([10, 10, 10])


def test_a_payment_listed_twice_counts_once():
    row = lambda ex, a, t=None, text=None: {"s": "A", "ex": ex, "k": "dividend", "a": a, "t": t, "subject": text}
    s = lambda *r: sum(D.Dividends(r, "2026-12-24").series("A"))
    day = "2026-09-18"
    assert s(row(day, 2.75, "final", "Dividend - Rs 2.75"), row(day, 2.75, None, "Dividend - Rs 2.75")) == 2.75      # RITES
    assert s(row(day, 6, "interim", "Interim Dividend - Rs 6"), row(day, 6, None, "Dividend - Rs 6")) == 12          # LALPATHLAB
    both = "Final Dividend Rs 15 / Special Dividend Rs 15"
    assert s(row(day, 15, "final", both), row(day, 15, "special", both), row(day, 15, None, both)) == 30
    assert s(row(day, 32, "interim", "Interim Dividend - Rs 32"), row(day, 32, "interim", "dividend Interim 1")) == 32
    assert s(row("2026-09-10", 32, "interim", "dividend Interim"), row(day, 32, "interim", "Interim Dividend - Rs 32")) == 32
    assert s(row(day, 2, "interim", "dividend Interim")) == 2                        # only a placeholder so far: it counts
    d = D.Dividends([row("2026-08-21", 45), row("2026-08-27", 45, "final")], "2026-12-24").series("A")                # PGHL
    assert d.to_dict() == {pd.Timestamp("2026-08-27"): 45}
    assert s(row("2026-08-01", 5, "interim"), row("2026-11-01", 5)) == 10


def test_a_payment_missing_from_the_feed_is_taken_from_the_accounts():
    d = divs(d2023_09_08=7.2, d2024_09_11=10, d2025_09_04=10, d2026_09_04=13.25)                                      # GICRE
    f, listed = fund(payout=20), pd.Timestamp("2021-07-05")
    assert P.years_paid(d, T) == 4 and P.may_have_gap(d, T, 5)
    full, fy = P.fill_from_accounts(d, f, T, listed, 5)
    assert fy == 2022 and P.years_paid(full, T) == 5 and len(full) == len(d) + 1
    assert P.fill_from_accounts(d, fund(payout=0), T, listed, 5)[1] is None                 # the accounts say none was paid
    assert P.fill_from_accounts(d, f, T, pd.Timestamp("2023-01-02"), 5)[1] is None          # not listed yet
    assert P.fill_from_accounts(yearly([5] * 6), f, T, listed, 5)[1] is None                # long enough already
    skipped = divs(d2022_08_22=14, d2024_02_21=15, d2024_08_09=11, d2025_08_14=10, d2026_08_14=10)                    # HINDPETRO
    assert P.fill_from_accounts(skipped, f, T, listed, 4)[1] is None
    assert not P.may_have_gap(divs(d2025_07_01=5, d2026_07_01=5), T, 5)


def test_history_is_fetched_once_then_only_a_short_window(store):
    acts = [act("A", f"{y}-07-10", amount=5) for y in range(2018, 2027)]
    D.actions(FakeApi(acts), TODAY)
    again = FakeApi(acts)
    assert len(D.actions(again, TODAY)) == 9 and again.calls == 0                       # same day: nothing to do
    acts[-1] = act("A", "2026-07-10", amount=5)
    acts += [act("A", "2026-12-20", amount=2), act("A", "2027-01-15", amount=4)]
    later = FakeApi(acts)
    d = D.Dividends(D.actions(later, date(2026, 12, 28)), "2026-12-28")
    assert later.calls == 5 and d.series("A").iloc[-1] == 2 and d.announced("A")[1] == 4
    new_year = D.Dividends(D.actions(FakeApi(acts), date(2027, 1, 20)), "2027-01-20")
    assert new_year.series("A").iloc[-1] == 4 and len(new_year.series("A")) == 11       # the year change loses/doubles nothing


def test_a_withdrawn_dividend_disappears(store):
    D.actions(FakeApi([act("A", "2027-01-15", amount=4)]), TODAY)
    d = D.Dividends(D.actions(FakeApi([]), date(2026, 12, 27)), "2026-12-24")
    assert d.announced("A") is None


def test_half_a_history_is_never_scored_and_the_next_run_continues(store):
    acts = [act("A", f"{y}-07-10", amount=5) for y in range(2018, 2027)]
    with pytest.raises(SystemExit):
        D.actions(FakeApi(acts, fail_after=10), TODAY)
    rest = FakeApi(acts)
    assert len([r for r in D.actions(rest, TODAY) if r["k"] == "dividend"]) == 9
    assert rest.calls == 9 * 3 + 2 - 10 + 5


def bhav(store, day, **closes):
    f = store / "bhavcopy" / "nse" / f"BhavCopy_NSE_CM_{day}.csv"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("TckrSymb,SctySrs,ClsPric\n" + "".join(f"{s},EQ,{v}\n" for s, v in closes.items()))


def test_prices_are_bought_once_then_extended_from_the_bhavcopy(store):
    bars = {"A": [{"date": "2026-12-22", "close": 100}, {"date": "2026-12-23", "close": 101}]}
    bhav(store, "20261223", A=101)
    div = D.Dividends([], "2026-12-23")
    s, _ = D.prices(FakeApi(bars=bars), ["A"], CFG["data"], div)
    assert s["A"].tolist() == [100, 101]
    bhav(store, "20261224", A=103)
    api = FakeApi(bars=bars)
    s, sus = D.prices(api, ["A"], CFG["data"], D.Dividends([], "2026-12-24"))
    assert s["A"].tolist() == [100, 101, 103] and api.calls == 0 and not sus
    bhav(store, "20261228", A=20)                                                       # split nobody recorded
    _, sus = D.prices(FakeApi(bars=bars), ["A"], CFG["data"], D.Dividends([], "2026-12-28"))
    assert sus == {"A"}


def test_a_split_refreshes_saved_prices_or_drops_them(store):
    old = {"A": [{"date": "2026-12-23", "close": 100}]}
    D.prices(FakeApi(bars=old), ["A"], CFG["data"], D.Dividends([], "2026-12-23"))
    split = D.Dividends([{"s": "A", "ex": "2026-12-24", "k": "split", "n": 10, "d": 2}], "2026-12-24")
    assert D.prices(FakeApi(fail_after=0), ["A"], CFG["data"], split)[0] == {}
    new = {"A": [{"date": "2026-12-23", "close": 20}, {"date": "2026-12-24", "close": 21}]}
    assert D.prices(FakeApi(bars=new), ["A"], CFG["data"], split)[0]["A"].tolist() == [20, 21]


def test_accounts_are_renewed_a_tenth_a_day_oldest_first(store, monkeypatch):
    import os
    import time
    syms, names, folder = [f"S{i:02d}" for i in range(20)], ("quote", *(f"fin_{x}" for x in D.SECTIONS)), store / "raw" / "tapetide" / D.F.STORE
    folder.mkdir(parents=True)
    table = {"data": {"periods": ["Mar 2026"], "data": {"x": [1]}}}
    payload = lambda name: {"data": {"symbol": "S", "price": 1}} if name == "quote" else table
    for i, s in enumerate(syms):
        for n in names:
            f = folder / f"{s}__{n}.json"
            f.write_text(json.dumps(payload(n)), encoding="utf-8")
            os.utime(f, (time.time() - (100 - i) * 86400,) * 2)                        # S00 is the oldest
    monkeypatch.setattr(D.F, "table_for", lambda p, s: p["data"])
    log = []

    class Client:
        def get(self, path, **kw):
            log.append(path.split("/")[2])
            return payload("quote" if path.endswith("quote") else "fin")

    class A:
        client, calls = Client(), 0

        def can(self, n=1):
            return True
    day = [date(2026, 12, 28)]
    monkeypatch.setattr(D, "date", type("d", (date,), {"today": classmethod(lambda c: day[0])}))
    D.fundamentals(A(), syms[:1], CFG["data"], {"output": {}}, renewing=False)
    assert not log
    run = lambda: (log.clear(), D.fundamentals(A(), syms, CFG["data"], {"output": {}}), sorted(set(log)))[2]
    assert run() == ["S00", "S01"] and len(log) == 2 * len(names)
    assert run() == []                                                                # same day again
    seen = ["S00", "S01"]
    for d in range(29, 38):
        day[0] = date(2026, 12, 28) + timedelta(days=d - 28)
        seen += run()
    assert sorted(seen) == syms                                                       # ten runs: each stock exactly once


def test_nothing_is_downloaded_after_the_deadline(monkeypatch):
    api = D.Api(CFG["data"], {}, offline=True)
    api.client, api.budget = type("C", (), {"calls": 0, "get": lambda *a, **k: pytest.fail("called after the deadline")})(), 99
    monkeypatch.setattr(D, "_deadline", 0)
    assert api.can() is False and api.get("/x") is None


def test_capital_repaid_by_a_trust_is_read_from_the_filing():
    text = ("Distribution - Rs 3 Per Unit Consist Of Rs 1.69 Per Unit As Interest/ Re 0.62 Per Unit As Dividend/ "
            "Re 0.68 Per Unit As Repayment Of Spv Debt/ Re 0.01 Per Unit As Treasury Income")
    assert P.capital_share({(T, text): 3.0}) == pytest.approx(0.68 / 3 * 100)
    share = lambda t, a: P.capital_share({(T, t): a}) * a / 100
    assert share("Distribution - Rs 5.70 Per Unit Consists Of Rs 1.72 Per Unit As Dividend/ Rs 1.54 Per Unit As Interest/Rs 2.24 "
                 "Per Unit Repayemt Of Spv And Ncd/ Re 0.20 Per Unit Interest On Fd", 5.7) == pytest.approx(2.24)
    assert share("Distribution - Rs 6.67 Per Unit Consisting Of Dividend - Rs 4.17 Per Unit/ Repayment Of Spv Debt - Rs 2.50 "
                 "Per Unit", 6.67) == pytest.approx(2.5)
    assert math.isnan(P.capital_share({(T, "Distribution - Rs 3 Per Unit"): 3.0}))


def test_step_is_last_optional_and_configured():
    from pipeline.settings import build_step_configs
    steps = yaml.safe_load((ROOT / "config" / "pipeline.yaml").read_text(encoding="utf-8"))["steps"]
    assert [s["name"] for s in steps][-2:] == ["ipo", "dividend"] and steps[-1]["required"] is False
    assert build_step_configs()["dividend"]["data"]["calls_trading_day"] == 800


# ---------------------------------------------------------------- the file tradelog reads
def test_tradelog_file_follows_earlier_picks_and_is_plain_json():
    acts = [{"s": "OLD", "ex": f"{y}-07-10", "k": "dividend", "a": 5, "t": None} for y in range(2018, 2027)]
    acts += [{"s": "OLD", "ex": "2026-12-15", "k": "dividend", "a": 2, "t": "interim"},
             {"s": "OLD", "ex": "2026-12-16", "k": "split", "n": 10, "d": 5}, {"s": "OLD", "ex": "2026-12-30", "k": "dividend", "a": 3},
             {"s": "GONE", "ex": "2024-07-10", "k": "dividend", "a": 5}]
    div = D.Dividends(acts, "2026-12-24")
    row = {"symbol": "A", "announced": None, **ev()}
    row["pe"] = float("nan")
    out = P.for_tradelog([row], [row], [], ["X"], ["OLD", "GONE", "SUSPENDED"], div,
                         {"A": 100.0, "OLD": 500.0, "GONE": 50.0, "NIFTYBEES": 280.0}, CFG, True, "text", None, {"A": (98.5, 101.0)})
    out = json.loads(json.dumps(out, allow_nan=False))
    assert out["date"] == "2026-12-24" and out["picks"][0]["pe"] is None and len(out["basket"]["months"]) == 12
    assert out["picks"][0]["months"] == [7]
    t = out["track"]
    assert set(t) == {"A", "OLD", "GONE", "NIFTYBEES"}                               # suspended: tradelog keeps its last price
    assert (t["A"]["low"], t["A"]["high"]) == (98.5, 101.0) and "low" not in t["OLD"]
    assert t["A"]["dps_year"] == 0 and t["OLD"]["dps_year"] == P.safe_dps(div.series("OLD"), div.day) > 0                 # tradelog's yield on the price paid
    assert t["OLD"]["actions"] == [{"ex": "2026-12-15", "dividend": 2}, {"ex": "2026-12-16", "factor": 0.5}]
    assert "under the 2% screen" in t["OLD"]["off"] and "missed" in t["GONE"]["off"]


def test_tracked_stocks_survive_the_message_state():
    state = {"tracked": ["OLD"], "date": "2026-12-23", "buy": ["A"], "week": "2026-52"}                # as saved before the short message
    due, text, st = P.message_due([{"symbol": "A", "signal": "ACCUMULATE", "shortlist": "core"}], state, "2026-12-24", date(2026, 12, 25))
    assert (due, text, st["tracked"], "buy" in st) == (False, "", ["OLD"], False)


def test_a_holiday_file_with_two_digit_years_is_read(tmp_path):
    (tmp_path / "NSE_holidays_2027.csv").write_text("Sr. No,Date,Day\n1,26-Jan-27,Tuesday\n")
    assert not D.is_trading_day(date(2027, 1, 26), tmp_path) and D.is_trading_day(date(2027, 1, 27), tmp_path)
