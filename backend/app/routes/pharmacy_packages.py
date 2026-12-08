"""Pharmacy medicine packages (kits).

Mounted under /api/pharmacy. A package is a named list of catalog medicines
with quantities, priced like a lab package. The sales counter searches by
package name and expands the kit into normal POS lines.
"""
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from config.database import get_db
from app.models.pharmacy import Medicine, PharmacyMedicinePackage, PharmacyMedicinePackageItem
from app.models.user import User
from app.routes.pharmacy import (
    MedicineLookupOut,
    _audit,
    _lookup_row_stock,
    _medicine_out,
)
from app.services.pharmacy_store_service import get_master_store_id, resolve_store_id
from app.utils.auth import Modules
from app.utils.dependencies import require_feature_permission
from app.utils.pharmacy_pricing import (
    line_gross_before_discount,
    pricing_source,
    round_money,
    strip_sale_rate,
    tab_sale_rate,
)

router = APIRouter()

_VIEW = require_feature_permission(Modules.PHARMACY, "view_catalog")
_MANAGE = require_feature_permission(Modules.PHARMACY, "manage_medicines")


class PackageItemIn(BaseModel):
    medicine_id: int
    quantity: float = Field(..., gt=0)


class PackageCreate(BaseModel):
    package_code: str = Field(..., min_length=1, max_length=20)
    name: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = None
    package_price: float = Field(..., ge=0)
    items: List[PackageItemIn] = Field(..., min_length=1)


class PackageUpdate(BaseModel):
    package_code: Optional[str] = Field(None, max_length=20)
    name: Optional[str] = Field(None, max_length=200)
    description: Optional[str] = None
    package_price: Optional[float] = Field(None, ge=0)
    is_active: Optional[bool] = None
    items: Optional[List[PackageItemIn]] = None


class PackageItemOut(BaseModel):
    id: int
    medicine_id: int
    quantity: float
    medicine_name: str
    medicine_code: str
    rate_a: float = 0
    rate_b: float = 0
    mrp: float = 0
    unit_price: float = 0
    line_amount: float = 0
    is_active: bool = True
    decimal_supported: bool = False
    strip_conversion_factor: int = 1


class PackageOut(BaseModel):
    id: int
    package_code: str
    name: str
    description: Optional[str] = None
    package_price: float
    actual_price: float
    discount_percentage: float = 0
    is_active: bool
    items: List[PackageItemOut] = []


class PackageLookupItemOut(BaseModel):
    quantity: float
    medicine: MedicineLookupOut


class PackageLookupOut(BaseModel):
    kind: str = "package"
    id: int
    package_code: str
    name: str
    description: Optional[str] = None
    package_price: float
    actual_price: float
    discount_percentage: float = 0
    item_count: int
    items: List[PackageLookupItemOut] = []


def _catalog_line_amount(med: Medicine, qty: float) -> float:
    """Rate A amount for a base-unit quantity, rolling full strips like the POS."""
    src = pricing_source(med, None)
    strip_r = strip_sale_rate(src, tier="A")
    tab_r = tab_sale_rate(src, tier="A", strip_rate=strip_r)
    return line_gross_before_discount(
        qty_tabs=qty,
        qty_strips=0,
        tab_rate=tab_r,
        strip_rate=strip_r,
        source=src,
    )


def _discount_pct(actual: float, package_price: float) -> float:
    if actual <= 0 or package_price >= actual:
        return 0.0
    return round_money((1 - package_price / actual) * 100)


def _clean_code(code: str) -> str:
    cleaned = (code or "").strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Package code is required")
    return cleaned


def _code_taken(db: Session, hospital_id: int, code: str, exclude_id: Optional[int] = None) -> bool:
    q = db.query(PharmacyMedicinePackage.id).filter(
        PharmacyMedicinePackage.hospital_id == hospital_id,
        func.lower(PharmacyMedicinePackage.package_code) == code.lower(),
    )
    if exclude_id is not None:
        q = q.filter(PharmacyMedicinePackage.id != exclude_id)
    return q.first() is not None


def _resolve_items(db: Session, items: List[PackageItemIn], hospital_id: int):
    seen = set()
    resolved = []
    for row in items:
        if row.medicine_id in seen:
            raise HTTPException(status_code=400, detail="Each medicine can appear only once in a package")
        seen.add(row.medicine_id)
        med = db.query(Medicine).filter(
            Medicine.id == row.medicine_id,
            Medicine.hospital_id == hospital_id,
            Medicine.is_active == True,  # noqa: E712
            Medicine.is_hidden == False,  # noqa: E712
        ).first()
        if not med:
            raise HTTPException(
                status_code=400,
                detail=f"Medicine {row.medicine_id} is not in the active catalog",
            )
        qty = round(float(row.quantity), 3)
        if qty <= 0:
            raise HTTPException(status_code=400, detail=f"Quantity for {med.name} must be greater than zero")
        if not med.decimal_supported and abs(qty - round(qty)) > 1e-6:
            raise HTTPException(
                status_code=400,
                detail=f"{med.name} does not allow a decimal quantity",
            )
        resolved.append((med, qty))
    if not resolved:
        raise HTTPException(status_code=400, detail="Add at least one medicine")
    return resolved


