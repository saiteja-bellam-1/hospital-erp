"""Regression tests for pharmacy / canteen / settlement PDFs, labels and barcodes."""
import io
import re

import PyPDF2
import pytest
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import Spacer
from reportlab.platypus.paragraph import Paragraph as RLParagraph
from reportlab.platypus.tables import Table as RLTable

import app.utils.pdf_service as ps
from app.utils import label_pdf_service as lps
from app.utils.barcode_draw import (
    MIN_READABLE_MODULE_PT,
    barcode_payload,
    build_barcode_drawing,
    code128_encodable,
    measure_fitted_size,
)
from app.utils.label_pdf_service import (
    LabelLayoutConfig,
    _label_positions,
    avery_grid,
    build_label_html,
    build_label_pdf,
)

HOSPITAL = {"name": "Test Hospital & Clinic", "address": "Road 1\nCity", "phone": "999"}
BATCH = "BATCH-2026-000123"


# ── helpers ──────────────────────────────────────────────────────────────

@pytest.fixture
def capture(monkeypatch):
    """Record (doc, elements, watermark) of every _finalize call."""
    calls = []
    orig = ps._finalize

    def spy(doc, elements, hospital_info, header_cb=None, watermark=None):
        calls.append({"doc": doc, "elements": list(elements), "watermark": watermark})
        return orig(doc, elements, hospital_info, header_cb=header_cb, watermark=watermark)

    monkeypatch.setattr(ps, "_finalize", spy)
    return calls


def _walk(flowables):
    """Yield every flowable, descending into table cells."""
    for f in flowables:
        yield f
        if isinstance(f, RLTable):
            for row in f._cellvalues:
                for cell in row:
                    items = cell if isinstance(cell, (list, tuple)) else [cell]
                    yield from _walk([i for i in items if not isinstance(i, str)])


def _cell(c):
    """A built table stores cells as tuples of flowables; return the first."""
    if isinstance(c, (list, tuple)):
        return c[0] if c else None
    return c


def _tables(elements):
    return [e for e in elements if isinstance(e, RLTable)]


def _items_table(elements, header_text):
    for t in _tables(elements):
        first = t._cellvalues[0]
        texts = [getattr(_cell(c), "text", "") for c in first]
        if header_text in texts:
            return t
    raise AssertionError(f"no table with header {header_text!r}")


def _pages(buf):
    data = buf.getvalue() if hasattr(buf, "getvalue") else buf
    return [p.extract_text() or "" for p in PyPDF2.PdfReader(io.BytesIO(data)).pages]


def _sale(n, **extra):
    items = [
        dict(medicine_name=f"Paracetamol 500mg Tab {i}", manufacturer="Cipla Ltd", schedule="H",
             batch_number=BATCH, expiry_date="2027-01-31", hsn_code="30049099",
             sgst_pct=6, cgst_pct=6, quantity=3, rate=12.5, line_total=37.5)
        for i in range(n)
    ]
    data = dict(sale_number="SALE-261205-0001", sale_date="2026-12-05T10:00:00",
                status="completed", patient_name="Ravi", items=items, total_amt=100)
    data.update(extra)
    return data


def _purchase(n, **extra):
    items = [
        dict(medicine_name=f"Amoxicillin 250 {i}", manufacturer="Sun", batch_number=BATCH,
             expiry_date="2027-01-31", hsn_code="3004", sgst_pct=6, cgst_pct=6,
             quantity=10, free_quantity=1, purchase_rate=8.25, line_total=82.5)
        for i in range(n)
    ]
    data = dict(purchase_number="PUR-0001", entry_date="2026-12-05", status="completed",
                supplier_name="Medi Dist", items=items, subtotal=100, net_amt=100)
    data.update(extra)
    return data


# ── 1-3: column widths ───────────────────────────────────────────────────

def test_narcotic_register_fits_page_and_repeats_header(capture):
    rows = [dict(sale_date="2026-12-05", sale_number=f"S-{i}", medicine_name="Morphine 10mg",
                 quantity=2, batch_number=BATCH, patient_name="P & Q", patient_phone="+91 9876543210",
                 doctor_name="Dr X", schedule="schedule_x") for i in range(80)]
    ps.pdf_service.generate_narcotic_register_pdf(rows, {"from": "2026-12-01", "to": "2026-12-05"}, HOSPITAL)
    call = capture[-1]
    tbl = _items_table(call["elements"], "Date")
    assert abs(sum(tbl._colWidths) - call["doc"].width) < 0.5
    assert tbl.repeatRows == 1


