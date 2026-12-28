"""
Point-in-time NIFTY 500 (and NIFTY Microcap 250) members since 2016, with each stock's industry at the time, so a
backtest on a past day uses the stocks that were in the index that day (no survivorship bias, DR-04 / 8.6).

How:
  1. fetch   the NSE Indices announcement list (niftyindices.com/media), every equity announcement PDF since `start`
             (raw/press/), its text (pdftotext -raw), today's constituent files, and every archived copy of them
             (Wayback Machine, raw/archived/<index>/<yyyymmdd>.csv)
  2. parse   each announcement's sections for the index: excluded / included companies and symbols, effective date
             -> changes_<index>.csv
  3. rebuild members backwards from today's list, undoing each change at its effective date; at every archived copy
             the rebuilt list is compared with NSE's file, reported, and the archived list is taken as the truth from
             there back (so a missed announcement cannot spread beyond one anchor interval)
  4. industry from the closest archived copy (or today's list) for each stock and period

Usage (from the cpr_markov_rl_pipeline folder):
    python steps/nifty_universe.py                 # fetch + build (config/universe.yaml)
    python steps/nifty_universe.py --build-only    # parse and rebuild from files already downloaded
    python steps/nifty_universe.py --only nifty500

Outputs (root = data/market_context/universe):
    announcements.csv                 id, date, title, url, file, text_chars (0 = scanned image, not readable)
    changes_<index>.csv               effective_date, action (in | out), symbol, company, announcement, announced
    members_<index>.csv               symbol (today's symbol; symbol_map.csv gives the older ones), from_date, to_date
                                      (inclusive, blank = still in), sector (today's NSE labels), industry (label in
                                      the list it came from), industry_from_list, isin, company
    industry_map_<index>.csv          old industry label -> today's sector, with how many stocks back it
    anchors_<index>.csv               each archived copy: date, size, rebuilt vs NSE (missing, extra), from where
    unresolved_<index>.csv            announced names that could not be matched to a symbol
    In Python:  members_on(df, "2019-06-28") -> set of symbols
"""
import argparse
import json
import logging
import random
import re
import subprocess
import sys
import time
from datetime import date, datetime
from io import StringIO
from pathlib import Path

import pandas as pd
import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import net  # noqa: E402,F401

log = logging.getLogger("nifty_universe")
HERE = Path(__file__).resolve().parents[1]
MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"


def members_on(members: pd.DataFrame, day) -> set:
    d = pd.Timestamp(day).strftime("%Y-%m-%d")
    to = members["to_date"].fillna("9999-12-31").replace("", "9999-12-31")
    return set(members.loc[(members["from_date"] <= d) & (to >= d), "symbol"])


# ============================================================== fetch
class Net:
    def __init__(self, cfg):
        self.cfg = cfg
        self.s = requests.Session()
        self.s.headers["User-Agent"] = cfg["user_agent"]

    def get(self, url, gap="gap_s", tries=4, **kw):
        for k in range(tries):
            time.sleep(random.uniform(*self.cfg[gap]))
            try:
                r = self.s.get(url, timeout=120, **kw)
                if r.status_code == 429 or r.status_code >= 500:
                    raise requests.HTTPError(f"HTTP {r.status_code}")
                return r
            except requests.RequestException as e:
                wait = 30 * (k + 1)
                log.warning("%s: %s, retry in %ds", url[:100], e, wait)
                time.sleep(wait)
        return None


def list_announcements(cfg, root) -> pd.DataFrame:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(channel="chrome", headless=False)
        pg = b.new_page()
        pg.goto(cfg["media_page"], wait_until="domcontentloaded", timeout=120000)
        time.sleep(10)
        rows = pg.evaluate("""() => [...document.querySelectorAll('a')].filter(a => /Press_Release\\/ind_prs/i.test(a.href))
                                     .map(a => [a.innerText.trim(), a.href])""")
        b.close()
    out = {}
    for title, href in rows:
        m = re.search(r"/(ind_prs(\d{2})(\d{2})(\d{4})(?:_\d+)?)\.pdf", href)
        if m and m.group(1) not in out:
            out[m.group(1)] = {"id": m.group(1), "date": f"{m.group(4)}-{m.group(3)}-{m.group(2)}", "title": title,
                               "url": href}
    df = pd.DataFrame(out.values()).sort_values(["date", "id"])
    log.info("announcement list: %d (%s .. %s)", len(df), df["date"].min(), df["date"].max())
    return df


