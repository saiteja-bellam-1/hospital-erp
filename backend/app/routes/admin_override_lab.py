"""Super Admin / Hospital Admin edit + hard-delete overrides — lab.

Mounted at /api/admin-override/lab. See app/utils/admin_override.py for the
contract (admin-only, mandatory reason, hard delete, recalculate, audit).

Entities
--------
* ``orders/{id}``                 any PatientLabOrder (doctor, reception,
                                  package, catch-up, receive-in, inpatient)
* ``package-bookings/{booking}``  every order sharing ``package_booking_id``
* ``reports/{id}``                LabReport (results), incl. verified reports
* ``bill-payments/{id}``          one lab-bill receipt (ServicePayment rows of
                                  one collection, split across the group)
* ``bills/{group_id}``            a lab bill group (``lab_bill_group_id``)
* ``partners/{id}``               LabPartner
* ``partner-settlements/{order}`` the settlement stamped on a partner order

Recalculation
-------------
Lab orders cache ``amount_paid`` / ``payment_status`` from the
``service_payments`` ledger; we rebuild both from the remaining ledger rows.
The day-wise collection report (``collection_by_method``) reads ledger rows,
central ``payments`` rows and order fields live, so changing those rows is
enough for it. Catch-up lab bills also own a central ``Bill`` + ``Payment``
(that is what the collection report counts for them); those are rebuilt from
the remaining orders. Orders already consumed by an admission bill
(``inpatient_bill_id``) have their bill line updated/removed and the admission
bill header + status recomputed (paid amount from inpatient's
``effective_bill_paid``).

Lab PDFs (bills, reports) are generated on the fly, so there are no files on
disk to remove. Rate cards are fixed (Rate A / Rate B, seeded, never created
by users), so there is no rate-card delete.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from config.database import get_db
from app.models.billing import Bill, BillItem, Payment, ServicePayment
from app.models.inpatient import CriticalLabAlert
from app.models.lab import (
    LabPartner, LabRateCard, LabReport, LabTest, PatientLabOrder,
)
from app.models.patient import Patient
from app.models.user import User
from app.services import service_payments as sp
from app.utils.admin_override import (
    OverrideEdit, OverrideReason, apply_changes, audit_override, changes,
    require_admin_override, snapshot,
)

router = APIRouter()

_PAY_METHOD = "^(cash|card|upi|cheque|online|insurance|bank_transfer)$"


# ---------------------------------------------------------------------------
# Loaders
# ---------------------------------------------------------------------------

def _order_q(db: Session, user: User):
    return db.query(PatientLabOrder).join(Patient, Patient.id == PatientLabOrder.patient_id).filter(
        Patient.hospital_id == user.hospital_id,
    )


def _load_order(db: Session, order_id: int, user: User) -> PatientLabOrder:
    order = _order_q(db, user).filter(PatientLabOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Lab order not found")
    return order


def _load_report(db: Session, report_id: int, user: User) -> LabReport:
    report = (
        db.query(LabReport)
        .join(PatientLabOrder, PatientLabOrder.id == LabReport.order_id)
        .join(Patient, Patient.id == PatientLabOrder.patient_id)
        .filter(LabReport.id == report_id, Patient.hospital_id == user.hospital_id)
        .first()
    )
    if not report:
        raise HTTPException(status_code=404, detail="Lab report not found")
    return report


def _group_orders(db: Session, group_id: str, user: User) -> List[PatientLabOrder]:
    orders = (
        _order_q(db, user)
        .filter(PatientLabOrder.lab_bill_group_id == group_id)
        .order_by(PatientLabOrder.id.asc())
        .all()
    )
    if not orders:
        raise HTTPException(status_code=404, detail="Lab bill not found")
    return orders


def _load_partner(db: Session, partner_id: int, user: User) -> LabPartner:
    partner = db.query(LabPartner).filter(
        LabPartner.id == partner_id, LabPartner.hospital_id == user.hospital_id,
    ).first()
    if not partner:
        raise HTTPException(status_code=404, detail="Partner lab not found")
    return partner


def _order_response(order: PatientLabOrder, db: Session) -> dict:
    from app.routes.lab import _build_order_response
    return _build_order_response(order, db)


# ---------------------------------------------------------------------------
# Recalculation helpers
# ---------------------------------------------------------------------------

def _recalc_order_payment(db: Session, order: PatientLabOrder) -> None:
    """Rebuild amount_paid / payment_status from the service_payments ledger.

    Legacy rows (amount_paid NULL, no ledger rows) keep their status-derived
    paid amount, which follows the (possibly edited) order total.
    """
    db.flush()
    rows = sp.payments_for(db, sp.LAB_ORDER, [order.id])
    if order.amount_paid is None and not rows:
        return
    paid = round(sum(float(r.amount or 0) for r in rows), 2)
    order.amount_paid = paid
    if (order.payment_status or "") not in sp._CLOSED_STATUSES:
        order.payment_status = sp.derive_status(sp.total_for(sp.LAB_ORDER, order), paid)
    if rows:
        last = rows[-1]
        order.payment_date = last.payment_date
        order.payment_method = last.payment_method
    else:
        order.payment_date = None


def _rebalance_group(db: Session, group_id: Optional[str]) -> None:
    """Move money an order no longer needs (its total went down) onto orders of
    the same bill that still owe, keeping each receipt's date/method/reference.
    The bill-level paid amount is unchanged; only the per-order split moves."""
    if not group_id:
        return
    db.flush()
    orders = (
        db.query(PatientLabOrder)
        .filter(PatientLabOrder.lab_bill_group_id == group_id)
        .order_by(PatientLabOrder.id.asc())
        .all()
    )
    payable = [o for o in orders if (o.bill_to or "patient") == "patient"
               and (o.payment_status or "") not in sp._CLOSED_STATUSES]
    rows_by = {o.id: sp.payments_for(db, sp.LAB_ORDER, [o.id]) for o in payable}
    paid = {o.id: round(sum(float(r.amount or 0) for r in rows_by[o.id]), 2) for o in payable}
    net = {o.id: sp.total_for(sp.LAB_ORDER, o) for o in payable}
    for src in payable:
        excess = round(paid[src.id] - net[src.id], 2)
        for dst in payable:
            if excess <= sp.EPS:
                break
            due = round(net[dst.id] - paid[dst.id], 2)
            if dst.id == src.id or due <= sp.EPS:
                continue
            move = min(excess, due)
            left = move
            for r in reversed(rows_by[src.id]):
                if left <= sp.EPS:
                    break
                take = round(min(float(r.amount or 0), left), 2)
                if take <= sp.EPS:
                    continue
                r.amount = round(float(r.amount) - take, 2)
                new_row = ServicePayment(
                    hospital_id=r.hospital_id, source_type=sp.LAB_ORDER, source_id=dst.id,
                    amount=take, payment_method=r.payment_method, payment_date=r.payment_date,
                    reference=r.reference, notes=r.notes, received_by_id=r.received_by_id,
                )
                db.add(new_row)
                rows_by[dst.id].append(new_row)
                left = round(left - take, 2)
            moved = round(move - left, 2)
            paid[src.id] = round(paid[src.id] - moved, 2)
            paid[dst.id] = round(paid[dst.id] + moved, 2)
            excess = round(excess - moved, 2)
        for r in rows_by[src.id]:
            if float(r.amount or 0) <= sp.EPS:
                db.delete(r)
    db.flush()
    for o in payable:
        _recalc_order_payment(db, o)


def _bill_net_paid(db: Session, bill: Bill) -> float:
    from app.routes.hospital_admin import _bill_net_paid as _np
    return _np(bill, db)


def _recompute_bill_header(db: Session, bill: Bill) -> None:
    """Subtotal from items, keep discount (clamped) and tax rate, refresh status."""
    db.flush()
    items = db.query(BillItem).filter(BillItem.bill_id == bill.id).all()
    old_sub = float(bill.subtotal or 0)
    old_disc = float(bill.discount_amount or 0)
    old_after = max(old_sub - old_disc, 0.0)
    tax_rate = (float(bill.tax_amount or 0) / old_after) if old_after > 0.005 else 0.0
    new_sub = round(sum(float(i.total_price or 0) for i in items), 2)
    disc = min(old_disc, new_sub)
    after = max(new_sub - disc, 0.0)
    bill.subtotal = new_sub
    bill.discount_amount = round(disc, 2)
    bill.tax_amount = round(after * tax_rate, 2)
    bill.total_amount = round(after + bill.tax_amount, 2)
    db.flush()
    from app.routes.hospital_admin import _recompute_bill_status
    _recompute_bill_status(bill, _bill_net_paid(db, bill))


def _admission_bill_item(db: Session, bill_id: int, order_number: str,
                         order_id: Optional[int] = None) -> Optional[BillItem]:
    """Lab line on an admission bill: exact ('lab_order', order_id) pointer,
    else (bills from before source linkage) the unstamped lab line whose name
    carries the order number."""
    from app.services.admission_bill_lines import find_source_line
    return find_source_line(
        db, bill_id, "lab_order", order_id, item_type="lab_test",
        name_contains=f"({order_number})" if order_number else None,
    )


def _sync_admission_bill(db: Session, bill_id: Optional[int], order_number: str,
                         *, order_id: Optional[int] = None,
                         new_amount: Optional[float] = None, delete: bool = False,
                         new_label: Optional[str] = None) -> Optional[int]:
    """Update / drop the lab line on the admission bill that consumed an order."""
    if not bill_id:
        return None
    bill = db.query(Bill).filter(Bill.id == bill_id).first()
    if not bill:
        return None
    item = _admission_bill_item(db, bill.id, order_number, order_id)
    if item is not None:
        if delete:
            db.delete(item)
        else:
            if new_amount is not None:
                qty = float(item.quantity or 1) or 1.0
                item.unit_price = round(float(new_amount) / qty, 2)
                item.total_price = round(float(new_amount), 2)
            if new_label:
                item.item_name = new_label
    _recompute_bill_header(db, bill)
    return bill.id


def _catch_up_bill(db: Session, hospital_id: int, order_ids: List[int]) -> Optional[Bill]:
    ids = [i for i in order_ids if i is not None]
    if not ids:
        return None
    return db.query(Bill).filter(
        Bill.hospital_id == hospital_id,
        Bill.bill_type == "lab",
        Bill.reference_id.in_(ids),
    ).order_by(Bill.id.asc()).first()


def _delete_central_bill(db: Session, bill: Bill) -> None:
    db.query(Payment).filter(Payment.bill_id == bill.id).delete(synchronize_session=False)
    db.query(BillItem).filter(BillItem.bill_id == bill.id).delete(synchronize_session=False)
    db.delete(bill)


def _sync_catch_up_bill(db: Session, hospital_id: int, group_id: Optional[str],
                        order_ids: List[int]) -> Optional[dict]:
    """Rebuild the central Bill (+ its Payment) behind a catch-up lab group.

    ``order_ids`` must include ids that were just deleted so the bill (whose
    ``reference_id`` is the group's first order) can still be found.
    """
    bill = _catch_up_bill(db, hospital_id, order_ids)
    if bill is None:
        return None
    db.flush()
    remaining = []
    if group_id:
        remaining = (
            db.query(PatientLabOrder)
            .filter(PatientLabOrder.lab_bill_group_id == group_id)
            .order_by(PatientLabOrder.id.asc())
            .all()
        )
    if not remaining:
        bid = bill.id
        _delete_central_bill(db, bill)
        return {"bill_id": bid, "deleted": True}
    old_total = float(bill.total_amount or 0)
    db.query(BillItem).filter(BillItem.bill_id == bill.id).delete(synchronize_session=False)
    for o in remaining:
        test = db.query(LabTest).filter(LabTest.id == o.test_id).first()
        net = sp.total_for(sp.LAB_ORDER, o)
        db.add(BillItem(
            bill_id=bill.id, item_type="lab_test",
            item_name=test.name if test else o.order_number,
            item_code=test.test_code if test else None,
            quantity=1, unit_price=net, total_price=net,
        ))
    bill.reference_id = remaining[0].id
    bill.discount_amount = 0.0
    bill.tax_amount = 0.0
    db.flush()
    new_sub = round(sum(sp.total_for(sp.LAB_ORDER, o) for o in remaining), 2)
    bill.subtotal = new_sub
    bill.total_amount = new_sub
    # Catch-up bills are fully paid by one Payment: keep it equal to the total.
    pays = db.query(Payment).filter(Payment.bill_id == bill.id).order_by(Payment.id.asc()).all()
    if len(pays) == 1 and abs(float(pays[0].amount_paid or 0) - old_total) <= sp.EPS:
        pays[0].amount_paid = new_sub
    db.flush()
    from app.routes.hospital_admin import _recompute_bill_status
    _recompute_bill_status(bill, _bill_net_paid(db, bill))
    return {"bill_id": bill.id, "deleted": False, "total": new_sub}


def _hard_delete_order(db: Session, order: PatientLabOrder) -> dict:
    """Delete one order + its report, alerts and ledger rows. No commit."""
    info = {
        "order_id": order.id,
        "order_number": order.order_number,
        "group_id": order.lab_bill_group_id,
        "inpatient_bill_id": order.inpatient_bill_id,
    }
    db.query(CriticalLabAlert).filter(CriticalLabAlert.lab_order_id == order.id).delete(synchronize_session=False)
    db.query(LabReport).filter(LabReport.order_id == order.id).delete(synchronize_session=False)
    info["payments_removed"] = db.query(ServicePayment).filter(
        ServicePayment.source_type == sp.LAB_ORDER, ServicePayment.source_id == order.id,
    ).delete(synchronize_session=False)
    db.delete(order)
    db.flush()
    return info


def _after_orders_deleted(db: Session, user: User, infos: List[dict]) -> dict:
    """Recalculate admission bills and catch-up bills after hard deletes."""
    out = {"admission_bills": [], "catch_up_bills": []}
    for info in infos:
        bid = _sync_admission_bill(db, info["inpatient_bill_id"], info["order_number"],
                                   order_id=info["order_id"], delete=True)
        if bid:
            out["admission_bills"].append(bid)
    groups: Dict[str, List[int]] = {}
    for info in infos:
        if info["group_id"]:
            groups.setdefault(info["group_id"], []).append(info["order_id"])
    for gid, deleted_ids in groups.items():
        others = [r[0] for r in db.query(PatientLabOrder.id).filter(
            PatientLabOrder.lab_bill_group_id == gid).all()]
        res = _sync_catch_up_bill(db, user.hospital_id, gid, deleted_ids + others)
        if res:
            out["catch_up_bills"].append(res)
    return out


def _after_order_amount_change(db: Session, user: User, order: PatientLabOrder,
                               label: Optional[str] = None) -> dict:
    out = {}
    _recalc_order_payment(db, order)
    _rebalance_group(db, order.lab_bill_group_id)
    if order.inpatient_bill_id:
        out["admission_bill_id"] = _sync_admission_bill(
            db, order.inpatient_bill_id, order.order_number, order_id=order.id,
            new_amount=sp.total_for(sp.LAB_ORDER, order), new_label=label,
        )
    if order.lab_bill_group_id:
        ids = [r[0] for r in db.query(PatientLabOrder.id).filter(
            PatientLabOrder.lab_bill_group_id == order.lab_bill_group_id).all()]
        res = _sync_catch_up_bill(db, user.hospital_id, order.lab_bill_group_id, ids)
        if res:
            out["catch_up_bill"] = res
    return out


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------

class LabOrderEdit(OverrideEdit):
    test_id: Optional[int] = None
    amount: Optional[float] = Field(None, ge=0)
    discount_amount: Optional[float] = Field(None, ge=0)
    doctor_id: Optional[int] = None
    referred_by: Optional[str] = Field(None, max_length=100)
    priority: Optional[str] = Field(None, pattern="^(normal|urgent|stat)$")
    status: Optional[str] = Field(None, pattern="^(ordered|collected|processing|completed|cancelled)$")
    notes: Optional[str] = None
    sample_id: Optional[str] = Field(None, max_length=50)
    order_date: Optional[datetime] = None
    collection_date: Optional[datetime] = None
    completion_date: Optional[datetime] = None
    fulfillment: Optional[str] = Field(None, pattern="^(in_house|send_out|receive_in)$")
    partner_id: Optional[int] = None
    partner_cost: Optional[float] = Field(None, ge=0)
    partner_status: Optional[str] = Field(None, pattern="^(to_send|sent|result_received|received|reported)$")
    partner_reference: Optional[str] = Field(None, max_length=100)
    bill_to: Optional[str] = Field(None, pattern="^(patient|partner)$")
    rate_card_id: Optional[int] = None


_AMOUNT_FIELDS = {"amount", "discount_amount", "test_id"}


@router.put("/orders/{order_id}")
def admin_edit_lab_order(
    order_id: int,
    body: LabOrderEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Edit any lab order (bypasses completed / paid / cancelled locks)."""
    order = _load_order(db, order_id, current_user)
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="No fields to change")
    hid = current_user.hospital_id
    if data.get("test_id") is not None:
        if not db.query(LabTest).filter(LabTest.id == data["test_id"], LabTest.hospital_id == hid).first():
            raise HTTPException(status_code=400, detail="Unknown lab test")
    elif "test_id" in data:
        raise HTTPException(status_code=400, detail="test_id cannot be empty")
    if data.get("doctor_id") is not None:
        if not db.query(User).filter(User.id == data["doctor_id"], User.hospital_id == hid).first():
            raise HTTPException(status_code=400, detail="Unknown doctor")
    if data.get("partner_id") is not None:
        _load_partner(db, data["partner_id"], current_user)
    if data.get("rate_card_id") is not None:
        if not db.query(LabRateCard).filter(LabRateCard.id == data["rate_card_id"],
                                            LabRateCard.hospital_id == hid).first():
            raise HTTPException(status_code=400, detail="Unknown rate card")
    amount = data.get("amount", order.amount)
    if data.get("discount_amount") is not None and data["discount_amount"] > float(amount or 0) + sp.EPS:
        raise HTTPException(status_code=400, detail="Discount cannot exceed the order amount")

    before = snapshot(order)
    diff = apply_changes(order, data)
    if not diff:
        raise HTTPException(status_code=400, detail="Nothing changed")
    if "status" in diff:
        if order.status == "cancelled":
            order.cancelled_reason = body.reason
            order.cancelled_by = current_user.id
            order.cancelled_at = datetime.now()
        elif before.get("status") == "cancelled":
            order.cancelled_reason = order.cancelled_by = order.cancelled_at = None
            if order.payment_status == "cancelled":
                order.payment_status = "pending"
    recalc = {}
    if _AMOUNT_FIELDS & set(diff):
        label = None
        if "test_id" in diff:
            test = db.query(LabTest).filter(LabTest.id == order.test_id).first()
            label = f"Lab: {test.name if test else 'Test'} ({order.order_number})"
        recalc = _after_order_amount_change(db, current_user, order, label)
    db.commit()
    db.refresh(order)
    audit_override(db, current_user, action="admin_edit", resource_type="LabOrder",
                   resource_id=order.id, reason=body.reason,
                   description=f"Admin edited lab order {order.order_number} — {body.reason}",
                   before={k: v[0] for k, v in diff.items()},
                   after={k: v[1] for k, v in diff.items()},
                   extra={"recalculated": recalc} if recalc else None)
    return _order_response(order, db)


