"""Pharmacy module routes.

Prefix: /api/pharmacy

This router is the home for the full pharmacy workflow:
catalog (companies/suppliers/salts/racks/uoms/categories/medicines/HSN),
inventory (batches + ledger + alerts), procurement, POS sales,
Rx-linked dispensing, and reports.

Section A bootstraps the router and health check.
Section B adds catalog + master data CRUD.
"""
from typing import List, Optional

import io
import re

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import String, cast, func as sa_func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app.models.hospital import Hospital
from app.utils.pdf_service import pdf_service

from config.database import get_db
from app.utils.pdf_settings import pdf_gen_kwargs, get_pharmacy_label_settings
from app.services.barcode_service import (
    assign_batch_barcode,
    barcode_exists_for_medicine,
    normalize_scanned_barcode,
    resolve_medicine_barcode,
)
from app.utils.label_pdf_service import (
    LabelLayoutConfig,
    build_label_html,
    build_label_pdf,
    layout_overrides_from_params,
    merge_label_layout,
)
from fastapi.responses import HTMLResponse

_LABEL_PDF_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate",
    "Pragma": "no-cache",
    "X-Label-Layout-Version": "barcode-fit-v5",
}
_LABEL_HTML_HEADERS = {
    **_LABEL_PDF_HEADERS,
    "Content-Type": "text/html; charset=utf-8",
}
from app.models.user import User
from datetime import date, datetime, timedelta

from app.services import pharmacy_margin as _margin
from app.services import service_payments as _svc_pay
from app.services.service_payments import ServicePaymentIn
from app.models.pharmacy import (
    MedicineCategory,
    Medicine,
    PharmacyCompany,
    PharmacySupplier,
    PharmacySalt,
    PharmacyRack,
    PharmacyUoM,
    PharmacyHSN,
    PharmacyInventory,
    PharmacyStockLedger,
    PharmacyStockAdjustment,
    PharmacyPurchase,
    PharmacyPurchaseItem,
    PharmacySale,
    PharmacySaleItem,
    PharmacySaleReturn,
    PharmacyStore,
    PharmacyTransferItem,
    Prescription,
    PrescriptionItem,
)
from app.utils.auth import Modules
from app.utils.dependencies import (
    get_current_user, require_feature_permission, require_feature_permission_any, user_has_feature_permission,
)
from app.services.audit_service import log_action
from app.services.pharmacy_store_service import (
    resolve_store_id,
    resolve_report_store_filter,
    get_master_store_id,
    sum_store_stock,
    sum_store_stock_bulk,
)
from app.services.pharmacy_stock import (
    net_sold_qty_for_batch,
    credit_batch_stock,
    sale_has_sale_ledger_rows,
)
from app.utils.supplier_account_groups import (
    DEFAULT_ACCOUNT_GROUP, MAX_ACCOUNT_GROUP_LENGTH, STANDARD_ACCOUNT_GROUPS,
    account_group_key, normalize_account_group,
)
from app.utils.purchase_gst import (
    GST_NONE, normalized_line_pcts, purchase_line_gst, purchase_treatment, supplier_gst_treatment,
)
from app.utils.pharmacy_pricing import (
    medicine_sale_rate,
    is_free_text_medicine,
    resolve_pos_sale_line,
    combined_base_qty,
    format_sale_qty_display,
    tab_sale_rate,
    strip_sale_rate,
    apply_cost_pcs_from_mrp,
    apply_medicine_price_rounding,
    round_money,
    compute_line_tax,
    line_gross_before_discount,
    line_subtotal_before_tax,
    normalize_tabs_to_strips,
    pricing_source,
)


router = APIRouter()

from app.routes.pharmacy_stores import router as _stores_router  # noqa: E402
router.include_router(_stores_router)

from app.routes.pharmacy_import import router as _import_router  # noqa: E402
router.include_router(_import_router)

from app.routes.pharmacy_returns import router as _returns_router  # noqa: E402
router.include_router(_returns_router)

from app.routes.pharmacy_h1_register import router as _h1_register_router  # noqa: E402
router.include_router(_h1_register_router)

from app.routes.pharmacy_rate_adjust import (  # noqa: E402
    router as _rate_adjust_router,
    can_adjust_sale_rate,
    RATE_ADJUST_DENIED,
)
router.include_router(_rate_adjust_router)


# ============================================================================
# Health
# ============================================================================

