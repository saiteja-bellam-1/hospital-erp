"""Print alignment test page + persistence of the alignment/position layout fields."""
from __future__ import annotations

import io
import os
import re
import sys

import pytest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from PyPDF2 import PdfReader  # noqa: E402

from app.utils.auth import create_access_token  # noqa: E402
from app.utils.pdf_calibration import content_box, generate_calibration_pdf  # noqa: E402
from app.utils.pdf_layout import MM_TO_PT, normalize_pdf_layout  # noqa: E402

CAL_URL = "/api/hospital/print-settings/calibration"
PREVIEW_URL = "/api/hospital/print-settings/preview"
SETTINGS_URL = "/api/hospital/print-settings"


def _text_positions(pdf_bytes: bytes) -> dict[str, tuple[float, float]]:
    """Map visible text -> (x, y) using the page's text matrix."""
    page = PdfReader(io.BytesIO(pdf_bytes)).pages[0]
    found: dict[str, tuple[float, float]] = {}

    def visitor(text, cm, tm, font_dict, font_size):
        text = (text or "").strip()
        if text and text not in found:
            found[text] = (float(tm[4]), float(tm[5]))

    page.extract_text(visitor_text=visitor)
    return found


def _crosshair_lines(pdf_bytes: bytes) -> list[tuple[float, float, float, float]]:
    content = PdfReader(io.BytesIO(pdf_bytes)).pages[0].get_contents().get_data().decode("latin-1")
    pat = re.compile(r"([-\d.]+) ([-\d.]+) m ([-\d.]+) ([-\d.]+) l")
    return [tuple(float(v) for v in m.groups()) for m in pat.finditer(content)]


@pytest.fixture(scope="module")
def doctor_headers(seed_data):
    token = create_access_token(data={"sub": "testdoctor"})
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module")
def receptionist_headers(seed_data):
    token = create_access_token(data={"sub": "testreceptionist"})
    return {"Authorization": f"Bearer {token}"}


# ── persistence ──────────────────────────────────────────────────────────────

def test_settings_round_trip_new_layout_fields(client, auth_headers):
    layout = {
        "number_align": "center",
        "offset_x_mm": 3.5,
        "offset_y_mm": -2,
        "continuation_top_mm": 25,
    }
    res = client.put(SETTINGS_URL, headers=auth_headers, json={"pdf_layout": layout})
    assert res.status_code == 200, res.text
    saved = res.json()["pdf_layout"]
    assert saved["number_align"] == "center"
    assert saved["offset_x_mm"] == 3.5
    assert saved["offset_y_mm"] == -2.0
    assert saved["continuation_top_mm"] == 25.0

    got = client.get(SETTINGS_URL, headers=auth_headers).json()
    assert got["pdf_layout"]["number_align"] == "center"
    assert got["pdf_layout"]["offset_x_mm"] == 3.5
    assert got["pdf_layout"]["offset_y_mm"] == -2.0
    assert got["pdf_layout"]["continuation_top_mm"] == 25.0
    cat = got["pdf_layout_catalog"]
    assert cat["offset_limit_mm"] == 20.0
    assert cat["continuation_top_limit_mm"] == 80.0
    assert {o["value"] for o in cat["number_aligns"]} == {"left", "center", "right"}

    # Clamped server-side.
    res = client.put(
        SETTINGS_URL,
        headers=auth_headers,
        json={"pdf_layout": {"offset_x_mm": 99, "offset_y_mm": -99, "continuation_top_mm": 500, "number_align": "bogus"}},
    )
    saved = res.json()["pdf_layout"]
    assert saved["offset_x_mm"] == 20.0
    assert saved["offset_y_mm"] == -20.0
    assert saved["continuation_top_mm"] == 80.0
    assert saved["number_align"] == "right"

    # Reset so other tests see default layout.
    res = client.put(SETTINGS_URL, headers=auth_headers, json={"pdf_layout": {}})
    assert res.json()["pdf_layout"]["offset_x_mm"] == 0.0


def test_saved_layout_reaches_generator_kwargs(client, auth_headers, db_session, seed_data):
    from app.utils.pdf_settings import pdf_gen_kwargs

    client.put(SETTINGS_URL, headers=auth_headers, json={"pdf_layout": {"offset_x_mm": 4, "number_align": "left"}})
    try:
        kw = pdf_gen_kwargs(db_session, seed_data["hospital_id"], "opd_bill")
        layout = kw["pdf_layout"]
        assert layout.offset_x_mm == 4.0
        assert layout.number_align == "left"
    finally:
        client.put(SETTINGS_URL, headers=auth_headers, json={"pdf_layout": {}})