@router.delete("/orders/{order_id}")
def admin_delete_lab_order(
    order_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Hard-delete a lab order with its report, alerts and collections."""
    order = _load_order(db, order_id, current_user)
    before = snapshot(order)
    info = _hard_delete_order(db, order)
    recalc = _after_orders_deleted(db, current_user, [info])
    db.commit()
    audit_override(db, current_user, action="admin_delete", resource_type="LabOrder",
                   resource_id=order_id, reason=body.reason,
                   description=f"Admin deleted lab order {before.get('order_number')} — {body.reason}",
                   before=before, extra={"recalculated": recalc,
                                         "payments_removed": info["payments_removed"]})
    return {"message": "Lab order deleted", "order_id": order_id, "recalculated": recalc}


# ---------------------------------------------------------------------------
# Package bookings
# ---------------------------------------------------------------------------

def _booking_orders(db: Session, booking_id: str, user: User) -> List[PatientLabOrder]:
    orders = (
        _order_q(db, user)
        .filter(PatientLabOrder.package_booking_id == booking_id)
        .order_by(PatientLabOrder.id.asc())
        .all()
    )
    if not orders:
        raise HTTPException(status_code=404, detail="Package booking not found")
    return orders


class PackageBookingEdit(OverrideEdit):
    # New net package price; spread over the tests in proportion to current amounts.
    total_amount: Optional[float] = Field(None, ge=0)
    doctor_id: Optional[int] = None
    referred_by: Optional[str] = Field(None, max_length=100)
    priority: Optional[str] = Field(None, pattern="^(normal|urgent|stat)$")
    notes: Optional[str] = None
    order_date: Optional[datetime] = None


@router.put("/package-bookings/{booking_id}")
def admin_edit_package_booking(
    booking_id: str,
    body: PackageBookingEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    orders = _booking_orders(db, booking_id, current_user)
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="No fields to change")
    if data.get("doctor_id") is not None:
        if not db.query(User).filter(User.id == data["doctor_id"],
                                     User.hospital_id == current_user.hospital_id).first():
            raise HTTPException(status_code=400, detail="Unknown doctor")
    total = data.pop("total_amount", None)
    before = {o.id: snapshot(o, ["amount", "discount_amount", "doctor_id", "referred_by",
                                 "priority", "notes", "order_date"]) for o in orders}
    diffs: Dict[int, Any] = {}
    for o in orders:
        d = apply_changes(o, data)
        if d:
            diffs[o.id] = d
    recalc = {}
    if total is not None:
        gross = sum(float(o.amount or 0) for o in orders)
        left = round(float(total), 2)
        for i, o in enumerate(orders):
            if i == len(orders) - 1:
                new_amt = left
            elif gross > sp.EPS:
                new_amt = round(float(total) * float(o.amount or 0) / gross, 2)
            else:
                new_amt = round(float(total) / len(orders), 2)
            left = round(left - new_amt, 2)
            d = apply_changes(o, {"amount": new_amt, "discount_amount": None})
            if d:
                diffs.setdefault(o.id, {}).update(d)
        for o in orders:
            r = _after_order_amount_change(db, current_user, o)
            if r:
                recalc[o.id] = r
    if not diffs:
        raise HTTPException(status_code=400, detail="Nothing changed")
    db.commit()
    audit_override(db, current_user, action="admin_edit", resource_type="LabPackageBooking",
                   resource_id=booking_id, reason=body.reason,
                   description=f"Admin edited package booking {booking_id} — {body.reason}",
                   before={str(k): before[k] for k in diffs}, after={str(k): v for k, v in diffs.items()},
                   extra={"recalculated": recalc} if recalc else None)
    from app.routes.lab import _lab_pay_fields
    db.expire_all()
    orders = _booking_orders(db, booking_id, current_user)
    return {"package_booking_id": booking_id, "orders": [_order_response(o, db) for o in orders],
            **_lab_pay_fields(db, orders)}


@router.delete("/package-bookings/{booking_id}")
def admin_delete_package_booking(
    booking_id: str,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    orders = _booking_orders(db, booking_id, current_user)
    before = [snapshot(o) for o in orders]
    infos = [_hard_delete_order(db, o) for o in orders]
    recalc = _after_orders_deleted(db, current_user, infos)
    db.commit()
    audit_override(db, current_user, action="admin_delete", resource_type="LabPackageBooking",
                   resource_id=booking_id, reason=body.reason,
                   description=f"Admin deleted package booking {booking_id} ({len(infos)} orders) — {body.reason}",
                   before={"orders": before}, extra={"recalculated": recalc})
    return {"message": "Package booking deleted", "package_booking_id": booking_id,
            "orders_deleted": len(infos), "recalculated": recalc}


# ---------------------------------------------------------------------------
# Reports / results
# ---------------------------------------------------------------------------

class ResultValue(BaseModel):
    parameter_id: Optional[int] = None
    value: Optional[str] = None
    remarks: Optional[str] = None
    manual_abnormal: Optional[bool] = None


class LabReportEdit(OverrideEdit):
    result_values: Optional[List[ResultValue]] = None
    interpretation: Optional[str] = None
    is_verified: Optional[bool] = None
    report_date: Optional[datetime] = None


@router.put("/reports/{report_id}")
def admin_edit_lab_report(
    report_id: int,
    body: LabReportEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Edit result values / interpretation of any report, including verified ones."""
    report = _load_report(db, report_id, current_user)
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="No fields to change")
    if "result_values" in data and data["result_values"] is not None:
        # Omitted remarks / manual_abnormal keep the stored value for that parameter.
        old = {rv.get("parameter_id"): rv for rv in (report.result_values or []) if isinstance(rv, dict)}
        merged = []
        for r in data["result_values"]:
            prev = old.get(r.get("parameter_id"), {})
            merged.append({
                "parameter_id": r.get("parameter_id"),
                "value": r.get("value"),
                "remarks": r["remarks"] if r.get("remarks") is not None else (prev.get("remarks") or ""),
                "manual_abnormal": (r["manual_abnormal"] if r.get("manual_abnormal") is not None
                                    else bool(prev.get("manual_abnormal", False))),
            })
        data["result_values"] = merged
    diff = apply_changes(report, data)
    if not diff:
        raise HTTPException(status_code=400, detail="Nothing changed")
    if "is_verified" in diff:
        report.verified_by_id = current_user.id if report.is_verified else None
        report.verification_date = datetime.now() if report.is_verified else None
    db.commit()
    audit_override(db, current_user, action="admin_edit", resource_type="LabReport",
                   resource_id=report.id, reason=body.reason,
                   description=f"Admin edited lab report #{report.id} — {body.reason}",
                   before={k: v[0] for k, v in diff.items()}, after={k: v[1] for k, v in diff.items()},
                   extra={"order_id": report.order_id})
    from app.routes.lab import _build_report_response
    db.refresh(report)
    return _build_report_response(report, db)


