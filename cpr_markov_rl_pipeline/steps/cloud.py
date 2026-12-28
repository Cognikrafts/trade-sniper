"""
Google Cloud Storage for the CPR pipeline, the same way watchlist_pipeline uses it: on the VM the bucket is the source
of truth and the disk a working copy; on the PC everything stays local.

One bucket, next to the watchlist's data and never inside it (settings: `storage` in config/daily.yaml):
    market_data/    the watchlist's own data: only read here (bhavcopies, holidays, FII/DII, news)
    cpr/state/      this pipeline's data: market files, the study's regime table, the lists, the paper log. The VM
                    reads it before a run and writes back what changed. Prices and the panel are not stored: the VM's
                    disk keeps them, and a new disk rebuilds them from the bhavcopies
    cpr/inbox/      what the PC downloaded from sites that may refuse a cloud machine. The PC writes, the VM reads

    python steps/cloud.py seed      # PC, once: upload this folder's data as the VM's starting state
    python steps/cloud.py inbox     # PC, daily: upload the files listed under storage.inbox
    python steps/cloud.py show      # what the bucket holds

Environment (wins over the config): CPR_STORAGE_MODE local|gcs, CPR_GCS_BUCKET, CPR_GCS_PREFIX.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import logging
import os
import shutil
import sys
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import yaml

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "steps"))
sys.path.insert(0, str(HERE.parent / "watchlist_pipeline" / "pipeline"))
import net  # noqa: E402
from storage import GcsStorage  # noqa: E402  (the watchlist's: keeps file times, uploads only what changed)

log = logging.getLogger("cloud")


def matches(rel: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel, p) for p in patterns)


class Folder(GcsStorage):
    """gs://<bucket>/<base> <-> a local folder, limited to the files that match `keep` and not `skip`."""

    def __init__(self, root: Path, bucket: str, base: str, keep: list[str], skip: list[str] = ()):
        super().__init__(root, bucket)
        self.base, self.keep, self.skip = base.strip("/") + "/", list(keep), list(skip)

    def wanted(self, rel: str) -> bool:
        return matches(rel, self.keep) and not matches(rel, self.skip)

    def _local_state(self):
        return {rel: st for rel, st in super()._local_state().items() if self.wanted(rel)}

    def _list(self, rel_prefix):
        return [b for b in super()._list(rel_prefix) if self.wanted(b.name[len(self.base):])]


