#!/usr/bin/env python3
"""Copy KT assets into brands/kt and create demo placeholder assets."""
from __future__ import annotations

import shutil
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]


def copy(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)


def write_demo_logo(path: Path) -> None:
    image = Image.new("RGB", (640, 160), (15, 118, 110))
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("arial.ttf", 64)
    except OSError:
        font = ImageFont.load_default()
    draw.text((36, 46), "DEMO ERP", fill=(255, 255, 255), font=font)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format="JPEG", quality=90)


def write_demo_icon(png_path: Path, ico_path: Path) -> None:
    image = Image.new("RGBA", (256, 256), (15, 118, 110, 255))
    draw = ImageDraw.Draw(image)
    draw.rectangle((28, 28, 228, 228), outline=(255, 255, 255, 255), width=12)
    png_path.parent.mkdir(parents=True, exist_ok=True)
    image.save(png_path, format="PNG")
    image.save(ico_path, format="ICO", sizes=[(256, 256), (64, 64), (32, 32), (16, 16)])


def write_demo_keys(pack: Path) -> None:
    private_path = pack / "private_key.pem"
    public_path = pack / "public_key.pem"
    if private_path.is_file() and public_path.is_file():
        return
    key = Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    private_path.write_bytes(private_pem)
    public_path.write_bytes(public_pem)


def main() -> None:
    kt = ROOT / "brands" / "kt"
    demo = ROOT / "brands" / "demo"
    copy(ROOT / "frontend" / "src" / "assets" / "Final Logo KT (1).jpg", kt / "logo.jpg")
    copy(ROOT / "backend" / "assets" / "icon.ico", kt / "icon.ico")
    copy(ROOT / "backend" / "assets" / "icon.png", kt / "icon.png")
    copy(ROOT / "backend" / "assets" / "icon.ico", kt / "favicon.ico")
    crypto = (ROOT / "backend" / "app" / "licensing" / "crypto.py").read_text(encoding="utf-8")
    start = crypto.index("-----BEGIN PUBLIC KEY-----")
    end = crypto.index("-----END PUBLIC KEY-----") + len("-----END PUBLIC KEY-----")
    (kt / "public_key.pem").write_text(crypto[start:end] + "\n", encoding="utf-8")
    website = kt / "website"
    website.mkdir(parents=True, exist_ok=True)
    for name in ("index.html", "styles.css"):
        copy(ROOT / "frontend" / "website" / name, website / name)

    write_demo_logo(demo / "logo.jpg")
    write_demo_icon(demo / "icon.png", demo / "icon.ico")
    shutil.copy2(demo / "icon.ico", demo / "favicon.ico")
    write_demo_keys(demo)
    print("Brand assets ready")


if __name__ == "__main__":
    main()