@router.get("/health")
async def pharmacy_health(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Liveness probe — confirms the pharmacy router is mounted and authed."""
    return {
        "status": "ok",
        "module": Modules.PHARMACY,
        "user": current_user.username,
    }


def _normalize_rate_tier(value: Optional[str], default: str = "A") -> str:
    tier = (value or default).strip().upper()
    return tier if tier in ("A", "B") else default


def _as_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _normalize_tax_mode(value: Optional[str], default: str = "inclusive") -> str:
    mode = (value or default).strip().lower()
    return mode if mode in ("inclusive", "exclusive") else default


@router.get("/pos-settings")
def get_pos_settings(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission_any(
        Modules.PHARMACY,
        "create_sale", "edit_sale", "view_sales",
        "create_purchase", "edit_purchase", "view_purchases",
        "set_rates",
    )),
):
    """Pharmacy counter defaults (rates + tax modes).

    When `use_default_rate_tiers` is true, POS applies cash/credit defaults and
    skips the Rate A/B picker after batch select. Tax mode defaults seed the
    Sales / Purchase dropdowns. Maintained under Pharmacy → Setup.
    """
    from app.models.permissions import HospitalSettings

    rows = db.query(HospitalSettings).filter(
        HospitalSettings.setting_category == "pharmacy_config",
        HospitalSettings.setting_key.in_([
            "use_default_rate_tiers",
            "default_rate_tier_cash",
            "default_rate_tier_credit",
            "default_tax_mode_sales",
            "default_tax_mode_purchase",
        ]),
    ).all()
    cfg = {s.setting_key: s.setting_value for s in rows}
    return {
        "use_default_rate_tiers": _as_bool(cfg.get("use_default_rate_tiers"), False),
        "default_rate_tier_cash": _normalize_rate_tier(cfg.get("default_rate_tier_cash")),
        "default_rate_tier_credit": _normalize_rate_tier(cfg.get("default_rate_tier_credit")),
        # Preserve historical hardcodes when unset
        "default_tax_mode_sales": _normalize_tax_mode(cfg.get("default_tax_mode_sales"), "inclusive"),
        "default_tax_mode_purchase": _normalize_tax_mode(cfg.get("default_tax_mode_purchase"), "exclusive"),
    }


class PosSettingsUpdate(BaseModel):
    use_default_rate_tiers: bool = False
    default_rate_tier_cash: str = "A"
    default_rate_tier_credit: str = "A"
    default_tax_mode_sales: str = "inclusive"
    default_tax_mode_purchase: str = "exclusive"

    @field_validator("default_rate_tier_cash", "default_rate_tier_credit")
    @classmethod
    def _tier_a_or_b(cls, v: str) -> str:
        tier = (v or "A").strip().upper()
        if tier not in ("A", "B"):
            raise ValueError("Rate tier must be A or B")
        return tier

    @field_validator("default_tax_mode_sales", "default_tax_mode_purchase")
    @classmethod
    def _tax_incl_or_excl(cls, v: str) -> str:
        mode = (v or "").strip().lower()
        if mode not in ("inclusive", "exclusive"):
            raise ValueError("Tax mode must be inclusive or exclusive")
        return mode


@router.put("/pos-settings")
def update_pos_settings(
    data: PosSettingsUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "set_rates")),
):
    """Update pharmacy POS / purchase defaults (pharmacy admin / set_rates)."""
    from app.models.permissions import HospitalSettings

    updates = {
        "use_default_rate_tiers": "true" if data.use_default_rate_tiers else "false",
        "default_rate_tier_cash": data.default_rate_tier_cash,
        "default_rate_tier_credit": data.default_rate_tier_credit,
        "default_tax_mode_sales": data.default_tax_mode_sales,
        "default_tax_mode_purchase": data.default_tax_mode_purchase,
    }
    for key, value in updates.items():
        existing = db.query(HospitalSettings).filter(
            HospitalSettings.setting_category == "pharmacy_config",
            HospitalSettings.setting_key == key,
        ).first()
        if existing:
            existing.setting_value = value
        else:
            db.add(HospitalSettings(
                setting_category="pharmacy_config",
                setting_key=key,
                setting_value=value,
                setting_type="string",
                created_by=current_user.id,
            ))
    db.commit()
    log_action(
        db=db,
        user=current_user,
        action="update_pharmacy_pos_settings",
        category="pharmacy",
        resource_type="HospitalSettings",
        description=(
            f"POS defaults enabled={data.use_default_rate_tiers} "
            f"cash={data.default_rate_tier_cash} credit={data.default_rate_tier_credit} "
            f"sales_tax={data.default_tax_mode_sales} purchase_tax={data.default_tax_mode_purchase}"
        ),
        details={
            "use_default_rate_tiers": data.use_default_rate_tiers,
            "default_rate_tier_cash": data.default_rate_tier_cash,
            "default_rate_tier_credit": data.default_rate_tier_credit,
            "default_tax_mode_sales": data.default_tax_mode_sales,
            "default_tax_mode_purchase": data.default_tax_mode_purchase,
        },
    )
    return {
        "message": "POS settings saved",
        "use_default_rate_tiers": data.use_default_rate_tiers,
        "default_rate_tier_cash": data.default_rate_tier_cash,
        "default_rate_tier_credit": data.default_rate_tier_credit,
        "default_tax_mode_sales": data.default_tax_mode_sales,
        "default_tax_mode_purchase": data.default_tax_mode_purchase,
    }


# ============================================================================
# Helpers
# ============================================================================

def _user_has_permission(db, user, module: str, permission_name: str) -> bool:
    """Inline check used for in-route conditional gates (e.g. the `void_sale_legacy`
    bypass on the void window). Mirrors require_feature_permission's matching
    rule against RoleModulePermission for any of the user's roles. Returns
    False for any error so callers can fall through to the "deny by default"
    branch.
    """
    try:
        from app.models.permissions import RoleModulePermission
        role_ids = [r.id for r in (getattr(user, "roles", None) or [])]
        if user.role_id and user.role_id not in role_ids:
            role_ids.append(user.role_id)
        for rid in role_ids:
            rp = db.query(RoleModulePermission).filter(
                RoleModulePermission.role_id == rid,
                RoleModulePermission.module_name == module,
            ).first()
            if rp and rp.permissions and permission_name in rp.permissions:
                return True
    except Exception:
        return False
    return False


def _audit(db, user, action, resource_type, resource_id, description, details=None):
    log_action(
        db=db, user=user, action=action,
        category="pharmacy",
        resource_type=resource_type, resource_id=resource_id,
        description=description, details=details,
    )


def _store_label(db: Session, store_id: Optional[int]) -> Optional[str]:
    if not store_id:
        return None
    s = db.query(PharmacyStore).filter(PharmacyStore.id == store_id).first()
    return f"{s.code} — {s.name}" if s else None


def _ensure_active_or_404(obj, what: str):
    if not obj:
        raise HTTPException(status_code=404, detail=f"{what} not found")


def _medicine_code_taken(
    db: Session,
    hospital_id: int,
    medicine_code: str,
    *,
    exclude_id: Optional[int] = None,
) -> bool:
    code = (medicine_code or "").strip()
    if not code:
        return False
    q = db.query(Medicine.id).filter(
        Medicine.hospital_id == hospital_id,
        Medicine.is_active == True,  # noqa: E712
        sa_func.lower(Medicine.medicine_code) == code.lower(),
    )
    if exclude_id is not None:
        q = q.filter(Medicine.id != exclude_id)
    return q.first() is not None


def _code_from_medicine_name(name: str) -> str:
    """Item code from the medicine name: uppercase letters and digits, max 20."""
    base = re.sub(r"[^A-Za-z0-9]", "", (name or "").upper())[:20]
    return base or "ITEM"


def _allocate_medicine_code(
    db: Session,
    hospital_id: int,
    requested: Optional[str],
    name: str,
    *,
    exclude_id: Optional[int] = None,
) -> str:
    """Use the requested code, or build one from the name. Auto codes gain a suffix if taken."""
    requested = (requested or "").strip()[:20]
    derived = _code_from_medicine_name(name)
    auto = (not requested) or (requested.upper() == derived.upper())
    candidate = requested or derived
    if not _medicine_code_taken(db, hospital_id, candidate, exclude_id=exclude_id):
        return candidate
    if not auto:
        raise HTTPException(status_code=400, detail="Medicine code already exists")
    base = derived or "ITEM"
    for n in range(2, 1000):
        suffix = str(n)
        cand = (base[: max(1, 20 - len(suffix))] + suffix)[:20]
        if not _medicine_code_taken(db, hospital_id, cand, exclude_id=exclude_id):
            return cand
    raise HTTPException(status_code=400, detail="Could not generate a unique item code")


def _ensure_unique_medicine_code(
    db: Session,
    hospital_id: int,
    medicine_code: str,
    *,
    exclude_id: Optional[int] = None,
) -> None:
    """Reject duplicate medicine_code per hospital (case-insensitive among active items)."""
    code = (medicine_code or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail="Medicine code is required")
    if _medicine_code_taken(db, hospital_id, code, exclude_id=exclude_id):
        raise HTTPException(status_code=400, detail="Medicine code already exists")


def _ensure_medicine_company(db: Session, hospital_id: int, company_id: Optional[int]) -> None:
    if not company_id:
        raise HTTPException(status_code=400, detail="Company is required")
    row = db.query(PharmacyCompany).filter(
        PharmacyCompany.id == company_id,
        PharmacyCompany.hospital_id == hospital_id,
    ).first()
    if not row or row.is_active is False:
        raise HTTPException(status_code=400, detail="Invalid company")


def _ensure_optional_category(db: Session, hospital_id: int, category_id: Optional[int]) -> None:
    if category_id is None:
        return
    row = db.query(MedicineCategory).filter(
        MedicineCategory.id == category_id,
        MedicineCategory.hospital_id == hospital_id,
    ).first()
    if not row:
        raise HTTPException(status_code=400, detail="Invalid category")


def _assign_medicine_barcode(
    db: Session,
    medicine: Medicine,
    hospital_id: int,
    raw_barcode: Optional[str],
    user: User,
    *,
    is_new: bool,
) -> None:
    try:
        code, source = resolve_medicine_barcode(
            db, hospital_id, raw_barcode, medicine.id, auto_generate=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    changed = medicine.barcode != code
    medicine.barcode = code
    medicine.barcode_source = source
    if is_new or changed:
        _audit(
            db, user,
            "pharmacy_barcode_assigned" if is_new else "pharmacy_barcode_changed",
            "medicine", medicine.id,
            f"Medicine barcode {code} ({source})",
            details={"barcode": code, "source": source},
        )


# ============================================================================
# Categories
# ============================================================================

class CategoryIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    description: Optional[str] = None
    is_active: bool = True


class CategoryOut(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    is_active: bool

    class Config:
        from_attributes = True


@router.get("/categories", response_model=List[CategoryOut])
def list_categories(
    active_only: bool = True,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_catalog")),
):
    q = db.query(MedicineCategory).filter(MedicineCategory.hospital_id == current_user.hospital_id)
    if active_only:
        q = q.filter(MedicineCategory.is_active == True)  # noqa: E712
    return q.order_by(MedicineCategory.name).all()


@router.post("/categories", response_model=CategoryOut, status_code=status.HTTP_201_CREATED)
def create_category(
    data: CategoryIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "manage_categories")),
):
    row = MedicineCategory(
        name=data.name, description=data.description, is_active=data.is_active,
        hospital_id=current_user.hospital_id,
    )
    db.add(row); db.commit(); db.refresh(row)
    _audit(db, current_user, "create_pharmacy_category", "medicine_category", row.id,
           f"Created pharmacy category '{row.name}'")
    return row


@router.put("/categories/{cid}", response_model=CategoryOut)
def update_category(
    cid: int, data: CategoryIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "manage_categories")),
):
    row = db.query(MedicineCategory).filter(
        MedicineCategory.id == cid,
        MedicineCategory.hospital_id == current_user.hospital_id,
    ).first()
    _ensure_active_or_404(row, "Category")
    row.name = data.name
    row.description = data.description
    row.is_active = data.is_active
    db.commit(); db.refresh(row)
    _audit(db, current_user, "update_pharmacy_category", "medicine_category", row.id,
           f"Updated pharmacy category #{row.id}")
    return row


@router.delete("/categories/{cid}", status_code=204)
def delete_category(
    cid: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "manage_categories")),
):
    row = db.query(MedicineCategory).filter(
        MedicineCategory.id == cid,
        MedicineCategory.hospital_id == current_user.hospital_id,
    ).first()
    _ensure_active_or_404(row, "Category")
    row.is_active = False
    db.commit()
    _audit(db, current_user, "delete_pharmacy_category", "medicine_category", row.id,
           f"Soft-deleted pharmacy category #{row.id}")
    return None


# ============================================================================
# Generic "simple master" CRUD pattern
# ----------------------------------------------------------------------------
# Companies / Suppliers / Salts / Racks / UoMs each have near-identical CRUD.
# We define a small builder per master to avoid hand-repeating ~25 lines × 5.
# ============================================================================

class CompanyIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=150)
    contact: Optional[str] = None
    is_active: bool = True

class CompanyOut(CompanyIn):
    id: int
    class Config: from_attributes = True


class SupplierIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=150)

    # Accounting
    station: Optional[str] = None
    account_group: str = Field(DEFAULT_ACCOUNT_GROUP, max_length=MAX_ACCOUNT_GROUP_LENGTH)
    balancing_method: str = "bill_by_bill"
    opening_balance: float = 0.0
    opening_balance_dr_cr: str = Field("Dr", pattern="^(Dr|Cr)$")
    hold_payment: bool = False
    hold_payment_pct: float = 0.0
    ledger_date: Optional[date] = None
    freeze_upto: Optional[date] = None

    # Contact
    contact_person: Optional[str] = None
    designation: Optional[str] = None
    phone_office: Optional[str] = None
    phone_residence: Optional[str] = None
    mobile: Optional[str] = None
    phone: Optional[str] = None  # legacy
    fax: Optional[str] = None
    email: Optional[str] = None
    website: Optional[str] = None

    # Address
    mail_to: Optional[str] = None
    address: Optional[str] = None
    pin_code: Optional[str] = None
    state: Optional[str] = None
    state_code: Optional[str] = None
    country: str = "India"

    # GST
    gst_heading: str = "local"
    gstin: Optional[str] = None  # legacy
    gstin_no: Optional[str] = None
    gstin_date: Optional[date] = None

    # Licenses
    dl_number: Optional[str] = None
    dl_expiry: Optional[date] = None
    vat_number: Optional[str] = None
    vat_expiry: Optional[date] = None
    st_number: Optional[str] = None
    st_expiry: Optional[date] = None
    food_license_no: Optional[str] = None
    food_license_expiry: Optional[date] = None
    extra_license_no: Optional[str] = None
    extra_license_expiry: Optional[date] = None
    pan_number: Optional[str] = None

    # Misc
    narco_sch_h_billing: str = "allow_all"
    bill_import: str = "mobile"
    ledger_category: str = "OTHERS"
    ledger_type: str = "registered"
    color_tag: str = "normal"
    is_hidden: bool = False
    is_active: bool = True

    @field_validator("account_group", mode="before")
    @classmethod
    def _normalize_account_group(cls, v):
        return normalize_account_group(v) if v is None or isinstance(v, str) else v


class SupplierOut(SupplierIn):
    id: int
    account_group: str = DEFAULT_ACCOUNT_GROUP  # no length limit when reading old rows
    class Config: from_attributes = True


class SupplierAccountGroupOut(BaseModel):
    name: str
    is_standard: bool
    supplier_count: int


class SaltIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=150)
    description: Optional[str] = None
    is_active: bool = True

class SaltOut(SaltIn):
    id: int
    class Config: from_attributes = True


class RackIn(BaseModel):
    code: str = Field(..., min_length=1, max_length=30)
    location: Optional[str] = None
    description: Optional[str] = None
    is_active: bool = True

class RackOut(RackIn):
    id: int
    class Config: from_attributes = True


class UoMIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=50)
    abbreviation: Optional[str] = None
    decimal_supported: bool = False
    is_active: bool = True

class UoMOut(UoMIn):
    id: int
    class Config: from_attributes = True


def _register_master_crud(
    *, path: str, model, schema_in, schema_out, perm_key: str, label: str,
    order_col,
):
    """Attach list/create/update/delete endpoints for a simple master table."""

    @router.get(path, response_model=List[schema_out], name=f"list_{label}")
    def _list(
        active_only: bool = True,
        db: Session = Depends(get_db),
        current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_catalog")),
    ):
        q = db.query(model).filter(model.hospital_id == current_user.hospital_id)
        if active_only:
            q = q.filter(model.is_active == True)  # noqa: E712
        return q.order_by(order_col).all()

    @router.post(path, response_model=schema_out, status_code=201, name=f"create_{label}")
    def _create(
        data: schema_in,
        db: Session = Depends(get_db),
        current_user: User = Depends(require_feature_permission(Modules.PHARMACY, perm_key)),
    ):
        payload = data.model_dump()
        row = model(hospital_id=current_user.hospital_id, **payload)
        db.add(row); db.commit(); db.refresh(row)
        _audit(db, current_user, f"create_{label}", label, row.id,
               f"Created {label} #{row.id}")
        return row

    @router.put(path + "/{rid}", response_model=schema_out, name=f"update_{label}")
    def _update(
        rid: int, data: schema_in,
        db: Session = Depends(get_db),
        current_user: User = Depends(require_feature_permission(Modules.PHARMACY, perm_key)),
    ):
        row = db.query(model).filter(
            model.id == rid, model.hospital_id == current_user.hospital_id,
        ).first()
        _ensure_active_or_404(row, label)
        for k, v in data.model_dump().items():
            setattr(row, k, v)
        db.commit(); db.refresh(row)
        _audit(db, current_user, f"update_{label}", label, row.id,
               f"Updated {label} #{row.id}")
        return row

    @router.delete(path + "/{rid}", status_code=204, name=f"delete_{label}")
    def _delete(
        rid: int,
        db: Session = Depends(get_db),
        current_user: User = Depends(require_feature_permission(Modules.PHARMACY, perm_key)),
    ):
        row = db.query(model).filter(
            model.id == rid, model.hospital_id == current_user.hospital_id,
        ).first()
        _ensure_active_or_404(row, label)
        row.is_active = False
        db.commit()
        _audit(db, current_user, f"delete_{label}", label, row.id,
               f"Soft-deleted {label} #{row.id}")
        return None


_register_master_crud(
    path="/companies", model=PharmacyCompany,
    schema_in=CompanyIn, schema_out=CompanyOut,
    perm_key="manage_companies", label="pharmacy_company",
    order_col=PharmacyCompany.name,
)
_register_master_crud(
    path="/suppliers", model=PharmacySupplier,
    schema_in=SupplierIn, schema_out=SupplierOut,
    perm_key="manage_suppliers", label="pharmacy_supplier",
    order_col=PharmacySupplier.name,
)


@router.get("/suppliers/account-groups", response_model=List[SupplierAccountGroupOut])
def list_supplier_account_groups(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_catalog")),
):
    """Standard account groups plus any custom ones in use, with active supplier counts."""
    groups = {
        account_group_key(name): {"name": name, "is_standard": True, "supplier_count": 0}
        for name in STANDARD_ACCOUNT_GROUPS
    }
    rows = db.query(PharmacySupplier.account_group, PharmacySupplier.is_active).filter(
        PharmacySupplier.hospital_id == current_user.hospital_id,
    ).order_by(PharmacySupplier.id).all()
    for raw, is_active in rows:
        entry = groups.setdefault(account_group_key(raw), {
            "name": normalize_account_group(raw), "is_standard": False, "supplier_count": 0,
        })
        if is_active:
            entry["supplier_count"] += 1
    # Standard groups keep their fixed order; custom ones follow alphabetically.
    standard = [g for g in groups.values() if g["is_standard"]]
    custom = sorted((g for g in groups.values() if not g["is_standard"]), key=lambda g: g["name"].casefold())
    return standard + custom


_register_master_crud(
    path="/salts", model=PharmacySalt,
    schema_in=SaltIn, schema_out=SaltOut,
    perm_key="manage_salts", label="pharmacy_salt",
    order_col=PharmacySalt.name,
)
_register_master_crud(
    path="/racks", model=PharmacyRack,
    schema_in=RackIn, schema_out=RackOut,
    perm_key="manage_racks", label="pharmacy_rack",
    order_col=PharmacyRack.code,
)
_register_master_crud(
    path="/uoms", model=PharmacyUoM,
    schema_in=UoMIn, schema_out=UoMOut,
    perm_key="manage_uoms", label="pharmacy_uom",
    order_col=PharmacyUoM.name,
)


# ============================================================================
# Medicines
# ============================================================================

class MedicineIn(BaseModel):
    medicine_code: Optional[str] = Field(None, max_length=20)
    name: str = Field(..., min_length=1, max_length=200)
    generic_name: Optional[str] = None
    manufacturer: Optional[str] = None  # legacy free-text
    category_id: Optional[int] = None
    dosage_form: Optional[str] = None
    strength: Optional[str] = None
    unit_price: float = 0.0  # legacy alias of rate_a

    # Pricing block (Section C)
    mrp: float = 0.0
    purchase_rate: float = 0.0
    rate_a: float = 0.0
    rate_b: float = 0.0
    cost_pcs: float = 0.0
    default_discount_pct: float = 0.0
    hsn_id: Optional[int] = None

    description: Optional[str] = None
    side_effects: Optional[str] = None
    contraindications: Optional[str] = None
    storage_conditions: Optional[str] = None

    is_active: bool = True
    is_hidden: bool = False
    requires_prescription: bool = True

    # Regulatory flags
    is_narcotic: bool = False
    is_high_alert: bool = False
    is_schedule_h: bool = False
    is_schedule_h1: bool = False
    is_tramadol: bool = False
    is_controlled: bool = False
    item_discount_pct: float = 0.0

    # Catalog metadata
    barcode: Optional[str] = None
    packaging: Optional[str] = None
    decimal_supported: bool = False
    strip_conversion_factor: int = Field(1, ge=1)
    rate_unit: str = Field("tablet", pattern="^(tablet|strip)$")

    # Master FKs — company is required on create/update; category is optional.
    company_id: int
    rack_id: Optional[int] = None
    salt_id: Optional[int] = None
    uom_id: Optional[int] = None

    # Stock thresholds (Section D)
    min_qty: int = 0
    max_qty: int = 0
    reorder_qty: int = 0

    @field_validator(
        "unit_price", "mrp", "purchase_rate", "rate_a", "rate_b", "cost_pcs",
        "default_discount_pct", "item_discount_pct", mode="before",
    )
    @classmethod
    def _round_money_fields(cls, v):
        if v is None or v == "":
            return 0.0
        return round_money(v)

    @field_validator("medicine_code", mode="before")
    @classmethod
    def _trim_medicine_code(cls, v):
        if v is None:
            return None
        s = str(v).strip()
        return s or None


class MedicineOut(MedicineIn):
    id: int
    company_id: Optional[int] = None  # legacy rows may predate the required company
    company_name: Optional[str] = None
    barcode_source: Optional[str] = None

    class Config:
        from_attributes = True


class MedicineLookupOut(MedicineOut):
    store_stock_qty: float = 0.0
    master_stock_qty: float = 0.0
    matched_as: Optional[str] = None  # medicine | batch
    inventory_id: Optional[int] = None
    batch_id: Optional[int] = None
    batch_number: Optional[str] = None
    expiry_date: Optional[date] = None
    batch_barcode: Optional[str] = None


def _lookup_row_stock(
    db: Session,
    row: MedicineLookupOut,
    med_id: int,
    hospital_id: int,
    lookup_store_id: Optional[int],
    master_id: Optional[int],
) -> None:
    if lookup_store_id is not None:
        row.store_stock_qty = sum_store_stock(
            db, medicine_id=med_id, hospital_id=hospital_id, store_id=lookup_store_id,
        )
    if master_id is not None and master_id != lookup_store_id:
        row.master_stock_qty = sum_store_stock(
            db, medicine_id=med_id, hospital_id=hospital_id, store_id=master_id,
        )
    elif master_id is not None and lookup_store_id is None:
        row.master_stock_qty = sum_store_stock(
            db, medicine_id=med_id, hospital_id=hospital_id, store_id=master_id,
        )


def _lookup_by_exact_barcode(
    db: Session,
    hospital_id: int,
    code: str,
    lookup_store_id: Optional[int],
    master_id: Optional[int],
) -> Optional[List[MedicineLookupOut]]:
    batch_row = db.query(PharmacyInventory).filter(
        PharmacyInventory.hospital_id == hospital_id,
        PharmacyInventory.batch_barcode == code,
    ).first()
    if batch_row:
        med = db.query(Medicine).filter(Medicine.id == batch_row.medicine_id).first()
        if not med or not med.is_active or med.is_hidden:
            return []
        base = _medicine_out(med)
        row = MedicineLookupOut(**base.model_dump())
        row.matched_as = "batch"
        row.inventory_id = batch_row.id
        row.batch_id = batch_row.id
        row.batch_number = batch_row.batch_number
        row.expiry_date = batch_row.expiry_date if batch_row.expiry_date else None
        row.batch_barcode = batch_row.batch_barcode
        _lookup_row_stock(db, row, med.id, hospital_id, lookup_store_id, master_id)
        return [row]
    med = db.query(Medicine).filter(
        Medicine.hospital_id == hospital_id,
        Medicine.barcode == code,
        Medicine.is_active == True,  # noqa: E712
        Medicine.is_hidden == False,  # noqa: E712
    ).first()
    if not med:
        return None
    base = _medicine_out(med)
    row = MedicineLookupOut(**base.model_dump())
    _lookup_row_stock(db, row, med.id, hospital_id, lookup_store_id, master_id)
    return [row]


def _medicine_out(med: Medicine) -> MedicineOut:
    """Serialize medicine and resolve manufacturer/company display name."""
    out = MedicineOut.model_validate(med)
    company_name = None
    try:
        if getattr(med, "company", None) is not None:
            company_name = med.company.name
    except Exception:
        company_name = None
    out.company_name = company_name or med.manufacturer
    return out


@router.get("/medicines", response_model=List[MedicineOut])
def list_medicines(
    response: Response,
    search: Optional[str] = None,
    category_id: Optional[int] = None,
    company_id: Optional[int] = None,
    schedule: Optional[str] = Query(
        None,
        description="One of: h, h1, narcotic, tramadol, controlled",
    ),
    active_only: bool = True,
    include_hidden: bool = False,
    limit: int = Query(500, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_catalog")),
):
    q = db.query(Medicine).filter(Medicine.hospital_id == current_user.hospital_id)
    if active_only:
        q = q.filter(Medicine.is_active == True)  # noqa: E712
    if not include_hidden:
        q = q.filter(Medicine.is_hidden == False)  # noqa: E712
    if search:
        like = f"%{search.lower()}%"
        q = q.filter(or_(
            Medicine.name.ilike(like),
            Medicine.generic_name.ilike(like),
            Medicine.medicine_code.ilike(like),
            Medicine.barcode.ilike(like),
        ))
    if category_id:
        q = q.filter(Medicine.category_id == category_id)
    if company_id:
        q = q.filter(Medicine.company_id == company_id)
    if schedule:
        flag_map = {
            "h": Medicine.is_schedule_h,
            "h1": Medicine.is_schedule_h1,
            "narcotic": Medicine.is_narcotic,
            "tramadol": Medicine.is_tramadol,
            "controlled": Medicine.is_controlled,
        }
        col = flag_map.get(schedule.lower())
        if col is None:
            raise HTTPException(status_code=400, detail="Invalid schedule filter")
        q = q.filter(col == True)  # noqa: E712
    total = q.count()
    response.headers["X-Total-Count"] = str(total)
    return q.order_by(Medicine.name).offset(offset).limit(limit).all()


@router.get("/medicines/lookup", response_model=List[MedicineLookupOut])
def lookup_medicine(
    q: Optional[str] = None,
    barcode: Optional[str] = None,
    store_id: Optional[int] = None,
    limit: int = 20,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_catalog")),
):
    """Lightweight search used by sales counter (name / code / barcode digits).

    When store_id is supplied, each row includes stock at that store and at master
    (for transfer guidance — master qty is informational only).
    """
    query = db.query(Medicine).filter(
        Medicine.hospital_id == current_user.hospital_id,
        Medicine.is_active == True,  # noqa: E712
        Medicine.is_hidden == False,  # noqa: E712
    )
    lookup_store_id = None
    if store_id is not None:
        lookup_store_id = resolve_store_id(db, current_user, store_id)
    master_id = get_master_store_id(db, current_user.hospital_id)
    hospital_id = current_user.hospital_id

    raw_q = (q or "").strip()
    raw_barcode = (barcode or "").strip()

    code = None
    if raw_barcode:
        code = normalize_scanned_barcode(raw_barcode)
        if not code:
            return []
    elif raw_q:
        code = normalize_scanned_barcode(raw_q)

    if code:
        exact = _lookup_by_exact_barcode(db, hospital_id, code, lookup_store_id, master_id)
        if exact is not None:
            return exact
        if raw_barcode:
            return []

    if not raw_q:
        return []

    digits = "".join(c for c in raw_q if c.isdigit())
    like = f"%{raw_q.lower()}%"
    filters = [
        Medicine.name.ilike(like),
        Medicine.generic_name.ilike(like),
        Medicine.medicine_code.ilike(like),
        Medicine.barcode.ilike(like),
    ]
    if len(digits) >= 4:
        digit_like = f"%{digits}%"
        batch_med_ids = db.query(PharmacyInventory.medicine_id).filter(
            PharmacyInventory.hospital_id == hospital_id,
            PharmacyInventory.batch_barcode.ilike(digit_like),
        )
        filters.append(Medicine.barcode.ilike(digit_like))
        filters.append(Medicine.id.in_(batch_med_ids))

    meds = (
        query.options(joinedload(Medicine.company))
        .filter(or_(*filters)).order_by(Medicine.name).limit(limit).all()
    )

    # Bulk stock lookup: one grouped query per store instead of 1-2 per medicine.
    med_ids = [m.id for m in meds]
    store_totals = (
        sum_store_stock_bulk(db, medicine_ids=med_ids, hospital_id=hospital_id, store_id=lookup_store_id)
        if lookup_store_id is not None else None
    )
    master_totals = None
    if master_id is not None:
        if master_id == lookup_store_id and store_totals is not None:
            master_totals = None  # same store: master qty left unset (matches _lookup_row_stock)
        else:
            master_totals = sum_store_stock_bulk(
                db, medicine_ids=med_ids, hospital_id=hospital_id, store_id=master_id,
            )

    out: List[MedicineLookupOut] = []
    for med in meds:
        base = _medicine_out(med)
        row = MedicineLookupOut(**base.model_dump())
        if store_totals is not None:
            row.store_stock_qty = store_totals.get(med.id, 0.0)
        if master_totals is not None:
            row.master_stock_qty = master_totals.get(med.id, 0.0)
        out.append(row)
    return out


@router.post("/medicines/{mid}/generate-barcode", response_model=MedicineOut)
def generate_medicine_barcode(
    mid: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "manage_medicines")),
):
    row = db.query(Medicine).filter(
        Medicine.id == mid, Medicine.hospital_id == current_user.hospital_id,
    ).first()
    _ensure_active_or_404(row, "Medicine")
    _assign_medicine_barcode(db, row, current_user.hospital_id, None, current_user, is_new=not row.barcode)
    db.commit()
    db.refresh(row)
    return _medicine_out(row)


class UnmappedMedicineOut(BaseModel):
    id: int
    medicine_code: str
    name: str
    created_at: Optional[datetime] = None
    unit_price: float = 0.0
    rate_a: float = 0.0

    class Config:
        from_attributes = True


class MapUnmappedMedicineIn(BaseModel):
    rate_a: float = Field(..., gt=0)
    category_id: Optional[int] = None
    company_id: Optional[int] = None
    generic_name: Optional[str] = None
    strength: Optional[str] = None
    dosage_form: Optional[str] = None
    merge_into_medicine_id: Optional[int] = None

    @field_validator("rate_a", mode="before")
    @classmethod
    def _round_rate_a(cls, v):
        return round_money(v)


@router.get("/medicines/unmapped", response_model=List[UnmappedMedicineOut])
def list_unmapped_medicines(
    search: Optional[str] = None,
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission_any(Modules.PHARMACY, "manage_medicines", "dispense_rx")),
):
    """Free-text medicines auto-created from inpatient orders — hidden from catalog until mapped."""
    q = db.query(Medicine).filter(
        Medicine.hospital_id == current_user.hospital_id,
        Medicine.is_active == True,  # noqa: E712
        Medicine.is_hidden == True,  # noqa: E712
        Medicine.medicine_code.like("TXT-%"),
    )
    if search:
        like = f"%{search.lower()}%"
        q = q.filter(or_(
            Medicine.name.ilike(like),
            Medicine.medicine_code.ilike(like),
        ))
    rows = q.order_by(Medicine.created_at.desc()).limit(limit).all()
    return rows


@router.post("/medicines/{mid}/map", response_model=MedicineOut)
def map_unmapped_medicine(
    mid: int,
    data: MapUnmappedMedicineIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission_any(Modules.PHARMACY, "manage_medicines", "dispense_rx")),
):
    """Promote a free-text stub to the catalog, or merge it into an existing medicine."""
    stub = db.query(Medicine).filter(
        Medicine.id == mid,
        Medicine.hospital_id == current_user.hospital_id,
        Medicine.is_hidden == True,  # noqa: E712
    ).first()
    if not stub or not is_free_text_medicine(stub):
        raise HTTPException(status_code=404, detail="Unmapped medicine not found")

    if data.merge_into_medicine_id:
        target = db.query(Medicine).filter(
            Medicine.id == data.merge_into_medicine_id,
            Medicine.hospital_id == current_user.hospital_id,
            Medicine.is_active == True,  # noqa: E712
            Medicine.is_hidden == False,  # noqa: E712
        ).first()
        if not target:
            raise HTTPException(status_code=400, detail="Target medicine not found")
        db.query(PrescriptionItem).filter(PrescriptionItem.medicine_id == stub.id).update(
            {PrescriptionItem.medicine_id: target.id},
            synchronize_session=False,
        )
        stub.is_active = False
        db.commit()
        db.refresh(target)
        _audit(db, current_user, "map_medicine", "medicine", target.id,
               f"Merged free-text stub #{stub.id} into {target.name}")
        return target

    _ensure_medicine_company(db, current_user.hospital_id, data.company_id)
    _ensure_optional_category(db, current_user.hospital_id, data.category_id)
    stub.company_id = data.company_id
    if data.category_id is not None:
        stub.category_id = data.category_id
    stub.rate_a = data.rate_a
    stub.unit_price = data.rate_a
    stub.generic_name = data.generic_name
    stub.strength = data.strength
    stub.dosage_form = data.dosage_form
    stub.is_hidden = False
    db.commit()
    db.refresh(stub)
    _audit(db, current_user, "map_medicine", "medicine", stub.id,
           f"Promoted free-text medicine {stub.name} to catalog at ₹{data.rate_a}")
    return stub


@router.get("/medicines/{mid}", response_model=MedicineOut)
def get_medicine(
    mid: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_catalog")),
):
    row = db.query(Medicine).filter(
        Medicine.id == mid, Medicine.hospital_id == current_user.hospital_id,
    ).first()
    _ensure_active_or_404(row, "Medicine")
    return _medicine_out(row)


class MedicinePurchaseHistoryOut(BaseModel):
    purchase_item_id: int
    purchase_id: int
    purchase_number: str
    entry_date: date
    supplier_id: int
    supplier_name: str
    batch_number: str
    expiry_date: Optional[date] = None
    quantity: float
    free_quantity: float = 0.0
    purchase_rate: float = 0.0
    mrp: float = 0.0
    rate_a: float = 0.0
    rate_b: float = 0.0
    strip_conversion_factor: int = 1
    inventory_id: Optional[int] = None
    quantity_in_stock: float = 0.0
    hsn_id: Optional[int] = None

    class Config:
        from_attributes = True


@router.get("/medicines/{mid}/purchase-history", response_model=List[MedicinePurchaseHistoryOut])
def medicine_purchase_history(
    mid: int,
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_purchases")),
):
    """Confirmed purchase lines for a medicine, newest first (for purchase-entry reference)."""
    row = db.query(Medicine).filter(
        Medicine.id == mid, Medicine.hospital_id == current_user.hospital_id,
    ).first()
    _ensure_active_or_404(row, "Medicine")

    sentinel = date(2099, 12, 31)
    rows = (
        db.query(PharmacyPurchaseItem, PharmacyPurchase, PharmacySupplier, PharmacyInventory)
        .join(PharmacyPurchase, PharmacyPurchaseItem.purchase_id == PharmacyPurchase.id)
        .join(PharmacySupplier, PharmacyPurchase.supplier_id == PharmacySupplier.id)
        .outerjoin(PharmacyInventory, PharmacyPurchaseItem.inventory_id == PharmacyInventory.id)
        .filter(
            PharmacyPurchaseItem.medicine_id == mid,
            PharmacyPurchase.hospital_id == current_user.hospital_id,
            PharmacyPurchase.status.in_(("confirmed", "revoked", "revoked_partial")),
        )
        .order_by(
            PharmacyPurchase.entry_date.desc(),
            PharmacyPurchase.id.desc(),
            PharmacyPurchaseItem.id.desc(),
        )
        .limit(limit)
        .all()
    )
    out: List[MedicinePurchaseHistoryOut] = []
    for item, purchase, supplier, inv in rows:
        expiry = item.expiry_date
        if expiry and expiry == sentinel:
            expiry = None
        out.append(MedicinePurchaseHistoryOut(
            purchase_item_id=item.id,
            purchase_id=purchase.id,
            purchase_number=purchase.purchase_number,
            entry_date=purchase.entry_date,
            supplier_id=supplier.id,
            supplier_name=supplier.name or "",
            batch_number=item.batch_number,
            expiry_date=expiry,
            quantity=float(item.quantity or 0),
            free_quantity=float(item.free_quantity or 0),
            purchase_rate=float(item.purchase_rate or 0),
            mrp=float(item.mrp or 0),
            rate_a=float(item.rate_a or 0),
            rate_b=float(item.rate_b or 0),
            strip_conversion_factor=max(1, int(item.strip_conversion_factor or 1)),
            inventory_id=item.inventory_id,
            quantity_in_stock=float(inv.quantity_in_stock or 0) if inv else 0.0,
            hsn_id=item.hsn_id,
        ))
    return out


@router.post("/medicines", response_model=MedicineOut, status_code=201)
def create_medicine(
    data: MedicineIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "manage_medicines")),
):
    _ensure_medicine_company(db, current_user.hospital_id, data.company_id)
    _ensure_optional_category(db, current_user.hospital_id, data.category_id)

    payload = data.model_dump()
    payload["medicine_code"] = _allocate_medicine_code(
        db, current_user.hospital_id, data.medicine_code, data.name,
    )
    barcode_input = payload.pop("barcode", None)
    row = Medicine(
        hospital_id=current_user.hospital_id,
        **payload,
    )
    apply_medicine_price_rounding(row)
    apply_cost_pcs_from_mrp(row)
    db.add(row)
    db.flush()
    _assign_medicine_barcode(db, row, current_user.hospital_id, barcode_input, current_user, is_new=True)
    db.commit()
    db.refresh(row)
    _audit(db, current_user, "create_medicine", "medicine", row.id,
           f"Created medicine '{row.name}' ({row.medicine_code})")
    return row


@router.put("/medicines/{mid}", response_model=MedicineOut)
def update_medicine(
    mid: int, data: MedicineIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "manage_medicines")),
):
    row = db.query(Medicine).filter(
        Medicine.id == mid, Medicine.hospital_id == current_user.hospital_id,
    ).first()
    _ensure_active_or_404(row, "Medicine")
    _ensure_medicine_company(db, current_user.hospital_id, data.company_id)
    _ensure_optional_category(db, current_user.hospital_id, data.category_id)
    payload = data.model_dump()
    if not (data.medicine_code or "").strip():
        payload["medicine_code"] = _allocate_medicine_code(
            db, current_user.hospital_id, None, data.name, exclude_id=mid,
        )
    else:
        _ensure_unique_medicine_code(
            db, current_user.hospital_id, data.medicine_code, exclude_id=mid,
        )
    barcode_input = payload.pop("barcode", None)
    for k, v in payload.items():
        setattr(row, k, v)
    apply_medicine_price_rounding(row)
    apply_cost_pcs_from_mrp(row)
    if barcode_input is not None:
        _assign_medicine_barcode(db, row, current_user.hospital_id, barcode_input, current_user, is_new=False)
    elif not row.barcode:
        _assign_medicine_barcode(db, row, current_user.hospital_id, None, current_user, is_new=True)
    db.commit()
    db.refresh(row)
    _audit(db, current_user, "update_medicine", "medicine", row.id,
           f"Updated medicine #{row.id}")
    return row


def _medicine_purge_blockers(db: Session, mid: int, hospital_id: int) -> List[str]:
    """Return human-readable reasons a medicine cannot be permanently purged."""
    blockers: List[str] = []
    stock = (
        db.query(sa_func.coalesce(sa_func.sum(PharmacyInventory.quantity_in_stock), 0))
        .filter(
            PharmacyInventory.medicine_id == mid,
            PharmacyInventory.hospital_id == hospital_id,
        )
        .scalar()
    )
    if float(stock or 0) > 0:
        blockers.append(f"{float(stock):g} units still in stock")
    if db.query(PharmacySaleItem.id).filter(PharmacySaleItem.medicine_id == mid).first():
        blockers.append("sale history exists")
    if (
        db.query(PharmacyPurchaseItem.id)
        .join(PharmacyPurchase, PharmacyPurchaseItem.purchase_id == PharmacyPurchase.id)
        .filter(
            PharmacyPurchaseItem.medicine_id == mid,
            PharmacyPurchase.hospital_id == hospital_id,
        )
        .first()
    ):
        blockers.append("purchase history exists — delete related revoked purchases first")
    if db.query(PharmacyTransferItem.id).filter(PharmacyTransferItem.medicine_id == mid).first():
        blockers.append("transfer history exists")
    if db.query(PrescriptionItem.id).filter(PrescriptionItem.medicine_id == mid).first():
        blockers.append("prescription history exists")
    try:
        from app.models.inpatient import MedicationAdministration
        if (
            db.query(MedicationAdministration.id)
            .filter(
                MedicationAdministration.medicine_id == mid,
                MedicationAdministration.hospital_id == hospital_id,
            )
            .first()
        ):
            blockers.append("inpatient MAR history exists")
    except Exception:
        pass
    return blockers


@router.delete("/medicines/{mid}", status_code=204)
def delete_medicine(
    mid: int,
    permanent: bool = Query(False, description="Permanently purge a soft-deleted medicine with no stock/sales refs"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "manage_medicines")),
):
    row = db.query(Medicine).filter(
        Medicine.id == mid, Medicine.hospital_id == current_user.hospital_id,
    ).first()
    _ensure_active_or_404(row, "Medicine")

    if permanent:
        if row.is_active:
            raise HTTPException(
                status_code=400,
                detail="Soft-delete the medicine first, then permanently purge it",
            )
        blockers = _medicine_purge_blockers(db, mid, current_user.hospital_id)
        if blockers:
            raise HTTPException(
                status_code=400,
                detail="Cannot permanently delete medicine: " + "; ".join(blockers),
            )
        # Clear empty inventory artefacts (qty already verified zero) then the medicine row.
        db.query(PharmacyStockAdjustment).filter(
            PharmacyStockAdjustment.medicine_id == mid,
            PharmacyStockAdjustment.hospital_id == current_user.hospital_id,
        ).delete(synchronize_session=False)
        db.query(PharmacyStockLedger).filter(
            PharmacyStockLedger.medicine_id == mid,
            PharmacyStockLedger.hospital_id == current_user.hospital_id,
        ).delete(synchronize_session=False)
        db.query(PharmacyInventory).filter(
            PharmacyInventory.medicine_id == mid,
            PharmacyInventory.hospital_id == current_user.hospital_id,
        ).delete(synchronize_session=False)
        name = row.name
        code = row.medicine_code
        db.delete(row)
        db.commit()
        _audit(db, current_user, "purge_medicine", "medicine", mid,
               f"Permanently deleted medicine '{name}' ({code})")
        return None

    if not row.is_active:
        raise HTTPException(
            status_code=400,
            detail="Medicine is already deleted — pass permanent=true to purge it",
        )
    row.is_active = False
    db.commit()
    _audit(db, current_user, "delete_medicine", "medicine", row.id,
           f"Soft-deleted medicine #{row.id}")
    return None


# ============================================================================
# HSN / Tax codes (Section C)
# ============================================================================

class HSNIn(BaseModel):
    code: str = Field(..., min_length=1, max_length=20)
    description: Optional[str] = None
    sgst_pct: float = 0.0
    cgst_pct: float = 0.0
    igst_pct: float = 0.0  # defaults to sgst_pct + cgst_pct; client may override
    is_active: bool = True


def _normalize_hsn_tax(sgst_pct: float, cgst_pct: float) -> tuple:
    """IGST is always the combined rate (CGST + SGST) for inter-state use."""
    sgst = float(sgst_pct or 0)
    cgst = float(cgst_pct or 0)
    return sgst, cgst, round(sgst + cgst, 4)


def _hsn_total_tax_pct(hsn_row: Optional[PharmacyHSN]) -> float:
    """Total GST rate on a line — CGST + SGST (IGST mirrors that sum, never added twice)."""
    if not hsn_row:
        return 0.0
    return (hsn_row.sgst_pct or 0) + (hsn_row.cgst_pct or 0)


def _prepare_hsn_payload(data: HSNIn) -> dict:
    d = data.model_dump()
    sgst, cgst, default_igst = _normalize_hsn_tax(d["sgst_pct"], d["cgst_pct"])
    d["sgst_pct"] = sgst
    d["cgst_pct"] = cgst
    d["igst_pct"] = round(float(d["igst_pct"]) if d["igst_pct"] is not None else default_igst, 4)
    return d


class HSNOut(HSNIn):
    id: int
    class Config: from_attributes = True


@router.get("/hsn", response_model=List[HSNOut])
def list_hsn(
    active_only: bool = True,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_catalog")),
):
    q = db.query(PharmacyHSN).filter(PharmacyHSN.hospital_id == current_user.hospital_id)
    if active_only:
        q = q.filter(PharmacyHSN.is_active == True)  # noqa: E712
    return q.order_by(PharmacyHSN.code).all()


def _check_duplicate_hsn_entry(
    db: Session, *, hospital_id: int, code: str,
    sgst_pct: float, cgst_pct: float, exclude_hid: Optional[int] = None,
) -> None:
    """Reject duplicate HSN code + tax-rate combos (same code, different tax is allowed)."""
    normalized = (code or "").strip()
    if not normalized:
        return
    sgst, cgst, _ = _normalize_hsn_tax(sgst_pct, cgst_pct)
    q = db.query(PharmacyHSN).filter(
        PharmacyHSN.hospital_id == hospital_id,
        sa_func.lower(PharmacyHSN.code) == normalized.lower(),
        PharmacyHSN.sgst_pct == sgst,
        PharmacyHSN.cgst_pct == cgst,
    )
    if exclude_hid is not None:
        q = q.filter(PharmacyHSN.id != exclude_hid)
    if q.first():
        raise HTTPException(
            status_code=400,
            detail="HSN code with the same SGST/CGST rates already exists",
        )


@router.post("/hsn", response_model=HSNOut, status_code=201)
def create_hsn(
    data: HSNIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "manage_hsn_tax")),
):
    payload = _prepare_hsn_payload(data)
    _check_duplicate_hsn_entry(
        db, hospital_id=current_user.hospital_id, code=payload["code"],
        sgst_pct=payload["sgst_pct"], cgst_pct=payload["cgst_pct"],
    )
    row = PharmacyHSN(hospital_id=current_user.hospital_id, **payload)
    db.add(row); db.commit(); db.refresh(row)
    _audit(db, current_user, "create_hsn", "pharmacy_hsn", row.id,
           f"Created HSN code {row.code} (SGST {row.sgst_pct}% + CGST {row.cgst_pct}%)")
    return row


@router.put("/hsn/{hid}", response_model=HSNOut)
def update_hsn(
    hid: int, data: HSNIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "manage_hsn_tax")),
):
    row = db.query(PharmacyHSN).filter(
        PharmacyHSN.id == hid, PharmacyHSN.hospital_id == current_user.hospital_id,
    ).first()
    _ensure_active_or_404(row, "HSN")
    payload = _prepare_hsn_payload(data)
    _check_duplicate_hsn_entry(
        db, hospital_id=current_user.hospital_id, code=payload["code"],
        sgst_pct=payload["sgst_pct"], cgst_pct=payload["cgst_pct"], exclude_hid=row.id,
    )
    for k, v in payload.items():
        setattr(row, k, v)
    db.commit(); db.refresh(row)
    _audit(db, current_user, "update_hsn", "pharmacy_hsn", row.id, f"Updated HSN #{row.id}")
    return row


@router.delete("/hsn/{hid}", status_code=204)
def delete_hsn(
    hid: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "manage_hsn_tax")),
):
    row = db.query(PharmacyHSN).filter(
        PharmacyHSN.id == hid, PharmacyHSN.hospital_id == current_user.hospital_id,
    ).first()
    _ensure_active_or_404(row, "HSN")
    row.is_active = False
    db.commit()
    _audit(db, current_user, "delete_hsn", "pharmacy_hsn", row.id, f"Soft-deleted HSN #{row.id}")
    return None


# ============================================================================
# Medicine pricing (focused endpoint — Section C)
# ============================================================================

class MedicinePricingIn(BaseModel):
    """Pricing-only update. Use `PUT /medicines/{id}` for full edits — this
    endpoint exists so users with `set_rates` but not `manage_medicines` can
    update rates without needing full medicine-edit rights."""
    mrp: Optional[float] = None
    purchase_rate: Optional[float] = None
    rate_a: Optional[float] = None
    rate_b: Optional[float] = None
    cost_pcs: Optional[float] = None
    default_discount_pct: Optional[float] = None
    hsn_id: Optional[int] = None

    @field_validator(
        "mrp", "purchase_rate", "rate_a", "rate_b", "cost_pcs", "default_discount_pct",
        mode="before",
    )
    @classmethod
    def _round_optional_money(cls, v):
        if v is None or v == "":
            return None
        return round_money(v)


@router.put("/medicines/{mid}/pricing", response_model=MedicineOut)
def update_medicine_pricing(
    mid: int, data: MedicinePricingIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "set_rates")),
):
    row = db.query(Medicine).filter(
        Medicine.id == mid, Medicine.hospital_id == current_user.hospital_id,
    ).first()
    _ensure_active_or_404(row, "Medicine")
    diff = {}
    for k, v in data.model_dump(exclude_none=True).items():
        old = getattr(row, k, None)
        if old != v:
            diff[k] = {"from": old, "to": v}
            setattr(row, k, v)
    if not diff:
        return row
    # Keep legacy unit_price tracking rate_a when rate_a changes
    if "rate_a" in diff and (data.rate_a is not None):
        row.unit_price = round_money(data.rate_a)
    if "mrp" in diff or "strip_conversion_factor" in diff:
        apply_cost_pcs_from_mrp(row)
    apply_medicine_price_rounding(row)
    db.commit(); db.refresh(row)
    _audit(db, current_user, "update_medicine_pricing", "medicine", row.id,
           f"Pricing changed for medicine #{row.id}", details=diff)
    return row


# ============================================================================
# Inventory & batches (Section D)
# ============================================================================

class InventoryRowOut(BaseModel):
    """Per-medicine aggregated stock."""
    medicine_id: int
    medicine_code: str
    name: str
    rack_code: Optional[str] = None
    uom: Optional[str] = None
    total_stock: float
    free_quantity: float = 0
    strip_conversion_factor: int = 1
    manufacturer: Optional[str] = None
    supplier_name: Optional[str] = None
    batch_count: int
    # Kept for low-stock endpoint / older clients; stock UI no longer uses these.
    min_qty: int = 0
    is_low_stock: bool = False


class BatchOut(BaseModel):
    id: int
    medicine_id: int
    medicine_name: str
    batch_number: str
    expiry_date: Optional[date] = None
    quantity_in_stock: float
    mrp: float
    purchase_rate: float
    rate_a: float = 0.0
    rate_b: float = 0.0
    strip_conversion_factor: int = 1
    selling_price: float
    free_quantity: int
    manufacturer: Optional[str] = None
    supplier_id: Optional[int] = None
    supplier_name: Optional[str] = None
    purchase_id: Optional[int] = None
    hsn_id: Optional[int] = None
    is_active: bool
    batch_barcode: Optional[str] = None

    class Config: from_attributes = True


def _pharmacy_label_dict(db: Session, inv: PharmacyInventory, med: Medicine, hospital_id: int) -> dict:
    if not inv.batch_barcode:
        assign_batch_barcode(db, inv, hospital_id)
        db.flush()
    expiry = inv.expiry_date
    if expiry and expiry == _EXPIRY_SENTINEL:
        expiry = None
    return {
        "inventory_id": inv.id,
        "name": med.name,
        "batch_number": inv.batch_number,
        "expiry_date": expiry.isoformat() if expiry else "",
        "batch_barcode": inv.batch_barcode or med.barcode or "",
        "barcode": inv.batch_barcode or med.barcode or "",
    }


def _inventory_label_rows(
    db: Session,
    hospital_id: int,
    inventory_ids: List[int],
) -> List[dict]:
    labels: List[dict] = []
    for iid in inventory_ids:
        row = db.query(PharmacyInventory, Medicine).join(
            Medicine, Medicine.id == PharmacyInventory.medicine_id,
        ).filter(
            PharmacyInventory.id == iid,
            PharmacyInventory.hospital_id == hospital_id,
        ).first()
        if not row:
            continue
        inv, med = row
        labels.append(_pharmacy_label_dict(db, inv, med, hospital_id))
    return labels


def _inventory_label_pdf(
    db: Session,
    hospital_id: int,
    inventory_ids: List[int],
    user: User,
    *,
    reprint: bool = False,
    layout_overrides: Optional[dict] = None,
) -> bytes:
    labels = _inventory_label_rows(db, hospital_id, inventory_ids)
    if not labels:
        raise HTTPException(status_code=400, detail="No inventory batches found for label print")
    layout = merge_label_layout(
        get_pharmacy_label_settings(db, hospital_id),
        layout_overrides,
        single_label=len(labels) <= 1,
    )
    pharmacy_info = _pharmacy_hospital_info_for_pdf(db, hospital_id)
    pdf_bytes = build_label_pdf(
        labels,
        layout,
        "pharmacy_batch",
        pharmacy_display_name=pharmacy_info.get("name") or "",
    )
    _audit(
        db, user, "pharmacy_label_printed", "pharmacy_inventory", inventory_ids[0],
        f"Pharmacy labels ({len(labels)} batch/es)",
        details={"inventory_ids": inventory_ids, "reprint": reprint, "count": len(labels)},
    )
    return pdf_bytes


def _inventory_label_html(
    db: Session,
    hospital_id: int,
    inventory_ids: List[int],
    user: User,
    *,
    reprint: bool = False,
    layout_overrides: Optional[dict] = None,
) -> str:
    labels = _inventory_label_rows(db, hospital_id, inventory_ids)
    if not labels:
        raise HTTPException(status_code=400, detail="No inventory batches found for label print")
    layout = merge_label_layout(
        get_pharmacy_label_settings(db, hospital_id),
        layout_overrides,
        single_label=len(labels) <= 1,
    )
    if str(layout.sheet_mode).lower() == "avery":
        raise HTTPException(
            status_code=400,
            detail="HTML thermal print is for roll labels; use Download PDF for Avery sheets",
        )
    pharmacy_info = _pharmacy_hospital_info_for_pdf(db, hospital_id)
    html_body = build_label_html(
        labels,
        layout,
        "pharmacy_batch",
        pharmacy_display_name=pharmacy_info.get("name") or "",
    )
    _audit(
        db, user, "pharmacy_label_printed", "pharmacy_inventory", inventory_ids[0],
        f"Pharmacy labels HTML ({len(labels)} batch/es)",
        details={
            "inventory_ids": inventory_ids,
            "reprint": reprint,
            "count": len(labels),
            "format": "html",
        },
    )
    return html_body


def _search_pattern(term: Optional[str]) -> Optional[str]:
    """LIKE pattern for inventory tab search. Blank input means no filter."""
    text = (term or "").strip()
    if not text:
        return None
    return f"%{text}%"


def _dedupe_joined_names(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    seen = []
    for part in str(raw).split(","):
        name = part.strip()
        if name and name not in seen:
            seen.append(name)
    return ", ".join(seen) if seen else None


@router.get("/inventory", response_model=List[InventoryRowOut])
def list_inventory(
    search: Optional[str] = None,
    low_only: bool = False,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_inventory")),
):
    """Per-medicine stock summary across batches."""
    sid = resolve_store_id(db, current_user, store_id)
    inv_filter = (
        PharmacyInventory.hospital_id == current_user.hospital_id,
        PharmacyInventory.store_id == sid,
        PharmacyInventory.is_active == True,  # noqa: E712
    )
    agg = db.query(
        PharmacyInventory.medicine_id,
        sa_func.sum(PharmacyInventory.quantity_in_stock).label("total"),
        sa_func.sum(PharmacyInventory.free_quantity).label("free_total"),
        sa_func.count(PharmacyInventory.id).label("batches"),
    ).filter(*inv_filter).group_by(PharmacyInventory.medicine_id).subquery()

    supplier_agg = db.query(
        PharmacyInventory.medicine_id,
        sa_func.group_concat(PharmacySupplier.name).label("supplier_names"),
    ).outerjoin(
        PharmacySupplier, PharmacySupplier.id == PharmacyInventory.supplier_id,
    ).filter(*inv_filter).group_by(PharmacyInventory.medicine_id).subquery()

    rows = db.query(
        Medicine, agg.c.total, agg.c.free_total, agg.c.batches,
        PharmacyRack.code, PharmacyUoM.abbreviation, PharmacyCompany.name,
        supplier_agg.c.supplier_names,
    ).outerjoin(
        agg, agg.c.medicine_id == Medicine.id,
    ).outerjoin(
        supplier_agg, supplier_agg.c.medicine_id == Medicine.id,
    ).outerjoin(PharmacyRack, Medicine.rack_id == PharmacyRack.id) \
     .outerjoin(PharmacyUoM, Medicine.uom_id == PharmacyUoM.id) \
     .outerjoin(PharmacyCompany, Medicine.company_id == PharmacyCompany.id) \
     .filter(
        Medicine.hospital_id == current_user.hospital_id,
        Medicine.is_active == True,  # noqa: E712
        Medicine.is_hidden == False,  # noqa: E712
     )
    pattern = _search_pattern(search)
    if pattern:
        rows = rows.filter(or_(
            Medicine.name.ilike(pattern),
            Medicine.medicine_code.ilike(pattern),
            Medicine.barcode.ilike(pattern),
            Medicine.manufacturer.ilike(pattern),
            PharmacyCompany.name.ilike(pattern),
            PharmacyRack.code.ilike(pattern),
            PharmacyUoM.abbreviation.ilike(pattern),
            supplier_agg.c.supplier_names.ilike(pattern),
        ))

    out = []
    for med, total, free_total, batches, rack_code, uom_abbr, company_name, supplier_names in rows.order_by(Medicine.name).all():
        total = float(total or 0)
        low = (med.min_qty or 0) > 0 and total <= (med.min_qty or 0)
        if low_only and not low:
            continue
        out.append(InventoryRowOut(
            medicine_id=med.id, medicine_code=med.medicine_code, name=med.name,
            rack_code=rack_code, uom=uom_abbr,
            total_stock=total,
            free_quantity=float(free_total or 0),
            strip_conversion_factor=max(1, int(med.strip_conversion_factor or 1)),
            manufacturer=(company_name or med.manufacturer or None),
            supplier_name=_dedupe_joined_names(supplier_names),
            min_qty=med.min_qty or 0, is_low_stock=low,
            batch_count=int(batches or 0),
        ))
    return out


@router.get("/inventory/batches", response_model=List[BatchOut])
def list_batches(
    medicine_id: Optional[int] = None,
    supplier_id: Optional[int] = None,
    store_id: Optional[int] = None,
    search: Optional[str] = None,
    active_only: bool = True,
    include_batch_id: Optional[int] = None,
    limit: int = 500,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_inventory")),
):
    sid = resolve_store_id(db, current_user, store_id)
    q = db.query(PharmacyInventory, Medicine, PharmacySupplier, PharmacyCompany).join(
        Medicine, Medicine.id == PharmacyInventory.medicine_id,
    ).outerjoin(PharmacySupplier, PharmacySupplier.id == PharmacyInventory.supplier_id).outerjoin(
        PharmacyCompany, PharmacyCompany.id == Medicine.company_id,
    ).filter(
        PharmacyInventory.hospital_id == current_user.hospital_id,
        PharmacyInventory.store_id == sid,
    )
    if active_only:
        q = q.filter(PharmacyInventory.is_active == True)  # noqa: E712
    if medicine_id:
        q = q.filter(PharmacyInventory.medicine_id == medicine_id)
    if supplier_id:
        q = q.filter(PharmacyInventory.supplier_id == supplier_id)
    pattern = _search_pattern(search)
    if pattern:
        q = q.filter(or_(
            Medicine.name.ilike(pattern),
            Medicine.medicine_code.ilike(pattern),
            Medicine.barcode.ilike(pattern),
            Medicine.manufacturer.ilike(pattern),
            PharmacyCompany.name.ilike(pattern),
            PharmacyInventory.batch_number.ilike(pattern),
            PharmacyInventory.batch_barcode.ilike(pattern),
            PharmacySupplier.name.ilike(pattern),
        ))
    rows = q.order_by(
        PharmacyInventory.expiry_date.asc(),
        PharmacyInventory.id.asc(),
    ).limit(limit).all()
    if include_batch_id and not any(inv.id == include_batch_id for inv, _, _, _ in rows):
        extra = db.query(PharmacyInventory, Medicine, PharmacySupplier, PharmacyCompany).join(
            Medicine, Medicine.id == PharmacyInventory.medicine_id,
        ).outerjoin(
            PharmacySupplier, PharmacySupplier.id == PharmacyInventory.supplier_id,
        ).outerjoin(
            PharmacyCompany, PharmacyCompany.id == Medicine.company_id,
        ).filter(
            PharmacyInventory.id == include_batch_id,
            PharmacyInventory.hospital_id == current_user.hospital_id,
            PharmacyInventory.store_id == sid,
        ).first()
        if extra:
            rows = [extra] + list(rows)
    return [
        BatchOut(
            id=inv.id, medicine_id=inv.medicine_id, medicine_name=med.name,
            batch_number=inv.batch_number,
            expiry_date=(
                inv.expiry_date if inv.expiry_date and inv.expiry_date != _EXPIRY_SENTINEL
                else None
            ),
            quantity_in_stock=inv.quantity_in_stock, mrp=inv.mrp or 0.0,
            purchase_rate=inv.purchase_rate or 0.0,
            rate_a=inv.rate_a or 0.0,
            rate_b=getattr(inv, "rate_b", 0) or 0.0,
            strip_conversion_factor=max(1, int(inv.strip_conversion_factor or 0) or int(med.strip_conversion_factor or 1) or 1),
            selling_price=inv.selling_price or 0.0,
            free_quantity=inv.free_quantity or 0,
            manufacturer=(co.name if co else None) or (med.manufacturer or None),
            supplier_id=inv.supplier_id, supplier_name=sup.name if sup else None,
            purchase_id=inv.purchase_id, hsn_id=inv.hsn_id, is_active=inv.is_active,
            batch_barcode=inv.batch_barcode,
        ) for inv, med, sup, co in rows
    ]


@router.get("/inventory/{inventory_id}/label.pdf")
def download_inventory_label_pdf(
    inventory_id: int,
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
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_inventory")),
):
    overrides = layout_overrides_from_params(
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
    )
    pdf_bytes = _inventory_label_pdf(
        db, current_user.hospital_id, [inventory_id], current_user,
        reprint=reprint, layout_overrides=overrides,
    )
    db.commit()
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"inline; filename=batch_label_{inventory_id}.pdf",
            **_LABEL_PDF_HEADERS,
        },
    )


@router.get("/inventory/{inventory_id}/label.html", response_class=HTMLResponse)
def download_inventory_label_html(
    inventory_id: int,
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
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_inventory")),
):
    overrides = layout_overrides_from_params(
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
    )
    html_body = _inventory_label_html(
        db, current_user.hospital_id, [inventory_id], current_user,
        reprint=reprint, layout_overrides=overrides,
    )
    db.commit()
    return HTMLResponse(content=html_body, headers=_LABEL_HTML_HEADERS)


class InventoryLabelsIn(BaseModel):
    inventory_ids: List[int] = Field(..., min_length=1)


@router.post("/inventory/labels.pdf")
def download_inventory_labels_batch_pdf(
    body: InventoryLabelsIn,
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
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_inventory")),
):
    overrides = layout_overrides_from_params(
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
    )
    pdf_bytes = _inventory_label_pdf(
        db, current_user.hospital_id, body.inventory_ids, current_user,
        reprint=reprint, layout_overrides=overrides,
    )
    db.commit()
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Content-Disposition": "inline; filename=pharmacy_labels.pdf",
            **_LABEL_PDF_HEADERS,
        },
    )


@router.post("/inventory/labels.html", response_class=HTMLResponse)
def download_inventory_labels_batch_html(
    body: InventoryLabelsIn,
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
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_inventory")),
):
    overrides = layout_overrides_from_params(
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
    )
    html_body = _inventory_label_html(
        db, current_user.hospital_id, body.inventory_ids, current_user,
        reprint=reprint, layout_overrides=overrides,
    )
    db.commit()
    return HTMLResponse(content=html_body, headers=_LABEL_HTML_HEADERS)


@router.get("/inventory/low-stock", response_model=List[InventoryRowOut])
def list_low_stock(
    search: Optional[str] = None,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_low_stock")),
):
    """All medicines whose total stock ≤ min_qty (and min_qty > 0)."""
    return list_inventory(search=search, low_only=True, store_id=store_id, db=db, current_user=current_user)


class StockAdjustIn(BaseModel):
    batch_id: int
    qty_change: float  # signed
    reason: str = Field(..., min_length=2, max_length=200)


@router.post("/inventory/adjust", status_code=201)
def adjust_stock(
    data: StockAdjustIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "adjust_stock")),
):
    """Manual stock adjustment. Writes the adjustment row + a ledger entry."""
    batch = db.query(PharmacyInventory).filter(
        PharmacyInventory.id == data.batch_id,
        PharmacyInventory.hospital_id == current_user.hospital_id,
    ).first()
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    new_qty = (batch.quantity_in_stock or 0) + data.qty_change
    if new_qty < 0:
        raise HTTPException(status_code=400, detail=f"Adjustment would result in negative stock ({new_qty}). Current: {batch.quantity_in_stock}, change: {data.qty_change:+}")

    batch.quantity_in_stock = new_qty
    adj = PharmacyStockAdjustment(
        medicine_id=batch.medicine_id, batch_id=batch.id,
        qty_change=data.qty_change, reason=data.reason,
        performed_by=current_user.id, store_id=batch.store_id,
        hospital_id=current_user.hospital_id,
    )
    db.add(adj)
    db.flush()  # need adj.id for the ledger reference
    led = PharmacyStockLedger(
        medicine_id=batch.medicine_id, batch_id=batch.id,
        txn_type="adjustment", qty_delta=data.qty_change,
        reference_type="adjustment", reference_id=adj.id,
        performed_by=current_user.id, store_id=batch.store_id, notes=data.reason,
        hospital_id=current_user.hospital_id,
    )
    db.add(led)
    db.commit(); db.refresh(adj); db.refresh(batch)
    _audit(db, current_user, "adjust_stock", "pharmacy_inventory", batch.id,
           f"Stock adjusted by {data.qty_change:+g} on batch {batch.batch_number}",
           details={"reason": data.reason, "new_qty": new_qty})
    return {
        "adjustment_id": adj.id,
        "batch_id": batch.id,
        "new_quantity": batch.quantity_in_stock,
    }


class BatchStripStockCorrectIn(BaseModel):
    """Force-correct batch Tabs/strip + on-hand qty without sold-qty gates.

    Leaves historical sales/purchase ledger rows as-is. Stock delta (if any)
    is recorded as a normal adjustment so the ledger stays auditable.
    """
    batch_id: int
    strip_conversion_factor: int = Field(..., ge=1)
    quantity_in_stock: float = Field(..., ge=0)
    reason: str = Field(..., min_length=2, max_length=200)
    update_medicine_scf: bool = True
    update_purchase_lines: bool = True


@router.post("/inventory/correct-strip-stock")
def correct_batch_strip_and_stock(
    data: BatchStripStockCorrectIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "adjust_stock")),
):
    """Set batch Tabs/strip and absolute stock without purchase sold-qty checks.

    Use when a wrong strip conversion inflated stock and sales already happened:
    leave past bills untouched, fix the batch factor + physical count so future
    POS uses the correct Tabs/strip.
    """
    batch = (
        db.query(PharmacyInventory)
        .filter(
            PharmacyInventory.id == data.batch_id,
            PharmacyInventory.hospital_id == current_user.hospital_id,
        )
        .with_for_update()
        .first()
    )
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")

    old_scf = max(1, int(batch.strip_conversion_factor or 1))
    old_qty = float(batch.quantity_in_stock or 0)
    new_scf = max(1, int(data.strip_conversion_factor))
    new_qty = float(data.quantity_in_stock or 0)
    if new_qty < 0:
        raise HTTPException(status_code=400, detail="quantity_in_stock cannot be negative")

    qty_delta = new_qty - old_qty
    batch.strip_conversion_factor = new_scf
    batch.quantity_in_stock = new_qty
    batch.is_active = new_qty > 0

    # Re-spread strip purchase rate across the corrected tablet count when possible.
    pr = float(batch.purchase_rate or 0)
    if pr > 0 and new_scf > 0:
        batch.cost_price = round_money(pr / new_scf)

    medicine_updated = False
    if data.update_medicine_scf:
        med = db.query(Medicine).filter(Medicine.id == batch.medicine_id).first()
        if med and int(med.strip_conversion_factor or 1) != new_scf:
            med.strip_conversion_factor = new_scf
            medicine_updated = True

    purchase_lines_updated = 0
    if data.update_purchase_lines:
        lines = (
            db.query(PharmacyPurchaseItem)
            .filter(PharmacyPurchaseItem.inventory_id == batch.id)
            .all()
        )
        for line in lines:
            if int(line.strip_conversion_factor or 1) != new_scf:
                line.strip_conversion_factor = new_scf
                purchase_lines_updated += 1

    adj_id = None
    if abs(qty_delta) > 1e-9:
        adj = PharmacyStockAdjustment(
            medicine_id=batch.medicine_id, batch_id=batch.id,
            qty_change=qty_delta, reason=data.reason,
            performed_by=current_user.id, store_id=batch.store_id,
            hospital_id=current_user.hospital_id,
        )
        db.add(adj)
        db.flush()
        adj_id = adj.id
        db.add(PharmacyStockLedger(
            medicine_id=batch.medicine_id, batch_id=batch.id,
            txn_type="adjustment", qty_delta=qty_delta,
            reference_type="adjustment", reference_id=adj.id,
            performed_by=current_user.id, store_id=batch.store_id,
            notes=f"Strip/stock correction: {data.reason}",
            hospital_id=current_user.hospital_id,
        ))
    elif old_scf != new_scf:
        # SCF-only change still needs an audit trail in the ledger notes stream.
        db.add(PharmacyStockLedger(
            medicine_id=batch.medicine_id, batch_id=batch.id,
            txn_type="adjustment", qty_delta=0,
            reference_type="adjustment", reference_id=None,
            performed_by=current_user.id, store_id=batch.store_id,
            notes=(
                f"Strip factor correction {old_scf}→{new_scf} (stock unchanged): "
                f"{data.reason}"
            ),
            hospital_id=current_user.hospital_id,
        ))

    db.commit()
    db.refresh(batch)
    _audit(
        db, current_user, "correct_strip_stock", "pharmacy_inventory", batch.id,
        (
            f"Force-corrected batch {batch.batch_number}: "
            f"SCF {old_scf}→{new_scf}, stock {old_qty:g}→{new_qty:g}"
        ),
        details={
            "reason": data.reason,
            "old_scf": old_scf,
            "new_scf": new_scf,
            "old_qty": old_qty,
            "new_qty": new_qty,
            "qty_delta": qty_delta,
            "medicine_updated": medicine_updated,
            "purchase_lines_updated": purchase_lines_updated,
            "adjustment_id": adj_id,
        },
    )
    return {
        "batch_id": batch.id,
        "strip_conversion_factor": batch.strip_conversion_factor,
        "quantity_in_stock": batch.quantity_in_stock,
        "qty_delta": qty_delta,
        "adjustment_id": adj_id,
        "medicine_updated": medicine_updated,
        "purchase_lines_updated": purchase_lines_updated,
    }


class ExpiringBatchOut(BaseModel):
    batch_id: int
    medicine_id: int
    medicine_code: Optional[str] = None
    medicine_name: str
    batch_number: str
    expiry_date: date
    days_to_expiry: int
    quantity_in_stock: float
    stock_value_cost: float


@router.get("/inventory/expiring", response_model=List[ExpiringBatchOut])
def list_expiring_batches(
    days: int = 90,
    search: Optional[str] = None,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_expiring")),
):
    """Active batches with `expiry_date <= today + days` and stock > 0.

    Sentinel-expiry batches (no-expiry stock) are excluded. Negative `days`
    is accepted and returns already-expired stock (useful for the write-off
    workflow).
    """
    if days < -3650 or days > 3650:
        raise HTTPException(status_code=400, detail="days must be within ±3650")
    today = date.today()
    threshold = today + timedelta(days=days)
    sid = resolve_store_id(db, current_user, store_id)
    q = (
        db.query(PharmacyInventory, Medicine)
        .join(Medicine, Medicine.id == PharmacyInventory.medicine_id)
        .filter(
            PharmacyInventory.hospital_id == current_user.hospital_id,
            PharmacyInventory.store_id == sid,
            PharmacyInventory.is_active == True,  # noqa: E712
            PharmacyInventory.quantity_in_stock > 0,
            PharmacyInventory.expiry_date <= threshold,
            PharmacyInventory.expiry_date < _EXPIRY_SENTINEL,
        )
    )
    pattern = _search_pattern(search)
    if pattern:
        q = q.filter(or_(
            Medicine.name.ilike(pattern),
            Medicine.medicine_code.ilike(pattern),
            PharmacyInventory.batch_number.ilike(pattern),
        ))
    rows = q.order_by(
        PharmacyInventory.expiry_date.asc(), PharmacyInventory.id.asc(),
    ).all()
    out: List[ExpiringBatchOut] = []
    for inv, med in rows:
        qty = float(inv.quantity_in_stock or 0)
        cost = float(inv.cost_price or 0)
        out.append(ExpiringBatchOut(
            batch_id=inv.id,
            medicine_id=med.id,
            medicine_code=med.medicine_code,
            medicine_name=med.name,
            batch_number=inv.batch_number,
            expiry_date=inv.expiry_date,
            days_to_expiry=(inv.expiry_date - today).days,
            quantity_in_stock=qty,
            stock_value_cost=round(qty * cost, 2),
        ))
    return out


class ExpiryWriteoffIn(BaseModel):
    batch_ids: List[int] = Field(..., min_items=1)
    reason: str = Field(..., min_length=2, max_length=200)


class ExpiryWriteoffOut(BaseModel):
    batches_written_off: int
    total_qty_written_off: float
    total_cost_value: float
    ledger_rows: int


@router.post("/inventory/expire-writeoff", response_model=ExpiryWriteoffOut, status_code=201)
def writeoff_expired_batches(
    data: ExpiryWriteoffIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "adjust_stock")),
):
    """Zero out the stock on one or more expired batches and write a ledger
    row per batch (txn_type='expiry_writeoff'). Operates only on batches the
    caller's hospital owns and ignores anything already at zero.
    """
    batches = (
        db.query(PharmacyInventory)
        .filter(
            PharmacyInventory.id.in_(data.batch_ids),
            PharmacyInventory.hospital_id == current_user.hospital_id,
            PharmacyInventory.is_active == True,  # noqa: E712
        )
        .with_for_update()
        .all()
    )
    if not batches:
        raise HTTPException(status_code=404, detail="No matching batches found")

    total_qty = 0.0
    total_value = 0.0
    rows_written = 0
    for b in batches:
        qty = float(b.quantity_in_stock or 0)
        if qty <= 0:
            continue
        cost = float(b.cost_price or 0)
        total_qty += qty
        total_value += qty * cost
        b.quantity_in_stock = 0
        b.is_active = False
        db.add(PharmacyStockLedger(
            medicine_id=b.medicine_id, batch_id=b.id,
            txn_type="expiry_writeoff", qty_delta=-qty,
            reference_type="expiry", reference_id=b.id,
            performed_by=current_user.id, store_id=b.store_id,
            hospital_id=current_user.hospital_id,
            notes=f"Expiry write-off ({b.expiry_date}): {data.reason}",
        ))
        rows_written += 1

    db.commit()
    _audit(db, current_user, "expiry_writeoff", "pharmacy_inventory", 0,
           f"Wrote off {rows_written} batch(es), total qty {total_qty:g}, value ₹{round(total_value, 2)}",
           details={"reason": data.reason, "batch_ids": data.batch_ids})
    return ExpiryWriteoffOut(
        batches_written_off=rows_written,
        total_qty_written_off=total_qty,
        total_cost_value=round(total_value, 2),
        ledger_rows=rows_written,
    )


class LedgerOut(BaseModel):
    id: int
    medicine_id: int
    medicine_name: str
    batch_id: Optional[int] = None
    batch_number: Optional[str] = None
    txn_type: str
    qty_delta: float
    reference_type: Optional[str] = None
    reference_id: Optional[int] = None
    performed_by_name: Optional[str] = None
    notes: Optional[str] = None
    created_at: datetime
    # True for legacy purchase-edit cleanup rows the operator may delete
    # without changing on-hand stock (purchase_edit_reverse, or a duplicate
    # purchase credit when another purchase credit remains for the same batch).
    can_delete: bool = False


def _purchase_credit_sibling_counts(
    db: Session, hospital_id: int, keys: set,
) -> dict:
    """Map (purchase_id, batch_id) → count of txn_type=purchase rows."""
    if not keys:
        return {}
    ref_ids = {k[0] for k in keys if k[0] is not None}
    batch_ids = {k[1] for k in keys if k[1] is not None}
    if not ref_ids or not batch_ids:
        return {}
    rows = (
        db.query(
            PharmacyStockLedger.reference_id,
            PharmacyStockLedger.batch_id,
            sa_func.count(PharmacyStockLedger.id),
        )
        .filter(
            PharmacyStockLedger.hospital_id == hospital_id,
            PharmacyStockLedger.txn_type == "purchase",
            PharmacyStockLedger.reference_type == "purchase",
            PharmacyStockLedger.reference_id.in_(ref_ids),
            PharmacyStockLedger.batch_id.in_(batch_ids),
        )
        .group_by(PharmacyStockLedger.reference_id, PharmacyStockLedger.batch_id)
        .all()
    )
    return {(ref_id, batch_id): int(cnt) for ref_id, batch_id, cnt in rows}


def _ledger_can_delete(
    led: PharmacyStockLedger, purchase_credit_counts: dict,
) -> bool:
    if led.txn_type == "purchase_edit_reverse":
        return True
    if (
        led.txn_type == "purchase"
        and led.reference_type == "purchase"
        and led.reference_id
        and led.batch_id
    ):
        return purchase_credit_counts.get((led.reference_id, led.batch_id), 0) > 1
    return False


@router.get("/inventory/ledger", response_model=List[LedgerOut])
def list_ledger(
    medicine_id: Optional[int] = None,
    batch_id: Optional[int] = None,
    txn_type: Optional[str] = None,
    store_id: Optional[int] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    search: Optional[str] = None,
    limit: int = 500,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_stock_ledger")),
):
    q = db.query(PharmacyStockLedger, Medicine, PharmacyInventory, User).join(
        Medicine, Medicine.id == PharmacyStockLedger.medicine_id,
    ).outerjoin(
        PharmacyInventory, PharmacyInventory.id == PharmacyStockLedger.batch_id,
    ).outerjoin(User, User.id == PharmacyStockLedger.performed_by).filter(
        PharmacyStockLedger.hospital_id == current_user.hospital_id,
    )
    if store_id is not None:
        sid = resolve_store_id(db, current_user, store_id)
        q = q.filter(PharmacyStockLedger.store_id == sid)
    if medicine_id:
        q = q.filter(PharmacyStockLedger.medicine_id == medicine_id)
    if batch_id:
        q = q.filter(PharmacyStockLedger.batch_id == batch_id)
    if txn_type:
        q = q.filter(PharmacyStockLedger.txn_type == txn_type)
    if date_from:
        q = q.filter(PharmacyStockLedger.created_at >= datetime.combine(date_from, datetime.min.time()))
    if date_to:
        q = q.filter(PharmacyStockLedger.created_at <= datetime.combine(date_to, datetime.max.time()))
    pattern = _search_pattern(search)
    if pattern:
        q = q.filter(or_(
            Medicine.name.ilike(pattern),
            Medicine.medicine_code.ilike(pattern),
            PharmacyInventory.batch_number.ilike(pattern),
            PharmacyStockLedger.txn_type.ilike(pattern),
            PharmacyStockLedger.notes.ilike(pattern),
            PharmacyStockLedger.reference_type.ilike(pattern),
            cast(PharmacyStockLedger.reference_id, String).ilike(pattern),
            User.first_name.ilike(pattern),
            User.last_name.ilike(pattern),
        ))
    rows = q.order_by(PharmacyStockLedger.created_at.desc()).limit(limit).all()

    purchase_keys = {
        (led.reference_id, led.batch_id)
        for led, _, _, _ in rows
        if (
            led.txn_type == "purchase"
            and led.reference_type == "purchase"
            and led.reference_id
            and led.batch_id
        )
    }
    purchase_credit_counts = _purchase_credit_sibling_counts(
        db, current_user.hospital_id, purchase_keys,
    )

    return [
        LedgerOut(
            id=led.id, medicine_id=led.medicine_id, medicine_name=med.name,
            batch_id=led.batch_id, batch_number=inv.batch_number if inv else None,
            txn_type=led.txn_type, qty_delta=led.qty_delta,
            reference_type=led.reference_type, reference_id=led.reference_id,
            performed_by_name=(f"{u.first_name} {u.last_name}" if u else None),
            notes=led.notes, created_at=led.created_at,
            can_delete=_ledger_can_delete(led, purchase_credit_counts),
        ) for led, med, inv, u in rows
    ]


class LedgerDeleteOut(BaseModel):
    id: int
    txn_type: str
    qty_delta: float
    message: str


@router.delete("/inventory/ledger/{ledger_id}", response_model=LedgerDeleteOut)
def delete_legacy_ledger_entry(
    ledger_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "adjust_stock")),
):
    """Delete a legacy purchase-edit ledger row without changing on-hand stock.

    Allowed:
      - txn_type = purchase_edit_reverse (always)
      - txn_type = purchase, only when another purchase credit remains for the
        same purchase + batch (so the real receipt row is never removed)

    Used to clean noise left by the old reverse-then-recreate purchase edit
    path. Does not adjust PharmacyInventory.quantity_in_stock.
    """
    led = db.query(PharmacyStockLedger).filter(
        PharmacyStockLedger.id == ledger_id,
        PharmacyStockLedger.hospital_id == current_user.hospital_id,
    ).first()
    if not led:
        raise HTTPException(status_code=404, detail="Ledger entry not found")

    if led.txn_type == "purchase_edit_reverse":
        pass
    elif (
        led.txn_type == "purchase"
        and led.reference_type == "purchase"
        and led.reference_id
        and led.batch_id
    ):
        other_credits = (
            db.query(sa_func.count(PharmacyStockLedger.id))
            .filter(
                PharmacyStockLedger.hospital_id == current_user.hospital_id,
                PharmacyStockLedger.txn_type == "purchase",
                PharmacyStockLedger.reference_type == "purchase",
                PharmacyStockLedger.reference_id == led.reference_id,
                PharmacyStockLedger.batch_id == led.batch_id,
                PharmacyStockLedger.id != led.id,
            )
            .scalar()
            or 0
        )
        if int(other_credits) < 1:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Cannot delete the only purchase credit for this purchase "
                    "and batch. Delete purchase_edit_reverse / duplicate "
                    "purchase rows instead."
                ),
            )
    else:
        raise HTTPException(
            status_code=400,
            detail=(
                "Only legacy purchase_edit_reverse rows, or duplicate purchase "
                "credits, can be deleted from the stock ledger"
            ),
        )

    txn_type = led.txn_type
    qty_delta = float(led.qty_delta or 0)
    notes = led.notes
    reference_type = led.reference_type
    reference_id = led.reference_id
    batch_id = led.batch_id
    medicine_id = led.medicine_id
    ref = f"{reference_type}#{reference_id}" if reference_type else None
    db.delete(led)
    db.commit()
    _audit(
        db, current_user, "delete_ledger_entry", "pharmacy_stock_ledger", ledger_id,
        (
            f"Deleted legacy ledger {txn_type} qty_delta={qty_delta:g}"
            + (f" ({ref})" if ref else "")
            + " without stock change"
        ),
        details={
            "txn_type": txn_type,
            "qty_delta": qty_delta,
            "notes": notes,
            "reference_type": reference_type,
            "reference_id": reference_id,
            "batch_id": batch_id,
            "medicine_id": medicine_id,
        },
    )
    return LedgerDeleteOut(
        id=ledger_id,
        txn_type=txn_type,
        qty_delta=qty_delta,
        message="Ledger entry deleted (stock unchanged)",
    )


# ============================================================================
# Procurement / Purchase (Section E)
# ----------------------------------------------------------------------------
# `expiry_date` is re-enabled as a user-entered field per Pharmacy P0 #2.
# The frontend collects MM/YYYY and submits last-day-of-month as YYYY-MM-DD.
# For purchases that don't carry an expiry (older imports, non-perishable
# consumables), the column stays populated with this sentinel so the NOT NULL
# constraint is satisfied. FEFO sort treats the sentinel as "never expires".
# ============================================================================

_EXPIRY_SENTINEL = date(2099, 12, 31)

class PurchaseItemIn(BaseModel):
    medicine_id: int
    batch_number: str = Field(..., min_length=1, max_length=50)
    mrp: float = 0.0
    quantity: float = Field(..., gt=0)
    free_quantity: float = 0.0
    purchase_rate: float = Field(..., ge=0)
    rate_a: float = 0.0
    rate_b: float = 0.0
    strip_conversion_factor: int = Field(1, ge=1)
    discount_pct: float = 0.0
    # Prefer line HSN when provided; otherwise inherit from the medicine catalog.
    hsn_id: Optional[int] = None
    expiry_date: Optional[date] = None

    @field_validator("mrp", "purchase_rate", "rate_a", "rate_b", "discount_pct", mode="before")
    @classmethod
    def _round_purchase_money(cls, v):
        if v is None or v == "":
            return 0.0
        return round_money(v)

    @field_validator("strip_conversion_factor", mode="before")
    @classmethod
    def _coerce_strip_factor(cls, v):
        try:
            n = int(v or 1)
        except (TypeError, ValueError):
            n = 1
        return max(1, n)


class PurchaseItemOut(PurchaseItemIn):
    id: int
    tax_amount: float
    line_total: float
    sgst_pct: float = 0.0
    cgst_pct: float = 0.0
    igst_pct: float = 0.0
    inventory_id: Optional[int] = None
    medicine_name: Optional[str] = None

    class Config: from_attributes = True


class PurchaseIn(BaseModel):
    entry_date: date
    supplier_id: int
    store_id: Optional[int] = None
    invoice_number: Optional[str] = None
    bill_date: Optional[date] = None
    payment_type: str = Field("cash", pattern="^(cash|credit)$")
    purchase_type: Optional[str] = None
    tax_mode: str = Field("exclusive", pattern="^(exclusive|inclusive)$")
    notes: Optional[str] = None
    bill_discount_amount: float = Field(0.0, ge=0)
    bill_discount_pct: float = Field(0.0, ge=0, le=100)
    items: List[PurchaseItemIn] = Field(default_factory=list)

    @field_validator("bill_discount_amount", "bill_discount_pct", mode="before")
    @classmethod
    def _round_purchase_bill_discount(cls, v):
        if v is None or v == "":
            return 0.0
        return round_money(v)


class PurchaseEditIn(PurchaseIn):
    """Draft edits ignore `reason`; confirmed edits require it."""
    reason: Optional[str] = Field(None, max_length=500)


class PurchaseOut(BaseModel):
    id: int
    purchase_number: str
    entry_date: date
    supplier_id: int
    supplier_name: Optional[str] = None
    invoice_number: Optional[str] = None
    bill_date: Optional[date] = None
    payment_type: str
    purchase_type: Optional[str] = None
    tax_mode: str = "exclusive"
    gst_treatment: str = "intra"   # intra (CGST+SGST) | inter (IGST) | none
    status: str
    subtotal: float
    total_discount: float
    total_tax: float
    grand_total: float
    bill_discount_amount: float = 0.0
    bill_discount_pct: float = 0.0
    notes: Optional[str] = None
    items: List[PurchaseItemOut] = Field(default_factory=list)
    created_at: datetime
    confirmed_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    revoke_reason: Optional[str] = None
    edited_at: Optional[datetime] = None
    edit_reason: Optional[str] = None

    class Config: from_attributes = True


def _next_purchase_number(db: Session, hospital_id: int) -> str:
    """`PURCH-YYMMDD-NNNN` — N is the sequence within the day for this hospital."""
    today = date.today()
    prefix = f"PURCH-{today.strftime('%y%m%d')}-"
    last = db.query(PharmacyPurchase).filter(
        PharmacyPurchase.purchase_number.like(prefix + "%"),
        PharmacyPurchase.hospital_id == hospital_id,
    ).order_by(PharmacyPurchase.purchase_number.desc()).first()
    seq = 1
    if last:
        try:
            seq = int(last.purchase_number.rsplit("-", 1)[-1]) + 1
        except Exception:
            seq = 1
    return f"{prefix}{seq:04d}"


def _date_range(date_from: Optional[date], date_to: Optional[date]) -> tuple:
    """Inclusive [start, end] datetime pair derived from date inputs.

    `date_to` becomes end-of-day (23:59:59.999999) so that same-day records
    are not dropped. Either bound may be None — callers should treat None as
    'no lower/upper bound' and skip the filter.
    """
    start = datetime.combine(date_from, datetime.min.time()) if date_from else None
    end = datetime.combine(date_to, datetime.max.time()) if date_to else None
    return start, end


def _purchase_strip_factor(item) -> int:
    """Tablets per strip on a purchase line (minimum 1)."""
    return max(1, int(getattr(item, "strip_conversion_factor", 0) or 1))


def _purchase_received_base_qty(item) -> float:
    """Purchase qty is in strips/packs; stock ledger tracks base tablets."""
    strips = float(item.quantity or 0) + float(item.free_quantity or 0)
    return strips * _purchase_strip_factor(item)


def _effective_cost(qty: float, free: float, rate: float, strip_conversion_factor: int = 1) -> float:
    """Per-tablet effective cost when `free` strips come bundled at no charge.

    Purchase qty/free and `rate` are strip-based (same as MRP / Rate A).
    Stock is stored in tablets, so cost is spread across
    (paid + free strips) × tablets_per_strip. `purchase_rate` on the
    inventory row keeps the gross strip rate (master P-Rate default);
    `cost_price` carries this per-tablet cost (used by stock_value_cost).
    """
    total_strips = (qty or 0) + (free or 0)
    if total_strips <= 0:
        return rate or 0.0
    scf = max(1, int(strip_conversion_factor or 1))
    return round_money(((qty or 0) * (rate or 0)) / (total_strips * scf))


def _hsn_row_for_purchase_item(db: Session, item) -> Optional[PharmacyHSN]:
    """Resolve HSN for a purchase line — medicine master is source of truth."""
    hsn_id = item.hsn_id
    if not hsn_id and getattr(item, "medicine_id", None):
        med = db.query(Medicine).filter(Medicine.id == item.medicine_id).first()
        if med and med.hsn_id:
            hsn_id = med.hsn_id
            if hasattr(item, "hsn_id"):
                item.hsn_id = hsn_id
    if not hsn_id:
        return None
    return db.query(PharmacyHSN).filter(PharmacyHSN.id == hsn_id).first()


def _compute_item_line(
    item: dict, tax_pct: float, *, tax_mode: str = "exclusive",
) -> dict:
    """Returns line_total, tax_amount, discount_amount for a purchase item.

    Formula: base = qty × p_rate; discount applied first; tax per tax_mode.
    Free quantity is non-billable but tracked for inventory. `tax_pct` is 0
    for suppliers that cannot charge GST (see app/utils/purchase_gst.py).
    """
    qty = float(item.get("quantity") or 0)
    rate = float(item.get("purchase_rate") or 0)
    disc = float(item.get("discount_pct") or 0)
    base = qty * rate
    base_after_disc = base * (1 - disc / 100.0)
    _taxable, tax_amt, line_total = compute_line_tax(
        base_after_disc, tax_pct, tax_mode=tax_mode,
    )
    return {
        "line_total": line_total,
        "tax_amount": tax_amt,
        "discount_amount": round(base - base_after_disc, 2),
    }


def _recompute_purchase_totals(purchase: PharmacyPurchase, db: Session) -> None:
    subtotal = 0.0
    disc = 0.0
    tax = 0.0
    grand = 0.0
    tax_mode = getattr(purchase, "tax_mode", None) or "exclusive"
    treatment = purchase_treatment(purchase)
    for it in purchase.items:
        hsn_row = _hsn_row_for_purchase_item(db, it)
        tax_pct, sgst_pct, cgst_pct, igst_pct = purchase_line_gst(hsn_row, treatment)
        comp = _compute_item_line({
            "quantity": it.quantity, "purchase_rate": it.purchase_rate, "discount_pct": it.discount_pct,
        }, tax_pct, tax_mode=tax_mode)
        it.tax_amount = comp["tax_amount"]
        it.line_total = comp["line_total"]
        # P2.1: snapshot per-component rates so historical reports don't drift
        # when the HSN master or the supplier's GST type is edited later.
        # Either CGST+SGST or IGST is set, never both.
        it.sgst_pct = sgst_pct
        it.cgst_pct = cgst_pct
        it.igst_pct = igst_pct
        subtotal += (it.quantity or 0) * (it.purchase_rate or 0)
        disc += comp["discount_amount"]
        tax += comp["tax_amount"]
        grand += comp["line_total"]
    pct = float(getattr(purchase, "bill_discount_pct", None) or 0)
    requested = float(getattr(purchase, "bill_discount_amount", None) or 0)
    if pct > 0:
        bill_disc = round(min(grand * pct / 100.0, grand), 2)
    else:
        bill_disc = round(min(max(requested, 0.0), grand), 2)
    purchase.bill_discount_amount = bill_disc
    purchase.subtotal = round(subtotal, 2)
    purchase.total_discount = round(disc + bill_disc, 2)
    purchase.total_tax = round(tax, 2)
    purchase.grand_total = round(grand - bill_disc, 2)


def _batch_key(medicine_id: int, batch_number: str, expiry_date: date) -> tuple:
    return (medicine_id, batch_number, expiry_date or _EXPIRY_SENTINEL)


def _validate_purchase_items(items: List[PurchaseItemIn]) -> None:
    """Batch #, expiry, and qty are mandatory on every purchase line."""
    for idx, item in enumerate(items, 1):
        if not (item.batch_number or "").strip():
            raise HTTPException(status_code=400, detail=f"Line {idx}: batch number is required")
        if not item.expiry_date or item.expiry_date == _EXPIRY_SENTINEL:
            raise HTTPException(status_code=400, detail=f"Line {idx}: expiry date is required (MM/YYYY)")
        if not (item.quantity or 0) > 0:
            raise HTTPException(status_code=400, detail=f"Line {idx}: quantity must be > 0")


def _sold_qty_for_batch(db: Session, batch_id: Optional[int]) -> float:
    """Net sold/dispensed qty after voids and Rx cancels."""
    return net_sold_qty_for_batch(db, batch_id)


def _validate_confirmed_purchase_edit(
    db: Session, purchase: PharmacyPurchase, new_items: List[PurchaseItemIn],
) -> None:
    """Ensure new lines do not drop below already sold/dispensed quantities."""
    new_map: dict = {}
    for item in new_items:
        key = _batch_key(item.medicine_id, item.batch_number, item.expiry_date or _EXPIRY_SENTINEL)
        recv = _purchase_received_base_qty(item)
        new_map[key] = new_map.get(key, 0.0) + recv

    for old in purchase.items:
        key = _batch_key(old.medicine_id, old.batch_number, old.expiry_date or _EXPIRY_SENTINEL)
        sold = _sold_qty_for_batch(db, old.inventory_id)
        new_recv = new_map.get(key)
        if new_recv is None:
            if sold > 0:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Cannot remove batch {old.batch_number} — "
                        f"{sold:g} unit(s) already sold or dispensed"
                    ),
                )
        elif new_recv + 1e-9 < sold:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Batch {old.batch_number} new quantity ({new_recv:g} tabs) is below "
                    f"already sold/dispensed ({sold:g})"
                ),
            )


