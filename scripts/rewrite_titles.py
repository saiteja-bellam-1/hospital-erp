#!/usr/bin/env python3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = [
    ROOT / "backend/app/services/pharmacy_import.py",
    ROOT / "backend/app/services/pharmacy_sales_import.py",
    ROOT / "backend/app/services/room_import.py",
    ROOT / "backend/app/services/room_type_config_io.py",
    ROOT / "backend/app/services/onboarding_import.py",
    ROOT / "backend/app/routes/onboarding.py",
    ROOT / "backend/app/routes/lab.py",
    ROOT / "backend/app/services/gst_excel_export.py",
    ROOT / "backend/app/services/gst_return_forms.py",
    ROOT / "backend/app/utils/label_pdf_service.py",
]


def ensure_import(text: str) -> str:
    if "from app.brand import display_name" in text:
        return text
    lines = text.splitlines(True)
    insert_at = 0
    for i, line in enumerate(lines):
        if line.startswith("import ") or line.startswith("from "):
            insert_at = i + 1
    lines.insert(insert_at, "from app.brand import display_name\n")
    return "".join(lines)


def main() -> None:
    for path in FILES:
        text = path.read_text(encoding="utf-8")
        next_text = text.replace('"KT HEALTH ERP — ', 'f"{display_name()} — ')
        next_text = next_text.replace("'KT HEALTH ERP — ", "f'{display_name()} — ")
        next_text = next_text.replace('"KT HEALTH ERP —', 'f"{display_name()} —')
        next_text = next_text.replace("Working paper from KT HEALTH ERP books", 'Working paper from {display_name()} books')
        next_text = next_text.replace("KT HEALTH — TEST LABEL", "{display_name()} — TEST LABEL")
        if next_text != text:
            path.write_text(ensure_import(next_text), encoding="utf-8")
            print(f"updated {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
