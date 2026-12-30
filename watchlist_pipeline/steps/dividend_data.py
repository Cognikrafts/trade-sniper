"""Data for the dividend step, all from Tapetide plus the NSE bhavcopy files the pipeline already has.

  actions()       every NSE dividend, split and bonus by ex-date, market-wide, 2018 onward. About 60 calls once, 5 a day after.
  prices()        5 years of adjusted closes for the stocks that pass the screen: 1 call each per ttl, then the bhavcopy adds days
  fundamentals()  quote + 4 statements, shared with fundamentals_fetch's cache: a stock either step has bought is free for both

Without a token only saved data is used. Used by dividend_picks.py; runs from the folder holding market_data/.
"""
import json
import logging
import math
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import urllib3.util.connection

PKG = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PKG), str(PKG / "steps")]
import fundamentals_fetch as F  # noqa: E402
from pipeline import settings as S  # noqa: E402

urllib3.util.connection.HAS_IPV6 = False            # on some networks IPv6 hangs: 45 s lost before the first call
MARKET = Path("market_data")
STORE = MARKET / "raw" / "tapetide_dividends"
SECTIONS = ("profit_loss", "balance_sheet", "cash_flow", "ratios")
FIRST_YEAR = 2018                                   # where Tapetide's corporate actions begin
SCALE = ("split", "bonus", "rights", "demerger")    # events after which saved prices are on the wrong scale
log = logging.getLogger("dividend")
_deadline = math.inf


def set_deadline(minutes):
    """After this, nothing new is downloaded: the trade plan is waiting for the pipeline to end."""
    global _deadline
    _deadline = time.monotonic() + minutes * 60


def late():
    return time.monotonic() > _deadline


# ------------------------------------------------------------------ universe, calendar, NSE closes
def universe():
    """{symbol: industry} from the NSE Total Market list (about 750 stocks)."""
    d = pd.read_csv(MARKET / "reference" / "ind_niftytotalmarket_list.csv")
    return dict(zip(d["Symbol"].str.strip(), d["Industry"].str.strip()))


def bhav_files(day):
    """{date: file} of the NSE bhavcopies up to `day`, oldest first."""
    out = {pd.Timestamp(f.stem[-8:]): f for f in sorted((MARKET / "bhavcopy" / "nse").glob("BhavCopy_NSE_CM_*.csv"))}
    return {d: f for d, f in out.items() if d <= pd.Timestamp(day)}


def bhav_closes(f):
    d = pd.read_csv(f, usecols=["TckrSymb", "SctySrs", "ClsPric"])
    d = d[d["SctySrs"].isin(["EQ", "BE", "IV", "RR"])]
    return dict(zip(d["TckrSymb"], d["ClsPric"]))


def day_range(day):
    """{symbol: (low, high)} of one day, for tradelog's practice orders."""
    d = pd.read_csv(bhav_files(day)[pd.Timestamp(day)], usecols=["TckrSymb", "SctySrs", "LwPric", "HghPric"])
    d = d[d["SctySrs"].isin(["EQ", "BE"])]
    return dict(zip(d["TckrSymb"], zip(d["LwPric"], d["HghPric"])))