def _purchase_ledger_rows_for_batch(
    db: Session, purchase_id: int, batch_id: int,
) -> List[PharmacyStockLedger]:
    """Purchase credit + any legacy purchase_edit_reverse rows for one batch."""
    return (
        db.query(PharmacyStockLedger)
        .filter(
            PharmacyStockLedger.reference_type == "purchase",
            PharmacyStockLedger.reference_id == purchase_id,
            PharmacyStockLedger.batch_id == batch_id,
            PharmacyStockLedger.txn_type.in_(("purchase", "purchase_edit_reverse")),
        )
        .order_by(PharmacyStockLedger.created_at.asc(), PharmacyStockLedger.id.asc())
        .all()
    )


def _adjust_batch_stock(batch: PharmacyInventory, delta: float) -> None:
    """Apply a signed stock delta; deactivate when on-hand hits zero."""
    batch.quantity_in_stock = float(batch.quantity_in_stock or 0) + float(delta or 0)
    if (batch.quantity_in_stock or 0) <= 0:
        batch.quantity_in_stock = 0
        batch.is_active = False
    else:
        batch.is_active = True


def _set_purchase_ledger_qty(
    db: Session, *, purchase: PharmacyPurchase, batch: PharmacyInventory,
    medicine_id: int, qty_delta: float, user: User, notes: str,
) -> PharmacyStockLedger:
    """Keep a single `purchase` ledger row for this purchase+batch.

    Updates qty in place so edits do not show reverse/−old and +new rows.
    Also collapses legacy purchase_edit_reverse / duplicate purchase rows
    left by the old reverse-then-recreate edit path.
    """
    rows = _purchase_ledger_rows_for_batch(db, purchase.id, batch.id)
    keep: Optional[PharmacyStockLedger] = None
    for row in rows:
        if row.txn_type == "purchase" and keep is None:
            keep = row
        else:
            db.delete(row)
    if keep is not None:
        keep.qty_delta = float(qty_delta)
        keep.medicine_id = medicine_id
        keep.performed_by = user.id
        keep.store_id = purchase.store_id
        keep.notes = notes
        return keep
    led = PharmacyStockLedger(
        medicine_id=medicine_id, batch_id=batch.id, txn_type="purchase",
        qty_delta=float(qty_delta), reference_type="purchase",
        reference_id=purchase.id, performed_by=user.id,
        store_id=purchase.store_id, hospital_id=purchase.hospital_id,
        notes=notes,
    )
    db.add(led)
    return led


def _delete_purchase_ledger_for_batch(
    db: Session, purchase_id: int, batch_id: int,
) -> None:
    for row in _purchase_ledger_rows_for_batch(db, purchase_id, batch_id):
        db.delete(row)


def _apply_purchase_pricing_to_batch(
    inv: PharmacyInventory, item: PharmacyPurchaseItem, purchase: PharmacyPurchase,
    *, free_base: float, free_mode: str = "add",
) -> None:
    """Overwrite batch commercial fields from a purchase line.

    free_mode:
      - "add": accumulate free tabs (confirm / new line merge)
      - "set_delta": adjust free tabs by (new_free - old_free) via free_base as the delta
    """
    item_scf = _purchase_strip_factor(item)
    eff_cost = _effective_cost(
        item.quantity, item.free_quantity, item.purchase_rate, item_scf,
    )
    item_rate_a = float(getattr(item, "rate_a", 0) or 0)
    item_rate_b = float(getattr(item, "rate_b", 0) or 0)
    inv.mrp = item.mrp or inv.mrp
    inv.purchase_rate = item.purchase_rate or inv.purchase_rate
    if item_rate_a:
        inv.rate_a = item_rate_a
        inv.selling_price = item_rate_a
    elif item.mrp:
        inv.selling_price = item.mrp
    if item_rate_b:
        inv.rate_b = item_rate_b
    if item_scf:
        inv.strip_conversion_factor = item_scf
    if item.purchase_rate:
        inv.cost_price = eff_cost
    inv.supplier_id = purchase.supplier_id
    inv.purchase_id = purchase.id
    inv.hsn_id = item.hsn_id or inv.hsn_id
    inv.discount_pct = item.discount_pct
    if free_mode == "add":
        inv.free_quantity = (inv.free_quantity or 0) + free_base
    else:
        inv.free_quantity = max(0.0, float(inv.free_quantity or 0) + float(free_base))


def _propagate_purchase_rates_to_medicine(
    db: Session, item: PharmacyPurchaseItem, purchase: PharmacyPurchase,
) -> None:
    """Update medicine master rates when this purchase is the latest for the drug."""
    med = db.query(Medicine).filter(Medicine.id == item.medicine_id).first()
    if not med:
        return
    item_scf = _purchase_strip_factor(item)
    item_rate_a = float(getattr(item, "rate_a", 0) or 0)
    item_rate_b = float(getattr(item, "rate_b", 0) or 0)
    last = med.last_purchase_date
    if last is None or purchase.entry_date >= last:
        if item.purchase_rate:
            med.purchase_rate = item.purchase_rate
        if item.mrp:
            med.mrp = item.mrp
        if item_rate_a:
            med.rate_a = item_rate_a
            med.unit_price = item_rate_a
        if item_rate_b:
            med.rate_b = item_rate_b
        if item_scf > 1 or not med.strip_conversion_factor:
            med.strip_conversion_factor = item_scf
        med.last_purchase_date = purchase.entry_date


def _sync_existing_purchase_line_on_edit(
    db: Session, item: PharmacyPurchaseItem, purchase: PharmacyPurchase,
    user: User, purchase_store_id: int, *, old_inventory_id: Optional[int],
    old_received: float, old_free_base: float, ledger_notes: str,
) -> PharmacyInventory:
    """Adjust stock by qty delta and update the existing purchase ledger row in place."""
    new_recv = _purchase_received_base_qty(item)
    item_scf = _purchase_strip_factor(item)
    new_free_base = float(item.free_quantity or 0) * item_scf
    delta = float(new_recv) - float(old_received or 0)

    batch = None
    if old_inventory_id:
        batch = db.query(PharmacyInventory).filter(
            PharmacyInventory.id == old_inventory_id,
        ).first()
    if not batch:
        # Batch missing — fall back to create/merge + full credit.
        return _apply_purchase_item_to_inventory(
            db, item, purchase, user, purchase_store_id, ledger_notes,
        )

    _adjust_batch_stock(batch, delta)
    _apply_purchase_pricing_to_batch(
        batch, item, purchase,
        free_base=new_free_base - float(old_free_base or 0),
        free_mode="set_delta",
    )
    _set_purchase_ledger_qty(
        db, purchase=purchase, batch=batch, medicine_id=item.medicine_id,
        qty_delta=new_recv, user=user, notes=ledger_notes,
    )
    _propagate_purchase_rates_to_medicine(db, item, purchase)
    return batch


def _drop_purchase_line_stock_on_edit(
    db: Session, purchase: PharmacyPurchase, old_snap: dict,
) -> None:
    """Remove a purchase line from stock without writing a reverse ledger row."""
    batch_id = old_snap.get("inventory_id")
    received = float(old_snap.get("received") or 0)
    if not batch_id:
        return
    batch = db.query(PharmacyInventory).filter(PharmacyInventory.id == batch_id).first()
    if batch:
        take = min(received, float(batch.quantity_in_stock or 0))
        _adjust_batch_stock(batch, -take)
        free_base = float(old_snap.get("free_base") or 0)
        if free_base:
            batch.free_quantity = max(0.0, float(batch.free_quantity or 0) - free_base)
    _delete_purchase_ledger_for_batch(db, purchase.id, batch_id)


def _apply_purchase_item_to_inventory(
    db: Session, item: PharmacyPurchaseItem, purchase: PharmacyPurchase,
    user: User, purchase_store_id: int, ledger_notes: str,
) -> PharmacyInventory:
    """Create or merge an inventory batch for a purchase line; write ledger entry."""
    item_expiry = item.expiry_date or _EXPIRY_SENTINEL
    existing = db.query(PharmacyInventory).filter(
        PharmacyInventory.medicine_id == item.medicine_id,
        PharmacyInventory.batch_number == item.batch_number,
        PharmacyInventory.expiry_date == item_expiry,
        PharmacyInventory.store_id == purchase_store_id,
        PharmacyInventory.hospital_id == user.hospital_id,
    ).order_by(
        PharmacyInventory.is_active.desc(),
        PharmacyInventory.id.asc(),
    ).first()
    item_scf = _purchase_strip_factor(item)
    added_qty = _purchase_received_base_qty(item)
    free_base = float(item.free_quantity or 0) * item_scf
    eff_cost = _effective_cost(
        item.quantity, item.free_quantity, item.purchase_rate, item_scf,
    )
    item_rate_a = float(getattr(item, "rate_a", 0) or 0)
    sell_price = item_rate_a or item.mrp or item.purchase_rate
    if existing:
        _adjust_batch_stock(existing, added_qty)
        _apply_purchase_pricing_to_batch(
            existing, item, purchase, free_base=free_base, free_mode="add",
        )
        inv = existing
    else:
        inv = PharmacyInventory(
            medicine_id=item.medicine_id, batch_number=item.batch_number,
            expiry_date=item_expiry, quantity_in_stock=added_qty,
            cost_price=eff_cost, selling_price=sell_price,
            mrp=item.mrp, purchase_rate=item.purchase_rate,
            rate_a=item_rate_a,
            rate_b=float(getattr(item, "rate_b", 0) or 0),
            strip_conversion_factor=item_scf,
            free_quantity=free_base, discount_pct=item.discount_pct,
            hsn_id=item.hsn_id, supplier_id=purchase.supplier_id,
            purchase_id=purchase.id, purchase_date=purchase.entry_date,
            store_id=purchase_store_id,
            is_active=True, hospital_id=user.hospital_id,
        )
        db.add(inv)
        db.flush()
        assign_batch_barcode(db, inv, user.hospital_id)
        _audit(
            db, user, "pharmacy_batch_barcode_assigned", "pharmacy_inventory", inv.id,
            f"Batch barcode {inv.batch_barcode}",
            details={"batch_barcode": inv.batch_barcode, "medicine_id": item.medicine_id},
        )

    if existing and not inv.batch_barcode:
        assign_batch_barcode(db, inv, user.hospital_id)
        _audit(
            db, user, "pharmacy_batch_barcode_assigned", "pharmacy_inventory", inv.id,
            f"Batch barcode {inv.batch_barcode}",
            details={"batch_barcode": inv.batch_barcode, "medicine_id": item.medicine_id},
        )

    db.add(PharmacyStockLedger(
        medicine_id=item.medicine_id, batch_id=inv.id, txn_type="purchase",
        qty_delta=added_qty, reference_type="purchase", reference_id=purchase.id,
        performed_by=user.id, store_id=purchase_store_id,
        hospital_id=user.hospital_id,
        notes=ledger_notes,
    ))
    _propagate_purchase_rates_to_medicine(db, item, purchase)
    return inv


def _medicine_name_map(db: Session, medicine_ids) -> dict:
    """{medicine_id: name} in one query (avoids per-line Medicine lookups)."""
    ids = {m for m in medicine_ids if m is not None}
    if not ids:
        return {}
    return dict(db.query(Medicine.id, Medicine.name).filter(Medicine.id.in_(ids)).all())


def _shape_purchase(p: PharmacyPurchase, db: Session, med_names: Optional[dict] = None) -> PurchaseOut:
    items_out: List[PurchaseItemOut] = []
    items = list(p.items)
    if med_names is None:
        med_names = _medicine_name_map(db, (it.medicine_id for it in items))
    for it in items:
        items_out.append(PurchaseItemOut(
            id=it.id, medicine_id=it.medicine_id, medicine_name=med_names.get(it.medicine_id),
            batch_number=it.batch_number,
            expiry_date=it.expiry_date if it.expiry_date != _EXPIRY_SENTINEL else None,
            mrp=it.mrp or 0.0, quantity=it.quantity, free_quantity=it.free_quantity or 0.0,
            purchase_rate=it.purchase_rate,
            rate_a=getattr(it, "rate_a", 0) or 0.0,
            rate_b=getattr(it, "rate_b", 0) or 0.0,
            strip_conversion_factor=max(1, int(getattr(it, "strip_conversion_factor", 0) or 1)),
            discount_pct=it.discount_pct or 0.0,
            hsn_id=it.hsn_id, tax_amount=it.tax_amount or 0.0,
            line_total=it.line_total or 0.0, inventory_id=it.inventory_id,
            **dict(zip(
                ("sgst_pct", "cgst_pct", "igst_pct"),
                normalized_line_pcts(it.sgst_pct, it.cgst_pct, it.igst_pct),
            )),
        ))
    return PurchaseOut(
        id=p.id, purchase_number=p.purchase_number, entry_date=p.entry_date,
        supplier_id=p.supplier_id, supplier_name=(p.supplier.name if p.supplier else None),
        invoice_number=p.invoice_number, bill_date=p.bill_date,
        payment_type=p.payment_type, purchase_type=p.purchase_type,
        tax_mode=getattr(p, "tax_mode", None) or "exclusive",
        gst_treatment=purchase_treatment(p),
        status=p.status,
        subtotal=p.subtotal or 0.0, total_discount=p.total_discount or 0.0,
        total_tax=p.total_tax or 0.0, grand_total=p.grand_total or 0.0,
        bill_discount_amount=float(getattr(p, "bill_discount_amount", None) or 0.0),
        bill_discount_pct=float(getattr(p, "bill_discount_pct", None) or 0.0),
        notes=p.notes, items=items_out,
        created_at=p.created_at, confirmed_at=p.confirmed_at,
        revoked_at=p.revoked_at, revoke_reason=p.revoke_reason,
        edited_at=p.edited_at, edit_reason=p.edit_reason,
    )


