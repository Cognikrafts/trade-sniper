"""Phase 2: watchlist intake (docs/WATCHLIST_SPEC.md)."""
import json
import os
from datetime import date

import pytest

from agent_trader.agents import reference
from agent_trader.agents.watchlist import DirSource, WatchlistIntake, check_master, parse
from tests.conftest import MON, ist, write_snapshot

HEADER = ("symbol,isin,sector,theme,status,score,pe,pe_basis,pe_5y_median,pe_data_date,"
          "next_results_date,last_results_date,note\n")
GOOD = HEADER + (
    "HDFCBANK,INE040A01034,BANK,CREDIT,ACTIVE,0.82,17.4,FWD,19.1,2026-11-20,2027-01-18,2026-10-18,\n"
    "TATAPOWER,INE245A01021,POWER,AI_CAPEX,ACTIVE,0.74,28.9,TTM,26.0,2026-11-20,2027-02-05,2026-11-07,\n"
    "INFY,INE009A01021,IT,DIGITAL,FREEZE,0.40,22.0,FWD,24.5,2026-11-20,2027-01-15,2026-10-16,valuation stretched\n")


@pytest.fixture
def root(tmp_path):
    return str(tmp_path / "bucket")


@pytest.fixture
def refdir(tmp_path):
    d = str(tmp_path / "refdata")
    write_snapshot(d, MON)
    return d


@pytest.fixture
def intake(db, clock, alerts, params, root, refdir):
    return WatchlistIntake(db, clock, alerts, params, DirSource(root), reference.master_loader(refdir, clock))


