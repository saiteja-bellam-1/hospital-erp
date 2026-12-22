#!/usr/bin/env python3
"""Export a branded source snapshot for a partner git repo."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {
    ".git",
    "node_modules",
    "venv",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "build_logs",
    ".pytest_cache",
    "partner-export",
    "dist-brand",
    "uploads",
    "test_output",
}
SKIP_FILES = {
    "brand_private_key.pem",
}
PARTNER_OMIT = {
    "export_source.py",
    "export_source.bat",
    "rewrite_titles.py",
    "rewrite_db_filenames.py",
    "rewrite_runtime_brand.py",
    "recolour_blues.py",
    "setup_brand_assets.py",
}
TEXT_SUFFIXES = {
    ".py", ".js", ".jsx", ".html", ".css", ".json", ".md", ".mdc", ".bat",
    ".iss", ".txt", ".spec", ".ps1", ".yml", ".yaml", ".svg",
}
REWRITE_SKIP = {"scan_brand_leaks.py"}
LOGO_MARK = "Final Logo " + "KT"


def ignore(directory: str, names: list[str]) -> set[str]:
    skipped = set()
    for name in names:
        if name in SKIP_DIRS or name in SKIP_FILES:
            skipped.add(name)
        if name == "private_key.pem" and "brands" not in directory.replace("\\", "/"):
            skipped.add(name)
        if name.endswith(".db") or name.endswith(".pyc"):
            skipped.add(name)
    return skipped


def _host(url: str) -> str:
    parsed = urlparse(url or "")
    return parsed.netloc or (url or "").replace("https://", "").replace("http://", "").strip("/")


def rewrite_tree(dest: Path, brand: dict) -> None:
    display_name = brand["display_name"]
    publisher = brand["publisher"]
    short_name = brand.get("short_name") or display_name
    exe_name = brand["exe_name"]
    license_manager_exe = brand.get("license_manager_exe") or "LicenseManager"
    license_manager_title = brand.get("license_manager_title") or display_name
    db_filename = brand["db_filename"]
    db_prefix = db_filename[:-3] if db_filename.endswith(".db") else db_filename
    trial_dir = brand.get("trial_data_dir") or exe_name
    brand_id = brand["id"]
    support_host = _host(brand.get("support_url") or "") or "example.com"
    update_repo = brand.get("update_repo") or ""
    replacements = [
        ("KT HEALTH ERP", display_name),
        ("KT HEALTH", short_name),
        ("KT Health Soft", publisher),
        ("KT Health ERP", display_name),
        ("KT Health", publisher),
        ("KT License Manager", license_manager_title),
        ("KTHEALTHERP", exe_name),
        ("KTLicenseManager", license_manager_exe),
        ("KTHEALTH_DEBUG", "HOSPITAL_DEBUG"),
        ("KTHealthERP", trial_dir),
        ("KTHealthData", trial_dir + "Data"),
        ("kthealthsoft.com", support_host),
        ("kthealthsoft", support_host.split(".")[0] or brand_id),
        ("kthealth_erp", db_prefix),
        ("kthealth-erp", f"{brand_id}-erp"),
        ("kthealth_", f"{brand_id}_"),
        ("kthealth", brand_id),
        ("saiteja-bellam-1/KTH-releases", update_repo),
        ("Final Logo KT (1).jpg", "brand-logo.jpg"),
        ("Final Logo KT", "brand-logo"),
    ]
    for dirpath, dirnames, filenames in os.walk(dest):
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS]
        for filename in filenames:
            path = Path(dirpath) / filename
            if path.name in REWRITE_SKIP:
                continue
            if path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            next_text = text
            for old, new in replacements:
                next_text = next_text.replace(old, new)
            if next_text != text:
                path.write_text(next_text, encoding="utf-8")


def strip_partner_tree(dest: Path, brand_id: str) -> None:
    kt_pack = dest / "brands" / "kt"
    if brand_id != "kt" and kt_pack.exists():
        shutil.rmtree(kt_pack)
    inventory = dest / "brands" / "INVENTORY.md"
    if brand_id != "kt" and inventory.exists():
        inventory.unlink()
    for leftover in dest.rglob("*"):
        if leftover.is_file() and LOGO_MARK in leftover.name:
            leftover.unlink()
    tools_key = dest / "backend" / "tools" / "private_key.pem"
    if tools_key.exists():
        tools_key.unlink()
    if brand_id != "kt":
        for name in PARTNER_OMIT:
            for path in (dest / name, dest / "scripts" / name):
                if path.is_file():
                    path.unlink()


def main() -> None:
    brand_id = (sys.argv[1] if len(sys.argv) > 1 else "demo").strip() or "demo"
    dest = Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else ROOT / "partner-export" / brand_id
    if dest.exists():
        git_dir = dest / ".git"
        keep_git = git_dir.exists()
        if keep_git:
            tmp_git = dest.parent / f".{dest.name}.gitkeep"
            if tmp_git.exists():
                shutil.rmtree(tmp_git)
            shutil.move(str(git_dir), str(tmp_git))
        shutil.rmtree(dest)
        dest.mkdir(parents=True)
        if keep_git:
            shutil.move(str(tmp_git), str(dest / ".git"))
    else:
        dest.mkdir(parents=True)

    for item in ROOT.iterdir():
        if item.name in SKIP_DIRS or item.name == dest.name:
            continue
        target = dest / item.name
        if item.is_dir():
            shutil.copytree(item, target, ignore=ignore, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target)

    subprocess.check_call([sys.executable, str(dest / "scripts" / "apply_brand.py"), brand_id], cwd=dest)
    brand = json.loads((dest / "brands" / brand_id / "brand.json").read_text(encoding="utf-8"))
    rewrite_tree(dest, brand)
    if brand_id != "kt":
        public_pem = (dest / "backend" / "brand_public_key.pem").read_text(encoding="utf-8").strip()
        private_pem = (dest / "brands" / brand_id / "private_key.pem").read_text(encoding="utf-8").strip()
        crypto = dest / "backend" / "app" / "licensing" / "crypto.py"
        crypto_text = crypto.read_text(encoding="utf-8")
        start = crypto_text.index("-----BEGIN PUBLIC KEY-----")
        end = crypto_text.index("-----END PUBLIC KEY-----") + len("-----END PUBLIC KEY-----")
        crypto.write_text(crypto_text[:start] + public_pem + crypto_text[end:], encoding="utf-8")
        lm = dest / "license-manager" / "backend" / "app.py"
        lm_text = lm.read_text(encoding="utf-8")
        for begin, end_marker, replacement in (
            ("-----BEGIN PUBLIC KEY-----", "-----END PUBLIC KEY-----", public_pem),
            ("-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----", private_pem),
        ):
            start = lm_text.index(begin)
            end = lm_text.index(end_marker) + len(end_marker)
            lm_text = lm_text[:start] + replacement + lm_text[end:]
        lm.write_text(lm_text, encoding="utf-8")

    strip_partner_tree(dest, brand_id)

    scan = dest / "scripts" / "scan_brand_leaks.py"
    if brand_id != "kt":
        subprocess.check_call([sys.executable, str(scan), str(dest)])
    print(f"Exported {brand_id} source to {dest}")


if __name__ == "__main__":
    main()
