"""Filter stocks on F-Score / Z-Score / M-Score for the next stage.

    from pipeline.store import Store
    from pipeline.screen import screen
    df = screen(Store("data/pipeline.db"))                       # today's "good" list (config defaults)
    df = screen(store, as_of="2026-11-20 09:15", min_f=8)        # point-in-time, stricter
    symbols = df["symbol"].tolist()                              # hand these to the next stage

CLI:  python -m pipeline.cli screen [--as-of ...] [--min-f 7] [--min-z 2.6] [--out good.csv]

Point-in-time: only score rows with `usable_from <= as_of` are considered, and for each stock
the latest such row (most recent period end, then most recent knowledge) is used. Running a
screen "as of" a past date therefore gives exactly what was knowable then (backtest-safe).
"""
from __future__ import annotations

import pandas as pd

from .config import ScoreConfig
from .timeutil import IST, now_ist

COLUMNS = ["symbol", "period_end", "basis", "usable_from", "f_score", "f_tests", "z_score", "z_zone",
           "z_original", "m_score", "m_model", "m_flag", "is_financial"]


def _ts(x) -> pd.Timestamp:
    t = pd.Timestamp(x if x is not None else now_ist())
    return (t.tz_localize(IST) if t.tzinfo is None else t).tz_convert("UTC")


def latest_scores(store, as_of=None) -> pd.DataFrame:
    """Latest knowable score row per stock at `as_of` (default: now)."""
    df = pd.read_sql_query("SELECT * FROM scores", store.conn)
    if df.empty:
        return pd.DataFrame(columns=COLUMNS + ["detail"])
    df["_u"] = pd.to_datetime(df["usable_from"], utc=True)
    df = df[df["_u"] <= _ts(as_of)]
    if df.empty:
        return df.drop(columns="_u")
    df = df.sort_values(["period_end", "_u"]).groupby("symbol", as_index=False).tail(1)
    return df.drop(columns="_u").sort_values("symbol").reset_index(drop=True)


def screen(store, as_of=None, cfg: ScoreConfig | None = None, **overrides) -> pd.DataFrame:
    """Stocks passing all three tests, best first. `overrides` replace ScoreConfig fields,
    e.g. screen(store, min_f=8, min_z=3.0, require_m=False)."""
    c = cfg or ScoreConfig()
    unknown = set(overrides) - set(c.__dataclass_fields__)
    if unknown:
        raise TypeError(f"unknown screen option(s): {sorted(unknown)}")
    p = {**{k: getattr(c, k) for k in c.__dataclass_fields__}, **overrides}
    df = latest_scores(store, as_of)
    if df.empty:
        return df.reindex(columns=COLUMNS + ["reason"])
    asof_date = _ts(as_of).tz_convert(IST).date()
    pe = pd.to_datetime(df["period_end"]).dt.date
    keep = (df["f_score"] >= p["min_f"]) & (df["f_tests"] >= p["min_f_tests"])
    keep &= df["z_score"].notna() & (df["z_score"] >= p["min_z"])
    m_ok = df["m_flag"] == 0
    keep &= m_ok if p["require_m"] else (m_ok | df["m_flag"].isna())
    keep &= pe.map(lambda d: (asof_date - d).days <= p["max_age_days"])
    if p["exclude_financials"]:
        keep &= df["is_financial"] != 1
    out = df[keep].copy()
    out["reason"] = out.apply(lambda r: f"F={r.f_score}/{r.f_tests} Z''={r.z_score:.2f} ({r.z_zone}) "
                                        + (f"M={r.m_score:.2f} ({r.m_model}-var)" if pd.notna(r.m_score)
                                           else "M=n/a"), axis=1)
    out = out.sort_values(["f_score", "z_score", "m_score"], ascending=[False, False, True])
    return out[COLUMNS + ["reason"]].reset_index(drop=True)


def explain(store, symbol: str, as_of=None) -> dict | None:
    """Full breakdown (each F test, Z ratios, M indices, inputs) of a stock's latest score,
    plus its latest fundamentals (quality, accruals, growth, DCF, valuation) under "fundamentals"."""
    import json
    df = latest_scores(store, as_of)
    row = df[df["symbol"] == symbol.upper()]
    fund = fundamentals(store, as_of)
    frow = fund[fund["symbol"] == symbol.upper()] if not fund.empty else fund
    if row.empty and frow.empty:
        return None
    r = row.iloc[0].to_dict() if not row.empty else {"symbol": symbol.upper()}
    if "detail" in r:
        r["detail"] = json.loads(r["detail"]) if r.get("detail") else None
    if not frow.empty:
        f = {k: (None if isinstance(v, float) and pd.isna(v) else v) for k, v in frow.iloc[0].to_dict().items()}
        f["detail"] = json.loads(f["detail"]) if f.get("detail") else None
        r["fundamentals"] = f
    return r