def test_pharmacy_document_widths_and_amount_columns(capture):
    items = [dict(medicine_name="Item", batch_number=BATCH, quantity=10, rate=1234567, line_total=1234567)]
    buf = ps.pdf_service.generate_pharmacy_document_pdf(
        {"document_title": "CREDIT NOTE", "return_number": "SR-1", "items": items * 60,
         "grand_total": 1234567, "notes": "line1\nline2"}, HOSPITAL)
    call = capture[-1]
    tbl = _items_table(call["elements"], "Rate")
    assert abs(sum(tbl._colWidths) - call["doc"].width) < 0.5
    assert tbl.repeatRows == 1
    need = stringWidth("1,234,567.00", "Helvetica", 8) + 12  # default 6pt padding each side
    assert tbl._colWidths[4] >= need and tbl._colWidths[5] >= need
    text = "".join(_pages(buf))
    assert "1,234,567.00" in text
    notes = [p for p in _walk(call["elements"]) if isinstance(p, RLParagraph) and "Notes:" in p.text]
    assert notes and "<br/>" in notes[0].text


def test_dispense_slip_widths_and_index_column(capture):
    lines = [dict(medicine_name="Med", batch_number="B1", quantity=2) for _ in range(120)]
    ps.pdf_service.generate_pharmacy_dispense_slip_pdf(
        {"prescription_number": "RX-1", "patient_name": "A", "lines": lines, "notes": "x\ny"}, HOSPITAL)
    call = capture[-1]
    tbl = _items_table(call["elements"], "Quantity")
    assert abs(sum(tbl._colWidths) - call["doc"].width) < 0.5
    assert tbl.repeatRows == 1
    assert tbl._colWidths[0] - 12 >= stringWidth("100", "Helvetica", 8)


# ── 4: A5 invoices ───────────────────────────────────────────────────────

@pytest.mark.parametrize("n", list(range(24, 36)))
def test_sale_invoice_totals_never_alone(n):
    pages = _pages(ps.pdf_service.generate_pharmacy_sale_invoice_pdf(_sale(n), HOSPITAL))
    tot = [i for i, t in enumerate(pages) if "Net Amt" in t]
    sig = [i for i, t in enumerate(pages) if "Signature" in t]
    assert tot == sig and len(tot) == 1
    assert "Paracetamol" in pages[tot[0]], "totals page must also carry item rows"
    for t in pages[1:]:
        assert "Medicine Name" in t, "continuation page repeats the column header"


@pytest.mark.parametrize("n", [26, 30, 34])
def test_purchase_invoice_totals_never_alone(n):
    pages = _pages(ps.pdf_service.generate_pharmacy_purchase_pdf(_purchase(n, notes="short\nnote"), HOSPITAL))
    tot = [i for i, t in enumerate(pages) if "Net Amt" in t]
    sig = [i for i, t in enumerate(pages) if "Signature" in t]
    assert tot == sig and len(tot) == 1
    assert "Amoxicillin" in pages[tot[0]]
    for t in pages[1:]:
        assert "Medicine Name" in t


def test_invoice_batch_code_on_one_line():
    for gen, data in (
        (ps.pdf_service.generate_pharmacy_sale_invoice_pdf, _sale(3)),
        (ps.pdf_service.generate_pharmacy_purchase_pdf, _purchase(3)),
    ):
        text = _pages(gen(data, HOSPITAL))[0]
        assert text.count(BATCH) == 3


def test_invoice_long_void_reason_does_not_break_layout():
    data = _sale(30, status="voided", void_reason="reason " * 200)
    pages = _pages(ps.pdf_service.generate_pharmacy_sale_invoice_pdf(data, HOSPITAL))
    assert any("Signature" in t for t in pages)


def test_invoice_numeric_columns_right_aligned(capture):
    ps.pdf_service.generate_pharmacy_sale_invoice_pdf(_sale(2), HOSPITAL)
    tbl = _items_table(capture[-1]["elements"], "Medicine Name")
    row = tbl._cellvalues[1]
    for col in range(7, 12):
        assert _cell(row[col]).style.alignment == 2


# ── 5: VOIDED / REVOKED leading ──────────────────────────────────────────

