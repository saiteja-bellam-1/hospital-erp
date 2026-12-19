"""Super Admin / Hospital Admin edit + hard-delete overrides — inpatient money
records (deposits, refunds, bills, bill payments, ancillary charges, scheme
approvals, bill splits, pre-auth + expansions, applied surgery packages).

Mounted at /api/admin-override/inpatient (same prefix as admin_override_inpatient,
which owns the clinical/admission paths). See app/utils/admin_override.py for
the contract: admin-only, mandatory reason, locks bypassed, hard delete,
recalculate everything derived in the same transaction, audit after commit.

What gets recalculated
----------------------
* Bill totals (subtotal / discount / tax / total) — from the bill's own
  BillItem rows using inpatient's ``_compute_draft_final_bill_total`` (the
  same math the finalize path uses).
* Final-bill payer share lock + the insurer receivable — via inpatient's
  ``_qualified_payer_share`` and ``insurance_receivables``.
* Bill.status for every bill on the admission — ``reconcile_admission_bill_statuses``
  (which folds in deposits, payments, received splits, payer share).
* Admission.scheme_approval_* — ``_refresh_admission_approval_totals``.
* DischargeRecord.total_charges snapshot — ``_compute_admission_charges``.
* Day-wise collections are read live from AdmissionDeposit / Payment /
  InsuranceReceipt rows (services/collection_by_method.py) — editing or
  deleting those rows is what moves the report; nothing is cached.
"""
from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from config.database import get_db
from app.models.billing import Bill, BillItem, InsuranceReceipt, InsuranceReceivable, Payment
from app.models.canteen import CanteenOrder
from app.models.inpatient import (
    Admission,
    AdmissionAncillaryCharge,
    AdmissionDeposit,
    AdmissionPackage,
    AdmissionSchemeApproval,
    BillSplit,
    DischargeRecord,
    FoodOrder,
    InsurancePreAuth,
    InsurancePreAuthExpansion,
    OTSchedule,
    PatientVisit,
    SurgeryPackage,
    TPACompany,
)
from app.models.lab import PatientLabOrder
from app.models.patient import Patient
from app.models.pharmacy import PharmacySale, Prescription
from app.models.user import User
from app.utils.admin_override import (
    OverrideEdit,
    OverrideReason,
    apply_changes,
    audit_override,
    changes,
    require_admin_override,
    snapshot,
)
from app.utils.time import system_now
from app.services import admission_bill_lines as bl

router = APIRouter()

EPS = 0.01
_PAY_METHOD_PATTERN = "^(cash|card|upi|cheque|online|bank_transfer)$"


# ---------------------------------------------------------------------------
# Lazy access to inpatient.py helpers (single source of truth for bill math).
# Imported lazily so this module never creates an import cycle at startup.
# ---------------------------------------------------------------------------
def _ip():
    from app.routes import inpatient as ip
    return ip


