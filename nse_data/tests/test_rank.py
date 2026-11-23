"""Offline tests for pipeline/rank.py (rank_readme.md section 13) and its pipeline integration."""
import dataclasses
import json
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from pipeline import cli
from pipeline.alerts import Alerts
from pipeline.config import Config, RankConfig, RankWeights, load_config
from pipeline.parser import CompositeParser
from pipeline.rank import (CRORE, avg_traded_value, backtest, compute_ranks, config_hash, explain_rank,
                           load_prices_csv, momentum_12_1, prices_before, rank_due, rebalance_dates, run_rank,
                           select_portfolio)
from pipeline.rawstore import RawStore
from pipeline.runner import Pipeline
from pipeline.store import Store
from pipeline.timeutil import IST, TradingCalendar
from tests.test_pipeline_e2e import Clock, FakeSource

AS_OF = "2026-11-20 09:30"
DAY = date(2026, 11, 20)
MCAP = 1e11                                   # INR 10,000 crore
USABLE = "2026-08-14T09:15:00+05:30"


def t(*a):
    return datetime(*a, tzinfo=IST)


# ------------------------------------------------------------------------------ builders
def add_metrics(store, sym, roe=0.15, profit=5e9, is_fin=0, shares=None, usable=USABLE, period_end="2026-06-30"):
    store.upsert_company(sym)
    with store.conn:
        store.conn.execute(
            "INSERT OR REPLACE INTO metrics(symbol,period_end,basis,usable_from,computed_at,is_financial,roe,"
            "net_profit_ttm,shares) VALUES(?,?,?,?,?,?,?,?,?)",
            (sym, period_end, "consolidated", usable, usable, is_fin, roe, profit, shares))


def add_score(store, sym, z_zone="safe", m_flag=0, usable=USABLE):
    with store.conn:
        store.conn.execute(
            "INSERT INTO scores(symbol,period_end,basis,usable_from,computed_at,is_financial,f_score,f_tests,"
            "z_score,z_zone,m_flag) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (sym, "2026-06-30", "consolidated", usable, usable, 0, 7, 9, 1.0, z_zone, m_flag))


def price_path(mom, day=DAY, base=100.0, jump_after_t1=0.0):
    """Flat until t-12m, geometric drift to base*(1+mom) at t-1m, then flat (optionally jump)."""
    d = pd.Timestamp(day)
    t12, t1 = d - pd.DateOffset(months=12), d - pd.DateOffset(months=1)

    def f(x):
        x = pd.Timestamp(x)
        if x <= t12:
            return base
        if x >= t1:
            return base * (1 + mom) * ((1 + jump_after_t1) if x > t1 else 1)
        frac = (x - t12) / (t1 - t12)
        return base * (1 + mom) ** frac
    return f


def add_prices(store, sym, mom=0.1, tv=10 * CRORE, start=date(2025, 6, 1), end=date(2026, 11, 27),
               skip=None, fn=None, jump_after_t1=0.0):
    fn = fn or price_path(mom, jump_after_t1=jump_after_t1)
    rows = []
    for d in pd.bdate_range(start, end):
        if skip and skip[0] <= d.date() <= skip[1]:
            continue
        rows.append((sym, d.date().isoformat(), float(fn(d)), tv))
    store.upsert_prices(rows, "test")


def add_mcap(store, sym, mcap=MCAP, as_of=date(2026, 11, 19)):
    store.upsert_market_cap(sym, as_of, mcap)


def stock(store, sym, ey=0.05, roe=0.15, mom=0.1, tv=10 * CRORE, mcap=MCAP, **kw):
    add_metrics(store, sym, roe=roe, profit=ey * mcap, **kw)
    add_mcap(store, sym, mcap)
    add_prices(store, sym, mom=mom, tv=tv)


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "db.sqlite"))


WORKED = {"A": (0.08, 0.12, 0.20), "B": (0.04, 0.25, 0.35), "C": (0.10, 0.08, -0.05),
          "D": (0.06, 0.18, 0.10), "E": (0.03, 0.30, 0.15)}


def worked(store):
    for s, (ey, roe, mom) in WORKED.items():
        stock(store, s, ey, roe, mom)


def ranked_only(df):
    return df[df["rank"].notna()].sort_values("rank")


