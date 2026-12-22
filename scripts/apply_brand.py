#!/usr/bin/env python3
"""Apply a brand pack to this working tree.

Usage:
  python scripts/apply_brand.py kt
  python scripts/apply_brand.py demo
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_pack(brand_id: str) -> tuple[Path, dict]:
    pack = ROOT / "brands" / brand_id
    path = pack / "brand.json"
    if not path.is_file():
        raise SystemExit(f"Brand pack not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise SystemExit(f"Invalid brand pack: {path}")
    return pack, data


def copy_if_exists(src: Path, dest: Path) -> None:
    if src.is_file():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def js_brand(data: dict) -> str:
    payload = {
        "id": data["id"],
        "displayName": data["display_name"],
        "shortName": data.get("short_name") or data["display_name"],
        "publisher": data["publisher"],
        "supportUrl": data.get("support_url") or "",
        "themeColor": data.get("theme_color") or "#245f99",
        "updatesEnabled": bool(data.get("updates_enabled", True)),
        "licenseManagerTitle": data.get("license_manager_title") or data["display_name"],
    }
    body = json.dumps(payload, indent=2)
    return f"const brand = {body};\n\nexport default brand;\n"


def patch_css_tokens(css_path: Path, colors: dict) -> None:
    text = css_path.read_text(encoding="utf-8")
    replacements = {
        "--primary": colors.get("primary"),
        "--primary-foreground": colors.get("primaryForeground"),
        "--accent": colors.get("accent"),
        "--accent-foreground": colors.get("accentForeground"),
        "--ring": colors.get("ring") or colors.get("primary"),
        "--sidebar-active": colors.get("sidebarActive") or colors.get("primary"),
        "--sidebar-hover": colors.get("sidebarHover"),
        "--info": colors.get("info") or colors.get("primary"),
    }
    for token, value in replacements.items():
        if not value:
            continue
        text = re.sub(
            rf"({re.escape(token)}:\s*)[^;]+;",
            rf"\g<1>{value};",
            text,
            count=2,
        )
    css_path.write_text(text, encoding="utf-8")


def patch_website(data: dict) -> None:
    src_dir = ROOT / "brands" / "kt" / "website"
    html_path = ROOT / "frontend" / "website" / "index.html"
    css_path = ROOT / "frontend" / "website" / "styles.css"
    html = (src_dir / "index.html").read_text(encoding="utf-8") if (src_dir / "index.html").is_file() else html_path.read_text(encoding="utf-8")
    css = (src_dir / "styles.css").read_text(encoding="utf-8") if (src_dir / "styles.css").is_file() else css_path.read_text(encoding="utf-8")
    if data["id"] != "kt" and not (src_dir / "index.html").is_file():
        return
    name = data["display_name"]
    publisher = data["publisher"]
    short = name.replace(" ERP", "")
    html = html.replace("KT" + " HEALTH ERP", name)
    html = html.replace("KT" + " HEALTH", short)
    html = html.replace("KT" + " Health Soft", publisher)
    primary = data.get("theme_color") or "#245f99"
    html = re.sub(r'<meta name="theme-color" content="[^"]+">', f'<meta name="theme-color" content="{primary}">', html, count=1)
    html_path.write_text(html, encoding="utf-8")
    css = re.sub(r"--primary:\s*[^;]+;", f"--primary: {primary};", css, count=1)
    css = css.replace("KT" + " HEALTH ERP", name)
    css_path.write_text(css, encoding="utf-8")


def patch_index_html(data: dict) -> None:
    path = ROOT / "frontend" / "public" / "index.html"
    html = path.read_text(encoding="utf-8")
    html = re.sub(r"<title>.*?</title>", f"<title>{data['display_name']}</title>", html)
    html = re.sub(
        r'content="KT' + r' Health Soft - Complete Hospital Management System"',
        f'content="{data["publisher"]} - Complete Hospital Management System"',
        html,
    )
    html = re.sub(
        r'name="theme-color" content="[^"]+"',
        f'name="theme-color" content="{data.get("theme_color") or "#245f99"}"',
        html,
    )
    path.write_text(html, encoding="utf-8")

    manifest_path = ROOT / "frontend" / "public" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["short_name"] = data.get("short_name") or data["display_name"]
    manifest["name"] = f"{data['display_name']} - Hospital Management System"
    manifest["theme_color"] = data.get("theme_color") or "#245f99"
    write_json(manifest_path, manifest)

    lm_index = ROOT / "license-manager" / "frontend" / "public" / "index.html"
    if lm_index.is_file():
        lm_html = lm_index.read_text(encoding="utf-8")
        title = data.get("license_manager_title") or data["display_name"]
        lm_html = re.sub(r"<title>.*?</title>", f"<title>{title}</title>", lm_html)
        lm_index.write_text(lm_html, encoding="utf-8")


def write_brand_iss(data: dict) -> None:
    path = ROOT / "installer" / "brand.iss"
    app_id = data["app_id"]
    if not app_id.startswith("{"):
        app_id = "{" + app_id
    text = "\n".join(
        [
            f'#define AppName        "{data["display_name"]}"',
            f'#define AppPublisher   "{data["publisher"]}"',
            f'#define AppExeName     "{data["exe_name"]}.exe"',
            f'#define AppId          "{app_id}"',
            f'#define InstallDir     "{data["install_dir"]}"',
            f'#define InstallerBase  "{data["installer_basename"]}"',
            f'#define FirewallRule   "{data["firewall_rule_name"]}"',
            f'#define SupportUrl     "{data.get("support_url") or ""}"',
            f'#define DbFileName     "{data["db_filename"]}"',
            "",
        ]
    )
    path.write_text(text, encoding="utf-8")


def apply_keys(pack: Path, data: dict) -> None:
    public_dest = ROOT / "backend" / "brand_public_key.pem"
    lm_public = ROOT / "license-manager" / "backend" / "brand_public_key.pem"
    lm_private = ROOT / "license-manager" / "backend" / "brand_private_key.pem"
    for path in (public_dest, lm_public, lm_private):
        if path.is_file():
            path.unlink()
    if data["id"] == "kt":
        return
    public_src = pack / "public_key.pem"
    private_src = pack / "private_key.pem"
    if not public_src.is_file() or not private_src.is_file():
        raise SystemExit(f"Brand {data['id']} is missing public_key.pem or private_key.pem")
    copy_if_exists(public_src, public_dest)
    copy_if_exists(public_src, lm_public)
    copy_if_exists(private_src, lm_private)


def apply(brand_id: str) -> dict:
    pack, data = load_pack(brand_id)
    write_json(ROOT / "backend" / "brand.json", data)
    write_json(ROOT / "license-manager" / "backend" / "brand.json", data)
    (ROOT / "frontend" / "src" / "brand.js").write_text(js_brand(data), encoding="utf-8")
    (ROOT / "license-manager" / "frontend" / "src" / "brand.js").write_text(
        js_brand(data), encoding="utf-8"
    )

    copy_if_exists(pack / "logo.jpg", ROOT / "frontend" / "src" / "assets" / "brand-logo.jpg")
    copy_if_exists(pack / "logo.jpg", ROOT / "frontend" / "website" / "logo.jpg")
    copy_if_exists(pack / "logo.jpg", ROOT / "license-manager" / "frontend" / "src" / "assets" / "brand-logo.jpg")
    copy_if_exists(pack / "logo.jpg", ROOT / "license-manager" / "frontend" / "public" / "logo.jpg")
    copy_if_exists(pack / "icon.ico", ROOT / "backend" / "assets" / "icon.ico")
    copy_if_exists(pack / "icon.png", ROOT / "backend" / "assets" / "icon.png")
    copy_if_exists(pack / "favicon.ico", ROOT / "frontend" / "public" / "favicon.ico")

    patch_css_tokens(ROOT / "frontend" / "src" / "index.css", data.get("colors") or {})
    patch_index_html(data)
    patch_website(data)
    write_brand_iss(data)
    apply_keys(pack, data)
    os.environ["HOSPITAL_BRAND"] = brand_id
    print(f"Applied brand pack: {brand_id} ({data['display_name']})")
    return data


def main() -> None:
    brand_id = (sys.argv[1] if len(sys.argv) > 1 else "kt").strip() or "kt"
    apply(brand_id)


if __name__ == "__main__":
    main()
