#!/usr/bin/env python3
"""Use the active brand database filename in production modules."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = [
    ROOT / "backend/app/services/update_service.py",
    ROOT / "backend/app/services/data_folder.py",
    ROOT / "backend/app/routes/backup.py",
    ROOT / "backend/app/utils/config.py",
    ROOT / "backend/app/services/bootstrap_from_seed.py",
]


def ensure_import(text: str) -> str:
    if "from app.brand import db_filename" in text:
        return text
    return "from app.brand import db_filename, db_backup_prefix\n" + text


def main() -> None:
    for path in FILES:
        text = path.read_text(encoding="utf-8")
        next_text = text.replace('"kthealth_erp.db"', "db_filename()")
        next_text = next_text.replace("'kthealth_erp.db'", "db_filename()")
        next_text = next_text.replace("kthealth_erp.db", "{db_filename()}")
        next_text = next_text.replace('"kthealth_erp_backup_"', 'f"{db_backup_prefix()}_backup_"')
        next_text = next_text.replace("'kthealth_erp_backup_'", "f'{db_backup_prefix()}_backup_'")
        next_text = next_text.replace("kthealth_erp_backup_", "{db_backup_prefix()}_backup_")
        next_text = next_text.replace("kthealth_erp_snapshots", "{db_backup_prefix()}_snapshots")
        next_text = next_text.replace("kthealth_erp_mirror", "{db_backup_prefix()}_mirror")
        next_text = next_text.replace("kthealth_erp_pre_restore", "{db_backup_prefix()}_pre_restore")
        if next_text != text:
            path.write_text(ensure_import(next_text), encoding="utf-8")
            print(f"updated {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