# =============================================================== fundamentals & valuation
FUND_COLUMNS = ["symbol", "metrics_period_end", "metrics_basis", "metrics_usable_from",
                "roe", "roic", "gross_profitability", "gross_margin", "operating_margin", "net_margin",
                "margin_stability", "accruals_ratio", "revenue_growth", "eps_growth", "revenue_cagr_3y",
                "market_cap", "market_cap_as_of", "pe", "ev_ebitda", "book_to_market", "fcf_yield",
                "dcf_value", "dcf_per_share", "margin_of_safety", "eps_revision"]


def latest_metrics(store, as_of=None) -> pd.DataFrame:
    """Latest knowable fundamental-metrics row per stock at `as_of` (default: now)."""
    df = pd.read_sql_query("SELECT * FROM metrics", store.conn)
    if df.empty:
        return df
    df["_u"] = pd.to_datetime(df["usable_from"], utc=True)
    df = df[df["_u"] <= _ts(as_of)]
    if df.empty:
        return df.drop(columns="_u")
    df = df.sort_values(["period_end", "_u"]).groupby("symbol", as_index=False).tail(1)
    return df.drop(columns="_u").sort_values("symbol").reset_index(drop=True)


def _market_caps_at(store, as_of, max_age_days: int) -> pd.DataFrame:
    """Latest market cap per stock on or before `as_of` (date), at most `max_age_days` old."""
    d = _ts(as_of).tz_convert(IST).date()
    mc = pd.read_sql_query("SELECT * FROM market_caps WHERE as_of<=?", store.conn, params=(d.isoformat(),))
    if mc.empty:
        return pd.DataFrame(columns=["symbol", "market_cap", "market_cap_as_of"])
    mc = mc.sort_values("as_of").groupby("symbol", as_index=False).tail(1)
    age = pd.to_datetime(mc["as_of"]).dt.date.map(lambda x: (d - x).days)
    mc = mc[age <= max_age_days]
    return mc.rename(columns={"as_of": "market_cap_as_of"})[["symbol", "market_cap", "market_cap_as_of"]]


def eps_revisions(store, as_of=None, lookback_days: int = 90) -> pd.DataFrame:
    """Consensus EPS revision per stock: latest estimate on or before `as_of` vs the latest one at
    least `lookback_days` earlier, for the same fiscal period (the nearest one with both).
    Needs the `estimates` table (load-estimates); returns an empty frame without it."""
    d = _ts(as_of).tz_convert(IST).date()
    est = pd.read_sql_query("SELECT * FROM estimates WHERE as_of<=? AND eps_estimate IS NOT NULL",
                            store.conn, params=(d.isoformat(),))
    if est.empty:
        return pd.DataFrame(columns=["symbol", "eps_revision", "revision_period"])
    est["_d"] = pd.to_datetime(est["as_of"]).dt.date
    cutoff = d - pd.Timedelta(days=lookback_days).to_pytimedelta()
    rows = []
    for (sym, fp), g in est.groupby(["symbol", "fiscal_period"]):
        new = g.sort_values("_d").iloc[-1]
        old = g[g["_d"] <= cutoff].sort_values("_d")
        if old.empty or not old.iloc[-1]["eps_estimate"]:
            continue
        o = old.iloc[-1]["eps_estimate"]
        rows.append((sym, fp, (new["eps_estimate"] - o) / abs(o)))
    if not rows:
        return pd.DataFrame(columns=["symbol", "eps_revision", "revision_period"])
    r = pd.DataFrame(rows, columns=["symbol", "revision_period", "eps_revision"])
    r = r.sort_values("revision_period").groupby("symbol", as_index=False).head(1)   # nearest period
    return r[["symbol", "eps_revision", "revision_period"]]


def fundamentals(store, as_of=None, fcfg=None) -> pd.DataFrame:
    """Latest metrics per stock plus price-dependent valuation at `as_of`:
    P/E = market cap / TTM owners' profit (only if profit > 0)
    EV/EBITDA = (market cap + net debt) / TTM EBITDA (only if EBITDA > 0)
    book-to-market = book equity / market cap;  FCF yield = TTM FCF / market cap
    margin of safety = DCF equity value / market cap - 1  (positive = trades below DCF value)."""
    from .config import FundamentalsConfig
    fc = fcfg or FundamentalsConfig()
    m = latest_metrics(store, as_of)
    if m.empty:
        return pd.DataFrame(columns=FUND_COLUMNS)
    m = m.rename(columns={"period_end": "metrics_period_end", "basis": "metrics_basis",
                          "usable_from": "metrics_usable_from"})
    m = m.merge(_market_caps_at(store, as_of, fc.market_cap_max_age_days), on="symbol", how="left")
    mc = m["market_cap"]
    pos = lambda s: s.where(s > 0)                                       # noqa: E731
    m["pe"] = mc / pos(m["net_profit_ttm"])
    ev = mc + m["net_debt"].fillna(0.0)
    m["ev_ebitda"] = ev / pos(m["ebitda"])
    m["book_to_market"] = m["book_equity"] / pos(mc)
    m["fcf_yield"] = m["fcf"] / pos(mc)
    m["margin_of_safety"] = m["dcf_value"] / pos(mc) - 1
    m = m.merge(eps_revisions(store, as_of, fc.revision_lookback_days), on="symbol", how="left")
    extra = [c for c in m.columns if c not in FUND_COLUMNS]
    return m[FUND_COLUMNS + extra].reset_index(drop=True)


