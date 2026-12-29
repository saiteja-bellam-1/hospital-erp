"""Thermal / Avery label PDF + HTML generation (non-A4 page sizes)."""
from __future__ import annotations

import io
from dataclasses import dataclass, replace
from typing import Any, List, Optional

from fastapi import HTTPException, Query
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

from app.utils.barcode_draw import (
    DEFAULT_LABEL_CODE_TYPE,
    DEFAULT_LABEL_DPI,
    LabelSymbol,
    draw_linear_barcode,
    fit_label_symbol,
    normalize_label_code_type,
    normalize_label_dpi,
)
from app.utils.pdf_settings import (
    MAX_LABEL_DIM_MM,
    MAX_LABELS_PER_AXIS,
    MIN_LABEL_HEIGHT_MM,
    MIN_LABEL_WIDTH_MM,
    apply_thermal_roll_layout,
)
from app.utils.svg_canvas import SvgCanvas, paint_drawing, print_page_html

# Shares of the full sticker. The barcode band is whatever remains, so a
# 38×25 mm sticker and a 70×40 mm sticker keep the same arrangement.
PHARMACY_PAD_X = 0.025
PHARMACY_PAD_Y = 0.018
PHARMACY_GAP = 0.012
PHARMACY_HEADER = 0.12
PHARMACY_FOOTER = 0.50
LAB_PAD_X = 0.025
LAB_PAD_Y = 0.018
LAB_GAP = 0.014
LAB_HEADER = 0.34
LAB_FOOTER = 0.16
PATIENT_PAD_X = 0.028
PATIENT_PAD_Y = 0.018
PATIENT_GAP = 0.012
PATIENT_BARCODE = 0.34
# Floor so a short sticker still has a scannable bar after text takes its share.
MIN_BARCODE_SHARE = 0.20
# Below this a printed line is too small to read, so the least useful lines
# are dropped instead of shrinking every line further.
MIN_LINE_MM = 2.1
# Digits under the bars: tall enough to key in by hand, or not printed at all.
DIGITS_MM = 2.1
# Stickers shorter than this have no room for a name line above the bars.
SHORT_STICKER_MM = 18.0
# Blank edge kept free of bars so a roll that feeds slightly off still scans.
EDGE_SAFETY_MM = 0.5
MAX_COPIES = 500
MAX_LABELS_PER_JOB = 1000
# Kept for callers that still want a nominal text-to-bar clearance.
TEXT_BARCODE_GAP = 0.6 * mm
# Known Code128 payload for calibration stickers (also a valid EAN-13 check digit).
TEST_LABEL_BARCODE = "2300000000108"


def _text_ascent_mm(size_pt: float) -> float:
    """Approximate Helvetica ascent height in mm for a font size in points."""
    return _pt_to_mm(size_pt * 0.72)


def _text_descent_mm(size_pt: float) -> float:
    return _pt_to_mm(size_pt * 0.28)



@dataclass(frozen=True)
class StickerBands:
    """Horizontal bands in millimetres. They sum to the sticker height."""

    pad_x_mm: float
    pad_y_mm: float
    gap_mm: float
    header_mm: float
    barcode_mm: float
    footer_mm: float
    inner_w_mm: float
    width_mm: float
    height_mm: float
    gap_count: int


def font_pt_for_band(band_mm: float, fill: float = 0.82) -> float:
    """Point size whose em box fills `fill` of one text band."""
    if band_mm <= 0:
        return 1.0
    return band_mm * fill * 72.0 / 25.4


def sticker_bands(
    width_mm: float,
    height_mm: float,
    *,
    header: float,
    footer: float,
    pad_x: float,
    pad_y: float,
    gap: float,
    gap_count: int = 2,
) -> StickerBands:
    """Split a sticker into padding, header, barcode, and footer by percentage."""
    gaps = max(0, gap_count) * gap
    fixed = (2 * pad_y) + gaps
    room = max(0.0, 1.0 - fixed)
    header_r = max(0.0, header)
    footer_r = max(0.0, footer)
    if header_r + footer_r > room - MIN_BARCODE_SHARE and header_r + footer_r > 0:
        scale = max(0.0, (room - MIN_BARCODE_SHARE) / (header_r + footer_r))
        header_r *= scale
        footer_r *= scale
    barcode_r = max(0.0, 1.0 - fixed - header_r - footer_r)
    w = float(width_mm)
    h = float(height_mm)
    return StickerBands(
        pad_x_mm=w * pad_x,
        pad_y_mm=h * pad_y,
        gap_mm=h * gap,
        header_mm=h * header_r,
        barcode_mm=h * barcode_r,
        footer_mm=h * footer_r,
        inner_w_mm=w * (1.0 - 2 * pad_x),
        width_mm=w,
        height_mm=h,
        gap_count=max(0, gap_count),
    )


def pharmacy_sticker_bands(width_mm: float, height_mm: float, *, show_header: bool) -> StickerBands:
    return sticker_bands(
        width_mm,
        height_mm,
        header=PHARMACY_HEADER if show_header else 0.0,
        footer=PHARMACY_FOOTER,
        pad_x=PHARMACY_PAD_X,
        pad_y=PHARMACY_PAD_Y,
        gap=PHARMACY_GAP,
        gap_count=2 if show_header else 1,
    )


def lab_sticker_bands(width_mm: float, height_mm: float, *, show_footer: bool) -> StickerBands:
    return sticker_bands(
        width_mm,
        height_mm,
        header=LAB_HEADER,
        footer=LAB_FOOTER if show_footer else 0.0,
        pad_x=LAB_PAD_X,
        pad_y=LAB_PAD_Y,
        gap=LAB_GAP,
        gap_count=2 if show_footer else 1,
    )


