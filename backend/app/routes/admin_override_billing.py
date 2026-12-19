"""Super Admin / Hospital Admin edit + hard-delete overrides — billing.

Mounted at /api/admin-override/billing. See app/utils/admin_override.py for the
contract (admin-only, mandatory reason, hard delete, recalculate, audit).

Every report that shows money (daily collection, billing dashboard, sales
summary, day book, P&L) reads live rows: ``payments``, ``service_payments``,
``insurance_receipts``, ``front_desk_expenses`` and the source headers. The
only cached figures are ``Bill.status`` and the ``amount_paid`` running total
on service-ledger headers (appointment / lab order / pharmacy sale / canteen
sale). Both are recomputed here in the same transaction as the change.

Catch-up bills (``CU-*``) also carry a source row (appointment, lab orders,
pharmacy / canteen sale) that is marked paid without its own ledger entry.
Collections skip it only while the bill has a Payment. Deleting the bill
purges that source from the money ledger; deleting its last payment marks the
source unpaid, so no receipt is counted twice or resurrected.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.models.billing import (
    Bill, BillItem, InsuranceReceipt, InsuranceReceivable, Payment, ServicePayment,
)
from app.models.expense import FrontDeskExpense, FrontDeskExpenseCategory
from app.models.lab import PatientLabOrder
from app.models.outpatient import Appointment
from app.models.patient import Patient
from app.models.user import User
from app.services import service_payments as _svc_pay
from app.utils.admin_override import (
    OverrideEdit, OverrideReason, apply_changes, audit_override, changes,
    require_admin_override, snapshot,
)
from config.database import get_db

router = APIRouter()

EPS = 0.01

_BILL_FIELDS = (
    "id", "bill_number", "bill_type", "patient_id", "subtotal", "discount_amount",
    "tax_amount", "total_amount", "status", "bill_date", "referred_by", "notes",
)
_PAYMENT_FIELDS = (
    "id", "payment_number", "bill_id", "amount_paid", "payment_method_name",
    "payment_date", "transaction_reference", "notes", "parent_payment_id",
)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _parse_dt(value, label: str) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    text = str(value).strip().replace("Z", "")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{label} must be YYYY-MM-DD or an ISO date-time")
    return dt.replace(tzinfo=None) if dt.tzinfo else dt


def _parse_day(value, label: str) -> Optional[date]:
    dt = _parse_dt(value, label)
    return dt.date() if dt else None


def _bill_or_404(db: Session, bill_id: int, user: User) -> Bill:
    bill = db.query(Bill).filter(Bill.id == bill_id, Bill.hospital_id == user.hospital_id).first()
    if not bill:
        raise HTTPException(status_code=404, detail="Bill not found")
    return bill


def _items_snapshot(db: Session, bill_id: int) -> list:
    return [
        snapshot(it, ("id", "item_type", "item_name", "item_code", "quantity", "unit_price", "total_price"))
        for it in db.query(BillItem).filter(BillItem.bill_id == bill_id).order_by(BillItem.id).all()
    ]


def _payments_snapshot(db: Session, bill_id: int) -> list:
    return [snapshot(p, _PAYMENT_FIELDS) for p in db.query(Payment).filter(Payment.bill_id == bill_id).all()]


def _is_catch_up(bill: Bill) -> bool:
    return (bill.bill_number or "").startswith("CU-")


def _catch_up_sources(db: Session, bill: Bill) -> dict:
    """Source rows a catch-up bill created alongside itself."""
    out = {"appointment": None, "lab_orders": [], "pharmacy_sale": None, "canteen_sale": None}
    if not _is_catch_up(bill) or not bill.reference_id:
        return out
    btype = bill.bill_type or ""
    if btype == "consultation":
        out["appointment"] = db.query(Appointment).filter(Appointment.id == bill.reference_id).first()
    elif btype == "lab":
        first = db.query(PatientLabOrder).filter(PatientLabOrder.id == bill.reference_id).first()
        if first is not None:
            if first.lab_bill_group_id:
                out["lab_orders"] = db.query(PatientLabOrder).filter(
                    PatientLabOrder.lab_bill_group_id == first.lab_bill_group_id,
                ).all()
            else:
                out["lab_orders"] = [first]
    elif btype == "pharmacy":
        from app.models.pharmacy import PharmacySale
        out["pharmacy_sale"] = db.query(PharmacySale).filter(PharmacySale.id == bill.reference_id).first()
    elif btype == "canteen":
        from app.models.canteen import CanteenSale
        out["canteen_sale"] = db.query(CanteenSale).filter(CanteenSale.id == bill.reference_id).first()
    return out


def _sync_catch_up_sources(db: Session, bill: Bill) -> None:
    """Keep a catch-up bill's source row consistent with the bill's receipts.

    Collections skip the source only while the bill has a Payment. With no
    payments left the source must contribute nothing; with payments it goes
    back to its original paid shape (and is skipped as linked).
    """
    if not _is_catch_up(bill):
        return
    src = _catch_up_sources(db, bill)
    has_payments = db.query(Payment).filter(
        Payment.bill_id == bill.id, Payment.amount_paid > 0,
    ).count() > 0
    target = (bill.status if bill.status in ("paid", "partial") else "pending") if has_payments else "pending"
    if src["appointment"] is not None and (src["appointment"].payment_status or "") in ("paid", "partial", "pending"):
        src["appointment"].payment_status = target
    for order in src["lab_orders"]:
        if (order.payment_status or "") in ("paid", "partial", "pending"):
            order.payment_status = target
    sale = src["pharmacy_sale"]
    if sale is not None and sale.amount_paid is None:
        sale.payment_type = "cash" if has_payments else "credit"
    can = src["canteen_sale"]
    if can is not None:
        if has_payments and can.amount_paid is not None and not _svc_pay.payments_for(
            db, _svc_pay.CANTEEN_SALE, [can.id]
        ):
            can.amount_paid = None
        elif not has_payments and can.amount_paid is None:
            can.amount_paid = 0.0


def _recalc_bill_status(db: Session, bill: Bill) -> float:
    """Re-derive Bill.status from live payments (existing helpers)."""
    from app.routes.hospital_admin import (
        _bill_net_paid, _recompute_bill_status, _sync_admission_item_payment_status,
    )
    db.flush()
    db.expire(bill, ["payments"])
    net_paid = _bill_net_paid(bill, db)
    if (bill.bill_type or "") != "credit_note":
        _recompute_bill_status(bill, net_paid)
    _sync_admission_item_payment_status(bill, db)
    _sync_catch_up_sources(db, bill)
    db.flush()
    return net_paid


def _catch_up_admission_id(db: Session, bill: Bill) -> Optional[int]:
    """Admission bills belong to the inpatient override, except catch-up stays."""
    if (bill.bill_type or "") != "admission":
        return None
    from app.models.inpatient import Admission
    adm = db.query(Admission).filter(Admission.id == bill.reference_id).first() if bill.reference_id else None
    if adm is None or not getattr(adm, "is_catch_up", False):
        raise HTTPException(
            status_code=400,
            detail="Admission bills are handled by the inpatient admin override; only catch-up stays are handled here",
        )
    return adm.id


def _bill_payload(db: Session, bill: Bill) -> dict:
    from app.routes.hospital_admin import _bill_net_paid
    db.refresh(bill)
    paid = _bill_net_paid(bill, db)
    return {
        **snapshot(bill, _BILL_FIELDS),
        "amount_paid": round(paid, 2),
        "balance_due": round(max(0.0, float(bill.total_amount or 0) - paid), 2),
        "items": _items_snapshot(db, bill.id),
    }


def _drop_mismatched_pending_splits(db: Session, bill: Bill) -> None:
    """Pending payer splits must sum to the bill; drop them if they no longer do.
    Received splits stay (admin override does not block on them)."""
    from app.models.inpatient import BillSplit
    splits = db.query(BillSplit).filter(BillSplit.bill_id == bill.id).all()
    if not splits:
        return
    if abs(round(sum(float(s.amount or 0) for s in splits), 2) - round(float(bill.total_amount or 0), 2)) <= EPS:
        return
    for s in splits:
        if (s.payment_status or "") != "received":
            db.delete(s)


# ---------------------------------------------------------------------------
# Bills
# ---------------------------------------------------------------------------

class BillItemIn(BaseModel):
    id: Optional[int] = None
    item_type: Optional[str] = Field(None, max_length=50)
    item_name: str = Field(..., min_length=1, max_length=200)
    item_code: Optional[str] = Field(None, max_length=50)
    quantity: float = Field(..., gt=0)
    unit_price: float = Field(..., ge=0)


class BillEdit(OverrideEdit):
    items: Optional[List[BillItemIn]] = Field(None, min_length=1)
    discount_amount: Optional[float] = Field(None, ge=0)
    discount_percentage: Optional[float] = Field(None, ge=0, le=100)
    tax_amount: Optional[float] = Field(None, ge=0)
    tax_percentage: Optional[float] = Field(None, ge=0, le=100)
    bill_date: Optional[str] = None
    patient_id: Optional[int] = None
    referred_by: Optional[str] = Field(None, max_length=100)
    customer_gstin: Optional[str] = Field(None, max_length=20)
    notes: Optional[str] = None


def _replace_items(db: Session, bill: Bill, rows: List[BillItemIn]) -> None:
    existing = {it.id: it for it in db.query(BillItem).filter(BillItem.bill_id == bill.id).all()}
    keep = set()
    for row in rows:
        qty = float(row.quantity)
        rate = round(float(row.unit_price), 2)
        line_total = round(qty * rate, 2)
        if row.id:
            item = existing.get(row.id)
            if item is None:
                raise HTTPException(status_code=400, detail=f"Bill item {row.id} does not belong to this bill")
            item.item_name = row.item_name.strip()
            if row.item_type:
                item.item_type = row.item_type
            if row.item_code is not None:
                item.item_code = row.item_code
            item.quantity = qty
            item.unit_price = rate
            item.total_price = line_total
            keep.add(item.id)
        else:
            db.add(BillItem(
                bill_id=bill.id,
                item_type=(row.item_type or bill.bill_type or "miscellaneous").strip() or "miscellaneous",
                item_name=row.item_name.strip(),
                item_code=row.item_code,
                quantity=qty,
                unit_price=rate,
                total_price=line_total,
            ))
    for item_id, item in existing.items():
        if item_id not in keep:
            db.delete(item)
    db.flush()


@router.put("/bills/{bill_id}")
def admin_edit_bill(
    bill_id: int,
    body: BillEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Edit any bill (items, discount, tax, date, patient, notes), paid or not.
    Totals and payment status are recomputed."""
    bill = _bill_or_404(db, bill_id, current_user)
    if (bill.bill_type or "") == "credit_note":
        raise HTTPException(status_code=400, detail="Edit credit notes via /credit-notes/{id}")
    _catch_up_admission_id(db, bill)
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="Nothing to change")
    before = {**snapshot(bill, _BILL_FIELDS), "items": _items_snapshot(db, bill.id)}

    if "patient_id" in data:
        patient = db.query(Patient).filter(
            Patient.id == data["patient_id"], Patient.hospital_id == current_user.hospital_id,
        ).first()
        if not patient:
            raise HTTPException(status_code=404, detail="Patient not found")
    plain = {k: data[k] for k in ("patient_id", "referred_by", "customer_gstin", "notes") if k in data}
    if "bill_date" in data:
        dt = _parse_dt(data["bill_date"], "bill_date")
        if dt is None:
            raise HTTPException(status_code=400, detail="bill_date cannot be blank")
        plain["bill_date"] = dt
    apply_changes(bill, plain)

    money_keys = {"items", "discount_amount", "discount_percentage", "tax_amount", "tax_percentage"}
    if money_keys & set(data):
        if body.items is not None:
            _replace_items(db, bill, body.items)
            subtotal = round(sum(
                float(it.total_price or 0)
                for it in db.query(BillItem).filter(BillItem.bill_id == bill.id).all()
            ), 2)
        else:
            subtotal = round(float(bill.subtotal or 0), 2)
        if body.discount_percentage is not None:
            discount = round(subtotal * body.discount_percentage / 100, 2)
        elif body.discount_amount is not None:
            discount = round(float(body.discount_amount), 2)
        else:
            discount = round(float(bill.discount_amount or 0), 2)
        if discount > subtotal + EPS:
            raise HTTPException(status_code=400, detail=f"Discount ₹{discount:.2f} exceeds subtotal ₹{subtotal:.2f}")
        if body.tax_percentage is not None:
            tax = round((subtotal - discount) * body.tax_percentage / 100, 2)
        elif body.tax_amount is not None:
            tax = round(float(body.tax_amount), 2)
        else:
            tax = round(float(bill.tax_amount or 0), 2)
        bill.subtotal = subtotal
        bill.discount_amount = discount
        bill.tax_amount = tax
        bill.total_amount = round(subtotal + tax - discount, 2)
        _drop_mismatched_pending_splits(db, bill)

    _recalc_bill_status(db, bill)
    db.commit()
    after = _bill_payload(db, bill)
    audit_override(
        db, current_user, action="admin_edit", resource_type="Bill", resource_id=bill.id,
        reason=body.reason, description=f"Admin edit of bill {bill.bill_number} — {body.reason}",
        before=before, after=after,
    )
    return after


