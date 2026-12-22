"""Hospital app branding (name, logo, favicon) for frontend chrome."""
from __future__ import annotations

from io import BytesIO
from typing import Any

from sqlalchemy.orm import Session

from app.models.hospital import Hospital
from app.brand import display_name

DEFAULT_APP_NAME = display_name()

# Landscape wordmarks (login / nav). Portrait logos overflow the header.
LOGO_CONSTRAINTS = {
    "min_width": 200,
    "max_width": 2400,
    "min_height": 40,
    "max_height": 800,
    "min_aspect_ratio": 1.0,
    "max_aspect_ratio": 6.0,
}

# Nearly square tab icons.
FAVICON_CONSTRAINTS = {
    "min_width": 32,
    "max_width": 512,
    "min_height": 32,
    "max_height": 512,
    "min_aspect_ratio": 0.9,
    "max_aspect_ratio": 1.15,
}


def branding_constraints() -> dict[str, Any]:
    return {
        "logo": {**LOGO_CONSTRAINTS},
        "favicon": {**FAVICON_CONSTRAINTS},
    }


def _format_constraints(kind: str) -> str:
    if kind == "favicon":
        c = FAVICON_CONSTRAINTS
        return (
            f"Tab icon must be nearly square, {c['min_width']}–{c['max_width']}px. "
            "Portrait or wide banners are not allowed."
        )
    c = LOGO_CONSTRAINTS
    return (
        f"Logo must be landscape (wider than tall), "
        f"{c['min_width']}–{c['max_width']}px wide and "
        f"{c['min_height']}–{c['max_height']}px tall. "
        f"Aspect ratio {c['min_aspect_ratio']:.0f}:1 to {c['max_aspect_ratio']:.0f}:1."
    )


def validate_branding_image(content: bytes, kind: str) -> tuple[int, int]:
    """Return (width, height) or raise ValueError with a user-facing message."""
    if kind not in ("logo", "favicon"):
        raise ValueError("kind must be logo or favicon")

    try:
        from PIL import Image

        with Image.open(BytesIO(content)) as img:
            width, height = img.size
    except Exception as exc:
        raise ValueError("Could not read image. Use PNG, JPEG, WebP, or ICO.") from exc

    if width < 1 or height < 1:
        raise ValueError("Image has invalid dimensions")

    constraints = LOGO_CONSTRAINTS if kind == "logo" else FAVICON_CONSTRAINTS
    ratio = width / height
    if (
        width < constraints["min_width"]
        or width > constraints["max_width"]
        or height < constraints["min_height"]
        or height > constraints["max_height"]
        or ratio < constraints["min_aspect_ratio"]
        or ratio > constraints["max_aspect_ratio"]
    ):
        raise ValueError(
            f"This image is {width}×{height}px. {_format_constraints(kind)}"
        )
    return width, height


def _first_hospital(db: Session) -> Hospital | None:
    return db.query(Hospital).first()


def _branding_payload(
    *,
    name: str,
    logo_url: str | None,
    favicon_url: str | None,
    vendor_logo_url: str | None,
    customisation_licensed: bool,
) -> dict[str, Any]:
    return {
        "name": name,
        "logo_url": logo_url,
        "favicon_url": favicon_url,
        "vendor_logo_url": vendor_logo_url,
        "customisation_licensed": customisation_licensed,
    }


def resolve_branding(
    hospital: Hospital | None,
    *,
    customisation_licensed: bool = False,
    vendor_logo_url: str | None = None,
) -> dict[str, Any]:
    """Build branding payload for API responses.

    ``logo_url`` is the hospital's own app logo, and only when the
    customisation add-on is on. ``vendor_logo_url`` is the optional mark from
    the license. Chrome should show the hospital logo when it is set, and the
    vendor logo otherwise. Unlicensed hospitals keep the KT name even if a
    previous license left a custom name or logo on the hospital row.
    """
    vendor = (vendor_logo_url or "").strip() or None
    if not customisation_licensed or not hospital:
        return _branding_payload(
            name=DEFAULT_APP_NAME,
            logo_url=None,
            favicon_url=None,
            vendor_logo_url=vendor,
            customisation_licensed=customisation_licensed,
        )
    name = (hospital.name or "").strip() or DEFAULT_APP_NAME
    # App chrome uses app_logo_url only (hospital.logo_url is for PDF letterhead).
    logo_url = (getattr(hospital, "app_logo_url", None) or "").strip() or None
    favicon_url = (hospital.favicon_url or "").strip() or None
    return _branding_payload(
        name=name,
        logo_url=logo_url,
        favicon_url=favicon_url,
        vendor_logo_url=vendor,
        customisation_licensed=True,
    )


def _vendor_logo_url(db: Session) -> str | None:
    from app.services.license_service import get_current_license

    license_record = get_current_license(db)
    info = license_record.seller_info if license_record else None
    if not isinstance(info, dict):
        return None
    url = info.get("logo_url")
    if isinstance(url, str) and url.strip():
        return url.strip()
    return None


def get_branding_payload(db: Session) -> dict[str, Any]:
    from app.services.license_service import license_allows_customisation

    return resolve_branding(
        _first_hospital(db),
        customisation_licensed=license_allows_customisation(db),
        vendor_logo_url=_vendor_logo_url(db),
    )
