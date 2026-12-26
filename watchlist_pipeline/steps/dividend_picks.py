"""Dividend income picker: which NSE dividend stocks are sound, which are cheap enough now, and in which months they pay.

Run from the folder that contains market_data/ (the pipeline does this as its last step):
    python dividend_picks.py --config C --fundamentals-config F --date D
    ... --offline       cached fundamentals only, no Tapetide calls
    ... --explain ITC   every number behind one stock; writes nothing

Output, under market_data/
    <date>/dividend_picks.md         the report
    <date>/dividend_picks.csv        every metric
    <date>/dividend_telegram.txt     a copy of the message
    dividend/recommendation.json     the list and message for tradelog, which sends and tracks it
    dividend/state.json              what the last message said

A message is due on the first run of each week, when a stock enters a buy list (ACCUMULATE or STRONG), and when a stock reaches its next part.
Rules and thresholds: config/dividend.yaml. Meaning: README, "Dividend step". A rule-based screen, not investment advice.
"""
import argparse
import json
import logging
import math
import os
import re
import sys
import threading
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
import yaml

import dividend_data as D

NAN = float("nan")
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
GAP = 460                                       # days: a yearly payer's ex-date moves around; a longer gap = a missed year
YEAR = pd.Timedelta(days=365)
log = logging.getLogger("dividend")
BUY = ("ACCUMULATE", "STRONG")                    # the two buy lists: near the 52-week low, and high priority but not near it


# =============================================================== dividends and prices
def window(divs, end, days=365):
    return float(divs[(divs.index > end - pd.Timedelta(days=days)) & (divs.index <= end)].sum())


def safe_dps(divs, t):
    """The yearly dividend to count on: the lower of the last 12 months and the median of the last 3 years.
    A one-off special cannot lift it, and a cut lowers it at once."""
    now = max(window(divs, t), window(divs, t - pd.Timedelta(days=35)))    # an ex-date a few weeks late is not a cut
    if divs.empty:
        return 0.0
    past = [window(divs, t - k * YEAR) for k in (1, 2) if divs.index[0] <= t - k * YEAR]
    return min(now, float(np.median([now] + past)))


def safe_series(close, divs):
    """safe_dps at each weekly close, for all weeks at once (same numbers as safe_dps, checked in tests)."""
    c = close.groupby(close.index.to_period("W")).tail(1)
    total = np.concatenate([[0.0], divs.to_numpy().cumsum()])
    upto = lambda days: total[divs.index.searchsorted(c.index - pd.Timedelta(days=days), side="right")]
    year = lambda ago: upto(ago) - upto(ago + 365)
    now = np.maximum(year(0), year(35))
    known = lambda ago, v: np.where(c.index - pd.Timedelta(days=ago) >= divs.index[0], v, np.nan)
    med = np.nanmedian(np.vstack([now, known(365, year(365)), known(730, year(730))]), axis=0)
    return c, pd.Series(np.minimum(now, med), index=c.index)


def years_paid(divs, t):
    """Years of unbroken dividends up to t (0 when the last one is too old)."""
    d = divs.index[divs.index <= t]
    if len(d) == 0 or (t - d[-1]).days > GAP:
        return 0
    start = d[-1]
    for x in d[::-1][1:]:
        if (start - x).days > GAP:
            break
        start = x
    return math.ceil((t - start).days / 365)


def streak_start(divs, t):
    """First ex-date of the current unbroken run, or None."""
    d = divs.index[divs.index <= t]
    if len(d) == 0 or (t - d[-1]).days > GAP:
        return None
    start = d[-1]
    for x in d[::-1][1:]:
        if (start - x).days > GAP:
            break
        start = x
    return start


def with_payment(divs, when, amount):
    return pd.concat([divs, pd.Series({when: float(amount)})]).sort_index()


def may_have_gap(divs, t, min_years):
    """True when one missing record could be all that keeps the run under min_years: worth asking the accounts."""
    start = streak_start(divs, t)
    return start is not None and years_paid(with_payment(divs, start - YEAR, 1.0), t) >= min_years


def fill_from_accounts(divs, fund, t, since, min_years):
    """(dividends, year filled or None). The ex-date feed misses about 1 payment in 160 (GICRE June 2022). When one
    missing payment is all that keeps the run under min_years, the stock was already trading then, and that year's
    accounts show a payout, the accounts' amount goes in, a year before the next payment."""
    if years_paid(divs, t) >= min_years or not may_have_gap(divs, t, min_years):
        return divs, None
    when = streak_start(divs, t) - YEAR
    pl = fund.get("profit_loss") or {}
    dps = annual(pl, "EPS in Rs") * annual(pl, "Dividend Payout %") / 100
    fy = dps[(dps.index <= when) & (dps.index > when - YEAR)].dropna()
    if when < since or fy.empty or fy.iloc[-1] <= 0:
        return divs, None
    if window(divs, fy.index[-1] + pd.Timedelta(days=300), 665) > 0:     # that year's dividend is on record: a real gap
        return divs, None
    return with_payment(divs, when, fy.iloc[-1]), fy.index[-1].year


def median_yield(close, divs, t, years=5, min_years=3):
    """Median safe yield over the past `years`, sampled weekly with only what was known in each week."""
    c = close[(close.index > t - years * YEAR) & (close.index <= t)]
    if divs.empty or c.empty:
        return NAN
    c, dps = safe_series(c, divs)
    y = dps / c
    y = y[y > 0]
    return float(y.median() * 100) if len(y) >= min_years * 45 else NAN


def price_block(close, divs):
    t, px = close.index[-1], float(close.iloc[-1])
    dps = safe_dps(divs, t)
    back = close[close.index <= t - pd.Timedelta(days=182)]
    year = close[close.index > t - YEAR]
    low = float(year.min()) if len(year) >= 200 else NAN             # a new listing has no 52-week low yet
    return {"asof": t, "close": px, "dps_safe": dps, "dps_ttm": window(divs, t), "yield_safe_pct": dps / px * 100,
            "yield_ttm_pct": window(divs, t) / px * 100, "years_paid": years_paid(divs, t),
            "low_52w": low, "high_52w": float(year.max()), "above_low_pct": (px / low - 1) * 100, "below_high_pct": (1 - px / float(year.max())) * 100,
            "return_6m_pct": (px / float(back.iloc[-1]) - 1) * 100 if len(back) else NAN,
            "vs_200dma_pct": (px / float(close.tail(200).mean()) - 1) * 100 if len(close) >= 200 else NAN}


def dividend_drop(divs, t):
    """How far the last 12 months' dividend fell, in %. Ex-dates move, so a 12-month window can catch a payment more or less. It
    counts as a fall only as far as the same number of payments before them were also higher."""
    d = divs[divs.index <= t]
    n = int((d.index > t - YEAR).sum())
    if not n or len(d) <= n:
        return NAN
    now = float(d.iloc[-n:].sum())
    before = (window(divs, t - YEAR), float(d.iloc[-2 * n:-n].sum()))
    return max(0.0, min((1 - now / b) * 100 if b > 0 else 0.0 for b in before))


def pay_months(divs, t, min_hits):
    """{calendar month: share of the yearly dividend} for ex-date months that repeat in the last 3 years."""
    amt, hits = {}, {}
    for k in range(3):
        w = divs[(divs.index > t - (k + 1) * YEAR) & (divs.index <= t - k * YEAR)]
        if w.empty:
            continue
        share = w.groupby(w.index.month).sum() / w.sum()
        for m, s in share.items():
            amt[m] = amt.get(m, 0) + s
            hits[m] = hits.get(m, 0) + 1
    keep = {m: amt[m] for m in amt if hits[m] >= min_hits}
    tot = sum(keep.values())
    return {m: v / tot for m, v in sorted(keep.items())} if tot else {}


