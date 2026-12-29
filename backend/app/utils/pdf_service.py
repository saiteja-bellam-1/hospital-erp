from reportlab.lib.pagesizes import A4, A5, landscape
from reportlab.platypus import (
    SimpleDocTemplate as _RLDoc,
    BaseDocTemplate as _RLBaseDoc,
    Frame as _RLFrame,
    PageTemplate as _RLPageTemplate,
    Table as _RLTable,
    TableStyle as _RLTableStyle,
    Paragraph as _RLParagraph,
    Spacer as _RLSpacer,
    Image as _RLImage,
    HRFlowable as _RLHR,
    XPreformatted,
    Flowable,
)
from reportlab.lib.styles import ParagraphStyle as _RLParagraphStyle, getSampleStyleSheet
from reportlab.lib import colors
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas
from io import BytesIO
from contextvars import ContextVar
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Optional
import copy as _copy
import inspect
import json
import os
import re

from app.utils.temperature import stored_c_to_f
from app.utils.patient_age import age_display_from_data
from app.utils.pdf_layout import active_pdf_layout, section_on as _section_on, use_pdf_layout
from app.utils.prescription_schedule import frequency_schedule_label
from app.utils.time import format_bill_date, format_system_dt, system_now, to_system_local

# Public names stay the ReportLab classes so tests can monkeypatch them.
# Generators call the themed wrappers below, which delegate here.
SimpleDocTemplate = _RLDoc
ParagraphStyle = _RLParagraphStyle
TableStyle = _RLTableStyle
HRFlowable = _RLHR

# ---------------------------------------------------------------------------
# Safe flowables
#
# Paragraph parses ReportLab's mini-markup. Patient names, notes, medicine
# names and addresses go straight into it all over this module, so stray
# "<", "&" or a half-typed "<b" used to garble the line or raise ValueError
# (HTTP 500). The subclass below keeps every tag the generators author
# (<b>, <font>, <br/> ...) and neutralises everything else.
# ---------------------------------------------------------------------------
_RL_TAGS = (
    "b|i|u|strike|strong|em|br|font|para|super|sup|sub|a|span|img|seq|seqreset|"
    "seqdefault|seqchain|seqformat|ondraw|index|greek|unichar|unicode|link|nobr"
)
_STRAY_LT = re.compile(r"<(?!/?(?:" + _RL_TAGS + r")\b)", re.IGNORECASE)
_STRAY_AMP = re.compile(r"&(?!(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);)")
_ANY_TAG = re.compile(r"<\s*/?\s*(?:" + _RL_TAGS + r")\b[^>]*>", re.IGNORECASE)
_BR_TAG = re.compile(r"<\s*br\s*/?\s*>", re.IGNORECASE)


def _sanitize_markup(text) -> str:
    """Escape '<' and '&' that cannot start real markup."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    if "<" in text:
        text = _STRAY_LT.sub("&lt;", text)
    if "&" in text:
        text = _STRAY_AMP.sub("&amp;", text)
    return text


def _markup_to_plain(text: str) -> str:
    """Fallback when markup still fails to parse: drop tags, escape the rest."""
    text = _BR_TAG.sub("\n", text or "")
    text = _ANY_TAG.sub("", text)
    text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    out = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return out.replace("\n", "<br/>")


class Paragraph(_RLParagraph):
    """ReportLab Paragraph that never fails on user text.

    None becomes empty, numbers become strings, stray '<'/'&' print
    literally, and unbalanced tags fall back to plain text instead of
    raising.
    """

    def __init__(self, text, style=None, *args, **kwargs):
        if style is None:
            style = getSampleStyleSheet()["Normal"]
        safe = _sanitize_markup(text)
        try:
            super().__init__(safe, style, *args, **kwargs)
        except ValueError:
            super().__init__(_markup_to_plain(safe), style, *args, **kwargs)


_ALIGN_FROM_NAME = {"LEFT": 0, "CENTER": 1, "CENTRE": 1, "RIGHT": 2}


def _restyle_alignment(para, alignment: int):
    st = _copy.copy(para.style)
    st.alignment = alignment
    st._kt_body_realigned = False
    para.style = st


def _unbody_align_cells(data):
    """Table cells keep their authored alignment; the body-align setting is
    for running text. Paragraph styles that the layout re-aligned are put
    back to left here, and the table's ALIGN commands take over."""
    for row in data or []:
        if not isinstance(row, (list, tuple)):
            continue
        for cell in row:
            items = cell if isinstance(cell, (list, tuple)) else [cell]
            for item in items:
                if isinstance(item, _RLParagraph) and getattr(item.style, "_kt_body_realigned", False):
                    _restyle_alignment(item, getattr(item.style, "_kt_orig_alignment", 0))
    return data


class Table(_RLTable):
    """Table whose ALIGN commands also move Paragraph cells.

    ReportLab only aligns plain strings: a Paragraph fills the whole cell
    and keeps its own style alignment, so ('ALIGN', ..., 'RIGHT') silently
    left every amount column left-aligned.
    """

    def __init__(self, data, *args, **kwargs):
        super().__init__(_unbody_align_cells(data), *args, **kwargs)

    def setStyle(self, tblstyle):
        super().setStyle(tblstyle)
        cmds = tblstyle.getCommands() if hasattr(tblstyle, "getCommands") else (tblstyle or [])
        nrows, ncols = getattr(self, "_nrows", 0), getattr(self, "_ncols", 0)
        cells = getattr(self, "_cellvalues", None)
        if not cells or not nrows or not ncols:
            return
        for cmd in cmds:
            if not (isinstance(cmd, (list, tuple)) and len(cmd) >= 4 and str(cmd[0]).upper() == "ALIGN"):
                continue
            target = _ALIGN_FROM_NAME.get(str(cmd[3]).upper())
            if target is None:
                continue
            (sc, sr), (ec, er) = cmd[1], cmd[2]
            sc, ec = (sc + ncols if sc < 0 else sc), (ec + ncols if ec < 0 else ec)
            sr, er = (sr + nrows if sr < 0 else sr), (er + nrows if er < 0 else er)
            for r in range(max(sr, 0), min(er, nrows - 1) + 1):
                for c in range(max(sc, 0), min(ec, ncols - 1) + 1):
                    cell = cells[r][c]
                    items = cell if isinstance(cell, (list, tuple)) else [cell]
                    for item in items:
                        if isinstance(item, _RLParagraph) and item.style.alignment in (0, 1, 2) \
                                and item.style.alignment != target:
                            # Only move cells still on the default (left) or
                            # those the layout re-aligned; explicit
                            # right/centre styles win over table defaults.
                            if item.style.alignment == 0 or getattr(item.style, "_kt_body_realigned", False):
                                _restyle_alignment(item, target)


class Image(_RLImage):
    """Image that fails fast and keeps its aspect ratio.

    ReportLab decodes lazily, so a corrupt or non-image logo used to slip
    past the generators' try/except and blow up in doc.build. Width and
    height given together are treated as a bounding box.
    """

    def __init__(self, filename, width=None, height=None, kind="direct", **kwargs):
        if isinstance(filename, (str, os.PathLike)):
            path = os.fspath(filename)
            if not os.path.isfile(path):
                raise FileNotFoundError(path)
            from PIL import Image as _PILImage

            with _PILImage.open(path) as probe:
                probe.verify()
            if width and height and kind == "direct":
                kind = "proportional"
        super().__init__(filename, width, height, kind=kind, **kwargs)


def _esc(value, *, newlines: bool = True, empty: str = "") -> str:
    """User text for a Paragraph: escaped, None-safe, newlines kept."""
    if value is None:
        return empty
    text = str(value).strip("\r")
    if not text.strip():
        return empty
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if newlines:
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br/>")
    return text


def _to_decimal(value) -> Decimal:
    if value is None or value == "":
        return Decimal("0")
    try:
        return Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _num(value, default: float = 0.0) -> float:
    """float() that tolerates None, '', '1,234.50' and junk."""
    if value is None or value == "":
        return default
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def _money(value, *, decimals: int = 2, grouping: bool = True, prefix: str = "") -> str:
    """Format an amount; None/junk prints as 0.00 instead of raising."""
    amount = _to_decimal(value).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
    text = f"{amount:,.{decimals}f}" if grouping else f"{amount:.{decimals}f}"
    return f"{prefix}{text}"


_ONES = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten",
         "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen",
         "Eighteen", "Nineteen"]
_TENS = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]


def _two_digits(n: int) -> str:
    if n < 20:
        return _ONES[n]
    return (_TENS[n // 10] + (" " + _ONES[n % 10] if n % 10 else "")).strip()


def _three_digits(n: int) -> str:
    hundreds, rest = divmod(n, 100)
    parts = []
    if hundreds:
        parts.append(_ONES[hundreds] + " Hundred")
    if rest:
        parts.append(_two_digits(rest))
    return " ".join(parts)


def _indian_number_words(n: int) -> str:
    """Whole number in words using the Indian system (crore, lakh, thousand)."""
    if n == 0:
        return "Zero"
    parts = []
    crore, n = divmod(n, 10_000_000)
    lakh, n = divmod(n, 100_000)
    thousand, n = divmod(n, 1000)
    if crore:
        # Crores can exceed 99, so spell the crore count recursively.
        parts.append(_indian_number_words(crore) + " Crore")
    if lakh:
        parts.append(_two_digits(lakh) + " Lakh")
    if thousand:
        parts.append(_two_digits(thousand) + " Thousand")
    if n:
        parts.append(_three_digits(n))
    return " ".join(parts)


def _amount_in_words(amount, *, currency: str = "Rupees", subunit: str = "Paise") -> str:
    """'Rupees One Thousand Five Hundred and Seventy Five Paise Only'.

    Handles None, zero, paise, negatives (prefixed 'Minus') and any number
    of crores.
    """
    value = _to_decimal(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    negative = value < 0
    value = abs(value)
    rupees = int(value)
    paise = int((value - rupees) * 100)
    words = f"{currency} {_indian_number_words(rupees)}"
    if paise:
        words += f" and {_two_digits(paise)} {subunit}"
    words += " Only"
    return f"Minus {words}" if negative else words


def _canvas_font(font_name: str) -> str:
    """Font for direct canvas drawing, following the layout typeface."""
    layout = active_pdf_layout()
    return layout.map_font(font_name) if layout is not None else font_name


# include_header / letterhead gap of the generator being run, so the page
# templates can give continuation pages the right top margin.
_doc_context: ContextVar[dict | None] = ContextVar("pdf_doc_context", default=None)


def _usable_width(side_subtract_pt: float) -> float:
    """Content width for a portrait page. Default layout keeps A4 minus the
    document's existing side margins."""
    layout = active_pdf_layout()
    if layout is None or layout.format_is_default:
        return A4[0] - side_subtract_pt
    return layout.pagesize[0] - side_subtract_pt * layout.margin_factor


def _doc_template(*args, **kwargs):
    layout = active_pdf_layout()
    pagesize = kwargs.get("pagesize")
    if (
        layout is not None
        and not layout.format_is_default
        and pagesize == A4
    ):
        kwargs["pagesize"] = layout.pagesize
        factor = layout.margin_factor
        left = kwargs.get("leftMargin")
        right = kwargs.get("rightMargin")
        if isinstance(left, (int, float)):
            kwargs["leftMargin"] = left * factor
        if isinstance(right, (int, float)):
            kwargs["rightMargin"] = right * factor
    doc_cls = SimpleDocTemplate
    return doc_cls(*args, **kwargs)


# Public alias so callers can still patch Spacer. Generators use _spacer.
Spacer = _RLSpacer

_ALIGN_TA = {"left": 0, "center": 1, "right": 2}
_ALIGN_NAME = {"left": "LEFT", "center": "CENTER", "right": "RIGHT"}


def _paragraph_style(name, **kwargs):
    layout = active_pdf_layout()
    if layout is None or (layout.style_is_default and layout.line_factor == 1 and layout.align_is_default):
        return _RLParagraphStyle(name, **kwargs)
    kwargs = dict(kwargs)
    font_name = kwargs.get("fontName")
    original_size = kwargs.get("fontSize")
    if not layout.style_is_default:
        if isinstance(font_name, str):
            kwargs["fontName"] = layout.map_font(font_name)
        elif font_name is None and kwargs.get("parent") is not None:
            inherited = getattr(kwargs["parent"], "fontName", None)
            if isinstance(inherited, str):
                mapped = layout.map_font(inherited)
                if mapped != inherited:
                    kwargs["fontName"] = mapped
        scale = layout.font_scale
        if scale != 1:
            if isinstance(original_size, (int, float)):
                kwargs["fontSize"] = original_size * scale
            leading = kwargs.get("leading")
            if isinstance(leading, (int, float)):
                kwargs["leading"] = leading * scale
        accent = layout.accent_hex
        if accent and isinstance(original_size, (int, float)) and original_size >= 11:
            alignment = kwargs.get("alignment", 0)
            bold = isinstance(font_name, str) and "Bold" in font_name
            if alignment == 1 or bold:
                text_color = kwargs.get("textColor", colors.black)
                if text_color == colors.black or text_color == colors.darkblue:
                    kwargs["textColor"] = colors.HexColor(accent)
    if layout.line_factor != 1:
        size = kwargs.get("fontSize") if isinstance(kwargs.get("fontSize"), (int, float)) else original_size
        leading = kwargs.get("leading")
        if isinstance(leading, (int, float)):
            kwargs["leading"] = leading * layout.line_factor
        elif isinstance(size, (int, float)):
            kwargs["leading"] = size * 1.2 * layout.line_factor
    body_realigned = False
    if not layout.align_is_default:
        alignment = kwargs.get("alignment", 0)
        size = original_size if isinstance(original_size, (int, float)) else 10
        if alignment == 1 and size >= 11 and layout.title_align != "center":
            kwargs["alignment"] = _ALIGN_TA[layout.title_align]
        elif alignment == 0 and size < 12 and layout.body_align != "left":
            kwargs["alignment"] = _ALIGN_TA[layout.body_align]
            body_realigned = True
    style = _RLParagraphStyle(name, **kwargs)
    if body_realigned:
        style._kt_body_realigned = True
        style._kt_orig_alignment = 0
    return style


def _table_style(commands):
    layout = active_pdf_layout()
    needs_font = layout is not None and not layout.style_is_default
    needs_pad = layout is not None and (layout.spacing_factor != 1 or layout.padding_factor != 1)
    needs_align = layout is not None and layout.body_align != "left"
    scale = layout.font_scale if needs_font else 1
    needs_num_align = layout is not None and getattr(layout, "number_align", "right") != "right"
    if layout is None or not commands or not (needs_font or needs_pad or needs_align or needs_num_align):
        return _RLTableStyle(commands)
    remapped = []
    if needs_font:
        # Plain-string cells use the table default (Helvetica 10/12). Set
        # it first so explicit commands below still win.
        base_font = layout.map_font("Helvetica")
        if base_font != "Helvetica":
            remapped.append(("FONTNAME", (0, 0), (-1, -1), base_font))
        if scale != 1:
            remapped.append(("FONTSIZE", (0, 0), (-1, -1), 10 * scale))
            remapped.append(("LEADING", (0, 0), (-1, -1), 12 * scale))
    for cmd in commands:
        if isinstance(cmd, (list, tuple)) and len(cmd) >= 4:
            op = cmd[0]
            if needs_font and op == "FONTNAME" and isinstance(cmd[3], str):
                mapped = layout.map_font(cmd[3])
                if mapped != cmd[3]:
                    cmd = (cmd[0], cmd[1], cmd[2], mapped, *cmd[4:])
            elif needs_font and scale != 1 and op in ("FONTSIZE", "LEADING") and isinstance(cmd[3], (int, float)):
                cmd = (cmd[0], cmd[1], cmd[2], cmd[3] * scale, *cmd[4:])
            elif needs_font and op == "FONT" and len(cmd) >= 4 and isinstance(cmd[3], str):
                mapped = layout.map_font(cmd[3])
                rest = list(cmd[4:])
                if scale != 1 and rest and isinstance(rest[0], (int, float)):
                    rest[0] = rest[0] * scale
                    if len(rest) > 1 and isinstance(rest[1], (int, float)):
                        rest[1] = rest[1] * scale
                cmd = (cmd[0], cmd[1], cmd[2], mapped, *rest)
            elif (
                needs_num_align
                and op == "ALIGN"
                and isinstance(cmd[3], str)
                and cmd[3].upper() == "RIGHT"
            ):
                cmd = (cmd[0], cmd[1], cmd[2], _ALIGN_NAME[layout.number_align].upper(), *cmd[4:])
            elif needs_pad and op in ("TOPPADDING", "BOTTOMPADDING") and isinstance(cmd[3], (int, float)):
                cmd = (cmd[0], cmd[1], cmd[2], cmd[3] * layout.spacing_factor, *cmd[4:])
            elif needs_pad and op in ("LEFTPADDING", "RIGHTPADDING") and isinstance(cmd[3], (int, float)):
                cmd = (cmd[0], cmd[1], cmd[2], cmd[3] * layout.padding_factor, *cmd[4:])
            elif (
                needs_align
                and op == "ALIGN"
                and isinstance(cmd[3], str)
                and cmd[3].upper() == "LEFT"
            ):
                cmd = (cmd[0], cmd[1], cmd[2], _ALIGN_NAME[layout.body_align], *cmd[4:])
        remapped.append(cmd)
    return _RLTableStyle(remapped)


def _spacer(width, height, *args, **kwargs):
    layout = active_pdf_layout()
    if (
        layout is not None
        and layout.spacing_factor != 1
        and isinstance(height, (int, float))
        and 0 < height <= 48
    ):
        height = height * layout.spacing_factor
    return _RLSpacer(width, height, *args, **kwargs)


def _hr_flowable(*args, **kwargs):
    layout = active_pdf_layout()
    accent = layout.accent_hex if layout is not None and not layout.style_is_default else None
    if accent:
        color = kwargs.get("color", colors.black)
        if color == colors.black or color == colors.darkblue:
            kwargs["color"] = colors.HexColor(accent)
    return _RLHR(*args, **kwargs)

DEFAULT_LETTERHEAD_GAP_PT = 100.0
# No extra empty band above the hospital letterhead. Pre-printed stationery
# spacing uses letterhead_gap_pt (Spacer) when include_header is False.
PDF_TOP_MARGIN_PT = 0.0


def _bottom_margin(base_pt: float, footer_gap_pt: float = 0) -> float:
    """Existing page bottom margin plus optional pre-printed footer clearance."""
    try:
        extra = float(footer_gap_pt or 0)
    except (TypeError, ValueError):
        extra = 0.0
    if extra < 0:
        extra = 0.0
    return float(base_pt) + extra

# Patient MRN (human-readable) on prescription / lab report / OPD+lab bill demographics (vertical / ladder).
# After 90° rotation: bar_length → strip height, bar_depth → strip width.
_PATIENT_BARCODE_LENGTH_PT = 100.0  # fallback vertical extent if box height unknown
_PATIENT_BARCODE_DEPTH_PT = 20.0    # horizontal thickness of bars-only strip
_PATIENT_BARCODE_GAP_PT = 6.0       # space between text columns and barcode
_PATIENT_BARCODE_RIGHT_MARGIN_PT = 14.0  # spacer column inside the outer box border
_PATIENT_BARCODE_MIN_LENGTH_PT = 40.0  # don't shrink below scannable size
_PATIENT_BARCODE_HEIGHT_PAD_PT = 10.0  # keep barcode clear of top/bottom border


def _patient_mrn_barcode_flowable(
    code: str,
    *,
    bar_length: float = _PATIENT_BARCODE_LENGTH_PT,
    bar_depth: float = _PATIENT_BARCODE_DEPTH_PT,
):
    """Return a vertical (ladder) Code128 Drawing for the patient MRN, or None.

    Human-readable glyphs under the bars are omitted — MRN text is already in
    the info box. Payload is the human MRN string (e.g. KTH-2026-00042).
    """
    from app.utils.barcode_draw import vertical_mrn_barcode_drawing

    return vertical_mrn_barcode_drawing(
        code,
        bar_length=bar_length,
        bar_depth=bar_depth,
        min_length=_PATIENT_BARCODE_MIN_LENGTH_PT,
    )

_PATIENT_BARCODE_MAX_LENGTH_PT = 160.0


def _readable_mrn_barcode(code: str, target_len: float):
    """MRN strip at least ``target_len`` long, lengthened (up to a cap) until
    its bars are wide enough to scan. A short info box would otherwise
    squeeze a long MRN into bars no scanner reads; the box grows instead."""
    length = float(target_len)
    while length <= _PATIENT_BARCODE_MAX_LENGTH_PT:
        drawing = _patient_mrn_barcode_flowable(code, bar_length=length)
        if drawing is not None:
            return drawing
        length += 10.0
    return None


class _PatientInfoWithBarcode(Flowable):
    """Patient demographics + vertical MRN barcode inside one bordered box."""

    def __init__(self, info_table, mrn: str, page_width: float):
        super().__init__()
        self.info_table = info_table
        self.mrn = mrn or ""
        self.page_width = float(page_width)
        self._inner = None

    def wrap(self, availWidth, availHeight):
        width = min(float(availWidth), self.page_width) if availWidth else self.page_width
        # Inner gap between text and barcode; outer right pad keeps barcode inside the border.
        bar_col = (
            _PATIENT_BARCODE_DEPTH_PT
            + _PATIENT_BARCODE_GAP_PT
            + _PATIENT_BARCODE_RIGHT_MARGIN_PT
        )
        info_w = max(width - bar_col, width * 0.55)

        # Move the border to the outer wrap so the barcode sits inside the box.
        self._strip_box_commands(self.info_table)
        self._scale_table_to_width(self.info_table, info_w)

        _iw, info_h = self.info_table.wrap(info_w, availHeight)
        # Fit barcode to the text-block height; leave pad for outer border padding.
        if info_h >= 36.0:
            target_len = max(info_h - _PATIENT_BARCODE_HEIGHT_PAD_PT, 36.0)
        else:
            target_len = _PATIENT_BARCODE_MIN_LENGTH_PT

        barcode = _readable_mrn_barcode(self.mrn, target_len)
        if barcode is None:
            self._inner = self.info_table
            return self.info_table.wrap(width, availHeight)

        bar_w = float(getattr(barcode, "width", _PATIENT_BARCODE_DEPTH_PT) or _PATIENT_BARCODE_DEPTH_PT)
        # Dedicated spacer column so the BOX stroke never shares pixels with the bars.
        spacer_w = _PATIENT_BARCODE_RIGHT_MARGIN_PT
        bar_col = bar_w + _PATIENT_BARCODE_GAP_PT
        info_w = max(width - bar_col - spacer_w, width * 0.55)
        self._scale_table_to_width(self.info_table, info_w)
        self.info_table.wrap(info_w, availHeight)

        wrap = Table(
            [[self.info_table, barcode, ""]],
            colWidths=[info_w, bar_col, spacer_w],
        )
        wrap.setStyle(_table_style([
            ("BOX", (0, 0), (-1, -1), 1, colors.black),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (0, 0), 0),
            ("RIGHTPADDING", (0, 0), (0, 0), 0),
            ("LEFTPADDING", (1, 0), (1, 0), _PATIENT_BARCODE_GAP_PT),
            ("RIGHTPADDING", (1, 0), (1, 0), 0),
            ("LEFTPADDING", (2, 0), (2, 0), 0),
            ("RIGHTPADDING", (2, 0), (2, 0), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ("ALIGN", (1, 0), (1, 0), "LEFT"),
        ]))
        self._inner = wrap
        return wrap.wrap(width, availHeight)

    @staticmethod
    def _strip_box_commands(table) -> None:
        """Remove BOX/outline/grid from the inner table so only the outer wrap draws a border."""
        linecmds = getattr(table, "_linecmds", None)
        if not linecmds:
            return
        table._linecmds = [
            c for c in linecmds
            if not (isinstance(c, (list, tuple)) and c and str(c[0]).upper() in ("BOX", "OUTLINE", "GRID"))
        ]

    @staticmethod
    def _scale_table_to_width(table, target_width: float) -> None:
        widths = list(getattr(table, "_colWidths", None) or getattr(table, "_argW", None) or [])
        if not widths:
            return
        total = sum(float(w or 0) for w in widths) or 1.0
        scale = float(target_width) / total
        scaled = [float(w or 0) * scale for w in widths]
        table._argW = scaled
        table._colWidths = scaled

    def draw(self):
        if self._inner is not None:
            self._inner.drawOn(self.canv, 0, 0)


def _append_patient_info_with_optional_barcode(elements, info_table, page_width, *, show_barcode: bool, mrn: str):
    """Append demographics table, optionally with vertical MRN barcode inside the box."""
    if not show_barcode or not (mrn or "").strip():
        elements.append(info_table)
        return
    if _readable_mrn_barcode(mrn, _PATIENT_BARCODE_MIN_LENGTH_PT) is None:
        elements.append(info_table)
        return
    elements.append(_PatientInfoWithBarcode(info_table, mrn, page_width))


def _to_system_local(val):
    """Parse/normalize a datetime to naive system-local wall clock."""
    return to_system_local(val)


def _fmt_system_dt(val, fmt="%d/%m/%Y %I:%M %p", empty="-"):
    """Format a date/datetime for PDF display in system local time."""
    return format_system_dt(val, fmt=fmt, empty=empty)


def _fmt_bill_date(val, empty=""):
    """Date-only (dd/mm/yyyy) for bills, invoices, and receipts — never include time."""
    return format_bill_date(val, empty=empty)


def _generated_on(fmt="%d/%m/%Y at %H:%M:%S") -> str:
    """Footer 'Generated on …' stamp in local wall clock."""
    return system_now().strftime(fmt)

def _age_gender_str(data: dict, *, gender: str = "", age_key: str = "patient_age") -> str:
    """Build 'Age / Gender' display line for PDF headers."""
    age_display = age_display_from_data(data, age_key=age_key)
    gender = gender or data.get("patient_gender") or data.get("gender") or ""
    if gender:
        g = str(gender).upper() if len(str(gender)) <= 3 else str(gender).capitalize()
        if age_display:
            return f"{age_display} / {g}"
        return g
    return age_display


def _get_uploads_base():
    """Get the uploads directory path. Works in both dev and bundled (.exe) mode."""
    try:
        from app.utils.paths import get_uploads_dir
        return get_uploads_dir()
    except Exception:
        return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "uploads")


def _draw_watermark(canvas_obj, doc, text):
    """Draws a large semi-transparent diagonal watermark across the page."""
    if not text:
        return
    try:
        canvas_obj.saveState()
        page_w = doc.pagesize[0] if hasattr(doc, 'pagesize') else A4[0]
        page_h = doc.pagesize[1] if hasattr(doc, 'pagesize') else A4[1]
        canvas_obj.translate(page_w / 2, page_h / 2)
        canvas_obj.rotate(35)
        canvas_obj.setFont('Helvetica-Bold', 90)
        try:
            canvas_obj.setFillAlpha(0.18)
        except Exception:
            canvas_obj.setFillGray(0.85)
        canvas_obj.setFillColorRGB(0.85, 0.15, 0.15)
        canvas_obj.drawCentredString(0, 0, text.upper())
        canvas_obj.restoreState()
    except Exception:
        pass


def _make_page_callback(header_cb=None, watermark=None):
    """Returns a SimpleDocTemplate onPage callback chaining the optional
    header callback then watermark. Product/vendor attribution is omitted
    so customer-branded deployments stay white-labelled."""
    def _cb(canvas_obj, doc):
        if watermark:
            _draw_watermark(canvas_obj, doc, watermark)
        if header_cb is not None:
            layout = active_pdf_layout()
            dx = layout.offset_x_pt if layout is not None else 0
            dy = layout.offset_y_pt if layout is not None else 0
            canvas_obj.saveState()
            try:
                if dx or dy:
                    canvas_obj.translate(dx, -dy)
                header_cb(canvas_obj, doc)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("PDF page header failed")
            finally:
                canvas_obj.restoreState()
    return _cb


def _patient_address_line(data):
    """Return a "village, district" string from a data dict, skipping empties.

    Used to populate a one-line address row in every patient-facing PDF's info
    box. Looks at the top level of the dict first and falls back to a nested
    "patient" sub-dict (the inpatient PDFs use that shape).
    """
    if not isinstance(data, dict):
        return ''
    village = (data.get('village') or '').strip()
    mandal = (data.get('mandal') or '').strip()
    district = (data.get('district') or '').strip()
    if not village and not mandal and not district:
        nested = data.get('patient')
        if isinstance(nested, dict):
            village = (nested.get('village') or '').strip()
            mandal = (nested.get('mandal') or '').strip()
            district = (nested.get('district') or '').strip()
    parts = [p for p in (village, mandal, district) if p]
    return ', '.join(parts)


def _append_address_row(info_data, style_list, data, lv):
    """Append a SPAN'd 'Address' row to a patient info table when the data
    dict carries village/district. Mutates info_data and style_list in place;
    no-op when no address info is present. Use after building the rest of
    the info_data list and the base style list, before constructing the Table.
    """
    addr = (data.get('address_line') or '').strip() or _patient_address_line(data)
    if not addr:
        return
    row_idx = len(info_data)
    info_data.append([lv('Address', addr), ''])
    style_list.append(('SPAN', (0, row_idx), (1, row_idx)))


def _aadhaar_display(data) -> str:
    from app.utils.aadhaar import aadhaar_from_payload
    return aadhaar_from_payload(data)


def _field_text(data, *keys) -> str:
    """First non-empty value from the payload, then from a nested patient dict."""
    sources = [data]
    nested = data.get("patient") if isinstance(data, dict) else None
    if isinstance(nested, dict):
        sources.append(nested)
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            value = source.get(key)
            text = "" if value is None else str(value).strip()
            if text:
                return text
    return ""


def _extra_lines(group: str, specs) -> list[tuple[str, str]]:
    lines = []
    for key, label, value in specs:
        if not _section_on(group, key):
            continue
        text = "" if value is None else str(value).strip()
        if text:
            lines.append((label, text))
    return lines


def _append_extra_lines(elements, page_width, lines, make_cell) -> None:
    if not lines:
        return
    table = Table([[make_cell(label, value)] for label, value in lines], colWidths=[page_width])
    table.setStyle(_table_style([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ('BOX', (0, 0), (-1, -1), 0.4, colors.black),
    ]))
    elements.append(table)
    elements.append(_spacer(1, 6))


def _bill_extra_specs(data):
    return [
        ("email", "Email", _field_text(data, "patient_email", "email")),
        ("aadhaar", "Aadhaar", _aadhaar_display(data) or _field_text(data, "aadhaar_number")),
        ("blood_group", "Blood group", _field_text(data, "patient_blood_group", "blood_group")),
        ("abha", "ABHA", _field_text(data, "abha_id")),
        ("emergency_contact", "Emergency contact", _field_text(data, "emergency_contact")),
        ("gstin", "GSTIN", _field_text(data, "gstin")),
    ]


def _lab_extra_specs(data):
    return [
        ("email", "Email", _field_text(data, "patient_email", "email")),
        ("aadhaar", "Aadhaar", _aadhaar_display(data) or _field_text(data, "aadhaar_number")),
        ("blood_group", "Blood group", _field_text(data, "patient_blood_group", "blood_group")),
        ("abha", "ABHA", _field_text(data, "abha_id")),
        ("emergency_contact", "Emergency contact", _field_text(data, "emergency_contact")),
        ("sample_type", "Sample type", _field_text(data, "sample_type")),
    ]


def _append_aadhaar_row(info_data, style_list, data, lv):
    """Append a full-width Aadhaar row when the payload carries a number."""
    aadhaar = _aadhaar_display(data)
    if not aadhaar:
        return
    row_idx = len(info_data)
    info_data.append([lv('Aadhaar', aadhaar), ''])
    style_list.append(('SPAN', (0, row_idx), (1, row_idx)))


def _discharge_type_label(dtype: str) -> str:
    labels = {
        'normal': 'Normal Discharge',
        'against_advice': 'Against Medical Advice',
        'transfer': 'Transfer',
        'death': 'Death',
    }
    return labels.get((dtype or '').lower(), (dtype or '').replace('_', ' ').title())


def _med_route_display(m: dict) -> str:
    return str(m.get('route') or 'Per Oral')


def _med_timings_display(m: dict) -> str:
    sched = str(m.get('frequency_schedule') or '').strip()
    interval = frequency_schedule_label(sched)
    if interval.startswith('Every '):
        food = m.get('food_timing') or ''
        food_map = {
            'before_food': 'before food',
            'after_food': 'after food',
            'with_food': 'with food',
            'on_empty_stomach': 'empty stomach',
            'anytime': 'anytime',
        }
        food_label = food_map.get(food, '')
        return f"{interval} ({food_label})" if food_label else interval
    if sched and '-' in sched:
        parts = sched.split('-')
        if len(parts) == 3:
            labels = []
            if parts[0] == '1':
                labels.append('Morning')
            if parts[1] == '1':
                labels.append('Afternoon')
            if parts[2] == '1':
                labels.append('Night')
            if labels:
                food = m.get('food_timing') or ''
                food_map = {
                    'before_food': 'before food',
                    'after_food': 'after food',
                    'with_food': 'with food',
                    'on_empty_stomach': 'empty stomach',
                    'anytime': 'anytime',
                }
                food_label = food_map.get(food, '')
                base = ', '.join(labels)
                return f"{base} ({food_label})" if food_label else base
    freq = str(m.get('frequency') or '').strip()
    return freq or '—'


def _discharge_running_header(canvas_obj, doc, patient_label: str):
    """Patient name + admission number on every page (top-right)."""
    if not patient_label or getattr(doc, "page", 1) <= 1:
        return
    try:
        canvas_obj.saveState()
        canvas_obj.setFont(_canvas_font('Helvetica-Bold'), 8)
        page_w = doc.pagesize[0] if hasattr(doc, 'pagesize') else A4[0]
        page_h = doc.pagesize[1] if hasattr(doc, 'pagesize') else A4[1]
        canvas_obj.drawRightString(page_w - 30, page_h - 18, patient_label)
        canvas_obj.restoreState()
    except Exception:
        pass


def _finalize(doc, elements, hospital_info, header_cb=None, watermark=None):
    """Build the PDF with the optional header and watermark wired in.

    Use this in place of `doc.build(elements)`. ``watermark`` (e.g.
    ``"CANCELLED"``, ``"INTERIM"``) renders a diagonal stamp behind the
    content. Product/vendor lines are not drawn — customer branding owns
    the letterhead instead.
    """
    cb = _make_page_callback(header_cb, watermark)
    _build_document(doc, elements, cb)


# Top margin on pages 2+ when the letterhead is drawn on page 1 only.
CONTINUATION_TOP_PT = 28.0
_FRAME_V_PAD_PT = 6.0


def _continuation_top(doc) -> float:
    """Top margin for pages 2+.

    Generators put the letterhead (or the pre-printed gap) on page 1 as
    flowables and use topMargin=0, so later pages used to start at the
    paper edge — over the stationery's letterhead or into the printer's
    unprintable band.
    """
    layout = active_pdf_layout()
    if layout is not None and layout.continuation_top_pt > 0:
        return layout.continuation_top_pt
    top = float(getattr(doc, "topMargin", 0) or 0)
    if top > 0:
        return top  # generator already reserves its own top band (e.g. canvas header)
    ctx = _doc_context.get() or {}
    if ctx.get("include_header") is False:
        try:
            gap = float(ctx.get("letterhead_gap_pt") or 0)
        except (TypeError, ValueError):
            gap = 0.0
        return max(gap, CONTINUATION_TOP_PT)
    return CONTINUATION_TOP_PT


def _build_document(doc, elements, on_page):
    """SimpleDocTemplate.build with page-aligned frames.

    * No left/right frame padding: tables are sized to page minus margins,
      so with ReportLab's default 6pt padding every full-width table hung
      6pt past the rules and paragraphs beside it.
    * Pages 2+ get a real top margin (see _continuation_top).
    * The layout's print offset shifts the frames.
    """
    if not isinstance(doc, _RLDoc):
        doc.build(elements, onFirstPage=on_page, onLaterPages=on_page)
        return
    doc._calc()
    layout = active_pdf_layout()
    dx = layout.offset_x_pt if layout is not None else 0.0
    dy = layout.offset_y_pt if layout is not None else 0.0
    first = _RLFrame(
        doc.leftMargin + dx, doc.bottomMargin - dy, doc.width, doc.height,
        leftPadding=0, rightPadding=0,
        topPadding=_FRAME_V_PAD_PT, bottomPadding=_FRAME_V_PAD_PT, id="first",
    )
    later_top = _continuation_top(doc)
    later_h = doc.pagesize[1] - later_top - doc.bottomMargin
    later = _RLFrame(
        doc.leftMargin + dx, doc.bottomMargin - dy, doc.width, later_h,
        leftPadding=0, rightPadding=0,
        topPadding=0, bottomPadding=_FRAME_V_PAD_PT, id="later",
    )
    doc.pageTemplates = []
    doc.addPageTemplates([
        _RLPageTemplate(id="First", frames=[first], onPage=on_page, pagesize=doc.pagesize),
        _RLPageTemplate(id="Later", frames=[later], onPage=on_page, pagesize=doc.pagesize),
    ])
    _RLBaseDoc.build(doc, elements)


def _escape_pdf_inline(s):
    if not s:
        return ''
    return str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def _lab_results_show_notes_column(results_list):
    return any((r.get('notes') or '').strip() for r in (results_list or []))


def _lab_results_show_method_column(results_list):
    return any((r.get('method') or '').strip() for r in (results_list or []))


def _format_lab_result_with_unit(value, unit):
    raw = str(value or '').strip()
    unit_text = (unit or '').strip()
    if not raw:
        return '-'
    if unit_text:
        return f"{raw} {_escape_pdf_inline(unit_text)}"
    return raw


def _format_lab_parameter_cell(parameter_name, remarks=''):
    """Parameter name with optional technician remarks on the next line."""
    param_text = _escape_pdf_inline(parameter_name or '')
    if remarks and _section_on("lab_report", "remarks"):
        param_text = (
            f"{param_text}<br/><i><font size='7' color='grey'>"
            f"{_escape_pdf_inline(remarks)}</font></i>"
        )
    return param_text


def _build_lab_results_table(results_list, *, page_width, cell_label, cell_value, cell_abnormal, section_label_style, cell_ref_range=None, force_method=None, force_notes=None):
    """Build a lab results table. Adds METHOD/NOTES columns when any parameter has them.

    ``force_method`` / ``force_notes`` (True/False) override the per-table
    detection so a combined report can keep one column layout for every
    test instead of the RESULT column jumping between tables.
    """
    ref_cell_style = cell_ref_range or cell_value
    has_method = _lab_results_show_method_column(results_list) if force_method is None else bool(force_method)
    show_method = has_method and _section_on("lab_report", "method")
    show_notes = _lab_results_show_notes_column(results_list) if force_notes is None else bool(force_notes)
    show_ref = _section_on("lab_report", "reference_range")

    if show_method and show_notes:
        col_widths = [
            page_width * 0.24,
            page_width * 0.18,
            page_width * 0.28,
            page_width * 0.15,
            page_width * 0.15,
        ]
        header = [
            Paragraph('<b>PARAMETER</b>', cell_label),
            Paragraph('<b>RESULT</b>', cell_label),
            Paragraph('<b>BIO. REF. RANGE</b>', cell_label),
            Paragraph('<b>METHOD</b>', cell_label),
            Paragraph('<b>NOTES</b>', cell_label),
        ]
    elif show_method:
        col_widths = [
            page_width * 0.28,
            page_width * 0.22,
            page_width * 0.35,
            page_width * 0.15,
        ]
        header = [
            Paragraph('<b>PARAMETER</b>', cell_label),
            Paragraph('<b>RESULT</b>', cell_label),
            Paragraph('<b>BIO. REF. RANGE</b>', cell_label),
            Paragraph('<b>METHOD</b>', cell_label),
        ]
    elif show_notes:
        col_widths = [
            page_width * 0.30,
            page_width * 0.22,
            page_width * 0.28,
            page_width * 0.20,
        ]
        header = [
            Paragraph('<b>PARAMETER</b>', cell_label),
            Paragraph('<b>RESULT</b>', cell_label),
            Paragraph('<b>BIO. REF. RANGE</b>', cell_label),
            Paragraph('<b>NOTES</b>', cell_label),
        ]
    else:
        col_widths = [
            page_width * 0.32,
            page_width * 0.28,
            page_width * 0.40,
        ]
        header = [
            Paragraph('<b>PARAMETER</b>', cell_label),
            Paragraph('<b>RESULT</b>', cell_label),
            Paragraph('<b>BIO. REF. RANGE</b>', cell_label),
        ]

    if not show_ref and len(header) >= 3:
        header = header[:2] + header[3:]
        col_widths = col_widths[:2] + col_widths[3:]
        total = sum(col_widths) or 1
        col_widths = [page_width * (width / total) for width in col_widths]

    results_data = [header]
    section_row_indices = []
    current_section = None
    empty_cell = Paragraph('', cell_value)

    for r in results_list or []:
        section = r.get('section', '')
        if section and section != current_section:
            current_section = section
            section_row_indices.append(len(results_data))
            row = [Paragraph(f'<b>{section}</b>', section_label_style)]
            row.extend([empty_cell] * (len(col_widths) - 1))
            results_data.append(row)
        elif not section and current_section is not None:
            current_section = None

        is_abnormal = r.get('is_abnormal', False)
        value_style = cell_abnormal if is_abnormal else cell_value

        ref_range = '-'
        ref_display = (r.get('reference_range_display') or '').strip()
        if ref_display:
            ref_range = ref_display
            ref_style = ref_cell_style if '<br/>' in ref_display else cell_value
        else:
            ref_style = cell_value
            ref_min = r.get('reference_min')
            ref_max = r.get('reference_max')
            normal_val = r.get('normal_value')
            if ref_min is not None and ref_max is not None:
                ref_range = f"{ref_min} - {ref_max}"
            elif ref_min is not None:
                ref_range = f"&gt; {ref_min}"
            elif ref_max is not None:
                ref_range = f"&lt; {ref_max}"
            elif normal_val:
                ref_range = normal_val

        param_text = _format_lab_parameter_cell(
            r.get('parameter_name', ''),
            r.get('remarks', ''),
        )
        result_text = _format_lab_result_with_unit(r.get('value', ''), r.get('unit', ''))
        row = [
            Paragraph(param_text, cell_value),
            Paragraph(result_text, value_style),
        ]
        if show_ref:
            row.append(Paragraph(ref_range, ref_style))
        if show_method:
            method_text = (r.get('method') or '').strip()
            row.append(Paragraph(_escape_pdf_inline(method_text) if method_text else '-', cell_value))
        if show_notes:
            notes_text = (r.get('notes') or '').strip()
            row.append(Paragraph(_escape_pdf_inline(notes_text) if notes_text else '-', cell_value))

        results_data.append(row)

    table_style_cmds = [
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('LINEBELOW', (0, 0), (-1, 0), 1, colors.black),
    ]
    for sec_row in section_row_indices:
        table_style_cmds.append(('SPAN', (0, sec_row), (-1, sec_row)))
        table_style_cmds.append(('FONTNAME', (0, sec_row), (-1, sec_row), 'Helvetica-Bold'))
        table_style_cmds.append(('TOPPADDING', (0, sec_row), (-1, sec_row), 5))
        table_style_cmds.append(('BOTTOMPADDING', (0, sec_row), (-1, sec_row), 5))

    results_table = Table(results_data, colWidths=col_widths, repeatRows=1)
    results_table.setStyle(_table_style(table_style_cmds))
    return results_table


from app.utils.print_paper import THERMAL_WIDTHS_MM, current_print_request, resolve_paper  # noqa: E402
from app.utils.thermal_receipt import RECEIPT_BUILDERS, build_receipt  # noqa: E402


class PDFService:
    def __init__(self):
        self.styles = getSampleStyleSheet()
        self.setup_custom_styles()

    def __getattribute__(self, name):
        if isinstance(name, str) and name.startswith("generate_"):
            fn = object.__getattribute__(self, name)

            def wrapped(*args, **kwargs):
                layout = kwargs.pop("pdf_layout", None)
                paper = kwargs.pop("paper", None)
                receipt_options = kwargs.pop("receipt_options", None)
                if paper is not None and name in RECEIPT_BUILDERS:
                    paper = resolve_paper(paper, name[len("generate_"):-len("_pdf")])
                    if paper in THERMAL_WIDTHS_MM:
                        req = current_print_request()
                        as_html = bool(req and req.html)
                        params = inspect.signature(fn).bind_partial(*args, **kwargs).arguments
                        data, hospital = list(params.values())[:2]
                        with use_pdf_layout(layout):
                            receipt = build_receipt(
                                name, data, hospital, paper,
                                html=as_html, options=receipt_options, kwargs=kwargs,
                            )
                        if as_html:
                            req.served_html = True
                        return receipt
                ctx = {}
                try:
                    bound = inspect.signature(fn).bind_partial(*args, **kwargs)
                    bound.apply_defaults()
                    if "include_header" in bound.arguments:
                        ctx["include_header"] = bool(bound.arguments["include_header"])
                    if "letterhead_gap_pt" in bound.arguments:
                        ctx["letterhead_gap_pt"] = bound.arguments["letterhead_gap_pt"]
                except (TypeError, ValueError):
                    pass
                token = _doc_context.set(ctx)
                try:
                    with use_pdf_layout(layout):
                        return fn(*args, **kwargs)
                finally:
                    _doc_context.reset(token)

            return wrapped
        return object.__getattribute__(self, name)

    def setup_custom_styles(self):
        """Setup custom paragraph styles"""
        self.styles.add(_paragraph_style(
            'CustomTitle',
            parent=self.styles['Title'],
            fontSize=20,
            spaceAfter=20,
            alignment=1,  # Center alignment
            textColor=colors.darkblue
        ))
        
        self.styles.add(_paragraph_style(
            'CustomHeading',
            parent=self.styles['Heading2'],
            fontSize=14,
            spaceAfter=10,
            textColor=colors.darkblue,
            borderWidth=1,
            borderColor=colors.darkblue,
            borderPadding=5,
            backColor=colors.lightblue
        ))
        
        self.styles.add(_paragraph_style(
            'InfoText',
            parent=self.styles['Normal'],
            fontSize=10,
            spaceAfter=6,
            textColor=colors.darkgrey
        ))

    def generate_inpatient_bill_pdf(self, bill_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0, detailed_billing=True):
        """Inpatient bill — mirrors the OPD receipt layout so both bills feel
        consistent. Adds an Admission Details box for IP-specific fields, and
        the Payment Summary lists every deposit received before the balance.

        Expected `bill_data` keys:
          - bill_number, bill_date, status, bill_subtype
          - patient: {name, mrn, patient_id, age, gender, phone, address, referred_by}
          - admission: {admission_number, ward, room_number, bed_label,
                        admitted_at, discharged_at, length_of_stay, payer,
                        payer_status, scheme_member_id,
                        admitting_doctor, attending_doctor, referring_doctor}
          - items: [{description, code, qty, rate, amount}]
          - subtotal, discount, tax, total
          - deposits: [{date, method, reference, amount}]   (each receipt)
          - deposits_total, payments_total, balance_due
          - prepared_by_name
        """
        buffer = BytesIO()
        doc = _doc_template(
            buffer, pagesize=A4,
            rightMargin=30, leftMargin=30, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(20, footer_gap_pt),
        )
        elements = []
        page_width = _usable_width(60)

        # --- Styles (black & white to match OPD bill) ---
        title_style = _paragraph_style('BillTitle', parent=self.styles['Title'],
            fontSize=16, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=2)
        subtitle_style = _paragraph_style('BillSubtitle', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica',
            textColor=colors.black, spaceAfter=2)
        receipt_title_style = _paragraph_style('ReceiptTitle', parent=self.styles['Normal'],
            fontSize=12, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=4)
        cell_label = _paragraph_style('CellLabel', parent=self.styles['Normal'],
            fontSize=8, fontName='Helvetica-Bold', textColor=colors.black)
        cell_value = _paragraph_style('CellValue', parent=self.styles['Normal'],
            fontSize=8, fontName='Helvetica', textColor=colors.black)
        cell_value_sm = _paragraph_style('CellValueSm', parent=self.styles['Normal'],
            fontSize=7, fontName='Helvetica', textColor=colors.black)
        cell_value_right = _paragraph_style('CellValueRight', parent=cell_value_sm, alignment=2)

        def lv(label, value):
            return Paragraph(f"<b>{label}</b> :  {value}",
                             _paragraph_style('LV', parent=cell_value, leading=11))

        def lv_sm(label, value):
            return Paragraph(f"<b>{label}</b> :  {value}", cell_value_sm)

        # --- Parse dates ---
        bill_date_str = _fmt_bill_date(bill_data.get('bill_date'), empty="") or _fmt_bill_date(system_now())

        # ============================================================
        # HEADER — identical pattern to OPD generate_bill_pdf
        # ============================================================
        if include_header:
            logo_path = hospital_info.get('logo_url', '')
            uploads_base = _get_uploads_base()
            has_logo = False
            full_logo_path = ''
            if logo_path:
                relative = logo_path.lstrip('/')
                if relative.startswith('uploads/'):
                    relative = relative[len('uploads/'):]
                full_logo_path = os.path.join(uploads_base, relative)
                has_logo = os.path.isfile(full_logo_path)

            hospital_name = _esc(str(hospital_info.get('name') or 'HOSPITAL').upper(), newlines=False)
            hospital_subname = _esc(hospital_info.get('hospital_subname'))
            address = _esc(hospital_info.get('address'))
            contact_parts = []
            if hospital_info.get('email'):
                contact_parts.append(f"Email: {_esc(hospital_info['email'])}")
            if hospital_info.get('phone'):
                contact_parts.append(f"Phone: {_esc(hospital_info['phone'])}")

            header_text_elems = [Paragraph(hospital_name, title_style)]
            if hospital_subname:
                header_text_elems.append(Paragraph(hospital_subname, subtitle_style))
            if address:
                header_text_elems.append(Paragraph(address, subtitle_style))
            if contact_parts:
                header_text_elems.append(Paragraph("  |  ".join(contact_parts), subtitle_style))

            if has_logo:
                try:
                    logo_img = Image(full_logo_path, width=60, height=60)
                    header_table = Table(
                        [[logo_img, header_text_elems]],
                        colWidths=[75, page_width - 75],
                    )
                    header_table.setStyle(_table_style([
                        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                        ('ALIGN', (0, 0), (0, 0), 'CENTER'),
                        ('LEFTPADDING', (0, 0), (-1, -1), 0),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                        ('TOPPADDING', (0, 0), (-1, -1), 0),
                        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
                    ]))
                    elements.append(header_table)
                except Exception:
                    for el in header_text_elems:
                        elements.append(el)
            else:
                for el in header_text_elems:
                    elements.append(el)

            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 4))
        bill_subtype = _esc(str(bill_data.get('bill_subtype') or 'final').upper(), newlines=False)
        elements.append(Paragraph(f"INPATIENT BILL — {bill_subtype}", receipt_title_style))
        elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        elements.append(_spacer(1, 6))

        # ============================================================
        # PATIENT INFO BOX (left) + BILL INFO (right) — bordered
        # ============================================================
        p = bill_data.get('patient') or {}
        a = bill_data.get('admission') or {}
        age_sex = _age_gender_str(p, gender=p.get('gender'))

        ref_value = (a.get('referring_doctor')
                     or p.get('referred_by')
                     or 'Self')
        payer_str = a.get('payer') or 'Cash'
        if a.get('payer_status') and a.get('payer_status') != 'none':
            payer_str = f"{payer_str} ({a['payer_status']})"

        col_w = page_width / 2
        phone_cell = (
            lv('Phone', p.get('phone', ''))
            if _section_on("bill", "phone") else Paragraph('', cell_value)
        )
        # Street address (patient.address) followed by village / mandal /
        # district, skipping parts already contained in the street line.
        _addr_parts = []
        for _part in [str(p.get('address') or '').strip()] + [
                s.strip() for s in _patient_address_line(bill_data).split(',')]:
            if _part and not any(_part.lower() in x.lower() for x in _addr_parts):
                _addr_parts.append(_part)
        address_cell = (
            lv('Address', _esc(', '.join(_addr_parts)))
            if _section_on("bill", "address") else Paragraph('', cell_value)
        )
        info_data = [
            [lv('Name', _esc(p.get('name'))),               lv('Bill No',    _esc(bill_data.get('bill_number')))],
            [lv('Age / Gender', age_sex),                   lv('Bill Date',  bill_date_str)],
            [phone_cell,                                    address_cell],
            [lv('MRN',   p.get('mrn', '')),
             lv('Pay Mode',   payer_str)],
        ]
        if _section_on("bill", "referral"):
            info_data.append([lv('Referred By', ref_value), Paragraph('', cell_value)])
        info_style = [
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 8),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('BOX', (0, 0), (-1, -1), 1, colors.black),
        ]
        _append_aadhaar_row(info_data, info_style, p, lv)
        info_table = Table(info_data, colWidths=[col_w, col_w])
        info_table.setStyle(_table_style(info_style))
        elements.append(info_table)
        elements.append(_spacer(1, 6))
        ip_specs = [row for row in _bill_extra_specs(bill_data) if row[0] != "aadhaar"]
        _append_extra_lines(elements, page_width, _extra_lines("bill", ip_specs), lv)

        # ============================================================
        # ADMISSION INFO BOX (inpatient-specific)
        # ============================================================
        ward_room_bed = _esc(' / '.join(
            str(v).strip() for v in (a.get('ward'), a.get('room_number'), a.get('bed_label'))
            if v is not None and str(v).strip()
        )) or '—'
        doctors_line = _esc(' / '.join(
            str(v).strip() for v in (a.get('admitting_doctor'), a.get('attending_doctor'))
            if v is not None and str(v).strip()
        )) or '—'

        adm_data = [
            [lv('Admission No', a.get('admission_number', '')),
             lv('Ward / Room / Bed', ward_room_bed)],
            [lv('Admitted', _fmt_bill_date(a.get('admitted_at'), empty="—")),
             lv('Discharged', _fmt_bill_date(a.get('discharged_at'), empty="—"))],
            [lv('Length of Stay', f"{a.get('length_of_stay') or 0} day(s)"),
             lv('Admitting / Attending', doctors_line)],
        ]
        if a.get('payer') and a.get('scheme_member_id'):
            adm_data.append([
                lv('Scheme Member ID', a.get('scheme_member_id')),
                Paragraph('', cell_value),
            ])
        adm_table = Table(adm_data, colWidths=[col_w, col_w])
        adm_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 8),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('BOX', (0, 0), (-1, -1), 1, colors.black),
        ]))
        elements.append(adm_table)
        elements.append(_spacer(1, 6))

        # ============================================================
        # ITEMS TABLE — Sno | Description | Qty | Rate | Amount
        # ============================================================
        sno_w = 0.4 * inch
        qty_w = 0.7 * inch
        rate_w = 1.0 * inch
        amt_w = 1.1 * inch
        desc_w = page_width - sno_w - qty_w - rate_w - amt_w

        items_header = [
            Paragraph('<b>Sno</b>', cell_label),
            Paragraph('<b>Description</b>', cell_label),
            Paragraph('<b>Qty</b>', _paragraph_style('Qc', parent=cell_label, alignment=1)),
            Paragraph('<b>Rate</b>', _paragraph_style('Rr', parent=cell_label, alignment=2)),
            Paragraph('<b>Amount</b>', _paragraph_style('Ra', parent=cell_label, alignment=2)),
        ]
        items_data = [items_header]
        items = bill_data.get('items') or []
        for idx, it in enumerate(items, start=1):
            rate_val = it.get('rate')
            rate_num = _num(rate_val, None)
            rate_str = _money(rate_num) if rate_num is not None else "—"
            qty_val = it.get('qty')
            items_data.append([
                Paragraph(str(idx), cell_value),
                Paragraph(_esc(it.get('description')), cell_value),
                Paragraph(_esc(qty_val) or '—',
                    _paragraph_style('Qc', parent=cell_value, alignment=1)),
                Paragraph(
                    rate_str,
                    _paragraph_style('Rr', parent=cell_value, alignment=2),
                ),
                Paragraph(
                    _money(it.get('amount')),
                    _paragraph_style('Ra', parent=cell_value, alignment=2),
                ),
            ])
        if len(items_data) == 1:
            items_data.append([
                Paragraph('—', cell_value),
                Paragraph('No itemised charges', cell_value),
                Paragraph('—', cell_value),
                Paragraph('—',
                    _paragraph_style('Rr', parent=cell_value, alignment=2)),
                Paragraph('0.00',
                    _paragraph_style('Ra', parent=cell_value, alignment=2)),
            ])
        items_table = Table(items_data, colWidths=[sno_w, desc_w, qty_w, rate_w, amt_w], repeatRows=1)
        items_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('LINEBELOW', (0, 0), (-1, 0), 1, colors.black),
        ]))
        elements.append(items_table)
        elements.append(_spacer(1, 6))

        # ============================================================
        # DEPOSITS — itemised receipts before the payment summary
        # ============================================================
        deposits = bill_data.get('deposits') or []
        if deposits:
            elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.grey))
            elements.append(_spacer(1, 2))
            elements.append(Paragraph("<b>Deposits / Payments Received</b>", cell_label))
            elements.append(_spacer(1, 2))
            dep_header = [
                Paragraph('<b>Sno</b>', cell_label),
                Paragraph('<b>Receipt No</b>', cell_label),
                Paragraph('<b>Date</b>', cell_label),
                Paragraph('<b>Type</b>', cell_label),
                Paragraph('<b>Method</b>', cell_label),
                Paragraph('<b>Reference</b>', cell_label),
                Paragraph('<b>Amount</b>',
                    _paragraph_style('R', parent=cell_label, alignment=2)),
            ]
            dep_rows = [dep_header]
            for idx, d in enumerate(deposits, start=1):
                amt = _num(d.get('amount'))
                is_refund = (d.get('deposit_type') == 'refund') or amt < 0
                amt_str = f"({_money(abs(amt))})" if is_refund else _money(amt)
                dep_rows.append([
                    Paragraph(str(idx), cell_value),
                    Paragraph(_esc(d.get('deposit_number')) or '—', cell_value),
                    Paragraph(_esc(d.get('date')) or '—', cell_value),
                    Paragraph(_esc(str(d.get('deposit_type') or 'initial').replace('_', ' ').title()), cell_value),
                    Paragraph(_esc(str(d.get('method') or '—').title()), cell_value),
                    Paragraph(_esc(d.get('reference')) or '—', cell_value),
                    Paragraph(amt_str,
                        _paragraph_style('R', parent=cell_value, alignment=2)),
                ])
            ref_w = 0.8 * inch
            type_w = 0.65 * inch
            date_w = 1.1 * inch
            dep_table = Table(
                dep_rows,
                colWidths=[sno_w, 1.1 * inch, date_w, type_w,
                           0.75 * inch,
                           page_width - sno_w - 1.1 * inch - date_w - type_w - 0.75 * inch - rate_w,
                           rate_w],
            )
            dep_table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                ('LEFTPADDING', (0, 0), (-1, -1), 6),
                ('RIGHTPADDING', (0, 0), (-1, -1), 6),
                ('LINEBELOW', (0, 0), (-1, 0), 0.5, colors.black),
            ]))
            elements.append(dep_table)
            elements.append(_spacer(1, 6))

        # ============================================================
        # PAYMENT SUMMARY — same column geometry as OPD
        # ============================================================
        subtotal = _num(bill_data.get('subtotal'))
        discount = _num(bill_data.get('discount'))
        tax = _num(bill_data.get('tax'))
        total = _num(bill_data.get('total'), None)
        if not total:
            total = subtotal - discount + tax
        deposits_total = _num(bill_data.get('deposits_total'))
        payer_share = _num(bill_data.get('payer_share'))
        balance = _num(bill_data.get('balance_due'), None)
        if balance is None:
            balance = total - payer_share - deposits_total

        summary_label_w = page_width - qty_w - amt_w
        # When neither a discount nor a tax row is shown, the Sub Total + Total
        # rows are redundant — collapse them into a single "Bill Total" line.
        has_adjustments = discount > 0 or tax > 0
        payment_data = []
        if has_adjustments:
            payment_data.append([
                lv_sm('Paymode', payer_str),
                Paragraph('<b>Sub Total</b>', cell_value_sm),
                Paragraph(f"{subtotal:,.2f}", cell_value_right),
            ])
            if discount > 0:
                payment_data.append([
                    Paragraph('', cell_value_sm),
                    Paragraph('<b>Discount</b>', cell_value_sm),
                    Paragraph(f"- {discount:,.2f}", cell_value_right),
                ])
            if tax > 0:
                payment_data.append([
                    Paragraph('', cell_value_sm),
                    Paragraph('<b>Tax</b>', cell_value_sm),
                    Paragraph(f"+ {tax:,.2f}", cell_value_right),
                ])
            payment_data.append([
                Paragraph('', cell_value_sm),
                Paragraph('<b>Total Amt</b>', cell_value_sm),
                Paragraph(f"{total:,.2f}", cell_value_right),
            ])
        else:
            payment_data.append([
                lv_sm('Paymode', payer_str),
                Paragraph('<b>Bill Total</b>', cell_value_sm),
                Paragraph(f"{total:,.2f}", cell_value_right),
            ])
        if detailed_billing:
            if payer_share > 0.01:
                payment_data.append([
                    Paragraph('', cell_value_sm),
                    Paragraph('<b>Payer share</b>', cell_value_sm),
                    Paragraph(f"{payer_share:,.2f}", cell_value_right),
                ])
            payment_data.extend([
                [Paragraph('', cell_value_sm),
                 Paragraph('<b>Deposits</b>', cell_value_sm),
                 Paragraph(f"{deposits_total:,.2f}", cell_value_right)],
                [Paragraph('', cell_value_sm),
                 Paragraph('<b>Balance</b>'
                           if balance > 0 else
                           '<b>Refund Due</b>' if balance < -0.01 else
                           '<b>Balance</b>', cell_value_sm),
                 Paragraph(
                    f"{abs(balance):,.2f}" if abs(balance) > 0.01 else "0.00",
                    _paragraph_style('Bal', parent=cell_value_right,
                        fontName='Helvetica-Bold')),
                ],
            ])
        payment_table = Table(payment_data, colWidths=[summary_label_w, qty_w, amt_w])
        payment_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('LINEABOVE', (1, -1), (-1, -1), 1, colors.black),
        ]))
        elements.append(payment_table)
        elements.append(_spacer(1, 4))

        # ============================================================
        # Amount in words — spells the bill total (not the balance)
        # ============================================================
        if _section_on("bill", "amount_in_words"):
            words_text = _amount_in_words(total)
            words_data = [[lv('In words', words_text)]]
            words_table = Table(words_data, colWidths=[page_width])
            words_table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ]))
            elements.append(words_table)
            elements.append(_spacer(1, 8))

        # ============================================================
        # FOOTER — prepared by / printed by (same as OPD)
        # ============================================================
        prepared_by = bill_data.get('prepared_by_name', '')
        footer_data = [[
            lv('Prepared by', prepared_by),
            lv('Printed by', prepared_by),
        ]]
        footer_table = Table(footer_data, colWidths=[page_width / 2, page_width / 2])
        footer_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ]))
        elements.append(footer_table)

        # Watermark: CANCELLED bills always; INTERIM bills surface that they
        # are not the final settlement.
        wm = None
        if (bill_data.get('status') or '').lower() == 'cancelled':
            wm = 'CANCELLED'
        elif (bill_data.get('bill_subtype') or '').lower() == 'charges to date':
            wm = 'NOT FINAL'
        elif (bill_data.get('bill_subtype') or '').lower() == 'interim':
            wm = 'INTERIM'
        _finalize(doc, elements, hospital_info, watermark=wm)
        buffer.seek(0)
        return buffer


    def generate_bill_pdf(self, bill_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0, detailed_billing=True, include_footer=True, show_patient_barcode=False):
        """Generate PDF for bill/receipt in tabular format"""
        buffer = BytesIO()

        doc = _doc_template(
            buffer,
            pagesize=A4,
            rightMargin=30,
            leftMargin=30,
            topMargin=PDF_TOP_MARGIN_PT,
            bottomMargin=_bottom_margin(20, footer_gap_pt)
        )

        elements = []
        page_width = _usable_width(60)  # total usable width

        # --- Styles (no colors, black & white only) ---
        title_style = _paragraph_style('BillTitle', parent=self.styles['Title'],
            fontSize=16, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=2)

        subtitle_style = _paragraph_style('BillSubtitle', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica',
            textColor=colors.black, spaceAfter=2)

        receipt_title_style = _paragraph_style('ReceiptTitle', parent=self.styles['Normal'],
            fontSize=12, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=4)

        cell_label = _paragraph_style('CellLabel', parent=self.styles['Normal'],
            fontSize=8, fontName='Helvetica-Bold', textColor=colors.black)

        cell_value = _paragraph_style('CellValue', parent=self.styles['Normal'],
            fontSize=8, fontName='Helvetica', textColor=colors.black)

        cell_label_sm = _paragraph_style('CellLabelSm', parent=self.styles['Normal'],
            fontSize=7, fontName='Helvetica-Bold', textColor=colors.black)

        cell_value_sm = _paragraph_style('CellValueSm', parent=self.styles['Normal'],
            fontSize=7, fontName='Helvetica', textColor=colors.black)

        # Helper to make label:value pairs
        def lv(label, value):
            return Paragraph(f"<b>{label}</b> :  {value}", cell_value)

        def lv_sm(label, value):
            return Paragraph(f"<b>{label}</b> :  {value}", cell_value_sm)

        # --- Parse dates ---
        bill_date_str = _fmt_bill_date(bill_data.get('bill_date'), empty="") or _fmt_bill_date(system_now())

        # ============================================================
        # HEADER: Hospital Name + Address + Receipt Title
        # ============================================================
        if include_header:
            logo_path = hospital_info.get('logo_url', '')
            uploads_base = _get_uploads_base()
            has_logo = False
            full_logo_path = ''
            if logo_path:
                relative = logo_path.lstrip('/')
                if relative.startswith('uploads/'):
                    relative = relative[len('uploads/'):]
                full_logo_path = os.path.join(uploads_base, relative)
                has_logo = os.path.isfile(full_logo_path)

            hospital_name = _esc(str(hospital_info.get('name') or 'HOSPITAL').upper(), newlines=False)
            hospital_subname = _esc(hospital_info.get('hospital_subname'))
            address = _esc(hospital_info.get('address'))
            contact_parts = []
            if hospital_info.get('email'):
                contact_parts.append(f"Email: {_esc(hospital_info['email'])}")
            if hospital_info.get('phone'):
                contact_parts.append(f"Phone: {_esc(hospital_info['phone'])}")

            header_text_elems = [Paragraph(hospital_name, title_style)]
            if hospital_subname:
                header_text_elems.append(Paragraph(hospital_subname, subtitle_style))
            if address:
                header_text_elems.append(Paragraph(address, subtitle_style))
            if contact_parts:
                header_text_elems.append(Paragraph("  |  ".join(contact_parts), subtitle_style))

            if has_logo:
                try:
                    logo_img = Image(full_logo_path, width=60, height=60)
                    header_table = Table([[logo_img, header_text_elems]], colWidths=[75, page_width - 75])
                    header_table.setStyle(_table_style([
                        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                        ('ALIGN', (0, 0), (0, 0), 'CENTER'),
                        ('LEFTPADDING', (0, 0), (-1, -1), 0),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                        ('TOPPADDING', (0, 0), (-1, -1), 0),
                        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
                    ]))
                    elements.append(header_table)
                except Exception:
                    for el in header_text_elems:
                        elements.append(el)
            else:
                for el in header_text_elems:
                    elements.append(el)

            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            # Leave blank space for pre-printed letterhead (~100pt ≈ 3.5cm)
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 4))
        elements.append(Paragraph("RECEIPT CUM REQUISITION", receipt_title_style))
        elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        elements.append(_spacer(1, 6))

        # ============================================================
        # PATIENT INFO + BILL INFO (bordered box, like lab report)
        # ============================================================
        patient_name = bill_data.get('patient_name', '')
        age_sex = _age_gender_str(bill_data, gender=bill_data.get('patient_gender', ''))

        phone = bill_data.get('patient_phone', '')
        patient_id = bill_data.get('mrn', '')
        doctor = bill_data.get('doctor_name', '')
        referred_by = bill_data.get('referred_by', '')
        pay_category = bill_data.get('payment_method', 'Cash')
        bill_no = bill_data.get('bill_number', '')

        # Determine referral label
        if doctor:
            ref_label = 'Doctor'
            ref_value = doctor
        elif referred_by:
            ref_label = 'Referred By'
            ref_value = referred_by
        else:
            ref_label = 'Referred By'
            ref_value = 'Self'

        col_w = page_width / 2

        token_num = bill_data.get('token_number')
        if token_num and _section_on("bill", "token"):
            token_style = _paragraph_style('TokenCell', parent=self.styles['Normal'],
                fontSize=12, fontName='Helvetica-Bold', textColor=colors.black)
            token_cell = Paragraph(f"<b>TOKEN #</b> &nbsp; <font size='16'>{token_num}</font>", token_style)
        else:
            token_cell = Paragraph('', cell_value)

        phone_cell = lv('Phone', phone) if _section_on("bill", "phone") else Paragraph('', cell_value)
        address_cell = (
            lv('Address', _patient_address_line(bill_data))
            if _section_on("bill", "address") else Paragraph('', cell_value)
        )
        if _section_on("bill", "referral"):
            referral_row = [lv(ref_label, ref_value), lv('Pay Mode', pay_category)]
        else:
            referral_row = [lv('Pay Mode', pay_category), Paragraph('', cell_value)]
        patient_info_data = [
            [lv('Name', patient_name), token_cell],
            [lv('Age / Gender', age_sex), lv('Bill No', bill_no)],
            [phone_cell, lv('Bill Date', bill_date_str)],
            [lv('MRN', patient_id), address_cell],
            referral_row,
        ]

        info_style = [
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 8),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('BOX', (0, 0), (-1, -1), 1, colors.black),
        ]

        info_table = Table(patient_info_data, colWidths=[col_w, col_w])
        info_table.setStyle(_table_style(info_style))
        _append_patient_info_with_optional_barcode(
            elements,
            info_table,
            page_width,
            show_barcode=bool(show_patient_barcode),
            mrn=bill_data.get("mrn") or "",
        )
        elements.append(_spacer(1, 6))
        _append_extra_lines(elements, page_width, _extra_lines("bill", _bill_extra_specs(bill_data)), lv)

        # ============================================================
        # ITEMS TABLE: Sno | Description | Code | Rate
        # ============================================================
        sno_w = 0.4 * inch
        code_w = 1.0 * inch
        rate_w = 1.0 * inch
        show_item_code = _section_on("bill", "item_code")
        show_qty = _section_on("bill", "quantity")
        qty_w = 0.55 * inch if show_qty else 0
        desc_w = page_width - sno_w - (code_w if show_item_code else 0) - qty_w - rate_w

        items_header = [
            Paragraph('<b>Sno</b>', cell_label),
            Paragraph('<b>Description</b>', cell_label),
        ]
        if show_qty:
            items_header.append(Paragraph('<b>Qty</b>', cell_label))
        if show_item_code:
            items_header.append(Paragraph('<b>Code</b>', cell_label))
        items_header.append(Paragraph('<b>Rate</b>', cell_label))

        items_data = [items_header]
        for idx, item in enumerate(bill_data.get('items', []), 1):
            row = [
                Paragraph(str(idx), cell_value),
                Paragraph(_esc(item.get('item_name')), cell_value),
            ]
            if show_qty:
                row.append(Paragraph(_esc(item.get('quantity')), cell_value))
            if show_item_code:
                row.append(Paragraph(_esc(item.get('item_code')), cell_value))
            row.append(Paragraph(_money(item.get('total_price'), grouping=False), cell_value))
            items_data.append(row)

        item_widths = [sno_w, desc_w]
        if show_qty:
            item_widths.append(qty_w)
        if show_item_code:
            item_widths.append(code_w)
        item_widths.append(rate_w)
        items_table = Table(items_data, colWidths=item_widths, repeatRows=1)
        items_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('LINEBELOW', (0, 0), (-1, 0), 1, colors.black),
            # Rate is the last column; line it up with the summary amounts below.
            ('ALIGN', (-1, 0), (-1, -1), 'RIGHT'),
        ]))
        elements.append(items_table)
        elements.append(_spacer(1, 6))

        # ============================================================
        # PAYMENT SUMMARY TABLE
        # ============================================================
        # Callers may send None or numeric strings; normalise to floats once.
        total_amt = _num(bill_data.get('subtotal'))
        discount = _num(bill_data.get('discount_amount'))
        tax_amt = _num(bill_data.get('tax_amount'))
        paid_amt = _num(bill_data.get('amount_paid'))
        balance = _num(bill_data.get('balance_due'))
        # Net (post-discount, post-tax) bill amount — used for the amount-in-words
        # line so an unpaid bill still reads the actual sum due, not "Zero".
        net_total = _num(bill_data.get('total_amount'), None)
        if net_total is None:
            net_total = round(total_amt + tax_amt - discount, 2)
        # Some callers (e.g. procedure / unpaid receipts) don't want the
        # Paid/Balance lines on the printed bill at all.
        hide_payment_summary = bool(bill_data.get('hide_payment_summary'))

        # Summary right-aligned under Rate column
        summary_label_w = page_width - code_w - rate_w
        cell_value_right = _paragraph_style('CellValueRight', parent=cell_value_sm, alignment=2)

        has_adjustments = (discount or 0) > 0 or (tax_amt or 0) > 0
        payment_data = []
        if detailed_billing:
            payment_data.append([
                lv_sm('Paymode', pay_category),
                Paragraph('<b>Total Amt</b>', cell_value_sm),
                Paragraph(f"{total_amt:.2f}", cell_value_right),
            ])
            payment_data.append([
                Paragraph('', cell_value_sm),
                Paragraph('<b>Discount</b>', cell_value_sm),
                Paragraph(f"{discount:.2f}", cell_value_right),
            ])
            if tax_amt:
                payment_data.append([
                    Paragraph('', cell_value_sm),
                    Paragraph('<b>Tax</b>', cell_value_sm),
                    Paragraph(f"{tax_amt:.2f}", cell_value_right),
                ])
            payment_data.append([
                Paragraph('', cell_value_sm),
                Paragraph('<b>Net Total</b>', cell_value_sm),
                Paragraph(f"{net_total:.2f}", cell_value_right),
            ])
            if not hide_payment_summary:
                payment_data.append([
                    Paragraph('', cell_value_sm),
                    Paragraph('<b>Paid Amt</b>', cell_value_sm),
                    Paragraph(f"{paid_amt:.2f}", cell_value_right),
                ])
                payment_data.append([
                    Paragraph('', cell_value_sm),
                    Paragraph('<b>Balance</b>', cell_value_sm),
                    Paragraph(f"{balance:.2f}", cell_value_right),
                ])
        elif has_adjustments:
            payment_data.append([
                lv_sm('Paymode', pay_category),
                Paragraph('<b>Sub Total</b>', cell_value_sm),
                Paragraph(f"{total_amt:.2f}", cell_value_right),
            ])
            if discount:
                payment_data.append([
                    Paragraph('', cell_value_sm),
                    Paragraph('<b>Discount</b>', cell_value_sm),
                    Paragraph(f"{discount:.2f}", cell_value_right),
                ])
            if tax_amt:
                payment_data.append([
                    Paragraph('', cell_value_sm),
                    Paragraph('<b>Tax</b>', cell_value_sm),
                    Paragraph(f"{tax_amt:.2f}", cell_value_right),
                ])
            payment_data.append([
                Paragraph('', cell_value_sm),
                Paragraph('<b>Total Amt</b>', cell_value_sm),
                Paragraph(f"{net_total:.2f}", cell_value_right),
            ])
        else:
            payment_data.append([
                lv_sm('Paymode', pay_category),
                Paragraph('<b>Total Amt</b>', cell_value_sm),
                Paragraph(f"{net_total:.2f}", cell_value_right),
            ])
        # Compact layouts normally omit Paid/Balance. A bill that still has
        # money owed must show it, otherwise it reads as fully settled.
        try:
            _bal_f = float(balance or 0)
        except (TypeError, ValueError):
            _bal_f = 0.0
        if not detailed_billing and not hide_payment_summary and _bal_f > 0.005:
            payment_data.append([
                Paragraph('', cell_value_sm),
                Paragraph('<b>Paid Amt</b>', cell_value_sm),
                Paragraph(f"{float(paid_amt or 0):.2f}", cell_value_right),
            ])
            payment_data.append([
                Paragraph('', cell_value_sm),
                Paragraph('<b>Balance</b>', cell_value_sm),
                Paragraph(f"{_bal_f:.2f}", cell_value_right),
            ])

        payment_table = Table(payment_data, colWidths=[summary_label_w, code_w, rate_w])
        payment_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ]))
        elements.append(payment_table)
        elements.append(_spacer(1, 4))

        # Amount in words — use the net total so an unpaid bill still reads
        # the actual sum due (paid_amt would be 0 for a fresh procedure bill).
        if _section_on("bill", "amount_in_words"):
            words_text = _amount_in_words(net_total)
            words_data = [[lv('In words', words_text)]]
            words_table = Table(words_data, colWidths=[page_width])
            words_table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ]))
            elements.append(words_table)
            elements.append(_spacer(1, 4))

        # Notes (free-text on the bill — surfaced for procedure bills etc.).
        # A plain Paragraph (not a one-cell table) so long notes split
        # across pages.
        notes_text = _esc(bill_data.get('notes'))
        if notes_text:
            notes_style = _paragraph_style('BillNotes', parent=cell_value,
                leftIndent=6, rightIndent=6, spaceBefore=3, spaceAfter=3)
            elements.append(Paragraph(f"<b>Notes</b> :  {notes_text}", notes_style))
            elements.append(_spacer(1, 4))
        elements.append(_spacer(1, 4))

        # ============================================================
        # FOOTER: prepared by / printed by
        # ============================================================
        if include_footer:
            prepared_by = bill_data.get('prepared_by', '')
            footer_data = [
                [lv('Prepared by', prepared_by), lv('Printed by', prepared_by)],
            ]
            footer_table = Table(footer_data, colWidths=[page_width / 2, page_width / 2])
            footer_table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ]))
            elements.append(footer_table)

        # Build PDF
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_prescription_pdf(
        self,
        prescription_data,
        hospital_info,
        include_header=True,
        letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0,
        blank_mode=False,
        include_vitals=True,
        vital_fields=None,
        vitals_layout=None,
        vitals_position=None,
        vitals_column_width_in=None,
        show_patient_barcode=False,
        blank_sections=None,
    ):
        """Generate PDF for prescription matching the reference layout:
        Header → Doctor+Patient info box → Diagnosis → Vitals + Medicines → Instructions

        When blank_mode=True, vitals show labeled empty rows for handwritten entry.
        blank_sections ({key: bool}, see blank_rx_formats) leaves sections off a blank
        slip; None prints them all. Hospital-wide section settings still apply.
        vitals_layout: 'show' | 'blank' | 'remove'
          - show: print vitals in the configured position
          - blank: reserve empty space for pre-printed stationery
          - remove: no vitals area; medicines use full width from the start
        vitals_position: 'left' | 'right' | 'top'
          - left/right: vertical side column next to medicines
          - top: horizontal vitals strip above medicines
        vital_fields selects which vitals appear and in what order (show mode).
        vitals_column_width_in controls side-column width in inches for left/right.
        """
        from app.utils.pdf_settings import (
            DEFAULT_PRESCRIPTION_VITAL_FIELDS,
            DEFAULT_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN,
            DEFAULT_PRESCRIPTION_VITALS_POSITION,
            INCH_TO_PT,
            clamp_prescription_vitals_column_width_in,
            normalize_prescription_vitals_layout,
            normalize_prescription_vitals_position,
            resolve_prescription_vital_field_defs,
        )

        if vitals_layout is None:
            vitals_layout = "show" if include_vitals else "blank"
        vitals_layout = normalize_prescription_vitals_layout(vitals_layout)

        def _blank_section(key):
            return not blank_mode or blank_sections is None or blank_sections.get(key) is True

        # The Lab Tests heading depends on the hospital's layout, not on whether
        # this blank format prints vitals.
        blank_lab_heading = blank_mode and vitals_layout != "remove" and _blank_section("lab_tests")
        if not _blank_section("vitals"):
            vitals_layout = "remove"
        include_vitals = vitals_layout == "show"
        vitals_position = normalize_prescription_vitals_position(
            vitals_position if vitals_position is not None else DEFAULT_PRESCRIPTION_VITALS_POSITION
        )
        width_in = clamp_prescription_vitals_column_width_in(
            vitals_column_width_in
            if vitals_column_width_in is not None
            else DEFAULT_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN
        )

        buffer = BytesIO()

        doc = _doc_template(
            buffer, pagesize=A4,
            rightMargin=40, leftMargin=40, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(30, footer_gap_pt)
        )

        elements = []
        page_width = _usable_width(80)  # usable width

        # Colors — black & white only
        accent = colors.black
        border_color = colors.HexColor('#999999')
        text_dark = colors.black
        text_muted = colors.HexColor('#444444')

        # --- Styles ---
        title_style = _paragraph_style('RxTitle', parent=self.styles['Title'],
            fontSize=18, alignment=1, fontName='Helvetica-Bold',
            textColor=text_dark, spaceAfter=2)

        subtitle_style = _paragraph_style('RxSubtitle', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica',
            textColor=text_muted, spaceAfter=2)

        section_hdr = _paragraph_style('RxSectionHdr', parent=self.styles['Normal'],
            fontSize=11, fontName='Helvetica-Bold', textColor=accent,
            spaceBefore=0, spaceAfter=4)

        cell_lbl = _paragraph_style('RxCellLbl', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica-Bold', textColor=text_dark)

        cell_val = _paragraph_style('RxCellVal', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica', textColor=text_dark)

        cell_val_sm = _paragraph_style('RxCellValSm', parent=self.styles['Normal'],
            fontSize=8, fontName='Helvetica', textColor=text_dark)

        blank_line_style = _paragraph_style('RxBlankLine', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica', textColor=text_dark, leading=18)

        footer_style = _paragraph_style('RxFooter', parent=self.styles['Normal'],
            fontSize=7, alignment=1, fontName='Helvetica', textColor=colors.grey)

        vital_field_defs = resolve_prescription_vital_field_defs(
            vital_fields if vital_fields is not None else DEFAULT_PRESCRIPTION_VITAL_FIELDS
        )

        def lbl(text):
            return Paragraph(f"<b>{text}</b>", cell_lbl)

        def val(text):
            return Paragraph(_esc(text), cell_val)

        # Free-text blocks (diagnosis, instructions) are emitted as plain
        # indented Paragraphs rather than one-cell tables so very long text
        # can split across pages.
        block_style = _paragraph_style('RxBlock', parent=cell_val,
            leftIndent=8, rightIndent=8, spaceBefore=4, spaceAfter=4)
        block_hdr = _paragraph_style('RxBlockHdr', parent=section_hdr,
            leftIndent=8, spaceBefore=4, spaceAfter=4, keepWithNext=1)

        # --- Parse dates (local wall clock; convert aware/Z ISO) ---
        rx_date = _fmt_bill_date(prescription_data.get('prescription_date'), empty="") or _fmt_bill_date(system_now())

        # ============================================================
        # HEADER — Logo (left) + Hospital Name + Address (center)
        # ============================================================
        if include_header:
            hospital_name = _esc(str(hospital_info.get('name') or 'HOSPITAL').upper(), newlines=False)
            address = _esc(hospital_info.get('address'))
            contact_parts = []
            if hospital_info.get('phone'):
                contact_parts.append(f"Tel: {_esc(hospital_info['phone'])}")
            if hospital_info.get('email'):
                contact_parts.append(f"Email: {_esc(hospital_info['email'])}")
            contact_line = " | ".join(contact_parts)

            # Try to load hospital logo
            logo_path = hospital_info.get('logo_url', '')
            uploads_base = _get_uploads_base()
            has_logo = False
            full_logo_path = ''
            if logo_path:
                relative = logo_path.lstrip('/')
                if relative.startswith('uploads/'):
                    relative = relative[len('uploads/'):]
                full_logo_path = os.path.join(uploads_base, relative)
                has_logo = os.path.isfile(full_logo_path)

            header_text_elems = [Paragraph(hospital_name, title_style)]
            if address:
                header_text_elems.append(Paragraph(address, subtitle_style))
            if contact_line:
                header_text_elems.append(Paragraph(contact_line, subtitle_style))

            if has_logo:
                try:
                    logo_img = Image(full_logo_path, width=65, height=65)
                    header_table = Table(
                        [[logo_img, header_text_elems]],
                        colWidths=[80, page_width - 80]
                    )
                    header_table.setStyle(_table_style([
                        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                        ('ALIGN', (0, 0), (0, 0), 'CENTER'),
                        ('LEFTPADDING', (0, 0), (-1, -1), 0),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                        ('TOPPADDING', (0, 0), (-1, -1), 0),
                        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
                    ]))
                    elements.append(header_table)
                except Exception:
                    for el in header_text_elems:
                        elements.append(el)
            else:
                for el in header_text_elems:
                    elements.append(el)

            elements.append(_spacer(1, 10))
        else:
            # Leave blank space for pre-printed letterhead (~100pt ≈ 3.5cm)
            elements.append(_spacer(1, letterhead_gap_pt))

        # ============================================================
        # PATIENT + DOCTOR INFO — bordered box (like lab report)
        # ============================================================
        doctor_name = _esc(prescription_data.get('doctor_name'), newlines=False)
        doctor_spec = _esc(prescription_data.get('doctor_specialization'), newlines=False)
        doctor_reg = _esc(prescription_data.get('doctor_registration_number'), newlines=False)
        prescription_number = _esc(prescription_data.get('prescription_number'), newlines=False)
        patient_name = _esc(prescription_data.get('patient_name'), newlines=False)
        patient_age = prescription_data.get('patient_age', '')
        patient_gender = prescription_data.get('patient_gender') or ''
        patient_blood_group = _esc(prescription_data.get('patient_blood_group'), newlines=False)
        patient_phone = _esc(prescription_data.get('patient_phone'), newlines=False)
        patient_id = _esc(prescription_data.get('mrn'), newlines=False)

        age_sex = _age_gender_str(prescription_data, gender=patient_gender)

        doctor_display = doctor_name
        if doctor_spec:
            doctor_display = f"{doctor_name} ({doctor_spec})"

        col_w = page_width / 2
        reg_or_rx_label = "Rx No." if blank_mode else "Reg. No."
        reg_or_rx_value = (prescription_number or '—') if blank_mode else (doctor_reg or '—')
        appointment_number = prescription_data.get('appointment_number', '')
        info_data = [
            [Paragraph(f"<b>Name</b> :  {patient_name}", cell_val), Paragraph(f"<b>Prescribed By</b> :  {doctor_display}", cell_val)],
            [Paragraph(f"<b>Age / Gender</b> :  {age_sex}", cell_val), Paragraph(f"<b>{reg_or_rx_label}</b> :  {reg_or_rx_value}", cell_val)],
            [
                Paragraph(f"<b>Phone</b> :  {patient_phone}", cell_val) if _section_on("prescription", "phone") else Paragraph('', cell_val),
                Paragraph(f"<b>Date</b> :  {rx_date}", cell_val),
            ],
            [Paragraph(f"<b>MRN</b> :  {patient_id}", cell_val), Paragraph(
                f"<b>Appointment</b> :  {appointment_number or '—'}" if blank_mode and appointment_number
                else f"<b>Blood Group</b> :  {patient_blood_group or '—'}",
                cell_val
            )],
        ]

        info_style = [
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 8),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('BOX', (0, 0), (-1, -1), 1, colors.black),
        ]
        _rx_addr = _patient_address_line(prescription_data)
        if _rx_addr and _section_on("prescription", "address"):
            _addr_row_idx = len(info_data)
            info_data.append([Paragraph(f"<b>Address</b> :  {_rx_addr}", cell_val), ''])
            info_style.append(('SPAN', (0, _addr_row_idx), (1, _addr_row_idx)))

        referred_by = _esc(prescription_data.get('referred_by')).strip()
        if referred_by and _section_on("prescription", "referral"):
            _ref_row_idx = len(info_data)
            info_data.append([Paragraph(f"<b>Referred By</b> :  {referred_by}", cell_val), ''])
            info_style.append(('SPAN', (0, _ref_row_idx), (1, _ref_row_idx)))

        info_table = Table(info_data, colWidths=[col_w, col_w])
        info_table.setStyle(_table_style(info_style))
        if _blank_section("patient_details"):
            _append_patient_info_with_optional_barcode(
                elements,
                info_table,
                page_width,
                show_barcode=bool(show_patient_barcode),
                mrn=prescription_data.get("mrn") or "",
            )
            elements.append(_spacer(1, 10))
            rx_specs = [
                ("email", "Email", _field_text(prescription_data, "patient_email", "email")),
                ("aadhaar", "Aadhaar", _aadhaar_display(prescription_data) or _field_text(prescription_data, "aadhaar_number")),
                ("abha", "ABHA", _field_text(prescription_data, "abha_id")),
                ("emergency_contact", "Emergency contact", _field_text(prescription_data, "emergency_contact")),
                ("allergies", "Allergies", _field_text(prescription_data, "allergies")),
            ]
            _append_extra_lines(
                elements,
                page_width,
                _extra_lines("prescription", rx_specs),
                lambda label, value: Paragraph(f"<b>{label}</b> :  {value}", cell_val),
            )

        # ============================================================
        # DIAGNOSIS — full-width section (filled prescriptions only)
        # ============================================================
        diagnosis_text = _esc(prescription_data.get('diagnosis'))
        consultation = prescription_data.get('consultation') or {}
        appointment_reason = _esc(prescription_data.get('appointment_reason'))

        if not blank_mode and _section_on("prescription", "diagnosis"):
            diag_content = []
            if appointment_reason:
                diag_content.append(Paragraph(f"Appointment Reason: {appointment_reason}", block_style))
            if diagnosis_text:
                diag_content.append(Paragraph(diagnosis_text, block_style))
            chief_complaint = _esc(consultation.get('chief_complaint'))
            if chief_complaint:
                diag_content.append(Paragraph(f"Chief Complaint: {chief_complaint}", block_style))
            examination = _esc(consultation.get('examination_findings'))
            if examination:
                diag_content.append(Paragraph(f"Examination: {examination}", block_style))

            if not diag_content:
                diag_content.append(Paragraph('', block_style))

            elements.append(Paragraph('<b>Diagnosis</b>', block_hdr))
            elements.extend(diag_content)
            elements.append(_spacer(1, 10))

        # ============================================================
        # VITALS + MEDICINES — position: left | right | top
        # ============================================================
        vitals = prescription_data.get('vitals')
        gap = page_width * 0.02
        side_by_side = vitals_layout != "remove" and vitals_position in ("left", "right")
        if vitals_layout == "remove" or vitals_position == "top":
            vitals_side_width = 0 if vitals_layout == "remove" else page_width
            meds_width = page_width
        else:
            vitals_side_width = width_in * INCH_TO_PT
            meds_width = page_width - vitals_side_width - gap

        def _format_vital_value(key, vs):
            if not vs:
                return None
            if key == 'height' and vs.get('height'):
                return f"{vs['height']} cms"
            if key == 'weight' and vs.get('weight'):
                return f"{vs['weight']} Kg"
            if key == 'blood_pressure' and vs.get('blood_pressure'):
                return str(vs['blood_pressure'])
            if key == 'heart_rate' and vs.get('heart_rate'):
                return str(vs['heart_rate'])
            if key == 'temperature' and vs.get('temperature'):
                return f"{vs['temperature']} F"
            if key == 'respiratory_rate' and vs.get('respiratory_rate'):
                return str(vs['respiratory_rate'])
            if key == 'spo2':
                spo2_val = vs.get('spo2') or vs.get('oxygen_saturation')
                return f"{spo2_val}%" if spo2_val else None
            if key == 'bmi' and vs.get('bmi'):
                return str(vs['bmi'])
            if key == 'pain_scale':
                pain = vs.get('pain_scale') or vs.get('pain_score')
                return str(pain) if pain not in (None, '') else None
            return None

        def _collect_vital_entries():
            """Return list of (label, formatted_or_None, unit_hint) for show layout."""
            entries = []
            if blank_mode:
                blank_vs = vitals.get('vital_signs') if vitals else None
                for field in vital_field_defs:
                    label = field['label']
                    formatted = _format_vital_value(field['key'], blank_vs) if blank_vs else None
                    entries.append((label, formatted, field.get('unit') or ''))
                return entries
            if vitals and vitals.get('vital_signs'):
                vs = vitals['vital_signs']
                for field in vital_field_defs:
                    formatted = _format_vital_value(field['key'], vs)
                    if formatted:
                        entries.append((field['label'], formatted, field.get('unit') or ''))
                return entries
            return None  # no vitals recorded

        # --- Build side-column vitals table (left/right show) ---
        vitals_table = None
        if vitals_layout == "show" and vitals_position in ("left", "right"):
            vitals_rows = [[Paragraph('<b><u>Vitals</u></b>', cell_lbl), '']]
            entries = _collect_vital_entries()
            if not entries:
                vitals_rows.append([Paragraph('No vitals recorded', cell_val_sm), ''])
                no_vitals_row = len(vitals_rows) - 1
            else:
                no_vitals_row = None
                for label, formatted, unit_hint in entries:
                    side_label = 'Blood<br/>Pressure' if label == 'Blood Pressure' else label
                    if formatted:
                        vitals_rows.append([lbl(side_label), val(formatted)])
                    else:
                        hint = f" <font size='7' color='#888888'>{unit_hint}</font>" if unit_hint else ''
                        vitals_rows.append([
                            lbl(side_label),
                            Paragraph(hint or '&nbsp;', cell_val),
                        ])
            vitals_table = Table(
                vitals_rows,
                colWidths=[vitals_side_width * 0.55, vitals_side_width * 0.45],
            )
            vitals_style = [
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                ('LEFTPADDING', (0, 0), (-1, -1), 2),
                ('RIGHTPADDING', (0, 0), (-1, -1), 2),
                ('SPAN', (0, 0), (1, 0)),
            ]
            if no_vitals_row is not None:
                vitals_style.append(('SPAN', (0, no_vitals_row), (1, no_vitals_row)))
            if blank_mode:
                vitals_style.extend([
                    ('TOPPADDING', (0, 1), (-1, -1), 6),
                    ('BOTTOMPADDING', (0, 1), (-1, -1), 10),
                    ('LINEBELOW', (1, 1), (1, -1), 0.5, border_color),
                ])
            vitals_table.setStyle(_table_style(vitals_style))

        # --- Build horizontal (top) vitals strip ---
        top_vitals_table = None
        if vitals_layout == "show" and vitals_position == "top":
            entries = _collect_vital_entries()
            title_cell = Paragraph('<b><u>Vitals</u></b>', cell_lbl)
            if not entries:
                top_vitals_table = Table(
                    [[title_cell, Paragraph('No vitals recorded', cell_val_sm)]],
                    colWidths=[page_width * 0.12, page_width * 0.88],
                )
                top_vitals_table.setStyle(_table_style([
                    ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                    ('TOPPADDING', (0, 0), (-1, -1), 4),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
                    ('LEFTPADDING', (0, 0), (-1, -1), 2),
                    ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                    ('BOX', (0, 0), (-1, -1), 0.5, border_color),
                ]))
            else:
                # Pack vitals into rows of up to 4 cells (label above value).
                per_row = min(4, max(1, len(entries)))
                # The grid sits in the outer box cell, which has 2pt of
                # padding on each side.
                cell_w = (page_width - 4) / per_row
                grid_rows = []
                for i in range(0, len(entries), per_row):
                    chunk = entries[i:i + per_row]
                    label_row = []
                    value_row = []
                    for label, formatted, unit_hint in chunk:
                        label_row.append(Paragraph(f"<b>{label}</b>", cell_val_sm))
                        if formatted:
                            value_row.append(Paragraph(formatted, cell_val))
                        else:
                            hint = (
                                f"<font size='7' color='#888888'>{unit_hint}</font>"
                                if unit_hint else '&nbsp;'
                            )
                            value_row.append(Paragraph(hint, cell_val))
                    while len(label_row) < per_row:
                        label_row.append('')
                        value_row.append('')
                    grid_rows.append(label_row)
                    grid_rows.append(value_row)

                body = Table(grid_rows, colWidths=[cell_w] * per_row)
                body_style = [
                    ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                    ('TOPPADDING', (0, 0), (-1, -1), 2),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
                    ('LEFTPADDING', (0, 0), (-1, -1), 4),
                    ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                    ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
                ]
                if blank_mode:
                    # Underline value rows (odd indices) for handwriting
                    for r in range(1, len(grid_rows), 2):
                        body_style.append(('LINEBELOW', (0, r), (-1, r), 0.5, border_color))
                        body_style.append(('BOTTOMPADDING', (0, r), (-1, r), 8))
                body.setStyle(_table_style(body_style))

                top_vitals_table = Table(
                    [[title_cell], [body]],
                    colWidths=[page_width],
                )
                top_vitals_table.setStyle(_table_style([
                    ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                    ('TOPPADDING', (0, 0), (-1, -1), 2),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
                    ('LEFTPADDING', (0, 0), (-1, -1), 2),
                    ('RIGHTPADDING', (0, 0), (-1, -1), 2),
                    ('BOX', (0, 0), (-1, -1), 0.5, border_color),
                ]))
        elif vitals_layout == "blank" and vitals_position == "top":
            # Reserve a horizontal strip for pre-printed vitals stationery.
            top_vitals_table = _spacer(page_width, 48)

        # --- Lab tests ---
        # Blank slips stay handwritten. Do not print orders or statuses that
        # already exist for this patient or appointment.
        lab_tests = [] if blank_mode else (prescription_data.get('lab_tests') or [])
        lab_rows = []
        if lab_tests:
            header = '<b><u>Tests Done</u></b>'
            lab_rows.append([Paragraph(header, cell_lbl), ''])
            for t in lab_tests:
                status_text = _esc(str(t.get('status') or '').capitalize())
                lab_rows.append([
                    Paragraph(f"&bull; {_esc(t.get('test_name'))}", cell_val_sm),
                    Paragraph(status_text, cell_val_sm),
                ])
        elif blank_lab_heading:
            lab_rows.append([Paragraph('<b><u>Lab Tests</u></b>', cell_lbl), ''])

        labs_in_side_column = side_by_side and vitals_layout == "show"
        lab_col_width = (
            vitals_side_width if labs_in_side_column else page_width
        )

        def _make_lab_table(width):
            table = Table(
                lab_rows,
                colWidths=[width * 0.65, width * 0.35],
                repeatRows=1,
            )
            table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('TOPPADDING', (0, 0), (-1, -1), 2),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
                ('LEFTPADDING', (0, 0), (-1, -1), 2),
                ('RIGHTPADDING', (0, 0), (-1, -1), 2),
                ('SPAN', (0, 0), (1, 0)),
            ]))
            return table

        lab_tests_table = _make_lab_table(lab_col_width) if lab_rows else None

        side_col_parts = []
        full_width_labs = None
        if vitals_layout == "remove" or vitals_position == "top":
            if lab_tests_table:
                full_width_labs = lab_tests_table
        else:
            if vitals_table is not None:
                side_col_parts.append([vitals_table])
            if lab_tests_table and vitals_layout == "show":
                if side_col_parts:
                    side_col_parts.append([_spacer(1, 14 if blank_mode else 8)])
                side_col_parts.append([lab_tests_table])
            elif lab_tests_table and vitals_layout == "blank":
                full_width_labs = lab_tests_table

        reserve_side_for_preprint = side_by_side and vitals_layout == "blank"
        has_side_column = bool(side_col_parts) or reserve_side_for_preprint
        side_col_wrapper = None
        if side_col_parts:
            side_col_wrapper = Table(side_col_parts, colWidths=[vitals_side_width])
            side_col_wrapper.setStyle(_table_style([
                ('LEFTPADDING', (0, 0), (-1, -1), 0),
                ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                ('TOPPADDING', (0, 0), (-1, -1), 0),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
            ]))
        elif reserve_side_for_preprint:
            side_col_wrapper = _spacer(vitals_side_width, 1)

        # --- Build medicines sub-table ---
        food_timing_map = {
            'before_food': 'Before food', 'after_food': 'After food',
            'with_food': 'With food', 'on_empty_stomach': 'Empty stomach', 'anytime': 'Anytime'
        }

        med_header = [
            Paragraph('<b>No</b>', cell_lbl),
            Paragraph('<b>Medicine Name</b>', cell_lbl),
            Paragraph('<b>Dosage</b>', cell_lbl),
            Paragraph('<b>Frequency</b>', cell_lbl),
            Paragraph('<b>Duration</b>', cell_lbl),
        ]

        med_data = [med_header]
        if blank_mode:
            pass
        else:
            for idx, item in enumerate(prescription_data.get('items') or [], 1):
                freq = item.get('frequency_schedule') or '1-0-0'
                food = food_timing_map.get(item.get('food_timing') or 'after_food', 'After food')
                freq_text = f"{_esc(frequency_schedule_label(freq))}<br/>{food}"

                name_html = f"<b>{_esc(item.get('medicine_name'))}</b>"
                note = str(item.get('instructions') or '').strip()
                if (
                    note
                    and note.lower() != "as directed"
                    and _section_on("prescription", "medicine_notes")
                ):
                    name_html += f"<br/><font size='7'>{_esc(note)}</font>"
                med_data.append([
                    Paragraph(str(idx), cell_val),
                    Paragraph(name_html, cell_val),
                    Paragraph(_esc(item.get('dosage'), empty='As directed'), cell_val_sm),
                    Paragraph(freq_text, cell_val_sm),
                    Paragraph(_esc(item.get('duration'), empty='—'), cell_val),
                ])

        def _make_meds_parts(width):
            """Medicines title + table (+ blank-slip diagnosis) at `width`."""
            parts = []
            if _section_on("prescription", "medicines") and _blank_section("medicines"):
                title = Table([[Paragraph('<b>Medicines</b>', section_hdr)]], colWidths=[width])
                title.setStyle(_table_style([
                    ('LEFTPADDING', (0, 0), (-1, -1), 8),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
                ]))
                # Keep the title on the same page as the first medicine rows.
                title.keepWithNext = 1
                table = Table(
                    med_data,
                    colWidths=[width * 0.07, width * 0.31, width * 0.22, width * 0.22, width * 0.18],
                    repeatRows=1,
                )
                table.setStyle(_table_style([
                    ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                    ('TOPPADDING', (0, 0), (-1, -1), 4),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
                    ('LEFTPADDING', (0, 0), (-1, -1), 8),
                    ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                    ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#F0F0F0')),
                    ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                    ('ALIGN', (0, 0), (0, -1), 'CENTER'),
                    ('LINEBELOW', (0, 0), (-1, 0), 1, border_color),
                ]))
                parts += [title, table]
            if blank_mode and _section_on("prescription", "diagnosis") and _blank_section("diagnosis"):
                diag_right_table = Table([[Paragraph('<b>Diagnosis</b>', section_hdr)]], colWidths=[width])
                diag_right_table.setStyle(_table_style([
                    ('LEFTPADDING', (0, 0), (-1, -1), 8),
                    ('TOPPADDING', (0, 0), (-1, -1), 2),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
                ]))
                parts += [_spacer(1, 8), diag_right_table]
            return parts

        # --- Assemble by position ---
        if top_vitals_table is not None:
            elements.append(top_vitals_table)
            elements.append(_spacer(1, 8))

        if full_width_labs is not None and (
            vitals_layout == "remove" or vitals_position == "top"
        ):
            elements.append(full_width_labs)
            elements.append(_spacer(1, 8))

        stacked = not has_side_column
        if has_side_column:
            meds_parts = _make_meds_parts(meds_width)
            if meds_parts:
                meds_wrapper = Table([[p] for p in meds_parts], colWidths=[meds_width])
                meds_wrapper.setStyle(_table_style([
                    ('LEFTPADDING', (0, 0), (-1, -1), 0),
                    ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                    ('TOPPADDING', (0, 0), (-1, -1), 0),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
                ]))
            else:
                meds_wrapper = _spacer(max(meds_width, 1), 1)
            if vitals_position == "right":
                row = [meds_wrapper, side_col_wrapper]
                widths = [meds_width + gap, vitals_side_width]
                divider = ('LINEBEFORE', (1, 0), (1, -1), 0.5, colors.Color(0.7, 0.7, 0.7))
            else:
                row = [side_col_wrapper, meds_wrapper]
                widths = [vitals_side_width, meds_width + gap]
                divider = ('LINEAFTER', (0, 0), (0, -1), 0.5, colors.Color(0.7, 0.7, 0.7))
            layout_table = Table([row], colWidths=widths)
            layout_style = [
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('LEFTPADDING', (0, 0), (-1, -1), 0),
                ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                ('TOPPADDING', (0, 0), (-1, -1), 0),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
            ]
            if vitals_layout == "show":
                layout_style.append(divider)
            layout_table.setStyle(_table_style(layout_style))
            # The side-by-side row is one table row and cannot split. When
            # it is taller than a page (long medicine / lab lists) fall back
            # to the stacked layout, whose tables split row by row.
            _page_h = doc.pagesize[1] - doc.bottomMargin
            _max_h = min(_page_h - doc.topMargin, _page_h - _continuation_top(doc)) - 24
            if layout_table.wrap(page_width, _max_h)[1] > _max_h:
                stacked = True
            else:
                elements.append(layout_table)
        if stacked:
            if has_side_column and vitals_table is not None:
                vitals_table.hAlign = 'LEFT'
                elements.append(vitals_table)
                elements.append(_spacer(1, 8))
            if has_side_column and lab_rows and vitals_layout == "show":
                elements.append(_make_lab_table(page_width))
                elements.append(_spacer(1, 8))
            elements.extend(_make_meds_parts(page_width))

        if full_width_labs is not None and vitals_layout == "blank" and side_by_side:
            elements.append(_spacer(1, 8))
            elements.append(full_width_labs)

        # ============================================================
        # INSTRUCTIONS — filled prescriptions only
        # ============================================================
        if not blank_mode and _section_on("prescription", "instructions"):
            elements.append(_spacer(1, 10))
            notes = _esc(prescription_data.get('notes'))
            follow_up = _esc(consultation.get('follow_up_date')) if consultation else ''

            instr_content = []
            if notes:
                instr_content.append(Paragraph(notes, block_style))
            if follow_up:
                instr_content.append(Paragraph(f"<b>Follow-up:</b> {follow_up}", block_style))
            if not instr_content:
                instr_content.append(Paragraph('', block_style))

            elements.append(Paragraph('<b>Instructions</b>', block_hdr))
            elements.extend(instr_content)
        else:
            elements.append(_spacer(1, 10))

        # ============================================================
        # SIGNATURE
        # ============================================================
        if _section_on("prescription", "signature") and _blank_section("signature"):
            elements.append(_spacer(1, 30))
            # doctor_* / prescription_number were escaped when read above.
            if blank_mode and prescription_number:
                sig_doctor_detail = (f"<b>{doctor_name}</b><br/>{doctor_spec}<br/>"
                                     f"Rx No: {prescription_number}")
            elif doctor_reg:
                sig_doctor_detail = (f"<b>{doctor_name}</b><br/>{doctor_spec}<br/>"
                                     f"Reg. No: {doctor_reg}")
            else:
                sig_doctor_detail = f"<b>{doctor_name}</b><br/>{doctor_spec}"
            sig_rows = [[
                Paragraph(f"Date: {rx_date}", cell_val),
                Paragraph(sig_doctor_detail,
                          _paragraph_style('SigStyle', parent=cell_val_sm, alignment=2))
            ]]
            sig_table = Table(sig_rows, colWidths=[page_width * 0.50, page_width * 0.50])
            sig_table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
                ('TOPPADDING', (0, 0), (-1, -1), 0),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
            ]))
            elements.append(sig_table)

        # Footer — left off blank slips without a signature block, where it would
        # sit in the middle of the writing area.
        if _blank_section("signature"):
            elements.append(_spacer(1, 15))
            elements.append(Paragraph(f"Generated on {_generated_on()}", footer_style))

        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_lab_report_pdf(self, report_data, hospital_info, lab_config=None, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0, include_footer=True, show_patient_barcode=False):
        """Generate PDF for lab report"""
        if lab_config is None:
            lab_config = {}

        buffer = BytesIO()

        doc = _doc_template(
            buffer, pagesize=A4,
            rightMargin=30, leftMargin=30, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(20, footer_gap_pt)
        )

        elements = []
        page_width = _usable_width(60)

        # --- Styles ---
        title_style = _paragraph_style('LabTitle', parent=self.styles['Title'],
            fontSize=16, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=2)

        subtitle_style = _paragraph_style('LabSubtitle', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica',
            textColor=colors.black, spaceAfter=2)

        reg_style = _paragraph_style('LabReg', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica',
            textColor=colors.grey, spaceAfter=1)

        report_title_style = _paragraph_style('LabReportTitle', parent=self.styles['Normal'],
            fontSize=12, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=4)

        cell_label = _paragraph_style('LabCellLabel', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica-Bold', textColor=colors.black)

        cell_value = _paragraph_style('LabCellValue', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica', textColor=colors.black)

        cell_abnormal = _paragraph_style('LabCellAbnormal', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica-Bold', textColor=colors.black)

        cell_ref_range = _paragraph_style('LabCellRefRange', parent=cell_value,
            fontSize=7, leading=9, textColor=colors.black)

        normal_text = _paragraph_style('LabNormalText', parent=self.styles['Normal'],
            fontSize=10, spaceAfter=6, fontName='Helvetica', textColor=colors.black)

        footer_style = _paragraph_style('LabFooter', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica', textColor=colors.grey)

        def lv(label, value):
            return Paragraph(f"<b>{label}</b> :  {value}", cell_value)

        # Use lab config provider details if available, fall back to hospital info
        hospital_name = str(hospital_info.get('name') or 'HOSPITAL')
        provider_name = str(lab_config.get('provider_name') or hospital_name)
        # Show hospital name as secondary line if lab has its own name
        show_hospital_subline = bool(
            str(lab_config.get('provider_name') or '').strip()
            and str(lab_config['provider_name']).strip().upper() != hospital_name.strip().upper()
        )
        provider_address_parts = []
        if lab_config.get('provider_address'):
            provider_address_parts.append(lab_config['provider_address'])
        if lab_config.get('provider_city'):
            provider_address_parts.append(lab_config['provider_city'])
        if lab_config.get('provider_state'):
            provider_address_parts.append(lab_config['provider_state'])
        if lab_config.get('provider_pincode'):
            provider_address_parts.append(f"- {lab_config['provider_pincode']}")
        provider_address = ", ".join(provider_address_parts) if provider_address_parts else hospital_info.get('address', '')

        provider_phone = lab_config.get('provider_phone') or hospital_info.get('phone', '')
        provider_email = lab_config.get('provider_email') or hospital_info.get('email', '')

        # ============================================================
        # HEADER — Logo + Provider Name side by side
        # ============================================================
        # Needed below for the signature image too, header or not.
        uploads_base = _get_uploads_base()
        if include_header:
            logo_path = lab_config.get('provider_logo', '') or hospital_info.get('logo_url', '')

            has_logo = False
            full_logo_path = ''
            if logo_path:
                relative = logo_path.lstrip('/')
                if relative.startswith('uploads/'):
                    relative = relative[len('uploads/'):]
                full_logo_path = os.path.join(uploads_base, relative)
                has_logo = os.path.isfile(full_logo_path)

            if has_logo:
                try:
                    logo_img = Image(full_logo_path, width=60, height=60)

                    header_text_parts = []
                    header_text_parts.append(Paragraph(provider_name.upper(), title_style))
                    if show_hospital_subline:
                        header_text_parts.append(Paragraph(hospital_name, subtitle_style))
                    if provider_address:
                        header_text_parts.append(Paragraph(provider_address, subtitle_style))
                    contact_parts = []
                    if provider_email:
                        contact_parts.append(f"Email: {provider_email}")
                    if provider_phone:
                        contact_parts.append(f"Phone: {provider_phone}")
                    if contact_parts:
                        header_text_parts.append(Paragraph("  |  ".join(contact_parts), subtitle_style))

                    from reportlab.platypus import KeepTogether
                    header_table = Table(
                        [[logo_img, header_text_parts]],
                        colWidths=[80, page_width - 80]
                    )
                    header_table.setStyle(_table_style([
                        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                        ('ALIGN', (0, 0), (0, 0), 'CENTER'),
                        ('LEFTPADDING', (0, 0), (-1, -1), 0),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                        ('TOPPADDING', (0, 0), (-1, -1), 0),
                        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
                    ]))
                    elements.append(header_table)
                except Exception:
                    elements.append(Paragraph(provider_name.upper(), title_style))
                    if show_hospital_subline:
                        elements.append(Paragraph(hospital_name, subtitle_style))
                    if provider_address:
                        elements.append(Paragraph(provider_address, subtitle_style))
            else:
                elements.append(Paragraph(provider_name.upper(), title_style))
                if show_hospital_subline:
                    elements.append(Paragraph(hospital_name, subtitle_style))
                if provider_address:
                    elements.append(Paragraph(provider_address, subtitle_style))
                contact_parts = []
                if provider_email:
                    contact_parts.append(f"Email: {provider_email}")
                if provider_phone:
                    contact_parts.append(f"Phone: {provider_phone}")
                if contact_parts:
                    elements.append(Paragraph("  |  ".join(contact_parts), subtitle_style))

            # Registration details line
            reg_parts = []
            if lab_config.get('registration_number'):
                reg_parts.append(f"Reg No: {lab_config['registration_number']}")
            if lab_config.get('nabl_number'):
                reg_parts.append(f"NABL: {lab_config['nabl_number']}")
            if lab_config.get('license_number'):
                reg_parts.append(f"Lic No: {lab_config['license_number']}")
            if reg_parts:
                elements.append(Paragraph("  |  ".join(reg_parts), reg_style))

            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            # Leave blank space for pre-printed letterhead (~100pt ≈ 3.5cm)
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 4))
        elements.append(Paragraph("LABORATORY REPORT", report_title_style))
        elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        elements.append(_spacer(1, 6))

        # ============================================================
        # PATIENT INFO — bordered box matching reference layout
        # ============================================================
        def _fmt_dt(val, fmt="%d/%m/%Y %I:%M %p"):
            """Format a date/datetime value for display (system local)."""
            return _fmt_system_dt(val, fmt=fmt)

        patient_name = report_data.get('patient_name', '')
        patient_gender = report_data.get('patient_gender', '')
        age_sex = _age_gender_str(report_data, gender=patient_gender)

        order_date_str = _fmt_dt(report_data.get('order_date'), fmt="%d/%m/%Y")
        collection_date_str = _fmt_dt(report_data.get('collection_date'), fmt="%d/%m/%Y")
        report_date_str = _fmt_dt(report_data.get('report_date'))

        referral_label = _esc(report_data.get('referral_label'), newlines=False) or 'Referred By'
        referral_name = _esc(report_data.get('referral_name'), newlines=False) or 'Self'
        patient_phone = _esc(report_data.get('patient_phone'), newlines=False)

        col_w = page_width / 2
        info_data = [
            [lv('Name', _esc(patient_name, newlines=False)), lv('Booked Date', order_date_str)],
            [lv('Age / Gender', age_sex), lv('Collection Date', collection_date_str)],
            [lv('Phone', patient_phone), lv('Report Date', report_date_str)],
            [lv(referral_label, referral_name), lv('Sample ID', _esc(report_data.get('sample_id'), newlines=False))],
            [lv('MRN', _esc(report_data.get('mrn'), newlines=False)), lv('Report ID', _esc(report_data.get('order_number'), newlines=False))],
        ]

        info_style = [
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 8),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('BOX', (0, 0), (-1, -1), 1, colors.black),
        ]
        _append_address_row(info_data, info_style, report_data, lv)
        info_table = Table(info_data, colWidths=[col_w, col_w])
        info_table.setStyle(_table_style(info_style))
        _append_patient_info_with_optional_barcode(
            elements,
            info_table,
            page_width,
            show_barcode=bool(show_patient_barcode),
            mrn=report_data.get("mrn") or "",
        )
        elements.append(_spacer(1, 10))
        _append_extra_lines(elements, page_width, _extra_lines("lab_report", _lab_extra_specs(report_data)), lv)

        # ============================================================
        # TEST NAME — centered bold heading
        # ============================================================
        test_name_style = _paragraph_style('LabTestName', parent=self.styles['Normal'],
            fontSize=11, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=2)

        test_name = str(report_data.get('test_name') or '')
        test_code = report_data.get('test_code') or ''
        test_display = _esc(test_name.upper(), newlines=False)
        if test_code:
            test_display = f"{test_display} ({_esc(test_code, newlines=False)})"

        elements.append(Paragraph(test_display, test_name_style))
        elements.append(_spacer(1, 6))

        # ============================================================
        # RESULTS TABLE
        # ============================================================
        results_list = report_data.get('results', [])
        results_table = _build_lab_results_table(
            results_list,
            page_width=page_width,
            cell_label=cell_label,
            cell_value=cell_value,
            cell_abnormal=cell_abnormal,
            cell_ref_range=cell_ref_range,
            section_label_style=_paragraph_style('LabSectionLabel', parent=self.styles['Normal'],
                fontSize=9, fontName='Helvetica-Bold', textColor=colors.black),
        )
        elements.append(results_table)
        elements.append(_spacer(1, 10))

        # ============================================================
        # INTERPRETATION
        # ============================================================
        # Literal text (escaped, line breaks kept) in a wrapping Paragraph —
        # XPreformatted never wrapped, so long lines ran off the page.
        literal_style = _paragraph_style('LabLiteral', parent=normal_text,
            fontName='Helvetica', fontSize=9, leading=12, spaceAfter=0)
        literal_heading = _paragraph_style('LabLiteralHeading', parent=cell_label,
            keepWithNext=1)

        interpretation = _esc(report_data.get('interpretation'))
        if interpretation:
            elements.append(Paragraph("<b>Interpretation:</b>", literal_heading))
            elements.append(_spacer(1, 4))
            elements.append(Paragraph(interpretation, literal_style))
            elements.append(_spacer(1, 10))

        # ============================================================
        # REFERENCE INFORMATION (from LabTest.description, strictly literal)
        # ============================================================
        test_description = _esc(report_data.get('test_description'))
        if test_description:
            elements.append(Paragraph("<b>Reference Information:</b>", literal_heading))
            elements.append(_spacer(1, 4))
            elements.append(Paragraph(test_description, literal_style))
            elements.append(_spacer(1, 10))

        # ============================================================
        # SIGNATURES
        # ============================================================
        if include_footer:
            elements.append(_spacer(1, 30))
            tech_name = _esc(report_data.get('technician_name'))

            # Build signatory column — use pathologist info from lab config
            pathologist_name = _esc(lab_config.get('pathologist_name'))
            pathologist_qual = _esc(lab_config.get('pathologist_qualification'))
            sig_image_path = lab_config.get('signature_image') or ''

            # Left column: Lab Technician
            left_col = Paragraph(f"<b>Lab Technician:</b> {tech_name}", cell_value)

            # Right column: Authorized Signatory with optional signature image
            right_col_parts = []

            # Add signature image if available
            if sig_image_path:
                relative = sig_image_path.lstrip('/')
                if relative.startswith('uploads/'):
                    relative = relative[len('uploads/'):]
                full_sig_path = os.path.join(uploads_base, relative)
                if os.path.exists(full_sig_path):
                    try:
                        sig_img = Image(full_sig_path, width=80, height=35)
                        sig_img.hAlign = 'LEFT'
                        right_col_parts.append(sig_img)
                    except Exception:
                        pass

            if pathologist_name:
                right_col_parts.append(Paragraph(f"<b>{pathologist_name}</b>", cell_value))
            if pathologist_qual:
                qual_style = _paragraph_style('LabQual', parent=self.styles['Normal'],
                    fontSize=8, fontName='Helvetica', textColor=colors.grey)
                right_col_parts.append(Paragraph(pathologist_qual, qual_style))
            if not pathologist_name:
                right_col_parts.append(Paragraph("<b>Authorized Signatory</b>", cell_value))

            sig_data = [
                [left_col, right_col_parts],
            ]
            sig_table = Table(sig_data, colWidths=[page_width / 2, page_width / 2])
            sig_table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
            ]))
            elements.append(sig_table)

            # Footer timestamp
            elements.append(_spacer(1, 20))
            elements.append(Paragraph(f"Generated on {_generated_on()}", footer_style))

        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_combined_lab_report_pdf(self, reports_list, hospital_info, lab_config=None, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0, include_footer=True, show_patient_barcode=False):
        """Generate a single continuous PDF with all tests flowing together.
        Header repeats on every page (or blank space for pre-printed letterhead).
        Patient info on first page only, tests flow continuously, signatures at the end."""
        if lab_config is None:
            lab_config = {}

        buffer = BytesIO()
        # Reserve top margin only for the onPage header / letterhead gap (no extra pad)
        header_height = 100 if include_header else letterhead_gap_pt
        doc = _doc_template(buffer, pagesize=A4,
            rightMargin=30, leftMargin=30, topMargin=PDF_TOP_MARGIN_PT + header_height, bottomMargin=_bottom_margin(20, footer_gap_pt))
        from reportlab.platypus.flowables import KeepTogether as _KT, _listWrapOn

        class _KeepHeading(_KT):
            """keepWithNext group that only needs the heading plus ~3 lines of
            what follows to fit; a long block then splits in place instead of
            jumping to the next page and leaving a gap."""
            def split(self, aW, aH):
                dims = []
                H = _listWrapOn(self._content, aW, self.canv, dims=dims)[1]
                last = dims[-1][1] if dims else 0
                at_top = getattr(getattr(self, '_frame', None), '_atTop', False)
                if H > aH and H - last + min(last, 40) > aH and not at_top:
                    return [self.FrameBreak()] + self._content[:]
                return self._content[:]

        doc.keepTogetherClass = _KeepHeading

        elements = []
        page_width = _usable_width(60)

        reports_list = [r for r in (reports_list or []) if isinstance(r, dict)]
        first_report = reports_list[0] if reports_list else {}

        # --- Build header drawing info for onPage ---
        hospital_name_combined = str(hospital_info.get('name') or 'HOSPITAL').strip() or 'HOSPITAL'
        _lab_provider = str(lab_config.get('provider_name') or '').strip()
        provider_name = _lab_provider or hospital_name_combined
        show_hospital_subline = bool(_lab_provider) and _lab_provider.upper() != hospital_name_combined.upper()
        provider_address_parts = []
        if lab_config.get('provider_address'):
            provider_address_parts.append(lab_config['provider_address'])
        if lab_config.get('provider_city'):
            provider_address_parts.append(lab_config['provider_city'])
        if lab_config.get('provider_state'):
            provider_address_parts.append(lab_config['provider_state'])
        if lab_config.get('provider_pincode'):
            provider_address_parts.append(f"- {lab_config['provider_pincode']}")
        provider_address = (
            ", ".join(str(p) for p in provider_address_parts) if provider_address_parts
            else str(hospital_info.get('address') or '')
        )
        provider_phone = lab_config.get('provider_phone') or hospital_info.get('phone', '')
        provider_email = lab_config.get('provider_email') or hospital_info.get('email', '')

        logo_path = str(lab_config.get('provider_logo') or '')
        uploads_base = _get_uploads_base()
        full_logo_path = ''
        has_logo = False
        if logo_path:
            relative = logo_path.lstrip('/')
            if relative.startswith('uploads/'):
                relative = relative[len('uploads/'):]
            full_logo_path = os.path.join(uploads_base, relative)
            has_logo = os.path.exists(full_logo_path)

        reg_parts = []
        if lab_config.get('registration_number'):
            reg_parts.append(f"Reg No: {lab_config['registration_number']}")
        if lab_config.get('nabl_number'):
            reg_parts.append(f"NABL: {lab_config['nabl_number']}")
        if lab_config.get('license_number'):
            reg_parts.append(f"Lic No: {lab_config['license_number']}")
        reg_line = "  |  ".join(reg_parts)

        contact_parts = []
        if provider_email:
            contact_parts.append(f"Email: {provider_email}")
        if provider_phone:
            contact_parts.append(f"Phone: {provider_phone}")
        contact_line = "  |  ".join(contact_parts)

        from reportlab.pdfbase.pdfmetrics import stringWidth as _sw
        from reportlab.lib.utils import simpleSplit as _simple_split

        def _fit_header_line(text, font, size, min_size, max_w, max_lines=2):
            """Shrink to fit one line, else wrap at min_size (ellipsis past max_lines)."""
            text = " ".join(str(text or "").split())
            if not text:
                return size, []
            s = float(size)
            while s > min_size and _sw(text, font, s) > max_w:
                s -= 0.5
            if _sw(text, font, s) <= max_w:
                return s, [text]
            s = float(min_size)
            lines = _simple_split(text, font, s, max_w) or [text]
            if len(lines) > max_lines:
                lines = lines[:max_lines]
                last = lines[-1]
                while last and _sw(last + "...", font, s) > max_w:
                    last = last[:-1]
                lines[-1] = last.rstrip() + "..."
            # simpleSplit keeps an unbreakable word whole; cut it to width.
            out = []
            for ln in lines:
                while len(ln) > 1 and _sw(ln, font, s) > max_w:
                    ln = ln[:-1]
                out.append(ln)
            return s, out

        def _draw_header(c, doc_obj):
            """Draw hospital header or blank space on every page."""
            c.saveState()
            pg_w, pg_h = getattr(doc_obj, 'pagesize', None) or A4
            left = float(getattr(doc_obj, 'leftMargin', 30) or 0)
            right = pg_w - float(getattr(doc_obj, 'rightMargin', 30) or 0)
            top_y = pg_h - PDF_TOP_MARGIN_PT  # flush with page top (no header pad)

            if include_header:
                # Draw logo if available
                logo_x, logo_size = left + 5, 55
                logo_drawn = False
                if has_logo:
                    try:
                        c.drawImage(full_logo_path, logo_x, top_y - logo_size, width=logo_size, height=logo_size, preserveAspectRatio=True, mask='auto')
                        logo_drawn = True
                    except Exception:
                        pass

                # Centred text stays on the page centre but clear of the logo.
                centre = pg_w / 2
                inner_left = (logo_x + logo_size + 6) if logo_drawn else (left + 5)
                half = max(min(centre - inner_left, right - 5 - centre), 40)
                max_w = 2 * half
                budget = header_height - 6  # keep the divider inside the reserved band

                # (text, font, size, min size, gap after line, colour, max lines)
                specs = [(provider_name.upper(), 'Helvetica-Bold', 14, 10, 13, None, 2)]
                if show_hospital_subline:
                    specs.append((hospital_name_combined, 'Helvetica', 9, 7, 12, None, 1))
                if provider_address:
                    specs.append((provider_address, 'Helvetica', 8, 6.5, 12, None, 2))
                if contact_line:
                    specs.append((contact_line, 'Helvetica', 7, 6, 12, None, 2))
                if reg_line:
                    specs.append((reg_line, 'Helvetica', 6, 5, 10, colors.grey, 2))

                y_offset = 15  # baseline of the first line
                last_bottom = 0
                for text, font_name, size, min_size, gap, color, max_lines in specs:
                    font = _canvas_font(font_name)
                    s, lines = _fit_header_line(text, font, size, min_size, max_w, max_lines)
                    if not lines:
                        continue
                    c.setFont(font, s)
                    if color is not None:
                        c.setFillColor(color)
                    for i, ln in enumerate(lines):
                        if y_offset + 3 > budget:
                            break
                        c.drawCentredString(centre, top_y - y_offset, ln)
                        last_bottom = y_offset
                        y_offset += (s + 2) if i < len(lines) - 1 else 0
                    if color is not None:
                        c.setFillColor(colors.black)
                    y_offset += gap * (s / size)

                # Divider line: under the text (and the logo), within budget
                line_off = last_bottom + 5
                if logo_drawn:
                    line_off = max(line_off, logo_size + 3)
                line_off = min(line_off, budget)
                line_y = top_y - line_off
                c.setStrokeColor(colors.black)
                c.setLineWidth(1)
                c.line(left, line_y, right, line_y)

            c.restoreState()

        # --- Styles ---
        report_title_style = _paragraph_style('CLabReportTitle', parent=self.styles['Normal'],
            fontSize=12, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        test_name_style = _paragraph_style('CLabTestName', parent=self.styles['Normal'],
            fontSize=11, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=2,
            keepWithNext=1)
        cell_label = _paragraph_style('CLabCellLabel', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica-Bold', textColor=colors.black)
        cell_value = _paragraph_style('CLabCellValue', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica', textColor=colors.black)
        cell_abnormal = _paragraph_style('CLabCellAbnormal', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica-Bold', textColor=colors.black)
        cell_ref_range = _paragraph_style('CLabCellRefRange', parent=cell_value,
            fontSize=7, leading=9, textColor=colors.black)
        normal_text = _paragraph_style('CLabNormalText', parent=self.styles['Normal'],
            fontSize=10, spaceAfter=6, fontName='Helvetica', textColor=colors.black)
        footer_style = _paragraph_style('CLabFooter', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica', textColor=colors.grey)
        section_label_style = _paragraph_style('CLabSectionLabel', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica-Bold', textColor=colors.black)

        def lv(label, value):
            return Paragraph(f"<b>{label}</b> :  {value}", cell_value)

        def _fmt_dt(val, fmt="%d/%m/%Y %I:%M %p"):
            return _fmt_system_dt(val, fmt=fmt)

        # ============================================================
        # REPORT TITLE (in flowable area, below header)
        # ============================================================
        elements.append(Paragraph("LABORATORY REPORT", report_title_style))
        elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        elements.append(_spacer(1, 6))

        if not reports_list:
            elements.append(Paragraph("No test reports available.", normal_text))
            elements.append(_spacer(1, 20))
            elements.append(Paragraph(f"Generated on {_generated_on()}", footer_style))
            _finalize(doc, elements, hospital_info, header_cb=_draw_header)
            buffer.seek(0)
            return buffer

        # ============================================================
        # PATIENT INFO (once, from first report)
        # ============================================================
        patient_name = first_report.get('patient_name', '')
        patient_gender = first_report.get('patient_gender', '')
        age_sex = _age_gender_str(first_report, gender=patient_gender)

        referral_label = first_report.get('referral_label', 'Referred By')
        referral_name = first_report.get('referral_name', 'Self')
        patient_phone = first_report.get('patient_phone', '')

        col_w = page_width / 2
        info_data = [
            [lv('Name', patient_name), lv('Booked Date', _fmt_dt(first_report.get('order_date'), fmt="%d/%m/%Y"))],
            [lv('Age / Gender', age_sex), lv('Collection Date', _fmt_dt(first_report.get('collection_date'), fmt="%d/%m/%Y"))],
            [lv('Phone', patient_phone), lv('Report Date', _fmt_dt(first_report.get('report_date')))],
            [lv(referral_label, referral_name), lv('Report Status', first_report.get('report_status', 'Final'))],
            [lv('MRN', first_report.get('mrn', '')), Paragraph('', cell_value)],
        ]

        info_style = [
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3), ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 8), ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('BOX', (0, 0), (-1, -1), 1, colors.black),
        ]
        _append_address_row(info_data, info_style, first_report, lv)
        info_table = Table(info_data, colWidths=[col_w, col_w])
        info_table.setStyle(_table_style(info_style))
        _append_patient_info_with_optional_barcode(
            elements,
            info_table,
            page_width,
            show_barcode=bool(show_patient_barcode),
            mrn=first_report.get("mrn") or "",
        )
        elements.append(_spacer(1, 10))
        _append_extra_lines(elements, page_width, _extra_lines("lab_report", _lab_extra_specs(first_report)), lv)

        # ============================================================
        # LOOP THROUGH EACH TEST — continuous flow
        # ============================================================
        # One column layout for every test: decide METHOD / NOTES across all
        # reports so the RESULT column doesn't jump between tables.
        all_results = [
            r for rep in reports_list for r in (rep.get('results') or []) if isinstance(r, dict)
        ]
        any_method = any(str(r.get('method') or '').strip() for r in all_results)
        any_notes = any(str(r.get('notes') or '').strip() for r in all_results)

        # Interpretation / reference text: wraps and splits across pages,
        # keeping line breaks and indentation.
        literal_style = _paragraph_style('CLabLiteral', parent=normal_text,
            fontName='Helvetica', fontSize=9, leading=12, spaceAfter=0)
        literal_heading = _paragraph_style('CLabLiteralHeading', parent=cell_label, keepWithNext=1)

        def _literal_markup(s):
            out = []
            for line in str(s).replace('\r\n', '\n').replace('\r', '\n').split('\n'):
                line = line.expandtabs(4)
                stripped = line.lstrip(' ')
                indent = len(line) - len(stripped)
                body = _escape_pdf_inline(stripped).replace('  ', ' &nbsp;')
                out.append('&nbsp;' * indent + body)
            return '<br/>'.join(out)

        def _kept_spacer(h):
            sp = _spacer(1, h)
            sp.keepWithNext = 1
            return sp

        for idx, report_data in enumerate(reports_list):
            test_name = str(report_data.get('test_name') or '')
            test_code = str(report_data.get('test_code') or '')
            test_display = _escape_pdf_inline(test_name.upper())
            if test_code:
                test_display = f"{test_display} ({_escape_pdf_inline(test_code)})"
            test_name_esc = _escape_pdf_inline(test_name)

            # Test name heading
            if idx > 0:
                elements.append(_spacer(1, 8))
            elements.append(Paragraph(test_display, test_name_style))
            elements.append(_kept_spacer(4))

            results_list_inner = [r for r in (report_data.get('results') or []) if isinstance(r, dict)]
            results_table = _build_lab_results_table(
                results_list_inner,
                page_width=page_width,
                cell_label=cell_label,
                cell_value=cell_value,
                cell_abnormal=cell_abnormal,
                cell_ref_range=cell_ref_range,
                section_label_style=section_label_style,
                force_method=any_method,
                force_notes=any_notes,
            )
            elements.append(results_table)

            interpretation = report_data.get('interpretation')
            if interpretation and str(interpretation).strip():
                elements.append(_spacer(1, 4))
                elements.append(Paragraph(f"<b>Interpretation ({test_name_esc}):</b>", literal_heading))
                elements.append(_kept_spacer(2))
                elements.append(Paragraph(_literal_markup(interpretation), literal_style))

            # Reference Information (per test, from LabTest.description)
            test_description = report_data.get('test_description')
            if test_description and str(test_description).strip():
                elements.append(_spacer(1, 4))
                elements.append(Paragraph(f"<b>Reference Information ({test_name_esc}):</b>", literal_heading))
                elements.append(_kept_spacer(2))
                elements.append(Paragraph(_literal_markup(test_description), literal_style))

        # ============================================================
        # SIGNATURES (once at the end)
        # ============================================================
        if include_footer:
            elements.append(_spacer(1, 30))
            uploads_base = _get_uploads_base()

            # Collect unique technician names from all reports
            tech_names = list(dict.fromkeys(r.get('technician_name', '') for r in reports_list if r.get('technician_name')))
            tech_text = ", ".join(tech_names) if tech_names else ""
            left_col = Paragraph(f"<b>Lab Technician:</b> {tech_text}", cell_value)

            pathologist_name = lab_config.get('pathologist_name', '')
            pathologist_qual = lab_config.get('pathologist_qualification', '')
            sig_image_path = lab_config.get('signature_image', '')

            right_col_parts = []
            if sig_image_path:
                relative = sig_image_path.lstrip('/')
                if relative.startswith('uploads/'):
                    relative = relative[len('uploads/'):]
                full_sig_path = os.path.join(uploads_base, relative)
                if os.path.exists(full_sig_path):
                    try:
                        sig_img = Image(full_sig_path, width=80, height=35)
                        sig_img.hAlign = 'LEFT'
                        right_col_parts.append(sig_img)
                    except Exception:
                        pass

            if pathologist_name:
                right_col_parts.append(Paragraph(f"<b>{pathologist_name}</b>", cell_value))
            if pathologist_qual:
                qual_style = _paragraph_style('CLabQual', parent=self.styles['Normal'],
                    fontSize=8, fontName='Helvetica', textColor=colors.grey)
                right_col_parts.append(Paragraph(pathologist_qual, qual_style))
            if not pathologist_name:
                right_col_parts.append(Paragraph("<b>Authorized Signatory</b>", cell_value))

            sig_table = Table([[left_col, right_col_parts]], colWidths=[page_width / 2, page_width / 2])
            sig_table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
            ]))
            elements.append(sig_table)

            elements.append(_spacer(1, 20))
            elements.append(Paragraph(f"Generated on {_generated_on()}", footer_style))

        _finalize(doc, elements, hospital_info, header_cb=_draw_header)
        buffer.seek(0)
        return buffer

    def generate_discharge_summary_pdf(
        self,
        discharge_data,
        hospital_info,
        include_header=True,
        letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0,
        watermark=None,
        template=None,
    ):
        """Generate PDF for discharge summary from a hospital layout template."""
        from app.services.discharge_summary_template_service import (
            build_default_template,
            standard_section_content,
            validate_template,
        )

        if template is None:
            template = build_default_template()
        else:
            try:
                template = validate_template(template)
            except ValueError:
                template = build_default_template()

        buffer = BytesIO()

        doc = _doc_template(
            buffer,
            pagesize=A4,
            rightMargin=30,
            leftMargin=30,
            topMargin=PDF_TOP_MARGIN_PT,
            bottomMargin=_bottom_margin(20, footer_gap_pt)
        )

        from reportlab.platypus.flowables import KeepTogether as _KT, _listWrapOn

        class _KeepHeading(_KT):
            """keepWithNext group that only needs the heading plus ~3 lines of
            what follows to fit; a long block then splits in place instead of
            jumping to the next page and leaving a gap."""
            def split(self, aW, aH):
                dims = []
                H = _listWrapOn(self._content, aW, self.canv, dims=dims)[1]
                last = dims[-1][1] if dims else 0
                at_top = getattr(getattr(self, '_frame', None), '_atTop', False)
                if H > aH and H - last + min(last, 40) > aH and not at_top:
                    return [self.FrameBreak()] + self._content[:]
                return self._content[:]

        doc.keepTogetherClass = _KeepHeading

        elements = []
        page_width = _usable_width(60)  # total usable width

        # --- Styles (black & white, consistent with bill PDF) ---
        title_style = _paragraph_style('DischTitle', parent=self.styles['Title'],
            fontSize=16, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=2)

        subtitle_style = _paragraph_style('DischSubtitle', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica',
            textColor=colors.black, spaceAfter=2)

        doc_title_style = _paragraph_style('DischDocTitle', parent=self.styles['Normal'],
            fontSize=13, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=4)

        section_heading = _paragraph_style('DischSection', parent=self.styles['Heading2'],
            fontSize=11, fontName='Helvetica-Bold', textColor=colors.black,
            spaceAfter=4, spaceBefore=8, keepWithNext=1)

        cell_value = _paragraph_style('DischCellValue', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica', textColor=colors.black, spaceAfter=2)

        footer_style = _paragraph_style('DischFooter', parent=self.styles['Normal'],
            fontSize=7, fontName='Helvetica-Oblique', textColor=colors.grey,
            alignment=1)

        def lv(label, value):
            return Paragraph(
                f"<b>{_escape_pdf_inline(label)}:</b> {_esc(value)}",
                cell_value,
            )

        def _block_markup(text):
            """Escaped text with line breaks and leading indentation kept."""
            lines = []
            for line in str(text).split('\n'):
                line = line.rstrip().expandtabs(4)
                body = line.lstrip(' ')
                lines.append('&nbsp;' * (len(line) - len(body)) + _escape_pdf_inline(body))
            return '<br/>'.join(lines)

        def _append_text_blocks(content):
            """Free text as one Paragraph per blank-line separated block, so
            long text wraps and splits across pages and paragraphs survive."""
            text = str(content).replace('\r\n', '\n').replace('\r', '\n').strip('\n')
            blocks = [b for b in re.split(r'\n[ \t]*\n', text) if b.strip()]
            for i, blk in enumerate(blocks):
                if i:
                    elements.append(_spacer(1, 3))
                elements.append(Paragraph(_block_markup(blk.strip('\n')), cell_value))

        def _append_section(title, content):
            if not content or not str(content).strip():
                return
            elements.append(Paragraph(_escape_pdf_inline(title), section_heading))
            _append_text_blocks(content)

        # ============================================================
        # HEADER: Hospital Name + Logo + Address
        # ============================================================
        if include_header:
            logo_path = hospital_info.get('logo_url', '')
            uploads_base = _get_uploads_base()
            has_logo = False
            full_logo_path = ''
            if logo_path:
                relative = logo_path.lstrip('/')
                if relative.startswith('uploads/'):
                    relative = relative[len('uploads/'):]
                full_logo_path = os.path.join(uploads_base, relative)
                has_logo = os.path.exists(full_logo_path)

            hospital_name = str(hospital_info.get('name') or 'HOSPITAL').upper()
            hospital_subname = hospital_info.get('hospital_subname', '')
            address = hospital_info.get('address', '')
            contact_parts = []
            if hospital_info.get('email'):
                contact_parts.append(f"Email: {hospital_info['email']}")
            if hospital_info.get('phone'):
                contact_parts.append(f"Phone: {hospital_info['phone']}")

            header_text_elems = [Paragraph(_escape_pdf_inline(hospital_name), title_style)]
            if hospital_subname:
                header_text_elems.append(Paragraph(_escape_pdf_inline(hospital_subname), subtitle_style))
            if address:
                header_text_elems.append(Paragraph(_escape_pdf_inline(address), subtitle_style))
            if contact_parts:
                header_text_elems.append(Paragraph(
                    _escape_pdf_inline("  |  ".join(contact_parts)), subtitle_style))

            if has_logo:
                try:
                    logo_img = Image(full_logo_path, width=60, height=60)
                    logo_img.hAlign = 'CENTER'
                    header_table = Table([[logo_img, header_text_elems]], colWidths=[75, page_width - 75])
                    header_table.setStyle(_table_style([
                        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                        ('LEFTPADDING', (0, 0), (-1, -1), 0),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                        ('TOPPADDING', (0, 0), (-1, -1), 0),
                        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
                    ]))
                    elements.append(header_table)
                except Exception:
                    for el in header_text_elems:
                        elements.append(el)
            else:
                for el in header_text_elems:
                    elements.append(el)

            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        discharge_kind = discharge_data.get("discharge_type") or ""
        doc_title = (template.get("document_title") or "DISCHARGE SUMMARY").strip() or "DISCHARGE SUMMARY"
        if discharge_kind == "against_advice":
            doc_title = "DISCHARGE AGAINST MEDICAL ADVICE"
        elif discharge_kind == "death":
            doc_title = "DEATH SUMMARY"
        elif discharge_kind == "transfer":
            doc_title = "TRANSFER SUMMARY"
        elements.append(_spacer(1, 4))
        elements.append(Paragraph(_escape_pdf_inline(doc_title), doc_title_style))
        if template.get("show_department_line", True):
            dept_name = (discharge_data.get('department_name') or '').strip()
            if dept_name:
                dept_style = _paragraph_style('DischDept', parent=subtitle_style,
                    fontSize=10, fontName='Helvetica-Bold', alignment=1, spaceAfter=2)
                elements.append(Paragraph(
                    f"DEPARTMENT OF {_escape_pdf_inline(dept_name.upper())}", dept_style))
        elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        elements.append(_spacer(1, 6))

        col_w = page_width / 2
        custom_fields = discharge_data.get("custom_fields") or {}
        if isinstance(custom_fields, str):
            try:
                custom_fields = json.loads(custom_fields) if custom_fields.strip() else {}
            except (json.JSONDecodeError, TypeError):
                custom_fields = {}
        if not isinstance(custom_fields, dict):
            custom_fields = {}

        rendered_standard = False

        for block in template.get("blocks") or []:
            btype = block.get("type")

            if btype == "patient_info":
                age_gender = _age_gender_str(
                    discharge_data, gender=discharge_data.get('gender', ''), age_key='age')
                bed_room = discharge_data.get('bed_label', '')
                if bed_room and discharge_data.get('room_number'):
                    bed_room = f"{bed_room} / {discharge_data.get('room_number', '')}"
                elif discharge_data.get('room_number'):
                    bed_room = discharge_data.get('room_number', '')

                payer_label = discharge_data.get('payer_label') or 'Cash / Self Pay'
                discharge_type_label = _discharge_type_label(discharge_data.get('discharge_type', ''))

                patient_info_data = [
                    [lv('Patient Name', discharge_data.get('patient_name', '')),
                     lv('UHID', discharge_data.get('mrn', ''))],
                    [lv('Age / Sex', age_gender),
                     lv('Phone No.', discharge_data.get('patient_phone', ''))],
                    [lv('Admission No.', discharge_data.get('admission_number', '')),
                     lv('Admission Date', _fmt_system_dt(
                         discharge_data.get('admission_date', ''),
                         fmt="%d-%b-%Y %H:%M",
                         empty="",
                     ))],
                    [lv('Bed / Room No.', bed_room),
                     lv('Ward Type', discharge_data.get('ward_type', ''))],
                    [lv('Discharge Date', _fmt_system_dt(
                         discharge_data.get('discharge_date', ''),
                         fmt="%d-%b-%Y %H:%M",
                         empty="—",
                     ) or '—'),
                     lv('Date of Surgery', _fmt_system_dt(
                         discharge_data.get('surgery_date', ''),
                         fmt="%d-%b-%Y",
                         empty="—",
                     ) or '—')],
                    [lv('Payer / Scheme', payer_label),
                     lv('Discharge Type', discharge_type_label)],
                ]
                info_style = [
                    ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                    ('TOPPADDING', (0, 0), (-1, -1), 3),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                    ('LEFTPADDING', (0, 0), (-1, -1), 8),
                    ('RIGHTPADDING', (0, 0), (-1, -1), 6),
                    ('BOX', (0, 0), (-1, -1), 1, colors.black),
                ]
                _append_address_row(patient_info_data, info_style, discharge_data, lv)
                _append_aadhaar_row(patient_info_data, info_style, discharge_data, lv)
                info_table = Table(patient_info_data, colWidths=[col_w, col_w])
                info_table.setStyle(_table_style(info_style))
                elements.append(info_table)
                elements.append(_spacer(1, 8))
                if (discharge_data.get("discharge_type") or "") == "against_advice":
                    _append_section(
                        "Discharge Against Medical Advice",
                        "The patient is leaving the hospital against medical advice.",
                    )
                    _append_section(
                        "Medical advice given",
                        discharge_data.get("dama_medical_advice"),
                    )
                    _append_section(
                        "Risks of leaving explained",
                        discharge_data.get("dama_risks_explained"),
                    )
                    acknowledgements = []
                    if discharge_data.get("dama_advice_acknowledged"):
                        acknowledgements.append(
                            "Medical advice was given, and the risks of leaving against advice were explained."
                        )
                    if discharge_data.get("dama_absolves_acknowledged"):
                        acknowledgements.append(
                            "Patient / guardian absolves the hospital and treating doctors of consequences of leaving against medical advice."
                        )
                    _append_section("Acknowledgements", "\n".join(acknowledgements))
                elif (discharge_data.get("discharge_type") or "") == "death":
                    _append_section(
                        "Death during admission",
                        "The patient died during this admission.",
                    )
                    _append_section(
                        "Date and time of death",
                        discharge_data.get("time_of_death"),
                    )
                    _append_section(
                        "Cause of death",
                        discharge_data.get("cause_of_death"),
                    )
                elif (discharge_data.get("discharge_type") or "") == "transfer":
                    destination = (discharge_data.get("transfer_facility") or "").strip()
                    contact = (discharge_data.get("transfer_contact") or "").strip()
                    if contact:
                        destination = (
                            f"{destination}\nReferred to: {contact}" if destination
                            else f"Referred to: {contact}"
                        )
                    _append_section(
                        "Transfer",
                        "The patient is being transferred for further care.",
                    )
                    _append_section("Transferred to", destination)
                    _append_section(
                        "Reason for transfer",
                        discharge_data.get("transfer_reason"),
                    )

            elif btype == "consultants":
                raw_consultants = discharge_data.get('consultants') or []
                if isinstance(raw_consultants, (str, dict)):
                    raw_consultants = [raw_consultants]
                consultants = []
                for c in raw_consultants:
                    if isinstance(c, dict):
                        consultants.append(c)
                    elif c is not None and str(c).strip():
                        consultants.append({'display_line': str(c).strip(), 'name': str(c).strip()})
                if not consultants and discharge_data.get('doctor_name'):
                    consultants = [{
                        'display_line': discharge_data.get('doctor_name', ''),
                        'name': discharge_data.get('doctor_name', ''),
                    }]
                if consultants:
                    label = block.get("label") or "Chief Consultant(s)"
                    elements.append(Paragraph(_escape_pdf_inline(label), section_heading))
                    for c in consultants:
                        line = c.get('display_line') or c.get('name', '')
                        if line:
                            elements.append(Paragraph(_escape_pdf_inline(line), cell_value))
                    if discharge_data.get('secondary_doctor_name') and not any(
                        str(discharge_data.get('secondary_doctor_name')) in str(c.get('name') or '')
                        for c in consultants
                    ):
                        sdept = discharge_data.get('secondary_doctor_department', '')
                        sec = discharge_data.get('secondary_doctor_name', '')
                        if sdept:
                            sec = f"{sec} ({sdept})"
                        elements.append(Paragraph(_escape_pdf_inline(sec), cell_value))
                    elements.append(_spacer(1, 6))

            elif btype == "standard_section":
                content = standard_section_content(discharge_data, block.get("field_key") or "")
                if content and str(content).strip():
                    rendered_standard = True
                _append_section(block.get("label") or block.get("field_key") or "", content)

            elif btype == "custom_field":
                field_key = block.get("field_key") or ""
                content = custom_fields.get(field_key) or ""
                _append_section(block.get("label") or field_key, content)

            elif btype == "static_text":
                label = (block.get("label") or "").strip()
                content = block.get("content") or ""
                if label:
                    elements.append(Paragraph(_escape_pdf_inline(label), section_heading))
                if str(content).strip():
                    _append_text_blocks(content)

            elif btype == "medications_table":
                med_label = block.get("label") or "Take-Home Medications"
                take_home = discharge_data.get("take_home_medications") or []
                if isinstance(take_home, str):
                    try:
                        take_home = json.loads(take_home) if take_home.strip() else []
                    except (json.JSONDecodeError, TypeError):
                        take_home = [ln for ln in take_home.splitlines() if ln.strip()]
                if isinstance(take_home, dict):
                    take_home = [take_home]
                if not isinstance(take_home, (list, tuple)):
                    take_home = []
                take_home = [
                    m for m in take_home
                    if isinstance(m, dict) or (m is not None and str(m).strip())
                ]
                if take_home:
                    elements.append(Paragraph(_escape_pdf_inline(med_label), section_heading))
                    med_cell = _paragraph_style('DischMedCell', parent=self.styles['Normal'],
                        fontSize=8, leading=10, fontName='Helvetica', textColor=colors.black)
                    med_head = _paragraph_style('DischMedHead', parent=med_cell,
                        fontName='Helvetica-Bold')

                    def _mc(text):
                        text = str(text if text is not None else '')
                        if len(text) > 600:
                            text = text[:600].rstrip() + '…'
                        return Paragraph(_esc(text, empty=''), med_cell)

                    header = [Paragraph(h, med_head) for h in
                              ('S.No', 'Description', 'Dose', 'Route', 'Timings', 'Duration')]
                    rows = [header]
                    for i, m in enumerate(take_home, start=1):
                        if isinstance(m, dict):
                            rows.append([
                                _mc(i),
                                _mc(m.get('medicine_name') or m.get('name') or ''),
                                _mc(m.get('dosage') or '—'),
                                _mc(_med_route_display(m)),
                                _mc(_med_timings_display(m)),
                                _mc(m.get('duration') or '—'),
                            ])
                        else:
                            rows.append([_mc(i), _mc(str(m).strip()), _mc('—'),
                                         _mc('—'), _mc('—'), _mc('—')])
                    base_w = [28, 175, 65, 55, 145, 67]
                    med_widths = [page_width * w / sum(base_w) for w in base_w]
                    med_table = Table(rows, colWidths=med_widths, repeatRows=1)
                    med_table.setStyle(_table_style([
                        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                        ('FONTSIZE', (0, 0), (-1, -1), 8),
                        ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
                        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                        ('LEFTPADDING', (0, 0), (-1, -1), 3),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 3),
                        ('TOPPADDING', (0, 0), (-1, -1), 3),
                        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                        ('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey),
                    ]))
                    elements.append(med_table)
                    elements.append(_spacer(1, 4))
                else:
                    medications = discharge_data.get("medications", "")
                    if medications:
                        elements.append(Paragraph("Medications Prescribed", section_heading))
                        med_lines = [
                            m.strip()
                            for m in str(medications).replace(';', '\n').split('\n')
                            if m.strip()
                        ]
                        if len(med_lines) > 1:
                            for med in med_lines:
                                bullet = med if med.startswith(('•', '-', '*')) else f"• {med}"
                                elements.append(Paragraph(_escape_pdf_inline(bullet), cell_value))
                        else:
                            elements.append(Paragraph(_escape_pdf_inline(medications), cell_value))

            elif btype == "follow_up":
                follow_up = discharge_data.get("follow_up", "")
                follow_up_date = discharge_data.get("follow_up_date", "")
                emergency = discharge_data.get("emergency_instructions", "")
                diet = discharge_data.get("diet_instructions", "")
                activity = discharge_data.get("activity_restrictions", "")
                if follow_up or follow_up_date or emergency or diet or activity:
                    elements.append(Paragraph(
                        _escape_pdf_inline(block.get("label") or "Review / Follow-up"),
                        section_heading))
                    if follow_up:
                        _append_text_blocks(follow_up)
                    if follow_up_date:
                        elements.append(Paragraph(
                            f"<b>Follow-up Date:</b> {_escape_pdf_inline(_fmt_bill_date(follow_up_date, empty='') or follow_up_date)}",
                            cell_value))
                    if emergency:
                        elements.append(Paragraph(
                            f"<b>Emergency — seek care if:</b> {_esc(emergency)}",
                            cell_value))
                    if diet:
                        elements.append(Paragraph(
                            f"<b>Diet:</b> {_esc(diet)}", cell_value))
                    if activity:
                        elements.append(Paragraph(
                            f"<b>Activity Restrictions:</b> {_esc(activity)}",
                            cell_value))

            elif btype == "condition_on_discharge":
                if (discharge_data.get("discharge_type") or "") == "death":
                    continue
                elements.append(_spacer(1, 16))
                condition_discharge = discharge_data.get("condition_on_discharge", "")
                if condition_discharge:
                    elements.append(Paragraph(
                        f"<b>Condition on Discharge:</b> {_esc(condition_discharge)}",
                        cell_value))
                    elements.append(_spacer(1, 12))

            elif btype == "signatures":
                doctor_name = (
                    discharge_data.get("consultant_name") or discharge_data.get("doctor_name", "")
                )
                sig_label_style = _paragraph_style(
                    'SigLabel', parent=self.styles['Normal'],
                    fontSize=8, fontName='Helvetica', textColor=colors.grey, alignment=1)
                sig_line_style = _paragraph_style(
                    'SigLine', parent=self.styles['Normal'], fontSize=9, alignment=1)
                sig_name_style = _paragraph_style(
                    'SigName', parent=self.styles['Normal'],
                    fontSize=9, fontName='Helvetica-Bold', alignment=1)
                sig_data = [
                    [Paragraph('_' * 28, sig_line_style), Paragraph('_' * 28, sig_line_style)],
                    [Paragraph("Resident", sig_label_style), Paragraph("Consultant", sig_label_style)],
                    [Paragraph('', cell_value),
                     Paragraph(
                         f"<b>{_escape_pdf_inline(doctor_name)}</b>" if doctor_name else '',
                         sig_name_style)],
                ]
                sig_table = Table(sig_data, colWidths=[page_width / 2, page_width / 2])
                sig_table.setStyle(_table_style([
                    ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
                    ('TOPPADDING', (0, 0), (-1, -1), 2),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
                ]))
                elements.append(sig_table)
                elements.append(_spacer(1, 14))

            elif btype == "acknowledgement":
                ack_style = _paragraph_style('AckText', parent=cell_value, fontSize=8, leading=10)
                elements.append(Paragraph(
                    "I acknowledge that I have been explained in my understandable language about the "
                    "post-discharge care instructions, the medications, the diet to be taken at home "
                    "and when to obtain urgent care (if needed).",
                    ack_style,
                ))
                ack_rows = [
                    [lv('Name', '_' * 40), lv('Signature', '_' * 40)],
                    [lv('If by attendant, relationship', '_' * 40), ''],
                ]
                ack_table = Table(ack_rows, colWidths=[col_w, col_w])
                ack_table.setStyle(_table_style([
                    ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                    ('LEFTPADDING', (0, 0), (-1, -1), 0),
                ]))
                elements.append(ack_table)
                elements.append(_spacer(1, 10))
                elements.append(Paragraph("Discharge Summary Explained by", section_heading))
                explained_rows = [
                    [lv('Clinical Pharmacist', '_' * 35), lv('DMO / Incharge Sister', '_' * 35)],
                ]
                explained_table = Table(explained_rows, colWidths=[col_w, col_w])
                explained_table.setStyle(_table_style([
                    ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                    ('LEFTPADDING', (0, 0), (-1, -1), 0),
                ]))
                elements.append(explained_table)

        # Legacy free-text fallback when no structured section content was rendered
        if not rendered_standard and not any(
            (custom_fields.get(b.get("field_key")) or "")
            for b in (template.get("blocks") or [])
            if b.get("type") == "custom_field"
        ):
            for title, key in (
                ("Diagnosis", "diagnosis"),
                ("Treatment Given", "treatment"),
                ("Discharge Summary", "discharge_summary"),
            ):
                _append_section(title, discharge_data.get(key, ""))

        elements.append(_spacer(1, 20))
        elements.append(Paragraph(
            f"Generated on {_generated_on()}",
            footer_style
        ))

        patient_hdr = f"{discharge_data.get('patient_name', '')} / {discharge_data.get('admission_number', '')}".strip(' /')
        def _page_cb(canvas_obj, doc):
            _discharge_running_header(canvas_obj, doc, patient_hdr)

        _finalize(doc, elements, hospital_info, header_cb=_page_cb, watermark=watermark)
        buffer.seek(0)
        return buffer

    def generate_admission_detail_pdf(self, payload, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Detailed Admission Summary — auto-aggregated clinical dossier for a stay."""
        buffer = BytesIO()
        doc = _doc_template(
            buffer,
            pagesize=A4,
            rightMargin=30,
            leftMargin=30,
            topMargin=PDF_TOP_MARGIN_PT,
            bottomMargin=_bottom_margin(20, footer_gap_pt),
        )
        elements = []
        page_width = _usable_width(60)
        meta = payload.get("admission_meta") or {}

        from reportlab.platypus.flowables import KeepTogether as _KT, _listWrapOn

        class _KeepHeading(_KT):
            """keepWithNext group that only needs the heading plus ~3 lines of
            what follows to fit; a long block then splits in place instead of
            jumping to the next page and leaving a gap."""
            def split(self, aW, aH):
                dims = []
                H = _listWrapOn(self._content, aW, self.canv, dims=dims)[1]
                last = dims[-1][1] if dims else 0
                at_top = getattr(getattr(self, '_frame', None), '_atTop', False)
                if H > aH and H - last + min(last, 40) > aH and not at_top:
                    return [self.FrameBreak()] + self._content[:]
                return self._content[:]

        doc.keepTogetherClass = _KeepHeading

        title_style = _paragraph_style('AdmDetTitle', parent=self.styles['Title'],
            fontSize=16, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=2)
        subtitle_style = _paragraph_style('AdmDetSubtitle', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica',
            textColor=colors.black, spaceAfter=2)
        doc_title_style = _paragraph_style('AdmDetDocTitle', parent=self.styles['Normal'],
            fontSize=13, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=4)
        section_heading = _paragraph_style('AdmDetSection', parent=self.styles['Heading2'],
            fontSize=11, fontName='Helvetica-Bold', textColor=colors.black,
            spaceAfter=4, spaceBefore=8, keepWithNext=1)
        cell_value = _paragraph_style('AdmDetCell', parent=self.styles['Normal'],
            fontSize=8, fontName='Helvetica', textColor=colors.black, spaceAfter=1, leading=10)
        cell_bold = _paragraph_style('AdmDetCellBold', parent=cell_value, fontName='Helvetica-Bold')
        sub_heading = _paragraph_style('AdmDetSubHeading', parent=cell_bold, keepWithNext=1)
        tcell = _paragraph_style('AdmDetTCell', parent=self.styles['Normal'],
            fontSize=7, leading=8.5, fontName='Helvetica', textColor=colors.black)
        thead = _paragraph_style('AdmDetTHead', parent=tcell, fontName='Helvetica-Bold')
        footer_style = _paragraph_style('AdmDetFooter', parent=self.styles['Normal'],
            fontSize=7, fontName='Helvetica-Oblique', textColor=colors.grey, alignment=1)

        from reportlab.pdfbase.pdfmetrics import stringWidth as _sw

        # A single table row cannot split across pages; cap free text so one
        # cell can never be taller than a page.
        MAX_CELL_CHARS = 1200

        def lv(label, value):
            return Paragraph(f"<b>{label}:</b> {_esc(value)}", cell_value)

        def _str(v):
            if v is None or v == "":
                return "—"
            text = str(v)
            if len(text) > MAX_CELL_CHARS:
                text = text[:MAX_CELL_CHARS].rstrip() + "… [truncated]"
            return text

        _date_w = _sw("00/00/0000 00:00", tcell.fontName, tcell.fontSize) + 3 + 3 + 1.5

        def _fit_widths(base, date_cols=()):
            """Scale authored widths to the page; date columns get room for
            'dd/mm/yyyy hh:mm' on one line, taken from the other columns."""
            total = float(sum(base)) or 1.0
            widths = [page_width * b / total for b in base]
            extra = 0.0
            for i in date_cols:
                if widths[i] < _date_w:
                    extra += _date_w - widths[i]
                    widths[i] = _date_w
            if extra:
                others = [i for i in range(len(widths)) if i not in date_cols]
                pool = sum(widths[i] for i in others) or 1.0
                for i in others:
                    widths[i] -= extra * widths[i] / pool
            return widths

        def _add_table(headers, rows, col_widths=None, date_cols=()):
            if not rows:
                return
            n = len(headers)
            col_widths = _fit_widths(col_widths or [1] * n, date_cols)
            # Rows can't split across pages: keep any one cell to ~30 lines.
            caps = [
                max(80, int((w - 6) / (tcell.fontSize * 0.5)) * 30) for w in col_widths
            ]

            def _cell(c, cap):
                if isinstance(c, _RLParagraph):
                    return c
                text = str(c if c is not None else '')
                if len(text) > cap:
                    text = text[:cap].rstrip() + "… [truncated]"
                return Paragraph(_esc(text), tcell)

            data = [[Paragraph(_esc(h), thead) for h in headers]]
            for row in rows:
                data.append([_cell(c, caps[i]) for i, c in enumerate(row)])
            tbl = Table(data, colWidths=col_widths, repeatRows=1)
            tbl.setStyle(_table_style([
                ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('FONTSIZE', (0, 0), (-1, -1), 7),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('LEFTPADDING', (0, 0), (-1, -1), 3),
                ('RIGHTPADDING', (0, 0), (-1, -1), 3),
                ('TOPPADDING', (0, 0), (-1, -1), 2),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
                ('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey),
            ]))
            elements.append(tbl)
            elements.append(_spacer(1, 4))

        if include_header:
            logo_path = hospital_info.get('logo_url', '')
            uploads_base = _get_uploads_base()
            has_logo = False
            full_logo_path = ''
            if logo_path:
                relative = logo_path.lstrip('/')
                if relative.startswith('uploads/'):
                    relative = relative[len('uploads/'):]
                full_logo_path = os.path.join(uploads_base, relative)
                has_logo = os.path.exists(full_logo_path)

            hospital_name = str(hospital_info.get('name') or 'HOSPITAL').upper()
            header_text_elems = [Paragraph(_esc(hospital_name), title_style)]
            if hospital_info.get('hospital_subname'):
                header_text_elems.append(Paragraph(_esc(hospital_info['hospital_subname']), subtitle_style))
            if hospital_info.get('address'):
                header_text_elems.append(Paragraph(_esc(hospital_info['address']), subtitle_style))
            contact_parts = []
            if hospital_info.get('email'):
                contact_parts.append(f"Email: {hospital_info['email']}")
            if hospital_info.get('phone'):
                contact_parts.append(f"Phone: {hospital_info['phone']}")
            if contact_parts:
                header_text_elems.append(Paragraph(_esc("  |  ".join(contact_parts)), subtitle_style))

            if has_logo:
                try:
                    logo_img = Image(full_logo_path, width=60, height=60)
                    logo_img.hAlign = 'CENTER'
                    header_table = Table([[logo_img, header_text_elems]], colWidths=[75, page_width - 75])
                    header_table.setStyle(_table_style([
                        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                        ('LEFTPADDING', (0, 0), (-1, -1), 0),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                    ]))
                    elements.append(header_table)
                except Exception:
                    for el in header_text_elems:
                        elements.append(el)
            else:
                for el in header_text_elems:
                    elements.append(el)
            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 4))
        elements.append(Paragraph("DETAILED ADMISSION SUMMARY", doc_title_style))
        elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        elements.append(_spacer(1, 6))

        age_gender = _age_gender_str(meta, gender=meta.get('gender', ''), age_key='age')
        col_w = page_width / 2
        patient_info_data = [
            [lv('Patient', meta.get('patient_name', '')),
             lv('MRN', meta.get('mrn', ''))],
            [lv('Age / Gender', age_gender),
             lv('Doctor', meta.get('doctor_name', ''))],
            [lv('Admission No', meta.get('admission_number', '')),
             lv('Stay', f"{meta.get('stay_days', 0)} days")],
            [lv('Admitted', _fmt_system_dt(meta.get('admission_date', ''), fmt="%d/%m/%Y %H:%M", empty="")),
             lv('Discharged', _fmt_system_dt(meta.get('discharge_date', ''), fmt="%d/%m/%Y %H:%M", empty="") or '— (in progress)')],
            [lv('Room / Bed', f"{meta.get('room_number', '')} / {meta.get('bed_label', '')}"),
             lv('Status', meta.get('status', ''))],
        ]
        info_style = [
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 8),
            ('BOX', (0, 0), (-1, -1), 1, colors.black),
        ]
        _append_address_row(patient_info_data, info_style, meta, lv)
        _append_aadhaar_row(patient_info_data, info_style, meta, lv)
        info_table = Table(patient_info_data, colWidths=[col_w, col_w])
        info_table.setStyle(_table_style(info_style))
        elements.append(info_table)
        elements.append(_spacer(1, 8))

        visits = payload.get('visits') or []
        if visits:
            elements.append(Paragraph("Doctor Visits &amp; Rounds", section_heading))
            for v in visits:
                visit_type = str(v.get('visit_type') or '').replace('_', ' ')
                elements.append(Paragraph(
                    f"<b>{_esc(v.get('visit_datetime'))}</b> — {_esc(v.get('visitor_name'))}"
                    + (f" ({_esc(visit_type)})" if visit_type.strip() else ""),
                    sub_heading,
                ))
                if v.get('plan_for_today'):
                    elements.append(Paragraph(f"Plan: {_esc(v['plan_for_today'])}", cell_value))
                if v.get('notes'):
                    elements.append(Paragraph(_esc(v['notes']), cell_value))
                elements.append(_spacer(1, 3))

        vitals = payload.get('vitals') or []
        if vitals:
            elements.append(Paragraph("Vitals Record", section_heading))
            v_headers = ['Date/Time', 'BP', 'HR', 'RR', 'Temp °F', 'SpO2', 'Glucose', 'Pain', 'GCS', 'Flags']
            v_rows = []
            for v in vitals:
                v_rows.append([
                    _str(v.get('recorded_at')),
                    _str(v.get('bp')),
                    _str(v.get('heart_rate')),
                    _str(v.get('respiratory_rate')),
                    _str(stored_c_to_f(v.get('temperature_c'))),
                    _str(v.get('spo2')),
                    _str(v.get('blood_glucose')),
                    _str(v.get('pain_score')),
                    _str(v.get('gcs_score')),
                    _str(v.get('abnormal_flags') or ('Abnormal' if v.get('is_abnormal') else '')),
                ])
            _add_table(v_headers, v_rows, [62, 38, 28, 28, 32, 28, 38, 28, 28, 50], date_cols=(0,))

        meds = payload.get('inpatient_medications') or []
        if meds:
            elements.append(Paragraph("Medications Prescribed (Inpatient)", section_heading))
            m_headers = ['Date', 'Medicine', 'Dosage', 'Frequency', 'Route', 'Duration', 'PRN', 'Prescriber']
            m_rows = []
            for m in meds:
                m_rows.append([
                    _str(m.get('prescription_date')),
                    _str(m.get('medicine_name')),
                    _str(m.get('dosage')),
                    _str(m.get('frequency')),
                    _str(m.get('route')),
                    _str(m.get('duration')),
                    'Yes' if m.get('is_prn') else 'No',
                    _str(m.get('prescriber')),
                ])
            _add_table(m_headers, m_rows, [52, 85, 45, 55, 35, 45, 25, 70], date_cols=(0,))

        if payload.get('mar_included', True):
            mar = payload.get('mar') or []
            if mar:
                elements.append(Paragraph("Medication Administration Record", section_heading))
                mar_headers = ['Scheduled', 'Medicine', 'Dosage', 'Status', 'Given At', 'Dose', 'Route', 'By', 'Notes']
                mar_rows = []
                for m in mar:
                    note_parts = [m.get('reason_if_not_given', ''), m.get('notes', '')]
                    note_txt = '; '.join(p for p in note_parts if p)
                    mar_rows.append([
                        _str(m.get('scheduled_time')),
                        _str(m.get('medicine_name')),
                        _str(m.get('dosage')),
                        _str(m.get('status')),
                        _str(m.get('administered_at')),
                        _str(m.get('dose_given')),
                        _str(m.get('route')),
                        _str(m.get('administered_by_name')),
                        _str(note_txt),
                    ])
                _add_table(mar_headers, mar_rows, [48, 72, 40, 38, 48, 32, 32, 52, 60], date_cols=(0, 4))
        else:
            elements.append(Paragraph("Medication Administration Record", section_heading))
            elements.append(Paragraph(
                "MAR not included — insufficient permission to view medication administration records.",
                cell_value,
            ))

        ot_list = payload.get('ot_procedures') or []
        anc_list = payload.get('ancillary_procedures') or []
        if ot_list or anc_list:
            elements.append(Paragraph("Procedures &amp; Surgery", section_heading))
            if ot_list:
                ot_headers = ['Date', 'Procedure', 'Surgeon', 'Room', 'Status', 'Notes']
                ot_rows = []
                for p in ot_list:
                    notes = ' '.join(x for x in [p.get('pre_op_notes', ''), p.get('post_op_notes', '')] if x)
                    ot_rows.append([
                        _str(p.get('scheduled_date')),
                        _str(p.get('procedure_name')),
                        _str(p.get('surgeon_name')),
                        _str(p.get('ot_room')),
                        _str(p.get('status')),
                        _str(notes),
                    ])
                _add_table(ot_headers, ot_rows, [48, 90, 65, 35, 45, 90], date_cols=(0,))
            if anc_list:
                elements.append(Paragraph("Ancillary Services", sub_heading))
                a_headers = ['Date', 'Service', 'Category', 'Qty', 'Performed By', 'Notes']
                a_rows = []
                for p in anc_list:
                    a_rows.append([
                        _str(p.get('charged_at')),
                        _str(p.get('procedure_name')),
                        _str(p.get('category')),
                        _str(p.get('quantity')),
                        _str(p.get('performed_by_name')),
                        _str(p.get('notes')),
                    ])
                _add_table(a_headers, a_rows, [48, 90, 55, 28, 65, 90], date_cols=(0,))

        investigations = payload.get('investigations') or []
        if investigations:
            elements.append(Paragraph("Investigations", section_heading))
            for inv in investigations:
                elements.append(Paragraph(
                    f"<b>{_esc(inv.get('test_name'))}</b> — {_esc(inv.get('order_number'))} "
                    f"({_esc(inv.get('status'))}) · Ordered {_esc(inv.get('order_date'))}",
                    sub_heading,
                ))
                results = inv.get('results') or []
                if results:
                    r_headers = ['Parameter', 'Value', 'Unit', 'Flag']
                    r_rows = []
                    for r in results:
                        r_rows.append([
                            _str(r.get('parameter_name')),
                            _str(r.get('value')),
                            _str(r.get('unit')),
                            'Abnormal' if r.get('is_abnormal') else '',
                        ])
                    _add_table(r_headers, r_rows, [150, 110, 60, 50])
                else:
                    elements.append(Paragraph("No verified results on file.", cell_value))
                elements.append(_spacer(1, 4))

        notes = payload.get('nursing_notes') or []
        if notes:
            elements.append(Paragraph("Nursing Notes", section_heading))
            for n in notes:
                elements.append(Paragraph(
                    f"<b>{_esc(n.get('created_at'))}</b> — {_esc(n.get('nurse_name'))} "
                    f"({_esc(n.get('shift'))} / {_esc(n.get('note_type'))})",
                    sub_heading,
                ))
                if n.get('content') and str(n['content']).strip():
                    elements.append(Paragraph(_esc(str(n['content']).strip('\r\n')), cell_value))
                elements.append(_spacer(1, 3))

        elements.append(_spacer(1, 16))
        elements.append(Paragraph(
            f"Generated on {_generated_on()}",
            footer_style,
        ))
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_deposit_receipt_pdf(self, deposit_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Advance deposit / refund receipt — mirrors the OPD bill layout
        (logo+hospital header, bordered patient/receipt info box, single-line
        item table, payment summary, amount-in-words, prepared-by footer)."""
        buffer = BytesIO()
        doc = _doc_template(
            buffer, pagesize=A4,
            rightMargin=30, leftMargin=30, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(20, footer_gap_pt),
        )
        elements = []
        page_width = _usable_width(60)

        title_style = _paragraph_style('DRTitle', parent=self.styles['Title'],
            fontSize=16, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=2)
        subtitle_style = _paragraph_style('DRSubtitle', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica',
            textColor=colors.black, spaceAfter=2)
        receipt_title_style = _paragraph_style('DRReceiptTitle', parent=self.styles['Normal'],
            fontSize=12, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=4)
        cell_label = _paragraph_style('DRCellLabel', parent=self.styles['Normal'],
            fontSize=8, fontName='Helvetica-Bold', textColor=colors.black)
        cell_value = _paragraph_style('DRCellValue', parent=self.styles['Normal'],
            fontSize=8, fontName='Helvetica', textColor=colors.black)
        cell_value_sm = _paragraph_style('DRCellValueSm', parent=self.styles['Normal'],
            fontSize=7, fontName='Helvetica', textColor=colors.black)
        cell_value_right = _paragraph_style('DRCellValueRight', parent=cell_value_sm, alignment=2)

        def lv(label, value):
            return Paragraph(f"<b>{label}</b> :  {value}", cell_value)

        def lv_sm(label, value):
            return Paragraph(f"<b>{label}</b> :  {value}", cell_value_sm)

        is_refund = str(deposit_data.get('deposit_type') or '').lower() == 'refund'
        amount = _num(deposit_data.get('amount'))
        receipt_no = deposit_data.get('deposit_number') or ''
        receipt_date = _fmt_bill_date(deposit_data.get('received_at'), empty="") or _fmt_bill_date(system_now())

        # ============================================================
        # HEADER — identical to generate_bill_pdf
        # ============================================================
        if include_header:
            logo_path = hospital_info.get('logo_url', '')
            uploads_base = _get_uploads_base()
            has_logo = False
            full_logo_path = ''
            if logo_path:
                relative = logo_path.lstrip('/')
                if relative.startswith('uploads/'):
                    relative = relative[len('uploads/'):]
                full_logo_path = os.path.join(uploads_base, relative)
                has_logo = os.path.isfile(full_logo_path)

            hospital_name = _esc(str(hospital_info.get('name') or 'HOSPITAL').upper(), newlines=False)
            hospital_subname = _esc(hospital_info.get('hospital_subname'))
            address = _esc(hospital_info.get('address'))
            contact_parts = []
            if hospital_info.get('email'):
                contact_parts.append(f"Email: {_esc(hospital_info['email'])}")
            if hospital_info.get('phone'):
                contact_parts.append(f"Phone: {_esc(hospital_info['phone'])}")

            header_text_elems = [Paragraph(hospital_name, title_style)]
            if hospital_subname:
                header_text_elems.append(Paragraph(hospital_subname, subtitle_style))
            if address:
                header_text_elems.append(Paragraph(address, subtitle_style))
            if contact_parts:
                header_text_elems.append(Paragraph("  |  ".join(contact_parts), subtitle_style))

            if has_logo:
                try:
                    logo_img = Image(full_logo_path, width=60, height=60)
                    header_table = Table([[logo_img, header_text_elems]], colWidths=[75, page_width - 75])
                    header_table.setStyle(_table_style([
                        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                        ('ALIGN', (0, 0), (0, 0), 'CENTER'),
                        ('LEFTPADDING', (0, 0), (-1, -1), 0),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                        ('TOPPADDING', (0, 0), (-1, -1), 0),
                        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
                    ]))
                    elements.append(header_table)
                except Exception:
                    for el in header_text_elems:
                        elements.append(el)
            else:
                for el in header_text_elems:
                    elements.append(el)

            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 4))
        elements.append(Paragraph(
            "REFUND RECEIPT" if is_refund else "ADVANCE DEPOSIT RECEIPT",
            receipt_title_style,
        ))
        elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        elements.append(_spacer(1, 6))

        # ============================================================
        # PATIENT + RECEIPT INFO — bordered box, two-column
        # ============================================================
        deposit_type_label = str(deposit_data.get('deposit_type') or '').title() or '-'
        pay_method = str(deposit_data.get('payment_method') or '').title() or 'Cash'
        col_w = page_width / 2
        info_data = [
            [lv('Name', deposit_data.get('patient_name', '')),
             lv('Receipt No', receipt_no)],
            [lv('Phone', deposit_data.get('patient_phone', '')),
             lv('Date', receipt_date)],
            [lv('MRN', deposit_data.get('mrn', '')),
             lv('Address', _patient_address_line(deposit_data))],
            [lv('Admission No', deposit_data.get('admission_number', '')),
             lv('Pay Mode', pay_method)],
            [lv('Type', deposit_type_label),
             lv('Reference', deposit_data.get('reference_number') or '-')],
        ]
        info_style = [
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 8),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('BOX', (0, 0), (-1, -1), 1, colors.black),
        ]
        _append_aadhaar_row(info_data, info_style, deposit_data, lv)
        info_table = Table(info_data, colWidths=[col_w, col_w])
        info_table.setStyle(_table_style(info_style))
        elements.append(info_table)
        elements.append(_spacer(1, 6))

        # ============================================================
        # ITEMS — single row describing the deposit
        # ============================================================
        sno_w = 0.4 * inch
        code_w = 1.0 * inch
        rate_w = 1.0 * inch
        desc_w = page_width - sno_w - code_w - rate_w

        item_description = (
            "Refund of advance deposit" if is_refund
            else f"Advance deposit — {deposit_type_label} ({pay_method})"
        )
        items_data = [
            [Paragraph('<b>Sno</b>', cell_label),
             Paragraph('<b>Description</b>', cell_label),
             Paragraph('<b>Code</b>', cell_label),
             Paragraph('<b>Amount</b>', cell_label)],
            [Paragraph('1', cell_value),
             Paragraph(item_description, cell_value),
             Paragraph(receipt_no, cell_value),
             Paragraph(f"{abs(amount):.2f}", cell_value)],
        ]
        items_table = Table(items_data, colWidths=[sno_w, desc_w, code_w, rate_w])
        items_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('LINEBELOW', (0, 0), (-1, 0), 1, colors.black),
        ]))
        elements.append(items_table)
        elements.append(_spacer(1, 6))

        # ============================================================
        # PAYMENT SUMMARY — right aligned, mirrors bill layout
        # ============================================================
        paid_label = 'Refunded Amt' if is_refund else 'Received Amt'
        summary_label_w = page_width - code_w - rate_w
        payment_data = [
            [lv_sm('Paymode', pay_method),
             Paragraph('<b>Total Amt</b>', cell_value_sm),
             Paragraph(f"{abs(amount):.2f}", cell_value_right)],
            [Paragraph('', cell_value_sm),
             Paragraph(f"<b>{paid_label}</b>", cell_value_sm),
             Paragraph(f"{abs(amount):.2f}", cell_value_right)],
            [Paragraph('', cell_value_sm),
             Paragraph('<b>Balance</b>', cell_value_sm),
             Paragraph("0.00", cell_value_right)],
        ]
        payment_table = Table(payment_data, colWidths=[summary_label_w, code_w, rate_w])
        payment_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ]))
        elements.append(payment_table)
        elements.append(_spacer(1, 4))

        # Amount in words — refund copies already say "Refunded", so use abs.
        words_text = _amount_in_words(abs(amount))
        words_data = [[lv('In words', words_text)]]
        words_table = Table(words_data, colWidths=[page_width])
        words_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ]))
        elements.append(words_table)
        elements.append(_spacer(1, 8))

        # Notes (optional)
        _dr_notes = _esc(str(deposit_data.get('notes') or '')[:2000])
        if _dr_notes:
            elements.append(Paragraph(f"<b>Notes:</b> {_dr_notes}", cell_value))
            elements.append(_spacer(1, 8))

        # ============================================================
        # FOOTER — prepared by / printed by (matches bill PDF)
        # ============================================================
        received_by_name = deposit_data.get('received_by_name', '-') or '-'
        footer_data = [[
            lv('Prepared by', received_by_name),
            lv('Printed by', received_by_name),
        ]]
        footer_table = Table(footer_data, colWidths=[page_width / 2, page_width / 2])
        footer_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ]))
        elements.append(footer_table)
        elements.append(_spacer(1, 4))
        elements.append(Paragraph(
            f"Generated on {_generated_on()}",
            _paragraph_style('DRFootMeta', parent=self.styles['Normal'],
                fontSize=7, fontName='Helvetica-Oblique', alignment=1, textColor=colors.grey),
        ))

        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_refund_receipt_pdf(self, refund_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Refund receipt for a reversed bill payment (Payment row with negative amount)."""
        buffer = BytesIO()
        doc = _doc_template(
            buffer, pagesize=A4,
            rightMargin=40, leftMargin=40, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(30, footer_gap_pt),
        )
        elements = []
        page_width = _usable_width(80)

        title_style = _paragraph_style('Title', parent=self.styles['Title'],
            fontSize=15, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        sub_style = _paragraph_style('Sub', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica', textColor=colors.black, spaceAfter=2)
        receipt_title_style = _paragraph_style('RT', parent=self.styles['Normal'],
            fontSize=12, alignment=1, fontName='Helvetica-Bold', textColor=colors.red, spaceAfter=6)
        label_style = _paragraph_style('Label', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica-Bold', textColor=colors.black)
        value_style = _paragraph_style('Value', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica', textColor=colors.black)
        amount_style = _paragraph_style('Amount', parent=self.styles['Normal'],
            fontSize=14, fontName='Helvetica-Bold', alignment=1, textColor=colors.red, spaceAfter=4)
        footer_style = _paragraph_style('Footer', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica', textColor=colors.black)

        if include_header:
            elements.append(Paragraph(hospital_info.get('name', 'HOSPITAL').upper(), title_style))
            if hospital_info.get('address'):
                elements.append(Paragraph(hospital_info['address'], sub_style))
            contact = []
            if hospital_info.get('phone'): contact.append(f"Phone: {hospital_info['phone']}")
            if hospital_info.get('email'): contact.append(f"Email: {hospital_info['email']}")
            if contact:
                elements.append(Paragraph("  |  ".join(contact), sub_style))
            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 8))
        elements.append(Paragraph("REFUND RECEIPT", receipt_title_style))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 10))

        _orig_amt = refund_data.get('original_amount')
        _orig_amt_text = (
            f"Rs. {_money(_orig_amt)}"
            if _orig_amt not in (None, '') and _num(_orig_amt) != 0 else '-'
        )
        rows = [
            [Paragraph("Refund No:", label_style), Paragraph(_esc(refund_data.get('refund_number')), value_style),
             Paragraph("Date:", label_style), Paragraph(_fmt_bill_date(refund_data.get('refund_date'), empty=""), value_style)],
            [Paragraph("Patient:", label_style), Paragraph(_esc(refund_data.get('patient_name')), value_style),
             Paragraph("Phone:", label_style), Paragraph(_esc(refund_data.get('patient_phone')), value_style)],
            [Paragraph("Bill No:", label_style), Paragraph(_esc(refund_data.get('bill_number')), value_style),
             Paragraph("Method:", label_style), Paragraph(_esc(str(refund_data.get('payment_method') or '').title()), value_style)],
            [Paragraph("Original Payment:", label_style), Paragraph(_esc(refund_data.get('original_payment_number'), empty='-'), value_style),
             Paragraph("Original Amt:", label_style), Paragraph(_orig_amt_text, value_style)],
        ]
        _refund_style = [('VALIGN', (0, 0), (-1, -1), 'TOP'), ('BOTTOMPADDING', (0, 0), (-1, -1), 6)]
        _refund_aadhaar = _aadhaar_display(refund_data)
        if _refund_aadhaar:
            _row_idx = len(rows)
            rows.append([Paragraph("Aadhaar:", label_style), Paragraph(_refund_aadhaar, value_style), '', ''])
            _refund_style.append(('SPAN', (1, _row_idx), (3, _row_idx)))
        _refund_addr = _patient_address_line(refund_data)
        if _refund_addr:
            _row_idx = len(rows)
            rows.append([Paragraph("Address:", label_style), Paragraph(_refund_addr, value_style), '', ''])
            _refund_style.append(('SPAN', (1, _row_idx), (3, _row_idx)))
        meta_table = Table(rows, colWidths=[page_width * 0.20, page_width * 0.30, page_width * 0.18, page_width * 0.32])
        meta_table.setStyle(_table_style(_refund_style))
        elements.append(meta_table)
        elements.append(_spacer(1, 14))

        elements.append(Paragraph("AMOUNT REFUNDED", label_style))
        elements.append(_spacer(1, 4))
        elements.append(Paragraph(f"Rs. {_money(abs(_num(refund_data.get('amount'))))}", amount_style))
        elements.append(_spacer(1, 10))

        _rf_reason = _esc(str(refund_data.get('reason') or '')[:2000])
        if _rf_reason:
            elements.append(Paragraph("<b>Reason:</b>", label_style))
            elements.append(Paragraph(_rf_reason, value_style))
            elements.append(_spacer(1, 10))

        sig_table = Table(
            [[Paragraph("____________________<br/>Refunded By", value_style),
              Paragraph("____________________<br/>Patient / Attendant", value_style)]],
            colWidths=[page_width / 2, page_width / 2],
        )
        sig_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('ALIGN', (0, 0), (0, 0), 'LEFT'),
            ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
            ('TOPPADDING', (0, 0), (-1, -1), 30),
        ]))
        elements.append(sig_table)
        elements.append(_spacer(1, 16))
        elements.append(Paragraph(
            f"Generated on {_generated_on()}",
            footer_style,
        ))

        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_credit_note_pdf(self, cn_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Credit note PDF — reduces patient liability against a parent bill."""
        buffer = BytesIO()
        doc = _doc_template(
            buffer, pagesize=A4,
            rightMargin=40, leftMargin=40, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(30, footer_gap_pt),
        )
        elements = []
        page_width = _usable_width(80)

        title_style = _paragraph_style('Title', parent=self.styles['Title'],
            fontSize=15, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        sub_style = _paragraph_style('Sub', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica', textColor=colors.black, spaceAfter=2)
        cn_title_style = _paragraph_style('CT', parent=self.styles['Normal'],
            fontSize=13, alignment=1, fontName='Helvetica-Bold', textColor=colors.HexColor('#b91c1c'), spaceAfter=6)
        label_style = _paragraph_style('Label', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica-Bold', textColor=colors.black)
        value_style = _paragraph_style('Value', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica', textColor=colors.black)
        amount_style = _paragraph_style('Amount', parent=self.styles['Normal'],
            fontSize=14, fontName='Helvetica-Bold', alignment=1, textColor=colors.HexColor('#b91c1c'), spaceAfter=4)
        footer_style = _paragraph_style('Footer', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica', textColor=colors.black)

        if include_header:
            elements.append(Paragraph(hospital_info.get('name', 'HOSPITAL').upper(), title_style))
            if hospital_info.get('address'):
                elements.append(Paragraph(hospital_info['address'], sub_style))
            contact = []
            if hospital_info.get('phone'): contact.append(f"Phone: {hospital_info['phone']}")
            if hospital_info.get('email'): contact.append(f"Email: {hospital_info['email']}")
            if contact:
                elements.append(Paragraph("  |  ".join(contact), sub_style))
            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 8))
        elements.append(Paragraph("CREDIT NOTE", cn_title_style))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 10))

        rows = [
            [Paragraph("Credit Note No:", label_style), Paragraph(str(cn_data.get('credit_note_number', '')), value_style),
             Paragraph("Date:", label_style), Paragraph(_fmt_bill_date(cn_data.get('credit_note_date'), empty=""), value_style)],
            [Paragraph("Patient:", label_style), Paragraph(str(cn_data.get('patient_name', '')), value_style),
             Paragraph("Phone:", label_style), Paragraph(str(cn_data.get('patient_phone', '')), value_style)],
            [Paragraph("Original Bill:", label_style), Paragraph(_esc(cn_data.get('parent_bill_number')), value_style),
             Paragraph("Bill Total:", label_style), Paragraph(f"Rs. {_money(cn_data.get('parent_bill_total'))}", value_style)],
        ]
        _cn_style = [('VALIGN', (0, 0), (-1, -1), 'TOP'), ('BOTTOMPADDING', (0, 0), (-1, -1), 6)]
        _cn_addr = _patient_address_line(cn_data)
        if _cn_addr:
            _row_idx = len(rows)
            rows.append([Paragraph("Address:", label_style), Paragraph(_cn_addr, value_style), '', ''])
            _cn_style.append(('SPAN', (1, _row_idx), (3, _row_idx)))
        meta = Table(rows, colWidths=[page_width * 0.20, page_width * 0.30, page_width * 0.18, page_width * 0.32])
        meta.setStyle(_table_style(_cn_style))
        elements.append(meta)
        elements.append(_spacer(1, 10))

        # Line items
        items = cn_data.get('items') or []
        if items:
            head = [Paragraph("<b>Item</b>", value_style), Paragraph("<b>Qty</b>", value_style),
                    Paragraph("<b>Unit (Rs.)</b>", value_style), Paragraph("<b>Total (Rs.)</b>", value_style)]
            body = [head]
            for it in items:
                body.append([
                    Paragraph(_esc(it.get('name')), value_style),
                    Paragraph(_esc(it.get('qty')), value_style),
                    Paragraph(_money(it.get('unit_price')), value_style),
                    Paragraph(_money(it.get('total')), value_style),
                ])
            t = Table(body, colWidths=[page_width * 0.55, page_width * 0.10, page_width * 0.17, page_width * 0.18],
                      repeatRows=1)
            t.setStyle(_table_style([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#fee2e2')),
                ('GRID', (0, 0), (-1, -1), 0.4, colors.grey),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
            ]))
            elements.append(t)
            elements.append(_spacer(1, 12))

        elements.append(Paragraph("TOTAL CREDITED", label_style))
        elements.append(_spacer(1, 4))
        elements.append(Paragraph(f"Rs. {_money(cn_data.get('amount'))}", amount_style))
        elements.append(_spacer(1, 10))

        _cn_reason = _esc(str(cn_data.get('reason') or '')[:2000])
        if _cn_reason:
            elements.append(Paragraph("<b>Reason:</b>", label_style))
            elements.append(Paragraph(_cn_reason, value_style))
            elements.append(_spacer(1, 10))

        sig = Table(
            [[Paragraph("____________________<br/>Issued By", value_style),
              Paragraph("____________________<br/>Patient / Attendant", value_style)]],
            colWidths=[page_width / 2, page_width / 2],
        )
        sig.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('ALIGN', (0, 0), (0, 0), 'LEFT'),
            ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
            ('TOPPADDING', (0, 0), (-1, -1), 30),
        ]))
        elements.append(sig)
        elements.append(_spacer(1, 16))
        elements.append(Paragraph(
            f"Generated on {_generated_on()}",
            footer_style,
        ))

        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def _form_letterhead(self, elements, hospital_info, include_header, letterhead_gap_pt, page_width,
                         title_style, sub_style, doc_number=''):
        """Hospital letterhead for consents and certificates, or the gap for
        pre-printed stationery."""
        if include_header:
            # Header: hospital logo (left) + name/subname/address/contact (centre)
            # + doc number (right) — mirrors the OPD/bill header layout.
            logo_path = hospital_info.get('logo_url', '')
            uploads_base = _get_uploads_base()
            has_logo = False
            full_logo_path = ''
            if logo_path:
                relative = logo_path.lstrip('/')
                if relative.startswith('uploads/'):
                    relative = relative[len('uploads/'):]
                full_logo_path = os.path.join(uploads_base, relative)
                has_logo = os.path.exists(full_logo_path)

            centre_elems = [Paragraph(hospital_info.get('name', 'HOSPITAL').upper(), title_style)]
            if hospital_info.get('hospital_subname'):
                centre_elems.append(Paragraph(hospital_info['hospital_subname'], sub_style))
            if hospital_info.get('address'):
                centre_elems.append(Paragraph(hospital_info['address'], sub_style))
            contact_parts = []
            if hospital_info.get('email'):
                contact_parts.append(f"Email: {hospital_info['email']}")
            if hospital_info.get('phone'):
                contact_parts.append(f"Phone: {hospital_info['phone']}")
            if contact_parts:
                centre_elems.append(Paragraph("  |  ".join(contact_parts), sub_style))

            doc_num_para = Paragraph(
                f'<b>Doc No:</b><br/>{_esc(doc_number)}' if doc_number else '',
                _paragraph_style('DocNum', parent=self.styles['Normal'],
                    fontSize=9, fontName='Helvetica-Bold', alignment=2, textColor=colors.black)
            )

            # Equal side columns keep the hospital name centred on the page
            # whether or not there is a logo (left) or doc number (right).
            logo_img = None
            if has_logo:
                try:
                    logo_img = Image(full_logo_path, width=60, height=60)
                    logo_img.hAlign = 'CENTER'
                except Exception:
                    logo_img = None
            side_w = 90
            if logo_img is not None or doc_number:
                header_table = Table(
                    [[logo_img if logo_img is not None else '', centre_elems, doc_num_para]],
                    colWidths=[side_w, page_width - 2 * side_w, side_w],
                )
            else:
                header_table = Table([[centre_elems]], colWidths=[page_width])
            header_table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('LEFTPADDING', (0, 0), (-1, -1), 0),
                ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                ('TOPPADDING', (0, 0), (-1, -1), 0),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
            ]))
            elements.append(header_table)
            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))
            if doc_number:
                elements.append(Paragraph(
                    f'<b>Doc No: {_esc(doc_number)}</b>',
                    _paragraph_style('DocNumNoH', parent=self.styles['Normal'],
                        fontSize=9, fontName='Helvetica-Bold', alignment=2, textColor=colors.black)
                ))

    def generate_certificate_pdf(self, cert_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0, watermark=None):
        """Front-desk certificate, consent or assessment form. Wording and
        layout come from services/certificate_catalog.py."""
        from app.utils.certificate_pdf import body_flowables, certificate_title, info_rows

        page_width = _usable_width(80)
        title_style = _paragraph_style('CertHospital', parent=self.styles['Title'],
            fontSize=14, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        sub_style = _paragraph_style('CertSub', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica', textColor=colors.black, spaceAfter=2)
        name_style = _paragraph_style('CertTitle', parent=self.styles['Normal'],
            fontSize=13, leading=16, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        info_style = _paragraph_style('CertInfo', parent=self.styles['Normal'],
            fontSize=9.5, leading=12, fontName='Helvetica', textColor=colors.black)
        title = certificate_title(cert_data)
        patient = (cert_data.get('patient') or {}).get('name') or ''
        running = "  |  ".join(x for x in (title, cert_data.get('number'), patient) if x)

        def build(pages):
            buffer = BytesIO()
            doc = _doc_template(buffer, pagesize=A4, rightMargin=40, leftMargin=40,
                                topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(36, footer_gap_pt),
                                title=title, author=str(hospital_info.get('name') or ''))
            elements = []
            self._form_letterhead(elements, hospital_info, include_header, letterhead_gap_pt, page_width,
                                  title_style, sub_style)
            elements.append(_spacer(1, 6))
            elements.append(Paragraph(_esc(title), name_style))
            elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
            info = Table(
                [[Paragraph(f"<b>{label}:</b> {_esc(value)}", info_style) for label, value in row]
                 for row in info_rows(cert_data)],
                colWidths=[page_width / 2] * 2,
            )
            info.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('LEFTPADDING', (0, 0), (-1, -1), 0), ('RIGHTPADDING', (0, 0), (-1, -1), 8),
                ('TOPPADDING', (0, 0), (-1, -1), 2), ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
            ]))
            elements += [_spacer(1, 3), info, _spacer(1, 3),
                         _hr_flowable(width="100%", thickness=0.5, color=colors.black), _spacer(1, 10)]
            elements += body_flowables(self, cert_data, page_width)

            def page_footer(canvas_obj, doc_obj):
                """Ties loose pages of a long form to their patient."""
                y = doc_obj.bottomMargin - 14
                canvas_obj.setFont(_canvas_font('Helvetica'), 8)
                canvas_obj.setFillColor(colors.black)
                canvas_obj.drawString(doc_obj.leftMargin, y, running[:95])
                canvas_obj.drawRightString(doc_obj.pagesize[0] - doc_obj.rightMargin, y,
                                           f"Page {canvas_obj.getPageNumber()} of {pages}")

            _finalize(doc, elements, hospital_info, header_cb=page_footer if pages > 1 else None, watermark=watermark)
            return buffer, doc.page

        buffer, pages = build(1)
        if pages > 1:
            buffer, _ = build(pages)
        buffer.seek(0)
        return buffer

    def generate_consent_pdf(self, consent_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Signed consent form PDF."""
        buffer = BytesIO()
        doc = _doc_template(buffer, pagesize=A4, rightMargin=40, leftMargin=40, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(30, footer_gap_pt))
        elements = []
        page_width = _usable_width(80)

        title_style = _paragraph_style('Title', parent=self.styles['Title'],
            fontSize=14, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        sub_style = _paragraph_style('Sub', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica', textColor=colors.black, spaceAfter=2)
        heading = _paragraph_style('Heading', parent=self.styles['Normal'],
            fontSize=11, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        body = _paragraph_style('Body', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica', textColor=colors.black, spaceAfter=4)
        label_small = _paragraph_style('Label', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica-Bold', textColor=colors.black)
        footer_style = _paragraph_style('Footer', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica', textColor=colors.black)

        doc_number = consent_data.get('doc_number') or ''

        self._form_letterhead(
            elements, hospital_info, include_header, letterhead_gap_pt, page_width,
            title_style, sub_style, doc_number,
        )

        elements.append(_spacer(1, 8))
        ctype = _esc(str(consent_data.get('consent_type') or '').replace('_', ' ').upper(), newlines=False)
        elements.append(Paragraph(f"{ctype} CONSENT FORM".strip(), _paragraph_style('CT', parent=self.styles['Normal'],
            fontSize=13, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=6)))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 8))

        # Patient/admission meta — always shown for all consent types
        mrn = consent_data.get('mrn') or ''
        admission_number = _esc(consent_data.get('admission_number'))
        # In wizard preview mode the admission row doesn't exist yet, but the
        # form is being filled today — fall back to today's date so the
        # printed form has a meaningful "Date" on it.
        admission_date = _fmt_bill_date(consent_data.get('admission_date'), empty="") or _fmt_bill_date(system_now())
        date_label = "Admitted on:" if admission_number else "Date:"
        meta_rows = [
            [Paragraph("Patient:", label_small), Paragraph(_esc(consent_data.get('patient_name')), body),
             Paragraph("MRN:", label_small), Paragraph(_esc(mrn), body)],
            [Paragraph("Admission #:", label_small), Paragraph(admission_number or '—', body),
             Paragraph("Doctor:", label_small), Paragraph(_esc(consent_data.get('doctor_name')), body)],
            [Paragraph(date_label, label_small), Paragraph(admission_date, body),
             Paragraph("Room:", label_small), Paragraph(_esc(consent_data.get('room_name')), body)],
            [Paragraph("Age / Gender:", label_small),
             Paragraph(" / ".join(x for x in (_esc(consent_data.get('age')), _esc(consent_data.get('gender'))) if x) or '—', body),
             Paragraph("Phone:", label_small), Paragraph(_esc(consent_data.get('primary_phone')), body)],
        ]
        _consent_aadhaar = _aadhaar_display(consent_data)
        if _consent_aadhaar:
            meta_rows.append([
                Paragraph("Aadhaar:", label_small), Paragraph(_consent_aadhaar, body),
                Paragraph("", label_small), Paragraph("", body),
            ])
        if consent_data.get('emergency_contact_name'):
            meta_rows.append([
                Paragraph("Emergency Contact:", label_small),
                Paragraph(
                    f"{_esc(consent_data['emergency_contact_name'])}"
                    f"{' (' + _esc(consent_data['emergency_contact_relation']) + ')' if consent_data.get('emergency_contact_relation') else ''}"
                    f"{' — ' + _esc(consent_data['emergency_contact_phone']) if consent_data.get('emergency_contact_phone') else ''}",
                    body
                ),
                Paragraph("", label_small), Paragraph("", body),
            ])
        if consent_data.get('procedure_name'):
            meta_rows.append([Paragraph("Procedure:", label_small), Paragraph(_esc(str(consent_data['procedure_name'])[:2000]), body),
                              Paragraph("Language:", label_small), Paragraph(_esc(str(consent_data.get('language') or 'english').title()), body)])
        _consent_style = [
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]
        _consent_addr = _patient_address_line(consent_data)
        if _consent_addr:
            _row_idx = len(meta_rows)
            meta_rows.append([Paragraph("Address:", label_small), Paragraph(_consent_addr, body), '', ''])
            _consent_style.append(('SPAN', (1, _row_idx), (3, _row_idx)))
        meta_table = Table(meta_rows, colWidths=[page_width * 0.15, page_width * 0.35, page_width * 0.15, page_width * 0.35])
        meta_table.setStyle(_table_style(_consent_style))
        elements.append(meta_table)
        elements.append(_spacer(1, 10))

        # Template content
        content = str(consent_data.get('template_content') or 'No template content.')
        elements.append(Paragraph("CONSENT STATEMENT", heading))
        for para in content.split("\n"):
            if para.strip():
                elements.append(Paragraph(_esc(para.strip()[:2000]), body))
        elements.append(_spacer(1, 6))

        _risks = _esc(str(consent_data.get('risks_explained') or '')[:2000])
        if _risks:
            elements.append(Paragraph("RISKS EXPLAINED", heading))
            elements.append(Paragraph(_risks, body))
            elements.append(_spacer(1, 6))

        # Signatures — heading, "signed by" line and the signature table stay
        # on one page.
        from reportlab.platypus import KeepTogether
        signed_by = str(consent_data.get('signed_by') or 'patient')
        sig_label = "Patient" if signed_by == "patient" else f"{_esc(signed_by.replace('_', ' ').title())} on behalf of patient"
        _typed_sig = _esc(consent_data.get('patient_signature')) if consent_data.get('patient_signature_type') == 'typed' else '[drawn signature on file]'
        sig_lines = [[
            Paragraph(f"<b>{sig_label} Signature:</b><br/><br/>{_typed_sig}<br/><br/>____________________", body),
            Paragraph(f"<b>Witness:</b><br/><br/>{_esc(consent_data.get('witness_name'), empty='—')}<br/><br/>____________________", body),
        ]]
        sig_block = [Paragraph("SIGNATURES", heading)]
        if signed_by != "patient":
            sig_block.append(Paragraph(
                f"<b>Signed by:</b> {_esc(signed_by.replace('_', ' ').title())}"
                + (f" — {_esc(consent_data.get('guardian_name'))}" if consent_data.get('guardian_name') else "")
                + (f" ({_esc(consent_data.get('guardian_relationship'))})" if consent_data.get('guardian_relationship') else ""),
                body))
        sig_table = Table(sig_lines, colWidths=[page_width / 2, page_width / 2])
        sig_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING', (0, 0), (-1, -1), 10),
        ]))
        sig_block.append(sig_table)
        sig_block.append(_spacer(1, 6))
        sig_block.append(Paragraph(f"Signed at: {_fmt_system_dt(consent_data.get('signed_at', ''), fmt='%d/%m/%Y', empty='')}", body))
        elements.append(KeepTogether(sig_block))

        if consent_data.get('withdrawn_at'):
            elements.append(_spacer(1, 10))
            elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
            elements.append(Paragraph("<b>CONSENT WITHDRAWN</b>", heading))
            elements.append(Paragraph(f"Withdrawn at: {_esc(consent_data['withdrawn_at'])}", body))
            elements.append(Paragraph(f"Reason: {_esc(str(consent_data.get('withdrawal_reason') or '')[:2000])}", body))

        elements.append(_spacer(1, 18))
        elements.append(Paragraph(f"Generated on {_generated_on('%d/%m/%Y')}", footer_style))
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_art_consent_form_pdf(
        self, form, hospital_info, include_header=True,
        letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0,
    ):
        """Unsigned ART consent, prefilled for a wet-ink signature."""
        buffer = BytesIO()
        doc = _doc_template(
            buffer, pagesize=A4, rightMargin=40, leftMargin=40,
            topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(30, footer_gap_pt),
        )
        elements = []
        page_width = _usable_width(80)

        def esc(value):
            # Table cells cannot split across pages: cap very long values.
            return _esc(None if value is None else str(value)[:2000], empty="—")

        title_style = _paragraph_style(
            'ArtConsentTitle', parent=self.styles['Normal'],
            fontSize=13, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4,
        )
        body = _paragraph_style(
            'ArtConsentBody', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica', textColor=colors.black, spaceAfter=6, leading=13,
        )
        label = _paragraph_style(
            'ArtConsentLabel', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica-Bold', textColor=colors.black, leading=12,
        )
        value = _paragraph_style(
            'ArtConsentValue', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica', textColor=colors.black, leading=12,
        )
        note = _paragraph_style(
            'ArtConsentNote', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica-Oblique', textColor=colors.black, spaceAfter=8,
        )

        if include_header:
            centre = [Paragraph(esc(hospital_info.get('name') or 'Clinic'), title_style)]
            if hospital_info.get('address'):
                centre.append(Paragraph(esc(hospital_info['address']), note))
            contact = "  |  ".join(
                part for part in (
                    f"Phone: {hospital_info['phone']}" if hospital_info.get('phone') else "",
                    f"Email: {hospital_info['email']}" if hospital_info.get('email') else "",
                ) if part
            )
            if contact:
                centre.append(Paragraph(esc(contact), note))
            elements.append(Table([[centre]], colWidths=[page_width]))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 8))
        elements.append(Paragraph(esc(form.get("title")), title_style))
        elements.append(Paragraph(
            "Filled in for signature. This is not a signed record until the signed paper is filed.",
            note,
        ))

        rows = []
        for field_label, field_value in form.get("fields") or []:
            rows.append([Paragraph(esc(field_label), label), Paragraph(esc(field_value), value)])
        if rows:
            table = Table(rows, colWidths=[140, page_width - 140])
            table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('LEFTPADDING', (0, 0), (-1, -1), 2),
                ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                ('TOPPADDING', (0, 0), (-1, -1), 2),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
                ('LINEBELOW', (0, 0), (-1, -2), 0.25, colors.lightgrey),
            ]))
            elements.append(table)
            elements.append(_spacer(1, 10))

        for paragraph in form.get("paragraphs") or []:
            elements.append(Paragraph(esc(paragraph), body))

        if form.get("choices"):
            elements.append(Paragraph("Mark one instruction:", label))
            elements.append(_spacer(1, 4))
            for choice in form["choices"]:
                elements.append(Paragraph(f"[ &nbsp;&nbsp; ] &nbsp; {esc(choice)}", body))

        elements.append(_spacer(1, 8))
        elements.append(Paragraph("Signatures are written by hand. Do not treat a printed name as a signature.", note))
        signer_cells = []
        for signer in form.get("signers") or []:
            signer_cells.append(Paragraph(
                f"<b>{esc(signer.get('role'))}</b><br/>{esc(signer.get('name'))}<br/><br/>Signature ________________<br/><br/>Date ________________",
                value,
            ))
        if len(signer_cells) % 2:
            signer_cells.append(Paragraph("", value))
        pair_rows = [signer_cells[i:i + 2] for i in range(0, len(signer_cells), 2)]
        sig = Table(pair_rows, colWidths=[page_width / 2, page_width / 2])
        sig.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING', (0, 0), (-1, -1), 8),
            ('RIGHTPADDING', (0, 0), (-1, -1), 8),
        ]))
        elements.append(sig)
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_admission_case_sheet_pdf(
        self, payload, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0,
    ):
        """Clinical case sheet printed at admission (Complaints & History)."""
        buffer = BytesIO()
        doc = _doc_template(buffer, pagesize=A4, rightMargin=40, leftMargin=40, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(30, footer_gap_pt))
        elements = []
        page_width = _usable_width(80)

        title_style = _paragraph_style(
            'CSTitle', parent=self.styles['Title'],
            fontSize=14, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4,
        )
        sub_style = _paragraph_style(
            'CSSub', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica', textColor=colors.black, spaceAfter=2,
        )
        heading = _paragraph_style(
            'CSHeading', parent=self.styles['Normal'],
            fontSize=11, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4, spaceBefore=8,
        )
        body = _paragraph_style(
            'CSBody', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica', textColor=colors.black, spaceAfter=4, leading=13,
        )
        label_small = _paragraph_style(
            'CSLabel', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica-Bold', textColor=colors.black,
        )
        footer_style = _paragraph_style(
            'CSFooter', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica', textColor=colors.black,
        )

        if include_header:
            logo_path = hospital_info.get('logo_url', '')
            uploads_base = _get_uploads_base()
            has_logo = False
            full_logo_path = ''
            if logo_path:
                relative = logo_path.lstrip('/')
                if relative.startswith('uploads/'):
                    relative = relative[len('uploads/'):]
                full_logo_path = os.path.join(uploads_base, relative)
                has_logo = os.path.exists(full_logo_path)

            centre_elems = [Paragraph(hospital_info.get('name', 'HOSPITAL').upper(), title_style)]
            if hospital_info.get('hospital_subname'):
                centre_elems.append(Paragraph(hospital_info['hospital_subname'], sub_style))
            if hospital_info.get('address'):
                centre_elems.append(Paragraph(hospital_info['address'], sub_style))
            contact_parts = []
            if hospital_info.get('email'):
                contact_parts.append(f"Email: {hospital_info['email']}")
            if hospital_info.get('phone'):
                contact_parts.append(f"Phone: {hospital_info['phone']}")
            if contact_parts:
                centre_elems.append(Paragraph("  |  ".join(contact_parts), sub_style))

            if has_logo:
                try:
                    logo_img = Image(full_logo_path, width=60, height=60)
                    logo_img.hAlign = 'LEFT'
                    header_table = Table([[logo_img, centre_elems]], colWidths=[70, page_width - 70])
                except Exception:
                    header_table = Table([[centre_elems]], colWidths=[page_width])
            else:
                header_table = Table([[centre_elems]], colWidths=[page_width])
            header_table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('LEFTPADDING', (0, 0), (-1, -1), 0),
                ('RIGHTPADDING', (0, 0), (-1, -1), 0),
            ]))
            elements.append(header_table)
            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 8))
        elements.append(Paragraph(
            "CASE SHEET",
            _paragraph_style(
                'CSMain', parent=self.styles['Normal'],
                fontSize=13, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=6,
            ),
        ))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 8))

        meta_rows = [
            [
                Paragraph("Patient:", label_small),
                Paragraph(_esc(payload.get('patient_name'), empty='—'), body),
                Paragraph("MRN:", label_small),
                Paragraph(_esc(payload.get('mrn'), empty='—'), body),
            ],
            [
                Paragraph("Admission #:", label_small),
                Paragraph(_esc(payload.get('admission_number'), empty='—'), body),
                Paragraph("Doctor:", label_small),
                Paragraph(_esc(payload.get('doctor_name'), empty='—'), body),
            ],
            [
                Paragraph("Admitted on:", label_small),
                Paragraph(_fmt_bill_date(payload.get('admission_date'), empty="") or '—', body),
                Paragraph("Ward / Bed:", label_small),
                Paragraph(_esc(payload.get('ward_bed'), empty='—'), body),
            ],
            [
                Paragraph("Age / Gender:", label_small),
                Paragraph(f"{_esc(payload.get('age'))} / {_esc(payload.get('gender'))}", body),
                Paragraph("Phone:", label_small),
                Paragraph(_esc(payload.get('primary_phone'), empty='—'), body),
            ],
        ]
        _cs_aadhaar = _aadhaar_display(payload)
        if _cs_aadhaar:
            meta_rows.append([
                Paragraph("Aadhaar:", label_small),
                Paragraph(_cs_aadhaar, body),
                Paragraph("", label_small),
                Paragraph("", body),
            ])
        meta_table = Table(
            meta_rows,
            colWidths=[page_width * 0.15, page_width * 0.35, page_width * 0.15, page_width * 0.35],
        )
        meta_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]))
        elements.append(meta_table)
        elements.append(_spacer(1, 10))

        sections = [
            ('Chief Complaints', payload.get('chief_complaint')),
            ('History of Present Illness', payload.get('present_medical_history')),
            ('Past History / Previous Illness', payload.get('past_history')),
            ('Family History', payload.get('family_history')),
            ('Provisional Diagnosis', payload.get('provisional_diagnosis')),
            ('Physical Examination', payload.get('physical_examination_notes')),
            ('Key Findings at Admission', payload.get('findings_at_admission')),
        ]
        any_section = False
        for title, text in sections:
            text = str(text or '').strip()
            if not text:
                continue
            any_section = True
            elements.append(Paragraph(title.upper(), _paragraph_style(
                'CSHeadingKWN', parent=heading, keepWithNext=1)))
            for line in text.split('\n'):
                if line.strip():
                    elements.append(Paragraph(_esc(line.strip()), body))
            elements.append(_spacer(1, 4))

        if not any_section:
            elements.append(Paragraph(
                "No clinical case sheet details recorded at admission.",
                _paragraph_style(
                    'CSEmpty', parent=body, textColor=colors.grey, fontName='Helvetica-Oblique',
                ),
            ))
            elements.append(_spacer(1, 8))

        elements.append(_spacer(1, 12))
        elements.append(Paragraph("SIGNATURES", _paragraph_style(
            'CSHeadingSig', parent=heading, keepWithNext=1)))
        sig_table = Table(
            [[
                Paragraph(
                    "<b>Doctor / Attending:</b><br/><br/><br/>____________________<br/>Name / Signature",
                    body,
                ),
                Paragraph(
                    "<b>Admitting Officer:</b><br/><br/><br/>____________________<br/>Name / Signature",
                    body,
                ),
                Paragraph(
                    "<b>Date:</b><br/><br/><br/>____________________",
                    body,
                ),
            ]],
            colWidths=[page_width / 3, page_width / 3, page_width / 3],
        )
        sig_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING', (0, 0), (-1, -1), 6),
        ]))
        elements.append(sig_table)

        elements.append(_spacer(1, 18))
        elements.append(Paragraph(f"Generated on {_generated_on('%d/%m/%Y')}", footer_style))
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_death_certificate_pdf(self, cert_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Death certificate / mortality record."""
        buffer = BytesIO()
        doc = _doc_template(buffer, pagesize=A4, rightMargin=40, leftMargin=40, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(30, footer_gap_pt))
        elements = []
        page_width = _usable_width(80)

        title_style = _paragraph_style('Title', parent=self.styles['Title'],
            fontSize=14, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        sub_style = _paragraph_style('Sub', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica', textColor=colors.black, spaceAfter=2)
        heading = _paragraph_style('Heading', parent=self.styles['Normal'],
            fontSize=12, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        label = _paragraph_style('Label', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica-Bold', textColor=colors.black)
        value = _paragraph_style('Value', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica', textColor=colors.black)
        footer_style = _paragraph_style('Footer', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica', textColor=colors.black)

        if include_header:
            elements.append(Paragraph(hospital_info.get('name', 'HOSPITAL').upper(), title_style))
            if hospital_info.get('address'):
                elements.append(Paragraph(hospital_info['address'], sub_style))
            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 8))
        elements.append(Paragraph("DEATH CERTIFICATE", _paragraph_style('DC', parent=self.styles['Normal'],
            fontSize=14, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=6)))
        if cert_data.get('death_certificate_number'):
            elements.append(Paragraph(f"Certificate No: {_esc(cert_data['death_certificate_number'])}",
                _paragraph_style('CN', parent=self.styles['Normal'], fontSize=10, alignment=1, textColor=colors.black)))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 10))

        def _cell(v):
            # Table rows cannot split across pages: cap extreme free text.
            return _esc(None if v is None else str(v)[:2000])

        rows = [
            [Paragraph("Name of Deceased:", label), Paragraph(_cell(cert_data.get('patient_name')), value)],
            [Paragraph("Age / Gender:", label), Paragraph(_esc(_age_gender_str(cert_data, gender=cert_data.get('gender') or '', age_key='age') or cert_data.get('gender')), value)],
            [Paragraph("MRN:", label), Paragraph(_esc(cert_data.get('mrn')), value)],
            [Paragraph("Admission No:", label), Paragraph(_esc(cert_data.get('admission_number')), value)],
            [Paragraph("Admitted On:", label), Paragraph(_fmt_system_dt(cert_data.get('admission_date', ''), fmt="%d/%m/%Y", empty=""), value)],
            [Paragraph("Date of Death:", label), Paragraph(_fmt_system_dt(cert_data.get('discharge_date', ''), fmt="%d/%m/%Y", empty=""), value)],
            [Paragraph("Time of Death:", label), Paragraph(_fmt_system_dt(cert_data.get('time_of_death', ''), fmt="%d/%m/%Y %H:%M", empty=""), value)],
            [Paragraph("Cause of Death:", label), Paragraph(_cell(cert_data.get('cause_of_death')), value)],
            [Paragraph("Treating Doctor:", label), Paragraph(_esc(cert_data.get('treating_doctor')), value)],
            [Paragraph("MLC Required:", label), Paragraph("Yes" if cert_data.get('mlc_required') else "No", value)],
        ]
        if cert_data.get('mlc_required') and cert_data.get('mlc_number'):
            rows.append([Paragraph("MLC No:", label), Paragraph(_esc(cert_data['mlc_number']), value)])
        _cert_aadhaar = _aadhaar_display(cert_data)
        if _cert_aadhaar:
            rows.insert(3, [Paragraph("Aadhaar:", label), Paragraph(_cert_aadhaar, value)])
        rows.append([Paragraph("Autopsy Done:", label), Paragraph("Yes" if cert_data.get('autopsy_done') else "No", value)])

        _cert_addr = _patient_address_line(cert_data)
        if _cert_addr:
            rows.append([Paragraph("Address:", label), Paragraph(_cert_addr, value)])

        meta_table = Table(rows, colWidths=[page_width * 0.3, page_width * 0.7])
        meta_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ]))
        elements.append(meta_table)

        if cert_data.get('body_handed_over_to'):
            elements.append(_spacer(1, 10))
            elements.append(Paragraph("BODY HANDOVER", heading))
            handover_rows = [
                [Paragraph("Handed over to:", label), Paragraph(_cell(cert_data.get('body_handed_over_to')), value)],
                [Paragraph("Relationship:", label), Paragraph(_cell(cert_data.get('body_handover_relationship')), value)],
                [Paragraph("Date/Time:", label), Paragraph(_fmt_system_dt(cert_data.get('body_handover_time', ''), fmt="%d/%m/%Y %H:%M", empty=""), value)],
                [Paragraph("ID Proof:", label), Paragraph(_cell(cert_data.get('body_handover_id_proof')), value)],
            ]
            h_table = Table(handover_rows, colWidths=[page_width * 0.3, page_width * 0.7])
            h_table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
            ]))
            elements.append(h_table)

        # Signatures
        elements.append(_spacer(1, 20))
        sig_table = Table([[
            Paragraph("____________________<br/>Medical Officer / Treating Doctor", value),
            Paragraph("____________________<br/>Medical Superintendent", value),
        ]], colWidths=[page_width / 2, page_width / 2])
        sig_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING', (0, 0), (-1, -1), 30),
        ]))
        elements.append(sig_table)
        elements.append(_spacer(1, 14))
        elements.append(Paragraph(f"Generated on {_generated_on()}", footer_style))
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_dama_pdf(self, dama_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Discharge Against Medical Advice — signed liability form.
        Indian context: invokes Section 88/92 IPC ('act done in good faith for
        the benefit of a person, with consent') in the absolves clause."""
        buffer = BytesIO()
        doc = _doc_template(buffer, pagesize=A4, rightMargin=40, leftMargin=40, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(30, footer_gap_pt))
        elements = []
        page_width = _usable_width(80)

        title_style = _paragraph_style('Title', parent=self.styles['Title'],
            fontSize=14, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        sub_style = _paragraph_style('Sub', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica', textColor=colors.black, spaceAfter=2)
        heading = _paragraph_style('Heading', parent=self.styles['Normal'],
            fontSize=11, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4, spaceBefore=8)
        label = _paragraph_style('Label', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica-Bold', textColor=colors.black)
        value = _paragraph_style('Value', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica', textColor=colors.black)
        body = _paragraph_style('Body', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica', textColor=colors.black, spaceAfter=4, leading=14)
        footer_style = _paragraph_style('Footer', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica', textColor=colors.black)

        if include_header:
            elements.append(Paragraph(hospital_info.get('name', 'HOSPITAL').upper(), title_style))
            if hospital_info.get('address'):
                elements.append(Paragraph(hospital_info['address'], sub_style))
            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 8))
        elements.append(Paragraph("DISCHARGE AGAINST MEDICAL ADVICE (DAMA)",
            _paragraph_style('DA', parent=self.styles['Normal'],
                fontSize=14, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=6)))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 10))

        meta_rows = [
            [Paragraph("Patient Name:", label), Paragraph(_esc(dama_data.get('patient_name')), value)],
            [Paragraph("MRN:", label), Paragraph(_esc(dama_data.get('mrn')), value)],
            [Paragraph("Age / Gender:", label),
             Paragraph(f"{_esc(dama_data.get('age'))} / {_esc(dama_data.get('gender'))}", value)],
            [Paragraph("Admission No:", label), Paragraph(_esc(dama_data.get('admission_number')), value)],
            [Paragraph("Attending Doctor:", label), Paragraph(_esc(dama_data.get('doctor_name')), value)],
            [Paragraph("Admission Date:", label), Paragraph(_fmt_system_dt(dama_data.get('admission_date', ''), fmt="%d/%m/%Y", empty=""), value)],
            [Paragraph("Discharge Date/Time:", label), Paragraph(_fmt_system_dt(dama_data.get('discharge_date', ''), fmt="%d/%m/%Y %H:%M", empty=""), value)],
            [Paragraph("Language Used:", label), Paragraph(_esc(str(dama_data.get('language_used') or '').title()), value)],
        ]
        _dama_aadhaar = _aadhaar_display(dama_data)
        if _dama_aadhaar:
            meta_rows.append([Paragraph("Aadhaar:", label), Paragraph(_dama_aadhaar, value)])
        _dama_addr = _patient_address_line(dama_data)
        if _dama_addr:
            meta_rows.append([Paragraph("Address:", label), Paragraph(_dama_addr, value)])
        meta_table = Table(meta_rows, colWidths=[page_width * 0.3, page_width * 0.7])
        meta_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]))
        elements.append(meta_table)

        elements.append(Paragraph("MEDICAL ADVICE GIVEN", heading))
        elements.append(Paragraph(_esc(dama_data.get('medical_advice_given')), body))

        elements.append(Paragraph("RISKS EXPLAINED", heading))
        elements.append(Paragraph(_esc(dama_data.get('risks_explained')), body))

        elements.append(Paragraph("DECLARATION", heading))
        decl = (
            "I, the undersigned, hereby declare that I have been clearly explained the medical advice and "
            "the risks of leaving the hospital against this advice in a language I understand. I am leaving "
            "the hospital of my own free will and accord, against the advice of the treating doctor. I "
            "absolve the hospital, its doctors, nurses and staff of any responsibility for any consequences, "
            "including deterioration of health or death, that may arise as a result of this decision. "
            "(Reference: Sections 88 and 92, Indian Penal Code.)"
        )
        elements.append(Paragraph(decl, body))

        # Additional notes belong to the declaration, before the signatures.
        _dama_notes = _esc(dama_data.get('notes'))
        if _dama_notes:
            elements.append(Paragraph("ADDITIONAL NOTES", heading))
            elements.append(Paragraph(_dama_notes, body))

        # Signatures
        elements.append(_spacer(1, 14))
        signed_label = "Patient Signature" if dama_data.get('signed_by') == 'patient' else "Guardian Signature"
        if dama_data.get('primary_signature_type') == 'typed':
            sig_text = f"<i>{_esc(dama_data.get('primary_signature'))}</i>"
        else:
            sig_text = "(signed)"

        guardian_block = ""
        if dama_data.get('signed_by') == 'guardian':
            guardian_block = (
                f"<br/>Guardian: {_esc(dama_data.get('guardian_name'))}"
                f"<br/>Relationship: {_esc(dama_data.get('guardian_relationship'))}"
            )

        sig_table = Table([
            [
                Paragraph(f"____________________<br/><b>{signed_label}</b>{guardian_block}<br/>{sig_text}", value),
                Paragraph(
                    f"____________________<br/><b>Witness</b><br/>"
                    f"{_esc(dama_data.get('witness_name'))}"
                    f"{(' (' + _esc(dama_data['witness_designation']) + ')') if dama_data.get('witness_designation') else ''}",
                    value),
            ]
        ], colWidths=[page_width / 2, page_width / 2])
        sig_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING', (0, 0), (-1, -1), 30),
        ]))
        elements.append(sig_table)

        elements.append(_spacer(1, 14))
        elements.append(Paragraph(
            f"Form signed on {_fmt_system_dt(dama_data.get('signed_at', ''), fmt='%d/%m/%Y %H:%M', empty='')} | Generated {_generated_on('%d/%m/%Y at %H:%M')}",
            footer_style))
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer


    def generate_gate_pass_pdf(self, payload, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Printable gate pass — shown to security at exit. One half-page slip.
        Header matches the bill / lab report layout (logo + hospital name +
        subname + address + contact). Footer matches with Issued-by / Printed-by
        line plus a 'Generated on' timestamp."""
        buffer = BytesIO()
        doc = _doc_template(buffer, pagesize=A4,
            rightMargin=30, leftMargin=30, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(20, footer_gap_pt))
        elements = []
        page_width = _usable_width(60)

        title_style = _paragraph_style('GPTitle', parent=self.styles['Title'],
            fontSize=16, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=2)
        subtitle_style = _paragraph_style('GPSubtitle', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica',
            textColor=colors.black, spaceAfter=2)
        receipt_title_style = _paragraph_style('GPReceiptTitle', parent=self.styles['Normal'],
            fontSize=12, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=4)
        label = _paragraph_style('GPLbl', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica-Bold', textColor=colors.black)
        value = _paragraph_style('GPVal', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica', textColor=colors.black)
        small = _paragraph_style('GPSm', parent=self.styles['Normal'],
            fontSize=8, fontName='Helvetica', textColor=colors.black)
        warn = _paragraph_style('GPWarn', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica-Bold', textColor=colors.red)
        footer_meta = _paragraph_style('GPFootMeta', parent=self.styles['Normal'],
            fontSize=7, fontName='Helvetica-Oblique', alignment=1, textColor=colors.grey)

        def lv(lbl, val):
            return Paragraph(f"<b>{lbl}</b> :  {val}",
                             _paragraph_style('GPLV', parent=value, leading=11))

        # ============================================================
        # HEADER — same layout as generate_bill_pdf / inpatient bill
        # ============================================================
        if include_header:
            logo_path = hospital_info.get('logo_url', '')
            uploads_base = _get_uploads_base()
            has_logo = False
            full_logo_path = ''
            if logo_path:
                relative = logo_path.lstrip('/')
                if relative.startswith('uploads/'):
                    relative = relative[len('uploads/'):]
                full_logo_path = os.path.join(uploads_base, relative)
                has_logo = os.path.exists(full_logo_path)

            hospital_name = hospital_info.get('name', 'HOSPITAL').upper()
            hospital_subname = hospital_info.get('hospital_subname', '')
            address = hospital_info.get('address', '')
            contact_parts = []
            if hospital_info.get('email'):
                contact_parts.append(f"Email: {hospital_info['email']}")
            if hospital_info.get('phone'):
                contact_parts.append(f"Phone: {hospital_info['phone']}")

            header_text_elems = [Paragraph(hospital_name, title_style)]
            if hospital_subname:
                header_text_elems.append(Paragraph(hospital_subname, subtitle_style))
            if address:
                header_text_elems.append(Paragraph(address, subtitle_style))
            if contact_parts:
                header_text_elems.append(Paragraph("  |  ".join(contact_parts), subtitle_style))

            if has_logo:
                try:
                    logo_img = Image(full_logo_path, width=60, height=60)
                    logo_img.hAlign = 'CENTER'
                    header_table = Table(
                        [[logo_img, header_text_elems]],
                        colWidths=[75, page_width - 75],
                    )
                    header_table.setStyle(_table_style([
                        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                        ('LEFTPADDING', (0, 0), (-1, -1), 0),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                        ('TOPPADDING', (0, 0), (-1, -1), 0),
                        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
                    ]))
                    elements.append(header_table)
                except Exception:
                    for el in header_text_elems:
                        elements.append(el)
            else:
                for el in header_text_elems:
                    elements.append(el)

            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 6))
        elements.append(Paragraph("GATE PASS / DISCHARGE EXIT SLIP", receipt_title_style))
        elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        elements.append(_spacer(1, 8))

        # Detail table
        def gv(key):
            return _esc(payload.get(key), empty='-')

        rows = [
            [Paragraph("Pass Number", label), Paragraph(gv('pass_number'), value),
             Paragraph("Issued at", label), Paragraph(_fmt_system_dt(payload.get('issued_at'), fmt="%d/%m/%Y %H:%M", empty="-"), value)],
            [Paragraph("Admission No", label), Paragraph(gv('admission_number'), value),
             Paragraph("MRN", label), Paragraph(gv('mrn'), value)],
            [Paragraph("Patient Name", label), Paragraph(gv('patient_name'), value),
             Paragraph("Attendant", label), Paragraph(gv('attendant_name'), value)],
            [Paragraph("Vehicle No.", label), Paragraph(gv('vehicle_no'), value),
             Paragraph("Relationship", label), Paragraph(gv('attendant_relationship'), value)],
        ]
        _gp_aadhaar = _aadhaar_display(payload)
        if _gp_aadhaar:
            rows.append([
                Paragraph("Aadhaar", label), Paragraph(_gp_aadhaar, value),
                Paragraph("", label), Paragraph("", value),
            ])
        t = Table(rows, colWidths=[page_width * 0.18, page_width * 0.32,
                                   page_width * 0.18, page_width * 0.32])
        t.setStyle(_table_style([
            ('GRID', (0, 0), (-1, -1), 0.4, colors.grey),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('TOPPADDING', (0, 0), (-1, -1), 6),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ]))
        elements.append(t)
        elements.append(_spacer(1, 12))

        # Outstanding-balance line (use Rs. — the ₹ glyph is missing from the
        # default Helvetica font and renders as a tofu square).
        if payload.get('override_balance'):
            elements.append(Paragraph(
                f"OVERRIDE issued with Rs. {_money(payload.get('outstanding_at_issue'))} outstanding",
                warn))
            if _esc(payload.get('override_reason')):
                elements.append(Paragraph(f"Reason: {_esc(payload.get('override_reason'))}", value))
            elements.append(_spacer(1, 10))
        else:
            elements.append(Paragraph("Bill cleared — outstanding balance Rs. 0.00", value))
            elements.append(_spacer(1, 10))

        if _esc(payload.get('notes')):
            elements.append(Paragraph(f"<b>Notes:</b> {_esc(payload.get('notes'))}", value))
            elements.append(_spacer(1, 10))

        elements.append(Paragraph(f"QR Token: {gv('qr_token')}",
            _paragraph_style('GPQR', parent=self.styles['Normal'],
                fontSize=7, fontName='Courier', textColor=colors.grey, alignment=1)))

        elements.append(_spacer(1, 36))
        sig_rows = [[
            Paragraph("Security Signature", label),
            Paragraph("Attendant Signature", label),
        ]]
        sig = Table(sig_rows, colWidths=[page_width * 0.5, page_width * 0.5])
        sig.setStyle(_table_style([
            ('LINEABOVE', (0, 0), (-1, 0), 0.5, colors.black),
            ('TOPPADDING', (0, 0), (-1, -1), 6),
        ]))
        elements.append(sig)

        # ============================================================
        # FOOTER — Issued by / Printed by + generation timestamp,
        # matches the bill PDFs' bottom block.
        # ============================================================
        elements.append(_spacer(1, 14))
        elements.append(_hr_flowable(width="100%", thickness=0.4, color=colors.grey))
        elements.append(_spacer(1, 4))
        issued_by = gv('issued_by_name')
        footer_data = [[
            lv('Issued by', issued_by),
            lv('Printed by', issued_by),
        ]]
        footer_table = Table(footer_data, colWidths=[page_width / 2, page_width / 2])
        footer_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ]))
        elements.append(footer_table)
        elements.append(_spacer(1, 4))
        elements.append(Paragraph(
            f"Generated on {_generated_on()}",
            footer_meta,
        ))

        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer


    def generate_doctor_productivity_pdf(self, payload, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Per-doctor productivity table for revenue-share / performance review."""
        buffer = BytesIO()
        # Landscape — many columns
        from reportlab.lib.pagesizes import landscape
        doc = _doc_template(buffer, pagesize=landscape(A4),
            rightMargin=20, leftMargin=20, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(24, footer_gap_pt))
        elements = []
        # Frame width from the doc's real page size and margins.
        page_width = doc.pagesize[0] - doc.leftMargin - doc.rightMargin

        title_style = _paragraph_style('Title', parent=self.styles['Title'],
            fontSize=13, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        sub_style = _paragraph_style('Sub', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica', textColor=colors.black, spaceAfter=2)
        cell = _paragraph_style('Cell', parent=self.styles['Normal'],
            fontSize=8, fontName='Helvetica', textColor=colors.black, leading=10)
        cell_b = _paragraph_style('CellB', parent=self.styles['Normal'],
            fontSize=8, fontName='Helvetica-Bold', textColor=colors.black, leading=10)

        if include_header:
            elements.append(Paragraph(hospital_info.get('name', 'HOSPITAL').upper(), title_style))
            if hospital_info.get('address'):
                elements.append(Paragraph(hospital_info['address'], sub_style))
            elements.append(_spacer(1, 4))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 6))
        elements.append(Paragraph(
            f"DOCTOR PRODUCTIVITY — {_esc(payload.get('date_from'))} to {_esc(payload.get('date_to'))}",
            _paragraph_style('H', parent=self.styles['Normal'], fontSize=12, alignment=1,
                fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=2)))
        elements.append(Paragraph(f"{_esc(payload.get('doctor_count'), empty='0')} doctor(s)", sub_style))
        elements.append(_spacer(1, 6))

        rows = payload.get("rows") or []
        if not rows:
            elements.append(Paragraph("No activity in this date range.",
                _paragraph_style('N', parent=self.styles['Normal'], fontSize=10, alignment=1)))
        else:
            header = ["Doctor", "Adm", "Dis", "Death", "Re-30d",
                      "OT-Sur", "OT-An", "Visits", "Avg LOS",
                      "Visit (Rs.)", "OT Surgeon (Rs.)", "OT Anaes (Rs.)", "Total (Rs.)"]
            head_style = _paragraph_style('CellH', parent=cell_b, fontSize=7.5, leading=9)
            data_rows = [[Paragraph(h, head_style) for h in header]]

            def _cnt(v):
                return _esc(v, empty='0')

            for r in rows:
                los = r.get("average_los_days")
                data_rows.append([
                    Paragraph(_esc(r.get("doctor_name"), empty='—'), cell),
                    Paragraph(_cnt(r.get("admissions")), cell),
                    Paragraph(_cnt(r.get("discharges")), cell),
                    Paragraph(_cnt(r.get("deaths")), cell),
                    Paragraph(_cnt(r.get("readmissions_30d")), cell),
                    Paragraph(_cnt(r.get("ot_as_surgeon")), cell),
                    Paragraph(_cnt(r.get("ot_as_anaesthetist")), cell),
                    Paragraph(_cnt(r.get("visits")), cell),
                    Paragraph(_esc(los) if los is not None else "—", cell),
                    Paragraph(_money(r.get("visit_fees_billed"), decimals=0), cell),
                    Paragraph(_money(r.get("ot_surgeon_fees"), decimals=0), cell),
                    Paragraph(_money(r.get("ot_anaesthetist_fees"), decimals=0), cell),
                    Paragraph(_money(r.get("total_billed_attributable"), decimals=0), cell_b),
                ])
            # Fractions sum to 1.0. Count columns are wide enough for their
            # headers ("Death", "OT-Sur", "Re-30d") at 7.5pt with 4pt padding.
            fractions = [
                0.160,                          # doctor
                0.045, 0.045, 0.050, 0.055,     # adm, dis, death, re30
                0.055, 0.050, 0.050,            # ot s, ot a, visits
                0.055,                          # avg LOS
                0.100, 0.110, 0.110, 0.115,     # money
            ]
            col_widths = [page_width * f for f in fractions]
            t = Table(data_rows, colWidths=col_widths, repeatRows=1)
            t.setStyle(_table_style([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e0e0e0')),
                ('GRID', (0, 0), (-1, -1), 0.4, colors.grey),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('ALIGN', (1, 0), (-1, -1), 'RIGHT'),
                ('LEFTPADDING', (0, 0), (-1, -1), 4),
                ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ]))
            elements.append(t)

        elements.append(_spacer(1, 14))
        elements.append(Paragraph(
            "Total (Rs.) = Visit fees + OT surgeon fees (for OTs led) + OT anaesthetist fees. Outpatient consultation fees not included.",
            _paragraph_style('NF', parent=self.styles['Normal'], fontSize=7, alignment=0,
                fontName='Helvetica-Oblique', textColor=colors.HexColor('#555555'))))
        elements.append(Paragraph(
            f"Generated on {_generated_on('%d/%m/%Y at %H:%M')}",
            _paragraph_style('F', parent=self.styles['Normal'], fontSize=8, alignment=1)))
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_monthly_outcomes_pdf(self, payload, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Monthly outcomes — mortality + readmission + LOS + occupancy."""
        buffer = BytesIO()
        doc = _doc_template(buffer, pagesize=A4, rightMargin=30, leftMargin=30, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(30, footer_gap_pt))
        elements = []
        page_width = _usable_width(60)

        title_style = _paragraph_style('Title', parent=self.styles['Title'],
            fontSize=14, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        sub_style = _paragraph_style('Sub', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica', textColor=colors.black, spaceAfter=2)
        section = _paragraph_style('Section', parent=self.styles['Normal'],
            fontSize=11, fontName='Helvetica-Bold', textColor=colors.black, spaceBefore=10, spaceAfter=4)
        cell = _paragraph_style('Cell', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica', textColor=colors.black, leading=11)
        cell_b = _paragraph_style('CellB', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica-Bold', textColor=colors.black, leading=11)
        big = _paragraph_style('Big', parent=self.styles['Normal'],
            fontSize=14, alignment=1, fontName='Helvetica-Bold', textColor=colors.black)
        bigsmall = _paragraph_style('BigSmall', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica', textColor=colors.black)

        if include_header:
            elements.append(Paragraph(hospital_info.get('name', 'HOSPITAL').upper(), title_style))
            if hospital_info.get('address'):
                elements.append(Paragraph(hospital_info['address'], sub_style))
            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 6))
        elements.append(Paragraph(f"MONTHLY OUTCOMES — {_esc(payload.get('month'))}",
            _paragraph_style('H', parent=self.styles['Normal'], fontSize=14, alignment=1,
                fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))

        # Totals tiles
        t = payload.get("totals") or {}
        tile_pad = 4
        tile_cell_w = page_width / 5
        tile_w = tile_cell_w - 2 * tile_pad   # exactly the cell's inner width

        def _tile(v, l):
            tbl = Table([[Paragraph(_esc(v, empty='0'), big)], [Paragraph(l, bigsmall)]],
                        colWidths=[tile_w])
            tbl.setStyle(_table_style([('VALIGN', (0, 0), (-1, -1), 'MIDDLE')]))
            return tbl

        elements.append(_spacer(1, 8))
        tiles_row = Table([[
            _tile(t.get("admissions", 0), "Admissions"),
            _tile(t.get("discharges", 0), "Discharges"),
            _tile(t.get("deaths", 0), "Deaths"),
            _tile(f'{_esc(t.get("mortality_rate_pct"), empty="0")}%', "Mortality"),
            _tile(f'{_esc(t.get("readmission_rate_pct"), empty="0")}%', "Readmit"),
        ]], colWidths=[tile_cell_w] * 5)
        tiles_row.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('LEFTPADDING', (0, 0), (-1, -1), tile_pad),
            ('RIGHTPADDING', (0, 0), (-1, -1), tile_pad),
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#fafafa')),
            ('BOX', (0, 0), (-1, -1), 0.4, colors.grey),
            ('GRID', (0, 0), (-1, -1), 0.3, colors.lightgrey),
        ]))
        elements.append(tiles_row)
        elements.append(_spacer(1, 4))
        elements.append(Paragraph(
            f"Average daily occupancy: {t.get('average_daily_occupancy', 0)} beds "
            f"({t.get('average_occupancy_pct', 0)}%)",
            _paragraph_style('OL', parent=self.styles['Normal'], fontSize=10, alignment=1,
                fontName='Helvetica-Bold', textColor=colors.HexColor('#444444'))))

        def _kv_table(title, mapping, key_label="Item"):
            elements.append(Paragraph(title, section))
            if not mapping:
                elements.append(Paragraph("(none)", cell))
                return
            rows = [[Paragraph(key_label, cell_b), Paragraph("Count", cell_b)]]
            for k, v in mapping.items():
                rows.append([Paragraph(_esc(k, empty='—'), cell), Paragraph(_esc(v, empty='0'), cell)])
            t = Table(rows, colWidths=[page_width * 0.7, page_width * 0.3], repeatRows=1)
            t.setStyle(_table_style([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e0e0e0')),
                ('GRID', (0, 0), (-1, -1), 0.4, colors.grey),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ]))
            elements.append(t)

        # Mortality breakdown
        m = payload.get("mortality", {})
        elements.append(Paragraph(
            f"MORTALITY  —  {t.get('deaths', 0)} deaths; MLC: {m.get('mlc_count', 0)}; Autopsy: {m.get('autopsy_count', 0)}",
            section))
        _kv_table("By department", m.get("by_department", {}), "Department")
        _kv_table("Top diagnoses", m.get("by_diagnosis_top10", {}), "Diagnosis")
        _kv_table("By age band", m.get("by_age_band", {}), "Age band")
        _kv_table("By gender", m.get("by_gender", {}), "Gender")

        # Readmission breakdown
        rd = payload.get("readmissions", {})
        elements.append(Paragraph("READMISSIONS", section))
        _kv_table("By days-since-discharge", rd.get("by_window_days", {}), "Window")
        _kv_table("By department", rd.get("by_department", {}), "Department")
        _kv_table("Top diagnoses (prior discharge)", rd.get("by_diagnosis_top10", {}), "Diagnosis")

        # LOS
        los = payload.get("length_of_stay", {})
        overall = los.get("overall", {})
        elements.append(Paragraph("LENGTH OF STAY", section))
        rows = [[Paragraph(h, cell_b) for h in ["Scope", "Count", "Mean", "Median", "Min", "Max"]]]
        rows.append([Paragraph("Overall", cell), Paragraph(str(overall.get("count", 0)), cell),
                     Paragraph(str(overall.get("mean", '—')), cell), Paragraph(str(overall.get("median", '—')), cell),
                     Paragraph(str(overall.get("min", '—')), cell), Paragraph(str(overall.get("max", '—')), cell)])
        for dept, s in (los.get("by_department") or {}).items():
            s = s or {}
            rows.append([Paragraph(_esc(dept, empty='—'), cell), Paragraph(str(s.get("count", 0)), cell),
                         Paragraph(str(s.get("mean", '—')), cell), Paragraph(str(s.get("median", '—')), cell),
                         Paragraph(str(s.get("min", '—')), cell), Paragraph(str(s.get("max", '—')), cell)])
        los_table = Table(rows, colWidths=[page_width * 0.34] + [page_width * 0.132] * 5, repeatRows=1)
        los_table.setStyle(_table_style([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e0e0e0')),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.grey),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ]))
        elements.append(los_table)

        elements.append(_spacer(1, 14))
        elements.append(Paragraph(
            f"Generated on {_generated_on('%d/%m/%Y at %H:%M')}",
            _paragraph_style('F', parent=self.styles['Normal'], fontSize=8, alignment=1)))
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_handover_pdf(self, payload, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Nurse-to-nurse shift handover sheet."""
        buffer = BytesIO()
        doc = _doc_template(buffer, pagesize=A4, rightMargin=40, leftMargin=40, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(30, footer_gap_pt))
        elements = []
        page_width = _usable_width(80)

        title_style = _paragraph_style('Title', parent=self.styles['Title'],
            fontSize=14, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        sub_style = _paragraph_style('Sub', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica', textColor=colors.black, spaceAfter=2)
        section = _paragraph_style('Section', parent=self.styles['Normal'],
            fontSize=11, fontName='Helvetica-Bold', textColor=colors.black, spaceBefore=8, spaceAfter=3)
        label = _paragraph_style('Label', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica-Bold', textColor=colors.black)
        value = _paragraph_style('Value', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica', textColor=colors.black)
        body = _paragraph_style('Body', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica', textColor=colors.black, spaceAfter=4, leading=13)

        if include_header:
            elements.append(Paragraph(hospital_info.get('name', 'HOSPITAL').upper(), title_style))
            if hospital_info.get('address'):
                elements.append(Paragraph(hospital_info['address'], sub_style))
            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 8))
        elements.append(Paragraph("NURSE SHIFT HANDOVER",
            _paragraph_style('H', parent=self.styles['Normal'], fontSize=14, alignment=1,
                fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 6))

        meta_rows = [
            [Paragraph("Patient:", label), Paragraph(_esc(payload.get('patient_name')), value)],
            [Paragraph("MRN:", label), Paragraph(_esc(payload.get('mrn')), value)],
            [Paragraph("Admission No:", label), Paragraph(_esc(payload.get('admission_number')), value)],
            [Paragraph("Room / Bed:", label),
             Paragraph(f"{_esc(payload.get('room'))} / {_esc(payload.get('bed'))}", value)],
            [Paragraph("Shift Ending:", label), Paragraph(_esc(str(payload.get('from_shift') or '').title()), value)],
            [Paragraph("Handover At:", label), Paragraph(_fmt_system_dt(payload.get('handover_date', ''), fmt="%d/%m/%Y %H:%M", empty=""), value)],
            [Paragraph("From Nurse:", label), Paragraph(_esc(payload.get('from_nurse')), value)],
            [Paragraph("To Nurse:", label), Paragraph(_esc(payload.get('to_nurse'), empty='— (unassigned)'), value)],
            [Paragraph("Acknowledged:", label), Paragraph(_esc(payload.get('acknowledged_at'), empty='— pending'), value)],
        ]
        _ho_aadhaar = _aadhaar_display(payload)
        if _ho_aadhaar:
            meta_rows.insert(2, [Paragraph("Aadhaar:", label), Paragraph(_ho_aadhaar, value)])
        meta_table = Table(meta_rows, colWidths=[page_width * 0.30, page_width * 0.70])
        meta_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]))
        elements.append(meta_table)

        for sec_title, key in [
            ("Patient Status Summary", "patient_status_summary"),
            ("Pending Tasks", "pending_tasks"),
            ("Alerts To Watch", "alerts_to_watch"),
            ("Family Communication", "family_communication"),
            ("On-Call Contacts", "on_call_contacts"),
            ("Notes", "notes"),
        ]:
            txt = _esc(str(payload.get(key) or "").strip())
            if not txt:
                continue
            elements.append(Paragraph(sec_title, _paragraph_style(
                'SectionKWN', parent=section, keepWithNext=1)))
            elements.append(Paragraph(txt, body))

        elements.append(_spacer(1, 20))
        sig_table = Table([[
            Paragraph(f"____________________<br/>Outgoing Nurse: {_esc(payload.get('from_nurse'))}", value),
            Paragraph(f"____________________<br/>Incoming Nurse: {_esc(payload.get('to_nurse'), empty='___________________')}", value),
        ]], colWidths=[page_width / 2, page_width / 2])
        sig_table.setStyle(_table_style([('VALIGN', (0, 0), (-1, -1), 'TOP'),
                                       ('TOPPADDING', (0, 0), (-1, -1), 30)]))
        elements.append(sig_table)

        elements.append(_spacer(1, 14))
        elements.append(Paragraph(
            f"Generated on {_generated_on('%d/%m/%Y at %H:%M')}",
            _paragraph_style('F', parent=self.styles['Normal'], fontSize=8, alignment=1)))
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_census_pdf(self, payload, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Daily census report — totals + per-ward + per-room-type breakdown."""
        buffer = BytesIO()
        doc = _doc_template(buffer, pagesize=A4, rightMargin=30, leftMargin=30, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(30, footer_gap_pt))
        elements = []
        page_width = _usable_width(60)

        title_style = _paragraph_style('Title', parent=self.styles['Title'],
            fontSize=14, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        sub_style = _paragraph_style('Sub', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica', textColor=colors.black, spaceAfter=2)
        section = _paragraph_style('Section', parent=self.styles['Normal'],
            fontSize=11, fontName='Helvetica-Bold', textColor=colors.black, spaceBefore=10, spaceAfter=4)
        cell = _paragraph_style('Cell', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica', textColor=colors.black, leading=11)
        cell_b = _paragraph_style('CellB', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica-Bold', textColor=colors.black, leading=11)
        big = _paragraph_style('Big', parent=self.styles['Normal'],
            fontSize=14, alignment=1, fontName='Helvetica-Bold', textColor=colors.black)
        bigsmall = _paragraph_style('BigSmall', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica', textColor=colors.black)

        if include_header:
            elements.append(Paragraph(hospital_info.get('name', 'HOSPITAL').upper(), title_style))
            if hospital_info.get('address'):
                elements.append(Paragraph(hospital_info['address'], sub_style))
            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 6))
        as_of = payload.get("as_of", "")
        as_of_h = _fmt_system_dt(as_of, fmt="%d/%m/%Y %H:%M", empty=as_of or "")
        elements.append(Paragraph(f"DAILY CENSUS REPORT — {as_of_h}",
            _paragraph_style('H', parent=self.styles['Normal'], fontSize=13, alignment=1,
                fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))

        # Totals strip — five tiles
        t = payload.get("totals") or {}
        tile_pad = 4
        tile_cell_w = page_width / 5
        tile_w = tile_cell_w - 2 * tile_pad   # exactly the cell's inner width

        def tile(v, l):
            tbl = Table([[Paragraph(_esc(v, empty='0'), big)], [Paragraph(l, bigsmall)]],
                        colWidths=[tile_w])
            tbl.setStyle(_table_style([('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f5f5f5')),
                ('BOX', (0, 0), (-1, -1), 0.4, colors.grey)]))
            return tbl

        elements.append(_spacer(1, 8))
        tiles_row = Table([[
            tile(t.get("total_beds", 0), "Total beds"),
            tile(t.get("occupied", 0), "Occupied"),
            tile(t.get("free", 0), "Free"),
            tile(t.get("cleaning", 0), "Cleaning"),
            tile(f'{_esc(t.get("occupancy_pct"), empty="0")}%', "Occupancy"),
        ]], colWidths=[tile_cell_w] * 5)
        tiles_row.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('LEFTPADDING', (0, 0), (-1, -1), tile_pad),
            ('RIGHTPADDING', (0, 0), (-1, -1), tile_pad),
            ('TOPPADDING', (0, 0), (-1, -1), tile_pad),
            ('BOTTOMPADDING', (0, 0), (-1, -1), tile_pad),
        ]))
        elements.append(tiles_row)

        if t.get("on_leave", 0):
            elements.append(_spacer(1, 4))
            elements.append(Paragraph(f"On Leave (LOA): {t['on_leave']}",
                _paragraph_style('OL', parent=self.styles['Normal'], fontSize=10, alignment=1,
                    fontName='Helvetica-Bold', textColor=colors.HexColor('#cc7700'))))

        # Per-department table
        elements.append(Paragraph("Per-ward / department", section))
        rows = [[Paragraph(h, cell_b) for h in
                 ["Department", "Rooms", "Total beds", "Occupied", "Free", "Cleaning", "On leave"]]]
        for d in payload.get("by_department") or []:
            rows.append([
                Paragraph(_esc(d.get("department"), empty='—'), cell),
                Paragraph(_esc(d.get("rooms"), empty='0'), cell),
                Paragraph(_esc(d.get("total_beds"), empty='0'), cell),
                Paragraph(_esc(d.get("occupied"), empty='0'), cell),
                Paragraph(_esc(d.get("free"), empty='0'), cell),
                Paragraph(_esc(d.get("cleaning"), empty='0'), cell),
                Paragraph(_esc(d.get("on_leave"), empty='0'), cell),
            ])
        dept_table = Table(rows, colWidths=[page_width * 0.30] + [page_width * 0.70 / 6] * 6, repeatRows=1)
        dept_table.setStyle(_table_style([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e0e0e0')),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.grey),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ]))
        elements.append(dept_table)

        # Per-type table
        elements.append(Paragraph("Per room type", section))
        rows = [[Paragraph(h, cell_b) for h in
                 ["Room type", "Total beds", "Occupied", "Free", "Cleaning"]]]
        for ty in payload.get("by_room_type") or []:
            rows.append([
                Paragraph(_esc(ty.get("room_type"), empty='—'), cell),
                Paragraph(_esc(ty.get("total_beds"), empty='0'), cell),
                Paragraph(_esc(ty.get("occupied"), empty='0'), cell),
                Paragraph(_esc(ty.get("free"), empty='0'), cell),
                Paragraph(_esc(ty.get("cleaning"), empty='0'), cell),
            ])
        type_table = Table(rows, colWidths=[page_width * 0.4] + [page_width * 0.15] * 4, repeatRows=1)
        type_table.setStyle(_table_style([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e0e0e0')),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.grey),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ]))
        elements.append(type_table)

        elements.append(_spacer(1, 14))
        elements.append(Paragraph(
            f"Generated on {_generated_on('%d/%m/%Y at %H:%M')}",
            _paragraph_style('F', parent=self.styles['Normal'], fontSize=8, alignment=1)))
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_mlc_register_pdf(self, mlc_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Medico-Legal Case (MLC) register entry — printable form for the police
        intimation copy and hospital MLC register. India: required for RTA,
        assault, poisoning, burns, sexual assault, attempted suicide cases."""
        buffer = BytesIO()
        doc = _doc_template(buffer, pagesize=A4, rightMargin=40, leftMargin=40, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(30, footer_gap_pt))
        elements = []
        page_width = _usable_width(80)

        title = _paragraph_style('Title', parent=self.styles['Title'],
            fontSize=14, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        sub = _paragraph_style('Sub', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica', spaceAfter=2)
        heading = _paragraph_style('H', parent=self.styles['Normal'],
            fontSize=11, fontName='Helvetica-Bold', spaceAfter=4, spaceBefore=8)
        label = _paragraph_style('L', parent=self.styles['Normal'], fontSize=9, fontName='Helvetica-Bold')
        value = _paragraph_style('V', parent=self.styles['Normal'], fontSize=9, fontName='Helvetica')

        if include_header:
            elements.append(Paragraph(hospital_info.get('name', 'HOSPITAL').upper(), title))
            if hospital_info.get('address'):
                elements.append(Paragraph(hospital_info['address'], sub))
            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 8))
        elements.append(Paragraph("MEDICO-LEGAL CASE (MLC) REGISTER ENTRY",
            _paragraph_style('M', parent=self.styles['Normal'],
                fontSize=14, alignment=1, fontName='Helvetica-Bold', spaceAfter=6)))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 10))

        mlc_type_labels = {
            'rta': 'Road Traffic Accident', 'assault': 'Assault',
            'poisoning': 'Poisoning', 'burn': 'Burn',
            'sexual_assault': 'Sexual Assault',
            'attempted_suicide': 'Attempted Suicide', 'other': 'Other',
        }

        def mv(key, empty='—'):
            # Table cells cannot split across pages: cap extreme free text.
            v = mlc_data.get(key)
            return _esc(None if v is None else str(v)[:1500], empty=empty)

        mlc_meta = [
            [Paragraph("MLC Number:", label), Paragraph(mv('mlc_number'), value),
             Paragraph("MLC Type:", label), Paragraph(_esc(mlc_type_labels.get(mlc_data.get('mlc_type'), mlc_data.get('mlc_type')), empty='—'), value)],
            [Paragraph("Admission No:", label), Paragraph(mv('admission_number', ''), value),
             Paragraph("Admission Date:", label), Paragraph(_fmt_system_dt(mlc_data.get('admission_date', ''), fmt="%d/%m/%Y %H:%M", empty=""), value)],
            [Paragraph("Police Informed:", label), Paragraph(mv('police_station_informed'), value),
             Paragraph("Informed At:", label), Paragraph(_fmt_system_dt(mlc_data.get('mlc_informed_at') or '', fmt="%d/%m/%Y %H:%M", empty="—"), value)],
        ]
        t = Table(mlc_meta, colWidths=[page_width*0.18, page_width*0.32, page_width*0.18, page_width*0.32])
        t.setStyle(_table_style([('VALIGN', (0,0), (-1,-1), 'TOP'), ('BOTTOMPADDING', (0,0), (-1,-1), 4)]))
        elements.append(t)

        elements.append(Paragraph("PATIENT DETAILS", heading))
        pat_meta = [
            [Paragraph("Name:", label), Paragraph(mv('patient_name', ''), value),
             Paragraph("Age / Gender:", label), Paragraph(f"{_esc(mlc_data.get('age'))} / {_esc(mlc_data.get('gender'))}", value)],
            [Paragraph("Phone:", label), Paragraph(mv('phone'), value),
             Paragraph("Address:", label), Paragraph(mv('address'), value)],
            [Paragraph("Brought By:", label), Paragraph(mv('brought_by'), value),
             Paragraph("Arrival Mode:", label), Paragraph(_esc(str(mlc_data.get('arrival_mode') or '—').replace('_', ' ').title()), value)],
        ]
        _mlc_aadhaar = _aadhaar_display(mlc_data)
        if _mlc_aadhaar:
            pat_meta.append([
                Paragraph("Aadhaar:", label), Paragraph(_mlc_aadhaar, value),
                Paragraph("", label), Paragraph("", value),
            ])
        t = Table(pat_meta, colWidths=[page_width*0.18, page_width*0.32, page_width*0.18, page_width*0.32])
        t.setStyle(_table_style([('VALIGN', (0,0), (-1,-1), 'TOP'), ('BOTTOMPADDING', (0,0), (-1,-1), 4)]))
        elements.append(t)

        elements.append(Paragraph("CLINICAL FINDINGS ON ARRIVAL", heading))
        body = _paragraph_style('B', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica', spaceAfter=4, leading=14)
        elements.append(Paragraph(_esc(mlc_data.get('chief_complaint'), empty='—'), body))
        if _esc(mlc_data.get('ambulance_details')):
            elements.append(Paragraph(f"<b>Ambulance:</b> {_esc(mlc_data.get('ambulance_details'))}", body))

        elements.append(Paragraph("ATTENDING DOCTOR", heading))
        elements.append(Paragraph(_esc(mlc_data.get('doctor_name')), body))

        # Signatures
        elements.append(_spacer(1, 30))
        sig = Table([
            [Paragraph("Doctor Signature & Seal", label), Paragraph("Police Officer Signature", label)],
            [Paragraph("Name: ____________________", value), Paragraph("Name: ____________________", value)],
            [Paragraph("Date / Time: _____________", value), Paragraph("Designation: _____________", value)],
        ], colWidths=[page_width*0.5, page_width*0.5])
        sig.setStyle(_table_style([('VALIGN', (0,0), (-1,-1), 'TOP'), ('BOTTOMPADDING', (0,0), (-1,-1), 12)]))
        elements.append(sig)

        elements.append(_spacer(1, 14))
        elements.append(Paragraph(
            f"Generated on {_generated_on('%d/%m/%Y at %H:%M')}",
            _paragraph_style('F', parent=self.styles['Normal'], fontSize=8, alignment=1)))
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer


    def generate_body_release_pdf(self, rel, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """B6 — Body release / mortuary handover form. Signed receipt for the
        family member receiving the body, witnessed by another adult."""
        buffer = BytesIO()
        doc = _doc_template(buffer, pagesize=A4, rightMargin=40, leftMargin=40, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(30, footer_gap_pt))
        elements = []
        page_width = _usable_width(80)

        title = _paragraph_style('Title', parent=self.styles['Title'],
            fontSize=14, alignment=1, fontName='Helvetica-Bold', spaceAfter=4)
        sub = _paragraph_style('Sub', parent=self.styles['Normal'], fontSize=9, alignment=1, spaceAfter=2)
        heading = _paragraph_style('H', parent=self.styles['Normal'],
            fontSize=11, fontName='Helvetica-Bold', spaceAfter=4, spaceBefore=8)
        label = _paragraph_style('L', parent=self.styles['Normal'], fontSize=9, fontName='Helvetica-Bold')
        value = _paragraph_style('V', parent=self.styles['Normal'], fontSize=9, fontName='Helvetica')
        body = _paragraph_style('B', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica', spaceAfter=4, leading=14)

        if include_header:
            elements.append(Paragraph(hospital_info.get('name', 'HOSPITAL').upper(), title))
            if hospital_info.get('address'):
                elements.append(Paragraph(hospital_info['address'], sub))
            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))

        elements.append(_spacer(1, 8))
        elements.append(Paragraph("BODY RELEASE / HANDOVER FORM",
            _paragraph_style('R', parent=self.styles['Normal'],
                fontSize=14, alignment=1, fontName='Helvetica-Bold', spaceAfter=6)))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 10))

        def rv(key, empty=''):
            # Table cells cannot split across pages: cap extreme free text.
            v = rel.get(key)
            return _esc(None if v is None else str(v)[:1500], empty=empty)

        _mlc_no = rv('mlc_number')
        meta = [
            [Paragraph("Patient Name:", label), Paragraph(rv('patient_name'), value),
             Paragraph("MRN:", label), Paragraph(rv('mrn'), value)],
            [Paragraph("Age / Gender:", label), Paragraph(f"{rv('age')} / {rv('gender')}", value),
             Paragraph("Admission No:", label), Paragraph(rv('admission_number'), value)],
            [Paragraph("Date / Time of Death:", label), Paragraph(_fmt_system_dt(rel.get('death_date', ''), fmt="%d/%m/%Y %H:%M", empty=""), value),
             Paragraph("Attending Doctor:", label), Paragraph(rv('doctor_name'), value)],
            [Paragraph("MLC:", label), Paragraph((f"Yes — {_mlc_no}" if _mlc_no else "Yes") if rel.get('is_mlc') else "No", value),
             Paragraph("Mortuary Slot:", label), Paragraph(rv('mortuary_slot', '—'), value)],
        ]
        _rel_aadhaar = _aadhaar_display(rel)
        if _rel_aadhaar:
            meta.append([
                Paragraph("Aadhaar:", label), Paragraph(_rel_aadhaar, value),
                Paragraph("", label), Paragraph("", value),
            ])
        t = Table(meta, colWidths=[page_width*0.18, page_width*0.32, page_width*0.18, page_width*0.32])
        t.setStyle(_table_style([('VALIGN', (0,0), (-1,-1), 'TOP'), ('BOTTOMPADDING', (0,0), (-1,-1), 4)]))
        elements.append(t)

        elements.append(Paragraph("MORTUARY / EMBALMING / POST-MORTEM", heading))
        m = [
            [Paragraph("Body in mortuary:", label), Paragraph(_fmt_system_dt(rel.get('body_in_at') or '', fmt="%d/%m/%Y %H:%M", empty="—"), value),
             Paragraph("Body out:", label), Paragraph(_fmt_system_dt(rel.get('body_out_at') or '', fmt="%d/%m/%Y %H:%M", empty="—"), value)],
            [Paragraph("Embalming:", label), Paragraph((f"Done — {rv('embalmed_by')}" if rv('embalmed_by') else "Done") if rel.get('embalming_done') else "Not done", value),
             Paragraph("Embalmed at:", label), Paragraph(_fmt_system_dt(rel.get('embalming_at') or '', fmt="%d/%m/%Y %H:%M", empty="—"), value)],
            [Paragraph("Post-mortem:", label),
             Paragraph(("Required @ " + rv('pm_hospital', '—')) if rel.get('post_mortem_required') else "Not required", value),
             Paragraph("PM completed:", label), Paragraph(_fmt_system_dt(rel.get('pm_completed_at') or '', fmt="%d/%m/%Y %H:%M", empty="—"), value)],
            [Paragraph("PM Doctor:", label), Paragraph(rv('pm_doctor', '—'), value),
             Paragraph("PM Report No.:", label), Paragraph(rv('pm_report_number', '—'), value)],
            [Paragraph("Police NOC:", label),
             Paragraph(("Received #" + rv('police_noc_number')) if rel.get('police_noc_received') else "Not received", value),
             Paragraph("NOC at:", label), Paragraph(_fmt_system_dt(rel.get('police_noc_received_at') or '', fmt="%d/%m/%Y %H:%M", empty="—"), value)],
        ]
        tm = Table(m, colWidths=[page_width*0.18, page_width*0.32, page_width*0.18, page_width*0.32])
        tm.setStyle(_table_style([('VALIGN', (0,0), (-1,-1), 'TOP'), ('BOTTOMPADDING', (0,0), (-1,-1), 4)]))
        elements.append(tm)

        elements.append(Paragraph("RELEASED TO", heading))
        r = [
            [Paragraph("Name:", label), Paragraph(rv('released_to_name'), value),
             Paragraph("Relationship:", label), Paragraph(rv('released_to_relationship'), value)],
            [Paragraph("Phone:", label), Paragraph(rv('released_to_phone', '—'), value),
             Paragraph("ID Proof:", label),
             Paragraph(" — ".join(p for p in (
                 _esc(str(rel.get('released_to_id_proof_type') or '').replace('_', ' ').title()),
                 rv('released_to_id_proof_number'),
             ) if p) or '—', value)],
            [Paragraph("Address:", label), Paragraph(rv('released_to_address', '—'), value),
             Paragraph("Released at:", label), Paragraph(_fmt_system_dt(rel.get('body_released_at') or '', fmt="%d/%m/%Y %H:%M", empty="—"), value)],
        ]
        tr = Table(r, colWidths=[page_width*0.18, page_width*0.32, page_width*0.18, page_width*0.32])
        tr.setStyle(_table_style([('VALIGN', (0,0), (-1,-1), 'TOP'), ('BOTTOMPADDING', (0,0), (-1,-1), 4)]))
        elements.append(tr)

        if rv('witness_name') or rv('witness_phone') or rv('witness_id_proof'):
            elements.append(Paragraph("WITNESS", heading))
            w = [
                [Paragraph("Name:", label), Paragraph(rv('witness_name', '—'), value),
                 Paragraph("Phone:", label), Paragraph(rv('witness_phone', '—'), value)],
                [Paragraph("ID Proof:", label), Paragraph(rv('witness_id_proof', '—'), value), '', ''],
            ]
            tw = Table(w, colWidths=[page_width*0.18, page_width*0.32, page_width*0.18, page_width*0.32])
            tw.setStyle(_table_style([('VALIGN', (0,0), (-1,-1), 'TOP'), ('BOTTOMPADDING', (0,0), (-1,-1), 4),
                                      ('SPAN', (1, 1), (3, 1))]))
            elements.append(tw)

        _transport = _esc(rel.get('transport_details'))
        if _transport:
            elements.append(Paragraph("TRANSPORT", heading))
            elements.append(Paragraph(_transport, body))

        _rel_notes = _esc(rel.get('notes'))
        if _rel_notes:
            elements.append(Paragraph("NOTES", heading))
            elements.append(Paragraph(_rel_notes, body))

        elements.append(Paragraph("DECLARATION", heading))
        elements.append(Paragraph(
            "I, the undersigned, hereby acknowledge receipt of the deceased's body in good condition. "
            "I have verified the identity of the deceased and confirm my relationship as stated above. "
            "I take full responsibility for further arrangements and absolve the hospital of any further "
            "claims regarding custody of the body.", body))

        # Signature blocks
        elements.append(_spacer(1, 24))
        sig = Table([
            [Paragraph("Receiver Signature", label), Paragraph("Witness Signature", label), Paragraph("Hospital Authority", label)],
            [Paragraph("Name: ___________________", value), Paragraph("Name: ___________________", value), Paragraph("Name: ___________________", value)],
            [Paragraph("Date / Time: __________", value), Paragraph("Phone: __________________", value), Paragraph("Designation: __________", value)],
        ], colWidths=[page_width*0.34, page_width*0.33, page_width*0.33])
        sig.setStyle(_table_style([('VALIGN', (0,0), (-1,-1), 'TOP'), ('BOTTOMPADDING', (0,0), (-1,-1), 12)]))
        elements.append(sig)

        elements.append(_spacer(1, 12))
        elements.append(Paragraph(
            f"Generated on {_generated_on('%d/%m/%Y at %H:%M')}",
            _paragraph_style('F', parent=self.styles['Normal'], fontSize=8, alignment=1)))
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer


    # ========================================================================
    # Pharmacy PDFs (Section I)
    # ========================================================================

    def _pharmacy_header(self, elements, hospital_info, include_header, title, page_width,
                         letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT):
        """Header for pharmacy PDFs. Mirrors generate_bill_pdf — logo on the
        left, hospital name/address/contact stacked to the right, divider, then
        the receipt title."""
        title_style = _paragraph_style('PhTitle', parent=self.styles['Title'],
            fontSize=15, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=2)
        sub_style = _paragraph_style('PhSub', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica',
            textColor=colors.black, spaceAfter=2)
        receipt_title = _paragraph_style('PhReceipt', parent=self.styles['Normal'],
            fontSize=12, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=4)

        if include_header:
            logo_path = hospital_info.get('logo_url', '')
            uploads_base = _get_uploads_base()
            has_logo = False
            full_logo_path = ''
            if logo_path:
                relative = logo_path.lstrip('/')
                if relative.startswith('uploads/'):
                    relative = relative[len('uploads/'):]
                full_logo_path = os.path.join(uploads_base, relative)
                has_logo = os.path.exists(full_logo_path)

            name = str(hospital_info.get('name') or 'PHARMACY').upper()
            header_text_elems = [Paragraph(_esc(name), title_style)]
            sub = hospital_info.get('hospital_subname')
            if sub:
                header_text_elems.append(Paragraph(_esc(sub), sub_style))
            addr = hospital_info.get('address')
            if addr:
                header_text_elems.append(Paragraph(_esc(addr), sub_style))
            contact_parts = []
            if hospital_info.get('email'):
                contact_parts.append(f"Email: {_esc(hospital_info['email'])}")
            if hospital_info.get('phone'):
                contact_parts.append(f"Phone: {_esc(hospital_info['phone'])}")
            if contact_parts:
                header_text_elems.append(Paragraph("  |  ".join(contact_parts), sub_style))

            if has_logo:
                try:
                    logo_img = Image(full_logo_path, width=60, height=60)
                    logo_img.hAlign = 'CENTER'
                    header_table = Table([[logo_img, header_text_elems]],
                                         colWidths=[75, page_width - 75])
                    header_table.setStyle(_table_style([
                        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                        ('LEFTPADDING', (0, 0), (-1, -1), 0),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                        ('TOPPADDING', (0, 0), (-1, -1), 0),
                        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
                    ]))
                    elements.append(header_table)
                except Exception:
                    for el in header_text_elems:
                        elements.append(el)
            else:
                for el in header_text_elems:
                    elements.append(el)

            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))  # leave room for pre-printed letterhead

        elements.append(_spacer(1, 4))
        elements.append(Paragraph(title, receipt_title))
        elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        elements.append(_spacer(1, 6))

    @staticmethod
    def _fit_cell_style(text, width, style, min_size=4.5):
        """`style`, or a smaller copy so unbroken `text` (batch codes) fits
        on one line of a `width`-wide cell instead of splitting mid-code."""
        from reportlab.pdfbase.pdfmetrics import stringWidth
        text = str(text or '')
        size = float(style.fontSize)
        if not text or ' ' in text.strip():
            return style
        avail = max(1.0, width - 2.5)
        try:
            needed = stringWidth(text, style.fontName, size)
        except Exception:
            return style
        if needed <= avail:
            return style
        new_size = max(min_size, size * avail / needed)
        return _paragraph_style(f'{style.name}Fit{new_size:.2f}', parent=style,
                                fontSize=new_size, leading=max(new_size * 1.2, 1))

    @staticmethod
    def _items_table_with_tail(rows, col_widths, style_cmds, tail, keep_rows=1):
        """Items table whose last `keep_rows` item rows, plus the `tail`
        flowables (totals, footer), are never split across pages.

        The tail goes in as full-width spanned rows guarded by NOSPLIT, so
        the totals/signature block can't land alone on a page and the
        continuation page repeats the column header (repeatRows=1). Row
        index -1 in `style_cmds` means "last item row".
        """
        ncols = len(col_widths)
        last_item = len(rows) - 1
        data = [list(r) for r in rows]
        start_tail = len(data)
        if tail:
            # One spanned row holding the whole tail: separate rows would
            # each get the 12pt minimum height of the empty filler cells.
            data.append([list(tail)] + [''] * (ncols - 1))

        def _fix(coord):
            c, r = coord
            return (c, last_item if r == -1 else r)

        cmds = []
        for cmd in style_cmds:
            cmds.append((cmd[0], _fix(cmd[1]), _fix(cmd[2]), *cmd[3:]))
        for r in range(start_tail, len(data)):
            cmds.extend([
                ('SPAN', (0, r), (-1, r)),
                ('ALIGN', (0, r), (-1, r), 'LEFT'),
                ('LEFTPADDING', (0, r), (-1, r), 0),
                ('RIGHTPADDING', (0, r), (-1, r), 0),
                ('TOPPADDING', (0, r), (-1, r), 0),
                ('BOTTOMPADDING', (0, r), (-1, r), 0),
            ])
        if len(data) > start_tail:
            first_keep = max(1, start_tail - keep_rows)
            cmds.append(('NOSPLIT', (0, first_keep), (-1, -1)))
        tbl = Table(data, colWidths=col_widths, repeatRows=1)
        tbl.setStyle(_table_style(cmds))
        return tbl

    def generate_pharmacy_sale_invoice_pdf(self, sale_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Retail-style cash/credit pharmacy bill (reference layout).

        Expected `sale_data` keys (enriched by sale_invoice_pdf route):
          sale_number, sale_date, payment_type, status, sales_type, category,
          patient_name, doctor_name, uhid, opno, ipno (printed as Admission ID),
          items: [{medicine_name, manufacturer, schedule, batch_number,
                   expiry_date, hsn_code, sgst_pct, cgst_pct, quantity/qty_display,
                   rate, line_total}],
          sgst_tax, cgst_tax, total_amt, net_amt, paid_amt,
          prepared_by, printed_by, discount_total, void_reason
        """
        buffer = BytesIO()
        page = landscape(A5)
        doc = _doc_template(buffer, pagesize=page,
            rightMargin=18, leftMargin=18, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(16, footer_gap_pt))
        elements = []
        page_width = page[0] - 36

        is_voided = (sale_data.get('status') == 'voided')
        watermark = "VOIDED" if is_voided else None

        cell = _paragraph_style('PhBillC', parent=self.styles['Normal'], fontSize=6.5,
            fontName='Helvetica', textColor=colors.black, leading=7.5)
        cell_sm = _paragraph_style('PhBillSm', parent=cell, fontSize=6, leading=7)
        header_p = _paragraph_style('PhBillH', parent=cell_sm, fontName='Helvetica-Bold')
        center_title = _paragraph_style('PhBillTitle', parent=self.styles['Normal'],
            fontSize=11, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=1)
        center_sub = _paragraph_style('PhBillSub', parent=self.styles['Normal'],
            fontSize=7, alignment=1, fontName='Helvetica',
            textColor=colors.black, spaceAfter=0)
        center_bill = _paragraph_style('PhBillType', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=1)

        def esc(v):
            return _escape_pdf_inline(v if v is not None else '')

        def lv(label, value):
            return Paragraph(f"<b>{esc(label)} :</b> {esc(value)}", cell)

        # ── Header (pharmacy letterhead + CASH/CREDIT BILL + GSTIN + D.L. No) ─
        gstin = hospital_info.get('gstin') or ''
        dl_no = (hospital_info.get('drug_license_number') or '').strip()

        def reg_line(always_gstin):
            parts = []
            # Keep the legacy "GSTINNO :" placeholder only when nothing else
            # would show on this line.
            if gstin or (always_gstin and not dl_no):
                parts.append(f"GSTINNO : {esc(gstin)}")
            if dl_no:
                parts.append(f"D.L. No : {esc(dl_no)}")
            return "&nbsp;&nbsp;|&nbsp;&nbsp;".join(parts)

        if include_header:
            name = (hospital_info.get('name') or 'PHARMACY').upper()
            elements.append(Paragraph(esc(name), center_title))
            addr = hospital_info.get('address')
            if addr:
                elements.append(Paragraph(_esc(addr), center_sub))
            phone = hospital_info.get('phone')
            if phone:
                elements.append(Paragraph(f"Phone No : {esc(phone)}", center_sub))
            elements.append(_spacer(1, 1))
            elements.append(Paragraph("<u>CASH/CREDIT BILL</u>", center_bill))
            elements.append(Paragraph(reg_line(True), center_sub))
            elements.append(_spacer(1, 2))
            elements.append(_hr_flowable(width="100%", thickness=0.75, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))
            elements.append(Paragraph("<u>CASH/CREDIT BILL</u>", center_bill))
            line = reg_line(False)
            if line:
                elements.append(Paragraph(line, center_sub))
            elements.append(_hr_flowable(width="100%", thickness=0.75, color=colors.black))

        elements.append(_spacer(1, 2))

        # ── Meta: Patient / UHID / Bill No ────────────────────────────────
        sd_str = _fmt_bill_date(sale_data.get('sale_date'), empty="")

        left_w = page_width * 0.38
        mid_w = page_width * 0.24
        right_w = page_width * 0.38
        meta_rows = [
            [lv("Patient Name", sale_data.get('patient_name') or ''),
             lv("UHID", sale_data.get('uhid') or ''),
             lv("Bill No", sale_data.get('sale_number') or '')],
            [lv("Sales Type", sale_data.get('sales_type') or 'OP Sales'),
             Paragraph('', cell),
             lv("Bill Date", sd_str)],
            [lv("Opno", sale_data.get('opno') if sale_data.get('opno') is not None else '0'),
             Paragraph('', cell),
             lv("Admission ID", sale_data.get('ipno') if sale_data.get('ipno') not in (None, '', '0') else '—')],
            [lv("Doctor Name", sale_data.get('doctor_name') or ''),
             Paragraph('', cell),
             lv("Category", sale_data.get('category') or (sale_data.get('payment_type') or 'CASH').upper())],
        ]
        meta = Table(meta_rows, colWidths=[left_w, mid_w, right_w])
        meta.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), 1),
            ('RIGHTPADDING', (0, 0), (-1, -1), 1),
            ('TOPPADDING', (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
        ]))
        elements.append(meta)
        elements.append(_spacer(1, 2))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 2))

        # ── Items: 12 columns matching reference ─────────────────────────
        # SNo | Medicine Name | Manufacturer | Sch | Batchno | Exp.Date |
        # Hsn | SGST% | CGST% | Qty | Price | Total Amt
        # Batch gets room for codes like "BATCH-2026-000123" on one line.
        col_ws = [18, 104, 54, 20, 66, 36, 34, 28, 28, 30, 40, 50]
        # Scale if sum != page_width
        col_sum = sum(col_ws)
        if abs(col_sum - page_width) > 0.5:
            scale = page_width / col_sum
            col_ws = [w * scale for w in col_ws]

        rows = [[
            Paragraph("SNo", header_p),
            Paragraph("Medicine Name", header_p),
            Paragraph("Manufacturer", header_p),
            Paragraph("Sch", header_p),
            Paragraph("Batchno", header_p),
            Paragraph("Exp.Date", header_p),
            Paragraph("Hsn", header_p),
            Paragraph("SGST%", header_p),
            Paragraph("CGST%", header_p),
            Paragraph("Qty", header_p),
            Paragraph("Price", header_p),
            Paragraph("Total Amt", header_p),
        ]]

        def _fmt_exp(val):
            if not val:
                return ''
            try:
                if isinstance(val, str):
                    # ISO date or datetime
                    raw = val[:10]
                    dt = datetime.strptime(raw, '%Y-%m-%d')
                else:
                    dt = val
                return dt.strftime('%b-%Y')
            except Exception:
                return str(val)[:8]

        for i, it in enumerate(sale_data.get('items') or [], start=1):
            qty_text = it.get('qty_display') or f"{_num(it.get('quantity')):g}"
            sgst = _num(it.get('sgst_pct'))
            cgst = _num(it.get('cgst_pct'))
            # If only combined tax_pct is present, split evenly for display
            if not sgst and not cgst and _num(it.get('tax_pct')):
                half = _num(it.get('tax_pct')) / 2.0
                sgst = cgst = half
            batch = str(it.get('batch_number') or '')
            rows.append([
                Paragraph(str(i), cell_sm),
                Paragraph(esc(it.get('medicine_name') or ''), cell_sm),
                Paragraph(esc(it.get('manufacturer') or ''), cell_sm),
                Paragraph(esc(it.get('schedule') or ''), cell_sm),
                Paragraph(esc(batch), self._fit_cell_style(batch, col_ws[4], cell_sm)),
                Paragraph(esc(_fmt_exp(it.get('expiry_date'))), cell_sm),
                Paragraph(esc(it.get('hsn_code') or ''), cell_sm),
                Paragraph(f"{sgst:g}", cell_sm),
                Paragraph(f"{cgst:g}", cell_sm),
                Paragraph(esc(qty_text), cell_sm),
                Paragraph(f"{_num(it.get('rate')):.2f}", cell_sm),
                Paragraph(f"{_num(it.get('line_total')):.2f}", cell_sm),
            ])

        items_style = [
            ('LINEABOVE', (0, 0), (-1, 0), 0.5, colors.black),
            ('LINEBELOW', (0, 0), (-1, 0), 0.5, colors.black),
            ('LINEBELOW', (0, -1), (-1, -1), 0.5, colors.black),
            ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
            ('ALIGN', (0, 1), (0, -1), 'CENTER'),
            ('ALIGN', (7, 1), (-1, -1), 'RIGHT'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('LEFTPADDING', (0, 0), (-1, -1), 1),
            ('RIGHTPADDING', (0, 0), (-1, -1), 1),
            ('TOPPADDING', (0, 0), (-1, -1), 0.5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 0.5),
        ]
        # Totals + terms/signature are attached to the items table below so
        # they never land alone on a page.
        tail = [_spacer(1, 3)]

        # ── Totals: SGST/CGST left; Total/Net/Paid right ──────────────────
        sgst_tax = _num(sale_data.get('sgst_tax'))
        cgst_tax = _num(sale_data.get('cgst_tax'))
        total_amt = _num(sale_data.get('total_amt') if sale_data.get('total_amt') is not None
                         else sale_data.get('grand_total'))
        net_amt = _num(sale_data.get('net_amt') if sale_data.get('net_amt') is not None
                       else sale_data.get('grand_total'))
        paid_amt = _num(sale_data.get('paid_amt')) if sale_data.get('paid_amt') is not None else net_amt
        prepared = sale_data.get('prepared_by') or 'PHARMACY'
        printed = sale_data.get('printed_by') or prepared

        left_tot = [
            Paragraph(f"<b>SGST TAX :</b> {sgst_tax:.2f}", cell),
            Paragraph(f"<b>CGST TAX :</b> {cgst_tax:.2f}", cell),
            _spacer(1, 2),
            Paragraph(f"<b>Prepared By :</b> {esc(prepared)}", cell),
            Paragraph(f"<b>Printed By :</b> {esc(printed)}", cell),
        ]
        right_lines = []
        disc = _num(sale_data.get('discount_total'))
        if disc > 0:
            right_lines.append(Paragraph(f"<b>Discount :</b> {disc:.2f}", cell))
        right_lines.extend([
            Paragraph(f"<b>Total Amt :</b> {total_amt:.2f}", cell),
            Paragraph(f"<b>Net Amt :</b> {net_amt:.2f}", cell),
            Paragraph(f"<b>Paid Amt :</b> {paid_amt:.2f}", cell),
        ])
        try:
            _ph_bal = float(sale_data.get('balance_due') or 0)
        except (TypeError, ValueError):
            _ph_bal = 0.0
        if _ph_bal > 0.005:
            right_lines.append(Paragraph(f"<b>Balance :</b> {_ph_bal:.2f}", cell))
        tot_tbl = Table(
            [[left_tot, right_lines]],
            colWidths=[page_width * 0.55, page_width * 0.45],
        )
        tot_tbl.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
            ('LEFTPADDING', (0, 0), (-1, -1), 1),
            ('RIGHTPADDING', (0, 0), (-1, -1), 1),
            ('TOPPADDING', (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
        ]))
        tail.append(tot_tbl)

        # Long free text stays outside the unsplittable tail (a table row
        # can't break across pages).
        after_tail = []
        if is_voided:
            void_p = Paragraph(
                f"<i>VOIDED — {_esc(sale_data.get('void_reason'), empty='no reason recorded')}</i>",
                _paragraph_style('PhVoid', parent=cell, fontSize=8, leading=10, textColor=colors.red),
            )
            short = len(str(sale_data.get('void_reason') or '')) <= 300
            (tail if short else after_tail).extend([_spacer(1, 3), void_p])

        foot_block = [_spacer(1, 3),
                      _hr_flowable(width="100%", thickness=0.5, color=colors.black),
                      _spacer(1, 2)]

        # ── Footer: Terms | *bill* | Signature ────────────────────────────
        terms_style = _paragraph_style('PhTerms', parent=cell, fontSize=6, leading=7)
        terms = Paragraph(
            "<b>Terms and Conditions:</b><br/>"
            "* Goods once sold will be Exchanged with in one week only.<br/>"
            "* Loose tablets will not be taken back.<br/>"
            "* No cash Returns.",
            terms_style,
        )
        bill_star = Paragraph(
            f"*{esc(sale_data.get('sale_number') or '')}*",
            _paragraph_style('PhBillStar', parent=cell, alignment=1, fontSize=7, leading=8.5),
        )
        sig = Paragraph(
            "<br/>Signature",
            _paragraph_style('PhSig', parent=cell, alignment=2, fontSize=7, leading=8.5),
        )
        foot = Table(
            [[terms, bill_star, sig]],
            colWidths=[page_width * 0.52, page_width * 0.24, page_width * 0.24],
        )
        foot.setStyle(_table_style([
            ('BOX', (0, 0), (-1, -1), 0.5, colors.black),
            ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
            ('LEFTPADDING', (0, 0), (-1, -1), 2),
            ('RIGHTPADDING', (0, 0), (-1, -1), 2),
            ('TOPPADDING', (0, 0), (-1, -1), 2),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ]))
        if after_tail:
            from reportlab.platypus import KeepTogether
            elements.append(self._items_table_with_tail(rows, col_ws, items_style, tail))
            elements.extend(after_tail)
            elements.append(KeepTogether(foot_block + [foot]))
        else:
            elements.append(self._items_table_with_tail(
                rows, col_ws, items_style, tail + foot_block + [foot]))

        _finalize(doc, elements, hospital_info, watermark=watermark)
        buffer.seek(0)
        return buffer

    def generate_pharmacy_purchase_pdf(self, purchase_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """GRN / purchase receipt — retail layout matching the pharmacy sale invoice.

        Expected `purchase_data` keys (enriched by purchase_pdf route):
          purchase_number, entry_date, bill_date, supplier_name, supplier_gstin,
          invoice_number, payment_type, purchase_type, status, store_name,
          items: [{medicine_name, manufacturer, schedule, batch_number,
                   expiry_date, hsn_code, sgst_pct, cgst_pct, quantity,
                   free_quantity, qty_display, purchase_rate, mrp,
                   discount_pct, line_total}],
          sgst_tax, cgst_tax, igst_tax, subtotal, total_discount, bill_discount_amount,
          total_tax, total_amt, net_amt, prepared_by, printed_by, notes,
          revoke_reason,
          gst_treatment ('intra' CGST+SGST | 'inter' IGST | 'none' — no GST
          columns or totals, for unregistered/composition suppliers),
          supplier_gst_type ('Registered' / 'Unregistered' / 'Composition')
        """
        buffer = BytesIO()
        page = landscape(A5)
        doc = _doc_template(buffer, pagesize=page,
            rightMargin=18, leftMargin=18, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(16, footer_gap_pt))
        elements = []
        page_width = page[0] - 36

        status = (purchase_data.get('status') or '').lower()
        watermark = None
        if status == 'draft':
            watermark = "DRAFT"
        elif status in ('revoked', 'revoked_partial'):
            watermark = "REVOKED"

        cell = _paragraph_style('PhPurchC', parent=self.styles['Normal'], fontSize=6.5,
            fontName='Helvetica', textColor=colors.black, leading=7.5)
        cell_sm = _paragraph_style('PhPurchSm', parent=cell, fontSize=6, leading=7)
        header_p = _paragraph_style('PhPurchH', parent=cell_sm, fontName='Helvetica-Bold')
        center_title = _paragraph_style('PhPurchTitle', parent=self.styles['Normal'],
            fontSize=11, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=1)
        center_sub = _paragraph_style('PhPurchSub', parent=self.styles['Normal'],
            fontSize=7, alignment=1, fontName='Helvetica',
            textColor=colors.black, spaceAfter=0)
        center_bill = _paragraph_style('PhPurchType', parent=self.styles['Normal'],
            fontSize=8, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=1)

        def esc(v):
            return _escape_pdf_inline(v if v is not None else '')

        def lv(label, value):
            return Paragraph(f"<b>{esc(label)} :</b> {esc(value)}", cell)

        gst_treatment = (purchase_data.get('gst_treatment') or 'intra').lower()
        supplier_gst_type = purchase_data.get('supplier_gst_type') or ''
        if gst_treatment == 'none':
            gst_type_label = f"{supplier_gst_type or 'Unregistered'} (No GST)"
        elif gst_treatment == 'inter':
            gst_type_label = f"{supplier_gst_type or 'Registered'} · IGST"
        else:
            gst_type_label = f"{supplier_gst_type or 'Registered'} · CGST+SGST"

        # ── Header (pharmacy letterhead + PURCHASE / GOODS RECEIPT + GSTIN) ─
        if include_header:
            name = (hospital_info.get('name') or 'PHARMACY').upper()
            elements.append(Paragraph(esc(name), center_title))
            addr = hospital_info.get('address')
            if addr:
                elements.append(Paragraph(_esc(addr), center_sub))
            phone = hospital_info.get('phone')
            if phone:
                elements.append(Paragraph(f"Phone No : {esc(phone)}", center_sub))
            elements.append(_spacer(1, 1))
            elements.append(Paragraph("<u>PURCHASE / GOODS RECEIPT</u>", center_bill))
            gstin = hospital_info.get('gstin') or ''
            elements.append(Paragraph(f"GSTINNO : {esc(gstin)}", center_sub))
            elements.append(_spacer(1, 2))
            elements.append(_hr_flowable(width="100%", thickness=0.75, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt))
            elements.append(Paragraph("<u>PURCHASE / GOODS RECEIPT</u>", center_bill))
            gstin = hospital_info.get('gstin') or ''
            if gstin:
                elements.append(Paragraph(f"GSTINNO : {esc(gstin)}", center_sub))
            elements.append(_hr_flowable(width="100%", thickness=0.75, color=colors.black))

        elements.append(_spacer(1, 2))

        # ── Meta: Supplier / invoice / purchase # ───────────────────────────
        entry_str = _fmt_bill_date(purchase_data.get('entry_date'), empty="")
        bill_str = _fmt_bill_date(purchase_data.get('bill_date'), empty="") or entry_str

        left_w = page_width * 0.38
        mid_w = page_width * 0.24
        right_w = page_width * 0.38
        meta_rows = [
            [lv("Supplier Name", purchase_data.get('supplier_name') or ''),
             lv("Supplier GSTIN", purchase_data.get('supplier_gstin') or ''),
             lv("Purchase No", purchase_data.get('purchase_number') or '')],
            [lv("Invoice No", purchase_data.get('invoice_number') or ''),
             lv("Bill Date", bill_str),
             lv("Entry Date", entry_str)],
            [lv("Payment Type", (purchase_data.get('payment_type') or 'CASH').upper()),
             lv("Purchase Type", purchase_data.get('purchase_type') or '—'),
             lv("Status", (purchase_data.get('status') or '—').upper())],
            [lv("Store", purchase_data.get('store_name') or ''),
             lv("Tax Mode", (purchase_data.get('tax_mode') or 'exclusive').upper())
             if gst_treatment != 'none' else Paragraph('', cell),
             lv("Supplier GST", gst_type_label)],
        ]
        meta = Table(meta_rows, colWidths=[left_w, mid_w, right_w])
        meta.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), 1),
            ('RIGHTPADDING', (0, 0), (-1, -1), 1),
            ('TOPPADDING', (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
        ]))
        elements.append(meta)
        elements.append(_spacer(1, 2))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 2))

        # ── Items: matches the sale invoice; GST % columns follow the
        # supplier's GST treatment (SGST%+CGST% / IGST% / none) ───────────
        if gst_treatment == 'none':
            gst_cols = []
        elif gst_treatment == 'inter':
            gst_cols = [("IGST%", 28)]
        else:
            gst_cols = [("SGST%", 28), ("CGST%", 28)]
        name_w = 104 + (56 - sum(w for _, w in gst_cols))
        # Batch wide enough for "BATCH-2026-000123" on one line.
        col_ws = [18, name_w, 54, 20, 66, 36, 34] + [w for _, w in gst_cols] + [30, 40, 50]
        col_sum = sum(col_ws)
        if abs(col_sum - page_width) > 0.5:
            scale = page_width / col_sum
            col_ws = [w * scale for w in col_ws]
        first_num_col = 7  # GST % (if any), Qty, P-Rate, Total are right-aligned

        rows = [[
            Paragraph("SNo", header_p),
            Paragraph("Medicine Name", header_p),
            Paragraph("Manufacturer", header_p),
            Paragraph("Sch", header_p),
            Paragraph("Batchno", header_p),
            Paragraph("Exp.Date", header_p),
            Paragraph("Hsn", header_p),
            *[Paragraph(label, header_p) for label, _ in gst_cols],
            Paragraph("Qty", header_p),
            Paragraph("P-Rate", header_p),
            Paragraph("Total Amt", header_p),
        ]]

        def _fmt_exp(val):
            if not val:
                return ''
            try:
                if isinstance(val, str):
                    raw = val[:10]
                    dt = datetime.strptime(raw, '%Y-%m-%d')
                else:
                    dt = val
                return dt.strftime('%b-%Y')
            except Exception:
                return str(val)[:8]

        for i, it in enumerate(purchase_data.get('items') or [], start=1):
            qty_text = it.get('qty_display')
            if not qty_text:
                qty = _num(it.get('quantity'))
                free = _num(it.get('free_quantity'))
                qty_text = f"{qty:g}+{free:g}" if free > 0 else f"{qty:g}"
            sgst = _num(it.get('sgst_pct'))
            cgst = _num(it.get('cgst_pct'))
            igst = _num(it.get('igst_pct')) or (sgst + cgst)
            if gst_treatment == 'none':
                gst_cells = []
            elif gst_treatment == 'inter':
                gst_cells = [Paragraph(f"{igst:g}", cell_sm)]
            else:
                gst_cells = [Paragraph(f"{sgst:g}", cell_sm), Paragraph(f"{cgst:g}", cell_sm)]
            rate = _num(it.get('purchase_rate') or it.get('rate'))
            batch = str(it.get('batch_number') or '')
            rows.append([
                Paragraph(str(i), cell_sm),
                Paragraph(esc(it.get('medicine_name') or ''), cell_sm),
                Paragraph(esc(it.get('manufacturer') or ''), cell_sm),
                Paragraph(esc(it.get('schedule') or ''), cell_sm),
                Paragraph(esc(batch), self._fit_cell_style(batch, col_ws[4], cell_sm)),
                Paragraph(esc(_fmt_exp(it.get('expiry_date'))), cell_sm),
                Paragraph(esc(it.get('hsn_code') or ''), cell_sm),
                *gst_cells,
                Paragraph(esc(qty_text), cell_sm),
                Paragraph(f"{rate:.2f}", cell_sm),
                Paragraph(f"{_num(it.get('line_total')):.2f}", cell_sm),
            ])

        items_style = [
            ('LINEABOVE', (0, 0), (-1, 0), 0.5, colors.black),
            ('LINEBELOW', (0, 0), (-1, 0), 0.5, colors.black),
            ('LINEBELOW', (0, -1), (-1, -1), 0.5, colors.black),
            ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
            ('ALIGN', (0, 1), (0, -1), 'CENTER'),
            ('ALIGN', (first_num_col, 1), (-1, -1), 'RIGHT'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('LEFTPADDING', (0, 0), (-1, -1), 1),
            ('RIGHTPADDING', (0, 0), (-1, -1), 1),
            ('TOPPADDING', (0, 0), (-1, -1), 0.5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 0.5),
        ]
        # Totals + terms/signature ride on the items table (see sale invoice).
        tail = [_spacer(1, 3)]

        # ── Totals: SGST/CGST left; discounts + grand total right ─────────
        sgst_tax = _num(purchase_data.get('sgst_tax'))
        cgst_tax = _num(purchase_data.get('cgst_tax'))
        total_amt = _num(purchase_data.get('total_amt') if purchase_data.get('total_amt') is not None
                         else purchase_data.get('subtotal'))
        net_amt = _num(purchase_data.get('net_amt') if purchase_data.get('net_amt') is not None
                       else purchase_data.get('grand_total'))
        prepared = purchase_data.get('prepared_by') or 'PHARMACY'
        printed = purchase_data.get('printed_by') or prepared

        bill_disc = _num(purchase_data.get('bill_discount_amount'))
        line_disc = max(0.0, _num(purchase_data.get('total_discount')) - bill_disc)

        igst_tax = _num(purchase_data.get('igst_tax'))
        if gst_treatment == 'none':
            gst_lines = [Paragraph(
                f"<i>GST not applicable — {esc((supplier_gst_type or 'unregistered').lower())} supplier</i>",
                cell,
            )]
        elif gst_treatment == 'inter':
            gst_lines = [Paragraph(f"<b>IGST TAX :</b> {igst_tax:.2f}", cell)]
        else:
            gst_lines = [
                Paragraph(f"<b>SGST TAX :</b> {sgst_tax:.2f}", cell),
                Paragraph(f"<b>CGST TAX :</b> {cgst_tax:.2f}", cell),
            ]
        left_tot = [
            *gst_lines,
            _spacer(1, 2),
            Paragraph(f"<b>Prepared By :</b> {esc(prepared)}", cell),
            Paragraph(f"<b>Printed By :</b> {esc(printed)}", cell),
        ]
        right_lines = [
            Paragraph(f"<b>Subtotal :</b> {_num(purchase_data.get('subtotal')):.2f}", cell),
        ]
        if line_disc > 0:
            right_lines.append(Paragraph(f"<b>Line Discount :</b> {line_disc:.2f}", cell))
        if bill_disc > 0:
            right_lines.append(Paragraph(f"<b>Bill Discount :</b> {bill_disc:.2f}", cell))
        total_tax = _num(purchase_data.get('total_tax'))
        if gst_treatment != 'none' and total_tax > 0 and (sgst_tax + cgst_tax + igst_tax) < 0.01:
            right_lines.append(Paragraph(f"<b>Tax :</b> {total_tax:.2f}", cell))
        right_lines.extend([
            Paragraph(f"<b>Total Amt :</b> {total_amt:.2f}", cell),
            Paragraph(f"<b>Net Amt :</b> {net_amt:.2f}", cell),
        ])
        tot_tbl = Table(
            [[left_tot, right_lines]],
            colWidths=[page_width * 0.55, page_width * 0.45],
        )
        tot_tbl.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
            ('LEFTPADDING', (0, 0), (-1, -1), 1),
            ('RIGHTPADDING', (0, 0), (-1, -1), 1),
            ('TOPPADDING', (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
        ]))
        tail.append(tot_tbl)

        # Free text joins the unsplittable tail only while short; a long
        # reason/notes would make a table row taller than the page.
        extra = []
        extra_len = 0
        if status in ('revoked', 'revoked_partial'):
            extra_len += len(str(purchase_data.get('revoke_reason') or ''))
            extra.extend([_spacer(1, 3), Paragraph(
                f"<i>REVOKED — {_esc(purchase_data.get('revoke_reason'), empty='no reason recorded')}</i>",
                _paragraph_style('PhPurchRev', parent=cell, fontSize=8, leading=10, textColor=colors.red),
            )])

        if purchase_data.get('notes'):
            extra_len += len(str(purchase_data.get('notes') or ''))
            extra.extend([_spacer(1, 2), Paragraph(
                f"<b>Notes :</b> {_esc(purchase_data.get('notes'))}",
                _paragraph_style('PhPurchNotes', parent=cell, fontSize=6.5, leading=8),
            )])
        after_tail = []
        (tail if extra_len <= 300 else after_tail).extend(extra)

        foot_block = [_spacer(1, 3),
                      _hr_flowable(width="100%", thickness=0.5, color=colors.black),
                      _spacer(1, 2)]

        # ── Footer: Terms | *purchase#* | Signature ───────────────────────
        terms_style = _paragraph_style('PhPurchTerms', parent=cell, fontSize=6, leading=7)
        terms = Paragraph(
            "<b>Terms and Conditions:</b><br/>"
            "* Goods received in good condition and as per invoice.<br/>"
            "* Discrepancies must be reported within 24 hours.<br/>"
            "* Subject to local jurisdiction.",
            terms_style,
        )
        purch_star = Paragraph(
            f"*{esc(purchase_data.get('purchase_number') or '')}*",
            _paragraph_style('PhPurchStar', parent=cell, alignment=1, fontSize=7, leading=8.5),
        )
        sig = Paragraph(
            "<br/>Signature",
            _paragraph_style('PhPurchSig', parent=cell, alignment=2, fontSize=7, leading=8.5),
        )
        foot = Table(
            [[terms, purch_star, sig]],
            colWidths=[page_width * 0.52, page_width * 0.24, page_width * 0.24],
        )
        foot.setStyle(_table_style([
            ('BOX', (0, 0), (-1, -1), 0.5, colors.black),
            ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
            ('LEFTPADDING', (0, 0), (-1, -1), 2),
            ('RIGHTPADDING', (0, 0), (-1, -1), 2),
            ('TOPPADDING', (0, 0), (-1, -1), 2),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ]))
        if after_tail:
            from reportlab.platypus import KeepTogether
            elements.append(self._items_table_with_tail(rows, col_ws, items_style, tail))
            elements.extend(after_tail)
            elements.append(KeepTogether(foot_block + [foot]))
        else:
            elements.append(self._items_table_with_tail(
                rows, col_ws, items_style, tail + foot_block + [foot]))

        _finalize(doc, elements, hospital_info, watermark=watermark)
        buffer.seek(0)
        return buffer

    def generate_pharmacy_transfer_pdf(self, transfer_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Stock transfer receipt for master → satellite moves."""
        buffer = BytesIO()
        doc = _doc_template(buffer, pagesize=A4,
            rightMargin=30, leftMargin=30, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(20, footer_gap_pt))
        elements = []
        page_width = _usable_width(60)

        self._pharmacy_header(elements, hospital_info, include_header,
                              "STOCK TRANSFER", page_width, letterhead_gap_pt)

        cell = _paragraph_style('C', parent=self.styles['Normal'], fontSize=8,
            fontName='Helvetica', textColor=colors.black, leading=11)
        def lv(label, value):
            return Paragraph(f"<b>{label}:</b> {_esc(value)}", cell)

        meta_rows = [
            [lv("Transfer #", transfer_data.get('transfer_number') or '—'),
             lv("Date", _fmt_bill_date(transfer_data.get('entry_date'), empty="—") or '—'),
             lv("Status", str(transfer_data.get('status') or '—').upper())],
            [lv("From", transfer_data.get('from_store_name') or '—'),
             lv("To", transfer_data.get('to_store_name') or '—'),
             lv("Items", str(transfer_data.get('item_count') or len(transfer_data.get('items') or [])))],
        ]
        meta = Table(meta_rows, colWidths=[page_width / 3] * 3)
        meta.setStyle(_table_style([
            ('BOX', (0, 0), (-1, -1), 0.5, colors.black),
            ('INNERGRID', (0, 0), (-1, -1), 0.25, colors.grey),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]))
        elements.append(meta)
        elements.append(_spacer(1, 6))

        header_p = _paragraph_style('H', parent=cell, fontName='Helvetica-Bold')
        rows = [[Paragraph("#", header_p), Paragraph("Medicine", header_p),
                 Paragraph("Batch", header_p), Paragraph("Qty", header_p)]]
        for i, it in enumerate(transfer_data.get('items') or [], start=1):
            qty = it.get('quantity')
            rows.append([
                Paragraph(str(i), cell),
                Paragraph(_esc(it.get('medicine_name')), cell),
                Paragraph(_esc(it.get('batch_number')), cell),
                Paragraph(f"{qty:g}" if isinstance(qty, (int, float)) else _esc(qty), cell),
            ])
        tbl = Table(rows, colWidths=[page_width * 0.06, page_width * 0.44, page_width * 0.25, page_width * 0.25],
                    repeatRows=1)
        tbl.setStyle(_table_style([
            ('BOX', (0, 0), (-1, -1), 0.5, colors.black),
            ('INNERGRID', (0, 0), (-1, -1), 0.25, colors.grey),
            ('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey),
            ('ALIGN', (3, 1), (3, -1), 'RIGHT'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ]))
        elements.append(tbl)

        if transfer_data.get('notes'):
            elements.append(_spacer(1, 10))
            elements.append(Paragraph(f"<b>Notes:</b> {_esc(transfer_data['notes'])}",
                _paragraph_style('N', parent=cell, fontSize=8, leading=11)))

        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_pharmacy_dispense_slip_pdf(self, dispense_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Dispense slip — handed to the patient on Rx-linked dispensing.

        Expected keys: prescription_number, prescription_date, patient_name,
        doctor_name, lines: [{medicine_name, batch_number, quantity}],
        dispensed_by, notes
        """
        buffer = BytesIO()
        doc = _doc_template(buffer, pagesize=A4,
            rightMargin=30, leftMargin=30, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(20, footer_gap_pt))
        elements = []
        page_width = _usable_width(60)

        self._pharmacy_header(elements, hospital_info, include_header,
                              "DISPENSE SLIP", page_width, letterhead_gap_pt)

        cell = _paragraph_style('C', parent=self.styles['Normal'], fontSize=8,
            fontName='Helvetica', textColor=colors.black, leading=11)
        def lv(label, value):
            return Paragraph(f"<b>{label}:</b> {_esc(value)}", cell)

        meta_rows = [
            [lv("Rx #", dispense_data.get('prescription_number') or '—'),
             lv("Patient", dispense_data.get('patient_name') or '—')],
            [lv("Doctor", dispense_data.get('doctor_name') or '—'),
             lv("Dispensed by", dispense_data.get('dispensed_by') or '—')],
        ]
        if dispense_data.get('store_name'):
            meta_rows.append([lv("Store", dispense_data.get('store_name', '')),
                              Paragraph('', cell)])
        _meta_style = [
            ('BOX', (0, 0), (-1, -1), 0.5, colors.black),
            ('INNERGRID', (0, 0), (-1, -1), 0.25, colors.grey),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]
        _disp_addr = _patient_address_line(dispense_data)
        if _disp_addr:
            _row_idx = len(meta_rows)
            meta_rows.append([lv("Address", _disp_addr), ''])
            _meta_style.append(('SPAN', (0, _row_idx), (1, _row_idx)))
        meta = Table(meta_rows, colWidths=[page_width / 2] * 2)
        meta.setStyle(_table_style(_meta_style))
        elements.append(meta)
        elements.append(_spacer(1, 6))

        header_p = _paragraph_style('H', parent=cell, fontName='Helvetica-Bold')
        rows = [[
            Paragraph("#", header_p), Paragraph("Medicine", header_p),
            Paragraph("Batch", header_p), Paragraph("Quantity", header_p),
        ]]
        for i, ln in enumerate(dispense_data.get('lines') or [], start=1):
            qty = ln.get('quantity')
            rows.append([
                Paragraph(str(i), cell),
                Paragraph(_esc(ln.get('medicine_name')), cell),
                Paragraph(_esc(ln.get('batch_number'), empty='—'), cell),
                Paragraph(f"{qty:g}" if isinstance(qty, (int, float)) else _esc(qty, empty='0'), cell),
            ])
        # '#' wide enough for 3 digits; widths sum to page_width.
        tbl = Table(rows, colWidths=[28, page_width - 188, 80, 80], repeatRows=1)
        tbl.setStyle(_table_style([
            ('BOX', (0, 0), (-1, -1), 0.5, colors.black),
            ('INNERGRID', (0, 0), (-1, -1), 0.25, colors.grey),
            ('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey),
            ('ALIGN', (0, 1), (0, -1), 'CENTER'),
            ('ALIGN', (3, 1), (3, -1), 'RIGHT'),
            ('FONTSIZE', (0, 0), (-1, -1), 8),
        ]))
        elements.append(tbl)

        if dispense_data.get('notes'):
            elements.append(_spacer(1, 8))
            elements.append(Paragraph(f"<b>Notes:</b> {_esc(dispense_data['notes'])}",
                _paragraph_style('N', parent=cell, fontSize=8, leading=11)))

        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_narcotic_register_pdf(self, rows, period, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Narcotic / Schedule-H register for compliance.

        `rows` is a list of dicts with keys: sale_date, sale_number,
        medicine_name, quantity, batch_number, patient_name, patient_phone,
        doctor_name, schedule.
        `period` is a {from, to} dict (strings).
        """
        buffer = BytesIO()
        doc = _doc_template(buffer, pagesize=A4,
            rightMargin=20, leftMargin=20, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(20, footer_gap_pt))
        elements = []
        page_width = _usable_width(40)

        self._pharmacy_header(elements, hospital_info, include_header,
                              "NARCOTIC / SCHEDULE-H REGISTER", page_width, letterhead_gap_pt)

        cell = _paragraph_style('C', parent=self.styles['Normal'], fontSize=7,
            fontName='Helvetica', textColor=colors.black, leading=10)
        if period:
            elements.append(Paragraph(
                f"<b>Period:</b> {_esc(period.get('from'), empty='—')} to {_esc(period.get('to'), empty='—')} "
                f"&nbsp;&nbsp;&nbsp;<b>Entries:</b> {len(rows or [])}",
                _paragraph_style('P', parent=cell, fontSize=9)))
            elements.append(_spacer(1, 6))

        header_p = _paragraph_style('H', parent=cell, fontName='Helvetica-Bold')
        out = [[
            Paragraph("Date", header_p), Paragraph("Sale #", header_p),
            Paragraph("Medicine", header_p), Paragraph("Schedule", header_p),
            Paragraph("Qty", header_p), Paragraph("Batch", header_p),
            Paragraph("Patient", header_p), Paragraph("Phone", header_p),
            Paragraph("Doctor", header_p),
        ]]
        for r in rows or []:
            d_str = _fmt_bill_date(r.get('sale_date'), empty="")
            qty = r.get('quantity')
            out.append([
                Paragraph(_esc(d_str), cell),
                Paragraph(_esc(r.get('sale_number')), cell),
                Paragraph(_esc(r.get('medicine_name')), cell),
                Paragraph(_esc(str(r.get('schedule') or '').replace('_', ' ').title()), cell),
                Paragraph(f"{qty:g}" if isinstance(qty, (int, float)) else _esc(qty, empty='0'), cell),
                Paragraph(_esc(r.get('batch_number'), empty='—'), cell),
                Paragraph(_esc(r.get('patient_name'), empty='—'), cell),
                Paragraph(_esc(r.get('patient_phone'), empty='—'), cell),
                Paragraph(_esc(r.get('doctor_name'), empty='—'), cell),
            ])
        # Relative weights scaled to the page (the old fixed widths ran
        # ~45pt past the right margin on A4).
        weights = [60, 66, 92, 50, 28, 58, 82, 58, 70]
        col_ws = [page_width * w / sum(weights) for w in weights]
        tbl = Table(out, colWidths=col_ws, repeatRows=1)
        tbl.setStyle(_table_style([
            ('BOX', (0, 0), (-1, -1), 0.5, colors.black),
            ('INNERGRID', (0, 0), (-1, -1), 0.25, colors.grey),
            ('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey),
            ('ALIGN', (4, 1), (4, -1), 'RIGHT'),
            ('FONTSIZE', (0, 0), (-1, -1), 7),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ]))
        elements.append(tbl)
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer


    def generate_pharmacy_report_pdf(
        self, *, title: str, period: Optional[dict],
        columns: Optional[list] = None, rows: Optional[list] = None, hospital_info: dict,
        include_header: bool = True, letterhead_gap_pt: float = DEFAULT_LETTERHEAD_GAP_PT,
        footer_gap_pt: float = 0,
        meta: Optional[dict] = None,
        sections: Optional[list] = None,
    ):
        """Generic landscape tabular PDF for Phase-2 pharmacy reports.

        `columns` is a list of dicts: {key, label, align?, width?, formatter?}
          - key: the dict field on each row to pull
          - label: column header text
          - align: 'LEFT' (default) | 'RIGHT' | 'CENTER'
          - width: relative weight (any positive number); widths normalized to page
          - formatter: optional callable(value) -> str

        `period`: {from, to} strings shown in the sub-header. `meta`: optional
        extra dict of {label: value} pairs to render alongside the period.

        `sections`: optional list of {title?, columns, rows} for multi-table PDFs
        (B2B/B2C, exempt register). When set, `columns`/`rows` are ignored.
        """
        from reportlab.lib.pagesizes import landscape, A4 as _A4
        buffer = BytesIO()
        doc = _doc_template(
            buffer, pagesize=landscape(_A4),
            rightMargin=20, leftMargin=20, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(20, footer_gap_pt),
        )
        elements = []
        page_width = landscape(_A4)[0] - 40

        self._pharmacy_header(elements, hospital_info, include_header, title, page_width,
                              letterhead_gap_pt)

        cell = _paragraph_style('GenCell', parent=self.styles['Normal'], fontSize=7,
                              fontName='Helvetica', textColor=colors.black, leading=10)
        sub = _paragraph_style('GenSub', parent=cell, fontSize=9)
        header_p = _paragraph_style('GenHdr', parent=cell, fontName='Helvetica-Bold')
        section_p = _paragraph_style(
            'GenSec', parent=self.styles['Normal'], fontSize=9,
            fontName='Helvetica-Bold', spaceBefore=8, spaceAfter=4,
        )

        table_specs = sections if sections else [{"columns": columns or [], "rows": rows or []}]
        row_count = sum(len(s.get("rows") or []) for s in table_specs)

        sub_bits = []
        if period:
            sub_bits.append(
                f"<b>Period:</b> {_esc(period.get('from'), empty='—')} to {_esc(period.get('to'), empty='—')}"
            )
        # Reports with summary tables pass their own count of real records.
        if "Transactions" not in (meta or {}):
            sub_bits.append(f"<b>Rows:</b> {row_count}")
        for k, v in (meta or {}).items():
            sub_bits.append(f"<b>{_esc(k)}:</b> {_esc(v)}")
        elements.append(Paragraph("&nbsp;&nbsp;&nbsp;".join(sub_bits), sub))
        elements.append(_spacer(1, 6))

        def _append_table(spec):
            cols = spec.get("columns") or []
            spec_rows = spec.get("rows") or []
            heading = spec.get("title")
            if heading and len(table_specs) > 1:
                elements.append(Paragraph(heading, section_p))
            out = [[Paragraph(_esc(c.get('label') or c.get('key')), header_p) for c in cols]]
            for r in spec_rows:
                cells = []
                for c in cols:
                    key = c.get('key')
                    if key is None:
                        val = None
                    else:
                        val = r.get(key) if isinstance(r, dict) else getattr(r, key, None)
                    fmt = c.get('formatter')
                    if fmt is not None:
                        s = fmt(val)
                    elif val is None:
                        s = '—'
                    elif isinstance(val, float):
                        s = f"{val:,.2f}"
                    elif isinstance(val, int):
                        s = f"{val:,}"
                    else:
                        s = str(val)
                    s = '' if s is None else str(s)
                    cells.append(Paragraph(s.replace('\r\n', '\n').replace('\n', '<br/>'), cell))
                out.append(cells)
            if not cols:
                return
            # width is a relative weight; None/0/junk falls back to 1.
            weights = [(_num(c.get('width'), 1.0) if _num(c.get('width'), 1.0) > 0 else 1.0) for c in cols]
            total = sum(weights) or 1.0
            col_widths = [page_width * w / total for w in weights]
            tbl = Table(out, colWidths=col_widths, repeatRows=1)
            style = [
                ('BOX', (0, 0), (-1, -1), 0.5, colors.black),
                ('INNERGRID', (0, 0), (-1, -1), 0.25, colors.grey),
                ('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey),
                ('FONTSIZE', (0, 0), (-1, -1), 7),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ]
            for col_idx, c in enumerate(cols):
                a = str(c.get('align') or 'LEFT').upper()
                if a in ('RIGHT', 'CENTER'):
                    # Header follows its column so labels sit over the figures.
                    style.append(('ALIGN', (col_idx, 0), (col_idx, -1), a))
            tbl.setStyle(_table_style(style))
            elements.append(tbl)

        for spec in table_specs:
            _append_table(spec)

        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer


    def generate_canteen_sale_receipt_pdf(
        self, sale_data, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0,
    ):
        """Walk-in canteen POS receipt."""
        buffer = BytesIO()
        doc = _doc_template(
            buffer, pagesize=A4,
            rightMargin=30, leftMargin=30, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(20, footer_gap_pt),
        )
        elements = []
        page_width = _usable_width(60)
        is_voided = (sale_data.get("status") == "voided")

        self._pharmacy_header(
            elements, hospital_info, include_header,
            "CANTEEN SALE RECEIPT", page_width, letterhead_gap_pt,
        )

        cell = _paragraph_style(
            "C", parent=self.styles["Normal"], fontSize=8,
            fontName="Helvetica", textColor=colors.black, leading=11,
        )

        def lv(label, value):
            return Paragraph(f"<b>{label}:</b> {_esc(value)}", cell)

        sd_str = _fmt_bill_date(sale_data.get("sale_date"), empty="")

        meta = Table(
            [
                [
                    lv("Sale #", sale_data.get("sale_number") or "—"),
                    lv("Date", sd_str),
                    lv("Payment", str(sale_data.get("payment_type") or "—").upper()),
                ],
                [
                    lv("Customer", sale_data.get("customer_name") or "Walk-in"),
                    lv("Phone", sale_data.get("customer_phone") or "—"),
                    lv("Status", str(sale_data.get("status") or "—").upper()),
                ],
            ],
            colWidths=[page_width / 3] * 3,
        )
        meta.setStyle(_table_style([
            ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
            ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.grey),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        elements.append(meta)
        elements.append(_spacer(1, 8))

        header_p = _paragraph_style("H", parent=cell, fontName="Helvetica-Bold")
        rows = [[
            Paragraph("#", header_p),
            Paragraph("Item", header_p),
            Paragraph("Qty", header_p),
            Paragraph("Rate", header_p),
            Paragraph("Amount", header_p),
        ]]
        for i, it in enumerate(sale_data.get("items") or [], start=1):
            qty = it.get("quantity")
            rows.append([
                Paragraph(str(i), cell),
                Paragraph(_esc(it.get("item_name")), cell),
                Paragraph(f"{qty:g}" if isinstance(qty, (int, float)) else _esc(qty, empty="0"), cell),
                Paragraph(_money(it.get('unit_price')), cell),
                Paragraph(_money(it.get('line_total')), cell),
            ])
        tbl = Table(rows, colWidths=[30, page_width - 210, 50, 65, 65], repeatRows=1)
        tbl.setStyle(_table_style([
            ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
            ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        elements.append(tbl)
        elements.append(_spacer(1, 8))

        totals = Table(
            [
                # "Rs." — the base-14 Helvetica has no ₹ glyph (printed ■).
                [Paragraph("<b>Subtotal</b>", cell), Paragraph(_money(sale_data.get('subtotal'), prefix="Rs. "), cell)],
                [Paragraph("Discount", cell), Paragraph(_money(sale_data.get('discount_amount'), prefix="Rs. "), cell)],
                [Paragraph("<b>Grand Total</b>", cell), Paragraph(f"<b>{_money(sale_data.get('grand_total'), prefix='Rs. ')}</b>", cell)],
            ] + ([
                [Paragraph("Paid", cell), Paragraph(_money(sale_data.get('amount_paid'), prefix="Rs. "), cell)],
                [Paragraph("<b>Balance</b>", cell), Paragraph(f"<b>{_money(sale_data.get('balance_due'), prefix='Rs. ')}</b>", cell)],
            ] if _num(sale_data.get('balance_due')) > 0.005 else []),
            colWidths=[page_width - 100, 100],
        )
        totals.setStyle(_table_style([
            ("ALIGN", (1, 0), (1, -1), "RIGHT"),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ]))
        elements.append(totals)

        if sale_data.get("notes"):
            elements.append(_spacer(1, 6))
            elements.append(Paragraph(f"<b>Notes:</b> {_esc(sale_data['notes'])}", cell))
        if is_voided:
            elements.append(_spacer(1, 8))
            void_style = _paragraph_style(
                "Void", parent=self.styles["Normal"], fontSize=14, leading=17,
                alignment=1, fontName="Helvetica-Bold", textColor=colors.red,
            )
            elements.append(Paragraph("*** VOIDED ***", void_style))
            if sale_data.get("void_reason"):
                elements.append(Paragraph(f"Reason: {_esc(sale_data['void_reason'])}", cell))

        _finalize(doc, elements, hospital_info, watermark="VOIDED" if is_voided else None)
        buffer.seek(0)
        return buffer


    def generate_settlement_statement_pdf(
        self, statement, hospital_info, include_header=True,
        letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0,
    ):
        """Business-unit settlement statement.

        `statement` dict keys: settlement_number, unit_label, status,
        period_from, period_to, gross_amount, payout_percentage, payout_amount,
        hospital_share, bill_count, payment_method, payment_reference,
        payment_date, notes, generated_at, and optional `bills` list of
        {bill_number, bill_date, patient_name, amount}.
        """
        buffer = BytesIO()
        doc = _doc_template(
            buffer, pagesize=A4,
            rightMargin=30, leftMargin=30, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(20, footer_gap_pt),
        )
        elements = []
        page_width = _usable_width(60)

        title = f"SETTLEMENT STATEMENT — {str(statement.get('unit_label') or '').upper()}"
        self._pharmacy_header(
            elements, hospital_info, include_header, title, page_width, letterhead_gap_pt,
        )

        cell = _paragraph_style(
            "SettleCell", parent=self.styles["Normal"], fontSize=9,
            fontName="Helvetica", textColor=colors.black, leading=12,
        )

        def lv(label, value):
            if not label:
                # Blank filler cell: no stray bold ":".
                return Paragraph("", cell)
            return Paragraph(f"<b>{label}:</b> {_esc(value)}", cell)

        col_w = page_width / 2
        meta = Table(
            [
                [lv("Settlement #", statement.get("settlement_number") or "—"),
                 lv("Generated", _fmt_system_dt(statement.get("generated_at") or "", fmt="%d/%m/%Y %H:%M", empty=""))],
                [lv("Business Unit", statement.get("unit_label") or ""),
                 lv("Status", str(statement.get("status") or "paid").upper())],
                [lv("Period", f"{statement.get('period_from') or ''} to {statement.get('period_to') or ''}"),
                 lv("Bills covered", statement.get("bill_count") or 0)],
                [lv("Payment Mode", str(statement.get("payment_method") or "—").replace("_", " ").title()),
                 lv("Reference", statement.get("payment_reference") or "—")],
                [lv("Payment Date", _fmt_bill_date(statement.get("payment_date"), empty="—") or "—"),
                 lv("", "")],
            ],
            colWidths=[col_w, col_w],
        )
        meta.setStyle(_table_style([
            ("BOX", (0, 0), (-1, -1), 1, colors.black),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        elements.append(meta)
        elements.append(_spacer(1, 10))

        gross = _num(statement.get("gross_amount"))
        pct = _num(statement.get("payout_percentage"))
        payout = _num(statement.get("payout_amount"))
        hosp = _num(statement.get("hospital_share"))

        # "Rs." — the base-14 Helvetica has no ₹ glyph (printed ■).
        summary = Table(
            [
                [Paragraph("<b>Description</b>", cell), Paragraph("<b>Amount (Rs.)</b>", cell)],
                [Paragraph(f"Gross revenue generated ({_esc(statement.get('unit_label'))})", cell),
                 Paragraph(f"{gross:,.2f}", cell)],
                [Paragraph(f"Payout share ({pct:g}%)", cell),
                 Paragraph(f"{payout:,.2f}", cell)],
                [Paragraph(f"Hospital retention ({(100 - pct):g}%)", cell),
                 Paragraph(f"{hosp:,.2f}", cell)],
                [Paragraph("<b>Net amount payable to unit</b>", cell),
                 Paragraph(f"<b>{payout:,.2f}</b>", cell)],
            ],
            colWidths=[page_width - 130, 130],
        )
        summary.setStyle(_table_style([
            ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
            ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("BACKGROUND", (0, -1), (-1, -1), colors.whitesmoke),
            ("ALIGN", (1, 0), (1, -1), "RIGHT"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        elements.append(summary)

        bills = statement.get("bills") or []
        if bills:
            elements.append(_spacer(1, 12))
            elements.append(Paragraph("<b>Contributing inpatient bills</b>", cell))
            elements.append(_spacer(1, 4))
            small = _paragraph_style("SettleSmall", parent=cell, fontSize=8, leading=10)
            hdr = _paragraph_style("SettleHdr", parent=small, fontName="Helvetica-Bold")
            rows = [[
                Paragraph("Bill #", hdr), Paragraph("Date", hdr),
                Paragraph("Patient", hdr), Paragraph("Amount (Rs.)", hdr),
            ]]
            for b in bills:
                rows.append([
                    Paragraph(_esc(b.get("bill_number")), small),
                    Paragraph(_esc(_fmt_bill_date(b.get("bill_date"), empty="") or b.get("bill_date")), small),
                    Paragraph(_esc(b.get("patient_name")), small),
                    Paragraph(_money(b.get('amount')), small),
                ])
            btbl = Table(rows, colWidths=[110, 90, page_width - 300, 100], repeatRows=1)
            btbl.setStyle(_table_style([
                ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
                ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.grey),
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                ("ALIGN", (3, 0), (3, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
            ]))
            elements.append(btbl)

        if statement.get("notes"):
            elements.append(_spacer(1, 10))
            elements.append(Paragraph(f"<b>Notes:</b> {_esc(statement['notes'])}", cell))

        if str(statement.get("status")) == "cancelled":
            elements.append(_spacer(1, 10))
            void_style = _paragraph_style(
                "SettleVoid", parent=self.styles["Normal"], fontSize=14, leading=17,
                alignment=1, fontName="Helvetica-Bold", textColor=colors.red,
            )
            elements.append(Paragraph("*** CANCELLED ***", void_style))

        elements.append(_spacer(1, 30))
        sign = Table(
            [[Paragraph("Received by (Business Unit)", cell),
              Paragraph("Authorised by (Hospital)", cell)]],
            colWidths=[col_w, col_w],
        )
        sign.setStyle(_table_style([
            ("LINEABOVE", (0, 0), (0, 0), 0.5, colors.black),
            ("LINEABOVE", (1, 0), (1, 0), 0.5, colors.black),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ]))
        elements.append(sign)

        _finalize(doc, elements, hospital_info,
                  watermark="CANCELLED" if str(statement.get("status")) == "cancelled" else None)
        buffer.seek(0)
        return buffer

    def generate_pharmacy_document_pdf(self, doc_data, hospital_info, include_header=True,
                                       letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0, **_kwargs):
        """Generic pharmacy document (sales return CN, purchase return, challan, DN).

        Expected keys:
          document_title, doc_number / return_number / debit_note_number / challan_number,
          return_date / debit_note_date / challan_date, status,
          patient_name / supplier_name, sale_number / purchase_number,
          settlement_method, settlement_amount, supplier_credit_note_number,
          items: [{medicine_name, batch_number, quantity, rate/purchase_rate, line_total}],
          grand_total, reason/notes
        """
        buffer = BytesIO()
        doc = _doc_template(buffer, pagesize=A4,
            rightMargin=30, leftMargin=30, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(20, footer_gap_pt))
        elements = []
        page_width = _usable_width(60)
        title = doc_data.get("document_title") or "PHARMACY DOCUMENT"
        self._pharmacy_header(elements, hospital_info, include_header, title, page_width, letterhead_gap_pt)

        cell = _paragraph_style('PhDocC', parent=self.styles['Normal'], fontSize=8,
            fontName='Helvetica', textColor=colors.black, leading=11)
        header_p = _paragraph_style('PhDocH', parent=cell, fontName='Helvetica-Bold')

        def esc(v):
            return _escape_pdf_inline(v if v is not None else '')

        def lv(label, value):
            return Paragraph(f"<b>{esc(label)}:</b> {esc(value)}", cell)

        doc_no = (
            doc_data.get("doc_number")
            or doc_data.get("return_number")
            or doc_data.get("debit_note_number")
            or doc_data.get("challan_number")
            or ""
        )
        doc_date = (
            doc_data.get("return_date")
            or doc_data.get("debit_note_date")
            or doc_data.get("challan_date")
            or ""
        )
        doc_date_str = _fmt_bill_date(doc_date, empty="") or str(doc_date or "")
        meta = [
            [lv("Document #", doc_no), lv("Date", doc_date_str),
             lv("Status", (doc_data.get("status") or "—").upper())],
        ]
        party = doc_data.get("patient_name") or doc_data.get("supplier_name") or "—"
        party_label = "Patient" if doc_data.get("patient_name") else "Supplier"
        meta.append([
            lv(party_label, party),
            lv("Ref", doc_data.get("sale_number") or doc_data.get("purchase_number")
               or doc_data.get("return_number") or "—"),
            lv("Amount", f"{float(doc_data.get('grand_total') or doc_data.get('amount') or 0):.2f}"),
        ])
        if doc_data.get("settlement_method"):
            meta.append([
                lv("Settlement", doc_data.get("settlement_method")),
                lv("Settled amt", f"{float(doc_data.get('settlement_amount') or 0):.2f}"),
                lv("Settle ref", doc_data.get("settlement_reference") or "—"),
            ])
        if doc_data.get("supplier_credit_note_number"):
            meta.append([
                lv("Supplier CN #", doc_data.get("supplier_credit_note_number")),
                lv("CN date", _fmt_bill_date(doc_data.get("supplier_credit_note_date"), empty="") or ""),
                lv("CN amount", f"{float(doc_data.get('supplier_credit_note_amount') or 0):.2f}"),
            ])
        t = Table(meta, colWidths=[page_width / 3.0] * 3)
        t.setStyle(_table_style([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ]))
        elements.append(t)
        elements.append(_spacer(1, 8))

        items = doc_data.get("items") or []
        # Sums to page_width; Rate/Amount fit "1,234,567.00" on one line.
        col_ws = [28, page_width - 293, 80, 40, 70, 75]
        # items may be pydantic dump dicts or nested
        rows = [[
            Paragraph("#", header_p),
            Paragraph("Medicine", header_p),
            Paragraph("Batch", header_p),
            Paragraph("Qty", header_p),
            Paragraph("Rate", header_p),
            Paragraph("Amount", header_p),
        ]]
        for idx, it in enumerate(items, 1):
            if hasattr(it, "model_dump"):
                it = it.model_dump()
            rate = it.get("rate")
            if rate is None:
                rate = it.get("purchase_rate", 0)
            batch = str(it.get("batch_number") or "")
            rows.append([
                Paragraph(str(idx), cell),
                Paragraph(esc(it.get("medicine_name") or it.get("medicine_id") or ""), cell),
                Paragraph(esc(batch), self._fit_cell_style(batch, col_ws[2] - 10, cell, min_size=6)),
                Paragraph(f"{_num(it.get('quantity')):g}", cell),
                Paragraph(_money(rate), cell),
                Paragraph(_money(it.get('line_total')), cell),
            ])
        if len(rows) == 1:
            rows.append([Paragraph("—", cell), Paragraph("No line items", cell),
                         "", "", "", ""])
        it_table = Table(rows, colWidths=col_ws, repeatRows=1)
        it_table.setStyle(_table_style([
            ("BACKGROUND", (0, 0), (-1, 0), colors.Color(0.92, 0.92, 0.92)),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ("ALIGN", (3, 0), (-1, -1), "RIGHT"),
        ]))
        elements.append(it_table)
        elements.append(_spacer(1, 8))
        total = _num(doc_data.get("grand_total") or doc_data.get("amount"))
        elements.append(Paragraph(f"<b>Grand Total: {_money(total)}</b>",
                                  _paragraph_style('PhDocTot', parent=cell, alignment=2)))
        reason = doc_data.get("reason") or doc_data.get("notes")
        if reason:
            elements.append(_spacer(1, 4))
            elements.append(Paragraph(f"<b>Notes:</b> {_esc(reason)}", cell))

        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer

    def generate_doctor_appointments_pdf(
        self, payload, hospital_info, include_header=True, letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0
    ):
        """Printable list of active appointments for a doctor (single day or range)."""
        buffer = BytesIO()
        doc = _doc_template(
            buffer, pagesize=A4,
            rightMargin=28, leftMargin=28, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(30, footer_gap_pt),
        )
        elements = []
        page_width = _usable_width(56)

        title_style = _paragraph_style(
            'Title', parent=self.styles['Title'],
            fontSize=14, alignment=1, fontName='Helvetica-Bold',
            textColor=colors.black, spaceAfter=4,
        )
        sub_style = _paragraph_style(
            'Sub', parent=self.styles['Normal'],
            fontSize=9, alignment=1, fontName='Helvetica',
            textColor=colors.black, spaceAfter=2,
        )
        section = _paragraph_style(
            'Section', parent=self.styles['Normal'],
            fontSize=10, fontName='Helvetica-Bold',
            textColor=colors.black, spaceBefore=10, spaceAfter=4,
        )
        cell = _paragraph_style(
            'Cell', parent=self.styles['Normal'],
            fontSize=8, fontName='Helvetica', textColor=colors.black, leading=10,
        )
        cell_b = _paragraph_style(
            'CellB', parent=self.styles['Normal'],
            fontSize=8, fontName='Helvetica-Bold', textColor=colors.black, leading=10,
        )
        note = _paragraph_style(
            'Note', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica', textColor=colors.HexColor('#555555'),
            alignment=1, spaceAfter=4,
        )

        def _fmt_t(t):
            if not t:
                return "—"
            try:
                parts = str(t).split(":")
                h, m = int(parts[0]), int(parts[1])
                ampm = "PM" if h >= 12 else "AM"
                h12 = h % 12 or 12
                return f"{h12}:{m:02d} {ampm}"
            except Exception:
                return str(t)

        def _fmt_d(d):
            if not d:
                return ""
            try:
                return datetime.strptime(str(d)[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
            except Exception:
                return str(d)

        def _esc(s):
            return (
                str(s or "")
                .replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )

        def _day_header(d):
            try:
                dt = datetime.strptime(str(d)[:10], "%Y-%m-%d")
                return dt.strftime("%A, %d/%m/%Y")
            except Exception:
                return _fmt_d(d)

        def _apt_table(apts):
            rows = [[
                Paragraph("Tok", cell_b),
                Paragraph("Time", cell_b),
                Paragraph("Patient", cell_b),
                Paragraph("Phone", cell_b),
                Paragraph("Type", cell_b),
                Paragraph("Status", cell_b),
                Paragraph("Priority", cell_b),
                Paragraph("Reason", cell_b),
            ]]
            for apt in apts:
                token = apt.get("token_number")
                rows.append([
                    Paragraph(str(token) if token is not None else "—", cell),
                    Paragraph(_fmt_t(apt.get("time")), cell),
                    Paragraph(_esc(apt.get("patient_name")), cell),
                    Paragraph(_esc(apt.get("patient_phone")), cell),
                    Paragraph(_esc(apt.get("appointment_type")), cell),
                    Paragraph(_esc(apt.get("status")), cell),
                    Paragraph(_esc(apt.get("priority")), cell),
                    Paragraph(_esc(apt.get("reason")), cell),
                ])
            table = Table(
                rows,
                colWidths=[
                    page_width * 0.07,
                    page_width * 0.10,
                    page_width * 0.18,
                    page_width * 0.13,
                    page_width * 0.11,
                    page_width * 0.12,
                    page_width * 0.10,
                    page_width * 0.19,
                ],
                repeatRows=1,
            )
            table.setStyle(_table_style([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e0e0e0')),
                ('GRID', (0, 0), (-1, -1), 0.4, colors.grey),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                ('ALIGN', (0, 0), (1, -1), 'CENTER'),
            ]))
            return table

        if include_header:
            elements.append(Paragraph(_esc(str(hospital_info.get('name') or 'HOSPITAL').upper()), title_style))
            if hospital_info.get('address'):
                elements.append(Paragraph(_esc(hospital_info['address']), sub_style))
            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            # 0 is a valid gap (stationery with no letterhead band).
            elements.append(_spacer(1, letterhead_gap_pt if letterhead_gap_pt is not None else 60))

        elements.append(_spacer(1, 6))
        elements.append(Paragraph(
            "DOCTOR APPOINTMENTS",
            _paragraph_style(
                'H', parent=self.styles['Normal'], fontSize=13, alignment=1,
                fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4,
            ),
        ))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 8))

        doctor_name = payload.get("doctor_name") or "Doctor"
        specialization = payload.get("specialization") or ""
        date_from = payload.get("date_from") or payload.get("appointment_date") or ""
        date_to = payload.get("date_to") or date_from
        meta_bits = [_esc(doctor_name)]
        if specialization:
            meta_bits.append(_esc(specialization))
        elements.append(Paragraph(" · ".join(meta_bits), sub_style))
        if date_from and date_to and date_from != date_to:
            elements.append(Paragraph(
                f"Period: {_fmt_d(date_from)} – {_fmt_d(date_to)}", sub_style,
            ))
        else:
            elements.append(Paragraph(f"Date: {_fmt_d(date_from or date_to)}", sub_style))
        elements.append(Paragraph(
            f"Active appointments: {payload.get('total', 0)} "
            f"(scheduled / confirmed / in progress)",
            note,
        ))

        appointments = payload.get("appointments") or []
        if not appointments:
            elements.append(_spacer(1, 12))
            empty_msg = (
                "No active appointments for this doctor in the selected period."
                if date_from != date_to
                else "No active appointments for this doctor on the selected date."
            )
            elements.append(Paragraph(
                empty_msg,
                _paragraph_style('N', parent=self.styles['Normal'], fontSize=10, alignment=1),
            ))
        elif date_from and date_to and date_from != date_to:
            by_day = {}
            for apt in appointments:
                day_key = str(apt.get("date") or "")[:10]
                by_day.setdefault(day_key, []).append(apt)
            for day_key in sorted(by_day.keys()):
                elements.append(Paragraph(_day_header(day_key), section))
                elements.append(_apt_table(by_day[day_key]))
        else:
            elements.append(_apt_table(appointments))

        elements.append(_spacer(1, 14))
        elements.append(Paragraph(
            f"Generated on {_generated_on('%d/%m/%Y at %H:%M')}",
            _paragraph_style('F', parent=self.styles['Normal'], fontSize=8, alignment=1),
        ))
        _finalize(doc, elements, hospital_info)
        buffer.seek(0)
        return buffer


    def generate_gstr3b_pdf(self, data, hospital_info, include_header=True,
                            letterhead_gap_pt=DEFAULT_LETTERHEAD_GAP_PT, footer_gap_pt=0):
        """Form GSTR-3B working paper (Rule 61(5) layout)."""
        buffer = BytesIO()
        doc = _doc_template(
            buffer, pagesize=A4,
            rightMargin=28, leftMargin=28, topMargin=PDF_TOP_MARGIN_PT, bottomMargin=_bottom_margin(28, footer_gap_pt),
        )
        elements = []
        page_width = _usable_width(56)
        hi = hospital_info or {}
        hmeta = (data or {}).get("hospital") or {}

        self._pharmacy_header(
            elements, hi, include_header,
            "Form GSTR-3B  [See Rule 61(5)]",
            page_width, letterhead_gap_pt,
        )

        cell = _paragraph_style(
            "G3bCell", parent=self.styles["Normal"], fontSize=7,
            fontName="Helvetica", textColor=colors.black, leading=9,
        )
        header_p = _paragraph_style("G3bHdr", parent=cell, fontName="Helvetica-Bold")
        note = _paragraph_style(
            "G3bNote", parent=self.styles["Normal"], fontSize=7,
            fontName="Helvetica-Oblique", textColor=colors.HexColor("#555555"), leading=9,
        )
        section = _paragraph_style(
            "G3bSec", parent=self.styles["Normal"], fontSize=8,
            fontName="Helvetica-Bold", spaceBefore=8, spaceAfter=3,
        )

        def money(v):
            try:
                return f"{float(v or 0):,.2f}"
            except (TypeError, ValueError):
                return "0.00"

        def P(text, style=cell):
            return Paragraph(str(text or ""), style)

        gstin = hmeta.get("gstin") or hi.get("gstin") or hi.get("tax_id") or ""
        legal = hmeta.get("name") or hi.get("name") or ""
        period = hmeta.get("period_label") or ""
        year = ""
        month = period
        if period:
            parts = period.rsplit(" ", 1)
            if len(parts) == 2 and parts[1].isdigit():
                month, year = parts[0], parts[1]

        meta = Table(
            [
                [P(f"<b>1 GSTIN :</b> {gstin}", cell), P(f"<b>Year :</b> {year}", cell)],
                [P(f"<b>2 Legal Name of the registered person :</b> {legal}", cell),
                 P(f"<b>Month :</b> {month}", cell)],
            ],
            colWidths=[page_width * 0.68, page_width * 0.32],
        )
        meta.setStyle(_table_style([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ]))
        elements.append(meta)
        elements.append(Paragraph(
            (data or {}).get("disclaimer") or "Working paper — not a GSTN upload.",
            note,
        ))

        t31 = (data or {}).get("table_3_1") or {}
        elements.append(Paragraph(
            "3.1 Details of Outward Supplies and Inward supplies liable to reverse charge",
            section,
        ))
        hdr = ["Nature of Supplies", "Total Taxable Value", "Integrated Tax",
               "Central Tax", "State/UT Tax", "Cess"]
        rows_31 = [
            ("(a) Outward taxable supplies (other than zero rated, Nil rated and exempted)", "a"),
            ("(b) Outward taxable supplies (zero rated)", "b"),
            ("(c) Other Outward supplies (Nil rated, exempted)", "c"),
            ("(d) Inward supplies (liable to reverse charge)", "d"),
            ("(e) Non-GST outward supplies", "e"),
        ]
        body = [[P(h, header_p) for h in hdr]]
        for label, key in rows_31:
            r = t31.get(key) or {}
            body.append([
                P(label), P(money(r.get("taxable")), cell), P(money(r.get("igst")), cell),
                P(money(r.get("cgst")), cell), P(money(r.get("sgst")), cell),
                P(money(r.get("cess")), cell),
            ])
        w = page_width
        tbl = Table(body, colWidths=[w * 0.40, w * 0.12, w * 0.12, w * 0.12, w * 0.12, w * 0.12])
        tbl.setStyle(_table_style([
            ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
            ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ]))
        elements.append(tbl)

        elements.append(Paragraph(
            "3.2 Of the supplies shown in 3.1(a) above, detail of inter-state supplies "
            "made to unregistered persons, composition taxable persons and UIN holders",
            section,
        ))
        t32 = (data or {}).get("table_3_2") or []
        body32 = [[P(h, header_p) for h in [
            "Place of supply (State/UT)", "Total Taxable Value", "Amount of Integrated tax",
        ]]]
        if t32:
            for r in t32:
                body32.append([
                    P(r.get("place_of_supply") or ""),
                    P(money(r.get("taxable"))),
                    P(money(r.get("igst"))),
                ])
        else:
            body32.append([P("—"), P("0.00"), P("0.00")])
        tbl32 = Table(body32, colWidths=[w * 0.50, w * 0.25, w * 0.25])
        tbl32.setStyle(_table_style([
            ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
            ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ]))
        elements.append(tbl32)

        t4 = (data or {}).get("table_4") or {}
        elements.append(Paragraph("4. Eligible ITC", section))
        t4_rows = [
            ("(A)(1) Import of Goods", "a1_import_goods"),
            ("(A)(2) Import of Services", "a2_import_services"),
            ("(A)(3) Inward supplies liable to reverse charge (other than 1 & 2 above)", "a3_rcm"),
            ("(A)(4) Inward supplies from ISD", "a4_isd"),
            ("(A)(5) All other ITC", "a5_all_other"),
            ("(B)(1) As per rules 38, 42 & 43 of CGST rules and section 17(5)", "b1_rules"),
            ("(B)(2) Others", "b2_others"),
            ("(C) Net ITC available (A)-(B)", "c_net"),
            ("(D)(1) ITC reclaimed which was reversed under Table 4(B)(2) in earlier tax period", "d1_reclaimed"),
            ("(D)(2) Ineligible ITC under section 16(4) & ITC restricted due to PoS rules", "d2_ineligible"),
        ]
        body4 = [[P(h, header_p) for h in ["Details", "Integrated Tax", "Central Tax", "State/UT Tax", "Cess"]]]
        for label, key in t4_rows:
            r = t4.get(key) or {}
            body4.append([
                P(label), P(money(r.get("igst"))), P(money(r.get("cgst"))),
                P(money(r.get("sgst"))), P(money(r.get("cess"))),
            ])
        tbl4 = Table(body4, colWidths=[w * 0.48, w * 0.13, w * 0.13, w * 0.13, w * 0.13])
        tbl4.setStyle(_table_style([
            ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
            ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ]))
        elements.append(tbl4)
        if t4.get("footnote"):
            elements.append(Paragraph(t4["footnote"], note))

        t5 = (data or {}).get("table_5") or {}
        comp = t5.get("composition_nil_exempt") or {}
        non = t5.get("non_gst") or {}
        elements.append(Paragraph(
            "5. Values of Exempt, Nil-rated and Non-GST inward supplies", section,
        ))
        body5 = [
            [P(h, header_p) for h in ["Nature of Supplies", "Inter-State Supplies", "Intra-State Supplies"]],
            [P("From a supplier under composition scheme, Exempt and Nil rated supply"),
             P(money(comp.get("inter"))), P(money(comp.get("intra")))],
            [P("Non GST supply"), P(money(non.get("inter"))), P(money(non.get("intra")))],
        ]
        tbl5 = Table(body5, colWidths=[w * 0.50, w * 0.25, w * 0.25])
        tbl5.setStyle(_table_style([
            ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
            ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ]))
        elements.append(tbl5)

        p = (data or {}).get("table_6_1") or {}
        elements.append(Paragraph("6.1 Payment of Tax", section))
        body61 = [[P(h, header_p) for h in [
            "Description", "Tax payable", "Paid through ITC", "Paid in cash",
        ]]]
        for label, key in [
            ("Integrated Tax", "igst"),
            ("Central Tax", "cgst"),
            ("State/UT Tax", "sgst"),
            ("Cess", "cess"),
        ]:
            r = p.get(key) or {}
            body61.append([
                P(label), P(money(r.get("payable"))), P(money(r.get("itc"))), P(money(r.get("cash"))),
            ])
        tbl61 = Table(body61, colWidths=[w * 0.34, w * 0.22, w * 0.22, w * 0.22])
        tbl61.setStyle(_table_style([
            ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
            ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ]))
        elements.append(tbl61)

        elements.append(Paragraph("6.2 TDS/TCS Credit", section))
        body62 = [
            [P(h, header_p) for h in ["Details", "Integrated Tax", "Central Tax", "State/UT Tax"]],
            [P("TDS"), P("0.00"), P("0.00"), P("0.00")],
            [P("TCS"), P("0.00"), P("0.00"), P("0.00")],
        ]
        tbl62 = Table(body62, colWidths=[w * 0.34, w * 0.22, w * 0.22, w * 0.22])
        tbl62.setStyle(_table_style([
            ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
            ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ]))
        elements.append(tbl62)

        chk = (data or {}).get("check") or {}
        elements.append(_spacer(1, 8))
        elements.append(Paragraph(
            "GSTR-1 vs 3B: taxable "
            + ("match" if chk.get("gstr1_3b_taxable_match") else "review")
            + " · tax "
            + ("match" if chk.get("gstr1_3b_tax_match") else "review")
            + " · ITC "
            + ("match" if chk.get("itc_matches_gstr2") else "review"),
            note,
        ))
        elements.append(Paragraph(
            f"Generated on {_generated_on('%d/%m/%Y at %H:%M')} — working paper, not a GSTN filing.",
            note,
        ))

        _finalize(doc, elements, hi)
        buffer.seek(0)
        return buffer


# Create global instance
pdf_service = PDFService()
