"""Simple value + quality + momentum stock ranking (see rank_readme.md).

    from pipeline.rank import run_rank, explain_rank, backtest
    ranks = run_rank(store, "2026-11-20 09:30", cfg.rank)              # all stocks, ranked + excluded
    top = ranks[ranks.in_portfolio == 1].sort_values("rank")
    periods, summary = backtest(store, "2025-06-01", "2026-11-20", cfg.rank)

Subjects (each turned into a 0-100 percentile among eligible stocks, then averaged with weights):
    value     earnings yield = TTM owners' net profit (metrics.net_profit_ttm) / market cap
    quality   ROE (metrics.roe)
    momentum  12-1: P(t - 1 month) / P(t - 12 months) - 1   (adjusted closes from `prices`)

Point-in-time: metrics and scores with usable_from <= as_of; prices and market caps dated strictly
before the as_of date. Market cap = latest loaded value (at most `market_cap_max_age_days` old) or,
when none is loaded and `derive_market_cap` is on, last close x metrics.shares
(`market_cap_source` = 'loaded' / 'derived').
"""
from __future__ import annotations

import csv
import hashlib
import html
import json
import math
from dataclasses import asdict
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from .screen import latest_metrics, latest_scores
from .store import RANK_COLUMNS, iso
from .timeutil import IST, TradingCalendar, at, now_ist, parse_hhmm

# Confirmed against pipeline/metrics.py + store.py (metrics table) and screen.fundamentals().
COL_TTM_PROFIT = "net_profit_ttm"
COL_MCAP = "market_cap"
SUBJECTS = {"value": "earnings_yield", "quality": "roe", "momentum": "momentum"}
CRORE = 1e7
REASONS = ("financial", "no_market_cap", "too_small", "illiquid", "short_history", "safety_filter",
           "missing_value", "missing_quality", "missing_momentum")
# Settings that do not change a ranking at a given as_of (excluded from config_hash).
_HASH_EXCLUDE = {"enabled", "prices_dir", "catchup_days", "telegram_summary", "cost_bps", "benchmark_symbol",
                 "min_reliable_periods", "rebalance_dates", "rebalance_time"}


# ------------------------------------------------------------------------------ helpers
def _as_of(x) -> datetime:
    """IST-aware datetime. Naive input is IST; None = now."""
    if x is None:
        return now_ist()
    t = pd.Timestamp(x)
    t = t.tz_localize(IST) if t.tzinfo is None else t.tz_convert(IST)
    return t.to_pydatetime()


def _clean(v):
    """NaN/numpy -> plain Python (for SQLite / JSON)."""
    if v is None:
        return None
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating, float)):
        return None if math.isnan(v) else float(v)
    if isinstance(v, pd.Timestamp):
        return v.date().isoformat() if v == v.normalize() else v.isoformat()
    if v is pd.NaT:
        return None
    return v