def next_ex_date(divs, months, t):
    """Estimate: the next month it usually pays in, on the median day it went ex in that month."""
    est = []
    for m in months:
        days = divs[(divs.index.month == m) & (divs.index > t - 3 * YEAR)].index.day
        for y in (t.year, t.year + 1):
            d = pd.Timestamp(y, m, min(28, int(np.median(days))))
            if d > t:
                est.append(d)
                break
    return min(est) if est else None


# =============================================================== fundamentals (Tapetide)
def annual(table, name):
    """Full-year values of one row, oldest first, indexed by year-end."""
    row = (table.get("data") or {}).get(name) or {}
    out = {pd.Period(k, "M").to_timestamp("M").normalize(): D.F.num(v) for k, v in row.items()
           if re.fullmatch(r"[A-Z][a-z]{2} \d{4}", k)}
    return pd.Series(out, dtype=float).dropna().sort_index()


def ratio(a, b):
    return a / b if b and not math.isnan(b) and not math.isnan(a) else NAN


def cagr(new, old, years):
    return ((new / old) ** (1 / years) - 1) * 100 if new > 0 and old > 0 else NAN


def fundamentals(fund, close, divs, industry):
    pl, bs, cf, ra, q = (fund[k] for k in ("profit_loss", "balance_sheet", "cash_flow", "ratios", "quote"))
    t, px = close.index[-1], float(close.iloc[-1])
    ttm = lambda r: D.F.num(((pl.get("data") or {}).get(r) or {}).get("TTM"))
    profit, payout, eps = annual(pl, "Net Profit"), annual(pl, "Dividend Payout %"), annual(pl, "EPS in Rs")
    fin = "Financing Profit" in pl["data"] or industry == "Financial Services"
    m = {"is_financial": fin, "name": q.get("name", ""), "saved": fund.get("saved", "")}

    # Prices are restated the day a stock splits; saved statements do not know yet. Put both on one basis.
    then = close[close.index <= pd.Timestamp(q["last_trade_date"])] if q.get("last_trade_date") else close
    then = float(then.iloc[-1]) if len(then) else px
    r = then / q["price"]
    adj = r if abs(r - 1) > 0.15 else 1.0
    m["split_adjust"] = round(adj, 3)
    eps, eps_ttm = eps * adj, ttm("EPS in Rs") * adj
    m["market_cap_cr"] = q["market_cap"] * px / then if q.get("market_cap") else NAN
    m["eps_ttm"], m["pe"] = eps_ttm, px / eps_ttm if eps_ttm > 0 else NAN

    # dividends as reported: payout % x EPS
    dps = (payout * eps / 100).dropna()
    m["dps_cagr_5y_pct"] = cagr(dps.iloc[-2:].mean(), dps.iloc[-7:-5].mean(), 5) if len(dps) >= 7 else NAN
    m["dividend_cuts_5y"] = int((dps.iloc[-6:].pct_change().dropna() < -0.10).sum()) if len(dps) >= 6 else NAN
    paid = (payout * profit / 100).dropna()
    m["payout_3y_pct"] = ratio(paid.iloc[-3:].sum(), profit.iloc[-3:].sum()) * 100 if len(paid) >= 3 else NAN
    paid_fy = window(divs, min(dps.index[-1] + pd.Timedelta(days=200), t)) if len(dps) else NAN      # by ex-date
    rel = ratio(paid_fy, dps.iloc[-1]) if len(dps) else NAN
    m["dividend_sources_ratio"] = rel

    y_ttm = ttm("Net Profit")
    m["profit_vs_last_year_pct"] = (y_ttm / profit.iloc[-1] - 1) * 100 if len(profit) and profit.iloc[-1] > 0 else NAN
    m["profit_cagr_5y_pct"] = cagr(profit.iloc[-1], profit.iloc[-6], 5) if len(profit) >= 6 else NAN
    ret = annual(ra, "ROCE %")
    if fin:
        nw = (annual(bs, "Equity Capital") + annual(bs, "Reserves")).dropna()
        ret = (profit / nw * 100).dropna()
    m["return_5y_pct"] = ret.iloc[-5:].mean() if len(ret) >= 3 else NAN

    m["fcf_cover_3y"] = m["debt_equity"] = m["interest_cover"] = m["cfo_to_profit_5y"] = NAN
    if not fin:
        fcf, cfo = annual(cf, "Free Cash Flow"), annual(cf, "Cash from Operating Activity")
        if len(fcf) >= 3 and len(paid) >= 3:
            m["fcf_cover_3y"] = ratio(fcf.iloc[-3:].sum(), paid.iloc[-3:].sum())
        if len(cfo) >= 5 and len(profit) >= 5:
            m["cfo_to_profit_5y"] = ratio(cfo.iloc[-5:].sum(), profit.iloc[-5:].sum())
        nw = (annual(bs, "Equity Capital") + annual(bs, "Reserves")).dropna()
        debt = annual(bs, "Borrowings")
        if len(nw) and len(debt):
            m["debt_equity"] = ratio(debt.iloc[-1], nw.iloc[-1]) if nw.iloc[-1] > 0 else 99.0
        i, pbt = ttm("Interest"), ttm("Profit before tax")
        m["interest_cover"] = 99.0 if i == 0 else ratio(pbt + i, i)

    # price against its own past, each week using only the yearly EPS already published then (year-end + 60 days)
    c = close[close.index > t - 5 * YEAR]
    c = c.groupby(c.index.to_period("W")).tail(1)
    known = pd.Series(eps.values, index=eps.index + pd.Timedelta(days=60)) if len(eps) else eps
    pe = (c / known.reindex(c.index, method="ffill")) if len(known) else c * NAN
    pe = pe[pe > 0]
    m["pe_median_5y"] = float(pe.median()) if len(pe) >= 135 else NAN
    m["pe_vs_own_median"] = ratio(m["pe"], m["pe_median_5y"])
    m["pe_on_5y_avg_eps"] = px / eps.iloc[-5:].mean() if len(eps) >= 5 and eps.iloc[-5:].mean() > 0 else NAN
    m["yield_median_5y_pct"] = median_yield(close, divs, t)
    return m


# =============================================================== score, gates, signal
def score(m, cfg):
    """(total, {block: 0-100}, coverage). Missing metrics are left out and the rest re-weighted."""
    s, blocks, got, full = cfg["score"], {}, 0.0, 0.0
    na = {"fcf_cover_3y", "debt_equity", "interest_cover", "cfo_to_profit_5y"} if m["is_financial"] else set()
    for block, w in s["weights"].items():
        pts = {k: float(np.interp(m[k], *zip(*tab))) for k, tab in s[block].items()
               if k not in na and not math.isnan(m[k])}
        use = [k for k in s[block] if k not in na]
        blocks[block] = sum(pts.values()) / len(pts) if pts else NAN
        full += w
        got += w * len(pts) / len(use)
    have = {b: v for b, v in blocks.items() if not math.isnan(v)}
    wsum = sum(s["weights"][b] for b in have)
    return (sum(s["weights"][b] * v for b, v in have.items()) / wsum if wsum else NAN), blocks, got / full


def gate_failures(m, cfg, industry):
    g, fin, bad = cfg["gates"], m["is_financial"], []

    def need(key, ok, text):
        v = m[key]
        if math.isnan(v):
            bad.append(f"{key} unknown")
        elif not ok(v):
            bad.append(text.format(v))
    need("market_cap_cr", lambda v: v >= g["min_market_cap_cr"], "too small (Rs {:,.0f} cr)")
    need("payout_3y_pct", lambda v: 0 < v <= g["max_payout_pct"], "pays out {:.0f}% of profit")
    need("profit_vs_last_year_pct", lambda v: v >= -g["max_profit_drop_pct"], "profit down {:.0f}% on last year")
    need("return_5y_pct", lambda v: v >= g["min_roe_pct" if fin else "min_roce_pct"],
         "low return on capital ({:.0f}%)")
    if not fin:
        cap = g["max_debt_equity_utility"] if industry in ("Power", "Utilities") else g["max_debt_equity"]
        need("debt_equity", lambda v: v <= cap, "high debt ({:.1f}x equity)")
        need("fcf_cover_3y", lambda v: v >= g["min_fcf_cover"], "free cash covers only {:.2f}x of the dividend")
    if m["score_coverage"] < g["min_score_coverage"]:
        bad.append("too much data missing")
    return bad


