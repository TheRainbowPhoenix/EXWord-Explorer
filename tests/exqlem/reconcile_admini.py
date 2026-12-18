#!/usr/bin/env python3
"""Reconcile the 180-byte EX-word admini.inf records against a backup's payloads.

Only the overlay receives a new index. The original source and all payloads
remain untouched. Entries with existing content are preserved byte-for-byte;
this does not fabricate registrations or install new dictionaries.
"""
import argparse
import json
from pathlib import Path
import re

RECORD = 180


def reconcile(source: Path, overlay: Path):
    original = source / "admini.inf"
    raw = original.read_bytes()
    if len(raw) % RECORD:
        raise ValueError(f"{original}: incomplete {RECORD}-byte record")
    folders = {p.name.casefold(): p for p in source.iterdir() if p.is_dir()}
    kept, removed, records = [], [], []
    for i in range(0, len(raw), RECORD):
        row = raw[i:i + RECORD]
        stem = row[:32].split(b"\0", 1)[0].decode("ascii")
        if not re.fullmatch(r"[A-Za-z0-9_]{5}", stem):
            raise ValueError(f"invalid dictionary ID at index {i // RECORD}: {stem!r}")
        folder = folders.get(stem.casefold())
        content = next((p for p in folder.iterdir()
                        if p.is_dir() and p.name.casefold() == "_content"), None) if folder else None
        if content is not None and any(p.is_file() for p in content.rglob("*")):
            records.append(row)
            kept.append(stem)
        else:
            removed.append(stem)
    overlay.mkdir(parents=True, exist_ok=True)
    target = overlay / "admini.inf"
    if target.exists():
        raise FileExistsError(f"refusing to overwrite an existing overlay index: {target}")
    target.write_bytes(b"".join(records))
    return {"original_records": len(raw) // RECORD, "kept": kept,
            "removed": removed, "bytes": len(records) * RECORD}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", type=Path, required=True, help="backup DRV0 directory")
    p.add_argument("--overlay", type=Path, required=True, help="new overlay DRV0 directory")
    a = p.parse_args()
    print(json.dumps(reconcile(a.source, a.overlay), indent=2))