@router.delete("/reports/{report_id}")
def admin_delete_lab_report(
    report_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Delete a report; its order returns to 'collected' (awaiting results)."""
    report = _load_report(db, report_id, current_user)
    before = snapshot(report)
    order = db.query(PatientLabOrder).filter(PatientLabOrder.id == report.order_id).first()
    db.query(CriticalLabAlert).filter(CriticalLabAlert.lab_order_id == report.order_id).delete(
        synchronize_session=False)
    db.delete(report)
    if order is not None:
        order.status = "collected"
        order.completion_date = None
        if order.collection_date is None:
            order.collection_date = order.order_date or datetime.now()
        if order.fulfillment == "receive_in" and order.partner_status == "reported":
            order.partner_status = "received"
        elif order.fulfillment == "send_out" and order.partner_status == "result_received":
            order.partner_status = "sent"
    db.commit()
    audit_override(db, current_user, action="admin_delete", resource_type="LabReport",
                   resource_id=report_id, reason=body.reason,
                   description=f"Admin deleted lab report #{report_id} — {body.reason}",
                   before=before, extra={"order_id": before.get("order_id"),
                                         "order_status": order.status if order else None})
    return {"message": "Lab report deleted; order is back to pending results",
            "report_id": report_id, "order_id": before.get("order_id")}


# ---------------------------------------------------------------------------
# Lab bill payments (service_payments rows of source_type lab_order)
# ---------------------------------------------------------------------------

def _receipt_rows(db: Session, payment_id: int, user: User):
    """The ServicePayment row plus its siblings from the same collection.

    A group collection is split into one row per order; siblings share the
    group, payment_date, method and reference (as the bill's receipt list
    merges them).
    """
    row = db.query(ServicePayment).filter(
        ServicePayment.id == payment_id, ServicePayment.source_type == sp.LAB_ORDER,
    ).first()
    order = _order_q(db, user).filter(PatientLabOrder.id == row.source_id).first() if row else None
    if not row or not order:
        raise HTTPException(status_code=404, detail="Lab payment not found")
    orders = [order]
    if order.lab_bill_group_id:
        orders = (
            _order_q(db, user)
            .filter(PatientLabOrder.lab_bill_group_id == order.lab_bill_group_id)
            .order_by(PatientLabOrder.id.asc())
            .all()
        )
    rows = [
        r for r in sp.payments_for(db, sp.LAB_ORDER, [o.id for o in orders])
        if (r.payment_date, r.payment_method, r.reference) == (row.payment_date, row.payment_method, row.reference)
    ]
    return row, rows, orders


class LabPaymentEdit(OverrideEdit):
    amount: Optional[float] = Field(None, gt=0)
    payment_method: Optional[str] = Field(None, pattern=_PAY_METHOD)
    payment_date: Optional[datetime] = None
    reference: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = Field(None, max_length=500)


def _payment_view(db: Session, orders) -> dict:
    from app.routes.lab import _group_payment_payload
    return _group_payment_payload(db, orders)


@router.put("/bill-payments/{payment_id}")
def admin_edit_lab_payment(
    payment_id: int,
    body: LabPaymentEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Edit one lab-bill receipt (amount / method / date / reference / notes)."""
    row, rows, orders = _receipt_rows(db, payment_id, current_user)
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="No fields to change")
    old_total = round(sum(float(r.amount or 0) for r in rows), 2)
    before = {"amount": old_total, "payment_method": row.payment_method,
              "payment_date": row.payment_date.isoformat() if row.payment_date else None,
              "reference": row.reference, "notes": row.notes,
              "rows": [r.id for r in rows]}
    new_amount = data.pop("amount", None)
    if new_amount is not None and abs(round(new_amount, 2) - old_total) > sp.EPS:
        template = {"payment_method": row.payment_method, "payment_date": row.payment_date,
                    "reference": row.reference, "notes": row.notes,
                    "received_by_id": row.received_by_id, "hospital_id": row.hospital_id}
        template.update(data)
        touched = {r.source_id for r in rows}
        for r in rows:
            db.delete(r)
        db.flush()
        payable = [o for o in orders if (o.bill_to or "patient") == "patient"]
        for o in orders:
            if o.id in touched:
                _recalc_order_payment(db, o)
        # Legacy rows have no ledger; bring them on so the new receipt is the truth.
        for o in payable:
            if o.amount_paid is None:
                o.amount_paid = sp.effective_paid(sp.LAB_ORDER, o)
                if (o.payment_status or "") not in sp._CLOSED_STATUSES:
                    o.payment_status = sp.derive_status(sp.total_for(sp.LAB_ORDER, o), o.amount_paid)
        due = round(sum(max(0.0, sp.total_for(sp.LAB_ORDER, o) - float(o.amount_paid or 0)) for o in payable), 2)
        if new_amount > due + sp.EPS:
            db.rollback()
            raise HTTPException(status_code=400,
                                detail=f"Amount ({new_amount:.2f}) exceeds the bill balance ({due:.2f})")
        remaining = round(new_amount, 2)
        new_rows = []
        for o in payable:
            if remaining <= sp.EPS:
                break
            take = round(min(remaining, max(0.0, sp.total_for(sp.LAB_ORDER, o) - float(o.amount_paid or 0))), 2)
            if take <= sp.EPS:
                continue
            nr = ServicePayment(source_type=sp.LAB_ORDER, source_id=o.id, amount=take, **template)
            db.add(nr)
            new_rows.append(nr)
            remaining = round(remaining - take, 2)
        db.flush()
        for o in payable:
            _recalc_order_payment(db, o)
        result_rows = new_rows
    else:
        for r in rows:
            apply_changes(r, data)
        db.flush()
        for o in orders:
            if o.id in {r.source_id for r in rows}:
                _recalc_order_payment(db, o)
        result_rows = rows
    db.commit()
    after = {"amount": round(sum(float(r.amount or 0) for r in result_rows), 2), **{
        k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in data.items()}}
    audit_override(db, current_user, action="admin_edit", resource_type="LabBillPayment",
                   resource_id=payment_id, reason=body.reason,
                   description=f"Admin edited lab payment #{payment_id} — {body.reason}",
                   before=before, after=after,
                   extra={"lab_bill_group_id": orders[0].lab_bill_group_id})
    db.expire_all()
    return _payment_view(db, orders)