def patient_sticker_bands(width_mm: float, height_mm: float) -> StickerBands:
    footer = 1.0 - (2 * PATIENT_PAD_Y) - PATIENT_GAP - PATIENT_BARCODE
    return sticker_bands(
        width_mm,
        height_mm,
        header=0.0,
        footer=footer,
        pad_x=PATIENT_PAD_X,
        pad_y=PATIENT_PAD_Y,
        gap=PATIENT_GAP,
        gap_count=1,
    )


# Query / dialog keys that may override saved hospital label settings.
LABEL_LAYOUT_OVERRIDE_KEYS = frozenset({
    "width_mm",
    "height_mm",
    "labels_per_row",
    "labels_per_column",
    "margin_top_mm",
    "margin_left_mm",
    "gutter_mm",
    "gutter_v_mm",
    "sheet_mode",
    "sheet_width_mm",
    "sheet_height_mm",
    "dpi",
    "roll_width_mm",
    "offset_x_mm",
    "offset_y_mm",
    "code_type",
})


@dataclass(frozen=True)
class LabelLayoutConfig:
    width_mm: float = 50.0
    height_mm: float = 30.0
    labels_per_row: int = 1
    labels_per_column: int = 1
    margin_top_mm: float = 2.0
    margin_left_mm: float = 2.0
    gutter_mm: float = 2.0
    sheet_mode: str = "thermal"  # thermal | avery
    sheet_width_mm: float = 210.0
    sheet_height_mm: float = 297.0
    show_lab_name: bool = True
    lab_name_override: Optional[str] = None
    show_pharmacy_name: bool = True
    pharmacy_name_override: Optional[str] = None
    dpi: int = DEFAULT_LABEL_DPI
    # Vertical gap between label rows. None = same as gutter_mm (horizontal).
    gutter_v_mm: Optional[float] = None
    # Backing-paper width. 0 = exactly the stickers and the gaps between them.
    roll_width_mm: float = 0.0
    # Nudge the whole print: + is right / down.
    offset_x_mm: float = 0.0
    offset_y_mm: float = 0.0
    code_type: str = DEFAULT_LABEL_CODE_TYPE
    # Sticker area outside the text inset. Bars may use it as quiet zone.
    bleed_left_mm: float = 0.0
    bleed_right_mm: float = 0.0

    @property
    def gap_v_mm(self) -> float:
        return self.gutter_mm if self.gutter_v_mm is None else self.gutter_v_mm

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> "LabelLayoutConfig":
        if not data:
            return cls()
        normalized = apply_thermal_roll_layout(dict(data))
        return cls(
            width_mm=_clamp(normalized.get("width_mm"), MIN_LABEL_WIDTH_MM, MAX_LABEL_DIM_MM, 50.0),
            height_mm=_clamp(normalized.get("height_mm"), MIN_LABEL_HEIGHT_MM, MAX_LABEL_DIM_MM, 30.0),
            labels_per_row=min(MAX_LABELS_PER_AXIS, max(1, int(normalized.get("labels_per_row", 1)))),
            labels_per_column=max(1, int(normalized.get("labels_per_column", 1))),
            margin_top_mm=float(normalized.get("margin_top_mm", 2)),
            margin_left_mm=float(normalized.get("margin_left_mm", 2)),
            gutter_mm=float(normalized.get("gutter_mm", 2)),
            sheet_mode=str(normalized.get("sheet_mode", "thermal")),
            sheet_width_mm=float(normalized.get("sheet_width_mm", 210)),
            sheet_height_mm=float(normalized.get("sheet_height_mm", 297)),
            show_lab_name=bool(normalized.get("show_lab_name", True)),
            lab_name_override=normalized.get("lab_name_override") or None,
            show_pharmacy_name=bool(normalized.get("show_pharmacy_name", True)),
            pharmacy_name_override=normalized.get("pharmacy_name_override") or None,
            dpi=normalize_label_dpi(normalized.get("dpi", DEFAULT_LABEL_DPI)),
            gutter_v_mm=_optional_gutter(normalized.get("gutter_v_mm")),
            roll_width_mm=_clamp(normalized.get("roll_width_mm"), 0.0, 300.0, 0.0),
            offset_x_mm=_clamp(normalized.get("offset_x_mm"), -10.0, 10.0, 0.0),
            offset_y_mm=_clamp(normalized.get("offset_y_mm"), -10.0, 10.0, 0.0),
            code_type=normalize_label_code_type(normalized.get("code_type")),
        )


def _clamp(value: Any, low: float, high: float, default: float) -> float:
    try:
        return max(low, min(high, float(value)))
    except (TypeError, ValueError):
        return default


