"""Storage backends.

LocalStorage: data_root/market_data is the only copy. Pull/push do nothing.
GcsStorage:   gs://<bucket>/<prefix>/market_data is the source of truth; data_root/market_data is a working cache.
              pull()  downloads what a run needs (rules in pipeline.yaml storage.gcs.pull)
              push()  uploads every file created or changed since the last pull/push

File modification times are kept across the round trip (object metadata "goog-reserved-file-mtime", the same key
gsutil/gcloud use), because the step scripts decide cache freshness from file mtimes.
"""
from __future__ import annotations

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

log = logging.getLogger("pipeline.storage")

MTIME_KEY = "goog-reserved-file-mtime"
DATE_RX = re.compile(r"(\d{4})-?(\d{2})-?(\d{2})")
SKIP_NAMES = {".DS_Store", "Thumbs.db"}
WORKERS = 16


def path_date(rel: str, first_segment_only: bool = False) -> date | None:
    """Date carried by a relative path (first segment that holds YYYY-MM-DD or YYYYMMDD)."""
    parts = rel.split("/")[:1] if first_segment_only else rel.split("/")
    for part in parts:
        for m in DATE_RX.finditer(part):
            try:
                d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue
            if 1990 <= d.year <= 2100:
                return d
    return None


def keep(rel_in_rule: str, rule: dict, run_date: date) -> bool:
    kd = rule.get("keep_days")
    if kd is None:
        return True
    d = path_date(rel_in_rule, first_segment_only=bool(rule.get("dated_folders_only")))
    return d is not None and run_date - timedelta(days=int(kd)) <= d <= run_date


class LocalStorage:
    kind = "local"

    def __init__(self, market_data: Path):
        self.root = market_data
        self.root.mkdir(parents=True, exist_ok=True)

    def describe(self) -> str:
        return f"local folder {self.root}"

    def pull(self, rules, run_date: date, only: str | None = None) -> int:
        return 0

    def push(self) -> int:
        return 0

    def exists(self, rel: str) -> bool:
        return (self.root / rel).exists()

    def any_under(self, rel_prefix: str) -> bool:
        p = self.root / rel_prefix
        return p.exists() and any(p.rglob("*"))

    def put_text(self, rel: str, text: str) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def mark_synced(self) -> None:
        pass