def _check_duplicate_invoice(
    db: Session, *, hospital_id: int, supplier_id: int,
    invoice_number: Optional[str], exclude_purchase_id: Optional[int] = None,
) -> None:
    """Reject a second purchase with the same (supplier, invoice_number).

    Blank/None invoice numbers are allowed to repeat — pharmacies sometimes
    enter cash purchases without an invoice number.
    """
    inv = (invoice_number or "").strip()
    if not inv:
        return
    q = db.query(PharmacyPurchase).filter(
        PharmacyPurchase.hospital_id == hospital_id,
        PharmacyPurchase.supplier_id == supplier_id,
        PharmacyPurchase.invoice_number == inv,
    )
    if exclude_purchase_id is not None:
        q = q.filter(PharmacyPurchase.id != exclude_purchase_id)
    dup = q.first()
    if dup:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invoice #{inv} already entered for this supplier "
                f"on {dup.entry_date} ({dup.purchase_number})."
            ),
        )


@router.post("/purchases", response_model=PurchaseOut, status_code=201)
def create_purchase(
    data: PurchaseIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "create_purchase")),
):
    sup = db.query(PharmacySupplier).filter(
        PharmacySupplier.id == data.supplier_id,
        PharmacySupplier.hospital_id == current_user.hospital_id,
    ).first()
    if not sup:
        raise HTTPException(status_code=400, detail="Invalid supplier")

    _validate_purchase_items(data.items)

    _check_duplicate_invoice(
        db, hospital_id=current_user.hospital_id,
        supplier_id=data.supplier_id, invoice_number=data.invoice_number,
    )

    purchase_store_id = resolve_store_id(
        db, current_user, data.store_id, require_purchase_store=True,
    )

    purchase = PharmacyPurchase(
        purchase_number=_next_purchase_number(db, current_user.hospital_id),
        entry_date=data.entry_date, supplier_id=data.supplier_id,
        invoice_number=data.invoice_number, bill_date=data.bill_date,
        payment_type=data.payment_type, purchase_type=data.purchase_type,
        tax_mode=data.tax_mode or "exclusive",
        gst_treatment=supplier_gst_treatment(sup),
        status="draft", notes=data.notes,
        bill_discount_amount=data.bill_discount_amount or 0.0,
        bill_discount_pct=data.bill_discount_pct or 0.0,
        created_by=current_user.id, store_id=purchase_store_id,
        hospital_id=current_user.hospital_id,
    )
    db.add(purchase)
    # P3.3: handle concurrent-draft race on the per-day sequence.
    _flush_with_number_retry(
        db, purchase,
        regen=lambda: _next_purchase_number(db, current_user.hospital_id),
        set_attr="purchase_number",
    )

    for item in data.items:
        med = db.query(Medicine).filter(
            Medicine.id == item.medicine_id, Medicine.hospital_id == current_user.hospital_id,
        ).first()
        if not med:
            raise HTTPException(status_code=400, detail=f"Invalid medicine_id {item.medicine_id}")
        row = PharmacyPurchaseItem(
            purchase_id=purchase.id, medicine_id=item.medicine_id,
            batch_number=item.batch_number,
            expiry_date=item.expiry_date or _EXPIRY_SENTINEL,
            mrp=item.mrp, quantity=item.quantity, free_quantity=item.free_quantity,
            purchase_rate=item.purchase_rate,
            rate_a=item.rate_a or med.rate_a or 0.0,
            rate_b=item.rate_b or med.rate_b or 0.0,
            strip_conversion_factor=item.strip_conversion_factor or med.strip_conversion_factor or 1,
            discount_pct=item.discount_pct,
            hsn_id=item.hsn_id or med.hsn_id,
        )
        db.add(row)
    db.flush()
    db.refresh(purchase)
    _recompute_purchase_totals(purchase, db)
    db.commit(); db.refresh(purchase)

    _audit(db, current_user, "create_purchase", "pharmacy_purchase", purchase.id,
           f"Drafted purchase {purchase.purchase_number} ({len(data.items)} items, ₹{purchase.grand_total})")
    return _shape_purchase(purchase, db)


@router.put("/purchases/{pid}", response_model=PurchaseOut)
def edit_purchase(
    pid: int, data: PurchaseEditIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "edit_purchase")),
):
    purchase = db.query(PharmacyPurchase).filter(
        PharmacyPurchase.id == pid,
        PharmacyPurchase.hospital_id == current_user.hospital_id,
    ).first()
    if not purchase:
        raise HTTPException(status_code=404, detail="Purchase not found")
    if purchase.status not in ("draft", "confirmed"):
        raise HTTPException(status_code=400, detail=f"Cannot edit a {purchase.status} purchase")

    is_confirmed = purchase.status == "confirmed"
    reason = (data.reason or "").strip()
    if is_confirmed:
        if len(reason) < 2:
            raise HTTPException(status_code=400, detail="Reason is required to edit a confirmed purchase")
        if not data.items:
            raise HTTPException(status_code=400, detail="Cannot leave purchase empty")

    sup = db.query(PharmacySupplier).filter(
        PharmacySupplier.id == data.supplier_id,
        PharmacySupplier.hospital_id == current_user.hospital_id,
    ).first()
    if not sup:
        raise HTTPException(status_code=400, detail="Invalid supplier")

    _validate_purchase_items(data.items)

    _check_duplicate_invoice(
        db, hospital_id=current_user.hospital_id,
        supplier_id=data.supplier_id, invoice_number=data.invoice_number,
        exclude_purchase_id=purchase.id,
    )

    old_lines: List[dict] = []
    if is_confirmed:
        _validate_confirmed_purchase_edit(db, purchase, data.items)
        if data.store_id is not None:
            new_store = resolve_store_id(
                db, current_user, data.store_id, require_purchase_store=True,
            )
            if new_store != purchase.store_id:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot change store on a confirmed purchase",
                )
        # Snapshot pre-edit lines so we can delta stock and update ledger in place.
        for old in list(purchase.items):
            old_lines.append({
                "key": _batch_key(
                    old.medicine_id, old.batch_number,
                    old.expiry_date or _EXPIRY_SENTINEL,
                ),
                "received": _purchase_received_base_qty(old),
                "free_base": (
                    float(old.free_quantity or 0) * _purchase_strip_factor(old)
                ),
                "inventory_id": old.inventory_id,
            })

    purchase.entry_date = data.entry_date
    purchase.supplier_id = data.supplier_id
    purchase.invoice_number = data.invoice_number
    purchase.bill_date = data.bill_date
    purchase.payment_type = data.payment_type
    purchase.purchase_type = data.purchase_type
    purchase.tax_mode = data.tax_mode or "exclusive"
    purchase.gst_treatment = supplier_gst_treatment(sup)
    purchase.notes = data.notes
    purchase.bill_discount_amount = data.bill_discount_amount or 0.0
    purchase.bill_discount_pct = data.bill_discount_pct or 0.0
    if data.store_id is not None and not is_confirmed:
        purchase.store_id = resolve_store_id(
            db, current_user, data.store_id, require_purchase_store=True,
        )

    for old in list(purchase.items):
        db.delete(old)
    db.flush()
    for item in data.items:
        med = db.query(Medicine).filter(
            Medicine.id == item.medicine_id, Medicine.hospital_id == current_user.hospital_id,
        ).first()
        if not med:
            raise HTTPException(status_code=400, detail=f"Invalid medicine_id {item.medicine_id}")
        db.add(PharmacyPurchaseItem(
            purchase_id=purchase.id, medicine_id=item.medicine_id,
            batch_number=item.batch_number,
            expiry_date=item.expiry_date or _EXPIRY_SENTINEL,
            mrp=item.mrp, quantity=item.quantity, free_quantity=item.free_quantity,
            purchase_rate=item.purchase_rate,
            rate_a=item.rate_a or med.rate_a or 0.0,
            rate_b=item.rate_b or med.rate_b or 0.0,
            strip_conversion_factor=item.strip_conversion_factor or med.strip_conversion_factor or 1,
            discount_pct=item.discount_pct,
            hsn_id=item.hsn_id or med.hsn_id,
        ))
    db.flush(); db.refresh(purchase)
    _recompute_purchase_totals(purchase, db)

    if is_confirmed:
        purchase_store_id = purchase.store_id or resolve_store_id(
            db, current_user, None, require_purchase_store=True,
        )
        purchase.store_id = purchase_store_id
        old_map = {snap["key"]: snap for snap in old_lines}
        matched_keys = set()
        ledger_notes = f"Edited purchase {purchase.purchase_number}: {reason}"
        for item in purchase.items:
            key = _batch_key(
                item.medicine_id, item.batch_number,
                item.expiry_date or _EXPIRY_SENTINEL,
            )
            if key in old_map:
                matched_keys.add(key)
                snap = old_map[key]
                inv = _sync_existing_purchase_line_on_edit(
                    db, item, purchase, current_user, purchase_store_id,
                    old_inventory_id=snap["inventory_id"],
                    old_received=snap["received"],
                    old_free_base=snap["free_base"],
                    ledger_notes=ledger_notes,
                )
            else:
                inv = _apply_purchase_item_to_inventory(
                    db, item, purchase, current_user, purchase_store_id,
                    ledger_notes=ledger_notes,
                )
            item.inventory_id = inv.id
        for key, snap in old_map.items():
            if key not in matched_keys:
                _drop_purchase_line_stock_on_edit(db, purchase, snap)
        purchase.edited_by = current_user.id
        purchase.edited_at = datetime.now()
        purchase.edit_reason = reason
        db.commit(); db.refresh(purchase)
        _audit(
            db, current_user, "edit_purchase", "pharmacy_purchase", purchase.id,
            f"Edited confirmed purchase {purchase.purchase_number}: {reason}",
        )
        return _shape_purchase(purchase, db)

    db.commit(); db.refresh(purchase)
    _audit(db, current_user, "edit_purchase", "pharmacy_purchase", purchase.id,
           f"Edited draft purchase {purchase.purchase_number}")
    return _shape_purchase(purchase, db)


@router.post("/purchases/{pid}/confirm", response_model=PurchaseOut)
def confirm_purchase(
    pid: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "confirm_purchase")),
):
    """Commit a draft purchase to inventory.

    For each item: create a `pharmacy_inventory` batch row (or merge into an
    existing same-batch+same-medicine row), then write a `pharmacy_stock_ledger`
    entry of `txn_type='purchase'`. Sets purchase status='confirmed' and
    propagates each item's MRP and P-Rate back to the medicine master.
    """
    purchase = db.query(PharmacyPurchase).filter(
        PharmacyPurchase.id == pid,
        PharmacyPurchase.hospital_id == current_user.hospital_id,
    ).first()
    if not purchase:
        raise HTTPException(status_code=404, detail="Purchase not found")
    if purchase.status != "draft":
        raise HTTPException(status_code=400, detail=f"Purchase already {purchase.status}")
    if not purchase.items:
        raise HTTPException(status_code=400, detail="Cannot confirm an empty purchase")

    purchase_store_id = purchase.store_id or resolve_store_id(
        db, current_user, None, require_purchase_store=True,
    )
    purchase.store_id = purchase_store_id

    # Drafts follow the supplier's current GST type up to the moment of confirm.
    purchase.gst_treatment = supplier_gst_treatment(purchase.supplier)
    _recompute_purchase_totals(purchase, db)  # safety re-calc

    for item in purchase.items:
        inv = _apply_purchase_item_to_inventory(
            db, item, purchase, current_user, purchase_store_id,
            ledger_notes=f"Confirmed purchase {purchase.purchase_number}",
        )
        item.inventory_id = inv.id

    purchase.status = "confirmed"
    purchase.confirmed_by = current_user.id
    purchase.confirmed_at = datetime.now()
    db.commit(); db.refresh(purchase)
    _audit(db, current_user, "confirm_purchase", "pharmacy_purchase", purchase.id,
           f"Confirmed purchase {purchase.purchase_number} — {len(purchase.items)} batches into stock")
    return _shape_purchase(purchase, db)


class RevokePurchaseIn(BaseModel):
    reason: str = Field(..., min_length=2, max_length=500)


class RevokeItemResult(BaseModel):
    medicine_id: int
    medicine_name: Optional[str] = None
    batch_number: str
    received_qty: float        # paid + free originally received from this purchase line
    sold_qty: float            # already sold / dispensed (cannot reverse)
    reversed_qty: float        # what we just took back from stock


class RevokePurchaseResult(BaseModel):
    id: int
    purchase_number: str
    status: str
    fully_reversed: bool
    items: List[RevokeItemResult]


@router.post("/purchases/{pid}/revoke", response_model=RevokePurchaseResult)
def revoke_purchase(
    pid: int,
    data: RevokePurchaseIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "revoke_purchase")),
):
    """Proportional revoke of a confirmed purchase.

    For each item we reverse only the un-sold portion:
      received = (item.quantity + item.free_quantity) × strip_conversion_factor
                 (purchase qty is strips; stock is base tablets)
      sold = sum of |qty_delta| for ledger entries of type sale / rx_dispense
             that reference this purchase's inventory batch
      reversed = max(0, received - sold)

    If `reversed == 0` for every item the call fails — nothing to take back.
    Otherwise stock is decremented (clamped at 0), the batch is deactivated
    if it hits zero, a reverse ledger entry is written per item, and
    purchase.status becomes `revoked` (nothing sold) or `revoked_partial`.

    If this purchase's entry_date was the master's `last_purchase_date` for a
    given medicine, that medicine's mrp / purchase_rate are rolled back to the
    next-most-recent confirmed (non-revoked) purchase's values.
    """
    purchase = db.query(PharmacyPurchase).filter(
        PharmacyPurchase.id == pid,
        PharmacyPurchase.hospital_id == current_user.hospital_id,
    ).first()
    if not purchase:
        raise HTTPException(status_code=404, detail="Purchase not found")
    if purchase.status != "confirmed":
        raise HTTPException(status_code=400, detail=f"Cannot revoke a {purchase.status} purchase")
    if not purchase.items:
        raise HTTPException(status_code=400, detail="Purchase has no items")

    results: List[RevokeItemResult] = []
    any_sold = False
    any_reversed = False

    for item in purchase.items:
        received = _purchase_received_base_qty(item)
        batch_id = item.inventory_id
        sold = 0.0
        if batch_id:
            sold = _sold_qty_for_batch(db, batch_id)
        reversible = max(0.0, received - sold)
        med = db.query(Medicine).filter(Medicine.id == item.medicine_id).first()
        med_name = med.name if med else None

        if sold > 0:
            any_sold = True

        if reversible > 0 and batch_id:
            batch = db.query(PharmacyInventory).filter(PharmacyInventory.id == batch_id).first()
            if batch:
                # Clamp at 0 in case prior adjustments already drove stock below
                # what we'd want to reverse — never push qty_in_stock negative.
                take = min(reversible, float(batch.quantity_in_stock or 0))
                batch.quantity_in_stock = float(batch.quantity_in_stock or 0) - take
                if (batch.quantity_in_stock or 0) <= 0:
                    batch.quantity_in_stock = 0
                    batch.is_active = False
                db.add(PharmacyStockLedger(
                    medicine_id=item.medicine_id, batch_id=batch.id,
                    txn_type="purchase_revoke", qty_delta=-take,
                    reference_type="purchase", reference_id=purchase.id,
                    performed_by=current_user.id,
                    hospital_id=current_user.hospital_id,
                    notes=f"Revoke purchase {purchase.purchase_number}: {data.reason}",
                ))
                if take > 0:
                    any_reversed = True
                reversible = take  # actual reversed

        results.append(RevokeItemResult(
            medicine_id=item.medicine_id, medicine_name=med_name,
            batch_number=item.batch_number,
            received_qty=received, sold_qty=sold, reversed_qty=reversible,
        ))

    if not any_reversed:
        raise HTTPException(
            status_code=400,
            detail=(
                "Nothing to revoke — every item on this purchase has either "
                "already been fully sold/dispensed or its batch is empty."
            ),
        )

    # Roll back the medicine master price if this purchase was the latest source.
    # For each medicine touched, find the most recent OTHER confirmed purchase
    # and reapply its rates; if none exists, clear last_purchase_date.
    touched_med_ids = {item.medicine_id for item in purchase.items}
    for mid in touched_med_ids:
        med = db.query(Medicine).filter(Medicine.id == mid).first()
        if not med:
            continue
        if med.last_purchase_date and med.last_purchase_date == purchase.entry_date:
            prev = (
                db.query(PharmacyPurchase, PharmacyPurchaseItem)
                .join(PharmacyPurchaseItem, PharmacyPurchaseItem.purchase_id == PharmacyPurchase.id)
                .filter(
                    PharmacyPurchaseItem.medicine_id == mid,
                    PharmacyPurchase.hospital_id == current_user.hospital_id,
                    PharmacyPurchase.status == "confirmed",
                    PharmacyPurchase.id != purchase.id,
                )
                .order_by(PharmacyPurchase.entry_date.desc(), PharmacyPurchase.id.desc())
                .first()
            )
            if prev:
                _, prev_item = prev
                if prev_item.purchase_rate:
                    med.purchase_rate = prev_item.purchase_rate
                if prev_item.mrp:
                    med.mrp = prev_item.mrp
                med.last_purchase_date = prev[0].entry_date
            else:
                med.last_purchase_date = None

    purchase.status = "revoked_partial" if any_sold else "revoked"
    purchase.revoked_by = current_user.id
    purchase.revoked_at = datetime.now()
    purchase.revoke_reason = data.reason

    db.commit()
    db.refresh(purchase)
    _audit(
        db, current_user, "revoke_purchase", "pharmacy_purchase", purchase.id,
        f"Revoked purchase {purchase.purchase_number} "
        f"({'partial' if any_sold else 'full'}): {data.reason}",
    )
    return RevokePurchaseResult(
        id=purchase.id, purchase_number=purchase.purchase_number,
        status=purchase.status, fully_reversed=not any_sold, items=results,
    )


@router.delete("/purchases/{pid}", status_code=204)
def delete_purchase(
    pid: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "delete_purchase")),
):
    """Permanently remove a revoked purchase header and its line items.

    Allowed only for `revoked` / `revoked_partial`. Inventory batches and sale
    history are left intact (purchase_id on batches is cleared); purchase
    ledger rows for this document are removed.
    """
    purchase = db.query(PharmacyPurchase).filter(
        PharmacyPurchase.id == pid,
        PharmacyPurchase.hospital_id == current_user.hospital_id,
    ).first()
    if not purchase:
        raise HTTPException(status_code=404, detail="Purchase not found")
    if purchase.status not in ("revoked", "revoked_partial"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Only revoked purchases can be deleted "
                f"(current status is '{purchase.status}')"
            ),
        )

    purchase_number = purchase.purchase_number
    status_was = purchase.status

    db.query(PharmacyInventory).filter(
        PharmacyInventory.purchase_id == purchase.id,
        PharmacyInventory.hospital_id == current_user.hospital_id,
    ).update({PharmacyInventory.purchase_id: None}, synchronize_session=False)

    db.query(PharmacyStockLedger).filter(
        PharmacyStockLedger.reference_type == "purchase",
        PharmacyStockLedger.reference_id == purchase.id,
        PharmacyStockLedger.hospital_id == current_user.hospital_id,
    ).delete(synchronize_session=False)

    db.delete(purchase)
    db.commit()
    _audit(
        db, current_user, "delete_purchase", "pharmacy_purchase", pid,
        f"Deleted {status_was} purchase {purchase_number}",
    )
    return None


@router.get("/purchases", response_model=List[PurchaseOut])
def list_purchases(
    status: Optional[str] = None,
    supplier_id: Optional[int] = None,
    store_id: Optional[int] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    search: Optional[str] = None,
    limit: int = 200,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_purchases")),
):
    q = db.query(PharmacyPurchase).filter(PharmacyPurchase.hospital_id == current_user.hospital_id)
    if store_id is not None:
        sid = resolve_store_id(db, current_user, store_id)
        q = q.filter(PharmacyPurchase.store_id == sid)
    if status:
        q = q.filter(PharmacyPurchase.status == status)
    if supplier_id:
        q = q.filter(PharmacyPurchase.supplier_id == supplier_id)
    if date_from:
        q = q.filter(PharmacyPurchase.entry_date >= date_from)
    if date_to:
        q = q.filter(PharmacyPurchase.entry_date <= date_to)
    if search:
        like = f"%{search.strip()}%"
        q = q.filter(or_(
            PharmacyPurchase.purchase_number.ilike(like),
            PharmacyPurchase.invoice_number.ilike(like),
            PharmacyPurchase.supplier.has(PharmacySupplier.name.ilike(like)),
        ))
    rows = (
        q.options(selectinload(PharmacyPurchase.items), joinedload(PharmacyPurchase.supplier))
        .order_by(PharmacyPurchase.entry_date.desc(), PharmacyPurchase.id.desc()).limit(limit).all()
    )
    med_names = _medicine_name_map(db, (it.medicine_id for p in rows for it in p.items))
    return [_shape_purchase(p, db, med_names) for p in rows]


@router.get("/purchases/{pid}", response_model=PurchaseOut)
def get_purchase(
    pid: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_purchases")),
):
    """Resolve by numeric id, purchase_number, or supplier invoice_number."""
    q = db.query(PharmacyPurchase).filter(
        PharmacyPurchase.hospital_id == current_user.hospital_id,
    )
    key = (pid or "").strip()
    p = None
    if key.isdigit():
        p = q.filter(PharmacyPurchase.id == int(key)).first()
    if not p and key:
        p = q.filter(PharmacyPurchase.purchase_number == key).first()
    if not p and key:
        p = q.filter(PharmacyPurchase.invoice_number == key).first()
    if not p:
        raise HTTPException(status_code=404, detail="Purchase not found")
    return _shape_purchase(p, db)


# ============================================================================
# POS Sales (Section F)
# ============================================================================

class SaleItemIn(BaseModel):
    medicine_id: int
    prescription_item_id: Optional[int] = None
    qty_tabs: float = 0.0
    qty_strips: float = 0.0
    # Legacy single-unit payload (still accepted for older clients)
    quantity: Optional[float] = None
    qty_unit: Optional[str] = Field(None, pattern="^(tablet|strip)$")
    free_quantity: float = 0.0
    batch_id: Optional[int] = None
    # Optional strip-rate override for this sale only. A value that differs
    # from the batch/medicine catalog rate is a rate override: applied directly
    # for pharmacy_admin / hospital_admin / super_admin; any other seller must
    # send ``rate_override_approval`` — a token from
    # POST /api/pharmacy/rate-override/approve (403 otherwise).
    rate: Optional[float] = None
    rate_override_reason: Optional[str] = Field(None, max_length=300)
    rate_override_approval: Optional[str] = Field(None, max_length=4000)
    rate_tier: str = Field("A", pattern="^[AB]$")
    discount_pct: float = 0.0
    barcode_scanned: bool = False

    @field_validator("rate", "discount_pct", mode="before")
    @classmethod
    def _round_sale_money(cls, v):
        if v is None or v == "":
            return None if v is None else 0.0
        return round_money(v)

    @field_validator("rate")
    @classmethod
    def _rate_not_negative(cls, v):
        if v is not None and v < 0:
            raise ValueError("Rate cannot be negative")
        return v


class SaleItemOut(BaseModel):
    id: int
    medicine_id: int
    medicine_name: Optional[str] = None
    batch_id: int
    batch_number: Optional[str] = None
    quantity: float
    free_quantity: float
    sale_qty: Optional[float] = None
    sale_qty_unit: Optional[str] = None
    sale_qty_tabs: Optional[float] = None
    sale_qty_strips: Optional[float] = None
    qty_display: Optional[str] = None
    rate: float
    rate_tier: str
    discount_pct: float
    tax_pct: float
    sgst_pct: float = 0.0
    cgst_pct: float = 0.0
    line_total: float
    barcode_scanned: bool
    rate_overridden: bool = False
    original_strip_rate: Optional[float] = None
    override_strip_rate: Optional[float] = None
    rate_overridden_by_id: Optional[int] = None
    rate_override_reason: Optional[str] = None
    rate_override_requested_by_id: Optional[int] = None
    rate_overridden_by_name: Optional[str] = None
    rate_override_requested_by_name: Optional[str] = None
    # Invoice / print enrichment (optional on API responses)
    manufacturer: Optional[str] = None
    schedule: Optional[str] = None
    expiry_date: Optional[str] = None
    hsn_code: Optional[str] = None

    class Config: from_attributes = True


class SaleIn(BaseModel):
    payment_type: str = Field("cash", pattern="^(cash|credit)$")
    # Amount received at the counter. Omitted -> payment_type decides
    # (cash = full, credit = nothing). Part amount -> partial, balance on credit.
    amount_paid: Optional[float] = Field(None, ge=0)
    payment_method: Optional[str] = Field(None, max_length=30)  # cash | upi | card ...
    payment_reference: Optional[str] = Field(None, max_length=100)
    prescription_id: Optional[int] = None
    store_id: Optional[int] = None
    tax_mode: str = Field("inclusive", pattern="^(exclusive|inclusive)$")
    billing_mode: str = Field(
        "cash_at_pharmacy",
        pattern="^(inpatient_bill|cash_at_pharmacy)$",
        description="inpatient_bill: defer to admission bill; cash_at_pharmacy: collect now",
    )
    patient_phone: Optional[str] = None
    patient_ip_id: Optional[str] = None
    patient_name: Optional[str] = None
    patient_address: Optional[str] = None
    doctor_number: Optional[str] = None
    doctor_name: Optional[str] = None
    bill_discount_amount: float = 0.0
    items: List[SaleItemIn] = Field(..., min_length=1)

    @field_validator("bill_discount_amount", mode="before")
    @classmethod
    def _round_bill_discount(cls, v):
        if v is None or v == "":
            return 0.0
        return round_money(v)


class SaleEditIn(SaleIn):
    reason: str = Field(..., min_length=2, max_length=500)


class SaleOut(BaseModel):
    id: int
    sale_number: str
    sale_date: datetime
    payment_type: str
    patient_phone: Optional[str] = None
    patient_ip_id: Optional[str] = None
    patient_name: Optional[str] = None
    patient_address: Optional[str] = None
    doctor_number: Optional[str] = None
    doctor_name: Optional[str] = None
    subtotal: float
    discount_total: float
    bill_discount_amount: float = 0.0
    tax_total: float
    grand_total: float
    tax_mode: str = "inclusive"
    status: str
    billing_mode: str = "cash_at_pharmacy"
    admission_id: Optional[int] = None
    admission_number: Optional[str] = None
    inpatient_bill_id: Optional[int] = None
    store_id: Optional[int] = None
    stock_affected: bool = True
    amount_paid: float = 0.0
    balance_due: float = 0.0
    payment_state: str = "paid"
    # Excl. GST, as sold. Only filled for users who may see cost (view_reports).
    margin_amount: Optional[float] = None
    margin_pct: Optional[float] = None
    margin_cost_missing: bool = False
    items: List[SaleItemOut] = Field(default_factory=list)
    created_at: datetime

    class Config: from_attributes = True


def _parse_sale_item_qty(line: SaleItemIn, med: Medicine) -> tuple[float, float]:
    """Normalize POS line to (qty_tabs, qty_strips)."""
    tabs = float(line.qty_tabs or 0)
    strips = float(line.qty_strips or 0)
    if tabs > 0 or strips > 0:
        return tabs, strips
    # Legacy: single quantity + unit
    if line.quantity is not None and float(line.quantity) > 0:
        qty = float(line.quantity)
        if line.qty_unit == "strip":
            return 0.0, qty
        if line.qty_unit == "tablet":
            return qty, 0.0
        # Default unknown legacy to tablets
        return qty, 0.0
    return tabs, strips


def _next_sale_number(db: Session, hospital_id: int) -> str:
    today = date.today()
    prefix = f"SALE-{today.strftime('%y%m%d')}-"
    last = db.query(PharmacySale).filter(
        PharmacySale.sale_number.like(prefix + "%"),
        PharmacySale.hospital_id == hospital_id,
    ).order_by(PharmacySale.sale_number.desc()).first()
    seq = 1
    if last:
        try:
            seq = int(last.sale_number.rsplit("-", 1)[-1]) + 1
        except Exception:
            seq = 1
    return f"{prefix}{seq:04d}"


def _flush_with_number_retry(db: Session, target, *, regen, set_attr: str, retries: int = 3):
    """Flush `target` and, on a unique-constraint violation against `set_attr`,
    re-mint the number via `regen()` and try again up to `retries` times.

    Used for sale_number / purchase_number which are globally unique on the
    column but minted by a "MAX seq + 1" lookup that two concurrent inserts
    can race against.
    """
    last_err = None
    for _ in range(retries):
        try:
            db.flush()
            return
        except IntegrityError as e:
            last_err = e
            db.rollback()
            # IntegrityError invalidates `target` from the session; re-attach
            # with a freshly minted number and try again.
            setattr(target, set_attr, regen())
            db.add(target)
    raise last_err  # propagated, caller decides how to surface


def _pick_fifo_batches(db: Session, *, medicine_id: int, qty_needed: float, hospital_id: int, store_id: Optional[int] = None):
    """Return [(batch_row, qty_to_take), ...] picking nearest-expiry first
    (First-Expiry-First-Out). Ties on expiry break on insertion order, so
    older receipts of the same expiry date still flow out first. Sentinel
    expiry dates (no-expiry stock) sort to the back automatically.

    Function name keeps the historical _pick_fifo_batches for callsite
    compatibility but the policy is FEFO as of Pharmacy P0 #2.

    Raises 400 if total available across all active batches < qty_needed.
    """
    # P3.2: lock the candidate inventory rows for the duration of this tx so
    # two concurrent sales can't both read the same quantity and oversell. No-op
    # on SQLite (relies on BEGIN IMMEDIATE serialization); real effect on
    # Postgres/MySQL deployments.
    avail = db.query(PharmacyInventory).filter(
        PharmacyInventory.medicine_id == medicine_id,
        PharmacyInventory.hospital_id == hospital_id,
        PharmacyInventory.is_active == True,  # noqa: E712
        PharmacyInventory.quantity_in_stock > 0,
    )
    if store_id is not None:
        avail = avail.filter(PharmacyInventory.store_id == store_id)
    avail = avail.order_by(
        PharmacyInventory.expiry_date.asc(),
        PharmacyInventory.id.asc(),
    ).with_for_update().all()
    total = sum((b.quantity_in_stock or 0) for b in avail)
    if total < qty_needed:
        raise HTTPException(status_code=400,
                            detail=f"Insufficient stock for medicine {medicine_id}: need {qty_needed}, have {total}")
    picks = []
    remaining = qty_needed
    for b in avail:
        if remaining <= 0:
            break
        take = min(remaining, b.quantity_in_stock or 0)
        picks.append((b, take))
        remaining -= take
    return picks


def _medicine_is_scheduled(med: Optional[Medicine]) -> bool:
    """Schedule H/H1, narcotic, tramadol, and other controlled drugs."""
    if not med:
        return False
    return any((
        getattr(med, "is_schedule_h", False),
        getattr(med, "is_schedule_h1", False),
        getattr(med, "is_narcotic", False),
        getattr(med, "is_tramadol", False),
        getattr(med, "is_controlled", False),
    ))


def _require_doctor_for_scheduled_items(db: Session, hospital_id: int, items, doctor_name: Optional[str]) -> None:
    ids = [it.medicine_id for it in items if getattr(it, "medicine_id", None)]
    if not ids:
        return
    meds = db.query(Medicine).filter(
        Medicine.id.in_(ids),
        Medicine.hospital_id == hospital_id,
    ).all()
    scheduled = [m for m in meds if _medicine_is_scheduled(m)]
    if scheduled and not (doctor_name or "").strip():
        names = ", ".join(m.name for m in scheduled[:3])
        raise HTTPException(
            status_code=400,
            detail=f"Doctor name is required for scheduled drugs ({names})",
        )


def _medicine_schedule_label(med: Optional[Medicine]) -> str:
    if not med:
        return ""
    if getattr(med, "is_schedule_h1", False):
        return "H1"
    if getattr(med, "is_schedule_h", False):
        return "H"
    return ""


def _medicine_manufacturer_name(db: Session, med: Optional[Medicine]) -> str:
    if not med:
        return ""
    if getattr(med, "company_id", None):
        co = db.query(PharmacyCompany).filter(PharmacyCompany.id == med.company_id).first()
        if co and co.name:
            return co.name
    return (med.manufacturer or "").strip()


def _resolve_line_hsn_code(db: Session, med: Optional[Medicine], batch: Optional[PharmacyInventory]) -> str:
    hsn_id = None
    if batch and getattr(batch, "hsn_id", None):
        hsn_id = batch.hsn_id
    elif med and getattr(med, "hsn_id", None):
        hsn_id = med.hsn_id
    if not hsn_id:
        return ""
    hsn = db.query(PharmacyHSN).filter(PharmacyHSN.id == hsn_id).first()
    return (hsn.code if hsn else "") or ""


def _user_name_cached(db: Session, user_id: Optional[int], cache: dict) -> Optional[str]:
    if not user_id:
        return None
    if user_id not in cache:
        u = db.query(User).filter(User.id == user_id).first()
        cache[user_id] = (
            (f"{u.first_name or ''} {u.last_name or ''}".strip() or u.username) if u else None
        )
    return cache[user_id]


def _build_sale_shape_ctx(db: Session, sales) -> dict:
    """Prefetch everything ``_shape_sale`` needs for many sales in a handful of
    bulk queries (medicines, batches, companies, HSN codes, Rx admission links,
    admission numbers) instead of 4+ queries per sale line."""
    sales = list(sales)
    items = [it for sa in sales for it in sa.items]
    med_ids = {it.medicine_id for it in items if it.medicine_id is not None}
    batch_ids = {it.batch_id for it in items if it.batch_id is not None}
    meds = (
        {m.id: m for m in db.query(Medicine).filter(Medicine.id.in_(med_ids)).all()}
        if med_ids else {}
    )
    batches = (
        {b.id: b for b in db.query(PharmacyInventory).filter(PharmacyInventory.id.in_(batch_ids)).all()}
        if batch_ids else {}
    )
    company_ids = {m.company_id for m in meds.values() if getattr(m, "company_id", None)}
    companies = (
        {c.id: c for c in db.query(PharmacyCompany).filter(PharmacyCompany.id.in_(company_ids)).all()}
        if company_ids else {}
    )
    hsn_ids = {b.hsn_id for b in batches.values() if getattr(b, "hsn_id", None)}
    hsn_ids |= {m.hsn_id for m in meds.values() if getattr(m, "hsn_id", None)}
    hsns = (
        {h.id: h for h in db.query(PharmacyHSN).filter(PharmacyHSN.id.in_(hsn_ids)).all()}
        if hsn_ids else {}
    )
    # Display admission: sale.admission_id, else the first Rx linked to the sale.
    display_adm: dict = {}
    need_rx = [sa.id for sa in sales if not getattr(sa, "admission_id", None)]
    rx_first: dict = {}
    if need_rx:
        for rx_sale_id, rx_adm_id in (
            db.query(Prescription.pharmacy_sale_id, Prescription.admission_id)
            .filter(Prescription.pharmacy_sale_id.in_(need_rx))
            .order_by(Prescription.id.asc())
            .all()
        ):
            rx_first.setdefault(rx_sale_id, rx_adm_id)
    for sa in sales:
        display_adm[sa.id] = getattr(sa, "admission_id", None) or rx_first.get(sa.id) or None
    adm_numbers = _admission_number_map(db, display_adm.values())
    return {
        "meds": meds, "batches": batches, "companies": companies, "hsns": hsns,
        "display_adm": display_adm, "adm_numbers": adm_numbers, "names": {},
    }