def _release_bill_sources(db: Session, bill: Bill) -> dict:
    """Un-link every source row that points at this bill so it is unbilled again.

    Mirrors ``_cancel_ledger_bill`` (consolidated, physiotherapy, canteen) and
    ``catch_up._release_admission_bill_sources`` (inpatient sources), without
    the payment / used-session locks.
    """
    from app.routes.catch_up import _release_admission_bill_sources
    released = _release_admission_bill_sources(db, bill)

    if (bill.bill_type or "") == "consolidated":
        restored = 0
        for it in db.query(BillItem).filter(BillItem.bill_id == bill.id).all():
            code = (it.item_code or "").strip()
            prefix, _, key = code.partition("-")
            if prefix not in ("APT", "LAB") or not key.isdigit():
                continue
            model = Appointment if prefix == "APT" else PatientLabOrder
            row = db.query(model).filter(model.id == int(key)).first()
            if row is not None and (row.payment_status or "") == "consolidated":
                row.payment_status = "pending"
                restored += 1
        released["consolidated_sources"] = restored

    from app.models.physiotherapy import PhysioAppointment, PhysioPatientPackage
    released["physio_packages"] = db.query(PhysioPatientPackage).filter(
        PhysioPatientPackage.bill_id == bill.id,
    ).update({PhysioPatientPackage.bill_id: None}, synchronize_session=False)
    released["physio_appointments"] = db.query(PhysioAppointment).filter(
        PhysioAppointment.bill_id == bill.id,
    ).update({PhysioAppointment.bill_id: None}, synchronize_session=False)

    from app.models.art import ArtCharge, ArtCycle
    released["art_charges"] = db.query(ArtCharge).filter(ArtCharge.bill_id == bill.id).update(
        {ArtCharge.bill_id: None}, synchronize_session=False,
    )
    db.query(ArtCycle).filter(ArtCycle.advance_bill_id == bill.id).update(
        {ArtCycle.advance_bill_id: None}, synchronize_session=False,
    )
    db.query(ArtCycle).filter(ArtCycle.refund_bill_id == bill.id).update(
        {ArtCycle.refund_bill_id: None}, synchronize_session=False,
    )

    receivable = db.query(InsuranceReceivable).filter(InsuranceReceivable.bill_id == bill.id).first()
    if receivable is not None:
        db.query(InsuranceReceipt).filter(InsuranceReceipt.receivable_id == receivable.id).delete(
            synchronize_session=False,
        )
        db.delete(receivable)
        released["insurance_receivable"] = 1
    return released


