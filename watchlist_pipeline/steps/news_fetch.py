"""
Last-month news for the stocks in rank.csv, from NewsAPI.org (free "Developer" plan: 100 requests/day).

Setup:
    pip install requests pandas pyyaml
    set NEWSAPI_KEY=xxxxxxxxxxxxxxxx              (the key goes ONLY in the environment, not in the config)

Usage (run from the folder that contains market_data/):
    python news_fetch.py --discover RELIANCE      # 1) FIRST: one request; shows the query, totalResults and a few articles
    python news_fetch.py --dry-run                # plan only: which symbols, how many requests, no API calls
    python news_fetch.py --limit 5                # 2) small test run
    python news_fetch.py                          # 3) every symbol in rank.csv (best fundamental rank first), up to today's budget
    python news_fetch.py --date 2026-12-04 --max-calls 50

Input   market_data/<date>/rank.csv            (symbol, name; order = fundamental rank order)
Output  market_data/<date>/news_articles.csv   one row per relevant article: symbol, published_at, source, title, url, tags, sentiment
        market_data/<date>/news_summary.csv    one row per symbol: counts, buzz, sentiment, event tags, risk flags, latest headlines
        market_data/raw/newsapi/<SYMBOL>.json  raw responses (cache)

Budget: 1 request per symbol. The free plan allows 100 per day (config: daily_limit - reserve). Symbols beyond the
budget are left for the next run: cached symbols cost nothing, so just rerun tomorrow and it continues where it stopped.
Usage is counted in market_data/raw/newsapi/usage.json (NewsAPI has no usage endpoint).

What the API gives: only articles (title, description, source, author, url, publishedAt, 200 chars of content).
Free-plan limits: articles are 24 hours late, search reaches back ~1 month, and the plan is for development/testing only
(NewsAPI's terms: not for staging/production use). There is no sentiment or any other metric from the API; the sentiment
and event tags here are our own keyword rules (news_config.yaml) - a rough signal, not an analysis of the stories.

Relevance: the query is  "<company name>" AND (shares OR stock OR NSE ...). Each article is then kept only if the cleaned
company name really appears in its title or description. news_total_results shows how many the API found before that filter.
"""
import argparse
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests
import yaml

ROOT = Path("market_data")
RAW = ROOT / "raw" / "newsapi"
log = logging.getLogger("news")


class Fatal(Exception):
    pass


class RateLimited(Exception):
    pass


# =============================================================== helpers
def latest_date():
    ds = sorted(d.name for d in ROOT.iterdir()
                if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name) and (d / "rank.csv").exists())
    return ds[-1] if ds else None


def clean_name(name):
    """'Reliance Industries Limited' -> 'Reliance Industries' (used in the query)."""
    s = re.sub(r"\(.*?\)", " ", str(name))
    s = re.sub(r"\b(limited|ltd\.?|corporation of india|the)\b", " ", s, flags=re.I)
    s = s.replace('"', " ")
    return re.sub(r"\s+", " ", s).strip(" .,-")


def norm_text(s):
    s = str(s).lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def build_query(name, cfg):
    ctx = " OR ".join(cfg["query_context"])
    q = f'"{name}" AND ({ctx})'
    return q[:500]                                        # NewsAPI limit


def compile_words(words):
    return re.compile(r"\b(?:" + "|".join(words) + r")\b", re.I)


