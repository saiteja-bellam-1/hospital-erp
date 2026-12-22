#!/usr/bin/env python3
"""Map decorative Tailwind blues onto brand primary/accent tokens."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "frontend" / "src"

REPLACEMENTS = [
    ("bg-blue-600", "bg-primary"),
    ("bg-blue-500", "bg-primary"),
    ("hover:bg-blue-700", "hover:bg-primary/90"),
    ("hover:bg-blue-600", "hover:bg-primary/90"),
    ("hover:bg-blue-500", "hover:bg-primary/90"),
    ("bg-blue-50/60", "bg-accent"),
    ("bg-blue-50", "bg-accent"),
    ("bg-blue-100", "bg-accent"),
    ("hover:bg-blue-50", "hover:bg-accent"),
    ("text-blue-900", "text-primary"),
    ("text-blue-800", "text-primary"),
    ("text-blue-700", "text-primary"),
    ("text-blue-600", "text-primary"),
    ("hover:text-blue-900", "hover:text-primary"),
    ("hover:text-blue-700", "hover:text-primary"),
    ("border-blue-500", "border-primary"),
    ("border-blue-300", "border-primary/40"),
    ("border-blue-200", "border-primary/30"),
    ("border-blue-100", "border-primary/20"),
]


def main() -> None:
    changed = 0
    for path in SRC.rglob("*"):
        if path.suffix.lower() not in {".js", ".jsx"}:
            continue
        text = path.read_text(encoding="utf-8")
        next_text = text
        for old, new in REPLACEMENTS:
            next_text = next_text.replace(old, new)
        if next_text != text:
            path.write_text(next_text, encoding="utf-8")
            changed += 1
    print(f"Recoloured {changed} frontend files")


if __name__ == "__main__":
    main()