def buy_below(m):
    """Highest price at which the stock is no dearer than its own 5-year median on BOTH yield and P/E."""
    caps = []
    if not math.isnan(m["yield_median_5y_pct"]):
        caps.append(m["dps_safe"] / m["yield_median_5y_pct"] * 100)
    if not math.isnan(m["pe_median_5y"]) and m["eps_ttm"] > 0:
        caps.append(m["eps_ttm"] * m["pe_median_5y"])
    return min(caps) if len(caps) == 2 else NAN


def is_strong(m, cfg):
    return m["priority"] >= cfg["priority"]["high"] and m["score_quality"] >= cfg["signals"]["min_quality"]


def accumulate_below(m, cfg):
    """The price at which a sound stock is both good value and near its 52-week low, with the first part of its plan reached.
    A high-priority stock need not be near its low (the STRONG list)."""
    if is_strong(m, cfg):
        return m["part_prices"][0]
    return min(m["part_prices"][0], m["low_52w"] * (1 + cfg["signals"]["near_low_pct"] / 100)) \
        if not math.isnan(m["buy_below"] + m["low_52w"]) else NAN


def against_fd(y, own_growth, cfg):
    """The first year the dividend on today's price beats FD interest, and the year all dividends so far beat all interest so far.
    Both are taxed at the same slab rate, so tax cancels out. Dividends and interest are taken as spent, not reinvested."""
    c = cfg["fd"]
    rate, g = c["rate_pct"], min(own_growth, c["max_growth_pct"])
    out = {"fd_growth_pct": g, "fd_income_year": NAN, "fd_total_year": NAN}
    if math.isnan(own_growth):                                   # min() above may hide a NaN
        return {**out, "fd_growth_pct": NAN, "fd_note": "FD comparison: no 5-year dividend growth on record"}
    paid = lambda k: y * (1 + g / 100) ** k                      # year 0 = the dividend of today
    total = 0.0
    for k in range(c["max_years"] + 1):
        if math.isnan(out["fd_income_year"]) and paid(k) >= rate:
            out["fd_income_year"] = k
        total += paid(k) - rate if k else 0.0
        if k and total >= 0:
            out["fd_total_year"] = k
            break
    at = f"if it grows {g:.0f}% a year"
    a, b = out["fd_income_year"], out["fd_total_year"]
    if math.isnan(a):
        note = f"Does not beat a {rate:g}% FD " + (f"within {c['max_years']} years {at}" if g > 0 else f"at its past growth ({own_growth:.0f}% a year)")
    else:
        note = (f"Already pays more than a {rate:g}% FD" if a == 0 else f"Beats a {rate:g}% FD's income from year {a}") \
               + (f", in total by year {b}" if not math.isnan(b) else "") + f", {at}"
    return {**out, "fd_note": note}


def equation(cfg):
    c = cfg["priority"]
    return " x ".join(f"{'FD' if k == 'fd' else k.capitalize()}^{v:.2f}" for k, v in c["weights"][c["style"]].items())


def priority(m, cfg):
    """{priority, f_fundamentals, f_fd, f_valuation, f_market}, each 0-100. NaN when a factor has no data, but a missing Nifty only leaves
    the market factor out. Unknown dividend growth counts as none."""
    c, fd = cfg["priority"], cfg["fd"]
    g = 0.0 if math.isnan(m["fd_growth_pct"]) else m["fd_growth_pct"]
    paid = sum(m["yield_safe_pct"] * (1 + g / 100) ** k for k in range(1, c["fd_years"] + 1))
    f = {"fundamentals": (m["score_safety"] + m["score_quality"]) / 2, "fd": 100 * min(1.0, paid / (fd["rate_pct"] * c["fd_years"])),
         "valuation": m["score_valuation"], "market": 100 * min(1.0, max(0.0, 1 + m["vs_nifty_6m"] / c["market_worst_pct"]))
         if not math.isnan(m["vs_nifty_6m"]) else NAN}
    w = {k: v for k, v in c["weights"][c["style"]].items() if k != "market" or not math.isnan(f[k])}
    total = NAN if any(math.isnan(f[k]) for k in w) else math.prod(max(f[k], c["floor"]) ** (v / sum(w.values())) for k, v in w.items())
    return {"priority": total, **{f"f_{k}": v for k, v in f.items()}}


def knife_text(r):
    v = r["vs_nifty_6m"]
    return f" (fell {-v:.0f} points more than the Nifty in 6 months)" if v <= -15 else ""


def match_text(r, cfg):
    g, rate = r["fd_price_growth_pct"], cfg["fd"]["rate_pct"]
    return f"Matches a {rate:g}% FD if its price rises {g:.1f}% a year" if g else f"Matches a {rate:g}% FD even if its price never rises"


def priority_text(r, cfg):
    p, c = r["priority"], cfg["priority"]
    if math.isnan(p):
        return "priority unknown"
    return f"priority {p:.0f} ({'high' if p >= c['high'] else 'medium' if p >= c['medium'] else 'low'})"


def part_prices(m, cfg):
    """One price per part: 15 / 25 / 35% under the 52-week high, all moved down when buy_below is under the first one."""
    steps = cfg["basket"]["part_steps_pct"]
    top = min(m["high_52w"], m["buy_below"] / (1 - steps[0] / 100)) if not math.isnan(m["buy_below"]) else NAN
    return [top * (1 - s / 100) for s in steps]


def update_plans(rows, old, div, cfg):
    """{symbol: {start, asof, prices, reached}}, also put on each row as "plan". A plan starts when a stock joins a buy list and
    keeps its prices for a year: levels that moved with the market would never be reached. At most one part per gap."""
    b, now, out = cfg["basket"], div.day, {}
    today = f"{now:%Y-%m-%d}"
    age = lambda p: (now - pd.Timestamp(p["start"])).days
    out.update({s: p for s, p in old.items() if age(p) < b["plan_days"]})
    for r in rows:
        s, p = r["symbol"], out.get(r["symbol"])
        if p and p["asof"] > today:                              # an older date run by hand
            continue
        if p:
            p = {**p, "reached": list(p["reached"])}
            for a in div.since(s, p["asof"]):
                if "factor" in a:
                    p["prices"] = [x * a["factor"] for x in p["prices"]]
                elif "event" in a:
                    p["stopped"] = f"{a['event']} on {a['ex']}, its prices no longer compare"
        elif r["signal"] in BUY:
            p = {"start": today, "prices": r["part_prices"], "reached": [None] * len(r["part_prices"])}
        else:
            continue
        p["asof"], k = today, sum(x is not None for x in p["reached"])
        if (not p.get("stopped") and k < len(p["prices"]) and r["signal"] in (*BUY, "BUY ZONE") and r["close"] <= p["prices"][k]
                and (k == 0 or (now - pd.Timestamp(p["reached"][k - 1])).days >= b["part_gap_days"])):
            p["reached"][k] = today
        p["prices"] = [round(x, 2) for x in p["prices"]]
        out[s] = r["plan"] = p
    return out


def price_change(close, days):
    """% over the last `days` calendar days, NaN when the prices do not go back that far."""
    back = close[close.index <= close.index[-1] - pd.Timedelta(days=days)] if close is not None and len(close) else []
    return (float(close.iloc[-1]) / float(back.iloc[-1]) - 1) * 100 if len(back) else NAN


