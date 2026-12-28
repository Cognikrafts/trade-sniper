#!/usr/bin/env python3
"""Publish a release built by package.py to the deploy bucket, or roll back (needs gcloud, logged in).

    python deploy/release/publish.py --bucket <deploy bucket> [--dir .build/release] [--keep 20]
    python deploy/release/publish.py --bucket <deploy bucket> --rollback <commit>
    python deploy/release/publish.py --bucket <deploy bucket> --list

Layout:  gs://<bucket>/releases/<commit>/{tradelog,watchlist_pipeline,cpr_markov_rl_pipeline,vm}.zip + manifest.json
         gs://<bucket>/releases/current   one line: the commit the VM deploys at its next boot

The pointer is written last, so a half-finished upload never goes live. The VM only reads the pointer at boot
(06:45 on trading days); a running VM keeps its code until then.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
GCLOUD = shutil.which("gcloud") or shutil.which("gcloud.cmd") or "gcloud"
SHA = re.compile(r"^[0-9a-f]{7,40}$")


def gc(*args: str, stdin: str | None = None, check: bool = True) -> str:
    r = subprocess.run([GCLOUD, "storage", *args], input=stdin, capture_output=True, text=True)
    if check and r.returncode != 0:
        sys.exit(f"gcloud storage {' '.join(args)} failed:\n{r.stderr.strip()}")
    return r.stdout if r.returncode == 0 else ""


def releases(bucket: str) -> list[tuple[str, str]]:
    """(created, commit) of every release with a manifest, newest first."""
    out = []
    for line in gc("ls", "-l", f"gs://{bucket}/releases/*/manifest.json", check=False).splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[-1].startswith("gs://"):
            out.append((parts[1], parts[-1].rstrip("/").split("/")[-2]))
    return sorted(out, reverse=True)


def current(bucket: str) -> str:
    return gc("cat", f"gs://{bucket}/releases/current", check=False).strip()


def set_current(bucket: str, commit: str) -> None:
    gc("cp", "-", f"gs://{bucket}/releases/current", stdin=commit + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--dir", default=os.path.join(ROOT, ".build", "release"))
    ap.add_argument("--keep", type=int, default=20, help="releases to keep (the live one is always kept)")
    ap.add_argument("--rollback", metavar="COMMIT", help="point 'current' at an already published release")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--allow-dirty", action="store_true", help="publish a build made from uncommitted changes")
    a = ap.parse_args()

    if a.list:
        live = current(a.bucket)
        for created, commit in releases(a.bucket):
            print(f"{'*' if commit == live else ' '} {commit[:12]}  {created}")
        return

    if a.rollback:
        want = a.rollback.strip().lower()
        if not SHA.match(want):
            sys.exit("--rollback needs a commit hash")
        hits = [c for _, c in releases(a.bucket) if c.startswith(want)]
        if len(hits) != 1:
            sys.exit(f"{'no' if not hits else 'more than one'} published release matches {want}; see --list")
        set_current(a.bucket, hits[0])
        print(f"current -> {hits[0][:12]} (applies at the VM's next boot)")
        return

    with open(os.path.join(a.dir, "manifest.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    if manifest.get("dirty") and not a.allow_dirty:
        sys.exit("this build has uncommitted changes: commit and merge to master (or pass --allow-dirty)")
    commit = manifest["commit"]
    dest = f"gs://{a.bucket}/releases/{commit}/"
    files = [os.path.join(a.dir, b["file"]) for b in manifest["bundles"].values()]
    gc("cp", *files, dest)
    gc("cp", os.path.join(a.dir, "manifest.json"), dest)  # manifest last: a release counts once it is there
    previous = current(a.bucket)
    set_current(a.bucket, commit)
    print(f"published {commit[:12]} ({manifest.get('subject', '')}); previous {previous[:12] or 'none'}")

    old = [c for _, c in releases(a.bucket) if c != commit][max(a.keep - 1, 0):]
    for c in old:
        gc("rm", "-r", f"gs://{a.bucket}/releases/{c}/", check=False)
    if old:
        print(f"removed {len(old)} old release(s)")


if __name__ == "__main__":
    main()
