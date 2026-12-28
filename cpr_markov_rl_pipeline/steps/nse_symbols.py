"""
NSE symbols over time: symbol changes, name changes, delistings, and when every symbol traded (from the bhavcopies),
so a 10-year backtest can follow renamed stocks and keep the ones that later disappeared (no survivorship bias).

Sources:
    NSE archives  symbolchange.csv (old -> new symbol, effective date), namechange.csv, delisted.csv
                  (delisted.csv is short: mostly voluntary delistings, so the bhavcopies are used to complete it)
    bhavcopies    every daily file in bhavcopy_dir (config/symbols.yaml): first / last trading day per symbol

Usage (from the cpr_markov_rl_pipeline folder):
    python steps/nse_symbols.py

Outputs (root = data/market_context/symbols):
    symbolchange.csv / namechange.csv / delisted.csv   as published (re-downloaded every run)
    symbol_map.csv          old_symbol, new_symbol, effective_date, company, final_symbol (the chain followed to
                            today's symbol, e.g. A -> B -> C gives C for both A and B)
    listing_history.csv     symbol, isin, first_date, last_date, sessions, last_series, status
                            (trading | renamed | delisted | listed_not_trading: still on
                            EQUITY_L but no trade lately | stopped: gone, reason not published), new_symbol, delisted_date, delisting_type
    stopped_symbols.csv     the rows of listing_history that are not trading any more, with the reason
"""
import argparse
import logging
import sys
from io import StringIO
from pathlib import Path

import pandas as pd
import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import net  # noqa: E402,F401

log = logging.getLogger("nse_symbols")
HERE = Path(__file__).resolve().parents[1]


def dates(s):
    return pd.to_datetime(s.astype(str).str.strip(), format="mixed", dayfirst=True, errors="coerce")


def download(cfg, root):
    out = {}
    sess = requests.Session()
    sess.headers["User-Agent"] = cfg["user_agent"]
    for k, url in cfg["archives"].items():
        r = sess.get(url, timeout=60)
        r.raise_for_status()
        (root / f"{k}.csv").write_text(r.text, encoding="utf-8")
        df = pd.read_csv(StringIO(r.text), dtype=str)
        df.columns = [c.strip() for c in df.columns]
        df = df.loc[:, [c for c in df.columns if c and not c.startswith("Unnamed")]]
        out[k] = df.apply(lambda c: c.str.strip())
        log.info("%s.csv: %d rows", k, len(df))
    return out


def symbol_map(sc: pd.DataFrame) -> pd.DataFrame:
    m = pd.DataFrame({"old_symbol": sc["OLD SYMBOL"].str.upper(), "new_symbol": sc["NEW SYMBOL"].str.upper(),
                      "effective_date": dates(sc["EFFECTIVE DATE"]), "company": sc["NAME OF THE COMPANY"]})
    m = m.dropna(subset=["old_symbol", "new_symbol"]).sort_values("effective_date")
    nxt = m.drop_duplicates("old_symbol", keep="last").set_index("old_symbol")["new_symbol"].to_dict()

    def final(s):
        seen = set()
        while s in nxt and s not in seen:
            seen.add(s)
            s = nxt[s]
        return s
    m["final_symbol"] = m["new_symbol"].map(final)
    return m


def scan_bhavcopies(cfg) -> pd.DataFrame:
    files = sorted((HERE / cfg["bhavcopy_dir"]).glob("BhavCopy_NSE_CM_*.csv"))
    if not files:
        sys.exit(f"no bhavcopies in {HERE / cfg['bhavcopy_dir']}")
    keep, parts = set(cfg["series"]), []
    for i, f in enumerate(files):
        d = pd.read_csv(f, usecols=["TradDt", "TckrSymb", "SctySrs", "ISIN"], dtype=str)
        parts.append(d[d["SctySrs"].isin(keep)])
        if i % 500 == 0:
            log.info("bhavcopies read: %d / %d", i, len(files))
    b = pd.concat(parts, ignore_index=True)
    b["TradDt"] = pd.to_datetime(b["TradDt"])
    log.info("bhavcopies: %d files %s .. %s, %d rows", len(files), b["TradDt"].min().date(), b["TradDt"].max().date(),
             len(b))
    return b