class Cloud:
    """The three places in the bucket. mode 'local' = every method does nothing."""

    def __init__(self, cfg: dict, root: Path = HERE / "data", market: Path | None = None):
        s = cfg.get("storage") or {}
        self.cfg, self.root = s, root
        self.market = market or (HERE / cfg["market_data"]).resolve()
        self.mode = os.environ.get("CPR_STORAGE_MODE") or s.get("mode", "local")
        if self.mode not in ("local", "gcs"):
            raise SystemExit(f"storage.mode must be local or gcs, not {self.mode!r}")
        self.bucket = os.environ.get("CPR_GCS_BUCKET") or s.get("bucket", "")
        self.prefix = (os.environ.get("CPR_GCS_PREFIX") or s.get("prefix", "cpr")).strip("/")
        self._state = None

    @property
    def on(self) -> bool:
        return self.mode == "gcs"

    def state(self) -> Folder:
        if self._state is None:
            self._state = Folder(self.root, self.bucket, f"{self.prefix}/state", self.cfg["state"], self.cfg["skip"])
        return self._state

    def inbox(self) -> Folder:
        return Folder(self.root / "inbox", self.bucket, f"{self.prefix}/inbox", self.cfg["inbox"])

    # ------------------------------------------------------------------ the VM's run
    def pull(self, today: date) -> dict:
        """Before a run: this pipeline's state, and the watchlist's bhavcopies and holiday list (read only)."""
        if not self.on:
            return {}
        n = self.state().pull([{"path": ""}], today)
        if not (self.root / self.cfg["seed_file"]).exists():
            raise SystemExit(f"gs://{self.bucket}/{self.prefix}/state/ has no data yet: run `python steps/cloud.py seed` "
                             "once on the PC")
        wl = Folder(self.market, self.bucket, "market_data", ["bhavcopy/nse/BhavCopy_NSE_CM_*.csv", "reference/*"])
        m = wl.pull([{"path": "bhavcopy/nse/"}, {"path": "reference/"}], today)
        return {"state": n, "watchlist": m, "inbox": self.take_inbox(today)}

    def push(self) -> int:
        """After a run, also a failed one: upload the changed files."""
        return self.state().push() if self.on else 0

    def take_inbox(self, today: date) -> list[str]:
        """Copy the PC's files over ours where the PC has the later data. Each upload is looked at once."""
        box, seen_f = self.inbox(), self.root / "inbox_taken.json"
        box.pull([{"path": ""}], today)
        seen = json.loads(seen_f.read_text(encoding="utf-8")) if seen_f.exists() else {}
        taken = []
        for f in sorted(p for p in box.root.rglob("*") if p.is_file() and box.wanted(p.relative_to(box.root).as_posix())):
            rel, stamp = f.relative_to(box.root).as_posix(), int(f.stat().st_mtime)
            if seen.get(rel) == stamp:
                continue
            seen[rel] = stamp
            if newer(f, self.root / rel):
                (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
                tmp = (self.root / rel).with_suffix(".tmp")
                shutil.copy2(f, tmp)                         # with its time: the age checks read it
                tmp.replace(self.root / rel)
                taken.append(rel)
        self.root.mkdir(parents=True, exist_ok=True)
        seen_f.write_text(json.dumps(seen, indent=1), encoding="utf-8")
        return taken

    # ------------------------------------------------------------------ the PC
    def send_inbox(self) -> int:
        """Upload the inbox files that differ from what is there."""
        box = Folder(self.root, self.bucket, f"{self.prefix}/inbox", self.cfg["inbox"])
        return upload_changed(box)

    def seed(self, again: bool = False) -> int:
        """Upload the whole starting state. Refused once the VM has its own (its paper log would be overwritten)."""
        st = self.state()
        if st.exists("recommendations/run.json") and not again:
            raise SystemExit(f"gs://{self.bucket}/{st.base} is already in use. --again replaces its files with this PC's.")
        return upload_changed(st)


def upload_changed(folder: Folder) -> int:
    """Everything local that the bucket lacks or has in another size or with another file time."""
    there = {b.name[len(folder.base):]: (b.size, int(float((b.metadata or {}).get("goog-reserved-file-mtime", 0))))
             for b in folder._list("")}
    folder._snapshot = {rel: st for rel, st in folder._local_state().items() if there.get(rel) == st}
    return folder.push()


def newer(new: Path, old: Path) -> bool:
    """The later last `date` wins; when that is equal, or there is no such column, the later file time."""
    if not old.exists():
        return True
    if new.suffix == ".csv":
        a, b = (pd.read_csv(f, dtype=str) for f in (new, old))
        if "date" in a and "date" in b:
            if a["date"].max() != b["date"].max():
                return a["date"].max() > b["date"].max()
    return new.stat().st_mtime > old.stat().st_mtime + 1


def main() -> int:
    ap = argparse.ArgumentParser(description="The CPR pipeline's data in Google Cloud Storage")
    ap.add_argument("what", choices=["seed", "inbox", "show"])
    ap.add_argument("--again", action="store_true", help="seed: replace a state that is already in use")
    a = ap.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    c = Cloud(yaml.safe_load((HERE / "config/daily.yaml").read_text(encoding="utf-8")))
    if a.what == "show":
        for part in ("state", "inbox"):
            blobs = list(Folder(c.root, c.bucket, f"{c.prefix}/{part}", ["*"])._list(""))
            print(f"gs://{c.bucket}/{c.prefix}/{part}/: {len(blobs)} files, {sum(b.size for b in blobs) / 1e6:.1f} MB")
            for b in sorted(blobs, key=lambda b: b.updated)[-8:]:
                print(f"  {b.updated.astimezone(net.IST):%d-%b %H:%M}  {b.size / 1e6:7.2f} MB  {b.name}")
        return 0
    n = c.seed(a.again) if a.what == "seed" else c.send_inbox()
    print(f"{datetime.now(net.IST):%H:%M:%S} {a.what}: {n} file(s) uploaded to gs://{c.bucket}/{c.prefix}/"
          f"{'state' if a.what == 'seed' else 'inbox'}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
