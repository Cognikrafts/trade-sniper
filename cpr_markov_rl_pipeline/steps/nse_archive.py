"""
NSE's daily archive files (nsearchives.nseindia.com) instead of its website.

The website (www.nseindia.com) answers HTTP 403 to cloud machines and needs a browser; the archive needs neither.

    indices     ind_close_all_<day>.csv: open/high/low/close of every index and India VIX, added to the per-index files.
                Compared on 70 days to 24-Dec-2026: identical to the website for all 46 indices
    corporate   PR<day>.zip, the evening bulletin: board meetings (bm) and corporate actions (bc), collected in
                corporate/archive_meetings.csv and archive_actions.csv. They complete the website's copy
                (steps/nse_corporate_history.py) and are never mixed into its files
    members     today's Nifty 500 list against members_nifty500.csv: who left, who joined

What the bulletin misses: a meeting announced after it closes (Friday night, a weekend) is only in the next one. On
the Mondays of Oct-Nov 2026 the website knew 550 Nifty 500 results meetings of the coming days, the bulletins 502.

Usage (steps/daily_update.py calls these):
    python steps/nse_archive.py indices   --days 2026-12-23 2026-12-24
    python steps/nse_archive.py corporate --days 2026-12-24
    python steps/nse_archive.py members
"""
import argparse
import io
import json
import logging
import re
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import net  # noqa: E402,F401

log = logging.getLogger("nse_archive")
HERE = Path(__file__).resolve().parents[1]
MARKET = HERE / "data/market_context"
BASE = "https://nsearchives.nseindia.com/"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0 Safari/537.36"
INDEX_COLS = {"open": "Open Index Value", "high": "High Index Value", "low": "Low Index Value",
              "close": "Closing Index Value", "volume": "Volume", "turnover_cr": "Turnover (Rs. Cr.)"}
MEETING = re.compile(r"^(.*?)\s+(\S+)\s+:\s+(\d{2}-[A-Z]{3}-\d{4})\s+:\s*(.*)$")
MEETINGS, ACTIONS = "archive_meetings.csv", "archive_actions.csv"


def get(session: requests.Session, path: str) -> bytes:
    for k in range(3):
        try:
            r = session.get(BASE + path, timeout=30)
            if r.status_code == 404:
                raise FileNotFoundError(f"{path} is not published")
            r.raise_for_status()
            return r.content
        except requests.RequestException as e:
            if k == 2:
                raise
            log.warning("%s: %s, trying again", path, e)
            time.sleep(3 * (k + 1))


def save(df: pd.DataFrame, f: Path):
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    df.to_csv(tmp, index=False)
    tmp.replace(f)


# =============================================================== indices and VIX
def name_key(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(s).upper())


def read_indices(raw: bytes) -> pd.DataFrame:
    d = pd.read_csv(io.BytesIO(raw), dtype=str)
    d.columns = [c.strip() for c in d.columns]
    out = pd.DataFrame({k: pd.to_numeric(d[c], errors="coerce") for k, c in INDEX_COLS.items()})
    out["date"] = pd.to_datetime(d["Index Date"], dayfirst=True).dt.strftime("%Y-%m-%d")
    return out.assign(key=d["Index Name"].map(name_key))


def add_indices(new: pd.DataFrame, market: Path = MARKET) -> int:
    """Append the rows of `new` to the file of their index; returns how many files grew."""
    n = 0
    for f in sorted([*market.glob("index_history/*/*.csv"), *market.glob("india_vix/*/*.csv")]):
        if f.parent.name == "raw":
            continue
        h = pd.read_csv(f)
        if "index" not in h or h.empty:
            continue
        name = h["index"].iloc[-1]
        x = new[(new["key"] == name_key(name)) & ~new["date"].isin(h["date"]) & new["close"].notna()]
        if len(x):
            x = x.assign(index=name)[[c for c in h.columns if c in (*INDEX_COLS, "date", "index")]]
            for c in x.columns:                              # whole numbers (volume) stay whole numbers
                if h[c].dtype.kind == "i" and x[c].notna().all():
                    x[c] = x[c].round().astype("int64")
            save(pd.concat([h, x], ignore_index=True).sort_values("date"), f)
            n += 1
    return n