def nifty_trend(close):
    """The market backdrop, from the Nifty ETF; None with under 200 days of prices."""
    if close is None or len(close) < 200:
        return None
    px, avg, ago = float(close.iloc[-1]), float(close.tail(200).mean()), float(close.iloc[-64])
    return {"falling": px < avg and px < ago, "vs_200dma_pct": (px / avg - 1) * 100, "change_3m_pct": (px / ago - 1) * 100}


def market_text(market, cfg):
    if not market:
        return "Nifty 50 trend unknown (too few prices)."
    facts = f"{abs(market['vs_200dma_pct']):.0f}% {'above' if market['vs_200dma_pct'] >= 0 else 'below'} its 200-day average, " \
            f"{market['change_3m_pct']:+.0f}% in 3 months"
    return (f"Nifty 50 is falling ({facts}). Stay with the plan: buy a part when its price is reached, no more and no less." if market["falling"]
            else f"Nifty 50 is not falling ({facts}).")


def signal(m, cfg):
    s = cfg["signals"]
    if m["gate_failures"]:
        return "REJECT", "; ".join(m["gate_failures"])
    r = m["dividend_sources_ratio"]
    if not 0.6 <= r <= 1.67:
        return "CAUTION", f"dividends paid and the accounts disagree (ratio {r:.2f}): check it by hand"
    if m["price_suspect"]:
        return "CAUTION", "price jumped over 35% in a day: possible split not recorded yet"
    if m["no_amount"]:
        return "CAUTION", f"dividend of {m['no_amount'][-1]:%d %b %Y} has no amount: yield may be too low"
    if m["return_6m_pct"] <= s["trap_return_6m_pct"] and m["profit_vs_last_year_pct"] < 0:
        return "CAUTION", f"possible trap: price {m['return_6m_pct']:.0f}% in 6 months and profit falling"
    if m["dps_ttm"] < s["late_dividend_ratio"] * m["dps_safe"]:
        return "CAUTION", f"dividend late or cut: Rs {m['dps_ttm']:g} in the last 12 months, usually Rs {m['dps_safe']:g}"
    if m["close"] < (1 - s["deep_discount_pct"] / 100) * m["buy_below"]:
        return "CAUTION", f"{(1 - m['close'] / m['buy_below']) * 100:.0f}% under its usual price: find out why the market marked it down"
    if math.isnan(m["buy_below"]):
        return "WAIT", "not enough history to set a buy-below price"
    if m["score"] < s["buy_min_score"]:
        return "WAIT", f"score {m['score']:.0f} is under {s['buy_min_score']}"
    gap = (m["close"] / m["buy_below"] - 1) * 100
    if gap <= 0:
        value = f"{-gap:.0f}% under its buy-below price"
        if math.isnan(m["above_low_pct"]):
            return "BUY ZONE", value + ", under a year of prices"
        place = f"{m['above_low_pct']:.0f}% above its 52-week low, {value}"
        if m["above_low_pct"] > s["near_low_pct"]:
            if is_strong(m, cfg) and m["close"] <= m["part_prices"][0]:
                return "STRONG", f"{place}, {m['below_high_pct']:.0f}% under its 52-week high"
            return "BUY ZONE", place
        if m["score_quality"] < s["min_quality"]:
            return "WAIT", f"near its low, but quality {m['score_quality']:.0f} is under {s['min_quality']}"
        if m["close"] > m["part_prices"][0]:
            return "BUY ZONE", f"{place}, but only {m['below_high_pct']:.0f}% under its 52-week high"
        return "ACCUMULATE", f"{place}, {m['below_high_pct']:.0f}% under its 52-week high"
    if gap <= s["near_pct"]:
        return "NEAR", f"{gap:.0f}% above its buy-below price"
    return "WAIT", f"{gap:.0f}% above its buy-below price"


def evaluate(close, divs, fund, industry, cfg, suspect=False, no_amount=(), announced=None, nifty_6m=NAN):
    """All metrics, the score and the signal for one stock."""
    m = {**price_block(close, divs), **fundamentals(fund, close, divs, industry), "industry": industry}
    m["yield_vs_own_median"] = ratio(m["yield_safe_pct"], m["yield_median_5y_pct"])
    m["chowder"] = m["yield_safe_pct"] + m["dps_cagr_5y_pct"]
    m.update(against_fd(m["yield_safe_pct"], m["dps_cagr_5y_pct"], cfg))
    m["dividend_drop_pct"] = dividend_drop(divs, close.index[-1])
    m["vs_nifty_6m"] = m["return_6m_pct"] - nifty_6m
    m["fd_price_growth_pct"] = max(0.0, cfg["fd"]["rate_pct"] - m["yield_safe_pct"])      # yield + this = what the FD pays
    m["price_suspect"], m["no_amount"] = suspect, list(no_amount)
    m["score"], blocks, m["score_coverage"] = score(m, cfg)
    m.update({f"score_{b}": v for b, v in blocks.items()})
    m.update(priority(m, cfg))
    m["buy_below"] = buy_below(m)
    m["part_prices"] = part_prices(m, cfg)
    m["accumulate_below"] = accumulate_below(m, cfg)
    m["gate_failures"] = gate_failures(m, cfg, industry)
    m["signal"], m["why"] = signal(m, cfg)
    m["months"] = pay_months(divs, close.index[-1], cfg["basket"]["min_month_hits"])
    m["announced"] = announced
    m["next_ex"] = announced[0] if announced else next_ex_date(divs, m["months"], close.index[-1])
    return m


# =============================================================== basket and calendar
def cash_months(months, lag_days):
    """Ex-date months -> months the money usually arrives (mid-month ex-date + the lag)."""
    out = {}
    for m, share in months.items():
        k = (pd.Timestamp(2025, m, 15) + pd.Timedelta(days=lag_days)).month
        out[k] = out.get(k, 0) + share
    return out


def set_shortlist(rows, cfg):
    """Puts "shortlist" (core / reserve / None) and "shortlist_why" on every row. Highest priority first."""
    c, core, reserve = cfg["shortlist"], [], []
    for r in rows:
        r["shortlist"], r["shortlist_why"] = None, None
    pool = [r for r in rows if r["signal"] in BUY and r["priority"] >= cfg["priority"]["high"]]
    for r in sorted(pool, key=lambda r: -r["priority"]):
        why = []
        if r["years_paid"] < c["min_years_paid"]:
            why.append(f"only {r['years_paid']} unbroken years of dividends")
        if not r["payout_3y_pct"] <= c["max_payout_pct"]:
            why.append("payout unknown" if math.isnan(r["payout_3y_pct"]) else f"pays out {r['payout_3y_pct']:.0f}% of profit")
        if r["dividend_drop_pct"] >= c["max_dividend_drop_pct"]:
            why.append(f"dividend down {r['dividend_drop_pct']:.0f}%")
        if not why:
            first = next((x for x in core if x["industry"] == r["industry"]), None)
            if first is None and len(core) < c["max_core"]:
                r["shortlist"] = "core"
                core.append(r)
                continue
            why.append(f"same industry as {first['symbol']}" if first else "the core list is full")
            if len(reserve) < c["max_reserves"]:
                r["shortlist"] = "reserve"
                reserve.append(r)
        r["shortlist_why"] = "; ".join(why)
    return core, reserve


def left_out(rows):
    return [r for r in rows if r["shortlist_why"] and not r["shortlist"]]


