"""Pharmacy sale-rate adjustment.

Mounted under /api/pharmacy via pharmacy.router.include_router.

Two flows share the same role gate (pharmacy_admin / hospital_admin /
super_admin):

1. Permanent batch rate edit — ``PATCH /batches/{batch_id}/rates`` updates a
   batch's MRP / Rate A / Rate B. Future sales pick the new rate up through
   ``pricing_source``; existing sales keep the rate stored on their lines.
2. Per-sale override at the POS — handled inside ``_process_sale_lines`` in
   ``pharmacy.py``; it imports ``can_adjust_sale_rate`` from here.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from config.database import get_db
from app.models.pharmacy import Medicine, PharmacyInventory
from app.models.user import User
from app.services.audit_service import log_action
from app.services.pharmacy_store_service import user_can_access_store
from app.utils.auth import Modules
from app.utils.dependencies import require_feature_permission, require_feature_permission_any
from app.utils.pharmacy_pricing import pricing_source, round_money, strip_sale_rate

router = APIRouter()

RATE_ADJUST_ROLES = frozenset({"pharmacy_admin", "hospital_admin", "super_admin"})
RATE_ADJUST_DENIED = (
    "Only a pharmacy admin, hospital admin or super admin can change medicine sale rates"
)


def can_adjust_sale_rate(user: Optional[User]) -> bool:
    """True when the user holds a role allowed to change sale rates."""
    if user is None:
        return False
    try:
        names = set(user.role_names or [])
    except Exception:
        return False
    return bool(names & RATE_ADJUST_ROLES)


class BatchRatesIn(BaseModel):
    mrp: Optional[float] = Field(None, ge=0)
    rate_a: Optional[float] = Field(None, ge=0)
    rate_b: Optional[float] = Field(None, ge=0)
    reason: str = Field(..., min_length=3, max_length=500)

    @field_validator("mrp", "rate_a", "rate_b", mode="before")
    @classmethod
    def _blank_to_none(cls, v):
        if v == "":
            return None
        return v

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, v: str) -> str:
        v = (v or "").strip()
        if len(v) < 3:
            raise ValueError("Reason must be at least 3 characters")
        return v


def _batch_rates_dict(inv: PharmacyInventory, med: Optional[Medicine]) -> dict:
    src = pricing_source(med, inv) if med is not None else None
    return {
        "id": inv.id,
        "medicine_id": inv.medicine_id,
        "medicine_name": med.name if med else None,
        "batch_number": inv.batch_number,
        "mrp": float(inv.mrp or 0),
        "rate_a": float(inv.rate_a or 0),
        "rate_b": float(getattr(inv, "rate_b", 0) or 0),
        "selling_price": float(inv.selling_price or 0),
        "strip_conversion_factor": max(1, int(inv.strip_conversion_factor or 0) or 1),
        # What the counter will charge per strip for Rate A / B after the edit
        # (batch values fall back to the medicine master when 0).
        "effective_strip_rate_a": strip_sale_rate(src, tier="A") if src else 0.0,
        "effective_strip_rate_b": strip_sale_rate(src, tier="B") if src else 0.0,
    }


@router.patch("/batches/{batch_id}/rates")
def update_batch_rates(
    batch_id: int,
    data: BatchRatesIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, "view_inventory")),
):
    """Permanently change a batch's MRP / Rate A / Rate B (per strip).

    A value of 0 for Rate A / Rate B means "use the medicine master rate".
    Returns the updated rates plus non-blocking ``warnings`` (e.g. rate > MRP).
    """
    if not can_adjust_sale_rate(current_user):
        raise HTTPException(status_code=403, detail=RATE_ADJUST_DENIED)

    inv = db.query(PharmacyInventory).filter(
        PharmacyInventory.id == batch_id,
        PharmacyInventory.hospital_id == current_user.hospital_id,
    ).first()
    if not inv:
        raise HTTPException(status_code=404, detail="Batch not found")
    if inv.store_id and not user_can_access_store(db, current_user, inv.store_id):
        raise HTTPException(status_code=403, detail="You do not have access to this pharmacy store")

    changes = {
        k: round_money(v)
        for k, v in data.model_dump(exclude={"reason"}).items()
        if v is not None
    }
    if not changes:
        raise HTTPException(status_code=400, detail="Enter at least one of MRP, Rate A or Rate B")

    med = db.query(Medicine).filter(Medicine.id == inv.medicine_id).first()
    before = {
        "mrp": float(inv.mrp or 0),
        "rate_a": float(inv.rate_a or 0),
        "rate_b": float(getattr(inv, "rate_b", 0) or 0),
        "selling_price": float(inv.selling_price or 0),
    }
    diff = {}
    for field, new_val in changes.items():
        if abs(before[field] - new_val) > 0.0049:
            diff[field] = {"from": before[field], "to": new_val}
            setattr(inv, field, new_val)

    # Keep the legacy selling_price in step with the purchase-confirm rule
    # (rate_a, else mrp) so older reports read the same price.
    if diff:
        new_sell = round_money(float(inv.rate_a or 0) or float(inv.mrp or 0) or before["selling_price"])
        if abs(new_sell - before["selling_price"]) > 0.0049:
            inv.selling_price = new_sell
            diff["selling_price"] = {"from": before["selling_price"], "to": new_sell}

    warnings = []
    src = pricing_source(med, inv) if med is not None else None
    eff_mrp = float(src.mrp or 0) if src else float(inv.mrp or 0)
    if eff_mrp > 0:
        for tier, label in (("rate_a", "Rate A"), ("rate_b", "Rate B")):
            val = float(getattr(inv, tier, 0) or 0)
            if val > eff_mrp + 0.0049:
                warnings.append(f"{label} ₹{val:.2f} is above MRP ₹{eff_mrp:.2f}")

    if diff:
        db.commit()
        db.refresh(inv)
        log_action(
            db=db, user=current_user, action="update_batch_rates",
            category="pharmacy", resource_type="pharmacy_batch", resource_id=inv.id,
            description=(
                f"Batch {inv.batch_number} ({med.name if med else inv.medicine_id}) "
                f"rates changed: {data.reason}"
            ),
            details={
                "batch_id": inv.id,
                "batch_number": inv.batch_number,
                "medicine_id": inv.medicine_id,
                "medicine_name": med.name if med else None,
                "before": before,
                "after": {
                    "mrp": float(inv.mrp or 0),
                    "rate_a": float(inv.rate_a or 0),
                    "rate_b": float(getattr(inv, "rate_b", 0) or 0),
                    "selling_price": float(inv.selling_price or 0),
                },
                "changes": diff,
                "reason": data.reason,
                "warnings": warnings,
            },
        )

    out = _batch_rates_dict(inv, med)
    out["changed"] = bool(diff)
    out["changes"] = diff
    out["warnings"] = warnings
    return out


# ---------------------------------------------------------------------------
# On-the-spot admin approval for a non-admin seller's POS rate override
# ---------------------------------------------------------------------------

APPROVE_BAD_CREDENTIALS = "Invalid admin username or password"
APPROVE_NOT_ADMIN = "This user cannot approve rate changes"

_DUMMY_HASH: Optional[str] = None


def _dummy_hash() -> str:
    """A bcrypt hash to verify against when the username is unknown, so a
    missing user takes as long as a wrong password."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        from app.utils.auth import get_password_hash
        _DUMMY_HASH = get_password_hash("rate-override-dummy-password")
    return _DUMMY_HASH


