"""
What watchlist_pipeline has already downloaded, so the CPR pipeline does not fetch it again.

The watchlist runs every trading day on the cloud VM and saves to its bucket; this PC holds only part of it. Each file
is looked for in the watchlist's local folder first, then in this pipeline's copy, then in the bucket (read only).

Reused (compared with this pipeline's own data on 27-Dec-2026):
    bhavcopy    the same file in the same shared folder
    FII/DII     NSE's figure for the day; identical to moneycontrol's. Only on days the NSE pages were scraped
    news        collected into news/news_articles.csv; this pipeline has no other news source
Not reused, although the watchlist has something similar:
    world indices   a price at fetch time, not the final close: S&P 500 differed on 2 of 9 days (up to 0.32%), the
                    Nasdaq on all 9, and the Asian markets were still open
    index levels    last price only, no open / high / low, and no NIFTY 50
    board meetings, corporate actions   the page's default view (a few days, 20-30 rows), not the full list

Used by steps/daily_update.py.
"""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

import net  # noqa: F401

log = logging.getLogger("watchlist_reuse")
IST = ZoneInfo("Asia/Kolkata")
FIRST_NEWS_DAY = date(2026, 12, 8)


class Watchlist:
    def __init__(self, local: Path, cache: Path, bucket: str | None):
        self.local, self.cache = local, cache
        self.name = os.environ.get("WATCHLIST_GCS_BUCKET") or bucket
        self._bucket, self.error = None, None

    def _remote(self, rel: str, dest: Path) -> bool:
        """Download market_data/<rel> to dest. False when it is not there or the bucket cannot be reached."""
        if not self.name or self.error:
            return False
        try:
            if self._bucket is None:
                from google.cloud import storage
                self._bucket = storage.Client().bucket(self.name)
            blob = self._bucket.get_blob(f"market_data/{rel}", timeout=20)
            if blob is None:
                return False
            data = blob.download_as_bytes(timeout=60)
        except Exception as e:                         # no login, no network...: the web download still works
            self.error = f"{type(e).__name__}: {str(e)[:150]}"
            log.warning("watchlist bucket not reachable: %s", self.error)
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        tmp.write_bytes(data)
        os.utime(tmp, (blob.updated.timestamp(),) * 2)     # when the watchlist saved it
        tmp.replace(dest)
        return True

    def get(self, rel: str) -> Path | None:
        for root in (self.local, self.cache):
            if (root / rel).exists():
                return root / rel
        return self.cache / rel if self._remote(rel, self.cache / rel) else None

    # ------------------------------------------------------------------ bhavcopy
    def bhavcopy(self, days: list[date]) -> list[date]:
        """Put the missing days' files into the shared folder; returns the days now there."""
        got = []
        for d in days:
            rel = f"bhavcopy/nse/BhavCopy_NSE_CM_{d:%Y%m%d}.csv"
            if (self.local / rel).exists() or self._remote(rel, self.local / rel):
                got.append(d)
        return got

    # ------------------------------------------------------------------ FII / DII
    def fii_dii(self, days: list[date]) -> pd.DataFrame:
        rows = []
        for d in days:
            f = self.get(f"{d}/flows/fii_dii.csv")
            if f is None:
                continue
            x = pd.read_csv(f, encoding="utf-8-sig")
            x = x[pd.to_datetime(x["date"], format="%d-%b-%Y").dt.date == d]     # the page may show an older day
            who = {c.split("/")[0].strip().upper(): r for c, r in zip(x["category"], x.to_dict("records"))}
            if {"FII", "DII"} <= set(who):
                rows.append({"date": d.isoformat(), **{f"{w.lower()}_{a}": float(who[w][k]) for w in ("FII", "DII")
                             for a, k in (("buy", "buyValue"), ("sell", "sellValue"), ("net", "netValue"))}})
        return pd.DataFrame(rows)

    # ------------------------------------------------------------------ news
    def news(self, out: Path, today: date) -> dict:
        """Add the days not collected yet. One row per stock and article; first_seen_ist is when the watchlist saved
        it: a backtest may use an article only from then on, not from published_at."""
        old = pd.read_csv(out, dtype=str, keep_default_na=False) if out.exists() else pd.DataFrame()
        have = set(old["watchlist_day"]) if len(old) else set()
        start = today - timedelta(days=14) if have else FIRST_NEWS_DAY      # late days are looked for again
        frames, added = [old], []
        for d in pd.bdate_range(max(start, FIRST_NEWS_DAY), today).date:
            if d.isoformat() in have:
                continue
            f = self.get(f"{d}/news_articles.csv")
            if f is None:
                continue
            x = pd.read_csv(f, dtype=str, keep_default_na=False, encoding="utf-8-sig")
            seen = datetime.fromtimestamp(f.stat().st_mtime, IST).strftime("%Y-%m-%d %H:%M")
            frames.append(x.assign(watchlist_day=d.isoformat(), first_seen_ist=seen))
            added.append(d.isoformat())
        if added:
            df = pd.concat([f for f in frames if len(f)], ignore_index=True)
            df = df.sort_values("first_seen_ist", kind="stable").drop_duplicates(["symbol", "url"])
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_suffix(".tmp")
            df.to_csv(tmp, index=False)
            tmp.replace(out)
            return {"days_added": added, "articles": len(df)}
        return {"days_added": [], "articles": len(old)}
