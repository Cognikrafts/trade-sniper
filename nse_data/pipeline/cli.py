"""CLI:  python -m pipeline.cli [--config config.yaml] <command>   (see README)"""
from __future__ import annotations
import argparse
import csv
import json
import logging
import logging.handlers
import os
import sys
import time
from datetime import date

from .alerts import Alerts, TelegramNotifier
from .config import load_config
from .normalize import load_facts, point_in_time
from .parser import CompositeParser
from .rawstore import RawStore
from .runner import Pipeline
from .screen import explain, fundamentals, screen, screen_all
from .sources._util import day_chunks
from .sources.bse import BSESource
from .sources.nse import NSESource
from .store import Store
from .timeutil import TradingCalendar, now_ist


class FileLock:
    """Prevents overlapping ticks (cron may start a new one while the last is still running)."""
    def __init__(self, path, stale_s=1800):
        self.path, self.stale = path, stale_s

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if time.time() - os.path.getmtime(self.path) > self.stale:
                os.remove(self.path)
                return self.__enter__()
            raise SystemExit("another tick is running; exiting")
        os.write(self.fd, str(os.getpid()).encode())
        return self

    def touch(self):
        """Refresh the lock's mtime so long-running holders are not treated as stale."""
        os.utime(self.path, None)

    def __exit__(self, *a):
        os.close(self.fd)
        os.remove(self.path)


def load_holidays(path):
    if not path or not os.path.exists(path):
        logging.warning("holidays file %s missing: weekends only (load NSE trading holidays!)", path)
        return []
    with open(path, encoding="utf-8-sig") as fh:      # -sig: tolerate Excel's BOM
        return [date.fromisoformat(r["date"].strip()) for r in csv.DictReader(fh) if (r.get("date") or "").strip()]


