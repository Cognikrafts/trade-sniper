"""
Daily watchlist pipeline: NSE scrape -> bhavcopy -> universe -> fundamentals -> merges -> ranking -> extras pass
-> technicals -> final rank -> news.   Steps and their arguments: config/pipeline.yaml

Usage (from the watchlist_pipeline/ folder):
    python run_pipeline.py                         # today (IST); exits quietly on weekends / exchange holidays
    python run_pipeline.py --date 2026-12-09       # a specific day
    python run_pipeline.py --dry-run               # show what would run, run nothing
    python run_pipeline.py --resume                # skip steps that already finished OK for that date
    python run_pipeline.py --from-step technical   # start at a step
    python run_pipeline.py --only news             # just these steps
    python run_pipeline.py --force                 # run even if the calendar says the market is closed
    python run_pipeline.py --bootstrap-only        # only the one-time 3-year bhavcopy backfill
    python run_pipeline.py --local                 # use the local folder even if pipeline.yaml says gcs

Exit code: 0 = done (or market closed), 1 = a required step failed, 2 = configuration problem.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pipeline.runner import StepFailed, bootstrap_needed, run_bootstrap, run_steps  # noqa: E402
from pipeline.settings import Settings, render_step_configs, required_secrets  # noqa: E402
from pipeline.storage import make_storage  # noqa: E402
from pipeline.trading_calendar import TradingCalendar  # noqa: E402

log = logging.getLogger("pipeline")


def today_in(tz_name: str) -> date:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(tz_name)).date()
    except Exception:                                   # no tz database (Windows without tzdata)
        if tz_name in ("Asia/Kolkata", "Asia/Calcutta"):
            return datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
        raise


def setup_logging(market_data: Path, run_date: date) -> Path:
    log_dir = market_data / "logs" / "pipeline"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"{run_date.isoformat()}_{datetime.now():%H%M%S}.log"
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in (logging.FileHandler(path, encoding="utf-8"), logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt)
        root.addHandler(h)
    for noisy in ("google", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return path


def main() -> int:
    ap = argparse.ArgumentParser(description="Run the daily watchlist pipeline")
    ap.add_argument("--date", help="run date YYYY-MM-DD (default: today in the configured timezone)")
    ap.add_argument("--config", help="pipeline config (default config/pipeline.yaml)")
    ap.add_argument("--dry-run", action="store_true", help="show the plan, run nothing, sync nothing")
    ap.add_argument("--resume", action="store_true", help="skip steps already OK for this date")
    ap.add_argument("--from-step", help="start at this step")
    ap.add_argument("--only", nargs="+", help="run only these steps")
    ap.add_argument("--force", action="store_true", help="run even on a weekend / holiday")
    ap.add_argument("--local", action="store_true", help="override storage.mode to local")
    ap.add_argument("--skip-bootstrap", action="store_true", help="do not run the one-time bhavcopy backfill")
    ap.add_argument("--bootstrap-only", action="store_true", help="run only the one-time bhavcopy backfill")
    a = ap.parse_args()

    if a.local:
        os.environ["WATCHLIST_STORAGE_MODE"] = "local"
    settings = Settings.load(Path(a.config) if a.config else None)
    try:
        run_date = date.fromisoformat(a.date) if a.date else today_in(settings.tz)
    except ValueError:
        print(f"--date must be YYYY-MM-DD, got {a.date!r}")
        return 2

    settings.market_data.mkdir(parents=True, exist_ok=True)
    log_path = setup_logging(settings.market_data, run_date)
    log.info("=== watchlist pipeline | run date %s | storage %s ===", run_date, settings.mode)

    storage = make_storage(settings)
    log.info("data: %s", storage.describe())
    rules = (settings.section("storage").get("gcs") or {}).get("pull", [])

    # 1. calendar first (only reference/ is pulled), so a holiday run costs almost nothing
    if not a.dry_run:
        storage.pull(rules, run_date, only="reference/")
    cal_cfg = settings.section("calendar")
    cal = TradingCalendar(settings.market_data / cal_cfg.get("holidays_dir", "reference/holidays"),
                          cal_cfg.get("on_missing_year", "warn"))
    try:
        cal.check_year(run_date.year)
    except RuntimeError as e:
        log.error("%s", e)
        return 2
    open_, why = cal.is_trading_day(run_date)
    if not open_ and not (a.force or a.bootstrap_only):
        log.info("Market closed on %s (%s) -> nothing to do.", run_date, why)
        storage.push()                                    # the pipeline log itself
        return 0
    log.info("%s: %s%s", run_date, why, " (forced)" if not open_ else "")

    # 2. secrets present?
    secrets = required_secrets()
    for k in secrets:                                     # a trailing newline (Secret Manager / echo) breaks auth
        if os.environ.get(k):
            os.environ[k] = os.environ[k].strip()
    missing = [f"{k} ({v})" for k, v in secrets.items() if not os.environ.get(k)]
    if missing and not a.dry_run and not a.bootstrap_only:
        log.warning("Environment variables not set: %s -> those steps will fail", ", ".join(missing))

    # 3. one-time bhavcopy backfill
    try:
        if a.bootstrap_only or (not a.skip_bootstrap and not a.dry_run and bootstrap_needed(settings, storage)):
            run_bootstrap(settings, storage, run_date)
        elif a.dry_run:
            log.info("[dry-run] bootstrap needed: %s", bootstrap_needed(settings, storage))
    except StepFailed as e:
        log.error("%s", e)
        storage.push()
        return 1
    if a.bootstrap_only:
        storage.push()
        return 0

    # 4. bring the working set down, render configs, run
    if not a.dry_run:
        storage.pull(rules, run_date)
    configs = render_step_configs(settings.data_root / ".pipeline" / "config")
    ok = run_steps(settings, storage, run_date, configs, only=a.only, from_step=a.from_step,
                   resume=a.resume, dry_run=a.dry_run)
    log.info("=== pipeline %s | log: %s ===", "finished" if ok else "FAILED", log_path)
    if not a.dry_run:
        storage.push()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
