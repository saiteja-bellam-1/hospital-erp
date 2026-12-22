from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Form, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import and_, exists, or_
from sqlalchemy import func as sqlfunc
from pydantic import BaseModel, Field
from typing import List, Optional
from datetime import datetime, date, timedelta
import uuid
import io

from config.database import get_db
from app.utils.pdf_settings import bill_pdf_gen_kwargs, pdf_gen_kwargs, get_lab_label_settings
from app.services.service_payments import ServicePaymentIn
from app.services import service_payments as _sp
from app.utils.pdf_layout import extra_patient_pdf_fields, stamp_patient_pdf_fields
from app.services.barcode_service import (
    ensure_patient_mrn_ean13,
    ensure_sample_ean13_for_order,
    barcode_lookup_codes,
)
from app.services.audit_service import log_action
from app.models.user import User
from app.models.patient import Patient
from app.models.hospital import Hospital
from app.models.permissions import HospitalSettings
from app.models.lab import (
    SampleType, LabTestCategory, LabTest, LabTestParameter,
    PatientLabOrder, LabReport, LabReportTemplate,
    LabTestPackageCategory, LabTestPackage, LabTestPackageItem,
    LabRateCard, LabPartner, LabTestRate,
)
from app.utils.dependencies import get_current_user, require_permission
from app.utils.auth import Modules
from app.utils.pdf_service import pdf_service
from app.utils.label_pdf_service import (
    LabelLayoutConfig,
    build_label_html,
    build_label_pdf,
    layout_overrides_from_params,
    merge_label_layout,
)
from fastapi.responses import HTMLResponse
from app.utils.lab_reference import (
    match_reference_range as _match_reference_range,
    filter_reference_ranges,
    format_reference_ranges_display,
    find_normal_tier,
    is_value_abnormal_for_tiers,
    is_value_abnormal_for_bounds,
    uses_tiered_abnormal_check,
    _coerce_float,
)

_LABEL_PDF_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate",
    "Pragma": "no-cache",
    "X-Label-Layout-Version": "barcode-fit-v5",
}
_LABEL_HTML_HEADERS = {
    **_LABEL_PDF_HEADERS,
    "Content-Type": "text/html; charset=utf-8",
}

router = APIRouter()

# Double-click / parallel submit window for reception book + package book.
_RAPID_BOOK_WINDOW_SECONDS = 3.0


def _new_lab_bill_group(prefix: str = "LB") -> tuple:
    """Allocate a unique lab bill group id and display number.

    The list endpoint groups by ``lab_bill_group_id`` but shows
    ``lab_bill_number`` as the Reference. Timestamp+patient alone collides
    when two bookings land in the same second, so the number always embeds
    a short UUID fragment derived from the group id.
    """
    group_id = str(uuid.uuid4())
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    short = group_id.replace("-", "")[:8].upper()
    return group_id, f"{prefix}-{stamp}-{short}"


def _reject_rapid_repeat_booking(db: Session, patient_id: int, test_ids: list) -> None:
    """Block identical bookings submitted within a few seconds (double-submit).

    Runs even when ``force=True`` so "Proceed Anyway" double-clicks cannot
    create a second paid bill for the same tests.
    """
    if not test_ids:
        return
    # created_at uses the DB server clock (UTC on SQLite); keep the cutoff in
    # the same frame so IST-vs-UTC skew cannot miss a just-inserted row.
    cutoff = datetime.now() - timedelta(seconds=_RAPID_BOOK_WINDOW_SECONDS)
    recent = (
        db.query(PatientLabOrder)
        .filter(
            PatientLabOrder.patient_id == patient_id,
            PatientLabOrder.test_id.in_(list(test_ids)),
            PatientLabOrder.status != "cancelled",
            PatientLabOrder.created_at >= cutoff,
        )
        .all()
    )
    if not recent:
        return
    recent_ids = {o.test_id for o in recent}
    if set(test_ids).issubset(recent_ids):
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Identical lab booking already submitted moments ago",
                "duplicates": [
                    {
                        "test_id": o.test_id,
                        "order_number": o.order_number,
                        "lab_bill_number": o.lab_bill_number,
                    }
                    for o in recent
                ],
            },
        )


# ============================================================
# Pydantic Models
# ============================================================

class SampleTypeCreate(BaseModel):
    name: str = Field(..., max_length=100)
    description: Optional[str] = None

class SampleTypeResponse(BaseModel):
    id: int
    name: str
    description: Optional[str]
    is_active: bool
    test_count: Optional[int] = 0
    class Config:
        from_attributes = True

class CategoryCreate(BaseModel):
    name: str = Field(..., max_length=100)
    description: Optional[str] = None

class CategoryResponse(BaseModel):
    id: int
    name: str
    description: Optional[str]
    is_active: bool
    test_count: Optional[int] = 0
    class Config:
        from_attributes = True

class ParameterCreate(BaseModel):
    parameter_name: str = Field(..., max_length=200)
    unit: Optional[str] = None
    method: Optional[str] = None
    section: Optional[str] = None
    field_type: str = Field(default="numeric", pattern="^(numeric|tiered_numeric|less_than|greater_than|positive_negative|reactive|presence_absence|cloudy_clear|colour|manual|text|select)$")
    reference_ranges: Optional[list] = None  # [{min, max, gender, age_min, age_max, description, is_normal}]
    possible_values: Optional[list] = None
    abnormal_values: Optional[list] = None
    normal_value: Optional[str] = None
    notes: Optional[str] = None
    display_order: int = 0
    # Legacy fields — kept for backward compat
    reference_min_male: Optional[float] = None
    reference_max_male: Optional[float] = None
    reference_min_female: Optional[float] = None
    reference_max_female: Optional[float] = None
    reference_min_default: Optional[float] = None
    reference_max_default: Optional[float] = None
    reference_min_child: Optional[float] = None
    reference_max_child: Optional[float] = None

class ParameterResponse(BaseModel):
    id: int
    parameter_name: str
    unit: Optional[str]
    method: Optional[str] = None
    section: Optional[str] = None
    field_type: str
    reference_ranges: Optional[list] = None
    possible_values: Optional[list]
    abnormal_values: Optional[list] = None
    normal_value: Optional[str] = None
    notes: Optional[str] = None
    display_order: int
    is_active: bool
    # Legacy
    reference_min_male: Optional[float] = None
    reference_max_male: Optional[float] = None
    reference_min_female: Optional[float] = None
    reference_max_female: Optional[float] = None
    reference_min_default: Optional[float] = None
    reference_max_default: Optional[float] = None
    reference_min_child: Optional[float] = None
    reference_max_child: Optional[float] = None
    class Config:
        from_attributes = True

class TestRateInfo(BaseModel):
    rate_card_id: int
    code: str
    name: str
    amount: float
    is_default: bool = False

class TestCreate(BaseModel):
    test_code: str = Field(..., max_length=20)
    name: str = Field(..., max_length=200)
    description: Optional[str] = None
    category_id: int
    cost: float = Field(..., ge=0)
    rate_b: Optional[float] = Field(None, ge=0)
    sample_type: Optional[str] = None  # Legacy free-text
    sample_type_id: Optional[int] = None
    method: Optional[str] = None
    preparation_instructions: Optional[str] = None
    default_fulfillment: Optional[str] = Field(None, pattern="^(in_house|send_out)$")
    default_partner_id: Optional[int] = None
    default_partner_cost: Optional[float] = Field(None, ge=0)
    parameters: Optional[List[ParameterCreate]] = None

class TestUpdate(BaseModel):
    test_code: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None
    category_id: Optional[int] = None
    cost: Optional[float] = None
    rate_b: Optional[float] = Field(None, ge=0)
    sample_type: Optional[str] = None  # Legacy free-text
    sample_type_id: Optional[int] = None
    method: Optional[str] = None
    preparation_instructions: Optional[str] = None
    is_active: Optional[bool] = None
    default_fulfillment: Optional[str] = Field(None, pattern="^(in_house|send_out)$")
    default_partner_id: Optional[int] = None
    default_partner_cost: Optional[float] = Field(None, ge=0)

class TestResponse(BaseModel):
    id: int
    test_code: str
    name: str
    description: Optional[str]
    category_id: int
    category_name: Optional[str] = None
    cost: float
    rates: List[TestRateInfo] = []
    sample_type: Optional[str]
    sample_type_id: Optional[int] = None
    sample_type_name: Optional[str] = None
    method: Optional[str]
    preparation_instructions: Optional[str]
    is_active: bool
    default_fulfillment: str = "in_house"
    default_partner_id: Optional[int] = None
    default_partner_name: Optional[str] = None
    default_partner_cost: Optional[float] = None
    parameters: List[ParameterResponse] = []
    class Config:
        from_attributes = True

class OrderCreate(BaseModel):
    patient_id: int
    test_ids: List[int] = Field(..., min_length=1)
    appointment_id: Optional[int] = None
    admission_id: Optional[int] = None
    priority: str = Field(default="normal", pattern="^(normal|urgent|stat)$")
    force: bool = False
    notes: Optional[str] = None
    rate_card_id: Optional[int] = None
    fulfillment: Optional[str] = Field(None, pattern="^(in_house|send_out)$")
    partner_id: Optional[int] = None
    partner_cost: Optional[float] = Field(None, ge=0)
    partner_reference: Optional[str] = Field(None, max_length=100)

class OrderCancelRequest(BaseModel):
    reason: Optional[str] = Field(None, max_length=500)

class OrderResponse(BaseModel):
    id: int
    order_number: str
    patient_id: int
    patient_name: Optional[str] = None
    patient_phone: Optional[str] = None
    test_id: int
    test_name: Optional[str] = None
    test_code: Optional[str] = None
    doctor_id: Optional[int]
    doctor_name: Optional[str] = None
    status: str
    priority: str
    order_date: datetime
    collection_date: Optional[datetime]
    completion_date: Optional[datetime]
    notes: Optional[str]
    consultation_id: Optional[int] = None
    appointment_id: Optional[int] = None
    admission_id: Optional[int] = None
    order_source: Optional[str] = None  # "appointment", "package", "direct", "inpatient"
    has_report: bool = False
    report_id: Optional[int] = None
    amount: float = 0.0
    payment_status: str = "pending"
    payment_method: Optional[str] = None
    payment_date: Optional[datetime] = None
    discount_amount: Optional[float] = None
    amount_paid: Optional[float] = None
    balance_due: Optional[float] = None
    lab_bill_group_id: Optional[str] = None
    lab_bill_number: Optional[str] = None
    package_id: Optional[int] = None
    package_name: Optional[str] = None
    package_booking_id: Optional[str] = None
    sample_id: Optional[str] = None
    sample_ean13: Optional[str] = None
    patient_mrn: Optional[str] = None
    patient_mrn_ean13: Optional[str] = None
    sample_type_name: Optional[str] = None
    cancelled_reason: Optional[str] = None
    cancelled_at: Optional[datetime] = None
    cancelled_by_name: Optional[str] = None
    rate_card_id: Optional[int] = None
    rate_code: Optional[str] = None
    rate_name: Optional[str] = None
    fulfillment: str = "in_house"
    partner_id: Optional[int] = None
    partner_name: Optional[str] = None
    partner_cost: Optional[float] = None
    partner_status: Optional[str] = None
    partner_reference: Optional[str] = None
    bill_to: str = "patient"
    partner_settlement_status: Optional[str] = None
    partner_invoice_ref: Optional[str] = None
    class Config:
        from_attributes = True

class ResultEntry(BaseModel):
    parameter_id: int
    value: str
    remarks: Optional[str] = None
    manual_abnormal: bool = False

class ResultSubmit(BaseModel):
    results: List[ResultEntry]
    interpretation: Optional[str] = None

class GroupedResultOrder(BaseModel):
    order_id: int
    results: List[ResultEntry]
    interpretation: Optional[str] = None

class GroupedResultSubmit(BaseModel):
    orders: List[GroupedResultOrder]

class ReportParameterResult(BaseModel):
    parameter_id: int
    parameter_name: str
    value: str
    unit: Optional[str]
    reference_min: Optional[float]
    reference_max: Optional[float]
    is_abnormal: bool = False
    field_type: str = "numeric"

class ReportResponse(BaseModel):
    id: int
    order_id: int
    order_number: str
    patient_id: int
    patient_name: str
    patient_gender: Optional[str] = None
    patient_age: Optional[float] = None
    patient_age_display: Optional[str] = None
    test_id: int
    test_name: str
    test_code: str
    method: Optional[str] = None
    doctor_name: Optional[str] = None
    technician_name: Optional[str] = None
    report_date: datetime
    interpretation: Optional[str]
    results: List[ReportParameterResult] = []

class StatsResponse(BaseModel):
    total_tests: int
    total_categories: int
    total_orders: int
    pending_orders: int
    completed_today: int
    ordered_count: int = 0
    collected_count: int = 0
    processing_count: int = 0
    urgent_count: int = 0
    orders_today: int = 0
    ipd_pending_count: int = 0
    unpaid_opd_count: int = 0
    total_sample_types: int = 0
    total_packages: int = 0
    tests_missing_parameters: int = 0

# --- Import Schemas ---

class ImportRowError(BaseModel):
    sheet: str
    row: int
    message: str

class ImportPreviewRow(BaseModel):
    row: int
    test_code: str
    name: str
    category: Optional[str] = None
    status: str  # new | update | skip | error
    message: Optional[str] = None
    parameter_count: int = 0

class ImportSummary(BaseModel):
    dry_run: bool
    total_rows: int
    created: int
    updated: int
    skipped: int
    error_count: int
    categories_created: List[str] = []
    sample_types_created: List[str] = []
    errors: List[ImportRowError] = []
    preview: List[ImportPreviewRow] = []

# --- Package Schemas ---

class PackageCategoryCreate(BaseModel):
    name: str = Field(..., max_length=100)
    description: Optional[str] = None

class PackageCategoryResponse(BaseModel):
    id: int
    name: str
    description: Optional[str]
    is_active: bool
    package_count: int = 0
    class Config:
        from_attributes = True

class PackageCreate(BaseModel):
    package_code: str = Field(..., max_length=20)
    name: str = Field(..., max_length=200)
    description: Optional[str] = None
    category_id: int
    package_price: float = Field(..., ge=0)
    test_ids: List[int] = Field(..., min_length=1)

class PackageUpdate(BaseModel):
    package_code: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None
    category_id: Optional[int] = None
    package_price: Optional[float] = None
    test_ids: Optional[List[int]] = None
    is_active: Optional[bool] = None

class PackageTestInfo(BaseModel):
    id: int
    test_code: str
    name: str
    cost: float
    sample_type: Optional[str] = None

class PackageResponse(BaseModel):
    id: int
    package_code: str
    name: str
    description: Optional[str]
    category_id: int
    category_name: Optional[str] = None
    package_price: float
    actual_price: float
    discount_percentage: float = 0.0
    is_active: bool
    tests: List[PackageTestInfo] = []
    class Config:
        from_attributes = True

class PackageBooking(BaseModel):
    patient_id: int
    priority: str = Field(default="normal", pattern="^(normal|urgent|stat)$")
    notes: Optional[str] = None
    referred_by: Optional[str] = Field(None, max_length=100)
    payment_method: str = Field(..., pattern="^(cash|card|upi|cheque|online|insurance)$")
    discount_amount: float = Field(default=0.0, ge=0)
    amount_paid: Optional[float] = Field(None, ge=0)
    payment_status: Optional[str] = Field(None, pattern="^(paid|partial|pending)$")
    payment_reference: Optional[str] = Field(None, max_length=100)
    force: bool = False

# ============================================================
# Helper
# ============================================================

def _require_lab_admin(current_user: User):
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin', 'lab_admin']):
        raise HTTPException(status_code=403, detail="Lab admin access required")

def _require_lab_access(current_user: User):
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin', 'lab_admin', 'lab_technician', 'doctor']):
        raise HTTPException(status_code=403, detail="Lab access required")


def _purge_lab_test_catalog_refs(db: Session, test_id: int) -> None:
    """Drop catalog-only references so a lab test row can be hard-deleted."""
    db.query(LabTestPackageItem).filter(LabTestPackageItem.test_id == test_id).delete(
        synchronize_session=False
    )
    db.query(LabReportTemplate).filter(LabReportTemplate.test_id == test_id).delete(
        synchronize_session=False
    )
    param_ids = [
        p.id for p in db.query(LabTestParameter.id).filter(LabTestParameter.test_id == test_id).all()
    ]
    if param_ids:
        try:
            from app.models.inpatient import CriticalLabAlert
            db.query(CriticalLabAlert).filter(
                CriticalLabAlert.parameter_id.in_(param_ids)
            ).delete(synchronize_session=False)
        except Exception:
            pass
    db.query(LabTestParameter).filter(LabTestParameter.test_id == test_id).delete(
        synchronize_session=False
    )
    db.query(LabTestRate).filter(LabTestRate.test_id == test_id).delete(
        synchronize_session=False
    )


def _delete_or_deactivate_lab_test(db: Session, test: LabTest) -> dict:
    """Hard-delete unused tests; soft-delete tests that still have order history.

    Always strips package membership so deactivated tests don't stay bookable
    via packages.
    """
    order_count = db.query(PatientLabOrder).filter(PatientLabOrder.test_id == test.id).count()
    if order_count == 0:
        _purge_lab_test_catalog_refs(db, test.id)
        db.delete(test)
        db.commit()
        return {
            "message": "Test permanently deleted",
            "deleted": True,
            "soft_deleted": False,
        }

    db.query(LabTestPackageItem).filter(LabTestPackageItem.test_id == test.id).delete(
        synchronize_session=False
    )
    test.is_active = False
    db.commit()
    return {
        "message": "Test deactivated (kept for order history)",
        "deleted": False,
        "soft_deleted": True,
        "order_count": order_count,
    }

from app.utils.patient_age import format_patient_age, patient_age_years_float, patient_age_years_int
from app.brand import display_name


def _patient_age(patient):
    """Age in fractional years for lab reference-range matching."""
    return patient_age_years_float(patient)


def _patient_age_display(patient):
    return format_patient_age(patient)

def _sync_parameter_reference_fields(param: LabTestParameter, data: ParameterCreate) -> None:
    """Persist reference_ranges and mirror the first demographic row into legacy columns."""
    param.reference_ranges = data.reference_ranges
    legacy = _legacy_from_reference_ranges(data.reference_ranges)
    for field, val in legacy.items():
        setattr(param, field, val)


_IN_CHUNK = 500  # stay under SQLITE_MAX_VARIABLE_NUMBER (999) on older SQLite builds


def _chunked(ids):
    ids = list(ids)
    for i in range(0, len(ids), _IN_CHUNK):
        yield ids[i:i + _IN_CHUNK]


def _rows_by_id(db: Session, model, ids) -> dict:
    """{id: row} for ``ids`` loaded with chunked IN queries."""
    out = {}
    for chunk in _chunked({i for i in ids if i}):
        for row in db.query(model).filter(model.id.in_(chunk)).all():
            out[row.id] = row
    return out


def _first_report_ids(db: Session, order_ids) -> dict:
    """{order_id: lowest LabReport.id} — matches per-order ``.first()``."""
    out = {}
    for chunk in _chunked(order_ids):
        for oid, rid in (
            db.query(LabReport.order_id, sqlfunc.min(LabReport.id))
            .filter(LabReport.order_id.in_(chunk))
            .group_by(LabReport.order_id)
            .all()
        ):
            out[oid] = rid
    return out


def _prefetch_test_refs(tests, db: Session) -> dict:
    """Bulk-load everything _build_test_response needs for a list of tests.

    Replaces 4-5 queries per test (category, sample type, parameters, rates,
    partner) with 5 queries total for the whole list.
    """
    from app.models.lab import LabTestRate
    test_ids = [t.id for t in tests]
    cat_ids = {t.category_id for t in tests if t.category_id}
    st_ids = {t.sample_type_id for t in tests if t.sample_type_id}
    partner_ids = {t.default_partner_id for t in tests if getattr(t, "default_partner_id", None)}
    refs = {
        "categories": _rows_by_id(db, LabTestCategory, cat_ids),
        "sample_types": _rows_by_id(db, SampleType, st_ids),
        "partners": _rows_by_id(db, LabPartner, partner_ids),
        "params": {tid: [] for tid in test_ids},
        "rates": {tid: {} for tid in test_ids},
    }
    for chunk in _chunked(test_ids):
        params = db.query(LabTestParameter).filter(
            LabTestParameter.test_id.in_(chunk),
            LabTestParameter.is_active == True,
        ).order_by(LabTestParameter.display_order, LabTestParameter.id).all()
        for p in params:
            refs["params"][p.test_id].append(p)
        for r in db.query(LabTestRate).filter(LabTestRate.test_id.in_(chunk)).all():
            refs["rates"][r.test_id][r.rate_card_id] = float(r.amount or 0)
    return refs