def build(cfg_path):
    cfg = load_config(cfg_path)
    os.makedirs(os.path.dirname(cfg.log_file) or ".", exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.handlers.RotatingFileHandler(cfg.log_file, maxBytes=10_000_000,
                                                                       backupCount=5)])
    store = Store(cfg.db_path)
    sources = [NSESource(cfg.http), BSESource(cfg.http, store.symbol_for_bse_code)]
    pipe = Pipeline(cfg, store, RawStore(cfg.raw_dir), sources, CompositeParser(cfg.use_jugaad),
                    TradingCalendar(load_holidays(cfg.holidays_file)),
                    Alerts(store, cfg.alert_webhook,
                           telegram=TelegramNotifier(cfg.telegram) if cfg.telegram.active else None))
    if cfg.telegram.enabled and not cfg.telegram.active:
        logging.warning("telegram.enabled is true but bot_token or chat_id is missing: Telegram disabled")
    return cfg, store, pipe


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pipeline")
    ap.add_argument("--config", default="config.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    lu = sub.add_parser("load-universe")
    lu.add_argument("csv")
    sub.add_parser("tick")
    rn = sub.add_parser("run")
    rn.add_argument("--max-sleep", type=int, default=300)
    sub.add_parser("reconcile")
    sub.add_parser("status")
    sub.add_parser("reparse")
    bf = sub.add_parser("backfill")
    bf.add_argument("--from", dest="frm", required=True)
    bf.add_argument("--to", required=True)
    ex = sub.add_parser("export-pit")
    ex.add_argument("--as-of", required=True)
    ex.add_argument("--out", default="pit.csv")
    sub.add_parser("test-telegram")
    sc = sub.add_parser("scores", help="(re)compute F/Z/M scores from stored facts")
    sc.add_argument("--symbol", action="append", help="only these symbols (repeatable)")
    sr = sub.add_parser("screen", help="list stocks with good F/Z/M scores")
    sr.add_argument("--as-of", default=None, help='IST timestamp, e.g. "2026-11-20 09:15" (default: now)')
    sr.add_argument("--min-f", type=int)
    sr.add_argument("--min-f-tests", type=int)
    sr.add_argument("--min-z", type=float)
    sr.add_argument("--allow-missing-m", action="store_true", help="keep stocks whose M-Score is unknown")
    sr.add_argument("--include-financials", action="store_true")
    sr.add_argument("--max-age-days", type=int)
    sr.add_argument("--out", help="write the list to this CSV")
    xp = sub.add_parser("explain", help="show the full F/Z/M breakdown for one stock")
    xp.add_argument("symbol")
    xp.add_argument("--as-of", default=None)
    mc = sub.add_parser("load-market-caps",
                        help="CSV symbol,as_of,market_cap (INR): valuation ratios and original Altman Z")
    mc.add_argument("csv")
    le = sub.add_parser("load-estimates", help="CSV symbol,as_of,fiscal_period,eps_estimate[,revenue_estimate,source]")
    le.add_argument("csv")
    sa = sub.add_parser("screen-all", help="F/Z/M + value + quality + accruals + growth (+ DCF) screen, ranked")
    sa.add_argument("--as-of", default=None)
    sa.add_argument("--max-pe", type=float)
    sa.add_argument("--max-ev-ebitda", type=float)
    sa.add_argument("--min-roe", type=float)
    sa.add_argument("--min-roic", type=float)
    sa.add_argument("--max-accruals", type=float)
    sa.add_argument("--min-revenue-growth", type=float)
    sa.add_argument("--min-margin-of-safety", type=float)
    sa.add_argument("--min-eps-revision", type=float)
    sa.add_argument("--min-f", type=int)
    sa.add_argument("--min-z", type=float)
    sa.add_argument("--require-valuation", action="store_true", help="drop stocks without a market cap")
    sa.add_argument("--no-fzm", action="store_true", help="don't pre-filter on F/Z/M")
    sa.add_argument("--out", help="write the ranked list to this CSV")
    ef = sub.add_parser("export-fundamentals", help="latest metrics + valuation for every stock to CSV")
    ef.add_argument("--as-of", default=None)
    ef.add_argument("--out", default="fundamentals.csv")
    lp = sub.add_parser("load-prices", help="CSV symbol,date,close,traded_value (split/bonus-adjusted closes)")
    lp.add_argument("csv")
    lp.add_argument("--source", default="csv")
    rk = sub.add_parser("rank", help="value + quality + momentum ranking with the buffer rule")
    rk.add_argument("--as-of", default=None, help='IST timestamp, e.g. "2026-11-20 09:30" (default: now)')
    rk.add_argument("--top", type=int)
    rk.add_argument("--buffer", type=int)
    rk.add_argument("--out", help="write the ranking to this CSV")
    rk.add_argument("--save", action="store_true", help="store the run (needed for the buffer rule next time)")
    rk.add_argument("--telegram", action="store_true", help="send the summary through Telegram")
    rk.add_argument("--show-excluded", action="store_true", help="include excluded stocks (with reason)")
    rx = sub.add_parser("rank-explain", help="one stock's ranking inputs, scores and rank / exclusion reason")
    rx.add_argument("symbol")
    rx.add_argument("--as-of", default=None)
    rb = sub.add_parser("rank-backtest", help="simple backtest over the configured rebalance dates")
    rb.add_argument("--from", dest="frm", required=True)
    rb.add_argument("--to", required=True)
    rb.add_argument("--top", type=int)
    rb.add_argument("--cost-bps", type=float)
    rb.add_argument("--out", help="write per-period results to this CSV")
    rd = sub.add_parser("refdata", help="daily NSE reference snapshot for agent_trader (retries failed datasets)")
    rd.add_argument("--date", default=None, help="trade date YYYY-MM-DD (default: today IST)")
    rd.add_argument("--force", action="store_true", help="refetch every dataset even if today's snapshot is complete")
    rd.add_argument("--dry-run", action="store_true", help="fetch + parse, print the result, write nothing")
    rd.add_argument("--only", action="append", help="only this dataset (repeatable)")
    rs = sub.add_parser("refdata-status", help="show today's reference snapshot status")
    rs.add_argument("--date", default=None)
    a = ap.parse_args(argv)
    if a.cmd in ("refdata", "refdata-status"):
        return _refdata_commands(a)
    cfg, store, pipe = build(a.config)

    if a.cmd == "init":
        print("database ready:", cfg.db_path)
    elif a.cmd == "load-universe":
        n = 0
        with open(a.csv, encoding="utf-8-sig") as fh:      # -sig: tolerate Excel's BOM
            for r in csv.DictReader(fh):
                r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
                if not r.get("symbol"):
                    continue
                store.upsert_company(r["symbol"], r.get("isin") or None, r.get("bse_code") or None,
                                     r.get("name") or None, int(r.get("fy_end_month") or 3))
                n += 1
        print(f"loaded {n} companies")
    elif a.cmd == "tick":
        with FileLock(cfg.lock_file):
            print(json.dumps(pipe.tick(), default=str))
    elif a.cmd == "run":
        while True:
            try:
                with FileLock(cfg.lock_file):
                    logging.info("tick %s", pipe.tick())
            except SystemExit as e:
                logging.warning(str(e))
            except Exception:
                logging.exception("tick crashed; will retry next cycle")
            nxt = store.next_poll_time()
            wait = a.max_sleep if nxt is None else (nxt - now_ist()).total_seconds()
            time.sleep(max(30, min(a.max_sleep, wait)))
    elif a.cmd == "reconcile":
        with FileLock(cfg.lock_file):
            print(pipe.reconcile(now_ist()))
    elif a.cmd == "status":
        print(json.dumps(store.status_summary(), indent=2))
        for r in store.alerts(limit=20):
            print(r["ts"], r["level"], r["code"], r["symbol"] or "", r["message"])
    elif a.cmd == "reparse":   # after improving the parser: rebuild all facts from the raw archive
        with FileLock(cfg.lock_file):
            with store.conn:
                store.conn.execute("UPDATE filings SET status='DOWNLOADED', parse_attempts=0 "
                                   "WHERE raw_sha IS NOT NULL AND status IN ('PARSED','PARSE_FAILED')")
            print("reparsed", pipe.parse_pending(now_ist()))
            print("scored", pipe.score_pending(now_ist()))
    elif a.cmd == "backfill":
        # Holds the lock for the whole run: scheduled ticks exit cleanly ("another tick is running")
        # instead of racing on the same rows. The lock file is touched per chunk so a long backfill
        # is never mistaken for a stale lock.
        with FileLock(cfg.lock_file) as lock:
            for f, t in day_chunks(date.fromisoformat(a.frm), date.fromisoformat(a.to), 7):
                lock.touch()
                now = now_ist()          # per chunk, so download retry backoff can come due
                try:
                    n = pipe.register(pipe.sources[0].result_filings(f, t), now)
                    print(f"{f}..{t}: {n} new")
                except Exception as e:
                    print(f"{f}..{t}: FAILED {e}", file=sys.stderr)
                pipe.download_pending(now)
                pipe.parse_pending(now)
            print("scored", pipe.score_pending(now_ist()))
    elif a.cmd == "scores":
        if pipe.scorer is None:
            raise SystemExit("scores.enabled is false in the config")
        with FileLock(cfg.lock_file):
            print(json.dumps(pipe.scorer.rebuild(a.symbol and [s.upper() for s in a.symbol], now_ist())))
    elif a.cmd == "screen":
        import pandas as pd
        opts = {k: v for k, v in {"min_f": a.min_f, "min_f_tests": a.min_f_tests, "min_z": a.min_z,
                                  "max_age_days": a.max_age_days}.items() if v is not None}
        if a.allow_missing_m:
            opts["require_m"] = False
        if a.include_financials:
            opts["exclude_financials"] = False
        df = screen(store, a.as_of, cfg.scores, **opts)
        if a.out:
            df.to_csv(a.out, index=False)
            print(f"wrote {len(df)} stocks to {a.out}")
        else:
            with pd.option_context("display.width", 200, "display.max_rows", 500):
                print(df[["symbol", "period_end", "basis", "f_score", "z_score", "m_score", "reason"]]
                      .to_string(index=False) if len(df) else "no stocks pass the screen")
    elif a.cmd == "explain":
        r = explain(store, a.symbol, a.as_of)
        if r is None:
            raise SystemExit(f"no scores for {a.symbol.upper()}")
        print(json.dumps(r, indent=2, default=str))
    elif a.cmd == "load-market-caps":
        n = 0
        with open(a.csv, encoding="utf-8-sig") as fh:
            for r in csv.DictReader(fh):
                r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
                if r.get("symbol") and r.get("as_of") and r.get("market_cap"):
                    store.upsert_market_cap(r["symbol"], date.fromisoformat(r["as_of"]), r["market_cap"])
                    n += 1
        print(f"loaded {n} market caps (valuation uses them at once; run `scores` to refresh the original Altman Z)")
    elif a.cmd == "load-estimates":
        n = 0
        with open(a.csv, encoding="utf-8-sig") as fh:
            for r in csv.DictReader(fh):
                r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
                if r.get("symbol") and r.get("as_of") and r.get("fiscal_period") and r.get("eps_estimate"):
                    store.upsert_estimate(r["symbol"], date.fromisoformat(r["as_of"]), r["fiscal_period"],
                                          float(r["eps_estimate"]),
                                          float(r["revenue_estimate"]) if r.get("revenue_estimate") else None,
                                          r.get("source") or "")
                    n += 1
        print(f"loaded {n} estimates")
    elif a.cmd == "screen-all":
        import pandas as pd
        names = ("max_pe", "max_ev_ebitda", "min_roe", "min_roic", "max_accruals", "min_revenue_growth",
                 "min_margin_of_safety", "min_eps_revision", "min_f", "min_z")
        opts = {k: getattr(a, k) for k in names if getattr(a, k) is not None}
        if a.require_valuation:
            opts["require_valuation"] = True
        if a.no_fzm:
            opts["apply_fzm"] = False
        df = screen_all(store, a.as_of, cfg.scores, cfg.fundamentals, **opts)
        if a.out:
            df.to_csv(a.out, index=False)
            print(f"wrote {len(df)} stocks to {a.out}")
        elif df.empty:
            print("no stocks pass the screen")
        else:
            cols = [c for c in ("symbol", "rank_score", "f_score", "z_score", "m_score", "pe", "ev_ebitda",
                                "book_to_market", "fcf_yield", "roe", "roic", "gross_profitability",
                                "accruals_ratio", "revenue_growth", "margin_of_safety") if c in df.columns]
            with pd.option_context("display.width", 250, "display.max_rows", 500, "display.float_format",
                                   "{:.3f}".format):
                print(df[cols].to_string(index=False))
    elif a.cmd == "export-fundamentals":
        df = fundamentals(store, a.as_of, cfg.fundamentals)
        df.to_csv(a.out, index=False)
        print(f"wrote {len(df)} stocks to {a.out}")
    elif a.cmd == "export-pit":
        pit = point_in_time(load_facts(store), a.as_of)
        pit.to_csv(a.out, index=False)
        print(f"wrote {len(pit)} rows to {a.out}")
    elif a.cmd == "load-prices":
        from .rank import load_prices_csv
        try:
            n = load_prices_csv(store, a.csv, a.source)
        except ValueError as e:
            raise SystemExit(str(e))
        print(f"loaded {n} prices")
    elif a.cmd in ("rank", "rank-explain", "rank-backtest"):
        _rank_commands(a, cfg, store, pipe)
    elif a.cmd == "test-telegram":
        if not cfg.telegram.active:
            raise SystemExit("Telegram is not configured: set telegram.enabled, bot_token and chat_id "
                             "(or TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
        ok = TelegramNotifier(cfg.telegram).send(
            TelegramNotifier.format("INFO", "TEST", "NSE results pipeline: Telegram notifications work."))
        print("telegram: sent" if ok else "telegram: FAILED (see log)")
        if not ok:
            raise SystemExit(1)


def _refdata_commands(a):
    from .refdata import DATASETS, RefDataBuilder, status
    cfg, store, pipe = build(a.config)
    day = date.fromisoformat(a.date) if a.date else now_ist().date()
    if a.cmd == "refdata-status":
        s = status(cfg, day)
        print(json.dumps(s, indent=2))
        if not s.get("complete"):
            raise SystemExit(1)
        return
    bad = sorted(set(a.only or []) - set(DATASETS))
    if bad:
        raise SystemExit(f"unknown dataset(s) {bad}; choose from {list(DATASETS)}")
    builder = RefDataBuilder(cfg, pipe.cal, store=store, alerts=pipe.alerts)
    if a.dry_run:
        print(json.dumps(builder.build(day, dry_run=True, only=a.only), indent=2, default=str))
        return
    with FileLock(cfg.refdata.lock_file):
        out = builder.build(day, force=a.force, only=a.only)
    print(json.dumps(out, indent=2, default=str))
    if not out.get("complete"):
        raise SystemExit(1)        # non-zero -> systemd shows the run failed


def _rank_commands(a, cfg, store, pipe):
    import dataclasses
    import pandas as pd
    from .rank import backtest, explain_rank, format_summary, run_rank
    rc = cfg.rank
    over = {k: v for k, v in (("top_n", getattr(a, "top", None)), ("buffer_n", getattr(a, "buffer", None)),
                              ("cost_bps", getattr(a, "cost_bps", None))) if v is not None}
    if over:
        rc = dataclasses.replace(rc, **over)
        if "buffer_n" not in over and rc.buffer_n < rc.top_n:     # --top alone: keep buffer >= top
            rc = dataclasses.replace(rc, buffer_n=rc.top_n)
        try:
            rc.validate()
        except ValueError as e:
            raise SystemExit(str(e))
    if a.cmd == "rank":
        df = run_rank(store, a.as_of, rc, save=a.save)
        out = df if a.show_excluded else df[df["rank"].notna() | (df["action"] == "SELL")]
        cols = ["rank", "symbol", "action", "in_portfolio", "total_score", "value_score", "quality_score",
                "momentum_score", "earnings_yield", "roe", "momentum", "market_cap", "market_cap_source",
                "avg_traded_value", "reason", "as_of", "config_hash"]
        if a.out:
            out.reindex(columns=cols).to_csv(a.out, index=False)
            print(f"wrote {len(out)} rows to {a.out}")
        print(format_summary(df, rc))
        if a.save:
            print(f"saved run (config_hash {df['config_hash'].iloc[0]})")
        if a.telegram:
            if pipe.alerts.telegram is None:
                raise SystemExit("Telegram is not configured (see test-telegram)")
            pipe.alerts.telegram.send(format_summary(df, rc, html_mode=True))
    elif a.cmd == "rank-explain":
        r = explain_rank(store, a.symbol, a.as_of, rc)
        if r is None:
            raise SystemExit(f"{a.symbol.upper()} is not in the universe")
        print(json.dumps(r, indent=2, default=str))
    else:
        periods, summary = backtest(store, a.frm, a.to, rc, calendar=pipe.cal)
        if a.out:
            periods.to_csv(a.out, index=False)
            print(f"wrote {len(periods)} periods to {a.out}")
        with pd.option_context("display.width", 250, "display.float_format", "{:.4f}".format):
            print(periods.to_string(index=False) if len(periods) else "no complete periods in range")
        print(json.dumps(summary, indent=2, default=str))
        if not summary.get("reliable"):
            print(f"WARNING: {summary.get('warning')}", file=sys.stderr)


if __name__ == "__main__":
    main()