def pdf_text(cfg, pdf: Path) -> str:
    txt = pdf.with_suffix(".txt")
    if not txt.exists() or txt.stat().st_mtime < pdf.stat().st_mtime:
        subprocess.run([cfg["pdftotext"], "-raw", "-enc", "UTF-8", "-q", str(pdf), str(txt)], check=False)
    return txt.read_text(encoding="utf-8", errors="replace") if txt.exists() else ""


def fetch(cfg, root, net: Net, which, archive=True):
    press = root / "raw" / "press"
    press.mkdir(parents=True, exist_ok=True)
    ann = list_announcements(cfg, root)
    old = root / "announcements.csv"
    if old.exists():                       # keep ids seen before that the page no longer lists
        prev = pd.read_csv(old, dtype=str, keep_default_na=False)
        ann = pd.concat([ann, prev[~prev["id"].isin(ann["id"])][ann.columns]]).sort_values(["date", "id"])
    keep = (ann["date"] >= cfg["start"]) & ~ann["title"].str.contains(cfg["skip_titles"], case=False, regex=True)
    todo = ann[keep]
    log.info("equity announcements since %s: %d", cfg["start"], len(todo))
    chars = {}
    for n, r in enumerate(todo.itertuples(), 1):
        pdf = press / f"{r.id}.pdf"
        if not pdf.exists():
            resp = net.get(cfg["press_url"].format(id=r.id))
            if resp is None or resp.status_code != 200 or resp.content[:4] != b"%PDF":
                log.warning("%s: not downloaded (%s)", r.id, resp.status_code if resp is not None else "error")
                continue
            pdf.write_bytes(resp.content)
        chars[r.id] = len(pdf_text(cfg, pdf).strip())
        if n % 100 == 0:
            log.info("announcements: %d / %d", n, len(todo))
    ann["file"] = ann["id"].map(lambda i: f"raw/press/{i}.pdf" if i in chars else "")
    ann["text_chars"] = ann["id"].map(chars)
    ann.to_csv(old, index=False)
    log.info("announcements read: %d, scanned images (no text): %d", len(chars),
             sum(1 for v in chars.values() if v < 200))

    for key in which:
        ic = cfg["indices"][key]
        adir = root / "raw" / "archived" / key
        adir.mkdir(parents=True, exist_ok=True)
        r = net.get(ic["current"])
        if r is not None and r.status_code == 200 and "Symbol" in r.text[:300]:
            (adir / f"{date.today():%Y%m%d}_current.csv").write_text(r.text, encoding="utf-8")
        seen = {p.read_bytes() for p in adir.glob("*.csv")}
        for u in ic["archived"] if archive else []:
            r = net.get(cfg["wayback_cdx"].format(url=u), gap="wayback_gap_s")
            try:
                snaps = json.loads(r.text)[1:] if r is not None else []
            except ValueError:
                snaps = []
            for ts, _, _ in snaps:
                f = adir / f"{ts[:8]}.csv"
                if f.exists():
                    continue
                g = net.get(cfg["wayback_get"].format(ts=ts, url=u), gap="wayback_gap_s")
                if g is None or g.status_code != 200 or "Symbol" not in g.text[:300]:
                    log.warning("archived %s %s: not usable", key, ts)
                    continue
                if g.content in seen:
                    continue
                seen.add(g.content)
                f.write_bytes(g.content)
                log.info("archived %s: %s (%d rows)", key, ts[:8], g.text.count("\n") - 1)


# ============================================================== parse
def norm_name(s: str) -> str:
    s = s.lower().replace("&", " and ")
    s = re.sub(r"\b(limited|ltd|the|co|company|corporation|corp|india|of|and|pvt|private)\b", " ", s)
    return re.sub(r"[^a-z0-9]", "", s)


