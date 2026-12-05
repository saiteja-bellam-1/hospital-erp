"""Print alignment test page.

One page the hospital prints on its own stationery to line up the print
offset: mm rulers along the top and left paper edges, crosshairs at the four
corners of the content area and at its centre, and a note of the current
offsets and margins.

The rulers are drawn at fixed paper positions (no offset) so they show where
the printer actually puts the page. The content box and crosshairs move with
``offset_x_mm`` / ``offset_y_mm`` exactly like real documents do, so the user
prints, measures, adjusts the offset and prints again.
"""
from __future__ import annotations

from io import BytesIO
from typing import Any

from reportlab.pdfgen import canvas as rl_canvas

from app.utils.pdf_layout import MM_TO_PT, PdfLayout, normalize_pdf_layout

# Matches the portrait generators: 30pt side margins (× margin factor), 20pt
# bottom margin, ~10mm top on pages without a letterhead band.
SIDE_MARGIN_PT = 30.0
BOTTOM_MARGIN_PT = 20.0
DEFAULT_TOP_PT = 28.0
RULER_DEPTH_PT = 7 * MM_TO_PT
CROSS_ARM_PT = 5 * MM_TO_PT


def content_box(
    layout: PdfLayout,
    *,
    include_header: bool = True,
    letterhead_gap_mm: float = 0.0,
    footer_gap_mm: float = 0.0,
) -> dict[str, float]:
    """Content rectangle in PDF points (origin bottom-left), offset applied."""
    width, height = layout.pagesize
    side = SIDE_MARGIN_PT * layout.margin_factor
    if include_header:
        top_band = DEFAULT_TOP_PT
    else:
        top_band = max(float(letterhead_gap_mm or 0) * MM_TO_PT, DEFAULT_TOP_PT)
    bottom = BOTTOM_MARGIN_PT + max(float(footer_gap_mm or 0), 0.0) * MM_TO_PT
    dx = layout.offset_x_pt
    dy = layout.offset_y_pt
    return {
        "left": side + dx,
        "right": width - side + dx,
        "top": height - top_band - dy,
        "bottom": bottom - dy,
        "top_band_pt": top_band,
        "side_pt": side,
        "bottom_pt": bottom,
    }


def _ruler_top(c, width: float, height: float) -> None:
    c.setLineWidth(0.4)
    c.setFont("Helvetica", 5.5)
    mm = 0
    while mm * MM_TO_PT <= width:
        x = mm * MM_TO_PT
        tick = 4.0 if mm % 10 == 0 else (2.5 if mm % 5 == 0 else 1.4)
        c.line(x, height, x, height - tick * MM_TO_PT)
        if mm % 10 == 0 and mm and x < width - 3 * MM_TO_PT:
            c.drawCentredString(x, height - 6.3 * MM_TO_PT, str(mm))
        mm += 1


def _ruler_left(c, height: float) -> None:
    c.setLineWidth(0.4)
    c.setFont("Helvetica", 5.5)
    mm = 0
    while mm * MM_TO_PT <= height:
        y = height - mm * MM_TO_PT
        tick = 4.0 if mm % 10 == 0 else (2.5 if mm % 5 == 0 else 1.4)
        c.line(0, y, tick * MM_TO_PT, y)
        if mm % 10 == 0 and mm:
            c.drawString(4.6 * MM_TO_PT, y - 2, str(mm))
        mm += 1


def _crosshair(c, x: float, y: float, label: str | None = None) -> None:
    c.setLineWidth(0.5)
    c.line(x - CROSS_ARM_PT, y, x + CROSS_ARM_PT, y)
    c.line(x, y - CROSS_ARM_PT, x, y + CROSS_ARM_PT)
    c.circle(x, y, 1.6 * MM_TO_PT, stroke=1, fill=0)
    if label:
        c.setFont("Helvetica", 6)
        c.drawString(x + 2.2 * MM_TO_PT, y + 2.2 * MM_TO_PT, label)


def _fmt_mm(value: float) -> str:
    return f"{value:+.1f} mm" if value else "0 mm"