# ===================================================================== 13.1 scoring / ranking
def test_worked_example_order(store):                                                   # R1
    worked(store)
    df = ranked_only(compute_ranks(store, AS_OF, RankConfig()))
    assert list(df["symbol"]) == ["B", "A", "E", "D", "C"]
    c = df.set_index("symbol").loc["C"]
    assert c["value_score"] == df["value_score"].max() == 100 and c["rank"] == 5
    b = df.set_index("symbol").loc["B"]                       # points 2+4+5 -> (40+80+100)/3
    assert b["total_score"] == pytest.approx(220 / 3)
    assert df.set_index("symbol").loc["A", "earnings_yield"] == pytest.approx(0.08)
    assert df.set_index("symbol").loc["A", "momentum"] == pytest.approx(0.20)


def test_loss_maker_ranks_low_on_value(store):                                          # R10
    worked(store)
    stock(store, "LOSS", ey=-0.02, roe=-0.05, mom=0.5)
    df = compute_ranks(store, AS_OF, RankConfig()).set_index("symbol")
    assert df.loc["LOSS", "earnings_yield"] < 0
    assert df.loc["LOSS", "value_score"] == df["value_score"].min()
    assert pd.notna(df.loc["LOSS", "rank"]) and pd.isna(df.loc["LOSS", "reason"])


def test_weights_change_order(store):                                                   # R11
    worked(store)
    cfg = RankConfig(weights=RankWeights(value=2, quality=1, momentum=1))
    df = ranked_only(compute_ranks(store, AS_OF, cfg))
    assert list(df["symbol"]) == ["A", "B", "C", "D", "E"]
    a = df.set_index("symbol").loc["A"]                       # (2*80 + 40 + 80) / 4
    assert a["total_score"] == pytest.approx(70.0)
    assert df.set_index("symbol").loc["C", "rank"] == 3       # cheap stock moved up from 5th


# ===================================================================== 13.2 prices / momentum
def write(path, text):
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_load_prices_csv(store, tmp_path):                                              # R2
    p = write(tmp_path / "p.csv", "symbol,date,close,traded_value\ninfy,2026-11-18,1523.4,8215000000\n"
                                  "INFY,2026-11-19,1531.1,7650000000\nNIFTY500_TRI,2026-11-19,34567.8,\n")
    assert load_prices_csv(store, p) == 3
    write(tmp_path / "p.csv", "symbol,date,close,traded_value\nINFY,2026-11-19,1540,7650000000\n")
    assert load_prices_csv(store, p) == 1
    rows = store.conn.execute("SELECT * FROM prices ORDER BY symbol, date").fetchall()
    assert len(rows) == 3
    assert [r["close"] for r in rows if r["symbol"] == "INFY"] == [1523.4, 1540.0]
    assert [r["traded_value"] for r in rows if r["symbol"] == "NIFTY500_TRI"] == [None]


@pytest.mark.parametrize("body,msg", [
    ("symbol,date,close\nINFY,2026-11-19,10\n", "missing column"),
    ("symbol,date,close,traded_value\nINFY,2026-11-18,10,1\nINFY,2026-11-19,0,1\n", "close must be > 0"),
    ("symbol,date,close,traded_value\nINFY,2026-11-18,10,1\nINFY,19-11-2026,10,1\n", "line 3"),
])
def test_load_prices_rejects_bad_rows(store, tmp_path, body, msg):                      # R3
    with pytest.raises(ValueError, match=msg):
        load_prices_csv(store, write(tmp_path / "bad.csv", body))
    assert store.conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0] == 0          # nothing partial


def test_momentum_skips_last_month(store):                                              # R4
    add_prices(store, "JUMP", mom=0.0, jump_after_t1=0.30)
    p = prices_before(store, DAY)
    assert p["close"].max() == pytest.approx(130.0)                                     # the jump is there
    m = momentum_12_1(p, DAY, RankConfig()).set_index("symbol")
    assert m.loc["JUMP", "momentum"] == pytest.approx(0.0, abs=1e-9)


def test_momentum_requires_history_and_fresh_prices(store):                             # R5
    for s in ("NEW", "GAP", "OK"):
        add_metrics(store, s)
        add_mcap(store, s)
    add_prices(store, "NEW", start=date(2026, 5, 20))                                   # listed 6 months ago
    add_prices(store, "GAP", skip=(date(2025, 10, 28), date(2025, 11, 25)))             # >10d gap at t-12m
    add_prices(store, "OK")
    df = compute_ranks(store, AS_OF, RankConfig()).set_index("symbol")
    assert df.loc["NEW", "reason"] == "short_history"
    assert df.loc["GAP", "reason"] == "short_history"
    assert pd.isna(df.loc["OK", "reason"])