def pick_basket(rows, cfg):
    """The planned portfolio: the buy lists with at least medium priority. Highest first, with a bonus for each payout month still empty."""
    b = cfg["basket"]
    pool = [r for r in rows if r["signal"] in BUY and r["priority"] >= cfg["priority"]["medium"]]
    chosen, covered, per_ind = [], set(), {}
    while pool and len(chosen) < b["max_stocks"]:
        pool = [r for r in pool if per_ind.get(r["industry"], 0) < b["max_per_industry"]]
        if not pool:
            break
        best = max(pool, key=lambda r: r["priority"] + 5 * len(set(cash_months(r["months"], b["cash_lag_days"])) - covered))
        chosen.append(best)
        pool = [r for r in pool if r is not best]
        covered |= set(cash_months(best["months"], b["cash_lag_days"]))
        per_ind[best["industry"]] = per_ind.get(best["industry"], 0) + 1
    return chosen


def income_calendar(rows, cfg, amount=100_000):
    """Rupees per calendar month (before tax) from `amount` split equally over rows."""
    cal = dict.fromkeys(range(1, 13), 0.0)
    for r in rows:
        for m, share in cash_months(r["months"], cfg["basket"]["cash_lag_days"]).items():
            cal[m] += amount / len(rows) * r["yield_safe_pct"] / 100 * share
    return cal


def months_to_fill(rows, basket, trusts, cfg):
    """[(month, [stocks to wait for], [trusts])] for each month the basket pays nothing. Stocks: sound ones that pay into
    that month, the smallest price fall away first."""
    lag, held = cfg["basket"]["cash_lag_days"], {r["symbol"] for r in basket}
    cal, out = income_calendar(basket, cfg) if basket else dict.fromkeys(range(1, 13), 0.0), []
    pool = [r for r in rows if r["signal"] in (*BUY, "BUY ZONE", "NEAR", "WAIT") and r["symbol"] not in held
            and r["score_quality"] >= cfg["signals"]["min_quality"] and r["score"] >= cfg["signals"]["buy_min_score"] and not math.isnan(r["accumulate_below"])]
    pool.sort(key=lambda r: r["close"] / r["accumulate_below"])
    for m in (m for m in cal if cal[m] < 1):
        pays = lambda x: m in cash_months(x["months"], lag)
        out.append((m, [r for r in pool if pays(r)][:3], [t["symbol"] for t in trusts if pays(t)]))
    return out


def fill_text(r, rupee="Rs "):
    """A stock already in ACCUMULATE is outside the basket only because its industry is full."""
    return f"{r['symbol']} (on the list now)" if r["signal"] in BUY else f"{r['symbol']} under {rupee}{r['accumulate_below']:,.0f}"


# =============================================================== report
COLS = ["symbol", "name", "industry", "signal", "why", "shortlist", "shortlist_why", "dividend_drop_pct", "priority", "f_fundamentals", "f_fd", "f_valuation", "f_market", "vs_nifty_6m", "fd_price_growth_pct", "score", "close", "buy_below", "accumulate_below", "low_52w", "above_low_pct",
        "high_52w", "below_high_pct", "volume_ratio", "delivered_ratio", "yield_safe_pct", "yield_ttm_pct", "yield_median_5y_pct", "dps_safe", "dps_ttm", "dps_cagr_5y_pct", "chowder", "fd_growth_pct", "fd_income_year", "fd_total_year", "years_paid", "dividend_cuts_5y",
        "payout_3y_pct", "fcf_cover_3y", "debt_equity", "interest_cover", "return_5y_pct", "profit_cagr_5y_pct",
        "profit_vs_last_year_pct", "cfo_to_profit_5y", "pe", "pe_median_5y", "pe_on_5y_avg_eps", "return_6m_pct",
        "vs_200dma_pct", "ex_months", "next_ex", "next_ex_announced", "market_cap_cr", "is_financial", "score_income", "score_safety",
        "score_quality", "score_valuation", "score_coverage", "dividend_sources_ratio", "split_adjust", "asof", "saved"]


def month_names(months):
    return " ".join(MONTHS[m - 1] for m in sorted(months))


def fd_short(r):
    y = r["fd_income_year"]
    return ("-" if math.isnan(r["fd_growth_pct"]) else "no") if math.isnan(y) else "now" if y == 0 else f"year {y}"


def table(rows):
    out = ["| Stock | Industry | Priority | Fundamentals | FD | Valuation | Market | Price growth needed to match FD | Score | Price | Above 52w low | Accumulate below | Buy below | Safe yield | Its 5y median | Beats FD | Payout | Return on capital | "
           "Ex-months | Next ex-date | Note |", "|---|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|---|---|---|"]
    for r in rows:
        nx = "-" if r["next_ex"] is None else f"**{r['next_ex']:%d %b %Y}**" if r["announced"] else f"~{r['next_ex']:%b %Y}"
        out.append(f"| **{r['symbol']}** | {r['industry']} | **{r['priority']:.0f}** | {r['f_fundamentals']:.0f} | {r['f_fd']:.0f} | {r['f_valuation']:.0f} | {r['f_market']:.0f} | {r['fd_price_growth_pct']:.1f}% | {r['score']:.0f} | {r['close']:,.1f} | {r['above_low_pct']:.0f}% "
                   f"| {r['accumulate_below']:,.1f} | {r['buy_below']:,.1f} "
                   f"| {r['yield_safe_pct']:.1f}% | {r['yield_median_5y_pct']:.1f}% | {fd_short(r)} | {r['payout_3y_pct']:.0f}% "
                   f"| {r['return_5y_pct']:.0f}% | {month_names(r['months'])} | {nx} | {r['why']} |")
    return out


def capital_share(subjects):
    """Share of a trust's payout that is its own capital coming back, read from the exchange text; NaN if not stated."""
    back = total = 0.0
    for (_, text), amount in subjects.items():
        parts = (text or "").replace("/-", "").split("/")          # "... Rs 1.72 Per Unit As Dividend/ Rs 2.24 Per Unit Repayment ..."
        if amount and len(parts) > 1:
            total += amount
            for part in parts:
                rupees = re.findall(r"R[se]\.?\s*(\d*\.?\d+)", part, re.I)
                if rupees and re.search(r"repay|return of capital|amorti|redemption", part, re.I):
                    back += float(rupees[-1])
    return back / total * 100 if total else NAN


def trust_rows(div, nse, cfg):
    out = []
    for s in cfg["trusts"]:
        d = div.series(s)
        if s in nse and len(d):
            p = price_block(pd.Series({div.day: nse[s]}), d)
            p.update(symbol=s, months=pay_months(d, div.day, cfg["basket"]["min_month_hits"]),
                     capital=capital_share(div.subjects(s)))
            out.append(p)
    return sorted(out, key=lambda p: -p["yield_safe_pct"])


