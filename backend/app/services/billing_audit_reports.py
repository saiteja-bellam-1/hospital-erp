"""Billing audit reports: receivables aging, cashier collection, refund,
discount and cancellation registers, and revenue by service.

These read the same ledgers as the existing Billing hub reports:

* invoices come from ``gst_report_service.collect_sales_invoices`` (the
  sales register), so aging and revenue line up with Sales / Outstanding;
* money received follows ``collection_by_method`` (same tills, same
  double-count rules), with each receipt attributed to the user who took it.

Where the data model does not record something (for example nobody records
who *approved* a discount, and lab orders have no "created by"), the field is
returned as ``None`` and the frontend shows "Not recorded".
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date, datetime, time
from typing import Callable, Iterable, Optional

from sqlalchemy import and_, func as sql_func, or_
from sqlalchemy.orm import Session, contains_eager, joinedload

from app.models.audit import AuditLog
from app.models.billing import Bill, BillItem, Payment, ServicePayment
from app.models.canteen import CanteenSale
from app.models.inpatient import Admission, AdmissionDeposit, AdmissionPackage, SurgeryPackage
from app.models.lab import LabTest, PatientLabOrder
from app.models.outpatient import Appointment
from app.models.patient import Patient
from app.models.pharmacy import PharmacySale, PharmacySaleReturn
from app.models.user import User
from app.services import service_payments as sp
from app.services.collection_by_method import (
    _CLOSED_PAYMENT_STATUSES,
    _PAYMENT_BILL_TYPES,
    _linked_reference_ids,
    _method_for_payment,
    _receipt_day_filter,
    day_range,
    normalize_method,
    sources_for,
)
from app.services.gst_classification import (
    MODULE_LABELS,
    is_pharmacy_sourced_item,
    module_for_bill_type,
)

AGING_BUCKETS = (
    ("b_0_30", "0-30 days", 0, 30),
    ("b_31_60", "31-60 days", 31, 60),
    ("b_61_90", "61-90 days", 61, 90),
    ("b_90_plus", "90+ days", 91, None),
)

MODE_BUCKETS = ("cash", "upi", "card", "other")

# Sales-register modules that a reports ``module`` filter can name.
_SOURCE_MODULE = {
    "opd": "opd",
    "consolidated": "opd",
    "lab": "lab",
    "pharmacy": "pharmacy",
    "inpatient": "inpatient",
    "physiotherapy": "physiotherapy",
    "day_care": "day_care",
    "canteen": "canteen",
    "catch_up": "catch_up",
}

_SKIP_APT = frozenset({"cancelled", "deleted", "consolidated", "no_show"})
_SKIP_LAB = frozenset({"cancelled", "deleted", "consolidated"})
_SKIP_BILL_SUBTYPES = frozenset({"interim", "advance_receipt"})


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _r(value) -> float:
    return round(float(value or 0), 2)


def _in_range(column, d_from: date, d_to: date):
    # Index-friendly equivalent of date(column) BETWEEN d_from AND d_to.
    return day_range(column, d_from, d_to)


def _as_date(value) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _iso(value) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(microsecond=0).isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _label(module: str) -> str:
    return MODULE_LABELS.get(module, module.replace("_", " ").title() if module else "")


def _patient_name(p) -> str:
    if not p:
        return ""
    return " ".join(x for x in [p.first_name, p.last_name] if x).strip()


def _user_label(u) -> str:
    if not u:
        return ""
    name = " ".join(x for x in [u.first_name, u.last_name] if x).strip()
    return name or u.username or f"User #{u.id}"


def user_names(db: Session, ids: Iterable) -> dict:
    wanted = {int(i) for i in ids if i}
    if not wanted:
        return {}
    return {u.id: _user_label(u) for u in db.query(User).filter(User.id.in_(wanted)).all()}


def _mode_bucket(method: Optional[str]) -> str:
    m = (method or "").lower()
    if m in ("cash", "upi", "card"):
        return m
    return "other"


def _module_from_filter(module: Optional[str]) -> Optional[str]:
    m = (module or "").strip().lower()
    if not m or m == "all":
        return None
    return m


def _details(row: AuditLog) -> dict:
    if not row.details:
        return {}
    try:
        val = json.loads(row.details)
        return val if isinstance(val, dict) else {}
    except (TypeError, ValueError):
        return {}


def _hospital_audit(db: Session, hospital_id: int, actions: Iterable[str]):
    """Audit rows for these actions written by users of this hospital.

    ``audit_logs`` has no hospital column, so scope through the acting user.
    """
    return (
        db.query(AuditLog)
        .join(User, AuditLog.user_id == User.id)
        .filter(User.hospital_id == hospital_id, AuditLog.action.in_(tuple(actions)))
    )


def _reason_from_notes(notes: Optional[str]) -> Optional[str]:
    text = (notes or "").strip()
    if not text:
        return None
    if ": " in text:
        return text.split(": ", 1)[1].strip() or text
    return text


def parse_time(value: Optional[str]) -> Optional[time]:
    if not value:
        return None
    try:
        hh, mm = str(value).strip().split(":")[:2]
        return time(int(hh), int(mm))
    except (ValueError, TypeError):
        raise ValueError(f"Invalid time {value!r}; use HH:MM")


def _in_window(when, t_from: Optional[time], t_to: Optional[time]) -> bool:
    """Shift window on the time of day. A window that ends before it starts
    wraps midnight (e.g. 22:00 to 06:00)."""
    if t_from is None and t_to is None:
        return True
    if not isinstance(when, datetime):
        return True  # date-only receipts cannot be placed in a shift
    t = when.time().replace(second=0, microsecond=0)
    lo = t_from or time(0, 0)
    hi = t_to or time(23, 59)
    if lo <= hi:
        return lo <= t <= hi
    return t >= lo or t <= hi


# ---------------------------------------------------------------------------
# 1. Receivables aging
# ---------------------------------------------------------------------------

def _admission_patient_due(db: Session, bill: Bill) -> float:
    """Patient portion still due on an admission bill (deposits applied,
    payer/TPA share excluded)."""
    from app.routes.inpatient import effective_bill_paid, _qualified_payer_share

    total = float(bill.total_amount or 0)
    if bill.payer_share_amount is not None:
        share = min(float(bill.payer_share_amount or 0), total)
    else:
        adm = db.query(Admission).filter(Admission.id == bill.reference_id).first() if bill.reference_id else None
        share = _qualified_payer_share(adm, total)[0] if adm else 0.0
    paid = effective_bill_paid(db, bill)
    return _r(max(total - share - paid, 0.0))


def receivables_aging(
    db: Session,
    hospital_id: int,
    as_of: date,
    *,
    date_from: Optional[date] = None,
    module: Optional[str] = None,
    patient_id: Optional[int] = None,
) -> dict:
    from app.services.gst_report_service import collect_sales_invoices

    d_from = date_from or date(2000, 1, 1)
    invoices = collect_sales_invoices(db, hospital_id, d_from, as_of)
    mod = _module_from_filter(module)

    bill_ids = [r["bill_id"] for r in invoices if r.get("bill_id")]
    bills = {}
    if bill_ids:
        bills = {b.id: b for b in db.query(Bill).filter(Bill.id.in_(bill_ids)).all()}

    pids = {r["patient_id"] for r in invoices if r.get("patient_id")}
    patients = {}
    if pids:
        patients = {p.id: p for p in db.query(Patient).filter(Patient.id.in_(pids)).all()}

    groups: dict = {}
    detail = []
    for r in invoices:
        # Pharmacy charged to an admission is settled on the admission bill.
        if r["module"] == "pharmacy_ip":
            continue
        if mod and r["module"] != mod:
            continue
        if patient_id and r.get("patient_id") != patient_id:
            continue
        outstanding = float(r.get("outstanding") or 0)
        bill = bills.get(r.get("bill_id")) if r.get("bill_id") else None
        if bill is not None:
            if (bill.status or "") == "paid":
                outstanding = 0.0
            elif (bill.bill_type or "") == "admission":
                outstanding = _admission_patient_due(db, bill)
        if outstanding <= 0.009:
            continue
        inv_date = _as_date(r.get("date"))
        age = (as_of - inv_date).days if inv_date else 0
        bucket = next(k for k, _, lo, hi in AGING_BUCKETS if hi is None or age <= hi)

        pid = r.get("patient_id")
        p = patients.get(pid) if pid else None
        phone = (p.primary_phone if p else None) or r.get("party_phone") or ""
        if pid:
            key = ("p", pid)
        else:
            key = ("w", (r.get("party") or "").strip().lower(), phone)
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                "patient_id": pid,
                "patient_name": _patient_name(p) if p else (r.get("party") or "Walk-in"),
                "patient_code": (p.mrn or p.patient_id) if p else (r.get("patient_code") or ""),
                "phone": phone,
                "invoices": 0,
                "oldest_invoice_date": None,
                "oldest_invoice_number": None,
                "modules": set(),
                **{k: 0.0 for k, *_ in AGING_BUCKETS},
                "total": 0.0,
            }
        g["invoices"] += 1
        g["modules"].add(r["module_label"])
        g[bucket] += outstanding
        g["total"] += outstanding
        d_iso = inv_date.isoformat() if inv_date else None
        if d_iso and (g["oldest_invoice_date"] is None or d_iso < g["oldest_invoice_date"]):
            g["oldest_invoice_date"] = d_iso
            g["oldest_invoice_number"] = r.get("number")
        detail.append({
            "date": d_iso,
            "number": r.get("number"),
            "module": r["module"],
            "module_label": r["module_label"],
            "patient_id": pid,
            "patient_name": g["patient_name"],
            "phone": phone,
            "billed": _r(bill.total_amount) if bill is not None and bill.bill_type == "admission" else _r(r.get("billed")),
            "outstanding": _r(outstanding),
            "age_days": age,
            "bucket": bucket,
        })

    rows = []
    for g in groups.values():
        g["modules"] = ", ".join(sorted(g["modules"]))
        for k, *_ in AGING_BUCKETS:
            g[k] = _r(g[k])
        g["total"] = _r(g["total"])
        rows.append(g)
    rows.sort(key=lambda x: (-x["total"], x["patient_name"] or ""))
    detail.sort(key=lambda x: (x["date"] or "", x["number"] or ""))

    totals = {k: _r(sum(r[k] for r in rows)) for k, *_ in AGING_BUCKETS}
    totals["total"] = _r(sum(r["total"] for r in rows))
    totals["patients"] = len(rows)
    totals["invoices"] = len(detail)
    return {
        "as_of": as_of.isoformat(),
        "date_from": date_from.isoformat() if date_from else None,
        "module": module or "all",
        "buckets": [{"key": k, "label": lbl} for k, lbl, *_ in AGING_BUCKETS],
        "rows": rows,
        "invoices": detail,
        "totals": totals,
    }


# ---------------------------------------------------------------------------
# 2. Collection by cashier
# ---------------------------------------------------------------------------

def _ledger_entries(
    q_base, model, source_type: str, module: str, d_from: date, d_to: date,
    add: Callable, *, skip=None, primary=None, fallback=None, legacy_user=None,
) -> None:
    """Mirror of ``collection_by_method._ledger_pass`` that keeps the user."""
    q_led = q_base.filter(model.amount_paid.isnot(None))
    if hasattr(model, "payment_status"):
        q_led = q_led.filter(or_(
            model.payment_status.is_(None),
            model.payment_status.notin_(_CLOSED_PAYMENT_STATUSES),
        ))
    else:
        q_led = q_led.filter(model.status == "completed")
    rows = (
        q_led.join(ServicePayment, and_(
            ServicePayment.source_type == source_type,
            ServicePayment.source_id == model.id,
        ))
        .filter(_in_range(ServicePayment.payment_date, d_from, d_to))
        .add_entity(ServicePayment)
        .all()
    )
    for obj, pay in rows:
        if skip is not None and skip(obj):
            continue
        add(pay.payment_date, pay.received_by_id, normalize_method(pay.payment_method),
            pay.amount, module, source_type, pay.id, record=obj, payment=pay)

    if primary is None or not hasattr(model, "payment_status"):
        return
    flipped = q_base.filter(
        model.amount_paid.isnot(None),
        model.payment_status == "paid",
        _receipt_day_filter(primary, fallback, d_from, d_to),
    ).all()
    if not flipped:
        return
    got = {}
    for pay in sp.payments_for(q_base.session, source_type, [o.id for o in flipped]):
        got[pay.source_id] = got.get(pay.source_id, 0.0) + float(pay.amount or 0)
    for obj in flipped:
        if skip is not None and skip(obj):
            continue
        short = round(sp.total_for(source_type, obj) - got.get(obj.id, 0.0), 2)
        if short > sp.EPS:
            when = getattr(obj, primary.key, None) or getattr(obj, fallback.key, None)
            add(when, legacy_user(obj) if legacy_user else None,
                normalize_method(obj.payment_method), short, module, source_type, None, record=obj)


def collection_entries(db: Session, hospital_id: int, d_from: date, d_to: date,
                       sources: Optional[set] = None) -> list:
    """Every receipt / refund in the range with the user who handled it.

    Uses the same tills and skip rules as ``collection_by_method`` so the sum
    of ``amount`` equals the Daily collection net for the same sources, except
    insurer receipts, which are not a till and are left out here. ``record`` is
    the invoice row and ``payment`` the receipt row, when there is one.
    """
    active = frozenset(sources) if sources is not None else sources_for()
    out: list = []

    def add(when, user_id, method, amount, module, source, ref_id, record=None, payment=None):
        if method is None or when is None:
            return
        amt = float(amount or 0)
        if abs(amt) < 0.005:
            return
        out.append({
            "when": when, "user_id": user_id, "method": method,
            "amount": amt, "module": module, "source": source, "ref_id": ref_id,
            "record": record, "payment": payment,
        })

    bill_types = []
    for s in active:
        bill_types.extend(_PAYMENT_BILL_TYPES.get(s, ()))
    if bill_types:
        q = (
            db.query(Payment, Bill)
            .join(Bill, Payment.bill_id == Bill.id)
            .join(Patient, Bill.patient_id == Patient.id)
            .filter(
                Bill.hospital_id == hospital_id,
                Bill.bill_type.in_(bill_types),
                _in_range(Payment.payment_date, d_from, d_to),
            )
        )
        for pay, bill in q.all():
            add(pay.payment_date, pay.received_by_id, _method_for_payment(pay, bill),
                pay.amount_paid, module_for_bill_type(bill.bill_type), "payment", pay.id,
                record=bill, payment=pay)

    if "opd" in active:
        linked = _linked_reference_ids(db, hospital_id, "consultation")
        q = db.query(Appointment).join(Patient, Appointment.patient_id == Patient.id).filter(
            Patient.hospital_id == hospital_id,
        )
        _ledger_entries(
            q, Appointment, sp.APPOINTMENT, "opd", d_from, d_to, add,
            skip=lambda a: a.id in linked,
            primary=Appointment.payment_date, fallback=Appointment.created_at,
            legacy_user=lambda a: a.booked_by_id,
        )
        legacy = q.filter(
            Appointment.amount_paid.is_(None),
            Appointment.payment_status == "paid",
            _receipt_day_filter(Appointment.payment_date, Appointment.created_at, d_from, d_to),
        )
        for apt in legacy.all():
            if apt.id in linked:
                continue
            add(apt.payment_date or apt.created_at, apt.booked_by_id,
                normalize_method(apt.payment_method), apt.final_amount, "opd", sp.APPOINTMENT, None, record=apt)

    if "lab" in active:
        linked_ids = _linked_reference_ids(db, hospital_id, "lab")
        linked_groups = set()
        if linked_ids:
            linked_groups = {
                row[0] for row in db.query(PatientLabOrder.lab_bill_group_id).filter(
                    PatientLabOrder.id.in_(linked_ids),
                    PatientLabOrder.lab_bill_group_id.isnot(None),
                ).all()
            }
        q = db.query(PatientLabOrder).join(Patient, PatientLabOrder.patient_id == Patient.id).filter(
            Patient.hospital_id == hospital_id,
            PatientLabOrder.admission_id.is_(None),
            PatientLabOrder.status != "cancelled",
            or_(PatientLabOrder.bill_to.is_(None), PatientLabOrder.bill_to == "patient"),
        )

        def _skip_lab(o):
            return o.id in linked_ids or bool(o.lab_bill_group_id and o.lab_bill_group_id in linked_groups)

        _ledger_entries(
            q, PatientLabOrder, sp.LAB_ORDER, "lab", d_from, d_to, add,
            skip=_skip_lab,
            primary=PatientLabOrder.payment_date, fallback=PatientLabOrder.order_date,
        )
        legacy = q.filter(
            PatientLabOrder.amount_paid.is_(None),
            PatientLabOrder.payment_status == "paid",
            _receipt_day_filter(PatientLabOrder.payment_date, PatientLabOrder.order_date, d_from, d_to),
        )
        for o in legacy.all():
            if _skip_lab(o):
                continue
            add(o.payment_date or o.order_date, None, normalize_method(o.payment_method),
                o.amount, "lab", sp.LAB_ORDER, None, record=o)

    if "pharmacy" in active:
        linked = _linked_reference_ids(db, hospital_id, "pharmacy")
        q = db.query(PharmacySale).filter(
            PharmacySale.hospital_id == hospital_id,
            or_(PharmacySale.billing_mode == "cash_at_pharmacy", PharmacySale.billing_mode.is_(None)),
        )
        _ledger_entries(q, PharmacySale, sp.PHARMACY_SALE, "pharmacy", d_from, d_to, add,
                        skip=lambda s_: s_.id in linked)
        legacy = q.filter(
            PharmacySale.amount_paid.is_(None),
            PharmacySale.status == "completed",
            _in_range(PharmacySale.sale_date, d_from, d_to),
        )
        for s_ in legacy.all():
            if s_.id in linked:
                continue
            add(s_.sale_date, s_.created_by, normalize_method(s_.payment_type),
                s_.grand_total, "pharmacy", sp.PHARMACY_SALE, None, record=s_)

    if "canteen" in active:
        linked = _linked_reference_ids(db, hospital_id, "canteen")
        q = db.query(CanteenSale).filter(CanteenSale.hospital_id == hospital_id)
        _ledger_entries(q, CanteenSale, sp.CANTEEN_SALE, "canteen", d_from, d_to, add,
                        skip=lambda s_: s_.id in linked)
        legacy = q.filter(
            CanteenSale.amount_paid.is_(None),
            CanteenSale.status == "completed",
            _in_range(CanteenSale.sale_date, d_from, d_to),
        )
        for s_ in legacy.all():
            if s_.id in linked:
                continue
            add(s_.sale_date, s_.created_by_id, normalize_method(s_.payment_type),
                s_.grand_total, "canteen", sp.CANTEEN_SALE, None, record=s_)

    if "inpatient" in active:
        q = (
            db.query(AdmissionDeposit)
            .join(Admission, AdmissionDeposit.admission_id == Admission.id)
            .join(Patient, Admission.patient_id == Patient.id)
            .filter(
                AdmissionDeposit.hospital_id == hospital_id,
                _in_range(AdmissionDeposit.received_at, d_from, d_to),
            )
        )
        for d in q.all():
            amt = float(d.amount or 0)
            if (d.deposit_type or "") == "refund":
                amt = -abs(amt)
            add(d.received_at, d.received_by_id, normalize_method(d.payment_method),
                amt, "inpatient", "deposit", d.id, record=d, payment=d)
    return out


def _pharmacy_return_refunds(db: Session, hospital_id: int, d_from: date, d_to: date) -> list:
    """Confirmed pharmacy sale returns settled in money (not adjusted)."""
    rows = db.query(PharmacySaleReturn).filter(
        PharmacySaleReturn.hospital_id == hospital_id,
        PharmacySaleReturn.status == "confirmed",
        PharmacySaleReturn.settlement_method.in_(("cash", "upi", "card")),
        PharmacySaleReturn.settlement_amount > 0,
        # Same day as ``settled_at or confirmed_at or return_date`` below;
        # the Python check stays as the authoritative filter.
        _in_range(
            sql_func.coalesce(
                PharmacySaleReturn.settled_at,
                PharmacySaleReturn.confirmed_at,
                PharmacySaleReturn.return_date,
            ),
            d_from, d_to,
        ),
    ).all()
    out = []
    for r in rows:
        when = r.settled_at or r.confirmed_at or r.return_date
        day = _as_date(when)
        if not day or day < d_from or day > d_to:
            continue
        out.append(r)
    return out


def collection_by_cashier(
    db: Session,
    hospital_id: int,
    d_from: date,
    d_to: date,
    *,
    module: Optional[str] = None,
    user_id: Optional[int] = None,
    time_from: Optional[str] = None,
    time_to: Optional[str] = None,
    include_pharmacy_returns: bool = True,
) -> dict:
    t_from = parse_time(time_from)
    t_to = parse_time(time_to)
    sources = sources_for(module=module) if _module_from_filter(module) else None
    entries = collection_entries(db, hospital_id, d_from, d_to, sources)

    want_pharmacy = sources is None or "pharmacy" in sources
    if include_pharmacy_returns and want_pharmacy:
        for r in _pharmacy_return_refunds(db, hospital_id, d_from, d_to):
            entries.append({
                "when": r.settled_at or r.confirmed_at or r.return_date,
                "user_id": r.confirmed_by or r.created_by,
                "method": normalize_method(r.settlement_method),
                "amount": -abs(float(r.settlement_amount or 0)),
                "module": "pharmacy", "source": "pharmacy_return", "ref_id": r.id,
            })

    entries = [e for e in entries if _in_window(e["when"], t_from, t_to)]
    if user_id:
        entries = [e for e in entries if e["user_id"] == user_id]

    names = user_names(db, {e["user_id"] for e in entries})

    def _blank():
        return {**{m: 0.0 for m in MODE_BUCKETS}, "collected": 0.0, "refunds": 0.0, "net": 0.0, "receipts": 0}

    per_day: dict = {}
    per_user: dict = {}
    for e in entries:
        uid = e["user_id"]
        day = _as_date(e["when"]).isoformat()
        for key, store in (((uid, day), per_day), (uid, per_user)):
            row = store.setdefault(key, _blank())
            amt = e["amount"]
            row[_mode_bucket(e["method"])] += amt
            if amt >= 0:
                row["collected"] += amt
                row["receipts"] += 1
            else:
                row["refunds"] += -amt
            row["net"] += amt

    def _finish(row):
        for k in (*MODE_BUCKETS, "collected", "refunds", "net"):
            row[k] = _r(row[k])
        return row

    def _name(uid):
        return names.get(uid) or ("Not recorded" if uid is None else f"User #{uid}")

    rows = []
    for (uid, day), row in per_day.items():
        rows.append({"user_id": uid, "user_name": _name(uid), "date": day, **_finish(row)})
    rows.sort(key=lambda x: (x["date"], x["user_name"]))
    by_user = [
        {"user_id": uid, "user_name": _name(uid), **_finish(row)}
        for uid, row in per_user.items()
    ]
    by_user.sort(key=lambda x: (-x["net"], x["user_name"]))
    totals = _blank()
    for row in by_user:
        for k in (*MODE_BUCKETS, "collected", "refunds", "net", "receipts"):
            totals[k] += row[k]
    _finish(totals)
    return {
        "date_from": d_from.isoformat(),
        "date_to": d_to.isoformat(),
        "module": module or "all",
        "time_from": time_from or None,
        "time_to": time_to or None,
        "modes": list(MODE_BUCKETS),
        "rows": rows,
        "by_user": by_user,
        "totals": totals,
    }


# ---------------------------------------------------------------------------
# 3. Refund register
# ---------------------------------------------------------------------------

def refund_register(
    db: Session,
    hospital_id: int,
    d_from: date,
    d_to: date,
    *,
    module: Optional[str] = None,
    patient_id: Optional[int] = None,
    user_id: Optional[int] = None,
    mode: Optional[str] = None,
) -> dict:
    mod = _module_from_filter(module)
    rows: list = []

    # Bill-table refunds: negative Payment rows. Same rule as the Daily
    # collection: admission bills only count TPA split reversals (patient
    # cash on an admission is refunded through deposits).
    q = (
        db.query(Payment, Bill)
        .join(Bill, Payment.bill_id == Bill.id)
        .options(joinedload(Bill.patient))
        .filter(
            Bill.hospital_id == hospital_id,
            Payment.amount_paid < 0,
            _in_range(Payment.payment_date, d_from, d_to),
        )
    )
    if patient_id:
        q = q.filter(Bill.patient_id == patient_id)
    parent_ids = set()
    pairs = []
    for pay, bill in q.all():
        method = _method_for_payment(pay, bill)
        if method is None:
            continue
        pairs.append((pay, bill, method))
        if pay.parent_payment_id:
            parent_ids.add(pay.parent_payment_id)
    parents = {}
    if parent_ids:
        parents = {p.id: p for p in db.query(Payment).filter(Payment.id.in_(parent_ids)).all()}
    for pay, bill, method in pairs:
        parent = parents.get(pay.parent_payment_id)
        reason = (parent.reversal_reason if parent is not None and parent.reversal_reason else None) \
            or _reason_from_notes(pay.notes)
        m = module_for_bill_type(bill.bill_type)
        rows.append({
            "date": _iso(pay.payment_date),
            "module": m,
            "module_label": _label(m),
            "receipt_number": pay.payment_number,
            "bill_number": bill.bill_number,
            "original_receipt": parent.payment_number if parent is not None else None,
            "patient_id": bill.patient_id,
            "patient_name": _patient_name(bill.patient),
            "amount": _r(abs(pay.amount_paid)),
            "mode": method,
            "user_id": pay.received_by_id,
            "reason": reason,
            "source": "payment",
        })

    # Service-ledger refunds (negative service_payments rows).
    sq = db.query(ServicePayment).filter(
        ServicePayment.amount < 0,
        _in_range(ServicePayment.payment_date, d_from, d_to),
        or_(ServicePayment.hospital_id == hospital_id, ServicePayment.hospital_id.is_(None)),
    )
    src_models = {
        sp.APPOINTMENT: (Appointment, "opd"),
        sp.LAB_ORDER: (PatientLabOrder, "lab"),
        sp.PHARMACY_SALE: (PharmacySale, "pharmacy"),
        sp.CANTEEN_SALE: (CanteenSale, "canteen"),
    }
    sp_rows = sq.all()
    # One query per source table instead of one per refund row.
    src_objs: dict = {}
    for st, (model, _m) in src_models.items():
        ids = {p.source_id for p in sp_rows if p.source_type == st}
        if not ids:
            continue
        mq = db.query(model).filter(model.id.in_(ids))
        if model in (Appointment, PatientLabOrder):
            mq = mq.options(joinedload(model.patient))
        src_objs[st] = {o.id: o for o in mq.all()}
    for pay in sp_rows:
        model, m = src_models.get(pay.source_type, (None, pay.source_type))
        obj = src_objs.get(pay.source_type, {}).get(pay.source_id) if model else None
        number, pid, pname = None, None, ""
        if obj is not None:
            if model is Appointment:
                if obj.patient and obj.patient.hospital_id != hospital_id:
                    continue
                number, pid, pname = obj.appointment_number, obj.patient_id, _patient_name(obj.patient)
            elif model is PatientLabOrder:
                if obj.patient and obj.patient.hospital_id != hospital_id:
                    continue
                number = obj.lab_bill_number or obj.order_number
                pid, pname = obj.patient_id, _patient_name(obj.patient)
            elif model is PharmacySale:
                if obj.hospital_id != hospital_id:
                    continue
                number, pname = obj.sale_number, obj.patient_name or ""
            else:
                if obj.hospital_id != hospital_id:
                    continue
                number, pname = obj.sale_number, obj.customer_name or ""
        elif pay.hospital_id != hospital_id:
            continue
        if patient_id and pid != patient_id:
            continue
        rows.append({
            "date": _iso(pay.payment_date),
            "module": m,
            "module_label": _label(m),
            "receipt_number": f"SP-{pay.id}",
            "bill_number": number,
            "original_receipt": None,
            "patient_id": pid,
            "patient_name": pname,
            "amount": _r(abs(pay.amount)),
            "mode": normalize_method(pay.payment_method) or pay.payment_method,
            "user_id": pay.received_by_id,
            "reason": pay.notes,
            "source": "service_payment",
        })

    # Inpatient deposit refunds.
    dq = (
        db.query(AdmissionDeposit, Admission)
        .join(Admission, AdmissionDeposit.admission_id == Admission.id)
        .options(joinedload(Admission.patient))
        .filter(
            AdmissionDeposit.hospital_id == hospital_id,
            AdmissionDeposit.deposit_type == "refund",
            _in_range(AdmissionDeposit.received_at, d_from, d_to),
        )
    )
    if patient_id:
        dq = dq.filter(Admission.patient_id == patient_id)
    for dep, adm in dq.all():
        rows.append({
            "date": _iso(dep.received_at),
            "module": "inpatient",
            "module_label": _label("inpatient"),
            "receipt_number": dep.deposit_number,
            "bill_number": adm.admission_number,
            "original_receipt": None,
            "patient_id": adm.patient_id,
            "patient_name": _patient_name(adm.patient),
            "amount": _r(abs(dep.amount)),
            "mode": normalize_method(dep.payment_method) or dep.payment_method,
            "user_id": dep.received_by_id,
            "reason": dep.notes,
            "source": "deposit_refund",
        })

    # Pharmacy counter returns paid back in money.
    if not patient_id:
        sale_ids = set()
        returns = _pharmacy_return_refunds(db, hospital_id, d_from, d_to)
        for r in returns:
            if r.sale_id:
                sale_ids.add(r.sale_id)
        sales = {}
        if sale_ids:
            sales = {s.id: s for s in db.query(PharmacySale).filter(PharmacySale.id.in_(sale_ids)).all()}
        for r in returns:
            sale = sales.get(r.sale_id)
            rows.append({
                "date": _iso(r.settled_at or r.confirmed_at or r.return_date),
                "module": "pharmacy",
                "module_label": _label("pharmacy"),
                "receipt_number": r.return_number,
                "bill_number": sale.sale_number if sale is not None else None,
                "original_receipt": None,
                "patient_id": None,
                "patient_name": r.patient_name or "",
                "amount": _r(r.settlement_amount),
                "mode": normalize_method(r.settlement_method) or r.settlement_method,
                "user_id": r.confirmed_by or r.created_by,
                "reason": r.reason,
                "source": "pharmacy_return",
            })

    if mod:
        rows = [r for r in rows if r["module"] == mod]
    if user_id:
        rows = [r for r in rows if r["user_id"] == user_id]
    if mode:
        rows = [r for r in rows if _mode_bucket(r["mode"]) == _mode_bucket(mode) and
                (mode in MODE_BUCKETS or r["mode"] == mode)]

    names = user_names(db, {r["user_id"] for r in rows})
    for r in rows:
        r["user_name"] = names.get(r["user_id"]) or ("Not recorded" if r["user_id"] is None else f"User #{r['user_id']}")
    rows.sort(key=lambda x: (x["date"] or "", x["receipt_number"] or ""))

    by_module = defaultdict(lambda: {"count": 0, "amount": 0.0})
    by_mode = defaultdict(lambda: {"count": 0, "amount": 0.0})
    for r in rows:
        by_module[r["module"]]["count"] += 1
        by_module[r["module"]]["amount"] += r["amount"]
        by_mode[r["mode"]]["count"] += 1
        by_mode[r["mode"]]["amount"] += r["amount"]
    return {
        "date_from": d_from.isoformat(),
        "date_to": d_to.isoformat(),
        "module": module or "all",
        "rows": rows,
        "by_module": [
            {"module": k, "module_label": _label(k), "count": v["count"], "amount": _r(v["amount"])}
            for k, v in sorted(by_module.items())
        ],
        "by_mode": [
            {"mode": k, "count": v["count"], "amount": _r(v["amount"])}
            for k, v in sorted(by_mode.items())
        ],
        "totals": {"count": len(rows), "amount": _r(sum(r["amount"] for r in rows))},
    }


# ---------------------------------------------------------------------------
# 4. Discount / concession register
# ---------------------------------------------------------------------------

_DISCOUNT_NOTE = re.compile(r"\[DISCOUNT by user (\d+) on [^\]]*\]:[^—\n]*—\s*(.*)")


def discount_register(
    db: Session,
    hospital_id: int,
    d_from: date,
    d_to: date,
    *,
    module: Optional[str] = None,
    patient_id: Optional[int] = None,
    user_id: Optional[int] = None,
    min_pct: Optional[float] = None,
) -> dict:
    mod = _module_from_filter(module)
    rows: list = []

    def push(**kw):
        gross = float(kw.get("gross") or 0)
        disc = float(kw.get("discount") or 0)
        kw["gross"] = _r(gross)
        kw["discount"] = _r(disc)
        kw["net"] = _r(gross - disc)
        kw["discount_pct"] = round(disc * 100.0 / gross, 2) if gross > 0 else 0.0
        kw["module_label"] = _label(kw["module"])
        rows.append(kw)

    # Bill-table invoices (admission, day care, physio, catch-up, ledger OPD...).
    if mod not in ("lab", "canteen") or mod is None:
        bq = db.query(Bill).options(joinedload(Bill.patient)).filter(
            Bill.hospital_id == hospital_id,
            Bill.discount_amount > 0,
            Bill.status != "cancelled",
            Bill.bill_type != "credit_note",
            _in_range(Bill.bill_date, d_from, d_to),
        )
        if patient_id:
            bq = bq.filter(Bill.patient_id == patient_id)
        bills = [b for b in bq.all() if (b.bill_subtype or "final") not in _SKIP_BILL_SUBTYPES]
        audit_by_bill: dict = {}
        if bills:
            for a in _hospital_audit(db, hospital_id, ("apply_discount",)).filter(
                AuditLog.resource_type == "Bill",
                AuditLog.resource_id.in_([str(b.id) for b in bills]),
            ).order_by(AuditLog.timestamp.asc()).all():
                audit_by_bill[a.resource_id] = a  # keep the latest
        for b in bills:
            a = audit_by_bill.get(str(b.id))
            given_by = b.created_by_id
            basis = "bill_creator"
            reason = None
            if a is not None:
                given_by, basis = a.user_id, "audit_log"
                reason = _details(a).get("reason")
            else:
                hits = _DISCOUNT_NOTE.findall(b.notes or "")
                if hits:
                    given_by, basis = int(hits[-1][0]), "bill_notes"
                    reason = hits[-1][1].strip() or None
            push(
                date=_iso(b.bill_date), module=module_for_bill_type(b.bill_type),
                number=b.bill_number, patient_id=b.patient_id, patient_name=_patient_name(b.patient),
                gross=float(b.subtotal or 0) + float(b.tax_amount or 0),
                discount=b.discount_amount, user_id=given_by, given_by_basis=basis,
                approved_by=None, reason=reason,
            )

    if mod in (None, "opd"):
        aq = db.query(Appointment).join(Patient, Appointment.patient_id == Patient.id).options(
            contains_eager(Appointment.patient),
        ).filter(
            Patient.hospital_id == hospital_id,
            Appointment.discount_amount > 0,
            _in_range(Appointment.appointment_date, d_from, d_to),
        )
        if patient_id:
            aq = aq.filter(Appointment.patient_id == patient_id)
        for a in aq.all():
            if (a.payment_status or "") in _SKIP_APT:
                continue
            push(
                date=_iso(a.appointment_date), module="opd", number=a.appointment_number,
                patient_id=a.patient_id, patient_name=_patient_name(a.patient),
                gross=float(a.consultation_fee or 0) + float(a.registration_fee or 0),
                discount=a.discount_amount, user_id=a.booked_by_id, given_by_basis="booked_by",
                approved_by=None, reason=a.payment_notes or None,
            )

    if mod in (None, "lab"):
        lq = db.query(PatientLabOrder).join(Patient, PatientLabOrder.patient_id == Patient.id).options(
            contains_eager(PatientLabOrder.patient),
        ).filter(
            Patient.hospital_id == hospital_id,
            PatientLabOrder.discount_amount > 0,
            PatientLabOrder.inpatient_bill_id.is_(None),
            _in_range(PatientLabOrder.created_at, d_from, d_to),
        )
        if patient_id:
            lq = lq.filter(PatientLabOrder.patient_id == patient_id)
        groups: dict = {}
        for o in lq.all():
            if (o.payment_status or "") in _SKIP_LAB:
                continue
            groups.setdefault(o.lab_bill_group_id or f"o{o.id}", []).append(o)
        all_ids = [o.id for orders in groups.values() for o in orders]
        first_collector = {}
        if all_ids:
            for pay in sp.payments_for(db, sp.LAB_ORDER, all_ids):
                if pay.amount > 0 and pay.source_id not in first_collector:
                    first_collector[pay.source_id] = pay.received_by_id
        for orders in groups.values():
            o0 = orders[0]
            collector = next((first_collector.get(o.id) for o in orders if first_collector.get(o.id)), None)
            push(
                date=_iso(o0.created_at), module="lab", number=o0.lab_bill_number or o0.order_number,
                patient_id=o0.patient_id, patient_name=_patient_name(o0.patient),
                gross=sum(float(o.amount or 0) for o in orders),
                discount=sum(float(o.discount_amount or 0) for o in orders),
                user_id=collector, given_by_basis="first_collector" if collector else None,
                approved_by=None, reason=None,
            )

    if mod in (None, "pharmacy") and not patient_id:
        for s_ in db.query(PharmacySale).filter(
            PharmacySale.hospital_id == hospital_id,
            PharmacySale.status == "completed",
            or_(PharmacySale.discount_total > 0, PharmacySale.bill_discount_amount > 0),
            _in_range(PharmacySale.sale_date, d_from, d_to),
        ).all():
            disc = float(s_.discount_total or 0) + float(s_.bill_discount_amount or 0)
            m = "pharmacy_ip" if (s_.billing_mode or "") == "inpatient_bill" else "pharmacy"
            push(
                date=_iso(s_.sale_date), module=m, number=s_.sale_number,
                patient_id=None, patient_name=s_.patient_name or "",
                gross=float(s_.grand_total or 0) + disc, discount=disc,
                user_id=s_.created_by, given_by_basis="sale_creator",
                approved_by=None, reason=None,
            )

    if mod in (None, "canteen") and not patient_id:
        for s_ in db.query(CanteenSale).filter(
            CanteenSale.hospital_id == hospital_id,
            CanteenSale.status == "completed",
            CanteenSale.discount_amount > 0,
            _in_range(CanteenSale.sale_date, d_from, d_to),
        ).all():
            push(
                date=_iso(s_.sale_date), module="canteen", number=s_.sale_number,
                patient_id=None, patient_name=s_.customer_name or "",
                gross=s_.subtotal, discount=s_.discount_amount,
                user_id=s_.created_by_id, given_by_basis="sale_creator",
                approved_by=None, reason=None,
            )

    if mod:
        rows = [r for r in rows if r["module"] == mod]
    if user_id:
        rows = [r for r in rows if r["user_id"] == user_id]
    if min_pct is not None:
        rows = [r for r in rows if r["discount_pct"] >= float(min_pct) - 1e-9]

    names = user_names(db, {r["user_id"] for r in rows})
    for r in rows:
        r["user_name"] = names.get(r["user_id"]) or ("Not recorded" if r["user_id"] is None else f"User #{r['user_id']}")
    rows.sort(key=lambda x: (x["date"] or "", x["number"] or ""))

    def _group(key_fn, label_fn):
        acc = {}
        for r in rows:
            k = key_fn(r)
            g = acc.setdefault(k, {"count": 0, "gross": 0.0, "discount": 0.0, "label": label_fn(r)})
            g["count"] += 1
            g["gross"] += r["gross"]
            g["discount"] += r["discount"]
        out = []
        for k, g in acc.items():
            out.append({
                "key": k, "label": g["label"], "count": g["count"], "gross": _r(g["gross"]),
                "discount": _r(g["discount"]),
                "discount_pct": round(g["discount"] * 100.0 / g["gross"], 2) if g["gross"] > 0 else 0.0,
            })
        out.sort(key=lambda x: -x["discount"])
        return out

    gross = sum(r["gross"] for r in rows)
    disc = sum(r["discount"] for r in rows)
    return {
        "date_from": d_from.isoformat(),
        "date_to": d_to.isoformat(),
        "module": module or "all",
        "min_pct": min_pct,
        "rows": rows,
        "by_user": _group(lambda r: r["user_id"], lambda r: r["user_name"]),
        "by_module": _group(lambda r: r["module"], lambda r: r["module_label"]),
        "totals": {
            "count": len(rows), "gross": _r(gross), "discount": _r(disc),
            "discount_pct": round(disc * 100.0 / gross, 2) if gross > 0 else 0.0,
        },
    }


# ---------------------------------------------------------------------------
# 5. Cancelled / voided / edited bills
# ---------------------------------------------------------------------------

EVENT_LABELS = {
    "cancelled": "Cancelled",
    "voided": "Voided",
    "edited": "Edited",
    "discount": "Discount applied",
    "tax": "Tax changed",
    "credit_note": "Credit note",
    "deleted": "Deleted",
}


def bill_change_register(
    db: Session,
    hospital_id: int,
    d_from: date,
    d_to: date,
    *,
    module: Optional[str] = None,
    event: Optional[str] = None,
    user_id: Optional[int] = None,
) -> dict:
    mod = _module_from_filter(module)
    rows: list = []

    def push(**kw):
        kw["module_label"] = _label(kw["module"])
        kw["event_label"] = EVENT_LABELS.get(kw["event"], kw["event"])
        kw["amount"] = _r(kw.get("amount"))
        if kw.get("previous_amount") is not None:
            kw["previous_amount"] = _r(kw["previous_amount"])
        rows.append(kw)

    # OPD consultation bills cancelled on the appointment row.
    for a in db.query(Appointment).join(Patient, Appointment.patient_id == Patient.id).options(
        contains_eager(Appointment.patient),
    ).filter(
        Patient.hospital_id == hospital_id,
        Appointment.bill_cancelled_at.isnot(None),
        _in_range(Appointment.bill_cancelled_at, d_from, d_to),
    ).all():
        push(event="cancelled", at=_iso(a.bill_cancelled_at), module="opd", number=a.appointment_number,
             patient_id=a.patient_id, patient_name=_patient_name(a.patient), amount=a.final_amount,
             previous_amount=None, user_id=a.bill_cancelled_by, reason=a.bill_cancelled_reason,
             bill_date=_iso(a.appointment_date))

    # Lab bills cancelled (one row per bill group).
    lab_groups: dict = {}
    for o in db.query(PatientLabOrder).join(Patient, PatientLabOrder.patient_id == Patient.id).options(
        contains_eager(PatientLabOrder.patient),
    ).filter(
        Patient.hospital_id == hospital_id,
        PatientLabOrder.bill_cancelled_at.isnot(None),
        _in_range(PatientLabOrder.bill_cancelled_at, d_from, d_to),
    ).all():
        lab_groups.setdefault(o.lab_bill_group_id or f"o{o.id}", []).append(o)
    for orders in lab_groups.values():
        o0 = orders[0]
        push(event="cancelled", at=_iso(o0.bill_cancelled_at), module="lab",
             number=o0.lab_bill_number or o0.order_number, patient_id=o0.patient_id,
             patient_name=_patient_name(o0.patient),
             amount=sum(float(o.amount or 0) - float(o.discount_amount or 0) for o in orders),
             previous_amount=None, user_id=o0.bill_cancelled_by, reason=o0.bill_cancelled_reason,
             bill_date=_iso(o0.created_at))

    # Pharmacy and canteen POS voids.
    for s_ in db.query(PharmacySale).filter(
        PharmacySale.hospital_id == hospital_id,
        PharmacySale.status == "voided",
        PharmacySale.voided_at.isnot(None),
        _in_range(PharmacySale.voided_at, d_from, d_to),
    ).all():
        m = "pharmacy_ip" if (s_.billing_mode or "") == "inpatient_bill" else "pharmacy"
        push(event="voided", at=_iso(s_.voided_at), module=m, number=s_.sale_number,
             patient_id=None, patient_name=s_.patient_name or "", amount=s_.grand_total,
             previous_amount=None, user_id=s_.voided_by, reason=s_.void_reason,
             bill_date=_iso(s_.sale_date))
    for s_ in db.query(CanteenSale).filter(
        CanteenSale.hospital_id == hospital_id,
        CanteenSale.status == "voided",
        CanteenSale.voided_at.isnot(None),
        _in_range(CanteenSale.voided_at, d_from, d_to),
    ).all():
        push(event="voided", at=_iso(s_.voided_at), module="canteen", number=s_.sale_number,
             patient_id=None, patient_name=s_.customer_name or "", amount=s_.grand_total,
             previous_amount=None, user_id=s_.voided_by_id, reason=s_.void_reason,
             bill_date=_iso(s_.sale_date))

    # Bill-table cancellations: the Bill row has no cancelled_by/at columns,
    # so who/when/why come from the audit log.
    # Only bills dated in the period can be listed by the no-audit fallback
    # below, so the bill_date filter is pushed into SQL (was: every
    # cancelled bill ever, filtered in Python).
    cancelled_bills = {
        b.id: b for b in db.query(Bill).options(joinedload(Bill.patient)).filter(
            Bill.hospital_id == hospital_id, Bill.status == "cancelled",
            _in_range(Bill.bill_date, d_from, d_to),
        ).all()
    }
    seen_cancel = set()
    audit_rows = _hospital_audit(
        db, hospital_id,
        ("cancel_bill", "cancel_admission_bill", "edit_bill", "apply_discount", "apply_tax",
         "delete_cancelled_bill"),
    ).filter(_in_range(AuditLog.timestamp, d_from, d_to)).order_by(AuditLog.timestamp.asc()).all()

    bill_ids = set()
    apt_ids = set()
    lab_ids = set()
    for a in audit_rows:
        try:
            rid = int(a.resource_id) if a.resource_id else None
        except ValueError:
            rid = None
        if rid is None:
            continue
        if a.resource_type == "Appointment":
            apt_ids.add(rid)
        elif a.resource_type == "PatientLabOrder":
            lab_ids.add(rid)
        else:
            bill_ids.add(rid)
    bills = {}
    if bill_ids:
        bills = {b.id: b for b in db.query(Bill).options(joinedload(Bill.patient)).filter(
            Bill.id.in_(bill_ids), Bill.hospital_id == hospital_id).all()}
    apts = {}
    if apt_ids:
        apts = {a.id: a for a in db.query(Appointment).join(Patient, Appointment.patient_id == Patient.id).filter(
            Appointment.id.in_(apt_ids), Patient.hospital_id == hospital_id).all()}
    labs = {}
    if lab_ids:
        labs = {o.id: o for o in db.query(PatientLabOrder).join(Patient, PatientLabOrder.patient_id == Patient.id).filter(
            PatientLabOrder.id.in_(lab_ids), Patient.hospital_id == hospital_id).all()}

    for a in audit_rows:
        d = _details(a)
        rid = int(a.resource_id) if (a.resource_id or "").isdigit() else None
        reason = d.get("reason")
        if a.action in ("cancel_bill", "cancel_admission_bill"):
            # Appointment / lab cancels are already listed from their own rows.
            if a.action == "cancel_bill" and a.resource_type in ("consultation", "lab"):
                b = bills.get(rid)
                if b is None or b.bill_type != a.resource_type or b.status != "cancelled":
                    continue
            b = bills.get(rid)
            if b is None:
                continue
            seen_cancel.add(b.id)
            push(event="cancelled", at=_iso(a.timestamp), module=module_for_bill_type(b.bill_type),
                 number=b.bill_number, patient_id=b.patient_id, patient_name=_patient_name(b.patient),
                 amount=b.total_amount, previous_amount=None, user_id=a.user_id,
                 reason=reason or _reason_from_notes(a.description), bill_date=_iso(b.bill_date))
        elif a.action == "delete_cancelled_bill":
            push(event="deleted", at=_iso(a.timestamp), module=module_for_bill_type(a.resource_type),
                 number=d.get("bill_number") or a.resource_id, patient_id=None, patient_name="",
                 amount=d.get("total_amount") or 0, previous_amount=None, user_id=a.user_id,
                 reason=reason or a.description, bill_date=None)
        else:
            kind = {"edit_bill": "edited", "apply_discount": "discount", "apply_tax": "tax"}[a.action]
            if a.resource_type == "Appointment":
                obj = apts.get(rid)
                if obj is None:
                    continue
                push(event=kind, at=_iso(a.timestamp), module="opd", number=obj.appointment_number,
                     patient_id=obj.patient_id, patient_name=_patient_name(obj.patient),
                     amount=d.get("final_amount", obj.final_amount),
                     previous_amount=d.get("previous_amount"), user_id=a.user_id, reason=reason,
                     bill_date=_iso(obj.appointment_date))
            elif a.resource_type == "PatientLabOrder":
                obj = labs.get(rid)
                if obj is None:
                    continue
                push(event=kind, at=_iso(a.timestamp), module="lab",
                     number=obj.lab_bill_number or obj.order_number, patient_id=obj.patient_id,
                     patient_name=_patient_name(obj.patient), amount=d.get("total_amount") or 0,
                     previous_amount=d.get("previous_amount"), user_id=a.user_id, reason=reason,
                     bill_date=_iso(obj.created_at))
            else:
                b = bills.get(rid)
                if b is None:
                    continue
                amount = d.get("total_amount")
                if amount is None:
                    amount = b.total_amount
                push(event=kind, at=_iso(a.timestamp), module=module_for_bill_type(b.bill_type),
                     number=b.bill_number, patient_id=b.patient_id, patient_name=_patient_name(b.patient),
                     amount=amount, previous_amount=d.get("previous_amount"), user_id=a.user_id,
                     reason=reason, bill_date=_iso(b.bill_date),
                     discount_amount=d.get("discount_amount"))

    # Cancelled bills without an audit row (older data): when/who unknown,
    # listed by bill date so they are not lost.
    pending = []
    for b in cancelled_bills.values():
        if b.id in seen_cancel:
            continue
        bd = _as_date(b.bill_date)
        if not bd or bd < d_from or bd > d_to:
            continue
        pending.append(b)
    # One audit lookup for all candidates instead of one per bill.
    cancel_audit_keys = set()
    if pending:
        for rid, rtype in _hospital_audit(db, hospital_id, ("cancel_bill", "cancel_admission_bill")).filter(
            AuditLog.resource_id.in_([str(b.id) for b in pending]),
        ).with_entities(AuditLog.resource_id, AuditLog.resource_type).all():
            cancel_audit_keys.add((rid, rtype))
    for b in pending:
        if any((str(b.id), t) in cancel_audit_keys for t in (b.bill_type, "Bill")):
            continue  # cancelled outside the selected period
        push(event="cancelled", at=None, module=module_for_bill_type(b.bill_type), number=b.bill_number,
             patient_id=b.patient_id, patient_name=_patient_name(b.patient), amount=b.total_amount,
             previous_amount=None, user_id=None, reason=_reason_from_notes(b.notes),
             bill_date=_iso(b.bill_date))

    # Credit notes issued.
    cns = db.query(Bill).options(joinedload(Bill.patient)).filter(
        Bill.hospital_id == hospital_id,
        Bill.bill_type == "credit_note",
        _in_range(Bill.bill_date, d_from, d_to),
    ).all()
    parent_ids = {c.parent_bill_id for c in cns if c.parent_bill_id}
    parents = {}
    if parent_ids:
        parents = {b.id: b for b in db.query(Bill).filter(Bill.id.in_(parent_ids)).all()}
    for c in cns:
        parent = parents.get(c.parent_bill_id)
        m = module_for_bill_type(parent.bill_type) if parent is not None else "catch_up"
        push(event="credit_note", at=_iso(c.bill_date), module=m, number=c.bill_number,
             patient_id=c.patient_id, patient_name=_patient_name(c.patient), amount=abs(float(c.total_amount or 0)),
             previous_amount=None, user_id=c.created_by_id, reason=c.notes,
             bill_date=_iso(parent.bill_date) if parent is not None else None,
             parent_bill_number=parent.bill_number if parent is not None else None)

    if mod:
        rows = [r for r in rows if r["module"] == mod]
    if event:
        rows = [r for r in rows if r["event"] == event]
    if user_id:
        rows = [r for r in rows if r["user_id"] == user_id]
    names = user_names(db, {r["user_id"] for r in rows})
    for r in rows:
        r["user_name"] = names.get(r["user_id"]) or ("Not recorded" if r["user_id"] is None else f"User #{r['user_id']}")
    rows.sort(key=lambda x: (x["at"] or x["bill_date"] or "", x["number"] or ""))

    by_event = defaultdict(lambda: {"count": 0, "amount": 0.0})
    for r in rows:
        by_event[r["event"]]["count"] += 1
        by_event[r["event"]]["amount"] += r["amount"]
    return {
        "date_from": d_from.isoformat(),
        "date_to": d_to.isoformat(),
        "module": module or "all",
        "rows": rows,
        "by_event": [
            {"event": k, "event_label": EVENT_LABELS.get(k, k), "count": v["count"], "amount": _r(v["amount"])}
            for k, v in sorted(by_event.items())
        ],
        "totals": {"count": len(rows), "amount": _r(sum(r["amount"] for r in rows))},
    }


# ---------------------------------------------------------------------------
# 6. Revenue by service / category / department / package
# ---------------------------------------------------------------------------

REVENUE_GROUPS = ("service", "category", "department", "module")


def _humanize(value: Optional[str]) -> str:
    text = (value or "").strip()
    if not text:
        return "Other"
    return text.replace("_", " ").strip().capitalize()


def revenue_by_service(
    db: Session,
    hospital_id: int,
    d_from: date,
    d_to: date,
    *,
    module: Optional[str] = None,
    group_by: str = "service",
) -> dict:
    """Line-level revenue for the same invoices the Sales register counts.

    Bill-level discounts are spread over the bill's lines pro rata. Admission
    bill pharmacy lines are left out because those sales are counted as
    Pharmacy (IP) from the pharmacy ledger (same rule as the Sales register).
    """
    mod = _module_from_filter(module)
    lines: list = []

    def add(service, category, mod_key, dept, qty, gross, discount, doc):
        lines.append({
            "service": service or "Other", "category": category or "Other",
            "module": mod_key, "department": dept or _label(mod_key),
            "qty": float(qty or 0), "gross": float(gross or 0), "discount": float(discount or 0),
            "doc": doc,
        })

    doctor_ids = set()

    # Appointments (OPD consults).
    apts = db.query(Appointment).join(Patient, Appointment.patient_id == Patient.id).filter(
        Patient.hospital_id == hospital_id,
        _in_range(Appointment.appointment_date, d_from, d_to),
    ).all()
    apts = [a for a in apts if (a.payment_status or "") not in _SKIP_APT]
    doctor_ids.update(a.doctor_id for a in apts if a.doctor_id)

    # Bills.
    bills = db.query(Bill).options(joinedload(Bill.items)).filter(
        Bill.hospital_id == hospital_id,
        Bill.status != "cancelled",
        Bill.bill_type != "credit_note",
        _in_range(Bill.bill_date, d_from, d_to),
    ).all()
    bills = [b for b in bills if (b.bill_subtype or "final") not in _SKIP_BILL_SUBTYPES]
    adm_ids = {b.reference_id for b in bills if b.bill_type == "admission" and b.reference_id}
    admissions = {}
    if adm_ids:
        admissions = {a.id: a for a in db.query(Admission).filter(Admission.id.in_(adm_ids)).all()}
        doctor_ids.update(a.admitting_doctor_id for a in admissions.values() if a.admitting_doctor_id)

    doctors = {}
    if doctor_ids:
        doctors = {u.id: u for u in db.query(User).filter(User.id.in_(doctor_ids)).all()}

    def _dept(doctor_id, fallback):
        u = doctors.get(doctor_id)
        spec = (getattr(u, "specialization", None) or "").strip() if u else ""
        return spec or fallback

    for a in apts:
        dept = _dept(a.doctor_id, "General OPD")
        consult = float(a.consultation_fee or 0)
        reg = float(a.registration_fee or 0)
        base = consult + reg
        disc = float(a.discount_amount or 0)
        if base <= 0 and float(a.final_amount or 0) > 0:
            consult, base = float(a.final_amount), float(a.final_amount)
        doc = f"apt:{a.id}"
        if consult > 0:
            add("Consultation", "Consultation", "opd", dept, 1, consult,
                disc * consult / base if base else 0, doc)
        if reg > 0:
            add("Registration fee", "Registration", "opd", dept, 1, reg,
                disc * reg / base if base else 0, doc)

    for b in bills:
        m = module_for_bill_type(b.bill_type)
        items = [it for it in (b.items or [])]
        if m == "inpatient":
            items = [it for it in items if not is_pharmacy_sourced_item(it)]
        all_gross = sum(float(it.total_price or 0) for it in (b.items or []))
        disc_total = float(b.discount_amount or 0)
        if b.bill_type == "admission":
            adm = admissions.get(b.reference_id)
            dept = _dept(adm.admitting_doctor_id, "Inpatient") if adm else "Inpatient"
        else:
            dept = _label(m)
        doc = f"bill:{b.id}"
        if not items:
            if m != "inpatient" and float(b.subtotal or 0) > 0:
                add(_label(m) + " bill", _label(m), m, dept, 1, b.subtotal, disc_total, doc)
            continue
        for it in items:
            gross = float(it.total_price or 0)
            share = disc_total * gross / all_gross if all_gross > 0 else 0.0
            add(it.item_name, _humanize(it.item_type), m, dept, it.quantity or 1, gross, share, doc)

    # Lab (outpatient, not yet on an admission bill) — same rule as Sales.
    lab_orders = db.query(PatientLabOrder).options(
        joinedload(PatientLabOrder.test).joinedload(LabTest.category),
    ).join(
        Patient, PatientLabOrder.patient_id == Patient.id,
    ).filter(
        Patient.hospital_id == hospital_id,
        PatientLabOrder.inpatient_bill_id.is_(None),
        _in_range(PatientLabOrder.created_at, d_from, d_to),
    ).all()
    for o in lab_orders:
        if (o.payment_status or "") in _SKIP_LAB:
            continue
        test = o.test
        cat = test.category.name if test is not None and test.category is not None else "Lab test"
        add(test.name if test is not None else (o.order_number or "Lab test"), cat, "lab", "Laboratory",
            1, o.amount, o.discount_amount, f"lab:{o.lab_bill_group_id or o.id}")

    # Pharmacy POS and canteen as single service lines.
    for s_ in db.query(PharmacySale).filter(
        PharmacySale.hospital_id == hospital_id,
        PharmacySale.status == "completed",
        _in_range(PharmacySale.sale_date, d_from, d_to),
    ).all():
        ip = (s_.billing_mode or "") == "inpatient_bill"
        m = "pharmacy_ip" if ip else "pharmacy"
        disc = float(s_.discount_total or 0) + float(s_.bill_discount_amount or 0)
        add("Pharmacy sales (IP)" if ip else "Pharmacy counter sales", "Pharmacy", m, "Pharmacy",
            1, float(s_.grand_total or 0) + disc, disc, f"ph:{s_.id}")
    for s_ in db.query(CanteenSale).filter(
        CanteenSale.hospital_id == hospital_id,
        CanteenSale.status == "completed",
        _in_range(CanteenSale.sale_date, d_from, d_to),
    ).all():
        add("Canteen sales", "Canteen", "canteen", "Canteen", 1,
            s_.subtotal, s_.discount_amount, f"cn:{s_.id}")

    if mod:
        lines = [ln for ln in lines if ln["module"] == mod]

    def _group(key_fn, label_fields):
        acc: dict = {}
        for ln in lines:
            k = key_fn(ln)
            g = acc.get(k)
            if g is None:
                g = acc[k] = {**{f: ln[f] for f in label_fields}, "qty": 0.0, "docs": set(),
                              "gross": 0.0, "discount": 0.0}
            g["qty"] += ln["qty"]
            g["docs"].add(ln["doc"])
            g["gross"] += ln["gross"]
            g["discount"] += ln["discount"]
        out = []
        for g in acc.values():
            g["bills"] = len(g.pop("docs"))
            g["qty"] = round(g["qty"], 2)
            g["gross"] = _r(g["gross"])
            g["discount"] = _r(g["discount"])
            g["net"] = _r(g["gross"] - g["discount"])
            if "module" in g:
                g["module_label"] = _label(g["module"])
            out.append(g)
        out.sort(key=lambda x: -x["net"])
        return out

    by_service = _group(lambda ln: (ln["service"].strip().lower(), ln["module"]),
                        ("service", "category", "module", "department"))
    by_category = _group(lambda ln: ln["category"].strip().lower(), ("category",))
    by_department = _group(lambda ln: ln["department"].strip().lower(), ("department",))
    by_module = _group(lambda ln: ln["module"], ("module",))

    # Surgery packages applied to admissions in the period.
    pq = (
        db.query(AdmissionPackage, SurgeryPackage, Admission)
        .join(SurgeryPackage, AdmissionPackage.package_id == SurgeryPackage.id)
        .join(Admission, AdmissionPackage.admission_id == Admission.id)
        .filter(
            SurgeryPackage.hospital_id == hospital_id,
            _in_range(AdmissionPackage.applied_at, d_from, d_to),
            or_(Admission.status.is_(None), Admission.status != "cancelled"),
        )
    )
    pk: dict = {}
    if mod in (None, "inpatient"):
        for ap, pkg, _adm in pq.all():
            g = pk.setdefault(pkg.id, {
                "package_id": pkg.id, "package_name": pkg.package_name,
                "package_code": pkg.package_code, "base_price": _r(pkg.base_price),
                "admissions": 0, "agreed_total": 0.0,
            })
            g["admissions"] += 1
            g["agreed_total"] += float(ap.agreed_price or 0)
    packages = []
    for g in pk.values():
        g["agreed_total"] = _r(g["agreed_total"])
        g["average_price"] = _r(g["agreed_total"] / g["admissions"]) if g["admissions"] else 0.0
        packages.append(g)
    packages.sort(key=lambda x: -x["agreed_total"])

    groups = {"service": by_service, "category": by_category, "department": by_department, "module": by_module}
    gross = sum(ln["gross"] for ln in lines)
    disc = sum(ln["discount"] for ln in lines)
    return {
        "date_from": d_from.isoformat(),
        "date_to": d_to.isoformat(),
        "module": module or "all",
        "group_by": group_by if group_by in groups else "service",
        "rows": groups.get(group_by, by_service),
        "by_service": by_service,
        "by_category": by_category,
        "by_department": by_department,
        "by_module": by_module,
        "packages": packages,
        "totals": {
            "lines": len(lines),
            "bills": len({ln["doc"] for ln in lines}),
            "gross": _r(gross),
            "discount": _r(disc),
            "net": _r(gross - disc),
        },
    }