def test_avg_traded_value():                                                            # R6
    dates = pd.bdate_range("2026-01-01", periods=100)
    p = pd.DataFrame({"symbol": "X", "date": dates, "close": 10.0, "traded_value": np.arange(100.0)})
    r = avg_traded_value(p, 63).set_index("symbol")
    assert r.loc["X", "avg_traded_value"] == pytest.approx(np.arange(37, 100).mean())
    # restricted to dates before `day`: the last 10 rows are ignored
    r = avg_traded_value(p, 63, day=dates[90]).set_index("symbol")
    assert r.loc["X", "avg_traded_value"] == pytest.approx(np.arange(27, 90).mean())


# ===================================================================== 13.3 eligibility
def test_excludes_financials_and_illiquid(store):                                       # R7
    worked(store)
    stock(store, "BANK", is_fin=1)
    stock(store, "THIN", tv=1 * CRORE)
    df = compute_ranks(store, AS_OF, RankConfig()).set_index("symbol")
    assert df.loc["BANK", "reason"] == "financial"
    assert df.loc["THIN", "reason"] == "illiquid"
    assert df["rank"].notna().sum() == 5


def test_size_cut_and_missing_market_cap(store):                                        # R8
    for i, s in enumerate(["S1", "S2", "S3", "S4", "S5"]):
        stock(store, s, mcap=MCAP * (5 - i))                 # S1 biggest ... S5 smallest
    add_metrics(store, "OLDMC")
    add_mcap(store, "OLDMC", as_of=date(2026, 10, 1))        # older than market_cap_max_age_days
    add_prices(store, "OLDMC")
    cfg = RankConfig(universe_top_by_mcap=3, derive_market_cap=False)
    df = compute_ranks(store, AS_OF, cfg).set_index("symbol")
    assert df.loc["S4", "reason"] == df.loc["S5", "reason"] == "too_small"
    assert df.loc["OLDMC", "reason"] == "no_market_cap"
    assert set(df.index[df["rank"].notna()]) == {"S1", "S2", "S3"}


def test_safety_filter(store):                                                          # R9
    worked(store)
    for s in ("ZD", "MF", "NOSC"):
        stock(store, s)
    add_score(store, "ZD", z_zone="distress")
    add_score(store, "MF", m_flag=1)
    add_score(store, "A")                                    # a healthy scored stock stays
    df = compute_ranks(store, AS_OF, RankConfig()).set_index("symbol")
    assert df.loc["ZD", "reason"] == df.loc["MF", "reason"] == "safety_filter"
    assert pd.isna(df.loc["NOSC", "reason"]) and pd.isna(df.loc["A", "reason"])
    off = compute_ranks(store, AS_OF, RankConfig(safety_filter=False)).set_index("symbol")
    assert pd.isna(off.loc["ZD", "reason"])


def test_missing_subject_excluded(store):                                               # R9b
    worked(store)
    stock(store, "NOROE", roe=None)
    df = compute_ranks(store, AS_OF, RankConfig()).set_index("symbol")
    assert df.loc["NOROE", "reason"] == "missing_quality"


# ===================================================================== 13.4 portfolio
def fake_ranked(n=60):
    return pd.DataFrame({"symbol": [f"S{i:02d}" for i in range(1, n + 1)],
                         "rank": pd.array(range(1, n + 1), dtype="Int64"), "reason": None})


def test_buffer_rule():                                                                 # R12
    r = fake_ranked()
    x, y = "S35", "S45"
    out = select_portfolio(r, {x, y}, top_n=20, buffer_n=40).set_index("symbol")
    assert out.loc[x, "action"] == "HOLD" and out.loc[x, "in_portfolio"] == 1
    assert out.loc[y, "action"] == "SELL" and out.loc[y, "in_portfolio"] == 0
    assert out["in_portfolio"].sum() == 20
    buys = out[out["action"] == "BUY"]
    assert len(buys) == 19 and set(buys.index) == {f"S{i:02d}" for i in range(1, 20)}


def test_sell_when_holding_becomes_ineligible(store):                                   # R12b
    worked(store)
    stock(store, "WAS", tv=1 * CRORE)                         # previously held, now illiquid
    out = run_rank(store, AS_OF, RankConfig(top_n=3, buffer_n=4), previous={"WAS", "B", "GONE"})
    out = out.set_index("symbol")
    assert out.loc["WAS", "action"] == "SELL" and out.loc["WAS", "reason"] == "illiquid"
    assert out.loc["GONE", "action"] == "SELL" and out.loc["GONE", "reason"] == "not_in_universe"
    assert out.loc["B", "action"] == "HOLD"
    assert out["in_portfolio"].sum() == 3


