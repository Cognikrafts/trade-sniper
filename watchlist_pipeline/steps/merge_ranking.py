"""
Plain column merge of the two ranking files. No new score, no new rank.

Usage (run from the folder that contains market_data/):
    python merge_ranking.py                  # latest folder that has both files
    python merge_ranking.py --date 2026-11-27

Input   market_data/<date>/fundamental_ranking.csv   (rank_stocks.py)
        market_data/<date>/technical_ranking.csv     (technical_fetch.py)
Output  market_data/<date>/rank.csv

  * Joined on `symbol`, in the original order of fundamental_ranking.csv.
  * Only stocks WITH technical data are kept (no technical row, or a failed download with no technical_score, is dropped).
  * Columns are copied unchanged from both files except fundamental `rank` -> `fundamental_rank`.
    `symbol` and `name` appear once.
  * Any other column name present in both files is kept once, from the fundamental file, and logged.
"""
import argparse
import logging
import re
import sys
from pathlib import Path

import pandas as pd

ROOT = Path("market_data")
FUND, TECH, OUT = "fundamental_ranking.csv", "technical_ranking.csv", "rank.csv"
log = logging.getLogger("merge")


def latest_date():
    ds = sorted(d.name for d in ROOT.iterdir()
                if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name) and (d / FUND).exists() and (d / TECH).exists())
    return ds[-1] if ds else None


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Merge fundamental_ranking.csv + technical_ranking.csv columns into rank.csv")
    ap.add_argument("--date", help="folder date YYYY-MM-DD (default: latest folder with both files)")
    ap.add_argument("--fundamental", help="default market_data/<date>/fundamental_ranking.csv")
    ap.add_argument("--technical", help="default market_data/<date>/technical_ranking.csv")
    ap.add_argument("--out", help="default market_data/<date>/rank.csv")
    a = ap.parse_args()

    day = a.date or (latest_date() if ROOT.exists() else None)
    if not (a.fundamental and a.technical) and not day:
        sys.exit(f"No market_data/<date>/ folder with both {FUND} and {TECH}. Run rank_stocks.py and technical_fetch.py first.")
    fp = Path(a.fundamental) if a.fundamental else ROOT / day / FUND
    tp = Path(a.technical) if a.technical else ROOT / day / TECH
    for p in (fp, tp):
        if not p.exists():
            sys.exit(f"Not found: {p}")
    out = Path(a.out) if a.out else fp.parent / OUT

    f, t = pd.read_csv(fp), pd.read_csv(tp)
    for d in (f, t):
        d["symbol"] = d["symbol"].astype(str).str.strip().str.upper()
    f, t = f.drop_duplicates("symbol"), t.drop_duplicates("symbol")

    shared = sorted((set(f.columns) & set(t.columns)) - {"symbol"})
    if shared:
        log.info("Columns in both files, kept once from the fundamental file: %s", shared)
        t = t.drop(columns=shared)
    if "rank" in f.columns:
        f = f.rename(columns={"rank": "fundamental_rank"})
    t = t[t["technical_score"].notna()]                      # keep only stocks that really have technical data
    m = f.merge(t, on="symbol", how="inner")                 # inner join keeps the fundamental file's row order
    assert not m.columns.duplicated().any()
    m.to_csv(out, index=False)
    dropped = f.loc[~f["symbol"].isin(m["symbol"]), "symbol"].tolist()
    log.info("%d rows kept | %d fundamental stocks dropped (no technical data) | %d columns",
             len(m), len(dropped), m.shape[1])
    if dropped:
        log.info("dropped: %s%s", ", ".join(dropped[:15]), " ..." if len(dropped) > 15 else "")
    log.info("Saved %s", out)


if __name__ == "__main__":
    main()
