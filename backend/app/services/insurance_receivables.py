"""Insurance and TPA receivables.

A scheme approval closes the patient's share of an admission bill. The
hospital has not been paid yet. This ledger keeps that amount outstanding
until billing records the insurer's payment.
"""
from collections import defaultdict
from datetime import date, datetime
from typing import Optional

from sqlalchemy.orm import Session

from app.models.billing import Bill, InsuranceReceivable, InsuranceReceipt
from app.models.inpatient import Admission, AdmissionSchemeApproval, PayerScheme
from app.models.patient import Patient
from app.models.user import User
from app.utils.time import system_now

EPS = 0.01
PAYMENT_METHODS = ("neft", "rtgs", "imps", "cheque", "upi", "bank_transfer", "cash", "other")
OPEN_STATUSES = ("pending", "partial")


class ReceivableError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def payer_label(db: Session, admission: Optional[Admission]) -> str:
    if admission is None:
        return "Insurance / TPA"
    provider = (admission.insurance_provider or "").strip()
    scheme_name = ""
    if admission.payer_scheme_id:
        scheme = db.query(PayerScheme).filter(PayerScheme.id == admission.payer_scheme_id).first()
        if scheme and (scheme.scheme_type or "") != "cash":
            scheme_name = (scheme.name or "").strip()
    if provider and scheme_name and provider.lower() != scheme_name.lower():
        return f"{scheme_name} — {provider}"[:200]
    return (provider or scheme_name or "Insurance / TPA")[:200]


def open_for_final_bill(db: Session, bill: Bill, admission: Optional[Admission]) -> Optional[InsuranceReceivable]:
    """Create the outstanding insurer row for a final bill with a payer share.

    Idempotent. Interim bills and cash bills are ignored.
    """
    if (bill.bill_subtype or "") != "final":
        return None
    if (bill.status or "") == "cancelled":
        return None
    amount = round(float(bill.payer_share_amount or 0), 2)
    if amount <= EPS:
        return None
    existing = db.query(InsuranceReceivable).filter(InsuranceReceivable.bill_id == bill.id).first()
    if existing:
        return existing
    ref = (bill.payer_approval_ref or "").strip() if bill.payer_approval_ref else ""
    if not ref and admission is not None:
        ref = (admission.scheme_approval_ref or "").strip()
    row = InsuranceReceivable(
        hospital_id=bill.hospital_id,
        bill_id=bill.id,
        admission_id=(admission.id if admission is not None else bill.reference_id),
        payer_name=payer_label(db, admission),
        approval_reference=(ref[:100] or None),
        approved_amount=amount,
        status="pending",
    )
    db.add(row)
    db.flush()
    return row


def sync_missing(db: Session, hospital_id: int) -> int:
    """Backfill receivables for final bills closed before this ledger existed."""
    if not hospital_id:
        return 0
    already = db.query(InsuranceReceivable.bill_id).filter(
        InsuranceReceivable.hospital_id == hospital_id,
    )
    bills = db.query(Bill).filter(
        Bill.hospital_id == hospital_id,
        Bill.bill_type == "admission",
        Bill.bill_subtype == "final",
        Bill.status != "cancelled",
        Bill.payer_share_amount > EPS,
        ~Bill.id.in_(already),
    ).all()
    created = 0
    for bill in bills:
        admission = None
        if bill.reference_id:
            admission = db.query(Admission).filter(Admission.id == bill.reference_id).first()
        if open_for_final_bill(db, bill, admission):
            created += 1
    return created


def active_receipt_total(db: Session, bill_id: int) -> float:
    rec = db.query(InsuranceReceivable).filter(
        InsuranceReceivable.bill_id == bill_id,
        InsuranceReceivable.status != "cancelled",
    ).first()
    if not rec:
        return 0.0
    return _active_total(db, rec.id)


def cancel_for_bill(db: Session, bill_id: int) -> None:
    rec = db.query(InsuranceReceivable).filter(InsuranceReceivable.bill_id == bill_id).first()
    if rec and rec.status != "cancelled":
        rec.status = "cancelled"
        db.flush()


def _active_total(db: Session, receivable_id: int) -> float:
    rows = db.query(InsuranceReceipt).filter(
        InsuranceReceipt.receivable_id == receivable_id,
        InsuranceReceipt.voided_at.is_(None),
    ).all()
    return round(sum(float(r.amount or 0) for r in rows), 2)


def _refresh(db: Session, rec: InsuranceReceivable) -> str:
    received = _active_total(db, rec.id)
    approved = float(rec.approved_amount or 0)
    if received <= EPS:
        rec.status = "pending"
    elif received + EPS >= approved:
        rec.status = "received"
    else:
        rec.status = "partial"
    db.flush()
    return rec.status


def _get(db: Session, hospital_id: int, receivable_id: int) -> InsuranceReceivable:
    rec = db.query(InsuranceReceivable).filter(
        InsuranceReceivable.id == receivable_id,
        InsuranceReceivable.hospital_id == hospital_id,
    ).first()
    if not rec:
        raise ReceivableError("Insurance receivable not found", 404)
    return rec


