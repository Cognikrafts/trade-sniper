"""
Macro event calendar from official sources: US FOMC statements, RBI MPC decisions and minutes, Union Budgets.

Usage (from the cpr_markov_rl_pipeline folder):
    python steps/macro_events.py                 # all three (config/macro_events.yaml)
    python steps/macro_events.py --only fomc     # fomc | rbi | budget

Outputs (root = data/market_context/macro_events):
    raw/...                    pages and speech files as downloaded (kept; past ones are not fetched again)
    fomc.csv / rbi.csv / budget.csv   one source each
    macro_events.csv           all of them: date, event, country, title, time_local, tz, time_ist, status
                               (held | scheduled), first_india_session, source_url
first_india_session = the first NSE session that could trade on it: the same day if the event is out before the
15:30 IST close of a session day (RBI decisions, Budgets in market hours), else the next session (FOMC statements
come out at night in India). When a time is not published (RBI, Budget) the event is taken as during that day's
session (a US one, the next session). Scheduled FOMC meetings ahead have no statement yet: their date is the
meeting's last day. Sessions: the bhavcopy dates and NIFTY 50 history, then weekdays (NSE holidays ahead unknown).
"""
import argparse
import html
import io
import logging
import random
import re
import sys
import time
import zipfile
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from global_index_history import india_sessions  # noqa: E402

log = logging.getLogger("macro_events")
HERE = Path(__file__).resolve().parents[1]
MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
MON_ABBR = {m[:3]: i + 1 for i, m in enumerate(MONTHS.split("|"))}


def text(b: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", b))).strip()


class Fetcher:
    def __init__(self, cfg, root):
        self.cfg, self.raw = cfg, root / "raw"
        self.s = requests.Session()
        self.s.headers["User-Agent"] = cfg["user_agent"]
        self.n = 0

    def get(self, url, cache=None, refresh=False, binary=False, **kw):
        f = self.raw / cache if cache else None
        if f and f.exists() and not refresh:
            return f.read_bytes() if binary else f.read_text(encoding="utf-8")
        if self.n:
            time.sleep(random.uniform(*self.cfg["gap_s"]))
        self.n += 1
        r = self.s.post(url, timeout=60, **kw) if "data" in kw else self.s.get(url, timeout=60, **kw)
        r.raise_for_status()
        if f:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(r.content)
        return r.content if binary else r.text


# ---------------------------------------------------------------- FOMC
def fomc(cfg, fx: Fetcher, first_year: int, today: date) -> pd.DataFrame:
    c = cfg["fomc"]
    cal = fx.get(c["calendar"], "fomc/fomccalendars.htm", refresh=True)
    cal_years = {int(y) for y in re.findall(r"<h4><a id=\"\d+\">(\d{4}) FOMC Meetings", cal)}
    pages = {"calendar": cal}
    for y in range(first_year, min(cal_years)):
        pages[y] = fx.get(c["historical"].format(year=y), f"fomc/fomchistorical{y}.htm")
    ymds = sorted({d for h in pages.values() for d in re.findall(r"pressreleases/monetary(\d{8})a\.htm", h)
                   if int(d[:4]) >= first_year})
    rows = []
    for ymd in ymds:
        url = c["statement"].format(ymd=ymd)
        t = text(fx.get(url, f"fomc/statements/monetary{ymd}a.htm"))
        m = re.search(r"(" + MONTHS + r") \d{1,2}, \d{4} (.{5,90}?) For release at (\d{1,2}):(\d{2}) ([ap])\.m\. (E[SD]T)", t)
        if not m:
            log.warning("FOMC %s: no title / release time found", ymd)
            continue
        title = m.group(2).strip()
        if "FOMC statement" not in title:
            continue                                  # other monetary releases (facilities, longer-run goals)
        hh = int(m.group(3)) % 12 + (12 if m.group(5) == "p" else 0)
        rows.append({"date": f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}", "event": "fomc_statement", "country": "US",
                     "title": title, "time_local": f"{hh:02d}:{m.group(4)}", "tz": c["tz"], "status": "held",
                     "source_url": url})
    # meetings ahead, from the calendar (no statement yet): the date is the meeting's last day
    done = {r["date"] for r in rows}
    for yb in re.finditer(r'<h4><a id="\d+">(\d{4}) FOMC Meetings</a></h4>(.*?)(?=<h4><a id=|\Z)', cal, re.S):
        yr = int(yb.group(1))
        for mon, days in re.findall(r'fomc-meeting__month[^>]*><strong>([^<]+)</strong>.*?fomc-meeting__date[^>]*>([^<]+)<',
                                    yb.group(2), re.S):
            if "notation" in days or "cancel" in days.lower():
                continue
            last_mon = mon.split("/")[-1][:3]
            d = re.findall(r"\d{1,2}", days)
            if last_mon not in MON_ABBR or not d:
                continue
            day = date(yr, MON_ABBR[last_mon], int(d[-1]))
            if day.isoformat() in done or day < today:
                continue
            rows.append({"date": day.isoformat(), "event": "fomc_statement", "country": "US",
                         "title": f"FOMC meeting {mon} {days.strip()}" + (" (with projections)" if "*" in days else ""),
                         "time_local": "", "tz": c["tz"], "status": "scheduled", "source_url": c["calendar"]})
    df = pd.DataFrame(rows).sort_values("date")
    log.info("FOMC: %d statements held, %d scheduled ahead", (df["status"] == "held").sum(),
             (df["status"] == "scheduled").sum())
    return df