def test_saved_run_feeds_buffer_rule(store):
    worked(store)
    cfg = RankConfig(top_n=2, buffer_n=3)
    first = run_rank(store, AS_OF, cfg, save=True)
    assert set(first[first.in_portfolio == 1]["symbol"]) == {"B", "A"}
    assert store.previous_holdings(t(2026, 11, 21, 9, 30), config_hash(cfg)) == {"A", "B"}
    assert store.previous_holdings(t(2026, 11, 21, 9, 30), config_hash(RankConfig())) == set()
    again = run_rank(store, AS_OF, cfg, save=True)            # same as_of: replaced, not duplicated
    assert store.conn.execute("SELECT COUNT(*) FROM rank_scores").fetchone()[0] == len(again)


# ===================================================================== 13.5 config / CLI
def test_rank_config_defaults(tmp_path):                                                # R13
    p = tmp_path / "c.yaml"
    p.write_text("db_path: x.db\n", encoding="utf-8")
    rc = load_config(str(p)).rank
    assert (rc.top_n, rc.buffer_n, rc.universe_top_by_mcap, rc.min_traded_value_cr, rc.liquidity_days) == \
           (20, 40, 200, 5.0, 63)
    assert (rc.weights.value, rc.weights.quality, rc.weights.momentum) == (1, 1, 1)
    assert rc.rebalance_dates == ("08-20", "11-20", "02-20", "06-05") and rc.cost_bps == 40
    p.write_text("rank:\n  weights:\n    value: 3\n", encoding="utf-8")                 # partial override
    w = load_config(str(p)).rank.weights
    assert (w.value, w.quality, w.momentum) == (3, 1, 1)


@pytest.mark.parametrize("yaml_body,msg", [
    ("rank:\n  top_n: 20\n  buffer_n: 10\n", "buffer_n"),
    ("rank:\n  weights:\n    value: -1\n", "weights"),
    ("rank:\n  weights:\n    value: 0\n    quality: 0\n    momentum: 0\n", "weights"),
    ("rank:\n  rebalance_dates: ['13-01']\n", "MM-DD"),
    ("rank:\n  rebalance_dates: ['2026-08-20']\n", "MM-DD"),
    ("rank:\n  skip_months: 12\n", "skip_months"),
    ("rank:\n  rebalance_time: '25:00'\n", "HH:MM"),
    ("rank:\n  nope: 1\n", "Unknown config key"),
])
def test_rank_config_validation(tmp_path, yaml_body, msg):                              # R14
    p = tmp_path / "c.yaml"
    p.write_text(yaml_body, encoding="utf-8")
    with pytest.raises(ValueError, match=msg):
        load_config(str(p))