def write_report(rows, basket, trusts, missing, stats, cfg, folder):
    by = lambda s: [r for r in rows if r["signal"] == s]
    asof = max(r["asof"] for r in rows)
    L = [f"# Dividend picks, prices as of {asof:%d %b %Y}", "",
         f"{stats['universe']} stocks screened, {stats['candidates']} have a 5-year dividend record and a safe yield of "
         f"{cfg['prefilter']['min_yield_pct']}% or more, {len(rows)} scored. "
         "A rule-based screen, not investment advice.", "", f"**{market_text(stats['market'], cfg)}**", "",
         "**Read buy-below as a price ceiling, not a timing signal.** In our own test (2015-2025), stocks yielding more than "
         "their 5-year median returned less over the next year than the others and cut dividends more often "
         "(`tools/dividend_timing_test.py`, README). Buying near the 52-week low had no reliable effect either way. The checks on "
         "payout, cash, debt and falling profit are there to catch the cuts.", "",
         f"**Beats FD** = the year the dividend on today's price passes a {cfg['fd']['rate_pct']:g}% deposit, if it grows at its own 5-year rate "
         f"(at most {cfg['fd']['max_growth_pct']:g}%). An estimate, not a forecast: most stocks cut at least once in 9 years. Not part of the score.", "",
         f"**Priority** = {equation(cfg)}, each 0-100: which stock to buy first. The price plan says when. Market = how far the stock "
         "fell behind the Nifty in 6 months (100 = level or better).", ""]
    c = cfg["shortlist"]
    L += ["## Shortlist", "", f"From both buy lists: priority {cfg['priority']['high']}+, {c['min_years_paid']}+ unbroken years of dividends, payout up to {c['max_payout_pct']}%, "
          f"dividend not down {c['max_dividend_drop_pct']}% or more. Core = the best of its industry; reserve = passes too, same industry.", ""]
    picked = sorted((r for r in rows if r["shortlist"]), key=lambda r: (r["shortlist"], -r["priority"]))
    L += ["| | Stock | Industry | List | Priority | Safe yield | Payout |", "|---|---|---|---|--:|--:|--:|"] if picked else ["None today."]
    L += [f"| {r['shortlist']} | **{r['symbol']}** | {r['industry']} | {r['signal']} | {r['priority']:.0f} | {r['yield_safe_pct']:.1f}% | {r['payout_3y_pct']:.0f}% |" for r in picked]
    L += ["", "High priority but left out: " + ", ".join(f"{r['symbol']} ({r['shortlist_why']})" for r in left_out(rows)) + "."] if left_out(rows) else []
    L += [""]
    for s, text in (("ACCUMULATE", f"Passes every check, good value against its own 5 years, and within {cfg['signals']['near_low_pct']}% of its "
                                   f"52-week low (closing prices). Buy in parts, at the prices of the plan."),
                    ("STRONG", f"Same checks and value, priority {cfg['priority']['high']}+ and at its first part price, but not near its 52-week low."),
                    ("BUY ZONE", "Same checks and value, but on neither buy list. Accumulate-below is the price to wait for."),
                    ("NEAR", f"Sound, and within {cfg['signals']['near_pct']}% of the buy-below price."),
                    ("WAIT", "Sound, but too dear or not strong enough. Buy-below is the price to watch."),
                    ("CAUTION", "Passes the checks, but something needs a look by hand first.")):
        L += [f"## {s} ({len(by(s))})", "", text, ""] + (table(by(s)) if by(s) else ["None today."]) + [""]
        if s == "STRONG":
            L += plan_table(rows, cfg["basket"]["part_gap_days"])
    if basket:
        cal = income_calendar(basket, cfg)
        L += ["## Income calendar", "", f"Rs 1,00,000 split equally over {len(basket)} planned stocks: "
              + ", ".join(r["symbol"] for r in basket)
              + f". About Rs {sum(cal.values()):,.0f} a year before tax, if dividends hold.", "",
              "| " + " | ".join(MONTHS) + " |", "|" + "--:|" * 12,
              "| " + " | ".join(f"{cal[m]:,.0f}" if cal[m] >= 1 else "-" for m in range(1, 13)) + " |", "",
              f"Money is assumed to arrive {cfg['basket']['cash_lag_days']} days after the ex-date (estimate).", ""]
    fill = months_to_fill(rows, basket, trusts, cfg)
    if fill:
        L += ["## Months still without income", "", "Sound stocks that pay into the month, with the price at which they would join a buy list.", "",
              "| Month | Stock and price | REITs / InvITs that pay then (not scored) |", "|---|---|---|"]
        L += [f"| {MONTHS[m - 1]} | {', '.join(fill_text(r) + ("" if r["signal"] in BUY else f" (now {r['close']:,.0f})") for r in st) or '-'} "
              f"| {', '.join(tr) or '-'} |" for m, st, tr in fill] + [""]
    if trusts:
        L += ["## REITs and InvITs (listed, not scored)", "",
              "They usually pay every quarter, which helps fill thin months. Debt, occupancy and asset life need their own check, "
              "and part of the payout can be return of your own capital.", "",
              "| Trust | Price | Last 12 months' yield | Of which your own capital | Ex-months |", "|---|--:|--:|--:|---|"]
        L += [f"| {p['symbol']} | {p['close']:,.1f} | {p['yield_ttm_pct']:.1f}% | {'-' if math.isnan(p['capital']) else format(p['capital'], '.0f') + '%'} | {month_names(p['months'])} |" for p in trusts]
        L += [""]
    rej = by("REJECT")
    L += [f"## Rejected ({len(rej)})", "", "| Stock | Safe yield | Why |", "|---|--:|---|"]
    L += [f"| {r['symbol']} | {r['yield_safe_pct']:.1f}% | {r['why']} |" for r in sorted(rej, key=lambda r: -r["yield_safe_pct"])]
    if missing:
        L += ["", f"## Not scored yet ({len(missing)})", "", "No Tapetide data: " + ", ".join(missing)]
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "dividend_picks.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    df = pd.DataFrame(rows).assign(ex_months=[month_names(r["months"]) for r in rows],
                                   next_ex=[str(r["next_ex"] or "")[:10] for r in rows],
                                   next_ex_announced=[r["announced"] is not None for r in rows],
                                   asof=[str(r["asof"])[:10] for r in rows])
    df[COLS].round(2).to_csv(folder / "dividend_picks.csv", index=False)


def rupees(v):
    return f"₹{v:,.0f}" if v >= 100 else f"₹{v:,.1f}"


def plan_text(p, cfg):
    """"Buy part 1 of 3 now, up to ₹306. Part 2: ₹270 or less, from 23 Jan. Part 3: ₹234 or less"."""
    if p.get("stopped"):
        return f"Plan stopped: {p['stopped']}"
    n, done = len(p["prices"]), sum(x is not None for x in p["reached"])
    last = pd.Timestamp(p["reached"][done - 1])
    out = [f"Buy part {done} of {n} now, up to {rupees(p['prices'][done - 1])}" if p["reached"][done - 1] == p["asof"]
           else f"Part {done} of {n} was due on {last:%d %b}"]
    for k in range(done, n):
        wait = f", from {last + pd.Timedelta(days=cfg['basket']['part_gap_days']):%d %b}" if k == done else ""
        out.append(f"Part {k + 1}: {rupees(p['prices'][k])} or less{wait}")
    return ". ".join(out)


def activity_text(r):
    v = r.get("volume_ratio")
    if v is None or math.isnan(v):
        return ""
    return f"Trading is {'quiet' if v < 0.7 else 'heavy' if v > 1.5 else 'normal'}: volume {v:.1f}x usual, delivered shares {r['delivered_ratio']:.1f}x"


def due_now(r):
    return bool(r.get("plan")) and r["plan"]["asof"] in r["plan"]["reached"]


def plan_table(rows, gap):
    on = [r for r in rows if r.get("plan")]
    if not on:
        return []
    cell = lambda p, k: f"{p['prices'][k]:,.1f}" + (f" (reached {pd.Timestamp(p['reached'][k]):%d %b})" if p["reached"][k] else "")
    n = max(len(r["plan"]["prices"]) for r in on)
    L = [f"**Price plan.** Equal parts, one at a time, at least {gap} days apart. Prices are fixed on the day the stock joined.", "",
         "| Stock | Price | " + " | ".join(f"Part {k + 1} at or under" for k in range(n)) + " | Volume, x usual | Delivered, x usual |",
         "|---|--:|" + "--:|" * (n + 2)]
    x = lambda v: "-" if v is None or math.isnan(v) else f"{v:.1f}"
    return L + [f"| {r['symbol']}{' (stopped: ' + r['plan']['stopped'] + ')' if r['plan'].get('stopped') else ''} | {r['close']:,.1f} | "
                + " | ".join(cell(r["plan"], k) for k in range(len(r["plan"]["prices"])))
                + f" | {x(r.get('volume_ratio'))} | {x(r.get('delivered_ratio'))} |" for r in on] + [""]