def _shape_sale(s: PharmacySale, db: Session, ctx: Optional[dict] = None) -> SaleOut:
    if ctx is None:
        ctx = _build_sale_shape_ctx(db, [s])
    items_out: List[SaleItemOut] = []
    _names: dict = ctx["names"]
    _meds = ctx["meds"]
    _batches = ctx["batches"]
    for it in s.items:
        med = _meds.get(it.medicine_id)
        batch = _batches.get(it.batch_id)
        _co = None
        if med is not None and getattr(med, "company_id", None):
            _co = ctx["companies"].get(med.company_id)
        if med is None:
            _manufacturer = ""
        elif _co is not None and _co.name:
            _manufacturer = _co.name
        else:
            _manufacturer = (med.manufacturer or "").strip()
        _hsn_id = None
        if batch is not None and getattr(batch, "hsn_id", None):
            _hsn_id = batch.hsn_id
        elif med is not None and getattr(med, "hsn_id", None):
            _hsn_id = med.hsn_id
        if not _hsn_id:
            _hsn_code = ""
        else:
            _hsn = ctx["hsns"].get(_hsn_id)
            _hsn_code = (_hsn.code if _hsn else "") or ""
        exp = None
        if batch and batch.expiry_date:
            exp = batch.expiry_date.isoformat() if hasattr(batch.expiry_date, "isoformat") else str(batch.expiry_date)
        items_out.append(SaleItemOut(
            id=it.id, medicine_id=it.medicine_id,
            medicine_name=med.name if med else None,
            batch_id=it.batch_id, batch_number=batch.batch_number if batch else None,
            quantity=it.quantity, free_quantity=it.free_quantity or 0.0,
            sale_qty=it.sale_qty, sale_qty_unit=it.sale_qty_unit,
            sale_qty_tabs=it.sale_qty_tabs, sale_qty_strips=it.sale_qty_strips,
            qty_display=format_sale_qty_display(
                quantity=it.quantity or 0,
                sale_qty_tabs=it.sale_qty_tabs,
                sale_qty_strips=it.sale_qty_strips,
                sale_qty=it.sale_qty,
                sale_qty_unit=it.sale_qty_unit,
            ),
            rate=it.rate, rate_tier=it.rate_tier or "A",
            discount_pct=it.discount_pct or 0.0, tax_pct=it.tax_pct or 0.0,
            sgst_pct=float(getattr(it, "sgst_pct", None) or 0.0),
            cgst_pct=float(getattr(it, "cgst_pct", None) or 0.0),
            line_total=it.line_total or 0.0, barcode_scanned=bool(it.barcode_scanned),
            rate_overridden=bool(getattr(it, "rate_overridden", False)),
            original_strip_rate=getattr(it, "original_strip_rate", None),
            override_strip_rate=getattr(it, "override_strip_rate", None),
            rate_overridden_by_id=getattr(it, "rate_overridden_by_id", None),
            rate_override_reason=getattr(it, "rate_override_reason", None),
            rate_override_requested_by_id=getattr(it, "rate_override_requested_by_id", None),
            rate_overridden_by_name=(
                _user_name_cached(db, it.rate_overridden_by_id, _names)
                if getattr(it, "rate_overridden", False) else None
            ),
            rate_override_requested_by_name=(
                _user_name_cached(db, getattr(it, "rate_override_requested_by_id", None), _names)
                if getattr(it, "rate_overridden", False) else None
            ),
            manufacturer=_manufacturer,
            schedule=_medicine_schedule_label(med),
            expiry_date=exp,
            hsn_code=_hsn_code,
        ))
    return SaleOut(
        id=s.id, sale_number=s.sale_number, sale_date=s.sale_date,
        payment_type=s.payment_type, patient_phone=s.patient_phone,
        patient_ip_id=s.patient_ip_id, patient_name=s.patient_name,
        patient_address=s.patient_address, doctor_number=s.doctor_number,
        doctor_name=s.doctor_name,
        subtotal=s.subtotal or 0.0, discount_total=s.discount_total or 0.0,
        bill_discount_amount=float(getattr(s, "bill_discount_amount", None) or 0.0),
        tax_total=s.tax_total or 0.0, grand_total=s.grand_total or 0.0,
        tax_mode=getattr(s, "tax_mode", None) or "inclusive",
        status=s.status, items=items_out, created_at=s.created_at,
        billing_mode=getattr(s, "billing_mode", None) or "cash_at_pharmacy",
        admission_id=getattr(s, "admission_id", None),
        admission_number=ctx["adm_numbers"].get(ctx["display_adm"].get(s.id)) if ctx["display_adm"].get(s.id) else None,
        inpatient_bill_id=getattr(s, "inpatient_bill_id", None),
        store_id=getattr(s, "store_id", None),
        stock_affected=bool(getattr(s, "stock_affected", True)),
        amount_paid=_svc_pay.effective_paid(_svc_pay.PHARMACY_SALE, s),
        balance_due=_svc_pay.balance_due(_svc_pay.PHARMACY_SALE, s),
        payment_state=_svc_pay.payment_state(_svc_pay.PHARMACY_SALE, s),
    )


def _with_margins(db: Session, current_user: User, sales: list, shaped: List[SaleOut]) -> List[SaleOut]:
    """Fill the margin fields. Cost is sensitive, so only for users with view_reports."""
    if sales and user_has_feature_permission(db, current_user, Modules.PHARMACY, "view_reports"):
        costs = _margin.batch_costs(db, sales)
        for sale, out in zip(sales, shaped):
            for key, value in (_margin.sale_margin(sale, costs) or {}).items():
                setattr(out, key, value)
    return shaped


def _resolve_sale_admission(
    db: Session,
    current_user: User,
    patient_ip_id: Optional[str],
    billing_mode: str,
) -> Optional[int]:
    """Validate patient/admission for POS sale; return admission_id or None."""
    if not patient_ip_id:
        if billing_mode == "inpatient_bill":
            raise HTTPException(
                status_code=400,
                detail="Select an admitted patient to charge medicines to the inpatient bill.",
            )
        return None
    from app.models.patient import Patient as _IPPatient
    from app.models.inpatient import Admission as _IPAdmission
    pat = db.query(_IPPatient).filter(
        _IPPatient.patient_id == patient_ip_id,
        _IPPatient.hospital_id == current_user.hospital_id,
    ).first()
    if not pat:
        raise HTTPException(
            status_code=400,
            detail=f"patient_ip_id {patient_ip_id} not found in this hospital",
        )
    active = db.query(_IPAdmission).filter(
        _IPAdmission.patient_id == pat.id,
        _IPAdmission.status == "admitted",
    ).first()
    if billing_mode == "inpatient_bill":
        if not active:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Patient {patient_ip_id} has no active admission. "
                    "Use cash-at-pharmacy or leave patient blank for walk-in sales."
                ),
            )
        return active.id
    # Cash-at-pharmacy sales may be linked to either an outpatient or an
    # inpatient. The historical patient_ip_id column stores the patient's UUID
    # despite its name, so an active admission is only required for deferred IP
    # billing.
    return None


def _admission_number_map(db: Session, admission_ids) -> dict:
    """Map admission PK → admission_number (ADM-YYYYMMDD-NNNN)."""
    ids = {i for i in admission_ids if i}
    if not ids:
        return {}
    from app.models.inpatient import Admission
    rows = db.query(Admission.id, Admission.admission_number).filter(
        Admission.id.in_(ids)
    ).all()
    return {row.id: row.admission_number for row in rows if row.admission_number}


def _admission_number(db: Session, admission_id: Optional[int]) -> Optional[str]:
    if not admission_id:
        return None
    return _admission_number_map(db, [admission_id]).get(admission_id)


def _sale_display_admission_id(db: Session, sale: PharmacySale) -> Optional[int]:
    """Admission to print on a pharmacy bill.

    Prefer the sale's own link (medicines charged to the admission bill).
    A counter sale of an inpatient prescription keeps the Rx's admission.
    """
    admission_id = getattr(sale, "admission_id", None)
    if admission_id:
        return admission_id
    rx = db.query(Prescription).filter(Prescription.pharmacy_sale_id == sale.id).first()
    if rx and getattr(rx, "admission_id", None):
        return rx.admission_id
    return None


def _validate_pos_prescription(
    db: Session,
    current_user: User,
    data: SaleIn,
) -> Optional[Prescription]:
    """Validate Rx-linked POS lines and their requested quantities."""
    if not data.prescription_id:
        return None

    from app.models.patient import Patient as _RxPatient
    rx = (
        db.query(Prescription)
        .join(_RxPatient, _RxPatient.id == Prescription.patient_id)
        .filter(
            Prescription.id == data.prescription_id,
            _RxPatient.hospital_id == current_user.hospital_id,
        )
        .first()
    )
    if not rx:
        raise HTTPException(status_code=404, detail="Prescription not found")
    if rx.status not in ("pending", "partial"):
        raise HTTPException(status_code=400, detail=f"Prescription is already {rx.status}")

    patient = db.query(_RxPatient).filter(_RxPatient.id == rx.patient_id).first()
    if not data.patient_ip_id or not patient or data.patient_ip_id != patient.patient_id:
        raise HTTPException(status_code=400, detail="The selected patient does not match this prescription")
    if rx.admission_id is None and data.billing_mode != "cash_at_pharmacy":
        raise HTTPException(status_code=400, detail="Outpatient prescriptions must be paid at the pharmacy")

    requested_by_item: dict[int, float] = {}
    for line in data.items:
        if line.prescription_item_id is None:
            continue
        item = db.query(PrescriptionItem).filter(
            PrescriptionItem.id == line.prescription_item_id,
            PrescriptionItem.prescription_id == rx.id,
        ).first()
        if not item:
            raise HTTPException(
                status_code=400,
                detail=f"Prescription item {line.prescription_item_id} is not on Rx {rx.prescription_number}",
            )
        if item.medicine_id != line.medicine_id:
            raise HTTPException(status_code=400, detail="Prescription item medicine does not match the POS line")
        medicine = db.query(Medicine).filter(Medicine.id == line.medicine_id).first()
        if not medicine:
            raise HTTPException(status_code=400, detail=f"Invalid medicine_id {line.medicine_id}")
        qty_tabs, qty_strips = _parse_sale_item_qty(line, medicine)
        base_qty = combined_base_qty(qty_tabs, qty_strips, medicine)
        requested_by_item[item.id] = requested_by_item.get(item.id, 0.0) + base_qty

    if not requested_by_item:
        raise HTTPException(status_code=400, detail="No prescription items were included in this sale")
    for item_id, requested in requested_by_item.items():
        item = db.query(PrescriptionItem).filter(PrescriptionItem.id == item_id).first()
        remaining = float(item.quantity_prescribed or 0) - float(item.quantity_dispensed or 0)
        if requested <= 0 or requested > remaining + 1e-9:
            raise HTTPException(
                status_code=400,
                detail=f"Prescription item {item_id}: requested {requested:g}, remaining {remaining:g}",
            )
    return rx


def _apply_pos_prescription_sale(
    db: Session,
    rx: Prescription,
    data: SaleIn,
    sale: PharmacySale,
    current_user: User,
) -> None:
    """Advance prescription quantities using the editable POS quantities."""
    for line in data.items:
        if line.prescription_item_id is None:
            continue
        item = db.query(PrescriptionItem).filter(
            PrescriptionItem.id == line.prescription_item_id,
            PrescriptionItem.prescription_id == rx.id,
        ).first()
        medicine = db.query(Medicine).filter(Medicine.id == line.medicine_id).first()
        if not item or not medicine:
            continue
        qty_tabs, qty_strips = _parse_sale_item_qty(line, medicine)
        item.quantity_dispensed = float(item.quantity_dispensed or 0) + combined_base_qty(
            qty_tabs, qty_strips, medicine
        )
        item.status = (
            "dispensed"
            if item.quantity_dispensed >= float(item.quantity_prescribed or 0)
            else "partial"
        )

    all_items = db.query(PrescriptionItem).filter(
        PrescriptionItem.prescription_id == rx.id
    ).all()
    rx.status = "dispensed" if all(
        item.status == "dispensed" for item in all_items
    ) else "partial"
    if rx.status == "dispensed":
        rx.dispensed_by_id = current_user.id
        rx.dispensed_date = datetime.now()
    rx.pharmacy_sale_id = sale.id
    rx.dispense_store_id = sale.store_id


def _restore_sale_items_stock(
    db: Session,
    sale: PharmacySale,
    current_user: User,
    reason: str,
    *,
    reference_type: str = "sale_edit",
) -> None:
    for it in list(sale.items):
        batch = db.query(PharmacyInventory).filter(
            PharmacyInventory.id == it.batch_id,
        ).with_for_update().first()
        if not batch:
            continue
        restore = (it.quantity or 0) + (it.free_quantity or 0)
        credit_batch_stock(batch, restore)
        db.add(PharmacyStockLedger(
            medicine_id=it.medicine_id, batch_id=batch.id, txn_type="return_in",
            qty_delta=restore, reference_type=reference_type, reference_id=sale.id,
            performed_by=current_user.id, store_id=sale.store_id or batch.store_id,
            hospital_id=current_user.hospital_id,
            notes=f"Edit sale {sale.sale_number}: {reason}",
        ))


def _reverse_pos_prescription_qty(db: Session, sale: PharmacySale) -> Optional[Prescription]:
    """Roll back quantity_dispensed advanced by a POS Rx-linked sale."""
    rx = db.query(Prescription).filter(Prescription.pharmacy_sale_id == sale.id).first()
    if not rx:
        return None
    by_med: dict[int, float] = {}
    for it in list(sale.items):
        mid = it.medicine_id
        by_med[mid] = by_med.get(mid, 0.0) + float(it.quantity or 0)
    items = db.query(PrescriptionItem).filter(PrescriptionItem.prescription_id == rx.id).all()
    for rxi in items:
        take = float(by_med.get(rxi.medicine_id, 0) or 0)
        if take <= 0:
            continue
        rxi.quantity_dispensed = max(0.0, float(rxi.quantity_dispensed or 0) - take)
        if rxi.quantity_dispensed <= 0:
            rxi.quantity_dispensed = 0
            rxi.status = "pending"
        elif rxi.quantity_dispensed + 1e-9 < float(rxi.quantity_prescribed or 0):
            rxi.status = "partial"
        else:
            rxi.status = "dispensed"
    if all((it.status or "pending") == "pending" for it in items):
        rx.status = "pending"
        rx.dispensed_by_id = None
        rx.dispensed_date = None
        rx.pharmacy_sale_id = None
    elif any((it.status or "") == "dispensed" for it in items) and all(
        (it.status or "") == "dispensed" for it in items
    ):
        rx.status = "dispensed"
    else:
        rx.status = "partial"
        rx.pharmacy_sale_id = None
    return rx


def _resolve_sale_line_hsn(db: Session, med: Optional[Medicine], batch: Optional[PharmacyInventory]):
    """Batch HSN wins when set; else medicine HSN (same precedence as invoice display)."""
    hsn_id = None
    if batch and getattr(batch, "hsn_id", None):
        hsn_id = batch.hsn_id
    elif med and getattr(med, "hsn_id", None):
        hsn_id = med.hsn_id
    if not hsn_id:
        return None
    return db.query(PharmacyHSN).filter(PharmacyHSN.id == hsn_id).first()


def _get_or_create_history_batch(
    db: Session, *, medicine: Medicine, hospital_id: int, store_id: int,
) -> PharmacyInventory:
    """Placeholder batch for historical sales recorded without stock movement."""
    hist_number = "HIST-IMPORT"
    batch = db.query(PharmacyInventory).filter(
        PharmacyInventory.medicine_id == medicine.id,
        PharmacyInventory.batch_number == hist_number,
        PharmacyInventory.hospital_id == hospital_id,
        PharmacyInventory.store_id == store_id,
    ).first()
    if batch:
        return batch
    mrp = float(medicine.mrp or medicine.unit_price or 0)
    cost = float(medicine.purchase_rate or 0) or mrp
    sell = float(medicine.unit_price or medicine.rate_a or mrp or 0) or cost
    batch = PharmacyInventory(
        medicine_id=medicine.id,
        batch_number=hist_number,
        expiry_date=date(2099, 12, 31),
        quantity_in_stock=0,
        cost_price=cost,
        selling_price=sell,
        mrp=mrp,
        purchase_rate=cost,
        rate_a=float(medicine.rate_a or mrp or 0),
        rate_b=float(medicine.rate_b or mrp or 0),
        strip_conversion_factor=int(getattr(medicine, "strip_conversion_factor", None) or 1) or 1,
        hsn_id=getattr(medicine, "hsn_id", None),
        store_id=store_id,
        is_active=True,
        hospital_id=hospital_id,
    )
    db.add(batch)
    db.flush()
    return batch


def _verify_line_rate_approval(
    db: Session,
    line: "SaleItemIn",
    med: Medicine,
    requested_strip: float,
    current_user: User,
    consumed_jtis: list,
) -> dict:
    """Validate + consume a non-admin line's admin-approval token (403 otherwise)."""
    from app.services import rate_override_approval as appr

    needs = f"Rate change on {med.name} needs admin approval"
    token = (line.rate_override_approval or "").strip()
    if not token:
        raise HTTPException(status_code=403, detail=needs)
    try:
        payload = appr.decode_token(token)
    except appr.ApprovalError as exc:
        if exc.expired:
            raise HTTPException(
                status_code=403,
                detail=f"Approval expired, ask the admin again (line: {med.name})",
            )
        raise HTTPException(status_code=403, detail=needs)
    if not appr.token_matches(
        payload,
        requester_id=current_user.id,
        hospital_id=current_user.hospital_id,
        medicine_id=med.id,
        batch_id=line.batch_id,
        strip_rate=requested_strip,
    ):
        raise HTTPException(
            status_code=403,
            detail=f"{needs} (the approval was for a different medicine, batch or rate)",
        )
    approver = db.query(User).filter(User.id == payload.get("approver_id")).first()
    if (
        approver is None
        or not approver.is_active
        or approver.hospital_id != current_user.hospital_id
        or not can_adjust_sale_rate(approver)
    ):
        raise HTTPException(status_code=403, detail=needs)
    if not appr.reserve_jti(payload["jti"], payload["exp"]):
        raise HTTPException(
            status_code=403,
            detail=f"Approval for {med.name} was already used, ask the admin again",
        )
    consumed_jtis.append(payload["jti"])
    return payload


class _release_jtis_on_error:
    """Give approval tokens back when the sale fails before it is committed."""

    def __init__(self, jtis: list):
        self.jtis = jtis

    def __enter__(self):
        return self.jtis

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None and self.jtis:
            from app.services import rate_override_approval as appr
            appr.release_jtis(self.jtis)
        return False


def _process_sale_lines(
    db: Session,
    sale: PharmacySale,
    lines: List[SaleItemIn],
    current_user: User,
    sale_store_id: int,
    tax_mode: str,
    tax_on_free: bool,
    bill_discount_amount: float,
    *,
    ledger_note: str,
    affect_stock: bool = True,
    rate_override_mode: str = "trusted",
    preserved_overrides: Optional[dict] = None,
    override_log: Optional[list] = None,
    consumed_jtis: Optional[list] = None,
) -> tuple[float, float, float, float, float]:
    """Price + persist sale lines.

    rate_override_mode:
      - "trusted": honour ``line.rate`` as before (historical sales import).
      - "gated": a ``line.rate`` that differs from the catalog strip rate is a
        per-sale override — allowed only for RATE_ADJUST roles, or when it
        re-sends an override already on this sale (``preserved_overrides``,
        keyed by (medicine_id, strip_rate)), or when any other seller's line
        carries a valid admin approval token (``rate_override_approval``).
        Overrides are stored on the line and appended to ``override_log`` for
        auditing. Approval token ids consumed here are appended to
        ``consumed_jtis`` so the caller can release them if the sale is not
        saved (see ``_release_jtis_on_error``).
    """
    if consumed_jtis is None:
        consumed_jtis = []
    gated = rate_override_mode == "gated"
    user_can_override = can_adjust_sale_rate(current_user)
    preserved_overrides = preserved_overrides or {}
    subtotal = 0.0
    disc_total = 0.0
    tax_total = 0.0
    grand = 0.0

    for line in lines:
        med = db.query(Medicine).filter(
            Medicine.id == line.medicine_id,
            Medicine.hospital_id == current_user.hospital_id,
            Medicine.is_active == True,  # noqa: E712
        ).first()
        if not med:
            raise HTTPException(status_code=400, detail=f"Invalid medicine_id {line.medicine_id}")

        qty_tabs, qty_strips = _parse_sale_item_qty(line, med)
        if qty_tabs <= 0 and qty_strips <= 0:
            raise HTTPException(status_code=400, detail=f"Enter tab or strip qty for {med.name}")

        explicit_batch = None
        if line.batch_id:
            explicit_batch = db.query(PharmacyInventory).filter(
                PharmacyInventory.id == line.batch_id,
                PharmacyInventory.hospital_id == current_user.hospital_id,
                PharmacyInventory.is_active == True,  # noqa: E712
            ).with_for_update().first()
            if not explicit_batch:
                raise HTTPException(status_code=400, detail=f"Invalid batch_id {line.batch_id}")
            if explicit_batch.store_id != sale_store_id:
                raise HTTPException(
                    status_code=400,
                    detail=f"Batch {explicit_batch.batch_number} belongs to a different store",
                )
            if explicit_batch.medicine_id != med.id:
                raise HTTPException(
                    status_code=400,
                    detail=f"Batch {explicit_batch.batch_number} is not for {med.name}",
                )

        base_qty_needed, rate_per_tab, strip_rate, qty_tabs, qty_strips = resolve_pos_sale_line(
            med,
            qty_tabs=qty_tabs,
            qty_strips=qty_strips,
            tier=line.rate_tier,
            override_strip_rate=line.rate,
            batch=explicit_batch,
        )
        if rate_per_tab <= 0 and strip_rate <= 0:
            raise HTTPException(status_code=400,
                                detail=f"No MRP / rate set on medicine {med.name}")

        # Line discount is authoritative (UI pre-fills medicine defaults).
        disc = float(line.discount_pct or 0)
        if disc < 0 or disc > 100.0:
            raise HTTPException(
                status_code=400,
                detail=f"Discount must be between 0 and 100% on {med.name}",
            )
        price_src = pricing_source(med, explicit_batch)
        line_gross = line_gross_before_discount(
            qty_tabs=qty_tabs, qty_strips=qty_strips,
            tab_rate=rate_per_tab, strip_rate=strip_rate, source=price_src,
        )
        line_after_disc = round_money(line_gross * (1 - disc / 100.0))
        line_disc_amt = round_money(line_gross - line_after_disc)

        picks = []
        qty_needed = base_qty_needed
        if explicit_batch is not None:
            if affect_stock and (explicit_batch.quantity_in_stock or 0) < qty_needed:
                raise HTTPException(status_code=400,
                                    detail=f"Batch {explicit_batch.batch_number} has only {explicit_batch.quantity_in_stock}, need {qty_needed}")
            picks.append((explicit_batch, qty_needed))
        elif affect_stock:
            picks = _pick_fifo_batches(
                db, medicine_id=med.id, qty_needed=qty_needed,
                hospital_id=current_user.hospital_id, store_id=sale_store_id,
            )
        else:
            hist = _get_or_create_history_batch(
                db, medicine=med, hospital_id=current_user.hospital_id, store_id=sale_store_id,
            )
            picks.append((hist, qty_needed))

        free_total = float(line.free_quantity or 0)
        free_alloc = []
        if picks and free_total > 0:
            allocated = 0.0
            for i, (_b, take_q) in enumerate(picks):
                if i == len(picks) - 1:
                    portion = round(free_total - allocated, 2)
                else:
                    portion = round((take_q / qty_needed) * free_total, 2) if qty_needed else 0.0
                    allocated += portion
                free_alloc.append(portion)
        else:
            free_alloc = [0.0] * len(picks)

        first_batch_row = True
        line_approval = None
        allocated_gross = 0.0
        allocated_after = 0.0
        for idx, ((batch, take_qty), free_for_batch) in enumerate(zip(picks, free_alloc)):
            is_last = idx == len(picks) - 1
            if explicit_batch is not None:
                batch_tab_rate = rate_per_tab
                batch_strip_rate = strip_rate
            else:
                _, batch_tab_rate, batch_strip_rate, _, _ = resolve_pos_sale_line(
                    med,
                    qty_tabs=take_qty,
                    qty_strips=0,
                    tier=line.rate_tier,
                    override_strip_rate=line.rate,
                    batch=batch,
                )
                if batch_tab_rate <= 0:
                    batch_tab_rate = rate_per_tab
                if batch_strip_rate <= 0:
                    batch_strip_rate = strip_rate

            # Allocate line money proportionally so FEFO splits match strip-exact gross.
            if qty_needed > 0 and len(picks) > 1:
                if is_last:
                    portion_gross = round_money(line_gross - allocated_gross)
                    portion_after = round_money(line_after_disc - allocated_after)
                else:
                    share = take_qty / qty_needed
                    portion_gross = round_money(line_gross * share)
                    portion_after = round_money(line_after_disc * share)
                    allocated_gross += portion_gross
                    allocated_after += portion_after
            else:
                portion_gross = line_gross
                portion_after = line_after_disc

            base = portion_gross
            base_after_disc = portion_after
            free_taxable_add = 0.0
            if tax_on_free and free_for_batch:
                free_taxable_add = round_money(
                    free_for_batch * batch_tab_rate * (1 - disc / 100.0)
                )
                base_after_disc = round_money(base_after_disc + free_taxable_add)

            override_cols = {}
            requested_strip = (
                round_money(line.rate) if line.rate is not None and line.rate > 0 else None
            )
            if gated and requested_strip is not None:
                catalog_strip = strip_sale_rate(
                    pricing_source(med, batch), tier=line.rate_tier,
                )
                if abs(requested_strip - catalog_strip) > 0.004:
                    kept = preserved_overrides.get((med.id, requested_strip))
                    reason = (line.rate_override_reason or "").strip() or None
                    if kept:
                        # Sale edit re-sending an override already on the sale.
                        by_id = kept.get("by_id") or current_user.id
                        requested_by_id = kept.get("requested_by_id") or by_id
                        reason = reason or kept.get("reason")
                        approval_kind = "preserved"
                    elif user_can_override:
                        by_id = requested_by_id = current_user.id
                        approval_kind = "admin_direct"
                    else:
                        if line_approval is None:
                            line_approval = _verify_line_rate_approval(
                                db, line, med, requested_strip, current_user,
                                consumed_jtis,
                            )
                        by_id = line_approval["approver_id"]
                        requested_by_id = current_user.id
                        reason = reason or line_approval.get("reason")
                        approval_kind = "admin_approved"
                    override_cols = {
                        "rate_overridden": True,
                        "original_strip_rate": catalog_strip,
                        "override_strip_rate": requested_strip,
                        "rate_overridden_by_id": by_id,
                        "rate_override_requested_by_id": requested_by_id,
                        "rate_override_reason": reason,
                    }
                    if override_log is not None:
                        override_log.append({
                            "medicine_id": med.id,
                            "medicine_name": med.name,
                            "batch_id": batch.id,
                            "batch_number": batch.batch_number,
                            "original_strip_rate": catalog_strip,
                            "override_strip_rate": requested_strip,
                            "reason": reason,
                            "approved_by_id": by_id,
                            "requested_by_id": requested_by_id,
                            "approval": approval_kind,
                            "preserved": approval_kind == "preserved",
                        })

            hsn_row = _resolve_sale_line_hsn(db, med, batch)
            sgst_snap = (hsn_row.sgst_pct or 0) if hsn_row else 0.0
            cgst_snap = (hsn_row.cgst_pct or 0) if hsn_row else 0.0
            igst_snap = (hsn_row.igst_pct or (sgst_snap + cgst_snap)) if hsn_row else 0.0
            tax_pct = _hsn_total_tax_pct(hsn_row)

            _taxable, tax_amt, line_total = compute_line_tax(
                base_after_disc, tax_pct, tax_mode=tax_mode or "inclusive",
            )

            item_row = PharmacySaleItem(
                sale_id=sale.id, medicine_id=med.id, batch_id=batch.id,
                quantity=take_qty, free_quantity=free_for_batch,
                sale_qty_tabs=qty_tabs if first_batch_row else None,
                sale_qty_strips=qty_strips if first_batch_row else None,
                rate=batch_tab_rate, rate_tier=line.rate_tier,
                discount_pct=disc, tax_pct=tax_pct,
                sgst_pct=sgst_snap, cgst_pct=cgst_snap, igst_pct=igst_snap,
                line_total=line_total, barcode_scanned=line.barcode_scanned,
                **override_cols,
            )
            db.add(item_row)
            first_batch_row = False

            if affect_stock:
                batch.quantity_in_stock = (batch.quantity_in_stock or 0) - take_qty - free_for_batch
                db.add(PharmacyStockLedger(
                    medicine_id=med.id, batch_id=batch.id, txn_type="sale",
                    qty_delta=-(take_qty + free_for_batch),
                    reference_type="sale", reference_id=sale.id,
                    performed_by=current_user.id, store_id=sale_store_id,
                    hospital_id=current_user.hospital_id,
                    notes=ledger_note,
                ))

            subtotal += base
            # Discount from paid qty only — free taxable add-on is not a discount.
            disc_total += round_money(base - (base_after_disc - free_taxable_add))
            tax_total += tax_amt
            grand += line_total

    bill_disc = round_money(min(float(bill_discount_amount or 0), grand))
    if bill_disc > 0:
        grand = round_money(grand - bill_disc)
        disc_total = round_money(disc_total + bill_disc)

    return (
        round_money(subtotal),
        round_money(disc_total),
        round_money(tax_total),
        grand,
        bill_disc,
    )


def _audit_rate_overrides(
    db: Session, user: User, sale: PharmacySale, overrides: list,
    *, edit_reason: Optional[str] = None,
) -> None:
    """One audit row per sale listing every line sold at an overridden rate."""
    if not overrides:
        return
    names = ", ".join(
        f"{o['medicine_name']} ₹{o['original_strip_rate']:.2f}→₹{o['override_strip_rate']:.2f}"
        for o in overrides
    )
    names_cache: dict = {}
    for o in overrides:
        o["approved_by"] = _user_name_cached(db, o.get("approved_by_id"), names_cache)
        o["requested_by"] = _user_name_cached(db, o.get("requested_by_id"), names_cache)
    details = {"sale_number": sale.sale_number, "lines": overrides}
    if edit_reason:
        details["edit_reason"] = edit_reason
    _audit(
        db, user, "sale_rate_override", "pharmacy_sale", sale.id,
        f"Sale {sale.sale_number} rate override: {names}",
        details=details,
    )


@router.post("/sales", response_model=SaleOut, status_code=201)
def create_sale(
    data: SaleIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "create_sale")),
):
    """Create a POS sale.

    For each line: pick batch (FIFO if `batch_id` not specified), deduct
    `pharmacy_inventory.quantity_in_stock`, write a `pharmacy_stock_ledger`
    row of `txn_type='sale'`. Computes tax from each medicine's HSN code.

    A single requested line may span multiple batches when FIFO is used —
    each batch becomes its own `PharmacySaleItem` row so the inventory link
    is precise.
    """
    # P3.4: validate IP link when provided. patient_ip_id stores the Patient
    # UUID string (the historical column name is misleading); we cross-check
    # the patient is in this hospital and currently admitted.
    # P3.9: per-hospital flag for taxing free items. Read once up front so we
    # don't re-fetch the Hospital row per line.
    _hosp = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    tax_on_free = bool(getattr(_hosp, "pharmacy_tax_on_free", False))

    _require_doctor_for_scheduled_items(
        db, current_user.hospital_id, data.items, data.doctor_name,
    )
    billing_mode = data.billing_mode or "cash_at_pharmacy"
    ip_admission_id = _resolve_sale_admission(db, current_user, data.patient_ip_id, billing_mode)
    linked_rx = _validate_pos_prescription(db, current_user, data)

    sale_store_id = resolve_store_id(db, current_user, data.store_id)

    sale = PharmacySale(
        sale_number=_next_sale_number(db, current_user.hospital_id),
        payment_type=data.payment_type,
        patient_phone=data.patient_phone, patient_ip_id=data.patient_ip_id,
        patient_name=data.patient_name, patient_address=data.patient_address,
        doctor_number=data.doctor_number, doctor_name=data.doctor_name,
        status="completed", created_by=current_user.id,
        store_id=sale_store_id,
        hospital_id=current_user.hospital_id,
        admission_id=ip_admission_id,
        billing_mode=billing_mode,
        tax_mode=data.tax_mode or "inclusive",
        stock_affected=True,
    )
    db.add(sale)
    # P3.3: two concurrent sales can compute the same MAX-seq and produce the
    # same sale_number. Retry-on-IntegrityError remints from the now-updated
    # MAX before any items have been attached to this sale.
    _flush_with_number_retry(
        db, sale,
        regen=lambda: _next_sale_number(db, current_user.hospital_id),
        set_attr="sale_number",
    )

    consumed_jtis: list = []
    with _release_jtis_on_error(consumed_jtis):
        rate_overrides: list = []
        subtotal, disc_total, tax_total, grand, bill_disc = _process_sale_lines(
            db, sale, data.items, current_user, sale_store_id,
            data.tax_mode or "inclusive", tax_on_free,
            float(data.bill_discount_amount or 0),
            ledger_note=f"Sale {sale.sale_number}",
            rate_override_mode="gated",
            override_log=rate_overrides,
            consumed_jtis=consumed_jtis,
        )

        sale.subtotal = round(subtotal, 2)
        sale.discount_total = round(disc_total, 2)
        sale.bill_discount_amount = round(bill_disc, 2)
        sale.tax_total = round(tax_total, 2)
        sale.grand_total = round(grand, 2)
        if billing_mode == "cash_at_pharmacy":
            initial = _svc_pay.resolve_initial_amount(
                sale.grand_total, data.amount_paid,
                "pending" if data.payment_type == "credit" else "paid",
            )
            _svc_pay.set_initial_payment(
                db, _svc_pay.PHARMACY_SALE, sale, initial,
                method=data.payment_method or "cash", received_by_id=current_user.id,
                hospital_id=current_user.hospital_id, reference=data.payment_reference,
            )
        if linked_rx:
            _apply_pos_prescription_sale(db, linked_rx, data, sale, current_user)
        db.commit(); db.refresh(sale)
    _audit(db, current_user, "create_sale", "pharmacy_sale", sale.id,
           f"Created sale {sale.sale_number} (₹{sale.grand_total})",
           details={"prescription_id": linked_rx.id} if linked_rx else None)
    _audit_rate_overrides(db, current_user, sale, rate_overrides)
    return _shape_sale(sale, db)


@router.put("/sales/{sid}", response_model=SaleOut)
def edit_sale(
    sid: int, data: SaleEditIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "edit_sale")),
):
    """Edit a completed sale: restore stock, replace lines, re-deduct inventory."""
    sale = db.query(PharmacySale).filter(
        PharmacySale.id == sid,
        PharmacySale.hospital_id == current_user.hospital_id,
    ).first()
    if not sale:
        raise HTTPException(status_code=404, detail="Sale not found")
    if sale.status != "completed":
        raise HTTPException(status_code=400, detail=f"Cannot edit a {sale.status} sale")

    reason = (data.reason or "").strip()
    if len(reason) < 2:
        raise HTTPException(status_code=400, detail="Reason is required to edit a sale")
    if not data.items:
        raise HTTPException(status_code=400, detail="Cannot leave sale empty")
    _require_doctor_for_scheduled_items(
        db, current_user.hospital_id, data.items, data.doctor_name,
    )

    sale_store_id = sale.store_id or resolve_store_id(db, current_user, data.store_id)
    if data.store_id is not None and data.store_id != sale_store_id:
        raise HTTPException(status_code=400, detail="Cannot change store on an existing sale")

    _hosp = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    tax_on_free = bool(getattr(_hosp, "pharmacy_tax_on_free", False))
    billing_mode = data.billing_mode or "cash_at_pharmacy"
    ip_admission_id = _resolve_sale_admission(db, current_user, data.patient_ip_id, billing_mode)

    bill_reversal = {}
    if (getattr(sale, "billing_mode", None) or "cash_at_pharmacy") == "inpatient_bill":
        from app.services.pharmacy_reversal import reverse_inpatient_pos_sale_bill
        bill_reversal = reverse_inpatient_pos_sale_bill(
            db, sale, user_id=current_user.id, reason=reason,
        )

    # POS Rx-linked sales advanced quantity_dispensed — roll that back before
    # replacing lines. Cash-dispense sales (no sale ledger) reverse via Rx path.
    had_sale_ledger = sale_has_sale_ledger_rows(db, sale.id)
    linked_rx = db.query(Prescription).filter(Prescription.pharmacy_sale_id == sale.id).first()
    if had_sale_ledger:
        _reverse_pos_prescription_qty(db, sale)
        _restore_sale_items_stock(db, sale, current_user, reason)
    elif linked_rx:
        from app.services.pharmacy_reversal import reverse_dispensed_stock_only
        reverse_dispensed_stock_only(
            db, linked_rx, user_id=current_user.id,
            hospital_id=current_user.hospital_id, reason=reason,
        )
        linked_rx.pharmacy_sale_id = None
    elif getattr(sale, "stock_affected", True):
        _restore_sale_items_stock(db, sale, current_user, reason)

    preserved_overrides = {}
    for old in list(sale.items):
        if getattr(old, "rate_overridden", False) and old.override_strip_rate:
            preserved_overrides[(old.medicine_id, round_money(old.override_strip_rate))] = {
                "by_id": old.rate_overridden_by_id,
                "requested_by_id": getattr(old, "rate_override_requested_by_id", None),
                "reason": old.rate_override_reason,
            }
    for old in list(sale.items):
        db.delete(old)
    db.flush()

    sale.payment_type = data.payment_type
    sale.patient_phone = data.patient_phone
    sale.patient_ip_id = data.patient_ip_id
    sale.patient_name = data.patient_name
    sale.patient_address = data.patient_address
    sale.doctor_number = data.doctor_number
    sale.doctor_name = data.doctor_name
    sale.tax_mode = data.tax_mode or "inclusive"
    sale.billing_mode = billing_mode
    sale.admission_id = ip_admission_id

    consumed_jtis: list = []
    with _release_jtis_on_error(consumed_jtis):
        re_affect_stock = bool(getattr(sale, "stock_affected", True))
        rate_overrides: list = []
        subtotal, disc_total, tax_total, grand, bill_disc = _process_sale_lines(
            db, sale, data.items, current_user, sale_store_id,
            data.tax_mode or "inclusive", tax_on_free,
            float(data.bill_discount_amount or 0),
            ledger_note=f"Edited sale {sale.sale_number}: {reason}",
            affect_stock=re_affect_stock,
            rate_override_mode="gated",
            preserved_overrides=preserved_overrides,
            override_log=rate_overrides,
            consumed_jtis=consumed_jtis,
        )

        sale.subtotal = round(subtotal, 2)
        sale.discount_total = round(disc_total, 2)
        sale.bill_discount_amount = round(bill_disc, 2)
        sale.tax_total = round(tax_total, 2)
        sale.grand_total = round(grand, 2)
        if billing_mode != "cash_at_pharmacy":
            sale.amount_paid = None
        elif sale.amount_paid is not None:
            # Ledger sale: "cash" means settle now — collect any new balance.
            due = _svc_pay.balance_due(_svc_pay.PHARMACY_SALE, sale)
            if data.payment_type == "cash" and due > _svc_pay.EPS:
                _svc_pay.record_payment(
                    db, _svc_pay.PHARMACY_SALE, sale, due, method="cash",
                    received_by_id=current_user.id, hospital_id=current_user.hospital_id,
                    notes=f"Balance on edit: {reason}",
                )
            else:
                sale.payment_type = (
                    "cash" if _svc_pay.balance_due(_svc_pay.PHARMACY_SALE, sale) <= _svc_pay.EPS else "credit"
                )
        db.commit(); db.refresh(sale)
    _audit(
        db, current_user, "edit_sale", "pharmacy_sale", sale.id,
        f"Edited sale {sale.sale_number}: {reason}",
        details=bill_reversal if bill_reversal else None,
    )
    _audit_rate_overrides(db, current_user, sale, rate_overrides, edit_reason=reason)
    return _shape_sale(sale, db)