def _purge_catch_up_sources(db: Session, bill: Bill, user: User, reason: str):
    """Remove a catch-up bill's source rows from the money ledger.

    Appointment / lab orders use the existing billing soft-purge
    (``payment_status='deleted'``) so clinical history survives. Canteen sales
    are voided. A pharmacy sale is returned for voiding through the pharmacy
    void route so batch stock is restored.
    """
    src = _catch_up_sources(db, bill)
    purged = {}
    apt = src["appointment"]
    if apt is not None:
        db.query(ServicePayment).filter(
            ServicePayment.source_type == _svc_pay.APPOINTMENT, ServicePayment.source_id == apt.id,
        ).delete(synchronize_session=False)
        apt.payment_status = "deleted"
        purged["appointment_id"] = apt.id
    if src["lab_orders"]:
        for order in src["lab_orders"]:
            order.payment_status = "deleted"
        purged["lab_order_ids"] = [o.id for o in src["lab_orders"]]
    can = src["canteen_sale"]
    if can is not None and (can.status or "") != "voided":
        can.status = "voided"
        can.voided_at = datetime.now()
        can.voided_by_id = user.id
        can.void_reason = f"Admin delete of bill {bill.bill_number}: {reason}"[:200]
        purged["canteen_sale_id"] = can.id
    sale = src["pharmacy_sale"]
    void_sale_id = None
    if sale is not None and (sale.status or "") == "completed":
        void_sale_id = sale.id
        purged["pharmacy_sale_id"] = sale.id
    return purged, void_sale_id


@router.delete("/bills/{bill_id}")
def admin_delete_bill(
    bill_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Hard-delete any bill without cancelling first: items, payments, refunds,
    credit notes and splits go; source rows are released so they are unbilled."""
    bill = _bill_or_404(db, bill_id, current_user)
    if (bill.bill_type or "") == "credit_note":
        return _delete_credit_note(db, bill, current_user, body.reason)

    admission_id = _catch_up_admission_id(db, bill)

    from app.routes.hospital_admin import _hard_delete_bill_row
    before = {
        **snapshot(bill, _BILL_FIELDS),
        "items": _items_snapshot(db, bill.id),
        "payments": _payments_snapshot(db, bill.id),
    }
    label = bill.bill_number
    released = _release_bill_sources(db, bill)
    purged, void_sale_id = _purge_catch_up_sources(db, bill, current_user, body.reason)
    _hard_delete_bill_row(db, bill)
    db.flush()
    catch_up_stay = None
    if admission_id:
        catch_up_stay = _unwind_catch_up_stay(db, admission_id)
        if not catch_up_stay.get("admission_deleted"):
            from app.routes.inpatient import reconcile_admission_bill_statuses
            reconcile_admission_bill_statuses(db, admission_id)
    if void_sale_id:
        # Reuse the pharmacy void route: restores batch stock + writes the
        # return_in ledger row, then commits this whole transaction.
        from app.routes.pharmacy import VoidIn, void_sale
        void_sale(void_sale_id, VoidIn(reason=f"Admin delete of bill {label}: {body.reason}"), db, current_user)
    else:
        db.commit()
    audit_override(
        db, current_user, action="admin_delete", resource_type="Bill", resource_id=bill_id,
        reason=body.reason, description=f"Admin hard delete of bill {label} — {body.reason}",
        before=before, extra={"released": released, "catch_up_sources": purged,
                              "catch_up_stay": catch_up_stay},
    )
    return {"deleted": True, "bill_id": bill_id, "bill_number": label, "released": released,
            "catch_up_sources": purged, "catch_up_stay": catch_up_stay}


_CU_DEPOSIT_PREFIX = "DEP-CU-"
_DEPOSIT_FIELDS = ("id", "deposit_number", "amount", "deposit_type", "payment_method", "received_at", "notes")


def _unwind_catch_up_stay(db: Session, admission_id: int) -> dict:
    """After a catch-up stay bill is deleted, take out what the catch-up flow
    created for that settlement.

    Deposits: catch-up writes them per admission (``DEP-CU-*`` numbers from
    ``/inpatient-stay`` and ``/append-charges``), not per bill, and the live
    final bill relies on all of them (append-charges cancels the old bill but
    keeps its deposits). So they go only when no non-cancelled admission bill
    is left; deleting an already-cancelled earlier bill keeps them.

    Admission: a catch-up admission is a billing reconstruction. When it has
    no live bill and no cash other than its catch-up deposits, it is deleted
    with its charge rows (and any cancelled bills left by append-charges),
    using the inpatient override's admission delete; catch-up stays hold no
    bed, but any bed it points at is freed. A real deposit posted on it later
    keeps the admission.
    """
    from app.models.inpatient import Admission, AdmissionDeposit
    out = {"admission_id": admission_id, "deposits_deleted": [], "admission_deleted": False}
    adm = db.query(Admission).filter(Admission.id == admission_id).first()
    if adm is None or not getattr(adm, "is_catch_up", False):
        return out
    live_bills = db.query(Bill).filter(
        Bill.bill_type == "admission", Bill.reference_id == admission_id, Bill.status != "cancelled",
    ).count()
    if live_bills:
        return out
    for dep in db.query(AdmissionDeposit).filter(
        AdmissionDeposit.admission_id == admission_id,
        AdmissionDeposit.deposit_number.like(f"{_CU_DEPOSIT_PREFIX}%"),
    ).all():
        out["deposits_deleted"].append(snapshot(dep, _DEPOSIT_FIELDS))
        db.delete(dep)
    db.flush()
    other_cash = db.query(AdmissionDeposit).filter(AdmissionDeposit.admission_id == admission_id).count()
    if other_cash:
        out["admission_kept"] = "admission has deposits not created by catch-up"
        return out

    from app.models.pharmacy import PharmacySale, PharmacySaleItem
    from app.routes.admin_override_inpatient import _admission_delete
    # Financial-only catch-up pharmacy sales (header, no lines, no stock).
    sales_deleted = []
    for sale in db.query(PharmacySale).filter(
        PharmacySale.admission_id == admission_id,
        PharmacySale.patient_address.like("Catch-up%"),
    ).all():
        if db.query(PharmacySaleItem).filter(PharmacySaleItem.sale_id == sale.id).count():
            continue
        sales_deleted.append(sale.id)
        db.delete(sale)
    db.flush()
    out["admission_number"] = adm.admission_number
    result = _admission_delete(db, None, adm)
    out["admission_deleted"] = True
    out["admission_records_deleted"] = result.get("deleted", {})
    out["catch_up_pharmacy_sales_deleted"] = sales_deleted
    return out


# ---------------------------------------------------------------------------
# Payments + refunds on bills (rows in ``payments``)
# ---------------------------------------------------------------------------

class PaymentEdit(OverrideEdit):
    amount: Optional[float] = Field(None, gt=0, description="Magnitude; refunds stay negative")
    payment_method: Optional[str] = Field(None, min_length=1, max_length=50)
    payment_date: Optional[str] = None
    transaction_reference: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = None


def _payment_or_404(db: Session, payment_id: int, user: User):
    row = (
        db.query(Payment, Bill)
        .join(Bill, Payment.bill_id == Bill.id)
        .filter(Payment.id == payment_id, Bill.hospital_id == user.hospital_id)
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Payment not found")
    return row


def _refresh_reversal(db: Session, original: Optional[Payment], user: User) -> None:
    """Re-derive the 'fully reversed' flag on an original payment from its refunds."""
    if original is None:
        return
    db.flush()
    refunded = sum(
        -float(p.amount_paid or 0)
        for p in db.query(Payment).filter(Payment.parent_payment_id == original.id).all()
    )
    if refunded > EPS and refunded >= float(original.amount_paid or 0) - EPS:
        if original.reversed_at is None:
            original.reversed_at = datetime.now()
            original.reversed_by_id = user.id
    else:
        original.reversed_at = None
        original.reversed_by_id = None
        original.reversal_reason = None


@router.put("/payments/{payment_id}")
def admin_edit_payment(
    payment_id: int,
    body: PaymentEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Edit amount / method / date / reference of a bill payment or refund."""
    payment, bill = _payment_or_404(db, payment_id, current_user)
    if (payment.payment_method_name or "") == "credit_note":
        raise HTTPException(status_code=400, detail="This row belongs to a credit note; edit the credit note instead")
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="Nothing to change")
    before = snapshot(payment, _PAYMENT_FIELDS)
    is_refund = float(payment.amount_paid or 0) < 0
    upd = {}
    if body.amount is not None:
        upd["amount_paid"] = -round(body.amount, 2) if is_refund else round(body.amount, 2)
    if "payment_method" in data:
        upd["payment_method_name"] = body.payment_method.strip().lower()
    if "payment_date" in data:
        dt = _parse_dt(body.payment_date, "payment_date")
        if dt is None:
            raise HTTPException(status_code=400, detail="payment_date cannot be blank")
        upd["payment_date"] = dt
    for key in ("transaction_reference", "notes"):
        if key in data:
            upd[key] = data[key]
    diff = apply_changes(payment, upd)
    if is_refund and payment.parent_payment_id:
        _refresh_reversal(db, db.query(Payment).filter(Payment.id == payment.parent_payment_id).first(), current_user)
    elif not is_refund:
        _refresh_reversal(db, payment, current_user)
    net_paid = _recalc_bill_status(db, bill)
    db.commit()
    after = snapshot(payment, _PAYMENT_FIELDS)
    audit_override(
        db, current_user, action="admin_edit", resource_type="Payment", resource_id=payment.id,
        reason=body.reason,
        description=f"Admin edit of payment {payment.payment_number} on bill {bill.bill_number} — {body.reason}",
        before=before, after=after, extra={"changed": diff, "bill_id": bill.id, "bill_status": bill.status},
    )
    return {**after, "bill_status": bill.status, "bill_net_paid": round(net_paid, 2),
            "bill_balance_due": round(max(0.0, float(bill.total_amount or 0) - net_paid), 2)}


