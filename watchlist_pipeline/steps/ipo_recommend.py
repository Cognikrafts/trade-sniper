"""Recommend open and upcoming IPOs from grey market premium (GMP) and institutional (QIB) demand.

Usage (run from the folder that contains market_data/):
    python ipo_recommend.py

Output in market_data/ipo/:
    <today>/ipo_recommendation.md   the report
    recommendation.json             the same, for tradelog's last-day Telegram message
    listings.json                   listing price and first-day close, for tradelog's IPO tab
    the rest                        state kept between runs; snapshots.csv = what was known at each run

It always works on today's open IPOs, not on the pipeline's run date.

Exit code: 0 = fresh data, 2 = a source was unavailable (older or no data was used), 1 = nothing at all to report.
This is a rule-based screen of unofficial data, not investment advice.
"""
import argparse
import csv
import io
import json
import os
import re
import statistics
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import ipo_sources as src

IST = ZoneInfo("Asia/Kolkata")
ROOT = Path("market_data") / "ipo"

REFETCH_AFTER = timedelta(minutes=30)   # a rerun within this time reuses the saved data
BLOCK_COOLDOWN = timedelta(hours=6)     # after a bot check, leave the site alone for this long
HISTORY_AFTER = timedelta(days=7)       # reload past listings weekly
LISTINGS_DAYS = 45                 # how long a listing result is looked for
GMP_MAX_AGE = timedelta(hours=36)       # older GMP is not acted on
CUTOFF_HOUR = 17                        # applications close at 5 pm on the last day

QIB_FINAL_HOUR = 14                     # QIBs bid late: before this on the last day a low QIB figure means nothing
DETAILS_PER_RUN = 8                     # company pages loaded per run

APPLY_PCT, CONSIDER_PCT = 20, 10        # GMP % needed; the same bands as 4+ and 3 fires
QIB_STRONG = {"IPO": 20, "SME": 100}    # from 343 listings of 2026, see README
QIB_MODERATE = {"IPO": 5}               # SME: nothing below 100x told winners from losers
ORDER = {"APPLY": 0, "CONSIDER": 1, "WAIT": 2, "SKIP": 3}


# ---------------------------------------------------------------- decision

def fires_for(pct):
    """InvestorGain's rating is GMP % in bands."""
    if pct <= 0:
        return 0
    return next((f for limit, f in ((5, 1), (10, 2), (20, 3), (30, 4)) if pct < limit), 5)


def is_actionable(ipo, now):
    if not ipo["close"] or ipo.get("status", "U")[:1] == "L":
        return False
    today = now.date().isoformat()
    return ipo["close"] > today or (ipo["close"] == today and now.hour < CUTOFF_HOUR)


def gmp_band(fires):
    return None if fires is None else "strong" if fires >= 4 else "moderate" if fires == 3 else "weak"


def qib_band(qib, kind):
    if qib is None:
        return "weak"           # an SME issue without a QIB portion; these did worst of all
    if qib >= QIB_STRONG.get(kind, 20):
        return "strong"
    return "moderate" if qib >= QIB_MODERATE.get(kind, float("inf")) else "weak"


def decide(gmp, qib, kind):
    """gmp / qib: 'strong', 'moderate', 'weak', or None when not known yet."""
    if gmp is None:
        return {"strong": "APPLY", "moderate": "CONSIDER", "weak": "SKIP", None: "WAIT"}[qib]
    if gmp == "strong":         # SME issues with strong GMP did well at any QIB level; mainboard always had strong QIB
        return "CONSIDER" if kind != "SME" and qib in ("weak", "moderate") else "APPLY"
    if gmp == "moderate":
        return "APPLY" if qib == "strong" else "CONSIDER"
    return "SKIP"               # good QIB with low GMP still listed only about 3% up


