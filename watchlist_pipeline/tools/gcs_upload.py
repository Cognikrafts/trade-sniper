"""
Copy local files or folders into the pipeline's GCS bucket (under market_data/), keeping file modification times.

Usage (from the watchlist_pipeline/ folder; bucket/prefix come from config/pipeline.yaml or WATCHLIST_GCS_BUCKET):
    # a new year's holiday list
    python tools/gcs_upload.py NSE_holidays_2027.csv --to reference/holidays/
    # the whole reference folder (EQUITY_L.csv, ind_*.csv, holidays/ ...)
    python tools/gcs_upload.py data/market_data/reference --to reference/
    # seed the bucket with existing local data (bhavcopy history, caches) so the bootstrap downloads less
    python tools/gcs_upload.py data/market_data/bhavcopy --to bhavcopy/
    python tools/gcs_upload.py data/market_data/raw --to raw/
    # see what would be copied
    python tools/gcs_upload.py data/market_data/reference --to reference/ --dry-run

Plain gcloud works too (file times are then not kept, which only matters for the raw/ caches):
    gcloud storage cp NSE_holidays_2027.csv gs://<bucket>/market_data/reference/holidays/
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.settings import Settings  # noqa: E402
from pipeline.storage import MTIME_KEY  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="Upload local files/folders into gs://<bucket>/<prefix>/market_data/<to>")
    ap.add_argument("sources", nargs="+", help="local files or folders")
    ap.add_argument("--to", required=True, help="destination under market_data/, e.g. reference/ or reference/holidays/")
    ap.add_argument("--bucket", help="override the bucket from pipeline.yaml")
    ap.add_argument("--prefix", help="override the prefix from pipeline.yaml")
    ap.add_argument("--skip-existing", action="store_true", help="do not overwrite objects that already exist")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    g = Settings.load().section("storage").get("gcs") or {}
    bucket_name = a.bucket or g.get("bucket")
    prefix = (a.prefix if a.prefix is not None else g.get("prefix", "")) or ""
    if not bucket_name or bucket_name == "your-bucket-name":
        sys.exit("No bucket: set storage.gcs.bucket in config/pipeline.yaml, WATCHLIST_GCS_BUCKET, or --bucket")
    base = (prefix.strip("/") + "/" if prefix.strip("/") else "") + "market_data/"
    dest = a.to.strip("/").replace("\\", "/")
    dest = dest + "/" if dest else ""

    jobs = []
    for s in a.sources:
        p = Path(s)
        if p.is_file():
            jobs.append((p, base + dest + p.name))
        elif p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and not f.name.endswith(".part"):
                    jobs.append((f, base + dest + f.relative_to(p).as_posix()))
        else:
            sys.exit(f"Not found: {p}")
    if not jobs:
        sys.exit("Nothing to upload.")

    if a.dry_run:
        for f, name in jobs[:50]:
            print(f"{f}  ->  gs://{bucket_name}/{name}")
        if len(jobs) > 50:
            print(f"... and {len(jobs) - 50} more")
        print(f"{len(jobs)} files")
        return 0

    from google.cloud import storage
    client = storage.Client()
    bucket = client.bucket(bucket_name)
    existing = set()
    if a.skip_existing:
        existing = {b.name for b in client.list_blobs(bucket_name, prefix=base + dest)}

    def up(job):
        f, name = job
        if name in existing:
            return 0
        blob = bucket.blob(name)
        blob.metadata = {MTIME_KEY: str(int(f.stat().st_mtime))}
        blob.upload_from_filename(str(f))
        return 1

    with ThreadPoolExecutor(16) as ex:
        n = sum(ex.map(up, jobs))
    print(f"Uploaded {n} of {len(jobs)} files to gs://{bucket_name}/{base}{dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
