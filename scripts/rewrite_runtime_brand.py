#!/usr/bin/env python3
"""Point remaining production DB filenames and export titles at the brand helpers."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TITLE_FILES = [
    ROOT / "backend" / "app" / "services" / "pharmacy_import.py",
    ROOT / "backend" / "app" / "services" / "pharmacy_sales_import.py",
    ROOT / "backend" / "app" / "services" / "room_import.py",
    ROOT / "backend" / "app" / "services" / "room_type_config_io.py",
    ROOT / "backend" / "app" / "services" / "onboarding_import.py",
    ROOT / "backend" / "app" / "routes" / "onboarding.py",
    ROOT / "backend" / "app" / "routes" / "lab.py",
    ROOT / "backend" / "app" / "services" / "gst_excel_export.py",
    ROOT / "backend" / "app" / "services" / "gst_return_forms.py",
    ROOT / "backend" / "app" / "utils" / "label_pdf_service.py",
]


def ensure_import(text: str) -> str:
    needle = "from app.brand import display_name"
    if needle in text:
        return text
    lines = text.splitlines(True)
    insert_at = 0
    for i, line in enumerate(lines):
        if line.startswith("import ") or line.startswith("from "):
            insert_at = i + 1
    lines.insert(insert_at, needle + "\n")
    return "".join(lines)


def rewrite_titles() -> None:
    for path in TITLE_FILES:
        text = path.read_text(encoding="utf-8")
        next_text = text.replace('"KT HEALTH ERP —', 'f"{display_name()} —')
        next_text = next_text.replace("'KT HEALTH ERP —", "f'{display_name()} —")
        next_text = next_text.replace("KT HEALTH ERP", "{display_name()}")
        next_text = next_text.replace("KT HEALTH — TEST LABEL", "{display_name()} — TEST LABEL")
        if next_text != text:
            path.write_text(ensure_import(next_text), encoding="utf-8")
            print(f"updated titles in {path.relative_to(ROOT)}")


def rewrite_db_names() -> None:
    files = [
        ROOT / "backend" / "app" / "services" / "update_service.py",
        ROOT / "backend" / "app" / "services" / "data_folder.py",
        ROOT / "backend" / "app" / "routes" / "backup.py",
        ROOT / "backend" / "app" / "utils" / "config.py",
        ROOT / "backend" / "app" / "services" / "bootstrap_from_seed.py",
        ROOT / "installer" / "dbcheck" / "dbcheck.py",
    ]
    for path in files:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        next_text = text.replace("kthealth_erp.db", "{db_filename()}")
        next_text = next_text.replace("kthealth_erp_backup_", "{db_backup_prefix()}_backup_")
        next_text = next_text.replace("kthealth_erp_snapshots", "{db_backup_prefix()}_snapshots")
        next_text = next_text.replace("kthealth_erp_mirror", "{db_backup_prefix()}_mirror")
        next_text = next_text.replace("kthealth_erp_pre_restore", "{db_backup_prefix()}_pre_restore")
        if next_text == text:
            continue
        if "from app.brand import" not in next_text and path.name != "dbcheck.py":
            next_text = "from app.brand import db_filename, db_backup_prefix\n" + next_text
        path.write_text(next_text, encoding="utf-8")
        print(f"updated db names in {path.relative_to(ROOT)}")


if __name__ == "__main__":
    rewrite_titles()
    rewrite_db_names()