# =============================================================== API
class Client:
    def __init__(self, cfg):
        c = cfg["newsapi"]
        key = os.environ.get(c["key_env"])
        if not key:
            raise Fatal(f"Environment variable {c['key_env']} is not set (the config holds only the variable's NAME).")
        self.c, self.cfg, self.s = c, cfg, requests.Session()
        self.s.headers["X-Api-Key"] = key
        self.calls = 0

    def search(self, name, since, until):
        c = self.c
        params = {"q": build_query(name, self.cfg), "from": since.isoformat(), "to": until.isoformat(),
                  "language": c["language"], "sortBy": c["sort_by"], "pageSize": c["page_size"], "page": 1}
        if c.get("domains"):
            params["domains"] = ",".join(c["domains"])
        self.calls += 1
        try:
            r = self.s.get(c["base_url"].rstrip("/") + "/everything", params=params, timeout=c.get("timeout_s", 30))
        except requests.RequestException as e:
            raise RuntimeError(type(e).__name__)
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code == 200 and body.get("status") == "ok":
            return body
        code, msg = body.get("code", ""), body.get("message", r.text[:200])
        if r.status_code == 429 or code in ("rateLimited", "maximumResultsReached"):
            raise RateLimited(f"{code or r.status_code}: {msg}")
        if r.status_code in (401, 403) or code in ("apiKeyInvalid", "apiKeyMissing", "apiKeyDisabled", "apiKeyExhausted"):
            raise Fatal(f"{code or r.status_code}: {msg}")
        raise RuntimeError(f"{r.status_code} {code}: {msg}"[:250])


# =============================================================== usage + cache
def usage_path():
    return RAW / "usage.json"


def calls_today():
    try:
        u = json.loads(usage_path().read_text(encoding="utf-8"))
        return int(u.get(date.today().isoformat(), 0))
    except (OSError, ValueError):
        return 0


def add_usage(n):
    RAW.mkdir(parents=True, exist_ok=True)
    try:
        u = json.loads(usage_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        u = {}
    k = date.today().isoformat()
    u = {d: v for d, v in u.items() if d >= (date.today() - timedelta(days=7)).isoformat()}
    u[k] = int(u.get(k, 0)) + n
    usage_path().write_text(json.dumps(u), encoding="utf-8")


def read_cache(symbol, hours):
    f = RAW / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', symbol)}.json"
    if not f.exists():
        return None
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(d["fetched_at"])).total_seconds() / 3600
        return d if age <= hours and d.get("body", {}).get("status") == "ok" else None
    except (OSError, ValueError, KeyError):
        return None


def write_cache(symbol, name, query, body):
    RAW.mkdir(parents=True, exist_ok=True)
    f = RAW / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', symbol)}.json"
    f.write_text(json.dumps({"fetched_at": datetime.now(timezone.utc).isoformat(), "name": name, "query": query,
                             "body": body}), encoding="utf-8")


# =============================================================== reading the articles
def article_rows(symbol, name_key, body, pos_re, neg_re, events):
    rows = []
    for a in body.get("articles") or []:
        title, desc = (a.get("title") or "").strip(), (a.get("description") or "").strip()
        if not title or title == "[Removed]":
            continue
        if name_key not in norm_text(title + " " + desc):          # relevance: the company must really be named
            continue
        text = title + ". " + desc
        pos, neg = len(pos_re.findall(text)), len(neg_re.findall(text))
        tags = [t for t, rx in events.items() if rx.search(text)]
        rows.append({"symbol": symbol, "published_at": (a.get("publishedAt") or "")[:19].replace("T", " "),
                     "source": (a.get("source") or {}).get("name") or "", "title": title, "description": desc[:300],
                     "url": a.get("url") or "", "name_in_title": name_key in norm_text(title), "tags": ";".join(tags), "pos_hits": pos, "neg_hits": neg,
                     "sentiment": round((pos - neg) / (pos + neg), 2) if pos + neg else 0.0})
    return rows


