from reportlab.lib.pagesizes import A4, A5, landscape
from reportlab.platypus import (
    SimpleDocTemplate as _RLDoc,
    Table,
    TableStyle as _RLTableStyle,
    Paragraph,
    Spacer as _RLSpacer,
    Image,
    HRFlowable as _RLHR,
    XPreformatted,
    Flowable,
)
from reportlab.lib.styles import ParagraphStyle as _RLParagraphStyle, getSampleStyleSheet
from reportlab.lib import colors
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas
from io import BytesIO
from datetime import datetime
from typing import Optional
import json
import os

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
    if not layout.align_is_default:
        alignment = kwargs.get("alignment", 0)
        size = original_size if isinstance(original_size, (int, float)) else 10
        if alignment == 1 and size >= 11 and layout.title_align != "center":
            kwargs["alignment"] = _ALIGN_TA[layout.title_align]
        elif alignment == 0 and size < 12 and layout.body_align != "left":
            kwargs["alignment"] = _ALIGN_TA[layout.body_align]
    return _RLParagraphStyle(name, **kwargs)


def _table_style(commands):
    layout = active_pdf_layout()
    needs_font = layout is not None and not layout.style_is_default
    needs_pad = layout is not None and (layout.spacing_factor != 1 or layout.padding_factor != 1)
    needs_align = layout is not None and layout.body_align != "left"
    if layout is None or not commands or not (needs_font or needs_pad or needs_align):
        return _RLTableStyle(commands)
    remapped = []
    for cmd in commands:
        if isinstance(cmd, (list, tuple)) and len(cmd) >= 4:
            op = cmd[0]
            if needs_font and op == "FONTNAME" and isinstance(cmd[3], str):
                mapped = layout.map_font(cmd[3])
                if mapped != cmd[3]:
                    cmd = (cmd[0], cmd[1], cmd[2], mapped, *cmd[4:])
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

        barcode = _patient_mrn_barcode_flowable(self.mrn, bar_length=target_len)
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
    if _patient_mrn_barcode_flowable(mrn, bar_length=_PATIENT_BARCODE_MIN_LENGTH_PT) is None:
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
            try:
                header_cb(canvas_obj, doc)
            except Exception:
                pass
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
    if not patient_label:
        return
    try:
        canvas_obj.saveState()
        canvas_obj.setFont('Helvetica-Bold', 8)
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
    doc.build(elements, onFirstPage=cb, onLaterPages=cb)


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


def _build_lab_results_table(results_list, *, page_width, cell_label, cell_value, cell_abnormal, section_label_style, cell_ref_range=None):
    """Build a lab results table. Adds METHOD/NOTES columns when any parameter has them."""
    ref_cell_style = cell_ref_range or cell_value
    show_method = _lab_results_show_method_column(results_list) and _section_on("lab_report", "method")
    show_notes = _lab_results_show_notes_column(results_list)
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

    results_table = Table(results_data, colWidths=col_widths)
    results_table.setStyle(_table_style(table_style_cmds))
    return results_table