def is_trading_day(day: date, folder=None):
    """Weekday and not in reference/holidays. A year without a holiday file counts every weekday as trading
    (the careful answer: the smaller call limit applies)."""
    if day.weekday() >= 5:
        return False
    for f in Path(folder or MARKET / "reference" / "holidays").glob(f"*{day.year}*.csv"):
        text = f.read_text(encoding="utf-8-sig")
        if any(day.strftime(p) in text for p in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y", "%d-%B-%Y", "%d/%m/%Y", "%d-%b-%y")):
            return False
    return True


def etf_closes(sym, day, sessions=260):
    """Closes of an ETF from the saved bhavcopies (Tapetide has only a few months of ETF prices). A split inside the
    window would look like a crash, so then nothing is returned."""
    s = pd.Series({d: bhav_closes(f).get(sym) for d, f in list(bhav_files(day).items())[-sessions:]}, dtype=float).dropna()
    return None if (s.pct_change().abs() > 0.3).any() else s


# ------------------------------------------------------------------ Tapetide connection
def load_token(cfg, env="TAPETIDE_TOKEN"):
    for p in cfg.get("token_files", []):
        if not os.environ.get(env):
            os.environ.pop(env, None)              # an empty value must not block the next file
            S.load_dotenv(PKG / p)
    return bool(os.environ.get(env))


def call_budget(cfg, today, left_today, left_month):
    """Calls this run may make: the day-type limit, or what the account has left when that is less."""
    limit = cfg["calls_trading_day"] if is_trading_day(today) else cfg["calls_non_trading_day"]
    return max(0, min([limit] + [int(q) for q in (left_today, left_month) if q is not None]))


class Api:
    """The pipeline's Tapetide client with this run's call limit. get() returns None when nothing more may be fetched."""

    def __init__(self, cfg, tc, offline=False):
        self.client, self.budget = None, 0
        if offline:
            return
        if not load_token(cfg, tc["tapetide"]["token_env"]):
            log.warning("No TAPETIDE_TOKEN: using saved data only")
            return
        self.client = F.Client(tc)
        self.budget = call_budget(cfg, date.today(), *F.read_quota(self.client))
        self.client.calls = 0
        log.info("Tapetide: this run may use up to %d calls", self.budget)

    @property
    def calls(self):
        return self.client.calls if self.client else 0

    def can(self, n=1):
        return self.client is not None and not late() and self.calls + n <= self.budget

    def get(self, path, **params):
        if not self.can():
            return None
        try:
            return self.client.get(path, **params)
        except F.ApiError as e:
            log.warning("%s: %s", path, e)
            return None


# ------------------------------------------------------------------ dividends, splits, bonuses
def _fetch_actions(api, kind, start, end):
    """All pages of one action type, or None when any page is missing (half a list must not be saved)."""
    out, cursor = [], None
    while True:
        p = api.get("/market/corporate-actions", type=kind, limit=500, **{"from": start.isoformat(), "to": end.isoformat()},
                    **({"cursor": cursor} if cursor else {}))
        if p is None or not isinstance(p.get("data"), list):
            return None
        for r in p["data"]:
            if r.get("symbol") and r.get("ex_date"):
                row = {"s": r["symbol"], "ex": r["ex_date"], "k": kind}
                if kind == "dividend":
                    row.update(a=r.get("dividend_per_share_inr"), t=r.get("dividend_type"), subject=r.get("subject"))
                else:
                    row.update(n=r.get("ratio_numerator"), d=r.get("ratio_denominator"))
                out.append(row)
        cursor = (p.get("meta") or {}).get("next_cursor")
        if not (p.get("meta") or {}).get("has_more") or not cursor:
            return out


def actions(api, today):
    """Every saved action, brought up to date. Past years are fetched once; each day re-reads the last 5 weeks (late
    corrections) and the next 60 days (announced ex-dates)."""
    f = STORE / "actions.json"
    st = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"updated": None, "years": {}}
    years, y0 = st["years"], today.year
    new_updated = st["updated"]

    def save():
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"updated": new_updated, "years": years}, separators=(",", ":")), encoding="utf-8")

    want = [(k, y) for y in range(FIRST_YEAR, y0 + 1) for k in ("dividend", "split", "bonus")]
    want += [(k, y0) for k in ("rights", "demerger")]
    ok = True
    for k, y in want:
        if f"{k}|{y}" not in years:
            rows = _fetch_actions(api, k, date(y, 1, 1), date(y, 12, 31))
            if rows is None:
                ok = False
                break
            years[f"{k}|{y}"] = rows
            save()
    if not ok:
        raise SystemExit("Dividend history is not complete yet (no token, call limit or time cap). What was fetched is "
                         "saved and the next run continues.")
    if st["updated"] != today.isoformat() and api.can():
        since = date.fromisoformat(st["updated"]) if st["updated"] else today
        a, b = max(since - timedelta(days=35), today - timedelta(days=300)), today + timedelta(days=60)
        got = {k: _fetch_actions(api, k, a, b) for k in ("dividend",) + SCALE}
        if all(v is not None for v in got.values()):
            for k, rows in got.items():
                for key in [x for x in years if x.startswith(k + "|")]:
                    years[key] = [r for r in years[key] if not a.isoformat() <= r["ex"] <= b.isoformat()]
                for r in rows:
                    key = f"{k}|{r['ex'][:4]}"
                    # a year not opened yet stays absent, so that it is still fetched whole when it starts
                    years.setdefault(key if int(r["ex"][:4]) <= y0 else f"{k}|next", []).append(r)
            new_updated = today.isoformat()
            save()
    if new_updated != today.isoformat():
        log.warning("Corporate actions are as of %s", new_updated or "the first fetch")
    # an announced action moves from "next" into its own year when that year starts: do not count it from both
    return [r for key, rows in years.items() for r in rows if not (key.endswith("|next") and f"{r['k']}|{r['ex'][:4]}" in years)]


