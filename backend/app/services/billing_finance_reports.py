"""Finance reports for the Billing hub.

Insurance/TPA claims, advance/deposit register, computed doctor payouts,
day book (cash book), P&L summary with period comparison, and a Tally Prime
voucher export. Each report reuses the existing billing ledgers rather than
keeping a separate accounting store:

* Sales come from ``gst_report_service.collect_sales_invoices`` (one row per
  source document across OPD, lab, bills, pharmacy POS and canteen).
* Receipts come from ``collection_by_method.collection_by_method`` (the same
  numbers as the Daily collection report).
* Purchases come from ``gst_report_service.purchase_summary``.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Iterable, Optional
import xml.etree.ElementTree as ET

from sqlalchemy import func as sql_func, or_
from sqlalchemy.orm import Session

from app.models.billing import Bill
from app.services.insurance_receivables import received_by_admission
from app.models.expense import FrontDeskExpense
from app.models.inpatient import (
    Admission, AdmissionDeposit, AdmissionSchemeApproval, BillSplit,
    InsurancePreAuth, OTSchedule, PatientVisit, PayerScheme, TPACompany,
)
from app.models.outpatient import Appointment
from app.models.patient import Patient
from app.models.pharmacy import (
    PharmacyInventory, PharmacySale, PharmacySaleItem, PharmacySaleReturn,
    PharmacySaleReturnItem, PharmacySupplier, PharmacySupplierPayment,
)
from app.models.referral import Referral, ReferralCommission
from app.models.settlement import Settlement
from app.models.user import User
from app.services.collection_by_method import collection_by_method, day_range, normalize_method
from app.services.gst_classification import ALL_MODULES, MODULE_LABELS, module_for_bill_type
from app.utils.supplier_account_groups import account_group_key, is_tally_builtin_group

EPS = 0.005


def _money(v) -> float:
    return round(float(v or 0), 2)


def _as_date(value) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _iso(value) -> str:
    d = _as_date(value)
    return d.isoformat() if d else ""


def _patient_name(p: Optional[Patient]) -> str:
    if not p:
        return ""
    return f"{p.first_name or ''} {p.last_name or ''}".strip()


def _doctor_name(u: Optional[User]) -> str:
    if not u:
        return "(Unassigned)"
    return f"Dr. {u.first_name or ''} {u.last_name or ''}".strip()


def _pct_change(cur: float, prev: float) -> Optional[float]:
    if abs(prev) < EPS:
        return None
    return round((cur - prev) / abs(prev) * 100.0, 1)


def _age_bucket(days: Optional[int]) -> str:
    if days is None:
        return ""
    if days <= 30:
        return "0-30"
    if days <= 60:
        return "31-60"
    if days <= 90:
        return "61-90"
    return "90+"


# ---------------------------------------------------------------------------
# 1. Insurance / TPA claims
# ---------------------------------------------------------------------------

_INSURED_PAYER_TYPES = ("private_insurance", "tpa", "govt_scheme")
_PAYER_SPLIT_TYPES = ("insurance", "tpa")


def insurance_claims(
    db: Session, hospital_id: int, d_from: date, d_to: date, *,
    status: Optional[str] = None, insurer: Optional[str] = None,
    today: Optional[date] = None,
) -> dict:
    """Admissions with insurance / scheme / TPA claim data.

    The claim date is ``claim_submitted_at`` when set, otherwise the admission
    date; the period filters on that date.
    Amounts:
      claimed  — Admission.claim_amount, else the payer split total
      approved — active scheme approvals, else approved pre-auth amounts
      billed_to_payer — insurance/TPA splits on non-cancelled admission bills
      settled  — insurer receipts on Billing → Insurance, or received
                 insurance/TPA splits when that amount is larger
      outstanding — (billed_to_payer or claimed or approved) − settled; 0 when rejected
    """
    today = today or date.today()
    start = datetime.combine(d_from, datetime.min.time())
    end = datetime.combine(d_to, datetime.max.time())

    rows_q = (
        db.query(Admission, Patient)
        .join(Patient, Admission.patient_id == Patient.id)
        .filter(
            Patient.hospital_id == hospital_id,
            or_(Admission.status.is_(None), Admission.status.notin_(("cancelled", "draft"))),
            or_(
                Admission.claim_submitted_at.between(start, end),
                (Admission.claim_submitted_at.is_(None) & Admission.admission_date.between(start, end)),
            ),
        )
    )
    candidates = rows_q.all()
    if not candidates:
        return _claims_payload(d_from, d_to, [])
    adm_ids = [a.id for a, _ in candidates]

    preauths = defaultdict(list)
    for pa in db.query(InsurancePreAuth).filter(InsurancePreAuth.admission_id.in_(adm_ids)).all():
        preauths[pa.admission_id].append(pa)
    approvals = defaultdict(float)
    for ap in db.query(AdmissionSchemeApproval).filter(
        AdmissionSchemeApproval.admission_id.in_(adm_ids),
        AdmissionSchemeApproval.status != "voided",
    ).all():
        approvals[ap.admission_id] += float(ap.amount or 0)
    splits = defaultdict(list)
    for split, bill in (
        db.query(BillSplit, Bill)
        .join(Bill, BillSplit.bill_id == Bill.id)
        .filter(
            Bill.bill_type == "admission",
            Bill.reference_id.in_(adm_ids),
            Bill.status != "cancelled",
            BillSplit.payer_type.in_(_PAYER_SPLIT_TYPES),
        ).all()
    ):
        splits[bill.reference_id].append(split)
    receipt_settled = received_by_admission(db, adm_ids)
    scheme_ids = {a.payer_scheme_id for a, _ in candidates if a.payer_scheme_id}
    schemes = {}
    if scheme_ids:
        schemes = {s.id: s for s in db.query(PayerScheme).filter(PayerScheme.id.in_(scheme_ids)).all()}
    tpa_ids = {pa.tpa_id for lst in preauths.values() for pa in lst if pa.tpa_id}
    tpa_ids |= {s.tpa_id for lst in splits.values() for s in lst if s.tpa_id}
    tpas = {}
    if tpa_ids:
        tpas = {t.id: t for t in db.query(TPACompany).filter(TPACompany.id.in_(tpa_ids)).all()}

    out = []
    for adm, patient in candidates:
        claim_status = (adm.claim_status or "none").lower()
        scheme = schemes.get(adm.payer_scheme_id)
        adm_splits = splits.get(adm.id, [])
        adm_preauths = preauths.get(adm.id, [])
        has_claim = (
            claim_status != "none"
            or bool((adm.insurance_provider or "").strip())
            or (adm.payer_type or "") in _INSURED_PAYER_TYPES
            or bool(adm_splits) or bool(adm_preauths)
            or float(adm.claim_amount or 0) > 0
        )
        if not has_claim:
            continue
        insurer_name = (
            (adm.insurance_provider or "").strip()
            or (scheme.name if scheme and (scheme.scheme_type or "") != "cash" else "")
            or next((pa.insurance_provider for pa in adm_preauths if pa.insurance_provider), "")
            or next((s.payer_name for s in adm_splits if s.payer_name), "")
            or "(Unspecified)"
        )
        tpa_name = ""
        for pa in adm_preauths:
            if pa.tpa_id and tpas.get(pa.tpa_id):
                tpa_name = tpas[pa.tpa_id].tpa_name
                break
        if not tpa_name:
            for s in adm_splits:
                if s.tpa_id and tpas.get(s.tpa_id):
                    tpa_name = tpas[s.tpa_id].tpa_name
                    break

        billed_to_payer = _money(sum(float(s.amount or 0) for s in adm_splits))
        split_settled = _money(sum(
            float(s.amount or 0) for s in adm_splits if (s.payment_status or "") == "received"
        ))
        # The larger of the two ledgers. Recording the same money in both
        # would otherwise count it twice.
        settled = _money(max(split_settled, receipt_settled.get(adm.id, 0.0)))
        claimed = _money(adm.claim_amount) if adm.claim_amount else billed_to_payer
        preauth_approved = _money(sum(
            float(pa.approved_amount or 0) for pa in adm_preauths
            if (pa.status or "") in ("approved", "expanded", "expansion_requested")
        ))
        scheme_approved = _money(approvals.get(adm.id, 0.0))
        if scheme_approved <= 0 and (adm.scheme_approval_status or "") == "approved":
            scheme_approved = _money(adm.scheme_approval_amount)
        approved = scheme_approved if scheme_approved > 0 else preauth_approved
        basis = billed_to_payer or claimed or approved
        rejected = claim_status == "rejected"
        outstanding = 0.0 if rejected else _money(max(basis - settled, 0.0))

        if rejected:
            settlement_status = "rejected"
        elif basis > 0 and outstanding <= EPS:
            settlement_status = "settled"
        elif settled > 0:
            settlement_status = "partially_settled"
        else:
            settlement_status = "pending"

        claim_day = _as_date(adm.claim_submitted_at)
        discharge_day = _as_date(adm.discharge.discharge_date) if adm.discharge else None
        anchor = claim_day or discharge_day or _as_date(adm.admission_date)
        age = (today - anchor).days if (anchor and outstanding > EPS) else None

        row = {
            "admission_id": adm.id,
            "admission_number": adm.admission_number,
            "patient_name": _patient_name(patient),
            "patient_mrn": getattr(patient, "mrn", None) or "",
            "admission_date": _iso(adm.admission_date),
            "discharge_date": _iso(discharge_day),
            "insurer": insurer_name,
            "tpa": tpa_name,
            "payer_type": adm.payer_type or "",
            "policy_number": adm.policy_number or "",
            "claim_reference": adm.claim_reference or "",
            "claim_status": claim_status,
            "claim_submitted_at": _iso(claim_day),
            "claimed": claimed,
            "approved": approved,
            "preauth_approved": preauth_approved,
            "scheme_approved": scheme_approved,
            "billed_to_payer": billed_to_payer,
            "settled": settled,
            "outstanding": outstanding,
            "settlement_status": settlement_status,
            "pending_age_days": age,
            "age_bucket": _age_bucket(age),
            "claim_notes": adm.claim_notes or "",
        }
        if status and status != "all" and status not in (claim_status, settlement_status):
            continue
        if insurer and insurer.strip().lower() not in insurer_name.lower():
            continue
        out.append(row)

    out.sort(key=lambda r: (r["claim_submitted_at"] or r["admission_date"], r["admission_number"]))
    return _claims_payload(d_from, d_to, out)


def _claims_payload(d_from: date, d_to: date, rows: list) -> dict:
    keys = ("claimed", "approved", "billed_to_payer", "settled", "outstanding")

    def _group(field):
        g = {}
        for r in rows:
            k = r[field] or "(none)"
            b = g.setdefault(k, {field: k, "count": 0, **{x: 0.0 for x in keys}})
            b["count"] += 1
            for x in keys:
                b[x] = _money(b[x] + r[x])
        return sorted(g.values(), key=lambda b: -b["outstanding"])

    aging = {b: {"bucket": b, "count": 0, "outstanding": 0.0} for b in ("0-30", "31-60", "61-90", "90+")}
    for r in rows:
        if r["age_bucket"]:
            aging[r["age_bucket"]]["count"] += 1
            aging[r["age_bucket"]]["outstanding"] = _money(aging[r["age_bucket"]]["outstanding"] + r["outstanding"])
    ages = [r["pending_age_days"] for r in rows if r["pending_age_days"] is not None]
    totals = {"count": len(rows), **{x: _money(sum(r[x] for r in rows)) for x in keys}}
    totals["average_pending_age_days"] = round(sum(ages) / len(ages), 1) if ages else None
    return {
        "date_from": d_from.isoformat(),
        "date_to": d_to.isoformat(),
        "rows": rows,
        "by_status": _group("claim_status"),
        "by_settlement_status": _group("settlement_status"),
        "by_insurer": _group("insurer"),
        "aging": list(aging.values()),
        "totals": totals,
        "notes": [
            "Claim date is the claim submission date, or the admission date when the claim was never submitted.",
            "Settled is money the insurer has paid: receipts on Billing → Insurance, or a received TPA/insurance bill split when that amount is larger. Approved = scheme approvals, else approved pre-auths.",
        ],
    }


# ---------------------------------------------------------------------------
# 2. Advance / deposit register
# ---------------------------------------------------------------------------

def deposit_register(db: Session, hospital_id: int, d_from: date, d_to: date) -> dict:
    """Admission advances: received, refunded, applied to the final bill, unutilised.

    Admissions are included when they have any cash deposit or refund dated in
    the period. Scheme-approval credits are payer share, not cash, and are left
    out (same rule as the admission bill). ``applied`` is only set once a final
    bill exists: min(net deposits, patient responsibility − other bill payments).
    """
    from app.routes.inpatient import _admission_balance_summary

    start = datetime.combine(d_from, datetime.min.time())
    end = datetime.combine(d_to, datetime.max.time())
    period_rows = (
        db.query(AdmissionDeposit, Admission, Patient)
        .join(Admission, AdmissionDeposit.admission_id == Admission.id)
        .join(Patient, Admission.patient_id == Patient.id)
        .filter(
            AdmissionDeposit.hospital_id == hospital_id,
            AdmissionDeposit.received_at.between(start, end),
            or_(AdmissionDeposit.payment_method.is_(None), AdmissionDeposit.payment_method != "scheme_approval"),
        )
        .order_by(AdmissionDeposit.received_at, AdmissionDeposit.id)
        .all()
    )
    entries = []
    admissions = {}
    for dep, adm, patient in period_rows:
        is_refund = (dep.deposit_type or "") == "refund"
        amt = abs(float(dep.amount or 0))
        entries.append({
            "date": _iso(dep.received_at),
            "deposit_number": dep.deposit_number,
            "admission_number": adm.admission_number,
            "patient_name": _patient_name(patient),
            "deposit_type": dep.deposit_type or "initial",
            "method": normalize_method(dep.payment_method) or (dep.payment_method or ""),
            "reference": dep.reference_number or "",
            "received": 0.0 if is_refund else _money(amt),
            "refunded": _money(amt) if is_refund else 0.0,
            "amount": _money(-amt if is_refund else amt),
        })
        admissions[adm.id] = (adm, patient)

    # All deposits of the listed admissions in one query (was one per admission).
    deps_by_adm = defaultdict(list)
    if admissions:
        for d in (
            db.query(AdmissionDeposit)
            .filter(AdmissionDeposit.admission_id.in_(list(admissions.keys())))
            .order_by(AdmissionDeposit.id)
            .all()
        ):
            deps_by_adm[d.admission_id].append(d)
    rows = []
    for adm, patient in admissions.values():
        all_deps = [
            d for d in deps_by_adm.get(adm.id, [])
            if (d.payment_method or "") != "scheme_approval"
        ]
        received_total = sum(float(d.amount or 0) for d in all_deps if d.deposit_type != "refund")
        refunded_total = sum(abs(float(d.amount or 0)) for d in all_deps if d.deposit_type == "refund")
        received_period = sum(
            abs(float(d.amount or 0)) for d in all_deps
            if d.deposit_type != "refund" and d.received_at and start <= d.received_at.replace(tzinfo=None) <= end
        )
        refunded_period = sum(
            abs(float(d.amount or 0)) for d in all_deps
            if d.deposit_type == "refund" and d.received_at and start <= d.received_at.replace(tzinfo=None) <= end
        )
        net = received_total - refunded_total
        try:
            bal = _admission_balance_summary(db, adm)
        except Exception:  # pragma: no cover - defensive: never break the register
            bal = {}
        final_bill_id = bal.get("final_bill_id")
        charges = float(bal.get("charges") or 0)
        responsibility = float(bal.get("patient_responsibility") or 0)
        other_payments = float(bal.get("legacy_bill_payments") or 0)
        if final_bill_id:
            applied = max(0.0, min(net, responsibility - other_payments))
            status = "refund_due" if net - applied > EPS else "settled"
        else:
            applied = 0.0
            status = "held" if (adm.status or "") == "admitted" else "no_final_bill"
        rows.append({
            "admission_id": adm.id,
            "admission_number": adm.admission_number,
            "patient_name": _patient_name(patient),
            "admission_date": _iso(adm.admission_date),
            "admission_status": adm.status or "",
            "received_in_period": _money(received_period),
            "refunded_in_period": _money(refunded_period),
            "received_total": _money(received_total),
            "refunded_total": _money(refunded_total),
            "net_deposit": _money(net),
            "final_bill": bool(final_bill_id),
            "charges": _money(charges),
            "applied": _money(applied),
            "unutilised": _money(net - applied),
            "status": status,
        })
    rows.sort(key=lambda r: r["admission_number"])
    tkeys = ("received_in_period", "refunded_in_period", "received_total", "refunded_total",
             "net_deposit", "applied", "unutilised")
    return {
        "date_from": d_from.isoformat(),
        "date_to": d_to.isoformat(),
        "rows": rows,
        "entries": entries,
        "totals": {
            "admissions": len(rows),
            **{k: _money(sum(r[k] for r in rows)) for k in tkeys},
            "refund_due": _money(sum(r["unutilised"] for r in rows if r["status"] == "refund_due")),
            "held": _money(sum(r["unutilised"] for r in rows if r["status"] != "refund_due" and not r["final_bill"])),
        },
        "notes": [
            "Applied is set once the admission has a final bill. Before that the deposit is held.",
            "Scheme / insurance approval credits are not cash and are excluded.",
        ],
    }


# ---------------------------------------------------------------------------
# 3. Doctor payouts (computed)
# ---------------------------------------------------------------------------

_SKIP_APT = frozenset({"cancelled", "deleted", "consolidated", "no_show"})
_DOCTOR_VISIT_TYPES = ("doctor_visit", "duty_doctor_visit")


def doctor_payouts(
    db: Session, hospital_id: int, d_from: date, d_to: date, *,
    share_pct: float = 100.0,
    consult_share_pct: Optional[float] = None,
    ip_visit_share_pct: Optional[float] = None,
    ot_share_pct: Optional[float] = None,
    doctor_id: Optional[int] = None,
) -> dict:
    """Doctor earnings attributable from billed fees, times a share percentage.

    This is a computed statement, not a payments ledger: the system has no
    doctor-payout table or per-doctor share setting, so the share comes from
    the query (default 100%). Streams:
      consultation — OPD consultation fee less discount (registration fee is hospital's)
      ip_visit     — inpatient doctor / duty-doctor visit charges
      ot_surgeon / ot_anaesthetist — fees on completed OT cases
    """
    start = datetime.combine(d_from, datetime.min.time())
    end = datetime.combine(d_to, datetime.max.time())
    pct = {
        "consultation": float(share_pct if consult_share_pct is None else consult_share_pct),
        "ip_visit": float(share_pct if ip_visit_share_pct is None else ip_visit_share_pct),
        "ot_surgeon": float(share_pct if ot_share_pct is None else ot_share_pct),
        "ot_anaesthetist": float(share_pct if ot_share_pct is None else ot_share_pct),
    }
    streams = tuple(pct.keys())
    acc = {}

    def _bump(did, stream, amount):
        if not did:
            did = 0
        r = acc.setdefault(did, {s: {"count": 0, "amount": 0.0} for s in streams})
        r[stream]["count"] += 1
        r[stream]["amount"] += float(amount or 0)

    apt_q = db.query(Appointment).join(Patient, Appointment.patient_id == Patient.id).filter(
        Patient.hospital_id == hospital_id,
        Appointment.appointment_date >= start,
        Appointment.appointment_date <= end,
        Appointment.bill_cancelled_at.is_(None),
    )
    if doctor_id:
        apt_q = apt_q.filter(Appointment.doctor_id == doctor_id)
    for a in apt_q.all():
        if (a.payment_status or "") in _SKIP_APT or (a.status or "") == "cancelled":
            continue
        fee = float(a.consultation_fee or 0)
        net = max(fee - float(a.discount_amount or 0), 0.0)
        if fee <= 0:
            continue
        _bump(a.doctor_id, "consultation", net)

    v_q = (
        db.query(PatientVisit)
        .join(Admission, PatientVisit.admission_id == Admission.id)
        .filter(
            PatientVisit.hospital_id == hospital_id,
            PatientVisit.visit_type.in_(_DOCTOR_VISIT_TYPES),
            PatientVisit.visit_datetime >= start,
            PatientVisit.visit_datetime <= end,
            or_(Admission.status.is_(None), Admission.status != "cancelled"),
        )
    )
    if doctor_id:
        v_q = v_q.filter(PatientVisit.visitor_id == doctor_id)
    for v in v_q.all():
        amt = float(v.charge_amount or 0)
        if amt <= 0:
            continue
        _bump(v.visitor_id, "ip_visit", amt)

    ot_q = db.query(OTSchedule).filter(
        OTSchedule.hospital_id == hospital_id,
        OTSchedule.status == "completed",
        OTSchedule.scheduled_date >= start,
        OTSchedule.scheduled_date <= end,
    )
    for o in ot_q.all():
        if float(o.surgeon_fee or 0) > 0 and (not doctor_id or o.surgeon_id == doctor_id):
            _bump(o.surgeon_id, "ot_surgeon", o.surgeon_fee)
        if float(o.anaesthetist_fee or 0) > 0 and o.anaesthetist_id and (not doctor_id or o.anaesthetist_id == doctor_id):
            _bump(o.anaesthetist_id, "ot_anaesthetist", o.anaesthetist_fee)

    users = {}
    ids = [d for d in acc if d]
    if ids:
        users = {u.id: u for u in db.query(User).filter(User.id.in_(ids)).all()}
    rows = []
    for did, data in acc.items():
        row = {"doctor_id": did or None, "doctor_name": _doctor_name(users.get(did)) if did else "(Unassigned)"}
        gross = payout = 0.0
        for s in streams:
            amt = _money(data[s]["amount"])
            pay = _money(amt * pct[s] / 100.0)
            row[f"{s}_count"] = data[s]["count"]
            row[f"{s}_amount"] = amt
            row[f"{s}_payout"] = pay
            gross += amt
            payout += pay
        row["gross_attributable"] = _money(gross)
        row["payout"] = _money(payout)
        row["hospital_share"] = _money(gross - payout)
        rows.append(row)
    rows.sort(key=lambda r: (-r["gross_attributable"], r["doctor_name"]))
    tkeys = [k for k in (rows[0].keys() if rows else []) if k.endswith(("_amount", "_payout", "_count"))]
    totals = {k: (_money(sum(r[k] for r in rows)) if not k.endswith("_count") else sum(r[k] for r in rows)) for k in tkeys}
    totals.update({
        "gross_attributable": _money(sum(r["gross_attributable"] for r in rows)),
        "payout": _money(sum(r["payout"] for r in rows)),
        "hospital_share": _money(sum(r["hospital_share"] for r in rows)),
        "doctors": len(rows),
    })
    return {
        "date_from": d_from.isoformat(),
        "date_to": d_to.isoformat(),
        "computed": True,
        "share_pct": pct,
        "rows": rows,
        "totals": totals,
        "notes": [
            "Computed from billed fees x share %; this is not a record of payments made to doctors.",
            "Consultation = OPD consultation fee less discount (registration fee stays with the hospital).",
            "IP visits = doctor / duty-doctor visit charges; OT = surgeon and anaesthetist fees on completed cases.",
            "Referral commissions are paid to referrers (not staff doctors) and are listed in the day book / P&L.",
        ],
    }


# ---------------------------------------------------------------------------
# 4. Day book / cash book
# ---------------------------------------------------------------------------

DAYBOOK_SOURCES = (
    ("opd", "OPD"),
    ("consolidated", "Consolidated OPD"),
    ("lab", "Lab"),
    ("pharmacy", "Pharmacy"),
    ("inpatient", "Inpatient"),
    ("physiotherapy", "Physiotherapy"),
    ("day_care", "Day care"),
    ("canteen", "Canteen"),
    ("catch_up", "Catch-up"),
)


def _payment_entries(db: Session, hospital_id: int, d_from: date, d_to: date) -> list:
    """Money paid out: front-desk expenses, supplier payments, partner settlements, referral commissions."""
    out = []
    for e in db.query(FrontDeskExpense).filter(
        FrontDeskExpense.hospital_id == hospital_id,
        FrontDeskExpense.expense_date >= d_from,
        FrontDeskExpense.expense_date <= d_to,
        FrontDeskExpense.voided_at.is_(None),
    ).all():
        out.append({
            "date": _iso(e.expense_date), "kind": "payment", "source": "expense",
            "source_label": "Front-desk expense",
            "method": normalize_method(e.payment_method) or "cash",
            "description": f"{e.category}: {e.description}",
            "number": f"EXP-{e.id}", "party": "", "particulars": f"{e.category}: {e.description}",
            "user_id": e.created_by_id, "recorded_at": e.created_at,
            "reference": "",
            "amount": _money(e.amount),
        })
    sup_q = (
        db.query(PharmacySupplierPayment, PharmacySupplier)
        .outerjoin(PharmacySupplier, PharmacySupplier.id == PharmacySupplierPayment.supplier_id)
        .filter(
            PharmacySupplierPayment.hospital_id == hospital_id,
            PharmacySupplierPayment.paid_on >= d_from,
            PharmacySupplierPayment.paid_on <= d_to,
            or_(PharmacySupplierPayment.status.is_(None), PharmacySupplierPayment.status != "voided"),
        )
    )
    for p, sup in sup_q.all():
        out.append({
            "date": _iso(p.paid_on), "kind": "payment", "source": "supplier_payment",
            "source_label": "Supplier payment",
            "method": normalize_method(p.mode) or "other",
            "description": f"{sup.name if sup else 'Supplier'} ({p.payment_number})",
            "number": p.payment_number, "party": sup.name if sup else "Supplier", "particulars": "Supplier payment",
            "user_id": p.created_by, "recorded_at": p.created_at,
            "reference": p.reference or "",
            "amount": _money(p.amount),
        })
    for s in db.query(Settlement).filter(
        Settlement.hospital_id == hospital_id,
        Settlement.status == "paid",
        Settlement.payment_date >= d_from,
        Settlement.payment_date <= d_to,
    ).all():
        out.append({
            "date": _iso(s.payment_date), "kind": "payment", "source": "settlement",
            "source_label": "Partner settlement",
            "method": normalize_method(s.payment_method) or "bank_transfer",
            "description": f"{(s.unit or '').title()} payout {s.settlement_number}",
            "number": s.settlement_number, "party": (s.unit or "").title(), "particulars": "Partner payout",
            "user_id": s.created_by_id, "recorded_at": None,
            "reference": s.payment_reference or "",
            "amount": _money(s.payout_amount),
        })
    start = datetime.combine(d_from, datetime.min.time())
    end = datetime.combine(d_to, datetime.max.time())
    for c, ref in (
        db.query(ReferralCommission, Referral)
        .outerjoin(Referral, Referral.id == ReferralCommission.referral_id)
        .filter(
            ReferralCommission.hospital_id == hospital_id,
            ReferralCommission.payment_date >= start,
            ReferralCommission.payment_date <= end,
        ).all()
    ):
        out.append({
            "date": _iso(c.payment_date), "kind": "payment", "source": "referral_commission",
            "source_label": "Referral commission",
            "method": normalize_method(c.payment_method) or "cash",
            "description": f"Commission to {ref.name if ref else 'referrer'}",
            "number": f"COM-{c.id}", "party": ref.name if ref else "Referrer", "particulars": "Referral commission",
            "user_id": c.paid_by_id, "recorded_at": c.payment_date,
            "reference": "",
            "amount": _money(c.amount),
        })
    return [r for r in out if abs(r["amount"]) > EPS]


def _receipt_entries(db: Session, hospital_id: int, d_from: date, d_to: date) -> list:
    """Net receipts per day, per till, per tender (same logic as Daily collection)."""
    out = []
    for key, label in DAYBOOK_SOURCES:
        data = collection_by_method(db, hospital_id, d_from, d_to, sources={key})
        for row in data["rows"]:
            for method, amount in (row.get("by_method") or {}).items():
                amount = _money(amount)
                if abs(amount) < EPS:
                    continue
                if amount > 0:
                    out.append({
                        "date": row["date"], "kind": "receipt", "source": key, "source_label": label,
                        "method": method, "description": f"{label} collections",
                        "reference": "", "amount": amount,
                    })
                else:
                    out.append({
                        "date": row["date"], "kind": "payment", "source": f"{key}_refund",
                        "source_label": f"{label} refunds",
                        "method": method, "description": f"{label} refunds (net of collections)",
                        "reference": "", "amount": _money(-amount),
                    })
    return out


def _cash_movement(entries: Iterable[dict]) -> float:
    net = 0.0
    for e in entries:
        if e["method"] != "cash":
            continue
        net += e["amount"] if e["kind"] == "receipt" else -e["amount"]
    return net


def day_book(
    db: Session, hospital_id: int, d_from: date, d_to: date, *,
    opening_balance: float = 0.0, history_from: Optional[date] = None,
) -> dict:
    """Chronological receipts and payments with opening/closing cash.

    Opening cash = ``opening_balance`` (cash in hand on ``history_from``,
    default 0 at the start of records) + all cash receipts − cash payments
    recorded before ``date_from``.
    """
    history_from = history_from or date(2000, 1, 1)
    entries = _receipt_entries(db, hospital_id, d_from, d_to) + _payment_entries(db, hospital_id, d_from, d_to)
    entries.sort(key=lambda e: (e["date"], 0 if e["kind"] == "receipt" else 1, e["source_label"], e["method"]))

    opening = float(opening_balance or 0)
    if history_from < d_from:
        prev_end = d_from - timedelta(days=1)
        hist = collection_by_method(db, hospital_id, history_from, prev_end)
        opening += float((hist.get("by_method") or {}).get("cash", 0.0))
        opening -= sum(
            e["amount"] for e in _payment_entries(db, hospital_id, history_from, prev_end)
            if e["method"] == "cash"
        )
    opening = _money(opening)

    by_day = defaultdict(list)
    for e in entries:
        by_day[e["date"]].append(e)
    days = []
    running = opening
    for day in sorted(by_day.keys()):
        items = by_day[day]
        receipts = _money(sum(e["amount"] for e in items if e["kind"] == "receipt"))
        payments = _money(sum(e["amount"] for e in items if e["kind"] == "payment"))
        cash_in = _money(sum(e["amount"] for e in items if e["kind"] == "receipt" and e["method"] == "cash"))
        cash_out = _money(sum(e["amount"] for e in items if e["kind"] == "payment" and e["method"] == "cash"))
        closing = _money(running + cash_in - cash_out)
        days.append({
            "date": day,
            "opening_cash": running,
            "receipts": receipts,
            "payments": payments,
            "cash_receipts": cash_in,
            "cash_payments": cash_out,
            "closing_cash": closing,
        })
        running = closing
    # running balance per entry for printing
    bal = opening
    for e in entries:
        if e["method"] == "cash":
            bal = _money(bal + (e["amount"] if e["kind"] == "receipt" else -e["amount"]))
        e["receipt"] = e["amount"] if e["kind"] == "receipt" else 0.0
        e["payment"] = e["amount"] if e["kind"] == "payment" else 0.0
        e["cash_balance"] = bal

    by_method = defaultdict(lambda: {"receipts": 0.0, "payments": 0.0})
    for e in entries:
        b = by_method[e["method"]]
        b["receipts" if e["kind"] == "receipt" else "payments"] += e["amount"]
    method_rows = [
        {"method": m, "receipts": _money(v["receipts"]), "payments": _money(v["payments"]),
         "net": _money(v["receipts"] - v["payments"])}
        for m, v in sorted(by_method.items())
    ]
    by_source = defaultdict(lambda: {"kind": "", "amount": 0.0})
    for e in entries:
        b = by_source[e["source_label"]]
        b["kind"] = e["kind"]
        b["amount"] += e["amount"]
    source_rows = [
        {"source": k, "kind": v["kind"], "amount": _money(v["amount"])}
        for k, v in sorted(by_source.items(), key=lambda kv: (kv[1]["kind"] != "receipt", kv[0]))
    ]
    total_r = _money(sum(e["amount"] for e in entries if e["kind"] == "receipt"))
    total_p = _money(sum(e["amount"] for e in entries if e["kind"] == "payment"))
    closing_cash = _money(opening + _cash_movement(entries))
    return {
        "date_from": d_from.isoformat(),
        "date_to": d_to.isoformat(),
        "opening_balance_input": _money(opening_balance),
        "opening_cash": opening,
        "closing_cash": closing_cash,
        "entries": entries,
        "days": days,
        "by_method": method_rows,
        "by_source": source_rows,
        "totals": {
            "receipts": total_r,
            "payments": total_p,
            "net": _money(total_r - total_p),
            "cash_receipts": _money(sum(d["cash_receipts"] for d in days)),
            "cash_payments": _money(sum(d["cash_payments"] for d in days)),
            "opening_cash": opening,
            "closing_cash": closing_cash,
        },
        "notes": [
            "Receipts follow the Daily collection report: one line per day, till and tender, net of refunds.",
            "A till whose refunds exceed collections on a day appears as a payment line.",
            "Payments = front-desk expenses, pharmacy supplier payments, partner settlements, referral commissions.",
            "Opening cash = opening balance entered + cash movement recorded before the start date.",
        ],
    }


# ---------------------------------------------------------------------------
# 5. Profit & loss summary
# ---------------------------------------------------------------------------

def shift_months(d: date, months: int) -> date:
    y = d.year + (d.month - 1 + months) // 12
    m = (d.month - 1 + months) % 12 + 1
    import calendar
    last = calendar.monthrange(y, m)[1]
    return date(y, m, min(d.day, last))


def _shift_range(d_from: date, d_to: date, months: int):
    import calendar
    nf = shift_months(d_from, months)
    nt = shift_months(d_to, months)
    # Whole-month input stays whole-month (e.g. Feb → Jan 31 days).
    if d_from.day == 1 and d_to.day == calendar.monthrange(d_to.year, d_to.month)[1]:
        nt = date(nt.year, nt.month, calendar.monthrange(nt.year, nt.month)[1])
    return nf, nt


def _sales_returns_by_module(db: Session, hospital_id: int, d_from: date, d_to: date) -> dict:
    """Ex-GST value of pharmacy sale returns + hospital credit notes, by module."""
    out = defaultdict(float)
    rets = (
        db.query(PharmacySaleReturn, PharmacySale)
        .outerjoin(PharmacySale, PharmacySale.id == PharmacySaleReturn.sale_id)
        .filter(
            PharmacySaleReturn.hospital_id == hospital_id,
            PharmacySaleReturn.status.notin_(("draft", "cancelled")),
            PharmacySaleReturn.return_date >= d_from,
            PharmacySaleReturn.return_date <= d_to,
        ).all()
    )
    for r, sale in rets:
        module = "pharmacy_ip" if sale is not None and (sale.billing_mode or "") == "inpatient_bill" else "pharmacy"
        out[module] += max(abs(float(r.grand_total or 0)) - abs(float(r.tax_total or 0)), 0.0)
    notes = db.query(Bill).filter(
        Bill.hospital_id == hospital_id,
        Bill.bill_type == "credit_note",
        Bill.status != "cancelled",
        day_range(Bill.bill_date, d_from, d_to),
    ).all()
    parent_ids = {b.parent_bill_id for b in notes if b.parent_bill_id}
    parents = {}
    if parent_ids:
        parents = {b.id: b for b in db.query(Bill).filter(Bill.id.in_(parent_ids)).all()}
    for cn in notes:
        parent = parents.get(cn.parent_bill_id)
        module = module_for_bill_type(parent.bill_type) if parent else "catch_up"
        out[module] += max(abs(float(cn.total_amount or 0)) - abs(float(cn.tax_amount or 0)), 0.0)
    return out


def pharmacy_cogs(db: Session, hospital_id: int, d_from: date, d_to: date) -> dict:
    """Cost of goods sold = Σ qty × batch cost on completed sales − restocked returns."""
    start = datetime.combine(d_from, datetime.min.time())
    end = datetime.combine(d_to, datetime.max.time())
    sold = (
        db.query(sql_func.coalesce(sql_func.sum(PharmacySaleItem.quantity * PharmacyInventory.cost_price), 0))
        .join(PharmacySale, PharmacySale.id == PharmacySaleItem.sale_id)
        .join(PharmacyInventory, PharmacyInventory.id == PharmacySaleItem.batch_id)
        .filter(
            PharmacySale.hospital_id == hospital_id,
            PharmacySale.status == "completed",
            PharmacySale.sale_date >= start,
            PharmacySale.sale_date <= end,
        ).scalar()
    )
    returned = (
        db.query(sql_func.coalesce(sql_func.sum(PharmacySaleReturnItem.quantity * PharmacyInventory.cost_price), 0))
        .join(PharmacySaleReturn, PharmacySaleReturn.id == PharmacySaleReturnItem.sale_return_id)
        .join(PharmacyInventory, PharmacyInventory.id == PharmacySaleReturnItem.batch_id)
        .filter(
            PharmacySaleReturn.hospital_id == hospital_id,
            PharmacySaleReturn.status.notin_(("draft", "cancelled")),
            PharmacySaleReturn.return_date >= d_from,
            PharmacySaleReturn.return_date <= d_to,
            PharmacySaleReturnItem.restock.is_(True),
        ).scalar()
    )
    return {
        "cost_of_sales": _money(sold),
        "returns_at_cost": _money(returned),
        "net_cogs": _money(float(sold or 0) - float(returned or 0)),
    }


def _pnl_period(db: Session, hospital_id: int, d_from: date, d_to: date) -> dict:
    from app.services.gst_report_service import collect_sales_invoices, purchase_summary

    invoices = collect_sales_invoices(db, hospital_id, d_from, d_to)
    gross = defaultdict(float)
    tax = defaultdict(float)
    counts = defaultdict(int)
    for inv in invoices:
        gross[inv["module"]] += float(inv["billed"] or 0)
        tax[inv["module"]] += float(inv["tax"] or 0)
        counts[inv["module"]] += 1
    returns = _sales_returns_by_module(db, hospital_id, d_from, d_to)
    revenue = []
    for m in ALL_MODULES:
        if not (counts.get(m) or abs(gross.get(m, 0)) > EPS or abs(returns.get(m, 0)) > EPS):
            continue
        g = _money(gross.get(m))
        t = _money(tax.get(m))
        r = _money(returns.get(m))
        revenue.append({
            "module": m, "module_label": MODULE_LABELS.get(m, m), "count": counts.get(m, 0),
            "gross_billed": g, "gst": t, "returns": r, "net_revenue": _money(g - t - r),
        })
    total_revenue = _money(sum(r["net_revenue"] for r in revenue))
    cogs = pharmacy_cogs(db, hospital_id, d_from, d_to)
    gross_profit = _money(total_revenue - cogs["net_cogs"])

    expenses = defaultdict(float)
    from app.services.front_desk_expenses import category_label
    for e in db.query(FrontDeskExpense).filter(
        FrontDeskExpense.hospital_id == hospital_id,
        FrontDeskExpense.expense_date >= d_from,
        FrontDeskExpense.expense_date <= d_to,
        FrontDeskExpense.voided_at.is_(None),
    ).all():
        expenses[f"Front desk: {category_label(e.category)}"] += float(e.amount or 0)
    for s in db.query(Settlement).filter(
        Settlement.hospital_id == hospital_id,
        Settlement.status == "paid",
        Settlement.period_to >= d_from,
        Settlement.period_to <= d_to,
    ).all():
        expenses[f"Partner payout: {(s.unit or '').title()}"] += float(s.payout_amount or 0)
    start = datetime.combine(d_from, datetime.min.time())
    end = datetime.combine(d_to, datetime.max.time())
    comm = db.query(sql_func.coalesce(sql_func.sum(ReferralCommission.amount), 0)).filter(
        ReferralCommission.hospital_id == hospital_id,
        ReferralCommission.payment_date >= start,
        ReferralCommission.payment_date <= end,
    ).scalar()
    if float(comm or 0) > EPS:
        expenses["Referral commissions"] += float(comm)
    expense_rows = [{"category": k, "amount": _money(v)} for k, v in sorted(expenses.items()) if abs(v) > EPS]
    total_expenses = _money(sum(r["amount"] for r in expense_rows))

    purch = purchase_summary(db, hospital_id, d_from, d_to)
    sup_paid = db.query(sql_func.coalesce(sql_func.sum(PharmacySupplierPayment.amount), 0)).filter(
        PharmacySupplierPayment.hospital_id == hospital_id,
        PharmacySupplierPayment.paid_on >= d_from,
        PharmacySupplierPayment.paid_on <= d_to,
        or_(PharmacySupplierPayment.status.is_(None), PharmacySupplierPayment.status != "voided"),
    ).scalar()
    pt = purch.get("totals") or {}
    return {
        "date_from": d_from.isoformat(),
        "date_to": d_to.isoformat(),
        "revenue": revenue,
        "total_revenue": total_revenue,
        "cogs": cogs,
        "gross_profit": gross_profit,
        "gross_margin_pct": round(gross_profit / total_revenue * 100.0, 1) if abs(total_revenue) > EPS else None,
        "expenses": expense_rows,
        "total_expenses": total_expenses,
        "net_profit": _money(gross_profit - total_expenses),
        "purchases": {
            "documents": pt.get("count", 0),
            "taxable": _money(pt.get("taxable")),
            "gst": _money(pt.get("total_tax")),
            "grand_total": _money(pt.get("grand_total")),
            "supplier_payments": _money(sup_paid),
        },
    }


def _pnl_lines(p: dict) -> list:
    lines = [{"line": f"Revenue: {r['module_label']}", "key": f"rev_{r['module']}", "amount": r["net_revenue"]} for r in p["revenue"]]
    lines.append({"line": "Total revenue (net of GST & returns)", "key": "total_revenue", "amount": p["total_revenue"], "bold": True})
    lines.append({"line": "Pharmacy cost of goods sold", "key": "cogs", "amount": p["cogs"]["net_cogs"]})
    lines.append({"line": "Gross profit", "key": "gross_profit", "amount": p["gross_profit"], "bold": True})
    for e in p["expenses"]:
        lines.append({"line": e["category"], "key": f"exp_{e['category']}", "amount": e["amount"]})
    lines.append({"line": "Total expenses", "key": "total_expenses", "amount": p["total_expenses"], "bold": True})
    lines.append({"line": "Net profit", "key": "net_profit", "amount": p["net_profit"], "bold": True})
    return lines


def profit_and_loss(db: Session, hospital_id: int, d_from: date, d_to: date, *, compare: bool = True) -> dict:
    cur = _pnl_period(db, hospital_id, d_from, d_to)
    result = {**cur, "comparisons": {}}
    lines = _pnl_lines(cur)
    if compare:
        pm_from, pm_to = _shift_range(d_from, d_to, -1)
        ly_from, ly_to = _shift_range(d_from, d_to, -12)
        pm = _pnl_period(db, hospital_id, pm_from, pm_to)
        ly = _pnl_period(db, hospital_id, ly_from, ly_to)
        result["comparisons"] = {
            "previous_month": {"date_from": pm_from.isoformat(), "date_to": pm_to.isoformat(),
                               "total_revenue": pm["total_revenue"], "gross_profit": pm["gross_profit"],
                               "total_expenses": pm["total_expenses"], "net_profit": pm["net_profit"]},
            "last_year": {"date_from": ly_from.isoformat(), "date_to": ly_to.isoformat(),
                          "total_revenue": ly["total_revenue"], "gross_profit": ly["gross_profit"],
                          "total_expenses": ly["total_expenses"], "net_profit": ly["net_profit"]},
        }
        pm_map = {l["key"]: l["amount"] for l in _pnl_lines(pm)}
        ly_map = {l["key"]: l["amount"] for l in _pnl_lines(ly)}
        # Lines present only in a comparison period still show up.
        seen = {l["key"] for l in lines}
        extra = [l for l in _pnl_lines(pm) + _pnl_lines(ly) if l["key"] not in seen and not seen.add(l["key"])]
        for l in extra:
            lines.append({**l, "amount": 0.0})
        order = {k: i for i, k in enumerate(
            ["rev_"] + ["total_revenue", "cogs", "gross_profit", "exp_", "total_expenses", "net_profit"])}

        def _rank(l):
            k = l["key"]
            prefix = "rev_" if k.startswith("rev_") else ("exp_" if k.startswith("exp_") else k)
            return order.get(prefix, 99)
        lines.sort(key=_rank)
        for l in lines:
            l["previous_month"] = _money(pm_map.get(l["key"], 0.0))
            l["change_vs_previous_month_pct"] = _pct_change(l["amount"], l["previous_month"])
            l["last_year"] = _money(ly_map.get(l["key"], 0.0))
            l["change_vs_last_year_pct"] = _pct_change(l["amount"], l["last_year"])
    result["lines"] = lines
    result["notes"] = [
        "Revenue is billed value less GST and less sale returns / credit notes (accrual basis, by bill date).",
        "COGS = pharmacy batch cost of items sold less restocked returns. Lab, OT and other consumables are not costed.",
        "Expenses = front-desk expenses, partner settlement payouts, referral commissions. Doctor payouts are not "
        "included because the system does not record them; see the Doctor payouts report.",
        "Purchases are shown for reference; pharmacy cost enters P&L through COGS, not purchases.",
    ]
    return result


# ---------------------------------------------------------------------------
# 6. Tally Prime XML export
# ---------------------------------------------------------------------------

DEFAULT_LEDGERS = {
    "debtor": "Patient Debtors",
    "cash": "Cash",
    "bank": "Bank Account",
    "output_cgst": "Output CGST",
    "output_sgst": "Output SGST",
    "input_cgst": "Input CGST",
    "input_sgst": "Input SGST",
    "input_igst": "Input IGST",
    "purchase": "Pharmacy Purchases",
    "creditor": "Pharmacy Suppliers",
    "round_off": "Round Off",
}

LEDGER_GROUPS = {
    "debtor": "Sundry Debtors",
    "cash": "Cash-in-Hand",
    "bank": "Bank Accounts",
    "output_cgst": "Duties & Taxes",
    "output_sgst": "Duties & Taxes",
    "input_cgst": "Duties & Taxes",
    "input_sgst": "Duties & Taxes",
    "input_igst": "Duties & Taxes",
    "purchase": "Purchase Accounts",
    "creditor": "Sundry Creditors",
    "round_off": "Indirect Expenses",
    "income": "Sales Accounts",
}


def default_income_ledger(module: str) -> str:
    return f"{MODULE_LABELS.get(module, module)} Income"


def _paise(v) -> int:
    return int(round(float(v or 0) * 100))


def _amt(paise: int) -> str:
    return f"{paise / 100:.2f}"


class _Voucher:
    def __init__(self, vtype: str, day: date, number: str, narration: str, reference: str = ""):
        self.vtype = vtype
        self.day = day
        self.number = number
        self.narration = narration
        self.reference = reference
        self.entries = []  # (ledger, paise signed: +dr / -cr, is_party)

    def dr(self, ledger, paise, party=False):
        if paise:
            self.entries.append((ledger, int(paise), party))

    def cr(self, ledger, paise, party=False):
        if paise:
            self.entries.append((ledger, -int(paise), party))

    def balance(self, round_off_ledger: str):
        diff = sum(p for _, p, _ in self.entries)
        if diff:
            self.entries.append((round_off_ledger, -diff, False))

    def to_xml(self, parent):
        msg = ET.SubElement(parent, "TALLYMESSAGE", {"xmlns:UDF": "TallyUDF"})
        v = ET.SubElement(msg, "VOUCHER", {
            "VCHTYPE": self.vtype, "ACTION": "Create", "OBJVIEW": "Accounting Voucher View",
        })
        ds = self.day.strftime("%Y%m%d")
        ET.SubElement(v, "DATE").text = ds
        ET.SubElement(v, "EFFECTIVEDATE").text = ds
        ET.SubElement(v, "VOUCHERTYPENAME").text = self.vtype
        ET.SubElement(v, "VOUCHERNUMBER").text = self.number
        if self.reference:
            ET.SubElement(v, "REFERENCE").text = self.reference
        party = next((l for l, _, p in self.entries if p), None)
        if party:
            ET.SubElement(v, "PARTYLEDGERNAME").text = party
        ET.SubElement(v, "NARRATION").text = self.narration
        ET.SubElement(v, "PERSISTEDVIEW").text = "Accounting Voucher View"
        ET.SubElement(v, "ISINVOICE").text = "No"
        for ledger, paise, is_party in self.entries:
            le = ET.SubElement(v, "ALLLEDGERENTRIES.LIST")
            ET.SubElement(le, "LEDGERNAME").text = ledger
            # Tally: debit = ISDEEMEDPOSITIVE Yes with a negative AMOUNT; credit = No, positive.
            ET.SubElement(le, "ISDEEMEDPOSITIVE").text = "Yes" if paise > 0 else "No"
            ET.SubElement(le, "ISPARTYLEDGER").text = "Yes" if is_party else "No"
            ET.SubElement(le, "AMOUNT").text = _amt(-paise)


def _split_tax(tax_paise: int):
    c = tax_paise // 2
    return c, tax_paise - c


def tally_export(
    db: Session, hospital_id: int, d_from: date, d_to: date, *,
    include: Iterable[str] = ("sales", "receipts", "purchases"),
    granularity: str = "daily",
    ledgers: Optional[dict] = None,
    income_ledgers: Optional[dict] = None,
    company: Optional[str] = None,
    use_supplier_ledgers: bool = True,
    include_masters: bool = False,
) -> dict:
    """Build a Tally Prime "Import Data → Vouchers" XML envelope.

    Returns {"xml": bytes, "summary": {...}}. See module notes for assumptions.
    """
    from app.services.gst_report_service import collect_sales_invoices, purchase_summary

    L = {**DEFAULT_LEDGERS, **{k: v for k, v in (ledgers or {}).items() if v}}
    income = {m: default_income_ledger(m) for m in ALL_MODULES}
    income.update({k: v for k, v in (income_ledgers or {}).items() if v})
    include = set(include or ())
    vouchers = []
    masters = {}

    def _use(ledger, group):
        masters.setdefault(ledger, group)
        return ledger

    # --- Sales ------------------------------------------------------------
    if "sales" in include:
        invoices = [r for r in collect_sales_invoices(db, hospital_id, d_from, d_to) if abs(float(r["billed"] or 0)) > EPS]
        groups = defaultdict(list)
        for r in invoices:
            key = (r["date"], r["module"]) if granularity == "daily" else (r["date"], r["module"], r["number"])
            groups[key].append(r)
        for key in sorted(groups.keys()):
            rows = groups[key]
            day = date.fromisoformat(key[0])
            module = key[1]
            billed = sum(_paise(r["billed"]) for r in rows)
            tax = sum(_paise(r["tax"]) for r in rows)
            cgst, sgst = _split_tax(tax)
            label = MODULE_LABELS.get(module, module)
            if granularity == "daily":
                number = f"{module.upper()}-{day.strftime('%Y%m%d')}"
                narration = f"{label} sales for {day.strftime('%d-%m-%Y')} ({len(rows)} invoices)"
            else:
                number = rows[0]["number"] or f"{module.upper()}-{day.strftime('%Y%m%d')}"
                narration = f"{label} invoice {number} {rows[0].get('party') or ''}".strip()
            v = _Voucher("Sales", day, number, narration)
            v.dr(_use(L["debtor"], LEDGER_GROUPS["debtor"]), billed, party=True)
            v.cr(_use(income[module], LEDGER_GROUPS["income"]), billed - tax)
            v.cr(_use(L["output_cgst"], LEDGER_GROUPS["output_cgst"]), cgst)
            v.cr(_use(L["output_sgst"], LEDGER_GROUPS["output_sgst"]), sgst)
            vouchers.append(v)

        # Sale returns + credit notes → Credit Note vouchers
        for r, sale in (
            db.query(PharmacySaleReturn, PharmacySale)
            .outerjoin(PharmacySale, PharmacySale.id == PharmacySaleReturn.sale_id)
            .filter(
                PharmacySaleReturn.hospital_id == hospital_id,
                PharmacySaleReturn.status.notin_(("draft", "cancelled")),
                PharmacySaleReturn.return_date >= d_from,
                PharmacySaleReturn.return_date <= d_to,
            ).order_by(PharmacySaleReturn.return_date, PharmacySaleReturn.id).all()
        ):
            module = "pharmacy_ip" if sale is not None and (sale.billing_mode or "") == "inpatient_bill" else "pharmacy"
            total = abs(_paise(r.grand_total))
            tax = abs(_paise(r.tax_total))
            if not total:
                continue
            cgst, sgst = _split_tax(tax)
            v = _Voucher("Credit Note", r.return_date, r.return_number,
                         f"Pharmacy sale return {r.return_number}", reference=sale.sale_number if sale else "")
            v.dr(_use(income[module], LEDGER_GROUPS["income"]), total - tax)
            v.dr(_use(L["output_cgst"], LEDGER_GROUPS["output_cgst"]), cgst)
            v.dr(_use(L["output_sgst"], LEDGER_GROUPS["output_sgst"]), sgst)
            v.cr(_use(L["debtor"], LEDGER_GROUPS["debtor"]), total, party=True)
            vouchers.append(v)
        notes = db.query(Bill).filter(
            Bill.hospital_id == hospital_id,
            Bill.bill_type == "credit_note",
            Bill.status != "cancelled",
            day_range(Bill.bill_date, d_from, d_to),
        ).order_by(Bill.bill_date, Bill.id).all()
        cn_parent_ids = {cn.parent_bill_id for cn in notes if cn.parent_bill_id}
        cn_parents = (
            {b.id: b for b in db.query(Bill).filter(Bill.id.in_(cn_parent_ids)).all()}
            if cn_parent_ids else {}
        )
        for cn in notes:
            parent = cn_parents.get(cn.parent_bill_id) if cn.parent_bill_id else None
            module = module_for_bill_type(parent.bill_type) if parent else "catch_up"
            total = abs(_paise(cn.total_amount))
            tax = abs(_paise(cn.tax_amount))
            if not total:
                continue
            cgst, sgst = _split_tax(tax)
            v = _Voucher("Credit Note", _as_date(cn.bill_date), cn.bill_number,
                         f"Credit note {cn.bill_number}", reference=parent.bill_number if parent else "")
            v.dr(_use(income[module], LEDGER_GROUPS["income"]), total - tax)
            v.dr(_use(L["output_cgst"], LEDGER_GROUPS["output_cgst"]), cgst)
            v.dr(_use(L["output_sgst"], LEDGER_GROUPS["output_sgst"]), sgst)
            v.cr(_use(L["debtor"], LEDGER_GROUPS["debtor"]), total, party=True)
            vouchers.append(v)

    # --- Receipts ---------------------------------------------------------
    if "receipts" in include:
        coll = collection_by_method(db, hospital_id, d_from, d_to)
        for row in coll["rows"]:
            day = date.fromisoformat(row["date"])
            for method in sorted((row.get("by_method") or {}).keys()):
                amt = _paise(row["by_method"][method])
                if not amt:
                    continue
                key = "cash" if method == "cash" else "bank"
                money_ledger = _use(L[key], LEDGER_GROUPS[key])
                debtor = _use(L["debtor"], LEDGER_GROUPS["debtor"])
                tag = f"{method.upper()}-{day.strftime('%Y%m%d')}"
                if amt > 0:
                    v = _Voucher("Receipt", day, f"RCPT-{tag}",
                                 f"Collections by {method.replace('_', ' ')} on {day.strftime('%d-%m-%Y')}")
                    v.cr(debtor, amt, party=True)
                    v.dr(money_ledger, amt)
                else:
                    v = _Voucher("Payment", day, f"RFND-{tag}",
                                 f"Net refunds by {method.replace('_', ' ')} on {day.strftime('%d-%m-%Y')}")
                    v.dr(debtor, -amt, party=True)
                    v.cr(money_ledger, -amt)
                vouchers.append(v)

    # --- Purchases --------------------------------------------------------
    if "purchases" in include:
        ps = purchase_summary(db, hospital_id, d_from, d_to)
        for kind, rows in (("purchase", ps.get("invoices") or []), ("purchase_return", ps.get("returns") or [])):
            for r in rows:
                day = date.fromisoformat(r["date"]) if r.get("date") else d_from
                supplier = (r.get("supplier") or "").strip()
                party = supplier if (use_supplier_ledgers and supplier) else L["creditor"]
                group = r.get("account_group") if party == supplier else None
                party = _use(party, group or LEDGER_GROUPS["creditor"])
                grand = abs(_paise(r["grand_total"]))
                taxable = abs(_paise(r["taxable"]))
                c, s, i = abs(_paise(r["cgst"])), abs(_paise(r["sgst"])), abs(_paise(r["igst"]))
                if not grand and not taxable:
                    continue
                if kind == "purchase":
                    v = _Voucher("Purchase", day, r["number"],
                                 f"Purchase {r['number']} from {supplier or 'supplier'}",
                                 reference=r.get("invoice_number") or "")
                    v.cr(party, grand, party=True)
                    v.dr(_use(L["purchase"], LEDGER_GROUPS["purchase"]), taxable)
                    v.dr(_use(L["input_cgst"], LEDGER_GROUPS["input_cgst"]), c)
                    v.dr(_use(L["input_sgst"], LEDGER_GROUPS["input_sgst"]), s)
                    v.dr(_use(L["input_igst"], LEDGER_GROUPS["input_igst"]), i)
                else:
                    v = _Voucher("Debit Note", day, r["number"],
                                 f"Purchase return {r['number']} to {supplier or 'supplier'}")
                    v.dr(party, grand, party=True)
                    v.cr(_use(L["purchase"], LEDGER_GROUPS["purchase"]), taxable)
                    v.cr(_use(L["input_cgst"], LEDGER_GROUPS["input_cgst"]), c)
                    v.cr(_use(L["input_sgst"], LEDGER_GROUPS["input_sgst"]), s)
                    v.cr(_use(L["input_igst"], LEDGER_GROUPS["input_igst"]), i)
                if sum(p for _, p, _ in v.entries):
                    _use(L["round_off"], LEDGER_GROUPS["round_off"])
                v.balance(L["round_off"])
                vouchers.append(v)

    envelope = ET.Element("ENVELOPE")
    header = ET.SubElement(envelope, "HEADER")
    ET.SubElement(header, "TALLYREQUEST").text = "Import Data"
    body = ET.SubElement(envelope, "BODY")
    imp = ET.SubElement(body, "IMPORTDATA")
    desc = ET.SubElement(imp, "REQUESTDESC")
    ET.SubElement(desc, "REPORTNAME").text = "All Masters" if include_masters else "Vouchers"
    if company:
        sv = ET.SubElement(desc, "STATICVARIABLES")
        ET.SubElement(sv, "SVCURRENTCOMPANY").text = company
    data = ET.SubElement(imp, "REQUESTDATA")
    if include_masters:
        # Hospital-defined groups must exist before the ledgers placed under them.
        custom_groups = {
            account_group_key(g): g for _, g in sorted(masters.items()) if not is_tally_builtin_group(g)
        }
        for group in custom_groups.values():
            msg = ET.SubElement(data, "TALLYMESSAGE", {"xmlns:UDF": "TallyUDF"})
            grp = ET.SubElement(msg, "GROUP", {"NAME": group, "ACTION": "Create"})
            names = ET.SubElement(grp, "NAME.LIST")
            ET.SubElement(names, "NAME").text = group
            ET.SubElement(grp, "PARENT").text = LEDGER_GROUPS["creditor"]
        for name, group in sorted(masters.items()):
            msg = ET.SubElement(data, "TALLYMESSAGE", {"xmlns:UDF": "TallyUDF"})
            led = ET.SubElement(msg, "LEDGER", {"NAME": name, "ACTION": "Create"})
            names = ET.SubElement(led, "NAME.LIST")
            ET.SubElement(names, "NAME").text = name
            ET.SubElement(led, "PARENT").text = group
    for v in vouchers:
        v.to_xml(data)
    xml_bytes = ET.tostring(envelope, encoding="utf-8", xml_declaration=True)

    counts = defaultdict(lambda: {"count": 0, "amount": 0})
    for v in vouchers:
        c = counts[v.vtype]
        c["count"] += 1
        c["amount"] += sum(p for _, p, _ in v.entries if p > 0)
    summary = {
        "date_from": d_from.isoformat(),
        "date_to": d_to.isoformat(),
        "granularity": granularity,
        "include": sorted(include),
        "company": company or "",
        "voucher_count": len(vouchers),
        "rows": [{"voucher_type": k, "count": v["count"], "amount": _money(v["amount"] / 100)} for k, v in sorted(counts.items())],
        "ledgers": [{"ledger": k, "group": g} for k, g in sorted(masters.items())],
        "notes": [
            "Format: Tally Prime XML (ENVELOPE > IMPORTDATA > TALLYMESSAGE > VOUCHER). Import via "
            "Gateway of Tally > Import > Transactions (or Masters when ledgers are included).",
            "Ledgers named here must exist in Tally, or tick 'include ledger masters' to create them "
            "under the listed groups.",
            "Sales are posted to one debtor ledger (no per-patient ledgers); GST is split 50/50 into "
            "CGST/SGST (intra-state assumption). Pharmacy (IP) sales are posted separately from the "
            "admission bill, which excludes them.",
            "Receipts are one voucher per day per tender (cash to the cash ledger, all other tenders to "
            "the bank ledger), net of refunds; net-negative days become Payment vouchers.",
            "Purchases use the supplier name as the party ledger (or the creditor ledger when disabled); "
            "rounding differences post to the round-off ledger.",
            "Supplier ledgers are placed under the Account Group set on the supplier; groups that are "
            "not built into Tally are created under Sundry Creditors.",
        ],
    }
    return {"xml": xml_bytes, "summary": summary}