def _optional_gutter(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return max(0.0, min(20.0, float(value)))
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class LabelPrintRequest:
    """Layout overrides and print-run options read from a label URL."""

    overrides: dict[str, Any]
    copies: int = 1
    start_slot: int = 1
    preview: bool = False


def label_print_request(
    width_mm: Optional[float] = None,
    height_mm: Optional[float] = None,
    labels_per_row: Optional[int] = None,
    labels_per_column: Optional[int] = None,
    margin_top_mm: Optional[float] = None,
    margin_left_mm: Optional[float] = None,
    gutter_mm: Optional[float] = None,
    gutter_v_mm: Optional[float] = None,
    sheet_mode: Optional[str] = None,
    sheet_width_mm: Optional[float] = None,
    sheet_height_mm: Optional[float] = None,
    dpi: Optional[int] = None,
    roll_width_mm: Optional[float] = None,
    offset_x_mm: Optional[float] = None,
    offset_y_mm: Optional[float] = None,
    code_type: Optional[str] = None,
    copies: int = Query(1, ge=1, le=MAX_COPIES),
    start_slot: int = Query(1, ge=1, le=200),
    preview: bool = False,
) -> LabelPrintRequest:
    """FastAPI dependency shared by every label endpoint.

    `start_slot` skips stickers already peeled off the first row; `preview`
    marks a request that only draws the on-screen preview (not audited).
    """
    raw = {
        "width_mm": width_mm,
        "height_mm": height_mm,
        "labels_per_row": labels_per_row,
        "labels_per_column": labels_per_column,
        "margin_top_mm": margin_top_mm,
        "margin_left_mm": margin_left_mm,
        "gutter_mm": gutter_mm,
        "gutter_v_mm": gutter_v_mm,
        "sheet_mode": sheet_mode,
        "sheet_width_mm": sheet_width_mm,
        "sheet_height_mm": sheet_height_mm,
        "dpi": dpi,
        "roll_width_mm": roll_width_mm,
        "offset_x_mm": offset_x_mm,
        "offset_y_mm": offset_y_mm,
        "code_type": code_type,
    }
    return LabelPrintRequest(
        overrides={k: v for k, v in raw.items() if v is not None},
        copies=copies,
        start_slot=start_slot,
        preview=preview,
    )


def repeat_labels(
    labels: List[dict[str, Any]],
    copies: int = 1,
    quantities: Optional[List[int]] = None,
) -> List[dict[str, Any]]:
    """Repeat each label: its own quantity (when given) times `copies`."""
    counts = list(quantities) if quantities is not None else [1] * len(labels)
    if len(counts) != len(labels):
        raise ValueError("Give one quantity per label")
    total = sum(max(0, int(n)) for n in counts) * max(1, copies)
    if total < 1:
        raise ValueError("Nothing to print: every quantity is zero")
    if total > MAX_LABELS_PER_JOB:
        raise ValueError(f"{total} stickers in one print; the limit is {MAX_LABELS_PER_JOB}")
    out: List[dict[str, Any]] = []
    for label, count in zip(labels, counts):
        out.extend([label] * (max(0, int(count)) * max(1, copies)))
    return out


def merge_label_layout(
    base: Optional[dict[str, Any]],
    overrides: Optional[dict[str, Any]] = None,
) -> LabelLayoutConfig:
    """Merge hospital defaults with per-print overrides.

    A lone sticker keeps the full row of a 2- or 3-across roll: the page has to
    match the paper that is loaded, however few stickers carry print.
    """
    data = dict(base or {})
    if overrides:
        for key, value in overrides.items():
            if key in LABEL_LAYOUT_OVERRIDE_KEYS and value is not None:
                data[key] = value
    return LabelLayoutConfig.from_dict(data)


def _truncate(text: str, max_len: int) -> str:
    t = (text or "").strip()
    if len(t) <= max_len:
        return t
    return t[: max_len - 1] + "…"


def _truncate_to_width(
    c: canvas.Canvas,
    text: str,
    font: str,
    size: float,
    max_width: float,
) -> str:
    t = (text or "").strip()
    if not t or max_width <= 0:
        return ""
    if c.stringWidth(t, font, size) <= max_width:
        return t
    ell = "…"
    while len(t) > 1 and c.stringWidth(t + ell, font, size) > max_width:
        t = t[:-1]
    return (t + ell) if t else ell


def _fit_font_size(
    c: canvas.Canvas,
    text: str,
    font: str,
    max_pt: float,
    min_pt: float,
    max_width: float,
) -> float:
    if not text or max_width <= 0:
        return min_pt
    if c.stringWidth(text, font, max_pt) <= max_width:
        return max_pt
    pt = min(max_pt, float(int(max_pt)))
    while pt >= min_pt:
        if c.stringWidth(text, font, pt) <= max_width:
            return pt
        pt -= 0.5
    return min_pt


def _wrap_lines_to_width(
    c: canvas.Canvas,
    text: str,
    font: str,
    size: float,
    max_width: float,
    max_lines: int = 4,
) -> List[str]:
    words = (text or "").strip().split()
    if not words or max_width <= 0:
        return []
    lines: List[str] = []
    current = ""
    for word in words:
        trial = f"{current} {word}".strip()
        if c.stringWidth(trial, font, size) <= max_width:
            current = trial
            continue
        if current:
            lines.append(current)
            if len(lines) >= max_lines:
                current = ""
                break
        current = word
        if c.stringWidth(current, font, size) > max_width:
            current = _truncate_to_width(c, word, font, size, max_width)
    if current and len(lines) < max_lines:
        lines.append(current)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
    if len(lines) == max_lines and len(words) > 1:
        lines[-1] = _truncate_to_width(c, lines[-1], font, size, max_width)
    return lines


def _pt_to_mm(pt: float) -> float:
    return pt * (25.4 / 72.0)


def _font_ascent_pt(font: str, size: float) -> float:
    try:
        from reportlab.pdfbase.pdfmetrics import getAscent

        return getAscent(font) * size / 1000.0
    except Exception:
        return size * 0.72


def _content_rect(
    layout: LabelLayoutConfig,
    x0: float,
    y0: float,
) -> tuple[float, float, float, float]:
    """Drawable area inside a label slot (x, y, width, height). y is bottom edge."""
    w = layout.width_mm * mm
    h = layout.height_mm * mm
    if layout.sheet_mode == "thermal":
        inset_l = layout.margin_left_mm * mm
        inset_t = layout.margin_top_mm * mm
        inset_b = max(0.8 * mm, inset_t * 0.35)
        inset_r = max(0.5 * mm, inset_l * 0.35)
        cx = x0 + inset_l
        cy = y0 + inset_b
        cw = max(1.0, w - inset_l - inset_r)
        ch = max(1.0, h - inset_t - inset_b)
        return cx, cy, cw, ch
    pad = 1.0 * mm
    return x0 + pad, y0 + pad, w - 2 * pad, h - 2 * pad


def _slot_baseline(slot_bottom: float, slot_h: float, pt: float) -> float:
    ascent = pt * 0.72
    descent = pt * 0.22
    extra = slot_h - ascent - descent
    return slot_bottom + descent + max(0.0, extra / 2.0)


def _draw_band_text(
    c: canvas.Canvas,
    text: str,
    font: str,
    max_pt: float,
    x: float,
    slot_bottom: float,
    slot_h: float,
    max_width: float,
    *,
    align: str = "left",
) -> None:
    shown_src = (text or "").strip()
    if slot_h <= 0 or max_width <= 0 or not shown_src:
        return
    min_pt = max(1.0, max_pt * 0.55)
    pt = _fit_font_size(c, shown_src, font, max_pt, min_pt, max_width)
    c.setFont(font, pt)
    shown = _truncate_to_width(c, shown_src, font, pt, max_width)
    baseline = _slot_baseline(slot_bottom, slot_h, pt)
    if align == "center":
        c.drawCentredString(x + max_width / 2.0, baseline, shown)
    elif align == "right":
        c.drawRightString(x + max_width, baseline, shown)
    else:
        c.drawString(x, baseline, shown)


def _sticker_symbol(
    layout: LabelLayoutConfig, values: List[str], bars_h: float,
) -> Optional[LabelSymbol]:
    """Largest scannable symbol for this sticker (bars, else a QR code)."""
    full_w = layout.width_mm + layout.bleed_left_mm + layout.bleed_right_mm
    return fit_label_symbol(
        values,
        bars_width=(full_w - 2 * EDGE_SAFETY_MM) * mm,
        bars_height=bars_h,
        # A square beside the text: full height, at most half the width.
        qr_size=min(layout.height_mm, layout.width_mm * 0.5) * mm,
        dpi=layout.dpi,
        code_type=layout.code_type,
    )


def _digit_band(band_h: float) -> float:
    """Height kept for the digits under the bars (0 on very short bands)."""
    return max(DIGITS_MM * mm, band_h * 0.18) if band_h >= 6.0 * mm else 0.0


def _draw_bars(
    c, layout: LabelLayoutConfig, x0: float, bottom: float, band_h: float,
    symbol: Optional[LabelSymbol], fallback_text: str, *, digits: bool,
) -> None:
    """Bars centred on the whole sticker, with their digits underneath."""
    full_left = x0 - layout.bleed_left_mm * mm
    full_w = (layout.width_mm + layout.bleed_left_mm + layout.bleed_right_mm) * mm
    center = full_left + full_w / 2.0
    if symbol is None:
        # Nothing scannable fits: print the value, never unreadable bars.
        _draw_band_text(
            c, fallback_text, "Helvetica-Bold", font_pt_for_band(min(4.0, band_h / mm), 0.8),
            x0, bottom, band_h, layout.width_mm * mm, align="center",
        )
        return
    digit_h = _digit_band(band_h) if digits else 0.0
    paint_drawing(c, symbol.drawing, center - symbol.drawing.width / 2.0, bottom + digit_h)
    if digit_h:
        _draw_band_text(
            c, symbol.value, "Helvetica", font_pt_for_band(digit_h / mm, 0.80),
            x0, bottom, digit_h, layout.width_mm * mm, align="center",
        )


def _bars_height(band_h: float, *, digits: bool) -> float:
    return band_h - (_digit_band(band_h) if digits else 0.0)


def _draw_lines(
    c, lines: List[tuple[str, bool]], x: float, bottom: float, w: float, h: float,
) -> None:
    """Equal-height text lines, first line on top. (text, bold) pairs."""
    if not lines or h <= 0:
        return
    line_h = h / len(lines)
    for index, (text, bold) in enumerate(reversed(lines)):
        _draw_band_text(
            c, text, "Helvetica-Bold" if bold else "Helvetica",
            font_pt_for_band(min(line_h / mm, 6.0), 0.88 if bold else 0.80),
            x, bottom + index * line_h, line_h, w,
        )


def _draw_qr_sticker(
    c, layout: LabelLayoutConfig, x0: float, y0: float,
    symbol: LabelSymbol, lines: List[tuple[str, bool]],
) -> None:
    """Small sticker: QR code on the left, the essential lines beside it."""
    h = layout.height_mm * mm
    size = symbol.drawing.width
    paint_drawing(c, symbol.drawing, x0, y0 + (h - size) / 2.0)
    text_x = x0 + size + 0.4 * mm
    keep = max(1, int(layout.height_mm / MIN_LINE_MM))
    _draw_lines(c, lines[:keep], text_x, y0, x0 + layout.width_mm * mm - text_x, h)


def _draw_lab_label(
    c: canvas.Canvas,
    layout: LabelLayoutConfig,
    x0: float,
    y0: float,
    label: dict[str, Any],
    lab_display_name: str,
) -> None:
    """Lab tube sticker: header / barcode / MRN, each a share of the sticker."""
    mrn = (label.get("mrn") or "").strip()
    patient_name = (label.get("patient_name") or "").strip()
    sample_id = label.get("sample_id") or ""
    sample_ean = label.get("sample_ean13") or ""
    bands = lab_sticker_bands(layout.width_mm, layout.height_mm, show_footer=bool(mrn))
    pad_y = bands.pad_y_mm * mm
    header_h = bands.header_mm * mm
    footer_h = bands.footer_mm * mm
    bar_h = bands.barcode_mm * mm
    ix = x0 + bands.pad_x_mm * mm
    iw = bands.inner_w_mm * mm
    footer_bottom = y0 + pad_y
    bar_bottom = footer_bottom + footer_h + (bands.gap_mm * mm if footer_h else 0.0)
    header_bottom = y0 + layout.height_mm * mm - pad_y - header_h

    symbol = _sticker_symbol(layout, [sample_ean], bar_h) if sample_ean else None
    if symbol and symbol.is_qr:
        lines = [(patient_name, True), (sample_id, False)]
        if mrn:
            lines.append((mrn, False))
        _draw_qr_sticker(c, layout, x0, y0, symbol, lines)
        return

    line_h = header_h / 2.0
    name_pt = font_pt_for_band(bands.header_mm / 2.0, 0.86)
    meta_pt = font_pt_for_band(bands.header_mm / 2.0, 0.80)
    # The patient's name matters most on a tube: the lab name only gets the
    # room the name does not need.
    needed = c.stringWidth(patient_name, "Helvetica-Bold", name_pt * 0.7)
    name_w = min(iw, max(iw * 0.62, needed))
    lab_w = iw - name_w - 1.0 * mm
    show_lab = layout.show_lab_name and lab_w >= iw * 0.2
    if not show_lab:
        name_w = iw
    _draw_band_text(
        c, patient_name, "Helvetica-Bold", name_pt, ix, header_bottom + line_h, line_h, name_w,
    )
    if show_lab:
        lab_name = layout.lab_name_override or lab_display_name or "Laboratory"
        _draw_band_text(
            c, lab_name, "Helvetica-Bold", meta_pt, ix + iw - lab_w,
            header_bottom + line_h, line_h, lab_w, align="right",
        )
    _draw_band_text(
        c, f"Sample: {sample_id}", "Helvetica", meta_pt, ix, header_bottom, line_h, iw,
    )
    if sample_ean:
        _draw_bars(c, layout, x0, bar_bottom, bar_h, symbol, sample_ean, digits=False)
    if mrn and footer_h > 0:
        _draw_band_text(
            c, f"MRN: {mrn}", "Helvetica", font_pt_for_band(bands.footer_mm, 0.82), ix,
            footer_bottom, footer_h, iw,
        )


def _draw_pharmacy_label(
    c: canvas.Canvas,
    layout: LabelLayoutConfig,
    x0: float,
    y0: float,
    label: dict[str, Any],
    pharmacy_display_name: str = "",
) -> None:
    """Medicine sticker: pharmacy name, full-width barcode, then name / batch / expiry."""
    name = (label.get("name") or "").strip()
    batch = label.get("batch_number") or ""
    expiry = str(label.get("expiry_date") or "").split("T")[0]
    barcode = label.get("batch_barcode") or label.get("barcode") or ""
    short = layout.height_mm < SHORT_STICKER_MM
    provider = ""
    if layout.show_pharmacy_name and not short:
        provider = (layout.pharmacy_name_override or pharmacy_display_name or "").strip()

    bands = pharmacy_sticker_bands(layout.width_mm, layout.height_mm, show_header=bool(provider))
    pad_y = bands.pad_y_mm * mm
    header_h = bands.header_mm * mm
    footer_h = bands.footer_mm * mm
    bar_h = bands.barcode_mm * mm
    ix = x0 + bands.pad_x_mm * mm
    iw = bands.inner_w_mm * mm
    footer_bottom = y0 + pad_y
    bar_bottom = footer_bottom + footer_h + bands.gap_mm * mm
    header_bottom = y0 + layout.height_mm * mm - pad_y - header_h

    symbol = _sticker_symbol(layout, [barcode], _bars_height(bar_h, digits=True)) if barcode else None
    if symbol and symbol.is_qr:
        _draw_qr_sticker(
            c, layout, x0, y0, symbol, [(name, True), (f"B: {batch}", False), (f"E: {expiry}", False)],
        )
        return

    if provider and header_h > 0:
        _draw_band_text(
            c, provider, "Helvetica-Bold", font_pt_for_band(bands.header_mm, 0.82), ix,
            header_bottom, header_h, iw, align="center",
        )
    if barcode:
        _draw_bars(c, layout, x0, bar_bottom, bar_h, symbol, barcode, digits=True)
    if short:
        lines = [(name, True), (f"B: {batch}  E: {expiry}", False)]
    else:
        lines = [(name, True), (f"Batch: {batch}", False), (f"Expiry: {expiry}", False)]
    _draw_lines(c, lines, ix, footer_bottom, iw, footer_h)


# Least useful patient lines first; dropped in this order on short stickers.
_PATIENT_ROW_DROP_ORDER = ("Ref Name", "Pat Type", "Order No", "Bill Date", "Doctor", "Age", "YHNO")


def _fit_patient_rows(rows: List[tuple], height_mm: float) -> List[tuple]:
    keep = max(1, int(height_mm / MIN_LINE_MM + 1e-6))
    out = list(rows)
    for prefix in _PATIENT_ROW_DROP_ORDER:
        if len(out) <= keep:
            break
        out = [row for row in out if not row[1].startswith(prefix)]
    return out


def patient_body_rows(label: dict[str, Any]) -> List[tuple]:
    """Stacked patient-file lines. A pair stays in two columns with a fixed gap share."""
    mrn = (label.get("mrn") or "").strip()
    patient_name = (label.get("patient_name") or "").strip()
    pat_type = (label.get("pat_type") or "Self Paying").strip()
    age_gender = (label.get("age_gender") or "").strip()
    bill_date = (label.get("bill_date") or "").strip()
    doctor_name = (label.get("doctor_name") or "").strip()
    consult_at = (label.get("consult_at") or "").strip()
    order_no = (label.get("order_no") or "").strip()
    ref_name = (label.get("ref_name") or "").strip()
    rows: List[tuple] = [
        ("meta", f"Pat Type:  {pat_type}", ""),
        ("meta", f"YHNO :  {mrn}" if mrn else "YHNO :  —", ""),
        ("name", f"Patient Name :  {patient_name}", ""),
        ("meta", f"Age: {age_gender}" if age_gender else "Age: —", ""),
    ]
    if bill_date:
        rows.append(("meta", f"Bill Date : {bill_date}", ""))
    if doctor_name:
        when = consult_at or bill_date
        doctor_line = f"Doctor : {doctor_name}"
        if when:
            doctor_line = f"{doctor_line}  {when}"
        rows.append(("meta", doctor_line, ""))
    if order_no:
        rows.append(("meta", f"Order No : {order_no}", ""))
    if ref_name:
        rows.append(("meta", f"Ref Name: {ref_name}", ""))
    return rows


def _draw_patient_file_label(
    c: canvas.Canvas,
    layout: LabelLayoutConfig,
    x0: float,
    y0: float,
    label: dict[str, Any],
) -> None:
    """Patient file sticker: full-width barcode, then lines that share the rest."""
    mrn = (label.get("mrn") or "").strip()
    # The numeric code finds the same patient and needs a narrower symbol.
    values = [v for v in (mrn, (label.get("mrn_ean13") or "").strip()) if v]
    bands = patient_sticker_bands(layout.width_mm, layout.height_mm)
    footer_h = bands.footer_mm * mm
    bar_h = bands.barcode_mm * mm
    ix = x0 + bands.pad_x_mm * mm
    iw = bands.inner_w_mm * mm
    footer_bottom = y0 + bands.pad_y_mm * mm
    bar_bottom = footer_bottom + footer_h + bands.gap_mm * mm

    symbol = _sticker_symbol(layout, values, _bars_height(bar_h, digits=True)) if values else None
    if symbol and symbol.is_qr:
        essentials = [
            ((label.get("patient_name") or "").strip(), True),
            (mrn, False),
            ((label.get("age_gender") or "").strip(), False),
            ((label.get("doctor_name") or "").strip(), False),
            ((label.get("bill_date") or "").strip(), False),
        ]
        _draw_qr_sticker(c, layout, x0, y0, symbol, [line for line in essentials if line[0]])
        return
    if values:
        _draw_bars(c, layout, x0, bar_bottom, bar_h, symbol, values[0], digits=True)
    rows = _fit_patient_rows(patient_body_rows(label), bands.footer_mm)
    lines = [(left, kind == "name") for kind, left, _right in rows]
    if layout.width_mm < 45.0:
        # The words "Patient Name :" would shrink the name itself.
        name = (label.get("patient_name") or "").strip()
        lines = [(name, True) if bold else (text, bold) for text, bold in lines]
    _draw_lines(c, lines, ix, footer_bottom, iw, footer_h)


# Smallest bar band worth drawing on the calibration sticker.
TEST_MIN_BAR_MM = 4.0


def _draw_test_label(
    c: canvas.Canvas,
    layout: LabelLayoutConfig,
    x0: float,
    y0: float,
    configured: Optional[LabelLayoutConfig] = None,
) -> None:
    """Calibration sticker: exclusive header / barcode / footer bands.

    On short stickers the ruler and then the scan hint are dropped so the
    barcode keeps its own band instead of overprinting the text.
    `configured` is the layout as saved (before thermal margin insets) and
    only feeds the printed "Configured W×H" line.
    """
    shown = configured or layout

    # Text extents in points (the canvas unit). _text_ascent_mm() returns a
    # millimetre count, which the old code added to point values.
    def asc(pt: float) -> float:
        return pt * 0.72

    def desc(pt: float) -> float:
        return pt * 0.28
    w = layout.width_mm * mm
    h = layout.height_mm * mm
    pad = 1.5 * mm
    title_pt = 7.0
    meta_pt = 5.5
    digit_pt = 6.0
    hint_pt = 5.0
    ruler_h = 3.5 * mm  # ruler ticks + numbers
    hint_h = 1.6 * mm + asc(hint_pt) + desc(hint_pt)

    base_header_h = (
        asc(title_pt)
        + 2.2 * mm
        + asc(meta_pt)
        + desc(meta_pt)
    )
    digit_h = asc(digit_pt) + desc(digit_pt)
    usable_top = y0 + h - pad
    usable_bottom = y0 + pad
    usable_h = usable_top - usable_bottom

    def _bar_room(with_ruler: bool, with_hint: bool) -> float:
        header = base_header_h + (ruler_h if with_ruler else 0.0)
        footer = digit_h + (hint_h if with_hint else 0.0)
        return usable_h - header - footer - 2 * TEXT_BARCODE_GAP

    show_ruler, show_hint = True, True
    if _bar_room(True, True) < TEST_MIN_BAR_MM * mm:
        show_ruler = False
    if _bar_room(show_ruler, True) < TEST_MIN_BAR_MM * mm:
        show_hint = False

    header_h = base_header_h + (ruler_h if show_ruler else 0.0)
    footer_h = digit_h + (hint_h if show_hint else 0.0)
    header_bottom = usable_top - header_h
    footer_top = usable_bottom + footer_h
    bar_bottom = footer_top + TEXT_BARCODE_GAP
    bar_top = header_bottom - TEXT_BARCODE_GAP
    # Never taller than the space between the bands.
    bar_h = bar_top - bar_bottom

    title_baseline = usable_top - asc(title_pt)
    meta_baseline = title_baseline - 2.2 * mm
    c.setFont("Helvetica-Bold", title_pt)
    c.drawString(x0 + pad, title_baseline, "KT HEALTH — TEST LABEL")
    c.setFont("Helvetica", meta_pt)
    c.drawString(
        x0 + pad,
        meta_baseline,
        f"Configured {shown.width_mm:.1f}×{shown.height_mm:.1f} mm — measure edge",
    )

    if show_ruler:
        tick_y = meta_baseline - 1.2 * mm
        c.setStrokeColorRGB(0, 0, 0)
        c.setLineWidth(0.4)
        c.line(x0 + pad, tick_y, x0 + w - pad, tick_y)
        n_ticks = max(1, int(layout.width_mm // 10))
        for i in range(n_ticks + 1):
            tx = x0 + pad + i * 10 * mm
            if tx > x0 + w - pad + 0.1:
                break
            c.line(tx, tick_y, tx, tick_y - 2.0 * mm)
            if i > 0:
                c.setFont("Helvetica", 4)
                c.drawCentredString(tx, tick_y - 3.6 * mm, f"{i * 10}")

    test_symbol = _sticker_symbol(layout, [TEST_LABEL_BARCODE], max(bar_h, 3.5 * mm))
    if bar_h >= 3.5 * mm:
        draw_linear_barcode(
            c,
            TEST_LABEL_BARCODE,
            x0 + pad,
            bar_bottom,
            max(1.0, w - 2 * pad),
            bar_h,
            # Same symbol type the real stickers of this size will carry.
            symbology="ean13" if test_symbol and test_symbol.kind == "ean13" else "code128",
            human_readable=False,
            align="center",
            area_width=max(1.0, w - 2 * pad),
            dpi=layout.dpi,
        )

    c.setFont("Helvetica", digit_pt)
    digit_baseline = footer_top - asc(digit_pt)
    c.drawCentredString(x0 + w / 2, digit_baseline, TEST_LABEL_BARCODE)
    if show_hint:
        c.setFont("Helvetica", hint_pt)
        c.drawCentredString(
            x0 + w / 2,
            usable_bottom + desc(hint_pt),
            "Scan this — should read the digits above",
        )

@dataclass(frozen=True)
class AveryGrid:
    """Label grid that actually fits the sheet (millimetres)."""

    cols: int
    rows: int
    left_mm: float
    top_mm: float
    gutter_h_mm: float
    gutter_v_mm: float


def avery_grid(layout: LabelLayoutConfig) -> AveryGrid:
    """Columns/rows of the configured grid that fit on the sheet.

    Settings like 3 × 70 mm + gutters on A4, or more rows than the sheet
    height holds, used to draw labels off the paper. Extra columns/rows are
    dropped (labels flow to the next sheet) and margins are pulled in when
    even one label would hang off the edge.
    """
    lw, lh = layout.width_mm, layout.height_mm
    gx, gy = max(0.0, layout.gutter_mm), max(0.0, layout.gap_v_mm)
    sw, sh = layout.sheet_width_mm, layout.sheet_height_mm
    left = min(max(0.0, layout.margin_left_mm), max(0.0, sw - lw))
    top = min(max(0.0, layout.margin_top_mm), max(0.0, sh - lh))
    eps = 1e-6
    cols_fit = max(1, int((sw - left + gx + eps) // (lw + gx)))
    rows_fit = max(1, int((sh - top + gy + eps) // (lh + gy)))
    return AveryGrid(
        cols=max(1, min(layout.labels_per_row, cols_fit)),
        rows=max(1, min(layout.labels_per_column, rows_fit)),
        left_mm=left,
        top_mm=top,
        gutter_h_mm=gx,
        gutter_v_mm=gy,
    )


def _page_size(layout: LabelLayoutConfig) -> tuple[float, float]:
    if layout.sheet_mode == "avery":
        return layout.sheet_width_mm * mm, layout.sheet_height_mm * mm
    lw = layout.width_mm * mm
    lh = layout.height_mm * mm
    gx = layout.gutter_mm * mm
    gy = layout.gap_v_mm * mm
    page_w = max(
        layout.labels_per_row * lw + max(0, layout.labels_per_row - 1) * gx,
        layout.roll_width_mm * mm,
    )
    page_h = layout.labels_per_column * lh + max(0, layout.labels_per_column - 1) * gy
    return page_w, page_h


def page_size_mm(layout: LabelLayoutConfig) -> tuple[float, float]:
    """Page width/height in millimetres (thermal multi-up or Avery sheet)."""
    pw, ph = _page_size(layout)
    return pw / mm, ph / mm


def _label_positions(layout: LabelLayoutConfig) -> List[tuple[float, float]]:
    positions: List[tuple[float, float]] = []
    lw = layout.width_mm * mm
    lh = layout.height_mm * mm
    gx = layout.gutter_mm * mm
    gy = layout.gap_v_mm * mm

    if layout.sheet_mode != "avery":
        # Stickers sit centred on a backing paper wider than the row.
        row_w = layout.labels_per_row * lw + max(0, layout.labels_per_row - 1) * gx
        edge = (_page_size(layout)[0] - row_w) / 2.0
        for row in range(layout.labels_per_column):
            for col in range(layout.labels_per_row):
                positions.append((edge + col * (lw + gx), row * (lh + gy)))
        return positions

    grid = avery_grid(layout)
    top = grid.top_mm * mm
    left = grid.left_mm * mm
    page_h = layout.sheet_height_mm * mm

    for row in range(grid.rows):
        for col in range(grid.cols):
            x = left + col * (lw + gx)
            y = page_h - top - lh - row * (lh + gy)
            positions.append((x, y))
    return positions


def _draw_layout(layout: LabelLayoutConfig) -> tuple[LabelLayoutConfig, float, float]:
    """Layout to draw a sticker with, plus its (dx, dy) offset in the slot.

    Thermal margins (margin_left_mm / margin_top_mm) inset the content from
    the sticker edge; the sticker is laid out in what remains. Avery sheets
    use the margins to place the grid instead (see avery_grid).
    """
    if layout.sheet_mode == "avery":
        return layout, 0.0, 0.0
    cx, cy, cw, ch = _content_rect(layout, 0.0, 0.0)
    return replace(
        layout,
        width_mm=cw / mm,
        height_mm=ch / mm,
        bleed_left_mm=cx / mm,
        bleed_right_mm=max(0.0, layout.width_mm - (cx + cw) / mm),
    ), cx, cy


def _label_pages(
    labels: List[dict[str, Any]], layout: LabelLayoutConfig, label_type: str, start_slot: int,
) -> List[List[Optional[dict[str, Any]]]]:
    """Labels split into pages of slots. None = a slot left blank."""
    if not labels and label_type != "test":
        raise ValueError("No labels to print")
    per_page = max(1, len(_label_positions(layout)))
    skipped = (max(1, start_slot) - 1) % per_page
    slots: List[Optional[dict[str, Any]]] = [None] * skipped + (list(labels) or [{}])
    return [slots[i:i + per_page] for i in range(0, len(slots), per_page)]


def _draw_page(
    c, page: List[Optional[dict[str, Any]]], layout: LabelLayoutConfig, label_type: str,
    lab_display_name: str, pharmacy_display_name: str,
) -> None:
    inner, dx, dy = _draw_layout(layout)
    lw, lh = layout.width_mm * mm, layout.height_mm * mm
    off_x, off_y = layout.offset_x_mm * mm, -layout.offset_y_mm * mm
    for label, (sx, sy) in zip(page, _label_positions(layout)):
        if label is None:
            continue
        sx, sy = sx + off_x, sy + off_y
        x0, y0 = sx + dx, sy + dy
        svg = isinstance(c, SvgCanvas)
        if svg:
            c.clip_group(sx, sy, lw, lh)
        else:
            c.saveState()
            clip = c.beginPath()
            clip.rect(sx, sy, lw, lh)
            c.clipPath(clip, stroke=0)
        if label_type == "lab_sample":
            _draw_lab_label(c, inner, x0, y0, label, lab_display_name)
        elif label_type == "patient_file":
            _draw_patient_file_label(c, inner, x0, y0, label)
        elif label_type == "test":
            _draw_test_label(c, inner, x0, y0, configured=layout)
        else:
            _draw_pharmacy_label(c, inner, x0, y0, label, pharmacy_display_name)
        if svg:
            c.end_group()
        else:
            c.restoreState()


def build_label_pdf(
    labels: List[dict[str, Any]],
    layout: LabelLayoutConfig,
    label_type: str,
    lab_display_name: str = "",
    pharmacy_display_name: str = "",
    start_slot: int = 1,
) -> bytes:
    """Build a PDF for one or more labels. Each label dict is type-specific."""
    pages = _label_pages(labels, layout, label_type, start_slot)
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=_page_size(layout))
    for index, page in enumerate(pages):
        if index:
            c.showPage()
        _draw_page(c, page, layout, label_type, lab_display_name, pharmacy_display_name)
    c.save()
    return buf.getvalue()


def build_label_html(
    labels: List[dict[str, Any]],
    layout: LabelLayoutConfig,
    label_type: str,
    lab_display_name: str = "",
    pharmacy_display_name: str = "",
    start_slot: int = 1,
) -> str:
    """Browser print page: the same drawing as build_label_pdf, as vectors."""
    svgs = []
    for page in _label_pages(labels, layout, label_type, start_slot):
        c = SvgCanvas(*_page_size(layout))
        _draw_page(c, page, layout, label_type, lab_display_name, pharmacy_display_name)
        svgs.append(c.markup())
    return print_page_html(svgs, *page_size_mm(layout), title="Label print")


def label_symbol_kind(
    labels: List[dict[str, Any]], layout: LabelLayoutConfig, label_type: str,
) -> str:
    """What the stickers carry: "bars", "qr", or "none" if any would not scan."""
    inner, _dx, _dy = _draw_layout(layout)
    kinds = set()
    for label in labels:
        if label_type == "lab_sample":
            values = [label.get("sample_ean13") or ""]
            band = lab_sticker_bands(
                inner.width_mm, inner.height_mm, show_footer=bool(label.get("mrn"))).barcode_mm
            bars_h = band * mm
        elif label_type == "patient_file":
            values = [label.get("mrn") or "", label.get("mrn_ean13") or ""]
            band = patient_sticker_bands(inner.width_mm, inner.height_mm).barcode_mm
            bars_h = _bars_height(band * mm, digits=True)
        else:
            values = [label.get("batch_barcode") or label.get("barcode") or ""]
            band = pharmacy_sticker_bands(
                inner.width_mm, inner.height_mm,
                show_header=layout.show_pharmacy_name and inner.height_mm >= SHORT_STICKER_MM,
            ).barcode_mm
            bars_h = _bars_height(band * mm, digits=True)
        symbol = _sticker_symbol(inner, values, bars_h) if any(values) else None
        kinds.add("none" if symbol is None else "qr" if symbol.is_qr else "bars")
    for kind in ("none", "qr"):
        if kind in kinds:
            return kind
    return "bars"


LABEL_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate",
    "Pragma": "no-cache",
    "X-Label-Layout-Version": "one-engine-v6",
}


def label_response(
    labels: List[dict[str, Any]],
    settings: dict[str, Any],
    request: LabelPrintRequest,
    label_type: str,
    *,
    as_html: bool,
    filename: str = "labels.pdf",
    quantities: Optional[List[int]] = None,
    lab_display_name: str = "",
    pharmacy_display_name: str = "",
):
    """Lay out and render labels for any endpoint (PDF, or HTML for roll printers)."""
    from fastapi.responses import Response

    try:
        work = repeat_labels(labels, request.copies, quantities)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    layout = merge_label_layout(settings, request.overrides)
    if as_html and layout.sheet_mode == "avery":
        raise HTTPException(
            status_code=400,
            detail="HTML thermal print is for roll labels; use the PDF for Avery sheets",
        )
    unique = list({id(label): label for label in work}.values())
    kind = "bars" if label_type == "test" else label_symbol_kind(unique, layout, label_type)
    headers = {**LABEL_HEADERS, "X-Label-Symbol": kind, "X-Label-Count": str(len(work))}
    build = build_label_html if as_html else build_label_pdf
    content = build(
        work, layout, label_type,
        lab_display_name=lab_display_name,
        pharmacy_display_name=pharmacy_display_name,
        start_slot=request.start_slot,
    )
    if as_html:
        return Response(content, media_type="text/html; charset=utf-8", headers=headers)
    headers["Content-Disposition"] = f'inline; filename="{filename}"'
    return Response(content, media_type="application/pdf", headers=headers)
