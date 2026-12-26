"""Day Book: every money transaction, date by date, with the user who recorded it.

Receipts and refunds come from ``billing_audit_reports.collection_entries``
(same tills and double-count rules as Daily collection), plus insurer receipts
and pharmacy return refunds. Money paid out comes from the finance day book.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from typing import Optional

from sqlalchemy.orm import Session

from app.models.billing import Bill, InsuranceReceipt, InsuranceReceivable
from app.models.inpatient import Admission
from app.models.patient import Patient
from app.services import service_payments as sp
from app.services.billing_audit_reports import (
    _pharmacy_return_refunds, collection_entries, user_names,
)
from app.services.billing_finance_reports import _payment_entries
from app.services.collection_by_method import day_range, normalize_method
from app.services.gst_classification import MODULE_LABELS

EPS = 0.005
NOT_RECORDED = "Not recorded"
METHOD_LABELS = {"upi": "UPI", "bank_transfer": "Bank transfer"}


def _money(value) -> float:
    return round(float(value or 0), 2)


def _day(value) -> str:
    return (value.date() if isinstance(value, datetime) else value).isoformat()


def _time(value) -> str:
    """HH:MM, or blank for records that only store a date."""
    if not isinstance(value, datetime) or (value.hour, value.minute, value.second) == (0, 0, 0):
        return ""
    return value.strftime("%H:%M")


def method_label(method: str) -> str:
    return METHOD_LABELS.get(method) or method.replace("_", " ").capitalize()


def _names_by_id(db: Session, ids) -> dict:
    wanted = {i for i in ids if i}
    if not wanted:
        return {}
    rows = db.query(Patient.id, Patient.first_name, Patient.last_name).filter(Patient.id.in_(wanted))
    return {pid: f"{first or ''} {last or ''}".strip() for pid, first, last in rows}


def _describe(source: str, rec) -> tuple[str, str, str]:
    """(document number, party name when stored on the row, what the money was for)."""
    if source == sp.APPOINTMENT:
        return rec.appointment_number, "", "Consultation"
    if source == sp.LAB_ORDER:
        return rec.lab_bill_number or rec.order_number, "", "Lab tests"
    if source == sp.PHARMACY_SALE:
        return rec.sale_number, rec.patient_name or "Counter sale", "Pharmacy sale"
    if source == sp.CANTEEN_SALE:
        return rec.sale_number, rec.customer_name or "Counter sale", "Canteen sale"
    if source == "deposit":
        return rec.deposit_number, "", "Inpatient deposit"
    return rec.bill_number, "", "Bill payment"


def _receipts(db: Session, hospital_id: int, d_from: date, d_to: date) -> list:
    raw = collection_entries(db, hospital_id, d_from, d_to)
    admissions = dict(
        db.query(Admission.id, Admission.patient_id).filter(
            Admission.id.in_({e["record"].admission_id for e in raw if e["source"] == "deposit"})
        ).all()
    )

    def _patient_id(e):
        if e["source"] == "deposit":
            return admissions.get(e["record"].admission_id)
        return getattr(e["record"], "patient_id", None)

    patients = _names_by_id(db, (_patient_id(e) for e in raw))
    out = []
    lab_lines: dict = {}
    for e in raw:
        rec, pay = e["record"], e["payment"]
        number, party, what = _describe(e["source"], rec)
        amount = float(e["amount"])
        row = {
            "when": e["when"], "module": e["module"], "number": number or "",
            "party": party or patients.get(_patient_id(e), ""), "particulars": what,
            "method": e["method"], "user_id": e["user_id"], "amount": amount,
            "reference": getattr(pay, "reference", None) or getattr(pay, "transaction_reference", None)
            or getattr(pay, "reference_number", None) or "",
        }
        # One lab bill is stored as one order per test: print it as one line.
        if e["source"] == sp.LAB_ORDER and rec.lab_bill_group_id:
            key = (rec.lab_bill_group_id, _day(e["when"]), _time(e["when"]),
                   e["method"], e["user_id"], amount < 0)
            if key in lab_lines:
                lab_lines[key]["amount"] += amount
                continue
            lab_lines[key] = row
        out.append(row)

    insurance = (
        db.query(InsuranceReceipt, InsuranceReceivable, Bill)
        .join(InsuranceReceivable, InsuranceReceipt.receivable_id == InsuranceReceivable.id)
        .join(Bill, InsuranceReceivable.bill_id == Bill.id)
        .filter(
            InsuranceReceivable.hospital_id == hospital_id,
            InsuranceReceivable.status != "cancelled",
            InsuranceReceipt.voided_at.is_(None),
            day_range(InsuranceReceipt.payment_date, d_from, d_to),
        )
    )
    for receipt, receivable, bill in insurance:
        out.append({
            "when": receipt.payment_date, "module": "insurance", "number": bill.bill_number or "",
            "party": receivable.payer_name or "", "particulars": "Insurance receipt",
            # Same tender as Daily collection, however the insurer transferred it.
            "method": "insurance", "user_id": receipt.received_by_id,
            "amount": float(receipt.amount or 0), "reference": receipt.reference or "",
        })
    for r in _pharmacy_return_refunds(db, hospital_id, d_from, d_to):
        out.append({
            "when": r.settled_at or r.confirmed_at or r.return_date, "module": "pharmacy",
            "number": r.return_number, "party": r.patient_name or "Counter sale",
            "particulars": "Pharmacy return", "method": normalize_method(r.settlement_method),
            "user_id": r.confirmed_by or r.created_by,
            "amount": -abs(float(r.settlement_amount or 0)), "reference": r.settlement_reference or "",
        })
    return out


def _outgoings(db: Session, hospital_id: int, d_from: date, d_to: date) -> list:
    return [{
        "when": e["recorded_at"] if e["recorded_at"] and _day(e["recorded_at"]) == e["date"]
        else date.fromisoformat(e["date"]),
        "module": e["source"], "module_label": e["source_label"], "number": e["number"],
        "party": e["party"], "particulars": e["particulars"], "method": e["method"],
        "user_id": e["user_id"], "amount": -e["amount"], "reference": e["reference"],
    } for e in _payment_entries(db, hospital_id, d_from, d_to)]


def _summary(rows: list, key: str, label_key: str) -> list:
    acc: dict = {}
    for r in rows:
        b = acc.setdefault(r[key], {key: r[key], label_key: r[label_key], "count": 0, "received": 0.0, "paid": 0.0})
        b["count"] += 1
        b["received"] += r["received"] or 0
        b["paid"] += r["paid"] or 0
    for b in acc.values():
        b["received"], b["paid"] = _money(b["received"]), _money(b["paid"])
        b["net"] = _money(b["received"] - b["paid"])
    return sorted(acc.values(), key=lambda b: str(b[label_key]).casefold())


def transaction_day_book(
    db: Session, hospital_id: int, d_from: date, d_to: date, *,
    user_id: Optional[int] = None, module: Optional[str] = None, method: Optional[str] = None,
) -> dict:
    """All transactions in the range. ``user_id=0`` selects rows with no recorded user."""
    raw = _receipts(db, hospital_id, d_from, d_to) + _outgoings(db, hospital_id, d_from, d_to)
    names = user_names(db, (r["user_id"] for r in raw))
    rows = []
    for r in raw:
        amount = _money(r["amount"])
        if abs(amount) < EPS:
            continue
        label = r.get("module_label") or MODULE_LABELS.get(r["module"]) or r["module"].replace("_", " ").title()
        is_refund = amount < 0 and "module_label" not in r
        rows.append({
            "date": _day(r["when"]), "time": _time(r["when"]),
            "module": r["module"], "module_label": label,
            "type": f"{label} refund" if is_refund else label,
            "number": r["number"], "party": r["party"], "particulars": r["particulars"],
            "method": r["method"], "method_label": method_label(r["method"]), "reference": r["reference"],
            "user_id": r["user_id"] or 0,
            "user_name": names.get(r["user_id"]) or (f"User #{r['user_id']}" if r["user_id"] else NOT_RECORDED),
            "received": amount if amount > 0 else None,
            "paid": -amount if amount < 0 else None,
        })
    # Records without a time go to the end of their day.
    rows.sort(key=lambda r: (r["date"], r["time"] or "99", r["type"], r["number"]))

    choices = {
        "users": [{"id": b["user_id"], "name": b["user_name"]} for b in _summary(rows, "user_id", "user_name")],
        "modules": [{"key": b["module"], "label": b["module_label"]} for b in _summary(rows, "module", "module_label")],
        "methods": [{"key": b["method"], "label": b["method_label"]} for b in _summary(rows, "method", "method_label")],
    }
    rows = [
        r for r in rows
        if (user_id is None or r["user_id"] == user_id)
        and (not module or r["module"] == module)
        and (not method or r["method"] == method)
    ]

    days: dict = defaultdict(list)
    for r in rows:
        days[r["date"]].append(r)
    received = _money(sum(r["received"] or 0 for r in rows))
    paid = _money(sum(r["paid"] or 0 for r in rows))
    return {
        "date_from": d_from.isoformat(),
        "date_to": d_to.isoformat(),
        "rows": rows,
        "days": [_summary(items, "date", "date")[0] for _, items in sorted(days.items())],
        "by_module": _summary(rows, "module", "module_label"),
        "by_method": _summary(rows, "method", "method_label"),
        "by_user": _summary(rows, "user_id", "user_name"),
        "totals": {"count": len(rows), "received": received, "paid": paid, "net": _money(received - paid)},
        "choices": choices,
    }