class Names:
    """company name -> symbol, from archived / current lists and NSE's name and symbol change files."""

    def __init__(self, cfg, root, lists: dict, known: set):
        self.known = known
        self.by_name = {}
        for d in lists.values():
            for c, s in zip(d["Company Name"], d["Symbol"]):
                self.by_name.setdefault(norm_name(str(c)), str(s).strip())
        sd = HERE / cfg["symbols_dir"]
        if (sd / "namechange.csv").exists():
            nc = pd.read_csv(sd / "namechange.csv", dtype=str).fillna("")
            nc.columns = [c.strip() for c in nc.columns]
            for _, r in nc.iterrows():
                for col in ("OLD NAME OF THE COMPANY", "NEW NAME OF THE COMPANY"):
                    self.by_name.setdefault(norm_name(r[col]), r["SYMBOL"].strip())
        eq = HERE / "../watchlist_pipeline/data/market_data/reference/EQUITY_L.csv"
        if eq.exists():
            e = pd.read_csv(eq, dtype=str)
            e.columns = [c.strip() for c in e.columns]
            for c, s in zip(e["NAME OF COMPANY"], e["SYMBOL"]):
                self.by_name.setdefault(norm_name(c), s.strip())

    def symbol(self, company: str):
        return self.by_name.get(norm_name(company))


SECTION = re.compile(r"^\s*(?:[0-9]+\)|[A-Za-z]\)|[ivx]+\)|[0-9]+\.)?\s*((?:S&P\s+)?(?:CNX|NIFTY|Nifty)[A-Za-z0-9&:%\-\s]*?)\s*(?:Index|index)?\s*:?\s*$")
ROW = re.compile(r"^\s*(\d{1,3})[\.\)]?\s+(.+?)\s+([A-Z][A-Z0-9&\-]{1,19})\s*$")