def judge(ipo, now):
    """Adds verdict, signals and notes to one IPO."""
    pct, notes = ipo.get("gmp_pct"), []
    kind, today = ipo.get("type"), now.date().isoformat()
    fires = fires_for(pct) if pct is not None else ipo.get("rating")
    updated = ipo.get("updated")
    age = now - datetime.fromisoformat(updated) if updated else None

    gmp = gmp_band(fires)
    if fires is None:
        notes.append("no GMP available")
    elif age is None or age > GMP_MAX_AGE:
        gmp = None
        notes.append("GMP has no update time" if age is None else f"GMP is {age.total_seconds() / 3600:.0f} h old")

    # Subscription only rises, so a strong QIB counts at once; a low one counts only near the end.
    band = qib_band(ipo.get("qib"), kind)
    final = ipo["close"] == today and now.hour >= QIB_FINAL_HOUR and ipo.get("total_sub") is not None
    qib = band if band == "strong" or final else None
    verdict = decide(gmp, qib, kind)

    if pct is None and fires is not None:
        notes.append("GMP % not published, using the rating")
    if pct is not None and ipo.get("rating") is not None and abs(fires - ipo["rating"]) > 1:
        notes.append(f"GMP % and rating disagree ({ipo['rating']} fires)")
    if ipo.get("gmp_rs") is not None and (ipo.get("max_gmp_rs") or 0) > 0 and ipo["gmp_rs"] < 0.6 * ipo["max_gmp_rs"]:
        notes.append(f"cooling: GMP ₹{ipo['gmp_rs']:g}, peak ₹{ipo['max_gmp_rs']:g}")
    if verdict != "SKIP":
        if kind == "SME":
            notes.append("SME: minimum application is normally 2 lots")
        if qib is None:
            notes.append("QIB not final: recheck on the closing day after 2 pm")
    return {**ipo, "fires": fires, "qib_signal": qib, "verdict": verdict, "notes": notes, "quality": quality(ipo)}


def growth(new, old):
    return 100 * (new / old - 1) if new is not None and old and old > 0 else None


def quality(ipo):
    """Fundamentals check: (grade, passed, known). It describes the company and does not change the verdict."""
    d = ipo.get("details") or {}
    profit, prev = d.get("profit"), d.get("profit_prev")
    profit_up = None if profit is None or prev is None else profit > 0 and (prev <= 0 or growth(profit, prev) >= 10)

    def test(value, ok):
        return None if value is None else ok(value)
    checks = [test(d.get("roe"), lambda v: v >= 15), test(d.get("roce"), lambda v: v >= 15),
              test(d.get("debt_equity"), lambda v: 0 <= v <= 1),
              test(growth(d.get("revenue"), d.get("revenue_prev")), lambda v: v >= 10), profit_up]
    known = [c for c in checks if c is not None]
    passed = sum(known)
    if len(known) < 3:
        return None, passed, len(known)
    share = passed / len(known)
    return ("Strong" if share >= 0.8 else "Mixed" if share >= 0.4 else "Weak"), passed, len(known)


def rank(ipos, now):
    judged = [judge(i, now) for i in ipos if is_actionable(i, now)]
    return sorted(judged, key=lambda i: (ORDER[i["verdict"]], -(i.get("gmp_pct") or 0), -(i["fires"] or 0),
                                         -(i.get("qib") or 0), i["name"]))


def _stats(gains):
    return {"n": len(gains), "up": sum(g > 0 for g in gains), "median": statistics.median(gains), "worst": min(gains)}


def evidence(history, subs):
    """How past listings did, per verdict and per final QIB level. Listings without a QIB match are left out."""
    verdicts, qib = {}, {}
    for h in history:
        if h["listing_gain_pct"] is None or h["rating"] is None or not h["listed"]:
            continue
        s = find(h["name"], subs, h["listed"], before=15)
        if s:
            band = qib_band(s["qib"], h["type"])
            verdicts.setdefault(decide(gmp_band(h["rating"]), band, h["type"]), []).append(h["listing_gain_pct"])
            qib.setdefault((h["type"], band), []).append(h["listing_gain_pct"])
    return {k: _stats(v) for k, v in verdicts.items()}, {k: _stats(v) for k, v in qib.items()}


def _key(name):
    words = r"\b(limited|ltd|ipo|the|and|details|sme|nse|bse|india)\b"
    return re.sub(r"[^a-z0-9]", "", re.sub(words, "", name.lower().replace("&", " ")))


def _same_name(a, b):
    x, k = _key(a), _key(b)
    return x == k or (min(len(x), len(k)) > 7 and (x.startswith(k) or k.startswith(x)))