def indices(session, days: list[date]):
    with ThreadPoolExecutor(4) as ex:
        raw = list(ex.map(lambda d: get(session, f"content/indices/ind_close_all_{d:%d%m%Y}.csv"), days))
    parts = [read_indices(r) for r in raw]
    for d, p in zip(days, parts):
        if set(p["date"]) != {d.isoformat()}:
            raise ValueError(f"the file for {d} holds {sorted(set(p['date']))}")
    log.info("indices: %d day(s), %d files updated", len(days), add_indices(pd.concat(parts)))


# =============================================================== meetings and corporate actions
def read_bulletin(raw: bytes, day: date) -> tuple[pd.DataFrame, pd.DataFrame]:
    z = zipfile.ZipFile(io.BytesIO(raw))
    part = {n.lower()[:2]: z.read(n).decode("latin1") for n in z.namelist() if n.lower()[:2] in ("bm", "bc")}
    if len(part) != 2:
        raise ValueError(f"PR file of {day}: board meetings or corporate actions missing")
    rows = [(m[2], datetime.strptime(m[3], "%d-%b-%Y").date().isoformat(), m[4]) for line in part["bm"].splitlines()
            if (m := MEETING.match(line.strip()))]
    bm = pd.DataFrame(rows, columns=["symbol", "meeting_date", "purpose"])
    bm = bm[bm["purpose"].str.contains("result", case=False)]
    # the bulletin comes out in the evening: known from 19:00 on
    bm = bm.assign(purpose=bm["purpose"].str[:120], announced=f"{day} 19:00:00", first_seen=day.isoformat())
    bc = pd.read_csv(io.StringIO(part["bc"]), dtype=str)
    bc.columns = [c.strip() for c in bc.columns]
    bc = bc.apply(lambda c: c.str.strip())
    bc = bc[bc["EX_DT"].notna() & bc["PURPOSE"].notna()]
    bc = pd.DataFrame({"symbol": bc["SYMBOL"], "series": bc["SERIES"], "ex_date": bc["EX_DT"],
                       "subject": bc["PURPOSE"].map(site_wording), "first_seen": day.isoformat()})
    return bm, bc


def site_wording(purpose: str) -> str:
    """The bulletin's short forms in the website's words, which steps/price_adjust.py reads."""
    s = re.sub(r"\bRI?GH?TS?(?=\s*\d)", "RIGHTS ", str(purpose), flags=re.I)
    return re.sub(r"@\s*PRM", "@ PREMIUM ", s, flags=re.I)


def corporate(session, days: list[date], folder: Path = MARKET / "corporate"):
    with ThreadPoolExecutor(4) as ex:
        raw = list(ex.map(lambda d: get(session, f"archives/equities/bhavcopy/pr/PR{d:%d%m%y}.zip"), days))
    got = [read_bulletin(r, d) for r, d in zip(raw, days)]
    for i, name, key in ((0, MEETINGS, ["symbol", "meeting_date"]),
                         (1, ACTIONS, ["symbol", "series", "ex_date", "subject"])):
        f = folder / name
        old = [pd.read_csv(f, dtype=str)] if f.exists() else []
        df = pd.concat([*old, *[g[i] for g in got]], ignore_index=True).sort_values("first_seen", kind="stable")
        save(df.drop_duplicates(key), f)
        log.info("%s: %d rows", name, len(df.drop_duplicates(key)))
    st = folder / "archive_state.json"
    last = max([d.isoformat() for d in days] + ([json.loads(st.read_text())["last"]] if st.exists() else []))
    st.write_text(json.dumps({"last": last}), encoding="utf-8")


def site_day(f: Path) -> date | None:
    """The last day whose announcements the website copy holds in full (fetched before 20:00 = the day before)."""
    if not f.exists():
        return None
    made = datetime.fromtimestamp(f.stat().st_mtime, net.IST)
    return made.date() if made.hour >= 20 else made.date() - timedelta(days=1)


