"""Active product brand. Stdlib-only so dbcheck.exe can import it.

Load order:
1. HOSPITAL_BRAND_FILE
2. brand.json next to the exe / backend folder
3. brands/<HOSPITAL_BRAND or kt>/brand.json from the repo root
4. Built-in KT defaults
"""
from __future__ import annotations

import json
import os
import sys
from functools import lru_cache
from typing import Any

_KT_DEFAULTS: dict[str, Any] = {
    "id": "kt",
    "display_name": "KT HEALTH ERP",
    "short_name": "KT HEALTH ERP",
    "publisher": "KT Health Soft",
    "support_url": "https://kthealthsoft.com",
    "exe_name": "KTHEALTHERP",
    "installer_basename": "KTHEALTHERP_Setup",
    "install_dir": "KTHEALTHERP",
    "shortcut_name": "KT HEALTH ERP",
    "license_manager_exe": "KTLicenseManager",
    "license_manager_title": "KT License Manager",
    "app_id": "{{8BC2E1C5-7DBA-4F4D-9B1E-6A3F2A4D0001}",
    "mutex_name": "KTHEALTHERP_SingleInstance",
    "firewall_rule_name": "KT HEALTH ERP",
    "db_filename": "kthealth_erp.db",
    "legacy_db_filename": "hospital_erp.db",
    "trial_reg_path": r"SOFTWARE\KT Health ERP\Trial",
    "trial_data_dir": "KTHealthERP",
    "update_repo": "saiteja-bellam-1/KTH-releases",
    "updates_enabled": True,
    "theme_color": "#245f99",
    "colors": {
        "primary": "209 62% 42%",
        "primaryForeground": "0 0% 100%",
        "accent": "209 62% 95%",
        "accentForeground": "209 62% 32%",
        "sidebarActive": "209 62% 42%",
        "sidebarHover": "209 45% 96%",
        "info": "209 62% 42%",
        "ring": "209 62% 42%",
    },
}


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _candidate_files() -> list[str]:
    paths: list[str] = []
    env_file = (os.environ.get("HOSPITAL_BRAND_FILE") or "").strip()
    if env_file:
        paths.append(env_file)

    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(sys.executable)
        paths.append(os.path.join(exe_dir, "brand.json"))
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            paths.append(os.path.join(meipass, "brand.json"))
    else:
        backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        paths.append(os.path.join(backend_dir, "brand.json"))

    brand_id = (os.environ.get("HOSPITAL_BRAND") or "kt").strip() or "kt"
    paths.append(os.path.join(_repo_root(), "brands", brand_id, "brand.json"))
    paths.append(os.path.join(_repo_root(), "brands", "kt", "brand.json"))
    return paths


def _read_json(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


@lru_cache(maxsize=1)
def get_brand() -> dict[str, Any]:
    merged = dict(_KT_DEFAULTS)
    merged["colors"] = dict(_KT_DEFAULTS["colors"])
    for path in _candidate_files():
        data = _read_json(path)
        if not data:
            continue
        colors = data.get("colors")
        merged.update({k: v for k, v in data.items() if k != "colors"})
        if isinstance(colors, dict):
            merged["colors"] = {**merged["colors"], **colors}
        break
    return merged


def reload_brand() -> dict[str, Any]:
    get_brand.cache_clear()
    return get_brand()


def brand_value(key: str, default: Any = None) -> Any:
    value = get_brand().get(key, default)
    return default if value is None else value


def brand_id() -> str:
    return str(brand_value("id", "kt") or "kt")


def display_name() -> str:
    return str(brand_value("display_name", _KT_DEFAULTS["display_name"]))


def publisher() -> str:
    return str(brand_value("publisher", _KT_DEFAULTS["publisher"]))


def db_filename() -> str:
    return str(brand_value("db_filename", _KT_DEFAULTS["db_filename"]))


def db_backup_prefix() -> str:
    name = db_filename()
    return name[:-3] if name.endswith(".db") else name


def setup_templates_filename() -> str:
    if brand_id() == "kt":
        return "kthealth_setup_templates.zip"
    return f"{brand_id()}_setup_templates.zip"


def updates_enabled() -> bool:
    return bool(brand_value("updates_enabled", True))


def update_repo() -> str:
    return str(brand_value("update_repo", "") or "")


def license_brand_id(license_data: dict | None) -> str:
    if not isinstance(license_data, dict):
        return "kt"
    raw = license_data.get("brand_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return "kt"


def license_matches_brand(license_data: dict | None) -> bool:
    return license_brand_id(license_data) == brand_id()