class RateOverrideApproveIn(BaseModel):
    approver_username: str = Field(..., min_length=1, max_length=50)
    approver_password: str = Field(..., min_length=1, max_length=200)
    medicine_id: int
    batch_id: Optional[int] = None
    strip_rate: float = Field(..., gt=0)
    rate_tier: str = Field("A", pattern="^[AB]$")
    reason: str = Field(..., min_length=3, max_length=300)
    store_id: Optional[int] = None

    @field_validator("strip_rate", mode="before")
    @classmethod
    def _round_rate(cls, v):
        return round_money(v) if v not in (None, "") else v

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, v: str) -> str:
        v = (v or "").strip()
        if len(v) < 3:
            raise ValueError("Reason must be at least 3 characters")
        return v


def _user_display(u: User) -> str:
    name = f"{u.first_name or ''} {u.last_name or ''}".strip()
    return name or u.username


@router.post("/rate-override/approve")
def approve_rate_override(
    data: RateOverrideApproveIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_feature_permission_any(Modules.PHARMACY, "create_sale", "edit_sale")
    ),
):
    """Verify an admin's credentials and issue a single-use approval token
    for one POS line's strip-rate override (see services/rate_override_approval)."""
    from app.services import rate_override_approval as appr
    from app.utils.auth import verify_password

    username = data.approver_username.strip()

    med = db.query(Medicine).filter(
        Medicine.id == data.medicine_id,
        Medicine.hospital_id == current_user.hospital_id,
    ).first()
    if not med:
        raise HTTPException(status_code=404, detail="Medicine not found")
    batch = None
    if data.batch_id:
        batch = db.query(PharmacyInventory).filter(
            PharmacyInventory.id == data.batch_id,
            PharmacyInventory.hospital_id == current_user.hospital_id,
            PharmacyInventory.medicine_id == med.id,
        ).first()
        if not batch:
            raise HTTPException(status_code=404, detail="Batch not found for this medicine")
    store_id = data.store_id or (batch.store_id if batch is not None else None)
    if store_id and not user_can_access_store(db, current_user, store_id):
        raise HTTPException(status_code=403, detail="You do not have access to this pharmacy store")
    catalog_strip = strip_sale_rate(pricing_source(med, batch), tier=data.rate_tier)

    audit_details = {
        "requester_id": current_user.id,
        "requester_username": current_user.username,
        "approver_username": username,
        "medicine_id": med.id,
        "medicine_name": med.name,
        "batch_id": batch.id if batch is not None else None,
        "batch_number": batch.batch_number if batch is not None else None,
        "catalog_strip_rate": catalog_strip,
        "requested_strip_rate": data.strip_rate,
        "reason": data.reason,
    }

    def _log(outcome: str, *, approver: Optional[User] = None) -> None:
        details = dict(audit_details, outcome=outcome)
        if approver is not None:
            details["approver_id"] = approver.id
        log_action(
            db=db, user=current_user, action="sale_rate_override_approval",
            category="pharmacy", resource_type="medicine", resource_id=med.id,
            description=(
                f"Rate override approval {outcome}: {med.name} "
                f"₹{catalog_strip:.2f}→₹{data.strip_rate:.2f} "
                f"(requested by {current_user.username}, approver {username})"
            ),
            details=details,
        )

    left = appr.locked_seconds_left(current_user.id, username)
    if left:
        _log("rate_limited")
        mins = max(1, (left + 59) // 60)
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed approval attempts. Try again in {mins} minute(s).",
        )

    approver = db.query(User).filter(User.username == username).first()
    pw_ok = verify_password(
        data.approver_password,
        approver.password_hash if approver is not None and approver.password_hash else _dummy_hash(),
    )
    if (
        approver is None
        or not pw_ok
        or not approver.is_active
        or approver.hospital_id != current_user.hospital_id
    ):
        appr.record_failure(current_user.id, username)
        _log("invalid_credentials")
        raise HTTPException(status_code=401, detail=APPROVE_BAD_CREDENTIALS)

    if approver.id == current_user.id and not can_adjust_sale_rate(current_user):
        _log("self_approval", approver=approver)
        raise HTTPException(status_code=403, detail="You cannot approve your own rate change")

    if not can_adjust_sale_rate(approver):
        appr.record_failure(current_user.id, username)
        _log("approver_not_admin", approver=approver)
        raise HTTPException(status_code=403, detail=APPROVE_NOT_ADMIN)

    appr.record_success(current_user.id, username)
    token, expires_at = appr.issue_token(
        approver_id=approver.id,
        requester_id=current_user.id,
        hospital_id=current_user.hospital_id,
        medicine_id=med.id,
        batch_id=batch.id if batch is not None else None,
        strip_rate=data.strip_rate,
        reason=data.reason,
    )
    _log("approved", approver=approver)
    return {
        "approval_token": token,
        "approver_id": approver.id,
        "approver_name": _user_display(approver),
        "expires_at": expires_at.isoformat(),
        "strip_rate": data.strip_rate,
        "catalog_strip_rate": catalog_strip,
    }