def _para_with(elements, needle):
    for f in _walk(elements):
        if isinstance(f, RLParagraph) and needle in f.text:
            return f
    raise AssertionError(needle)


def test_void_and_revoke_reason_leading(capture):
    ps.pdf_service.generate_pharmacy_sale_invoice_pdf(_sale(2, status="voided", void_reason="a\nb"), HOSPITAL)
    p = _para_with(capture[-1]["elements"], "VOIDED —")
    assert p.style.leading >= 1.2 * p.style.fontSize
    assert "<br/>" in p.text
    ps.pdf_service.generate_pharmacy_purchase_pdf(_purchase(2, status="revoked", revoke_reason="x"), HOSPITAL)
    p = _para_with(capture[-1]["elements"], "REVOKED —")
    assert p.style.leading >= 1.2 * p.style.fontSize


# ── 6, 9: rupee glyph, canteen finalize ──────────────────────────────────

def test_canteen_receipt_uses_rs_and_voided_watermark(capture):
    sale = dict(sale_number="C-1", status="voided", void_reason="dup\nentry", notes="n",
                items=[dict(item_name="Tea", quantity=2, unit_price=10, line_total=20)] * 70,
                subtotal=20, grand_total=20, balance_due=5, amount_paid=15)
    buf = ps.pdf_service.generate_canteen_sale_receipt_pdf(sale, HOSPITAL)
    call = capture[-1]
    assert call["watermark"] == "VOIDED"
    texts = [f.text for f in _walk(call["elements"]) if isinstance(f, RLParagraph)]
    assert not any("₹" in t for t in texts)
    assert any("Rs. 20.00" in t for t in texts)
    tbl = _items_table(call["elements"], "Item")
    assert tbl.repeatRows == 1
    assert "Rs. 20.00" in "".join(_pages(buf))


def test_settlement_no_rupee_glyph_and_no_stray_colon(capture):
    st = dict(settlement_number="ST-1", unit_label="Pharmacy", status="cancelled",
              period_from="2026-11-01", period_to="2026-11-30", gross_amount=1000,
              payout_percentage=10, payout_amount=100, hospital_share=900, bill_count=1,
              notes="a\nb", bills=[dict(bill_number="B1", bill_date="2026-11-03", patient_name="X", amount=10)])
    ps.pdf_service.generate_settlement_statement_pdf(st, HOSPITAL)
    els = capture[-1]["elements"]
    texts = [f.text for f in _walk(els) if isinstance(f, RLParagraph)]
    assert not any("₹" in t for t in texts)
    assert any("Amount (Rs.)" in t for t in texts)
    assert not any(re.fullmatch(r"\s*<b>\s*:</b>\s*", t) for t in texts)
    meta = _tables(els)[0] if not HOSPITAL.get("logo_url") else _tables(els)[1]
    assert _cell(meta._cellvalues[4][1]).text == ""
    void = _para_with(els, "CANCELLED")
    assert void.style.leading >= 1.2 * void.style.fontSize


# ── 7: doctor appointments ───────────────────────────────────────────────

def test_doctor_appointments_zero_gap_and_none_name(capture):
    payload = {"doctor_name": "Dr A", "appointment_date": "2026-12-05", "appointments": [], "total": 0}
    ps.pdf_service.generate_doctor_appointments_pdf(payload, {"name": None}, include_header=False, letterhead_gap_pt=0)
    first = capture[-1]["elements"][0]
    assert isinstance(first, Spacer) and first.height == 0
    ps.pdf_service.generate_doctor_appointments_pdf(payload, {"name": None}, include_header=True)
    ps.pdf_service.generate_doctor_appointments_pdf(payload, {}, include_header=False, letterhead_gap_pt=None)
    assert capture[-1]["elements"][0].height == 60


# ── 10-12: repeatRows, None-safety, newlines ─────────────────────────────

def test_transfer_none_fields_and_iso_date(capture):
    data = dict(transfer_number=None, entry_date="2026-12-05T10:30:00", status=None,
                items=[dict(medicine_name="M", batch_number=None, quantity=5)] * 80, notes="a\nb")
    text = "".join(_pages(ps.pdf_service.generate_pharmacy_transfer_pdf(data, HOSPITAL)))
    assert "None" not in text
    assert "2026-12-05T" not in text
    tbl = _items_table(capture[-1]["elements"], "Medicine")
    assert tbl.repeatRows == 1
    assert _cell(tbl._cellvalues[1][3]).style.alignment == 2


