"""Content-addressed, gzip, atomic raw archive. Keep every XBRL forever -> you can always re-parse."""
from __future__ import annotations
import gzip
import hashlib
import os


class RawStore:
    def __init__(self, root: str):
        self.root = root
        os.makedirs(root, exist_ok=True)

    def _path(self, sha: str) -> str:
        return os.path.join(self.root, sha[:2], sha[2:4], f"{sha}.xml.gz")

    def save(self, data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        p = self._path(sha)
        if not os.path.exists(p):
            os.makedirs(os.path.dirname(p), exist_ok=True)
            tmp = p + ".tmp"
            with gzip.open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, p)       # atomic: never a half-written file
        return sha

    def load(self, sha: str) -> bytes:
        with gzip.open(self._path(sha), "rb") as fh:
            data = fh.read()
        if hashlib.sha256(data).hexdigest() != sha:
            raise IOError(f"raw file corrupted: {sha}")
        return data