def run(cfg, args):
    root = (HERE / cfg["root"]).resolve()
    root.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    for h in (logging.FileHandler(root / "nse_symbols.log", encoding="utf-8"), logging.StreamHandler()):
        h.setFormatter(fmt)
        log.addHandler(h)

    a = download(cfg, root)
    sm = symbol_map(a["symbolchange"])
    sm.assign(effective_date=sm["effective_date"].dt.strftime("%Y-%m-%d")).to_csv(root / "symbol_map.csv", index=False)
    log.info("symbol_map.csv: %d changes", len(sm))

    b = scan_bhavcopies(cfg)
    sessions = pd.DatetimeIndex(sorted(b["TradDt"].unique()))
    last_day = sessions[-1]
    cutoff = sessions[-int(cfg["stopped_after_sessions"])]
    b = b.sort_values("TradDt")
    g = b.groupby("TckrSymb")
    lh = pd.DataFrame({"isin": g["ISIN"].last(), "first_date": g["TradDt"].first(), "last_date": g["TradDt"].last(),
                       "sessions": g.size(), "last_series": g["SctySrs"].last()}).reset_index()
    lh = lh.rename(columns={"TckrSymb": "symbol"})
    lh["status"] = "trading"
    stopped = lh["last_date"] < cutoff
    lh.loc[stopped, "status"] = "stopped"
    tol = pd.Timedelta(days=int(cfg["match_days"]))

    # renamed: a symbol change for it near its last trading day, or its ISIN trading on under another symbol
    sc = sm.drop_duplicates("old_symbol", keep="last").set_index("old_symbol")
    lh["new_symbol"] = lh["symbol"].map(sc["new_symbol"])
    eff = lh["symbol"].map(sc["effective_date"])
    near = stopped & lh["new_symbol"].notna() & ((eff - lh["last_date"]).abs() <= tol)
    by_isin = b.drop_duplicates(["ISIN", "TckrSymb"], keep="last").groupby("ISIN")
    later = {}
    for isin, grp in by_isin:
        if len(grp) > 1:
            grp = grp.sort_values("TradDt")
            for i in range(len(grp) - 1):
                later[(isin, grp["TckrSymb"].iloc[i])] = grp["TckrSymb"].iloc[-1]
    via_isin = pd.Series([later.get((i, s)) for i, s in zip(lh["isin"], lh["symbol"])], index=lh.index)
    isin_hit = stopped & ~near & via_isin.notna() & (via_isin != lh["symbol"])
    lh.loc[isin_hit, "new_symbol"] = via_isin[isin_hit]
    lh.loc[near | isin_hit, "status"] = "renamed"
    lh.loc[~(near | isin_hit), "new_symbol"] = None

    # delisted: in NSE's delisted list (date near the last trade, or any date for a stopped symbol)
    dl = a["delisted"].rename(columns=lambda c: c.strip())
    dl = pd.DataFrame({"symbol": dl["Symbol"].str.upper(), "delisted_date": dates(dl["Delisted Date"]),
                       "delisting_type": dl["Type of Delisting"]}).dropna(subset=["symbol"])
    dl = dl.sort_values("delisted_date").drop_duplicates("symbol", keep="last").set_index("symbol")
    lh["delisted_date"] = lh["symbol"].map(dl["delisted_date"])
    lh["delisting_type"] = lh["symbol"].map(dl["delisting_type"])
    is_dl = (lh["status"] == "stopped") & lh["delisted_date"].notna()
    lh.loc[is_dl, "status"] = "delisted"
    lh.loc[lh["status"] == "trading", ["delisted_date", "delisting_type"]] = None

    # name today (EQUITY_L) where the symbol still exists
    eq = HERE / cfg["equity_list"]
    if eq.exists():
        e = pd.read_csv(eq, dtype=str)
        e.columns = [c.strip() for c in e.columns]
        lh["company"] = lh["symbol"].map(e.set_index("SYMBOL")["NAME OF COMPANY"])
        # stopped but still on NSE's equity list today: suspended / not traded lately, not gone
        still = (lh["status"] == "stopped") & lh["symbol"].isin(set(e["SYMBOL"].str.strip()))
        lh.loc[still, "status"] = "listed_not_trading"
    for c in ("first_date", "last_date", "delisted_date"):
        lh[c] = pd.to_datetime(lh[c]).dt.strftime("%Y-%m-%d")
    lh = lh.sort_values("symbol")
    lh.to_csv(root / "listing_history.csv", index=False)
    st = lh[lh["status"] != "trading"].sort_values("last_date")
    st.to_csv(root / "stopped_symbols.csv", index=False)
    log.info("listing_history.csv: %d symbols (last bhavcopy %s): %s", len(lh), last_day.date(),
             lh["status"].value_counts().to_dict())


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="NSE symbol changes, delistings and listing history")
    ap.add_argument("--config", default=str(HERE / "config" / "symbols.yaml"))
    a = ap.parse_args()
    run(yaml.safe_load(open(a.config, encoding="utf-8")), a)
