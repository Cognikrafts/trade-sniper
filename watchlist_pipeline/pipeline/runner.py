"""Run the configured steps in order, one subprocess per step, with retries, status file and GCS push after each."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from .settings import STEPS_DIR

log = logging.getLogger("pipeline")


class StepFailed(RuntimeError):
    pass


def fill(text: str, run_date: date, configs: dict[str, Path]) -> str:
    out = text.replace("{date}", run_date.isoformat()).replace("{ymd}", run_date.strftime("%Y%m%d"))
    for name, p in configs.items():
        out = out.replace("{config:%s}" % name, str(p))
    if "{config:" in out:
        raise SystemExit(f"Unknown config placeholder in step args: {text!r} (known: {sorted(configs)})")
    return out


def step_env() -> dict:
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONUNBUFFERED", "1")
    return env


def run_script(script: str, args: list[str], cwd: Path, tag: str) -> int:
    """Run steps/<script> with the same Python, stream its output into our log, return the exit code."""
    cmd = [sys.executable, str(STEPS_DIR / script), *args]
    log.info("[%s] $ %s", tag, " ".join(cmd[1:]))
    proc = subprocess.Popen(cmd, cwd=str(cwd), env=step_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", bufsize=1)
    assert proc.stdout is not None
    for line in proc.stdout:
        log.info("[%s] %s", tag, line.rstrip())
    return proc.wait()


class StatusFile:
    """market_data/<date>/pipeline_run.json - what ran, when, and how it ended."""

    def __init__(self, path: Path, run_date: date):
        self.path = path
        self.data = {"date": run_date.isoformat(), "steps": {}}
        if path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                pass
        self.data.setdefault("steps", {})

    def done(self, step: str) -> bool:
        return (self.data["steps"].get(step) or {}).get("status") == "ok"

    def set(self, step: str, **kw) -> None:
        self.data["steps"][step] = {**(self.data["steps"].get(step) or {}), **kw}
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")


def run_steps(settings, storage, run_date: date, configs: dict[str, Path], *, only=None, from_step=None,
              resume=False, dry_run=False) -> bool:
    steps = [s for s in settings.raw.get("steps", []) if s.get("enabled", True)]
    names = [s["name"] for s in steps]
    for n in (only or []) + ([from_step] if from_step else []):
        if n not in names:
            raise SystemExit(f"Unknown step '{n}'. Steps: {names}")
    if from_step:
        steps = steps[names.index(from_step):]
    if only:
        steps = [s for s in steps if s["name"] in only]

    md = settings.market_data
    status = StatusFile(md / run_date.isoformat() / "pipeline_run.json", run_date)
    status.data["started_at"] = datetime.now().isoformat(timespec="seconds")
    wait = settings.section("bhavcopy_wait")
    ok_all = True

    for s in steps:
        name = s["name"]
        if resume and status.done(name):
            log.info("[%s] already done today -> skipped (--resume)", name)
            continue
        args = [fill(str(a), run_date, configs) for a in s.get("args", [])]
        expect = [fill(e, run_date, configs) for e in s.get("expect", [])]
        if dry_run:
            log.info("[dry-run] %-22s %s %s%s", name, s["script"], " ".join(args),
                     f"   expects {expect}" if expect else "")
            continue

        attempts = int(wait.get("attempts", 1)) if name == "bhavcopy" else 1
        t0 = time.time()
        status.set(name, status="running", started_at=datetime.now().isoformat(timespec="seconds"))
        rc, missing = None, []
        outputs_rule = s.get("success_if") == "outputs" and bool(expect)
        for attempt in range(1, attempts + 1):
            rc = run_script(s["script"], args, settings.data_root, name)
            missing = [e for e in expect if not (md / e).exists()]
            if rc != 0 and outputs_rule and not missing:
                log.warning("[%s] exit code %s, but the required outputs exist -> treated as ok", name, rc)
                rc = 0
            if rc == 0 and not missing:
                break
            if attempt < attempts:
                mins = float(wait.get("wait_minutes", 15))
                log.warning("[%s] not ready (exit %s, missing %s) -> retry %d/%d in %.0f min",
                            name, rc, missing, attempt + 1, attempts, mins)
                time.sleep(mins * 60)
        secs = round(time.time() - t0)
        good = rc == 0 and not missing
        status.set(name, status="ok" if good else "failed", exit_code=rc, missing=missing, seconds=secs,
                   finished_at=datetime.now().isoformat(timespec="seconds"))
        try:
            storage.push()
        except Exception as e:                       # a failed upload must not hide the step result
            log.error("push after %s failed: %s", name, e)
        if good:
            log.info("[%s] ok (%ss)", name, secs)
            continue
        why = f"exit code {rc}" + (f", missing outputs {missing}" if missing else "")
        if s.get("required", True):
            log.error("[%s] FAILED (%s) -> required step, stopping the pipeline", name, why)
            status.data["result"] = f"failed at {name}"
            status.save()
            storage.push()
            return False
        log.warning("[%s] FAILED (%s) -> optional step, continuing", name, why)
        ok_all = False

    if not dry_run:
        status.data["result"] = "ok" if ok_all else "ok with optional-step failures"
        status.data["finished_at"] = datetime.now().isoformat(timespec="seconds")
        status.save()
        storage.push()
    return True


# ---------------------------------------------------------------------------------------------------------------------
# One-time bhavcopy backfill
# ---------------------------------------------------------------------------------------------------------------------
MARKER = "bhavcopy/_BOOTSTRAP_DONE"


def month_chunks(start: date, end: date, months: int):
    cur = start
    while cur <= end:
        y, m = cur.year, cur.month + months
        y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
        nxt = date(y, m, 1)
        yield cur, min(end, nxt - timedelta(days=1))
        cur = nxt


def bootstrap_needed(settings, storage) -> bool:
    b = settings.section("bootstrap")
    return bool(b.get("enabled", True)) and not storage.exists(MARKER)


def run_bootstrap(settings, storage, run_date: date) -> None:
    b = settings.section("bootstrap")
    years = int(b.get("years", 3))
    sources = list(b.get("sources", ["nse", "bse"]))
    chunk = max(1, int(b.get("chunk_months", 1)))
    try:
        start = run_date.replace(year=run_date.year - years)
    except ValueError:                                # 29 Feb
        start = run_date.replace(year=run_date.year - years, day=28)
    log.info("=== BOOTSTRAP: bhavcopy %s -> %s (%s), %d-month chunks ===", start, run_date, sources, chunk)

    # bring back what an earlier (interrupted) bootstrap or a manual upload already put in the bucket
    storage.pull([{"path": "bhavcopy/"}], run_date)
    failed = []
    for a, z in month_chunks(start, run_date, chunk):
        rc = run_script("bhavcopy_downloader.py",
                        ["--from", a.isoformat(), "--to", z.isoformat(), "--sources", *sources, "--include-weekends"],
                        settings.data_root, f"bootstrap {a:%Y-%m}")
        storage.push()
        if rc != 0:                                   # keep going: one bad month must not block the others
            failed.append(f"{a:%Y-%m}")
            log.warning("bootstrap %s: some downloads failed (exit %s) -> will be retried on the next run", a, rc)

    counts = {s: len(list((settings.market_data / "bhavcopy" / s).glob("*.csv"))) for s in sources}
    if failed:
        raise StepFailed(f"bootstrap incomplete: failures in {failed} ({counts} files so far). "
                         f"Marker NOT written. Rerun the same command: it only downloads what is still missing. "
                         f"Details: market_data/logs/bhavcopy.log")
    storage.put_text(MARKER, json.dumps({"completed_at": datetime.now().isoformat(timespec="seconds"),
                                         "from": start.isoformat(), "to": run_date.isoformat(),
                                         "files": counts}, indent=2))
    log.info("=== BOOTSTRAP done: %s files ===", counts)
