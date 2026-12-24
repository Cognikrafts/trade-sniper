"""Backtest run for the VM: shortlist, missing candles, backtest, report to Telegram and bucket.

On the VM, use:  sudo nse-backtest            (add --final for the one-time final test)
It runs in the background, and the VM switches itself off when it ends.
"""
import argparse
import contextlib
import io
import os
import signal
import sys
import traceback
from datetime import datetime

import backtest
import cloud
import kite_data
import login
import settings
import shortlist
import telegram

# With paper trading or recording on, a run (1 hour at most) must never overlap the trading day.
BLOCKED = (7 * 60, 16 * 60)


class Tee(io.StringIO):
    """Keeps the output for the report and also prints it to the log."""

    def write(self, text):
        sys.__stdout__.write(text)
        return super().write(text)


def blocked(now):
    busy = "true" in (os.environ.get("PAPER_TRADING"), os.environ.get("RECORD_TICKS"))
    return (busy and now.weekday() < 5
            and BLOCKED[0] <= now.hour * 60 + now.minute < BLOCKED[1])


def check(cfg, now, final, need_login):
    """Questions for the user, asked before the background run starts."""
    if blocked(now):
        raise SystemExit("Not on weekdays from 07:00 to 16:00: it could disturb paper trading or recording.")
    if final:
        print("The final test uses the held-back months. It works only ONCE, so the rules and\n"
              "settings must be finished.")
        if input("Type FINAL to continue: ").strip() != "FINAL":
            raise SystemExit("Cancelled.")
    day = f"{now:%Y-%m-%d}"
    if need_login and not login.read(cfg, day):
        login.save(cfg, kite_data.sign_in().token, day)


def work(cfg, now, final, kite=None):
    """Everything that is printed here ends up in the report."""
    shortlist.build(cfg)
    kite_data.restore(cfg)
    todo = kite_data.needed(cfg)
    if todo:
        token = login.read(cfg, f"{now:%Y-%m-%d}")
        if token:
            kite = kite or kite_data.Kite(cloud.secret("kite-api-key", "KITE_API_KEY"), token)
            kite_data.download(cfg, kite)
        elif final:
            raise SystemExit("The final test needs a Kite login, because candles are missing.")
        else:
            print(f"WARNING: {len(todo)} stock-months are not downloaded and there is no Kite "
                  "login today, so only saved candles were tested.")
    backtest.main(["--final"] if final else [], cfg)


def run(cfg, tg, now, final=False, kite=None):
    """Returns True if the backtest finished."""
    name = "final test" if final else "backtest"
    tg.send(f"Started the {name}.")
    out, problem = Tee(), None
    with contextlib.redirect_stdout(out):
        try:
            work(cfg, now, final, kite)
        except SystemExit as e:                               # a clear message for the user
            problem = str(e)
        except Exception as e:
            traceback.print_exc()
            problem = f"{type(e).__name__}: {e}"
        if problem:
            print(f"\nSTOPPED: {problem}")
    folder = cfg.data.data_dir / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    report = folder / f"{'final' if final else 'backtest'}_{now:%Y-%m-%d_%H%M}.txt"
    report.write_text(out.getvalue(), encoding="utf-8")
    files = [report] if problem else [report, cfg.data.data_dir / "trades.csv"]
    if problem:
        tg.send(f"The {name} STOPPED: {problem[:1500]}")
    else:
        text = out.getvalue()
        tg.send(f"The {name} finished.\n{text[max(0, text.find('DEVELOPMENT:')):][:3500]}")
    for path in files:
        tg.send_file(path)
    try:
        for path in files:
            cloud.upload(path, f"backtest/{report.stem}{'' if path == report else '_trades'}"
                               f"{path.suffix}")
    except Exception as e:
        print(f"Report upload failed: {e}", flush=True)
        tg.send("WARNING: the report could not be saved to the bucket.")
    return not problem


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="ask questions only; run nothing")
    ap.add_argument("--no-login", action="store_true", help="use only the saved candles")
    ap.add_argument("--final", action="store_true")
    ap.add_argument("--mode", choices=["normal", "final"], default="normal")
    args = ap.parse_args()
    cfg, now = settings.load(), datetime.now(login.IST)
    final = args.final or args.mode == "final"
    if args.check:
        return check(cfg, now, final, not args.no_login)
    if blocked(now):
        raise SystemExit("Not during trading hours.")

    def time_up(*_):
        raise SystemExit("it reached the 1-hour limit or was stopped. Downloaded candles are kept.")

    signal.signal(signal.SIGTERM, time_up)
    tg = telegram.connect("backtest")
    ok = run(cfg, tg, now, final)
    tg.flush(60)
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