def cli_world(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    s = Store(str(tmp_path / "data" / "pipeline.db"))
    worked(s)
    stock(s, "THIN", tv=1 * CRORE)
    s.conn.close()


def test_cli_rank_writes_csv_and_saves(tmp_path, monkeypatch, capsys):                  # R15
    cli_world(tmp_path, monkeypatch)
    cli.main(["rank", "--as-of", AS_OF, "--top", "3", "--save", "--out", "f.csv"])
    out = capsys.readouterr().out
    assert "eligible 5 of 6" in out and "top 3 (buffer 40)" in out
    df = pd.read_csv(tmp_path / "f.csv")
    assert {"rank", "symbol", "action", "total_score", "value_score", "quality_score", "momentum_score",
            "market_cap_source", "config_hash"} <= set(df.columns)
    assert list(df.sort_values("rank")["symbol"]) == ["B", "A", "E", "D", "C"]       # excluded not shown
    s = Store(str(tmp_path / "data" / "pipeline.db"))
    rows = s.conn.execute("SELECT * FROM rank_scores").fetchall()
    assert len(rows) == 6 and all(r["config_hash"] for r in rows)
    assert {r["symbol"] for r in rows if r["in_portfolio"]} == {"B", "A", "E"}
    cli.main(["rank", "--as-of", AS_OF, "--show-excluded", "--out", "all.csv"])
    all_ = pd.read_csv(tmp_path / "all.csv").set_index("symbol")
    assert all_.loc["THIN", "reason"] == "illiquid"


def test_cli_rank_explain(tmp_path, monkeypatch, capsys):                               # R16
    cli_world(tmp_path, monkeypatch)
    capsys.readouterr()
    cli.main(["rank-explain", "b", "--as-of", AS_OF])
    r = json.loads(capsys.readouterr().out)
    assert r["rank"] == 1 and r["reason"] is None and r["eligible_stocks"] == 5
    assert r["value_score"] == pytest.approx(40) and r["market_cap_source"] == "loaded"
    assert r["inputs"]["momentum_recent"]["date"] == "2026-10-20"
    assert r["inputs"]["metrics_usable_from"] == USABLE
    cli.main(["rank-explain", "THIN", "--as-of", AS_OF])
    r = json.loads(capsys.readouterr().out)
    assert r["rank"] is None and r["reason"] == "illiquid"
    with pytest.raises(SystemExit):
        cli.main(["rank-explain", "NOPE", "--as-of", AS_OF])


def test_cli_load_prices(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    write(tmp_path / "p.csv", "symbol,date,close,traded_value\nINFY,2026-11-19,1531.1,7650000000\n")
    cli.main(["load-prices", "p.csv"])
    assert "loaded 1 prices" in capsys.readouterr().out
    write(tmp_path / "bad.csv", "symbol,date,close,traded_value\nINFY,2026-11-19,-1,1\n")
    with pytest.raises(SystemExit, match="close must be > 0"):
        cli.main(["load-prices", "bad.csv"])


# ===================================================================== 13.6 backtest
BT_START = date(2024, 6, 1)
BT_END = date(2026, 11, 27)


def bt_world(store, n=30, seed=None, stop=None):
    """n stocks. Without seed: stock i has constant daily drift g_i (increasing in i) and value /
    quality increasing in i, so score and next-period return are both increasing in i.
    With seed: random-walk prices and random value/quality (no signal)."""
    rng = np.random.default_rng(seed)
    days = pd.bdate_range(BT_START, BT_END)
    rows = []
    for i in range(n):
        s = f"S{i:02d}"
        if seed is None:
            ey, roe = 0.01 + 0.002 * i, 0.05 + 0.01 * i
            close = 100 * np.exp((0.0001 * i - 0.0015) * np.arange(len(days)))
        else:
            ey, roe = rng.uniform(0.01, 0.1), rng.uniform(0.0, 0.3)
            close = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, len(days))))
        add_metrics(store, s, roe=roe, profit=ey * MCAP, usable="2024-01-01T09:15:00+05:30")
        for d, c in zip(days, close):
            if stop and s == stop[0] and d.date() > stop[1]:
                break
            rows.append((s, d.date().isoformat(), float(c), 10 * CRORE))
        for d in pd.date_range(BT_START, BT_END, freq="7D"):                  # weekly market caps
            store.upsert_market_cap(s, d.date(), MCAP)
    rows += [("NIFTY500_TRI", d.date().isoformat(), 1000.0 * (1.0002 ** k), None) for k, d in enumerate(days)]
    store.upsert_prices(rows, "test")


BT_CFG = RankConfig(top_n=5, buffer_n=5, universe_top_by_mcap=0)


def test_backtest_finds_built_in_signal(store):                                         # R17
    bt_world(store)
    periods, summary = backtest(store, "2025-08-01", "2026-11-20", BT_CFG)
    assert summary["periods"] == len(periods) == 5           # 2025-08-20 ... 2026-08-20 -> 2026-11-20
    assert summary["hit_rate_top_vs_bottom"] == 1.0
    assert summary["score_ic"] > 0.9
    assert (periods["top_return_gross"] > periods["bottom_return"]).all()
    assert summary["reliable"] is False and "too short" in summary["warning"]
    assert periods["benchmark_return"].notna().all()
    assert summary["cagr_top_net"] > summary["cagr_universe"]


def test_backtest_no_signal(store):                                                     # R18
    bt_world(store, n=60, seed=7)
    monthly = dataclasses.replace(BT_CFG, top_n=10, buffer_n=10,
                                  rebalance_dates=tuple(f"{m:02d}-15" for m in range(1, 13)))
    periods, summary = backtest(store, "2025-06-01", "2026-11-20", monthly)
    assert summary["periods"] >= 15
    assert abs(summary["score_ic"]) < 0.1
    assert 0.25 <= summary["hit_rate_top_vs_bottom"] <= 0.75


