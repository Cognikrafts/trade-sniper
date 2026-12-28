#!/usr/bin/env python3
"""Build the VM code bundles from the files git tracks (stdlib only).

    python deploy/release/package.py --out .build/release            # what CI runs on master
    python deploy/release/package.py --out .build/release --untracked  # local test: also new, not yet committed files

Writes <out>/tradelog.zip, watchlist_pipeline.zip, cpr_markov_rl_pipeline.zip, vm.zip and manifest.json (commit, subject, date, sha256 per zip).

Only files in git go in, so .env files, data/, .venv and node_modules can't leak (they are gitignored), and a
few patterns are excluded on top as a safety net. The zips are reproducible: sorted entries, fixed timestamps,
modes from git. A bundle whose files did not change keeps the same bytes, so the VM skips rebuilding it.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import subprocess
import sys
import zipfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

# bundle name -> (folder in the repo, paths inside it to leave out)
BUNDLES = {
    "tradelog": ("tradelog", ["deploy/*", "data/*", "*/uploads/*", "*/test_uploads/*"]),
    "watchlist_pipeline": ("watchlist_pipeline", ["data/*", "*.log"]),
    "cpr_markov_rl_pipeline": ("cpr_markov_rl_pipeline", ["data/*", "tests/*", "*.log"]),
    "vm": ("deploy/vm", []),
}
NEVER = [".env", "*.env", "*/.env", "*.pem", "*.key", "credentials*.json", "service-account*.json", "tskey.txt",
         "*/__pycache__/*", "__pycache__/*", "*.pyc", "*.db", "*.sqlite", "*/node_modules/*", "*/.venv/*", ".venv/*"]
EXAMPLES = ["*.env.example", ".env.example"]
FIXED_TIME = (2020, 1, 1, 0, 0, 0)


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout


def files_in(folder: str, untracked: bool) -> dict[str, int]:
    """repo path -> unix mode, for the files git knows in <folder>."""
    out = {}
    for line in git("ls-files", "-s", "--", folder).splitlines():
        meta, path = line.split("\t", 1)
        # git on Windows records no exec bit, so shell scripts are always made executable
        out[path] = 0o755 if meta.split()[0] == "100755" or path.endswith(".sh") else 0o644
    if untracked:
        for path in git("ls-files", "--others", "--exclude-standard", "--", folder).splitlines():
            out.setdefault(path, 0o755 if path.endswith(".sh") else 0o644)
    return out


def excluded(rel: str, extra: list[str]) -> bool:
    name = rel.rsplit("/", 1)[-1]
    if any(fnmatch.fnmatch(name, p) or fnmatch.fnmatch(rel, p) for p in EXAMPLES):
        return False
    return any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(name, p) for p in NEVER + extra)


def build(name: str, out_dir: str, untracked: bool) -> dict:
    folder, extra = BUNDLES[name]
    files = files_in(folder, untracked)
    path = os.path.join(out_dir, f"{name}.zip")
    count, missing = 0, []
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for repo_path in sorted(files):
            rel = repo_path[len(folder) + 1:]
            if excluded(rel, extra):
                continue
            src = os.path.join(ROOT, repo_path)
            if not os.path.isfile(src):  # deleted in the working tree but not committed yet (local runs only)
                missing.append(repo_path)
                continue
            info = zipfile.ZipInfo(rel, FIXED_TIME)
            info.external_attr = (0o100000 | files[repo_path]) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            with open(src, "rb") as fh:
                zf.writestr(info, fh.read())
            count += 1
    if count == 0:
        sys.exit(f"{name}: no files found in {folder}/ (is it committed?)")
    with open(path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    if missing:
        print(f"  {name}: skipped {len(missing)} tracked file(s) missing on disk", file=sys.stderr)
    return {"file": f"{name}.zip", "files": count, "sha256": digest, "bytes": os.path.getsize(path)}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=os.path.join(ROOT, ".build", "release"))
    ap.add_argument("--untracked", action="store_true", help="also pack new files git doesn't track yet (local tests)")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    commit = git("rev-parse", "HEAD").strip()
    dirty = bool(git("status", "--porcelain", "--", *[f for f, _ in BUNDLES.values()]).strip())
    manifest = {
        "commit": commit,
        "short": commit[:7],
        "branch": os.environ.get("GITHUB_REF_NAME") or git("rev-parse", "--abbrev-ref", "HEAD").strip(),
        "subject": git("log", "-1", "--format=%s").strip()[:120],
        "committed": git("log", "-1", "--format=%cI").strip(),
        "dirty": dirty,
        "bundles": {n: build(n, a.out, a.untracked) for n in BUNDLES},
    }
    with open(os.path.join(a.out, "manifest.json"), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(manifest, fh, indent=2)
    for n, b in manifest["bundles"].items():
        print(f"{n:20s} {b['files']:4d} files {b['bytes'] / 1e6:6.2f} MB  {b['sha256'][:12]}")
    print(f"release {manifest['short']} ({manifest['branch']}){' DIRTY working tree' if dirty else ''}: {a.out}")


if __name__ == "__main__":
    main()