class GcsStorage:
    kind = "gcs"

    def __init__(self, market_data: Path, bucket: str, prefix: str = ""):
        try:
            from google.cloud import storage                      # noqa: WPS433 (optional dependency)
        except ImportError as e:                                  # pragma: no cover
            raise SystemExit("google-cloud-storage is not installed: pip install -r requirements.txt") from e
        if not bucket or bucket == "your-bucket-name":
            raise SystemExit("Set storage.gcs.bucket in config/pipeline.yaml (or WATCHLIST_GCS_BUCKET).")
        self.root = market_data
        self.root.mkdir(parents=True, exist_ok=True)
        self.client = storage.Client()
        self.bucket = self.client.bucket(bucket)
        self.bucket_name = bucket
        self.base = (prefix.strip("/") + "/" if prefix.strip("/") else "") + "market_data/"
        self._snapshot: dict[str, tuple[int, int]] = {}

    def describe(self) -> str:
        return f"gs://{self.bucket_name}/{self.base} (cache {self.root})"

    # ---------------------------------------------------------------- helpers
    def _blob_name(self, rel: str) -> str:
        return self.base + rel.replace("\\", "/")

    def _local_state(self) -> dict[str, tuple[int, int]]:
        out = {}
        for p in self.root.rglob("*"):
            if p.is_file() and p.name not in SKIP_NAMES:
                st = p.stat()
                out[p.relative_to(self.root).as_posix()] = (st.st_size, int(st.st_mtime))
        return out

    def mark_synced(self) -> None:
        """Everything on disk right now counts as already in the bucket."""
        self._snapshot = self._local_state()

    def _list(self, rel_prefix: str):
        return self.client.list_blobs(self.bucket_name, prefix=self._blob_name(rel_prefix))

    def _list_dated_folders(self, rel_prefix: str, run_date: date, keep_days: int) -> list[str]:
        """Children 'YYYY-MM-DD/' directly under rel_prefix, within keep_days of run_date (one listing call)."""
        it = self.client.list_blobs(self.bucket_name, prefix=self._blob_name(rel_prefix), delimiter="/")
        for _ in it.pages:
            pass
        out = []
        for pfx in sorted(it.prefixes):
            name = pfx[len(self._blob_name(rel_prefix)):].rstrip("/")
            d = path_date(name, first_segment_only=True)
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", name) and d and run_date - timedelta(days=keep_days) <= d <= run_date:
                out.append(rel_prefix + name + "/")
        return out

    def _download(self, blob) -> bool:
        rel = blob.name[len(self.base):]
        if not rel or rel.endswith("/"):
            return False
        dest = self.root / rel
        mtime = None
        if blob.metadata and blob.metadata.get(MTIME_KEY):
            try:
                mtime = int(float(blob.metadata[MTIME_KEY]))
            except ValueError:
                mtime = None
        if mtime is None and blob.updated:
            mtime = int(blob.updated.timestamp())
        if dest.exists():
            st = dest.stat()
            if st.st_size == blob.size and (mtime is None or abs(int(st.st_mtime) - mtime) <= 1):
                return False                                        # already up to date
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        blob.download_to_filename(str(tmp))
        os.replace(tmp, dest)
        if mtime is not None:
            os.utime(dest, (mtime, mtime))
        return True

    def _upload(self, rel: str) -> None:
        p = self.root / rel
        blob = self.bucket.blob(self._blob_name(rel))
        blob.metadata = {MTIME_KEY: str(int(p.stat().st_mtime))}
        blob.upload_from_filename(str(p))

    # ---------------------------------------------------------------- API
    def pull(self, rules, run_date: date, only: str | None = None) -> int:
        """Download per the pull rules. only='reference/' limits to rules whose path starts with that."""
        blobs = {}
        for rule in rules:
            path = rule.get("path", "")
            if only is not None and not path.startswith(only):
                continue
            if rule.get("dated_folders_only") and rule.get("keep_days") is not None:
                for folder in self._list_dated_folders(path, run_date, int(rule["keep_days"])):
                    for b in self._list(folder):
                        blobs[b.name] = b
                continue
            for b in self._list(path):
                rel_in_rule = b.name[len(self._blob_name(path)):]
                if keep(rel_in_rule, rule, run_date):
                    blobs[b.name] = b
        with ThreadPoolExecutor(WORKERS) as ex:
            n = sum(ex.map(self._download, blobs.values()))
        log.info("pull%s: %d objects matched, %d downloaded", f" [{only}]" if only else "", len(blobs), n)
        self.mark_synced()
        return n

    def push(self) -> int:
        now = self._local_state()
        changed = [rel for rel, st in now.items() if self._snapshot.get(rel) != st and not rel.endswith(".part")]
        if changed:
            with ThreadPoolExecutor(WORKERS) as ex:
                list(ex.map(self._upload, changed))
            log.info("push: %d files uploaded to gs://%s/%s", len(changed), self.bucket_name, self.base)
        self._snapshot = now
        return len(changed)

    def exists(self, rel: str) -> bool:
        return self.bucket.blob(self._blob_name(rel)).exists()

    def any_under(self, rel_prefix: str) -> bool:
        return any(True for _ in self.client.list_blobs(self.bucket_name, prefix=self._blob_name(rel_prefix),
                                                       max_results=1))

    def put_text(self, rel: str, text: str) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        self._upload(rel)
        self._snapshot[rel] = (p.stat().st_size, int(p.stat().st_mtime))


def make_storage(settings) -> LocalStorage | GcsStorage:
    if settings.mode == "local":
        return LocalStorage(settings.market_data)
    if settings.mode == "gcs":
        g = settings.section("storage").get("gcs") or {}
        return GcsStorage(settings.market_data, g.get("bucket", ""), g.get("prefix", "") or "")
    raise SystemExit(f"storage.mode must be 'local' or 'gcs', got {settings.mode!r}")