@router.delete("/bill-payments/{payment_id}")
def admin_delete_lab_payment(
    payment_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Delete one lab-bill receipt; bill balance and day-wise collection follow."""
    row, rows, orders = _receipt_rows(db, payment_id, current_user)
    before = {"amount": round(sum(float(r.amount or 0) for r in rows), 2),
              "payment_method": row.payment_method,
              "payment_date": row.payment_date.isoformat() if row.payment_date else None,
              "reference": row.reference, "rows": [r.id for r in rows]}
    touched = {r.source_id for r in rows}
    for r in rows:
        db.delete(r)
    db.flush()
    for o in orders:
        if o.id in touched:
            _recalc_order_payment(db, o)
    db.commit()
    audit_override(db, current_user, action="admin_delete", resource_type="LabBillPayment",
                   resource_id=payment_id, reason=body.reason,
                   description=f"Admin deleted lab payment #{payment_id} — {body.reason}",
                   before=before, extra={"lab_bill_group_id": orders[0].lab_bill_group_id})
    db.expire_all()
    return _payment_view(db, orders)


# ---------------------------------------------------------------------------
# Lab bills (bill groups)
# ---------------------------------------------------------------------------

class LabBillEdit(OverrideEdit):
    # Total bill-level discount; replaces the current one and is re-spread.
    discount_amount: Optional[float] = Field(None, ge=0)
    referred_by: Optional[str] = Field(None, max_length=100)
    doctor_id: Optional[int] = None
    lab_bill_number: Optional[str] = Field(None, min_length=1, max_length=64)
    payment_method: Optional[str] = Field(None, pattern=_PAY_METHOD)


@router.put("/bills/{group_id}")
def admin_edit_lab_bill(
    group_id: str,
    body: LabBillEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    orders = _group_orders(db, group_id, current_user)
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="No fields to change")
    if data.get("doctor_id") is not None:
        if not db.query(User).filter(User.id == data["doctor_id"],
                                     User.hospital_id == current_user.hospital_id).first():
            raise HTTPException(status_code=400, detail="Unknown doctor")
    before = {
        "discount_amount": round(sum(float(o.discount_amount or 0) for o in orders), 2),
        **{k: getattr(orders[0], k) for k in ("referred_by", "doctor_id", "lab_bill_number", "payment_method")},
    }
    discount = data.pop("discount_amount", None)
    diffs = {}
    for o in orders:
        d = apply_changes(o, data)
        for k, v in d.items():
            diffs[k] = v
    recalc = {}
    if discount is not None and abs(round(discount, 2) - before["discount_amount"]) > sp.EPS:
        gross = round(sum(float(o.amount or 0) for o in orders), 2)
        if discount > gross + sp.EPS:
            raise HTTPException(status_code=400, detail="Discount cannot exceed the bill amount")
        for o in orders:
            o.discount_amount = None
        sp.spread_discount(orders, discount)
        diffs["discount_amount"] = [before["discount_amount"], round(discount, 2)]
        for o in orders:
            _recalc_order_payment(db, o)
        _rebalance_group(db, group_id)
        for o in orders:
            if o.inpatient_bill_id:
                _sync_admission_bill(db, o.inpatient_bill_id, o.order_number, order_id=o.id,
                                     new_amount=sp.total_for(sp.LAB_ORDER, o))
        res = _sync_catch_up_bill(db, current_user.hospital_id, group_id, [o.id for o in orders])
        if res:
            recalc["catch_up_bill"] = res
    if not diffs:
        raise HTTPException(status_code=400, detail="Nothing changed")
    db.commit()
    audit_override(db, current_user, action="admin_edit", resource_type="LabBill",
                   resource_id=group_id, reason=body.reason,
                   description=f"Admin edited lab bill {orders[0].lab_bill_number or group_id} — {body.reason}",
                   before={k: before.get(k) for k in diffs}, after={k: v[1] for k, v in diffs.items()},
                   extra={"recalculated": recalc} if recalc else None)
    db.expire_all()
    return _payment_view(db, _group_orders(db, group_id, current_user))


@router.delete("/bills/{group_id}")
def admin_delete_lab_bill(
    group_id: str,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Delete the bill only: its collections are removed, the bill grouping and
    discount are cleared, and the orders stay as unbilled / unpaid orders.
    A catch-up bill's central Bill + Payment are deleted too."""
    orders = _group_orders(db, group_id, current_user)
    bill_number = orders[0].lab_bill_number
    order_ids = [o.id for o in orders]
    before = {"lab_bill_number": bill_number, "order_ids": order_ids,
              **_payment_view(db, orders)}
    removed = db.query(ServicePayment).filter(
        ServicePayment.source_type == sp.LAB_ORDER, ServicePayment.source_id.in_(order_ids),
    ).delete(synchronize_session=False)
    central = _catch_up_bill(db, current_user.hospital_id, order_ids)
    central_id = None
    if central is not None:
        central_id = central.id
        _delete_central_bill(db, central)
    for o in orders:
        o.lab_bill_group_id = None
        o.lab_bill_number = None
        o.discount_amount = None
        if (o.bill_to or "patient") == "patient" and o.admission_id is None:
            o.amount_paid = 0.0
            if (o.payment_status or "") not in sp._CLOSED_STATUSES:
                o.payment_status = "pending"
            o.payment_method = None
            o.payment_date = None
    db.commit()
    audit_override(db, current_user, action="admin_delete", resource_type="LabBill",
                   resource_id=group_id, reason=body.reason,
                   description=f"Admin deleted lab bill {bill_number or group_id} — {body.reason}",
                   before=before, extra={"payments_removed": removed, "central_bill_deleted": central_id})
    return {"message": "Lab bill deleted; orders are now unbilled and unpaid",
            "lab_bill_group_id": group_id, "order_ids": order_ids,
            "payments_removed": removed, "central_bill_deleted": central_id}


# ---------------------------------------------------------------------------
# Partner labs
# ---------------------------------------------------------------------------

class PartnerEdit(OverrideEdit):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    contact_person: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    address: Optional[str] = None
    partner_role: Optional[str] = Field(None, pattern="^(send_out|receive_in|both)$")
    default_rate_card_id: Optional[int] = None
    notes: Optional[str] = None
    is_active: Optional[bool] = None


@router.put("/partners/{partner_id}")
def admin_edit_partner(
    partner_id: int,
    body: PartnerEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    partner = _load_partner(db, partner_id, current_user)
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="No fields to change")
    if data.get("name"):
        data["name"] = data["name"].strip()
        clash = db.query(LabPartner).filter(
            LabPartner.hospital_id == current_user.hospital_id,
            LabPartner.name == data["name"], LabPartner.id != partner.id,
        ).first()
        if clash:
            raise HTTPException(status_code=400, detail=f"Partner '{data['name']}' already exists")
    if data.get("default_rate_card_id") is not None:
        if not db.query(LabRateCard).filter(LabRateCard.id == data["default_rate_card_id"],
                                            LabRateCard.hospital_id == current_user.hospital_id).first():
            raise HTTPException(status_code=400, detail="Unknown rate card")
    diff = apply_changes(partner, data)
    if not diff:
        raise HTTPException(status_code=400, detail="Nothing changed")
    db.commit()
    audit_override(db, current_user, action="admin_edit", resource_type="LabPartner",
                   resource_id=partner.id, reason=body.reason,
                   description=f"Admin edited partner lab {partner.name} — {body.reason}",
                   before={k: v[0] for k, v in diff.items()}, after={k: v[1] for k, v in diff.items()})
    from app.routes.lab import _partner_payload
    return _partner_payload(partner, db)


@router.delete("/partners/{partner_id}")
def admin_delete_partner(
    partner_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Hard-delete a partner lab. Orders and test defaults that pointed at it
    keep their data but lose the partner link (partner_id set to NULL)."""
    partner = _load_partner(db, partner_id, current_user)
    before = snapshot(partner)
    orders_detached = db.query(PatientLabOrder).filter(PatientLabOrder.partner_id == partner.id).update(
        {PatientLabOrder.partner_id: None}, synchronize_session=False)
    tests_detached = db.query(LabTest).filter(LabTest.default_partner_id == partner.id).update(
        {LabTest.default_partner_id: None}, synchronize_session=False)
    db.delete(partner)
    db.commit()
    audit_override(db, current_user, action="admin_delete", resource_type="LabPartner",
                   resource_id=partner_id, reason=body.reason,
                   description=f"Admin deleted partner lab {before.get('name')} — {body.reason}",
                   before=before, extra={"orders_detached": orders_detached, "tests_detached": tests_detached})
    return {"message": "Partner lab deleted", "partner_id": partner_id,
            "orders_detached": orders_detached, "tests_detached": tests_detached}


# ---------------------------------------------------------------------------
# Partner settlements (stamped on the order)
# ---------------------------------------------------------------------------

class SettlementEdit(OverrideEdit):
    partner_invoice_ref: Optional[str] = Field(None, max_length=100)
    partner_settled_at: Optional[datetime] = None
    partner_cost: Optional[float] = Field(None, ge=0)
    amount: Optional[float] = Field(None, ge=0)


def _settled_order(db: Session, order_id: int, user: User) -> PatientLabOrder:
    order = _load_order(db, order_id, user)
    if order.partner_settlement_status != "settled":
        raise HTTPException(status_code=400, detail="This order has no partner settlement")
    return order


@router.put("/partner-settlements/{order_id}")
def admin_edit_partner_settlement(
    order_id: int,
    body: SettlementEdit,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    order = _settled_order(db, order_id, current_user)
    data = changes(body)
    if not data:
        raise HTTPException(status_code=400, detail="No fields to change")
    diff = apply_changes(order, data)
    if not diff:
        raise HTTPException(status_code=400, detail="Nothing changed")
    if "partner_settled_at" in diff and order.payment_status == "partner_settled":
        order.payment_date = order.partner_settled_at
    recalc = {}
    if "amount" in diff:
        recalc = _after_order_amount_change(db, current_user, order)
    db.commit()
    audit_override(db, current_user, action="admin_edit", resource_type="LabPartnerSettlement",
                   resource_id=order.id, reason=body.reason,
                   description=f"Admin edited partner settlement on {order.order_number} — {body.reason}",
                   before={k: v[0] for k, v in diff.items()}, after={k: v[1] for k, v in diff.items()},
                   extra={"recalculated": recalc} if recalc else None)
    db.refresh(order)
    return _order_response(order, db)


@router.delete("/partner-settlements/{order_id}")
def admin_delete_partner_settlement(
    order_id: int,
    body: OverrideReason,
    current_user: User = Depends(require_admin_override),
    db: Session = Depends(get_db),
):
    """Revert a partner order to unsettled."""
    order = _settled_order(db, order_id, current_user)
    before = snapshot(order, ["partner_settlement_status", "partner_invoice_ref", "partner_settled_at",
                              "payment_status", "payment_method", "payment_date"])
    order.partner_settlement_status = "unsettled"
    order.partner_invoice_ref = None
    order.partner_settled_at = None
    if order.payment_status == "partner_settled":
        order.payment_status = "pending"
        order.payment_method = None
        order.payment_date = None
        _recalc_order_payment(db, order)
    db.commit()
    audit_override(db, current_user, action="admin_delete", resource_type="LabPartnerSettlement",
                   resource_id=order.id, reason=body.reason,
                   description=f"Admin reverted partner settlement on {order.order_number} — {body.reason}",
                   before=before)
    db.refresh(order)
    return _order_response(order, db)