def _parse_payment_date(value) -> datetime:
    if value is None or value == "":
        return system_now()
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        try:
            dt = datetime.fromisoformat(text.replace("Z", ""))
        except ValueError:
            raise ReceivableError("Payment date must be YYYY-MM-DD")
    if dt.tzinfo is not None:
        dt = dt.replace(tzinfo=None)
    if dt.date() > system_now().date():
        raise ReceivableError("Payment date cannot be in the future")
    return dt


def record_receipt(
    db: Session,
    hospital_id: int,
    receivable_id: int,
    *,
    amount: float,
    payment_method: str,
    payment_date,
    reference: Optional[str],
    notes: Optional[str],
    user_id: int,
) -> InsuranceReceivable:
    rec = _get(db, hospital_id, receivable_id)
    if rec.status == "cancelled":
        raise ReceivableError("This approval was cancelled with the bill", 409)
    method = (payment_method or "").strip().lower()
    if method not in PAYMENT_METHODS:
        raise ReceivableError("Choose how the insurer paid")
    amt = round(float(amount or 0), 2)
    if amt <= EPS:
        raise ReceivableError("Enter the amount received")
    outstanding = round(float(rec.approved_amount or 0) - _active_total(db, rec.id), 2)
    if amt > outstanding + EPS:
        raise ReceivableError(f"Amount is more than the outstanding Rs.{outstanding:,.2f}")
    db.add(InsuranceReceipt(
        receivable_id=rec.id,
        amount=amt,
        payment_method=method,
        payment_date=_parse_payment_date(payment_date),
        reference=(reference or "").strip()[:100] or None,
        notes=(notes or "").strip() or None,
        received_by_id=user_id,
    ))
    db.flush()
    _refresh(db, rec)
    return rec


def void_receipt(
    db: Session,
    hospital_id: int,
    receivable_id: int,
    receipt_id: int,
    *,
    reason: str,
    user_id: int,
) -> InsuranceReceivable:
    rec = _get(db, hospital_id, receivable_id)
    receipt = db.query(InsuranceReceipt).filter(
        InsuranceReceipt.id == receipt_id,
        InsuranceReceipt.receivable_id == rec.id,
    ).first()
    if not receipt:
        raise ReceivableError("Receipt not found", 404)
    if receipt.voided_at:
        raise ReceivableError("This receipt is already voided")
    why = (reason or "").strip()
    if not why:
        raise ReceivableError("A reason is required to void a receipt")
    receipt.voided_at = system_now()
    receipt.voided_by_id = user_id
    receipt.void_reason = why[:500]
    db.flush()
    _refresh(db, rec)
    return rec


def _user_name(user: Optional[User]) -> Optional[str]:
    if not user:
        return None
    name = f"{user.first_name or ''} {user.last_name or ''}".strip()
    return name or user.username


def _patient_name(patient: Optional[Patient]) -> str:
    if not patient:
        return ""
    return f"{patient.first_name or ''} {patient.last_name or ''}".strip()