def config_hash(cfg) -> str:
    d = {k: v for k, v in asdict(cfg).items() if k not in _HASH_EXCLUDE}
    return hashlib.sha1(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest()[:12]


# ------------------------------------------------------------------------------- prices
PRICE_COLUMNS = ("symbol", "date", "close", "traded_value")


def load_prices_csv(store, path, source: str = "csv") -> int:
    """Validate and upsert a price CSV (symbol,date,close,traded_value). All-or-nothing: any bad
    row raises ValueError and nothing is written. Returns the number of rows loaded."""
    with open(path, encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        header = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
        missing = [c for c in PRICE_COLUMNS if c not in header]
        if missing:
            raise ValueError(f"{path}: missing column(s) {missing}; need {list(PRICE_COLUMNS)}")
        rows, errors = {}, []
        for n, raw in enumerate(reader, start=2):
            r = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items() if k is not None}
            if not any(r.values()):
                continue
            try:
                sym = r["symbol"].upper()
                if not sym:
                    raise ValueError("empty symbol")
                d = date.fromisoformat(r["date"]).isoformat()
                close = float(r["close"])
                if not math.isfinite(close) or close <= 0:
                    raise ValueError(f"close must be > 0, got {r['close']!r}")
                tv = float(r["traded_value"]) if r["traded_value"] else None
                if tv is not None and (not math.isfinite(tv) or tv < 0):
                    raise ValueError(f"traded_value must be >= 0, got {r['traded_value']!r}")
            except (ValueError, KeyError) as e:
                errors.append(f"line {n}: {e}")
                continue
            rows[(sym, d)] = (sym, d, close, tv)
    if errors:
        more = f" (+{len(errors) - 5} more)" if len(errors) > 5 else ""
        raise ValueError(f"{path}: {len(errors)} bad row(s), nothing loaded: " + "; ".join(errors[:5]) + more)
    store.upsert_prices(rows.values(), source)
    return len(rows)


def load_all_prices(store) -> pd.DataFrame:
    df = pd.read_sql_query("SELECT symbol, date, close, traded_value FROM prices", store.conn)
    df["date"] = pd.to_datetime(df["date"])
    return df


def prices_before(store, day) -> pd.DataFrame:
    """Prices dated strictly before `day` (no look-ahead)."""
    d = pd.Timestamp(day).date().isoformat()
    df = pd.read_sql_query("SELECT symbol, date, close, traded_value FROM prices WHERE date<?",
                           store.conn, params=(d,))
    df["date"] = pd.to_datetime(df["date"])
    return df


def _restrict(prices: pd.DataFrame, day) -> pd.DataFrame:
    return prices[prices["date"] < pd.Timestamp(day).normalize()]


def momentum_12_1(prices: pd.DataFrame, day, cfg) -> pd.DataFrame:
    """Momentum from the last close on/before day - skip_months to the last close on/before
    day - momentum_months. Stocks without both prices, or with either price more than
    `price_max_gap_days` before its target date, are left out. Only prices < day are used."""
    day = pd.Timestamp(day).normalize()
    p = _restrict(prices, day)
    rt = day - pd.DateOffset(months=cfg.skip_months)
    ot = day - pd.DateOffset(months=cfg.momentum_months)
    gap = pd.Timedelta(days=cfg.price_max_gap_days)
    cols = ["symbol", "momentum", "mom_recent_date", "mom_recent_close", "mom_old_date", "mom_old_close"]
    if p.empty:
        return pd.DataFrame(columns=cols)
    p = p.sort_values(["symbol", "date"])
    rec = p[p["date"] <= rt].groupby("symbol").tail(1)
    old = p[p["date"] <= ot].groupby("symbol").tail(1)
    rec = rec[(rt - rec["date"]) <= gap]
    old = old[(ot - old["date"]) <= gap]
    m = rec[["symbol", "date", "close"]].merge(old[["symbol", "date", "close"]], on="symbol",
                                                suffixes=("_r", "_o"))
    m["momentum"] = m["close_r"] / m["close_o"] - 1
    m = m.rename(columns={"date_r": "mom_recent_date", "close_r": "mom_recent_close",
                          "date_o": "mom_old_date", "close_o": "mom_old_close"})
    return m[cols].reset_index(drop=True)


def avg_traded_value(prices: pd.DataFrame, days: int, day=None) -> pd.DataFrame:
    """Mean traded value of the last `days` price rows per symbol (prices < day if given)."""
    p = _restrict(prices, day) if day is not None else prices
    if p.empty:
        return pd.DataFrame(columns=["symbol", "avg_traded_value"])
    last = p.sort_values("date").groupby("symbol").tail(days)
    return (last.groupby("symbol", as_index=False)["traded_value"].mean()
                .rename(columns={"traded_value": "avg_traded_value"}))


def _last_close(prices: pd.DataFrame, day, inclusive: bool) -> pd.DataFrame:
    d = pd.Timestamp(day).normalize()
    p = prices[prices["date"] <= d] if inclusive else prices[prices["date"] < d]
    if p.empty:
        return pd.DataFrame(columns=["symbol", "date", "close"])
    return p.sort_values("date").groupby("symbol").tail(1)[["symbol", "date", "close"]]


# -------------------------------------------------------------------------- market caps
def _market_caps(store, as_of: datetime, cfg, prices: pd.DataFrame, shares: pd.DataFrame) -> pd.DataFrame:
    """Loaded market cap (dated before the as_of date, at most market_cap_max_age_days old), else
    last close x shares when derive_market_cap is on."""
    d = as_of.date()
    mc = pd.read_sql_query("SELECT symbol, as_of, market_cap FROM market_caps WHERE as_of<?",
                           store.conn, params=(d.isoformat(),))
    out = pd.DataFrame(columns=["symbol", "market_cap", "market_cap_as_of", "market_cap_source"])
    if not mc.empty:
        mc = mc.sort_values("as_of").groupby("symbol", as_index=False).tail(1)
        age = pd.to_datetime(mc["as_of"]).dt.date.map(lambda x: (d - x).days)
        mc = mc[(age <= cfg.market_cap_max_age_days) & (mc["market_cap"] > 0)]
        out = mc.rename(columns={"as_of": "market_cap_as_of"}).assign(market_cap_source="loaded")
    if cfg.derive_market_cap and not shares.empty:
        last = _last_close(prices, d, inclusive=False)
        last = last[(pd.Timestamp(d) - last["date"]) <= pd.Timedelta(days=cfg.price_max_gap_days)]
        der = last.merge(shares, on="symbol")
        der = der[der["shares"].notna() & (der["shares"] > 0) & ~der["symbol"].isin(out["symbol"])]
        if not der.empty:
            der = pd.DataFrame({"symbol": der["symbol"], "market_cap": der["close"] * der["shares"],
                                "market_cap_as_of": der["date"].dt.date.map(lambda x: x.isoformat()),
                                "market_cap_source": "derived"})
            out = pd.concat([out, der], ignore_index=True) if not out.empty else der
    return out.reset_index(drop=True)


# ----------------------------------------------------------------------------- eligibility
def eligible_universe(store, as_of, cfg, prices: pd.DataFrame | None = None) -> pd.DataFrame:
    """Every active company with its raw subject values and `reason` (None = eligible). Rules are
    applied in order and the first failing one is recorded."""
    as_of = _as_of(as_of)
    day = pd.Timestamp(as_of.date())
    prices = prices_before(store, day) if prices is None else _restrict(prices, day)
    df = pd.DataFrame({"symbol": [c["symbol"] for c in store.companies()]})

    m = latest_metrics(store, as_of)
    m = m.reindex(columns=["symbol", "period_end", "usable_from", "is_financial", "roe", COL_TTM_PROFIT, "shares"])
    m = m.rename(columns={"period_end": "metrics_period_end", "usable_from": "metrics_usable_from"})
    df = df.merge(m, on="symbol", how="left")
    df = df.merge(_market_caps(store, as_of, cfg, prices, m[["symbol", "shares"]]), on="symbol", how="left")
    df = df.merge(momentum_12_1(prices, day, cfg), on="symbol", how="left")
    df = df.merge(avg_traded_value(prices, cfg.liquidity_days), on="symbol", how="left")
    sc = latest_scores(store, as_of).reindex(columns=["symbol", "z_zone", "m_flag", "period_end"])
    df = df.merge(sc.rename(columns={"period_end": "scores_period_end"}), on="symbol", how="left")
    last = _last_close(prices, day, inclusive=False).rename(columns={"date": "last_price_date",
                                                                     "close": "last_close"})
    df = df.merge(last, on="symbol", how="left")

    for c in ("roe", COL_TTM_PROFIT, COL_MCAP, "momentum", "avg_traded_value", "is_financial", "m_flag"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    mcap = df[COL_MCAP].where(df[COL_MCAP] > 0)
    df["earnings_yield"] = df[COL_TTM_PROFIT] / mcap

    reason = pd.Series([None] * len(df), index=df.index, dtype=object)

    def fail(mask, why):
        reason.loc[mask & reason.isna()] = why

    if cfg.exclude_financials:
        fail(df["is_financial"] == 1, "financial")
    fail(mcap.isna(), "no_market_cap")
    if cfg.universe_top_by_mcap:
        alive = reason.isna()
        order = mcap[alive].rank(ascending=False, method="first")
        fail(alive & (order.reindex(df.index) > cfg.universe_top_by_mcap), "too_small")
    fail(df["avg_traded_value"].isna() | (df["avg_traded_value"] < cfg.min_traded_value_cr * CRORE), "illiquid")
    fail(df["momentum"].isna(), "short_history")
    if cfg.safety_filter:
        fail((df["z_zone"] == "distress") | (df["m_flag"] == 1), "safety_filter")
    for subject, col in SUBJECTS.items():
        fail(df[col].isna(), f"missing_{subject}")
    df["reason"] = reason
    return df


def score_and_rank(df: pd.DataFrame, weights) -> pd.DataFrame:
    """df holds only eligible stocks with all three subjects present."""
    df = df.copy()
    w = weights if isinstance(weights, dict) else asdict(weights)
    for subject, col in SUBJECTS.items():
        df[f"{subject}_score"] = df[col].rank(pct=True) * 100        # 0-100, higher = better, ties averaged
    total_w = sum(w[s] for s in SUBJECTS)
    df["total_score"] = sum(df[f"{s}_score"] * w[s] for s in SUBJECTS) / total_w
    df = df.sort_values(["total_score", "symbol"], ascending=[False, True]).reset_index(drop=True)
    df["rank"] = df.index + 1
    return df


def compute_ranks(store, as_of, cfg, prices: pd.DataFrame | None = None) -> pd.DataFrame:
    """Steps 1-4: eligible stocks ranked (rank 1 = best), excluded stocks appended with rank NaN."""
    df = eligible_universe(store, as_of, cfg, prices)
    ok = df["reason"].isna()
    ranked = score_and_rank(df[ok], cfg.weights) if ok.any() else df[ok].assign(
        value_score=np.nan, quality_score=np.nan, momentum_score=np.nan, total_score=np.nan, rank=np.nan)
    excl = df[~ok].sort_values("symbol")
    out = pd.concat([ranked, excl], ignore_index=True) if not excl.empty else ranked.reset_index(drop=True)
    out["rank"] = pd.to_numeric(out["rank"], errors="coerce").astype("Int64")
    return out


# ------------------------------------------------------------------------------ portfolio
def select_portfolio(ranked: pd.DataFrame, previous: set, top_n: int, buffer_n: int) -> pd.DataFrame:
    """Buffer rule: held stocks stay while rank <= buffer_n; free places go to the best-ranked
    stocks not held, up to top_n. Labels BUY / HOLD / SELL. Previous holdings that are excluded
    (or no longer in the universe at all) get a SELL row."""
    ranked = ranked.copy()
    previous = set(previous or ())
    elig = ranked[ranked["rank"].notna()].sort_values("rank")
    order = list(elig["symbol"])
    rank_of = dict(zip(elig["symbol"], elig["rank"]))
    keep = [s for s in order if s in previous and rank_of[s] <= buffer_n][:top_n]
    fill = [s for s in order if s not in previous][: max(0, top_n - len(keep))]
    held = set(keep) | set(fill)
    missing = sorted(previous - set(ranked["symbol"]))
    if missing:
        extra = pd.DataFrame({"symbol": missing, "reason": ["not_in_universe"] * len(missing)})
        ranked = pd.concat([ranked, extra], ignore_index=True)
    ranked["in_portfolio"] = ranked["symbol"].isin(held).astype(int)
    action = pd.Series([None] * len(ranked), index=ranked.index, dtype=object)
    action[ranked["symbol"].isin(fill)] = "BUY"
    action[ranked["symbol"].isin(keep)] = "HOLD"
    action[ranked["symbol"].isin(previous - held)] = "SELL"
    ranked["action"] = action
    return ranked


def run_rank(store, as_of, cfg, save: bool = False, previous: set | None = None,
             prices: pd.DataFrame | None = None, now=None) -> pd.DataFrame:
    """Full run (steps 1-5). `previous` defaults to the holdings of the latest saved run before
    `as_of` with the same config_hash. `save=True` stores the run in rank_scores."""
    as_of = _as_of(as_of)
    h = config_hash(cfg)
    if previous is None:
        previous = store.previous_holdings(as_of, h)
    df = select_portfolio(compute_ranks(store, as_of, cfg, prices), previous, cfg.top_n, cfg.buffer_n)
    df["as_of"] = iso(as_of)
    df["config_hash"] = h
    df["computed_at"] = iso(_as_of(now))
    if save:
        store.save_ranks({c: _clean(r.get(c)) for c in RANK_COLUMNS} for r in df.to_dict("records"))
    return df


def explain_rank(store, symbol: str, as_of, cfg) -> dict | None:
    """One stock: raw values, scores, total, rank or exclusion reason, and the dates of every input."""
    df = run_rank(store, as_of, cfg, save=False)
    row = df[df["symbol"] == symbol.upper()]
    if row.empty:
        return None
    r = {k: _clean(v) for k, v in row.iloc[0].to_dict().items()}
    n_elig = int(df["rank"].notna().sum())
    keys = ["symbol", "as_of", "rank", "reason", "action", "in_portfolio", "total_score", "value_score",
            "quality_score", "momentum_score", "earnings_yield", "roe", "momentum", COL_TTM_PROFIT,
            COL_MCAP, "market_cap_source", "avg_traded_value", "is_financial", "z_zone", "m_flag"]
    out = {k: r.get(k) for k in keys}
    out["eligible_stocks"] = n_elig
    out["inputs"] = {
        "metrics_period_end": r.get("metrics_period_end"), "metrics_usable_from": r.get("metrics_usable_from"),
        "market_cap_as_of": r.get("market_cap_as_of"), "market_cap_source": r.get("market_cap_source"),
        "shares": r.get("shares"), "scores_period_end": r.get("scores_period_end"),
        "momentum_recent": {"date": r.get("mom_recent_date"), "close": r.get("mom_recent_close")},
        "momentum_old": {"date": r.get("mom_old_date"), "close": r.get("mom_old_close")},
        "last_price": {"date": r.get("last_price_date"), "close": r.get("last_close")},
    }
    out["config_hash"] = r.get("config_hash")
    return out


def format_summary(df: pd.DataFrame, cfg, html_mode: bool = False) -> str:
    """Text summary of a run (CLI print and Telegram)."""
    esc = html.escape if html_mode else (lambda s: s)
    as_of = df["as_of"].iloc[0] if len(df) else ""
    n_elig = int(df["rank"].notna().sum())
    n_univ = int((df["reason"] != "not_in_universe").sum())
    top = df[df["in_portfolio"] == 1].sort_values("rank")
    lines = [f"as_of {as_of} | eligible {n_elig} of {n_univ} | top {cfg.top_n} (buffer {cfg.buffer_n})",
             "rank symbol       value  quality momentum  total  action"]
    for _, r in top.iterrows():
        lines.append(f"{int(r['rank']):>4} {esc(str(r['symbol'])):<12} {r['value_score']:6.1f} {r['quality_score']:8.1f}"
                     f" {r['momentum_score']:8.1f} {r['total_score']:6.1f}  {r['action']}")
    sells = df[df["action"] == "SELL"]
    if len(sells):
        parts = [f"{esc(str(s.symbol))} (rank {int(s.rank)})" if pd.notna(s.rank)
                 else f"{esc(str(s.symbol))} (excluded: {s.reason})" for s in sells.itertuples()]
        lines.append("SELL: " + ", ".join(parts))
    text = "\n".join(lines)
    return f"<b>Ranking</b>\n<pre>{text}</pre>" if html_mode else text


# ------------------------------------------------------------------------- rebalance dates
def rebalance_dates(start, end, cfg, calendar: TradingCalendar | None = None) -> list[datetime]:
    """Configured MM-DD dates in [start, end], moved forward to trading days, at rebalance_time IST."""
    cal = calendar or TradingCalendar()
    start, end = pd.Timestamp(start).date(), pd.Timestamp(end).date()
    t = parse_hhmm(cfg.rebalance_time)
    out = set()
    for y in range(start.year - 1, end.year + 1):
        for s in cfg.rebalance_dates:
            mm, dd = (int(x) for x in str(s).split("-"))
            try:
                d = date(y, mm, dd)
            except ValueError:                       # 02-29 in a non-leap year
                continue
            if not cal.is_trading_day(d):
                d = cal.next_trading_day(d)
            if start <= d <= end:
                out.add(at(d, t))
    return sorted(out)


def rank_due(now: datetime, cfg, calendar: TradingCalendar | None = None) -> datetime | None:
    """Latest scheduled rebalance at or before `now` (None if there is none in the last ~13 months)."""
    now = _as_of(now)
    past = [d for d in rebalance_dates(now.date() - timedelta(days=400), now.date(), cfg, calendar) if d <= now]
    return past[-1] if past else None


def previous_trading_day(d: date, calendar: TradingCalendar | None = None) -> date:
    cal = calendar or TradingCalendar()
    d -= timedelta(days=1)
    while not cal.is_trading_day(d):
        d -= timedelta(days=1)
    return d


# -------------------------------------------------------------------------------- backtest
def _spearman(a: pd.Series, b: pd.Series) -> float:
    ok = a.notna() & b.notna()
    if ok.sum() < 3:
        return float("nan")
    ra, rb = a[ok].rank(), b[ok].rank()
    if ra.std() == 0 or rb.std() == 0:
        return float("nan")
    return float(np.corrcoef(ra, rb)[0, 1])


def _mean(s) -> float:
    s = pd.Series(s, dtype=float).dropna()
    return float(s.mean()) if len(s) else float("nan")


def backtest(store, start, end, cfg, calendar: TradingCalendar | None = None, return_positions: bool = False):
    """Rank on each rebalance date in [start, end]; hold the top-N (buffer rule) from that day's
    close to the next rebalance day's close. Returns (periods DataFrame, summary dict)
    [, positions DataFrame]. Runs are not saved (they would mix with live holdings)."""
    prices = load_all_prices(store)
    dates = rebalance_dates(start, end, cfg, calendar)
    last_price = prices["date"].max() if not prices.empty else None
    rows, pos_rows, prev = [], [], set()
    for d0, d1 in zip(dates, dates[1:]):
        if last_price is None or pd.Timestamp(d1.date()) > last_price:
            break                                               # exit prices not available yet
        ranks = run_rank(store, d0, cfg, previous=prev, prices=prices, now=d0)
        entry = _last_close(prices, d0.date(), inclusive=True).set_index("symbol")
        exit_ = _last_close(prices, d1.date(), inclusive=True).set_index("symbol")
        mkt_exit = exit_["date"].max() if len(exit_) else pd.NaT
        gap = pd.Timedelta(days=cfg.price_max_gap_days)

        def ret(sym):
            if sym not in entry.index or sym not in exit_.index:
                return float("nan"), None, None, None
            e, x = entry.loc[sym], exit_.loc[sym]
            if pd.Timestamp(d0.date()) - e["date"] > gap:
                return float("nan"), e, x, None                 # no tradable entry price
            return float(x["close"] / e["close"] - 1), e, x, int(x["date"] < mkt_exit)

        elig = ranks[ranks["rank"].notna()].sort_values("rank").copy()
        elig["ret"] = [ret(s)[0] for s in elig["symbol"]]
        held = ranks[ranks["in_portfolio"] == 1]["symbol"].tolist()
        top_r, stale = [], 0
        for s in held:
            r, e, x, st = ret(s)
            stale += int(st or 0)
            if not math.isnan(r):
                top_r.append(r)
            pos_rows.append({"as_of": iso(d0), "symbol": s, "entry_date": _clean(e["date"]) if e is not None else None,
                             "entry_close": _clean(e["close"]) if e is not None else None,
                             "exit_date": _clean(x["date"]) if x is not None else None,
                             "exit_close": _clean(x["close"]) if x is not None else None,
                             "ret": _clean(r), "exit_stale": st})
        n_buy = int((ranks["action"] == "BUY").sum())
        turnover = n_buy / len(held) if held else 0.0
        gross = _mean(top_r)
        bench = ret(cfg.benchmark_symbol)[0]
        rows.append({"as_of": iso(d0), "exit_date": d1.date().isoformat(), "n_eligible": len(elig),
                     "n_held": len(held), "top_return_gross": gross,
                     "top_return_net": gross - turnover * cfg.cost_bps / 10_000 if not math.isnan(gross) else gross,
                     "bottom_return": _mean(elig.tail(cfg.top_n)["ret"]) if len(elig) else float("nan"),
                     "universe_return": _mean(elig["ret"]), "benchmark_return": bench, "turnover": turnover,
                     "score_ic": _spearman(elig["total_score"], elig["ret"]), "stale_exits": stale})
        prev = set(held)
    periods = pd.DataFrame(rows, columns=["as_of", "exit_date", "n_eligible", "n_held", "top_return_gross",
                                          "top_return_net", "bottom_return", "universe_return",
                                          "benchmark_return", "turnover", "score_ic", "stale_exits"])
    summary = _summary(periods, dates, cfg)
    if return_positions:
        return periods, summary, pd.DataFrame(pos_rows)
    return periods, summary


def _cagr(returns: pd.Series, years: float) -> float:
    r = returns.astype(float)
    if r.empty or r.isna().any() or years <= 0:
        return float("nan")
    return float((1 + r).prod() ** (1 / years) - 1)


def _summary(p: pd.DataFrame, dates, cfg) -> dict:
    n = len(p)
    s = {"periods": n, "reliable": n >= cfg.min_reliable_periods,
         "start": p["as_of"].iloc[0] if n else None, "end": p["exit_date"].iloc[-1] if n else None}
    if n:
        years = (pd.Timestamp(p["exit_date"].iloc[-1]) - pd.Timestamp(p["as_of"].iloc[0][:10])).days / 365.25
        valid = p.dropna(subset=["top_return_gross", "bottom_return"])
        eq = (1 + p["top_return_net"].fillna(0)).cumprod()
        dd = (eq / pd.concat([pd.Series([1.0]), eq]).cummax().iloc[1:].values - 1).min()
        s.update({
            "cagr_top_net": _cagr(p["top_return_net"], years),
            "cagr_top_gross": _cagr(p["top_return_gross"], years),
            "cagr_universe": _cagr(p["universe_return"], years),
            "cagr_benchmark": _cagr(p["benchmark_return"], years),
            "hit_rate_top_vs_bottom": float((valid["top_return_gross"] > valid["bottom_return"]).mean())
            if len(valid) else float("nan"),
            "avg_top_minus_bottom": _mean(valid["top_return_gross"] - valid["bottom_return"]),
            "score_ic": _mean(p["score_ic"]),
            "max_drawdown": float(min(dd, 0.0)),
            "avg_turnover": _mean(p["turnover"]),
            "stale_exits": int(p["stale_exits"].sum()),
        })
    if not s["reliable"]:
        s["warning"] = (f"only {n} period(s): fewer than {cfg.min_reliable_periods} is too short to trust "
                        "(history starts with the 2025 XBRL backfill)")
    return {k: _clean(v) for k, v in s.items()}
