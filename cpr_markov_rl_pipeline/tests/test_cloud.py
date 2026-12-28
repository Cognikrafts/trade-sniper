import os
import sys
from datetime import date
from pathlib import Path

import fake_gcs
import pytest
import yaml
from google.cloud import storage

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "steps"))
import cloud  # noqa: E402

CFG = yaml.safe_load((HERE / "config/daily.yaml").read_text(encoding="utf-8"))
TODAY = date(2026, 12, 28)
NIFTY = CFG["storage"]["seed_file"]
MEET = "market_context/corporate/results_meetings.csv"


@pytest.fixture
def gcs(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "Client", fake_gcs.Client)
    monkeypatch.setattr(fake_gcs.Bucket, "uploads", [])
    for k, v in {"FAKE_GCS_ROOT": str(tmp_path / "gcs"), "CPR_STORAGE_MODE": "gcs", "CPR_GCS_BUCKET": "b"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("CPR_GCS_PREFIX", raising=False)
    return tmp_path


def machine(root: Path) -> cloud.Cloud:
    return cloud.Cloud(CFG, root / "data", root / "market")


def put(root: Path, rel: str, text: str, mtime: int = 1_800_000_000) -> Path:
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    os.utime(f, (mtime, mtime))
    return f


def test_local_mode_never_touches_the_bucket(gcs, monkeypatch):
    monkeypatch.setenv("CPR_STORAGE_MODE", "local")
    c = machine(gcs / "pc")
    put(gcs / "pc/data", NIFTY, "date\n2026-12-24\n")
    assert c.pull(TODAY) == {} and c.push() == 0 and not (gcs / "gcs").exists()


def test_seed_then_run_keeps_file_times_and_uploads_only_changes(gcs):
    pc, vm = gcs / "pc", gcs / "vm"
    put(pc / "data", NIFTY, "date\n2026-12-24\n", 1_790_000_000)
    put(pc / "data", "market_context/corporate/raw/x.csv", "big")
    put(pc / "data", "prices/summary.json", "{}")
    put(gcs / "gcs/b", "market_data/bhavcopy/nse/BhavCopy_NSE_CM_20261224.csv", "bars")
    put(gcs / "gcs/b", "market_data/trade_model/journal.csv", "the watchlist's")
    assert machine(pc).seed() == 1                                      # no raw files, no prices
    c = machine(vm)
    c.pull(TODAY)
    assert (vm / "data" / NIFTY).stat().st_mtime == 1_790_000_000
    assert (vm / "market/bhavcopy/nse/BhavCopy_NSE_CM_20261224.csv").exists() and not (vm / "market/trade_model").exists()
    put(vm / "data", "recommendations/run.json", "{}")
    put(vm / "data", "prices/eq_daily_2026.csv.gz", "x")
    put(vm / "market", "reference/new.csv", "x")
    fake_gcs.Bucket.uploads.clear()
    c.push()
    assert sorted(fake_gcs.Bucket.uploads) == ["cpr/state/inbox_taken.json", "cpr/state/recommendations/run.json"]
    with pytest.raises(SystemExit, match="already in use"):
        machine(pc).seed()


def test_an_empty_bucket_stops_the_run(gcs):
    with pytest.raises(SystemExit, match="seed"):
        machine(gcs / "vm").pull(TODAY)


def test_inbox_takes_the_later_data_once(gcs):
    pc, vm = gcs / "pc", gcs / "vm"
    fii, spx = "market_context/FII_DII/fii_dii_daily.csv", "market_context/global_indices/sp500.csv"
    put(pc / "data", NIFTY, "date\n2026-12-24\n")
    machine(pc).seed()
    put(pc / "data", fii, "date,x\n2026-12-24,1\n")
    put(pc / "data", spx, "date,x\n2026-12-23,1\n", 1_900_000_000)
    put(pc / "data", MEET, "symbol\nNEW\n", 1_800_000_500)
    assert machine(pc).send_inbox() == 3 and machine(pc).send_inbox() == 0
    put(vm / "data", fii, "date,x\n2026-12-23,1\n", 1_900_000_000)       # touched later, but its data ends earlier
    put(vm / "data", spx, "date,x\n2026-12-24,1\n")                      # the VM is ahead here
    put(vm / "data", MEET, "symbol\nOLD\n", 1_800_000_000)
    assert sorted(machine(vm).pull(TODAY)["inbox"]) == sorted([fii, MEET])
    assert "NEW" in (vm / "data" / MEET).read_text() and (vm / "data" / MEET).stat().st_mtime == 1_800_000_500
    assert machine(vm).pull(TODAY)["inbox"] == []