def later_actions(folder: Path, site: pd.DataFrame) -> pd.DataFrame:
    """Main-board actions published after the website copy was fetched, in its columns. `site`: that copy's symbol
    and ex_date (datetime). A stock whose ex-date the site already has within 30 days is left to the site."""
    f, day = folder / ACTIONS, site_day(folder / "corporate_actions.csv")
    cols = ["symbol", "series", "ex_date", "subject"]
    if not f.exists():
        return pd.DataFrame(columns=cols)
    a = pd.read_csv(f, dtype=str)
    a = a[a["series"].isin(["EQ", "BE", "BZ"])]
    if day is not None:
        a = a[a["first_seen"] > day.isoformat()]
    a = a.assign(ex_date=pd.to_datetime(a["ex_date"], errors="coerce")).dropna(subset=["ex_date"])
    s = site.assign(site_ex=site["ex_date"])[["symbol", "site_ex"]].drop_duplicates()
    m = a.reset_index().merge(s, on="symbol")
    near = m.loc[(m["ex_date"] - m["site_ex"]).abs() <= pd.Timedelta(days=30), "index"]
    return a[~a.index.isin(near)][cols].reset_index(drop=True)


def results_meetings(folder: Path) -> pd.DataFrame:
    """Every announced results meeting: symbol, meeting_date, announced (when it was known). Website + bulletins."""
    parts = [pd.read_csv(f, dtype=str, usecols=["symbol", "meeting_date", "announced"])
             for f in (folder / "results_meetings.csv", folder / MEETINGS) if f.exists()]
    if not parts:
        raise FileNotFoundError(f"no results meetings in {folder}: run steps/nse_corporate_history.py --build-only")
    m = pd.concat(parts, ignore_index=True)
    m["meeting_date"], m["announced"] = pd.to_datetime(m["meeting_date"]), pd.to_datetime(m["announced"])
    return m.sort_values("announced").drop_duplicates(["symbol", "meeting_date"])


# =============================================================== index members
def sync_members(mem: pd.DataFrame, now: pd.DataFrame, renamed: dict[str, str], today: date) -> pd.DataFrame:
    """Close the stocks that are no longer in NSE's list and add the new ones, from today. A stock that only changed
    its symbol keeps its history under the new one."""
    now = now.rename(columns=str.strip)
    cur = {s.strip(): r for s, r in zip(now["Symbol"], now.to_dict("records")) if not s.strip().startswith("DUMMY")}
    if not 480 <= len(cur) <= 510:
        raise ValueError(f"NSE's Nifty 500 list has {len(cur)} stocks: not used")
    mem = mem.copy()
    inside = mem["to_date"].isna()
    move = {s: renamed[s] for s in set(mem.loc[inside, "symbol"]) - set(cur) if renamed.get(s) in cur}
    mem["symbol"] = mem["symbol"].replace(move)
    have = set(mem.loc[inside, "symbol"])
    out, new = have - set(cur), set(cur) - have
    if len(out) + len(new) > 150:
        raise ValueError(f"{len(out)} out and {len(new)} in at once: not used")
    mem.loc[inside & mem["symbol"].isin(out), "to_date"] = (today - timedelta(days=1)).isoformat()
    sector = mem.dropna(subset=["sector"]).groupby("symbol")["sector"].last()
    add = [{"symbol": s, "from_date": today.isoformat(), "sector": cur[s]["Industry"] or sector.get(s),
            "industry": cur[s]["Industry"], "industry_from_list": today.isoformat(), "isin": cur[s]["ISIN Code"],
            "company": cur[s]["Company Name"]} for s in sorted(new)]
    if move or out or new:
        log.info("members: renamed %s, out %s, in %s", move, sorted(out), sorted(new))
    return pd.concat([mem, pd.DataFrame(add, columns=mem.columns)], ignore_index=True) if add else mem


def members(session, today: date, market: Path = MARKET):
    f = market / "universe/members_nifty500.csv"
    now = pd.read_csv(io.BytesIO(get(session, "content/indices/ind_nifty500list.csv")), dtype=str)
    sm = pd.read_csv(market / "symbols/symbol_map.csv", dtype=str)
    save(sync_members(pd.read_csv(f, dtype=str), now, dict(zip(sm["old_symbol"], sm["final_symbol"])), today), f)
    log.info("members_nifty500.csv checked against NSE's list")


def main() -> int:
    ap = argparse.ArgumentParser(description="Daily data from NSE's archive site")
    ap.add_argument("what", choices=["indices", "corporate", "members"])
    ap.add_argument("--days", nargs="+", type=date.fromisoformat, default=[])
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    s = requests.Session()
    s.headers["User-Agent"] = UA
    if a.what == "members":
        members(s, datetime.now(net.IST).date())
    elif not a.days:
        ap.error("--days is needed")
    else:
        (indices if a.what == "indices" else corporate)(s, a.days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