def find(name, rows, day, before=3, after=0):
    """The one row with this company name whose close date is near `day`; None if there is no match or more than one."""
    hits = []
    for r in rows:
        if _same_name(r["name"], name) and day and r["close"] and -after <= (date.fromisoformat(day) - date.fromisoformat(r["close"])).days <= before:
            hits.append(r)
    return hits[0] if len(hits) == 1 else None


def add_missing_from_nse(ipos, nse):
    """An IPO on NSE that InvestorGain does not list is shown without GMP, not dropped."""
    extra = []
    for n in nse:
        if not any(find(n["name"], [i], n["close"], 7, 7) for i in ipos):
            top = re.findall(r"\d+(?:\.\d+)?", n.get("price_band") or "")
            extra.append({"id": None, "name": n["name"], "type": n["type"], "price": float(top[-1]) if top else None,
                          "open": n["open"], "close": n["close"]})
    return ipos + extra


# ---------------------------------------------------------------- storage

def load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def save(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content if isinstance(content, str) else json.dumps(content, indent=1, ensure_ascii=False),
                   encoding="utf-8")
    os.replace(tmp, path)


def append_snapshot(path, ipos, now):
    """Our own record of the signals while the IPO is open, so the rule can later be tested without hindsight."""
    fields = ["taken", "id", "name", "type", "status", "price", "gmp_pct", "rating", "subscription", "close", "listing",
              "qib", "nii", "retail", "total_sub", "verdict"]
    rows = []
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
    rows += [{**i, "taken": now.isoformat(timespec="minutes")} for i in ipos]
    out = io.StringIO()
    w = csv.DictWriter(out, fields, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    save(path, out.getvalue())


def older_than(stamp, limit, now):
    return not stamp or now - datetime.fromisoformat(stamp) > limit


def fetch_site(store, site, urls, now):
    """Fetch pages of one site, leaving it alone for a while after a bot check."""
    state = load(store / "state.json", {})
    until = state.get(site, "")
    if until > now.isoformat():
        raise src.SourceError(f"{site} showed a bot check; not trying again before {until[:16]}")
    try:
        return src.fetch_pages(urls)
    except src.SourceBlocked:
        save(store / "state.json", {**state, site: (now + BLOCK_COOLDOWN).isoformat()})
        raise


def merge_rows(old, new, key):
    """The sites list one calendar year; keep what they drop on 1 January."""
    return list({**{r[key]: r for r in old}, **{r[key]: r for r in new}}.values())


def get_gmp(store, now, live_html=None, history_html=None):
    """Returns (ipos, fetched_at, history, problem). problem is None when the data is fresh."""
    latest = load(store / "latest.json", {"fetched": None, "ipos": []})
    history = load(store / "history.json", {"fetched": None, "rows": []})
    if live_html is None and not older_than(latest["fetched"], REFETCH_AFTER, now):
        return latest["ipos"], latest["fetched"], history["rows"], None

    problem = None
    try:
        if live_html is None:
            urls = [src.LIVE_URL] + ([src.HISTORY_URL] if older_than(history["fetched"], HISTORY_AFTER, now) else [])
            pages = fetch_site(store, "InvestorGain", urls, now)
            live_html, history_html = pages[src.LIVE_URL], pages.get(src.HISTORY_URL)
        latest = {"fetched": now.isoformat(), "ipos": src.parse_live(live_html, now)}
        save(store / "latest.json", latest)
    except src.SourceError as e:
        problem = str(e)
    if history_html:
        try:
            history = {"fetched": now.isoformat(),
                       "rows": merge_rows(history["rows"], src.parse_history(history_html), "id")}
            save(store / "history.json", history)
        except src.LayoutChanged as e:
            print(f"warning: past listings not updated: {e}")
    return latest["ipos"], latest["fetched"], history["rows"], problem


def exchange_day(bhavcopy, name, symbol, day):
    """First-day open and close from the exchange's own file, NSE first. None if there is no single match."""
    for ex in ("NSE", "BSE"):
        path = bhavcopy / ex.lower() / f"BhavCopy_{ex}_CM_{day.replace('-', '')}.csv"
        if not path.exists():
            continue
        with open(path, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        hits = [r for r in rows if symbol and r["TckrSymb"] == symbol] or \
               [r for r in rows if _same_name(r["FinInstrmNm"], name)]
        if len(hits) == 1 and float(hits[0]["OpnPric"] or 0) > 0:
            r = hits[0]
            return {"exchange": ex, "symbol": r["TckrSymb"], "open": float(r["OpnPric"]), "close": float(r["ClsPric"])}
    return None


def update_listings(store, live, history, now):
    """Listing results by InvestorGain id. The site has the price on listing day; the exchange file, which the main
    run downloads the next morning, confirms it and adds the first-day close."""
    today = now.date().isoformat()
    since = (now.date() - timedelta(days=LISTINGS_DAYS)).isoformat()
    rows = load(store / "listings.json", {"rows": {}})["rows"]
    seen = [h for h in history if h["listed"] and h["listed"] >= since]
    seen += [{**i, "listed": i["listing"]} for i in live if i["close"] and i["close"] <= today]
    for s in seen:
        if not s["id"]:
            continue
        row = rows.setdefault(str(s["id"]), {})
        if row.get("exchange"):                      # confirmed by the exchange: done
            continue
        row.update({k: s[k] for k in ("name", "type", "close", "listed", "price", "symbol", "listing_price",
                                      "listing_gain_pct", "day_close") if s.get(k) is not None})
        if row.get("listing_price"):
            row["source"] = "InvestorGain"
    for row in rows.values():
        if row.get("exchange") or not row.get("listed") or not since <= row["listed"] <= today:
            continue
        x = exchange_day(store.parent / "bhavcopy", row["name"], row.get("symbol"), row["listed"])
        if not x:
            continue
        site = row.get("listing_price")
        if site and abs(x["open"] / site - 1) > 0.01:
            row["check"] = f"{x['exchange']} opened at ₹{x['open']:g}, InvestorGain shows ₹{site:g}"
        row.update(exchange=x["exchange"], symbol=x["symbol"], listing_price=x["open"], day_close=x["close"],
                   source=f"{x['exchange']} bhavcopy")
    save(store / "listings.json", {"updated": now.isoformat(timespec="seconds"), "rows": rows})


def get_subscription(store, now):
    """Returns (rows, fresh, problem)."""
    saved = load(store / "subscription.json", {"fetched": None, "rows": []})
    if not older_than(saved["fetched"], REFETCH_AFTER, now):
        return saved["rows"], True, None
    try:
        page = fetch_site(store, "IPOJi", [src.SUBSCRIPTION_URL], now)[src.SUBSCRIPTION_URL]
        saved = {"fetched": now.isoformat(), "rows": merge_rows(saved["rows"], src.parse_subscription(page), "key")}
        save(store / "subscription.json", saved)
        return saved["rows"], True, None
    except src.SourceError as e:
        return saved["rows"], False, f"Subscription by investor type: {e}"


def get_nse(store, now):
    """NSE refuses cloud addresses (HTTP 403), so on the VM this is the list the PC uploaded."""
    try:
        rows = src.fetch_nse_calendar()
        save(store / "nse.json", {"fetched": now.isoformat(), "rows": rows})
        return rows
    except src.SourceError as e:
        print(f"note: {e}; using the saved list")
        return load(store / "nse.json", {"rows": []})["rows"]


def get_details(store, ipos, now):
    """Fundamentals and issue details per IPO name. Each company page is loaded once, and again daily until the
    anchor allotment is published. Returns ({name: details}, problem)."""
    saved = load(store / "details.json", {})

    def due(i):
        d = saved.get(i["name"])
        return not d or (d["anchor_cr"] is None and older_than(d["fetched"], timedelta(hours=20), now))
    todo, problem = [i for i in ipos if due(i)], None
    if todo:
        try:
            issues = src.parse_issues(fetch_site(store, "Chittorgarh", [src.ISSUES_URL], now)[src.ISSUES_URL])
            matched = [(i, find(i["name"], issues, i["close"], 7, 7)) for i in todo]
            matched = [(i, m) for i, m in matched if m][:DETAILS_PER_RUN]
            pages = fetch_site(store, "Chittorgarh", [m["url"] for _, m in matched], now) if matched else {}
            for i, m in matched:
                if m["url"] in pages:
                    try:
                        saved[i["name"]] = {**m, **src.parse_details(pages[m["url"]]), "fetched": now.isoformat()}
                    except src.LayoutChanged as e:
                        problem = f"Fundamentals of {i['name']}: {e}"
            save(store / "details.json", saved)
        except src.SourceError as e:
            problem = f"Fundamentals: {e}"
    return {i["name"]: saved[i["name"]] for i in ipos if i["name"] in saved}, problem


# ---------------------------------------------------------------- report

def _f(v, pattern="{:g}"):
    return pattern.format(v) if v is not None else "–"


def _table(head, align, rows):
    return ["| " + " | ".join(head) + " |", "|" + "|".join("--:" if a == "r" else "---" for a in align) + "|",
            *("| " + " | ".join(r) + " |" for r in rows)]


def _hit_rate(s):
    return [str(s["n"]), f"{100 * s['up'] / s['n']:.0f}%", f"{s['median']:.1f}%", f"{s['worst']:.1f}%"]


def report(ranked, stats, new_names, fetched, problems, now):
    verdict_stats, qib_stats = stats
    best = next((i for i in ranked if i["verdict"] == "APPLY"), None)
    lines = [f"# IPO recommendation, {now:%d %b %Y %H:%M} IST", ""]
    for p in problems:
        lines += [f"> **Some data is missing or old.** {p}.", ""]
    if problems:
        lines += [f"> Last good GMP: {fetched[:16] if fetched else 'none'}.", ""]
    if best:
        why = [f"GMP {best['gmp_pct']:.1f}%"] if best.get("gmp_pct") is not None else []
        why += [f"QIB {best['qib']:g}x"] if best.get("qib") is not None else []
        lines += [f"**Best pick: {best['name']}** ({', '.join([best['type'], *why])}), apply by {best['close']}.", ""]
    else:
        lines += ["**No open or upcoming IPO passes the rule today.**", ""]

    if ranked:
        rows = []
        for n, i in enumerate(ranked, 1):
            grade, passed, known = i["quality"]
            lot = i["price"] * i["lot"] if i.get("price") and i.get("lot") else None
            rows.append([str(n), i["name"] + (" **NEW**" if i["name"] in new_names else ""), i["type"],
                         f"**{i['verdict']}**", _f(i.get("gmp_pct"), "{:.1f}%"), i["qib_signal"] or "not final",
                         f"{grade} ({passed}/{known})" if grade else "–", _f(i.get("price")), _f(lot, "{:,.0f}"),
                         f"{i['open']} → {i['close']}", "; ".join(i["notes"])])
        lines += _table(["#", "IPO", "Type", "Verdict", "GMP", "QIB signal", "Fundamentals", "Price ₹", "One lot ₹",
                         "Open → close", "Notes"], "rlllrllrrll", rows)

        lines += ["", "## Subscription by investor type", ""]
        lines += _table(["IPO", "QIB", "NII", "Retail", "Total"], "lrrrr",
                        [[i["name"], *(_f(i.get(k), "{:g}x") for k in ("qib", "nii", "retail", "total_sub"))] for i in ranked])

        lines += ["", "## Fundamentals (last full year)", ""]
        rows = []
        for i in ranked:
            d = i.get("details") or {}
            rows.append([i["name"], (d.get("year") or "–")[:7], _f(d.get("roe"), "{:.1f}%"), _f(d.get("roce"), "{:.1f}%"),
                         _f(d.get("debt_equity")), _f(growth(d.get("revenue"), d.get("revenue_prev")), "{:+.0f}%"),
                         _f(growth(d.get("profit"), d.get("profit_prev")), "{:+.0f}%"), _f(d.get("profit")),
                         _f(d.get("pe_post"))])
        lines += _table(["IPO", "Year to", "ROE", "ROCE", "Debt/equity", "Revenue growth", "Profit growth", "Profit ₹ Cr",
                         "P/E after issue"], "llrrrrrrr", rows)

        lines += ["", "## Issue details", ""]
        rows = []
        for i in ranked:
            d = i.get("details") or {}
            anchor, size = d.get("anchor_cr"), d.get("issue_cr")
            rows.append([i["name"], _f(size), _f(d.get("ofs_pct"), "{:.0f}%"), _f(anchor),
                         _f(100 * anchor / size if anchor is not None and size else None, "{:.0f}%"),
                         _f(d.get("anchor_mf_pct"), "{:.0f}%"), _f(d.get("promoter_post"), "{:g}%")])
        lines += _table(["IPO", "Issue ₹ Cr", "Sold by existing holders (OFS)", "Anchor ₹ Cr", "Anchor share of issue",
                         "Mutual funds in anchor", "Promoters after issue"], "lrrrrrr", rows)

    if verdict_stats:
        lines += ["", "## How the rule did on past listings", ""]
        head = ["IPOs", "Listed above issue price", "Median gain", "Worst"]
        lines += _table(["Verdict", *head], "lrrrr",
                        [[v, *_hit_rate(verdict_stats[v])] for v in ORDER if v in verdict_stats])
        lines += ["", "Final QIB on its own:", ""]
        label = {("IPO", "strong"): "Mainboard, 20x or more", ("IPO", "moderate"): "Mainboard, 5–20x",
                 ("IPO", "weak"): "Mainboard, under 5x", ("SME", "strong"): "SME, 100x or more",
                 ("SME", "weak"): "SME, under 100x or no QIB portion"}
        lines += _table(["QIB", *head], "lrrrr", [[t, *_hit_rate(qib_stats[k])] for k, t in label.items() if k in qib_stats])
        lines += ["", "Past GMP is from listing morning and past QIB is the final figure, so both know more than you do "
                      "when you apply. Expect weaker results. `snapshots.csv` records what was known at the time."]
    lines += ["", "Fundamentals do not change the verdict, which is about the listing day only. GMP is unofficial and "
                  "unregulated, and can be manipulated, most easily in small SME issues. This is a rule-based screen, "
                  "not investment advice.", ""]
    return "\n".join(lines)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")        # ₹ breaks the default Windows console encoding
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live-html", type=Path, help="use a saved InvestorGain live page instead of fetching")
    ap.add_argument("--history-html", type=Path, help="use a saved performance tracker page")
    ap.add_argument("--data", type=Path, default=ROOT, help="output folder (default: market_data/ipo)")
    a = ap.parse_args(argv)

    now = datetime.now(IST)
    store = a.data
    seen = set(load(store / "seen.json", []))
    read = lambda p: p.read_text(encoding="utf-8") if p else None
    ipos, fetched, history, problem = get_gmp(store, now, read(a.live_html), read(a.history_html))
    problems = [problem] if problem else []
    update_listings(store, ipos, history, now)
    ipos = add_missing_from_nse(ipos, get_nse(store, now))
    if not ipos:
        print(f"error: no IPO data from any source ({problem})")
        return 1

    ipos = [i for i in ipos if is_actionable(i, now)]
    subs, subs_fresh, problem = get_subscription(store, now)
    problems += [problem] if problem else []
    details, problem = get_details(store, ipos, now)
    problems += [problem] if problem else []
    for i in ipos:
        s = find(i["name"], subs, i["close"], 3, 3) if subs_fresh else None      # old running figures are not used
        i.update({"qib": s["qib"], "nii": s["nii"], "retail": s["retail"], "total_sub": s["total"]} if s else {})
        i["details"] = details.get(i["name"])

    ranked = rank(ipos, now)
    if fetched == now.isoformat():
        append_snapshot(store / "snapshots.csv", ranked, now)
    new = {i["name"] for i in ranked} - seen
    save(store / "seen.json", sorted(seen | new))
    past = evidence(history, subs)
    body = report(ranked, past, new, fetched, problems, now)
    out = a.data / now.date().isoformat() / "ipo_recommendation.md"
    save(out, body)
    save(store / "recommendation.json", {"generated": now.isoformat(timespec="seconds"), "gmp_fetched": fetched,
                                         "problems": problems, "ipos": ranked,
                                         "evidence": {"verdict": past[0],
                                                      "qib": {f"{t}|{band}": s for (t, band), s in past[1].items()}}})
    print(body)
    print(f"Saved: {out}")
    return 2 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
