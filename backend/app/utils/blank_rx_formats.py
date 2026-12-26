"""Blank prescription formats: named sets of sections a hospital can print by hand-fill.

The first format is the default when a print request does not name one. The
built-in "Full form" prints everything except the lab tests heading, which a
hospital can switch on.
"""
from __future__ import annotations

import re
from typing import Any

BLANK_RX_SECTIONS: list[dict[str, str]] = [
    {"key": "patient_details", "label": "Patient, doctor and Rx number"},
    {"key": "vitals", "label": "Vitals"},
    {"key": "lab_tests", "label": "Lab tests heading"},
    {"key": "medicines", "label": "Medicines heading"},
    {"key": "diagnosis", "label": "Diagnosis heading"},
    {"key": "signature", "label": "Date and doctor signature"},
]
BLANK_RX_SECTION_KEYS = tuple(s["key"] for s in BLANK_RX_SECTIONS)
MAX_BLANK_RX_FORMATS = 8
MAX_BLANK_RX_NAME_LENGTH = 40
_ID_RE = re.compile(r"^[a-z0-9_-]{1,40}$")


def default_blank_rx_formats() -> list[dict[str, Any]]:
    return [
        {"id": "full", "name": "Full form", "sections": {k: k != "lab_tests" for k in BLANK_RX_SECTION_KEYS}},
        {
            "id": "header_only",
            "name": "Header only",
            "sections": {k: k == "patient_details" for k in BLANK_RX_SECTION_KEYS},
        },
    ]


def normalize_blank_rx_formats(raw: Any) -> list[dict[str, Any]]:
    """Clean a stored or submitted list; falls back to the defaults when nothing usable is left."""
    cleaned: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for item in raw if isinstance(raw, list) else []:
        if len(cleaned) >= MAX_BLANK_RX_FORMATS:
            break
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("name") or "").split())[:MAX_BLANK_RX_NAME_LENGTH].strip()
        if not name:
            continue
        fmt_id = str(item.get("id") or "").strip().lower()
        if not _ID_RE.match(fmt_id) or fmt_id in used_ids:
            n = 1
            while f"format_{n}" in used_ids:
                n += 1
            fmt_id = f"format_{n}"
        used_ids.add(fmt_id)
        sections = item.get("sections") if isinstance(item.get("sections"), dict) else {}
        cleaned.append({
            "id": fmt_id,
            "name": name,
            "sections": {k: sections.get(k) is True for k in BLANK_RX_SECTION_KEYS},
        })
    return cleaned or default_blank_rx_formats()


def find_blank_rx_format(formats: list[dict[str, Any]], format_id: str | None) -> dict[str, Any] | None:
    """The named format, the default when no id is given, or None when the id is unknown."""
    if not format_id:
        return formats[0]
    return next((f for f in formats if f["id"] == format_id), None)