class PDFService:
    def __init__(self):
        self.styles = getSampleStyleSheet()
        self.setup_custom_styles()

    def __getattribute__(self, name):
        if isinstance(name, str) and name.startswith("generate_"):
            fn = object.__getattribute__(self, name)

            def wrapped(*args, **kwargs):
                layout = kwargs.pop("pdf_layout", None)
                with use_pdf_layout(layout):
                    return fn(*args, **kwargs)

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

        elements.append(_spacer(1, 4))
        bill_subtype = (bill_data.get('bill_subtype') or 'final').upper()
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
        address_cell = (
            lv('Address', _patient_address_line(bill_data))
            if _section_on("bill", "address") else Paragraph('', cell_value)
        )
        info_data = [
            [lv('Name', p.get('name', '')),                 lv('Bill No',    bill_data.get('bill_number', ''))],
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
        ward_room_bed = ' / '.join(filter(None, [
            a.get('ward'), a.get('room_number'), a.get('bed_label')
        ])) or '—'
        doctors_line = ' / '.join(filter(None, [
            a.get('admitting_doctor'), a.get('attending_doctor')
        ])) or '—'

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
            try:
                rate_str = f"{float(rate_val):,.2f}" if rate_val not in (None, "") else "—"
            except (TypeError, ValueError):
                rate_str = "—"
            items_data.append([
                Paragraph(str(idx), cell_value),
                Paragraph(it.get('description', ''), cell_value),
                Paragraph(str(it.get('qty', '')) or '—',
                    _paragraph_style('Qc', parent=cell_value, alignment=1)),
                Paragraph(
                    rate_str,
                    _paragraph_style('Rr', parent=cell_value, alignment=2),
                ),
                Paragraph(
                    f"{float(it.get('amount') or 0):,.2f}",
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
        items_table = Table(items_data, colWidths=[sno_w, desc_w, qty_w, rate_w, amt_w])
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
                amt = float(d.get('amount') or 0)
                is_refund = (d.get('deposit_type') == 'refund') or amt < 0
                amt_str = f"({abs(amt):,.2f})" if is_refund else f"{amt:,.2f}"
                dep_rows.append([
                    Paragraph(str(idx), cell_value),
                    Paragraph(d.get('deposit_number') or '—', cell_value),
                    Paragraph(d.get('date') or '—', cell_value),
                    Paragraph(str(d.get('deposit_type') or 'initial').replace('_', ' ').title(), cell_value),
                    Paragraph(str(d.get('method') or '—').title(), cell_value),
                    Paragraph(d.get('reference') or '—', cell_value),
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
        subtotal = float(bill_data.get('subtotal') or 0)
        discount = float(bill_data.get('discount') or 0)
        tax = float(bill_data.get('tax') or 0)
        total = float(bill_data.get('total') or (subtotal - discount + tax))
        deposits_total = float(bill_data.get('deposits_total') or 0)
        payer_share = float(bill_data.get('payer_share') or 0)
        balance = float(bill_data.get('balance_due')
                        if bill_data.get('balance_due') is not None
                        else (total - payer_share - deposits_total))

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
        # Amount in words — uses the balance the patient sees
        # ============================================================
        def amount_to_words(amount):
            try:
                ones = ['', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven',
                        'Eight', 'Nine', 'Ten', 'Eleven', 'Twelve', 'Thirteen',
                        'Fourteen', 'Fifteen', 'Sixteen', 'Seventeen', 'Eighteen', 'Nineteen']
                tens = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty',
                        'Sixty', 'Seventy', 'Eighty', 'Ninety']
                num = int(amount)
                if num == 0:
                    return "Zero"
                def two_digits(n):
                    if n < 20: return ones[n]
                    return tens[n // 10] + (' ' + ones[n % 10] if n % 10 else '')
                def three_digits(n):
                    if n >= 100:
                        return ones[n // 100] + ' Hundred' + (
                            ' and ' + two_digits(n % 100) if n % 100 else '')
                    return two_digits(n)
                parts = []
                if num >= 10000000:
                    parts.append(two_digits(num // 10000000) + ' Crore')
                    num %= 10000000
                if num >= 100000:
                    parts.append(two_digits(num // 100000) + ' Lakh')
                    num %= 100000
                if num >= 1000:
                    parts.append(two_digits(num // 1000) + ' Thousand')
                    num %= 1000
                if num > 0:
                    parts.append(three_digits(num))
                return ' '.join(parts) + ' Only'
            except Exception:
                return str(amount)

        if _section_on("bill", "amount_in_words"):
            words_text = f"Rupees {amount_to_words(total)}"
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
                Paragraph(item.get('item_name', ''), cell_value),
            ]
            if show_qty:
                qty = item.get('quantity')
                row.append(Paragraph('' if qty in (None, '') else str(qty), cell_value))
            if show_item_code:
                row.append(Paragraph(item.get('item_code', ''), cell_value))
            row.append(Paragraph(f"{item.get('total_price', 0):.2f}", cell_value))
            items_data.append(row)

        item_widths = [sno_w, desc_w]
        if show_qty:
            item_widths.append(qty_w)
        if show_item_code:
            item_widths.append(code_w)
        item_widths.append(rate_w)
        items_table = Table(items_data, colWidths=item_widths)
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
        # PAYMENT SUMMARY TABLE
        # ============================================================
        total_amt = bill_data.get('subtotal', 0)
        discount = bill_data.get('discount_amount', 0)
        tax_amt = bill_data.get('tax_amount', 0)
        paid_amt = bill_data.get('amount_paid', 0)
        balance = bill_data.get('balance_due', 0)
        # Net (post-discount, post-tax) bill amount — used for the amount-in-words
        # line so an unpaid bill still reads the actual sum due, not "Zero".
        net_total = bill_data.get('total_amount')
        if net_total is None:
            net_total = round((total_amt or 0) + (tax_amt or 0) - (discount or 0), 2)
        # Some callers (e.g. procedure / unpaid receipts) don't want the
        # Paid/Balance lines on the printed bill at all.
        hide_payment_summary = bool(bill_data.get('hide_payment_summary'))

        # Convert amount to words
        def amount_to_words(amount):
            try:
                ones = ['', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven',
                        'Eight', 'Nine', 'Ten', 'Eleven', 'Twelve', 'Thirteen',
                        'Fourteen', 'Fifteen', 'Sixteen', 'Seventeen', 'Eighteen', 'Nineteen']
                tens = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty',
                        'Sixty', 'Seventy', 'Eighty', 'Ninety']

                num = int(amount)
                if num == 0:
                    return "Zero"

                def two_digits(n):
                    if n < 20:
                        return ones[n]
                    return tens[n // 10] + (' ' + ones[n % 10] if n % 10 else '')

                def three_digits(n):
                    if n >= 100:
                        return ones[n // 100] + ' Hundred' + (' and ' + two_digits(n % 100) if n % 100 else '')
                    return two_digits(n)

                parts = []
                if num >= 10000000:
                    parts.append(two_digits(num // 10000000) + ' Crore')
                    num %= 10000000
                if num >= 100000:
                    parts.append(two_digits(num // 100000) + ' Lakh')
                    num %= 100000
                if num >= 1000:
                    parts.append(two_digits(num // 1000) + ' Thousand')
                    num %= 1000
                if num > 0:
                    parts.append(three_digits(num))

                return ' '.join(parts) + ' Only'
            except Exception:
                return str(amount)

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
            words_text = f"Rupees {amount_to_words(net_total)}"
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

        # Notes (free-text on the bill — surfaced for procedure bills etc.)
        notes_text = (bill_data.get('notes') or '').strip()
        if notes_text:
            notes_table = Table([[lv('Notes', notes_text)]], colWidths=[page_width])
            notes_table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ]))
            elements.append(notes_table)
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
    ):
        """Generate PDF for prescription matching the reference layout:
        Header → Doctor+Patient info box → Diagnosis → Vitals + Medicines → Instructions

        When blank_mode=True, vitals show labeled empty rows for handwritten entry.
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
            return Paragraph(str(text) if text else '', cell_val)

        # --- Parse dates (local wall clock; convert aware/Z ISO) ---
        rx_date = _fmt_bill_date(prescription_data.get('prescription_date'), empty="") or _fmt_bill_date(system_now())

        # ============================================================
        # HEADER — Logo (left) + Hospital Name + Address (center)
        # ============================================================
        if include_header:
            hospital_name = hospital_info.get('name', 'HOSPITAL').upper()
            address = hospital_info.get('address', '')
            contact_parts = []
            if hospital_info.get('phone'):
                contact_parts.append(f"Tel: {hospital_info['phone']}")
            if hospital_info.get('email'):
                contact_parts.append(f"Email: {hospital_info['email']}")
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
                has_logo = os.path.exists(full_logo_path)

            header_text_elems = [Paragraph(hospital_name, title_style)]
            if address:
                header_text_elems.append(Paragraph(address, subtitle_style))
            if contact_line:
                header_text_elems.append(Paragraph(contact_line, subtitle_style))

            if has_logo:
                try:
                    logo_img = Image(full_logo_path, width=65, height=65)
                    logo_img.hAlign = 'CENTER'
                    header_table = Table(
                        [[logo_img, header_text_elems]],
                        colWidths=[80, page_width - 80]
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

            elements.append(_spacer(1, 10))
        else:
            # Leave blank space for pre-printed letterhead (~100pt ≈ 3.5cm)
            elements.append(_spacer(1, letterhead_gap_pt))

        # ============================================================
        # PATIENT + DOCTOR INFO — bordered box (like lab report)
        # ============================================================
        doctor_name = prescription_data.get('doctor_name', '')
        doctor_spec = prescription_data.get('doctor_specialization', '')
        doctor_reg = prescription_data.get('doctor_registration_number', '')
        prescription_number = prescription_data.get('prescription_number', '')
        patient_name = prescription_data.get('patient_name', '')
        patient_age = prescription_data.get('patient_age', '')
        patient_gender = prescription_data.get('patient_gender', '')
        patient_blood_group = prescription_data.get('patient_blood_group', '')
        patient_phone = prescription_data.get('patient_phone', '')
        patient_id = prescription_data.get('mrn', '')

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

        referred_by = (prescription_data.get('referred_by') or '').strip()
        if referred_by and _section_on("prescription", "referral"):
            _ref_row_idx = len(info_data)
            info_data.append([Paragraph(f"<b>Referred By</b> :  {referred_by}", cell_val), ''])
            info_style.append(('SPAN', (0, _ref_row_idx), (1, _ref_row_idx)))

        info_table = Table(info_data, colWidths=[col_w, col_w])
        info_table.setStyle(_table_style(info_style))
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
        diagnosis_text = prescription_data.get('diagnosis', '')
        consultation = prescription_data.get('consultation')
        appointment_reason = prescription_data.get('appointment_reason', '')

        if not blank_mode and _section_on("prescription", "diagnosis"):
            diag_content = []
            if appointment_reason:
                diag_content.append(Paragraph(f"Appointment Reason: {appointment_reason}", cell_val))
            if diagnosis_text:
                diag_content.append(Paragraph(diagnosis_text, cell_val))
            if consultation:
                if consultation.get('chief_complaint'):
                    diag_content.append(Paragraph(f"Chief Complaint: {consultation['chief_complaint']}", cell_val))
                if consultation.get('examination_findings'):
                    diag_content.append(Paragraph(f"Examination: {consultation['examination_findings']}", cell_val))

            if not diag_content:
                diag_content.append(Paragraph('', cell_val))

            diag_rows = [
                [Paragraph('<b>Diagnosis</b>', section_hdr)],
            ] + [[c] for c in diag_content]

            diag_table = Table(diag_rows, colWidths=[page_width])
            diag_table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('TOPPADDING', (0, 0), (-1, -1), 4),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
                ('LEFTPADDING', (0, 0), (-1, -1), 8),
                ('RIGHTPADDING', (0, 0), (-1, -1), 8),
            ]))
            elements.append(diag_table)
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
            if entries is None:
                vitals_rows.append([Paragraph('No vitals recorded', cell_val_sm), ''])
            else:
                for label, formatted, unit_hint in entries:
                    side_label = 'Blood\nPressure' if label == 'Blood Pressure' else label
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
            if entries is None:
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
                cell_w = page_width / per_row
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
                status_text = (t.get('status', '') or '').capitalize()
                lab_rows.append([
                    Paragraph(f"&bull; {t.get('test_name', '')}", cell_val_sm),
                    Paragraph(status_text, cell_val_sm),
                ])
        elif blank_mode and vitals_layout != "remove":
            lab_rows.append([Paragraph('<b><u>Lab Tests</u></b>', cell_lbl), ''])

        labs_in_side_column = side_by_side and vitals_layout == "show"
        lab_col_width = (
            vitals_side_width if labs_in_side_column else page_width
        )
        lab_tests_table = None
        if lab_rows:
            lab_tests_table = Table(
                lab_rows,
                colWidths=[lab_col_width * 0.65, lab_col_width * 0.35],
            )
            lab_tests_table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('TOPPADDING', (0, 0), (-1, -1), 2),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
                ('LEFTPADDING', (0, 0), (-1, -1), 2),
                ('RIGHTPADDING', (0, 0), (-1, -1), 2),
                ('SPAN', (0, 0), (1, 0)),
            ]))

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

        sno_w = meds_width * 0.07
        name_w = meds_width * 0.31
        dosage_w = meds_width * 0.22
        freq_w = meds_width * 0.22
        dur_w = meds_width * 0.18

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
            for idx, item in enumerate(prescription_data.get('items', []), 1):
                freq = item.get('frequency_schedule', '1-0-0')
                food = food_timing_map.get(item.get('food_timing', 'after_food'), 'After food')
                freq_text = f"{frequency_schedule_label(freq)}\n{food}"

                name_html = f"<b>{item.get('medicine_name', '')}</b>"
                note = (item.get('instructions') or '').strip()
                if (
                    note
                    and note.lower() != "as directed"
                    and _section_on("prescription", "medicine_notes")
                ):
                    safe_note = note.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                    name_html += f"<br/><font size='7'>{safe_note}</font>"
                med_data.append([
                    Paragraph(str(idx), cell_val),
                    Paragraph(name_html, cell_val),
                    Paragraph(item.get('dosage', 'As directed'), cell_val_sm),
                    Paragraph(freq_text, cell_val_sm),
                    Paragraph(item.get('duration', '—'), cell_val),
                ])

        meds_header_row = [[Paragraph('<b>Medicines</b>', section_hdr)]]
        meds_title_table = Table(meds_header_row, colWidths=[meds_width])
        meds_title_table.setStyle(_table_style([
            ('LEFTPADDING', (0, 0), (-1, -1), 8),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ]))

        med_table = Table(med_data, colWidths=[sno_w, name_w, dosage_w, freq_w, dur_w])
        med_table.setStyle(_table_style([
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

        meds_combined = []
        if _section_on("prescription", "medicines"):
            meds_combined = [[meds_title_table], [med_table]]
        if blank_mode and _section_on("prescription", "diagnosis"):
            diag_right_rows = [[Paragraph('<b>Diagnosis</b>', section_hdr)]]
            diag_right_table = Table(diag_right_rows, colWidths=[meds_width])
            diag_right_table.setStyle(_table_style([
                ('LEFTPADDING', (0, 0), (-1, -1), 8),
                ('TOPPADDING', (0, 0), (-1, -1), 2),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
            ]))
            meds_combined.append([_spacer(1, 8)])
            meds_combined.append([diag_right_table])

        if meds_combined:
            meds_wrapper = Table(meds_combined, colWidths=[meds_width])
            meds_wrapper.setStyle(_table_style([
                ('LEFTPADDING', (0, 0), (-1, -1), 0),
                ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                ('TOPPADDING', (0, 0), (-1, -1), 0),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
            ]))
        else:
            meds_wrapper = _spacer(max(meds_width, 1), 1)

        # --- Assemble by position ---
        if top_vitals_table is not None:
            elements.append(top_vitals_table)
            elements.append(_spacer(1, 8))

        if full_width_labs is not None and (
            vitals_layout == "remove" or vitals_position == "top"
        ):
            elements.append(full_width_labs)
            elements.append(_spacer(1, 8))

        if has_side_column:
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
            elements.append(layout_table)
        else:
            elements.append(meds_wrapper)

        if full_width_labs is not None and vitals_layout == "blank" and side_by_side:
            elements.append(_spacer(1, 8))
            elements.append(full_width_labs)

        # ============================================================
        # INSTRUCTIONS — filled prescriptions only
        # ============================================================
        if not blank_mode and _section_on("prescription", "instructions"):
            elements.append(_spacer(1, 10))
            notes = prescription_data.get('notes', '')
            follow_up = None
            if consultation and consultation.get('follow_up_date'):
                follow_up = consultation['follow_up_date']

            instr_content = []
            if notes:
                instr_content.append(Paragraph(notes, cell_val))
            if follow_up:
                instr_content.append(Paragraph(f"<b>Follow-up:</b> {follow_up}", cell_val))
            if not instr_content:
                instr_content.append(Paragraph('', cell_val))

            instr_rows = [
                [Paragraph('<b>Instructions</b>', section_hdr)],
            ] + [[c] for c in instr_content]

            instr_table = Table(instr_rows, colWidths=[page_width])
            instr_table.setStyle(_table_style([
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('TOPPADDING', (0, 0), (-1, -1), 4),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
                ('LEFTPADDING', (0, 0), (-1, -1), 8),
                ('RIGHTPADDING', (0, 0), (-1, -1), 8),
            ]))
            elements.append(instr_table)
        else:
            elements.append(_spacer(1, 10))

        # ============================================================
        # SIGNATURE
        # ============================================================
        if _section_on("prescription", "signature"):
            elements.append(_spacer(1, 30))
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

        # Footer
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
        hospital_name = hospital_info.get('name', 'HOSPITAL')
        provider_name = lab_config.get('provider_name') or hospital_name
        # Show hospital name as secondary line if lab has its own name
        show_hospital_subline = lab_config.get('provider_name') and lab_config['provider_name'].strip().upper() != hospital_name.strip().upper()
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
        if include_header:
            logo_path = lab_config.get('provider_logo', '') or hospital_info.get('logo_url', '')
            uploads_base = _get_uploads_base()

            has_logo = False
            full_logo_path = ''
            if logo_path:
                relative = logo_path.lstrip('/')
                if relative.startswith('uploads/'):
                    relative = relative[len('uploads/'):]
                full_logo_path = os.path.join(uploads_base, relative)
                has_logo = os.path.exists(full_logo_path)

            if has_logo:
                try:
                    logo_img = Image(full_logo_path, width=60, height=60)
                    logo_img.hAlign = 'CENTER'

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
                        ('LEFTPADDING', (0, 0), (-1, -1), 0),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                        ('TOPPADDING', (0, 0), (-1, -1), 0),
                        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
                    ]))
                    elements.append(header_table)
                except Exception:
                    elements.append(Paragraph(provider_name.upper(), title_style))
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

        referral_label = report_data.get('referral_label', 'Referred By')
        referral_name = report_data.get('referral_name', 'Self')
        patient_phone = report_data.get('patient_phone', '')

        col_w = page_width / 2
        info_data = [
            [lv('Name', patient_name), lv('Booked Date', order_date_str)],
            [lv('Age / Gender', age_sex), lv('Collection Date', collection_date_str)],
            [lv('Phone', patient_phone), lv('Report Date', report_date_str)],
            [lv(referral_label, referral_name), lv('Sample ID', report_data.get('sample_id', ''))],
            [lv('MRN', report_data.get('mrn', '')), lv('Report ID', report_data.get('order_number', ''))],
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

        test_name = report_data.get('test_name', '')
        test_code = report_data.get('test_code', '')
        test_display = test_name.upper()
        if test_code:
            test_display = f"{test_display} ({test_code})"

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
        literal_style = _paragraph_style('LabLiteral', parent=normal_text,
            fontName='Helvetica', fontSize=9, leading=12, spaceAfter=0)

        def _escape_literal(s):
            return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

        interpretation = report_data.get('interpretation')
        if interpretation:
            elements.append(Paragraph("<b>Interpretation:</b>", cell_label))
            elements.append(_spacer(1, 4))
            elements.append(XPreformatted(_escape_literal(interpretation), literal_style))
            elements.append(_spacer(1, 10))

        # ============================================================
        # REFERENCE INFORMATION (from LabTest.description, strictly literal)
        # ============================================================
        test_description = report_data.get('test_description')
        if test_description and test_description.strip():
            elements.append(Paragraph("<b>Reference Information:</b>", cell_label))
            elements.append(_spacer(1, 4))
            elements.append(XPreformatted(_escape_literal(test_description), literal_style))
            elements.append(_spacer(1, 10))

        # ============================================================
        # SIGNATURES
        # ============================================================
        if include_footer:
            elements.append(_spacer(1, 30))
            tech_name = report_data.get('technician_name', '')

            # Build signatory column — use pathologist info from lab config
            pathologist_name = lab_config.get('pathologist_name', '')
            pathologist_qual = lab_config.get('pathologist_qualification', '')
            sig_image_path = lab_config.get('signature_image', '')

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

        elements = []
        page_width = _usable_width(60)

        first_report = reports_list[0]

        # --- Build header drawing info for onPage ---
        hospital_name_combined = hospital_info.get('name', 'HOSPITAL')
        provider_name = lab_config.get('provider_name') or hospital_name_combined
        show_hospital_subline = lab_config.get('provider_name') and lab_config['provider_name'].strip().upper() != hospital_name_combined.strip().upper()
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

        logo_path = lab_config.get('provider_logo', '')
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

        def _draw_header(c, doc_obj):
            """Draw hospital header or blank space on every page."""
            c.saveState()
            pg_w, pg_h = A4
            top_y = pg_h - PDF_TOP_MARGIN_PT  # flush with page top (no header pad)

            if include_header:
                # Draw logo if available
                text_x = 35
                if has_logo:
                    try:
                        c.drawImage(full_logo_path, 35, top_y - 55, width=55, height=55, preserveAspectRatio=True, mask='auto')
                        text_x = 100
                    except Exception:
                        pass

                # Lab / Hospital name
                c.setFont('Helvetica-Bold', 14)
                c.drawCentredString(pg_w / 2, top_y - 15, provider_name.upper())

                y_offset = 28
                # Hospital name subline (when lab has its own name)
                if show_hospital_subline:
                    c.setFont('Helvetica', 9)
                    c.drawCentredString(pg_w / 2, top_y - y_offset, hospital_name_combined)
                    y_offset += 12

                # Address
                if provider_address:
                    c.setFont('Helvetica', 8)
                    c.drawCentredString(pg_w / 2, top_y - y_offset, provider_address)
                    y_offset += 12

                # Contact
                if contact_line:
                    c.setFont('Helvetica', 7)
                    c.drawCentredString(pg_w / 2, top_y - y_offset, contact_line)
                    y_offset += 12

                # Registration
                if reg_line:
                    c.setFont('Helvetica', 6)
                    c.setFillColor(colors.grey)
                    c.drawCentredString(pg_w / 2, top_y - y_offset, reg_line)
                    c.setFillColor(colors.black)
                    y_offset += 10

                # Divider line
                line_y = top_y - y_offset - 2
                c.setStrokeColor(colors.black)
                c.setLineWidth(1)
                c.line(30, line_y, pg_w - 30, line_y)

            c.restoreState()

        # --- Styles ---
        report_title_style = _paragraph_style('CLabReportTitle', parent=self.styles['Normal'],
            fontSize=12, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)
        test_name_style = _paragraph_style('CLabTestName', parent=self.styles['Normal'],
            fontSize=11, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=2)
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
        for idx, report_data in enumerate(reports_list):
            test_name = report_data.get('test_name', '')
            test_code = report_data.get('test_code', '')
            test_display = test_name.upper()
            if test_code:
                test_display = f"{test_display} ({test_code})"

            # Test name heading
            if idx > 0:
                elements.append(_spacer(1, 8))
            elements.append(Paragraph(test_display, test_name_style))
            elements.append(_spacer(1, 4))

            results_list_inner = report_data.get('results', [])
            results_table = _build_lab_results_table(
                results_list_inner,
                page_width=page_width,
                cell_label=cell_label,
                cell_value=cell_value,
                cell_abnormal=cell_abnormal,
                cell_ref_range=cell_ref_range,
                section_label_style=section_label_style,
            )
            elements.append(results_table)

            # Interpretation (per test, if any) — strictly literal (preserve whitespace + newlines)
            literal_style = _paragraph_style('CLabLiteral', parent=normal_text,
                fontName='Helvetica', fontSize=9, leading=12, spaceAfter=0)

            def _escape_literal(s):
                return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

            interpretation = report_data.get('interpretation')
            if interpretation:
                elements.append(_spacer(1, 4))
                elements.append(Paragraph(f"<b>Interpretation ({test_name}):</b>", cell_label))
                elements.append(_spacer(1, 2))
                elements.append(XPreformatted(_escape_literal(interpretation), literal_style))

            # Reference Information (per test, from LabTest.description) — strictly literal
            test_description = report_data.get('test_description')
            if test_description and test_description.strip():
                elements.append(_spacer(1, 4))
                elements.append(Paragraph(f"<b>Reference Information ({test_name}):</b>", cell_label))
                elements.append(_spacer(1, 2))
                elements.append(XPreformatted(_escape_literal(test_description), literal_style))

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
            spaceAfter=4, spaceBefore=8)

        cell_value = _paragraph_style('DischCellValue', parent=self.styles['Normal'],
            fontSize=9, fontName='Helvetica', textColor=colors.black, spaceAfter=2)

        footer_style = _paragraph_style('DischFooter', parent=self.styles['Normal'],
            fontSize=7, fontName='Helvetica-Oblique', textColor=colors.grey,
            alignment=1)

        def lv(label, value):
            return Paragraph(
                f"<b>{_escape_pdf_inline(label)}:</b> {_escape_pdf_inline(value)}",
                cell_value,
            )

        def _append_section(title, content):
            if not content or not str(content).strip():
                return
            elements.append(Paragraph(_escape_pdf_inline(title), section_heading))
            for line in str(content).split('\n'):
                line = line.strip()
                if line:
                    elements.append(Paragraph(_escape_pdf_inline(line), cell_value))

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

            hospital_name = hospital_info.get('name', 'HOSPITAL').upper()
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
                consultants = discharge_data.get('consultants') or []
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
                        discharge_data.get('secondary_doctor_name') in (c.get('name') or '')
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
                for line in str(content).split('\n'):
                    line = line.strip()
                    if line:
                        elements.append(Paragraph(_escape_pdf_inline(line), cell_value))

            elif btype == "medications_table":
                med_label = block.get("label") or "Take-Home Medications"
                take_home = discharge_data.get("take_home_medications") or []
                if take_home:
                    elements.append(Paragraph(_escape_pdf_inline(med_label), section_heading))
                    header = ['S.No', 'Description', 'Dose', 'Route', 'Timings', 'Duration']
                    rows = [header]
                    for i, m in enumerate(take_home, start=1):
                        rows.append([
                            str(i),
                            str(m.get('medicine_name') or ''),
                            str(m.get('dosage') or '—'),
                            _med_route_display(m),
                            _med_timings_display(m),
                            str(m.get('duration') or '—'),
                        ])
                    med_table = Table(rows, colWidths=[28, 130, 62, 52, 118, 65])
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
                            for m in medications.replace(';', '\n').split('\n')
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
                        elements.append(Paragraph(_escape_pdf_inline(follow_up), cell_value))
                    if follow_up_date:
                        elements.append(Paragraph(
                            f"<b>Follow-up Date:</b> {_escape_pdf_inline(_fmt_bill_date(follow_up_date, empty='') or follow_up_date)}",
                            cell_value))
                    if emergency:
                        elements.append(Paragraph(
                            f"<b>Emergency — seek care if:</b> {_escape_pdf_inline(emergency)}",
                            cell_value))
                    if diet:
                        elements.append(Paragraph(
                            f"<b>Diet:</b> {_escape_pdf_inline(diet)}", cell_value))
                    if activity:
                        elements.append(Paragraph(
                            f"<b>Activity Restrictions:</b> {_escape_pdf_inline(activity)}",
                            cell_value))

            elif btype == "condition_on_discharge":
                if (discharge_data.get("discharge_type") or "") == "death":
                    continue
                elements.append(_spacer(1, 16))
                condition_discharge = discharge_data.get("condition_on_discharge", "")
                if condition_discharge:
                    elements.append(Paragraph(
                        f"<b>Condition on Discharge:</b> {_escape_pdf_inline(condition_discharge)}",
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
            spaceAfter=4, spaceBefore=8)
        cell_value = _paragraph_style('AdmDetCell', parent=self.styles['Normal'],
            fontSize=8, fontName='Helvetica', textColor=colors.black, spaceAfter=1, leading=10)
        cell_bold = _paragraph_style('AdmDetCellBold', parent=cell_value, fontName='Helvetica-Bold')
        footer_style = _paragraph_style('AdmDetFooter', parent=self.styles['Normal'],
            fontSize=7, fontName='Helvetica-Oblique', textColor=colors.grey, alignment=1)

        def lv(label, value):
            return Paragraph(f"<b>{label}:</b> {value}", cell_value)

        def _str(v):
            if v is None or v == "":
                return "—"
            return str(v)

        def _add_table(headers, rows, col_widths=None):
            if not rows:
                return
            data = [headers] + rows
            if not col_widths:
                n = len(headers)
                col_widths = [page_width / n] * n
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

            hospital_name = hospital_info.get('name', 'HOSPITAL').upper()
            header_text_elems = [Paragraph(hospital_name, title_style)]
            if hospital_info.get('hospital_subname'):
                header_text_elems.append(Paragraph(hospital_info['hospital_subname'], subtitle_style))
            if hospital_info.get('address'):
                header_text_elems.append(Paragraph(hospital_info['address'], subtitle_style))
            contact_parts = []
            if hospital_info.get('email'):
                contact_parts.append(f"Email: {hospital_info['email']}")
            if hospital_info.get('phone'):
                contact_parts.append(f"Phone: {hospital_info['phone']}")
            if contact_parts:
                header_text_elems.append(Paragraph("  |  ".join(contact_parts), subtitle_style))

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
                elements.append(Paragraph(
                    f"<b>{v.get('visit_datetime', '')}</b> — {v.get('visitor_name', '')} "
                    f"({v.get('visit_type', '').replace('_', ' ')})",
                    cell_bold,
                ))
                if v.get('plan_for_today'):
                    elements.append(Paragraph(f"Plan: {v['plan_for_today']}", cell_value))
                if v.get('notes'):
                    elements.append(Paragraph(v['notes'], cell_value))
                elements.append(_spacer(1, 3))

        vitals = payload.get('vitals') or []
        if vitals:
            elements.append(Paragraph("Vitals Record", section_heading))
            v_headers = ['Date/Time', 'BP', 'HR', 'RR', 'Temp', 'SpO2', 'Glucose', 'Pain', 'GCS', 'Flags']
            v_rows = []
            for v in vitals:
                v_rows.append([
                    _str(v.get('recorded_at')),
                    _str(v.get('bp')),
                    _str(v.get('heart_rate')),
                    _str(v.get('respiratory_rate')),
                    _str(v.get('temperature_c')),
                    _str(v.get('spo2')),
                    _str(v.get('blood_glucose')),
                    _str(v.get('pain_score')),
                    _str(v.get('gcs_score')),
                    _str(v.get('abnormal_flags') or ('Abnormal' if v.get('is_abnormal') else '')),
                ])
            _add_table(v_headers, v_rows, [62, 38, 28, 28, 32, 28, 38, 28, 28, 50])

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
            _add_table(m_headers, m_rows, [52, 85, 45, 55, 35, 45, 25, 70])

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
                _add_table(mar_headers, mar_rows, [48, 72, 40, 38, 48, 32, 32, 52, 60])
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
                _add_table(ot_headers, ot_rows, [48, 90, 65, 35, 45, 90])
            if anc_list:
                elements.append(Paragraph("Ancillary Services", cell_bold))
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
                _add_table(a_headers, a_rows, [48, 90, 55, 28, 65, 90])

        investigations = payload.get('investigations') or []
        if investigations:
            elements.append(Paragraph("Investigations", section_heading))
            for inv in investigations:
                elements.append(Paragraph(
                    f"<b>{inv.get('test_name', '')}</b> — {inv.get('order_number', '')} "
                    f"({inv.get('status', '')}) · Ordered {inv.get('order_date', '')}",
                    cell_bold,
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
                    _add_table(r_headers, r_rows, [120, 80, 50, 50])
                else:
                    elements.append(Paragraph("No verified results on file.", cell_value))
                elements.append(_spacer(1, 4))

        notes = payload.get('nursing_notes') or []
        if notes:
            elements.append(Paragraph("Nursing Notes", section_heading))
            for n in notes:
                elements.append(Paragraph(
                    f"<b>{n.get('created_at', '')}</b> — {n.get('nurse_name', '')} "
                    f"({n.get('shift', '')} / {n.get('note_type', '')})",
                    cell_bold,
                ))
                if n.get('content'):
                    for line in str(n['content']).split('\n'):
                        line = line.strip()
                        if line:
                            elements.append(Paragraph(line, cell_value))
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

        is_refund = deposit_data.get('deposit_type') == 'refund'
        amount = float(deposit_data.get('amount', 0))
        receipt_no = deposit_data.get('deposit_number', '')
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
        deposit_type_label = str(deposit_data.get('deposit_type', '')).title() or '-'
        pay_method = str(deposit_data.get('payment_method', '')).title() or 'Cash'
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

        # ----- Amount in words (same inline routine as generate_bill_pdf) -----
        def _amount_to_words(num):
            try:
                ones = ['', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven',
                        'Eight', 'Nine', 'Ten', 'Eleven', 'Twelve', 'Thirteen',
                        'Fourteen', 'Fifteen', 'Sixteen', 'Seventeen', 'Eighteen', 'Nineteen']
                tens = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty',
                        'Sixty', 'Seventy', 'Eighty', 'Ninety']
                num = int(num)
                if num == 0:
                    return "Zero"
                def two(n):
                    return ones[n] if n < 20 else tens[n // 10] + ((' ' + ones[n % 10]) if n % 10 else '')
                def three(n):
                    if n >= 100:
                        return ones[n // 100] + ' Hundred' + (' and ' + two(n % 100) if n % 100 else '')
                    return two(n)
                parts = []
                if num >= 10000000:
                    parts.append(two(num // 10000000) + ' Crore'); num %= 10000000
                if num >= 100000:
                    parts.append(two(num // 100000) + ' Lakh'); num %= 100000
                if num >= 1000:
                    parts.append(two(num // 1000) + ' Thousand'); num %= 1000
                if num > 0:
                    parts.append(three(num))
                return ' '.join(parts) + ' Only'
            except Exception:
                return str(num)

        words_text = f"Rupees {_amount_to_words(abs(amount))}"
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
        if deposit_data.get('notes'):
            elements.append(Paragraph(f"<b>Notes:</b> {deposit_data['notes']}", cell_value))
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

        rows = [
            [Paragraph("Refund No:", label_style), Paragraph(str(refund_data.get('refund_number', '')), value_style),
             Paragraph("Date:", label_style), Paragraph(_fmt_bill_date(refund_data.get('refund_date'), empty=""), value_style)],
            [Paragraph("Patient:", label_style), Paragraph(str(refund_data.get('patient_name', '')), value_style),
             Paragraph("Phone:", label_style), Paragraph(str(refund_data.get('patient_phone', '')), value_style)],
            [Paragraph("Bill No:", label_style), Paragraph(str(refund_data.get('bill_number', '')), value_style),
             Paragraph("Method:", label_style), Paragraph(str(refund_data.get('payment_method', '')).title(), value_style)],
            [Paragraph("Original Payment:", label_style), Paragraph(str(refund_data.get('original_payment_number', '')), value_style),
             Paragraph("Original Amt:", label_style), Paragraph(f"Rs. {float(refund_data.get('original_amount', 0)):,.2f}", value_style)],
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
        elements.append(Paragraph(f"Rs. {float(refund_data.get('amount', 0)):,.2f}", amount_style))
        elements.append(_spacer(1, 10))

        if refund_data.get('reason'):
            elements.append(Paragraph("<b>Reason:</b>", label_style))
            elements.append(Paragraph(str(refund_data['reason']), value_style))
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
            [Paragraph("Original Bill:", label_style), Paragraph(str(cn_data.get('parent_bill_number', '')), value_style),
             Paragraph("Bill Total:", label_style), Paragraph(f"Rs. {float(cn_data.get('parent_bill_total', 0)):,.2f}", value_style)],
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
                    Paragraph(str(it.get('name', '')), value_style),
                    Paragraph(str(it.get('qty', '')), value_style),
                    Paragraph(f"{float(it.get('unit_price', 0)):,.2f}", value_style),
                    Paragraph(f"{float(it.get('total', 0)):,.2f}", value_style),
                ])
            t = Table(body, colWidths=[page_width * 0.55, page_width * 0.10, page_width * 0.17, page_width * 0.18])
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
        elements.append(Paragraph(f"Rs. {float(cn_data.get('amount', 0)):,.2f}", amount_style))
        elements.append(_spacer(1, 10))

        if cn_data.get('reason'):
            elements.append(Paragraph("<b>Reason:</b>", label_style))
            elements.append(Paragraph(str(cn_data['reason']), value_style))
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
                f'<b>Doc No:</b><br/>{doc_number}' if doc_number else '',
                _paragraph_style('DocNum', parent=self.styles['Normal'],
                    fontSize=9, fontName='Helvetica-Bold', alignment=2, textColor=colors.black)
            )

            if has_logo:
                try:
                    logo_img = Image(full_logo_path, width=60, height=60)
                    logo_img.hAlign = 'CENTER'
                    header_table = Table(
                        [[logo_img, centre_elems, doc_num_para]],
                        colWidths=[70, page_width - 70 - 90, 90],
                    )
                except Exception:
                    header_table = Table(
                        [[centre_elems, doc_num_para]],
                        colWidths=[page_width - 90, 90],
                    )
            else:
                header_table = Table(
                    [[centre_elems, doc_num_para]],
                    colWidths=[page_width - 90, 90],
                )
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
                    f'<b>Doc No: {doc_number}</b>',
                    _paragraph_style('DocNumNoH', parent=self.styles['Normal'],
                        fontSize=9, fontName='Helvetica-Bold', alignment=2, textColor=colors.black)
                ))

        elements.append(_spacer(1, 8))
        ctype = consent_data.get('consent_type', '').replace('_', ' ').upper()
        elements.append(Paragraph(f"{ctype} CONSENT FORM", _paragraph_style('CT', parent=self.styles['Normal'],
            fontSize=13, alignment=1, fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=6)))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 8))

        # Patient/admission meta — always shown for all consent types
        mrn = consent_data.get('mrn', '')
        admission_number = consent_data.get('admission_number') or ''
        # In wizard preview mode the admission row doesn't exist yet, but the
        # form is being filled today — fall back to today's date so the
        # printed form has a meaningful "Date" on it.
        admission_date = _fmt_bill_date(consent_data.get('admission_date'), empty="") or _fmt_bill_date(system_now())
        date_label = "Admitted on:" if admission_number else "Date:"
        meta_rows = [
            [Paragraph("Patient:", label_small), Paragraph(str(consent_data.get('patient_name', '')), body),
             Paragraph("MRN:", label_small), Paragraph(str(mrn), body)],
            [Paragraph("Admission #:", label_small), Paragraph(admission_number or '—', body),
             Paragraph("Doctor:", label_small), Paragraph(str(consent_data.get('doctor_name', '')), body)],
            [Paragraph(date_label, label_small), Paragraph(admission_date, body),
             Paragraph("Room:", label_small), Paragraph(str(consent_data.get('room_name', '')), body)],
            [Paragraph("Age / Gender:", label_small),
             Paragraph(f"{consent_data.get('age', '')} / {consent_data.get('gender', '')}", body),
             Paragraph("Phone:", label_small), Paragraph(str(consent_data.get('primary_phone', '')), body)],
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
                    f"{consent_data['emergency_contact_name']}"
                    f"{' (' + consent_data['emergency_contact_relation'] + ')' if consent_data.get('emergency_contact_relation') else ''}"
                    f"{' — ' + consent_data['emergency_contact_phone'] if consent_data.get('emergency_contact_phone') else ''}",
                    body
                ),
                Paragraph("", label_small), Paragraph("", body),
            ])
        if consent_data.get('procedure_name'):
            meta_rows.append([Paragraph("Procedure:", label_small), Paragraph(str(consent_data['procedure_name']), body),
                              Paragraph("Language:", label_small), Paragraph(str(consent_data.get('language', 'english')).title(), body)])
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
        content = consent_data.get('template_content') or 'No template content.'
        elements.append(Paragraph("CONSENT STATEMENT", heading))
        for para in content.split("\n"):
            if para.strip():
                elements.append(Paragraph(para.strip(), body))
        elements.append(_spacer(1, 6))

        if consent_data.get('risks_explained'):
            elements.append(Paragraph("RISKS EXPLAINED", heading))
            elements.append(Paragraph(consent_data['risks_explained'], body))
            elements.append(_spacer(1, 6))

        # Signatures
        elements.append(Paragraph("SIGNATURES", heading))
        signed_by = consent_data.get('signed_by', 'patient')
        sig_label = "Patient" if signed_by == "patient" else f"{signed_by.title()} on behalf of patient"
        sig_lines = [[
            Paragraph(f"<b>{sig_label} Signature:</b><br/><br/>{consent_data.get('patient_signature', '') if consent_data.get('patient_signature_type') == 'typed' else '[drawn signature on file]'}<br/><br/>____________________", body),
            Paragraph(f"<b>Witness:</b><br/><br/>{consent_data.get('witness_name', '') or '—'}<br/><br/>____________________", body),
        ]]
        if signed_by != "patient":
            elements.append(Paragraph(f"<b>Signed by:</b> {signed_by} — {consent_data.get('guardian_name', '')} ({consent_data.get('guardian_relationship', '')})", body))
        sig_table = Table(sig_lines, colWidths=[page_width / 2, page_width / 2])
        sig_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING', (0, 0), (-1, -1), 10),
        ]))
        elements.append(sig_table)
        elements.append(_spacer(1, 6))
        elements.append(Paragraph(f"Signed at: {_fmt_system_dt(consent_data.get('signed_at', ''), fmt='%d/%m/%Y', empty='')}", body))

        if consent_data.get('withdrawn_at'):
            elements.append(_spacer(1, 10))
            elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
            elements.append(Paragraph("<b>CONSENT WITHDRAWN</b>", heading))
            elements.append(Paragraph(f"Withdrawn at: {consent_data['withdrawn_at']}", body))
            elements.append(Paragraph(f"Reason: {consent_data.get('withdrawal_reason', '')}", body))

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
            text = "—" if value is None or str(value).strip() == "" else str(value)
            return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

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
                Paragraph(str(payload.get('patient_name') or '—'), body),
                Paragraph("MRN:", label_small),
                Paragraph(str(payload.get('mrn') or '—'), body),
            ],
            [
                Paragraph("Admission #:", label_small),
                Paragraph(str(payload.get('admission_number') or '—'), body),
                Paragraph("Doctor:", label_small),
                Paragraph(str(payload.get('doctor_name') or '—'), body),
            ],
            [
                Paragraph("Admitted on:", label_small),
                Paragraph(_fmt_bill_date(payload.get('admission_date'), empty="") or '—', body),
                Paragraph("Ward / Bed:", label_small),
                Paragraph(str(payload.get('ward_bed') or '—'), body),
            ],
            [
                Paragraph("Age / Gender:", label_small),
                Paragraph(f"{payload.get('age') or ''} / {payload.get('gender') or ''}", body),
                Paragraph("Phone:", label_small),
                Paragraph(str(payload.get('primary_phone') or '—'), body),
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
            text = (text or '').strip()
            if not text:
                continue
            any_section = True
            elements.append(Paragraph(title.upper(), heading))
            for line in text.split('\n'):
                if line.strip():
                    elements.append(Paragraph(line.strip().replace('&', '&amp;').replace('<', '&lt;'), body))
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
        elements.append(Paragraph("SIGNATURES", heading))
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
            elements.append(Paragraph(f"Certificate No: {cert_data['death_certificate_number']}",
                _paragraph_style('CN', parent=self.styles['Normal'], fontSize=10, alignment=1, textColor=colors.black)))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 10))

        rows = [
            [Paragraph("Name of Deceased:", label), Paragraph(str(cert_data.get('patient_name', '')), value)],
            [Paragraph("Age / Gender:", label), Paragraph(_age_gender_str(cert_data, gender=cert_data.get('gender', ''), age_key='age') or str(cert_data.get('gender', '')), value)],
            [Paragraph("MRN:", label), Paragraph(str(cert_data.get('mrn', '')), value)],
            [Paragraph("Admission No:", label), Paragraph(str(cert_data.get('admission_number', '')), value)],
            [Paragraph("Admitted On:", label), Paragraph(_fmt_system_dt(cert_data.get('admission_date', ''), fmt="%d/%m/%Y", empty=""), value)],
            [Paragraph("Date of Death:", label), Paragraph(_fmt_system_dt(cert_data.get('discharge_date', ''), fmt="%d/%m/%Y", empty=""), value)],
            [Paragraph("Time of Death:", label), Paragraph(_fmt_system_dt(cert_data.get('time_of_death', ''), fmt="%d/%m/%Y %H:%M", empty=""), value)],
            [Paragraph("Cause of Death:", label), Paragraph(str(cert_data.get('cause_of_death', '')), value)],
            [Paragraph("Treating Doctor:", label), Paragraph(str(cert_data.get('treating_doctor', '')), value)],
            [Paragraph("MLC Required:", label), Paragraph("Yes" if cert_data.get('mlc_required') else "No", value)],
        ]
        if cert_data.get('mlc_required') and cert_data.get('mlc_number'):
            rows.append([Paragraph("MLC No:", label), Paragraph(str(cert_data['mlc_number']), value)])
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
                [Paragraph("Handed over to:", label), Paragraph(str(cert_data.get('body_handed_over_to', '')), value)],
                [Paragraph("Relationship:", label), Paragraph(str(cert_data.get('body_handover_relationship', '')), value)],
                [Paragraph("Date/Time:", label), Paragraph(_fmt_system_dt(cert_data.get('body_handover_time', ''), fmt="%d/%m/%Y %H:%M", empty=""), value)],
                [Paragraph("ID Proof:", label), Paragraph(str(cert_data.get('body_handover_id_proof', '')), value)],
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
            [Paragraph("Patient Name:", label), Paragraph(str(dama_data.get('patient_name', '')), value)],
            [Paragraph("MRN:", label), Paragraph(str(dama_data.get('mrn', '')), value)],
            [Paragraph("Age / Gender:", label),
             Paragraph(f"{dama_data.get('age', '')} / {dama_data.get('gender', '')}", value)],
            [Paragraph("Admission No:", label), Paragraph(str(dama_data.get('admission_number', '')), value)],
            [Paragraph("Attending Doctor:", label), Paragraph(str(dama_data.get('doctor_name', '')), value)],
            [Paragraph("Admission Date:", label), Paragraph(_fmt_system_dt(dama_data.get('admission_date', ''), fmt="%d/%m/%Y", empty=""), value)],
            [Paragraph("Discharge Date/Time:", label), Paragraph(_fmt_system_dt(dama_data.get('discharge_date', ''), fmt="%d/%m/%Y %H:%M", empty=""), value)],
            [Paragraph("Language Used:", label), Paragraph(str(dama_data.get('language_used', '')).title(), value)],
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
        elements.append(Paragraph((dama_data.get('medical_advice_given') or '').replace('\n', '<br/>'), body))

        elements.append(Paragraph("RISKS EXPLAINED", heading))
        elements.append(Paragraph((dama_data.get('risks_explained') or '').replace('\n', '<br/>'), body))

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

        # Signatures
        elements.append(_spacer(1, 14))
        signed_label = "Patient Signature" if dama_data.get('signed_by') == 'patient' else "Guardian Signature"
        primary_sig_text = dama_data.get('primary_signature') or ''
        if dama_data.get('primary_signature_type') == 'typed':
            sig_para = Paragraph(f"<i>{primary_sig_text}</i>", value)
        else:
            sig_para = Paragraph("(signed)", value)

        guardian_block = ""
        if dama_data.get('signed_by') == 'guardian':
            guardian_block = (
                f"<br/>Guardian: {dama_data.get('guardian_name', '')}"
                f"<br/>Relationship: {dama_data.get('guardian_relationship', '')}"
            )

        sig_table = Table([
            [
                Paragraph(f"____________________<br/><b>{signed_label}</b>{guardian_block}<br/>{sig_para.text if hasattr(sig_para, 'text') else primary_sig_text}", value),
                Paragraph(
                    f"____________________<br/><b>Witness</b><br/>"
                    f"{dama_data.get('witness_name', '')}"
                    f"{(' (' + dama_data['witness_designation'] + ')') if dama_data.get('witness_designation') else ''}",
                    value),
            ]
        ], colWidths=[page_width / 2, page_width / 2])
        sig_table.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING', (0, 0), (-1, -1), 30),
        ]))
        elements.append(sig_table)

        if dama_data.get('notes'):
            elements.append(_spacer(1, 10))
            elements.append(Paragraph("ADDITIONAL NOTES", heading))
            elements.append(Paragraph(dama_data['notes'].replace('\n', '<br/>'), body))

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
        rows = [
            [Paragraph("Pass Number", label), Paragraph(payload.get('pass_number', '-'), value),
             Paragraph("Issued at", label), Paragraph(_fmt_system_dt(payload.get('issued_at', '-'), fmt="%d/%m/%Y %H:%M", empty="-"), value)],
            [Paragraph("Admission No", label), Paragraph(payload.get('admission_number', '-'), value),
             Paragraph("MRN", label), Paragraph(payload.get('mrn', '-'), value)],
            [Paragraph("Patient Name", label), Paragraph(payload.get('patient_name', '-'), value),
             Paragraph("Attendant", label), Paragraph(payload.get('attendant_name', '-'), value)],
            [Paragraph("Vehicle No.", label), Paragraph(payload.get('vehicle_no', '-'), value),
             Paragraph("Relationship", label), Paragraph(payload.get('attendant_relationship', '-'), value)],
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
                f"OVERRIDE issued with Rs. {float(payload.get('outstanding_at_issue') or 0):,.2f} outstanding",
                warn))
            if payload.get('override_reason'):
                elements.append(Paragraph(f"Reason: {payload['override_reason']}", value))
            elements.append(_spacer(1, 10))
        else:
            elements.append(Paragraph("Bill cleared — outstanding balance Rs. 0.00", value))
            elements.append(_spacer(1, 10))

        if payload.get('notes'):
            elements.append(Paragraph(f"<b>Notes:</b> {payload['notes']}", value))
            elements.append(_spacer(1, 10))

        elements.append(Paragraph(f"QR Token: {payload.get('qr_token', '-')}",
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
        issued_by = payload.get('issued_by_name', '-') or '-'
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
        page_width = landscape(A4)[0] - 40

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
            elements.append(_spacer(1, 50))

        elements.append(_spacer(1, 6))
        elements.append(Paragraph(
            f"DOCTOR PRODUCTIVITY — {payload.get('date_from', '')} to {payload.get('date_to', '')}",
            _paragraph_style('H', parent=self.styles['Normal'], fontSize=12, alignment=1,
                fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=2)))
        elements.append(Paragraph(f"{payload.get('doctor_count', 0)} doctor(s)", sub_style))
        elements.append(_spacer(1, 6))

        rows = payload.get("rows", [])
        if not rows:
            elements.append(Paragraph("No activity in this date range.",
                _paragraph_style('N', parent=self.styles['Normal'], fontSize=10, alignment=1)))
        else:
            header = ["Doctor", "Adm", "Dis", "Death", "Re-30d",
                      "OT-Sur", "OT-An", "Visits", "Avg LOS",
                      "Visit (Rs.)", "OT Surgeon (Rs.)", "OT Anaes (Rs.)", "Total (Rs.)"]
            data_rows = [[Paragraph(h, cell_b) for h in header]]
            for r in rows:
                data_rows.append([
                    Paragraph(r["doctor_name"], cell),
                    Paragraph(str(r["admissions"]), cell),
                    Paragraph(str(r["discharges"]), cell),
                    Paragraph(str(r["deaths"]), cell),
                    Paragraph(str(r["readmissions_30d"]), cell),
                    Paragraph(str(r["ot_as_surgeon"]), cell),
                    Paragraph(str(r["ot_as_anaesthetist"]), cell),
                    Paragraph(str(r["visits"]), cell),
                    Paragraph(str(r["average_los_days"]) if r["average_los_days"] is not None else "—", cell),
                    Paragraph(f'{r["visit_fees_billed"]:,.0f}', cell),
                    Paragraph(f'{r["ot_surgeon_fees"]:,.0f}', cell),
                    Paragraph(f'{r["ot_anaesthetist_fees"]:,.0f}', cell),
                    Paragraph(f'{r["total_billed_attributable"]:,.0f}', cell_b),
                ])
            # Column widths sized so the doctor name has room and money cols don't wrap
            col_widths = [
                page_width * 0.18,  # doctor
                page_width * 0.04, page_width * 0.04, page_width * 0.04, page_width * 0.05,  # adm, dis, death, re30
                page_width * 0.04, page_width * 0.04, page_width * 0.05,  # ot s, ot a, visits
                page_width * 0.05,  # avg LOS
                page_width * 0.10, page_width * 0.11, page_width * 0.11, page_width * 0.15,  # money
            ]
            t = Table(data_rows, colWidths=col_widths, repeatRows=1)
            t.setStyle(_table_style([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e0e0e0')),
                ('GRID', (0, 0), (-1, -1), 0.4, colors.grey),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('ALIGN', (1, 0), (-1, -1), 'RIGHT'),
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
            elements.append(_spacer(1, 60))

        elements.append(_spacer(1, 6))
        elements.append(Paragraph(f"MONTHLY OUTCOMES — {payload.get('month', '')}",
            _paragraph_style('H', parent=self.styles['Normal'], fontSize=14, alignment=1,
                fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))

        # Totals tiles
        t = payload.get("totals", {})
        def _tile(v, l):
            tbl = Table([[Paragraph(str(v), big)], [Paragraph(l, bigsmall)]],
                        colWidths=[page_width / 5 - 4])
            tbl.setStyle(_table_style([('VALIGN', (0, 0), (-1, -1), 'MIDDLE')]))
            return tbl

        elements.append(_spacer(1, 8))
        tiles_row = Table([[
            _tile(t.get("admissions", 0), "Admissions"),
            _tile(t.get("discharges", 0), "Discharges"),
            _tile(t.get("deaths", 0), "Deaths"),
            _tile(f'{t.get("mortality_rate_pct", 0)}%', "Mortality"),
            _tile(f'{t.get("readmission_rate_pct", 0)}%', "Readmit"),
        ]], colWidths=[page_width / 5] * 5)
        tiles_row.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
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
                rows.append([Paragraph(str(k), cell), Paragraph(str(v), cell)])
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
            rows.append([Paragraph(dept, cell), Paragraph(str(s.get("count", 0)), cell),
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
            elements.append(_spacer(1, 80))

        elements.append(_spacer(1, 8))
        elements.append(Paragraph("NURSE SHIFT HANDOVER",
            _paragraph_style('H', parent=self.styles['Normal'], fontSize=14, alignment=1,
                fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 6))

        meta_rows = [
            [Paragraph("Patient:", label), Paragraph(str(payload.get('patient_name', '')), value)],
            [Paragraph("MRN:", label), Paragraph(str(payload.get('mrn', '')), value)],
            [Paragraph("Admission No:", label), Paragraph(str(payload.get('admission_number', '')), value)],
            [Paragraph("Room / Bed:", label),
             Paragraph(f"{payload.get('room', '')} / {payload.get('bed', '')}", value)],
            [Paragraph("Shift Ending:", label), Paragraph(str(payload.get('from_shift', '')).title(), value)],
            [Paragraph("Handover At:", label), Paragraph(_fmt_system_dt(payload.get('handover_date', ''), fmt="%d/%m/%Y %H:%M", empty=""), value)],
            [Paragraph("From Nurse:", label), Paragraph(str(payload.get('from_nurse', '')), value)],
            [Paragraph("To Nurse:", label), Paragraph(str(payload.get('to_nurse', '') or '— (unassigned)'), value)],
            [Paragraph("Acknowledged:", label), Paragraph(str(payload.get('acknowledged_at', '') or '— pending'), value)],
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
            txt = (payload.get(key) or "").strip()
            if not txt:
                continue
            elements.append(Paragraph(sec_title, section))
            elements.append(Paragraph(txt.replace('\n', '<br/>'), body))

        elements.append(_spacer(1, 20))
        sig_table = Table([[
            Paragraph(f"____________________<br/>Outgoing Nurse: {payload.get('from_nurse', '')}", value),
            Paragraph(f"____________________<br/>Incoming Nurse: {payload.get('to_nurse', '') or '___________________'}", value),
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
            elements.append(_spacer(1, 60))

        elements.append(_spacer(1, 6))
        as_of = payload.get("as_of", "")
        as_of_h = _fmt_system_dt(as_of, fmt="%d/%m/%Y %H:%M", empty=as_of or "")
        elements.append(Paragraph(f"DAILY CENSUS REPORT — {as_of_h}",
            _paragraph_style('H', parent=self.styles['Normal'], fontSize=13, alignment=1,
                fontName='Helvetica-Bold', textColor=colors.black, spaceAfter=4)))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))

        # Totals strip — five tiles
        t = payload.get("totals", {})
        tile = lambda v, l: Table([[Paragraph(str(v), big)], [Paragraph(l, bigsmall)]],
            colWidths=[page_width / 5 - 4])
        for tbl in (tile(t.get("total_beds", 0), "Total beds"),
                    tile(t.get("occupied", 0), "Occupied"),
                    tile(t.get("free", 0), "Free"),
                    tile(t.get("cleaning", 0), "Cleaning"),
                    tile(f'{t.get("occupancy_pct", 0)}%', "Occupancy")):
            tbl.setStyle(_table_style([('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f5f5f5')),
                ('BOX', (0, 0), (-1, -1), 0.4, colors.grey)]))
        elements.append(_spacer(1, 8))
        tiles_row = Table([[
            tile(t.get("total_beds", 0), "Total beds"),
            tile(t.get("occupied", 0), "Occupied"),
            tile(t.get("free", 0), "Free"),
            tile(t.get("cleaning", 0), "Cleaning"),
            tile(f'{t.get("occupancy_pct", 0)}%', "Occupancy"),
        ]], colWidths=[page_width / 5] * 5)
        tiles_row.setStyle(_table_style([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#fafafa')),
            ('BOX', (0, 0), (-1, -1), 0.4, colors.grey),
            ('GRID', (0, 0), (-1, -1), 0.3, colors.lightgrey),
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
        for d in payload.get("by_department", []):
            rows.append([
                Paragraph(d["department"], cell),
                Paragraph(str(d["rooms"]), cell),
                Paragraph(str(d["total_beds"]), cell),
                Paragraph(str(d["occupied"]), cell),
                Paragraph(str(d["free"]), cell),
                Paragraph(str(d["cleaning"]), cell),
                Paragraph(str(d.get("on_leave", 0)), cell),
            ])
        dept_table = Table(rows, colWidths=[page_width * 0.30] + [page_width * 0.117] * 6, repeatRows=1)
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
        for ty in payload.get("by_room_type", []):
            rows.append([
                Paragraph(ty["room_type"], cell),
                Paragraph(str(ty["total_beds"]), cell),
                Paragraph(str(ty["occupied"]), cell),
                Paragraph(str(ty["free"]), cell),
                Paragraph(str(ty["cleaning"]), cell),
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

        mlc_meta = [
            [Paragraph("MLC Number:", label), Paragraph(str(mlc_data.get('mlc_number') or '—'), value),
             Paragraph("MLC Type:", label), Paragraph(mlc_type_labels.get(mlc_data.get('mlc_type'), mlc_data.get('mlc_type') or '—'), value)],
            [Paragraph("Admission No:", label), Paragraph(str(mlc_data.get('admission_number', '')), value),
             Paragraph("Admission Date:", label), Paragraph(_fmt_system_dt(mlc_data.get('admission_date', ''), fmt="%d/%m/%Y %H:%M", empty=""), value)],
            [Paragraph("Police Informed:", label), Paragraph(str(mlc_data.get('police_station_informed') or '—'), value),
             Paragraph("Informed At:", label), Paragraph(_fmt_system_dt(mlc_data.get('mlc_informed_at') or '', fmt="%d/%m/%Y %H:%M", empty="—"), value)],
        ]
        t = Table(mlc_meta, colWidths=[page_width*0.18, page_width*0.32, page_width*0.18, page_width*0.32])
        t.setStyle(_table_style([('VALIGN', (0,0), (-1,-1), 'TOP'), ('BOTTOMPADDING', (0,0), (-1,-1), 4)]))
        elements.append(t)

        elements.append(Paragraph("PATIENT DETAILS", heading))
        pat_meta = [
            [Paragraph("Name:", label), Paragraph(str(mlc_data.get('patient_name', '')), value),
             Paragraph("Age / Gender:", label), Paragraph(f"{mlc_data.get('age', '')} / {mlc_data.get('gender', '')}", value)],
            [Paragraph("Phone:", label), Paragraph(str(mlc_data.get('phone') or '—'), value),
             Paragraph("Address:", label), Paragraph(str(mlc_data.get('address') or '—'), value)],
            [Paragraph("Brought By:", label), Paragraph(str(mlc_data.get('brought_by') or '—'), value),
             Paragraph("Arrival Mode:", label), Paragraph(str(mlc_data.get('arrival_mode') or '—').replace('_', ' ').title(), value)],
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
        elements.append(Paragraph((mlc_data.get('chief_complaint') or '—').replace('\n', '<br/>'), body))
        if mlc_data.get('ambulance_details'):
            elements.append(Paragraph(f"<b>Ambulance:</b> {mlc_data.get('ambulance_details')}", body))

        elements.append(Paragraph("ATTENDING DOCTOR", heading))
        elements.append(Paragraph(str(mlc_data.get('doctor_name', '')), body))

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

        meta = [
            [Paragraph("Patient Name:", label), Paragraph(str(rel.get('patient_name', '')), value),
             Paragraph("MRN:", label), Paragraph(str(rel.get('mrn', '')), value)],
            [Paragraph("Age / Gender:", label), Paragraph(f"{rel.get('age', '')} / {rel.get('gender', '')}", value),
             Paragraph("Admission No:", label), Paragraph(str(rel.get('admission_number', '')), value)],
            [Paragraph("Date / Time of Death:", label), Paragraph(_fmt_system_dt(rel.get('death_date', ''), fmt="%d/%m/%Y %H:%M", empty=""), value),
             Paragraph("Attending Doctor:", label), Paragraph(str(rel.get('doctor_name', '')), value)],
            [Paragraph("MLC:", label), Paragraph(("Yes — " + rel.get('mlc_number', '')) if rel.get('is_mlc') else "No", value),
             Paragraph("Mortuary Slot:", label), Paragraph(str(rel.get('mortuary_slot') or '—'), value)],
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
            [Paragraph("Embalming:", label), Paragraph("Done — " + (rel.get('embalmed_by') or '') if rel.get('embalming_done') else "Not done", value),
             Paragraph("Embalmed at:", label), Paragraph(_fmt_system_dt(rel.get('embalming_at') or '', fmt="%d/%m/%Y %H:%M", empty="—"), value)],
            [Paragraph("Post-mortem:", label),
             Paragraph(("Required @ " + (rel.get('pm_hospital') or '—')) if rel.get('post_mortem_required') else "Not required", value),
             Paragraph("PM completed:", label), Paragraph(_fmt_system_dt(rel.get('pm_completed_at') or '', fmt="%d/%m/%Y %H:%M", empty="—"), value)],
            [Paragraph("PM Doctor:", label), Paragraph(str(rel.get('pm_doctor') or '—'), value),
             Paragraph("PM Report No.:", label), Paragraph(str(rel.get('pm_report_number') or '—'), value)],
            [Paragraph("Police NOC:", label),
             Paragraph(("Received #" + (rel.get('police_noc_number') or '')) if rel.get('police_noc_received') else "Not received", value),
             Paragraph("NOC at:", label), Paragraph(_fmt_system_dt(rel.get('police_noc_received_at') or '', fmt="%d/%m/%Y %H:%M", empty="—"), value)],
        ]
        tm = Table(m, colWidths=[page_width*0.18, page_width*0.32, page_width*0.18, page_width*0.32])
        tm.setStyle(_table_style([('VALIGN', (0,0), (-1,-1), 'TOP'), ('BOTTOMPADDING', (0,0), (-1,-1), 4)]))
        elements.append(tm)

        elements.append(Paragraph("RELEASED TO", heading))
        r = [
            [Paragraph("Name:", label), Paragraph(str(rel.get('released_to_name', '')), value),
             Paragraph("Relationship:", label), Paragraph(str(rel.get('released_to_relationship', '')), value)],
            [Paragraph("Phone:", label), Paragraph(str(rel.get('released_to_phone') or '—'), value),
             Paragraph("ID Proof:", label),
             Paragraph(f"{rel.get('released_to_id_proof_type', '').title()} — {rel.get('released_to_id_proof_number', '')}", value)],
            [Paragraph("Address:", label), Paragraph(str(rel.get('released_to_address') or '—'), value),
             Paragraph("Released at:", label), Paragraph(_fmt_system_dt(rel.get('body_released_at') or '', fmt="%d/%m/%Y %H:%M", empty="—"), value)],
        ]
        tr = Table(r, colWidths=[page_width*0.18, page_width*0.32, page_width*0.18, page_width*0.32])
        tr.setStyle(_table_style([('VALIGN', (0,0), (-1,-1), 'TOP'), ('BOTTOMPADDING', (0,0), (-1,-1), 4)]))
        elements.append(tr)

        if rel.get('transport_details'):
            elements.append(Paragraph("TRANSPORT", heading))
            elements.append(Paragraph(str(rel.get('transport_details')), body))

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

            name = (hospital_info.get('name') or 'PHARMACY').upper()
            header_text_elems = [Paragraph(name, title_style)]
            sub = hospital_info.get('hospital_subname')
            if sub:
                header_text_elems.append(Paragraph(sub, sub_style))
            addr = hospital_info.get('address')
            if addr:
                header_text_elems.append(Paragraph(addr, sub_style))
            contact_parts = []
            if hospital_info.get('email'):
                contact_parts.append(f"Email: {hospital_info['email']}")
            if hospital_info.get('phone'):
                contact_parts.append(f"Phone: {hospital_info['phone']}")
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
                elements.append(Paragraph(esc(addr), center_sub))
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
        col_ws = [22, 108, 58, 22, 48, 42, 38, 32, 32, 32, 42, 50]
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
            qty_text = it.get('qty_display') or f"{it.get('quantity', 0):g}"
            sgst = it.get('sgst_pct') or 0
            cgst = it.get('cgst_pct') or 0
            # If only combined tax_pct is present, split evenly for display
            if not sgst and not cgst and (it.get('tax_pct') or 0):
                half = float(it.get('tax_pct') or 0) / 2.0
                sgst = cgst = half
            rows.append([
                Paragraph(str(i), cell_sm),
                Paragraph(esc(it.get('medicine_name') or ''), cell_sm),
                Paragraph(esc(it.get('manufacturer') or ''), cell_sm),
                Paragraph(esc(it.get('schedule') or ''), cell_sm),
                Paragraph(esc(it.get('batch_number') or ''), cell_sm),
                Paragraph(esc(_fmt_exp(it.get('expiry_date'))), cell_sm),
                Paragraph(esc(it.get('hsn_code') or ''), cell_sm),
                Paragraph(f"{float(sgst):g}", cell_sm),
                Paragraph(f"{float(cgst):g}", cell_sm),
                Paragraph(str(qty_text), cell_sm),
                Paragraph(f"{float(it.get('rate') or 0):.2f}", cell_sm),
                Paragraph(f"{float(it.get('line_total') or 0):.2f}", cell_sm),
            ])

        items_tbl = Table(rows, colWidths=col_ws, repeatRows=1)
        items_tbl.setStyle(_table_style([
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
        ]))
        elements.append(items_tbl)
        elements.append(_spacer(1, 3))

        # ── Totals: SGST/CGST left; Total/Net/Paid right ──────────────────
        sgst_tax = float(sale_data.get('sgst_tax') or 0)
        cgst_tax = float(sale_data.get('cgst_tax') or 0)
        total_amt = float(sale_data.get('total_amt') if sale_data.get('total_amt') is not None
                          else sale_data.get('grand_total') or 0)
        net_amt = float(sale_data.get('net_amt') if sale_data.get('net_amt') is not None
                        else sale_data.get('grand_total') or 0)
        paid_amt = float(sale_data.get('paid_amt') if sale_data.get('paid_amt') is not None
                         else net_amt)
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
        disc = float(sale_data.get('discount_total') or 0)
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
        elements.append(tot_tbl)

        if is_voided:
            elements.append(_spacer(1, 3))
            elements.append(Paragraph(
                f"<i>VOIDED — {esc(sale_data.get('void_reason') or 'no reason recorded')}</i>",
                _paragraph_style('PhVoid', parent=cell, fontSize=8, textColor=colors.red),
            ))

        elements.append(_spacer(1, 3))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 2))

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
            _paragraph_style('PhBillStar', parent=cell, alignment=1, fontSize=7),
        )
        sig = Paragraph(
            "<br/>Signature",
            _paragraph_style('PhSig', parent=cell, alignment=2, fontSize=7),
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
        elements.append(foot)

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
                elements.append(Paragraph(esc(addr), center_sub))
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
            gst_cols = [("IGST%", 32)]
        else:
            gst_cols = [("SGST%", 32), ("CGST%", 32)]
        name_w = 108 + (64 - sum(w for _, w in gst_cols))
        col_ws = [22, name_w, 58, 22, 48, 42, 38] + [w for _, w in gst_cols] + [32, 42, 50]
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
                qty = float(it.get('quantity') or 0)
                free = float(it.get('free_quantity') or 0)
                qty_text = f"{qty:g}+{free:g}" if free > 0 else f"{qty:g}"
            sgst = float(it.get('sgst_pct') or 0)
            cgst = float(it.get('cgst_pct') or 0)
            igst = float(it.get('igst_pct') or 0) or (sgst + cgst)
            if gst_treatment == 'none':
                gst_cells = []
            elif gst_treatment == 'inter':
                gst_cells = [Paragraph(f"{igst:g}", cell_sm)]
            else:
                gst_cells = [Paragraph(f"{sgst:g}", cell_sm), Paragraph(f"{cgst:g}", cell_sm)]
            rate = float(it.get('purchase_rate') or it.get('rate') or 0)
            rows.append([
                Paragraph(str(i), cell_sm),
                Paragraph(esc(it.get('medicine_name') or ''), cell_sm),
                Paragraph(esc(it.get('manufacturer') or ''), cell_sm),
                Paragraph(esc(it.get('schedule') or ''), cell_sm),
                Paragraph(esc(it.get('batch_number') or ''), cell_sm),
                Paragraph(esc(_fmt_exp(it.get('expiry_date'))), cell_sm),
                Paragraph(esc(it.get('hsn_code') or ''), cell_sm),
                *gst_cells,
                Paragraph(str(qty_text), cell_sm),
                Paragraph(f"{rate:.2f}", cell_sm),
                Paragraph(f"{float(it.get('line_total') or 0):.2f}", cell_sm),
            ])

        items_tbl = Table(rows, colWidths=col_ws, repeatRows=1)
        items_tbl.setStyle(_table_style([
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
        ]))
        elements.append(items_tbl)
        elements.append(_spacer(1, 3))

        # ── Totals: SGST/CGST left; discounts + grand total right ─────────
        sgst_tax = float(purchase_data.get('sgst_tax') or 0)
        cgst_tax = float(purchase_data.get('cgst_tax') or 0)
        total_amt = float(purchase_data.get('total_amt') if purchase_data.get('total_amt') is not None
                          else purchase_data.get('subtotal') or 0)
        net_amt = float(purchase_data.get('net_amt') if purchase_data.get('net_amt') is not None
                        else purchase_data.get('grand_total') or 0)
        prepared = purchase_data.get('prepared_by') or 'PHARMACY'
        printed = purchase_data.get('printed_by') or prepared

        bill_disc = float(purchase_data.get('bill_discount_amount') or 0)
        line_disc = max(0.0, float(purchase_data.get('total_discount') or 0) - bill_disc)

        igst_tax = float(purchase_data.get('igst_tax') or 0)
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
            Paragraph(f"<b>Subtotal :</b> {float(purchase_data.get('subtotal') or 0):.2f}", cell),
        ]
        if line_disc > 0:
            right_lines.append(Paragraph(f"<b>Line Discount :</b> {line_disc:.2f}", cell))
        if bill_disc > 0:
            right_lines.append(Paragraph(f"<b>Bill Discount :</b> {bill_disc:.2f}", cell))
        total_tax = float(purchase_data.get('total_tax') or 0)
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
        elements.append(tot_tbl)

        if status in ('revoked', 'revoked_partial'):
            elements.append(_spacer(1, 3))
            elements.append(Paragraph(
                f"<i>REVOKED — {esc(purchase_data.get('revoke_reason') or 'no reason recorded')}</i>",
                _paragraph_style('PhPurchRev', parent=cell, fontSize=8, textColor=colors.red),
            ))

        if purchase_data.get('notes'):
            elements.append(_spacer(1, 2))
            elements.append(Paragraph(
                f"<b>Notes :</b> {esc(purchase_data.get('notes'))}",
                _paragraph_style('PhPurchNotes', parent=cell, fontSize=6.5),
            ))

        elements.append(_spacer(1, 3))
        elements.append(_hr_flowable(width="100%", thickness=0.5, color=colors.black))
        elements.append(_spacer(1, 2))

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
            _paragraph_style('PhPurchStar', parent=cell, alignment=1, fontSize=7),
        )
        sig = Paragraph(
            "<br/>Signature",
            _paragraph_style('PhPurchSig', parent=cell, alignment=2, fontSize=7),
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
        elements.append(foot)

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
            return Paragraph(f"<b>{label}:</b> {value}", cell)

        meta_rows = [
            [lv("Transfer #", transfer_data.get('transfer_number', '')),
             lv("Date", str(transfer_data.get('entry_date') or '')),
             lv("Status", (transfer_data.get('status') or '—').upper())],
            [lv("From", transfer_data.get('from_store_name') or '—'),
             lv("To", transfer_data.get('to_store_name') or '—'),
             lv("Items", str(transfer_data.get('item_count') or 0))],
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
            rows.append([
                Paragraph(str(i), cell),
                Paragraph(str(it.get('medicine_name') or ''), cell),
                Paragraph(str(it.get('batch_number') or ''), cell),
                Paragraph(str(it.get('quantity') or ''), cell),
            ])
        tbl = Table(rows, colWidths=[page_width * 0.06, page_width * 0.44, page_width * 0.25, page_width * 0.25])
        tbl.setStyle(_table_style([
            ('BOX', (0, 0), (-1, -1), 0.5, colors.black),
            ('INNERGRID', (0, 0), (-1, -1), 0.25, colors.grey),
            ('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ]))
        elements.append(tbl)

        if transfer_data.get('notes'):
            elements.append(_spacer(1, 10))
            elements.append(Paragraph(f"<b>Notes:</b> {transfer_data['notes']}",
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
            return Paragraph(f"<b>{label}:</b> {value}", cell)

        meta_rows = [
            [lv("Rx #", dispense_data.get('prescription_number', '')),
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
            rows.append([
                Paragraph(str(i), cell),
                Paragraph(str(ln.get('medicine_name') or ''), cell),
                Paragraph(str(ln.get('batch_number') or '—'), cell),
                Paragraph(f"{ln.get('quantity', 0)}", cell),
            ])
        tbl = Table(rows, colWidths=[20, page_width - 200, 80, 80])
        tbl.setStyle(_table_style([
            ('BOX', (0, 0), (-1, -1), 0.5, colors.black),
            ('INNERGRID', (0, 0), (-1, -1), 0.25, colors.grey),
            ('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey),
            ('ALIGN', (3, 1), (3, -1), 'RIGHT'),
            ('FONTSIZE', (0, 0), (-1, -1), 8),
        ]))
        elements.append(tbl)

        if dispense_data.get('notes'):
            elements.append(_spacer(1, 8))
            elements.append(Paragraph(f"<b>Notes:</b> {dispense_data['notes']}",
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
                f"<b>Period:</b> {period.get('from') or '—'} to {period.get('to') or '—'} "
                f"&nbsp;&nbsp;&nbsp;<b>Entries:</b> {len(rows)}",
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
            out.append([
                Paragraph(d_str, cell),
                Paragraph(str(r.get('sale_number') or ''), cell),
                Paragraph(str(r.get('medicine_name') or ''), cell),
                Paragraph(str(r.get('schedule') or '').replace('_', ' ').title(), cell),
                Paragraph(f"{r.get('quantity', 0)}", cell),
                Paragraph(str(r.get('batch_number') or '—'), cell),
                Paragraph(str(r.get('patient_name') or '—'), cell),
                Paragraph(str(r.get('patient_phone') or '—'), cell),
                Paragraph(str(r.get('doctor_name') or '—'), cell),
            ])
        tbl = Table(out, colWidths=[
            65, 70, page_width * 0.18, 55, 28, 55,
            page_width * 0.15, 60, page_width * 0.13,
        ], repeatRows=1)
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
                f"<b>Period:</b> {period.get('from') or '—'} to {period.get('to') or '—'}"
            )
        sub_bits.append(f"<b>Rows:</b> {row_count}")
        for k, v in (meta or {}).items():
            sub_bits.append(f"<b>{k}:</b> {v}")
        elements.append(Paragraph("&nbsp;&nbsp;&nbsp;".join(sub_bits), sub))
        elements.append(_spacer(1, 6))

        def _append_table(spec):
            cols = spec.get("columns") or []
            spec_rows = spec.get("rows") or []
            heading = spec.get("title")
            if heading and len(table_specs) > 1:
                elements.append(Paragraph(heading, section_p))
            out = [[Paragraph(c.get('label', c['key']), header_p) for c in cols]]
            for r in spec_rows:
                cells = []
                for c in cols:
                    val = r.get(c['key']) if isinstance(r, dict) else getattr(r, c['key'], None)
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
                    cells.append(Paragraph(s, cell))
                out.append(cells)
            if not cols:
                return
            weights = [float(c.get('width', 1)) for c in cols]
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
                a = (c.get('align') or 'LEFT').upper()
                if a in ('RIGHT', 'CENTER'):
                    style.append(('ALIGN', (col_idx, 1), (col_idx, -1), a))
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
            return Paragraph(f"<b>{label}:</b> {value}", cell)

        sd_str = _fmt_bill_date(sale_data.get("sale_date"), empty="")

        meta = Table(
            [
                [
                    lv("Sale #", sale_data.get("sale_number", "")),
                    lv("Date", sd_str),
                    lv("Payment", (sale_data.get("payment_type") or "—").upper()),
                ],
                [
                    lv("Customer", sale_data.get("customer_name") or "Walk-in"),
                    lv("Phone", sale_data.get("customer_phone") or "—"),
                    lv("Status", (sale_data.get("status") or "—").upper()),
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
            rows.append([
                Paragraph(str(i), cell),
                Paragraph(str(it.get("item_name") or ""), cell),
                Paragraph(str(it.get("quantity") or 0), cell),
                Paragraph(f"{float(it.get('unit_price') or 0):.2f}", cell),
                Paragraph(f"{float(it.get('line_total') or 0):.2f}", cell),
            ])
        tbl = Table(rows, colWidths=[30, page_width - 210, 50, 65, 65])
        tbl.setStyle(_table_style([
            ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
            ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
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
                [Paragraph("<b>Subtotal</b>", cell), Paragraph(f"₹{float(sale_data.get('subtotal') or 0):.2f}", cell)],
                [Paragraph("Discount", cell), Paragraph(f"₹{float(sale_data.get('discount_amount') or 0):.2f}", cell)],
                [Paragraph("<b>Grand Total</b>", cell), Paragraph(f"<b>₹{float(sale_data.get('grand_total') or 0):.2f}</b>", cell)],
            ] + ([
                [Paragraph("Paid", cell), Paragraph(f"₹{float(sale_data.get('amount_paid') or 0):.2f}", cell)],
                [Paragraph("<b>Balance</b>", cell), Paragraph(f"<b>₹{float(sale_data.get('balance_due') or 0):.2f}</b>", cell)],
            ] if float(sale_data.get('balance_due') or 0) > 0.005 else []),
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
            elements.append(Paragraph(f"<b>Notes:</b> {sale_data['notes']}", cell))
        if is_voided:
            elements.append(_spacer(1, 8))
            void_style = _paragraph_style(
                "Void", parent=self.styles["Normal"], fontSize=14,
                alignment=1, fontName="Helvetica-Bold", textColor=colors.red,
            )
            elements.append(Paragraph("*** VOIDED ***", void_style))
            if sale_data.get("void_reason"):
                elements.append(Paragraph(f"Reason: {sale_data['void_reason']}", cell))

        doc.build(elements)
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
            return Paragraph(f"<b>{label}:</b> {value}", cell)

        col_w = page_width / 2
        meta = Table(
            [
                [lv("Settlement #", statement.get("settlement_number", "")),
                 lv("Generated", _fmt_system_dt(statement.get("generated_at", ""), fmt="%d/%m/%Y %H:%M", empty=""))],
                [lv("Business Unit", statement.get("unit_label", "")),
                 lv("Status", str(statement.get("status") or "paid").upper())],
                [lv("Period", f"{statement.get('period_from', '')} to {statement.get('period_to', '')}"),
                 lv("Bills covered", statement.get("bill_count", 0))],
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

        gross = float(statement.get("gross_amount") or 0)
        pct = float(statement.get("payout_percentage") or 0)
        payout = float(statement.get("payout_amount") or 0)
        hosp = float(statement.get("hospital_share") or 0)

        summary = Table(
            [
                [Paragraph("<b>Description</b>", cell), Paragraph("<b>Amount (₹)</b>", cell)],
                [Paragraph(f"Gross revenue generated ({statement.get('unit_label', '')})", cell),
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
                Paragraph("Patient", hdr), Paragraph("Amount (₹)", hdr),
            ]]
            for b in bills:
                rows.append([
                    Paragraph(str(b.get("bill_number") or ""), small),
                    Paragraph(str(b.get("bill_date") or ""), small),
                    Paragraph(str(b.get("patient_name") or ""), small),
                    Paragraph(f"{float(b.get('amount') or 0):,.2f}", small),
                ])
            btbl = Table(rows, colWidths=[110, 90, page_width - 300, 100], repeatRows=1)
            btbl.setStyle(_table_style([
                ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
                ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.grey),
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                ("ALIGN", (3, 1), (3, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
            ]))
            elements.append(btbl)

        if statement.get("notes"):
            elements.append(_spacer(1, 10))
            elements.append(Paragraph(f"<b>Notes:</b> {statement['notes']}", cell))

        if str(statement.get("status")) == "cancelled":
            elements.append(_spacer(1, 10))
            void_style = _paragraph_style(
                "SettleVoid", parent=self.styles["Normal"], fontSize=14,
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
            rows.append([
                Paragraph(str(idx), cell),
                Paragraph(esc(it.get("medicine_name") or it.get("medicine_id") or ""), cell),
                Paragraph(esc(it.get("batch_number") or ""), cell),
                Paragraph(f"{float(it.get('quantity') or 0):g}", cell),
                Paragraph(f"{float(rate or 0):.2f}", cell),
                Paragraph(f"{float(it.get('line_total') or 0):.2f}", cell),
            ])
        if len(rows) == 1:
            rows.append([Paragraph("—", cell), Paragraph("No line items", cell),
                         "", "", "", ""])
        it_table = Table(rows, colWidths=[28, page_width - 220, 70, 40, 50, 50])
        it_table.setStyle(_table_style([
            ("BACKGROUND", (0, 0), (-1, 0), colors.Color(0.92, 0.92, 0.92)),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ("ALIGN", (3, 1), (-1, -1), "RIGHT"),
        ]))
        elements.append(it_table)
        elements.append(_spacer(1, 8))
        total = float(doc_data.get("grand_total") or doc_data.get("amount") or 0)
        elements.append(Paragraph(f"<b>Grand Total: {total:.2f}</b>", cell))
        reason = doc_data.get("reason") or doc_data.get("notes")
        if reason:
            elements.append(_spacer(1, 4))
            elements.append(Paragraph(f"<b>Notes:</b> {esc(reason)}", cell))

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
            elements.append(Paragraph(hospital_info.get('name', 'HOSPITAL').upper(), title_style))
            if hospital_info.get('address'):
                elements.append(Paragraph(hospital_info['address'], sub_style))
            elements.append(_spacer(1, 6))
            elements.append(_hr_flowable(width="100%", thickness=1, color=colors.black))
        else:
            elements.append(_spacer(1, letterhead_gap_pt or 60))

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
        meta_bits = [doctor_name]
        if specialization:
            meta_bits.append(specialization)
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