def summarize(symbol, name, rows, total, days, status, cfg, today):
    s = {"symbol": symbol, "name": name, "news_status": status, "news_total_results": total}
    if not rows:
        s["news_articles_30d"] = 0 if status == "ok" else None
        return s
    df = pd.DataFrame(rows)
    df["dt"] = pd.to_datetime(df["published_at"], errors="coerce")
    df = df.dropna(subset=["dt"]).sort_values("dt", ascending=False)
    n = len(df)
    last7 = int((df["dt"] >= pd.Timestamp(today) - pd.Timedelta(days=7)).sum())
    weekly_avg = n / max(days / 7, 1)
    s.update({"news_articles_30d": n, "news_articles_7d": last7,
              "news_buzz_7d_vs_avg": round(last7 / weekly_avg, 2) if weekly_avg else None,
              "news_title_mentions": int(df["name_in_title"].sum()),      # articles that name the company in the HEADLINE
              "news_sources": int(df["source"].nunique()), "news_top_source": df["source"].mode().iat[0] if n else "",
              "news_latest_date": df["dt"].iloc[0].strftime("%Y-%m-%d"),
              "news_sentiment": round(float(df["sentiment"].mean()), 2),
              "news_pos_articles": int((df["sentiment"] > 0).sum()), "news_neg_articles": int((df["sentiment"] < 0).sum())})
    counts = {}
    for t in df["tags"]:
        for k in filter(None, t.split(";")):
            counts[k] = counts.get(k, 0) + 1
    s["news_events"] = ";".join(f"{k}:{v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1]))
    s["news_risk_flags"] = ";".join(k for k in cfg["risk_events"] if k in counts)
    s["news_top_headlines"] = " | ".join(df["title"].head(3).str.slice(0, 140))
    return s


# =============================================================== discover
def discover(client, cfg, symbol, name, since, until):
    q = build_query(clean_name(name), cfg)
    print(f"\n===== DISCOVER {symbol} =====\nquery: {q}\nwindow: {since} -> {until}")
    body = client.search(clean_name(name), since, until)
    add_usage(1)
    arts = body.get("articles") or []
    print(f"status: {body.get('status')} | totalResults: {body.get('totalResults')} | returned: {len(arts)}")
    for a in arts[:5]:
        print(" -", (a.get("publishedAt") or "")[:10], "|", (a.get("source") or {}).get("name"), "|", (a.get("title") or "")[:110])
    print("article keys:", sorted(arts[0].keys()) if arts else "none")
    print("\n1 request used (about %d left today by our own count)." % (cfg["newsapi"]["daily_limit"] - calls_today()))


# =============================================================== main
def run(cfg, args):
    c = cfg["newsapi"]
    day = args.date or (latest_date() if ROOT.exists() else None)
    inp = Path(args.input) if args.input else (ROOT / day / "rank.csv" if day else None)
    if not inp or not inp.exists():
        sys.exit("No market_data/<date>/rank.csv found. Run merge_ranking.py first.")
    rk = pd.read_csv(inp)
    rk["symbol"] = rk["symbol"].astype(str).str.strip().str.upper()
    rk = rk.drop_duplicates("symbol")
    if "name" not in rk.columns:
        sys.exit("rank.csv has no 'name' column: needed to search the news.")
    if args.symbols:
        rk = rk[rk["symbol"].isin([s.upper() for s in args.symbols])]
    if args.limit:
        rk = rk.head(args.limit)
    out_dir = inp.parent
    today = date.today()
    until, since = today, today - timedelta(days=c["days"])

    pos_re, neg_re = compile_words(cfg["positive_words"]), compile_words(cfg["negative_words"])
    events = {k: re.compile(v, re.I) for k, v in cfg["event_patterns"].items()}

    budget = max(0, c["daily_limit"] - c["reserve"] - calls_today()) if args.max_calls is None else args.max_calls
    todo = [(r.symbol, clean_name(r.name)) for r in rk.itertuples() if args.refresh or not read_cache(r.symbol, c["cache_hours"])]
    log.info("%d symbols | %d need a request | budget today: %d (limit %d, reserve %d, already used %d)",
             len(rk), len(todo), budget, c["daily_limit"], c["reserve"], calls_today())
    if args.dry_run:
        for sym, nm in todo[:budget]:
            print(f"  {sym:14} {build_query(nm, cfg)}")
        print(f"\n{min(len(todo), budget)} requests would be made now; {max(0, len(todo) - budget)} symbols wait for the next run "
              f"(~{-(-max(0, len(todo) - budget) // max(1, c['daily_limit'] - c['reserve']))} more day(s)).")
        return

    client = Client(cfg)
    if args.discover:
        r = rk[rk["symbol"] == args.discover.upper()]
        nm = r["name"].iat[0] if len(r) else args.discover
        return discover(client, cfg, args.discover.upper(), nm, since, until)

    failed, stopped = {}, False
    for i, (sym, nm) in enumerate(todo, 1):
        if client.calls >= budget:
            stopped = True
            log.warning("Request budget used up (%d). %d symbols left - rerun later (cached symbols are free).",
                        client.calls, len(todo) - i + 1)
            break
        try:
            log.info("[%d/%d] %s  \"%s\"", i, len(todo), sym, nm)
            body = client.search(nm, since, until)
            add_usage(1)
            write_cache(sym, nm, build_query(nm, cfg), body)
        except RateLimited as e:
            add_usage(1)
            stopped = True
            log.warning("NewsAPI says the limit is reached (%s). Saving what we have; rerun later.", e)
            break
        except RuntimeError as e:
            add_usage(1)
            failed[sym] = str(e)
            log.warning("%s: %s", sym, e)
        time.sleep(0.3)

    arts, summ = [], []
    for r in rk.itertuples():
        sym, nm = r.symbol, clean_name(r.name)
        cached = read_cache(sym, c["cache_hours"])
        if cached is None:
            status = failed.get(sym) and f"failed: {failed[sym]}" or "not fetched yet (budget)"
            summ.append(summarize(sym, r.name, [], None, c["days"], status, cfg, today))
            continue
        rows = article_rows(sym, norm_text(nm), cached["body"], pos_re, neg_re, events)
        arts.extend(rows)
        summ.append(summarize(sym, r.name, rows, cached["body"].get("totalResults"), c["days"],
                              "ok" if rows else "no relevant articles", cfg, today))
    ac, sm = pd.DataFrame(arts), pd.DataFrame(summ)
    if len(ac):
        ac = ac.sort_values(["symbol", "published_at"], ascending=[True, False])
    ac.to_csv(out_dir / "news_articles.csv", index=False, encoding="utf-8-sig")     # BOM: Excel shows ' and - correctly
    sm.to_csv(out_dir / "news_summary.csv", index=False, encoding="utf-8-sig")
    ok = sm["news_status"].isin(["ok"])
    log.info("Saved %d articles -> %s and %d symbols -> %s | with news: %d | no relevant articles: %d | waiting/failed: %d%s",
             len(ac), out_dir / "news_articles.csv", len(sm), out_dir / "news_summary.csv", int(ok.sum()),
             int((sm["news_status"] == "no relevant articles").sum()),
             int((~sm["news_status"].isin(["ok", "no relevant articles"])).sum()), " | PARTIAL (budget)" if stopped else "")
    if ok.any():
        pd.set_option("display.width", 250)
        pd.set_option("display.max_colwidth", 60)
        cols = ["symbol", "news_articles_30d", "news_articles_7d", "news_buzz_7d_vs_avg", "news_sentiment", "news_events", "news_risk_flags"]
        print("\nMost news:\n", sm[ok].sort_values("news_articles_30d", ascending=False)[[x for x in cols if x in sm.columns]].head(12).to_string(index=False))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Last-month news for the stocks in rank.csv (NewsAPI.org)")
    ap.add_argument("--config", default="news_config.yaml")
    ap.add_argument("--date", help="folder date YYYY-MM-DD (default: latest folder with rank.csv)")
    ap.add_argument("--input", help="CSV with symbol,name (default market_data/<date>/rank.csv)")
    ap.add_argument("--symbols", nargs="+", help="only these symbols")
    ap.add_argument("--limit", type=int, help="test run: only the first N symbols")
    ap.add_argument("--max-calls", type=int, help="cap on requests this run (default: daily_limit - reserve - used today)")
    ap.add_argument("--refresh", action="store_true", help="ignore the cache and request again")
    ap.add_argument("--dry-run", action="store_true", help="show the plan and queries, make no requests")
    ap.add_argument("--discover", metavar="SYMBOL", help="one request: show the query, totalResults and sample articles")
    a = ap.parse_args()
    with open(a.config, encoding="utf-8") as fh:
        config = yaml.safe_load(fh)
    try:
        run(config, a)
    except Fatal as e:
        sys.exit(f"ERROR: {e}")