@router.get("/sales", response_model=List[SaleOut])
def list_sales(
    status: Optional[str] = None,
    payment_type: Optional[str] = None,
    billing_mode: Optional[str] = None,
    store_id: Optional[int] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    search: Optional[str] = None,
    limit: int = 200,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_sales")),
):
    q = db.query(PharmacySale).filter(PharmacySale.hospital_id == current_user.hospital_id)
    if store_id is not None:
        sid = resolve_store_id(db, current_user, store_id)
        q = q.filter(PharmacySale.store_id == sid)
    if status:
        q = q.filter(PharmacySale.status == status)
    if payment_type:
        q = q.filter(PharmacySale.payment_type == payment_type)
    if billing_mode == "cash_at_pharmacy":
        q = q.filter(or_(
            PharmacySale.billing_mode == "cash_at_pharmacy",
            PharmacySale.billing_mode.is_(None),
        ))
    elif billing_mode:
        q = q.filter(PharmacySale.billing_mode == billing_mode)
    if date_from:
        q = q.filter(PharmacySale.sale_date >= datetime.combine(date_from, datetime.min.time()))
    if date_to:
        q = q.filter(PharmacySale.sale_date <= datetime.combine(date_to, datetime.max.time()))
    if search:
        like = f"%{search.lower()}%"
        q = q.filter(or_(
            PharmacySale.sale_number.ilike(like),
            PharmacySale.patient_name.ilike(like),
            PharmacySale.patient_phone.ilike(like),
            PharmacySale.doctor_name.ilike(like),
        ))
    sales = (
        q.options(selectinload(PharmacySale.items))
        .order_by(PharmacySale.sale_date.desc()).limit(limit).all()
    )
    ctx = _build_sale_shape_ctx(db, sales)
    return _with_margins(db, current_user, sales, [_shape_sale(s, db, ctx) for s in sales])


@router.get("/sales/{sid}", response_model=SaleOut)
def get_sale(
    sid: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_sales")),
):
    """Resolve by numeric id or sale_number."""
    q = db.query(PharmacySale).filter(
        PharmacySale.hospital_id == current_user.hospital_id,
    )
    key = (sid or "").strip()
    s = None
    if key.isdigit():
        s = q.filter(PharmacySale.id == int(key)).first()
    if not s and key:
        s = q.filter(PharmacySale.sale_number == key).first()
    if not s:
        raise HTTPException(status_code=404, detail="Sale not found")
    return _with_margins(db, current_user, [s], [_shape_sale(s, db)])[0]


class VoidIn(BaseModel):
    reason: str = Field(..., min_length=2, max_length=500)


@router.post("/sales/{sid}/void", response_model=SaleOut)
def void_sale(
    sid: int, data: VoidIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "void_sale")),
):
    """Reverse a completed sale: restore qty to each batch + write reverse ledger entries.

    When the sale was deferred to an inpatient bill (`billing_mode=inpatient_bill`)
    and already included on an admission bill, bill lines are reversed per the
    hybrid policy in `app/services/pharmacy_reversal.py` (in-place on draft bills,
    credit-note on locked/final bills).
    """
    sale = db.query(PharmacySale).filter(
        PharmacySale.id == sid,
        PharmacySale.hospital_id == current_user.hospital_id,
    ).first()
    if not sale:
        raise HTTPException(status_code=404, detail="Sale not found")
    if sale.status != "completed":
        raise HTTPException(status_code=400, detail=f"Sale already {sale.status}")

    # P3.5: void window check.
    hosp = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    window = int(getattr(hosp, "pharmacy_void_window_days", 0) or 0)
    if window > 0 and sale.sale_date:
        age = (datetime.now() - sale.sale_date).days
        if age > window:
            roles = set(getattr(current_user, "role_names", []) or [])
            has_bypass = (
                "super_admin" in roles or "hospital_admin" in roles
                or _user_has_permission(db, current_user, Modules.PHARMACY, "void_sale_legacy")
            )
            if not has_bypass:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Sale {sale.sale_number} is {age} days old; void window is "
                        f"{window} days. Ask an admin with `void_sale_legacy` to do it."
                    ),
                )

    had_sale_ledger = sale_has_sale_ledger_rows(db, sale.id)
    linked_rx = db.query(Prescription).filter(Prescription.pharmacy_sale_id == sale.id).first()
    stock_affected = bool(getattr(sale, "stock_affected", True))

    if had_sale_ledger:
        # Normal POS (and POS Rx-linked): restore via return_in + roll back Rx qty.
        _reverse_pos_prescription_qty(db, sale)
        for it in sale.items:
            batch = db.query(PharmacyInventory).filter(
                PharmacyInventory.id == it.batch_id,
            ).with_for_update().first()
            if not batch:
                continue
            restore = (it.quantity or 0) + (it.free_quantity or 0)
            credit_batch_stock(batch, restore)
            db.add(PharmacyStockLedger(
                medicine_id=it.medicine_id, batch_id=batch.id, txn_type="return_in",
                qty_delta=restore, reference_type="sale_void", reference_id=sale.id,
                performed_by=current_user.id,
                store_id=sale.store_id or batch.store_id,
                hospital_id=current_user.hospital_id,
                notes=f"Void sale {sale.sale_number}: {data.reason}",
            ))
    elif linked_rx:
        # Cash Rx dispense: stock was deducted via rx_dispense — reverse once
        # through rx_cancel; do not also return_in (would double-restore).
        from app.services.pharmacy_reversal import reverse_dispensed_stock_only
        reverse_dispensed_stock_only(
            db, linked_rx, user_id=current_user.id,
            hospital_id=current_user.hospital_id, reason=data.reason,
        )
        linked_rx.pharmacy_sale_id = None
        if linked_rx.status != "cancelled":
            # Dispense undone; leave Rx re-openable unless already cancelled.
            if all(
                float(it.quantity_dispensed or 0) <= 0
                for it in (linked_rx.items or [])
            ):
                linked_rx.status = "pending"
                linked_rx.dispensed_by_id = None
                linked_rx.dispensed_date = None
    elif stock_affected:
        for it in sale.items:
            batch = db.query(PharmacyInventory).filter(
                PharmacyInventory.id == it.batch_id,
            ).with_for_update().first()
            if not batch:
                continue
            restore = (it.quantity or 0) + (it.free_quantity or 0)
            credit_batch_stock(batch, restore)
            db.add(PharmacyStockLedger(
                medicine_id=it.medicine_id, batch_id=batch.id, txn_type="return_in",
                qty_delta=restore, reference_type="sale_void", reference_id=sale.id,
                performed_by=current_user.id,
                store_id=sale.store_id or batch.store_id,
                hospital_id=current_user.hospital_id,
                notes=f"Void sale {sale.sale_number}: {data.reason}",
            ))

    bill_reversal = {}
    if (getattr(sale, "billing_mode", None) or "cash_at_pharmacy") == "inpatient_bill":
        from app.services.pharmacy_reversal import reverse_inpatient_pos_sale_bill
        bill_reversal = reverse_inpatient_pos_sale_bill(
            db, sale, user_id=current_user.id, reason=data.reason,
        )

    sale.status = "voided"
    sale.voided_by = current_user.id
    sale.voided_at = datetime.now()
    sale.void_reason = data.reason
    db.commit(); db.refresh(sale)

    ip_note = ""
    if sale.patient_ip_id:
        if (getattr(sale, "billing_mode", None) or "") == "inpatient_bill":
            ip_note = f" (IP bill linkage: admission {sale.admission_id})"
        else:
            ip_note = f" (IP linkage: {sale.patient_ip_id} — paid at counter, not on IP bill)"
    _audit(db, current_user, "void_sale", "pharmacy_sale", sale.id,
           f"Voided sale {sale.sale_number}: {data.reason}{ip_note}",
           details=bill_reversal if bill_reversal else None)
    return _shape_sale(sale, db)


# ============================================================================
# Rx-linked dispensing (Section G)
# ============================================================================

class PendingRxItemOut(BaseModel):
    item_id: int
    medicine_id: int
    medicine_name: Optional[str] = None
    quantity_prescribed: float
    quantity_dispensed: float
    quantity_remaining: float
    unit_price: float = 0.0
    strip_conversion_factor: int = 1
    is_unmapped: bool = False
    dosage: Optional[str] = None
    duration: Optional[str] = None
    instructions: Optional[str] = None
    status: str


class PendingRxOut(BaseModel):
    id: int
    prescription_number: str
    prescription_date: datetime
    status: str
    notes: Optional[str] = None
    admission_id: Optional[int] = None
    admission_number: Optional[str] = None
    patient_id: Optional[str] = None
    patient_name: Optional[str] = None
    doctor_name: Optional[str] = None
    items: List[PendingRxItemOut] = Field(default_factory=list)


class ActiveAdmissionOut(BaseModel):
    admission_id: Optional[int] = None
    admission_number: Optional[str] = None


@router.get("/patients/{patient_uuid}/active-admission", response_model=ActiveAdmissionOut)
def patient_active_admission(
    patient_uuid: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission_any(
        Modules.PHARMACY, "view_dispense_queue", "create_sale", "edit_sale"
    )),
):
    """Admission number for the patient's current stay, if they are admitted.

    Used by the sales counter so an inpatient charge shows Admission ID
    (ADM-…) rather than the patient UUID stored in patient_ip_id.
    """
    from app.models.patient import Patient as _IPPatient
    from app.models.inpatient import Admission as _IPAdmission

    pat = db.query(_IPPatient).filter(
        _IPPatient.patient_id == patient_uuid,
        _IPPatient.hospital_id == current_user.hospital_id,
    ).first()
    if not pat:
        return ActiveAdmissionOut()
    active = (
        db.query(_IPAdmission)
        .filter(
            _IPAdmission.patient_id == pat.id,
            _IPAdmission.status == "admitted",
        )
        .order_by(_IPAdmission.id.desc())
        .first()
    )
    if not active:
        return ActiveAdmissionOut()
    return ActiveAdmissionOut(
        admission_id=active.id,
        admission_number=active.admission_number,
    )


@router.get("/prescriptions/pending", response_model=List[PendingRxOut])
def list_pending_prescriptions(
    patient_id: Optional[str] = None,
    limit: int = 100,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission_any(
        Modules.PHARMACY, "view_dispense_queue", "create_sale"
    )),
):
    """List pending prescriptions, optionally for one patient UUID."""
    from app.models.patient import Patient

    query = db.query(Prescription).join(
        Patient, Patient.id == Prescription.patient_id
    ).filter(
        Patient.hospital_id == current_user.hospital_id,
        Prescription.status.in_(["pending", "partial"]),
    )
    if patient_id:
        query = query.filter(Patient.patient_id == patient_id)
    rxs = (
        query.options(selectinload(Prescription.items))
        .order_by(Prescription.prescription_date.desc()).limit(limit).all()
    )
    admission_numbers = _admission_number_map(db, [rx.admission_id for rx in rxs])

    # Bulk-load patients / doctors / medicines once instead of per Rx / per line.
    _pat_ids = {rx.patient_id for rx in rxs if rx.patient_id is not None}
    _doc_ids = {rx.doctor_id for rx in rxs if rx.doctor_id is not None}
    _med_ids = {it.medicine_id for rx in rxs for it in rx.items if it.medicine_id is not None}
    patients_by_id = (
        {p.id: p for p in db.query(Patient).filter(Patient.id.in_(_pat_ids)).all()}
        if _pat_ids else {}
    )
    doctors_by_id = (
        {u.id: u for u in db.query(User).filter(User.id.in_(_doc_ids)).all()}
        if _doc_ids else {}
    )
    meds_by_id = (
        {m.id: m for m in db.query(Medicine).filter(Medicine.id.in_(_med_ids)).all()}
        if _med_ids else {}
    )

    out = []
    for rx in rxs:
        patient = patients_by_id.get(rx.patient_id)
        doctor = doctors_by_id.get(rx.doctor_id)
        items = []
        for it in rx.items:
            med = meds_by_id.get(it.medicine_id)
            rem = float((it.quantity_prescribed or 0) - (it.quantity_dispensed or 0))
            items.append(PendingRxItemOut(
                item_id=it.id, medicine_id=it.medicine_id,
                medicine_name=med.name if med else None,
                quantity_prescribed=float(it.quantity_prescribed or 0),
                quantity_dispensed=float(it.quantity_dispensed or 0),
                quantity_remaining=rem,
                unit_price=float(it.unit_price or 0),
                strip_conversion_factor=int(med.strip_conversion_factor or 1) if med else 1,
                is_unmapped=bool(med and is_free_text_medicine(med)),
                dosage=it.dosage, duration=it.duration,
                instructions=it.instructions, status=it.status or "pending",
            ))
        out.append(PendingRxOut(
            id=rx.id, prescription_number=rx.prescription_number,
            prescription_date=rx.prescription_date, status=rx.status,
            notes=rx.notes,
            admission_id=rx.admission_id,
            admission_number=admission_numbers.get(rx.admission_id),
            patient_id=patient.patient_id if patient else None,
            patient_name=(
                f"{patient.first_name} {patient.last_name}" if patient else None
            ),
            doctor_name=(
                f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else None
            ),
            items=items,
        ))
    return out


def _shape_pending_rx(rx: Prescription, db: Session) -> PendingRxOut:
    """Build PendingRxOut for a single prescription (shared by list + edit)."""
    from app.models.patient import Patient

    patient = db.query(Patient).filter(Patient.id == rx.patient_id).first()
    doctor = db.query(User).filter(User.id == rx.doctor_id).first()
    items = []
    for it in rx.items:
        med = db.query(Medicine).filter(Medicine.id == it.medicine_id).first()
        rem = float((it.quantity_prescribed or 0) - (it.quantity_dispensed or 0))
        items.append(PendingRxItemOut(
            item_id=it.id, medicine_id=it.medicine_id,
            medicine_name=med.name if med else None,
            quantity_prescribed=float(it.quantity_prescribed or 0),
            quantity_dispensed=float(it.quantity_dispensed or 0),
            quantity_remaining=rem,
            unit_price=float(it.unit_price or 0),
            strip_conversion_factor=int(med.strip_conversion_factor or 1) if med else 1,
            is_unmapped=bool(med and is_free_text_medicine(med)),
            dosage=it.dosage, duration=it.duration,
            instructions=it.instructions, status=it.status or "pending",
        ))
    return PendingRxOut(
        id=rx.id, prescription_number=rx.prescription_number,
        prescription_date=rx.prescription_date, status=rx.status,
        notes=rx.notes,
        admission_id=rx.admission_id,
        admission_number=_admission_number(db, rx.admission_id),
        patient_id=patient.patient_id if patient else None,
        patient_name=(
            f"{patient.first_name} {patient.last_name}" if patient else None
        ),
        doctor_name=(
            f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else None
        ),
        items=items,
    )


class EditRxItemIn(BaseModel):
    """One medicine line on a pending / partial Rx.

    Omit `item_id` (or pass null) to add a new line. Lines already on the Rx
    that are omitted from the payload are removed — but only if nothing has
    been dispensed against them.
    """
    item_id: Optional[int] = None
    medicine_id: int
    quantity_prescribed: float = Field(..., gt=0)
    dosage: Optional[str] = None
    duration: Optional[str] = None
    instructions: Optional[str] = None


class EditRxItemsIn(BaseModel):
    items: List[EditRxItemIn] = Field(..., min_length=1)
    notes: Optional[str] = None


@router.put("/prescriptions/{rx_id}/items", response_model=PendingRxOut)
def edit_prescription_items(
    rx_id: int,
    data: EditRxItemsIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "dispense_rx")),
):
    """Edit medicines on a pending / partial prescription before (further) dispense.

    Rules:
      * Fully dispensed / cancelled Rxs cannot be edited.
      * Lines with quantity_dispensed > 0 cannot change medicine or be removed;
        quantity_prescribed may only increase (must stay >= dispensed).
      * Undispensed lines may be replaced, updated, or removed.
      * New lines may be added.
    """
    from app.models.patient import Patient as _PatientForRx

    rx = (
        db.query(Prescription)
        .join(_PatientForRx, _PatientForRx.id == Prescription.patient_id)
        .filter(
            Prescription.id == rx_id,
            _PatientForRx.hospital_id == current_user.hospital_id,
        )
        .first()
    )
    if not rx:
        raise HTTPException(status_code=404, detail="Prescription not found")
    if rx.status in ("dispensed", "cancelled"):
        raise HTTPException(status_code=400, detail=f"Cannot edit a {rx.status} prescription")

    existing = {
        it.id: it
        for it in db.query(PrescriptionItem).filter(
            PrescriptionItem.prescription_id == rx.id
        ).all()
    }
    kept_ids: set[int] = set()

    for idx, req in enumerate(data.items):
        med = db.query(Medicine).filter(
            Medicine.id == req.medicine_id,
            Medicine.hospital_id == current_user.hospital_id,
            Medicine.is_active == True,  # noqa: E712
        ).first()
        if not med:
            raise HTTPException(
                status_code=400,
                detail=f"Item {idx + 1}: medicine {req.medicine_id} not found",
            )
        unit_price = medicine_sale_rate(med)
        qty = float(req.quantity_prescribed)
        dosage = (req.dosage or "").strip() or None
        duration = (req.duration or "").strip() or None
        instructions = (req.instructions or "").strip() or None

        if req.item_id is not None:
            rxi = existing.get(req.item_id)
            if not rxi:
                raise HTTPException(
                    status_code=400,
                    detail=f"Item {req.item_id} is not on this prescription",
                )
            dispensed = float(rxi.quantity_dispensed or 0)
            if dispensed > 0:
                if int(req.medicine_id) != int(rxi.medicine_id):
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Cannot change medicine on item {rxi.id} — "
                            f"{dispensed:g} already dispensed"
                        ),
                    )
                if qty < dispensed:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Item {rxi.id}: quantity cannot be below "
                            f"already-dispensed amount ({dispensed:g})"
                        ),
                    )
                # Keep existing unit_price once anything has left the shelf so
                # the billed / ledgered rate stays consistent.
                unit_price = float(rxi.unit_price or unit_price)
            else:
                rxi.medicine_id = med.id
                rxi.unit_price = unit_price

            rxi.quantity_prescribed = qty
            rxi.dosage = dosage
            rxi.duration = duration
            rxi.instructions = instructions
            if dispensed <= 0:
                rxi.status = "pending"
                rxi.total_price = round_money(unit_price * qty)
            elif dispensed >= qty:
                rxi.status = "dispensed"
                rxi.total_price = round_money(float(rxi.unit_price or 0) * dispensed)
            else:
                rxi.status = "partial"
                rxi.total_price = round_money(float(rxi.unit_price or 0) * dispensed)
            kept_ids.add(rxi.id)
        else:
            new_item = PrescriptionItem(
                prescription_id=rx.id,
                medicine_id=med.id,
                quantity_prescribed=qty,
                quantity_dispensed=0,
                dosage=dosage,
                duration=duration,
                instructions=instructions,
                unit_price=unit_price,
                total_price=round_money(unit_price * qty),
                status="pending",
            )
            db.add(new_item)
            db.flush()
            kept_ids.add(new_item.id)

    for item_id, rxi in existing.items():
        if item_id in kept_ids:
            continue
        if float(rxi.quantity_dispensed or 0) > 0:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Cannot remove item {item_id} — "
                    f"{float(rxi.quantity_dispensed or 0):g} already dispensed"
                ),
            )
        db.delete(rxi)

    if data.notes is not None:
        rx.notes = data.notes

    db.flush()
    all_items = db.query(PrescriptionItem).filter(
        PrescriptionItem.prescription_id == rx.id
    ).all()
    if not all_items:
        raise HTTPException(status_code=400, detail="Prescription must keep at least one medicine")

    rx.total_amount = round_money(
        sum(float(i.total_price or 0) for i in all_items)
    )
    if all(i.status == "dispensed" for i in all_items):
        rx.status = "dispensed"
    elif any(float(i.quantity_dispensed or 0) > 0 for i in all_items):
        rx.status = "partial"
    else:
        rx.status = "pending"

    # Keep the linked OP simple-prescription JSON in sync when still editable.
    from app.models.prescriptions_simple import SimplePrescription
    simple = db.query(SimplePrescription).filter(
        SimplePrescription.pharmacy_prescription_id == rx.id,
    ).first()
    if simple is not None:
        mirrored = []
        for i in all_items:
            med = db.query(Medicine).filter(Medicine.id == i.medicine_id).first()
            mirrored.append({
                "medicine_id": i.medicine_id,
                "name": med.name if med else "",
                "dosage": i.dosage or "",
                "duration": i.duration or "",
                "instructions": i.instructions or "",
                "quantity": round(float(i.quantity_prescribed or 0), 3) or None,
            })
        simple.medicines = mirrored
        if data.notes is not None:
            simple.notes = data.notes

    db.commit()
    db.refresh(rx)
    _audit(
        db, current_user, "edit_rx_items", "prescription", rx.id,
        f"Edited medicines on Rx {rx.prescription_number} ({len(all_items)} line(s))",
    )
    return _shape_pending_rx(rx, db)


class DispenseItemIn(BaseModel):
    item_id: int
    qty_tabs: float = 0.0
    qty_strips: float = 0.0
    quantity: Optional[float] = None  # legacy
    qty_unit: Optional[str] = Field(None, pattern="^(tablet|strip)$")
    batch_id: Optional[int] = None


class DispenseIn(BaseModel):
    items: List[DispenseItemIn] = Field(..., min_length=1)
    store_id: Optional[int] = None
    notes: Optional[str] = None
    billing_mode: str = Field(
        "inpatient_bill",
        pattern="^(inpatient_bill|cash_at_pharmacy)$",
        description="inpatient_bill: charge on admission bill; cash_at_pharmacy: collect payment now",
    )
    payment_type: str = Field("cash", pattern="^(cash|credit)$")
    tax_mode: str = Field("exclusive", pattern="^(exclusive|inclusive)$")


class DispenseLineOut(BaseModel):
    item_id: int
    medicine_id: int
    medicine_name: Optional[str] = None
    batch_id: int
    batch_number: Optional[str] = None
    quantity: float
    unit_price: float = 0.0
    line_total: float = 0.0


class DispenseResultOut(BaseModel):
    prescription_id: int
    prescription_number: str
    status: str
    billing_mode: str
    pharmacy_sale_id: Optional[int] = None
    pharmacy_sale_number: Optional[str] = None
    grand_total: Optional[float] = None
    lines: List[DispenseLineOut]


@router.post("/prescriptions/{rx_id}/dispense", response_model=DispenseResultOut)
def dispense_prescription(
    rx_id: int, data: DispenseIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "dispense_rx")),
):
    """Dispense one or more prescription items.

    For each requested item: deduct from inventory (FIFO unless batch_id given),
    write a `rx_dispense` ledger entry per batch consumed, advance
    `PrescriptionItem.quantity_dispensed` and `status`. The prescription's
    overall status is set to `dispensed` when all items are fully dispensed,
    `partial` otherwise.
    """
    # P3.1: scope to caller's hospital via the linked Patient. Prescription has
    # no direct hospital_id column, but Patient does. Without this join a user
    # could dispense against another hospital's Rx id and silently decrement
    # their own stock.
    from app.models.patient import Patient as _PatientForRx
    rx = (
        db.query(Prescription)
        .join(_PatientForRx, _PatientForRx.id == Prescription.patient_id)
        .filter(
            Prescription.id == rx_id,
            _PatientForRx.hospital_id == current_user.hospital_id,
        )
        .first()
    )
    if not rx:
        raise HTTPException(status_code=404, detail="Prescription not found")
    if rx.status in ("dispensed", "cancelled"):
        raise HTTPException(status_code=400, detail=f"Prescription already {rx.status}")
    if data.billing_mode == "cash_at_pharmacy" and rx.pharmacy_sale_id:
        raise HTTPException(status_code=400, detail="Prescription already paid at pharmacy counter")

    dispense_store_id = resolve_store_id(db, current_user, data.store_id)
    rx.dispense_store_id = dispense_store_id

    lines_out: List[DispenseLineOut] = []
    for req in data.items:
        rxi = db.query(PrescriptionItem).filter(
            PrescriptionItem.id == req.item_id,
            PrescriptionItem.prescription_id == rx.id,
        ).first()
        if not rxi:
            raise HTTPException(status_code=400, detail=f"Item {req.item_id} not on Rx {rx.id}")

        med = db.query(Medicine).filter(Medicine.id == rxi.medicine_id).first()
        qty_tabs = float(req.qty_tabs or 0)
        qty_strips = float(req.qty_strips or 0)
        if qty_tabs <= 0 and qty_strips <= 0 and req.quantity:
            if req.qty_unit == "strip":
                qty_strips = float(req.quantity)
            else:
                qty_tabs = float(req.quantity)
        base_qty = combined_base_qty(qty_tabs, qty_strips, med) if med else qty_tabs + qty_strips
        if base_qty <= 0:
            raise HTTPException(status_code=400, detail=f"Item {rxi.id}: enter tab or strip qty")
        remaining = float((rxi.quantity_prescribed or 0) - (rxi.quantity_dispensed or 0))
        if base_qty > remaining:
            raise HTTPException(status_code=400,
                                detail=f"Item {rxi.id}: cannot dispense {base_qty:g} tab(s) — only {remaining:g} remaining")

        unit_price = float(rxi.unit_price or 0)
        if unit_price <= 0 and med:
            unit_price = medicine_sale_rate(med)
        if unit_price <= 0:
            med_name = med.name if med else f"item #{rxi.id}"
            raise HTTPException(
                status_code=400,
                detail=(
                    f"No price set for {med_name}. "
                    "Map it under Pharmacy → Unmapped Medicines before dispensing."
                ),
            )
        rxi.unit_price = unit_price

        if req.batch_id:
            batch = db.query(PharmacyInventory).filter(
                PharmacyInventory.id == req.batch_id,
                PharmacyInventory.hospital_id == current_user.hospital_id,
                PharmacyInventory.store_id == dispense_store_id,
                PharmacyInventory.is_active == True,  # noqa: E712
            ).with_for_update().first()
            if not batch:
                raise HTTPException(status_code=400, detail=f"Invalid batch_id {req.batch_id}")
            if (batch.quantity_in_stock or 0) < base_qty:
                raise HTTPException(status_code=400,
                                    detail=f"Batch {batch.batch_number} has only {batch.quantity_in_stock}")
            picks = [(batch, base_qty)]
        else:
            picks = _pick_fifo_batches(
                db, medicine_id=rxi.medicine_id, qty_needed=base_qty,
                hospital_id=current_user.hospital_id, store_id=dispense_store_id,
            )

        for batch, take in picks:
            batch.quantity_in_stock = (batch.quantity_in_stock or 0) - take
            db.add(PharmacyStockLedger(
                medicine_id=rxi.medicine_id, batch_id=batch.id, txn_type="rx_dispense",
                qty_delta=-take, reference_type="prescription", reference_id=rx.id,
                performed_by=current_user.id, store_id=dispense_store_id,
                hospital_id=current_user.hospital_id,
                notes=f"Dispensed Rx {rx.prescription_number} item #{rxi.id}",
            ))
            line_total = unit_price * take
            lines_out.append(DispenseLineOut(
                item_id=rxi.id, medicine_id=rxi.medicine_id,
                medicine_name=med.name if med else None,
                batch_id=batch.id, batch_number=batch.batch_number, quantity=take,
                unit_price=unit_price, line_total=line_total,
            ))

        rxi.quantity_dispensed = (rxi.quantity_dispensed or 0) + base_qty
        rxi.total_price = round_money(float(rxi.unit_price or 0) * float(rxi.quantity_dispensed or 0))
        if rxi.quantity_dispensed >= (rxi.quantity_prescribed or 0):
            rxi.status = "dispensed"
        else:
            rxi.status = "partial"

    db.flush()
    all_items = db.query(PrescriptionItem).filter(PrescriptionItem.prescription_id == rx.id).all()
    rx.total_amount = round_money(
        sum(float(i.unit_price or 0) * float(i.quantity_dispensed or 0) for i in all_items)
    )
    if all(i.status == "dispensed" for i in all_items):
        rx.status = "dispensed"
        rx.dispensed_by_id = current_user.id
        rx.dispensed_date = datetime.now()
    else:
        rx.status = "partial"

    sale_id = None
    sale_number = None
    grand_total = None
    if data.billing_mode == "cash_at_pharmacy" and lines_out:
        patient = db.query(_PatientForRx).filter(_PatientForRx.id == rx.patient_id).first()
        doctor = db.query(User).filter(User.id == rx.doctor_id).first()
        tax_mode = data.tax_mode or "exclusive"
        sale = PharmacySale(
            sale_number=_next_sale_number(db, current_user.hospital_id),
            payment_type=data.payment_type,
            patient_ip_id=patient.patient_id if patient else None,
            patient_name=(
                f"{patient.first_name} {patient.last_name}" if patient else None
            ),
            doctor_name=(
                f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else None
            ),
            status="completed",
            created_by=current_user.id,
            hospital_id=current_user.hospital_id,
            store_id=dispense_store_id,
            tax_mode=tax_mode,
            billing_mode="cash_at_pharmacy",
        )
        db.add(sale)
        _flush_with_number_retry(
            db, sale,
            regen=lambda: _next_sale_number(db, current_user.hospital_id),
            set_attr="sale_number",
        )
        subtotal = 0.0
        tax_total = 0.0
        grand = 0.0
        for line in lines_out:
            med = db.query(Medicine).filter(Medicine.id == line.medicine_id).first()
            batch = db.query(PharmacyInventory).filter(PharmacyInventory.id == line.batch_id).first()
            hsn_row = _resolve_sale_line_hsn(db, med, batch)
            tax_pct = _hsn_total_tax_pct(hsn_row)
            _taxable, tax_amt, line_total = compute_line_tax(
                float(line.line_total or 0), tax_pct, tax_mode=tax_mode,
            )
            subtotal += float(line.line_total or 0)
            tax_total += tax_amt
            grand += line_total
            db.add(PharmacySaleItem(
                sale_id=sale.id,
                medicine_id=line.medicine_id,
                batch_id=line.batch_id,
                quantity=line.quantity,
                rate=line.unit_price,
                rate_tier="A",
                tax_pct=tax_pct,
                sgst_pct=(hsn_row.sgst_pct or 0) if hsn_row else 0.0,
                cgst_pct=(hsn_row.cgst_pct or 0) if hsn_row else 0.0,
                igst_pct=(hsn_row.igst_pct or 0) if hsn_row else 0.0,
                line_total=line_total,
            ))
        sale.subtotal = round_money(subtotal)
        sale.tax_total = round_money(tax_total)
        sale.discount_total = 0.0
        sale.bill_discount_amount = 0.0
        sale.grand_total = round_money(grand)
        rx.pharmacy_sale_id = sale.id
        sale_id = sale.id
        sale_number = sale.sale_number
        grand_total = sale.grand_total

    db.commit()
    db.refresh(rx)
    _audit(
        db, current_user, "dispense_rx", "prescription", rx.id,
        f"Dispensed Rx {rx.prescription_number} ({len(lines_out)} batch lines, {data.billing_mode})",
        details={"notes": data.notes, "billing_mode": data.billing_mode} if data.notes else {"billing_mode": data.billing_mode},
    )
    return DispenseResultOut(
        prescription_id=rx.id, prescription_number=rx.prescription_number,
        status=rx.status, billing_mode=data.billing_mode,
        pharmacy_sale_id=sale_id, pharmacy_sale_number=sale_number,
        grand_total=grand_total, lines=lines_out,
    )


# ----------------------------------------------------------------------------
# Rx cancellation (Pharmacy P0 #1)
# ----------------------------------------------------------------------------

class CancelRxIn(BaseModel):
    reason: str = Field(..., min_length=2, max_length=500)


class CancelRxOut(BaseModel):
    prescription_id: int
    prescription_number: str
    status: str
    stock_ledger_rows_written: int
    parent_bill_id: Optional[int] = None
    bill_items_removed: int = 0
    credit_note_id: Optional[int] = None
    credit_note_number: Optional[str] = None
    reason: str


@router.post("/prescriptions/{rx_id}/cancel", response_model=CancelRxOut)
def cancel_prescription_route(
    rx_id: int,
    data: CancelRxIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "cancel_rx")),
):
    """Cancel a Prescription and reverse its side effects.

    Reverses any dispensed stock (writes `rx_cancel` ledger rows back to the
    original batches). If the Rx had already been included on an inpatient
    bill, the bill is handled per the hybrid policy in
    `app/services/pharmacy_reversal.py`:

      * Unlocked parent bill (draft, no payments, not "final" subtype) → bill
        items removed in place, parent totals decremented.
      * Locked parent bill → a credit-note Bill is emitted with negative
        line items; the original bill is left untouched.

    Always idempotency-safe in one direction only: a second cancel call on
    an already-cancelled Rx is rejected with 400.
    """
    from app.services.pharmacy_reversal import cancel_prescription
    summary = cancel_prescription(db, rx_id=rx_id, user=current_user, reason=data.reason)
    db.commit()
    return CancelRxOut(**summary)


# ============================================================================
# Reports & dashboard (Section H)
# ============================================================================

class DashboardSummaryOut(BaseModel):
    today_sales_total: float
    today_sales_count: int
    # Billing split — POS cash-at-counter vs medicines charged to admission bills.
    today_pos_sales_total: float = 0.0
    today_pos_sales_count: int = 0
    today_ip_medicines_total: float = 0.0
    today_ip_medicines_count: int = 0
    today_purchases_total: float
    today_purchases_count: int
    low_stock_count: int
    pending_rx_count: int
    # Pharmacy P0 #2 — number of batches with stock > 0 whose expiry falls
    # within the next 90 days (or already past). Drives the dashboard tile.
    expiring_soon_count: int = 0
    already_expired_count: int = 0
    today_sale_returns_count: int = 0
    unmapped_medicines_count: int = 0
    # Today's row of the Sales report: excl. GST, after returns and discounts.
    today_margin_amount: float = 0.0
    today_margin_pct: float = 0.0
    today_cost_missing_items: int = 0


def _sale_totals_today(
    db: Session,
    hid: int,
    today_start: datetime,
    today_end: datetime,
    report_store: Optional[int],
    billing_mode: Optional[str] = None,
):
    """Sum completed PharmacySale.grand_total for today, optionally by billing_mode.

    Legacy rows may have NULL billing_mode — those are treated as cash_at_pharmacy.
    """
    q = db.query(
        sa_func.coalesce(sa_func.sum(PharmacySale.grand_total), 0),
        sa_func.count(PharmacySale.id),
    ).filter(
        PharmacySale.hospital_id == hid,
        PharmacySale.status == "completed",
        PharmacySale.sale_date >= today_start,
        PharmacySale.sale_date <= today_end,
    )
    if billing_mode == "cash_at_pharmacy":
        q = q.filter(or_(
            PharmacySale.billing_mode == "cash_at_pharmacy",
            PharmacySale.billing_mode.is_(None),
        ))
    elif billing_mode is not None:
        q = q.filter(PharmacySale.billing_mode == billing_mode)
    if report_store is not None:
        q = q.filter(PharmacySale.store_id == report_store)
    row = q.one()
    return float(row[0] or 0), int(row[1] or 0)