def scale_factor(r):
    """What a split or bonus does to the price: 10->2 split 0.2, bonus 1:1 0.5. Dividends before it shrink the same way."""
    n, d = r.get("n"), r.get("d")
    if not n or not d:
        return 1.0
    return d / n if r["k"] == "split" else d / (n + d) if r["k"] == "bonus" else 1.0


class Dividends:
    """Per-stock view of the action list, as known on `day`."""

    def __init__(self, rows, day):
        self.day = pd.Timestamp(day)
        self.by = {}
        for r in rows:
            self.by.setdefault(r["s"], []).append({**r, "ex": pd.Timestamp(r["ex"])})
        self.by = {sym: self._once(rs) for sym, rs in self.by.items()}

    @staticmethod
    def _once(rows):
        """The feed lists some payments twice. Same day, amount and filing text = one payment, unless the text itself
        names the amount twice ("Final Rs 15 / Special Rs 15"). Some copies are placeholders whose text gives no amount
        ("dividend Interim 1"), and some have no type and an ex-date that was revised later (PGHL August 2026): those go
        when a proper record of the same amount is within 15 days."""
        def named(r):
            return sum(float(x) == r["a"] for x in re.findall(r"\d+(?:\.\d+)?", r.get("subject") or "")) if r.get("a") else 0

        out, count = [], {}
        for r in sorted(rows, key=lambda r: (not named(r), not r.get("t"))):         # best records first
            key = (r["ex"], r["k"], r.get("a"), r.get("n"), r.get("d"), r.get("subject"))
            count[key] = count.get(key, 0) + 1
            if count[key] > max(1, named(r)):
                continue
            if r["k"] == "dividend" and r.get("a"):
                gaps = [abs((o["ex"] - r["ex"]).days) for o in out if o["k"] == "dividend" and o["a"] == r["a"] and o.get("t")
                        and (named(o) or not named(r))]
                if any(g <= 15 and (not named(r) or (g > 0 and not r.get("t"))) for g in gaps):
                    continue
            out.append(r)
        return out

    def series(self, sym):
        """Dividends by ex-date up to `day`, restated to the share count of `day`."""
        rows = [r for r in self.by.get(sym, []) if r["ex"] <= self.day]
        sc = [(r["ex"], scale_factor(r)) for r in rows if r["k"] in ("split", "bonus")]
        out = {}
        for r in rows:
            if r["k"] == "dividend" and r["a"]:
                out[r["ex"]] = out.get(r["ex"], 0.0) + r["a"] * math.prod(x for ex, x in sc if ex > r["ex"])
        return pd.Series(out, dtype=float, index=pd.DatetimeIndex(list(out))).sort_index()

    def without_amount(self, sym, years=3):
        since = self.day - pd.Timedelta(days=365 * years)
        return [r["ex"] for r in self.by.get(sym, []) if r["k"] == "dividend" and not r["a"] and since < r["ex"] <= self.day]

    def announced(self, sym):
        """(ex-date, rupees per share or None) of the next dividend already announced, else None."""
        nxt = sorted((r["ex"], r["a"]) for r in self.by.get(sym, []) if r["k"] == "dividend" and r["ex"] > self.day)
        return nxt[0] if nxt else None

    def rescaled_since(self, sym, when):
        return any(r["k"] in SCALE and pd.Timestamp(when) < r["ex"] <= self.day for r in self.by.get(sym, []))

    def since(self, sym, start):
        """[{ex, dividend}|{ex, factor}|{ex, event}] after `start` up to `day`, dividends per share as declared."""
        out = []
        for r in sorted(self.by.get(sym, []), key=lambda r: r["ex"]):
            if pd.Timestamp(start) < r["ex"] <= self.day:
                what = ({"dividend": r["a"]} if r["k"] == "dividend" else {"factor": scale_factor(r)}
                        if r["k"] in ("split", "bonus") else {"event": r["k"]})
                out.append({"ex": f"{r['ex']:%Y-%m-%d}", **what})
        return out

    def subjects(self, sym):
        rows = [r for r in self.by.get(sym, []) if r["k"] == "dividend" and self.day - pd.Timedelta(days=365) < r["ex"] <= self.day]
        return {(r["ex"], r["subject"]): r["a"] for r in rows if r.get("subject")}