# ---------------------------------------------------------------- RBI
def rbi(cfg, fx: Fetcher, first_year: int, today: date) -> pd.DataFrame:
    c = cfg["rbi"]
    page = fx.get(c["page"], "rbi/Annualpolicy.htm", refresh=True)
    form = {k: html.unescape(v) for k, v in re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', page)}
    fy_now = today.year + (1 if today.month >= 4 else 0)
    rows = []
    for fy in range(first_year, fy_now + 1):
        h = fx.get(c["page"], f"rbi/fy{fy}.htm", refresh=fy >= fy_now - 1, data={**form, "hdnYear": str(fy)})
        cur = None
        # walk date headings and items in page order
        for m in re.finditer(r'class="tableheader"><b>([^<]+)</b>|(Resolution of the Monetary Policy Committee'
                             r'|Minutes of the Monetary Policy Committee Meeting)', h):
            if m.group(1):
                try:
                    cur = datetime.strptime(m.group(1).strip(), "%b %d, %Y").date()
                except ValueError:
                    pass                                  # a section title, not a date
                continue
            if cur is None:
                continue
            ev = "rbi_mpc_decision" if m.group(2).startswith("Resolution") else "rbi_mpc_minutes"
            rows.append({"date": cur.isoformat(), "event": ev, "country": "IN", "title": m.group(2),
                         "time_local": "", "tz": c["tz"], "status": "held",
                         "source_url": f"{c['page']} (year {fy - 1}-{fy})"})
    df = pd.DataFrame(rows).drop_duplicates(["date", "event"]).sort_values("date")
    log.info("RBI: %d MPC decisions, %d minutes", (df["event"] == "rbi_mpc_decision").sum(),
             (df["event"] == "rbi_mpc_minutes").sum())
    return df


# ---------------------------------------------------------------- Budget
def docx_text(b: bytes) -> str:
    x = zipfile.ZipFile(io.BytesIO(b)).read("word/document.xml").decode("utf-8", "replace")
    paras = re.findall(r"<w:p[ >].*?</w:p>", x, re.S)
    return "\n".join("".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", p)) for p in paras)


def budget(cfg, fx: Fetcher, first_year: int, today: date) -> pd.DataFrame:
    c = cfg["budget"]
    arch = fx.get(c["archive"], "budget/previous_union_budget.htm", refresh=True)
    folders = sorted(set(re.findall(r'indiabudget\.gov\.in/(budget(20\d\d)-(?:20)?\d\d(?:\(I\))?)/', arch)))
    items = [(f, int(y)) for f, y in folders if int(y) >= first_year]
    items.append(("", today.year if today.month >= 2 else today.year - 1))     # the current budget, on the home page
    rows, date_re = [], re.compile(r"(" + MONTHS + r")\s*(\d{1,2})\s*,\s*(20\d\d)|(\d{1,2})(?:st|nd|rd|th)?\s+(" + MONTHS + r"),?\s+(20\d\d)")
    for folder, y in items:
        base = c["home"] + (folder + "/" if folder else "")
        fy = f"{y}-{str(y + 1)[2:]}"
        got = None
        for p in c["speech_docx"]:
            url = base + p.format(fy=fy)
            try:
                b = fx.get(url, f"budget/{folder or 'current'}/{Path(p).name}", binary=True)
                if b[:2] == b"PK":
                    got = (url, docx_text(b))
                    break
            except requests.HTTPError:
                continue
        if not got:
            log.warning("Budget %s: no speech file found", folder or "current")
            continue
        url, t = got
        # the date follows "Minister of Finance" on the title page (after the contents page in some years)
        k = t.find("Minister of Finance")
        head = re.sub(r"(\d)\s+(?=\d)", r"\1", t[max(0, k - 300):k + 300] if k >= 0 else t[:600])  # '202 5' -> '2025'
        head = head.split("Budget", 1)[-1] if "Budget" in head[:300] else head
        head = "Budget" + head if not head.startswith(("Budget", "Interim")) and "Budget" in t[max(0, k - 300):k] else head
        m = date_re.search(head)
        if not m:
            log.warning("Budget %s: no date on the speech's first page: %r", folder, head[:160])
            continue
        mon, d, yr = (m.group(1), m.group(2), m.group(3)) if m.group(1) else (m.group(5), m.group(4), m.group(6))
        day = date(int(yr), MON_ABBR[mon[:3]], int(d))
        interim = "(I)" in folder or "Interim" in head[:200]
        title = ("Interim " if interim else "") + f"Union Budget {y}-{str(y + 1)[2:]}"
        rows.append({"date": day.isoformat(), "event": "union_budget_interim" if interim else "union_budget",
                     "country": "IN", "title": title, "time_local": "", "tz": "Asia/Kolkata", "status": "held",
                     "source_url": url})
    df = pd.DataFrame(rows).drop_duplicates("date").sort_values("date")
    log.info("Budget: %d speeches dated (%s)", len(df), ", ".join(df["date"]))
    return df


# ---------------------------------------------------------------- merge
def add_timing(df: pd.DataFrame, cfg, today: date) -> pd.DataFrame:
    # NSE session opens (IST) from the NIFTY 50 history; past it, weekdays (NSE holidays ahead are not known here)
    opens = india_sessions(cfg, max(today, date.fromisoformat(df["date"].max())))
    bdir = HERE / cfg.get("bhavcopy_dir", "")
    if cfg.get("bhavcopy_dir") and bdir.exists():               # bhavcopy dates reach further back than NIFTY 50
        bd = pd.to_datetime([f.stem[-8:] for f in bdir.glob("BhavCopy_NSE_CM_*.csv")], format="%Y%m%d")
        oh0, om0 = (int(x) for x in cfg["india_open"].split(":"))
        extra = (bd[bd < opens[0].tz_localize(None).normalize()] + pd.Timedelta(hours=oh0, minutes=om0)).tz_localize(
            opens.tz)
        opens = extra.append(opens).sort_values()
    oh, om = (int(x) for x in cfg["india_open"].split(":"))
    ch, cm = (int(x) for x in cfg["india_close"].split(":"))
    sess_days = pd.DatetimeIndex(opens.normalize().tz_localize(None))
    t_ist, first = [], []
    for _, r in df.iterrows():
        d = pd.Timestamp(r["date"])
        if r["time_local"]:
            hh, mm = (int(x) for x in r["time_local"].split(":"))
            ts = (d + pd.Timedelta(hours=hh, minutes=mm)).tz_localize(r["tz"]).tz_convert("Asia/Kolkata")
            t_ist.append(ts.strftime("%Y-%m-%d %H:%M"))
            close = ts.normalize() + pd.Timedelta(hours=ch, minutes=cm)
            day = ts.tz_localize(None).normalize()
            i = sess_days.searchsorted(day if ts < close else day + pd.Timedelta(days=1))
        else:
            t_ist.append("")
            # time not published: an Indian event is taken as during that day's session; a US one comes out in
            # US daytime, which is after the NSE close, so the next session
            i = sess_days.searchsorted(d + pd.Timedelta(days=1) if r["tz"].startswith("America") else d)
        first.append(sess_days[i].strftime("%Y-%m-%d") if i < len(sess_days) else "")
    df = df.copy()
    df["time_ist"], df["first_india_session"] = t_ist, first
    return df


def run(cfg, args):
    root = (HERE / cfg["root"]).resolve()
    (root / "raw").mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    for h in (logging.FileHandler(root / "macro_events.log", encoding="utf-8"), logging.StreamHandler()):
        h.setFormatter(fmt)
        log.addHandler(h)
    today, fx = date.today(), Fetcher(cfg, root)
    srcs = {"fomc": fomc, "rbi": rbi, "budget": budget}
    for k in (args.only or list(srcs)):
        try:
            srcs[k](cfg, fx, int(cfg["first_year"]), today).to_csv(root / f"{k}.csv", index=False)
        except Exception as e:                                  # keep the other sources' files
            log.error("%s failed: %s", k, e)
    parts = [pd.read_csv(root / f"{k}.csv", dtype=str, keep_default_na=False) for k in srcs if (root / f"{k}.csv").exists()]
    allev = add_timing(pd.concat(parts, ignore_index=True), cfg, today).sort_values(["date", "event"])
    cols = ["date", "event", "country", "title", "time_local", "tz", "time_ist", "status", "first_india_session",
            "source_url"]
    allev[cols].to_csv(root / "macro_events.csv", index=False)
    log.info("macro_events.csv: %d events %s .. %s: %s", len(allev), allev["date"].min(), allev["date"].max(),
             allev["event"].value_counts().to_dict())


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Macro event calendar (FOMC, RBI MPC, Union Budget) from official sources")
    ap.add_argument("--config", default=str(HERE / "config" / "macro_events.yaml"))
    ap.add_argument("--only", nargs="+", choices=["fomc", "rbi", "budget"])
    a = ap.parse_args()
    run(yaml.safe_load(open(a.config, encoding="utf-8")), a)