def _build_test_response(test: LabTest, db: Session, cards=None, refs=None) -> dict:
    from app.services.lab_rates import rates_for_test
    if refs is not None:
        category = refs["categories"].get(test.category_id)
        sample_type_obj = refs["sample_types"].get(test.sample_type_id) if test.sample_type_id else None
        params = refs["params"].get(test.id, [])
        rates = rates_for_test(db, test, cards, rate_rows=refs["rates"].get(test.id, {}))
    else:
        category = db.query(LabTestCategory).filter(LabTestCategory.id == test.category_id).first()
        sample_type_obj = db.query(SampleType).filter(SampleType.id == test.sample_type_id).first() if test.sample_type_id else None
        params = db.query(LabTestParameter).filter(
            LabTestParameter.test_id == test.id,
            LabTestParameter.is_active == True
        ).order_by(LabTestParameter.display_order).all()
        rates = rates_for_test(db, test, cards)
    rate_a = next((r for r in rates if r["code"] == "A"), None)
    partner = None
    if getattr(test, "default_partner_id", None):
        if refs is not None:
            partner = refs["partners"].get(test.default_partner_id)
        else:
            partner = db.query(LabPartner).filter(LabPartner.id == test.default_partner_id).first()
    return {
        "id": test.id,
        "test_code": test.test_code,
        "name": test.name,
        "description": test.description,
        "category_id": test.category_id,
        "category_name": category.name if category else None,
        "cost": rate_a["amount"] if rate_a else test.cost,
        "rates": rates,
        "default_fulfillment": getattr(test, "default_fulfillment", None) or "in_house",
        "default_partner_id": getattr(test, "default_partner_id", None),
        "default_partner_name": partner.name if partner else None,
        "default_partner_cost": getattr(test, "default_partner_cost", None),
        "sample_type": sample_type_obj.name if sample_type_obj else test.sample_type,
        "sample_type_id": test.sample_type_id,
        "sample_type_name": sample_type_obj.name if sample_type_obj else test.sample_type,
        "method": test.method,
        "preparation_instructions": test.preparation_instructions,
        "is_active": test.is_active,
        "parameters": [
            {
                "id": p.id,
                "parameter_name": p.parameter_name,
                "unit": p.unit,
                "method": p.method,
                "section": p.section,
                "field_type": p.field_type,
                "reference_ranges": p.reference_ranges,
                "reference_min_male": p.reference_min_male,
                "reference_max_male": p.reference_max_male,
                "reference_min_female": p.reference_min_female,
                "reference_max_female": p.reference_max_female,
                "reference_min_default": p.reference_min_default,
                "reference_max_default": p.reference_max_default,
                "reference_min_child": p.reference_min_child,
                "reference_max_child": p.reference_max_child,
                "possible_values": p.possible_values,
                "abnormal_values": p.abnormal_values,
                "normal_value": p.normal_value,
                "notes": p.notes,
                "display_order": p.display_order,
                "is_active": p.is_active,
            } for p in params
        ]
    }

def _prefetch_order_refs(orders, db: Session) -> dict:
    """Bulk-load the rows _build_order_response looks up per order.

    Turns ~8 queries per order (patient, test, sample type, doctor, report,
    cancelled-by user, rate card, partner, package) into ~8 queries for the
    whole list. Worklists render up to 200-300 orders, so this removes
    1,500+ round trips per page load.
    """
    from app.models.lab import LabTestPackage

    def _ids(attr):
        return {v for v in (getattr(o, attr, None) for o in orders) if v}

    def _load(model, ids):
        return _rows_by_id(db, model, ids)

    order_ids = [o.id for o in orders if o.id is not None]
    tests = _load(LabTest, _ids("test_id"))
    user_ids = _ids("doctor_id") | _ids("cancelled_by")
    # Match `.first()` semantics of the per-order lookup: lowest report id.
    reports = _first_report_ids(db, order_ids)
    return {
        "patients": _load(Patient, _ids("patient_id")),
        "tests": tests,
        "sample_types": _load(SampleType, {t.sample_type_id for t in tests.values() if t.sample_type_id}),
        "users": _load(User, user_ids),
        "reports": reports,
        "rate_cards": _load(LabRateCard, _ids("rate_card_id")),
        "partners": _load(LabPartner, _ids("partner_id")),
        "packages": _load(LabTestPackage, _ids("package_id")),
    }


def _build_order_responses(orders, db: Session) -> list:
    """List variant of _build_order_response with bulk-loaded lookups."""
    orders = list(orders)
    if not orders:
        return []
    refs = _prefetch_order_refs(orders, db)
    return [_build_order_response(o, db, refs) for o in orders]


def _build_order_response(order: PatientLabOrder, db: Session, refs=None) -> dict:
    if refs is not None:
        patient = refs["patients"].get(order.patient_id)
        test = refs["tests"].get(order.test_id)
        doctor = refs["users"].get(order.doctor_id) if order.doctor_id else None
        report_id = refs["reports"].get(order.id)
        cancelled_by_id = getattr(order, "cancelled_by", None)
        cancelled_by_user = refs["users"].get(cancelled_by_id) if cancelled_by_id else None
        rate_card = refs["rate_cards"].get(order.rate_card_id) if getattr(order, "rate_card_id", None) else None
        partner = refs["partners"].get(order.partner_id) if getattr(order, "partner_id", None) else None
        package = refs["packages"].get(order.package_id) if order.package_id else None
        sample_type_ref = (
            refs["sample_types"].get(test.sample_type_id)
            if test is not None and test.sample_type_id else None
        )
    else:
        patient = db.query(Patient).filter(Patient.id == order.patient_id).first()
        test = db.query(LabTest).filter(LabTest.id == order.test_id).first()
        doctor = db.query(User).filter(User.id == order.doctor_id).first() if order.doctor_id else None
        report = db.query(LabReport).filter(LabReport.order_id == order.id).first()
        report_id = report.id if report else None
        cancelled_by_id = getattr(order, "cancelled_by", None)
        cancelled_by_user = (
            db.query(User).filter(User.id == cancelled_by_id).first()
            if cancelled_by_id else None
        )
        rate_card = (
            db.query(LabRateCard).filter(LabRateCard.id == order.rate_card_id).first()
            if getattr(order, "rate_card_id", None) else None
        )
        partner = (
            db.query(LabPartner).filter(LabPartner.id == order.partner_id).first()
            if getattr(order, "partner_id", None) else None
        )
        package = order.package if order.package_id else None
        sample_type_ref = test.sample_type_ref if test is not None and test.sample_type_id else None
    return {
        "id": order.id,
        "order_number": order.order_number,
        "patient_id": order.patient_id,
        "patient_name": f"{patient.first_name} {patient.last_name}" if patient else None,
        "patient_phone": patient.primary_phone if patient else None,
        "test_id": order.test_id,
        "test_name": test.name if test else None,
        "test_code": test.test_code if test else None,
        "doctor_id": order.doctor_id,
        "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else None,
        "status": order.status,
        "priority": order.priority,
        "order_date": order.order_date,
        "collection_date": order.collection_date,
        "completion_date": order.completion_date,
        "notes": order.notes,
        "consultation_id": order.consultation_id,
        "appointment_id": order.appointment_id,
        "admission_id": getattr(order, 'admission_id', None),
        "order_source": "package" if order.package_id else ("inpatient" if getattr(order, 'admission_id', None) else ("appointment" if order.appointment_id else "direct")),
        "has_report": report_id is not None,
        "report_id": report_id,
        "amount": order.amount or (test.cost if test else 0.0),
        "payment_status": order.payment_status or "pending",
        "payment_method": order.payment_method,
        "payment_date": order.payment_date,
        "package_id": order.package_id,
        "package_name": package.name if package else None,
        "package_booking_id": order.package_booking_id,
        "sample_id": order.sample_id,
        "sample_ean13": order.sample_ean13,
        "patient_mrn": patient.mrn if patient else None,
        "patient_mrn_ean13": patient.mrn_ean13 if patient else None,
        "lab_bill_group_id": getattr(order, "lab_bill_group_id", None),
        "lab_bill_number": getattr(order, "lab_bill_number", None),
        "discount_amount": order.discount_amount or 0.0,
        "amount_paid": _sp.effective_paid(_sp.LAB_ORDER, order),
        "balance_due": _sp.balance_due(_sp.LAB_ORDER, order),
        "sample_type_name": (
            sample_type_ref.name if test and test.sample_type_id and sample_type_ref
            else (test.sample_type if test else None)
        ),
        "cancelled_reason": getattr(order, "cancelled_reason", None),
        "cancelled_at": getattr(order, "cancelled_at", None),
        "cancelled_by_name": (
            f"{cancelled_by_user.first_name} {cancelled_by_user.last_name}".strip()
            if cancelled_by_user else None
        ),
        "rate_card_id": getattr(order, "rate_card_id", None),
        "rate_code": rate_card.code if rate_card else None,
        "rate_name": rate_card.name if rate_card else None,
        "fulfillment": getattr(order, "fulfillment", None) or "in_house",
        "partner_id": getattr(order, "partner_id", None),
        "partner_name": partner.name if partner else None,
        "partner_cost": getattr(order, "partner_cost", None),
        "partner_status": getattr(order, "partner_status", None),
        "partner_reference": getattr(order, "partner_reference", None),
        "bill_to": getattr(order, "bill_to", None) or "patient",
        "partner_settlement_status": getattr(order, "partner_settlement_status", None),
        "partner_invoice_ref": getattr(order, "partner_invoice_ref", None),
    }

def _build_report_response(report: LabReport, db: Session) -> dict:
    order = db.query(PatientLabOrder).filter(PatientLabOrder.id == report.order_id).first()
    patient = db.query(Patient).filter(Patient.id == order.patient_id).first()
    test = db.query(LabTest).filter(LabTest.id == order.test_id).first()
    doctor = db.query(User).filter(User.id == order.doctor_id).first() if order.doctor_id else None
    tech = db.query(User).filter(User.id == report.technician_id).first() if report.technician_id else None

    gender = patient.gender.lower() if patient and patient.gender else None
    age = _patient_age(patient)

    # Build results with abnormal flags
    result_values = report.result_values or []
    results = []
    # One query for all parameters instead of one per result row.
    _param_ids = {rv.get("parameter_id") for rv in result_values if rv.get("parameter_id") is not None}
    params_by_id = _rows_by_id(db, LabTestParameter, _param_ids)
    for rv in result_values:
        _pid = rv.get("parameter_id")
        param = params_by_id.get(_pid)
        if param is None and _pid is not None and not isinstance(_pid, int):
            # parameter_id stored as a string in some legacy JSON — keep the
            # old per-row lookup (SQLite coerces types) for exact parity.
            param = db.query(LabTestParameter).filter(LabTestParameter.id == _pid).first()
        if not param:
            continue

        # Determine reference range — use new reference_ranges if available, else legacy columns
        ref_min = None
        ref_max = None
        matched_desc = ""
        matched_ranges = []
        reference_range_display = ""
        if param.reference_ranges:
            matched_ranges = filter_reference_ranges(param.reference_ranges, gender, age)
            if matched_ranges:
                reference_range_display = format_reference_ranges_display(
                    matched_ranges, param.unit or "", html=True
                )
            if uses_tiered_abnormal_check(param.field_type, matched_ranges):
                normal_tier = find_normal_tier(matched_ranges)
                if normal_tier:
                    ref_min = _coerce_float(normal_tier.get("min"))
                    ref_max = _coerce_float(normal_tier.get("max"))
            else:
                ref_min, ref_max, matched_desc = _match_reference_range(param.reference_ranges, gender, age)
        else:
            # Legacy fallback
            if gender == "male" and param.reference_min_male is not None:
                ref_min = param.reference_min_male
                ref_max = param.reference_max_male
            elif gender == "female" and param.reference_min_female is not None:
                ref_min = param.reference_min_female
                ref_max = param.reference_max_female
            else:
                ref_min = param.reference_min_default
                ref_max = param.reference_max_default

        # Check abnormal
        is_abnormal = False
        raw_value = rv.get("value", "")
        if param.field_type in ("numeric", "less_than", "greater_than", "tiered_numeric") and raw_value:
            try:
                clean_val = raw_value.strip().lstrip('<>').strip()
                val = float(clean_val)
                if uses_tiered_abnormal_check(param.field_type, matched_ranges):
                    is_abnormal = is_value_abnormal_for_tiers(val, matched_ranges)
                else:
                    is_abnormal = is_value_abnormal_for_bounds(
                        val, raw_value, param.field_type, ref_min, ref_max
                    )
            except (ValueError, TypeError):
                pass
        elif param.field_type in ("select", "text", "colour", "manual",
                                   "positive_negative", "reactive", "presence_absence", "cloudy_clear") and raw_value:
            # Check against abnormal_values list
            abnormal_list = param.abnormal_values or []
            if abnormal_list and raw_value.strip() in abnormal_list:
                is_abnormal = True

        # Additive: technician can force-mark any parameter as abnormal via checkbox
        if rv.get("manual_abnormal", False):
            is_abnormal = True

        results.append({
            "parameter_id": param.id,
            "parameter_name": param.parameter_name,
            "value": raw_value,
            "unit": param.unit,
            "method": param.method or "",
            "section": param.section or "",
            "reference_min": ref_min,
            "reference_max": ref_max,
            "reference_range_display": reference_range_display,
            "normal_value": param.normal_value,
            "is_abnormal": is_abnormal,
            "field_type": param.field_type,
            "remarks": rv.get("remarks", ""),
            "notes": param.notes or "",
        })

    # Determine referral label: doctor = "Prescribed By", referral/self = "Referred By"
    referral_label = "Referred By"
    referral_name = "Self"
    if getattr(order, "fulfillment", None) == "receive_in" and getattr(order, "partner_id", None):
        receive_partner = db.query(LabPartner).filter(LabPartner.id == order.partner_id).first()
        if receive_partner:
            referral_label = "Referred Lab"
            referral_name = receive_partner.name
    elif doctor:
        referral_label = "Prescribed By"
        referral_name = f"Dr. {doctor.first_name} {doctor.last_name}"
    elif patient and (patient.referred_by or "").strip():
        referral_name = patient.referred_by.strip()
    elif order.referred_by:
        referral_name = order.referred_by

    mrn_ean13 = ""
    if patient:
        try:
            mrn_ean13 = ensure_patient_mrn_ean13(db, patient) or ""
        except Exception:
            mrn_ean13 = patient.mrn_ean13 or ""

    return {
        "id": report.id,
        "order_id": order.id,
        "order_number": order.order_number,
        "patient_id": patient.id if patient else 0,
        "patient_uuid": patient.patient_id if patient else "",
        "patient_name": f"{patient.first_name} {patient.last_name}" if patient else "Unknown",
        "patient_phone": patient.primary_phone if patient else "",
        "mrn": (patient.mrn or "") if patient else "",
        "mrn_ean13": mrn_ean13,
        "patient_gender": patient.gender if patient else None,
        "patient_age": patient_age_years_int(patient),
        "patient_age_display": _patient_age_display(patient),
        "village": (patient.village or "") if patient else "",
        "district": (patient.district or "") if patient else "",
        "test_id": test.id if test else 0,
        "test_name": test.name if test else "Unknown",
        "test_code": test.test_code if test else "",
        "test_description": test.description if test else None,
        "method": test.method if test else None,
        "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else None,
        "referral_label": referral_label,
        "referral_name": referral_name,
        "technician_name": f"{tech.first_name} {tech.last_name}" if tech else None,
        "order_date": order.order_date,
        "collection_date": order.collection_date,
        "report_date": report.report_date,
        "sample_id": order.sample_id or "",
        "interpretation": report.interpretation,
        "sample_type": _sample_type_label(test) or "",
        "results": results,
        **extra_patient_pdf_fields(patient),
    }

# ============================================================
# Sample Type Endpoints
# ============================================================

@router.get("/sample-types", response_model=List[SampleTypeResponse])
async def list_sample_types(
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db)
):
    types = db.query(SampleType).filter(
        SampleType.hospital_id == current_user.hospital_id,
        SampleType.is_active == True
    ).order_by(SampleType.name).all()
    # One grouped count instead of a COUNT query per sample type.
    counts = {}
    for chunk in _chunked([st.id for st in types]):
        counts.update(
            db.query(LabTest.sample_type_id, sqlfunc.count(LabTest.id))
            .filter(LabTest.sample_type_id.in_(chunk), LabTest.is_active == True)
            .group_by(LabTest.sample_type_id)
            .all()
        )
    result = []
    for st in types:
        count = counts.get(st.id, 0)
        result.append({
            "id": st.id, "name": st.name, "description": st.description,
            "is_active": st.is_active, "test_count": count
        })
    return result