# ------------------------------------------------------------------ prices
def prices(api, symbols, cfg, div):
    """({symbol: adjusted daily closes up to div.day}, {symbols whose last step looks like an unadjusted split})."""
    folder, day = STORE / "prices", div.day
    folder.mkdir(parents=True, exist_ok=True)
    out = {}
    for sym in symbols:
        f = folder / f"{sym}.json"
        p = json.loads(f.read_text(encoding="utf-8")) if f.exists() else None
        rescaled = p is not None and div.rescaled_since(sym, p["last"])
        if p is None or rescaled or (day - pd.Timestamp(p["last"])).days > cfg["price_ttl_days"]:
            r = api.get(f"/stocks/{quote(sym, safe='')}/price", days=2000)
            bars = [(b["date"], b["close"]) for b in (r or {}).get("data") or [] if b.get("close") and b["date"] <= f"{day:%Y-%m-%d}"]
            if bars:
                p = {"last": bars[-1][0], "d": [b[0] for b in bars], "c": [b[1] for b in bars]}
                f.write_text(json.dumps(p, separators=(",", ":")), encoding="utf-8")
            elif rescaled:
                p = None                                 # old prices on the wrong scale are worse than none
        if p:
            s = pd.Series(p["c"], index=pd.DatetimeIndex(p["d"]), dtype=float)
            s = s[s.index <= day]
            if len(s):
                out[sym] = s
    if not out:
        return out, set()
    # the days since each copy was saved come from the bhavcopy files the pipeline downloads anyway
    suspect, start = set(), min(s.index[-1] for s in out.values())
    add = {d: bhav_closes(f) for d, f in bhav_files(day).items() if d > start}
    for sym, s in out.items():
        more = pd.Series({d: c[sym] for d, c in add.items() if d > s.index[-1] and sym in c}, dtype=float)
        if len(more):
            both = pd.concat([s.tail(1), more])
            if (both.pct_change().abs() > 0.35).any():
                suspect.add(sym)
            out[sym] = pd.concat([s, more])
    return out, suspect