def _replace_items(db: Session, pkg: PharmacyMedicinePackage, items: List[PackageItemIn], hospital_id: int) -> None:
    resolved = _resolve_items(db, items, hospital_id)
    db.query(PharmacyMedicinePackageItem).filter(
        PharmacyMedicinePackageItem.package_id == pkg.id,
    ).delete(synchronize_session=False)
    db.flush()
    actual = 0.0
    for med, qty in resolved:
        actual += _catalog_line_amount(med, qty)
        db.add(PharmacyMedicinePackageItem(
            package_id=pkg.id,
            medicine_id=med.id,
            quantity=qty,
        ))
    pkg.actual_price = round_money(actual)
    db.flush()
    db.expire(pkg, ["items"])


def _item_out(row: PharmacyMedicinePackageItem) -> dict:
    med = row.medicine
    qty = float(row.quantity or 0)
    return {
        "id": row.id,
        "medicine_id": row.medicine_id,
        "quantity": qty,
        "medicine_name": med.name if med else "",
        "medicine_code": med.medicine_code if med else "",
        "rate_a": float(med.rate_a or 0) if med else 0,
        "rate_b": float(med.rate_b or 0) if med else 0,
        "mrp": float(med.mrp or 0) if med else 0,
        "unit_price": float(med.unit_price or 0) if med else 0,
        "line_amount": _catalog_line_amount(med, qty) if med else 0.0,
        "is_active": bool(med and med.is_active and not med.is_hidden),
        "decimal_supported": bool(med.decimal_supported) if med else False,
        "strip_conversion_factor": int(med.strip_conversion_factor or 1) if med else 1,
    }


def _package_out(pkg: PharmacyMedicinePackage) -> dict:
    items = sorted(pkg.items or [], key=lambda r: r.id or 0)
    item_rows = [_item_out(row) for row in items]
    actual = round_money(sum(r["line_amount"] for r in item_rows))
    price = round_money(pkg.package_price or 0)
    return {
        "id": pkg.id,
        "package_code": pkg.package_code,
        "name": pkg.name,
        "description": pkg.description,
        "package_price": price,
        "actual_price": actual,
        "discount_percentage": _discount_pct(actual, price),
        "is_active": bool(pkg.is_active),
        "items": item_rows,
    }


def _get_package(db: Session, pkg_id: int, hospital_id: int) -> PharmacyMedicinePackage:
    pkg = db.query(PharmacyMedicinePackage).filter(
        PharmacyMedicinePackage.id == pkg_id,
        PharmacyMedicinePackage.hospital_id == hospital_id,
    ).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    return pkg


@router.get("/packages/lookup", response_model=List[PackageLookupOut])
def lookup_packages(
    q: str = Query(..., min_length=1),
    store_id: Optional[int] = None,
    limit: int = Query(8, ge=1, le=20),
    db: Session = Depends(get_db),
    current_user: User = Depends(_VIEW),
):
    """POS search by package name or code. Each hit includes line quantities."""
    term = q.strip()
    if len(term) < 2:
        return []
    like = f"%{term.lower()}%"
    packages = db.query(PharmacyMedicinePackage).filter(
        PharmacyMedicinePackage.hospital_id == current_user.hospital_id,
        PharmacyMedicinePackage.is_active == True,  # noqa: E712
        or_(
            PharmacyMedicinePackage.name.ilike(like),
            PharmacyMedicinePackage.package_code.ilike(like),
        ),
    ).order_by(PharmacyMedicinePackage.name).limit(limit).all()

    lookup_store_id = resolve_store_id(db, current_user, store_id) if store_id is not None else None
    master_id = get_master_store_id(db, current_user.hospital_id)
    hospital_id = current_user.hospital_id

    out = []
    for pkg in packages:
        body = _package_out(pkg)
        lookup_items = []
        for row in sorted(pkg.items or [], key=lambda r: r.id or 0):
            med = row.medicine
            if not med or not med.is_active or med.is_hidden:
                continue
            base = _medicine_out(med)
            med_row = MedicineLookupOut(**base.model_dump())
            _lookup_row_stock(db, med_row, med.id, hospital_id, lookup_store_id, master_id)
            lookup_items.append({
                "quantity": float(row.quantity or 0),
                "medicine": med_row,
            })
        active_actual = round_money(sum(
            _catalog_line_amount(row.medicine, float(row.quantity or 0))
            for row in (pkg.items or [])
            if row.medicine and row.medicine.is_active and not row.medicine.is_hidden
        ))
        price = body["package_price"]
        out.append({
            "kind": "package",
            "id": pkg.id,
            "package_code": pkg.package_code,
            "name": pkg.name,
            "description": pkg.description,
            "package_price": price,
            "actual_price": active_actual,
            "discount_percentage": _discount_pct(active_actual, price),
            "item_count": len(lookup_items),
            "items": lookup_items,
        })
    return out