def effective_dates(text: str):
    """[(position, date)] of each 'effective from <date>' in the text."""
    out = []
    for m in re.finditer(r"effective\s+(?:from|on|w\.?e\.?f\.?)?\s*(?:\w+\s*,\s*)?(" + MONTHS + r")\s+(\d{1,2})\s*,\s*(\d{4})",
                         text, re.I):
        out.append((m.start(), datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%B %d %Y").date()))
    for m in re.finditer(r"w\.?\s*e\.?\s*f\.?\s*(" + MONTHS + r")\s+(\d{1,2})\s*,\s*(\d{4})", text, re.I):
        out.append((m.start(), datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%B %d %Y").date()))
    return sorted(out)


def parse_announcement(text: str, names_re, known: set, names: Names, ann_id: str, ann_date: str):
    """Changes to one index in one announcement: [(effective_date, action, symbol, company)], unresolved rows."""
    lines = text.splitlines()
    eff = effective_dates(text)
    pos, offs = 0, []
    for ln in lines:
        offs.append(pos)
        pos += len(ln) + 1
    changes, unresolved = [], []
    i = 0
    while i < len(lines):
        m = SECTION.match(lines[i])
        if not (m and names_re.fullmatch(re.sub(r"\s+", " ", m.group(1)).strip())):
            i += 1
            continue
        # inside the index's section until the next index heading
        j, action = i + 1, None
        while j < len(lines):
            ln = lines[j]
            s2 = SECTION.match(ln)
            if s2 and not names_re.fullmatch(re.sub(r"\s+", " ", s2.group(1)).strip()) and len(s2.group(1)) > 5:
                break
            r = ROW.match(ln) if action else None       # a company row first: names can hold "Inclusion"
            if not r and re.search(r"\bexclu", ln, re.I):
                action = "out"
            elif not r and re.search(r"\binclu", ln, re.I):
                action = "in"
            elif r:
                company, sym = r.group(2).strip(), r.group(3).strip()
                if sym not in known:
                    alt = names.symbol(company)
                    if alt:
                        sym = alt
                    else:                   # not an EQ symbol seen in the bhavcopies (e.g. a REIT): kept as written
                        unresolved.append({"announcement": ann_id, "company": company, "symbol_text": sym,
                                           "action": action})
                prior = [d for p, d in eff if p <= offs[j]]
                ed = prior[-1] if prior else (eff[0][1] if eff else None)
                changes.append({"effective_date": ed.isoformat() if ed else "", "action": action, "symbol": sym,
                                "company": company, "announcement": ann_id, "announced": ann_date})
            j += 1
        i = j
    return changes, unresolved


# ============================================================== rebuild
def read_list(f: Path) -> pd.DataFrame:
    d = pd.read_csv(f, dtype=str).fillna("")
    d.columns = [c.strip() for c in d.columns]
    d = d.apply(lambda c: c.str.strip())
    return d[d["Symbol"] != ""]


def build_index(cfg, root, key, known: set, sym_map: dict):
    ic = cfg["indices"][key]
    adir = root / "raw" / "archived" / key
    lists = {}
    for f in sorted(adir.glob("*.csv")):
        try:
            lists[f.stem[:8]] = read_list(f)
        except Exception as e:                                    # noqa: BLE001
            log.warning("%s: unreadable (%s)", f.name, e)
    if not lists:
        log.error("%s: no current or archived list", key)
        return
    names = Names(cfg, root, lists, known)
    names_re = re.compile("|".join(re.escape(n) for n in ic["names"]), re.I)
    ann = pd.read_csv(root / "announcements.csv", dtype=str, keep_default_na=False)
    ann = ann[ann["file"] != ""]
    rows, unres = [], []
    for r in ann.itertuples():
        txt = (root / r.file).with_suffix(".txt")
        if not txt.exists():
            continue
        c, u = parse_announcement(txt.read_text(encoding="utf-8", errors="replace"), names_re, known, names,
                                  r.id, r.date)
        rows += c
        unres += u
    ch = pd.DataFrame(rows, columns=["effective_date", "action", "symbol", "company", "announcement", "announced"])
    ch = ch[ch["effective_date"] != ""].drop_duplicates(["effective_date", "action", "symbol"])
    # an announcement repeated or corrected later: keep the last word for (symbol, action, effective date)
    ch = ch.sort_values(["effective_date", "announced"]).drop_duplicates(["effective_date", "action", "symbol"],
                                                                         keep="last")
    ch.to_csv(root / f"changes_{key}.csv", index=False)
    pd.DataFrame(unres).to_csv(root / f"unresolved_{key}.csv", index=False)
    log.info("%s: %d changes parsed (%s .. %s), %d rows unresolved", key, len(ch), ch["effective_date"].min(),
             ch["effective_date"].max(), len(unres))

    def canon(s):           # follow symbol changes, so old and new symbols compare equal
        seen = set()
        while s in sym_map and s not in seen:
            seen.add(s)
            s = sym_map[s]
        return s

    # walk back from the newest list; each change on day E means: before E the stock was (in: out / out: in)
    anchors = sorted(lists)                                # yyyymmdd, the newest is today's file
    cur = {canon(s) for s in lists[anchors[-1]]["Symbol"]}
    t = pd.Timestamp(anchors[-1])
    spans, rep = {}, []
    open_from = {s: None for s in cur}                     # symbol -> to_date of its current (going back) span

    def close(sym, frm):                                   # sym was a member from `frm` up to its open end
        spans.setdefault(sym, []).append((frm, open_from.pop(sym)))

    newest = f"{anchors[-1][:4]}-{anchors[-1][4:6]}-{anchors[-1][6:]}"
    start = str(ic.get("start", cfg["start"]))
    pending = ch[ch["effective_date"] > newest]
    if len(pending):                                   # announced, effective after today's list: not undone
        log.info("%s: %d changes take effect after %s (kept in the changes file, not applied)", key, len(pending), newest)
    events = ch[(ch["effective_date"] <= newest) & (ch["effective_date"] >= start)]
    events = events.assign(sym=events["symbol"].map(canon)).sort_values("effective_date", ascending=False)
    ai = len(anchors) - 2
    for e in list(events.itertuples()) + [None]:
        ed = pd.Timestamp(e.effective_date) if e is not None else pd.Timestamp(start) - pd.Timedelta(days=1)
        # anchors between this change and the previous one: compare, then reset to NSE's list
        while ai >= 0 and pd.Timestamp(anchors[ai]) >= ed:
            a = anchors[ai]
            truth = {canon(s) for s in lists[a]["Symbol"]}
            rep.append({"date": f"{a[:4]}-{a[4:6]}-{a[6:]}", "nse_size": len(truth), "rebuilt_size": len(cur),
                        "missing_in_rebuilt": len(truth - cur), "extra_in_rebuilt": len(cur - truth),
                        "missing": " ".join(sorted(truth - cur)), "extra": " ".join(sorted(cur - truth))})
            day = pd.Timestamp(a)
            for s in cur - truth:                          # not a member on the anchor day: span starts after it
                close(s, (day + pd.Timedelta(days=1)).strftime("%Y-%m-%d"))
            for s in truth - cur:                          # a member on the anchor day
                open_from[s] = day.strftime("%Y-%m-%d")
            cur = set(truth)
            ai -= 1
        if e is None:
            break
        if e.action == "in" and e.sym in cur:
            close(e.sym, ed.strftime("%Y-%m-%d"))
            cur.discard(e.sym)
        elif e.action == "out" and e.sym not in cur:
            cur.add(e.sym)
            open_from[e.sym] = (ed - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    for s in list(cur):
        close(s, start)

    # industry / isin / company from the archived list nearest in time inside each span (lists from before
    # `start` add industries for early leavers but do not take part in the rebuild)
    info = []
    for a in anchors:
        d = lists[a]
        for _, r in d.iterrows():
            info.append({"sym": canon(r["Symbol"]), "a": f"{a[:4]}-{a[4:6]}-{a[6:]}", "industry": r.get("Industry", ""),
                         "isin": r.get("ISIN Code", ""), "company": r.get("Company Name", "")})
    # other indices' lists and today's Total Market list: industries only (a stock moving between indices)
    extra = [f for f in (root / "raw" / "archived").glob("*/*.csv") if f.parent.name != key]
    tm = HERE / cfg.get("industry_extra", "")
    if cfg.get("industry_extra") and tm.exists():
        extra.append(tm)
    for f in extra:
        try:
            d = read_list(f)
        except Exception:                                      # noqa: BLE001
            continue
        a = f.stem[:8] if f.stem[:8].isdigit() else date.fromtimestamp(f.stat().st_mtime).strftime("%Y%m%d")
        for _, r in d.iterrows():
            info.append({"sym": canon(r["Symbol"]), "a": f"{a[:4]}-{a[4:6]}-{a[6:]}",
                         "industry": r.get("Industry", ""), "isin": r.get("ISIN Code", ""),
                         "company": r.get("Company Name", "")})
    info = pd.DataFrame(info)
    out = []
    for sym, sp in spans.items():
        mine = info[info["sym"] == sym]
        for frm, to in sp:
            if to is not None and frm > to:
                continue
            if len(mine):
                mid = pd.Timestamp(frm) + (pd.Timestamp(to or date.today()) - pd.Timestamp(frm)) / 2
                k = (pd.to_datetime(mine["a"]) - mid).abs().idxmin()
                r = mine.loc[k]
                ind, isin, comp, src = r["industry"], r["isin"], r["company"], r["a"]
            else:
                ind, isin, comp, src = "", "", "", ""
            out.append({"symbol": sym, "from_date": frm, "to_date": to or "", "industry": ind,
                        "industry_from_list": src, "isin": isin, "company": comp})
    mem = pd.DataFrame(out).sort_values(["symbol", "from_date"])
    # sector in today's labels: NSE's older lists (to ~2021) use another industry scheme (CONSUMER GOODS, IT, ...).
    # A stock in any list using today's labels takes its label from the newest such list; an old label alone is
    # translated by the commonest today-label among stocks seen under both (industry_map_<index>.csv, for review).
    new_labels = {x for x in info["industry"] if x and not x.isupper()}     # the old scheme is all upper case
    info["new"] = info["industry"].isin(new_labels)
    latest_new = info[info["new"]].sort_values("a").drop_duplicates("sym", keep="last").set_index("sym")["industry"]
    old = info[~info["new"] & (info["industry"] != "")]
    pairs = old.assign(to=old["sym"].map(latest_new)).dropna(subset=["to"])
    imap = (pairs.groupby(["industry", "to"]).size().rename("stocks").reset_index()
            .sort_values(["industry", "stocks"], ascending=[True, False]))
    imap["share"] = (imap["stocks"] / imap.groupby("industry")["stocks"].transform("sum")).round(2)
    imap.to_csv(root / f"industry_map_{key}.csv", index=False)
    best = imap.drop_duplicates("industry").set_index("industry")["to"]
    mem["sector"] = mem["symbol"].map(latest_new)
    miss = mem["sector"].isna()
    mem.loc[miss, "sector"] = mem.loc[miss, "industry"].map(lambda x: x if x in new_labels else best.get(x, ""))
    mem["sector"] = mem["sector"].fillna("")
    mem = mem[["symbol", "from_date", "to_date", "sector", "industry", "industry_from_list", "isin", "company"]]
    mem.to_csv(root / f"members_{key}.csv", index=False)
    rp = pd.DataFrame(rep).sort_values("date")
    rp.to_csv(root / f"anchors_{key}.csv", index=False)
    log.info("%s: %d member spans, %d symbols, %d without a sector; anchors: %s", key, len(mem),
             mem["symbol"].nunique(), (mem["sector"] == "").sum(),
             ", ".join(f"{r.date} -{r.missing_in_rebuilt}/+{r.extra_in_rebuilt}" for r in rp.itertuples()))


def run(cfg, args):
    root = (HERE / cfg["root"]).resolve()
    root.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    for h in (logging.FileHandler(root / "nifty_universe.log", encoding="utf-8"), logging.StreamHandler()):
        h.setFormatter(fmt)
        log.addHandler(h)
    which = args.only or list(cfg["indices"])
    if not args.build_only:
        fetch(cfg, root, Net(cfg), which, archive=not args.no_archive)
    sd = HERE / cfg["symbols_dir"]
    known, sym_map = set(), {}
    if (sd / "listing_history.csv").exists():
        known = set(pd.read_csv(sd / "listing_history.csv", usecols=["symbol"])["symbol"].astype(str))
    if (sd / "symbol_map.csv").exists():
        sm = pd.read_csv(sd / "symbol_map.csv", dtype=str).sort_values("effective_date")
        sym_map = dict(zip(sm["old_symbol"], sm["new_symbol"]))
        known |= set(sm["old_symbol"]) | set(sm["new_symbol"])
    if (sd / "listing_history.csv").exists():
        # renames NSE's symbolchange.csv misses (PHILIPCARB -> PCBL, WABCOINDIA -> ZFCVINDIA), found from ISIN
        # continuity by nse_symbols.py; steps/price_adjust.py uses the same list, so both name a stock alike
        lh = pd.read_csv(sd / "listing_history.csv", dtype=str)
        x = lh[lh["status"].eq("renamed") & lh["new_symbol"].notna() & ~lh["symbol"].isin(sym_map.keys())]
        sym_map.update(zip(x["symbol"], x["new_symbol"]))
        log.info("symbol renames: %d (%d from listing_history)", len(sym_map), len(x))
    for key in which:
        build_index(cfg, root, key, known, sym_map)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Point-in-time NIFTY 500 / Microcap 250 members since 2016")
    ap.add_argument("--config", default=str(HERE / "config" / "universe.yaml"))
    ap.add_argument("--only", nargs="+")
    ap.add_argument("--build-only", action="store_true")
    ap.add_argument("--no-archive", action="store_true", help="skip the Wayback Machine (old copies): daily use")
    a = ap.parse_args()
    run(yaml.safe_load(open(a.config, encoding="utf-8")), a)