def _pass(series, test):
    """Missing values pass (the stock is not penalised for data it can't have)."""
    return series.isna() | test(series)


def screen_all(store, as_of=None, score_cfg: ScoreConfig | None = None, fcfg=None, **overrides) -> pd.DataFrame:
    """Combined screen: F/Z/M health filter (optional) + value, quality, earnings-quality and
    growth filters, with a composite rank. `overrides` may set any FundamentalsConfig or
    ScoreConfig screen field, e.g. screen_all(store, max_pe=25, min_roe=0.15, min_f=8).

    Missing data passes a filter (P/E needs a market cap, revisions need estimates) unless
    `require_valuation=True`. Rank = average percentile of: low P/E, low EV/EBITDA, high
    book-to-market, high FCF yield, high ROIC, high gross profitability, low accruals, high
    revenue growth (each over the stocks that passed)."""
    from .config import FundamentalsConfig
    sc, fc = score_cfg or ScoreConfig(), fcfg or FundamentalsConfig()
    s_fields, f_fields = set(sc.__dataclass_fields__), set(fc.__dataclass_fields__)
    unknown = set(overrides) - s_fields - f_fields
    if unknown:
        raise TypeError(f"unknown screen option(s): {sorted(unknown)}")
    p = {**{k: getattr(fc, k) for k in f_fields}, **{k: v for k, v in overrides.items() if k in f_fields}}
    s_over = {k: v for k, v in overrides.items() if k in s_fields}

    fund = fundamentals(store, as_of, fc)
    exclude_fin = s_over.get("exclude_financials", sc.exclude_financials)
    if p["apply_fzm"]:
        df = screen(store, as_of, sc, **s_over).merge(fund.drop(columns=["is_financial"], errors="ignore"),
                                                       on="symbol", how="inner")
    else:                                  # fundamentals only; F/Z/M shown where available
        scores = latest_scores(store, as_of).reindex(columns=COLUMNS).drop(columns=["is_financial"])
        df = fund.merge(scores, on="symbol", how="left")
        if exclude_fin and "is_financial" in df.columns:
            df = df[df["is_financial"] != 1]
    if df.empty:
        return df.reindex(columns=["rank_score"] + list(df.columns))

    keep = pd.Series(True, index=df.index)
    keep &= _pass(df["pe"], lambda s: s <= p["max_pe"])
    keep &= _pass(df["ev_ebitda"], lambda s: s <= p["max_ev_ebitda"])
    keep &= _pass(df["roe"], lambda s: s >= p["min_roe"])
    keep &= _pass(df["roic"], lambda s: s >= p["min_roic"])
    keep &= _pass(df["accruals_ratio"], lambda s: s <= p["max_accruals"])
    keep &= _pass(df["revenue_growth"], lambda s: s >= p["min_revenue_growth"])
    if p["min_margin_of_safety"] is not None:
        keep &= df["margin_of_safety"].notna() & (df["margin_of_safety"] >= p["min_margin_of_safety"])
    if p["min_eps_revision"] is not None:
        keep &= _pass(df["eps_revision"], lambda s: s >= p["min_eps_revision"])
    if p["require_valuation"]:
        keep &= df["market_cap"].notna()
    out = df[keep].copy()
    if out.empty:
        return out.reindex(columns=["rank_score"] + list(out.columns))

    ranks = []
    for col, high_good in (("pe", False), ("ev_ebitda", False), ("book_to_market", True), ("fcf_yield", True),
                           ("roic", True), ("gross_profitability", True), ("accruals_ratio", False),
                           ("revenue_growth", True)):
        if out[col].notna().any():
            ranks.append(out[col].rank(pct=True, ascending=high_good))
    out["rank_score"] = pd.concat(ranks, axis=1).mean(axis=1) if ranks else None
    out = out.sort_values("rank_score", ascending=False, na_position="last")
    lead = ["symbol", "rank_score"]
    return out[lead + [c for c in out.columns if c not in lead]].reset_index(drop=True)