def test_backtest_costs(store):                                                         # R19
    bt_world(store, n=30, seed=3)
    p0, _ = backtest(store, "2025-08-01", "2026-11-20", dataclasses.replace(BT_CFG, cost_bps=0))
    p1, _ = backtest(store, "2025-08-01", "2026-11-20", dataclasses.replace(BT_CFG, cost_bps=100))
    assert p0["turnover"].iloc[0] == 1.0
    assert (p0["top_return_net"] == p0["top_return_gross"]).all()
    gap = p0["top_return_net"] - p1["top_return_net"]
    assert np.allclose(gap, p1["turnover"] * 0.01)
    assert (p1["turnover"] <= 1.0).all()


def test_backtest_stale_exit(store):                                                    # R20
    bt_world(store, stop=("S29", date(2025, 10, 1)))          # best stock delisted mid first period
    periods, summary, pos = backtest(store, "2025-08-01", "2026-11-20", BT_CFG, return_positions=True)
    first = pos[(pos["as_of"] == periods["as_of"].iloc[0]) & (pos["symbol"] == "S29")].iloc[0]
    assert first["exit_stale"] == 1 and first["exit_date"] == "2025-10-01"
    assert periods["stale_exits"].iloc[0] == 1 and summary["stale_exits"] == 1
    assert "S29" not in set(pos[pos["as_of"] == periods["as_of"].iloc[1]]["symbol"])   # sold next time


def test_rebalance_dates_move_to_trading_days():
    cal = TradingCalendar([date(2026, 11, 20)])               # pretend holiday
    ds = rebalance_dates("2026-01-01", "2026-12-31", RankConfig(), cal)
    assert [d.date() for d in ds] == [date(2026, 2, 20), date(2026, 6, 5), date(2026, 8, 20), date(2026, 11, 23)]
    assert ds[0].hour == 9 and ds[0].minute == 30 and ds[0].tzinfo is not None
    sat = rebalance_dates("2027-02-01", "2027-03-01", RankConfig())       # 2027-02-20 is a Saturday
    assert [d.date() for d in sat] == [date(2027, 2, 22)]


# ===================================================================== 13.7 no look-ahead
def test_no_future_data_used(store):                                                    # R21
    worked(store)
    stock(store, "THIN", tv=1 * CRORE)
    cols = ["symbol", "rank", "reason", "earnings_yield", "roe", "momentum", "market_cap", "avg_traded_value",
            "total_score", "in_portfolio", "action"]
    before = run_rank(store, AS_OF, RankConfig(top_n=3))[cols].sort_values("symbol").reset_index(drop=True)
    with store.conn:                                          # (a) every price on/after T changes
        store.conn.execute("UPDATE prices SET close=close*3, traded_value=0 WHERE date>=?", (DAY.isoformat(),))
    for s in WORKED:                                          # (b) filings usable after T
        add_metrics(store, s, roe=9.9, profit=-1e12, usable="2026-11-20T09:31:00+05:30", period_end="2026-09-30")
        add_score(store, s, z_zone="distress", usable="2026-11-21T09:15:00+05:30")
        add_mcap(store, s, mcap=1.0, as_of=DAY)               # (c) market caps dated T and later
        add_mcap(store, s, mcap=1.0, as_of=date(2026, 11, 25))
    store.upsert_company("FUTURE")
    add_prices(store, "FUTURE", start=DAY)
    after = run_rank(store, AS_OF, RankConfig(top_n=3))[cols]
    after = after[after["symbol"] != "FUTURE"].sort_values("symbol").reset_index(drop=True)
    pd.testing.assert_frame_equal(before, after)
    assert run_rank(store, "2026-11-21 10:00", RankConfig(top_n=3))["rank"].notna().sum() == 0   # sanity


# ===================================================================== pipeline integration
def make_pipe(tmp_path, store, **rank_over):
    cfg = Config(db_path=str(tmp_path / "db.sqlite"), raw_dir=str(tmp_path / "raw"))
    cfg.rank = dataclasses.replace(cfg.rank, **rank_over)
    clock = Clock(t(2026, 11, 20, 10, 0))
    pipe = Pipeline(cfg, store, RawStore(cfg.raw_dir), [FakeSource("nse")], CompositeParser(False),
                    TradingCalendar(), Alerts(store), clock=clock)
    return pipe, clock


def alerts(store, code):
    return store.conn.execute("SELECT * FROM alerts WHERE code=?", (code,)).fetchall()


def runs(store):
    return [r[0] for r in store.conn.execute("SELECT DISTINCT as_of FROM rank_scores ORDER BY as_of")]


