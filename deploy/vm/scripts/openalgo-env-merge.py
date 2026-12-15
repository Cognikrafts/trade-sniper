#!/usr/bin/env python3
"""Keep the values OpenAlgo generates for itself when the openalgo-env secret is rewritten at boot.

    openalgo-env-merge.py <new .env from the secret> <previous .env> <saved copy on the data disk>

OpenAlgo replaces some sample placeholders on its first start (FERNET_SALT: "Auto-rotated from the placeholder on
first run") and encrypts its database with the result. The startup script rewrites openalgo.env from Secret
Manager at every boot, which would put the placeholder back and leave OpenAlgo unable to decrypt its own data.

For every KEY whose value in the new file still contains OPENALGO_PLACEHOLDER, this keeps the real value from
the previous .env, or failing that from the saved copy. Real values are saved to the data disk copy
(/srv/data/openalgo/generated.env: on the data disk, outside the folders mounted into the container;
daily snapshots + day-end backup). Edits the new file in place and
prints one line per kept key for the "VM up" notes. Values are never printed.
"""
from __future__ import annotations

import os
import re
import sys

LINE = re.compile(r"^\s*([A-Z][A-Z0-9_]*)\s*=\s*(.*?)\s*$")
PLACEHOLDER = "OPENALGO_PLACEHOLDER"


def parse(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                m = LINE.match(line)
                if m:
                    out[m.group(1)] = m.group(2)
    except OSError:
        pass
    return out


def real(value: str | None) -> bool:
    v = (value or "").split("#", 1)[0].strip().strip("'\"")
    return bool(v) and PLACEHOLDER not in v


def main() -> int:
    new_path, prev_path, saved_path = sys.argv[1:4]
    new, prev, saved = parse(new_path), parse(prev_path), parse(saved_path)
    keep: dict[str, str] = {}
    for key, value in new.items():
        if PLACEHOLDER not in value:
            continue
        if real(prev.get(key)):
            keep[key] = prev[key]
        elif real(saved.get(key)):
            keep[key] = saved[key]
            print(f"{key}: restored from the data-disk copy")
        else:
            print(f"{key}: still the sample placeholder (OpenAlgo generates it on first start; it is kept from then on)")

    if keep:
        with open(new_path, encoding="utf-8") as fh:
            lines = fh.readlines()
        with open(new_path, "w", encoding="utf-8") as fh:
            for line in lines:
                m = LINE.match(line)
                fh.write(f"{m.group(1)} = {keep[m.group(1)]}\n" if m and m.group(1) in keep else line)
        for key in keep:
            print(f"{key}: kept OpenAlgo's generated value (the openalgo-env secret still has the placeholder; "
                  "copy the value into the secret: see README)")

    # remember every real value of a key that ever held a placeholder
    final = parse(new_path)
    remember = {k: v for k, v in {**saved, **{k: final.get(k, "") for k in new if PLACEHOLDER in new[k]}}.items()
                if real(v)}
    if remember:
        os.makedirs(os.path.dirname(saved_path), exist_ok=True)
        tmp = saved_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("# values OpenAlgo generated (see deploy/vm/scripts/openalgo-env-merge.py)\n")
            fh.writelines(f"{k} = {v}\n" for k, v in sorted(remember.items()))
        os.chmod(tmp, 0o600)
        os.replace(tmp, saved_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
