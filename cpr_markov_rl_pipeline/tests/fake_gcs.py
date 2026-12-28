"""A folder that behaves like the parts of google.cloud.storage this pipeline uses. For the tests, and for trying the
container without a cloud login:  FAKE_GCS_ROOT=/fake PYTHONPATH=/work/cpr_markov_rl_pipeline/tests:... (sitecustomize)."""
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path


class Blob:
    def __init__(self, bucket, name):
        self.bucket, self.name, self.metadata = bucket, name, None
        self.path, self.meta = bucket.root / name, bucket.root / ".meta" / (name + ".json")
        if self.path.is_file():
            st = self.path.stat()
            self.size, self.updated = st.st_size, datetime.fromtimestamp(st.st_mtime, timezone.utc)
            if self.meta.exists():
                self.metadata = json.loads(self.meta.read_text())

    def exists(self):
        return self.path.is_file()

    def upload_from_filename(self, f):
        for p in (self.path, self.meta):
            p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(f, self.path)
        self.meta.write_text(json.dumps(self.metadata or {}))
        self.bucket.uploads.append(self.name)

    def download_to_filename(self, f):
        shutil.copyfile(self.path, f)

    def download_as_bytes(self, timeout=None):
        return self.path.read_bytes()


class Bucket:
    uploads: list = []

    def __init__(self, name):
        self.root = Path(os.environ["FAKE_GCS_ROOT"]) / name

    def blob(self, name):
        return Blob(self, name)

    def get_blob(self, name, timeout=None):
        b = Blob(self, name)
        return b if b.exists() else None


class Client:
    def bucket(self, name):
        return Bucket(name)

    def list_blobs(self, name, prefix="", max_results=None):
        b = Bucket(name)
        start = b.root / prefix.rsplit("/", 1)[0] if "/" in prefix else b.root
        for f in sorted(start.rglob("*")):
            rel = f.relative_to(b.root).as_posix()
            if f.is_file() and rel.startswith(prefix) and not rel.startswith(".meta/"):
                yield Blob(b, rel)