def test_tick_ranks_once_on_rebalance_day(tmp_path, store):                             # T1
    worked(store)
    pipe, clock = make_pipe(tmp_path, store, top_n=3)
    out = pipe.tick()
    assert out["rank"]["status"] == "ranked" and out["rank"]["as_of"] == "2026-11-20T09:30:00+05:30"
    assert out["rank"]["held"] == 3 and out["rank"]["buys"] == 3
    assert runs(store) == ["2026-11-20T09:30:00+05:30"]
    assert store.get_meta("last_rank_as_of") == "2026-11-20T09:30:00+05:30"
    clock.now = t(2026, 11, 20, 10, 5)
    assert pipe.tick()["rank"] is None                        # already done
    assert runs(store) == ["2026-11-20T09:30:00+05:30"]


def test_tick_does_not_rank_on_normal_day(tmp_path, store):                             # T2
    worked(store)
    pipe, clock = make_pipe(tmp_path, store)
    clock.now = t(2026, 11, 20, 9, 0)                         # before rebalance_time; Aug run long past
    pipe.rank_pending(clock.now)                              # first tick: one-off RANK_SKIPPED for Aug
    assert pipe.rank_pending(clock.now) is None
    assert runs(store) == []
    assert len(alerts(store, "RANK_SKIPPED")) == 1


def test_tick_catch_up_uses_scheduled_as_of(tmp_path, store):                           # T3
    worked(store)
    pipe, clock = make_pipe(tmp_path, store, top_n=3)
    out = pipe.rank_pending(t(2026, 11, 23, 8, 0))            # machine was off Fri: Mon catch-up
    assert out["status"] == "ranked" and out["as_of"] == "2026-11-20T09:30:00+05:30"
    a = run_rank(store, AS_OF, dataclasses.replace(pipe.cfg.rank), previous=set())
    saved = pd.read_sql_query("SELECT symbol, rank FROM rank_scores WHERE rank IS NOT NULL ORDER BY rank", store.conn)
    assert list(saved["symbol"]) == list(a[a["rank"].notna()].sort_values("rank")["symbol"])

    s2 = Store(str(tmp_path / "late.sqlite"))
    worked(s2)
    pipe2, _ = make_pipe(tmp_path, s2)
    out = pipe2.rank_pending(t(2026, 11, 27, 10, 0))          # 7 days late > catchup_days=5
    assert out["status"] == "skipped" and runs(s2) == []
    assert len(alerts(s2, "RANK_SKIPPED")) == 1
    assert pipe2.rank_pending(t(2026, 11, 27, 11, 0)) is None


def test_tick_waits_for_prices_then_alerts(tmp_path, store):                            # T4
    add_metrics(store, "A")
    add_mcap(store, "A")
    add_prices(store, "A", end=date(2026, 11, 10))           # stale: need 2026-11-19
    pipe, _ = make_pipe(tmp_path, store)
    out = pipe.rank_pending(t(2026, 11, 20, 10, 0))
    assert out["status"] == "waiting_for_prices" and out["need"] == "2026-11-19"
    assert alerts(store, "RANK_NO_PRICES") == [] and runs(store) == []
    out = pipe.rank_pending(t(2026, 11, 26, 10, 0))
    assert out["status"] == "skipped" and len(alerts(store, "RANK_NO_PRICES")) == 1
    assert pipe.rank_pending(t(2026, 11, 26, 11, 0)) is None and runs(store) == []


def test_tick_quiet_without_prices(tmp_path, store):
    pipe, _ = make_pipe(tmp_path, store)
    assert pipe.rank_pending(t(2026, 11, 20, 10, 0)) is None
    assert store.conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 0


def test_prices_dir_loads_new_and_changed_files(tmp_path, store):                       # T5
    d = tmp_path / "prices"
    d.mkdir()
    pipe, clock = make_pipe(tmp_path, store, prices_dir=str(d), enabled=False)
    write(d / "a.csv", "symbol,date,close,traded_value\nAAA,2026-11-18,10,100\nAAA,2026-11-19,11,100\n")
    (d / "ignore.txt").write_text("x", encoding="utf-8")
    assert pipe.load_prices_dir(clock.now) == {"files": 1, "rows": 2, "failed": 0}
    assert pipe.load_prices_dir(clock.now) == {"files": 0, "rows": 0, "failed": 0}       # unchanged
    write(d / "a.csv", "symbol,date,close,traded_value\nAAA,2026-11-19,12,100\n")
    assert pipe.load_prices_dir(clock.now)["files"] == 1
    assert store.conn.execute("SELECT close FROM prices WHERE date='2026-11-19'").fetchone()[0] == 12
    write(d / "b.csv", "symbol,date,close,traded_value\nBBB,2026-11-19,5,1\nBBB,2026-11-20,0,1\n")
    assert pipe.load_prices_dir(clock.now)["failed"] == 1
    assert store.conn.execute("SELECT COUNT(*) FROM prices WHERE symbol='BBB'").fetchone()[0] == 0
    assert len(alerts(store, "PRICES_LOAD_FAILED")) == 1
    assert pipe.load_prices_dir(clock.now) == {"files": 0, "rows": 0, "failed": 0}       # not retried
    assert store.price_file(str((d / "b.csv").resolve()))["error"]
    assert pipe.tick()["prices"]["files"] == 0                 # wired into tick