def drop(root, name, text):
    os.makedirs(os.path.join(root, "inbox"), exist_ok=True)
    with open(os.path.join(root, "inbox", name), "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


def listdir(root, sub):
    p = os.path.join(root, sub)
    out = []
    for dp, _, fs in os.walk(p):
        out += [os.path.relpath(os.path.join(dp, f), root).replace("\\", "/") for f in fs]
    return sorted(out)


# ----------------------------------------------------------------- parse --
def test_parse_good_file(params):
    p = parse(GOOD.encode(), params["watchlist"]["max_items"])
    assert p.errors == [] and len(p.items) == 3
    it = p.items["INE040A01034"]
    assert (it["symbol"], it["status"], it["score"], it["pe"], it["pe_basis"]) == ("HDFCBANK", "ACTIVE", 0.82, 17.4, "FWD")
    assert p.items["INE009A01021"]["note"] == "valuation stretched"


def test_parse_bom_lowercase_and_minimal_columns(params):
    raw = "\ufeffSymbol,ISIN,Sector,Theme,Status,Score\nhdfcbank,ine040a01034,bank,credit,active,1\n".encode()
    p = parse(raw, 200)
    assert p.errors == [] and p.items["INE040A01034"]["symbol"] == "HDFCBANK"
    assert any("E3 fails" in w for w in p.warnings)            # no P/E -> accepted, warned


@pytest.mark.parametrize("row,needle", [
    ("HDFCBANK,INE040A0103X,BANK,CREDIT,ACTIVE,1,,,,,,,", "bad ISIN"),
    ("HDFCBANK,INE040A01034,BANK,CREDIT,BUY,1,,,,,,,", "status 'BUY'"),
    ("HDFCBANK,INE040A01034,bank sector,CREDIT,ACTIVE,1,,,,,,,", "sector"),
    ("HDFCBANK,INE040A01034,BANK,CREDIT,ACTIVE,high,,,,,,,", "score 'high'"),
    ("HDFCBANK,INE040A01034,BANK,CREDIT,ACTIVE,1,17,XYZ,19,2026-11-20,,,", "pe_basis"),
    ("HDFCBANK,INE040A01034,BANK,CREDIT,ACTIVE,1,17,FWD,19,,,,", "pe given without"),
    ("HDFCBANK,INE040A01034,BANK,CREDIT,ACTIVE,1,,,,,2027-13-01,,", "next_results_date"),
    ("HDFCBANK,INE040A01034,BANK,CREDIT,ACTIVE,,,,,,,,", "score is required"),
    ("HDFCBANK,INE040A01034,BANK,CREDIT,ACTIVE,nan,,,,,,,", "finite"),
])
def test_parse_row_errors(row, needle):
    p = parse((HEADER + row + "\n").encode(), 200)
    assert any(needle in e for e in p.errors), p.errors


def test_parse_structural_errors():
    assert "missing required columns" in parse(b"symbol,isin\nA,INE040A01034\n", 200).errors[0]
    assert parse(b"", 200).errors == ["file is empty"]
    assert parse(HEADER.encode(), 200).errors == ["no data rows"]
    dup = HEADER + "A,INE040A01034,B,C,ACTIVE,1,,,,,,,\nB,INE040A01034,B,C,ACTIVE,1,,,,,,,\n"
    assert any("duplicate ISIN" in e for e in parse(dup.encode(), 200).errors)
    many = HEADER + "".join(f"S{i},INE{i:06d}A0101{i % 10},B,C,ACTIVE,1,,,,,,,\n" for i in range(3))
    assert any("rows > maximum 2" in e for e in parse(many.encode(), 2).errors)
    assert parse(b"\xff\xfe\x00bad", 200).errors == ["file is not UTF-8"]


def test_check_master():
    items = {"INE040A01034": {"symbol": "HDFCBANK"}, "INE002A01018": {"symbol": "WRONG"},
             "INE111A01011": {"symbol": "TATAPOWER"}}
    master = {"INE040A01034": {"symbol": "HDFCBANK"}, "INE002A01018": {"symbol": "RELIANCE"},
              "INE245A01021": {"symbol": "TATAPOWER"}}
    errs, checked = check_master(items, master)
    assert checked and len(errs) == 2
    assert any("belongs to symbol RELIANCE" in e for e in errs)
    assert any("symbol TATAPOWER has ISIN INE245A01021" in e for e in errs)
    assert check_master(items, None) == ([], False)


# ---------------------------------------------------------------- intake --
def test_accept_moves_file_versions_and_alerts(intake, root, db, alerts):
    drop(root, "watchlist_2026-11-20.csv", GOOD)
    [r] = intake.poll()
    assert r["status"] == "ACCEPTED" and r["version"] == 1
    assert r["diff"] == {"added": ["HDFCBANK", "INFY", "TATAPOWER"], "removed": [], "status_changed": []}
    assert listdir(root, "inbox") == []
    assert listdir(root, "accepted") == ["accepted/2026/20261123T080000_watchlist_2026-11-20.csv"]
    wl = intake.latest()
    assert wl["as_of"] == "2026-11-20" and set(wl["items"]) == {"INE040A01034", "INE245A01021", "INE009A01021"}
    assert any("WATCHLIST_ACCEPTED" in s for s in alerts.sent)


def test_reject_keeps_previous_and_writes_errors(intake, root, alerts):
    drop(root, "watchlist_2026-11-20.csv", GOOD)
    intake.poll()
    drop(root, "watchlist_2026-11-21.csv", HEADER + "BAD,XX,B,C,ACTIVE,1,,,,,,,\n")
    [r] = intake.poll()
    assert r["status"] == "REJECTED"
    files = listdir(root, "rejected")
    assert len(files) == 2 and files[1].endswith(".errors.txt")
    with open(os.path.join(root, files[1]), encoding="utf-8") as fh:
        assert "bad ISIN" in fh.read()
    assert intake.latest()["version"] == 1                       # previous list still in force
    assert any("WATCHLIST_REJECTED" in s for s in alerts.sent)


def test_master_mismatch_rejects(intake, root):
    drop(root, "watchlist_2026-11-20.csv", HEADER + "HDFCBANK,INE002A01018,BANK,CREDIT,ACTIVE,1,,,,,,,\n")
    [r] = intake.poll()
    assert r["status"] == "REJECTED" and "belongs to symbol RELIANCE" in r["errors"][0]


def test_master_unavailable_accepts_with_pending_flag(db, clock, alerts, params, root, tmp_path):
    intake = WatchlistIntake(db, clock, alerts, params, DirSource(root),
                             reference.master_loader(str(tmp_path / "none"), clock))
    drop(root, "watchlist_2026-11-20.csv", GOOD)
    [r] = intake.poll()
    assert r["status"] == "ACCEPTED" and "master_pending" in intake.latest()["warnings"]


def test_bad_file_name_and_future_date(intake, root):
    drop(root, "my list.csv", GOOD)
    drop(root, "watchlist_2026-12-01.csv", GOOD.replace("0.82", "0.83"))
    res = {r["file"]: r for r in intake.poll()}
    assert res["my list.csv"]["status"] == "REJECTED" and "must be watchlist_YYYY-MM-DD.csv" in res["my list.csv"]["errors"][0]
    assert "in the future" in res["watchlist_2026-12-01.csv"]["errors"][0]


def test_duplicate_upload_ignored(intake, root):
    drop(root, "watchlist_2026-11-20.csv", GOOD)
    intake.poll()
    drop(root, "watchlist_2026-11-20.csv", GOOD)
    [r] = intake.poll()
    assert r["status"] == "DUPLICATE" and r["version"] == 1
    assert intake.latest()["version"] == 1


def test_diff_and_stale_warning(intake, root, clock):
    drop(root, "watchlist_2026-11-20.csv", GOOD)
    intake.poll()
    nxt = GOOD.replace("INFY,INE009A01021,IT,DIGITAL,FREEZE", "INFY,INE009A01021,IT,DIGITAL,EXIT")
    nxt = "\n".join(line for line in nxt.splitlines() if not line.startswith("TATAPOWER")) + "\n"
    nxt += "RELIANCE,INE002A01018,ENERGY,OIL,ACTIVE,0.5,,,,,,,\n"
    clock.set(ist(2026, 11, 23, 12, 0))
    drop(root, "watchlist_2026-10-01.csv", nxt)                   # 53 days old: accepted but stale
    [r] = intake.poll()
    assert r["diff"] == {"added": ["RELIANCE"], "removed": ["TATAPOWER"], "status_changed": ["INFY:FREEZE->EXIT"]}
    assert any("stale on arrival" in w for w in r["warnings"])


def test_effective_from_next_plan(intake, root, clock):
    drop(root, "watchlist_2026-11-20.csv", GOOD)
    intake.poll()                                                  # submitted 08:00
    clock.set(ist(2026, 11, 23, 9, 0))
    drop(root, "watchlist_2026-11-23.csv", GOOD.replace("0.82", "0.90"))
    intake.poll()                                                  # submitted 09:00 (after PLAN started)
    plan_start = ist(2026, 11, 23, 8, 30)
    assert intake.latest(effective_before=plan_start)["version"] == 1
    assert intake.latest()["version"] == 2
    assert intake.age_days(intake.latest(), date(2026, 11, 30)) == 7


def test_one_bad_file_does_not_block_others(intake, root, monkeypatch):
    drop(root, "watchlist_2026-11-19.csv", GOOD)
    drop(root, "watchlist_2026-11-20.csv", GOOD.replace("0.82", "0.85"))
    real = intake.src.read

    def flaky(name):
        if name.endswith("11-19.csv"):
            raise OSError("disk hiccup")
        return real(name)

    monkeypatch.setattr(intake.src, "read", flaky)
    res = intake.poll()
    assert [r["file"] for r in res] == ["watchlist_2026-11-20.csv"]
    assert intake.db.one("SELECT code FROM incidents WHERE code='WATCHLIST_INTAKE_ERROR'")


class FakeBucket:
    def __init__(self):
        self.objects, self.moves = {}, []

    def list(self, prefix):
        return [{"name": n} for n in sorted(self.objects) if n.startswith(prefix)]

    def read(self, name):
        return self.objects[name]

    def write(self, name, data):
        self.objects[name] = data

    def move(self, src, dst):
        self.objects[dst] = self.objects.pop(src)
        self.moves.append((src, dst))


def test_gcs_source(db, clock, alerts, params, refdir):
    from agent_trader.agents.watchlist import GcsSource
    b = FakeBucket()
    b.objects["inbox/"] = b""                                       # folder placeholder object
    b.objects["inbox/watchlist_2026-11-20.csv"] = GOOD.encode()
    intake = WatchlistIntake(db, clock, alerts, params, GcsSource(b), reference.master_loader(refdir, clock))
    [r] = intake.poll()
    assert r["status"] == "ACCEPTED"
    assert b.moves == [("inbox/watchlist_2026-11-20.csv", "accepted/2026/20261123T080000_watchlist_2026-11-20.csv")]
    diff = json.loads(db.one("SELECT diff_json FROM watchlists")["diff_json"])
    assert diff["added"] == ["HDFCBANK", "INFY", "TATAPOWER"]