def test_sale_invoice_quantity_none_or_text():
    sale = _sale(3)
    sale["items"][0]["quantity"] = None
    sale["items"][1]["quantity"] = "abc"
    sale["items"][2]["quantity"] = "2.5"
    text = _pages(ps.pdf_service.generate_pharmacy_sale_invoice_pdf(sale, HOSPITAL))[0]
    assert "2.5" in text


def test_report_width_none_and_right_alignment(capture):
    cols = [
        {"key": "name", "label": "Name", "width": None},
        {"key": "amt", "label": "Amount", "align": "RIGHT", "width": 0},
        {"key": "qty", "label": "Qty", "align": "right"},
    ]
    rows = [{"name": "A\nB", "amt": 12.5, "qty": 3} for _ in range(150)]
    ps.pdf_service.generate_pharmacy_report_pdf(
        title="Stock", period={"from": "a", "to": "b"}, columns=cols, rows=rows,
        hospital_info=HOSPITAL, meta={"Store": "Main & Co"})
    call = capture[-1]
    tbl = _items_table(call["elements"], "Name")
    assert tbl.repeatRows == 1
    assert abs(sum(tbl._colWidths) - call["doc"].width) < 0.5
    assert _cell(tbl._cellvalues[1][1]).style.alignment == 2
    assert _cell(tbl._cellvalues[1][2]).style.alignment == 2
    assert _cell(tbl._cellvalues[0][1]).style.alignment == 2
    assert "<br/>" in _cell(tbl._cellvalues[1][0]).text


# ── 13: labels ───────────────────────────────────────────────────────────

def test_avery_grid_clamped_to_sheet():
    layout = LabelLayoutConfig(width_mm=70, height_mm=37, labels_per_row=3, labels_per_column=10,
                               margin_left_mm=5, margin_top_mm=5, gutter_mm=3, sheet_mode="avery")
    grid = avery_grid(layout)
    assert grid.cols == 2  # 5 + 3*70 + 2*3 = 221 mm > 210 mm
    assert grid.rows == 7  # 5 + 7*37 + 6*3 = 282 mm <= 297; 8 rows would not fit
    for x, y in _label_positions(layout):
        assert x >= 0 and x + 70 * mm <= 210 * mm + 1e-6
        assert y >= -1e-6 and y + 37 * mm <= 297 * mm + 1e-6


def test_avery_separate_vertical_gutter():
    layout = LabelLayoutConfig.from_dict({
        "width_mm": 60, "height_mm": 30, "labels_per_row": 2, "labels_per_column": 2,
        "gutter_mm": 4, "gutter_v_mm": 0, "sheet_mode": "avery", "margin_top_mm": 10,
        "margin_left_mm": 10,
    })
    assert layout.gap_v_mm == 0
    ys = sorted({round(y / mm, 3) for _, y in _label_positions(layout)})
    assert abs((ys[1] - ys[0]) - 30) < 1e-6
    xs = sorted({round(x / mm, 3) for x, _ in _label_positions(layout)})
    assert abs((xs[1] - xs[0]) - 64) < 1e-6
    assert LabelLayoutConfig.from_dict({"gutter_mm": 3}).gap_v_mm == 3


def test_thermal_margins_inset_content(monkeypatch):
    seen = []
    monkeypatch.setattr(lps, "_draw_pharmacy_label",
                        lambda c, layout, x0, y0, label, name="": seen.append((layout, x0, y0)))
    label = [{"name": "M", "batch_number": "B", "expiry_date": "2027-01-01", "batch_barcode": "2300000000108"}]
    for top, left in ((0, 0), (3, 4)):
        build_label_pdf(label, LabelLayoutConfig(width_mm=38, height_mm=25, margin_top_mm=top,
                                                 margin_left_mm=left, sheet_mode="thermal"), "pharmacy_batch")
    (l0, x0, y0), (l1, x1, y1) = seen
    assert x1 - x0 == pytest.approx(4 * mm)  # content starts margin_left from the edge
    assert l1.width_mm < l0.width_mm and l1.height_mm < l0.height_mm
    # Top inset: content top edge moves down by the margin.
    top0 = y0 + l0.height_mm * mm
    top1 = y1 + l1.height_mm * mm
    assert top0 - top1 == pytest.approx(3 * mm - 0.0, abs=0.01)


