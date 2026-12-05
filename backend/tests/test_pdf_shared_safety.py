"""Shared PDF safety layer: markup-safe paragraphs, aligned tables, safe
images, amount helpers, page frames and print-layout options."""
from io import BytesIO

import pytest
from reportlab.lib.styles import getSampleStyleSheet

from app.utils import pdf_service as ps
from app.utils.pdf_layout import normalize_pdf_layout, use_pdf_layout

NORMAL = getSampleStyleSheet()["Normal"]


# ---------------------------------------------------------------- Paragraph
@pytest.mark.parametrize(
    "text, expected",
    [
        ("Ravi <b", "Ravi <b"),
        ("pain in <i>left leg", "pain in left leg"),
        ("A&B Syrup", "A&B Syrup"),
        ("1-2 Main Rd <Near Bus Stand>", "1-2 Main Rd <Near Bus Stand>"),
        ("SpO2 <90 for 2h", "SpO2 <90 for 2h"),
        ("<b>Name:</b> Sita & Ram", "Name: Sita & Ram"),
        ("already &amp; escaped", "already & escaped"),
        (None, ""),
        (1234, "1234"),
    ],
)
def test_paragraph_never_fails_and_keeps_text(text, expected):
    p = ps.Paragraph(text, NORMAL)
    p.wrap(300, 100)
    assert p.getPlainText() == expected


def test_paragraph_keeps_authored_markup():
    p = ps.Paragraph("<b>Total</b><br/><font size='7'>incl. tax</font>", NORMAL)
    assert p.getPlainText().startswith("Total")
    assert any(getattr(f, "fontName", "").endswith("Bold") for f in p.frags)


def test_esc_handles_none_newlines_and_markup():
    assert ps._esc(None) == ""
    assert ps._esc("  ") == ""
    assert ps._esc("a<b>\nc & d") == "a&lt;b&gt;<br/>c &amp; d"
    assert ps._esc("x\ny", newlines=False) == "x\ny"


# ---------------------------------------------------------------- Table align
def test_table_align_right_moves_paragraph_cells():
    cell = ps.Paragraph("1,234.00", ps._paragraph_style("n", fontSize=9))
    t = ps.Table([["Amount", cell]], colWidths=[100, 100])
    t.setStyle(ps._table_style([("ALIGN", (1, 0), (1, -1), "RIGHT")]))
    assert cell.style.alignment == 2


def test_table_align_leaves_explicit_center_alone():
    centred = ps._paragraph_style("c", fontSize=9, alignment=1)
    cell = ps.Paragraph("x", centred)
    t = ps.Table([[cell]], colWidths=[100])
    t.setStyle(ps._table_style([("ALIGN", (0, 0), (-1, -1), "RIGHT")]))
    assert cell.style.alignment == 1


def test_number_align_setting_remaps_right_columns():
    with use_pdf_layout({"number_align": "left"}):
        style = ps._table_style([("ALIGN", (1, 0), (1, -1), "RIGHT")])
    assert ("ALIGN", (1, 0), (1, -1), "LEFT") in style.getCommands()


def test_body_align_does_not_center_table_labels():
    with use_pdf_layout({"body_align": "center"}):
        label = ps._paragraph_style("lbl", fontSize=9, fontName="Helvetica-Bold")
        loose = ps.Paragraph("Running text", label)
        cell = ps.Paragraph("Name:", label)
        ps.Table([[cell]], colWidths=[100])
    assert loose.style.alignment == 1  # running text follows the setting
    assert cell.style.alignment == 0  # table label keeps its place


# ---------------------------------------------------------------- Fonts
def test_times_maps_inherited_fonts_and_table_defaults():
    with use_pdf_layout({"typeface": "times", "size": "large"}):
        st = ps._paragraph_style("x", parent=NORMAL, fontSize=10)
        cmds = ps._table_style([("FONTSIZE", (0, 0), (-1, -1), 8)]).getCommands()
        canvas_font = ps._canvas_font("Helvetica-Bold")
    assert st.fontName == "Times-Roman"
    assert ("FONTNAME", (0, 0), (-1, -1), "Times-Roman") in cmds
    assert any(c[0] == "FONTSIZE" and abs(c[3] - 8 * 1.15) < 1e-6 for c in cmds)
    assert canvas_font == "Times-Bold"


# ---------------------------------------------------------------- Image
def test_image_rejects_corrupt_and_missing_files(tmp_path):
    bad = tmp_path / "logo.png"
    bad.write_bytes(b"not an image")
    with pytest.raises(Exception):
        ps.Image(str(bad), width=60, height=60)
    with pytest.raises(FileNotFoundError):
        ps.Image(str(tmp_path / "missing.png"), width=60, height=60)
    with pytest.raises(FileNotFoundError):
        ps.Image(str(tmp_path), width=60, height=60)  # a directory