def activity(api, sym, div):
    """(volume, delivered shares): last 10 sessions / the 120 before them, as in tools/dividend_fall_study.py. For information only."""
    r = api.get(f"/stocks/{quote(sym, safe='')}/price", days=300)
    b = [x for x in (r or {}).get("data") or [] if x.get("volume") and x["date"] <= f"{div.day:%Y-%m-%d}"][-130:]
    if len(b) < 130 or div.rescaled_since(sym, b[0]["date"]):    # a split changes the number of shares
        return float("nan"), float("nan")
    v = pd.Series([x["volume"] for x in b], dtype=float)
    d = v * pd.Series([x.get("delivery_pct") for x in b], dtype=float) / 100
    return tuple(float(s.tail(10).mean() / s.head(120).mean()) for s in (v, d))


# ------------------------------------------------------------------ fundamentals
def renew_today(tc, symbols, names, trading_days):
    """The stocks whose accounts are renewed in today's run: the oldest 1/trading_days of those saved. A second run on the same day
    keeps to the first one's choice, so it buys nothing twice."""
    f, today = STORE / "renewed.json", date.today().isoformat()
    st = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    if st.get("day") == today:
        return set()
    saved = {}
    for s in symbols:
        files = [F.cache_file(tc, s, n) for n in names]
        if all(files):                                           # a stock with a gap is bought anyway
            saved[s] = min(x.stat().st_mtime for x in files)
    chosen = sorted(saved, key=saved.get)[:math.ceil(len(symbols) / trading_days)]
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"day": today, "symbols": chosen}), encoding="utf-8")
    return set(chosen)


def fundamentals(api, symbols, cfg, tc, renewing=True):
    """({symbol: {"quote", "saved", section: table}}, [symbols still missing]).
    renewing=False: a look at single stocks, which must not use up the day's renewal. tc = the fundamentals step's config. Works through `symbols` in order and buys only what the cache lacks, so put the best candidates first."""
    forever = 36500                                              # age never expires a copy here: renew_today() decides
    tc["output"].update(raw_dir=str(MARKET / "raw" / "tapetide"), cache_ttl_days={"quote": forever, "statements": forever})
    out, missing = {}, []
    names = ("quote",) + tuple(f"fin_{s}" for s in SECTIONS)
    renew = renew_today(tc, symbols, names, cfg["accounts_refresh_trading_days"]) if renewing and api.can(len(names)) else set()
    if renew:
        log.info("Company accounts renewed today: %s", ", ".join(sorted(renew)))
    for i, sym in enumerate(symbols, 1):
        got = {}
        # a stock is bought whole or not at all: half a stock cannot be scored
        buy = api.can(len(names))
        for name in names:
            sect = name.removeprefix("fin_")
            valid = F.valid_quote if name == "quote" else (lambda p, s=sect: F.table_for(p, s) is not None)
            f = F.cache_file(tc, sym, name)
            payload = None
            if buy and (sym in renew or not F.is_fresh(tc, f, name)):
                sq = quote(sym, safe="")
                path, kw = (f"/stocks/{sq}/quote", {}) if name == "quote" else \
                    (f"/stocks/{sq}/financials", {"section": sect})
                try:
                    payload = F.cached_get(api.client, tc, sym in renew, sym, name, path, valid, **kw)
                    f = F.cache_file(tc, sym, name)
                except F.ApiError as e:
                    log.warning("%s %s: %s", sym, name, e)
            if payload is None and f is not None:          # an older copy beats nothing; its date is reported
                payload = json.loads(f.read_text(encoding="utf-8"))
            if payload is not None and valid(payload):
                got[sect] = payload["data"] if name == "quote" else F.table_for(payload, sect)
                if name == "fin_profit_loss":
                    got["saved"] = datetime.fromtimestamp(f.stat().st_mtime).date().isoformat()
        if {"quote", *SECTIONS} <= got.keys():
            out[sym] = got
        else:
            missing.append(sym)
        if api.client and i % 25 == 0:
            log.info("fundamentals %d/%d, %d calls used", i, len(symbols), api.calls)
    return out, missing