def test_preview_accepts_new_fields(client, auth_headers):
    res = client.post(
        PREVIEW_URL,
        headers=auth_headers,
        json={"report_type": "opd_bill", "pdf_layout": {"offset_x_mm": 5, "offset_y_mm": 5, "number_align": "center"}},
    )
    assert res.status_code == 200
    assert res.content.startswith(b"%PDF")


# ── calibration page ─────────────────────────────────────────────────────────

def test_calibration_returns_pdf(client, auth_headers):
    res = client.post(CAL_URL, headers=auth_headers, json={"pdf_layout": {"paper": "a4"}})
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("application/pdf")
    reader = PdfReader(io.BytesIO(res.content))
    assert len(reader.pages) == 1
    text = reader.pages[0].extract_text()
    assert "Print alignment test page" in text
    assert "Offset right: 0 mm" in text


def test_calibration_letter_paper_size(client, auth_headers):
    res = client.post(CAL_URL, headers=auth_headers, json={"pdf_layout": {"paper": "letter"}})
    box = PdfReader(io.BytesIO(res.content)).pages[0].mediabox
    assert round(float(box.width)) == 612 and round(float(box.height)) == 792


def test_calibration_offsets_shift_crosshairs_and_text(client, auth_headers):
    base = client.post(CAL_URL, headers=auth_headers, json={"pdf_layout": {}}).content
    moved = client.post(
        CAL_URL, headers=auth_headers, json={"pdf_layout": {"offset_x_mm": 10, "offset_y_mm": 5}}
    ).content

    dx = 10 * MM_TO_PT
    dy = 5 * MM_TO_PT

    t0 = _text_positions(base)
    t1 = _text_positions(moved)
    assert "Centre" in t0 and "Centre" in t1
    assert t1["Centre"][0] - t0["Centre"][0] == pytest.approx(dx, abs=0.05)
    assert t1["Centre"][1] - t0["Centre"][1] == pytest.approx(-dy, abs=0.05)  # down = lower y

    assert "Offset right: +10.0 mm  ·  Offset down: +5.0 mm" in PdfReader(io.BytesIO(moved)).pages[0].extract_text()

    # TL crosshair horizontal arm: centred on the content-box corner.
    b0 = content_box(normalize_pdf_layout({}))
    b1 = content_box(normalize_pdf_layout({"offset_x_mm": 10, "offset_y_mm": 5}))
    arm = 5 * MM_TO_PT

    def has_hline(lines, x, y):
        return any(
            abs(x1 - (x - arm)) < 0.05 and abs(x2 - (x + arm)) < 0.05 and abs(y1 - y) < 0.05 and abs(y2 - y) < 0.05
            for x1, y1, x2, y2 in lines
        )

    assert has_hline(_crosshair_lines(base), b0["left"], b0["top"])
    assert has_hline(_crosshair_lines(moved), b1["left"], b1["top"])
    assert not has_hline(_crosshair_lines(moved), b0["left"], b0["top"])


def test_calibration_rulers_do_not_move(client, auth_headers):
    """Rulers are fixed to the paper so they reveal the printer's own shift."""
    base = _text_positions(client.post(CAL_URL, headers=auth_headers, json={"pdf_layout": {}}).content)
    moved = _text_positions(
        client.post(CAL_URL, headers=auth_headers, json={"pdf_layout": {"offset_x_mm": 10}}).content
    )
    # "50" is a top-ruler label (and also a left-ruler label; first seen wins consistently).
    assert base["50"] == moved["50"]


def test_calibration_margins_and_letterhead(client, auth_headers):
    pdf = generate_calibration_pdf(
        {"margins": "wide"}, include_header=False, letterhead_gap_mm=40
    ).getvalue()
    text = PdfReader(io.BytesIO(pdf)).pages[0].extract_text()
    assert "Pre-printed letterhead area" in text
    assert "Top: 40.0 mm" in text
    assert f"Side margin: {30 * 1.35 / MM_TO_PT:.1f} mm" in text


def test_calibration_permission_matches_preview(client, auth_headers, doctor_headers, receptionist_headers):
    for headers, expected in ((auth_headers, 200), (receptionist_headers, 200), (doctor_headers, 403)):
        prev = client.post(PREVIEW_URL, headers=headers, json={"report_type": "opd_bill"})
        cal = client.post(CAL_URL, headers=headers, json={})
        assert prev.status_code == expected
        assert cal.status_code == expected
    assert client.post(CAL_URL, json={}).status_code in (401, 403)