def telegram_text(rows, basket, trusts, missing, cfg, changes="", market=None):
    by = lambda s: [r for r in rows if r["signal"] == s]
    line = lambda r: f"• {r['symbol']}  ₹{r['close']:,.0f} ({r['below_high_pct']:.0f}% under its high), yield {r['yield_safe_pct']:.1f}%, {priority_text(r, cfg)}" \
                     + f"\n   Fundamentals {r['f_fundamentals']:.0f}, FD {r['f_fd']:.0f}, valuation {r['f_valuation']:.0f}, market {r['f_market']:.0f}{knife_text(r)}." \
                     + (f"\n   {plan_text(r['plan'], cfg)}." if r.get("plan") else "") + (f"\n   {activity_text(r)}." if activity_text(r) else "") + f"\n   {match_text(r, cfg)}. {r['fd_note']}."
    L = [f"💰 Dividend picks, prices {max(r['asof'] for r in rows):%d %b %Y}", ""]
    L += [changes, ""] if changes else []
    short = lambda kind: ", ".join(f"{r['symbol']} {r['priority']:.0f}" for r in sorted(rows, key=lambda r: -r["priority"] if r["shortlist"] else 0) if r["shortlist"] == kind) or "none"
    L += [f"⭐ SHORTLIST, best of both lists: {short('core')}", f"Reserve (same industry as one of these): {short('reserve')}"]
    L += ["Left out: " + ", ".join(f"{r['symbol']} ({r['shortlist_why']})" for r in left_out(rows))] if left_out(rows) else []
    L += [""]
    g, near = by("ACCUMULATE"), cfg["signals"]["near_low_pct"]
    L += [f"🎯 ACCUMULATE ({len(g)}): sound, good value, within {near}% of the 52-week low. Highest priority first"] + ([line(r) for r in g[:15]] or ["none today"])
    L += (["Also: " + ", ".join(r["symbol"] for r in g[15:])] if len(g) > 15 else [])
    more = [r for r in rows if due_now(r) and r["signal"] not in BUY]
    strong = by("STRONG")
    if strong:
        L += ["", f"💪 STRONG ({len(strong)}): sound, good value, high priority, not near the 52-week low"]
        L += [f"• {r['symbol']}  ₹{r['close']:,.0f} ({r['below_high_pct']:.0f}% under its high), yield {r['yield_safe_pct']:.1f}%, {priority_text(r, cfg)}"
              + (f"\n   {plan_text(r['plan'], cfg)}." if r.get("plan") else "") for r in strong[:10]]
        L += ["Also: " + ", ".join(r["symbol"] for r in strong[10:])] if len(strong) > 10 else []
    L += ["", "🪜 Next part reached, from earlier lists:"] + [line(r) for r in more] if more else []
    L += ["", f"{'📉' if market and market['falling'] else '📊'} {market_text(market, cfg)}"]
    names = lambda s: ", ".join(r["symbol"] for r in by(s)) or "none"
    L += ["", "🟢 Good value, wait for the price: " + (", ".join(fill_text(r, "₹") for r in by("BUY ZONE")) or "none"), f"🟡 Slightly too dear: {names('NEAR')}", ""]
    if basket:
        cal = income_calendar(basket, cfg)
        empty = [MONTHS[m - 1] for m in cal if cal[m] < 1]
        L += [f"📅 Plan: ₹1 lakh over {len(basket)} stocks ({', '.join(r['symbol'] for r in basket)}), in {len(cfg['basket']['part_steps_pct'])} parts of about {rupees(100_000 / len(basket) / len(cfg['basket']['part_steps_pct']))} each: about ₹{sum(cal.values()):,.0f} a year before tax once all parts are bought. "
              + (f"No income in {', '.join(empty)}." if empty else "Some income every month.")]
        wait = [f"{MONTHS[m - 1]}: {fill_text(st[0], '₹')}" for m, st, _ in months_to_fill(rows, basket, trusts, cfg) if st]
        L += (["To fill the gaps: " + "; ".join(wait)] if wait else []) + [""]
    soon = sorted((r for r in rows if r["signal"] in BUY and r["next_ex"] is not None), key=lambda r: r["next_ex"])[:5]
    if soon:
        L += ["Next ex-dates (~ = estimate): " + ", ".join(
            f"{r['symbol']} {r['next_ex']:%d %b}" if r["announced"] else f"{r['symbol']} ~{r['next_ex']:%b}" for r in soon), ""]
    L += [f"Wait {len(by('WAIT'))} · Caution {len(by('CAUTION'))} · Rejected {len(by('REJECT'))}"
          + (f" · Not scored {len(missing)}" if missing else ""), "Our 2015-2025 test: being cheap or near the 52-week low did not by itself give better returns. The checks matter more.",
          "Rule-based screen, not investment advice."]
    return "\n".join(L)


def clean(v):
    """JSON-safe: NaN becomes null, dates become text."""
    if isinstance(v, (float, np.floating)):
        return round(float(v), 4) if math.isfinite(v) else None
    if isinstance(v, np.integer):
        return int(v)
    return f"{v:%Y-%m-%d}" if isinstance(v, date) else v


PICK_FIELDS = ("symbol", "name", "industry", "signal", "why", "shortlist", "shortlist_why", "dividend_drop_pct", "priority", "f_fundamentals", "f_fd", "f_valuation", "f_market", "vs_nifty_6m", "fd_price_growth_pct", "score", "close", "buy_below", "accumulate_below", "low_52w",
               "above_low_pct", "high_52w", "below_high_pct", "volume_ratio", "delivered_ratio", "yield_safe_pct", "yield_ttm_pct",
               "yield_median_5y_pct", "dps_safe", "dps_cagr_5y_pct", "fd_income_year", "fd_total_year", "fd_growth_pct", "fd_note", "years_paid", "payout_3y_pct", "fcf_cover_3y",
               "debt_equity", "return_5y_pct", "pe", "pe_median_5y", "next_ex")


def track(symbols, rows, div, nse, cfg):
    """What tradelog needs to follow earlier picks: today's close and every dividend, split and bonus since TRACK_FROM."""
    pf, scored, out = cfg["prefilter"], {r["symbol"] for r in rows}, {}
    for s in sorted(set(symbols) | scored | {BENCHMARK}):
        if s not in nse:
            continue                                             # not traded today: tradelog keeps the last price
        t = {"close": clean(nse[s]), "actions": div.since(s, TRACK_FROM)}
        if s not in scored and s != BENCHMARK:
            d = div.series(s)
            y, n = safe_dps(d, div.day) / nse[s] * 100, years_paid(d, div.day)
            t["off"] = (f"dividend missed: {n} unbroken years left" if n < pf["min_years_paid"] else
                        f"yield is now {y:.1f}%, under the {pf['min_yield_pct']:g}% screen" if y < pf["min_yield_pct"] else None)
        out[s] = t
    return out


def for_tradelog(rows, basket, trusts, missing, tracked, div, nse, cfg, due, text, market=None):
    """market_data/dividend/recommendation.json: tradelog sends `message` when `due`, and shows and tracks the rest."""
    return {"date": f"{div.day:%Y-%m-%d}", "generated": datetime.now(IST).isoformat(timespec="seconds"), "due": due,
            "message": text, "missing": sorted(missing), "benchmark": BENCHMARK,
            "priority": {"style": cfg["priority"]["style"], "text": equation(cfg)},
            "market": {"falling": bool(market and market["falling"]), "text": market_text(market, cfg)},
            "picks": [{**{k: clean(r.get(k)) for k in PICK_FIELDS}, "months": sorted(r["months"]), "plan": r.get("plan"),
                       "next_ex_announced": r["announced"] is not None} for r in rows],
            "basket": {"symbols": [r["symbol"] for r in basket], "amount": 100_000,
                       "months": [round(v) for _, v in sorted(income_calendar(basket, cfg).items())] if basket else [],
                       "fill": [{"month": m, "stocks": [{"symbol": r["symbol"], "below": clean(r["accumulate_below"]), "close": clean(r["close"]),
                                                         "now": r["signal"] in BUY}
                                                        for r in st], "trusts": tr} for m, st, tr in months_to_fill(rows, basket, trusts, cfg)]},
            "track": track(tracked, rows, div, nse, cfg)}