def test_test_label_barcode_stays_in_band(monkeypatch):
    calls = []
    monkeypatch.setattr(lps, "draw_linear_barcode",
                        lambda c, value, x, y, w, h, **kw: calls.append((y, h)))
    for height in (20, 25, 40):
        calls.clear()
        layout = LabelLayoutConfig(width_mm=50, height_mm=height, margin_top_mm=0,
                                   margin_left_mm=0, sheet_mode="avery",
                                   sheet_width_mm=50, sheet_height_mm=height)
        build_label_pdf([], layout, "test")
        assert calls, f"barcode drawn at {height} mm"
        y, h = calls[0]
        # Below the title + "Configured" line, above the digit line (points).
        header = 1.5 * mm + 7.0 * 0.72 + 2.2 * mm + 5.5 * 0.28
        assert y + h <= height * mm - header + 1e-6
        assert y >= 1.5 * mm + 6.0 * 0.72 + 6.0 * 0.28


def test_html_avery_pages_margins_and_gutters():
    layout = LabelLayoutConfig(width_mm=70, height_mm=37, labels_per_row=3, labels_per_column=8,
                               margin_left_mm=5, margin_top_mm=6, gutter_mm=3, gutter_v_mm=1,
                               sheet_mode="avery")
    labels = [{"name": f"M{i}", "batch_number": "B", "batch_barcode": "2300000000108"} for i in range(20)]
    html = build_label_html(labels, layout, "pharmacy_batch")
    # 2 columns × 7 rows = 14 per sheet → 2 sheets
    assert html.count('<div class="page">') == 2
    slots = {(float(x) / mm, float(y) / mm) for x, y in re.findall(
        r'<svg x="([\d.]+)" y="([\d.]+)" width="[\d.]+" height="[\d.]+" viewBox="[^"]+" overflow="hidden">', html)}
    assert sorted({round(x) for x, _ in slots}) == [5, 78]  # margin, + 70 wide + 3 gutter
    assert sorted({round(y) for _, y in slots})[:2] == [6, 44]  # margin, + 37 high + 1 gutter
    assert "page-break-after: always" in html


def test_html_thermal_margins_and_lab_mrn_omitted():
    layout = LabelLayoutConfig(width_mm=50, height_mm=30, margin_top_mm=3, margin_left_mm=4,
                               sheet_mode="thermal")
    html = build_label_html([{"patient_name": "A", "sample_id": "S1", "sample_ean13": "2100000000107"}],
                            layout, "lab_sample")
    assert "MRN:" not in html
    left = min(float(x) for x in re.findall(r'<text x="([\d.]+)"', html))
    assert left >= 4 * mm  # margin_left keeps text off the sticker edge
    html2 = build_label_html([{"patient_name": "A", "sample_id": "S1", "mrn": "KTH-1"}], layout, "lab_sample")
    assert "MRN: KTH-1" in html2


# ── 14: barcodes ─────────────────────────────────────────────────────────

def test_code128_rejects_unencodable_payloads():
    assert code128_encodable("KTH-2026-00042")
    assert not code128_encodable("MÄRZ-1")
    assert barcode_payload("MÄRZ-1", "code128") is None
    assert barcode_payload("రవి", "code128") is None
    assert build_barcode_drawing("MÄRZ-1", max_width=60 * mm, max_height=10 * mm, symbology="code128") is None
    assert build_barcode_drawing("KTH-2026-00042", max_width=60 * mm, max_height=10 * mm) is not None


def test_long_payload_returns_none_instead_of_unreadable_bars():
    assert build_barcode_drawing("X" * 60, max_width=20 * mm, max_height=8 * mm, symbology="code128") is None
    measured = measure_fitted_size("2300000000108", 40 * mm, 10 * mm, dpi=600)
    assert measured is not None and measured[3] + 1e-9 >= MIN_READABLE_MODULE_PT


def test_labels_still_build_with_unencodable_values():
    layout = LabelLayoutConfig(width_mm=50, height_mm=30)
    pdf = build_label_pdf([{"mrn": "MÄRZ-7", "patient_name": "Ä"}], layout, "patient_file")
    assert pdf[:4] == b"%PDF"
    assert "MÄRZ-7" in "".join(_pages(pdf))
    html = build_label_html([{"mrn": "MÄRZ-7"}], layout, "patient_file")
    assert "<rect" not in html and "MÄRZ-7" in html  # the value, never unreadable bars