def build_list(
    db: Session,
    hospital_id: int,
    *,
    status: str = "open",
    q: str = "",
    d_from: Optional[date] = None,
    d_to: Optional[date] = None,
) -> dict:
    query = (
        db.query(InsuranceReceivable, Bill, Admission, Patient)
        .join(Bill, InsuranceReceivable.bill_id == Bill.id)
        .outerjoin(Admission, InsuranceReceivable.admission_id == Admission.id)
        .outerjoin(Patient, Bill.patient_id == Patient.id)
        .filter(
            InsuranceReceivable.hospital_id == hospital_id,
            InsuranceReceivable.status != "cancelled",
            Bill.status != "cancelled",
        )
    )
    if d_from:
        query = query.filter(Bill.bill_date >= datetime.combine(d_from, datetime.min.time()))
    if d_to:
        query = query.filter(Bill.bill_date <= datetime.combine(d_to, datetime.max.time()))
    # Same status rule as the loop below, applied in SQL so receipts /
    # approvals are only loaded for rows that can appear in the answer.
    _want = (status or "open").strip().lower()
    if _want == "open":
        query = query.filter(InsuranceReceivable.status.in_(tuple(OPEN_STATUSES)))
    elif _want not in ("all", ""):
        query = query.filter(InsuranceReceivable.status == _want)
    found = query.order_by(Bill.bill_date.asc(), InsuranceReceivable.id.asc()).all()

    rec_ids = [rec.id for rec, *_rest in found]
    receipt_rows = []
    if rec_ids:
        receipt_rows = (
            db.query(InsuranceReceipt)
            .filter(InsuranceReceipt.receivable_id.in_(rec_ids))
            .order_by(InsuranceReceipt.payment_date.asc(), InsuranceReceipt.id.asc())
            .all()
        )
    by_rec = defaultdict(list)
    user_ids = set()
    for receipt in receipt_rows:
        by_rec[receipt.receivable_id].append(receipt)
        if receipt.received_by_id:
            user_ids.add(receipt.received_by_id)
        if receipt.voided_by_id:
            user_ids.add(receipt.voided_by_id)
    users = {}
    if user_ids:
        users = {u.id: u for u in db.query(User).filter(User.id.in_(user_ids)).all()}

    admission_ids = [rec.admission_id for rec, *_rest in found if rec.admission_id]
    approvals_by_admission = defaultdict(list)
    if admission_ids:
        ledger = (
            db.query(AdmissionSchemeApproval)
            .filter(
                AdmissionSchemeApproval.admission_id.in_(admission_ids),
                AdmissionSchemeApproval.status == "approved",
            )
            .order_by(AdmissionSchemeApproval.created_at.asc(), AdmissionSchemeApproval.id.asc())
            .all()
        )
        for entry in ledger:
            approvals_by_admission[entry.admission_id].append({
                "reference": (entry.approval_reference or "").strip() or None,
                "amount": round(float(entry.amount or 0), 2),
            })

    needle = (q or "").strip().lower()
    want = (status or "open").strip().lower()
    today = system_now().date()
    rows = []
    for rec, bill, admission, patient in found:
        if want == "open" and rec.status not in OPEN_STATUSES:
            continue
        if want not in ("open", "all", "") and rec.status != want:
            continue
        patient_name = _patient_name(patient)
        admission_number = admission.admission_number if admission else ""
        approvals = list(approvals_by_admission.get(rec.admission_id) or [])
        if not approvals:
            fallback_ref = (rec.approval_reference or "").strip()
            if not fallback_ref and bill.payer_approval_ref:
                fallback_ref = bill.payer_approval_ref.strip()
            if not fallback_ref and admission is not None and admission.scheme_approval_ref:
                fallback_ref = admission.scheme_approval_ref.strip()
            if fallback_ref:
                approvals = [{"reference": fallback_ref, "amount": round(float(rec.approved_amount or 0), 2)}]
        reference_text = ", ".join(a["reference"] for a in approvals if a.get("reference"))
        haystack = " ".join([
            patient_name,
            getattr(patient, "mrn", None) or "",
            admission_number,
            bill.bill_number or "",
            rec.payer_name or "",
            rec.approval_reference or "",
            reference_text,
        ]).lower()
        if needle and needle not in haystack:
            continue
        active = [r for r in by_rec.get(rec.id, []) if not r.voided_at]
        received = round(sum(float(r.amount or 0) for r in active), 2)
        approved = round(float(rec.approved_amount or 0), 2)
        outstanding = round(max(approved - received, 0.0), 2)
        bill_day = bill.bill_date.date() if bill.bill_date else None
        age = (today - bill_day).days if (bill_day and outstanding > EPS) else None
        rows.append({
            "id": rec.id,
            "bill_id": bill.id,
            "bill_number": bill.bill_number,
            "bill_date": bill_day.isoformat() if bill_day else None,
            "bill_status": bill.status,
            "admission_id": rec.admission_id,
            "admission_number": admission_number,
            "patient_name": patient_name,
            "patient_mrn": getattr(patient, "mrn", None) or "",
            "payer_name": rec.payer_name,
            "approval_reference": reference_text or rec.approval_reference,
            "approvals": approvals,
            "approved_amount": approved,
            "received_amount": received,
            "outstanding": outstanding,
            "status": rec.status,
            "pending_age_days": age,
            "receipts": [_receipt_dict(r, users) for r in by_rec.get(rec.id, [])],
        })

    def _sum(key):
        return round(sum(r[key] for r in rows), 2)

    open_rows = [r for r in rows if r["status"] in OPEN_STATUSES]
    return {
        "rows": rows,
        "totals": {
            "count": len(rows),
            "open_count": len(open_rows),
            "approved": _sum("approved_amount"),
            "received": _sum("received_amount"),
            "outstanding": _sum("outstanding"),
        },
    }


def _receipt_dict(receipt: InsuranceReceipt, users: dict) -> dict:
    when = receipt.payment_date
    return {
        "id": receipt.id,
        "amount": round(float(receipt.amount or 0), 2),
        "payment_method": receipt.payment_method,
        "payment_date": when.date().isoformat() if when else None,
        "reference": receipt.reference,
        "notes": receipt.notes,
        "received_by_name": _user_name(users.get(receipt.received_by_id)),
        "voided_at": receipt.voided_at.isoformat() if receipt.voided_at else None,
        "voided_by_name": _user_name(users.get(receipt.voided_by_id)) if receipt.voided_by_id else None,
        "void_reason": receipt.void_reason,
    }


def received_by_admission(db: Session, admission_ids: list) -> dict:
    """Active insurer receipts keyed by admission id. Used by the claims report."""
    if not admission_ids:
        return {}
    totals = defaultdict(float)
    rows = (
        db.query(InsuranceReceipt.amount, InsuranceReceivable.admission_id)
        .join(InsuranceReceivable, InsuranceReceipt.receivable_id == InsuranceReceivable.id)
        .filter(
            InsuranceReceivable.admission_id.in_(admission_ids),
            InsuranceReceivable.status != "cancelled",
            InsuranceReceipt.voided_at.is_(None),
        )
        .all()
    )
    for amount, admission_id in rows:
        if admission_id:
            totals[admission_id] += float(amount or 0)
    return totals
