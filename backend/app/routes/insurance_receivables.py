"""Billing page for insurer and TPA payments still to come.

Mounted under ``/api/hospital`` next to the other billing routes.
"""
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from config.database import get_db
from app.models.user import User
from app.services.audit_service import log_action
from app.services.insurance_receivables import ReceivableError, build_list, record_receipt, sync_missing, void_receipt
from app.utils.dependencies import get_current_user

router = APIRouter()

BASE = "/billing/insurance-receivables"


def _auth(current_user: User) -> None:
    if not any(r in current_user.role_names for r in ("super_admin", "hospital_admin", "billing_admin")):
        raise HTTPException(status_code=403, detail="Not authorized to manage insurance receivables")
    if not current_user.hospital_id:
        raise HTTPException(status_code=400, detail="This account is not linked to a hospital")


def _parse_day(value: Optional[str], label: str) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{label} must be YYYY-MM-DD")


class ReceiptCreate(BaseModel):
    amount: float = Field(..., gt=0)
    payment_method: str = Field(default="neft", max_length=30)
    payment_date: Optional[str] = None
    reference: Optional[str] = Field(default=None, max_length=100)
    notes: Optional[str] = Field(default=None, max_length=500)


class ReceiptVoid(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)


def _guard(exc: ReceivableError):
    raise HTTPException(status_code=exc.status, detail=exc.message)


@router.get(BASE)
def list_insurance_receivables(
    status: str = Query("open"),
    q: str = Query(""),
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Open insurer balances, plus any already marked received when asked.

    Final admission bills that were closed with an approval before this
    page existed are added here the first time the list is opened.
    """
    _auth(current_user)
    d_from = _parse_day(date_from, "date_from")
    d_to = _parse_day(date_to, "date_to")
    if d_from and d_to and d_from > d_to:
        raise HTTPException(status_code=400, detail="date_from must be on or before date_to")
    allowed = {"open", "pending", "partial", "received", "all"}
    if status not in allowed:
        raise HTTPException(status_code=400, detail="Unknown status filter")
    sync_missing(db, current_user.hospital_id)
    db.commit()
    return build_list(
        db, current_user.hospital_id,
        status=status, q=q, d_from=d_from, d_to=d_to,
    )


@router.post(BASE + "/{receivable_id}/receipts", status_code=201)
def post_insurance_receipt(
    receivable_id: int,
    data: ReceiptCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Record money the insurer or TPA has paid. Partial receipts are allowed."""
    _auth(current_user)
    try:
        rec = record_receipt(
            db, current_user.hospital_id, receivable_id,
            amount=data.amount,
            payment_method=data.payment_method,
            payment_date=data.payment_date,
            reference=data.reference,
            notes=data.notes,
            user_id=current_user.id,
        )
    except ReceivableError as exc:
        _guard(exc)
    db.commit()
    log_action(
        db, current_user, "record_insurance_receipt", "billing",
        "InsuranceReceivable", rec.id,
        f"Insurer payment Rs.{float(data.amount):,.2f} on {rec.payer_name}",
        details={"amount": float(data.amount), "method": data.payment_method, "reference": data.reference},
    )
    payload = build_list(db, current_user.hospital_id, status="all")
    row = next((r for r in payload["rows"] if r["id"] == rec.id), None)
    return row or {"id": rec.id, "status": rec.status}


@router.post(BASE + "/{receivable_id}/receipts/{receipt_id}/void")
def void_insurance_receipt(
    receivable_id: int,
    receipt_id: int,
    data: ReceiptVoid,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _auth(current_user)
    try:
        rec = void_receipt(
            db, current_user.hospital_id, receivable_id, receipt_id,
            reason=data.reason, user_id=current_user.id,
        )
    except ReceivableError as exc:
        _guard(exc)
    db.commit()
    log_action(
        db, current_user, "void_insurance_receipt", "billing",
        "InsuranceReceipt", receipt_id,
        f"Voided insurer receipt: {data.reason}",
    )
    payload = build_list(db, current_user.hospital_id, status="all")
    row = next((r for r in payload["rows"] if r["id"] == rec.id), None)
    return row or {"id": rec.id, "status": rec.status}