@router.delete("/payments/{payment_id}")
def admin_delete_payment(
    payment_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Hard-delete a bill payment (and its refunds) or a single refund row."""
    payment, bill = _payment_or_404(db, payment_id, current_user)
    if (payment.payment_method_name or "") == "credit_note":
        raise HTTPException(status_code=400, detail="This row belongs to a credit note; delete the credit note instead")
    from app.models.inpatient import BillSplit

    doomed = [payment]
    if float(payment.amount_paid or 0) >= 0:
        doomed += db.query(Payment).filter(Payment.parent_payment_id == payment.id).all()
    before = [snapshot(p, _PAYMENT_FIELDS) for p in doomed]
    parent_id = payment.parent_payment_id if float(payment.amount_paid or 0) < 0 else None
    ids = [p.id for p in doomed]
    for split in db.query(BillSplit).filter(BillSplit.payment_id.in_(ids)).all():
        split.payment_id = None
        split.payment_status = "pending"
        split.payment_date = None
    for p in doomed:
        db.delete(p)
    db.flush()
    if parent_id:
        _refresh_reversal(db, db.query(Payment).filter(Payment.id == parent_id).first(), current_user)
    net_paid = _recalc_bill_status(db, bill)
    db.commit()
    audit_override(
        db, current_user, action="admin_delete", resource_type="Payment", resource_id=payment_id,
        reason=body.reason,
        description=f"Admin hard delete of payment(s) {', '.join(b['payment_number'] for b in before)} "
                    f"on bill {bill.bill_number} — {body.reason}",
        before={"payments": before}, extra={"bill_id": bill.id, "bill_status": bill.status},
    )
    return {"deleted": True, "payment_ids": ids, "bill_id": bill.id, "bill_status": bill.status,
            "bill_net_paid": round(net_paid, 2),
            "bill_balance_due": round(max(0.0, float(bill.total_amount or 0) - net_paid), 2)}


# ---------------------------------------------------------------------------
# Service-ledger payments (OPD / lab / pharmacy counter / canteen rows)
# ---------------------------------------------------------------------------

_SP_FIELDS = ("id", "source_type", "source_id", "amount", "payment_method", "payment_date", "reference", "notes")


def _service_source(db: Session, sp: ServicePayment, user: User):
    st = sp.source_type
    if st == _svc_pay.APPOINTMENT:
        obj = db.query(Appointment).join(Patient, Appointment.patient_id == Patient.id).filter(
            Appointment.id == sp.source_id, Patient.hospital_id == user.hospital_id,
        ).first()
    elif st == _svc_pay.LAB_ORDER:
        obj = db.query(PatientLabOrder).join(Patient, PatientLabOrder.patient_id == Patient.id).filter(
            PatientLabOrder.id == sp.source_id, Patient.hospital_id == user.hospital_id,
        ).first()
    elif st == _svc_pay.PHARMACY_SALE:
        from app.models.pharmacy import PharmacySale
        obj = db.query(PharmacySale).filter(
            PharmacySale.id == sp.source_id, PharmacySale.hospital_id == user.hospital_id,
        ).first()
    elif st == _svc_pay.CANTEEN_SALE:
        from app.models.canteen import CanteenSale
        obj = db.query(CanteenSale).filter(
            CanteenSale.id == sp.source_id, CanteenSale.hospital_id == user.hospital_id,
        ).first()
    else:
        obj = None
    if obj is None:
        raise HTTPException(status_code=404, detail="Payment not found")
    return obj


def _service_payment_or_404(db: Session, sp_id: int, user: User):
    sp = db.query(ServicePayment).filter(ServicePayment.id == sp_id).first()
    if sp is None or sp.hospital_id not in (None, user.hospital_id):
        raise HTTPException(status_code=404, detail="Payment not found")
    return sp, _service_source(db, sp, user)


def _recalc_service_source(db: Session, source_type: str, obj) -> dict:
    """Running total on the header = sum of its ledger rows; status re-derived."""
    db.flush()
    rows = _svc_pay.payments_for(db, source_type, [obj.id])
    obj.amount_paid = round(sum(float(r.amount or 0) for r in rows), 2)
    _svc_pay._apply_status(source_type, obj, None, None)
    db.flush()
    return _svc_pay.summary(source_type, obj)


class ServicePaymentEdit(OverrideEdit):
    amount: Optional[float] = Field(None, description="Signed; negative for a refund row")
    payment_method: Optional[str] = Field(None, min_length=1, max_length=50)
    payment_date: Optional[str] = None
    reference: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = Field(None, max_length=500)


@router.put("/service-payments/{payment_id}")
def admin_edit_service_payment(
    payment_id: int,
    body: ServicePaymentEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    sp, obj = _service_payment_or_404(db, payment_id, current_user)
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="Nothing to change")
    before = snapshot(sp, _SP_FIELDS)
    upd = {}
    if body.amount is not None:
        if abs(body.amount) < EPS:
            raise HTTPException(status_code=400, detail="Amount cannot be zero; delete the payment instead")
        upd["amount"] = round(body.amount, 2)
    if "payment_method" in data:
        upd["payment_method"] = body.payment_method.strip().lower()
    if "payment_date" in data:
        dt = _parse_dt(body.payment_date, "payment_date")
        if dt is None:
            raise HTTPException(status_code=400, detail="payment_date cannot be blank")
        upd["payment_date"] = dt
    for key in ("reference", "notes"):
        if key in data:
            upd[key] = data[key]
    diff = apply_changes(sp, upd)
    summary = _recalc_service_source(db, sp.source_type, obj)
    db.commit()
    after = snapshot(sp, _SP_FIELDS)
    audit_override(
        db, current_user, action="admin_edit", resource_type="ServicePayment", resource_id=sp.id,
        reason=body.reason, before=before, after=after,
        extra={"changed": diff, "source": summary},
    )
    return {**after, "source": summary}


@router.delete("/service-payments/{payment_id}")
def admin_delete_service_payment(
    payment_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    sp, obj = _service_payment_or_404(db, payment_id, current_user)
    before = snapshot(sp, _SP_FIELDS)
    source_type = sp.source_type
    db.delete(sp)
    summary = _recalc_service_source(db, source_type, obj)
    db.commit()
    audit_override(
        db, current_user, action="admin_delete", resource_type="ServicePayment", resource_id=payment_id,
        reason=body.reason, before=before, extra={"source": summary},
    )
    return {"deleted": True, "id": payment_id, "source": summary}


# ---------------------------------------------------------------------------
# OPD consultation bills (Appointment rows in the billing ledger)
# ---------------------------------------------------------------------------

_APT_FIELDS = (
    "id", "appointment_number", "doctor_id", "consultation_fee", "registration_fee",
    "discount_amount", "final_amount", "amount_paid", "payment_status", "payment_method",
    "payment_date",
)


class AppointmentBillEdit(OverrideEdit):
    consultation_fee: Optional[float] = Field(None, ge=0)
    registration_fee: Optional[float] = Field(None, ge=0)
    discount_amount: Optional[float] = Field(None, ge=0)
    doctor_id: Optional[int] = None
    payment_method: Optional[str] = Field(None, max_length=50)
    referred_by: Optional[str] = Field(None, max_length=100)


def _appointment_or_404(db: Session, appointment_id: int, user: User) -> Appointment:
    apt = db.query(Appointment).join(Patient, Appointment.patient_id == Patient.id).filter(
        Appointment.id == appointment_id, Patient.hospital_id == user.hospital_id,
    ).first()
    if not apt:
        raise HTTPException(status_code=404, detail="Consultation bill not found")
    return apt


@router.put("/appointment-bills/{appointment_id}")
def admin_edit_appointment_bill(
    appointment_id: int,
    body: AppointmentBillEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Edit fees / discount / doctor on an OPD consultation bill regardless of status."""
    apt = _appointment_or_404(db, appointment_id, current_user)
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="Nothing to change")
    before = snapshot(apt, _APT_FIELDS)
    if "doctor_id" in data:
        doc = db.query(User).filter(User.id == body.doctor_id, User.hospital_id == current_user.hospital_id).first()
        if not doc:
            raise HTTPException(status_code=404, detail="Doctor not found")
    paid_before = _svc_pay.effective_paid(_svc_pay.APPOINTMENT, apt)
    upd = {k: data[k] for k in ("consultation_fee", "registration_fee", "discount_amount",
                                 "doctor_id", "payment_method", "referred_by") if k in data}
    apply_changes(apt, upd)
    subtotal = round(float(apt.consultation_fee or 0) + float(apt.registration_fee or 0), 2)
    discount = round(float(apt.discount_amount or 0), 2)
    if discount > subtotal + EPS:
        raise HTTPException(status_code=400, detail=f"Discount ₹{discount:.2f} exceeds fees ₹{subtotal:.2f}")
    apt.final_amount = round(subtotal - discount, 2)
    if (apt.payment_status or "") in ("paid", "partial", "pending"):
        if apt.amount_paid is None:
            apt.amount_paid = paid_before
        apt.payment_status = _svc_pay.derive_status(apt.final_amount, apt.amount_paid)
    db.commit()
    after = snapshot(apt, _APT_FIELDS)
    audit_override(
        db, current_user, action="admin_edit", resource_type="AppointmentBill", resource_id=apt.id,
        reason=body.reason, before=before, after=after,
    )
    return {**after, **_svc_pay.summary(_svc_pay.APPOINTMENT, apt)}