def test_image_keeps_aspect_ratio(tmp_path):
    from PIL import Image as PILImage

    path = tmp_path / "wide.png"
    PILImage.new("RGB", (400, 100), "white").save(path)
    img = ps.Image(str(path), width=60, height=60)
    assert img.drawWidth == pytest.approx(60)
    assert img.drawHeight == pytest.approx(15)


# ---------------------------------------------------------------- Amounts
@pytest.mark.parametrize(
    "amount, words",
    [
        (0, "Rupees Zero Only"),
        (None, "Rupees Zero Only"),
        (1500.75, "Rupees One Thousand Five Hundred and Seventy Five Paise Only"),
        (0.75, "Rupees Zero and Seventy Five Paise Only"),
        (-50, "Minus Rupees Fifty Only"),
        (1_234_567_890, "Rupees One Hundred Twenty Three Crore Forty Five Lakh "
                        "Sixty Seven Thousand Eight Hundred Ninety Only"),
        ("2,00,000", "Rupees Two Lakh Only"),
    ],
)
def test_amount_in_words(amount, words):
    assert ps._amount_in_words(amount) == words


def test_money_and_num_tolerate_junk():
    assert ps._money(None) == "0.00"
    assert ps._money("1234.5") == "1,234.50"
    assert ps._money("abc") == "0.00"
    assert ps._num(None) == 0.0
    assert ps._num("1,200.5") == 1200.5


# ---------------------------------------------------------------- Layout model
def test_layout_offsets_are_clamped_and_round_trip():
    layout = normalize_pdf_layout({
        "offset_x_mm": 99, "offset_y_mm": "-3.25", "continuation_top_mm": "nan",
        "number_align": "CENTER",
    })
    assert layout.offset_x_mm == 20.0
    assert layout.offset_y_mm == pytest.approx(-3.2, abs=0.06)
    assert layout.continuation_top_mm == 0.0
    assert layout.number_align == "center"
    assert normalize_pdf_layout(layout.to_dict()) == layout


# ---------------------------------------------------------------- Page frames
def _page_text_tops(pdf_bytes):
    """Highest text baseline (y) on each page."""
    from PyPDF2 import PdfReader

    if hasattr(pdf_bytes, "getvalue"):
        pdf_bytes = pdf_bytes.getvalue()
    tops = []
    for page in PdfReader(BytesIO(pdf_bytes)).pages:
        ys = []

        def visit(text, cm, tm, *_):
            if text.strip():
                ys.append(tm[5] * cm[3] + cm[5])

        page.extract_text(visitor_text=visit)
        tops.append(max(ys) if ys else None)
    return tops


def _long_bill():
    return {
        "bill_number": "B-1", "bill_date": "2026-01-01T00:00:00",
        "patient_name": "Ravi", "payment_method": "Cash",
        "items": [{"item_name": f"Item {i}", "item_code": "C", "total_price": 10} for i in range(120)],
        "subtotal": 1200, "discount_amount": 0, "total_amount": 1200,
        "amount_paid": 1200, "balance_due": 0,
    }


HOSPITAL = {"name": "Test Hospital", "address": "", "phone": "", "email": ""}


def test_continuation_pages_clear_preprinted_letterhead():
    pytest.importorskip("PyPDF2")
    pdf = ps.PDFService().generate_bill_pdf(
        _long_bill(), HOSPITAL, include_header=False, letterhead_gap_pt=120)
    tops = _page_text_tops(pdf)
    assert len(tops) >= 2
    page_h = 841.89
    for top in tops[1:]:
        assert top <= page_h - 120, "page 2+ prints inside the letterhead band"


def test_continuation_pages_have_top_margin_with_header():
    pytest.importorskip("PyPDF2")
    pdf = ps.PDFService().generate_bill_pdf(_long_bill(), HOSPITAL, include_header=True)
    tops = _page_text_tops(pdf)
    assert len(tops) >= 2
    for top in tops[1:]:
        assert top <= 841.89 - ps.CONTINUATION_TOP_PT


def test_frame_width_matches_page_width(monkeypatch):
    captured = {}
    real = ps._build_document

    def spy(doc, elements, cb):
        real(doc, elements, cb)
        captured["frame"] = doc.pageTemplates[0].frames[0]
        captured["doc"] = doc

    monkeypatch.setattr(ps, "_build_document", spy)
    ps.PDFService().generate_bill_pdf(_long_bill(), HOSPITAL)
    frame, doc = captured["frame"], captured["doc"]
    assert frame._aW == pytest.approx(doc.width)
    assert frame._aW == pytest.approx(ps._usable_width(60))


def test_print_offset_shifts_frames(monkeypatch):
    captured = {}
    real = ps._build_document

    def spy(doc, elements, cb):
        real(doc, elements, cb)
        captured["x"] = doc.pageTemplates[0].frames[0]._x1
        captured["left"] = doc.leftMargin

    monkeypatch.setattr(ps, "_build_document", spy)
    ps.PDFService().generate_bill_pdf(_long_bill(), HOSPITAL, pdf_layout={"offset_x_mm": 5})
    assert captured["x"] - captured["left"] == pytest.approx(5 * 72 / 25.4)