@router.get("/dashboard", response_model=DashboardSummaryOut)
def dashboard_summary(
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    today_start = datetime.combine(date.today(), datetime.min.time())
    today_end = datetime.combine(date.today(), datetime.max.time())
    hid = current_user.hospital_id
    report_store = resolve_report_store_filter(db, current_user, store_id)

    sales_total, sales_count = _sale_totals_today(
        db, hid, today_start, today_end, report_store,
    )
    pos_total, pos_count = _sale_totals_today(
        db, hid, today_start, today_end, report_store, billing_mode="cash_at_pharmacy",
    )
    ip_pos_total, ip_pos_count = _sale_totals_today(
        db, hid, today_start, today_end, report_store, billing_mode="inpatient_bill",
    )

    # IP Rx dispensed to the admission bill (no PharmacySale row). Amounts match
    # admission bill logic in inpatient._pharmacy_rx_billable_amount.
    from app.models.patient import Patient
    from app.routes.inpatient import _pharmacy_rx_billable_amount

    ip_rx_q = (
        db.query(Prescription)
        .join(Patient, Patient.id == Prescription.patient_id)
        .filter(
            Patient.hospital_id == hid,
            Prescription.admission_id.isnot(None),
            Prescription.pharmacy_sale_id.is_(None),
            Prescription.status.in_(["dispensed", "partial"]),
            Prescription.dispensed_date >= today_start,
            Prescription.dispensed_date <= today_end,
        )
    )
    if report_store is not None:
        ip_rx_q = ip_rx_q.filter(Prescription.dispense_store_id == report_store)
    ip_rxs = ip_rx_q.all()
    ip_rx_total = sum(_pharmacy_rx_billable_amount(db, rx) for rx in ip_rxs)
    ip_medicines_total = round_money(ip_pos_total + ip_rx_total)
    ip_medicines_count = ip_pos_count + len(ip_rxs)

    purchases_filter = db.query(
        sa_func.coalesce(sa_func.sum(PharmacyPurchase.grand_total), 0),
        sa_func.count(PharmacyPurchase.id),
    ).filter(
        PharmacyPurchase.hospital_id == hid,
        PharmacyPurchase.status == "confirmed",
        PharmacyPurchase.entry_date == date.today(),
    )
    if report_store is not None:
        purchases_filter = purchases_filter.filter(PharmacyPurchase.store_id == report_store)
    purchases_q = purchases_filter.one()

    margin_row = next(iter(sales_report(
        date_from=date.today(), date_to=date.today(), group_by="day",
        store_id=store_id, db=db, current_user=current_user,
    )), None)

    # Low-stock count — same rule as list_inventory(low_only=True) (min_qty > 0 and
    # store stock <= min_qty) but computed as a single COUNT instead of building
    # a full per-medicine inventory list (with supplier group_concat) in Python.
    low_sid = resolve_store_id(db, current_user, report_store)
    low_agg = db.query(
        PharmacyInventory.medicine_id.label("medicine_id"),
        sa_func.sum(PharmacyInventory.quantity_in_stock).label("total"),
    ).filter(
        PharmacyInventory.hospital_id == hid,
        PharmacyInventory.store_id == low_sid,
        PharmacyInventory.is_active == True,  # noqa: E712
    ).group_by(PharmacyInventory.medicine_id).subquery()
    low = db.query(sa_func.count(Medicine.id)).outerjoin(
        low_agg, low_agg.c.medicine_id == Medicine.id,
    ).filter(
        Medicine.hospital_id == hid,
        Medicine.is_active == True,  # noqa: E712
        Medicine.is_hidden == False,  # noqa: E712
        sa_func.coalesce(Medicine.min_qty, 0) > 0,
        sa_func.coalesce(low_agg.c.total, 0) <= sa_func.coalesce(Medicine.min_qty, 0),
    ).scalar() or 0

    # Hospital-scoped pending Rx (same join as /prescriptions/pending)
    pending = (
        db.query(sa_func.count(Prescription.id))
        .join(Patient, Patient.id == Prescription.patient_id)
        .filter(
            Patient.hospital_id == hid,
            Prescription.status.in_(["pending", "partial"]),
        )
        .scalar()
        or 0
    )

    today = date.today()
    expiring_threshold = today + timedelta(days=90)
    expiring_soon = db.query(sa_func.count(PharmacyInventory.id)).filter(
        PharmacyInventory.hospital_id == hid,
        PharmacyInventory.is_active == True,  # noqa: E712
        PharmacyInventory.quantity_in_stock > 0,
        PharmacyInventory.expiry_date <= expiring_threshold,
        PharmacyInventory.expiry_date < _EXPIRY_SENTINEL,
        *([PharmacyInventory.store_id == report_store] if report_store is not None else []),
    ).scalar() or 0
    already_expired = db.query(sa_func.count(PharmacyInventory.id)).filter(
        PharmacyInventory.hospital_id == hid,
        PharmacyInventory.is_active == True,  # noqa: E712
        PharmacyInventory.quantity_in_stock > 0,
        PharmacyInventory.expiry_date < today,
        *([PharmacyInventory.store_id == report_store] if report_store is not None else []),
    ).scalar() or 0

    returns_q = db.query(sa_func.count(PharmacySaleReturn.id)).filter(
        PharmacySaleReturn.hospital_id == hid,
        PharmacySaleReturn.return_date == today,
        PharmacySaleReturn.status != "cancelled",
    )
    if report_store is not None:
        returns_q = returns_q.filter(PharmacySaleReturn.store_id == report_store)
    today_sale_returns = returns_q.scalar() or 0

    unmapped = db.query(sa_func.count(Medicine.id)).filter(
        Medicine.hospital_id == hid,
        Medicine.is_active == True,  # noqa: E712
        Medicine.is_hidden == True,  # noqa: E712
        Medicine.medicine_code.like("TXT-%"),
    ).scalar() or 0

    return DashboardSummaryOut(
        today_sales_total=sales_total,
        today_sales_count=sales_count,
        today_pos_sales_total=pos_total,
        today_pos_sales_count=pos_count,
        today_ip_medicines_total=float(ip_medicines_total),
        today_ip_medicines_count=ip_medicines_count,
        today_purchases_total=float(purchases_q[0] or 0),
        today_purchases_count=int(purchases_q[1] or 0),
        low_stock_count=low,
        pending_rx_count=int(pending),
        expiring_soon_count=int(expiring_soon),
        already_expired_count=int(already_expired),
        today_sale_returns_count=int(today_sale_returns),
        today_margin_amount=margin_row.margin if margin_row else 0.0,
        today_margin_pct=margin_row.margin_pct if margin_row else 0.0,
        today_cost_missing_items=margin_row.cost_missing_items if margin_row else 0,
        unmapped_medicines_count=int(unmapped),
    )


class SalesReportRow(BaseModel):
    bucket: str          # date / medicine / doctor / payment-type / patient / manufacturer / category / store
    sales_count: int
    items_count: int
    subtotal: float
    discount_total: float
    tax_total: float
    grand_total: float   # GROSS sales (before sale returns) — unchanged meaning
    # Confirmed sale returns dated inside the period, bucketed by the same
    # dimension. net_total = grand_total - returns_total.
    returns_count: int = 0
    returns_total: float = 0.0
    returns_tax_total: float = 0.0
    net_total: float = 0.0
    # Margin after returns and discounts, excluding GST (see pharmacy_margin).
    net_revenue: float = 0.0
    net_cost: float = 0.0
    margin: float = 0.0
    margin_pct: float = 0.0
    cost_missing_items: int = 0   # sold lines whose batch has no cost price


SALES_REPORT_GROUP_PATTERN = "^(day|medicine|doctor|payment_type|patient|manufacturer|category|store)$"
_SALES_ITEM_LEVEL_GROUPS = {"medicine", "manufacturer", "category"}


def _patient_bucket_label(name: Optional[str], phone: Optional[str], ip_id: Optional[str]) -> str:
    name = (name or "").strip()
    phone = (phone or "").strip()
    ip_id = (ip_id or "").strip()
    if not (name or phone or ip_id):
        return "(walk-in)"
    label = name or ip_id or phone
    if phone and phone != label:
        label = f"{label} ({phone})"
    return label


def _medicine_dimension_map(db: Session, med_ids: set, group_by: str) -> dict:
    """medicine_id -> bucket label for item-level group modes."""
    out: dict = {}
    if not med_ids:
        return out
    if group_by == "medicine":
        for mid, name in db.query(Medicine.id, Medicine.name).filter(Medicine.id.in_(med_ids)).all():
            out[mid] = name
    elif group_by == "manufacturer":
        for mid, legacy, cname in db.query(
            Medicine.id, Medicine.manufacturer, PharmacyCompany.name,
        ).outerjoin(PharmacyCompany, PharmacyCompany.id == Medicine.company_id).filter(
            Medicine.id.in_(med_ids),
        ).all():
            out[mid] = (cname or legacy or "").strip() or "(unknown manufacturer)"
    elif group_by == "category":
        for mid, cname in db.query(Medicine.id, MedicineCategory.name).outerjoin(
            MedicineCategory, MedicineCategory.id == Medicine.category_id,
        ).filter(Medicine.id.in_(med_ids)).all():
            out[mid] = (cname or "").strip() or "(uncategorised)"
    return out


def _store_name_map(db: Session, hospital_id: int) -> dict:
    return {
        sid: name for sid, name in db.query(PharmacyStore.id, PharmacyStore.name).filter(
            PharmacyStore.hospital_id == hospital_id,
        ).all()
    }


def _confirmed_sale_returns(
    db: Session, hospital_id: int, report_store: Optional[int],
    date_from: Optional[date], date_to: Optional[date],
):
    """Confirmed sale returns whose return_date falls inside [date_from, date_to].

    Draft returns have not moved stock or money and cancelled ones never will,
    so only `confirmed` returns are netted off sales / margin.
    """
    q = db.query(PharmacySaleReturn).filter(
        PharmacySaleReturn.hospital_id == hospital_id,
        PharmacySaleReturn.status == "confirmed",
    )
    if report_store is not None:
        q = q.filter(PharmacySaleReturn.store_id == report_store)
    if date_from:
        q = q.filter(PharmacySaleReturn.return_date >= date_from)
    if date_to:
        q = q.filter(PharmacySaleReturn.return_date <= date_to)
    return q.options(selectinload(PharmacySaleReturn.items)).all()


def _sale_return_line_tax(it, tax_mode: Optional[str]) -> float:
    base = float(it.quantity or 0) * float(it.rate or 0)
    gross = base * (1 - float(it.discount_pct or 0) / 100.0)
    _taxable, tax_amt, _lt = compute_line_tax(gross, float(it.tax_pct or 0), tax_mode=tax_mode or "inclusive")
    return tax_amt


@router.get("/reports/sales", response_model=List[SalesReportRow])
def sales_report(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    group_by: str = Query("day", pattern=SALES_REPORT_GROUP_PATTERN),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    """Sales grouped by a dimension, with confirmed sale returns netted off.

    Returns are counted in the period of their return_date (not the original
    sale date) and bucketed by the same dimension, so `net_total` is what the
    pharmacy actually kept for that bucket in the period.
    """
    hid = current_user.hospital_id
    report_store = resolve_report_store_filter(db, current_user, store_id)
    q_sales = db.query(PharmacySale).filter(
        PharmacySale.hospital_id == hid,
        PharmacySale.status == "completed",
    )
    if report_store is not None:
        q_sales = q_sales.filter(PharmacySale.store_id == report_store)
    start, end = _date_range(date_from, date_to)
    if start:
        q_sales = q_sales.filter(PharmacySale.sale_date >= start)
    if end:
        q_sales = q_sales.filter(PharmacySale.sale_date <= end)

    # Every sale's items are read below (len / explode) — load them in one IN query.
    sales = q_sales.options(selectinload(PharmacySale.items)).all()
    returns = _confirmed_sale_returns(db, hid, report_store, date_from, date_to)

    item_level = group_by in _SALES_ITEM_LEVEL_GROUPS
    # P2.3: pre-fetch item dimension labels once (no per-row Medicine query).
    dim_map: dict = {}
    if item_level:
        med_ids = {it.medicine_id for s in sales for it in s.items}
        med_ids |= {it.medicine_id for r in returns for it in r.items}
        dim_map = _medicine_dimension_map(db, med_ids, group_by)
    store_names = _store_name_map(db, hid) if group_by == "store" else {}
    # payment_type for returns comes from the original sale (if linked)
    ret_sale_pay: dict = {}
    if group_by == "payment_type":
        linked = {r.sale_id for r in returns if r.sale_id}
        if linked:
            ret_sale_pay = dict(db.query(PharmacySale.id, PharmacySale.payment_type).filter(
                PharmacySale.id.in_(linked),
            ).all())

    def _header_key(doc, *, is_return: bool) -> str:
        if group_by == "day":
            if is_return:
                return doc.return_date.isoformat() if doc.return_date else "?"
            return doc.sale_date.date().isoformat() if doc.sale_date else "?"
        if group_by == "payment_type":
            if is_return:
                return ret_sale_pay.get(doc.sale_id) or "(unlinked return)"
            return doc.payment_type or "—"
        if group_by == "doctor":
            return doc.doctor_name or "(walk-in)"
        if group_by == "patient":
            return _patient_bucket_label(doc.patient_name, doc.patient_phone, doc.patient_ip_id)
        if group_by == "store":
            return store_names.get(doc.store_id) or "(no store)"
        return "?"

    def _new_bucket():
        return {"sales": set(), "items": 0, "sub": 0.0, "disc": 0.0, "tax": 0.0, "grand": 0.0,
                "rets": set(), "ret": 0.0, "ret_tax": 0.0,
                "rev": 0.0, "cost": 0.0, "no_cost": 0}

    costs = _margin.batch_costs(db, [*sales, *returns])
    ratios = _margin.linked_sale_ratios(db, returns)

    def _add_margin(lines, header_key, sign):
        for ln in lines:
            key = (dim_map.get(ln.item.medicine_id) or f"#{ln.item.medicine_id}") if item_level else header_key
            b = buckets.setdefault(key, _new_bucket())
            b["rev"] += sign * ln.revenue
            b["cost"] += sign * ln.cost
            if sign > 0 and ln.cost_missing:
                b["no_cost"] += 1

    buckets: dict = {}
    for s in sales:
        _add_margin(_margin.sale_lines(s, costs), None if item_level else _header_key(s, is_return=False), 1)
        if item_level:
            # explode by item
            for it in s.items:
                k = dim_map.get(it.medicine_id) or f"#{it.medicine_id}"
                b = buckets.setdefault(k, _new_bucket())
                b["sales"].add(s.id); b["items"] += 1
                # per-item portion of totals
                b["sub"] += (it.quantity or 0) * (it.rate or 0)
                # discount + tax we estimate from line_total + tax_pct + discount_pct
                base = (it.quantity or 0) * (it.rate or 0)
                disc_amt = base * ((it.discount_pct or 0) / 100.0)
                b["disc"] += disc_amt
                b["tax"] += (base - disc_amt) * ((it.tax_pct or 0) / 100.0)
                b["grand"] += it.line_total or 0
            continue
        b = buckets.setdefault(_header_key(s, is_return=False), _new_bucket())
        b["sales"].add(s.id)
        b["items"] += len(s.items)
        b["sub"] += s.subtotal or 0
        b["disc"] += s.discount_total or 0
        b["tax"] += s.tax_total or 0
        b["grand"] += s.grand_total or 0

    for r in returns:
        _add_margin(_margin.return_lines(r, costs, ratios), None if item_level else _header_key(r, is_return=True), -1)
        if item_level:
            for it in r.items:
                k = dim_map.get(it.medicine_id) or f"#{it.medicine_id}"
                b = buckets.setdefault(k, _new_bucket())
                b["rets"].add(r.id)
                b["ret"] += float(it.line_total or 0)
                b["ret_tax"] += _sale_return_line_tax(it, r.tax_mode)
            continue
        b = buckets.setdefault(_header_key(r, is_return=True), _new_bucket())
        b["rets"].add(r.id)
        b["ret"] += float(r.grand_total or 0)
        b["ret_tax"] += float(r.tax_total or 0)

    out = []
    for k, v in buckets.items():
        out.append(SalesReportRow(
            bucket=k, sales_count=len(v["sales"]), items_count=v["items"],
            subtotal=round(v["sub"], 2), discount_total=round(v["disc"], 2),
            tax_total=round(v["tax"], 2), grand_total=round(v["grand"], 2),
            returns_count=len(v["rets"]), returns_total=round(v["ret"], 2),
            returns_tax_total=round(v["ret_tax"], 2),
            net_total=round(v["grand"] - v["ret"], 2),
            net_revenue=round(v["rev"], 2), net_cost=round(v["cost"], 2),
            margin=round(v["rev"] - v["cost"], 2),
            margin_pct=_margin.margin_pct(v["rev"] - v["cost"], v["rev"]),
            cost_missing_items=v["no_cost"],
        ))
    out.sort(key=lambda r: r.bucket)
    return out


class PurchasesReportRow(BaseModel):
    bucket: str
    purchases_count: int
    items_count: int
    subtotal: float
    discount_total: float
    tax_total: float
    grand_total: float


@router.get("/reports/purchases", response_model=List[PurchasesReportRow])
def purchases_report(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    supplier_id: Optional[int] = None,
    group_by: str = Query("day", pattern="^(day|supplier)$"),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    report_store = resolve_report_store_filter(db, current_user, store_id)
    q = db.query(PharmacyPurchase).filter(
        PharmacyPurchase.hospital_id == current_user.hospital_id,
        PharmacyPurchase.status == "confirmed",
    )
    if report_store is not None:
        q = q.filter(PharmacyPurchase.store_id == report_store)
    if date_from:
        q = q.filter(PharmacyPurchase.entry_date >= date_from)
    if date_to:
        q = q.filter(PharmacyPurchase.entry_date <= date_to)
    if supplier_id:
        q = q.filter(PharmacyPurchase.supplier_id == supplier_id)
    rows = q.options(
        selectinload(PharmacyPurchase.items), joinedload(PharmacyPurchase.supplier),
    ).all()

    buckets: dict = {}
    for p in rows:
        key = p.entry_date.isoformat() if group_by == "day" else (p.supplier.name if p.supplier else "—")
        b = buckets.setdefault(key, {"count": 0, "items": 0, "sub": 0.0, "disc": 0.0, "tax": 0.0, "grand": 0.0})
        b["count"] += 1
        b["items"] += len(p.items)
        b["sub"] += p.subtotal or 0
        b["disc"] += p.total_discount or 0
        b["tax"] += p.total_tax or 0
        b["grand"] += p.grand_total or 0
    out = [PurchasesReportRow(
        bucket=k, purchases_count=v["count"], items_count=v["items"],
        subtotal=round(v["sub"], 2), discount_total=round(v["disc"], 2),
        tax_total=round(v["tax"], 2), grand_total=round(v["grand"], 2),
    ) for k, v in buckets.items()]
    out.sort(key=lambda r: r.bucket)
    return out


class StockOnHandRow(BaseModel):
    medicine_id: int
    medicine_code: str
    name: str
    total_stock: float
    batch_count: int
    nearest_expiry: Optional[date]
    stock_value_cost: float       # sum(qty * cost_price) across batches
    stock_value_mrp: float


@router.get("/reports/stock-on-hand", response_model=List[StockOnHandRow])
def stock_on_hand_report(
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    report_store = resolve_report_store_filter(db, current_user, store_id)
    inv_join = (PharmacyInventory.medicine_id == Medicine.id) & (PharmacyInventory.is_active == True)  # noqa: E712
    if report_store is not None:
        inv_join = inv_join & (PharmacyInventory.store_id == report_store)
    rows = db.query(
        Medicine.id, Medicine.medicine_code, Medicine.name,
        sa_func.coalesce(sa_func.sum(PharmacyInventory.quantity_in_stock), 0).label("total"),
        sa_func.count(PharmacyInventory.id).label("batches"),
        sa_func.min(PharmacyInventory.expiry_date).label("nearest"),
        sa_func.coalesce(sa_func.sum(PharmacyInventory.quantity_in_stock * PharmacyInventory.cost_price), 0).label("v_cost"),
        # cost_price is already per tablet (see _effective_cost), but batch MRP
        # is per strip while stock is in tablets — divide by tabs-per-strip.
        sa_func.coalesce(sa_func.sum(
            PharmacyInventory.quantity_in_stock * PharmacyInventory.mrp
            / sa_func.coalesce(sa_func.nullif(PharmacyInventory.strip_conversion_factor, 0), 1)
        ), 0).label("v_mrp"),
    ).outerjoin(
        PharmacyInventory, inv_join,
    ).filter(
        Medicine.hospital_id == current_user.hospital_id,
        Medicine.is_active == True,  # noqa: E712
    ).group_by(Medicine.id, Medicine.medicine_code, Medicine.name).order_by(Medicine.name).all()

    return [StockOnHandRow(
        medicine_id=r[0], medicine_code=r[1], name=r[2],
        total_stock=float(r[3] or 0), batch_count=int(r[4] or 0),
        nearest_expiry=r[5],
        stock_value_cost=round(float(r[6] or 0), 2),
        stock_value_mrp=round(float(r[7] or 0), 2),
    ) for r in rows]


class NarcoticRow(BaseModel):
    sale_date: datetime
    sale_number: str
    medicine_name: str
    quantity: float
    batch_number: Optional[str] = None
    patient_name: Optional[str] = None
    patient_phone: Optional[str] = None
    doctor_name: Optional[str] = None
    schedule: str    # which flag matched: narcotic / schedule_h / schedule_h1 / tramadol / controlled
    status: str      # P2.2: completed | voided — voided movements stay on the register


@router.get("/reports/narcotic-register", response_model=List[NarcoticRow])
def narcotic_register(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_narcotic_register")),
):
    """All sale lines for medicines flagged as narcotic / Schedule H / H1 / Tramadol / controlled.

    P2.2: voided sales remain on the register (with status='voided') — controlled
    substance compliance requires every movement be visible.
    """
    report_store = resolve_report_store_filter(db, current_user, store_id)
    q = db.query(PharmacySaleItem, PharmacySale, Medicine, PharmacyInventory).join(
        PharmacySale, PharmacySale.id == PharmacySaleItem.sale_id,
    ).join(
        Medicine, Medicine.id == PharmacySaleItem.medicine_id,
    ).outerjoin(
        PharmacyInventory, PharmacyInventory.id == PharmacySaleItem.batch_id,
    ).filter(
        PharmacySale.hospital_id == current_user.hospital_id,
        or_(
            Medicine.is_narcotic == True,        # noqa: E712
            Medicine.is_schedule_h == True,      # noqa: E712
            Medicine.is_schedule_h1 == True,     # noqa: E712
            Medicine.is_tramadol == True,        # noqa: E712
            Medicine.is_controlled == True,      # noqa: E712
        ),
    )
    if report_store is not None:
        q = q.filter(PharmacySale.store_id == report_store)
    start, end = _date_range(date_from, date_to)
    if start:
        q = q.filter(PharmacySale.sale_date >= start)
    if end:
        q = q.filter(PharmacySale.sale_date <= end)

    out = []
    for it, s, med, inv in q.order_by(PharmacySale.sale_date.desc()).all():
        # Pick the most specific schedule label
        sched = (
            "narcotic" if med.is_narcotic else
            "schedule_h1" if med.is_schedule_h1 else
            "schedule_h" if med.is_schedule_h else
            "tramadol" if med.is_tramadol else
            "controlled"
        )
        out.append(NarcoticRow(
            sale_date=s.sale_date, sale_number=s.sale_number,
            medicine_name=med.name, quantity=it.quantity,
            batch_number=inv.batch_number if inv else None,
            patient_name=s.patient_name, patient_phone=s.patient_phone,
            doctor_name=s.doctor_name, schedule=sched,
            status=s.status or "completed",
        ))
    return out


class TaxSummaryRow(BaseModel):
    hsn_code: str
    sgst_pct: float
    cgst_pct: float
    igst_pct: float
    taxable_value: float
    sgst_amount: float
    cgst_amount: float
    igst_amount: float
    total_tax: float


@router.get("/reports/tax-summary", response_model=List[TaxSummaryRow])
def tax_summary_report(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    """SGST / CGST breakdown across sale items, grouped by HSN code.

    P2.1: reads snapshot tax % from the sale item itself (not the live HSN
    master) so historical reports stay stable when rates are edited. Sale
    items written before the migration default to 0 on the snapshot columns;
    we fall back to the medicine's current HSN row in that case so legacy
    rows keep producing sensible output.
    """
    report_store = resolve_report_store_filter(db, current_user, store_id)
    q = db.query(PharmacySaleItem, PharmacySale, Medicine, PharmacyHSN).join(
        PharmacySale, PharmacySale.id == PharmacySaleItem.sale_id,
    ).join(
        Medicine, Medicine.id == PharmacySaleItem.medicine_id,
    ).outerjoin(
        PharmacyHSN, PharmacyHSN.id == Medicine.hsn_id,
    ).filter(
        PharmacySale.hospital_id == current_user.hospital_id,
        PharmacySale.status == "completed",
    )
    if report_store is not None:
        q = q.filter(PharmacySale.store_id == report_store)
    start, end = _date_range(date_from, date_to)
    if start:
        q = q.filter(PharmacySale.sale_date >= start)
    if end:
        q = q.filter(PharmacySale.sale_date <= end)

    buckets: dict = {}
    for it, s, med, hsn in q.all():
        # Prefer snapshot; fall back to current HSN master for pre-migration rows.
        snap_total = (it.sgst_pct or 0) + (it.cgst_pct or 0) + (it.igst_pct or 0)
        # normalized_line_pcts: sale snapshots store igst = sgst + cgst
        # alongside the intra-state split; counting all three double-taxed.
        if snap_total > 0:
            sgst, cgst, igst = normalized_line_pcts(it.sgst_pct, it.cgst_pct, it.igst_pct)
        elif hsn is not None:
            sgst, cgst, igst = normalized_line_pcts(hsn.sgst_pct, hsn.cgst_pct, hsn.igst_pct)
        else:
            sgst = cgst = igst = 0
        code = hsn.code if hsn else "—"
        key = (code, sgst, cgst, igst)
        b = buckets.setdefault(key, {"taxable": 0.0, "sgst": 0.0, "cgst": 0.0, "igst": 0.0})
        base = (it.quantity or 0) * (it.rate or 0)
        taxable = base * (1 - (it.discount_pct or 0) / 100.0)
        b["taxable"] += taxable
        b["sgst"] += taxable * (sgst / 100.0)
        b["cgst"] += taxable * (cgst / 100.0)
        b["igst"] += taxable * (igst / 100.0)

    return [TaxSummaryRow(
        hsn_code=k[0], sgst_pct=k[1], cgst_pct=k[2], igst_pct=k[3],
        taxable_value=round(v["taxable"], 2),
        sgst_amount=round(v["sgst"], 2),
        cgst_amount=round(v["cgst"], 2),
        igst_amount=round(v["igst"], 2),
        total_tax=round(v["sgst"] + v["cgst"] + v["igst"], 2),
    ) for k, v in buckets.items()]


# ============================================================================
# Phase 2 reports — P2.4 daily closeout, P2.5 margin, P2.7 supplier aging,
# P2.8 movement (fast/slow movers).
# ============================================================================


class DailyClosePaymentBucket(BaseModel):
    payment_type: str
    sales_count: int
    grand_total: float


class DailyCloseRow(BaseModel):
    cashier_id: Optional[int]
    cashier_name: Optional[str] = None
    sales_count: int
    voided_count: int
    gross: float
    discount: float
    tax: float
    net: float
    by_payment: List[DailyClosePaymentBucket] = Field(default_factory=list)
    # Confirmed sale returns dated this day, attributed to the user who
    # confirmed (paid out) the return.
    returns_count: int = 0
    returns_total: float = 0.0
    refunds_by_method: List[DailyClosePaymentBucket] = Field(default_factory=list)
    net_after_returns: float = 0.0   # net - returns_total
    cash_collected: float = 0.0      # cash portion of today's sales
    cash_refunded: float = 0.0       # cash refunds paid on returns
    net_cash: float = 0.0            # cash_collected - cash_refunded (expected drawer)


@router.get("/reports/daily-closeout", response_model=List[DailyCloseRow])
def daily_closeout_report(
    date: Optional[date] = Query(None, description="Defaults to today (server local date)"),
    cashier_id: Optional[int] = None,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    """One row per cashier for the chosen day. Used to print an end-of-day
    closeout slip per counter operator. Voided sales are counted separately
    so a quick reconciliation against cash-in-hand is possible.
    """
    from datetime import date as _date_cls
    the_day = date or _date_cls.today()
    start = datetime.combine(the_day, datetime.min.time())
    end = datetime.combine(the_day, datetime.max.time())

    report_store = resolve_report_store_filter(db, current_user, store_id)
    q = db.query(PharmacySale).filter(
        PharmacySale.hospital_id == current_user.hospital_id,
        PharmacySale.sale_date >= start,
        PharmacySale.sale_date <= end,
    )
    if report_store is not None:
        q = q.filter(PharmacySale.store_id == report_store)
    if cashier_id is not None:
        q = q.filter(PharmacySale.created_by == cashier_id)
    sales = q.all()

    rq = db.query(PharmacySaleReturn).filter(
        PharmacySaleReturn.hospital_id == current_user.hospital_id,
        PharmacySaleReturn.status == "confirmed",
        PharmacySaleReturn.return_date == the_day,
    )
    if report_store is not None:
        rq = rq.filter(PharmacySaleReturn.store_id == report_store)
    if cashier_id is not None:
        rq = rq.filter(PharmacySaleReturn.confirmed_by == cashier_id)
    day_returns = rq.all()

    # Resolve cashier display names once
    user_ids = {s.created_by for s in sales if s.created_by}
    user_ids |= {r.confirmed_by for r in day_returns if r.confirmed_by}
    name_map: dict = {}
    if user_ids:
        for uid, fn, ln, un in db.query(User.id, User.first_name, User.last_name, User.username).filter(
            User.id.in_(user_ids),
        ).all():
            full = f"{fn or ''} {ln or ''}".strip() or un
            name_map[uid] = full

    # Accumulate per cashier
    by_cashier: dict = {}

    def _cashier_bucket(cid):
        return by_cashier.setdefault(cid, {
            "sales": 0, "voided": 0, "gross": 0.0, "disc": 0.0, "tax": 0.0, "net": 0.0,
            "by_pay": {}, "rets": 0, "ret_total": 0.0, "refunds": {},
        })

    for s in sales:
        cid = s.created_by
        bucket = _cashier_bucket(cid)
        if s.status == "voided":
            bucket["voided"] += 1
            # Voided sales do not count toward net cash — skip totals.
            continue
        bucket["sales"] += 1
        bucket["gross"] += s.subtotal or 0
        bucket["disc"] += s.discount_total or 0
        bucket["tax"] += s.tax_total or 0
        bucket["net"] += s.grand_total or 0
        if s.amount_paid is not None and (s.billing_mode or "cash_at_pharmacy") == "cash_at_pharmacy":
            # Part-paid sale: the collected part is cash in hand, the rest is credit.
            paid = _svc_pay.effective_paid(_svc_pay.PHARMACY_SALE, s)
            due = _svc_pay.balance_due(_svc_pay.PHARMACY_SALE, s)
            for pt, amt in (("cash", paid), ("credit", due)):
                if amt > _svc_pay.EPS:
                    pb = bucket["by_pay"].setdefault(pt, {"count": 0, "total": 0.0})
                    pb["count"] += 1
                    pb["total"] += amt
            continue
        pt = s.payment_type or "cash"
        pb = bucket["by_pay"].setdefault(pt, {"count": 0, "total": 0.0})
        pb["count"] += 1
        pb["total"] += s.grand_total or 0

    for r in day_returns:
        bucket = _cashier_bucket(r.confirmed_by)
        bucket["rets"] += 1
        bucket["ret_total"] += float(r.grand_total or 0)
        method = (r.settlement_method or "none").lower()
        rb = bucket["refunds"].setdefault(method, {"count": 0, "total": 0.0})
        rb["count"] += 1
        rb["total"] += float(r.settlement_amount or 0)

    rows: List[DailyCloseRow] = []
    for cid, v in by_cashier.items():
        cash_in = float((v["by_pay"].get("cash") or {}).get("total", 0.0))
        cash_out = float((v["refunds"].get("cash") or {}).get("total", 0.0))
        rows.append(DailyCloseRow(
            cashier_id=cid, cashier_name=name_map.get(cid),
            sales_count=v["sales"], voided_count=v["voided"],
            gross=round(v["gross"], 2), discount=round(v["disc"], 2),
            tax=round(v["tax"], 2), net=round(v["net"], 2),
            by_payment=[
                DailyClosePaymentBucket(
                    payment_type=pt, sales_count=pb["count"],
                    grand_total=round(pb["total"], 2),
                )
                for pt, pb in sorted(v["by_pay"].items())
            ],
            returns_count=v["rets"], returns_total=round(v["ret_total"], 2),
            refunds_by_method=[
                DailyClosePaymentBucket(
                    payment_type=m, sales_count=rb["count"],
                    grand_total=round(rb["total"], 2),
                )
                for m, rb in sorted(v["refunds"].items())
            ],
            net_after_returns=round(v["net"] - v["ret_total"], 2),
            cash_collected=round(cash_in, 2),
            cash_refunded=round(cash_out, 2),
            net_cash=round(cash_in - cash_out, 2),
        ))
    rows.sort(key=lambda r: (r.cashier_name or "", r.cashier_id or 0))
    return rows


class MarginRow(BaseModel):
    bucket: str             # day (YYYY-MM-DD) or medicine name
    units_sold: float       # GROSS units sold (before returns)
    revenue: float          # GROSS revenue (before returns): excl. GST, after line + bill discounts
    cost: float             # GROSS cost: (sold + free qty) * batch.cost_price
    # Confirmed sale returns dated in the period (same bucket dimension).
    returned_units: float = 0.0
    returns_revenue: float = 0.0
    returns_cost: float = 0.0   # restocked returned qty * batch.cost_price (cost reversed)
    net_units: float = 0.0
    net_revenue: float = 0.0
    net_cost: float = 0.0
    gross_margin: float = 0.0   # revenue - cost (before returns)
    margin: float               # NET margin: net_revenue - net_cost
    margin_pct: float           # margin / net_revenue (0 if net_revenue <= 0)
    cost_missing_items: int = 0  # sold lines whose batch has no cost price


@router.get("/reports/margin", response_model=List[MarginRow])
def margin_report(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    group_by: str = Query("day", pattern="^(day|medicine)$"),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    """Realized margin per medicine or per day, net of sale returns.

    Same basis as the Sales report and medicine Insights (see pharmacy_margin):
    revenue excludes GST and is after line and bill discounts; cost includes
    free quantity. Confirmed returns dated in the period reverse revenue, and
    cost too when the goods went back into stock.

    Voided sales are excluded.
    """
    report_store = resolve_report_store_filter(db, current_user, store_id)
    q = db.query(PharmacySale).filter(
        PharmacySale.hospital_id == current_user.hospital_id,
        PharmacySale.status == "completed",
    )
    if report_store is not None:
        q = q.filter(PharmacySale.store_id == report_store)
    start, end = _date_range(date_from, date_to)
    if start:
        q = q.filter(PharmacySale.sale_date >= start)
    if end:
        q = q.filter(PharmacySale.sale_date <= end)
    sales = q.options(selectinload(PharmacySale.items)).all()
    returns = _confirmed_sale_returns(db, current_user.hospital_id, report_store, date_from, date_to)
    costs = _margin.batch_costs(db, [*sales, *returns])
    ratios = _margin.linked_sale_ratios(db, returns)

    med_ids = {it.medicine_id for doc in (*sales, *returns) for it in doc.items}
    med_names: dict = {}
    if med_ids:
        for mid, name in db.query(Medicine.id, Medicine.name).filter(
            Medicine.id.in_(med_ids),
        ).all():
            med_names[mid] = name

    def _new_margin_bucket():
        return {"qty": 0.0, "rev": 0.0, "cost": 0.0, "r_qty": 0.0, "r_rev": 0.0, "r_cost": 0.0,
                "no_cost": 0}

    buckets: dict = {}
    def _add(lines, day, prefix=""):
        for ln in lines:
            if group_by == "day":
                key = day.isoformat() if day else "?"
            else:
                key = med_names.get(ln.item.medicine_id) or f"#{ln.item.medicine_id}"
            b = buckets.setdefault(key, _new_margin_bucket())
            b[prefix + "qty"] += float(ln.item.quantity or 0)
            b[prefix + "rev"] += ln.revenue
            b[prefix + "cost"] += ln.cost
            if not prefix and ln.cost_missing:
                b["no_cost"] += 1

    for s in sales:
        _add(_margin.sale_lines(s, costs), s.sale_date.date() if s.sale_date else None)
    for r in returns:
        _add(_margin.return_lines(r, costs, ratios), r.return_date, "r_")

    out: List[MarginRow] = []
    for k, v in buckets.items():
        net_rev = v["rev"] - v["r_rev"]
        net_cost = v["cost"] - v["r_cost"]
        margin = net_rev - net_cost
        out.append(MarginRow(
            bucket=k, units_sold=round(v["qty"], 3),
            revenue=round(v["rev"], 2), cost=round(v["cost"], 2),
            returned_units=round(v["r_qty"], 3),
            returns_revenue=round(v["r_rev"], 2), returns_cost=round(v["r_cost"], 2),
            net_units=round(v["qty"] - v["r_qty"], 3),
            net_revenue=round(net_rev, 2), net_cost=round(net_cost, 2),
            gross_margin=round(v["rev"] - v["cost"], 2),
            margin=round(margin, 2), margin_pct=_margin.margin_pct(margin, net_rev),
            cost_missing_items=v["no_cost"],
        ))
    out.sort(key=lambda r: r.bucket)
    return out


class SupplierAgingRow(BaseModel):
    supplier_id: int
    supplier_name: str
    bucket_0_30: float
    bucket_31_60: float
    bucket_61_90: float
    bucket_90_plus: float
    total_outstanding: float


@router.get("/reports/supplier-aging", response_model=List[SupplierAgingRow])
def supplier_aging_report(
    as_of: Optional[date] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    """Creditor aging by age bucket for confirmed credit purchases.

    Outstanding per bill = grand_total − supplier payment allocations − debit note
    allocations. Cash / revoked purchases are excluded. Opening balances are not
    aged here (see supplier payables ledger).
    """
    from datetime import date as _date_cls
    from app.routes.pharmacy_returns import _purchase_allocated_totals

    today = as_of or _date_cls.today()

    rows = db.query(PharmacyPurchase, PharmacySupplier).join(
        PharmacySupplier, PharmacySupplier.id == PharmacyPurchase.supplier_id,
    ).filter(
        PharmacyPurchase.hospital_id == current_user.hospital_id,
        PharmacyPurchase.status == "confirmed",
        PharmacyPurchase.payment_type == "credit",
    ).all()

    allocated_map = _purchase_allocated_totals(db, [p.id for p, _ in rows])
    by_sup: dict = {}
    for p, sup in rows:
        outstanding = max(0.0, float(p.grand_total or 0) - allocated_map.get(p.id, 0.0))
        if outstanding <= 0.009:
            continue
        days = (today - p.entry_date).days if p.entry_date else 0
        amount = outstanding
        entry = by_sup.setdefault(sup.id, {
            "name": sup.name, "b0": 0.0, "b1": 0.0, "b2": 0.0, "b3": 0.0,
        })
        if days <= 30:
            entry["b0"] += amount
        elif days <= 60:
            entry["b1"] += amount
        elif days <= 90:
            entry["b2"] += amount
        else:
            entry["b3"] += amount

    out: List[SupplierAgingRow] = []
    for sid, v in by_sup.items():
        total = v["b0"] + v["b1"] + v["b2"] + v["b3"]
        out.append(SupplierAgingRow(
            supplier_id=sid, supplier_name=v["name"],
            bucket_0_30=round(v["b0"], 2), bucket_31_60=round(v["b1"], 2),
            bucket_61_90=round(v["b2"], 2), bucket_90_plus=round(v["b3"], 2),
            total_outstanding=round(total, 2),
        ))
    out.sort(key=lambda r: -r.total_outstanding)
    return out


class MovementRow(BaseModel):
    medicine_id: int
    medicine_name: str
    units_sold: float
    revenue: float
    stock_on_hand: float
    days_of_cover: Optional[float]   # None when no sales in the window
    abc_class: str                   # A / B / C


@router.get("/reports/movement", response_model=List[MovementRow])
def movement_report(
    days: int = Query(90, ge=1, le=365),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    """Per-medicine sales velocity over the last `days` days, classified ABC
    by Pareto on revenue (top 80% revenue → A, next 15% → B, bottom 5% → C).
    """
    report_store = resolve_report_store_filter(db, current_user, store_id)
    window_start = datetime.now() - timedelta(days=days)
    q = db.query(PharmacySaleItem, PharmacySale).join(
        PharmacySale, PharmacySale.id == PharmacySaleItem.sale_id,
    ).filter(
        PharmacySale.hospital_id == current_user.hospital_id,
        PharmacySale.status == "completed",
        PharmacySale.sale_date >= window_start,
    )
    if report_store is not None:
        q = q.filter(PharmacySale.store_id == report_store)
    rows = q.all()

    by_med: dict = {}
    for it, s in rows:
        b = by_med.setdefault(it.medicine_id, {"qty": 0.0, "rev": 0.0})
        base = float(it.quantity or 0) * float(it.rate or 0)
        b["qty"] += float(it.quantity or 0)
        b["rev"] += base * (1 - float(it.discount_pct or 0) / 100.0)

    # Stock on hand per medicine, including the ones with zero sales (for slow movers).
    stock_map: dict = {}
    name_map: dict = {}
    inv_join = (PharmacyInventory.medicine_id == Medicine.id) & (PharmacyInventory.is_active == True)  # noqa: E712
    if report_store is not None:
        inv_join = inv_join & (PharmacyInventory.store_id == report_store)
    for mid, name, stock in db.query(
        Medicine.id, Medicine.name,
        sa_func.coalesce(sa_func.sum(PharmacyInventory.quantity_in_stock), 0),
    ).outerjoin(
        PharmacyInventory, inv_join,
    ).filter(
        Medicine.hospital_id == current_user.hospital_id,
        Medicine.is_active == True,  # noqa: E712
    ).group_by(Medicine.id, Medicine.name).all():
        stock_map[mid] = float(stock or 0)
        name_map[mid] = name

    # Ensure every active medicine appears (slow movers with 0 sales still listed)
    for mid in name_map:
        by_med.setdefault(mid, {"qty": 0.0, "rev": 0.0})

    # ABC classification by cumulative revenue.
    sorted_meds = sorted(by_med.items(), key=lambda kv: -kv[1]["rev"])
    total_rev = sum(v["rev"] for _, v in sorted_meds) or 0
    cum = 0.0
    abc_map: dict = {}
    for mid, v in sorted_meds:
        if total_rev <= 0:
            abc_map[mid] = "C"
            continue
        cum += v["rev"]
        share = cum / total_rev
        abc_map[mid] = "A" if share <= 0.80 else ("B" if share <= 0.95 else "C")

    out: List[MovementRow] = []
    for mid, v in sorted_meds:
        qty = v["qty"]
        stock = stock_map.get(mid, 0.0)
        per_day = qty / days if days > 0 else 0
        doc = (stock / per_day) if per_day > 0 else None
        out.append(MovementRow(
            medicine_id=mid, medicine_name=name_map.get(mid, f"#{mid}"),
            units_sold=round(qty, 3), revenue=round(v["rev"], 2),
            stock_on_hand=round(stock, 3),
            days_of_cover=round(doc, 1) if doc is not None else None,
            abc_class=abc_map.get(mid, "C"),
        ))
    return out


# ============================================================================
# PDFs (Section I)
# ----------------------------------------------------------------------------
# All four generators live in pdf_service.PDFService; the routes below shape
# the source rows into the dicts each generator expects and return the buffer
# as application/pdf with the standard `include_header` toggle.
# ============================================================================

def _hospital_info_for_pdf(db: Session, hospital_id: int) -> dict:
    h = db.query(Hospital).filter(Hospital.id == hospital_id).first()
    return {
        "name": h.name if h else "PHARMACY",
        "address": getattr(h, "address", "") if h else "",
        "phone": getattr(h, "phone", "") if h else "",
        "email": getattr(h, "email", "") if h else "",
        "logo_url": getattr(h, "logo_url", "") if h else "",
    }


def _pharmacy_report_gstin(cfg: dict, hospital) -> str:
    """Pharmacy GSTIN for invoices: own number, else hospital if opted in, else blank."""
    from app.services.gst_return_forms import hospital_gstin, resolve_config_gstin
    gstin, _ = resolve_config_gstin(cfg, hospital_gstin(hospital), config_module="pharmacy")
    return gstin


def _pharmacy_hospital_info_for_pdf(db: Session, hospital_id: int) -> dict:
    """Prefer pharmacy module config (provider_* / gst_number); fall back to hospital."""
    from app.models.permissions import HospitalSettings

    h = db.query(Hospital).filter(Hospital.id == hospital_id).first()
    settings = db.query(HospitalSettings).filter(
        HospitalSettings.setting_category == "pharmacy_config"
    ).all()
    cfg = {s.setting_key: s.setting_value for s in settings}

    hosp_name = h.name if h else "PHARMACY"
    name = (cfg.get("provider_name") or "").strip() or hosp_name

    addr_parts = []
    if (cfg.get("provider_address") or "").strip():
        addr_parts.append(cfg["provider_address"].strip())
    city_line = ", ".join(
        p for p in [
            (cfg.get("provider_city") or "").strip(),
            (cfg.get("provider_state") or "").strip(),
            (cfg.get("provider_pincode") or "").strip(),
        ] if p
    )
    if city_line:
        addr_parts.append(city_line)
    address = ", ".join(addr_parts) if addr_parts else (getattr(h, "address", "") if h else "")

    return {
        "name": name,
        "hospital_subname": hosp_name if name.strip().upper() != hosp_name.strip().upper() else "",
        "address": address,
        "phone": (cfg.get("provider_phone") or "").strip() or (getattr(h, "phone", "") if h else ""),
        "email": (cfg.get("provider_email") or "").strip() or (getattr(h, "email", "") if h else ""),
        "logo_url": (cfg.get("provider_logo") or "").strip() or (getattr(h, "logo_url", "") if h else ""),
        "gstin": _pharmacy_report_gstin(cfg, h),
        # Settings → Pharmacy → Registration & License. Falls back to the
        # generic "License Number" field on the same form.
        "drug_license_number": (
            (cfg.get("drug_license_number") or "").strip()
            or (cfg.get("license_number") or "").strip()
        ),
    }


def _resolve_sale_op_ip_meta(db: Session, sale: PharmacySale) -> dict:
    """UHID (MRN), Opno (visit/appointment), Admission ID (admission number)."""
    uhid = ""
    village = ""
    district = ""
    opno = "0"
    ipno = "0"

    if getattr(sale, "patient_ip_id", None):
        from app.models.patient import Patient
        pat = db.query(Patient).filter(Patient.patient_id == sale.patient_ip_id).first()
        if pat:
            uhid = (pat.mrn or "").strip()
            village = pat.village or ""
            district = pat.district or ""

    admission_id = _sale_display_admission_id(db, sale)
    ipno = _admission_number(db, admission_id) or "0"

    rx = db.query(Prescription).filter(Prescription.pharmacy_sale_id == sale.id).first()
    if rx and getattr(rx, "consultation_id", None):
        from app.models.ehr import Consultation
        from app.models.outpatient import Appointment, OutpatientVisit
        consult = db.query(Consultation).filter(Consultation.id == rx.consultation_id).first()
        if consult and consult.appointment_id:
            visit = (
                db.query(OutpatientVisit)
                .filter(OutpatientVisit.appointment_id == consult.appointment_id)
                .order_by(OutpatientVisit.id.desc())
                .first()
            )
            if visit and visit.visit_number:
                opno = visit.visit_number
            else:
                appt = db.query(Appointment).filter(Appointment.id == consult.appointment_id).first()
                if appt and appt.appointment_number:
                    opno = appt.appointment_number

    return {
        "uhid": uhid or "",
        "opno": opno or "0",
        "ipno": ipno or "0",
        "village": village,
        "district": district,
        "admission_id": admission_id,
    }


def _split_sale_sgst_cgst(shaped: dict) -> tuple:
    """Return (sgst_tax, cgst_tax) by splitting each line's tax by snapshotted %.

    Uses the same taxable base as POS (`compute_line_tax`) so inclusive/exclusive
    modes stay consistent with stored tax_total.
    """
    tax_mode = shaped.get("tax_mode") or "inclusive"
    sgst_total = 0.0
    cgst_total = 0.0
    for it in shaped.get("items") or []:
        base = float(it.get("quantity") or 0) * float(it.get("rate") or 0)
        disc = float(it.get("discount_pct") or 0)
        base_after = base * (1 - disc / 100.0)
        tax_pct = float(it.get("tax_pct") or 0)
        _taxable, tax_amt, _lt = compute_line_tax(base_after, tax_pct, tax_mode=tax_mode)
        sgst = float(it.get("sgst_pct") or 0)
        cgst = float(it.get("cgst_pct") or 0)
        denom = sgst + cgst
        if tax_amt <= 0 or denom <= 0:
            continue
        sgst_total += tax_amt * (sgst / denom)
        cgst_total += tax_amt * (cgst / denom)
    return round(sgst_total, 2), round(cgst_total, 2)


def _split_purchase_gst(shaped: dict) -> tuple:
    """Return (sgst_tax, cgst_tax, igst_tax) by splitting each line's tax_amount by snapshotted %."""
    sgst_total = 0.0
    cgst_total = 0.0
    igst_total = 0.0
    for it in shaped.get("items") or []:
        tax_amt = float(it.get("tax_amount") or 0)
        sgst = float(it.get("sgst_pct") or 0)
        cgst = float(it.get("cgst_pct") or 0)
        igst = float(it.get("igst_pct") or 0)
        if tax_amt <= 0:
            continue
        denom = sgst + cgst
        if denom > 0:
            sgst_total += tax_amt * (sgst / denom)
            cgst_total += tax_amt * (cgst / denom)
        elif igst > 0:
            igst_total += tax_amt
    return round(sgst_total, 2), round(cgst_total, 2), round(igst_total, 2)


_SUPPLIER_GST_LABELS = {
    "registered": "Registered",
    "unregistered": "Unregistered",
    "composition": "Composition",
}


def _enrich_purchase_invoice_payload(purchase: PharmacyPurchase, shaped: dict, db: Session) -> dict:
    """Add retail-bill meta fields expected by generate_pharmacy_purchase_pdf."""
    sup = purchase.supplier
    if sup:
        shaped["supplier_gstin"] = (
            (getattr(sup, "gstin_no", None) or getattr(sup, "gstin", None) or "").strip()
        )
        shaped["supplier_address"] = (getattr(sup, "address", None) or "").strip()
        shaped["supplier_phone"] = (
            (getattr(sup, "mobile", None) or getattr(sup, "phone", None) or "").strip()
        )
        reg = (getattr(sup, "ledger_type", None) or "registered").strip().lower()
        shaped["supplier_gst_type"] = _SUPPLIER_GST_LABELS.get(reg, reg.title())
    else:
        shaped["supplier_gstin"] = ""
        shaped["supplier_address"] = ""
        shaped["supplier_phone"] = ""
        shaped["supplier_gst_type"] = ""

    prepared = "PHARMACY"
    if getattr(purchase, "created_by", None):
        u = db.query(User).filter(User.id == purchase.created_by).first()
        if u and u.username:
            prepared = u.username.upper()
    shaped["prepared_by"] = prepared
    shaped["printed_by"] = prepared

    enriched_items = []
    for row, it in zip(purchase.items, shaped.get("items") or []):
        med = db.query(Medicine).filter(Medicine.id == it["medicine_id"]).first()
        inv = None
        if it.get("inventory_id"):
            inv = db.query(PharmacyInventory).filter(
                PharmacyInventory.id == it["inventory_id"],
            ).first()
        ei = dict(it)
        ei["manufacturer"] = _medicine_manufacturer_name(db, med)
        ei["schedule"] = _medicine_schedule_label(med)
        ei["hsn_code"] = _resolve_line_hsn_code(db, med, inv)
        if not ei["hsn_code"] and getattr(row, "hsn_id", None):
            hsn = db.query(PharmacyHSN).filter(PharmacyHSN.id == row.hsn_id).first()
            ei["hsn_code"] = (hsn.code if hsn else "") or ""
        ei["sgst_pct"], ei["cgst_pct"], ei["igst_pct"] = normalized_line_pcts(
            getattr(row, "sgst_pct", None), getattr(row, "cgst_pct", None), getattr(row, "igst_pct", None),
        )
        qty = float(it.get("quantity") or 0)
        free = float(it.get("free_quantity") or 0)
        ei["qty_display"] = f"{qty:g}+{free:g}" if free > 0 else f"{qty:g}"
        enriched_items.append(ei)
    shaped["items"] = enriched_items

    sgst_tax, cgst_tax, igst_tax = _split_purchase_gst(shaped)
    shaped["sgst_tax"] = sgst_tax
    shaped["cgst_tax"] = cgst_tax
    shaped["igst_tax"] = igst_tax
    shaped["gst_treatment"] = purchase_treatment(purchase)

    line_sum = sum(float(it.get("line_total") or 0) for it in shaped.get("items") or [])
    shaped["total_amt"] = round(line_sum, 2) if line_sum else round(
        float(shaped.get("subtotal") or 0)
        + float(shaped.get("total_tax") or 0)
        - float(shaped.get("total_discount") or 0),
        2,
    )
    shaped["net_amt"] = float(shaped.get("grand_total") or 0)
    return shaped


def _enrich_sale_invoice_payload(sale: PharmacySale, shaped: dict, db: Session) -> dict:
    """Add retail-bill meta fields expected by generate_pharmacy_sale_invoice_pdf."""
    meta = _resolve_sale_op_ip_meta(db, sale)
    shaped["uhid"] = meta["uhid"]
    shaped["opno"] = meta["opno"]
    shaped["ipno"] = meta["ipno"]
    if meta.get("village"):
        shaped["village"] = meta["village"]
    if meta.get("district"):
        shaped["district"] = meta["district"]

    billing_mode = getattr(sale, "billing_mode", None) or shaped.get("billing_mode") or "cash_at_pharmacy"
    is_ip = (
        billing_mode == "inpatient_bill"
        or bool(getattr(sale, "admission_id", None))
        or (meta.get("ipno") and meta["ipno"] != "0")
    )
    shaped["sales_type"] = "IP Sales" if is_ip else "OP Sales"
    shaped["category"] = (shaped.get("payment_type") or "cash").upper()

    prepared = "PHARMACY"
    if getattr(sale, "created_by", None):
        u = db.query(User).filter(User.id == sale.created_by).first()
        if u and u.username:
            prepared = u.username.upper()
    shaped["prepared_by"] = prepared
    shaped["printed_by"] = prepared

    sgst_tax, cgst_tax = _split_sale_sgst_cgst(shaped)
    shaped["sgst_tax"] = sgst_tax
    shaped["cgst_tax"] = cgst_tax

    grand = float(shaped.get("grand_total") or 0)
    if billing_mode == "inpatient_bill":
        shaped["paid_amt"] = 0.0
    else:
        shaped["paid_amt"] = _svc_pay.effective_paid(_svc_pay.PHARMACY_SALE, sale)
        shaped["balance_due"] = _svc_pay.balance_due(_svc_pay.PHARMACY_SALE, sale)

    # Total Amt ≈ sum of line totals; Net Amt = grand_total (may differ by rounding)
    line_sum = sum(float(it.get("line_total") or 0) for it in (shaped.get("items") or []))
    shaped["total_amt"] = round(line_sum, 2) if line_sum else round(
        float(shaped.get("subtotal") or 0) + float(shaped.get("tax_total") or 0)
        - float(shaped.get("discount_total") or 0),
        2,
    )
    shaped["net_amt"] = grand
    return shaped


def _pdf_response(buffer, filename: str) -> StreamingResponse:
    return StreamingResponse(
        buffer, media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


def _hospital_sale(db: Session, sid: int, user: User) -> PharmacySale:
    sale = db.query(PharmacySale).filter(
        PharmacySale.id == sid,
        PharmacySale.hospital_id == user.hospital_id,
    ).first()
    if not sale:
        raise HTTPException(status_code=404, detail="Sale not found")
    return sale


def _sale_payment_payload(db: Session, sale: PharmacySale) -> dict:
    return {
        **_svc_pay.summary(_svc_pay.PHARMACY_SALE, sale),
        "sale_id": sale.id,
        "sale_number": sale.sale_number,
        "payments": _svc_pay.payment_rows_json(_svc_pay.payments_for(db, _svc_pay.PHARMACY_SALE, [sale.id])),
    }


@router.get("/sales/{sid}/payments")
def list_sale_payments(
    sid: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_sales")),
):
    """Paid / balance and every collection against a counter sale."""
    return _sale_payment_payload(db, _hospital_sale(db, sid, current_user))


@router.post("/sales/{sid}/payments")
def collect_sale_payment(
    sid: int,
    body: ServicePaymentIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "create_sale")),
):
    """Collect full or partial payment against a credit / part-paid counter sale."""
    sale = _hospital_sale(db, sid, current_user)
    if (sale.billing_mode or "cash_at_pharmacy") != "cash_at_pharmacy":
        raise HTTPException(status_code=400, detail="Inpatient sales are settled on the admission bill")
    _svc_pay.record_payment(
        db, _svc_pay.PHARMACY_SALE, sale, body.amount,
        method=body.payment_method, received_by_id=current_user.id,
        hospital_id=current_user.hospital_id, reference=body.reference, notes=body.notes,
    )
    db.commit(); db.refresh(sale)
    _svc_pay.audit_collection(db, current_user, _svc_pay.PHARMACY_SALE, sale.id,
                              sale.sale_number, body.amount, body.payment_method)
    return _sale_payment_payload(db, sale)


@router.get("/sales/{sid}/invoice/pdf")
def sale_invoice_pdf(
    sid: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_sales")),
):
    s = db.query(PharmacySale).filter(
        PharmacySale.id == sid,
        PharmacySale.hospital_id == current_user.hospital_id,
    ).first()
    if not s:
        raise HTTPException(status_code=404, detail="Sale not found")
    shaped = _shape_sale(s, db).model_dump()
    shaped["void_reason"] = s.void_reason
    shaped["store_name"] = _store_label(db, s.store_id)
    shaped = _enrich_sale_invoice_payload(s, shaped, db)
    hi = _pharmacy_hospital_info_for_pdf(db, current_user.hospital_id)
    buf = pdf_service.generate_pharmacy_sale_invoice_pdf(shaped, hi, **pdf_gen_kwargs(db, current_user.hospital_id, 'pharmacy_sale_invoice'))
    return _pdf_response(buf, f"{s.sale_number}.pdf")


@router.get("/purchases/{pid}/pdf")
def purchase_pdf(
    pid: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_purchases")),
):
    p = db.query(PharmacyPurchase).filter(
        PharmacyPurchase.id == pid,
        PharmacyPurchase.hospital_id == current_user.hospital_id,
    ).first()
    if not p:
        raise HTTPException(status_code=404, detail="Purchase not found")
    shaped = _shape_purchase(p, db).model_dump()
    shaped["notes"] = p.notes
    shaped["revoke_reason"] = p.revoke_reason
    shaped["store_name"] = _store_label(db, p.store_id)
    shaped = _enrich_purchase_invoice_payload(p, shaped, db)
    hi = _pharmacy_hospital_info_for_pdf(db, current_user.hospital_id)
    buf = pdf_service.generate_pharmacy_purchase_pdf(shaped, hi, **pdf_gen_kwargs(db, current_user.hospital_id, 'pharmacy_purchase'))
    return _pdf_response(buf, f"{p.purchase_number}.pdf")


@router.get("/prescriptions/{rx_id}/dispense/pdf")
def dispense_slip_pdf(
    rx_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_dispense_queue")),
):
    rx = db.query(Prescription).filter(Prescription.id == rx_id).first()
    if not rx:
        raise HTTPException(status_code=404, detail="Prescription not found")

    # Build "lines" from the most recent dispense ledger entries for this Rx.
    led_rows = db.query(PharmacyStockLedger, PharmacyInventory, Medicine).join(
        PharmacyInventory, PharmacyInventory.id == PharmacyStockLedger.batch_id,
    ).join(
        Medicine, Medicine.id == PharmacyStockLedger.medicine_id,
    ).filter(
        PharmacyStockLedger.txn_type == "rx_dispense",
        PharmacyStockLedger.reference_type == "prescription",
        PharmacyStockLedger.reference_id == rx.id,
    ).order_by(PharmacyStockLedger.created_at.desc()).all()
    lines = [{
        "medicine_name": med.name,
        "batch_number": inv.batch_number if inv else None,
        "quantity": abs(led.qty_delta or 0),
    } for led, inv, med in led_rows]

    # Patient / doctor names (best-effort — Rx FKs point at patients + users)
    patient_name = None
    doctor_name = None
    patient_village = ""
    patient_district = ""
    try:
        from app.models.patient import Patient
        p_row = db.query(Patient).filter(Patient.id == rx.patient_id).first()
        if p_row:
            patient_name = f"{p_row.first_name} {p_row.last_name}".strip()
            patient_village = p_row.village or ""
            patient_district = p_row.district or ""
    except Exception:
        pass
    try:
        doc_row = db.query(User).filter(User.id == rx.doctor_id).first()
        if doc_row:
            doctor_name = f"Dr. {doc_row.first_name} {doc_row.last_name}".strip()
    except Exception:
        pass

    data = {
        "prescription_number": rx.prescription_number,
        "prescription_date": rx.prescription_date,
        "patient_name": patient_name,
        "doctor_name": doctor_name,
        "village": patient_village,
        "district": patient_district,
        "dispensed_by": f"{current_user.first_name} {current_user.last_name}",
        "store_name": _store_label(db, rx.dispense_store_id),
        "lines": lines,
        "notes": rx.notes,
    }
    hi = _hospital_info_for_pdf(db, current_user.hospital_id)
    buf = pdf_service.generate_pharmacy_dispense_slip_pdf(data, hi, **pdf_gen_kwargs(db, current_user.hospital_id, 'pharmacy_dispense'))
    return _pdf_response(buf, f"dispense_{rx.prescription_number}.pdf")


@router.get("/reports/narcotic-register/pdf")
def narcotic_register_pdf(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_narcotic_register")),
):
    rows = narcotic_register(date_from=date_from, date_to=date_to, store_id=store_id,
                             db=db, current_user=current_user)
    hi = _hospital_info_for_pdf(db, current_user.hospital_id)
    period = {
        "from": date_from.isoformat() if date_from else None,
        "to": date_to.isoformat() if date_to else None,
    }
    # Convert Pydantic rows → plain dicts for the generator
    row_dicts = [r.model_dump() for r in rows]
    buf = pdf_service.generate_narcotic_register_pdf(row_dicts, period, hi, **pdf_gen_kwargs(db, current_user.hospital_id, 'narcotic_register'))
    return _pdf_response(buf, "narcotic_register.pdf")


# ============================================================================
# Phase-2 report PDFs — all go through the generic tabular generator.
# ============================================================================

def _report_period(date_from: Optional[date], date_to: Optional[date]) -> dict:
    return {
        "from": date_from.isoformat() if date_from else None,
        "to": date_to.isoformat() if date_to else None,
    }


def _report_pdf_meta(
    db: Session,
    user: User,
    store_id: Optional[int],
    extra: Optional[dict] = None,
) -> dict:
    meta = dict(extra or {})
    report_store = resolve_report_store_filter(db, user, store_id)
    label = _store_label(db, report_store)
    if label:
        meta["Store"] = label
    return meta


@router.get("/reports/sales/pdf")
def sales_report_pdf(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    group_by: str = Query("day", pattern=SALES_REPORT_GROUP_PATTERN),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    rows = sales_report(date_from=date_from, date_to=date_to, group_by=group_by,
                        store_id=store_id, db=db, current_user=current_user)
    hi = _hospital_info_for_pdf(db, current_user.hospital_id)
    cols = [
        {"key": "bucket", "label": group_by.replace("_", " ").title(), "width": 3},
        {"key": "sales_count", "label": "Sales", "align": "RIGHT", "width": 1},
        {"key": "items_count", "label": "Items", "align": "RIGHT", "width": 1},
        {"key": "subtotal", "label": "Subtotal", "align": "RIGHT", "width": 1.5},
        {"key": "discount_total", "label": "Discount", "align": "RIGHT", "width": 1.5},
        {"key": "tax_total", "label": "Tax", "align": "RIGHT", "width": 1.3},
        {"key": "grand_total", "label": "Gross Sales", "align": "RIGHT", "width": 1.6},
        {"key": "returns_count", "label": "Returns", "align": "RIGHT", "width": 1.15},
        {"key": "returns_total", "label": "Returns Amt", "align": "RIGHT", "width": 1.6},
        {"key": "net_total", "label": "Net Sales", "align": "RIGHT", "width": 1.6},
        {"key": "net_revenue", "label": "Net excl. GST", "align": "RIGHT", "width": 1.6},
        {"key": "net_cost", "label": "Cost", "align": "RIGHT", "width": 1.5},
        {"key": "margin", "label": "Margin", "align": "RIGHT", "width": 1.5},
        {"key": "margin_pct", "label": "Margin %", "align": "RIGHT", "width": 1.3},
    ]
    row_dicts = [r.model_dump() for r in rows]
    missing = sum(r["cost_missing_items"] for r in row_dicts)
    pdf_meta = {"Group by": group_by}
    if missing:
        pdf_meta["Items without cost price (margin overstated)"] = missing
    if row_dicts:
        tot = {"bucket": "TOTAL"}
        for k in ("sales_count", "items_count", "returns_count"):
            tot[k] = sum(int(r[k] or 0) for r in row_dicts)
        for k in ("subtotal", "discount_total", "tax_total", "grand_total", "returns_total", "net_total",
                  "net_revenue", "net_cost", "margin"):
            tot[k] = round(sum(float(r[k] or 0) for r in row_dicts), 2)
        tot["margin_pct"] = _margin.margin_pct(tot["margin"], tot["net_revenue"])
        if group_by in _SALES_ITEM_LEVEL_GROUPS:
            # one sale spans several item buckets — a summed count would overstate
            tot["sales_count"] = None
            tot["returns_count"] = None
        row_dicts.append(tot)
    buf = pdf_service.generate_pharmacy_report_pdf(
        title="SALES REPORT", period=_report_period(date_from, date_to),
        columns=cols, rows=row_dicts,
        hospital_info=hi, **pdf_gen_kwargs(db, current_user.hospital_id, 'pharmacy_report'),
        meta=_report_pdf_meta(db, current_user, store_id, pdf_meta),
    )
    return _pdf_response(buf, "pharmacy_sales.pdf")


@router.get("/reports/purchases/pdf")
def purchases_report_pdf(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    supplier_id: Optional[int] = None,
    group_by: str = Query("day", pattern="^(day|supplier)$"),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    rows = purchases_report(date_from=date_from, date_to=date_to,
                            supplier_id=supplier_id, group_by=group_by,
                            store_id=store_id, db=db, current_user=current_user)
    hi = _hospital_info_for_pdf(db, current_user.hospital_id)
    cols = [
        {"key": "bucket", "label": group_by.title(), "width": 3},
        {"key": "purchases_count", "label": "Purchases", "align": "RIGHT", "width": 1},
        {"key": "items_count", "label": "Items", "align": "RIGHT", "width": 1},
        {"key": "subtotal", "label": "Subtotal", "align": "RIGHT", "width": 1.5},
        {"key": "discount_total", "label": "Discount", "align": "RIGHT", "width": 1.5},
        {"key": "tax_total", "label": "Tax", "align": "RIGHT", "width": 1.5},
        {"key": "grand_total", "label": "Grand Total", "align": "RIGHT", "width": 1.8},
    ]
    buf = pdf_service.generate_pharmacy_report_pdf(
        title="PURCHASES REPORT", period=_report_period(date_from, date_to),
        columns=cols, rows=[r.model_dump() for r in rows],
        hospital_info=hi, **pdf_gen_kwargs(db, current_user.hospital_id, 'pharmacy_report'),
        meta=_report_pdf_meta(db, current_user, store_id, {"Group by": group_by}),
    )
    return _pdf_response(buf, "pharmacy_purchases.pdf")


@router.get("/reports/stock-on-hand/pdf")
def stock_on_hand_pdf(
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    rows = stock_on_hand_report(store_id=store_id, db=db, current_user=current_user)
    hi = _hospital_info_for_pdf(db, current_user.hospital_id)
    cols = [
        {"key": "medicine_code", "label": "Code", "width": 1.2},
        {"key": "name", "label": "Medicine", "width": 3},
        {"key": "total_stock", "label": "Qty", "align": "RIGHT", "width": 1},
        {"key": "batch_count", "label": "Batches", "align": "RIGHT", "width": 1},
        {"key": "nearest_expiry", "label": "Nearest Expiry", "width": 1.2,
         "formatter": lambda v: v.isoformat() if v else "—"},
        {"key": "stock_value_cost", "label": "Value @ Cost", "align": "RIGHT", "width": 1.4},
        {"key": "stock_value_mrp", "label": "Value @ MRP", "align": "RIGHT", "width": 1.4},
    ]
    buf = pdf_service.generate_pharmacy_report_pdf(
        title="STOCK ON HAND", period=None,
        columns=cols, rows=[r.model_dump() for r in rows],
        hospital_info=hi, **pdf_gen_kwargs(db, current_user.hospital_id, 'pharmacy_report'),
        meta=_report_pdf_meta(db, current_user, store_id),
    )
    return _pdf_response(buf, "pharmacy_stock.pdf")


@router.get("/reports/tax-summary/pdf")
def tax_summary_pdf(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    rows = tax_summary_report(date_from=date_from, date_to=date_to, store_id=store_id,
                              db=db, current_user=current_user)
    hi = _hospital_info_for_pdf(db, current_user.hospital_id)
    cols = [
        {"key": "hsn_code", "label": "HSN", "width": 1.3},
        {"key": "sgst_pct", "label": "SGST %", "align": "RIGHT", "width": 0.8},
        {"key": "cgst_pct", "label": "CGST %", "align": "RIGHT", "width": 0.8},
        {"key": "igst_pct", "label": "IGST %", "align": "RIGHT", "width": 0.8},
        {"key": "taxable_value", "label": "Taxable", "align": "RIGHT", "width": 1.5},
        {"key": "sgst_amount", "label": "SGST", "align": "RIGHT", "width": 1.2},
        {"key": "cgst_amount", "label": "CGST", "align": "RIGHT", "width": 1.2},
        {"key": "igst_amount", "label": "IGST", "align": "RIGHT", "width": 1.2},
        {"key": "total_tax", "label": "Total Tax", "align": "RIGHT", "width": 1.4},
    ]
    buf = pdf_service.generate_pharmacy_report_pdf(
        title="TAX SUMMARY", period=_report_period(date_from, date_to),
        columns=cols, rows=[r.model_dump() for r in rows],
        hospital_info=hi, **pdf_gen_kwargs(db, current_user.hospital_id, 'pharmacy_report'),
        meta=_report_pdf_meta(db, current_user, store_id),
    )
    return _pdf_response(buf, "pharmacy_tax_summary.pdf")


@router.get("/reports/daily-closeout/pdf")
def daily_closeout_pdf(
    date: Optional[date] = None,
    cashier_id: Optional[int] = None,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    rows = daily_closeout_report(date=date, cashier_id=cashier_id, store_id=store_id,
                                 db=db, current_user=current_user)
    hi = _hospital_info_for_pdf(db, current_user.hospital_id)
    cols = [
        {"key": "cashier_name", "label": "Cashier", "width": 2.5,
         "formatter": lambda v: v or "(unknown)"},
        {"key": "sales_count", "label": "Sales", "align": "RIGHT", "width": 0.8},
        {"key": "voided_count", "label": "Voided", "align": "RIGHT", "width": 0.8},
        {"key": "gross", "label": "Gross", "align": "RIGHT", "width": 1.3},
        {"key": "discount", "label": "Discount", "align": "RIGHT", "width": 1.3},
        {"key": "tax", "label": "Tax", "align": "RIGHT", "width": 1.2},
        {"key": "net", "label": "Net Sales", "align": "RIGHT", "width": 1.3},
        {"key": "by_payment", "label": "By Payment", "width": 2.2,
         "formatter": lambda v: ", ".join(
             f"{b['payment_type']}: ₹{b['grand_total']:.2f} ({b['sales_count']})"
             for b in (v or [])
         ) or "—"},
        {"key": "returns_total", "label": "Returns", "align": "RIGHT", "width": 1.2},
        {"key": "refunds_by_method", "label": "Refunds", "width": 1.8,
         "formatter": lambda v: ", ".join(
             f"{b['payment_type']}: ₹{b['grand_total']:.2f} ({b['sales_count']})"
             for b in (v or [])
         ) or "—"},
        {"key": "net_after_returns", "label": "Net After Ret.", "align": "RIGHT", "width": 1.3},
        {"key": "net_cash", "label": "Net Cash", "align": "RIGHT", "width": 1.3},
    ]
    from datetime import date as _d
    the_day = (date or _d.today()).isoformat()
    buf = pdf_service.generate_pharmacy_report_pdf(
        title="DAILY CLOSEOUT", period={"from": the_day, "to": the_day},
        columns=cols, rows=[r.model_dump() for r in rows],
        hospital_info=hi, **pdf_gen_kwargs(db, current_user.hospital_id, 'pharmacy_report'),
        meta=_report_pdf_meta(db, current_user, store_id),
    )
    return _pdf_response(buf, f"closeout_{the_day}.pdf")


@router.get("/reports/margin/pdf")
def margin_report_pdf(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    group_by: str = Query("day", pattern="^(day|medicine)$"),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    rows = margin_report(date_from=date_from, date_to=date_to, group_by=group_by,
                         store_id=store_id, db=db, current_user=current_user)
    hi = _hospital_info_for_pdf(db, current_user.hospital_id)
    cols = [
        {"key": "bucket", "label": group_by.title(), "width": 3},
        {"key": "units_sold", "label": "Units Sold", "align": "RIGHT", "width": 1},
        {"key": "returned_units", "label": "Units Ret.", "align": "RIGHT", "width": 1},
        {"key": "revenue", "label": "Gross Revenue", "align": "RIGHT", "width": 1.4},
        {"key": "returns_revenue", "label": "Returns", "align": "RIGHT", "width": 1.3},
        {"key": "net_revenue", "label": "Net Revenue", "align": "RIGHT", "width": 1.4},
        {"key": "net_cost", "label": "Net Cost", "align": "RIGHT", "width": 1.4},
        {"key": "margin", "label": "Net Margin", "align": "RIGHT", "width": 1.4},
        {"key": "margin_pct", "label": "Margin %", "align": "RIGHT", "width": 1},
    ]
    pdf_meta = {"Group by": group_by, "Revenue": "excl. GST"}
    missing = sum(r.cost_missing_items for r in rows)
    if missing:
        pdf_meta["Items without cost price (margin overstated)"] = missing
    buf = pdf_service.generate_pharmacy_report_pdf(
        title="PROFIT / MARGIN", period=_report_period(date_from, date_to),
        columns=cols, rows=[r.model_dump() for r in rows],
        hospital_info=hi, **pdf_gen_kwargs(db, current_user.hospital_id, 'pharmacy_report'),
        meta=_report_pdf_meta(db, current_user, store_id, pdf_meta),
    )
    return _pdf_response(buf, "pharmacy_margin.pdf")


@router.get("/reports/supplier-aging/pdf")
def supplier_aging_pdf(
    as_of: Optional[date] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    rows = supplier_aging_report(as_of=as_of, db=db, current_user=current_user)
    hi = _hospital_info_for_pdf(db, current_user.hospital_id)
    cols = [
        {"key": "supplier_name", "label": "Supplier", "width": 3},
        {"key": "bucket_0_30", "label": "0–30 d", "align": "RIGHT", "width": 1.2},
        {"key": "bucket_31_60", "label": "31–60 d", "align": "RIGHT", "width": 1.2},
        {"key": "bucket_61_90", "label": "61–90 d", "align": "RIGHT", "width": 1.2},
        {"key": "bucket_90_plus", "label": "90+ d", "align": "RIGHT", "width": 1.2},
        {"key": "total_outstanding", "label": "Total", "align": "RIGHT", "width": 1.5},
    ]
    from datetime import date as _d
    the_day = (as_of or _d.today()).isoformat()
    buf = pdf_service.generate_pharmacy_report_pdf(
        title="SUPPLIER OUTSTANDING (AGING)",
        period={"from": "—", "to": the_day},
        columns=cols, rows=[r.model_dump() for r in rows],
        hospital_info=hi, **pdf_gen_kwargs(db, current_user.hospital_id, 'pharmacy_report'),
        meta={"Note": "Interim — payments tracking ships in P4.2"},
    )
    return _pdf_response(buf, "supplier_aging.pdf")


@router.get("/reports/movement/pdf")
def movement_report_pdf(
    days: int = Query(90, ge=1, le=365),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_reports")),
):
    rows = movement_report(days=days, store_id=store_id, db=db, current_user=current_user)
    hi = _hospital_info_for_pdf(db, current_user.hospital_id)
    cols = [
        {"key": "medicine_name", "label": "Medicine", "width": 3},
        {"key": "abc_class", "label": "ABC", "align": "CENTER", "width": 0.7},
        {"key": "units_sold", "label": "Units", "align": "RIGHT", "width": 1},
        {"key": "revenue", "label": "Revenue", "align": "RIGHT", "width": 1.4},
        {"key": "stock_on_hand", "label": "Stock", "align": "RIGHT", "width": 1},
        {"key": "days_of_cover", "label": "Days Cover", "align": "RIGHT", "width": 1.2,
         "formatter": lambda v: f"{v:.1f}" if v is not None else "∞"},
    ]
    buf = pdf_service.generate_pharmacy_report_pdf(
        title=f"MOVEMENT — Last {days} days", period=None,
        columns=cols, rows=[r.model_dump() for r in rows],
        hospital_info=hi, **pdf_gen_kwargs(db, current_user.hospital_id, 'pharmacy_report'),
        meta=_report_pdf_meta(db, current_user, store_id),
    )
    return _pdf_response(buf, "pharmacy_movement.pdf")
