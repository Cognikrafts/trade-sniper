"""Recreate every file stored in code_file.md. Needs only Python 3.8 or later.

    python parser.py --list                      show what is inside, write nothing
    python parser.py --out D:\\trading            recreate the files under D:\\trading
    python parser.py --out D:\\trading --force    also replace files that are different there

Each file is checked against its saved checksum before anything is written.
"""
import argparse
import hashlib
import re
from pathlib import Path

FENCE = "`" * 6
MARKER = re.compile(r"<!-- FILE: (.+) \| SHA256: ([0-9a-f]{64}) -->")


def read_files(text):
    """[(path, content, checksum matches)]"""
    lines, out, i = text.split("\n"), [], 0
    while i < len(lines):
        found = MARKER.fullmatch(lines[i].strip())
        i += 1
        if not found:
            continue
        path, saved = found.groups()
        if i >= len(lines) or not lines[i].startswith(FENCE):
            raise SystemExit(f"No code block found after the marker for {path}")
        try:
            end = lines.index(FENCE, i + 1)
        except ValueError:
            raise SystemExit(f"The code block for {path} is not closed: is the file cut off?")
        content = "\n".join(lines[i + 1:end]) + "\n"
        out.append((path, content, hashlib.sha256(content.encode("utf-8")).hexdigest() == saved))
        i = end + 1
    return out


def main():
    ap = argparse.ArgumentParser(description="Recreate the files stored in strategy.md")
    ap.add_argument("source", nargs="?", default=str(Path(__file__).with_name("strategy.md")))
    ap.add_argument("--out", default=".", help="folder to create the files in (default: here)")
    ap.add_argument("--list", action="store_true", help="show the files, write nothing")
    ap.add_argument("--force", action="store_true", help="replace existing files that differ")
    args = ap.parse_args()

    files = read_files(Path(args.source).read_text(encoding="utf-8-sig"))
    if not files:
        raise SystemExit("No files found in " + args.source)
    root = Path(args.out).resolve()
    damaged, existing = [], []
    for path, content, ok in files:
        target = (root / path).resolve()
        if root not in target.parents:
            raise SystemExit(f"Unsafe path, nothing written: {path}")
        if not ok:
            damaged.append(path)
        if target.exists() and target.read_bytes() != content.encode("utf-8"):
            existing.append(path)
        if args.list:
            print(f"{'ok     ' if ok else 'DAMAGED'}  {path}")
    if damaged:
        raise SystemExit("Changed since code_file.md was made, nothing written: " + ", ".join(damaged))
    if args.list:
        return
    if existing and not args.force:
        raise SystemExit("Already there with different content, nothing written: "
                         + ", ".join(existing) + "\nUse --force to replace them.")
    for path, content, _ in files:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))           # keeps Linux line endings for the VM
    print(f"{len(files)} files created in {root}")


if __name__ == "__main__":
    main()