def test_prices_dir_then_rank_in_same_tick(tmp_path, store):
    d = tmp_path / "prices"
    d.mkdir()
    for s, (ey, roe, mom) in WORKED.items():
        add_metrics(store, s, roe=roe, profit=ey * MCAP)
        add_mcap(store, s)
    tmp = Store(str(tmp_path / "src.sqlite"))
    for s, (_, _, mom) in WORKED.items():
        add_prices(tmp, s, mom=mom, end=date(2026, 11, 19))
    pd.read_sql_query("SELECT symbol,date,close,traded_value FROM prices", tmp.conn).to_csv(d / "p.csv", index=False)
    pipe, _ = make_pipe(tmp_path, store, prices_dir=str(d), top_n=3)
    out = pipe.tick()
    assert out["prices"]["files"] == 1 and out["rank"]["status"] == "ranked" and out["rank"]["eligible"] == 5


def test_derived_market_cap(store):                                                     # T6
    add_metrics(store, "DER", profit=5e8, shares=1e8)         # no loaded market cap
    add_prices(store, "DER", mom=0.0)                         # last close before T = 100
    add_metrics(store, "LOAD", profit=5e8, shares=1e8)
    add_mcap(store, "LOAD", mcap=2e10)
    add_prices(store, "LOAD", mom=0.0)
    add_metrics(store, "NOSH", profit=5e8)                    # no shares, no market cap
    add_prices(store, "NOSH", mom=0.0)
    df = compute_ranks(store, AS_OF, RankConfig()).set_index("symbol")
    assert df.loc["DER", "market_cap"] == pytest.approx(1e10) and df.loc["DER", "market_cap_source"] == "derived"
    assert df.loc["DER", "earnings_yield"] == pytest.approx(0.05)
    assert df.loc["LOAD", "market_cap"] == pytest.approx(2e10) and df.loc["LOAD", "market_cap_source"] == "loaded"
    assert df.loc["NOSH", "reason"] == "no_market_cap"
    off = compute_ranks(store, AS_OF, RankConfig(derive_market_cap=False)).set_index("symbol")
    assert off.loc["DER", "reason"] == "no_market_cap"
    r = explain_rank(store, "DER", AS_OF, RankConfig())
    assert r["market_cap_source"] == "derived" and r["inputs"]["shares"] == 1e8


def test_rank_error_is_alerted_not_fatal(tmp_path, store, monkeypatch):                 # T7
    worked(store)
    pipe, _ = make_pipe(tmp_path, store)
    import pipeline.rank as rank_mod
    monkeypatch.setattr(rank_mod, "run_rank", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    out = pipe.tick()
    assert out["rank"]["status"] == "failed" and "status_changes" in out
    assert len(alerts(store, "RANK_FAILED")) == 1


def test_rank_telegram_summary(tmp_path, store):
    worked(store)
    pipe, _ = make_pipe(tmp_path, store, top_n=3, telegram_summary=True)
    sent = []
    pipe.alerts.telegram = type("T", (), {"send": lambda self, text: sent.append(text) or True})()
    assert pipe.rank_pending(t(2026, 11, 20, 10, 0))["status"] == "ranked"
    assert len(sent) == 1 and "<pre>" in sent[0] and "B" in sent[0]


def test_rank_due_and_config_hash():
    cfg = RankConfig()
    assert rank_due(t(2026, 11, 20, 9, 29), cfg).date() == date(2026, 8, 20)
    assert rank_due(t(2026, 11, 20, 9, 30), cfg).date() == date(2026, 11, 20)
    assert config_hash(cfg) == config_hash(dataclasses.replace(cfg, telegram_summary=True, prices_dir="x"))
    assert config_hash(cfg) != config_hash(dataclasses.replace(cfg, top_n=10))