def _naive(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is not None and dt.tzinfo is not None:
        return dt.astimezone().replace(tzinfo=None)
    return dt


# ---------------------------------------------------------------------------
# Scoping — everything is reached through its patient's hospital, the same
# rule inpatient's _scoped_admission_query applies.
# ---------------------------------------------------------------------------
def _patient_in_scope(db: Session, user: User, patient_id: Optional[int]) -> bool:
    hid = getattr(user, "hospital_id", None)
    if hid is None:
        return True
    if patient_id is None:
        return False
    return db.query(Patient.id).filter(Patient.id == patient_id, Patient.hospital_id == hid).first() is not None


def _admission_or_404(db: Session, user: User, admission_id: Optional[int]) -> Admission:
    adm = None
    if admission_id is not None:
        adm = _ip()._scoped_admission_query(db, user).filter(Admission.id == admission_id).first()
    if adm is None:
        raise HTTPException(status_code=404, detail="Admission not found")
    return adm


def _admission_bill_or_404(db: Session, user: User, bill_id: int) -> Bill:
    bill = db.query(Bill).filter(Bill.id == bill_id, Bill.bill_type == "admission").first()
    if not bill or not _patient_in_scope(db, user, bill.patient_id):
        raise HTTPException(status_code=404, detail="Admission bill not found")
    return bill


def _any_bill_or_404(db: Session, user: User, bill_id: int) -> Bill:
    bill = db.query(Bill).filter(Bill.id == bill_id).first()
    if not bill or not _patient_in_scope(db, user, bill.patient_id):
        raise HTTPException(status_code=404, detail="Bill not found")
    return bill


# ---------------------------------------------------------------------------
# Recalculation helpers
# ---------------------------------------------------------------------------
def _bill_items(db: Session, bill_id: int) -> List[BillItem]:
    return db.query(BillItem).filter(BillItem.bill_id == bill_id).order_by(BillItem.id).all()


def _current_tax_pct(bill: Bill) -> float:
    base = float(bill.subtotal or 0) - float(bill.discount_amount or 0)
    tax = float(bill.tax_amount or 0)
    if base <= EPS or tax <= EPS:
        return 0.0
    return tax / base * 100.0


def _sync_receivable(db: Session, bill: Bill, admission: Optional[Admission]) -> None:
    """Keep the insurer receivable in line with the bill's locked payer share."""
    from app.services import insurance_receivables as ir

    rec = db.query(InsuranceReceivable).filter(InsuranceReceivable.bill_id == bill.id).first()
    share = round(float(bill.payer_share_amount or 0), 2)
    if (bill.bill_subtype or "") != "final" or (bill.status or "") == "cancelled":
        return
    if rec is None:
        if share > EPS:
            ir.open_for_final_bill(db, bill, admission)
        return
    if share <= EPS and ir._active_total(db, rec.id) <= EPS:
        db.query(InsuranceReceipt).filter(InsuranceReceipt.receivable_id == rec.id).delete(synchronize_session=False)
        db.delete(rec)
        db.flush()
        return
    rec.approved_amount = share
    if rec.status != "cancelled":
        ir._refresh(db, rec)


def _relock_payer_share(db: Session, bill: Bill, admission: Optional[Admission]) -> None:
    """Final bills lock the payer share at save time. After an admin change
    re-lock it from the live approval, capped at the (new) bill total."""
    if (bill.bill_subtype or "") != "final" or (bill.status or "") == "cancelled" or admission is None:
        return
    share, status_, ref = _ip()._qualified_payer_share(admission, float(bill.total_amount or 0))
    bill.payer_share_amount = share
    bill.payer_approval_status = status_
    bill.payer_approval_ref = ref
    _sync_receivable(db, bill, admission)


def _recalc_bill(
    db: Session,
    bill: Bill,
    *,
    discount_amount: Optional[float] = None,
    discount_percentage: Optional[float] = None,
    tax_percentage: Optional[float] = None,
) -> None:
    """Recompute subtotal → discount → tax → total from the bill's lines using
    the finalize path's math. Unspecified discount keeps the flat amount
    (clamped to the new subtotal); unspecified tax keeps the current rate."""
    ip = _ip()
    db.flush()
    items = _bill_items(db, bill.id)
    tax_pct = _current_tax_pct(bill) if tax_percentage is None else float(tax_percentage)
    if discount_percentage is not None:
        d_type, d_val = "percentage", float(discount_percentage)
    elif discount_amount is not None:
        d_type, d_val = "flat", float(discount_amount)
    else:
        d_type, d_val = "flat", float(bill.discount_amount or 0)
    subtotal = round(sum(float(i.total_price or 0) for i in items), 2)
    after_discount = ip._compute_draft_final_bill_total({}, d_val, d_type, 0, items_override=items)
    total = ip._compute_draft_final_bill_total({}, d_val, d_type, tax_pct, items_override=items)
    bill.subtotal = subtotal
    bill.discount_amount = round(subtotal - after_discount, 2)
    bill.tax_amount = round(total - after_discount, 2)
    bill.total_amount = total
    admission = None
    if bill.bill_type == "admission" and bill.reference_id:
        admission = db.query(Admission).filter(Admission.id == bill.reference_id).first()
    _relock_payer_share(db, bill, admission)
    db.flush()


def _refresh_discharge_total(db: Session, admission: Admission) -> None:
    dr = db.query(DischargeRecord).filter(DischargeRecord.admission_id == admission.id).first()
    if dr is None:
        return
    try:
        dr.total_charges = float(_ip()._compute_admission_charges(db, admission).get("subtotal") or 0)
    except Exception:
        pass


def _finish_admission(db: Session, admission_id: Optional[int]) -> None:
    """Bill statuses for the admission (deposits / payments / splits / share)."""
    if admission_id:
        _ip().reconcile_admission_bill_statuses(db, admission_id)


def _relock_admission_final_bills(db: Session, admission: Admission) -> None:
    bills = db.query(Bill).filter(
        Bill.bill_type == "admission",
        Bill.reference_id == admission.id,
        Bill.bill_subtype == "final",
        Bill.status != "cancelled",
    ).all()
    for b in bills:
        _relock_payer_share(db, b, admission)


def _balance(db: Session, admission_id: Optional[int]) -> Optional[dict]:
    if not admission_id:
        return None
    adm = db.query(Admission).filter(Admission.id == admission_id).first()
    if adm is None:
        return None
    try:
        return _ip()._admission_balance_summary(db, adm)
    except Exception:
        return None


def _bill_summary(bill: Bill, total_before: Optional[float] = None) -> dict:
    out = {
        "id": bill.id,
        "bill_number": bill.bill_number,
        "bill_subtype": bill.bill_subtype,
        "subtotal": float(bill.subtotal or 0),
        "discount_amount": float(bill.discount_amount or 0),
        "tax_amount": float(bill.tax_amount or 0),
        "total_amount": float(bill.total_amount or 0),
        "status": bill.status,
        "payer_share_amount": bill.payer_share_amount,
    }
    if total_before is not None:
        out["total_before"] = round(float(total_before), 2)
        out["total_after"] = round(float(bill.total_amount or 0), 2)
    return out


def _bill_snapshot(db: Session, bill: Bill) -> dict:
    snap = snapshot(bill)
    snap["items"] = [snapshot(i) for i in _bill_items(db, bill.id)]
    return snap


def _delete_payment_tree(db: Session, payment: Payment) -> List[dict]:
    """Hard-delete a Payment and every reversal pointing at it. Unlinks any
    split that referenced a deleted payment (split goes back to pending).
    Clears the parent's reversed_* flags when a reversal child is removed."""
    removed: List[dict] = []
    for child in db.query(Payment).filter(Payment.parent_payment_id == payment.id).all():
        removed.extend(_delete_payment_tree(db, child))
    for s in db.query(BillSplit).filter(BillSplit.payment_id == payment.id).all():
        s.payment_id = None
        s.payment_status = "pending"
        s.payment_date = None
    if payment.parent_payment_id:
        parent = db.query(Payment).filter(Payment.id == payment.parent_payment_id).first()
        if parent is not None:
            parent.reversed_at = None
            parent.reversed_by_id = None
            parent.reversal_reason = None
    removed.append(snapshot(payment))
    db.delete(payment)
    db.flush()
    return removed


def _release_bill_sources(db: Session, bill_id: int) -> dict:
    """Un-link every source row pointing at this bill so it is unbilled again
    (same set inpatient.cancel_admission_bill releases)."""
    released = {}

    def _rel(model, key, values):
        q = db.query(model).filter(getattr(model, "bill_id" if key != "inpatient" else "inpatient_bill_id") == bill_id)
        released[model.__tablename__] = q.count()
        q.update(values, synchronize_session=False)

    _rel(PatientVisit, "bill", {PatientVisit.billed: False, PatientVisit.bill_id: None})
    _rel(OTSchedule, "bill", {OTSchedule.billed: False, OTSchedule.bill_id: None})
    _rel(AdmissionAncillaryCharge, "bill", {AdmissionAncillaryCharge.billed: False, AdmissionAncillaryCharge.bill_id: None})
    _rel(Prescription, "inpatient", {Prescription.inpatient_bill_id: None})
    _rel(PharmacySale, "inpatient", {PharmacySale.inpatient_bill_id: None})
    _rel(PatientLabOrder, "inpatient", {PatientLabOrder.inpatient_bill_id: None})
    _rel(FoodOrder, "bill", {FoodOrder.billed: False, FoodOrder.bill_id: None})
    _rel(CanteenOrder, "bill", {CanteenOrder.billed: False, CanteenOrder.bill_id: None})
    return released


def _hard_delete_bill(db: Session, bill: Bill) -> dict:
    """Bill + items + payments (and reversals) + splits + insurer receivable /
    receipts + credit notes issued against it. Source rows are released."""
    info = {"bill_id": bill.id, "payments": [], "credit_notes": []}
    for cn in db.query(Bill).filter(Bill.parent_bill_id == bill.id).all():
        info["credit_notes"].append(_hard_delete_bill(db, cn))
    for p in db.query(Payment).filter(Payment.bill_id == bill.id, Payment.parent_payment_id.is_(None)).all():
        info["payments"].extend(_delete_payment_tree(db, p))
    for p in db.query(Payment).filter(Payment.bill_id == bill.id).all():  # orphans
        info["payments"].extend(_delete_payment_tree(db, p))
    info["splits"] = db.query(BillSplit).filter(BillSplit.bill_id == bill.id).delete(synchronize_session=False)
    for rec in db.query(InsuranceReceivable).filter(InsuranceReceivable.bill_id == bill.id).all():
        db.query(InsuranceReceipt).filter(InsuranceReceipt.receivable_id == rec.id).delete(synchronize_session=False)
        db.delete(rec)
    info["released"] = _release_bill_sources(db, bill.id)
    info["items"] = db.query(BillItem).filter(BillItem.bill_id == bill.id).delete(synchronize_session=False)
    db.flush()
    db.expire(bill)
    db.query(Bill).filter(Bill.id == info["bill_id"]).delete(synchronize_session=False)
    db.expunge(bill)
    db.flush()
    return info


# ===========================================================================
# Deposits + refunds  (AdmissionDeposit rows; refunds have deposit_type=refund)
# ===========================================================================
class DepositEdit(OverrideEdit):
    amount: Optional[float] = Field(default=None, gt=0)
    payment_method: Optional[str] = Field(default=None, pattern=_PAY_METHOD_PATTERN)
    deposit_type: Optional[str] = Field(default=None, pattern="^(initial|topup)$")
    reference_number: Optional[str] = Field(default=None, max_length=100)
    received_at: Optional[datetime] = None
    notes: Optional[str] = None


class RefundEdit(OverrideEdit):
    amount: Optional[float] = Field(default=None, gt=0)
    payment_method: Optional[str] = Field(default=None, pattern=_PAY_METHOD_PATTERN)
    reference_number: Optional[str] = Field(default=None, max_length=100)
    received_at: Optional[datetime] = None
    notes: Optional[str] = None


def _deposit_or_404(db: Session, user: User, deposit_id: int, *, refund: bool) -> AdmissionDeposit:
    d = db.query(AdmissionDeposit).filter(AdmissionDeposit.id == deposit_id).first()
    is_refund = d is not None and (d.deposit_type or "") == "refund"
    if d is None or is_refund != refund:
        raise HTTPException(status_code=404, detail="Refund not found" if refund else "Deposit not found")
    _admission_or_404(db, user, d.admission_id)
    return d


def _edit_deposit(db, user, deposit_id, body, *, refund: bool):
    d = _deposit_or_404(db, user, deposit_id, refund=refund)
    before = snapshot(d)
    data = changes(body)
    if "received_at" in data:
        if data["received_at"] is None:
            raise HTTPException(status_code=422, detail="received_at cannot be empty")
        data["received_at"] = _naive(data["received_at"])
    if "amount" in data and data["amount"] is None:
        raise HTTPException(status_code=422, detail="amount cannot be empty")
    for k in ("payment_method", "deposit_type"):
        if k in data and data[k] is None:
            data.pop(k)
    diff = apply_changes(d, data)
    db.flush()
    _finish_admission(db, d.admission_id)
    db.commit()
    db.refresh(d)
    label = "AdmissionRefund" if refund else "AdmissionDeposit"
    audit_override(db, user, action="admin_edit", resource_type=label, resource_id=d.id,
                   reason=body.reason, before=before, after=snapshot(d),
                   extra={"changes": diff, "admission_id": d.admission_id})
    return {"ok": True, "deposit": snapshot(d), "changes": diff, "balance": _balance(db, d.admission_id)}


def _delete_deposit(db, user, deposit_id, body, *, refund: bool):
    d = _deposit_or_404(db, user, deposit_id, refund=refund)
    before = snapshot(d)
    adm_id = d.admission_id
    db.delete(d)
    db.flush()
    _finish_admission(db, adm_id)
    db.commit()
    label = "AdmissionRefund" if refund else "AdmissionDeposit"
    audit_override(db, user, action="admin_delete", resource_type=label, resource_id=deposit_id,
                   reason=body.reason, before=before, extra={"admission_id": adm_id})
    return {"ok": True, "deleted_id": deposit_id, "admission_id": adm_id, "balance": _balance(db, adm_id)}


@router.put("/deposits/{deposit_id}")
def admin_edit_deposit(deposit_id: int, body: DepositEdit,
                       current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    """Edit amount / method / type / reference / received date — no 24h limit."""
    return _edit_deposit(db, current_user, deposit_id, body, refund=False)


@router.delete("/deposits/{deposit_id}")
def admin_delete_deposit(deposit_id: int, body: OverrideReason,
                         current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    return _delete_deposit(db, current_user, deposit_id, body, refund=False)


@router.put("/refunds/{refund_id}")
def admin_edit_refund(refund_id: int, body: RefundEdit,
                      current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    return _edit_deposit(db, current_user, refund_id, body, refund=True)


@router.delete("/refunds/{refund_id}")
def admin_delete_refund(refund_id: int, body: OverrideReason,
                        current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    return _delete_deposit(db, current_user, refund_id, body, refund=True)


# ===========================================================================
# Admission bills (interim / final, any status)
# ===========================================================================
class BillLineEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int
    item_name: Optional[str] = Field(default=None, min_length=1, max_length=300)
    quantity: Optional[float] = Field(default=None, gt=0)
    unit_price: Optional[float] = Field(default=None, ge=0)
    total_price: Optional[float] = Field(default=None, ge=0)


class BillEdit(OverrideEdit):
    discount_amount: Optional[float] = Field(default=None, ge=0)
    discount_percentage: Optional[float] = Field(default=None, ge=0, le=100)
    tax_percentage: Optional[float] = Field(default=None, ge=0, le=100)
    notes: Optional[str] = None
    bill_date: Optional[datetime] = None
    items: Optional[List[BillLineEdit]] = None
    remove_item_ids: Optional[List[int]] = None


@router.put("/bills/{bill_id}")
def admin_edit_bill(bill_id: int, body: BillEdit,
                    current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    """Edit discount / tax / notes / date / line amounts on any admission bill
    (finalised, paid or cancelled) and recompute totals, payer share, receivable
    and every bill status on the admission."""
    bill = _admission_bill_or_404(db, current_user, bill_id)
    if body.discount_amount is not None and body.discount_percentage is not None:
        raise HTTPException(status_code=422, detail="Send discount_amount or discount_percentage, not both")
    before = _bill_snapshot(db, bill)
    data = changes(body)

    lines = {i.id: i for i in _bill_items(db, bill.id)}
    for edit in body.items or []:
        line = lines.get(edit.id)
        if line is None:
            raise HTTPException(status_code=404, detail=f"Bill line #{edit.id} not found on this bill")
        upd = edit.model_dump(exclude_unset=True, exclude={"id"})
        if upd.get("item_name") is not None:
            line.item_name = upd["item_name"]
        if upd.get("quantity") is not None:
            line.quantity = upd["quantity"]
        if upd.get("unit_price") is not None:
            line.unit_price = upd["unit_price"]
        if upd.get("total_price") is not None:
            line.total_price = upd["total_price"]
        elif "quantity" in upd or "unit_price" in upd:
            line.total_price = round(float(line.quantity or 0) * float(line.unit_price or 0), 2)
    for rid in body.remove_item_ids or []:
        line = lines.get(rid)
        if line is None:
            raise HTTPException(status_code=404, detail=f"Bill line #{rid} not found on this bill")
        db.delete(line)
    if "notes" in data:
        bill.notes = data["notes"]
    if data.get("bill_date") is not None:
        bill.bill_date = _naive(data["bill_date"])

    _recalc_bill(
        db, bill,
        discount_amount=body.discount_amount,
        discount_percentage=body.discount_percentage,
        tax_percentage=body.tax_percentage,
    )
    _finish_admission(db, bill.reference_id)
    db.commit()
    db.refresh(bill)
    after = _bill_snapshot(db, bill)
    audit_override(db, current_user, action="admin_edit", resource_type="Bill", resource_id=bill.id,
                   reason=body.reason, before=before, after=after,
                   extra={"admission_id": bill.reference_id, "request": data})
    return {"ok": True, "bill": _bill_summary(bill), "balance": _balance(db, bill.reference_id)}


@router.delete("/bills/{bill_id}")
def admin_delete_bill(bill_id: int, body: OverrideReason,
                      current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    """Hard-delete an admission bill (any subtype / status). Its lines, payments,
    splits, insurer receivable/receipts and credit notes go with it; visits, OT,
    ancillary, pharmacy, lab, food and canteen rows become unbilled again."""
    bill = _admission_bill_or_404(db, current_user, bill_id)
    before = _bill_snapshot(db, bill)
    adm_id = bill.reference_id
    info = _hard_delete_bill(db, bill)
    _finish_admission(db, adm_id)
    db.commit()
    audit_override(db, current_user, action="admin_delete", resource_type="Bill", resource_id=bill_id,
                   reason=body.reason, before=before, extra={"admission_id": adm_id, "cascade": info})
    return {"ok": True, "deleted_id": bill_id, "admission_id": adm_id,
            "released": info["released"], "balance": _balance(db, adm_id)}


# ===========================================================================
# Payments recorded against admission bills (Collect Payment / split receipts)
# ===========================================================================
class BillPaymentEdit(OverrideEdit):
    amount_paid: Optional[float] = None
    payment_date: Optional[datetime] = None
    payment_method_name: Optional[str] = Field(default=None, max_length=50)
    transaction_reference: Optional[str] = Field(default=None, max_length=100)
    notes: Optional[str] = None


def _admission_payment_or_404(db: Session, user: User, payment_id: int):
    p = db.query(Payment).filter(Payment.id == payment_id).first()
    if p is None:
        raise HTTPException(status_code=404, detail="Payment not found")
    bill = db.query(Bill).filter(Bill.id == p.bill_id).first()
    if bill is None or bill.bill_type != "admission" or not _patient_in_scope(db, user, bill.patient_id):
        raise HTTPException(status_code=404, detail="Payment not found")
    return p, bill


@router.put("/bill-payments/{payment_id}")
def admin_edit_bill_payment(payment_id: int, body: BillPaymentEdit,
                            current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    p, bill = _admission_payment_or_404(db, current_user, payment_id)
    before = snapshot(p)
    data = changes(body)
    if "amount_paid" in data and data["amount_paid"] is None:
        raise HTTPException(status_code=422, detail="amount_paid cannot be empty")
    if "payment_date" in data:
        if data["payment_date"] is None:
            raise HTTPException(status_code=422, detail="payment_date cannot be empty")
        data["payment_date"] = _naive(data["payment_date"])
    diff = apply_changes(p, data)
    db.flush()
    db.refresh(bill, attribute_names=["payments"])
    _finish_admission(db, bill.reference_id)
    db.commit()
    db.refresh(p)
    audit_override(db, current_user, action="admin_edit", resource_type="Payment", resource_id=p.id,
                   reason=body.reason, before=before, after=snapshot(p),
                   extra={"changes": diff, "bill_id": bill.id, "admission_id": bill.reference_id})
    return {"ok": True, "payment": snapshot(p), "bill": _bill_summary(bill), "balance": _balance(db, bill.reference_id)}


@router.delete("/bill-payments/{payment_id}")
def admin_delete_bill_payment(payment_id: int, body: OverrideReason,
                              current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    """Hard-delete a payment (and its reversals). A split that pointed at it
    goes back to pending."""
    p, bill = _admission_payment_or_404(db, current_user, payment_id)
    removed = _delete_payment_tree(db, p)
    db.refresh(bill, attribute_names=["payments"])
    _finish_admission(db, bill.reference_id)
    db.commit()
    db.refresh(bill)
    audit_override(db, current_user, action="admin_delete", resource_type="Payment", resource_id=payment_id,
                   reason=body.reason, before=removed[-1] if removed else None,
                   extra={"bill_id": bill.id, "admission_id": bill.reference_id, "removed": removed})
    return {"ok": True, "deleted_id": payment_id, "bill": _bill_summary(bill), "balance": _balance(db, bill.reference_id)}


# ===========================================================================
# Ancillary charges per admission
# ===========================================================================
class AncillaryEdit(OverrideEdit):
    quantity: Optional[float] = Field(default=None, gt=0)
    unit_price: Optional[float] = Field(default=None, ge=0)
    notes: Optional[str] = None
    charged_at: Optional[datetime] = None
    performed_by_id: Optional[int] = None


def _ancillary_bill_line(db: Session, charge: AdmissionAncillaryCharge, old_total: float) -> Optional[BillItem]:
    """The BillItem the finalize path wrote for this charge: exact
    ('ancillary', charge.id) pointer, else (bills from before source linkage)
    type + service-name prefix + amount among unstamped lines."""
    if not charge.bill_id:
        return None
    return bl.find_ancillary_line(db, charge.bill_id, charge, amount=old_total)


def _charge_or_404(db: Session, user: User, charge_id: int):
    c = db.query(AdmissionAncillaryCharge).filter(AdmissionAncillaryCharge.id == charge_id).first()
    if c is None:
        raise HTTPException(status_code=404, detail="Charge not found")
    adm = _admission_or_404(db, user, c.admission_id)
    return c, adm


@router.put("/ancillary-charges/{charge_id}")
def admin_edit_ancillary_charge(charge_id: int, body: AncillaryEdit,
                                current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    """Edit even when already billed — the matching bill line and that bill's
    totals are updated too."""
    c, adm = _charge_or_404(db, current_user, charge_id)
    before = snapshot(c)
    old_total = float(c.total_amount or 0)
    line = _ancillary_bill_line(db, c, old_total)
    data = changes(body)
    for k in ("quantity", "unit_price"):
        if k in data and data[k] is None:
            data.pop(k)
    if data.get("charged_at") is not None:
        data["charged_at"] = _naive(data["charged_at"])
    diff = apply_changes(c, data)
    c.total_amount = round(float(c.quantity or 0) * float(c.unit_price or 0), 2)
    bill = None
    if c.bill_id:
        bill = db.query(Bill).filter(Bill.id == c.bill_id).first()
        if line is not None:
            line.quantity = float(c.quantity or 1)
            line.unit_price = float(c.unit_price or 0)
            line.total_price = float(c.total_amount or 0)
        if bill is not None:
            _recalc_bill(db, bill)
    _refresh_discharge_total(db, adm)
    _finish_admission(db, adm.id)
    db.commit()
    db.refresh(c)
    audit_override(db, current_user, action="admin_edit", resource_type="AdmissionAncillaryCharge",
                   resource_id=c.id, reason=body.reason, before=before, after=snapshot(c),
                   extra={"changes": diff, "admission_id": adm.id, "bill_id": c.bill_id,
                          "bill_line_updated": line is not None})
    return {"ok": True, "charge": snapshot(c), "bill": _bill_summary(bill) if bill else None,
            "balance": _balance(db, adm.id)}


@router.delete("/ancillary-charges/{charge_id}")
def admin_delete_ancillary_charge(charge_id: int, body: OverrideReason,
                                  current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    c, adm = _charge_or_404(db, current_user, charge_id)
    before = snapshot(c)
    line = _ancillary_bill_line(db, c, float(c.total_amount or 0))
    bill = db.query(Bill).filter(Bill.id == c.bill_id).first() if c.bill_id else None
    if line is not None:
        db.delete(line)
    db.delete(c)
    db.flush()
    if bill is not None:
        _recalc_bill(db, bill)
    _refresh_discharge_total(db, adm)
    _finish_admission(db, adm.id)
    db.commit()
    audit_override(db, current_user, action="admin_delete", resource_type="AdmissionAncillaryCharge",
                   resource_id=charge_id, reason=body.reason, before=before,
                   extra={"admission_id": adm.id, "bill_id": before.get("bill_id"),
                          "bill_line_removed": line is not None})
    if bill is not None:
        db.refresh(bill)
    return {"ok": True, "deleted_id": charge_id, "bill": _bill_summary(bill) if bill else None,
            "balance": _balance(db, adm.id)}


# ===========================================================================
# Scheme approvals (payer share credits)
# ===========================================================================
class SchemeApprovalEdit(OverrideEdit):
    amount: Optional[float] = Field(default=None, gt=0)
    approval_reference: Optional[str] = Field(default=None, max_length=100)
    notes: Optional[str] = None
    status: Optional[str] = Field(default=None, pattern="^(approved|voided)$")


def _after_approval_change(db: Session, admission: Admission) -> None:
    ip = _ip()
    ip._refresh_admission_approval_totals(db, admission)
    latest = db.query(AdmissionSchemeApproval).filter(
        AdmissionSchemeApproval.admission_id == admission.id,
        AdmissionSchemeApproval.status == "approved",
    ).order_by(AdmissionSchemeApproval.created_at.desc(), AdmissionSchemeApproval.id.desc()).first()
    admission.scheme_approval_ref = (latest.approval_reference if latest else None)
    db.flush()
    _relock_admission_final_bills(db, admission)
    _finish_admission(db, admission.id)


def _approval_or_404(db: Session, user: User, approval_id: int):
    row = db.query(AdmissionSchemeApproval).filter(AdmissionSchemeApproval.id == approval_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Approval not found")
    adm = _admission_or_404(db, user, row.admission_id)
    return row, adm


@router.put("/scheme-approvals/{approval_id}")
def admin_edit_scheme_approval(approval_id: int, body: SchemeApprovalEdit,
                               current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    row, adm = _approval_or_404(db, current_user, approval_id)
    before = snapshot(row)
    data = changes(body)
    for k in ("amount", "status"):
        if k in data and data[k] is None:
            data.pop(k)
    diff = apply_changes(row, data)
    if "status" in diff:
        if row.status == "voided":
            row.voided_at = system_now()
            row.voided_by_id = current_user.id
            row.void_reason = body.reason
        else:
            row.voided_at = None
            row.voided_by_id = None
            row.void_reason = None
    db.flush()
    _after_approval_change(db, adm)
    db.commit()
    db.refresh(row)
    audit_override(db, current_user, action="admin_edit", resource_type="AdmissionSchemeApproval",
                   resource_id=row.id, reason=body.reason, before=before, after=snapshot(row),
                   extra={"changes": diff, "admission_id": adm.id})
    return {"ok": True, "approval": snapshot(row),
            "scheme_approval_amount": adm.scheme_approval_amount, "balance": _balance(db, adm.id)}


@router.delete("/scheme-approvals/{approval_id}")
def admin_delete_scheme_approval(approval_id: int, body: OverrideReason,
                                 current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    """Hard delete (voided or not). Admission totals, final-bill payer share,
    insurer receivable and bill statuses are recalculated."""
    row, adm = _approval_or_404(db, current_user, approval_id)
    before = snapshot(row)
    db.delete(row)
    db.flush()
    _after_approval_change(db, adm)
    db.commit()
    audit_override(db, current_user, action="admin_delete", resource_type="AdmissionSchemeApproval",
                   resource_id=approval_id, reason=body.reason, before=before, extra={"admission_id": adm.id})
    db.refresh(adm)
    return {"ok": True, "deleted_id": approval_id,
            "scheme_approval_amount": adm.scheme_approval_amount, "balance": _balance(db, adm.id)}


# ===========================================================================
# Bill splits (cash / insurance / TPA rows) — incl. their linked payments
# ===========================================================================
class BillSplitEdit(OverrideEdit):
    payer_type: Optional[str] = Field(default=None, pattern="^(cash|insurance|tpa)$")
    payer_name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    tpa_id: Optional[int] = None
    amount: Optional[float] = Field(default=None, ge=0)
    payment_date: Optional[datetime] = None
    payment_reference: Optional[str] = Field(default=None, max_length=100)
    notes: Optional[str] = None


def _split_or_404(db: Session, user: User, split_id: int):
    s = db.query(BillSplit).filter(BillSplit.id == split_id).first()
    if s is None:
        raise HTTPException(status_code=404, detail="Split not found")
    try:
        bill = _any_bill_or_404(db, user, s.bill_id)
    except HTTPException:
        raise HTTPException(status_code=404, detail="Split not found")
    return s, bill


def _after_split_change(db: Session, bill: Bill) -> None:
    db.flush()
    db.refresh(bill, attribute_names=["payments"])
    if bill.bill_type == "admission" and bill.reference_id:
        _finish_admission(db, bill.reference_id)


@router.put("/bill-splits/{split_id}")
def admin_edit_bill_split(split_id: int, body: BillSplitEdit,
                          current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    """Edit a split even when received / on a finalised bill. When a received
    split has a linked Payment, its amount/date/reference follow the split."""
    s, bill = _split_or_404(db, current_user, split_id)
    before = snapshot(s)
    data = changes(body)
    for k in ("payer_type", "payer_name", "amount"):
        if k in data and data[k] is None:
            data.pop(k)
    if data.get("tpa_id"):
        if not db.query(TPACompany.id).filter(TPACompany.id == data["tpa_id"]).first():
            raise HTTPException(status_code=404, detail=f"TPA #{data['tpa_id']} not found")
    if data.get("payment_date") is not None:
        data["payment_date"] = _naive(data["payment_date"])
    diff = apply_changes(s, data)
    payment_diff = {}
    if s.payment_id:
        p = db.query(Payment).filter(Payment.id == s.payment_id).first()
        if p is not None:
            sync = {}
            if "amount" in diff:
                sync["amount_paid"] = float(s.amount or 0)
            if "payment_date" in diff and s.payment_date is not None:
                sync["payment_date"] = s.payment_date
            if "payment_reference" in diff:
                sync["transaction_reference"] = s.payment_reference
            payment_diff = apply_changes(p, sync)
    _after_split_change(db, bill)
    db.commit()
    db.refresh(s)
    audit_override(db, current_user, action="admin_edit", resource_type="BillSplit", resource_id=s.id,
                   reason=body.reason, before=before, after=snapshot(s),
                   extra={"changes": diff, "payment_changes": payment_diff, "bill_id": bill.id})
    db.refresh(bill)
    return {"ok": True, "split": snapshot(s), "bill": _bill_summary(bill),
            "balance": _balance(db, bill.reference_id if bill.bill_type == "admission" else None)}


@router.delete("/bill-splits/{split_id}")
def admin_delete_bill_split(split_id: int, body: OverrideReason,
                            current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    """Hard-delete a split and the Payment it posted (with reversals)."""
    s, bill = _split_or_404(db, current_user, split_id)
    before = snapshot(s)
    removed = []
    if s.payment_id:
        p = db.query(Payment).filter(Payment.id == s.payment_id).first()
        if p is not None:
            removed = _delete_payment_tree(db, p)
    db.delete(s)
    _after_split_change(db, bill)
    db.commit()
    audit_override(db, current_user, action="admin_delete", resource_type="BillSplit", resource_id=split_id,
                   reason=body.reason, before=before, extra={"bill_id": bill.id, "removed_payments": removed})
    db.refresh(bill)
    return {"ok": True, "deleted_id": split_id, "bill": _bill_summary(bill),
            "balance": _balance(db, bill.reference_id if bill.bill_type == "admission" else None)}


# ===========================================================================
# Insurance pre-auth + expansion requests
# ===========================================================================
class PreAuthEdit(OverrideEdit):
    insurance_provider: Optional[str] = Field(default=None, min_length=1, max_length=200)
    policy_number: Optional[str] = Field(default=None, max_length=100)
    tpa_id: Optional[int] = None
    requested_amount: Optional[float] = Field(default=None, gt=0)
    approved_amount: Optional[float] = Field(default=None, ge=0)
    status: Optional[str] = Field(
        default=None, pattern="^(requested|approved|rejected|expansion_requested|expanded|expired)$")
    request_date: Optional[datetime] = None
    approval_date: Optional[datetime] = None
    validity_days: Optional[int] = Field(default=None, ge=0)
    approval_reference: Optional[str] = Field(default=None, max_length=100)
    notes: Optional[str] = None


class PreAuthExpansionEdit(OverrideEdit):
    requested_amount: Optional[float] = Field(default=None, gt=0)
    approved_amount: Optional[float] = Field(default=None, ge=0)
    status: Optional[str] = Field(default=None, pattern="^(requested|approved|rejected)$")
    reason_text: Optional[str] = Field(default=None, description="Expansion's own reason (the model column 'reason')")
    decided_at: Optional[datetime] = None


def _preauth_or_404(db: Session, user: User, preauth_id: int) -> InsurancePreAuth:
    p = db.query(InsurancePreAuth).filter(InsurancePreAuth.id == preauth_id).first()
    if p is None or not _patient_in_scope(db, user, p.patient_id):
        raise HTTPException(status_code=404, detail="Pre-auth not found")
    return p


def _preauth_snapshot(p: InsurancePreAuth) -> dict:
    snap = snapshot(p)
    snap["expansions"] = [snapshot(e) for e in (p.expansions or [])]
    return snap


@router.put("/preauth/{preauth_id}")
def admin_edit_preauth(preauth_id: int, body: PreAuthEdit,
                       current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    p = _preauth_or_404(db, current_user, preauth_id)
    before = _preauth_snapshot(p)
    data = changes(body)
    for k in ("insurance_provider", "requested_amount", "approved_amount", "status", "request_date"):
        if k in data and data[k] is None:
            data.pop(k)
    for k in ("request_date", "approval_date"):
        if data.get(k) is not None:
            data[k] = _naive(data[k])
    if data.get("tpa_id") and not db.query(TPACompany.id).filter(TPACompany.id == data["tpa_id"]).first():
        raise HTTPException(status_code=404, detail=f"TPA #{data['tpa_id']} not found")
    diff = apply_changes(p, data)
    db.commit()
    db.refresh(p)
    audit_override(db, current_user, action="admin_edit", resource_type="InsurancePreAuth", resource_id=p.id,
                   reason=body.reason, before=before, after=_preauth_snapshot(p),
                   extra={"changes": diff, "admission_id": p.admission_id})
    return {"ok": True, "preauth": _preauth_snapshot(p)}


@router.delete("/preauth/{preauth_id}")
def admin_delete_preauth(preauth_id: int, body: OverrideReason,
                         current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    """Hard delete the pre-auth and all its expansion requests/decisions."""
    p = _preauth_or_404(db, current_user, preauth_id)
    before = _preauth_snapshot(p)
    db.delete(p)  # expansions cascade (delete-orphan)
    db.commit()
    audit_override(db, current_user, action="admin_delete", resource_type="InsurancePreAuth",
                   resource_id=preauth_id, reason=body.reason, before=before,
                   extra={"admission_id": before.get("admission_id")})
    return {"ok": True, "deleted_id": preauth_id}


def _expansion_contribution(e: InsurancePreAuthExpansion) -> float:
    return float(e.approved_amount or 0) if (e.status or "") == "approved" else 0.0


def _rollup_preauth_status(db: Session, p: InsurancePreAuth) -> None:
    """Mirror record_expansion_decision: pending expansion → expansion_requested,
    any approved expansion → expanded, otherwise approved (if it was)."""
    if (p.status or "") not in ("approved", "expanded", "expansion_requested"):
        return
    exps = db.query(InsurancePreAuthExpansion).filter(InsurancePreAuthExpansion.preauth_id == p.id).all()
    if any((e.status or "") == "requested" for e in exps):
        p.status = "expansion_requested"
    elif any((e.status or "") == "approved" for e in exps):
        p.status = "expanded"
    else:
        p.status = "approved"


def _expansion_or_404(db: Session, user: User, expansion_id: int):
    e = db.query(InsurancePreAuthExpansion).filter(InsurancePreAuthExpansion.id == expansion_id).first()
    if e is None:
        raise HTTPException(status_code=404, detail="Expansion request not found")
    try:
        p = _preauth_or_404(db, user, e.preauth_id)
    except HTTPException:
        raise HTTPException(status_code=404, detail="Expansion request not found")
    return e, p


@router.put("/preauth-expansions/{expansion_id}")
def admin_edit_preauth_expansion(expansion_id: int, body: PreAuthExpansionEdit,
                                 current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    """Edit an expansion request or its decision. The parent pre-auth's
    approved_amount moves by the change in this expansion's approved
    contribution, and its status is re-derived."""
    e, p = _expansion_or_404(db, current_user, expansion_id)
    before = {"expansion": snapshot(e), "preauth": snapshot(p)}
    old_contrib = _expansion_contribution(e)
    data = changes(body)
    if "reason_text" in data:
        data["reason"] = data.pop("reason_text")
    for k in ("requested_amount", "approved_amount", "status"):
        if k in data and data[k] is None:
            data.pop(k)
    if data.get("decided_at") is not None:
        data["decided_at"] = _naive(data["decided_at"])
    diff = apply_changes(e, data)
    if "status" in diff and e.status != "requested" and e.decided_at is None:
        e.decided_at = system_now()
    if "status" in diff and e.status == "requested":
        e.decided_at = None
    delta = _expansion_contribution(e) - old_contrib
    if abs(delta) > 1e-9:
        p.approved_amount = round(max(0.0, float(p.approved_amount or 0) + delta), 2)
    _rollup_preauth_status(db, p)
    db.commit()
    db.refresh(e)
    db.refresh(p)
    audit_override(db, current_user, action="admin_edit", resource_type="InsurancePreAuthExpansion",
                   resource_id=e.id, reason=body.reason, before=before,
                   after={"expansion": snapshot(e), "preauth": snapshot(p)},
                   extra={"changes": diff, "preauth_id": p.id})
    return {"ok": True, "expansion": snapshot(e), "preauth": _preauth_snapshot(p)}


@router.delete("/preauth-expansions/{expansion_id}")
def admin_delete_preauth_expansion(expansion_id: int, body: OverrideReason,
                                   current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    e, p = _expansion_or_404(db, current_user, expansion_id)
    before = {"expansion": snapshot(e), "preauth": snapshot(p)}
    contrib = _expansion_contribution(e)
    if contrib > 0:
        p.approved_amount = round(max(0.0, float(p.approved_amount or 0) - contrib), 2)
    db.delete(e)
    db.flush()
    db.expire(p, ["expansions"])
    _rollup_preauth_status(db, p)
    db.commit()
    db.refresh(p)
    audit_override(db, current_user, action="admin_delete", resource_type="InsurancePreAuthExpansion",
                   resource_id=expansion_id, reason=body.reason, before=before,
                   after={"preauth": snapshot(p)}, extra={"preauth_id": p.id})
    return {"ok": True, "deleted_id": expansion_id, "preauth": _preauth_snapshot(p)}


# ===========================================================================
# Surgery package applied to an admission
# ===========================================================================
class AdmissionPackageEdit(OverrideEdit):
    agreed_price: Optional[float] = Field(default=None, ge=0)
    package_id: Optional[int] = None
    notes: Optional[str] = None


def _admission_package_or_404(db: Session, user: User, ap_id: int):
    ap = db.query(AdmissionPackage).filter(AdmissionPackage.id == ap_id).first()
    if ap is None:
        raise HTTPException(status_code=404, detail="Admission package not found")
    adm = _admission_or_404(db, user, ap.admission_id)
    return ap, adm


def _package_bill_lines(db: Session, admission_id: int):
    """(bill, line) pairs for the package fee line on live admission bills."""
    out = []
    bills = db.query(Bill).filter(
        Bill.bill_type == "admission",
        Bill.reference_id == admission_id,
        Bill.status != "cancelled",
    ).all()
    for b in bills:
        for line in db.query(BillItem).filter(BillItem.bill_id == b.id, BillItem.item_type == "package").all():
            out.append((b, line))
    return out


def _package_line_name(pkg: Optional[SurgeryPackage]) -> str:
    if pkg is None:
        return "Surgery Package"
    return f"Surgery Package: {pkg.package_name}" + (f" [{pkg.package_code}]" if pkg.package_code else "")


@router.put("/admission-packages/{ap_id}")
def admin_edit_admission_package(ap_id: int, body: AdmissionPackageEdit,
                                 current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    """Edit agreed price / package / notes even after billing. The package fee
    line on any live bill follows the new price. Swapping the package re-prices
    coverage on issued bills (items no longer covered get full-price lines,
    newly covered ones lose theirs, room lines follow the new package). Every
    touched bill is recalculated."""
    ap, adm = _admission_package_or_404(db, current_user, ap_id)
    before = snapshot(ap)
    data = changes(body)
    for k in ("agreed_price", "package_id"):
        if k in data and data[k] is None:
            data.pop(k)
    pkg = None
    if "package_id" in data:
        pkg = db.query(SurgeryPackage).filter(SurgeryPackage.id == data["package_id"]).first()
        if pkg is None:
            raise HTTPException(status_code=404, detail="Package not found")
    old_cov = bl.package_coverage(db, adm) if "package_id" in data else None
    totals_before = {b.id: float(b.total_amount or 0) for b in bl.live_admission_bills(db, adm.id)}
    diff = apply_changes(ap, data)
    pkg = pkg or db.query(SurgeryPackage).filter(SurgeryPackage.id == ap.package_id).first()
    touched = []
    if "agreed_price" in diff or "package_id" in diff:
        for bill, line in _package_bill_lines(db, adm.id):
            line.unit_price = float(ap.agreed_price or 0)
            line.total_price = float(ap.agreed_price or 0)
            line.quantity = 1
            line.item_name = _package_line_name(pkg)
            line.source_ref_type, line.source_ref_id = "package", ap.id
            if bill not in touched:
                touched.append(bill)
    if "package_id" in diff:
        # Coverage changed: re-price items the old package covered and the new
        # one doesn't (and drop lines the new package now covers) + room.
        db.flush()
        new_cov = bl.package_coverage(db, adm)
        for bill in bl.reprice_package_change(db, adm, old_cov, new_cov):
            if bill not in touched:
                touched.append(bill)
    touched.sort(key=lambda b: b.id)
    for bill in touched:
        _recalc_bill(db, bill)
    _refresh_discharge_total(db, adm)
    _finish_admission(db, adm.id)
    db.commit()
    db.refresh(ap)
    audit_override(db, current_user, action="admin_edit", resource_type="AdmissionPackage", resource_id=ap.id,
                   reason=body.reason, before=before, after=snapshot(ap),
                   extra={"changes": diff, "admission_id": adm.id, "bills_recalculated": [b.id for b in touched]})
    return {"ok": True, "package": snapshot(ap),
            "bills": [_bill_summary(b, totals_before.get(b.id)) for b in touched],
            "balance": _balance(db, adm.id)}


@router.delete("/admission-packages/{ap_id}")
def admin_delete_admission_package(ap_id: int, body: OverrideReason,
                                   current_user: User = Depends(require_admin_override), db: Session = Depends(get_db)):
    """Remove the package from the admission even after billing. The package fee
    line is removed from live bills; items the package covered (visits, OT,
    ancillary, pharmacy, lab on the bill that consumed them) get full-price
    lines and the room lines are re-priced at normal room rates. Every
    touched bill is recalculated."""
    ap, adm = _admission_package_or_404(db, current_user, ap_id)
    before = snapshot(ap)
    old_cov = bl.package_coverage(db, adm)
    totals_before = {b.id: float(b.total_amount or 0) for b in bl.live_admission_bills(db, adm.id)}
    touched = []
    for bill, line in _package_bill_lines(db, adm.id):
        db.delete(line)
        if bill not in touched:
            touched.append(bill)
    adm.package_assignment = None
    db.delete(ap)
    db.flush()
    for bill in bl.reprice_package_change(db, adm, old_cov, bl.package_coverage(db, adm)):
        if bill not in touched:
            touched.append(bill)
    touched.sort(key=lambda b: b.id)
    for bill in touched:
        _recalc_bill(db, bill)
    _refresh_discharge_total(db, adm)
    _finish_admission(db, adm.id)
    db.commit()
    audit_override(db, current_user, action="admin_delete", resource_type="AdmissionPackage", resource_id=ap_id,
                   reason=body.reason, before=before,
                   extra={"admission_id": adm.id, "bills_recalculated": [b.id for b in touched]})
    return {"ok": True, "deleted_id": ap_id,
            "bills": [_bill_summary(b, totals_before.get(b.id)) for b in touched],
            "balance": _balance(db, adm.id)}