def generate_calibration_pdf(
    pdf_layout: PdfLayout | dict[str, Any] | None,
    *,
    include_header: bool = True,
    letterhead_gap_mm: float = 0.0,
    footer_gap_mm: float = 0.0,
) -> BytesIO:
    layout = pdf_layout if isinstance(pdf_layout, PdfLayout) else normalize_pdf_layout(pdf_layout)
    width, height = layout.pagesize
    box = content_box(
        layout,
        include_header=include_header,
        letterhead_gap_mm=letterhead_gap_mm,
        footer_gap_mm=footer_gap_mm,
    )

    buf = BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=(width, height))
    c.setTitle("Print alignment test page")
    c.setStrokeColorRGB(0, 0, 0)
    c.setFillColorRGB(0, 0, 0)

    # Pre-printed letterhead band (shifted with the content).
    if not include_header and box["top_band_pt"] > DEFAULT_TOP_PT:
        c.saveState()
        c.setFillGray(0.93)
        c.setStrokeGray(0.6)
        c.setDash(2, 2)
        band_bottom = box["top"]
        c.rect(
            box["left"], band_bottom, box["right"] - box["left"], height - layout.offset_y_pt - band_bottom,
            stroke=1, fill=1,
        )
        c.setFillGray(0.4)
        c.setFont("Helvetica", 7)
        c.drawCentredString((box["left"] + box["right"]) / 2, band_bottom + 4, "Pre-printed letterhead area")
        c.restoreState()

    # Content area outline (offset applied).
    c.saveState()
    c.setStrokeGray(0.55)
    c.setDash(3, 3)
    c.setLineWidth(0.5)
    c.rect(box["left"], box["bottom"], box["right"] - box["left"], box["top"] - box["bottom"], stroke=1, fill=0)
    c.restoreState()

    cx = (box["left"] + box["right"]) / 2
    cy = (box["top"] + box["bottom"]) / 2
    _crosshair(c, box["left"], box["top"], "TL")
    _crosshair(c, box["right"], box["top"], None)
    c.setFont("Helvetica", 6)
    c.drawRightString(box["right"] - 2.2 * MM_TO_PT, box["top"] + 2.2 * MM_TO_PT, "TR")
    _crosshair(c, box["left"], box["bottom"], "BL")
    _crosshair(c, box["right"], box["bottom"], None)
    c.drawRightString(box["right"] - 2.2 * MM_TO_PT, box["bottom"] + 2.2 * MM_TO_PT, "BR")
    _crosshair(c, cx, cy, "Centre")

    # Explanation block (moves with the content, like real text would).
    paper = "Letter" if layout.paper == "letter" else "A4"
    side_mm = box["side_pt"] / MM_TO_PT
    top_mm = box["top_band_pt"] / MM_TO_PT
    bottom_mm = box["bottom_pt"] / MM_TO_PT
    cont = (
        f"{layout.continuation_top_mm:.1f} mm"
        if layout.continuation_top_mm
        else "Auto"
    )
    lines = [
        ("Helvetica-Bold", 13, "Print alignment test page"),
        ("Helvetica", 9, f"Paper: {paper}  ·  Margins: {layout.margins}"),
        ("Helvetica", 9, f"Offset right: {_fmt_mm(layout.offset_x_mm)}  ·  Offset down: {_fmt_mm(layout.offset_y_mm)}"),
        ("Helvetica", 9, f"Side margin: {side_mm:.1f} mm  ·  Top: {top_mm:.1f} mm  ·  Bottom: {bottom_mm:.1f} mm"),
        ("Helvetica", 9, f"Page 2+ top margin: {cont}"),
        ("Helvetica", 8, ""),
        ("Helvetica", 8, "1. Print this page at 100% / Actual size (not 'Fit to page')."),
        ("Helvetica", 8, f"2. With a ruler, measure from the left paper edge to the TL crosshair. It should be {side_mm + layout.offset_x_mm:.1f} mm."),
        ("Helvetica", 8, f"3. Measure from the top paper edge to the TL crosshair. It should be {top_mm + layout.offset_y_mm:.1f} mm."),
        ("Helvetica", 8, "4. If it lands too far left, increase 'Move right'. Too high, increase 'Move down'."),
        ("Helvetica", 8, "5. The rulers are fixed to the paper: if they don't start at the edge, the printer itself is shifting."),
    ]
    y = cy - 16 * MM_TO_PT
    for font, size, text in lines:
        c.setFont(font, size)
        if text:
            c.drawCentredString(cx, y, text)
        y -= size + 5

    # Paper rulers last so nothing covers them: fixed to the sheet, never offset.
    c.setFillColorRGB(0, 0, 0)
    c.setStrokeColorRGB(0, 0, 0)
    _ruler_top(c, width, height)
    _ruler_left(c, height)

    c.showPage()
    c.save()
    buf.seek(0)
    return buf