@router.get("/packages", response_model=List[PackageOut])
def list_packages(
    search: Optional[str] = None,
    active_only: bool = True,
    db: Session = Depends(get_db),
    current_user: User = Depends(_VIEW),
):
    q = db.query(PharmacyMedicinePackage).filter(
        PharmacyMedicinePackage.hospital_id == current_user.hospital_id,
    )
    if active_only:
        q = q.filter(PharmacyMedicinePackage.is_active == True)  # noqa: E712
    if search and search.strip():
        like = f"%{search.strip().lower()}%"
        q = q.filter(or_(
            PharmacyMedicinePackage.name.ilike(like),
            PharmacyMedicinePackage.package_code.ilike(like),
        ))
    rows = q.order_by(PharmacyMedicinePackage.name).all()
    return [_package_out(pkg) for pkg in rows]


@router.get("/packages/{pkg_id}", response_model=PackageOut)
def get_package(
    pkg_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_VIEW),
):
    return _package_out(_get_package(db, pkg_id, current_user.hospital_id))


@router.post("/packages", response_model=PackageOut, status_code=201)
def create_package(
    data: PackageCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(_MANAGE),
):
    code = _clean_code(data.package_code)
    name = data.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Package name is required")
    if _code_taken(db, current_user.hospital_id, code):
        raise HTTPException(status_code=400, detail=f"Package code {code} is already used")
    # Validate medicines before inserting the package row.
    _resolve_items(db, data.items, current_user.hospital_id)
    pkg = PharmacyMedicinePackage(
        package_code=code,
        name=name,
        description=(data.description or "").strip() or None,
        package_price=round_money(data.package_price),
        actual_price=0,
        is_active=True,
        hospital_id=current_user.hospital_id,
    )
    db.add(pkg)
    db.flush()
    _replace_items(db, pkg, data.items, current_user.hospital_id)
    db.commit()
    db.refresh(pkg)
    body = _package_out(pkg)
    _audit(
        db, current_user, "create_pharmacy_package", "pharmacy_package", pkg.id,
        f"Created package {pkg.name} ({pkg.package_code})",
    )
    return body


@router.put("/packages/{pkg_id}", response_model=PackageOut)
def update_package(
    pkg_id: int,
    data: PackageUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(_MANAGE),
):
    pkg = _get_package(db, pkg_id, current_user.hospital_id)
    if data.package_code is not None:
        code = _clean_code(data.package_code)
        if _code_taken(db, current_user.hospital_id, code, exclude_id=pkg.id):
            raise HTTPException(status_code=400, detail=f"Package code {code} is already used")
        pkg.package_code = code
    if data.name is not None:
        name = data.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Package name is required")
        pkg.name = name
    if data.description is not None:
        pkg.description = data.description.strip() or None
    if data.package_price is not None:
        pkg.package_price = round_money(data.package_price)
    if data.is_active is not None:
        pkg.is_active = data.is_active
    if data.items is not None:
        if len(data.items) < 1:
            raise HTTPException(status_code=400, detail="Add at least one medicine")
        _replace_items(db, pkg, data.items, current_user.hospital_id)
    db.commit()
    db.refresh(pkg)
    body = _package_out(pkg)
    _audit(
        db, current_user, "update_pharmacy_package", "pharmacy_package", pkg.id,
        f"Updated package {pkg.name} ({pkg.package_code})",
    )
    return body


@router.delete("/packages/{pkg_id}")
def delete_package(
    pkg_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_MANAGE),
):
    pkg = _get_package(db, pkg_id, current_user.hospital_id)
    pkg.is_active = False
    db.commit()
    _audit(
        db, current_user, "deactivate_pharmacy_package", "pharmacy_package", pkg.id,
        f"Deactivated package {pkg.name} ({pkg.package_code})",
    )
    return {"message": "Package deactivated"}