def message_due(rows, state, day, today):
    """(due, "New: ... Left: ...", new state). Compared with the last MESSAGE, and stable when a date is run twice."""
    buy = sorted(r["symbol"] for r in rows if r["signal"] in BUY)
    week = "{}-{:02d}".format(*today.isocalendar())
    last = state.get("previous") if state.get("date") == day else {k: state[k] for k in ("buy", "week", "parts") if k in state}
    last = last or {}
    had = last.get("parts", {})
    done = {r["symbol"]: sum(x is not None for x in r["plan"]["reached"]) for r in rows if r.get("plan")}
    more = sorted(s for s in done if s in had and done[s] > had[s])
    scored, old = {r["symbol"] for r in rows}, set(last.get("buy", []))
    new = [s for s in buy if s not in old and not (s in had and done.get(s) == had[s])]      # back on the list, nothing to buy: not news
    left = sorted(s for s in old - set(buy) if s in scored)          # not scored today = missing data, not a change
    parts = [f"{t}: {', '.join(g)}" for t, g in (("New on the buy lists", new), ("Next part reached", more), ("Left the lists", left)) if g and old]
    due = bool(new or more) or last.get("week") != week      # leaving waits for the next message: prices hover around the 10% line
    if (today - date.fromisoformat(day)).days > 7:                   # an old date rerun by hand is not news
        return False, "", state
    now = {"buy": sorted(set(buy) | (old - scored)), "week": week, "parts": {**had, **done}} if due else last
    return due, "\n".join(parts), {**state, "date": day, **now, "previous": last}


# =============================================================== main
BENCHMARK = "NIFTYBEES"            # Nifty 50 ETF that reinvests its dividends: a fair comparison for "price + dividends"
TRACK_FROM = "2026-12-01"          # tradelog has tracked picks since then
IST = timezone(timedelta(hours=5, minutes=30))
ORDER = {s: i for i, s in enumerate((*BUY, "BUY ZONE", "NEAR", "WAIT", "CAUTION", "REJECT"))}


def run(cfg, tc, day, offline=False, only=None):
    ind, pf = D.universe(), cfg["prefilter"]
    if only:
        ind = {s: ind.get(s, "") for s in only}
    files = D.bhav_files(day)
    if not files:
        raise SystemExit("No NSE bhavcopy up to the run date: nothing to price")
    api = D.Api(cfg["data"], tc, offline)
    div = D.Dividends(D.actions(api, date.today()), list(files)[-1])
    nse, cand = D.bhav_closes(files[div.day]), {}
    for s in ind:                                                # not in today's bhavcopy = suspended or renamed
        if s not in nse or s in cfg["trusts"]:
            continue
        d = div.series(s)
        y = safe_dps(d, div.day) / nse[s] * 100
        if only or (y >= pf["min_yield_pct"] and (years_paid(d, div.day) >= pf["min_years_paid"]
                                                  or may_have_gap(d, div.day, pf["min_years_paid"]))):
            cand[s] = y
    order = sorted(cand, key=cand.get, reverse=True)
    log.info("%d of %d stocks pass the dividend screen, prices of %s", len(order), len(ind), f"{div.day:%d %b %Y}")
    close, suspect = D.prices(api, order, cfg["data"], div)
    etf = D.etf_closes(BENCHMARK, div.day)
    market = nifty_trend(etf)
    nifty_6m = price_change(etf, 182)
    fund, missing = D.fundamentals(api, order, cfg["data"], tc, renewing=not only)
    missing += [s for s in fund if s not in close]
    rows, short = [], 0
    for s, f in fund.items():
        if s in close:
            d, filled = fill_from_accounts(div.series(s), f, div.day, close[s].index[0], pf["min_years_paid"])
            if not only and years_paid(d, div.day) < pf["min_years_paid"]:
                short += 1                                       # the accounts confirm the gap: out, as in the screen
                continue
            if filled:
                log.info("%s: dividend for FY%d taken from the accounts", s, filled)
            rows.append({"symbol": s, **evaluate(close[s], d, f, ind[s], cfg, s in suspect,
                                                 div.without_amount(s), div.announced(s), nifty_6m)})
            if filled:
                rows[-1]["why"] += f" (FY{filled} dividend from the accounts: no ex-date on record)"
    for r in rows:
        r["volume_ratio"], r["delivered_ratio"] = D.activity(api, r["symbol"], div) if r["signal"] in BUY else (NAN, NAN)
    rows.sort(key=lambda r: (ORDER[r["signal"]], -r["priority"] if not math.isnan(r["priority"]) else 0))
    return rows, missing, trust_rows(div, nse, cfg), {"div": div, "nse": nse, "market": market, "universe": len(ind), "candidates": len(order) - short, "calls": api.calls}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True)
    ap.add_argument("--fundamentals-config", required=True)
    ap.add_argument("--date", default=date.today().isoformat())
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--explain", metavar="SYMBOL")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with open(a.config, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    with open(a.fundamentals_config, encoding="utf-8") as fh:
        tc = yaml.safe_load(fh)
    minutes = cfg["data"]["max_minutes"]
    D.set_deadline(minutes)
    # Downloads stop at max_minutes and what is there gets scored. If something still hangs, give up: the trade plan waits.
    stop = threading.Timer((minutes + 3) * 60, lambda: (log.error("still running after the time cap: stopped"), os._exit(3)))
    stop.daemon = True
    stop.start()

    if a.explain:
        rows, missing, _, _ = run(cfg, tc, a.date, a.offline, [a.explain.upper()])
        for k, v in (rows[0] if rows else {"no data for": missing}).items():
            print(f"{k:26} {round(v, 2) if isinstance(v, float) else v}")
        return 0
    rows, missing, trusts, stats = run(cfg, tc, a.date, a.offline)
    if not rows:
        log.error("Nothing scored: no Tapetide data")
        return 1
    set_shortlist(rows, cfg)
    basket, folder = pick_basket(rows, cfg), D.MARKET / a.date
    state_file = D.MARKET / "dividend" / "state.json"
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    plans = update_plans(rows, state.get("plans", {}), stats["div"], cfg)
    write_report(rows, basket, trusts, missing, stats, cfg, folder)
    due, changes, state = message_due(rows, state, a.date, date.today())
    text = telegram_text(rows, basket, trusts, missing, cfg, changes, stats["market"])
    (folder / "dividend_telegram.txt").write_text(text, encoding="utf-8")
    state_file.parent.mkdir(parents=True, exist_ok=True)
    if (date.today() - date.fromisoformat(a.date)).days <= 7:        # an old date rerun by hand must not replace today's list
        state["plans"] = plans
        state["tracked"] = sorted(set(state.get("tracked", [])) | {r["symbol"] for r in rows if r["signal"] in BUY})
        out = for_tradelog(rows, basket, trusts, missing, state["tracked"], stats["div"], stats["nse"], cfg, due, text, stats["market"])
        tmp = state_file.with_name("recommendation.tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":"), allow_nan=False), encoding="utf-8")
        tmp.replace(state_file.with_name("recommendation.json"))     # tradelog may read at any moment: never half a file
    state_file.write_text(json.dumps(state, indent=1), encoding="utf-8")
    n = pd.Series([r["signal"] for r in rows]).value_counts()
    log.info("%s | Tapetide calls %d | not scored %d | message %s | %s", ", ".join(f"{k} {v}" for k, v in n.items()),
             stats["calls"], len(missing), "due" if due else "not due", folder / "dividend_picks.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