@router.post("/sample-types", response_model=SampleTypeResponse)
async def create_sample_type(
    data: SampleTypeCreate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    # Check duplicate name
    existing = db.query(SampleType).filter(
        SampleType.name == data.name,
        SampleType.hospital_id == current_user.hospital_id,
        SampleType.is_active == True
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Sample type '{data.name}' already exists")
    st = SampleType(
        name=data.name, description=data.description,
        hospital_id=current_user.hospital_id
    )
    db.add(st)
    db.commit()
    db.refresh(st)
    return {"id": st.id, "name": st.name, "description": st.description, "is_active": True, "test_count": 0}

@router.put("/sample-types/{sample_type_id}", response_model=SampleTypeResponse)
async def update_sample_type(
    sample_type_id: int, data: SampleTypeCreate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    st = db.query(SampleType).filter(
        SampleType.id == sample_type_id,
        SampleType.hospital_id == current_user.hospital_id
    ).first()
    if not st:
        raise HTTPException(status_code=404, detail="Sample type not found")
    st.name = data.name
    if data.description is not None:
        st.description = data.description
    db.commit()
    count = db.query(LabTest).filter(LabTest.sample_type_id == st.id, LabTest.is_active == True).count()
    return {"id": st.id, "name": st.name, "description": st.description, "is_active": st.is_active, "test_count": count}

@router.delete("/sample-types/{sample_type_id}")
async def delete_sample_type(
    sample_type_id: int,
    current_user: User = Depends(require_permission(Modules.LAB, "delete")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    st = db.query(SampleType).filter(
        SampleType.id == sample_type_id,
        SampleType.hospital_id == current_user.hospital_id
    ).first()
    if not st:
        raise HTTPException(status_code=404, detail="Sample type not found")
    st.is_active = False
    db.commit()
    return {"message": "Sample type deleted"}

# ============================================================
# Category Endpoints
# ============================================================

@router.get("/categories", response_model=List[CategoryResponse])
async def list_categories(
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db)
):
    cats = db.query(LabTestCategory).filter(
        LabTestCategory.hospital_id == current_user.hospital_id,
        LabTestCategory.is_active == True
    ).order_by(LabTestCategory.name).all()

    # One grouped count instead of a COUNT query per category.
    counts = {}
    for chunk in _chunked([c.id for c in cats]):
        counts.update(
            db.query(LabTest.category_id, sqlfunc.count(LabTest.id))
            .filter(LabTest.category_id.in_(chunk), LabTest.is_active == True)
            .group_by(LabTest.category_id)
            .all()
        )
    result = []
    for c in cats:
        count = counts.get(c.id, 0)
        result.append({
            "id": c.id, "name": c.name, "description": c.description,
            "is_active": c.is_active, "test_count": count
        })
    return result

@router.post("/categories", response_model=CategoryResponse)
async def create_category(
    data: CategoryCreate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    cat = LabTestCategory(
        name=data.name, description=data.description,
        hospital_id=current_user.hospital_id
    )
    db.add(cat)
    db.commit()
    db.refresh(cat)
    return {"id": cat.id, "name": cat.name, "description": cat.description, "is_active": True, "test_count": 0}

@router.put("/categories/{category_id}", response_model=CategoryResponse)
async def update_category(
    category_id: int, data: CategoryCreate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    cat = db.query(LabTestCategory).filter(
        LabTestCategory.id == category_id,
        LabTestCategory.hospital_id == current_user.hospital_id
    ).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found")
    cat.name = data.name
    if data.description is not None:
        cat.description = data.description
    db.commit()
    count = db.query(LabTest).filter(LabTest.category_id == cat.id, LabTest.is_active == True).count()
    return {"id": cat.id, "name": cat.name, "description": cat.description, "is_active": cat.is_active, "test_count": count}

@router.delete("/categories/{category_id}")
async def delete_category(
    category_id: int,
    current_user: User = Depends(require_permission(Modules.LAB, "delete")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    cat = db.query(LabTestCategory).filter(
        LabTestCategory.id == category_id,
        LabTestCategory.hospital_id == current_user.hospital_id
    ).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found")
    cat.is_active = False
    db.commit()
    return {"message": "Category deleted"}

# ============================================================
# Lab Test Endpoints
# ============================================================

@router.get("/tests", response_model=List[TestResponse])
async def list_tests(
    category_id: Optional[int] = None,
    search: Optional[str] = None,
    include_inactive: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    _assert_can_view_lab_test_catalog(current_user, db)
    from app.utils.auth import UserRoles
    user_roles = set(current_user.role_names)
    can_manage_catalog = bool(user_roles & {
        UserRoles.SUPER_ADMIN, UserRoles.HOSPITAL_ADMIN,
        UserRoles.LAB_ADMIN,
    })
    if include_inactive and not can_manage_catalog:
        include_inactive = False
    query = db.query(LabTest).filter(LabTest.hospital_id == current_user.hospital_id)
    if not include_inactive:
        query = query.filter(LabTest.is_active == True)
    if category_id:
        query = query.filter(LabTest.category_id == category_id)
    if search:
        search_term = f"%{search}%"
        query = query.filter(
            (LabTest.name.ilike(search_term)) | (LabTest.test_code.ilike(search_term))
        )
    tests = query.order_by(LabTest.name).all()
    from app.services.lab_rates import ensure_rate_cards, persist_new_rate_cards
    cards = ensure_rate_cards(db, current_user.hospital_id)
    test_refs = _prefetch_test_refs(tests, db)
    payload = [_build_test_response(t, db, cards, test_refs) for t in tests]
    persist_new_rate_cards(db)
    return payload

@router.get("/tests/{test_id}", response_model=TestResponse)
async def get_test(
    test_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    _assert_can_view_lab_test_catalog(current_user, db)
    test = db.query(LabTest).filter(
        LabTest.id == test_id,
        LabTest.hospital_id == current_user.hospital_id
    ).first()
    if not test:
        raise HTTPException(status_code=404, detail="Test not found")
    from app.services.lab_rates import ensure_rate_cards, persist_new_rate_cards
    cards = ensure_rate_cards(db, current_user.hospital_id)
    payload = _build_test_response(test, db, cards)
    persist_new_rate_cards(db)
    return payload

@router.post("/tests", response_model=TestResponse)
async def create_test(
    data: TestCreate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)

    # Check category
    cat = db.query(LabTestCategory).filter(
        LabTestCategory.id == data.category_id,
        LabTestCategory.hospital_id == current_user.hospital_id
    ).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found")

    # Active duplicate codes stay blocked; inactive ones are reactivated.
    existing = db.query(LabTest).filter(
        LabTest.test_code == data.test_code,
        LabTest.hospital_id == current_user.hospital_id
    ).first()
    if existing and existing.is_active:
        raise HTTPException(status_code=400, detail=f"Test code '{data.test_code}' already exists")

    if existing and not existing.is_active:
        existing.is_active = True
        existing.name = data.name
        existing.description = data.description
        existing.category_id = data.category_id
        existing.sample_type = data.sample_type
        existing.sample_type_id = data.sample_type_id
        existing.method = data.method
        existing.preparation_instructions = data.preparation_instructions
        if data.parameters is not None:
            db.query(LabTestParameter).filter(LabTestParameter.test_id == existing.id).delete(
                synchronize_session=False
            )
            for i, p in enumerate(data.parameters):
                param = LabTestParameter(
                    test_id=existing.id, parameter_name=p.parameter_name, unit=p.unit,
                    field_type=p.field_type,
                    reference_min_male=p.reference_min_male, reference_max_male=p.reference_max_male,
                    reference_min_female=p.reference_min_female, reference_max_female=p.reference_max_female,
                    reference_min_default=p.reference_min_default, reference_max_default=p.reference_max_default,
                    possible_values=p.possible_values, display_order=p.display_order or i
                )
                db.add(param)
        from app.services.lab_rates import apply_test_commercial
        apply_test_commercial(db, existing, data, creating=True)
        db.commit()
        db.refresh(existing)
        return _build_test_response(existing, db)

    test = LabTest(
        test_code=data.test_code, name=data.name, description=data.description,
        category_id=data.category_id, cost=data.cost,
        sample_type=data.sample_type, sample_type_id=data.sample_type_id,
        method=data.method, preparation_instructions=data.preparation_instructions,
        hospital_id=current_user.hospital_id
    )
    db.add(test)
    db.flush()

    # Add parameters if provided
    if data.parameters:
        for i, p in enumerate(data.parameters):
            param = LabTestParameter(
                test_id=test.id, parameter_name=p.parameter_name, unit=p.unit,
                field_type=p.field_type,
                reference_min_male=p.reference_min_male, reference_max_male=p.reference_max_male,
                reference_min_female=p.reference_min_female, reference_max_female=p.reference_max_female,
                reference_min_default=p.reference_min_default, reference_max_default=p.reference_max_default,
                possible_values=p.possible_values, display_order=p.display_order or i
            )
            db.add(param)

    from app.services.lab_rates import apply_test_commercial
    apply_test_commercial(db, test, data, creating=True)
    db.commit()
    db.refresh(test)
    return _build_test_response(test, db)

@router.put("/tests/{test_id}", response_model=TestResponse)
async def update_test(
    test_id: int, data: TestUpdate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    test = db.query(LabTest).filter(
        LabTest.id == test_id, LabTest.hospital_id == current_user.hospital_id
    ).first()
    if not test:
        raise HTTPException(status_code=404, detail="Test not found")

    for field in ['test_code', 'name', 'description', 'category_id', 'cost', 'sample_type', 'sample_type_id', 'method', 'preparation_instructions', 'is_active']:
        val = getattr(data, field, None)
        if val is not None:
            setattr(test, field, val)

    from app.services.lab_rates import apply_test_commercial
    apply_test_commercial(db, test, data, creating=False)
    db.commit()
    db.refresh(test)
    return _build_test_response(test, db)

@router.delete("/tests/{test_id}")
async def delete_test(
    test_id: int,
    current_user: User = Depends(require_permission(Modules.LAB, "delete")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    test = db.query(LabTest).filter(
        LabTest.id == test_id, LabTest.hospital_id == current_user.hospital_id
    ).first()
    if not test:
        raise HTTPException(status_code=404, detail="Test not found")
    return _delete_or_deactivate_lab_test(db, test)

# ============================================================
# Parameter Endpoints
# ============================================================

@router.post("/tests/{test_id}/parameters", response_model=ParameterResponse)
async def add_parameter(
    test_id: int, data: ParameterCreate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    test = db.query(LabTest).filter(
        LabTest.id == test_id, LabTest.hospital_id == current_user.hospital_id
    ).first()
    if not test:
        raise HTTPException(status_code=404, detail="Test not found")

    param = LabTestParameter(test_id=test_id, **{k: v for k, v in data.dict().items() if k != "reference_ranges"})
    _sync_parameter_reference_fields(param, data)
    db.add(param)
    db.commit()
    db.refresh(param)
    return param

# NOTE: reorder and bulk routes MUST come before {param_id} to avoid path conflict
@router.put("/tests/{test_id}/parameters/reorder")
async def reorder_parameters(
    test_id: int, order: List[int],
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    """Update display_order for parameters. Body is a list of parameter IDs in desired order."""
    _require_lab_admin(current_user)
    for idx, param_id in enumerate(order):
        param = db.query(LabTestParameter).filter(
            LabTestParameter.id == param_id, LabTestParameter.test_id == test_id
        ).first()
        if param:
            param.display_order = idx
    db.commit()
    return {"message": f"Reordered {len(order)} parameters"}

@router.put("/tests/{test_id}/parameters/bulk")
async def bulk_upsert_parameters(
    test_id: int, parameters: List[ParameterCreate],
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    """Replace all parameters for a test"""
    _require_lab_admin(current_user)
    test = db.query(LabTest).filter(
        LabTest.id == test_id, LabTest.hospital_id == current_user.hospital_id
    ).first()
    if not test:
        raise HTTPException(status_code=404, detail="Test not found")

    # Delete existing
    db.query(LabTestParameter).filter(LabTestParameter.test_id == test_id).delete()

    # Add new
    for i, p in enumerate(parameters):
        param = LabTestParameter(
            test_id=test_id, parameter_name=p.parameter_name, unit=p.unit,
            method=p.method, section=p.section,
            field_type=p.field_type,
            reference_min_male=p.reference_min_male, reference_max_male=p.reference_max_male,
            reference_min_female=p.reference_min_female, reference_max_female=p.reference_max_female,
            reference_min_default=p.reference_min_default, reference_max_default=p.reference_max_default,
            possible_values=p.possible_values, display_order=p.display_order or i
        )
        db.add(param)

    db.commit()
    return {"message": f"Updated {len(parameters)} parameters"}

@router.put("/tests/{test_id}/parameters/{param_id}", response_model=ParameterResponse)
async def update_parameter(
    test_id: int, param_id: int, data: ParameterCreate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    param = db.query(LabTestParameter).filter(
        LabTestParameter.id == param_id, LabTestParameter.test_id == test_id
    ).first()
    if not param:
        raise HTTPException(status_code=404, detail="Parameter not found")

    # Update all fields from data (including nullable fields like section, method)
    update_data = data.dict()
    for field, val in update_data.items():
        if field == "reference_ranges":
            continue
        setattr(param, field, val)
    _sync_parameter_reference_fields(param, data)

    db.commit()
    db.refresh(param)
    return param

@router.delete("/tests/{test_id}/parameters/{param_id}")
async def delete_parameter(
    test_id: int, param_id: int,
    current_user: User = Depends(require_permission(Modules.LAB, "delete")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    param = db.query(LabTestParameter).filter(
        LabTestParameter.id == param_id, LabTestParameter.test_id == test_id
    ).first()
    if not param:
        raise HTTPException(status_code=404, detail="Parameter not found")
    db.delete(param)
    db.commit()
    return {"message": "Parameter deleted"}


def _check_duplicate_orders(db, patient_id: int, test_ids: list) -> list:
    """Check if any tests were already ordered today for this patient (paid or pending)."""
    from sqlalchemy import func as sql_func
    today = date.today()
    duplicates = []
    for test_id in test_ids:
        existing = db.query(PatientLabOrder).filter(
            PatientLabOrder.patient_id == patient_id,
            PatientLabOrder.test_id == test_id,
            PatientLabOrder.status != "cancelled",
            sql_func.date(PatientLabOrder.order_date) == today,
        ).first()
        if existing:
            test = db.query(LabTest).filter(LabTest.id == test_id).first()
            duplicates.append({
                "test_id": test_id,
                "test_name": test.name if test else "Unknown",
                "order_number": existing.order_number,
                "order_time": existing.order_date.strftime('%I:%M %p') if existing.order_date else "",
                "status": existing.status,
                "payment_status": existing.payment_status,
            })
    return duplicates


def _get_lab_hospital_info(db, hospital):
    """Build hospital_info dict using lab config as primary, hospital as fallback.
    Includes hospital_subname for showing hospital name below lab name in PDFs."""
    lab_settings = db.query(HospitalSettings).filter(
        HospitalSettings.setting_category == "lab_config"
    ).all()
    lab_config = {s.setting_key: s.setting_value for s in lab_settings}

    lab_name = lab_config.get('provider_name', '')
    hosp_name = hospital.name if hospital else 'Hospital'
    # If lab has its own name different from hospital, include hospital as subname
    hospital_subname = hosp_name if lab_name and lab_name.strip().upper() != hosp_name.strip().upper() else ''

    return {
        "name": lab_name or hosp_name,
        "hospital_subname": hospital_subname,
        "address": lab_config.get('provider_address') or (hospital.address if hospital else ''),
        "phone": lab_config.get('provider_phone') or (hospital.phone if hospital else ''),
        "email": lab_config.get('provider_email') or (hospital.email if hospital else ''),
        "logo_url": lab_config.get('provider_logo') or (hospital.logo_url if hospital else ''),
    }


# ============================================================
# Lab Order Endpoints
# ============================================================

@router.post("/orders/check-duplicates")
async def check_duplicate_orders(
    data: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Check if any of the given tests were already booked today for this patient.
    Accessible by any authenticated user (no module gate). Uses the same helper as backend enforcement."""
    patient_id = data.get("patient_id")
    test_ids = data.get("test_ids", [])

    if not patient_id or not test_ids:
        return {"duplicates": []}

    duplicates = _check_duplicate_orders(db, patient_id, test_ids)
    return {"duplicates": duplicates}


_RECEPTION_LAB_BOOK_ROLES = frozenset({"receptionist", "frontdesk", "hospital_admin", "super_admin"})
_PIPELINE_STATUSES = ("ordered", "collected", "processing")
_URGENT_PRIORITIES = ("urgent", "stat")


def _lab_tech_payment_gate_applies(current_user: User) -> bool:
    """Lab technicians only see paid OPD orders (IPD bypasses the payment gate)."""
    return current_user.has_role("lab_technician")


def _apply_lab_tech_payment_gate(query):
    return query.filter(
        or_(
            # Any money collected (full or part) releases the order to the lab.
            PatientLabOrder.payment_status.in_(("paid", "partial")),
            PatientLabOrder.admission_id.isnot(None),
            # Samples sent in by a partner lab are billed to that lab, not the patient.
            PatientLabOrder.bill_to == "partner",
        )
    )


def _patient_billable(query):
    """Orders the patient (or their admission) pays. Excludes partner receivables."""
    return query.filter(
        or_(
            PatientLabOrder.bill_to.is_(None),
            PatientLabOrder.bill_to == "patient",
        )
    )


def _pricing_for(db: Session, hospital_id: int, test: LabTest, data) -> dict:
    from app.services.lab_rates import resolve_order_pricing
    return resolve_order_pricing(
        db,
        hospital_id,
        test,
        rate_card_id=getattr(data, "rate_card_id", None),
        fulfillment=getattr(data, "fulfillment", None),
        partner_id=getattr(data, "partner_id", None),
        partner_cost=getattr(data, "partner_cost", None),
        partner_reference=getattr(data, "partner_reference", None),
    )

def _lab_pay_fields(db: Session, orders) -> dict:
    """Paid / balance / status for a set of orders printed on one bill."""
    from app.services import service_payments as sp
    paid = round(sum(sp.effective_paid(sp.LAB_ORDER, o) for o in orders), 2)
    due = round(sum(sp.balance_due(sp.LAB_ORDER, o) for o in orders), 2)
    net = round(sum(sp.total_for(sp.LAB_ORDER, o) for o in orders), 2)
    states = {sp.payment_state(sp.LAB_ORDER, o) for o in orders}
    if states <= {"cancelled", "refunded"} and states:
        state = "cancelled"
    elif due <= sp.EPS:
        state = "paid"
    elif paid > sp.EPS:
        state = "partial"
    else:
        state = "pending"
    return {
        "amount_paid": min(paid, net) if net > 0 else paid,
        "balance_due": due,
        "net_total": net,
        "payment_status": state,
        "bill_discount": round(sum((o.discount_amount or 0) for o in orders), 2),
    }


_LAB_READ_PERMISSIONS = frozenset({
    "view_appointments", "view_patients", "view_schedules", "read",
    "view_reports", "view_records", "view_history", "view_prescriptions",
    "view_occupancy", "view_financial_reports", "view_system_reports",
    "view_vitals", "view_mar",
})


def _assert_reception_lab_book_role(current_user: User) -> None:
    if not _RECEPTION_LAB_BOOK_ROLES & set(current_user.role_names):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only reception or admin can book lab tests",
        )


def _can_view_lab_test_catalog(current_user: User, db: Session) -> bool:
    """May list active lab tests for booking/ordering (not full lab admin access)."""
    from app.utils.auth import UserRoles
    from app.models.permissions import RoleModulePermission

    user_roles = set(current_user.role_names)
    if user_roles & {
        UserRoles.SUPER_ADMIN, UserRoles.HOSPITAL_ADMIN,
        UserRoles.LAB_ADMIN,
    }:
        return True
    if user_roles & _RECEPTION_LAB_BOOK_ROLES:
        return True

    role_ids = [r.id for r in (current_user.roles or [])]
    if current_user.role_id and current_user.role_id not in role_ids:
        role_ids.append(current_user.role_id)

    for rid in role_ids:
        rp = db.query(RoleModulePermission).filter(
            RoleModulePermission.role_id == rid,
            RoleModulePermission.module_name == Modules.LAB,
        ).first()
        if rp and rp.permissions and any(p in _LAB_READ_PERMISSIONS for p in rp.permissions):
            return True

    return False


def _assert_can_view_lab_test_catalog(current_user: User, db: Session) -> None:
    if not _can_view_lab_test_catalog(current_user, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions to view lab tests",
        )


def _can_create_lab_order(current_user: User, db: Session, admission_id: Optional[int]) -> None:
    """Permission gate for creating a lab order.

    Allowed when EITHER:
      • the user has the legacy `LAB:write` action permission (doctors, lab admins,
        lab techs, super_admin/hospital_admin), OR
      • the order is for an inpatient admission AND the user has the granular
        `inpatient:order_labs` permission (lets nurses order labs from the
        bedside without giving them full lab-module write access).
    Raises 403 if neither path passes.
    """
    from fastapi import HTTPException, status as _status
    from app.utils.auth import UserRoles
    from app.models.permissions import RoleModulePermission

    user_roles = set(current_user.role_names)
    if {UserRoles.SUPER_ADMIN, UserRoles.HOSPITAL_ADMIN} & user_roles:
        return
    # Lab roles always allowed
    if {UserRoles.LAB_ADMIN, UserRoles.LAB_TECHNICIAN} & user_roles:
        return

    role_ids = [r.id for r in (current_user.roles or [])]
    if current_user.role_id and current_user.role_id not in role_ids:
        role_ids.append(current_user.role_id)

    # Path 1 — legacy LAB:write
    write_perms = {
        "schedule_appointments", "register_patients", "manage_queues", "write",
        "update_appointments", "create_reports", "edit_records", "create_prescriptions",
        "process_payments", "generate_invoices", "dispense_medications",
        "admit_patients", "discharge_patients", "manage_tests", "set_rates",
        "manage_inventory", "manage_templates", "manage_equipment", "generate_reports",
    }
    for rid in role_ids:
        rp = db.query(RoleModulePermission).filter(
            RoleModulePermission.role_id == rid,
            RoleModulePermission.module_name == Modules.LAB,
        ).first()
        if rp and rp.permissions and any(p in write_perms for p in rp.permissions):
            return

    # Path 2 — inpatient.order_labs (only for admission-scoped orders)
    if admission_id is not None:
        for rid in role_ids:
            rp = db.query(RoleModulePermission).filter(
                RoleModulePermission.role_id == rid,
                RoleModulePermission.module_name == Modules.INPATIENT,
            ).first()
            if rp and rp.permissions and "order_labs" in rp.permissions:
                return

    raise HTTPException(
        status_code=_status.HTTP_403_FORBIDDEN,
        detail="Permission required: lab.write or inpatient.order_labs (for admission orders)",
    )


@router.post("/orders", response_model=List[OrderResponse])
async def create_orders(
    data: OrderCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Create lab orders for a patient (outpatient or inpatient)."""
    _can_create_lab_order(current_user, db, data.admission_id)
    patient = db.query(Patient).filter(
        Patient.id == data.patient_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")

    # Duplicate check
    if not data.force:
        duplicates = _check_duplicate_orders(db, data.patient_id, data.test_ids)
        if duplicates:
            raise HTTPException(status_code=409, detail={"message": "Duplicate orders found", "duplicates": duplicates})

    from app.services.patient_referral import apply_patient_referral
    referral_name = apply_patient_referral(patient, None)

    orders = []
    for test_id in data.test_ids:
        test = db.query(LabTest).filter(
            LabTest.id == test_id,
            LabTest.hospital_id == current_user.hospital_id,
            LabTest.is_active == True
        ).first()
        if not test:
            raise HTTPException(status_code=404, detail=f"Test ID {test_id} not found")

        pricing = _pricing_for(db, current_user.hospital_id, test, data)
        order = PatientLabOrder(
            order_number=f"LAB-{str(uuid.uuid4())[:8].upper()}",
            patient_id=data.patient_id,
            test_id=test_id,
            doctor_id=current_user.id,
            referred_by=referral_name,
            appointment_id=data.appointment_id,
            admission_id=data.admission_id,
            priority=data.priority,
            notes=data.notes,
            status="ordered",
            payment_status="pending",
            **pricing,
        )
        db.add(order)
        orders.append(order)

    db.commit()

    # Audit log
    try:
        from app.services.audit_service import log_action
        test_names = ", ".join(o.test.name for o in orders if o.test)
        patient_name = f"{patient.first_name} {patient.last_name}"
        log_action(db, current_user, "order_lab_tests", "lab", "LabOrder", orders[0].id if orders else None,
            f"Ordered {len(orders)} lab test(s) for {patient_name}: {test_names}",
            details={"patient": patient_name, "tests": test_names, "count": len(orders)})
    except Exception:
        pass

    return _build_order_responses(orders, db)

class ReceptionLabBooking(BaseModel):
    patient_id: int
    test_ids: List[int] = Field(..., min_length=1)
    payment_method: str = Field(..., pattern="^(cash|card|upi|cheque|online|insurance)$")
    # Amount received now. Omitted -> payment_status decides (default: full).
    amount_paid: Optional[float] = Field(None, ge=0)
    payment_status: Optional[str] = Field(None, pattern="^(paid|partial|pending)$")
    payment_reference: Optional[str] = Field(None, max_length=100)
    doctor_id: Optional[int] = None
    referred_by: Optional[str] = None
    discount_amount: float = Field(default=0.0, ge=0)
    force: bool = False
    notes: Optional[str] = None
    rate_card_id: Optional[int] = None
    fulfillment: Optional[str] = Field(None, pattern="^(in_house|send_out)$")
    partner_id: Optional[int] = None
    partner_cost: Optional[float] = Field(None, ge=0)
    partner_reference: Optional[str] = Field(None, max_length=100)


@router.post("/orders/reception-book")
async def reception_book_lab_tests(
    data: ReceptionLabBooking,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Reception books individual lab tests directly for a patient with payment."""
    _assert_reception_lab_book_role(current_user)

    patient = db.query(Patient).filter(
        Patient.id == data.patient_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")

    from app.services.patient_referral import apply_patient_referral
    referral_name = apply_patient_referral(patient, data.referred_by)

    booking_doctor = None
    if data.doctor_id is not None:
        booking_doctor = db.query(User).join(User.role).filter(
            User.id == data.doctor_id,
            User.role.has(name="doctor"),
            User.hospital_id == current_user.hospital_id,
            User.is_active == True,
        ).first()
        if not booking_doctor:
            raise HTTPException(status_code=400, detail="Invalid or inactive doctor")

    # Duplicate check
    if not data.force:
        duplicates = _check_duplicate_orders(db, data.patient_id, data.test_ids)
        if duplicates:
            raise HTTPException(status_code=409, detail={"message": "Duplicate orders found", "duplicates": duplicates})

    # Always block true double-submits (same tests within a few seconds),
    # even when the operator chose "Proceed Anyway" for same-day duplicates.
    _reject_rapid_repeat_booking(db, data.patient_id, data.test_ids)

    now = datetime.now()
    orders = []
    total = 0.0
    bill_group_id, bill_number = _new_lab_bill_group("LB")

    for test_id in data.test_ids:
        test = db.query(LabTest).filter(
            LabTest.id == test_id,
            LabTest.hospital_id == current_user.hospital_id,
            LabTest.is_active == True
        ).first()
        if not test:
            raise HTTPException(status_code=404, detail=f"Test ID {test_id} not found")

        pricing = _pricing_for(db, current_user.hospital_id, test, data)
        order = PatientLabOrder(
            order_number=f"LAB-{str(uuid.uuid4())[:8].upper()}",
            patient_id=data.patient_id,
            test_id=test_id,
            doctor_id=booking_doctor.id if booking_doctor else None,
            referred_by=referral_name,
            priority="normal",
            notes=data.notes,
            status="ordered",
            order_date=now,
            payment_status="pending",
            payment_method=data.payment_method,
            lab_bill_group_id=bill_group_id,
            lab_bill_number=bill_number,
            **pricing,
        )
        db.add(order)
        orders.append(order)
        total += pricing["amount"]

    db.flush()
    from app.services import service_payments as sp
    sp.spread_discount(orders, data.discount_amount)
    net_total = round(total - data.discount_amount, 2)
    initial = sp.resolve_initial_amount(net_total, data.amount_paid, data.payment_status)
    sp.set_group_initial_payment(
        db, sp.LAB_ORDER, orders, initial,
        method=data.payment_method, received_by_id=current_user.id,
        hospital_id=current_user.hospital_id, when=now,
        reference=data.payment_reference,
    )
    db.commit()

    # Audit log
    try:
        from app.services.audit_service import log_action
        test_names = ", ".join(o.test.name for o in orders if o.test)
        patient_name = f"{patient.first_name} {patient.last_name}"
        log_action(db, current_user, "reception_book_lab", "lab", "LabOrder", orders[0].id if orders else None,
            f"Reception booked {len(orders)} lab test(s) for {patient_name}: {test_names}, Total: ₹{total}",
            details={"patient": patient_name, "tests": test_names, "total": total, "method": data.payment_method})
    except Exception:
        pass

    # Generate bill PDF
    from app.utils.pdf_service import pdf_service
    from app.models.hospital import Hospital

    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    hospital_info = _get_lab_hospital_info(db, hospital)

    age = _patient_age(patient)

    bill_data = {
        "bill_number": bill_number,
        "bill_date": now.isoformat(),
        "patient_name": f"{patient.first_name} {patient.last_name}",
        "patient_age": patient_age_years_int(patient),
        "patient_age_display": _patient_age_display(patient),
        "patient_gender": patient.gender,
        "patient_phone": patient.primary_phone or "",
        "mrn": patient.mrn or "",
        "patient_id": patient.patient_id,
        "village": patient.village or "",
        "district": patient.district or "",
        "reg_no": patient.patient_id,
        "doctor_name": (
            f"Dr. {booking_doctor.first_name} {booking_doctor.last_name}"
            if booking_doctor else ""
        ),
        "referred_by": referral_name or "",
        "payment_method": data.payment_method.capitalize(),
        "items": [{"item_name": o.test.name, "item_code": o.test.test_code, "total_price": o.amount} for o in orders if o.test],
        "subtotal": total,
        "discount_amount": data.discount_amount,
        "prepared_by": f"{current_user.first_name} {current_user.last_name}",
    }
    _pay = _lab_pay_fields(db, orders)
    bill_data.update(amount_paid=_pay["amount_paid"], balance_due=_pay["balance_due"],
                     payment_status=_pay["payment_status"])

    from fastapi.responses import StreamingResponse
    order_ids = ",".join(str(o.id) for o in orders)
    stamp_patient_pdf_fields(bill_data, patient)
    pdf_buffer = pdf_service.generate_bill_pdf(bill_data, hospital_info, **bill_pdf_gen_kwargs(db, current_user.hospital_id, 'lab_bill'))
    filename = f"lab_bill_{bill_data['bill_number']}.pdf"
    return StreamingResponse(pdf_buffer, media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename={filename}",
            "X-Order-Ids": order_ids,
            "Access-Control-Expose-Headers": "X-Order-Ids",
        })


@router.get("/orders", response_model=List[OrderResponse])
async def list_orders(
    status: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    patient_id: Optional[int] = None,
    appointment_id: Optional[int] = None,
    search: Optional[str] = None,
    reception_view: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    from sqlalchemy import or_

    query = db.query(PatientLabOrder).join(Patient).filter(
        Patient.hospital_id == current_user.hospital_id
    )

    if status:
        query = query.filter(PatientLabOrder.status == status)
    if patient_id:
        query = query.filter(PatientLabOrder.patient_id == patient_id)
    if appointment_id:
        query = query.filter(PatientLabOrder.appointment_id == appointment_id)
    if date_from:
        query = query.filter(PatientLabOrder.order_date >= date_from)
    if date_to:
        query = query.filter(PatientLabOrder.order_date <= date_to + " 23:59:59")

    search_term = (search or "").strip()
    if search_term:
        like = f"%{search_term}%"
        query = query.outerjoin(LabTest, LabTest.id == PatientLabOrder.test_id)
        clauses = [
            Patient.first_name.ilike(like),
            Patient.last_name.ilike(like),
            Patient.primary_phone.ilike(like),
            Patient.patient_id.ilike(like),
            Patient.mrn.ilike(like),
            Patient.mrn_ean13.ilike(like),
            PatientLabOrder.order_number.ilike(like),
            PatientLabOrder.sample_id.ilike(like),
            PatientLabOrder.sample_ean13.ilike(like),
            LabTest.name.ilike(like),
            LabTest.test_code.ilike(like),
        ]
        for code in barcode_lookup_codes(search_term):
            clauses.append(Patient.mrn_ean13 == code)
            clauses.append(PatientLabOrder.sample_ean13 == code)
        query = query.filter(or_(*clauses))

    # For doctors, only show their orders
    if current_user.has_role('doctor'):
        query = query.filter(PatientLabOrder.doctor_id == current_user.id)

    # Lab technicians only see paid orders on the lab workflow (payment gate).
    # IPD orders bypass this gate — they're billed on the admission account
    # and stay 'pending' until the IPD bill is settled.
    # Reception pages pass reception_view=true so dual-role users still see
    # unpaid OPD orders when collecting payment at the front desk.
    skip_payment_gate = (
        reception_view
        and bool(_RECEPTION_LAB_BOOK_ROLES & set(current_user.role_names))
    )
    if _lab_tech_payment_gate_applies(current_user) and not skip_payment_gate:
        query = _apply_lab_tech_payment_gate(query)
    if reception_view:
        query = _patient_billable(query)

    orders = query.order_by(PatientLabOrder.order_date.desc()).limit(200).all()
    return _build_order_responses(orders, db)

@router.get("/orders/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: int,
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db)
):
    order = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.id == order_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return _build_order_response(order, db)

def _generate_sample_id(db: Session) -> str:
    """Generate next sample ID in format S-YYMMDD-NNNN."""
    today_prefix = f"S-{datetime.now().strftime('%y%m%d')}-"
    last = db.query(PatientLabOrder).filter(
        PatientLabOrder.sample_id.like(f"{today_prefix}%")
    ).order_by(PatientLabOrder.sample_id.desc()).first()
    if last and last.sample_id:
        try:
            seq = int(last.sample_id.split('-')[-1]) + 1
        except ValueError:
            seq = 1
    else:
        seq = 1
    return f"{today_prefix}{seq:04d}"

@router.put("/orders/{order_id}/status")
async def update_order_status(
    order_id: int,
    status: str,
    force_new_sample: bool = False,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    if status not in ['ordered', 'collected', 'processing', 'completed', 'cancelled']:
        raise HTTPException(status_code=400, detail="Invalid status")

    order = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.id == order_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    order.status = status
    sample_id = None
    grouped_orders = []
    if status == "collected":
        order.collection_date = datetime.now()
        if not order.sample_id:
            test = db.query(LabTest).filter(LabTest.id == order.test_id).first()
            sample_type_id = test.sample_type_id if test else None
            sample_type_text = test.sample_type if test else None

            # Determine if we can group: need either sample_type_id or legacy sample_type text
            can_group = (sample_type_id or sample_type_text) and not force_new_sample

            if can_group:
                # Find other "ordered" orders for same patient + same sample type
                sibling_query = db.query(PatientLabOrder).join(LabTest).filter(
                    PatientLabOrder.patient_id == order.patient_id,
                    PatientLabOrder.id != order.id,
                    PatientLabOrder.status == "ordered",
                    PatientLabOrder.sample_id.is_(None),
                )
                # Match by sample_type_id (preferred) or legacy text fallback
                if sample_type_id:
                    sibling_query = sibling_query.filter(LabTest.sample_type_id == sample_type_id)
                else:
                    sibling_query = sibling_query.filter(LabTest.sample_type == sample_type_text)
                sibling_orders = sibling_query.all()

                new_sample_id = _generate_sample_id(db)
                order.sample_id = new_sample_id
                sample_ean = ensure_sample_ean13_for_order(db, order, current_user.hospital_id)
                ensure_patient_mrn_ean13(db, order.patient)

                for sibling in sibling_orders:
                    sibling.status = "collected"
                    sibling.collection_date = datetime.now()
                    sibling.sample_id = new_sample_id
                    sibling.sample_ean13 = sample_ean
                    grouped_orders.append({
                        "id": sibling.id,
                        "order_number": sibling.order_number,
                        "test_name": sibling.test.name if sibling.test else "",
                    })
            else:
                order.sample_id = _generate_sample_id(db)
                ensure_sample_ean13_for_order(db, order, current_user.hospital_id)
                ensure_patient_mrn_ean13(db, order.patient)
        else:
            ensure_patient_mrn_ean13(db, order.patient)
        sample_id = order.sample_id
    elif status == "completed":
        order.completion_date = datetime.now()

    db.commit()
    sample_ean13 = order.sample_ean13
    mrn_ean13 = order.patient.mrn_ean13 if order.patient else None
    return {
        "message": f"Order status updated to {status}",
        "sample_id": sample_id,
        "sample_ean13": sample_ean13,
        "mrn_ean13": mrn_ean13,
        "order_number": order.order_number,
        "patient_name": f"{order.patient.first_name} {order.patient.last_name}" if order.patient else "",
        "patient_mrn": order.patient.mrn if order.patient else "",
        "test_name": order.test.name if order.test else "",
        "grouped_orders": grouped_orders,
    }


def _lab_label_dict(order: PatientLabOrder) -> dict:
    patient = order.patient
    return {
        "order_id": order.id,
        "patient_name": f"{patient.first_name} {patient.last_name}" if patient else "",
        "mrn": patient.mrn if patient else "",
        "sample_id": order.sample_id or "",
        "sample_ean13": order.sample_ean13 or "",
        "mrn_ean13": patient.mrn_ean13 if patient else "",
    }


def _lab_labels_for_order(db: Session, order: PatientLabOrder, hospital_id: int) -> list[dict]:
    if not order.sample_id:
        raise HTTPException(status_code=400, detail="Sample not collected — label unavailable")
    if not order.sample_ean13:
        ensure_sample_ean13_for_order(db, order, hospital_id)
    if order.patient and not order.patient.mrn_ean13:
        ensure_patient_mrn_ean13(db, order.patient)
    db.flush()
    # One label per unique sample_id for this patient collection.
    siblings = db.query(PatientLabOrder).filter(
        PatientLabOrder.sample_id == order.sample_id,
        PatientLabOrder.patient_id == order.patient_id,
    ).all()
    if not siblings:
        siblings = [order]
    return [_lab_label_dict(siblings[0])]


@router.get("/orders/{order_id}/sample-label.pdf")
async def download_sample_label_pdf(
    order_id: int,
    reprint: bool = False,
    width_mm: Optional[float] = None,
    height_mm: Optional[float] = None,
    labels_per_row: Optional[int] = None,
    labels_per_column: Optional[int] = None,
    margin_top_mm: Optional[float] = None,
    margin_left_mm: Optional[float] = None,
    gutter_mm: Optional[float] = None,
    sheet_mode: Optional[str] = None,
    sheet_width_mm: Optional[float] = None,
    sheet_height_mm: Optional[float] = None,
    dpi: Optional[int] = None,
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db),
):
    order = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.id == order_id,
        Patient.hospital_id == current_user.hospital_id,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    labels = _lab_labels_for_order(db, order, current_user.hospital_id)
    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    layout = merge_label_layout(
        get_lab_label_settings(db, current_user.hospital_id),
        layout_overrides_from_params(
            width_mm=width_mm,
            height_mm=height_mm,
            labels_per_row=labels_per_row,
            labels_per_column=labels_per_column,
            margin_top_mm=margin_top_mm,
            margin_left_mm=margin_left_mm,
            gutter_mm=gutter_mm,
            sheet_mode=sheet_mode,
            sheet_width_mm=sheet_width_mm,
            sheet_height_mm=sheet_height_mm,
            dpi=dpi,
        ),
        single_label=len(labels) <= 1,
    )
    pdf_bytes = build_label_pdf(
        labels,
        layout,
        "lab_sample",
        lab_display_name=hospital.name if hospital else "Laboratory",
    )
    log_action(
        db, current_user, "lab_sample_label_printed", "lab",
        resource_type="patient_lab_order", resource_id=order.id,
        description=f"Sample label PDF for {order.sample_id}",
        details={"order_id": order.id, "sample_id": order.sample_id, "reprint": reprint},
    )
    db.commit()
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"inline; filename=sample_label_{order.sample_id}.pdf",
            **_LABEL_PDF_HEADERS,
        },
    )


@router.get("/orders/{order_id}/sample-label.html", response_class=HTMLResponse)
async def download_sample_label_html(
    order_id: int,
    reprint: bool = False,
    width_mm: Optional[float] = None,
    height_mm: Optional[float] = None,
    labels_per_row: Optional[int] = None,
    labels_per_column: Optional[int] = None,
    margin_top_mm: Optional[float] = None,
    margin_left_mm: Optional[float] = None,
    gutter_mm: Optional[float] = None,
    sheet_mode: Optional[str] = None,
    sheet_width_mm: Optional[float] = None,
    sheet_height_mm: Optional[float] = None,
    dpi: Optional[int] = None,
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db),
):
    """Thermal HTML print sheet (@page mm size) for a lab sample sticker."""
    order = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.id == order_id,
        Patient.hospital_id == current_user.hospital_id,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    labels = _lab_labels_for_order(db, order, current_user.hospital_id)
    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    layout = merge_label_layout(
        get_lab_label_settings(db, current_user.hospital_id),
        layout_overrides_from_params(
            width_mm=width_mm,
            height_mm=height_mm,
            labels_per_row=labels_per_row,
            labels_per_column=labels_per_column,
            margin_top_mm=margin_top_mm,
            margin_left_mm=margin_left_mm,
            gutter_mm=gutter_mm,
            sheet_mode=sheet_mode or "thermal",
            sheet_width_mm=sheet_width_mm,
            sheet_height_mm=sheet_height_mm,
            dpi=dpi,
        ),
        single_label=len(labels) <= 1,
    )
    if str(layout.sheet_mode).lower() == "avery":
        raise HTTPException(
            status_code=400,
            detail="HTML thermal print is for roll labels; use Download PDF for Avery sheets",
        )
    html_body = build_label_html(
        labels,
        layout,
        "lab_sample",
        lab_display_name=hospital.name if hospital else "Laboratory",
    )
    log_action(
        db, current_user, "lab_sample_label_printed", "lab",
        resource_type="patient_lab_order", resource_id=order.id,
        description=f"Sample label HTML for {order.sample_id}",
        details={"order_id": order.id, "sample_id": order.sample_id, "reprint": reprint, "format": "html"},
    )
    db.commit()
    return HTMLResponse(content=html_body, headers=_LABEL_HTML_HEADERS)


class SampleLabelBatchIn(BaseModel):
    order_ids: List[int] = Field(..., min_length=1)


@router.post("/orders/sample-labels.pdf")
async def download_sample_labels_batch_pdf(
    body: SampleLabelBatchIn,
    reprint: bool = False,
    width_mm: Optional[float] = None,
    height_mm: Optional[float] = None,
    labels_per_row: Optional[int] = None,
    labels_per_column: Optional[int] = None,
    margin_top_mm: Optional[float] = None,
    margin_left_mm: Optional[float] = None,
    gutter_mm: Optional[float] = None,
    sheet_mode: Optional[str] = None,
    sheet_width_mm: Optional[float] = None,
    sheet_height_mm: Optional[float] = None,
    dpi: Optional[int] = None,
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db),
):
    seen_samples: set[str] = set()
    labels: list[dict] = []
    for oid in body.order_ids:
        order = db.query(PatientLabOrder).join(Patient).filter(
            PatientLabOrder.id == oid,
            Patient.hospital_id == current_user.hospital_id,
        ).first()
        if not order:
            continue
        for label in _lab_labels_for_order(db, order, current_user.hospital_id):
            sid = label.get("sample_id")
            if sid and sid in seen_samples:
                continue
            if sid:
                seen_samples.add(sid)
            labels.append(label)
    if not labels:
        raise HTTPException(status_code=400, detail="No collected samples found for label print")
    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    layout = merge_label_layout(
        get_lab_label_settings(db, current_user.hospital_id),
        layout_overrides_from_params(
            width_mm=width_mm,
            height_mm=height_mm,
            labels_per_row=labels_per_row,
            labels_per_column=labels_per_column,
            margin_top_mm=margin_top_mm,
            margin_left_mm=margin_left_mm,
            gutter_mm=gutter_mm,
            sheet_mode=sheet_mode,
            sheet_width_mm=sheet_width_mm,
            sheet_height_mm=sheet_height_mm,
            dpi=dpi,
        ),
        single_label=len(labels) <= 1,
    )
    pdf_bytes = build_label_pdf(
        labels,
        layout,
        "lab_sample",
        lab_display_name=hospital.name if hospital else "Laboratory",
    )
    log_action(
        db, current_user, "lab_sample_label_printed", "lab",
        resource_type="patient_lab_order", resource_id=body.order_ids[0],
        description=f"Batch sample labels ({len(labels)} label(s))",
        details={"order_ids": body.order_ids, "reprint": reprint, "count": len(labels)},
    )
    db.commit()
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Content-Disposition": "inline; filename=sample_labels.pdf",
            **_LABEL_PDF_HEADERS,
        },
    )


@router.post("/orders/{order_id}/cancel", response_model=OrderResponse)
async def cancel_lab_order_by_reception(
    order_id: int,
    body: OrderCancelRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Soft-cancel an uncollected outpatient lab order at patient request."""
    _assert_reception_lab_book_role(current_user)

    order = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.id == order_id,
        Patient.hospital_id == current_user.hospital_id,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if order.admission_id:
        raise HTTPException(
            status_code=400,
            detail="Inpatient lab orders cannot be cancelled from reception",
        )
    if order.status == "cancelled":
        raise HTTPException(status_code=400, detail="Lab order is already cancelled")
    if order.status != "ordered":
        raise HTTPException(
            status_code=400,
            detail=(
                f"Cannot cancel lab order with status '{order.status}'. "
                "Only orders that have not been sample-collected can be cancelled."
            ),
        )

    reason = (body.reason or "").strip() or "Cancelled at patient request"
    order.status = "cancelled"
    order.cancelled_reason = reason
    order.cancelled_by = current_user.id
    order.cancelled_at = datetime.now()
    if order.payment_status == "pending":
        order.payment_status = "cancelled"

    db.commit()
    db.refresh(order)

    from app.services.audit_service import log_action
    log_action(
        db,
        current_user,
        "cancel_lab_order",
        "lab",
        "LabOrder",
        order.id,
        f"Cancelled lab order {order.order_number}: {reason}",
    )

    return _build_order_response(order, db)


@router.get("/orders/{order_id}/bill")
async def download_order_bill(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Download/regenerate bill PDF for a single lab order."""
    order = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.id == order_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    patient = db.query(Patient).filter(Patient.id == order.patient_id).first()
    test = db.query(LabTest).filter(LabTest.id == order.test_id).first()
    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    hospital_info = _get_lab_hospital_info(db, hospital)

    age = _patient_age(patient)

    doctor = db.query(User).filter(User.id == order.doctor_id).first() if order.doctor_id else None
    doctor_name = f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else ""
    referred_by = order.referred_by or ""

    bill_data = {
        "bill_number": f"LB-{order.order_number}",
        "bill_date": order.order_date.isoformat() if order.order_date else datetime.now().isoformat(),
        "patient_name": f"{patient.first_name} {patient.last_name}" if patient else "Unknown",
        "patient_age": patient_age_years_int(patient),
        "patient_age_display": _patient_age_display(patient),
        "patient_gender": patient.gender if patient else "",
        "patient_phone": patient.primary_phone if patient else "",
        "mrn": (patient.mrn or "") if patient else "",
        "patient_id": patient.patient_id if patient else "",
        "village": (patient.village or "") if patient else "",
        "district": (patient.district or "") if patient else "",
        "doctor_name": doctor_name,
        "referred_by": referred_by,
        "payment_method": (order.payment_method or "cash").capitalize(),
        "items": [{"item_name": test.name if test else "Lab Test", "item_code": test.test_code if test else "", "total_price": order.amount or 0}],
        "subtotal": order.amount or 0,
        "discount_amount": order.discount_amount or 0,
        "amount_paid": _lab_pay_fields(db, [order])["amount_paid"],
        "balance_due": _lab_pay_fields(db, [order])["balance_due"],
        "payment_status": _lab_pay_fields(db, [order])["payment_status"],
        "prepared_by": "",
    }

    from app.utils.pdf_service import pdf_service
    from fastapi.responses import StreamingResponse
    stamp_patient_pdf_fields(bill_data, patient)
    pdf_buffer = pdf_service.generate_bill_pdf(bill_data, hospital_info, **bill_pdf_gen_kwargs(db, current_user.hospital_id, 'lab_bill'))
    filename = f"lab_bill_{order.order_number}.pdf"
    return StreamingResponse(pdf_buffer, media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"})


class RegenerateBillRequest(BaseModel):
    order_ids: List[int] = Field(..., min_length=1)


@router.post("/orders/regenerate-bill")
async def regenerate_lab_bill(
    data: RegenerateBillRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Regenerate bill PDF for given order IDs (no payment side effects). Used for preview with header toggle."""
    orders = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.id.in_(data.order_ids),
        Patient.hospital_id == current_user.hospital_id
    ).all()
    if not orders:
        raise HTTPException(status_code=404, detail="Orders not found")

    patient = db.query(Patient).filter(Patient.id == orders[0].patient_id).first()
    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    hospital_info = _get_lab_hospital_info(db, hospital)

    age = _patient_age(patient)

    doctor = db.query(User).filter(User.id == orders[0].doctor_id).first() if orders[0].doctor_id else None
    doctor_name = f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else ""
    referred_by = orders[0].referred_by or ""

    items = []
    total = 0.0
    for order in orders:
        test = db.query(LabTest).filter(LabTest.id == order.test_id).first()
        items.append({
            "item_name": test.name if test else "Lab Test",
            "item_code": test.test_code if test else "",
            "total_price": order.amount or 0,
        })
        total += order.amount or 0

    # Package bills: one line at actual_price; paid = sum of stored order amounts
    # (package price minus any extra operator discount applied at booking).
    _pay = _lab_pay_fields(db, orders)
    discount = _pay["bill_discount"]
    pkg = None
    if orders[0].package_id:
        pkg = db.query(LabTestPackage).filter(LabTestPackage.id == orders[0].package_id).first()
        if pkg:
            paid = round(sum(o.amount or 0 for o in orders), 2)
            items = [{"item_name": pkg.name, "item_code": pkg.package_code, "total_price": pkg.actual_price}]
            total = pkg.actual_price
            discount = round(pkg.actual_price - paid, 2)

    now = orders[0].payment_date or orders[0].order_date or datetime.now()
    stored_number = next(
        (o.lab_bill_number for o in orders if o.lab_bill_number),
        None,
    )
    bill_data = {
        "bill_number": stored_number or (orders[0].order_number if orders else "LB-UNKNOWN"),
        "bill_date": now.isoformat(),
        "patient_name": f"{patient.first_name} {patient.last_name}" if patient else "Unknown",
        "patient_age": patient_age_years_int(patient),
        "patient_age_display": _patient_age_display(patient),
        "patient_gender": patient.gender if patient else "",
        "patient_phone": patient.primary_phone if patient else "",
        "mrn": (patient.mrn or "") if patient else "",
        "patient_id": patient.patient_id if patient else "",
        "village": (patient.village or "") if patient else "",
        "district": (patient.district or "") if patient else "",
        "reg_no": patient.patient_id if patient else "",
        "doctor_name": doctor_name,
        "referred_by": referred_by,
        "payment_method": (orders[0].payment_method or "cash").capitalize(),
        "items": items,
        "subtotal": total,
        "discount_amount": discount,
        "amount_paid": _pay["amount_paid"],
        "balance_due": _pay["balance_due"],
        "payment_status": _pay["payment_status"],
        "prepared_by": "",
    }

    from app.utils.pdf_service import pdf_service
    from fastapi.responses import StreamingResponse
    stamp_patient_pdf_fields(bill_data, patient)
    pdf_buffer = pdf_service.generate_bill_pdf(bill_data, hospital_info, **bill_pdf_gen_kwargs(db, current_user.hospital_id, 'lab_bill'))
    return StreamingResponse(pdf_buffer, media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=lab_bill.pdf"})


@router.get("/bills/{group_id}/pdf")
async def download_grouped_lab_bill(
    group_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Re-render the combined lab bill PDF for every order that shares a
    lab_bill_group_id. This is what the centralised Billing dashboard's
    Download button calls — it reproduces the originally-issued bill
    (multi-test or package) without any payment side effects.
    """
    orders = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.lab_bill_group_id == group_id,
        Patient.hospital_id == current_user.hospital_id,
    ).order_by(PatientLabOrder.id.asc()).all()
    if not orders:
        raise HTTPException(status_code=404, detail="Bill not found")

    patient = db.query(Patient).filter(Patient.id == orders[0].patient_id).first()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")

    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    hospital_info = _get_lab_hospital_info(db, hospital)
    age = _patient_age(patient)

    # Doctor / referral come from the first order that has them — same
    # heuristic the original bill generators use.
    doctor_name = ""
    referred_by = ""
    for o in orders:
        if not doctor_name and o.doctor_id:
            doc = db.query(User).filter(User.id == o.doctor_id).first()
            if doc:
                doctor_name = f"Dr. {doc.first_name} {doc.last_name}"
        if not referred_by and o.referred_by:
            referred_by = o.referred_by

    # If every order in the group came from the same package, render the
    # bill the way book_package() did — single line with package pricing
    # and the actual_price/package_price gap as discount. Otherwise it's a
    # multi-test bill with one item per order.
    pkg = None
    pkg_ids = {o.package_id for o in orders if o.package_id}
    if len(pkg_ids) == 1 and None not in pkg_ids:
        pkg = db.query(LabTestPackage).filter(LabTestPackage.id == orders[0].package_id).first()

    if pkg:
        items = [{
            "item_name": pkg.name,
            "item_code": pkg.package_code,
            "total_price": pkg.actual_price,
        }]
        subtotal = pkg.actual_price
        # Paid is whatever was stored on orders (package price − any extra discount).
        discount = round(pkg.actual_price - sum(o.amount or 0.0 for o in orders), 2)
    else:
        items = []
        subtotal = 0.0
        for o in orders:
            test = db.query(LabTest).filter(LabTest.id == o.test_id).first()
            items.append({
                "item_name": test.name if test else "Lab Test",
                "item_code": test.test_code if test else "",
                "total_price": o.amount or 0.0,
            })
            subtotal += o.amount or 0.0
        discount = round(sum((o.discount_amount or 0) for o in orders), 2)

    bill_date = orders[0].payment_date or orders[0].order_date or datetime.now()
    bill_number = orders[0].lab_bill_number or f"LB-GROUP-{group_id[:8]}"

    bill_data = {
        "bill_number": bill_number,
        "bill_date": bill_date.isoformat() if hasattr(bill_date, "isoformat") else str(bill_date),
        "patient_name": f"{patient.first_name} {patient.last_name}",
        "patient_age": patient_age_years_int(patient),
        "patient_age_display": _patient_age_display(patient),
        "patient_gender": patient.gender,
        "patient_phone": patient.primary_phone or "",
        "mrn": patient.mrn or "",
        "patient_id": patient.patient_id,
        "village": patient.village or "",
        "district": patient.district or "",
        "reg_no": patient.patient_id,
        "doctor_name": doctor_name,
        "referred_by": referred_by,
        "payment_method": (orders[0].payment_method or "cash").capitalize(),
        "items": items,
        "subtotal": subtotal,
        "discount_amount": discount,
        "prepared_by": "",
    }
    _pay = _lab_pay_fields(db, orders)
    bill_data.update(amount_paid=_pay["amount_paid"], balance_due=_pay["balance_due"],
                     payment_status=_pay["payment_status"])
    if pkg:
        bill_data["package_name"] = pkg.name

    from app.utils.pdf_service import pdf_service
    from fastapi.responses import StreamingResponse
    stamp_patient_pdf_fields(bill_data, patient)
    pdf_buffer = pdf_service.generate_bill_pdf(bill_data, hospital_info, **bill_pdf_gen_kwargs(db, current_user.hospital_id, 'lab_bill'))
    filename = f"lab_bill_{bill_number}.pdf"
    return StreamingResponse(pdf_buffer, media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"})


def _group_orders(db: Session, group_id: str, user: User):
    orders = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.lab_bill_group_id == group_id,
        Patient.hospital_id == user.hospital_id,
    ).order_by(PatientLabOrder.id.asc()).all()
    if not orders:
        raise HTTPException(status_code=404, detail="Bill not found")
    return orders


def _group_payment_payload(db: Session, orders) -> dict:
    from app.services import service_payments as sp
    pay = _lab_pay_fields(db, orders)
    rows = sp.payments_for(db, sp.LAB_ORDER, [o.id for o in orders])
    # One collection split across orders shows as one receipt line.
    merged = {}
    for r in rows:
        key = (r.payment_date, r.payment_method, r.reference)
        if key in merged:
            merged[key]["amount"] = round(merged[key]["amount"] + float(r.amount or 0), 2)
        else:
            merged[key] = sp.payment_rows_json([r])[0]
    return {
        "lab_bill_group_id": orders[0].lab_bill_group_id,
        "bill_number": orders[0].lab_bill_number,
        "total_amount": pay["net_total"],
        "amount_paid": pay["amount_paid"],
        "balance_due": pay["balance_due"],
        "payment_state": pay["payment_status"],
        "order_ids": [o.id for o in orders],
        "payments": list(merged.values()),
    }


@router.get("/bills/{group_id}/payments")
async def list_lab_bill_payments(
    group_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Paid / balance and every collection against one lab bill."""
    return _group_payment_payload(db, _group_orders(db, group_id, current_user))


@router.post("/bills/{group_id}/payments")
async def collect_lab_bill_payment(
    group_id: str,
    body: ServicePaymentIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Collect full or partial payment against a lab bill (all orders in the group)."""
    _assert_reception_lab_book_role(current_user)
    from app.services import service_payments as sp
    orders = [
        o for o in _group_orders(db, group_id, current_user)
        if (o.bill_to or "patient") == "patient" and o.admission_id is None
    ]
    if not orders:
        raise HTTPException(status_code=400, detail="This bill has no patient-payable orders")
    sp.record_group_payment(
        db, sp.LAB_ORDER, orders, body.amount,
        method=body.payment_method, received_by_id=current_user.id,
        hospital_id=current_user.hospital_id, when=datetime.now(),
        reference=body.reference, notes=body.notes,
    )
    db.commit()
    sp.audit_collection(db, current_user, sp.LAB_ORDER, orders[0].id,
                        orders[0].lab_bill_number or group_id, body.amount, body.payment_method)
    return _group_payment_payload(db, orders)


class LabPaymentUpdate(BaseModel):
    payment_method: str = Field(..., pattern="^(cash|card|upi|cheque|online|insurance)$")
    discount_amount: float = Field(default=0.0, ge=0)
    # Amount received now. Omitted -> the full balance (old behaviour).
    # 0 -> generate the bill without collecting anything (pay later).
    amount_paid: Optional[float] = Field(None, ge=0)
    payment_reference: Optional[str] = Field(None, max_length=100)
@router.put("/orders/{order_id}/payment")
async def update_order_payment(
    order_id: int,
    data: LabPaymentUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Mark a lab order as paid. Accessible by receptionist, hospital_admin, super_admin."""
    _assert_reception_lab_book_role(current_user)

    order = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.id == order_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if getattr(order, "bill_to", None) == "partner":
        raise HTTPException(status_code=400, detail="This order is billed to a partner lab, not the patient")

    from app.services import service_payments as sp
    if sp.balance_due(sp.LAB_ORDER, order) <= sp.EPS:
        raise HTTPException(status_code=400, detail="Payment already collected")

    now = datetime.now()
    if data.discount_amount:
        if order.amount_paid is None:
            order.amount_paid = sp.effective_paid(sp.LAB_ORDER, order)
        if data.discount_amount > sp.balance_due(sp.LAB_ORDER, order) + sp.EPS:
            raise HTTPException(status_code=400, detail="Discount cannot exceed the balance due")
        sp.spread_discount([order], data.discount_amount)
    amount = data.amount_paid if data.amount_paid is not None else sp.balance_due(sp.LAB_ORDER, order)
    if amount > sp.EPS:
        sp.record_payment(
            db, sp.LAB_ORDER, order, amount,
            method=data.payment_method, received_by_id=current_user.id,
            hospital_id=current_user.hospital_id, when=now,
            reference=data.payment_reference,
        )
    elif order.amount_paid is None:
        sp.set_initial_payment(db, sp.LAB_ORDER, order, 0.0, method=data.payment_method)
    else:
        # Discount alone may settle the order.
        order.payment_status = sp.payment_state(sp.LAB_ORDER, order)
    # Single-order payment still gets a bill grouping so the Billing
    # dashboard can render it as one row and the regenerate endpoint can
    # reproduce a bill PDF for it.
    if not order.lab_bill_group_id:
        order.lab_bill_group_id, order.lab_bill_number = _new_lab_bill_group("LB")

    db.commit()

    # Audit log
    try:
        from app.services.audit_service import log_action
        patient = db.query(Patient).filter(Patient.id == order.patient_id).first()
        test = db.query(LabTest).filter(LabTest.id == order.test_id).first()
        patient_name = f"{patient.first_name} {patient.last_name}" if patient else "Unknown"
        log_action(db, current_user, "collect_lab_payment", "billing", "LabOrder", order.id,
            f"Collected lab payment ₹{amount} for {patient_name} — {test.name if test else 'test'}, Method: {data.payment_method}",
            details={"patient": patient_name, "test": test.name if test else "", "amount": amount, "method": data.payment_method})
    except Exception:
        pass

    return _build_order_response(order, db)


@router.post("/orders/patient/{patient_id}/bill")
async def generate_lab_bill(
    patient_id: int,
    data: LabPaymentUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Pay all pending lab orders for a patient and generate a combined PDF bill.
    Uses lab config provider details if available, falls back to hospital info."""
    _assert_reception_lab_book_role(current_user)

    # Get pending patient-billed orders. Partner receivables are settled separately.
    orders = _patient_billable(
        db.query(PatientLabOrder).join(Patient).filter(
            PatientLabOrder.patient_id == patient_id,
            Patient.hospital_id == current_user.hospital_id,
            PatientLabOrder.payment_status == "pending",
            PatientLabOrder.status != "cancelled",
        )
    ).order_by(PatientLabOrder.order_date.desc()).all()

    if not orders:
        raise HTTPException(status_code=404, detail="No pending lab orders found")

    patient = db.query(Patient).filter(Patient.id == patient_id).first()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")

    # Stamp the orders with a shared bill grouping so the Billing dashboard
    # collapses them into one row and the bill PDF can be regenerated later
    # from the group id. Collect whatever the patient paid now (full by
    # default, partial, or nothing) against the group.
    from app.services import service_payments as sp
    now = datetime.now()
    bill_group_id, bill_number = _new_lab_bill_group("LB")
    for order in orders:
        order.payment_method = data.payment_method
        order.lab_bill_group_id = bill_group_id
        order.lab_bill_number = bill_number
    sp.spread_discount(orders, data.discount_amount)
    net_due = round(sum(sp.total_for(sp.LAB_ORDER, o) for o in orders), 2)
    initial = sp.resolve_initial_amount(net_due, data.amount_paid, None)
    sp.set_group_initial_payment(
        db, sp.LAB_ORDER, orders, initial,
        method=data.payment_method, received_by_id=current_user.id,
        hospital_id=current_user.hospital_id, when=now,
        reference=data.payment_reference,
    )

    db.commit()

    # Build bill data
    items = []
    total = 0.0
    for order in orders:
        test = db.query(LabTest).filter(LabTest.id == order.test_id).first()
        doctor = db.query(User).filter(User.id == order.doctor_id).first() if order.doctor_id else None
        amount = order.amount or (test.cost if test else 0.0)
        total += amount
        items.append({
            "item_name": test.name if test else "Lab Test",
            "item_code": test.test_code if test else "",
            "total_price": amount,
        })

    # Get hospital info
    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()

    hospital_info = _get_lab_hospital_info(db, hospital)

    # Calculate patient age
    age = _patient_age(patient)

    # bill_number was assigned above when the orders were stamped with their
    # shared lab_bill_group_id. Reuse it here so the PDF carries the same
    # number that's persisted on every order in the group.

    # Determine referral info from orders
    referral_name = ""
    doctor_name = ""
    for order in orders:
        if order.doctor_id:
            doc = db.query(User).filter(User.id == order.doctor_id).first()
            if doc:
                doctor_name = f"Dr. {doc.first_name} {doc.last_name}"
                break
        if order.referred_by and not referral_name:
            referral_name = order.referred_by

    bill_data = {
        "bill_number": bill_number,
        "bill_date": now.isoformat(),
        "patient_name": f"{patient.first_name} {patient.last_name}",
        "patient_age": patient_age_years_int(patient),
        "patient_age_display": _patient_age_display(patient),
        "patient_gender": patient.gender,
        "patient_phone": patient.primary_phone or "",
        "mrn": patient.mrn or "",
        "patient_id": patient.patient_id,
        "village": patient.village or "",
        "district": patient.district or "",
        "reg_no": patient.patient_id,
        "doctor_name": doctor_name,
        "referred_by": referral_name,
        "payment_method": data.payment_method.capitalize(),
        "items": items,
        "subtotal": total,
        "discount_amount": data.discount_amount,
        "prepared_by": f"{current_user.first_name} {current_user.last_name}",
    }
    _pay = _lab_pay_fields(db, orders)
    bill_data.update(amount_paid=_pay["amount_paid"], balance_due=_pay["balance_due"],
                     payment_status=_pay["payment_status"])

    try:
        order_ids_str = ",".join(str(o.id) for o in orders)
        stamp_patient_pdf_fields(bill_data, patient)
        pdf_buffer = pdf_service.generate_bill_pdf(bill_data, hospital_info, **bill_pdf_gen_kwargs(db, current_user.hospital_id, 'lab_bill'))
        filename = f"lab_bill_{bill_number}.pdf"
        return StreamingResponse(
            pdf_buffer,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f"attachment; filename={filename}",
                "X-Order-Ids": order_ids_str,
                "Access-Control-Expose-Headers": "X-Order-Ids",
            }
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"PDF generation error: {str(e)}")


@router.get("/orders/patient/{patient_id}/pending-payment", response_model=List[OrderResponse])
async def get_pending_payment_orders(
    patient_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get lab orders pending payment for a patient. For reception to collect fees.

    Includes part-paid orders so their balance can be collected."""
    orders = _patient_billable(
        db.query(PatientLabOrder).join(Patient).filter(
            PatientLabOrder.patient_id == patient_id,
            Patient.hospital_id == current_user.hospital_id,
            PatientLabOrder.payment_status.in_(("pending", "partial")),
            PatientLabOrder.status != "cancelled",
        )
    ).order_by(PatientLabOrder.order_date.desc()).all()
    return _build_order_responses(orders, db)

@router.get("/orders/patient/{patient_id}", response_model=List[OrderResponse])
async def get_patient_orders(
    patient_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    orders = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.patient_id == patient_id,
        Patient.hospital_id == current_user.hospital_id
    ).order_by(PatientLabOrder.order_date.desc()).all()
    return _build_order_responses(orders, db)

# ============================================================
# Lab Result Entry (for technicians)
# ============================================================

def _sample_type_label(test: Optional[LabTest]) -> Optional[str]:
    if not test:
        return None
    if test.sample_type_id and test.sample_type_ref:
        return test.sample_type_ref.name
    return test.sample_type


def _build_entry_form_payload(order: PatientLabOrder, db: Session) -> dict:
    """Parameter form for one order. Shared by single and grouped entry."""
    test = db.query(LabTest).filter(LabTest.id == order.test_id).first()
    if not test:
        raise HTTPException(status_code=404, detail="Test not found for this order")
    patient = db.query(Patient).filter(Patient.id == order.patient_id).first()
    doctor = db.query(User).filter(User.id == order.doctor_id).first() if order.doctor_id else None
    params = db.query(LabTestParameter).filter(
        LabTestParameter.test_id == test.id,
        LabTestParameter.is_active == True
    ).order_by(LabTestParameter.display_order).all()

    gender = patient.gender.lower() if patient and patient.gender else None
    age = _patient_age(patient)

    def _resolve_range(p):
        if p.reference_ranges:
            rmin, rmax, _ = _match_reference_range(p.reference_ranges, gender, age)
            return rmin, rmax
        # Legacy fallback
        if gender == "male" and p.reference_min_male is not None:
            return p.reference_min_male, p.reference_max_male
        if gender == "female" and p.reference_min_female is not None:
            return p.reference_min_female, p.reference_max_female
        return p.reference_min_default, p.reference_max_default

    return {
        "order_id": order.id,
        "order_number": order.order_number,
        "test_name": test.name,
        "test_code": test.test_code,
        "sample_id": order.sample_id,
        "sample_type_name": _sample_type_label(test),
        "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else None,
        "patient_name": f"{patient.first_name} {patient.last_name}" if patient else "Unknown",
        "patient_gender": patient.gender if patient else None,
        "parameters": [
            {
                "id": p.id,
                "parameter_name": p.parameter_name,
                "unit": p.unit,
                "field_type": p.field_type,
                "reference_min": _resolve_range(p)[0],
                "reference_max": _resolve_range(p)[1],
                "possible_values": p.possible_values,
                "abnormal_values": p.abnormal_values,
                "normal_value": p.normal_value,
                "notes": p.notes,
                "display_order": p.display_order
            } for p in params
        ]
    }


def _order_has_report(db: Session, order_id: int) -> bool:
    return db.query(LabReport.id).filter(LabReport.order_id == order_id).first() is not None


def _open_orders_on_sample(db: Session, order: PatientLabOrder, hospital_id: int) -> list:
    """Collected/processing orders on this sample that still need a report.

    The anchor order is first. Orders with no sample_id stay individual.
    """
    if not order.sample_id:
        return [order]
    rows = (
        db.query(PatientLabOrder)
        .join(Patient)
        .filter(
            PatientLabOrder.patient_id == order.patient_id,
            Patient.hospital_id == hospital_id,
            PatientLabOrder.sample_id == order.sample_id,
            PatientLabOrder.status.in_(["collected", "processing"]),
        )
        .order_by(PatientLabOrder.id.asc())
        .all()
    )
    open_rows = [row for row in rows if not _order_has_report(db, row.id)]
    open_rows.sort(key=lambda row: (row.id != order.id, row.id))
    return open_rows


def _load_hospital_order(db: Session, order_id: int, hospital_id: int) -> PatientLabOrder:
    order = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.id == order_id,
        Patient.hospital_id == hospital_id,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order


def _write_order_results(db: Session, order: PatientLabOrder, data: ResultSubmit, technician_id: int) -> LabReport:
    if _order_has_report(db, order.id):
        raise HTTPException(status_code=400, detail="Report already exists for this order")
    if order.status == "cancelled":
        raise HTTPException(status_code=400, detail="Cannot submit results for a cancelled order")
    # Completed without a report is the legacy catch-up backfill path.
    result_values = [
        {
            "parameter_id": r.parameter_id,
            "value": r.value,
            "remarks": r.remarks or "",
            "manual_abnormal": r.manual_abnormal,
        }
        for r in data.results
    ]
    report = LabReport(
        order_id=order.id,
        result_values=result_values,
        interpretation=data.interpretation,
        technician_id=technician_id,
        report_date=datetime.now(),
    )
    db.add(report)
    order.status = "completed"
    order.completion_date = datetime.now()
    if getattr(order, "fulfillment", None) == "receive_in":
        order.partner_status = "reported"
    elif getattr(order, "fulfillment", None) == "send_out" and order.partner_status in (None, "to_send", "sent"):
        order.partner_status = "result_received"
    return report


@router.get("/orders/{order_id}/entry-form")
async def get_entry_form(
    order_id: int,
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db)
):
    """Get test parameters for result entry form"""
    order = _load_hospital_order(db, order_id, current_user.hospital_id)
    return _build_entry_form_payload(order, db)


@router.get("/orders/{order_id}/grouped-entry-form")
async def get_grouped_entry_form(
    order_id: int,
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db)
):
    """Entry forms for every open test that shares this order's sample."""
    order = _load_hospital_order(db, order_id, current_user.hospital_id)
    if order.status == "cancelled":
        raise HTTPException(status_code=400, detail="Cannot enter results for a cancelled order")
    open_orders = _open_orders_on_sample(db, order, current_user.hospital_id)
    if order.sample_id and order.id not in {row.id for row in open_orders}:
        raise HTTPException(status_code=400, detail="This order is not open for result entry")
    tests = [_build_entry_form_payload(row, db) for row in open_orders]
    anchor = tests[0] if tests else _build_entry_form_payload(order, db)
    return {
        "sample_id": order.sample_id,
        "sample_type_name": anchor.get("sample_type_name"),
        "patient_name": anchor.get("patient_name"),
        "patient_gender": anchor.get("patient_gender"),
        "tests": tests,
    }


@router.post("/orders/{order_id}/results")
async def submit_results(
    order_id: int, data: ResultSubmit,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    """Lab technician submits test results for one order."""
    order = _load_hospital_order(db, order_id, current_user.hospital_id)
    report = _write_order_results(db, order, data, current_user.id)
    db.commit()
    db.refresh(report)
    return {"message": "Results submitted successfully", "report_id": report.id}


@router.post("/orders/grouped-results")
async def submit_grouped_results(
    data: GroupedResultSubmit,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    """Submit results for every open test on one shared sample, in one transaction."""
    if not data.orders:
        raise HTTPException(status_code=400, detail="At least one order is required")

    seen = set()
    loaded = []
    for item in data.orders:
        if item.order_id in seen:
            raise HTTPException(status_code=400, detail="Duplicate order in grouped results")
        seen.add(item.order_id)
        order = _load_hospital_order(db, item.order_id, current_user.hospital_id)
        loaded.append((order, item))

    patient_ids = {order.patient_id for order, _ in loaded}
    sample_ids = {order.sample_id for order, _ in loaded}
    if len(patient_ids) != 1:
        raise HTTPException(status_code=400, detail="Grouped results must be for one patient")
    if len(sample_ids) != 1 or None in sample_ids:
        raise HTTPException(status_code=400, detail="Grouped results must share one collected sample")

    anchor = loaded[0][0]
    open_ids = {row.id for row in _open_orders_on_sample(db, anchor, current_user.hospital_id)}
    submitted_ids = {order.id for order, _ in loaded}
    if submitted_ids != open_ids:
        raise HTTPException(
            status_code=400,
            detail="Grouped results must include every open test on this sample. Reload and try again.",
        )

    for order, item in loaded:
        params = db.query(LabTestParameter).filter(
            LabTestParameter.test_id == order.test_id,
            LabTestParameter.is_active == True,
        ).all()
        allowed = {p.id for p in params}
        test = order.test
        test_name = test.name if test else order.order_number
        filled = [r for r in item.results if str(r.value or "").strip()]
        if params and not filled:
            raise HTTPException(
                status_code=400,
                detail=f"Enter at least one result for {test_name}",
            )
        for entry in item.results:
            if entry.parameter_id not in allowed:
                raise HTTPException(
                    status_code=400,
                    detail=f"Parameter does not belong to {test_name}",
                )

    report_ids = []
    for order, item in loaded:
        report = _write_order_results(
            db,
            order,
            ResultSubmit(results=item.results, interpretation=item.interpretation),
            current_user.id,
        )
        db.flush()
        report_ids.append(report.id)

    db.commit()
    return {
        "message": f"Results submitted for {len(report_ids)} tests",
        "report_ids": report_ids,
    }

@router.put("/reports/{report_id}")
async def update_report(
    report_id: int, data: ResultSubmit,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    """Update existing lab report"""
    report = db.query(LabReport).filter(LabReport.id == report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")

    report.result_values = [{"parameter_id": r.parameter_id, "value": r.value} for r in data.results]
    if data.interpretation is not None:
        report.interpretation = data.interpretation

    db.commit()
    return {"message": "Report updated successfully"}

# ============================================================
# Lab Report Viewing
# ============================================================

@router.get("/reports/patient/{patient_id}", response_model=List[ReportResponse])
async def get_patient_reports(
    patient_id: int,
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db)
):
    orders = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.patient_id == patient_id,
        Patient.hospital_id == current_user.hospital_id,
        PatientLabOrder.status == "completed"
    ).all()

    reports = []
    # One query for the reports of all completed orders (was one per order).
    first_report_ids = _first_report_ids(db, [o.id for o in orders])
    reports_by_id = _rows_by_id(db, LabReport, first_report_ids.values())
    for order in orders:
        report = reports_by_id.get(first_report_ids.get(order.id))
        if report:
            reports.append(_build_report_response(report, db))

    return reports

@router.get("/reports/{report_id}", response_model=ReportResponse)
async def get_report(
    report_id: int,
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db)
):
    report = db.query(LabReport).filter(LabReport.id == report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")
    return _build_report_response(report, db)

def _lab_hospital_info(db: Session, hospital_id: Optional[int]) -> dict:
    hospital = db.query(Hospital).filter(Hospital.id == hospital_id).first() if hospital_id else None
    return {
        "name": hospital.name if hospital else "Hospital",
        "address": hospital.address if hospital else "",
        "phone": hospital.phone if hospital else "",
        "email": hospital.email if hospital else "",
        "logo_url": hospital.logo_url if hospital else "",
    }


def _lab_config_map(db: Session) -> dict:
    lab_settings = db.query(HospitalSettings).filter(
        HospitalSettings.setting_category == "lab_config"
    ).all()
    return {s.setting_key: s.setting_value for s in lab_settings}


def _parse_report_ids_csv(report_ids: str) -> List[int]:
    ids: List[int] = []
    seen = set()
    for part in (report_ids or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            rid = int(part)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid report id: {part}")
        if rid not in seen:
            seen.add(rid)
            ids.append(rid)
    if not ids:
        raise HTTPException(status_code=400, detail="At least one report id is required")
    return ids


@router.get("/reports/combined/download")
async def download_combined_reports_pdf(
    report_ids: str = Query(..., description="Comma-separated lab report IDs"),
    include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Download a continuous combined PDF for selected completed reports (same patient)."""
    ids = _parse_report_ids_csv(report_ids)
    rows = (
        db.query(LabReport, PatientLabOrder)
        .join(PatientLabOrder, LabReport.order_id == PatientLabOrder.id)
        .join(Patient, PatientLabOrder.patient_id == Patient.id)
        .filter(
            LabReport.id.in_(ids),
            Patient.hospital_id == current_user.hospital_id,
        )
        .all()
    )
    by_id = {report.id: (report, order) for report, order in rows}
    missing = [rid for rid in ids if rid not in by_id]
    if missing:
        raise HTTPException(
            status_code=404,
            detail=f"Report(s) not found: {', '.join(str(m) for m in missing)}",
        )

    ordered_pairs = [by_id[rid] for rid in ids]
    patient_ids = {order.patient_id for _, order in ordered_pairs}
    if len(patient_ids) > 1:
        raise HTTPException(
            status_code=400,
            detail="Selected reports must belong to the same patient",
        )

    reports_data = [_build_report_response(report, db) for report, _ in ordered_pairs]
    hospital_info = _lab_hospital_info(db, current_user.hospital_id)
    lab_config = _lab_config_map(db)
    pdf_kwargs = pdf_gen_kwargs(
        db, current_user.hospital_id, "lab_report", query_include_header=include_header,
    )

    try:
        pdf_buffer = pdf_service.generate_combined_lab_report_pdf(
            reports_data, hospital_info, lab_config, **pdf_kwargs
        )
        patient = db.query(Patient).filter(Patient.id == ordered_pairs[0][1].patient_id).first()
        patient_name = (
            f"{patient.first_name}_{patient.last_name}" if patient else "patient"
        )
        filename = f"{patient_name}_lab_reports_{datetime.now().strftime('%Y%m%d')}.pdf"
        return StreamingResponse(
            pdf_buffer,
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"PDF generation error: {str(e)}")


@router.get("/reports/{report_id}/download")
async def download_report_pdf(
    report_id: int,
    include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Download lab report as PDF. Accessible by any authenticated user."""
    report = (
        db.query(LabReport)
        .join(PatientLabOrder, LabReport.order_id == PatientLabOrder.id)
        .join(Patient, PatientLabOrder.patient_id == Patient.id)
        .filter(
            LabReport.id == report_id,
            Patient.hospital_id == current_user.hospital_id,
        )
        .first()
    )
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")

    report_data = _build_report_response(report, db)
    hospital_info = _lab_hospital_info(db, current_user.hospital_id)
    lab_config = _lab_config_map(db)
    pdf_kwargs = pdf_gen_kwargs(
        db, current_user.hospital_id, "lab_report", query_include_header=include_header,
    )

    try:
        pdf_buffer = pdf_service.generate_lab_report_pdf(
            report_data, hospital_info, lab_config, **pdf_kwargs
        )
        filename = f"lab_report_{report_data['order_number']}_{datetime.now().strftime('%Y%m%d')}.pdf"
        return StreamingResponse(
            pdf_buffer,
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"PDF generation error: {str(e)}")

@router.get("/reports/package/{package_booking_id}/download")
async def download_package_report_pdf(
    package_booking_id: str,
    include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Download combined PDF for all completed tests in a package booking."""
    orders = (
        db.query(PatientLabOrder)
        .join(Patient, PatientLabOrder.patient_id == Patient.id)
        .filter(
            PatientLabOrder.package_booking_id == package_booking_id,
            Patient.hospital_id == current_user.hospital_id,
        )
        .all()
    )
    if not orders:
        raise HTTPException(status_code=404, detail="No orders found for this package")

    # Collect all completed reports
    reports_data = []
    for order in orders:
        report = db.query(LabReport).filter(LabReport.order_id == order.id).first()
        if report:
            reports_data.append(_build_report_response(report, db))

    if not reports_data:
        raise HTTPException(status_code=404, detail="No completed reports found for this package")

    hospital_info = _lab_hospital_info(db, current_user.hospital_id)
    lab_config = _lab_config_map(db)
    pdf_kwargs = pdf_gen_kwargs(
        db, current_user.hospital_id, "lab_report", query_include_header=include_header,
    )

    try:
        pdf_buffer = pdf_service.generate_combined_lab_report_pdf(
            reports_data, hospital_info, lab_config, **pdf_kwargs
        )
        pkg_name = orders[0].package.name if orders[0].package else "package"
        patient = db.query(Patient).filter(Patient.id == orders[0].patient_id).first()
        patient_name = f"{patient.first_name}_{patient.last_name}" if patient else "patient"
        filename = f"{patient_name}_{pkg_name}_{datetime.now().strftime('%Y%m%d')}.pdf"
        return StreamingResponse(
            pdf_buffer,
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"PDF generation error: {str(e)}")

# ============================================================
# Stats & Seed
# ============================================================

@router.get("/stats", response_model=StatsResponse)
async def get_lab_stats(
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db)
):
    hid = current_user.hospital_id
    gate = _lab_tech_payment_gate_applies(current_user)
    today = date.today()

    def hospital_orders():
        q = db.query(PatientLabOrder).join(Patient).filter(Patient.hospital_id == hid)
        if gate:
            q = _apply_lab_tech_payment_gate(q)
        return q

    total_tests = db.query(LabTest).filter(
        LabTest.hospital_id == hid, LabTest.is_active == True
    ).count()
    total_categories = db.query(LabTestCategory).filter(
        LabTestCategory.hospital_id == hid, LabTestCategory.is_active == True
    ).count()
    total_sample_types = db.query(SampleType).filter(
        SampleType.hospital_id == hid, SampleType.is_active == True
    ).count()
    total_packages = db.query(LabTestPackage).filter(
        LabTestPackage.hospital_id == hid, LabTestPackage.is_active == True
    ).count()
    tests_missing_parameters = db.query(sqlfunc.count(LabTest.id)).filter(
        LabTest.hospital_id == hid,
        LabTest.is_active == True,
        ~exists().where(and_(
            LabTestParameter.test_id == LabTest.id,
            LabTestParameter.is_active == True,
        )),
    ).scalar() or 0

    total_orders = db.query(PatientLabOrder).join(Patient).filter(
        Patient.hospital_id == hid
    ).count()

    status_rows = (
        hospital_orders()
        .with_entities(PatientLabOrder.status, sqlfunc.count(PatientLabOrder.id))
        .filter(PatientLabOrder.status.in_(_PIPELINE_STATUSES))
        .group_by(PatientLabOrder.status)
        .all()
    )
    by_status = {status: n for status, n in status_rows}
    ordered_count = by_status.get("ordered", 0)
    collected_count = by_status.get("collected", 0)
    processing_count = by_status.get("processing", 0)
    pending_orders = ordered_count + collected_count + processing_count

    urgent_count = (
        hospital_orders()
        .filter(
            PatientLabOrder.status.in_(_PIPELINE_STATUSES),
            PatientLabOrder.priority.in_(_URGENT_PRIORITIES),
        )
        .count()
    )
    orders_today = (
        hospital_orders()
        .filter(
            PatientLabOrder.status != "cancelled",
            sqlfunc.date(PatientLabOrder.order_date) == today,
        )
        .count()
    )
    completed_today = (
        hospital_orders()
        .filter(
            PatientLabOrder.status == "completed",
            sqlfunc.date(PatientLabOrder.completion_date) == today,
        )
        .count()
    )
    ipd_pending_count = (
        db.query(PatientLabOrder)
        .join(Patient)
        .filter(
            Patient.hospital_id == hid,
            PatientLabOrder.admission_id.isnot(None),
            PatientLabOrder.status.in_(_PIPELINE_STATUSES),
        )
        .count()
    )
    unpaid_opd_count = (
        _patient_billable(
            db.query(PatientLabOrder)
            .join(Patient)
            .filter(
                Patient.hospital_id == hid,
                PatientLabOrder.payment_status.in_(("pending", "partial")),
                PatientLabOrder.admission_id.is_(None),
                PatientLabOrder.status != "cancelled",
            )
        )
        .count()
    )

    return {
        "total_tests": total_tests,
        "total_categories": total_categories,
        "total_sample_types": total_sample_types,
        "total_packages": total_packages,
        "tests_missing_parameters": tests_missing_parameters,
        "total_orders": total_orders,
        "pending_orders": pending_orders,
        "ordered_count": ordered_count,
        "collected_count": collected_count,
        "processing_count": processing_count,
        "urgent_count": urgent_count,
        "orders_today": orders_today,
        "completed_today": completed_today,
        "ipd_pending_count": ipd_pending_count,
        "unpaid_opd_count": unpaid_opd_count,
    }

@router.get("/tests/{test_id}/sample-report")
async def generate_sample_report(
    test_id: int,
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db)
):
    """Generate a sample/blank lab report PDF for a test to preview the report layout."""
    test = db.query(LabTest).filter(
        LabTest.id == test_id, LabTest.hospital_id == current_user.hospital_id
    ).first()
    if not test:
        raise HTTPException(status_code=404, detail="Test not found")

    params = db.query(LabTestParameter).filter(
        LabTestParameter.test_id == test_id, LabTestParameter.is_active == True
    ).order_by(LabTestParameter.display_order).all()

    # Build sample report data
    sample_results = []
    for p in params:
        ref_min = p.reference_min_default
        ref_max = p.reference_max_default
        # Use a sample value in the middle of the range if numeric
        sample_value = ""
        if p.field_type == "numeric" and ref_min is not None and ref_max is not None:
            sample_value = str(round((ref_min + ref_max) / 2, 2))
        elif p.field_type == "select" and p.possible_values:
            sample_value = p.possible_values[0] if isinstance(p.possible_values, list) else ""
        else:
            sample_value = "—"

        sample_results.append({
            "parameter_name": p.parameter_name,
            "value": sample_value,
            "unit": p.unit or "",
            "method": p.method or "",
            "section": p.section or "",
            "reference_min": ref_min,
            "reference_max": ref_max,
            "is_abnormal": False,
            "field_type": p.field_type,
            "notes": p.notes or "",
        })

    report_data = {
        "test_name": test.name,
        "test_code": test.test_code,
        "method": test.method or "",
        "patient_name": "SAMPLE PATIENT",
        "patient_gender": "Male",
        "patient_age": 30,
        "doctor_name": "Dr. Sample Doctor",
        "order_number": "SAMPLE-001",
        "report_date": datetime.now().isoformat(),
        "results": sample_results,
        "interpretation": "This is a sample report for preview purposes only.",
    }

    # Get hospital info
    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    hospital_info = {
        "name": hospital.name if hospital else "Hospital",
        "address": hospital.address if hospital else "",
        "phone": hospital.phone if hospital else "",
        "email": hospital.email if hospital else "",
        "logo_url": hospital.logo_url if hospital else "",
    }

    # Get lab config
    lab_config = {}
    settings = db.query(HospitalSettings).filter(
        HospitalSettings.setting_category == "lab_config"
    ).all()
    for s in settings:
        lab_config[s.setting_key] = s.setting_value

    try:
        pdf_buffer = pdf_service.generate_lab_report_pdf(report_data, hospital_info, lab_config, **pdf_gen_kwargs(db, current_user.hospital_id, 'lab_report'))
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"PDF generation failed: {str(e)}")

    return StreamingResponse(
        pdf_buffer,
        media_type="application/pdf",
        headers={"Content-Disposition": f"inline; filename=sample_report_{test.test_code}.pdf"}
    )


# ============================================================
# Package Categories
# ============================================================

def _prefetch_package_refs(packages, db) -> dict:
    """Bulk-load categories, items and tests for a list of packages."""
    pkg_ids = [p.id for p in packages]
    cat_ids = {p.category_id for p in packages if p.category_id}
    items_by_pkg = {pid: [] for pid in pkg_ids}
    test_ids = set()
    for chunk in _chunked(pkg_ids):
        for item in (
            db.query(LabTestPackageItem)
            .filter(LabTestPackageItem.package_id.in_(chunk))
            .order_by(LabTestPackageItem.id)
            .all()
        ):
            items_by_pkg[item.package_id].append(item)
            test_ids.add(item.test_id)
    return {
        "categories": _rows_by_id(db, LabTestPackageCategory, cat_ids),
        "items": items_by_pkg,
        "tests": _rows_by_id(db, LabTest, test_ids),
    }


def _build_package_response(pkg: LabTestPackage, db, refs=None) -> dict:
    if refs is not None:
        category = refs["categories"].get(pkg.category_id)
        items = refs["items"].get(pkg.id, [])
    else:
        category = db.query(LabTestPackageCategory).filter(LabTestPackageCategory.id == pkg.category_id).first()
        items = db.query(LabTestPackageItem).filter(LabTestPackageItem.package_id == pkg.id).all()
    tests = []
    for item in items:
        if refs is not None:
            test = refs["tests"].get(item.test_id)
        else:
            test = db.query(LabTest).filter(LabTest.id == item.test_id).first()
        if test:
            tests.append({
                "id": test.id,
                "test_code": test.test_code,
                "name": test.name,
                "cost": test.cost,
                "sample_type": test.sample_type,
            })
    discount_pct = round((1 - pkg.package_price / pkg.actual_price) * 100, 1) if pkg.actual_price > 0 else 0
    return {
        "id": pkg.id,
        "package_code": pkg.package_code,
        "name": pkg.name,
        "description": pkg.description,
        "category_id": pkg.category_id,
        "category_name": category.name if category else None,
        "package_price": pkg.package_price,
        "actual_price": pkg.actual_price,
        "discount_percentage": discount_pct,
        "is_active": pkg.is_active,
        "tests": tests,
    }


@router.get("/packages/categories", response_model=List[PackageCategoryResponse])
async def list_package_categories(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    cats = db.query(LabTestPackageCategory).filter(
        LabTestPackageCategory.hospital_id == current_user.hospital_id
    ).order_by(LabTestPackageCategory.name).all()
    counts = {}
    for chunk in _chunked([c.id for c in cats]):
        counts.update(
            db.query(LabTestPackage.category_id, sqlfunc.count(LabTestPackage.id))
            .filter(LabTestPackage.category_id.in_(chunk), LabTestPackage.is_active == True)
            .group_by(LabTestPackage.category_id)
            .all()
        )
    result = []
    for c in cats:
        count = counts.get(c.id, 0) or 0
        result.append({
            "id": c.id, "name": c.name, "description": c.description,
            "is_active": c.is_active, "package_count": count,
        })
    return result


@router.post("/packages/categories", response_model=PackageCategoryResponse)
async def create_package_category(
    data: PackageCategoryCreate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    cat = LabTestPackageCategory(
        name=data.name, description=data.description,
        hospital_id=current_user.hospital_id
    )
    db.add(cat)
    db.commit()
    db.refresh(cat)
    return {"id": cat.id, "name": cat.name, "description": cat.description,
            "is_active": cat.is_active, "package_count": 0}


@router.put("/packages/categories/{cat_id}", response_model=PackageCategoryResponse)
async def update_package_category(
    cat_id: int,
    data: PackageCategoryCreate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    cat = db.query(LabTestPackageCategory).filter(
        LabTestPackageCategory.id == cat_id,
        LabTestPackageCategory.hospital_id == current_user.hospital_id
    ).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Package category not found")
    cat.name = data.name
    cat.description = data.description
    db.commit()
    count = db.query(sqlfunc.count(LabTestPackage.id)).filter(
        LabTestPackage.category_id == cat.id, LabTestPackage.is_active == True
    ).scalar() or 0
    return {"id": cat.id, "name": cat.name, "description": cat.description,
            "is_active": cat.is_active, "package_count": count}


@router.delete("/packages/categories/{cat_id}")
async def delete_package_category(
    cat_id: int,
    current_user: User = Depends(require_permission(Modules.LAB, "delete")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    cat = db.query(LabTestPackageCategory).filter(
        LabTestPackageCategory.id == cat_id,
        LabTestPackageCategory.hospital_id == current_user.hospital_id
    ).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Package category not found")
    cat.is_active = False
    db.commit()
    return {"message": "Package category deactivated"}


# ============================================================
# Packages CRUD
# ============================================================

@router.get("/packages", response_model=List[PackageResponse])
async def list_packages(
    category_id: Optional[int] = None,
    search: Optional[str] = None,
    active_only: bool = True,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    q = db.query(LabTestPackage).filter(LabTestPackage.hospital_id == current_user.hospital_id)
    if active_only:
        q = q.filter(LabTestPackage.is_active == True)
    if category_id:
        q = q.filter(LabTestPackage.category_id == category_id)
    if search:
        q = q.filter(LabTestPackage.name.ilike(f"%{search}%"))
    packages = q.order_by(LabTestPackage.name).all()
    pkg_refs = _prefetch_package_refs(packages, db)
    return [_build_package_response(p, db, pkg_refs) for p in packages]


@router.get("/packages/{pkg_id}", response_model=PackageResponse)
async def get_package(
    pkg_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    pkg = db.query(LabTestPackage).filter(
        LabTestPackage.id == pkg_id,
        LabTestPackage.hospital_id == current_user.hospital_id
    ).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    return _build_package_response(pkg, db)


@router.post("/packages", response_model=PackageResponse)
async def create_package(
    data: PackageCreate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    # Validate category
    cat = db.query(LabTestPackageCategory).filter(
        LabTestPackageCategory.id == data.category_id,
        LabTestPackageCategory.hospital_id == current_user.hospital_id
    ).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Package category not found")

    # Validate tests and compute actual price
    actual_price = 0.0
    tests = []
    for tid in data.test_ids:
        test = db.query(LabTest).filter(
            LabTest.id == tid, LabTest.hospital_id == current_user.hospital_id, LabTest.is_active == True
        ).first()
        if not test:
            raise HTTPException(status_code=404, detail=f"Test ID {tid} not found or inactive")
        actual_price += test.cost
        tests.append(test)

    pkg = LabTestPackage(
        package_code=data.package_code, name=data.name, description=data.description,
        category_id=data.category_id, package_price=data.package_price,
        actual_price=actual_price, hospital_id=current_user.hospital_id
    )
    db.add(pkg)
    db.flush()

    for test in tests:
        db.add(LabTestPackageItem(package_id=pkg.id, test_id=test.id))
    db.commit()
    db.refresh(pkg)
    return _build_package_response(pkg, db)


@router.put("/packages/{pkg_id}", response_model=PackageResponse)
async def update_package(
    pkg_id: int,
    data: PackageUpdate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    pkg = db.query(LabTestPackage).filter(
        LabTestPackage.id == pkg_id,
        LabTestPackage.hospital_id == current_user.hospital_id
    ).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")

    if data.package_code is not None:
        pkg.package_code = data.package_code
    if data.name is not None:
        pkg.name = data.name
    if data.description is not None:
        pkg.description = data.description
    if data.category_id is not None:
        pkg.category_id = data.category_id
    if data.is_active is not None:
        pkg.is_active = data.is_active
    if data.package_price is not None:
        pkg.package_price = data.package_price

    # Update test list if provided
    if data.test_ids is not None:
        actual_price = 0.0
        for tid in data.test_ids:
            test = db.query(LabTest).filter(
                LabTest.id == tid, LabTest.hospital_id == current_user.hospital_id, LabTest.is_active == True
            ).first()
            if not test:
                raise HTTPException(status_code=404, detail=f"Test ID {tid} not found or inactive")
            actual_price += test.cost
        pkg.actual_price = actual_price
        # Replace items
        db.query(LabTestPackageItem).filter(LabTestPackageItem.package_id == pkg.id).delete()
        for tid in data.test_ids:
            db.add(LabTestPackageItem(package_id=pkg.id, test_id=tid))

    db.commit()
    db.refresh(pkg)
    return _build_package_response(pkg, db)


@router.delete("/packages/{pkg_id}")
async def delete_package(
    pkg_id: int,
    current_user: User = Depends(require_permission(Modules.LAB, "delete")),
    db: Session = Depends(get_db)
):
    _require_lab_admin(current_user)
    pkg = db.query(LabTestPackage).filter(
        LabTestPackage.id == pkg_id,
        LabTestPackage.hospital_id == current_user.hospital_id
    ).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    pkg.is_active = False
    db.commit()
    return {"message": "Package deactivated"}


# ============================================================
# Package Booking
# ============================================================

@router.post("/packages/{pkg_id}/book")
async def book_package(
    pkg_id: int,
    data: PackageBooking,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Book a test package for a patient. Creates individual lab orders, marks as paid, returns bill PDF."""
    _assert_reception_lab_book_role(current_user)

    # Validate package
    pkg = db.query(LabTestPackage).filter(
        LabTestPackage.id == pkg_id,
        LabTestPackage.hospital_id == current_user.hospital_id,
        LabTestPackage.is_active == True
    ).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found or inactive")

    # Validate patient
    patient = db.query(Patient).filter(
        Patient.id == data.patient_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")

    # Get package tests
    items = db.query(LabTestPackageItem).filter(LabTestPackageItem.package_id == pkg.id).all()
    if not items:
        raise HTTPException(status_code=400, detail="Package has no tests")

    tests = []
    for item in items:
        test = db.query(LabTest).filter(LabTest.id == item.test_id).first()
        if test:
            tests.append(test)

    if not tests:
        raise HTTPException(status_code=400, detail="No valid tests in package")

    from app.services.patient_referral import apply_patient_referral
    referral_name = apply_patient_referral(patient, data.referred_by)

    # Duplicate check
    if not data.force:
        duplicates = _check_duplicate_orders(db, data.patient_id, [t.id for t in tests])
        if duplicates:
            raise HTTPException(status_code=409, detail={"message": "Duplicate orders found", "duplicates": duplicates})

    _reject_rapid_repeat_booking(db, data.patient_id, [t.id for t in tests])

    # Net payable = package price minus any extra operator discount.
    # Extra discount is folded into stored order amounts so reprints / billing
    # list stay consistent without a separate discount column.
    extra_discount = round(min(float(data.discount_amount or 0), float(pkg.package_price or 0)), 2)
    net_payable = round(float(pkg.package_price or 0) - extra_discount, 2)

    # Proportional distribution of net payable across package tests
    booking_id = f"PKG-{str(uuid.uuid4())[:8].upper()}"
    now = datetime.now()
    bill_group_id, bill_number = _new_lab_bill_group("PKG")
    orders = []
    distributed_total = 0.0
    actual_price = float(pkg.actual_price or 0)

    for i, test in enumerate(tests):
        if i == len(tests) - 1:
            # Last test gets the remainder to avoid floating-point rounding
            amount = round(net_payable - distributed_total, 2)
        elif actual_price > 0:
            amount = round((float(test.cost or 0) / actual_price) * net_payable, 2)
            distributed_total += amount
        else:
            amount = 0.0

        order = PatientLabOrder(
            order_number=f"LAB-{str(uuid.uuid4())[:8].upper()}",
            patient_id=data.patient_id,
            test_id=test.id,
            doctor_id=None,
            package_id=pkg.id,
            package_booking_id=booking_id,
            referred_by=referral_name,
            priority=data.priority,
            notes=data.notes,
            status="ordered",
            order_date=now,
            amount=amount,
            payment_status="pending",
            payment_method=data.payment_method,
            lab_bill_group_id=bill_group_id,
            lab_bill_number=bill_number,
        )
        db.add(order)
        orders.append(order)

    db.flush()
    from app.services import service_payments as sp
    initial = sp.resolve_initial_amount(net_payable, data.amount_paid, data.payment_status)
    sp.set_group_initial_payment(
        db, sp.LAB_ORDER, orders, initial,
        method=data.payment_method, received_by_id=current_user.id,
        hospital_id=current_user.hospital_id, when=now,
        reference=data.payment_reference,
    )
    db.commit()

    # Build bill PDF — single line for the package
    bill_items = [{
        "item_name": pkg.name,
        "item_code": pkg.package_code,
        "total_price": pkg.actual_price,
    }]

    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    hospital_info = _get_lab_hospital_info(db, hospital)

    age = _patient_age(patient)

    # Catalog savings + any extra operator discount, as a single discount line
    discount = round(float(pkg.actual_price or 0) - net_payable, 2)
    # bill_number was set above when stamping the orders so the persisted
    # number matches the PDF.

    bill_data = {
        "bill_number": bill_number,
        "bill_date": now.isoformat(),
        "patient_name": f"{patient.first_name} {patient.last_name}",
        "patient_age": patient_age_years_int(patient),
        "patient_age_display": _patient_age_display(patient),
        "patient_gender": patient.gender,
        "patient_phone": patient.primary_phone or "",
        "mrn": patient.mrn or "",
        "village": patient.village or "",
        "district": patient.district or "",
        "reg_no": patient.patient_id,
        "doctor_name": "",
        "referred_by": referral_name or "",
        "payment_method": data.payment_method.capitalize(),
        "items": bill_items,
        "subtotal": pkg.actual_price,
        "discount_amount": discount,
        "prepared_by": f"{current_user.first_name} {current_user.last_name}",
        "package_name": pkg.name,
    }
    _pay = _lab_pay_fields(db, orders)
    bill_data.update(amount_paid=_pay["amount_paid"], balance_due=_pay["balance_due"],
                     payment_status=_pay["payment_status"])

    try:
        order_ids = ",".join(str(o.id) for o in orders)
        stamp_patient_pdf_fields(bill_data, patient)
        pdf_buffer = pdf_service.generate_bill_pdf(bill_data, hospital_info, **bill_pdf_gen_kwargs(db, current_user.hospital_id, 'lab_bill'))
        filename = f"lab_package_bill_{bill_number}.pdf"
        return StreamingResponse(
            pdf_buffer,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f"attachment; filename={filename}",
                "X-Order-Ids": order_ids,
                "Access-Control-Expose-Headers": "X-Order-Ids",
            }
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"PDF generation error: {str(e)}")


def _legacy_from_seed_param(param: dict) -> dict:
    """Map legacy seed keys to LabTestParameter columns."""
    return {
        "reference_min_male": param.get("min_m"),
        "reference_max_male": param.get("max_m"),
        "reference_min_female": param.get("min_f"),
        "reference_max_female": param.get("max_f"),
        "reference_min_default": param.get("min_d"),
        "reference_max_default": param.get("max_d"),
        "reference_min_child": param.get("min_c"),
        "reference_max_child": param.get("max_c"),
    }


def _legacy_from_reference_ranges(reference_ranges: Optional[list]) -> dict:
    legacy = {
        "reference_min_male": None,
        "reference_max_male": None,
        "reference_min_female": None,
        "reference_max_female": None,
        "reference_min_default": None,
        "reference_max_default": None,
        "reference_min_child": None,
        "reference_max_child": None,
    }
    if not reference_ranges:
        return legacy

    for row in reference_ranges:
        gender = row.get("gender") or "common"
        if gender == "male":
            legacy["reference_min_male"] = row.get("min")
            legacy["reference_max_male"] = row.get("max")
        elif gender == "female":
            legacy["reference_min_female"] = row.get("min")
            legacy["reference_max_female"] = row.get("max")
        elif gender == "child":
            legacy["reference_min_child"] = row.get("min")
            legacy["reference_max_child"] = row.get("max")
        else:
            legacy["reference_min_default"] = row.get("min")
            legacy["reference_max_default"] = row.get("max")
    return legacy


def _create_seed_parameter(test_id: int, param: dict, display_order: int) -> LabTestParameter:
    reference_ranges = param.get("reference_ranges")
    legacy = (
        _legacy_from_reference_ranges(reference_ranges)
        if reference_ranges is not None
        else _legacy_from_seed_param(param)
    )
    return LabTestParameter(
        test_id=test_id,
        parameter_name=param["name"],
        unit=param.get("unit"),
        method=param.get("method"),
        section=param.get("section"),
        field_type=param.get("field_type", "numeric"),
        reference_ranges=reference_ranges,
        possible_values=param.get("possible_values"),
        abnormal_values=param.get("abnormal_values"),
        normal_value=param.get("normal_value"),
        notes=param.get("notes"),
        critical_low=param.get("critical_low"),
        critical_high=param.get("critical_high"),
        display_order=display_order,
        **legacy,
    )


# ============================================================
# Rate cards, partner labs, send-out / receive-in
# ============================================================

class RateCardUpdate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)

class PartnerCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    contact_person: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    address: Optional[str] = None
    partner_role: str = Field(default="both", pattern="^(send_out|receive_in|both)$")
    default_rate_card_id: Optional[int] = None
    notes: Optional[str] = None

class PartnerUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    contact_person: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    address: Optional[str] = None
    partner_role: Optional[str] = Field(None, pattern="^(send_out|receive_in|both)$")
    default_rate_card_id: Optional[int] = None
    notes: Optional[str] = None
    is_active: Optional[bool] = None

class ReceiveInBooking(BaseModel):
    partner_id: int
    patient_id: int
    test_ids: List[int] = Field(..., min_length=1)
    rate_card_id: Optional[int] = None
    partner_reference: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = None
    priority: str = Field(default="normal", pattern="^(normal|urgent|stat)$")
    force: bool = False

class PartnerStatusUpdate(BaseModel):
    partner_status: str = Field(..., pattern="^(to_send|sent|result_received)$")

class PartnerSettleRequest(BaseModel):
    order_ids: List[int] = Field(..., min_length=1)
    invoice_ref: Optional[str] = Field(None, max_length=100)


def _partner_payload(partner: LabPartner, db: Session) -> dict:
    card = None
    if partner.default_rate_card_id:
        card = db.query(LabRateCard).filter(LabRateCard.id == partner.default_rate_card_id).first()
    return {
        "id": partner.id,
        "name": partner.name,
        "contact_person": partner.contact_person,
        "phone": partner.phone,
        "email": partner.email,
        "address": partner.address,
        "partner_role": partner.partner_role or "both",
        "default_rate_card_id": partner.default_rate_card_id,
        "default_rate_name": card.name if card else None,
        "notes": partner.notes,
        "is_active": partner.is_active,
    }


@router.get("/rate-cards")
async def list_rate_cards(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services.lab_rates import ensure_rate_cards, persist_new_rate_cards
    card_a, card_b = ensure_rate_cards(db, current_user.hospital_id)
    persist_new_rate_cards(db)
    return [
        {"id": c.id, "code": c.code, "name": c.name, "is_default": bool(c.is_default), "is_active": bool(c.is_active)}
        for c in (card_a, card_b)
    ]


@router.put("/rate-cards/{card_id}")
async def rename_rate_card(
    card_id: int,
    data: RateCardUpdate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db),
):
    _require_lab_admin(current_user)
    card = db.query(LabRateCard).filter(
        LabRateCard.id == card_id,
        LabRateCard.hospital_id == current_user.hospital_id,
    ).first()
    if not card:
        raise HTTPException(status_code=404, detail="Rate card not found")
    card.name = data.name.strip()
    db.commit()
    return {"id": card.id, "code": card.code, "name": card.name, "is_default": bool(card.is_default)}


@router.get("/partners")
async def list_partners(
    include_inactive: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = db.query(LabPartner).filter(LabPartner.hospital_id == current_user.hospital_id)
    if not include_inactive:
        query = query.filter(LabPartner.is_active == True)
    return [_partner_payload(p, db) for p in query.order_by(LabPartner.name).all()]


@router.post("/partners")
async def create_partner(
    data: PartnerCreate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db),
):
    _require_lab_admin(current_user)
    name = data.name.strip()
    existing = db.query(LabPartner).filter(
        LabPartner.hospital_id == current_user.hospital_id,
        LabPartner.name == name,
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Partner '{name}' already exists")
    if data.default_rate_card_id:
        card = db.query(LabRateCard).filter(
            LabRateCard.id == data.default_rate_card_id,
            LabRateCard.hospital_id == current_user.hospital_id,
        ).first()
        if not card:
            raise HTTPException(status_code=400, detail="Unknown rate card")
    partner = LabPartner(
        hospital_id=current_user.hospital_id,
        name=name,
        contact_person=data.contact_person,
        phone=data.phone,
        email=data.email,
        address=data.address,
        partner_role=data.partner_role,
        default_rate_card_id=data.default_rate_card_id,
        notes=data.notes,
    )
    db.add(partner)
    db.commit()
    db.refresh(partner)
    return _partner_payload(partner, db)


@router.put("/partners/{partner_id}")
async def update_partner(
    partner_id: int,
    data: PartnerUpdate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db),
):
    _require_lab_admin(current_user)
    partner = db.query(LabPartner).filter(
        LabPartner.id == partner_id,
        LabPartner.hospital_id == current_user.hospital_id,
    ).first()
    if not partner:
        raise HTTPException(status_code=404, detail="Partner lab not found")
    if data.name is not None:
        partner.name = data.name.strip()
    for field in ("contact_person", "phone", "email", "address", "partner_role", "notes", "is_active"):
        val = getattr(data, field)
        if val is not None:
            setattr(partner, field, val)
    if data.default_rate_card_id is not None:
        card = db.query(LabRateCard).filter(
            LabRateCard.id == data.default_rate_card_id,
            LabRateCard.hospital_id == current_user.hospital_id,
        ).first()
        if not card:
            raise HTTPException(status_code=400, detail="Unknown rate card")
        partner.default_rate_card_id = data.default_rate_card_id
    db.commit()
    db.refresh(partner)
    return _partner_payload(partner, db)


@router.post("/orders/receive-in", response_model=List[OrderResponse])
async def receive_in_orders(
    data: ReceiveInBooking,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db),
):
    """Register samples sent by a partner lab. We process them and bill the partner."""
    _require_lab_admin(current_user)
    from app.services.lab_rates import _active_partner, resolve_receive_in_pricing

    partner = _active_partner(db, current_user.hospital_id, data.partner_id)
    patient = db.query(Patient).filter(
        Patient.id == data.patient_id,
        Patient.hospital_id == current_user.hospital_id,
    ).first()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    if not data.force:
        duplicates = _check_duplicate_orders(db, data.patient_id, data.test_ids)
        if duplicates:
            raise HTTPException(status_code=409, detail={"message": "Duplicate orders found", "duplicates": duplicates})

    now = datetime.now()
    sample_id = _generate_sample_id(db)
    orders = []
    for test_id in data.test_ids:
        test = db.query(LabTest).filter(
            LabTest.id == test_id,
            LabTest.hospital_id == current_user.hospital_id,
            LabTest.is_active == True,
        ).first()
        if not test:
            raise HTTPException(status_code=404, detail=f"Test ID {test_id} not found")
        pricing = resolve_receive_in_pricing(
            db, current_user.hospital_id, test, partner,
            rate_card_id=data.rate_card_id,
            partner_reference=data.partner_reference,
        )
        order = PatientLabOrder(
            order_number=f"LAB-{str(uuid.uuid4())[:8].upper()}",
            patient_id=patient.id,
            test_id=test.id,
            priority=data.priority,
            notes=data.notes,
            status="collected",
            order_date=now,
            collection_date=now,
            sample_id=sample_id,
            payment_status="pending",
            **pricing,
        )
        db.add(order)
        orders.append(order)
    db.flush()
    for order in orders:
        ensure_sample_ean13_for_order(db, order, current_user.hospital_id)
    db.commit()
    try:
        log_action(
            db, current_user, "receive_in_lab_orders", "lab", "LabOrder",
            orders[0].id if orders else None,
            f"Received {len(orders)} test(s) from {partner.name}",
            details={"partner_id": partner.id, "patient_id": patient.id, "count": len(orders)},
        )
    except Exception:
        pass
    return _build_order_responses(orders, db)


@router.put("/orders/{order_id}/partner-status")
async def update_partner_status(
    order_id: int,
    data: PartnerStatusUpdate,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db),
):
    """Track a send-out sample: to send, sent, or result received."""
    order = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.id == order_id,
        Patient.hospital_id == current_user.hospital_id,
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.fulfillment != "send_out":
        raise HTTPException(status_code=400, detail="Only send-out orders have a partner dispatch status")
    if data.partner_status == "sent" and order.status == "ordered":
        raise HTTPException(status_code=400, detail="Collect the sample before marking it sent")
    order.partner_status = data.partner_status
    db.commit()
    return _build_order_response(order, db)


@router.get("/partner-orders")
async def list_partner_orders(
    fulfillment: str = Query(..., pattern="^(send_out|receive_in)$"),
    settlement: Optional[str] = Query(None, pattern="^(unsettled|settled)$"),
    partner_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_lab_admin(current_user)
    query = db.query(PatientLabOrder).join(Patient).filter(
        Patient.hospital_id == current_user.hospital_id,
        PatientLabOrder.fulfillment == fulfillment,
        PatientLabOrder.status != "cancelled",
    )
    if settlement:
        query = query.filter(PatientLabOrder.partner_settlement_status == settlement)
    if partner_id:
        query = query.filter(PatientLabOrder.partner_id == partner_id)
    orders = query.order_by(PatientLabOrder.order_date.desc()).limit(300).all()
    rows = []
    order_refs = _prefetch_order_refs(orders, db)
    for order in orders:
        built = _build_order_response(order, db, order_refs)
        amount = float(order.amount or 0)
        partner_cost = float(order.partner_cost or 0) if order.partner_cost is not None else None
        built["margin"] = round(amount - partner_cost, 2) if partner_cost is not None else None
        rows.append(built)
    return rows


@router.post("/partner-orders/settle")
async def settle_partner_orders(
    data: PartnerSettleRequest,
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db),
):
    """Mark send-out payables or receive-in receivables as settled against a partner invoice."""
    _require_lab_admin(current_user)
    orders = db.query(PatientLabOrder).join(Patient).filter(
        PatientLabOrder.id.in_(data.order_ids),
        Patient.hospital_id == current_user.hospital_id,
    ).all()
    if len(orders) != len(set(data.order_ids)):
        raise HTTPException(status_code=404, detail="One or more orders were not found")
    now = datetime.now()
    for order in orders:
        if order.fulfillment not in ("send_out", "receive_in"):
            raise HTTPException(status_code=400, detail=f"{order.order_number} is not a partner order")
        if order.partner_settlement_status == "settled":
            raise HTTPException(status_code=400, detail=f"{order.order_number} is already settled")
        order.partner_settlement_status = "settled"
        order.partner_invoice_ref = (data.invoice_ref or "").strip() or None
        order.partner_settled_at = now
        if order.fulfillment == "receive_in" and order.payment_status != "paid":
            order.payment_status = "partner_settled"
            order.payment_method = "partner"
            order.payment_date = now
    db.commit()
    try:
        log_action(
            db, current_user, "settle_partner_lab_orders", "lab", "LabOrder",
            orders[0].id,
            f"Settled {len(orders)} partner lab order(s)",
            details={"order_ids": [o.id for o in orders], "invoice_ref": data.invoice_ref},
        )
    except Exception:
        pass
    return {"settled": len(orders)}


# ============================================================
# Bulk Import (Excel / CSV)
# ============================================================

_IMPORT_TEST_HEADERS = [
    "test_code", "name", "category", "sample_type", "cost",
    "method", "description", "preparation_instructions", "rate_b",
]
_IMPORT_PARAM_HEADERS = [
    "test_code", "section", "parameter_name", "unit", "method", "field_type",
    "ref_min", "ref_max", "gender", "age_min", "age_max", "description",
    "is_normal", "possible_values", "normal_value", "abnormal_values", "notes",
    "critical_low", "critical_high",
]
_VALID_FIELD_TYPES = {
    "numeric", "tiered_numeric", "less_than", "greater_than",
    "positive_negative", "reactive", "presence_absence", "cloudy_clear",
    "colour", "manual", "text", "select",
}


def _norm_header(h) -> str:
    if h is None:
        return ""
    return str(h).strip().lower().replace(" ", "_")


def _cell_str(v):
    if v is None:
        return None
    s = str(v).strip()
    return s if s != "" else None


def _cell_float(v):
    s = _cell_str(v)
    if s is None:
        return None
    try:
        return float(s)
    except (ValueError, TypeError):
        raise ValueError(f"'{s}' is not a valid number")


def _cell_list(v):
    s = _cell_str(v)
    if s is None:
        return None
    parts = [p.strip() for p in s.split(",") if p.strip()]
    return parts or None


def _cell_bool(v) -> bool:
    s = (_cell_str(v) or "").lower()
    return s in {"1", "true", "yes", "y"}


def _row_is_empty(r) -> bool:
    return not any(c is not None and str(c).strip() != "" for c in r)


def _read_xlsx_sheet(wb, preferred_names, fallback_first=False):
    """Return list of row dicts keyed by normalized header, with 1-based '_row'."""
    lower_map = {name.lower(): name for name in wb.sheetnames}
    ws = None
    for pn in preferred_names:
        if pn.lower() in lower_map:
            ws = wb[lower_map[pn.lower()]]
            break
    if ws is None:
        if fallback_first and wb.sheetnames:
            ws = wb[wb.sheetnames[0]]
        else:
            return []
    rows = list(ws.iter_rows(values_only=True))
    header_idx = next((i for i, r in enumerate(rows) if not _row_is_empty(r)), None)
    if header_idx is None:
        return []
    headers = [_norm_header(c) for c in rows[header_idx]]
    out = []
    for j in range(header_idx + 1, len(rows)):
        r = rows[j]
        if _row_is_empty(r):
            continue
        rowdict = {}
        for k, h in enumerate(headers):
            if not h:
                continue
            rowdict[h] = r[k] if k < len(r) else None
        rowdict["_row"] = j + 1  # 1-based, matches spreadsheet numbering
        out.append(rowdict)
    return out


def _parse_import_xlsx(content: bytes):
    import io
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    test_rows = _read_xlsx_sheet(wb, ["Tests"], fallback_first=True)
    param_rows = _read_xlsx_sheet(wb, ["Parameters"])
    return test_rows, param_rows


def _parse_import_csv(content: bytes):
    """CSV is tests-only (single sheet). Parameters require the .xlsx template."""
    import csv
    import io
    text = content.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    test_rows = []
    for i, raw in enumerate(reader):
        rowdict = {_norm_header(k): v for k, v in raw.items() if k is not None}
        rowdict["_row"] = i + 2  # header is line 1
        test_rows.append(rowdict)
    return test_rows, []


def _build_params_for_test(param_rows_for_test, errors):
    """Collapse parameter rows into parameter dicts; rows sharing a
    parameter_name accumulate multiple reference_ranges (in order)."""
    ordered = []
    by_name = {}
    for pr in param_rows_for_test:
        pname = _cell_str(pr.get("parameter_name"))
        rownum = pr.get("_row", 0)
        if not pname:
            errors.append(ImportRowError(sheet="Parameters", row=rownum, message="Missing parameter_name"))
            continue
        key = pname.lower()
        if key not in by_name:
            field_type = (_cell_str(pr.get("field_type")) or "numeric").lower()
            if field_type not in _VALID_FIELD_TYPES:
                errors.append(ImportRowError(
                    sheet="Parameters", row=rownum,
                    message=f"Invalid field_type '{field_type}' for '{pname}' — using 'numeric'",
                ))
                field_type = "numeric"
            by_name[key] = {
                "name": pname,
                "unit": _cell_str(pr.get("unit")),
                "method": _cell_str(pr.get("method")),
                "section": _cell_str(pr.get("section")),
                "field_type": field_type,
                "possible_values": _cell_list(pr.get("possible_values")),
                "normal_value": _cell_str(pr.get("normal_value")),
                "abnormal_values": _cell_list(pr.get("abnormal_values")),
                "notes": _cell_str(pr.get("notes")),
                "reference_ranges": [],
            }
            try:
                by_name[key]["critical_low"] = _cell_float(pr.get("critical_low"))
                by_name[key]["critical_high"] = _cell_float(pr.get("critical_high"))
            except ValueError as e:
                errors.append(ImportRowError(sheet="Parameters", row=rownum, message=f"{pname}: {e}"))
                by_name[key]["critical_low"] = None
                by_name[key]["critical_high"] = None
            ordered.append(key)
        entry = by_name[key]
        try:
            rmin = _cell_float(pr.get("ref_min"))
            rmax = _cell_float(pr.get("ref_max"))
            age_min = _cell_float(pr.get("age_min"))
            age_max = _cell_float(pr.get("age_max"))
        except ValueError as e:
            errors.append(ImportRowError(sheet="Parameters", row=rownum, message=f"{pname}: {e}"))
            continue
        gender = (_cell_str(pr.get("gender")) or "common").lower()
        desc = _cell_str(pr.get("description"))
        if rmin is not None or rmax is not None or desc:
            entry["reference_ranges"].append({
                "min": rmin, "max": rmax, "gender": gender,
                "age_min": age_min, "age_max": age_max,
                "description": desc or "",
                "is_normal": _cell_bool(pr.get("is_normal")),
            })
    result = []
    for key in ordered:
        e = by_name[key]
        if not e["reference_ranges"]:
            e["reference_ranges"] = None
        result.append(e)
    return result


@router.get("/tests/import/template")
async def download_import_template(
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db),
):
    """Download a ready-to-fill .xlsx template (Tests + Parameters sheets)."""
    _require_lab_admin(current_user)
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Tests"
    ws.append(_IMPORT_TEST_HEADERS)
    ws.append(["CBC", "Complete Blood Count", "Hematology", "Blood (EDTA)", 300,
               "Automated Analyzer", "Full blood count", "None"])
    ws.append(["LFT", "Liver Function Test", "Biochemistry", "Blood (Serum)", 600,
               "Colorimetric", "Liver panel", "Fasting 8-12 hours"])

    ws2 = wb.create_sheet("Parameters")
    ws2.append(_IMPORT_PARAM_HEADERS)
    ws2.append(["CBC", "", "Hemoglobin", "g/dL", "", "numeric", 13, 17, "male", "", "",
                "", False, "", "", "", "", "", ""])
    ws2.append(["CBC", "", "Hemoglobin", "g/dL", "", "numeric", 12, 15, "female", "", "",
                "", False, "", "", "", "", "", ""])
    ws2.append(["LFT", "", "SGPT (ALT)", "U/L", "", "numeric", 7, 56, "common", "", "",
                "", False, "", "", "", "", "", ""])

    ws3 = wb.create_sheet("Instructions")
    notes = [
        [f"{display_name()} — Lab Test Import Template"],
        [""],
        ["Fill the 'Tests' sheet — one row per test."],
        ["  Required columns: test_code, name, category, cost."],
        ["  Optional column rate_b: second selling price. Blank copies cost (Rate A)."],
        ["  Categories and sample types are created automatically if they don't exist."],
        [""],
        ["Fill the 'Parameters' sheet (optional) — one row per reference range."],
        ["  Link to a test using the same test_code."],
        ["  Repeat parameter_name on multiple rows to add several reference ranges"],
        ["  (e.g. one row per gender or age band)."],
        [""],
        ["gender values: male, female, common"],
        ["field_type values: " + ", ".join(sorted(_VALID_FIELD_TYPES))],
        ["is_normal values: true or false (used by tiered_numeric ranges)"],
        ["possible_values / abnormal_values: comma-separated (e.g. Positive, Negative)"],
    ]
    for row in notes:
        ws3.append(row)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=lab_tests_import_template.xlsx"},
    )


@router.get("/tests/import/sample-csv")
async def download_import_sample_csv(
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db),
):
    """Download a sample CSV (tests only) that can be imported as-is."""
    _require_lab_admin(current_user)
    import csv
    import io
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(_IMPORT_TEST_HEADERS)
    writer.writerow(["CBC", "Complete Blood Count", "Hematology", "Blood (EDTA)", "300",
                     "Automated Analyzer", "Full blood count", "None"])
    writer.writerow(["LFT", "Liver Function Test", "Biochemistry", "Blood (Serum)", "600",
                     "Colorimetric", "Liver panel", "Fasting 8-12 hours"])
    writer.writerow(["RFT", "Renal Function Test", "Biochemistry", "Blood (Serum)", "550",
                     "Colorimetric", "Kidney panel", "None"])
    writer.writerow(["TSH", "Thyroid Stimulating Hormone", "Endocrinology", "Blood (Serum)",
                     "400", "CLIA", "Thyroid screen", "None"])
    data = buf.getvalue().encode("utf-8-sig")
    return StreamingResponse(
        io.BytesIO(data),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=lab_tests_sample.csv"},
    )


@router.post("/tests/import", response_model=ImportSummary)
async def import_tests(
    file: UploadFile = File(...),
    dry_run: bool = Form(False),
    on_duplicate: str = Form("skip"),
    current_user: User = Depends(require_permission(Modules.LAB, "write")),
    db: Session = Depends(get_db),
):
    """Bulk-import lab tests (and optional parameters) from .xlsx or .csv.

    - Auto-creates missing categories and sample types.
    - Validates each row; valid rows import while invalid rows are reported.
    - ``dry_run=True`` validates and previews without writing anything.
    - ``on_duplicate`` = ``skip`` (default) or ``update`` for existing test_code.
    """
    _require_lab_admin(current_user)
    if on_duplicate not in ("skip", "update"):
        on_duplicate = "skip"

    filename = (file.filename or "").lower()
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    try:
        if filename.endswith(".csv"):
            test_rows, param_rows = _parse_import_csv(content)
        elif filename.endswith(".xlsx"):
            test_rows, param_rows = _parse_import_xlsx(content)
        else:
            raise HTTPException(status_code=400, detail="Unsupported file type. Upload a .xlsx or .csv file.")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not read file: {e}")

    hospital_id = current_user.hospital_id
    categories = {
        c.name.strip().lower(): c
        for c in db.query(LabTestCategory).filter(LabTestCategory.hospital_id == hospital_id).all()
    }
    sample_types = {
        s.name.strip().lower(): s
        for s in db.query(SampleType).filter(SampleType.hospital_id == hospital_id).all()
    }

    # Group parameter rows by test_code (case-insensitive)
    params_by_test = {}
    for pr in param_rows:
        tc = _cell_str(pr.get("test_code"))
        if not tc or tc.startswith("#"):
            continue
        params_by_test.setdefault(tc.lower(), []).append(pr)

    errors: List[ImportRowError] = []
    preview: List[ImportPreviewRow] = []
    categories_created: List[str] = []
    sample_types_created: List[str] = []
    created = updated = skipped = 0
    total_rows = 0

    for tr in test_rows:
        rownum = tr.get("_row", 0)
        test_code = _cell_str(tr.get("test_code"))
        if not test_code or test_code.startswith("#"):
            continue
        total_rows += 1

        name = _cell_str(tr.get("name"))
        cat_name = _cell_str(tr.get("category"))
        row_errs = []
        if not name:
            row_errs.append("Missing test name")
        if not cat_name:
            row_errs.append("Missing category")
        cost = 0.0
        try:
            parsed_cost = _cell_float(tr.get("cost"))
            if parsed_cost is not None:
                cost = parsed_cost
        except ValueError:
            row_errs.append("Cost must be a number")
        if cost < 0:
            row_errs.append("Cost cannot be negative")
        rate_b = None
        if _cell_str(tr.get("rate_b")):
            try:
                rate_b = _cell_float(tr.get("rate_b"))
            except ValueError:
                row_errs.append("Rate B must be a number")
        if rate_b is not None and rate_b < 0:
            row_errs.append("Rate B cannot be negative")

        if row_errs:
            msg = "; ".join(row_errs)
            errors.append(ImportRowError(sheet="Tests", row=rownum, message=msg))
            preview.append(ImportPreviewRow(
                row=rownum, test_code=test_code, name=name or "",
                category=cat_name, status="error", message=msg,
            ))
            continue

        existing = db.query(LabTest).filter(
            LabTest.test_code == test_code,
            LabTest.hospital_id == hospital_id,
        ).first()
        # Active duplicates honor on_duplicate=skip. Inactive rows are always
        # eligible for reactivation/update so delete+reimport works.
        if existing and existing.is_active and on_duplicate == "skip":
            skipped += 1
            preview.append(ImportPreviewRow(
                row=rownum, test_code=test_code, name=name, category=cat_name,
                status="skip", message="Test code already exists",
            ))
            continue

        # Resolve / auto-create category
        cat = categories.get(cat_name.lower())
        if not cat:
            cat = LabTestCategory(name=cat_name, hospital_id=hospital_id)
            db.add(cat)
            db.flush()
            categories[cat_name.lower()] = cat
            categories_created.append(cat_name)

        # Resolve / auto-create sample type
        st_name = _cell_str(tr.get("sample_type"))
        st = None
        if st_name:
            st = sample_types.get(st_name.lower())
            if not st:
                st = SampleType(name=st_name, hospital_id=hospital_id)
                db.add(st)
                db.flush()
                sample_types[st_name.lower()] = st
                sample_types_created.append(st_name)

        p_list = _build_params_for_test(params_by_test.get(test_code.lower(), []), errors)

        if existing:  # active+update, or inactive reactivation
            existing.is_active = True
            existing.name = name
            existing.description = _cell_str(tr.get("description"))
            existing.category_id = cat.id
            existing.cost = cost
            existing.method = _cell_str(tr.get("method"))
            existing.preparation_instructions = _cell_str(tr.get("preparation_instructions"))
            if st:
                existing.sample_type_id = st.id
                existing.sample_type = st.name
            if p_list:
                db.query(LabTestParameter).filter(LabTestParameter.test_id == existing.id).delete()
                for i, p in enumerate(p_list):
                    db.add(_create_seed_parameter(existing.id, p, i))
            from app.services.lab_rates import save_test_rates
            save_test_rates(db, existing, cost, rate_b, update_b=rate_b is not None)
            updated += 1
            preview.append(ImportPreviewRow(
                row=rownum, test_code=test_code, name=name, category=cat_name,
                status="update", parameter_count=len(p_list),
            ))
        else:
            test = LabTest(
                test_code=test_code, name=name, description=_cell_str(tr.get("description")),
                category_id=cat.id, cost=cost,
                sample_type=(st.name if st else None),
                sample_type_id=(st.id if st else None),
                method=_cell_str(tr.get("method")),
                preparation_instructions=_cell_str(tr.get("preparation_instructions")),
                hospital_id=hospital_id,
            )
            db.add(test)
            db.flush()
            for i, p in enumerate(p_list):
                db.add(_create_seed_parameter(test.id, p, i))
            from app.services.lab_rates import save_test_rates
            save_test_rates(db, test, cost, rate_b, update_b=True)
            created += 1
            preview.append(ImportPreviewRow(
                row=rownum, test_code=test_code, name=name, category=cat_name,
                status="new", parameter_count=len(p_list),
            ))

    if dry_run:
        db.rollback()
    else:
        db.commit()
        try:
            from app.services.audit_service import log_action
            log_action(
                db, current_user, "import_lab_tests", "lab", "LabTest", None,
                description=f"Imported lab tests: {created} created, {updated} updated, {skipped} skipped",
                details={"created": created, "updated": updated, "skipped": skipped,
                         "categories_created": categories_created,
                         "sample_types_created": sample_types_created},
            )
        except Exception:
            pass

    return ImportSummary(
        dry_run=dry_run,
        total_rows=total_rows,
        created=created,
        updated=updated,
        skipped=skipped,
        error_count=len(errors),
        categories_created=categories_created,
        sample_types_created=sample_types_created,
        errors=errors,
        preview=preview,
    )


def _export_list_cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v).strip() for v in value if v is not None and str(v).strip())
    return str(value).strip()


def _export_reference_ranges(param: LabTestParameter) -> list:
    """Return ranges in import format, including legacy-only parameters."""
    raw = param.reference_ranges
    if isinstance(raw, list) and raw:
        ranges = []
        for row in raw:
            if not isinstance(row, dict):
                continue
            ranges.append({
                "min": row.get("min"),
                "max": row.get("max"),
                "gender": row.get("gender") or "common",
                "age_min": row.get("age_min"),
                "age_max": row.get("age_max"),
                "description": row.get("description") or "",
                "is_normal": bool(row.get("is_normal", False)),
            })
        if ranges:
            return ranges

    ranges = []
    legacy_ranges = [
        ("male", param.reference_min_male, param.reference_max_male, None, None),
        ("female", param.reference_min_female, param.reference_max_female, None, None),
        ("common", param.reference_min_default, param.reference_max_default, None, None),
        ("common", param.reference_min_child, param.reference_max_child, 0, 12),
    ]
    for gender, minimum, maximum, age_min, age_max in legacy_ranges:
        if minimum is not None or maximum is not None:
            ranges.append({
                "min": minimum,
                "max": maximum,
                "gender": gender,
                "age_min": age_min,
                "age_max": age_max,
                "description": "Child" if age_max == 12 else "",
                "is_normal": False,
            })
    return ranges


@router.get("/tests/export/xlsx")
async def export_tests_xlsx(
    current_user: User = Depends(require_permission(Modules.LAB, "read")),
    db: Session = Depends(get_db),
):
    """Export active lab tests in the same workbook format accepted by import."""
    _require_lab_admin(current_user)
    import io
    import openpyxl

    try:
        tests = (
            db.query(LabTest)
            .filter(
                LabTest.hospital_id == current_user.hospital_id,
                LabTest.is_active == True,
            )
            .order_by(LabTest.name)
            .all()
        )

        wb = openpyxl.Workbook()
        tests_sheet = wb.active
        tests_sheet.title = "Tests"
        tests_sheet.append(_IMPORT_TEST_HEADERS)

        params_sheet = wb.create_sheet("Parameters")
        params_sheet.append(_IMPORT_PARAM_HEADERS)

        from app.services.lab_rates import ensure_rate_cards, rates_for_test
        cards = ensure_rate_cards(db, current_user.hospital_id)
        for test in tests:
            category = db.query(LabTestCategory).filter(
                LabTestCategory.id == test.category_id
            ).first()
            sample_type = db.query(SampleType).filter(
                SampleType.id == test.sample_type_id
            ).first() if test.sample_type_id else None
            rates = rates_for_test(db, test, cards)
            rate_b_amount = next((r["amount"] for r in rates if r["code"] == "B"), test.cost or 0)
            tests_sheet.append([
                test.test_code,
                test.name,
                category.name if category else "",
                sample_type.name if sample_type else (test.sample_type or ""),
                test.cost if test.cost is not None else 0,
                test.method or "",
                test.description or "",
                test.preparation_instructions or "",
                rate_b_amount,
            ])

            parameters = (
                db.query(LabTestParameter)
                .filter(
                    LabTestParameter.test_id == test.id,
                    LabTestParameter.is_active == True,
                )
                .order_by(LabTestParameter.display_order, LabTestParameter.id)
                .all()
            )
            for param in parameters:
                ranges = _export_reference_ranges(param) or [{}]
                for reference_range in ranges:
                    params_sheet.append([
                        test.test_code,
                        param.section or "",
                        param.parameter_name,
                        param.unit or "",
                        param.method or "",
                        param.field_type or "numeric",
                        reference_range.get("min"),
                        reference_range.get("max"),
                        reference_range.get("gender") or "common",
                        reference_range.get("age_min"),
                        reference_range.get("age_max"),
                        reference_range.get("description") or "",
                        bool(reference_range.get("is_normal", False)),
                        _export_list_cell(param.possible_values),
                        param.normal_value or "",
                        _export_list_cell(param.abnormal_values),
                        param.notes or "",
                        param.critical_low,
                        param.critical_high,
                    ])

        for sheet in (tests_sheet, params_sheet):
            sheet.freeze_panes = "A2"
            if sheet.max_row >= 1 and sheet.max_column >= 1:
                sheet.auto_filter.ref = sheet.dimensions

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=lab_tests_export.xlsx"},
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Export failed: {e}")

