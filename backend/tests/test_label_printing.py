"""Multi-across thermal rolls: scannable symbols, copies, start slot, endpoints."""
import re

import pytest
from reportlab.lib.units import mm

from app.services.barcode_service import generate_batch_ean13, generate_patient_mrn_ean13
from app.utils.barcode_draw import dot_size_pt, fit_label_symbol
from app.utils.label_pdf_service import (
    LabelLayoutConfig,
    _label_pages,
    _label_positions,
    _page_size,
    build_label_html,
    build_label_pdf,
    label_symbol_kind,
    repeat_labels,
)

PHARMACY = {"name": "Paracetamol 650mg", "batch_number": "B1", "expiry_date": "2027-10-31",
            "batch_barcode": generate_batch_ean13(500)}
LAB = {"patient_name": "Lakshmi", "mrn": "KTH-2026-00042", "sample_id": "S-1",
       "sample_ean13": generate_batch_ean13(77)}
PATIENT = {"patient_name": "Lakshmi", "mrn": "KTH-2026-00042", "mrn_ean13": generate_patient_mrn_ean13(42),
           "age_gender": "45Y / F"}


def pages(pdf: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page\b", pdf))


@pytest.mark.parametrize("size", [(25, 15), (33, 15), (34, 20), (38, 25), (50, 25), (50, 30), (70, 40), (100, 50)])
@pytest.mark.parametrize("across", [1, 2, 3])
@pytest.mark.parametrize("kind,label", [("pharmacy_batch", PHARMACY), ("lab_sample", LAB), ("patient_file", PATIENT)])
def test_every_stock_size_gets_a_scannable_symbol(size, across, kind, label):
    layout = LabelLayoutConfig.from_dict({"width_mm": size[0], "height_mm": size[1], "labels_per_row": across})
    assert label_symbol_kind([label], layout, kind) in ("bars", "qr")
    labels = [label] * (across + 1)
    pdf, html = build_label_pdf(labels, layout, kind), build_label_html(labels, layout, kind)
    assert pages(pdf) == 2 and html.count('<div class="page">') == 2
    assert "window.print" not in html  # the ERP prints it, once


def test_symbols_use_whole_printer_dots():
    for dpi in (203, 300, 600):
        symbol = fit_label_symbol([generate_batch_ean13(5)], bars_width=36 * mm, bars_height=8 * mm,
                                  qr_size=15 * mm, dpi=dpi)
        assert symbol and not symbol.is_qr
        widths = {round(float(w) / dot_size_pt(dpi), 3) for w in _rect_widths(symbol.drawing)}
        assert widths and all(abs(w - round(w)) < 0.01 for w in widths)
        assert symbol.drawing.width <= 36 * mm + 0.01


def _rect_widths(node):
    for child in getattr(node, "contents", []):
        if hasattr(child, "width") and hasattr(child, "x"):
            yield child.width
        else:
            yield from _rect_widths(child)


def test_none_is_reported_when_nothing_scans():
    layout = LabelLayoutConfig(width_mm=15, height_mm=10, code_type="bars")
    assert label_symbol_kind([PHARMACY], layout, "pharmacy_batch") == "none"


def test_start_slot_skips_used_stickers():
    layout = LabelLayoutConfig(width_mm=38, height_mm=25, labels_per_row=3)
    sheet = _label_pages([PHARMACY, LAB], layout, "pharmacy_batch", 3)
    assert [[bool(x) for x in page] for page in sheet] == [[False, False, True], [True]]


def test_quantities_and_copies():
    out = repeat_labels([{"n": 1}, {"n": 2}], 2, [2, 0])
    assert [x["n"] for x in out] == [1, 1, 1, 1]
    for bad in ([0, 0], [1], [5000, 1]):
        with pytest.raises(ValueError):
            repeat_labels([{"n": 1}, {"n": 2}], 1, bad)


def test_wide_backing_paper_centres_the_row():
    layout = LabelLayoutConfig(width_mm=38, height_mm=25, labels_per_row=2, gutter_mm=2, roll_width_mm=82)
    assert _page_size(layout)[0] == pytest.approx(82 * mm)
    assert [round(x / mm, 2) for x, _ in _label_positions(layout)] == [2.0, 42.0]


def test_settings_accept_small_stock_and_clamp_nonsense():
    layout = LabelLayoutConfig.from_dict({"width_mm": 9999, "height_mm": 1, "labels_per_row": 99, "offset_x_mm": 500})
    assert (layout.width_mm, layout.height_mm, layout.labels_per_row, layout.offset_x_mm) == (150, 10, 10, 10)


def test_test_label_fills_the_row(client, auth_headers):
    res = client.get("/api/hospital/print-settings/test-label.html",
                     params={"width_mm": 38, "height_mm": 25, "labels_per_row": 3}, headers=auth_headers)
    assert res.status_code == 200, res.text
    assert res.headers["x-label-count"] == "3"
    assert res.text.count('<div class="page">') == 1


def test_patient_label_copies_and_limits(client, auth_headers, seed_data):
    url = f"/api/patients/{seed_data['patient_id']}/file-label.pdf"
    params = {"width_mm": 33, "height_mm": 15, "labels_per_row": 3, "copies": 4, "start_slot": 2}
    res = client.get(url, params=params, headers=auth_headers)
    assert res.status_code == 200
    assert res.headers["x-label-count"] == "4"
    assert res.headers["x-label-symbol"] in ("bars", "qr")
    assert pages(res.content) == 2  # 1 skipped + 4 = 5 slots on a 3-across roll
    assert client.get(url, params={"copies": 0}, headers=auth_headers).status_code == 422
