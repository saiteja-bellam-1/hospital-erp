"""Hospital-wide PDF print settings (letterhead, gap, per-report overrides)."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.models.permissions import HospitalSettings
from app.utils.barcode_draw import DEFAULT_LABEL_DPI, normalize_label_code_type, normalize_label_dpi
from app.utils.blank_rx_formats import (
    BLANK_RX_SECTIONS,
    MAX_BLANK_RX_FORMATS,
    default_blank_rx_formats,
    normalize_blank_rx_formats,
)
from app.utils.pdf_layout import (
    PDF_LAYOUT_CATALOG,
    PdfLayout,
    default_pdf_layout,
    normalize_pdf_layout,
)

PRINT_SETTING_CATEGORY = "print"
PRINT_INCLUDE_HEADER_KEY = "include_header_on_pdfs"
PRINT_INCLUDE_FOOTER_KEY = "include_footer_on_pdfs"
PRINT_LETTERHEAD_GAP_MM_KEY = "letterhead_gap_mm"
PRINT_FOOTER_GAP_MM_KEY = "footer_gap_mm"
PRINT_REPORT_OVERRIDES_KEY = "report_header_overrides"
PRINT_REPORT_FOOTER_OVERRIDES_KEY = "report_footer_overrides"

# Reports where staff-name / signature footers can be toggled (phase 1: reception + lab).
FOOTER_REPORT_KEYS = frozenset({"opd_bill", "lab_bill", "lab_report"})
PRINT_DETAILED_BILLING_KEY = "detailed_billing_on_pdfs"
PRINT_PRESCRIPTION_INCLUDE_VITALS_KEY = "prescription_include_vitals"
PRINT_PRESCRIPTION_VITAL_FIELDS_KEY = "prescription_vital_fields"
PRINT_PRESCRIPTION_VITALS_LAYOUT_KEY = "prescription_vitals_layout"
PRINT_PRESCRIPTION_VITALS_POSITION_KEY = "prescription_vitals_position"
PRINT_PRESCRIPTION_VITALS_COLUMN_WIDTH_KEY = "prescription_vitals_column_width_in"
# Legacy key (percent); still read for migration when inches not set.
PRINT_PRESCRIPTION_VITALS_COLUMN_WIDTH_PCT_KEY = "prescription_vitals_column_width_pct"
PRINT_LAB_LABEL_SETTINGS_KEY = "lab_label_settings"
PRINT_PHARMACY_LABEL_SETTINGS_KEY = "pharmacy_label_settings"
PRINT_PATIENT_FILE_LABEL_SETTINGS_KEY = "patient_file_label_settings"
PRINT_SHOW_PATIENT_BARCODE_KEY = "show_patient_barcode_on_pdfs"
PRINT_PDF_LAYOUT_KEY = "pdf_layout"
PRINT_BLANK_RX_FORMATS_KEY = "blank_rx_formats"
PRINT_BILL_PAPER_KEY = "bill_paper"

# Documents that can print on a receipt roll (see thermal_receipt.py).
THERMAL_REPORT_KEYS = (
    "opd_bill", "lab_bill", "inpatient_bill", "deposit_receipt", "refund_receipt", "credit_note",
    "pharmacy_sale_invoice", "pharmacy_dispense", "canteen_sale_receipt",
)

# Report types that may draw the patient MRN Code128 barcode in the demographics box.
PATIENT_BARCODE_REPORT_KEYS = frozenset({"prescription", "lab_report", "opd_bill", "lab_bill"})

DEFAULT_LETTERHEAD_GAP_MM = 35.0  # ~100 pt
DEFAULT_FOOTER_GAP_MM = 0.0

DEFAULT_LAB_LABEL_SETTINGS: dict[str, Any] = {
    "width_mm": 50.0,
    "height_mm": 30.0,
    "labels_per_row": 1,
    "labels_per_column": 1,
    "margin_top_mm": 2.0,
    "margin_left_mm": 2.0,
    "gutter_mm": 2.0,
    "sheet_mode": "thermal",
    "sheet_width_mm": 210.0,
    "sheet_height_mm": 297.0,
    "show_lab_name": True,
    "lab_name_override": None,
    "dpi": DEFAULT_LABEL_DPI,
}

DEFAULT_PHARMACY_LABEL_SETTINGS: dict[str, Any] = {
    "width_mm": 38.0,
    "height_mm": 25.0,
    "labels_per_row": 1,
    "labels_per_column": 1,
    "margin_top_mm": 2.0,
    "margin_left_mm": 2.0,
    "gutter_mm": 2.0,
    "sheet_mode": "thermal",
    "sheet_width_mm": 210.0,
    "sheet_height_mm": 297.0,
    "show_lab_name": False,
    "lab_name_override": None,
    "show_pharmacy_name": True,
    "pharmacy_name_override": None,
    "dpi": DEFAULT_LABEL_DPI,
}

DEFAULT_PATIENT_FILE_LABEL_SETTINGS: dict[str, Any] = {
    "width_mm": 70.0,
    "height_mm": 40.0,
    "labels_per_row": 1,
    "labels_per_column": 1,
    "margin_top_mm": 2.0,
    "margin_left_mm": 2.0,
    "gutter_mm": 2.0,
    "sheet_mode": "thermal",
    "sheet_width_mm": 210.0,
    "sheet_height_mm": 297.0,
    "show_lab_name": False,
    "lab_name_override": None,
    "dpi": DEFAULT_LABEL_DPI,
}

LABEL_SHEET_MODES = frozenset({"thermal", "avery"})
MIN_LABEL_WIDTH_MM = 15.0
MIN_LABEL_HEIGHT_MM = 10.0
MAX_LABEL_DIM_MM = 150.0
MAX_LABELS_PER_AXIS = 10
MIN_LETTERHEAD_GAP_MM = 0.0
MAX_LETTERHEAD_GAP_MM = 80.0
MIN_FOOTER_GAP_MM = 0.0
MAX_FOOTER_GAP_MM = 80.0
MM_TO_PT = 72.0 / 25.4
INCH_TO_PT = 72.0

# show = print vitals; blank = reserve empty column/strip; remove = medicines full width
PRESCRIPTION_VITALS_LAYOUTS = frozenset({"show", "blank", "remove"})
DEFAULT_PRESCRIPTION_VITALS_LAYOUT = "show"

# Where the vitals block sits relative to medicines when layout is show/blank.
PRESCRIPTION_VITALS_POSITIONS = frozenset({"left", "right", "top"})
DEFAULT_PRESCRIPTION_VITALS_POSITION = "left"

# Prescription PDF margins are 40pt each side on A4 (see pdf_service.generate_prescription_pdf).
_A4_WIDTH_PT = 595.27
_PRESCRIPTION_SIDE_MARGIN_PT = 40.0
PRESCRIPTION_USABLE_WIDTH_IN = (_A4_WIDTH_PT - 2 * _PRESCRIPTION_SIDE_MARGIN_PT) / INCH_TO_PT
MIN_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN = 0.5  # fixed minimum
MAX_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN = round(PRESCRIPTION_USABLE_WIDTH_IN * 0.40, 2)  # 40% of usable
DEFAULT_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN = 1.75  # ~former 25% default

OverrideValue = str  # "inherit" | "on" | "off"

# Catalog of vitals that can appear on the prescription vitals block.
# Order here is the default display order when the hospital has not customized.
PRESCRIPTION_VITAL_CATALOG: list[dict[str, str]] = [
    {"key": "height", "label": "Height", "unit": "cms"},
    {"key": "weight", "label": "Weight", "unit": "Kg"},
    {"key": "blood_pressure", "label": "Blood Pressure", "unit": ""},
    {"key": "heart_rate", "label": "Pulse", "unit": "/min"},
    {"key": "temperature", "label": "Temperature", "unit": "°F"},
    {"key": "respiratory_rate", "label": "Resp. Rate", "unit": "/min"},
    {"key": "spo2", "label": "SpO2", "unit": "%"},
    {"key": "bmi", "label": "BMI", "unit": ""},
    {"key": "pain_scale", "label": "Pain Score", "unit": ""},
]
VALID_PRESCRIPTION_VITAL_KEYS = {v["key"] for v in PRESCRIPTION_VITAL_CATALOG}
DEFAULT_PRESCRIPTION_VITAL_FIELDS: list[str] = [
    "height",
    "weight",
    "blood_pressure",
    "heart_rate",
    "temperature",
    "respiratory_rate",
    "spo2",
]

REPORT_CATALOG: list[dict[str, str]] = [
    {"key": "opd_bill", "label": "OPD Bill", "module": "outpatient"},
    {"key": "doctor_appointments", "label": "Doctor Appointments List", "module": "outpatient"},
    {"key": "prescription", "label": "Prescription", "module": "outpatient"},
    {"key": "lab_report", "label": "Lab Report", "module": "laboratory"},
    {"key": "lab_bill", "label": "Lab Bill", "module": "laboratory"},
    {"key": "inpatient_bill", "label": "Inpatient Bill", "module": "inpatient"},
    {"key": "discharge_summary", "label": "Discharge Summary", "module": "inpatient"},
    {"key": "admission_detail", "label": "Detailed Admission Summary", "module": "inpatient"},
    {"key": "deposit_receipt", "label": "Deposit Receipt", "module": "inpatient"},
    {"key": "gate_pass", "label": "Gate Pass", "module": "inpatient"},
    {"key": "certificate", "label": "Certificates & Forms (Reception)", "module": "outpatient"},
    {"key": "consent", "label": "Consent Form", "module": "inpatient"},
    {"key": "death_certificate", "label": "Death Certificate", "module": "inpatient"},
    {"key": "dama", "label": "DAMA Form", "module": "inpatient"},
    {"key": "mlc_register", "label": "MLC Register", "module": "inpatient"},
    {"key": "body_release", "label": "Body Release", "module": "inpatient"},
    {"key": "refund_receipt", "label": "Refund Receipt", "module": "billing"},
    {"key": "credit_note", "label": "Credit Note", "module": "billing"},
    {"key": "settlement_statement", "label": "Settlement Statement", "module": "billing"},
    {"key": "census", "label": "Census Report", "module": "inpatient"},
    {"key": "handover", "label": "Handover Report", "module": "inpatient"},
    {"key": "monthly_outcomes", "label": "Monthly Outcomes", "module": "inpatient"},
    {"key": "doctor_productivity", "label": "Doctor Productivity", "module": "inpatient"},
    {"key": "pharmacy_sale_invoice", "label": "Pharmacy Sale Invoice", "module": "pharmacy"},
    {"key": "canteen_sale_receipt", "label": "Canteen Sale Receipt", "module": "canteen"},
    {"key": "pharmacy_purchase", "label": "Pharmacy Purchase", "module": "pharmacy"},
    {"key": "pharmacy_dispense", "label": "Dispense Slip", "module": "pharmacy"},
    {"key": "narcotic_register", "label": "Narcotic Register", "module": "pharmacy"},
    {"key": "pharmacy_report", "label": "Pharmacy Reports", "module": "pharmacy"},
    {"key": "billing_sales_summary", "label": "Sales Summary", "module": "billing"},
    {"key": "billing_purchase_summary", "label": "Purchase Summary", "module": "billing"},
    {"key": "billing_gst_reports", "label": "GST Reports", "module": "billing"},
    {"key": "billing_gstr3b", "label": "GSTR-3B", "module": "billing"},
]

VALID_REPORT_KEYS = {r["key"] for r in REPORT_CATALOG}
VALID_OVERRIDE_VALUES = {"inherit", "on", "off"}


@dataclass(frozen=True)
class PrintOptions:
    include_header: bool
    letterhead_gap_pt: float
    include_footer: bool = True
    footer_gap_pt: float = 0.0


def _parse_bool(value: str | None, default: bool = True) -> bool:
    if value is None:
        return default
    v = str(value).strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    return default


def _get_setting_row(db: Session, key: str) -> HospitalSettings | None:
    return (
        db.query(HospitalSettings)
        .filter(
            HospitalSettings.setting_category == PRINT_SETTING_CATEGORY,
            HospitalSettings.setting_key == key,
        )
        .first()
    )


def _upsert_setting(
    db: Session,
    *,
    key: str,
    value: str,
    setting_type: str,
    description: str,
    created_by: int | None = None,
) -> None:
    existing = _get_setting_row(db, key)
    if existing:
        existing.setting_value = value
        existing.setting_type = setting_type
    else:
        db.add(
            HospitalSettings(
                setting_category=PRINT_SETTING_CATEGORY,
                setting_key=key,
                setting_value=value,
                setting_type=setting_type,
                description=description,
                created_by=created_by,
            )
        )


def mm_to_pt(mm: float) -> float:
    return float(mm) * MM_TO_PT


def pt_to_mm(pt: float) -> float:
    return float(pt) / MM_TO_PT


def clamp_letterhead_gap_mm(mm: float) -> float:
    return max(MIN_LETTERHEAD_GAP_MM, min(MAX_LETTERHEAD_GAP_MM, float(mm)))


def clamp_footer_gap_mm(mm: float) -> float:
    return max(MIN_FOOTER_GAP_MM, min(MAX_FOOTER_GAP_MM, float(mm)))


def get_hospital_detailed_billing(db: Session, hospital_id: int | None) -> bool:
    """When True, bill PDFs show net total, paid amount, and balance rows."""
    if not hospital_id:
        return True
    row = _get_setting_row(db, PRINT_DETAILED_BILLING_KEY)
    return _parse_bool(row.setting_value if row else None, default=True)


def set_hospital_detailed_billing(
    db: Session,
    *,
    detailed_billing: bool,
    created_by: int | None = None,
) -> None:
    _upsert_setting(
        db,
        key=PRINT_DETAILED_BILLING_KEY,
        value="true" if detailed_billing else "false",
        setting_type="boolean",
        description="Show net total, paid amount, and balance on bill PDFs",
        created_by=created_by,
    )


def get_show_patient_barcode_on_pdfs(db: Session, hospital_id: int | None) -> bool:
    """When True, prescription and lab report PDFs draw the patient MRN EAN-13."""
    if not hospital_id:
        return False
    row = _get_setting_row(db, PRINT_SHOW_PATIENT_BARCODE_KEY)
    return _parse_bool(row.setting_value if row else None, default=False)


def set_show_patient_barcode_on_pdfs(
    db: Session,
    *,
    show_barcode: bool,
    created_by: int | None = None,
) -> None:
    _upsert_setting(
        db,
        key=PRINT_SHOW_PATIENT_BARCODE_KEY,
        value="true" if show_barcode else "false",
        setting_type="boolean",
        description="Show patient MRN barcode (human MRN as Code128) on prescription and lab report PDFs",
        created_by=created_by,
    )


def get_prescription_include_vitals(db: Session, hospital_id: int | None) -> bool:
    """When True, prescription PDFs include printed vitals (layout == show)."""
    return get_prescription_vitals_layout(db, hospital_id) == "show"


def set_prescription_include_vitals(
    db: Session,
    *,
    include_vitals: bool,
    created_by: int | None = None,
) -> None:
    """Legacy helper — maps boolean to show/blank layout."""
    set_prescription_vitals_layout(
        db,
        layout="show" if include_vitals else "blank",
        created_by=created_by,
    )


def normalize_prescription_vitals_layout(raw: Any) -> str:
    if raw is None:
        return DEFAULT_PRESCRIPTION_VITALS_LAYOUT
    v = str(raw).strip().lower()
    if v in PRESCRIPTION_VITALS_LAYOUTS:
        return v
    if v in ("1", "true", "yes", "on"):
        return "show"
    if v in ("0", "false", "no", "off"):
        return "blank"
    return DEFAULT_PRESCRIPTION_VITALS_LAYOUT


def get_prescription_vitals_layout(db: Session, hospital_id: int | None) -> str:
    """Prescription vitals mode: show | blank | remove."""
    if not hospital_id:
        return DEFAULT_PRESCRIPTION_VITALS_LAYOUT
    row = _get_setting_row(db, PRINT_PRESCRIPTION_VITALS_LAYOUT_KEY)
    if row and row.setting_value is not None:
        return normalize_prescription_vitals_layout(row.setting_value)
    # Backward compat: older installs only stored the boolean include flag
    legacy = _get_setting_row(db, PRINT_PRESCRIPTION_INCLUDE_VITALS_KEY)
    if legacy and legacy.setting_value is not None:
        return "show" if _parse_bool(legacy.setting_value, default=True) else "blank"
    return DEFAULT_PRESCRIPTION_VITALS_LAYOUT


def set_prescription_vitals_layout(
    db: Session,
    *,
    layout: str,
    created_by: int | None = None,
) -> str:
    cleaned = normalize_prescription_vitals_layout(layout)
    _upsert_setting(
        db,
        key=PRINT_PRESCRIPTION_VITALS_LAYOUT_KEY,
        value=cleaned,
        setting_type="string",
        description="Prescription vitals column: show, blank (pre-printed), or remove",
        created_by=created_by,
    )
    # Keep legacy boolean in sync for any older readers
    _upsert_setting(
        db,
        key=PRINT_PRESCRIPTION_INCLUDE_VITALS_KEY,
        value="true" if cleaned == "show" else "false",
        setting_type="boolean",
        description="Show vitals column on prescription PDFs",
        created_by=created_by,
    )
    return cleaned


def normalize_prescription_vitals_position(raw: Any) -> str:
    if raw is None:
        return DEFAULT_PRESCRIPTION_VITALS_POSITION
    v = str(raw).strip().lower()
    if v in PRESCRIPTION_VITALS_POSITIONS:
        return v
    return DEFAULT_PRESCRIPTION_VITALS_POSITION


def get_prescription_vitals_position(db: Session, hospital_id: int | None) -> str:
    """Where vitals sit on the prescription: left | right | top."""
    if not hospital_id:
        return DEFAULT_PRESCRIPTION_VITALS_POSITION
    row = _get_setting_row(db, PRINT_PRESCRIPTION_VITALS_POSITION_KEY)
    if row and row.setting_value is not None:
        return normalize_prescription_vitals_position(row.setting_value)
    return DEFAULT_PRESCRIPTION_VITALS_POSITION


def set_prescription_vitals_position(
    db: Session,
    *,
    position: str,
    created_by: int | None = None,
) -> str:
    cleaned = normalize_prescription_vitals_position(position)
    _upsert_setting(
        db,
        key=PRINT_PRESCRIPTION_VITALS_POSITION_KEY,
        value=cleaned,
        setting_type="string",
        description="Prescription vitals placement: left, right, or top (horizontal)",
        created_by=created_by,
    )
    return cleaned


def clamp_prescription_vitals_column_width_in(inches: float) -> float:
    return max(
        MIN_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN,
        min(MAX_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN, float(inches)),
    )


def get_prescription_vitals_column_width_in(db: Session, hospital_id: int | None) -> float:
    """Side-column width in inches (left/right show/blank layouts)."""
    if not hospital_id:
        return DEFAULT_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN
    row = _get_setting_row(db, PRINT_PRESCRIPTION_VITALS_COLUMN_WIDTH_KEY)
    if row and row.setting_value is not None:
        try:
            return clamp_prescription_vitals_column_width_in(float(row.setting_value))
        except (TypeError, ValueError):
            return DEFAULT_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN
    # Migrate legacy percent setting → inches
    legacy = _get_setting_row(db, PRINT_PRESCRIPTION_VITALS_COLUMN_WIDTH_PCT_KEY)
    if legacy and legacy.setting_value is not None:
        try:
            pct = float(legacy.setting_value)
            return clamp_prescription_vitals_column_width_in(
                PRESCRIPTION_USABLE_WIDTH_IN * (pct / 100.0)
            )
        except (TypeError, ValueError):
            pass
    return DEFAULT_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN


def set_prescription_vitals_column_width_in(
    db: Session,
    *,
    width_in: float,
    created_by: int | None = None,
) -> float:
    clamped = clamp_prescription_vitals_column_width_in(width_in)
    _upsert_setting(
        db,
        key=PRINT_PRESCRIPTION_VITALS_COLUMN_WIDTH_KEY,
        value=str(clamped),
        setting_type="number",
        description="Prescription vitals side-column width in inches (left/right)",
        created_by=created_by,
    )
    return clamped


def normalize_prescription_vital_fields(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return list(DEFAULT_PRESCRIPTION_VITAL_FIELDS)
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        key = str(item).strip()
        if key not in VALID_PRESCRIPTION_VITAL_KEYS or key in seen:
            continue
        cleaned.append(key)
        seen.add(key)
    return cleaned if cleaned else list(DEFAULT_PRESCRIPTION_VITAL_FIELDS)


def get_prescription_vital_fields(db: Session, hospital_id: int | None) -> list[str]:
    """Ordered list of vital keys to show on the prescription vitals column."""
    if not hospital_id:
        return list(DEFAULT_PRESCRIPTION_VITAL_FIELDS)
    row = _get_setting_row(db, PRINT_PRESCRIPTION_VITAL_FIELDS_KEY)
    if not row or not row.setting_value:
        return list(DEFAULT_PRESCRIPTION_VITAL_FIELDS)
    try:
        raw = json.loads(row.setting_value)
    except (json.JSONDecodeError, TypeError):
        return list(DEFAULT_PRESCRIPTION_VITAL_FIELDS)
    return normalize_prescription_vital_fields(raw)


def set_prescription_vital_fields(
    db: Session,
    *,
    vital_fields: list[str],
    created_by: int | None = None,
) -> list[str]:
    cleaned = normalize_prescription_vital_fields(vital_fields)
    _upsert_setting(
        db,
        key=PRINT_PRESCRIPTION_VITAL_FIELDS_KEY,
        value=json.dumps(cleaned),
        setting_type="json",
        description="Ordered vital fields shown on prescription PDFs",
        created_by=created_by,
    )
    return cleaned


def resolve_prescription_vital_field_defs(vital_fields: list[str] | None) -> list[dict[str, str]]:
    """Map selected vital keys to catalog entries (label/unit), preserving order."""
    keys = normalize_prescription_vital_fields(vital_fields)
    by_key = {v["key"]: v for v in PRESCRIPTION_VITAL_CATALOG}
    return [by_key[k] for k in keys if k in by_key]


def get_hospital_pdf_include_header(db: Session, hospital_id: int | None) -> bool:
    """Whether PDFs for this hospital should include the letterhead block (global default)."""
    if not hospital_id:
        return True
    row = _get_setting_row(db, PRINT_INCLUDE_HEADER_KEY)
    return _parse_bool(row.setting_value if row else None, default=True)


def get_letterhead_gap_mm(db: Session, hospital_id: int | None) -> float:
    if not hospital_id:
        return DEFAULT_LETTERHEAD_GAP_MM
    row = _get_setting_row(db, PRINT_LETTERHEAD_GAP_MM_KEY)
    if not row or row.setting_value is None:
        return DEFAULT_LETTERHEAD_GAP_MM
    try:
        return clamp_letterhead_gap_mm(float(row.setting_value))
    except (TypeError, ValueError):
        return DEFAULT_LETTERHEAD_GAP_MM


def get_footer_gap_mm(db: Session, hospital_id: int | None) -> float:
    if not hospital_id:
        return DEFAULT_FOOTER_GAP_MM
    row = _get_setting_row(db, PRINT_FOOTER_GAP_MM_KEY)
    if not row or row.setting_value is None:
        return DEFAULT_FOOTER_GAP_MM
    try:
        return clamp_footer_gap_mm(float(row.setting_value))
    except (TypeError, ValueError):
        return DEFAULT_FOOTER_GAP_MM


def get_report_header_overrides(db: Session, hospital_id: int | None) -> dict[str, OverrideValue]:
    if not hospital_id:
        return {}
    row = _get_setting_row(db, PRINT_REPORT_OVERRIDES_KEY)
    if not row or not row.setting_value:
        return {}
    try:
        raw = json.loads(row.setting_value)
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, OverrideValue] = {}
    for key, val in raw.items():
        if key not in VALID_REPORT_KEYS:
            continue
        v = str(val).strip().lower()
        if v in VALID_OVERRIDE_VALUES:
            cleaned[key] = v
    return cleaned


def get_hospital_pdf_include_footer(db: Session, hospital_id: int | None) -> bool:
    """Whether PDFs should include staff-name footers (global default)."""
    if not hospital_id:
        return True
    row = _get_setting_row(db, PRINT_INCLUDE_FOOTER_KEY)
    return _parse_bool(row.setting_value if row else None, default=True)


def get_report_footer_overrides(db: Session, hospital_id: int | None) -> dict[str, OverrideValue]:
    if not hospital_id:
        return {}
    row = _get_setting_row(db, PRINT_REPORT_FOOTER_OVERRIDES_KEY)
    if not row or not row.setting_value:
        return {}
    try:
        raw = json.loads(row.setting_value)
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, OverrideValue] = {}
    for key, val in raw.items():
        if key not in FOOTER_REPORT_KEYS:
            continue
        v = str(val).strip().lower()
        if v in VALID_OVERRIDE_VALUES:
            cleaned[key] = v
    return cleaned


def resolve_include_header(
    *,
    global_default: bool,
    report_type: str | None,
    overrides: dict[str, OverrideValue],
    query_include_header: bool | None = None,
) -> bool:
    """Resolve letterhead on/off: query override → per-report → global default.

    A request-time ``include_header`` query wins so preview dialogs can toggle
    letterhead for a single print without changing hospital Print Settings.
    """
    if query_include_header is not None:
        return query_include_header
    if report_type and report_type in overrides:
        ov = overrides[report_type]
        if ov == "on":
            return True
        if ov == "off":
            return False
    return global_default


def resolve_include_footer(
    *,
    global_default: bool,
    report_type: str | None,
    overrides: dict[str, OverrideValue],
) -> bool:
    """Resolve staff-footer on/off for reception/lab reports."""
    if report_type not in FOOTER_REPORT_KEYS:
        return True
    if report_type and report_type in overrides:
        ov = overrides[report_type]
        if ov == "on":
            return True
        if ov == "off":
            return False
    return global_default


def resolve_print_options(
    db: Session,
    hospital_id: int | None,
    report_type: str | None = None,
    *,
    query_include_header: bool | None = None,
) -> PrintOptions:
    global_default = get_hospital_pdf_include_header(db, hospital_id)
    overrides = get_report_header_overrides(db, hospital_id)
    footer_default = get_hospital_pdf_include_footer(db, hospital_id)
    footer_overrides = get_report_footer_overrides(db, hospital_id)
    gap_mm = get_letterhead_gap_mm(db, hospital_id)
    footer_gap_mm = get_footer_gap_mm(db, hospital_id)
    include_header = resolve_include_header(
        global_default=global_default,
        report_type=report_type,
        overrides=overrides,
        query_include_header=query_include_header,
    )
    include_footer = resolve_include_footer(
        global_default=footer_default,
        report_type=report_type,
        overrides=footer_overrides,
    )
    return PrintOptions(
        include_header=include_header,
        letterhead_gap_pt=mm_to_pt(gap_mm),
        include_footer=include_footer,
        footer_gap_pt=mm_to_pt(footer_gap_mm),
    )


def apply_thermal_roll_layout(settings: dict[str, Any]) -> dict[str, Any]:
    """Thermal rolls only vary across the feed; never stack multiple rows on one peel line."""
    if str(settings.get("sheet_mode", "thermal")).lower() != "thermal":
        return settings
    row = max(1, int(settings.get("labels_per_row", 1)))
    col = max(1, int(settings.get("labels_per_column", 1)))
    out = dict(settings)
    # Common misconfiguration: "3" entered in labels/column meaning across the roll.
    if col > 1 and row == 1:
        out["labels_per_row"] = col
    out["labels_per_column"] = 1
    return out


def normalize_label_settings(raw: dict[str, Any] | None, defaults: dict[str, Any]) -> dict[str, Any]:
    merged = {**defaults, **(raw or {})}
    merged["width_mm"] = max(MIN_LABEL_WIDTH_MM, min(MAX_LABEL_DIM_MM, float(merged.get("width_mm", defaults["width_mm"]))))
    merged["height_mm"] = max(MIN_LABEL_HEIGHT_MM, min(MAX_LABEL_DIM_MM, float(merged.get("height_mm", defaults["height_mm"]))))
    merged["labels_per_row"] = max(1, min(MAX_LABELS_PER_AXIS, int(merged.get("labels_per_row", 1))))
    merged["labels_per_column"] = max(1, min(MAX_LABELS_PER_AXIS, int(merged.get("labels_per_column", 1))))
    merged["margin_top_mm"] = max(0.0, min(40.0, float(merged.get("margin_top_mm", 2))))
    merged["margin_left_mm"] = max(0.0, min(40.0, float(merged.get("margin_left_mm", 2))))
    merged["gutter_mm"] = max(0.0, min(20.0, float(merged.get("gutter_mm", 2))))
    mode = str(merged.get("sheet_mode", "thermal")).lower()
    merged["sheet_mode"] = mode if mode in LABEL_SHEET_MODES else "thermal"
    merged["sheet_width_mm"] = max(50.0, min(500.0, float(merged.get("sheet_width_mm", 210))))
    merged["sheet_height_mm"] = max(50.0, min(500.0, float(merged.get("sheet_height_mm", 297))))
    merged["dpi"] = normalize_label_dpi(merged.get("dpi", defaults.get("dpi", DEFAULT_LABEL_DPI)))
    merged["roll_width_mm"] = max(0.0, min(300.0, float(merged.get("roll_width_mm") or 0)))
    merged["offset_x_mm"] = max(-10.0, min(10.0, float(merged.get("offset_x_mm") or 0)))
    merged["offset_y_mm"] = max(-10.0, min(10.0, float(merged.get("offset_y_mm") or 0)))
    merged["code_type"] = normalize_label_code_type(merged.get("code_type"))
    merged["show_lab_name"] = bool(merged.get("show_lab_name", defaults.get("show_lab_name", True)))
    override = merged.get("lab_name_override")
    merged["lab_name_override"] = str(override).strip() if override else None
    if "show_pharmacy_name" in defaults:
        merged["show_pharmacy_name"] = bool(
            merged.get("show_pharmacy_name", defaults.get("show_pharmacy_name", True))
        )
        ph_override = merged.get("pharmacy_name_override")
        merged["pharmacy_name_override"] = str(ph_override).strip() if ph_override else None
    merged = apply_thermal_roll_layout(merged)
    return merged


def get_lab_label_settings(db: Session, hospital_id: int | None) -> dict[str, Any]:
    row = _get_setting_row(db, PRINT_LAB_LABEL_SETTINGS_KEY)
    if not row or not row.setting_value:
        return dict(DEFAULT_LAB_LABEL_SETTINGS)
    try:
        parsed = json.loads(row.setting_value)
    except json.JSONDecodeError:
        return dict(DEFAULT_LAB_LABEL_SETTINGS)
    return normalize_label_settings(parsed, DEFAULT_LAB_LABEL_SETTINGS)


def get_pharmacy_label_settings(db: Session, hospital_id: int | None) -> dict[str, Any]:
    row = _get_setting_row(db, PRINT_PHARMACY_LABEL_SETTINGS_KEY)
    if not row or not row.setting_value:
        return dict(DEFAULT_PHARMACY_LABEL_SETTINGS)
    try:
        parsed = json.loads(row.setting_value)
    except json.JSONDecodeError:
        return dict(DEFAULT_PHARMACY_LABEL_SETTINGS)
    return normalize_label_settings(parsed, DEFAULT_PHARMACY_LABEL_SETTINGS)


def set_lab_label_settings(
    db: Session,
    settings: dict[str, Any],
    created_by: int | None = None,
) -> dict[str, Any]:
    cleaned = normalize_label_settings(settings, DEFAULT_LAB_LABEL_SETTINGS)
    _upsert_setting(
        db,
        key=PRINT_LAB_LABEL_SETTINGS_KEY,
        value=json.dumps(cleaned),
        setting_type="json",
        description="Lab sample label layout (thermal / Avery)",
        created_by=created_by,
    )
    return cleaned


def set_pharmacy_label_settings(
    db: Session,
    settings: dict[str, Any],
    created_by: int | None = None,
) -> dict[str, Any]:
    cleaned = normalize_label_settings(settings, DEFAULT_PHARMACY_LABEL_SETTINGS)
    _upsert_setting(
        db,
        key=PRINT_PHARMACY_LABEL_SETTINGS_KEY,
        value=json.dumps(cleaned),
        setting_type="json",
        description="Pharmacy batch label layout (thermal / Avery)",
        created_by=created_by,
    )
    return cleaned


def get_patient_file_label_settings(db: Session, hospital_id: int | None) -> dict[str, Any]:
    row = _get_setting_row(db, PRINT_PATIENT_FILE_LABEL_SETTINGS_KEY)
    if not row or not row.setting_value:
        return dict(DEFAULT_PATIENT_FILE_LABEL_SETTINGS)
    try:
        parsed = json.loads(row.setting_value)
    except json.JSONDecodeError:
        return dict(DEFAULT_PATIENT_FILE_LABEL_SETTINGS)
    return normalize_label_settings(parsed, DEFAULT_PATIENT_FILE_LABEL_SETTINGS)


def set_patient_file_label_settings(
    db: Session,
    settings: dict[str, Any],
    created_by: int | None = None,
) -> dict[str, Any]:
    cleaned = normalize_label_settings(settings, DEFAULT_PATIENT_FILE_LABEL_SETTINGS)
    _upsert_setting(
        db,
        key=PRINT_PATIENT_FILE_LABEL_SETTINGS_KEY,
        value=json.dumps(cleaned),
        setting_type="json",
        description="Patient file sticker layout (thermal / Avery)",
        created_by=created_by,
    )
    return cleaned


def get_blank_rx_formats(db: Session, hospital_id: int | None) -> list[dict[str, Any]]:
    """Blank prescription formats offered at reception; the first is the default."""
    row = _get_setting_row(db, PRINT_BLANK_RX_FORMATS_KEY) if hospital_id else None
    if not row or not row.setting_value:
        return default_blank_rx_formats()
    try:
        return normalize_blank_rx_formats(json.loads(row.setting_value))
    except (TypeError, json.JSONDecodeError):
        return default_blank_rx_formats()


def set_blank_rx_formats(
    db: Session,
    formats: list[dict[str, Any]],
    created_by: int | None = None,
) -> list[dict[str, Any]]:
    cleaned = normalize_blank_rx_formats(formats)
    _upsert_setting(
        db,
        key=PRINT_BLANK_RX_FORMATS_KEY,
        value=json.dumps(cleaned),
        setting_type="json",
        description="Blank prescription formats and the sections each one prints",
        created_by=created_by,
    )
    return cleaned


def normalize_bill_paper(raw: Any) -> dict[str, Any]:
    """{"default": paper, "overrides": {report: paper}, "receipt": {...}}"""
    from app.utils.print_paper import normalize_paper
    from app.utils.thermal_receipt import normalize_receipt_options

    data = raw if isinstance(raw, dict) else {}
    overrides = data.get("overrides") if isinstance(data.get("overrides"), dict) else {}
    return {
        "default": normalize_paper(data.get("default")),
        "overrides": {
            key: paper for key in THERMAL_REPORT_KEYS
            if (paper := normalize_paper(overrides.get(key), None))
        },
        "receipt": normalize_receipt_options(data.get("receipt")),
    }


def get_bill_paper(db: Session, hospital_id: int | None) -> dict[str, Any]:
    row = _get_setting_row(db, PRINT_BILL_PAPER_KEY)
    try:
        return normalize_bill_paper(json.loads(row.setting_value) if row and row.setting_value else {})
    except (TypeError, json.JSONDecodeError):
        return normalize_bill_paper({})


def bill_paper_kwargs(settings: dict[str, Any], report_type: str) -> dict[str, Any]:
    if report_type not in THERMAL_REPORT_KEYS:
        return {}
    return {
        "paper": settings["overrides"].get(report_type, settings["default"]),
        "receipt_options": settings["receipt"],
    }


def get_print_settings_payload(db: Session, hospital_id: int | None) -> dict[str, Any]:
    footer_catalog = [r for r in REPORT_CATALOG if r["key"] in FOOTER_REPORT_KEYS]
    return {
        "include_header_on_pdfs": get_hospital_pdf_include_header(db, hospital_id),
        "include_footer_on_pdfs": get_hospital_pdf_include_footer(db, hospital_id),
        "detailed_billing_on_pdfs": get_hospital_detailed_billing(db, hospital_id),
        "prescription_include_vitals": get_prescription_include_vitals(db, hospital_id),
        "prescription_vitals_layout": get_prescription_vitals_layout(db, hospital_id),
        "prescription_vitals_position": get_prescription_vitals_position(db, hospital_id),
        "prescription_vitals_column_width_in": get_prescription_vitals_column_width_in(
            db, hospital_id
        ),
        "prescription_vitals_column_width_min_in": MIN_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN,
        "prescription_vitals_column_width_max_in": MAX_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN,
        "prescription_vital_fields": get_prescription_vital_fields(db, hospital_id),
        "prescription_vital_catalog": PRESCRIPTION_VITAL_CATALOG,
        "blank_rx_formats": get_blank_rx_formats(db, hospital_id),
        "blank_rx_sections": BLANK_RX_SECTIONS,
        "blank_rx_formats_max": MAX_BLANK_RX_FORMATS,
        "letterhead_gap_mm": get_letterhead_gap_mm(db, hospital_id),
        "footer_gap_mm": get_footer_gap_mm(db, hospital_id),
        "report_catalog": REPORT_CATALOG,
        "footer_report_catalog": footer_catalog,
        "report_header_overrides": get_report_header_overrides(db, hospital_id),
        "report_footer_overrides": get_report_footer_overrides(db, hospital_id),
        "lab_label_settings": get_lab_label_settings(db, hospital_id),
        "pharmacy_label_settings": get_pharmacy_label_settings(db, hospital_id),
        "patient_file_label_settings": get_patient_file_label_settings(db, hospital_id),
        "show_patient_barcode_on_pdfs": get_show_patient_barcode_on_pdfs(db, hospital_id),
        "pdf_layout": get_pdf_layout(db, hospital_id).to_dict(),
        "pdf_layout_catalog": PDF_LAYOUT_CATALOG,
        "bill_paper": get_bill_paper(db, hospital_id),
        "bill_paper_reports": [r for r in REPORT_CATALOG if r["key"] in THERMAL_REPORT_KEYS],
        "label_sheet_modes": sorted(LABEL_SHEET_MODES),
        "label_dim_min_mm": MIN_LABEL_HEIGHT_MM,
        "label_dim_max_mm": MAX_LABEL_DIM_MM,
        "label_max_per_axis": MAX_LABELS_PER_AXIS,
    }


def set_hospital_pdf_include_header(
    db: Session,
    *,
    include_header: bool,
    created_by: int | None = None,
) -> None:
    _upsert_setting(
        db,
        key=PRINT_INCLUDE_HEADER_KEY,
        value="true" if include_header else "false",
        setting_type="boolean",
        description="Default: show hospital letterhead on generated PDFs",
        created_by=created_by,
    )


def set_letterhead_gap_mm(
    db: Session,
    *,
    gap_mm: float,
    created_by: int | None = None,
) -> float:
    clamped = clamp_letterhead_gap_mm(gap_mm)
    _upsert_setting(
        db,
        key=PRINT_LETTERHEAD_GAP_MM_KEY,
        value=str(clamped),
        setting_type="number",
        description="Top gap (mm) when letterhead is off, for pre-printed stationery",
        created_by=created_by,
    )
    return clamped


def set_footer_gap_mm(
    db: Session,
    *,
    gap_mm: float,
    created_by: int | None = None,
) -> float:
    clamped = clamp_footer_gap_mm(gap_mm)
    _upsert_setting(
        db,
        key=PRINT_FOOTER_GAP_MM_KEY,
        value=str(clamped),
        setting_type="number",
        description="Bottom gap (mm) reserved on every PDF page for a pre-printed footer",
        created_by=created_by,
    )
    return clamped


def set_report_header_overrides(
    db: Session,
    *,
    overrides: dict[str, str],
    created_by: int | None = None,
) -> dict[str, OverrideValue]:
    cleaned: dict[str, OverrideValue] = {}
    for key, val in overrides.items():
        if key not in VALID_REPORT_KEYS:
            continue
        v = str(val).strip().lower()
        if v in VALID_OVERRIDE_VALUES:
            cleaned[key] = v
    _upsert_setting(
        db,
        key=PRINT_REPORT_OVERRIDES_KEY,
        value=json.dumps(cleaned),
        setting_type="json",
        description="Per-report letterhead overrides (inherit/on/off)",
        created_by=created_by,
    )
    return cleaned


def set_hospital_pdf_include_footer(
    db: Session,
    *,
    include_footer: bool,
    created_by: int | None = None,
) -> None:
    _upsert_setting(
        db,
        key=PRINT_INCLUDE_FOOTER_KEY,
        value="true" if include_footer else "false",
        setting_type="boolean",
        description="Default: show staff names and signatures on PDF footers",
        created_by=created_by,
    )


def set_report_footer_overrides(
    db: Session,
    *,
    overrides: dict[str, str],
    created_by: int | None = None,
) -> dict[str, OverrideValue]:
    cleaned: dict[str, OverrideValue] = {}
    for key, val in overrides.items():
        if key not in FOOTER_REPORT_KEYS:
            continue
        v = str(val).strip().lower()
        if v in VALID_OVERRIDE_VALUES:
            cleaned[key] = v
    _upsert_setting(
        db,
        key=PRINT_REPORT_FOOTER_OVERRIDES_KEY,
        value=json.dumps(cleaned),
        setting_type="json",
        description="Per-report staff-footer overrides (inherit/on/off)",
        created_by=created_by,
    )
    return cleaned


def resolve_print_options_draft(
    *,
    include_header_on_pdfs: bool,
    letterhead_gap_mm: float,
    report_header_overrides: dict[str, str],
    report_type: str,
    include_footer_on_pdfs: bool = True,
    report_footer_overrides: dict[str, str] | None = None,
    footer_gap_mm: float = 0.0,
) -> PrintOptions:
    """Resolve print options from unsaved form values (preview / draft mode)."""
    cleaned: dict[str, OverrideValue] = {}
    for key, val in (report_header_overrides or {}).items():
        if key not in VALID_REPORT_KEYS:
            continue
        v = str(val).strip().lower()
        if v in VALID_OVERRIDE_VALUES:
            cleaned[key] = v
    footer_cleaned: dict[str, OverrideValue] = {}
    for key, val in (report_footer_overrides or {}).items():
        if key not in FOOTER_REPORT_KEYS:
            continue
        v = str(val).strip().lower()
        if v in VALID_OVERRIDE_VALUES:
            footer_cleaned[key] = v
    include_header = resolve_include_header(
        global_default=include_header_on_pdfs,
        report_type=report_type,
        overrides=cleaned,
    )
    include_footer = resolve_include_footer(
        global_default=include_footer_on_pdfs,
        report_type=report_type,
        overrides=footer_cleaned,
    )
    gap_mm = clamp_letterhead_gap_mm(letterhead_gap_mm)
    footer_mm = clamp_footer_gap_mm(footer_gap_mm)
    return PrintOptions(
        include_header=include_header,
        letterhead_gap_pt=mm_to_pt(gap_mm),
        include_footer=include_footer,
        footer_gap_pt=mm_to_pt(footer_mm),
    )


def pdf_gen_kwargs(
    db: Session,
    hospital_id: int | None,
    report_type: str,
    *,
    query_include_header: bool | None = None,
) -> dict[str, float | bool | list[str]]:
    """Kwargs to pass into PDFService.generate_* methods."""
    opts = resolve_print_options(
        db, hospital_id, report_type, query_include_header=query_include_header
    )
    kw: dict[str, float | bool | list[str]] = {
        "include_header": opts.include_header,
        "letterhead_gap_pt": opts.letterhead_gap_pt,
        "footer_gap_pt": opts.footer_gap_pt,
    }
    if report_type in FOOTER_REPORT_KEYS:
        kw["include_footer"] = opts.include_footer
    if report_type == "prescription":
        layout = get_prescription_vitals_layout(db, hospital_id)
        kw["vitals_layout"] = layout
        kw["include_vitals"] = layout == "show"
        kw["vital_fields"] = get_prescription_vital_fields(db, hospital_id)
        kw["vitals_position"] = get_prescription_vitals_position(db, hospital_id)
        kw["vitals_column_width_in"] = get_prescription_vitals_column_width_in(
            db, hospital_id
        )
    if report_type in PATIENT_BARCODE_REPORT_KEYS:
        kw["show_patient_barcode"] = get_show_patient_barcode_on_pdfs(db, hospital_id)
    kw["pdf_layout"] = get_pdf_layout(db, hospital_id)
    kw.update(bill_paper_kwargs(get_bill_paper(db, hospital_id), report_type))
    return kw


def bill_pdf_gen_kwargs(
    db: Session,
    hospital_id: int | None,
    report_type: str,
    *,
    query_include_header: bool | None = None,
) -> dict[str, float | bool]:
    """Print kwargs for itemised bill PDFs (OPD, lab, inpatient)."""
    return {
        **pdf_gen_kwargs(
            db, hospital_id, report_type, query_include_header=query_include_header
        ),
        "detailed_billing": get_hospital_detailed_billing(db, hospital_id),
    }


def update_print_settings(
    db: Session,
    hospital_id: int | None,
    *,
    include_header_on_pdfs: bool | None = None,
    include_footer_on_pdfs: bool | None = None,
    detailed_billing_on_pdfs: bool | None = None,
    prescription_include_vitals: bool | None = None,
    prescription_vitals_layout: str | None = None,
    prescription_vitals_position: str | None = None,
    prescription_vitals_column_width_in: float | None = None,
    prescription_vital_fields: list[str] | None = None,
    letterhead_gap_mm: float | None = None,
    footer_gap_mm: float | None = None,
    report_header_overrides: dict[str, str] | None = None,
    report_footer_overrides: dict[str, str] | None = None,
    lab_label_settings: dict[str, Any] | None = None,
    pharmacy_label_settings: dict[str, Any] | None = None,
    patient_file_label_settings: dict[str, Any] | None = None,
    show_patient_barcode_on_pdfs: bool | None = None,
    pdf_layout: dict[str, Any] | None = None,
    blank_rx_formats: list[dict[str, Any]] | None = None,
    bill_paper: dict[str, Any] | None = None,
    created_by: int | None = None,
) -> dict[str, Any]:
    if include_header_on_pdfs is not None:
        set_hospital_pdf_include_header(
            db, include_header=include_header_on_pdfs, created_by=created_by
        )
    if include_footer_on_pdfs is not None:
        set_hospital_pdf_include_footer(
            db, include_footer=include_footer_on_pdfs, created_by=created_by
        )
    if detailed_billing_on_pdfs is not None:
        set_hospital_detailed_billing(
            db, detailed_billing=detailed_billing_on_pdfs, created_by=created_by
        )
    if show_patient_barcode_on_pdfs is not None:
        set_show_patient_barcode_on_pdfs(
            db, show_barcode=show_patient_barcode_on_pdfs, created_by=created_by
        )
    if prescription_vitals_layout is not None:
        set_prescription_vitals_layout(
            db, layout=prescription_vitals_layout, created_by=created_by
        )
    elif prescription_include_vitals is not None:
        set_prescription_include_vitals(
            db, include_vitals=prescription_include_vitals, created_by=created_by
        )
    if prescription_vitals_position is not None:
        set_prescription_vitals_position(
            db, position=prescription_vitals_position, created_by=created_by
        )
    if prescription_vitals_column_width_in is not None:
        set_prescription_vitals_column_width_in(
            db,
            width_in=prescription_vitals_column_width_in,
            created_by=created_by,
        )
    if prescription_vital_fields is not None:
        set_prescription_vital_fields(
            db, vital_fields=prescription_vital_fields, created_by=created_by
        )
    if letterhead_gap_mm is not None:
        set_letterhead_gap_mm(db, gap_mm=letterhead_gap_mm, created_by=created_by)
    if footer_gap_mm is not None:
        set_footer_gap_mm(db, gap_mm=footer_gap_mm, created_by=created_by)
    if report_header_overrides is not None:
        set_report_header_overrides(
            db, overrides=report_header_overrides, created_by=created_by
        )
    if report_footer_overrides is not None:
        set_report_footer_overrides(
            db, overrides=report_footer_overrides, created_by=created_by
        )
    if lab_label_settings is not None:
        set_lab_label_settings(db, lab_label_settings, created_by=created_by)
    if pharmacy_label_settings is not None:
        set_pharmacy_label_settings(db, pharmacy_label_settings, created_by=created_by)
    if patient_file_label_settings is not None:
        set_patient_file_label_settings(
            db, patient_file_label_settings, created_by=created_by
        )
    if pdf_layout is not None:
        set_pdf_layout(db, pdf_layout, created_by=created_by)
    if blank_rx_formats is not None:
        set_blank_rx_formats(db, blank_rx_formats, created_by=created_by)
    if bill_paper is not None:
        _upsert_setting(
            db,
            key=PRINT_BILL_PAPER_KEY,
            value=json.dumps(normalize_bill_paper(bill_paper)),
            setting_type="json",
            description="Bill paper: standard sheet or 80/58 mm receipt roll",
            created_by=created_by,
        )
    return get_print_settings_payload(db, hospital_id)


def get_pdf_layout(db: Session, hospital_id: int | None) -> PdfLayout:
    row = _get_setting_row(db, PRINT_PDF_LAYOUT_KEY)
    if row is None or not row.setting_value:
        return default_pdf_layout()
    try:
        payload = json.loads(row.setting_value)
    except (TypeError, json.JSONDecodeError):
        return default_pdf_layout()
    return normalize_pdf_layout(payload)


def set_pdf_layout(
    db: Session,
    layout: dict[str, Any],
    created_by: int | None = None,
) -> dict[str, Any]:
    cleaned = normalize_pdf_layout(layout).to_dict()
    _upsert_setting(
        db,
        key=PRINT_PDF_LAYOUT_KEY,
        value=json.dumps(cleaned),
        setting_type="json",
        description="Hospital PDF style, paper format, and section visibility",
        created_by=created_by,
    )
    db.flush()
    return cleaned
