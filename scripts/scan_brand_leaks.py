#!/usr/bin/env python3
"""Fail if KT identity remains in a partner tree or build output."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# Split so this scanner file does not itself contain the forbidden strings.
NEEDLES = (
    "kt health",
    "kthealth",
    "ktlicense",
    "kth-releases",
    "final logo kt",
)

SKIP_DIRS = {
    ".git",
    "node_modules",
    "venv",
    ".venv",
    "__pycache__",
    "build_logs",
    ".pytest_cache",
}

SKIP_SUFFIXES = {".pyc", ".exe", ".dll", ".png", ".jpg", ".jpeg", ".ico", ".webp", ".db", ".zip"}
SCANNER_NAME = "scan_brand_leaks.py"
LOGO_MARK = "final logo kt"


def iter_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            if LOGO_MARK in name.lower():
                yield path, LOGO_MARK
                continue
            if path.suffix.lower() in SKIP_SUFFIXES:
                continue
            yield path, None


def scan(root: Path) -> list[str]:
    hits: list[str] = []
    for path, filename_hit in iter_files(root):
        rel = str(path.relative_to(root))
        if filename_hit:
            hits.append(f"{rel}: filename contains {filename_hit}")
            continue
        if path.name == SCANNER_NAME:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        lowered = text.lower()
        for needle in NEEDLES:
            if needle in lowered:
                hits.append(f"{rel}: contains {needle}")
                break
    return hits


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", nargs="?", default=".")
    parser.add_argument("--allow-kt", action="store_true")
    args = parser.parse_args()
    root = Path(args.root).resolve()
    hits = scan(root)
    if args.allow_kt:
        print(f"KT scan recorded {len(hits)} identity hits under {root}")
        return
    if hits:
        print("Brand leak scan failed:")
        for hit in hits[:80]:
            print(f"  {hit}")
        if len(hits) > 80:
            print(f"  ... {len(hits) - 80} more")
        sys.exit(1)
    print(f"Brand leak scan passed for {root}")


if __name__ == "__main__":
    main()
