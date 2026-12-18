#!/usr/bin/env python3
"""Remove retired fields from a routepilot-jev-services v1 document."""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from router.jev.catalog import JevServiceCatalog  # noqa: E402
from router.store.file_batch import atomic_write  # noqa: E402


def migrate_document(raw: dict) -> tuple[dict, int]:
    """Return a validated copy without retired fields and the removed-field count."""
    if not isinstance(raw, dict):
        raise ValueError("JEV service catalog must be an object")
    document = copy.deepcopy(raw)
    services = document.get("services")
    if not isinstance(services, list):
        raise ValueError("JEV catalog services must be a list")
    removed = 0
    for service in services:
        if not isinstance(service, dict):
            raise ValueError("JEV catalog service must be an object")
        if "instructions" in service:
            del service["instructions"]
            removed += 1
    JevServiceCatalog.from_dict(document)
    return document, removed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", required=True, help="path to jev-services.json")
    parser.add_argument("--apply", action="store_true", help="atomically replace the source file")
    args = parser.parse_args(argv)
    path = Path(args.file)
    mode = path.stat().st_mode & 0o777
    source = json.loads(path.read_text(encoding="utf-8"))
    migrated, removed = migrate_document(source)
    changed = migrated != source
    if args.apply and changed:
        atomic_write(path, (json.dumps(migrated, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        os.chmod(path, mode)
    print(json.dumps({
        "file": str(path),
        "removed_fields": removed,
        "changed": changed,
        "applied": bool(args.apply and changed),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