@router.delete("/appointment-bills/{appointment_id}")
def admin_delete_appointment_bill(
    appointment_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Purge an OPD consultation bill from the ledger without cancelling first.

    The appointment (clinical record) stays; its service-ledger payments are
    hard-deleted and it is marked ``payment_status='deleted'`` — the same
    purge the existing cancelled-bill delete uses. A catch-up consultation
    (CU bill) is deleted as a whole bill.
    """
    apt = _appointment_or_404(db, appointment_id, current_user)
    cu_bill = db.query(Bill).filter(
        Bill.bill_type == "consultation", Bill.reference_id == apt.id, Bill.bill_number.like("CU-%"),
        Bill.hospital_id == current_user.hospital_id,
    ).first()
    if cu_bill is not None:
        return admin_delete_bill(cu_bill.id, body, current_user, db)
    before = snapshot(apt, _APT_FIELDS)
    pays = _svc_pay.payments_for(db, _svc_pay.APPOINTMENT, [apt.id])
    pay_snap = [snapshot(p, _SP_FIELDS) for p in pays]
    for p in pays:
        db.delete(p)
    apt.payment_status = "deleted"
    apt.amount_paid = 0.0
    db.commit()
    audit_override(
        db, current_user, action="admin_delete", resource_type="AppointmentBill", resource_id=apt.id,
        reason=body.reason, before={**before, "payments": pay_snap},
    )
    return {"deleted": True, "appointment_id": apt.id, "payments_deleted": len(pay_snap)}


# ---------------------------------------------------------------------------
# Canteen counter sales (CAN rows in the billing ledger)
# ---------------------------------------------------------------------------

@router.delete("/canteen-sales/{sale_id}")
def admin_delete_canteen_sale(
    sale_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Hard-delete a canteen counter sale with its lines and receipts."""
    from app.models.canteen import CanteenSale, CanteenSaleItem
    sale = db.query(CanteenSale).filter(
        CanteenSale.id == sale_id, CanteenSale.hospital_id == current_user.hospital_id,
    ).first()
    if not sale:
        raise HTTPException(status_code=404, detail="Canteen sale not found")
    before = snapshot(sale, ("id", "sale_number", "sale_date", "status", "grand_total", "amount_paid", "payment_type"))
    linked = db.query(Bill).filter(
        Bill.bill_type == "canteen", Bill.reference_id == sale.id,
        Bill.hospital_id == current_user.hospital_id,
    ).all()
    from app.routes.hospital_admin import _hard_delete_bill_row
    for b in linked:
        _release_bill_sources(db, b)
        _hard_delete_bill_row(db, b)
    db.query(ServicePayment).filter(
        ServicePayment.source_type == _svc_pay.CANTEEN_SALE, ServicePayment.source_id == sale.id,
    ).delete(synchronize_session=False)
    db.query(CanteenSaleItem).filter(CanteenSaleItem.sale_id == sale.id).delete(synchronize_session=False)
    db.delete(sale)
    db.commit()
    audit_override(
        db, current_user, action="admin_delete", resource_type="CanteenSale", resource_id=sale_id,
        reason=body.reason, before=before, extra={"linked_bill_ids": [b.id for b in linked]},
    )
    return {"deleted": True, "sale_id": sale_id}


# ---------------------------------------------------------------------------
# Credit notes
# ---------------------------------------------------------------------------

class CreditNoteItemIn(BaseModel):
    item_name: str = Field(..., min_length=1, max_length=200)
    item_code: Optional[str] = None
    quantity: float = Field(1, gt=0)
    unit_price: float = Field(..., gt=0)


class CreditNoteEdit(OverrideEdit):
    items: Optional[List[CreditNoteItemIn]] = Field(None, min_length=1)
    bill_date: Optional[str] = None
    notes: Optional[str] = None


def _credit_note_or_404(db: Session, cn_id: int, user: User) -> Bill:
    cn = _bill_or_404(db, cn_id, user)
    if (cn.bill_type or "") != "credit_note":
        raise HTTPException(status_code=404, detail="Credit note not found")
    return cn


def _credit_note_payment(db: Session, cn: Bill) -> Optional[Payment]:
    """The 'credit_note' Payment the issue route posted on the parent bill."""
    if not cn.parent_bill_id:
        return None
    rows = db.query(Payment).filter(
        Payment.bill_id == cn.parent_bill_id, Payment.payment_method_name == "credit_note",
    ).all()
    tag = f"Credit note {cn.bill_number}"
    for p in rows:
        if (p.notes or "").startswith(tag):
            return p
    return None


def _cn_dict(db: Session, cn: Bill) -> dict:
    return {
        **snapshot(cn, ("id", "bill_number", "parent_bill_id", "total_amount", "bill_date", "notes")),
        "amount": round(abs(float(cn.total_amount or 0)), 2),
        "items": _items_snapshot(db, cn.id),
    }


@router.get("/bills/{bill_id}/credit-notes")
def admin_list_credit_notes(
    bill_id: int,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    bill = _bill_or_404(db, bill_id, current_user)
    cns = db.query(Bill).filter(Bill.parent_bill_id == bill.id, Bill.bill_type == "credit_note").order_by(Bill.id).all()
    return [_cn_dict(db, cn) for cn in cns]


@router.put("/credit-notes/{cn_id}")
def admin_edit_credit_note(
    cn_id: int,
    body: CreditNoteEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Replace a credit note's lines; its offset on the original bill follows."""
    cn = _credit_note_or_404(db, cn_id, current_user)
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="Nothing to change")
    before = _cn_dict(db, cn)
    if "bill_date" in data:
        dt = _parse_dt(body.bill_date, "bill_date")
        if dt is None:
            raise HTTPException(status_code=400, detail="bill_date cannot be blank")
        cn.bill_date = dt
    if "notes" in data:
        cn.notes = body.notes
    if body.items is not None:
        db.query(BillItem).filter(BillItem.bill_id == cn.id).delete(synchronize_session=False)
        total = 0.0
        for it in body.items:
            line = round(it.quantity * it.unit_price, 2)
            total += line
            db.add(BillItem(
                bill_id=cn.id, item_type="credit", item_name=it.item_name, item_code=it.item_code,
                quantity=it.quantity, unit_price=it.unit_price, total_price=line,
            ))
        total = round(total, 2)
        cn.subtotal = -total
        cn.total_amount = -total
        pay = _credit_note_payment(db, cn)
        if pay is not None:
            pay.amount_paid = total
    parent = db.query(Bill).filter(Bill.id == cn.parent_bill_id).first() if cn.parent_bill_id else None
    if parent is not None:
        _recalc_bill_status(db, parent)
    db.commit()
    after = _cn_dict(db, cn)
    audit_override(
        db, current_user, action="admin_edit", resource_type="CreditNote", resource_id=cn.id,
        reason=body.reason, before=before, after=after,
        extra={"parent_bill_id": cn.parent_bill_id, "parent_status": parent.status if parent else None},
    )
    return {**after, "parent_bill_status": parent.status if parent else None}


def _delete_credit_note(db: Session, cn: Bill, user: User, reason: str) -> dict:
    before = _cn_dict(db, cn)
    pay = _credit_note_payment(db, cn)
    if pay is not None:
        db.delete(pay)
    parent = db.query(Bill).filter(Bill.id == cn.parent_bill_id).first() if cn.parent_bill_id else None
    db.query(BillItem).filter(BillItem.bill_id == cn.id).delete(synchronize_session=False)
    cn_id = cn.id
    db.delete(cn)
    db.flush()
    if parent is not None:
        _recalc_bill_status(db, parent)
    db.commit()
    audit_override(
        db, user, action="admin_delete", resource_type="CreditNote", resource_id=cn_id,
        reason=reason, before=before,
        extra={"parent_bill_id": before.get("parent_bill_id"), "parent_status": parent.status if parent else None},
    )
    return {"deleted": True, "credit_note_id": cn_id, "parent_bill_status": parent.status if parent else None}


@router.delete("/credit-notes/{cn_id}")
def admin_delete_credit_note(
    cn_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Hard-delete a credit note and reverse its offset on the original bill."""
    cn = _credit_note_or_404(db, cn_id, current_user)
    return _delete_credit_note(db, cn, current_user, body.reason)


# ---------------------------------------------------------------------------
# Insurance receivables + receipts
# ---------------------------------------------------------------------------

_RCPT_FIELDS = ("id", "receivable_id", "amount", "payment_method", "payment_date", "reference", "notes", "voided_at")
_RECV_FIELDS = ("id", "bill_id", "payer_name", "approval_reference", "approved_amount", "status")


def _receivable_or_404(db: Session, rec_id: int, user: User) -> InsuranceReceivable:
    rec = db.query(InsuranceReceivable).filter(
        InsuranceReceivable.id == rec_id, InsuranceReceivable.hospital_id == user.hospital_id,
    ).first()
    if not rec:
        raise HTTPException(status_code=404, detail="Insurance receivable not found")
    return rec


def _receipt_or_404(db: Session, receipt_id: int, user: User):
    row = (
        db.query(InsuranceReceipt, InsuranceReceivable)
        .join(InsuranceReceivable, InsuranceReceipt.receivable_id == InsuranceReceivable.id)
        .filter(InsuranceReceipt.id == receipt_id, InsuranceReceivable.hospital_id == user.hospital_id)
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Insurance receipt not found")
    return row


def _refresh_receivable(db: Session, rec: InsuranceReceivable) -> None:
    from app.services.insurance_receivables import _refresh
    if rec.status != "cancelled":
        _refresh(db, rec)


class InsuranceReceiptEdit(OverrideEdit):
    amount: Optional[float] = Field(None, gt=0)
    payment_method: Optional[str] = Field(None, max_length=30)
    payment_date: Optional[str] = None
    reference: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = Field(None, max_length=500)
    restore: Optional[bool] = Field(None, description="true un-voids a voided receipt")


@router.put("/insurance-receipts/{receipt_id}")
def admin_edit_insurance_receipt(
    receipt_id: int,
    body: InsuranceReceiptEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    receipt, rec = _receipt_or_404(db, receipt_id, current_user)
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="Nothing to change")
    from app.services.insurance_receivables import PAYMENT_METHODS
    before = snapshot(receipt, _RCPT_FIELDS)
    upd = {}
    if body.amount is not None:
        upd["amount"] = round(body.amount, 2)
    if "payment_method" in data:
        method = (body.payment_method or "").strip().lower()
        if method not in PAYMENT_METHODS:
            raise HTTPException(status_code=400, detail="Choose how the insurer paid")
        upd["payment_method"] = method
    if "payment_date" in data:
        dt = _parse_dt(body.payment_date, "payment_date")
        if dt is None:
            raise HTTPException(status_code=400, detail="payment_date cannot be blank")
        upd["payment_date"] = dt
    for key in ("reference", "notes"):
        if key in data:
            upd[key] = data[key]
    if body.restore:
        upd.update({"voided_at": None, "voided_by_id": None, "void_reason": None})
    apply_changes(receipt, upd)
    db.flush()
    _refresh_receivable(db, rec)
    db.commit()
    after = snapshot(receipt, _RCPT_FIELDS)
    audit_override(
        db, current_user, action="admin_edit", resource_type="InsuranceReceipt", resource_id=receipt.id,
        reason=body.reason, before=before, after=after, extra={"receivable_status": rec.status},
    )
    return {**after, "receivable_status": rec.status}


@router.delete("/insurance-receipts/{receipt_id}")
def admin_delete_insurance_receipt(
    receipt_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    receipt, rec = _receipt_or_404(db, receipt_id, current_user)
    before = snapshot(receipt, _RCPT_FIELDS)
    db.delete(receipt)
    db.flush()
    _refresh_receivable(db, rec)
    db.commit()
    audit_override(
        db, current_user, action="admin_delete", resource_type="InsuranceReceipt", resource_id=receipt_id,
        reason=body.reason, before=before, extra={"receivable_status": rec.status},
    )
    return {"deleted": True, "id": receipt_id, "receivable_status": rec.status}


class InsuranceReceivableEdit(OverrideEdit):
    payer_name: Optional[str] = Field(None, min_length=1, max_length=200)
    approval_reference: Optional[str] = Field(None, max_length=100)
    approved_amount: Optional[float] = Field(None, ge=0)


@router.put("/insurance-receivables/{receivable_id}")
def admin_edit_insurance_receivable(
    receivable_id: int,
    body: InsuranceReceivableEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    rec = _receivable_or_404(db, receivable_id, current_user)
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="Nothing to change")
    before = snapshot(rec, _RECV_FIELDS)
    bill = db.query(Bill).filter(Bill.id == rec.bill_id).first()
    share_before = bill.payer_share_amount if bill is not None else None
    if "approved_amount" in data:
        amount = round(float(data["approved_amount"] or 0), 2)
        if amount <= EPS:
            raise HTTPException(
                status_code=400,
                detail="Approved amount must be above zero; delete the receivable to move the amount to the patient",
            )
        if bill is not None and amount > round(float(bill.total_amount or 0), 2) + EPS:
            raise HTTPException(
                status_code=400,
                detail=f"Approved amount cannot exceed the bill total ₹{float(bill.total_amount or 0):.2f}",
            )
        data["approved_amount"] = amount
    apply_changes(rec, data)
    db.flush()
    _refresh_receivable(db, rec)
    if "approved_amount" in data and bill is not None:
        # The receivable is the outstanding side of the bill's locked payer
        # share: keep them equal so the patient portion follows.
        bill.payer_share_amount = rec.approved_amount
        if rec.approval_reference:
            bill.payer_approval_ref = rec.approval_reference
        _reconcile_receivable_bill(db, bill)
    db.commit()
    after = snapshot(rec, _RECV_FIELDS)
    extra = None
    if bill is not None and "approved_amount" in data:
        extra = {"bill_id": bill.id, "bill_payer_share_before": share_before,
                 "bill_payer_share_after": bill.payer_share_amount, "bill_status": bill.status}
    audit_override(
        db, current_user, action="admin_edit", resource_type="InsuranceReceivable", resource_id=rec.id,
        reason=body.reason, before=before, after=after, extra=extra,
    )
    return {**after, "bill_status": bill.status if bill is not None else None,
            "bill_payer_share_amount": bill.payer_share_amount if bill is not None else None}


@router.delete("/insurance-receivables/{receivable_id}")
def admin_delete_insurance_receivable(
    receivable_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Hard-delete a receivable and all of its receipts, and drop the
    insurer claim from its bill so the whole amount becomes patient payable.

    The bill's locked payer share is set to 0 (so the ``sync_missing``
    backfill does not re-create the receivable) and the admission's active
    scheme approvals are voided (so the live-approval fallback in the
    admission balance, and any later re-lock of the payer share, also see no
    insurer share). Bill statuses are then reconciled from patient cash.
    """
    rec = _receivable_or_404(db, receivable_id, current_user)
    before = snapshot(rec, _RECV_FIELDS)
    receipts = db.query(InsuranceReceipt).filter(InsuranceReceipt.receivable_id == rec.id).all()
    before["receipts"] = [snapshot(r, _RCPT_FIELDS) for r in receipts]
    for r in receipts:
        db.delete(r)
    bill = db.query(Bill).filter(Bill.id == rec.bill_id).first()
    admission_id = rec.admission_id
    db.delete(rec)
    db.flush()
    cleared = _clear_insurer_claim(db, bill, admission_id, current_user, body.reason)
    db.commit()
    audit_override(
        db, current_user, action="admin_delete", resource_type="InsuranceReceivable", resource_id=receivable_id,
        reason=body.reason, before=before, extra={"cleared_claim": cleared},
    )
    return {"deleted": True, "id": receivable_id, "receipts_deleted": len(receipts), **cleared}


def _reconcile_receivable_bill(db: Session, bill: Bill) -> None:
    """Re-derive bill status after its payer share changed (existing helpers)."""
    db.flush()
    if (bill.bill_type or "") == "admission" and bill.reference_id:
        from app.routes.inpatient import reconcile_admission_bill_statuses
        reconcile_admission_bill_statuses(db, bill.reference_id)
    else:
        _recalc_bill_status(db, bill)
    db.flush()


def _clear_insurer_claim(db: Session, bill: Optional[Bill], admission_id: Optional[int],
                         user: User, reason: str) -> dict:
    """Move a deleted receivable's amount to the patient: payer share 0 on the
    bill, the admission's active scheme approvals voided, bill statuses
    reconciled. A receivable of a cancelled bill is plain cleanup."""
    from app.models.inpatient import Admission, AdmissionSchemeApproval
    out = {"bill_id": bill.id if bill is not None else None, "cleared_payer_share": 0.0,
           "voided_scheme_approvals": [], "bill_status_before": bill.status if bill is not None else None,
           "bill_status": bill.status if bill is not None else None}
    if bill is None or (bill.status or "") == "cancelled":
        return out
    out["cleared_payer_share"] = round(float(bill.payer_share_amount or 0), 2)
    out["cleared_payer_approval_ref"] = bill.payer_approval_ref
    out["cleared_payer_approval_status"] = bill.payer_approval_status
    bill.payer_share_amount = 0.0
    bill.payer_approval_status = None
    bill.payer_approval_ref = None
    if (bill.bill_type or "") == "admission" and bill.reference_id:
        admission_id = bill.reference_id

    adm = db.query(Admission).filter(Admission.id == admission_id).first() if admission_id else None
    if adm is not None:
        now = datetime.now()
        for row in db.query(AdmissionSchemeApproval).filter(
            AdmissionSchemeApproval.admission_id == adm.id,
            AdmissionSchemeApproval.status == "approved",
        ).all():
            row.status = "voided"
            row.voided_at = now
            row.voided_by_id = user.id
            row.void_reason = f"Insurance receivable deleted by admin: {reason}"
            out["voided_scheme_approvals"].append({"id": row.id, "amount": round(float(row.amount or 0), 2),
                                                   "approval_reference": row.approval_reference})
        out["admission_scheme_approval_amount_before"] = adm.scheme_approval_amount
        # Legacy single-field approvals have no ledger row; clearing the
        # amount keeps the live fallback / legacy re-seed from restoring it.
        adm.scheme_approval_amount = None

    _reconcile_receivable_bill(db, bill)
    out["bill_status"] = bill.status
    if (bill.bill_type or "") == "admission":
        from app.routes.inpatient import effective_bill_paid
        paid = effective_bill_paid(db, bill)
    else:
        from app.routes.hospital_admin import _bill_net_paid
        paid = _bill_net_paid(bill, db)
    out["patient_payable"] = round(float(bill.total_amount or 0), 2)
    out["patient_balance_due"] = round(max(0.0, float(bill.total_amount or 0) - paid), 2)
    return out


# ---------------------------------------------------------------------------
# Front-desk expenses + categories
# ---------------------------------------------------------------------------

_EXP_FIELDS = ("id", "expense_date", "amount", "category_id", "category", "description",
               "payment_method", "voided_at")


class ExpenseEdit(OverrideEdit):
    expense_date: Optional[str] = None
    amount: Optional[float] = Field(None, gt=0, le=10_000_000)
    category_id: Optional[int] = None
    category: Optional[str] = Field(None, max_length=80)
    description: Optional[str] = Field(None, min_length=1, max_length=300)
    payment_method: Optional[str] = Field(None, max_length=30)
    restore: Optional[bool] = Field(None, description="true un-voids a removed expense")


def _expense_or_404(db: Session, expense_id: int, user: User) -> FrontDeskExpense:
    row = db.query(FrontDeskExpense).filter(
        FrontDeskExpense.id == expense_id, FrontDeskExpense.hospital_id == user.hospital_id,
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Expense not found")
    return row


@router.put("/expenses/{expense_id}")
def admin_edit_expense(
    expense_id: int,
    body: ExpenseEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    from app.services.front_desk_expenses import PAYMENT_METHODS, get_or_create_category
    row = _expense_or_404(db, expense_id, current_user)
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="Nothing to change")
    before = snapshot(row, _EXP_FIELDS)
    upd = {}
    if "expense_date" in data:
        day = _parse_day(body.expense_date, "expense_date")
        if day is None:
            raise HTTPException(status_code=400, detail="expense_date cannot be blank")
        upd["expense_date"] = day
    if body.amount is not None:
        upd["amount"] = round(body.amount, 2)
    if "description" in data:
        upd["description"] = body.description.strip()
    if "payment_method" in data:
        method = (body.payment_method or "").strip().lower().replace(" ", "_").replace("-", "_")
        if method not in dict(PAYMENT_METHODS):
            raise HTTPException(status_code=400, detail="Choose how this expense was paid")
        upd["payment_method"] = method
    if body.category_id is not None:
        cat = db.query(FrontDeskExpenseCategory).filter(
            FrontDeskExpenseCategory.id == body.category_id,
            FrontDeskExpenseCategory.hospital_id == current_user.hospital_id,
        ).first()
        if not cat:
            raise HTTPException(status_code=400, detail="Choose a category from the list")
        upd["category_id"], upd["category"] = cat.id, cat.name
    elif (body.category or "").strip():
        try:
            cat, _ = get_or_create_category(db, current_user.hospital_id, current_user.id, body.category)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        upd["category_id"], upd["category"] = cat.id, cat.name
    if body.restore:
        upd.update({"voided_at": None, "voided_by_id": None, "void_reason": None})
    apply_changes(row, upd)
    db.commit()
    after = snapshot(row, _EXP_FIELDS)
    audit_override(
        db, current_user, action="admin_edit", resource_type="FrontDeskExpense", resource_id=row.id,
        reason=body.reason, before=before, after=after,
    )
    return after


@router.delete("/expenses/{expense_id}")
def admin_delete_expense(
    expense_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    row = _expense_or_404(db, expense_id, current_user)
    before = snapshot(row, _EXP_FIELDS)
    db.delete(row)
    db.commit()
    audit_override(
        db, current_user, action="admin_delete", resource_type="FrontDeskExpense", resource_id=expense_id,
        reason=body.reason, before=before,
    )
    return {"deleted": True, "id": expense_id}


class ExpenseCategoryEdit(OverrideEdit):
    name: str = Field(..., min_length=2, max_length=80)


def _category_or_404(db: Session, cat_id: int, user: User) -> FrontDeskExpenseCategory:
    cat = db.query(FrontDeskExpenseCategory).filter(
        FrontDeskExpenseCategory.id == cat_id, FrontDeskExpenseCategory.hospital_id == user.hospital_id,
    ).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Expense category not found")
    return cat


@router.put("/expense-categories/{category_id}")
def admin_edit_expense_category(
    category_id: int,
    body: ExpenseCategoryEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Rename a category; expenses filed under it carry the new name."""
    from app.services.front_desk_expenses import split_category_name
    cat = _category_or_404(db, category_id, current_user)
    try:
        name, key = split_category_name(body.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    clash = db.query(FrontDeskExpenseCategory).filter(
        FrontDeskExpenseCategory.hospital_id == current_user.hospital_id,
        FrontDeskExpenseCategory.name_key == key,
        FrontDeskExpenseCategory.id != cat.id,
    ).first()
    if clash:
        raise HTTPException(status_code=409, detail="Another category already has this name")
    before = snapshot(cat, ("id", "name"))
    cat.name, cat.name_key = name, key
    moved = db.query(FrontDeskExpense).filter(FrontDeskExpense.category_id == cat.id).update(
        {FrontDeskExpense.category: name}, synchronize_session=False,
    )
    db.commit()
    after = snapshot(cat, ("id", "name"))
    audit_override(
        db, current_user, action="admin_edit", resource_type="FrontDeskExpenseCategory", resource_id=cat.id,
        reason=body.reason, before=before, after=after, extra={"expenses_renamed": moved},
    )
    return {**after, "expenses_renamed": moved}


@router.delete("/expense-categories/{category_id}")
def admin_delete_expense_category(
    category_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Delete a category. Expenses keep their amount and category text."""
    cat = _category_or_404(db, category_id, current_user)
    before = snapshot(cat, ("id", "name"))
    detached = db.query(FrontDeskExpense).filter(FrontDeskExpense.category_id == cat.id).update(
        {FrontDeskExpense.category_id: None}, synchronize_session=False,
    )
    db.delete(cat)
    db.commit()
    audit_override(
        db, current_user, action="admin_delete", resource_type="FrontDeskExpenseCategory",
        resource_id=category_id, reason=body.reason, before=before, extra={"expenses_detached": detached},
    )
    return {"deleted": True, "id": category_id, "expenses_detached": detached}
