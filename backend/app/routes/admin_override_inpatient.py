"""Super Admin / Hospital Admin edit + hard-delete overrides — inpatient
clinical & admission records.

Mounted at /api/admin-override/inpatient. See app/utils/admin_override.py for the
contract (admin-only, mandatory reason, hard delete, recalculate, audit).

Every entity follows the same shape:

    PUT    /<entity>/{id}   body {reason, <changed fields>}
    DELETE /<entity>/{id}   body {reason}

Edit bodies are generated from the SQLAlchemy columns of each model (every
field optional, unknown fields rejected), so "edit anything" means every
column except ids, hospital/admission/patient ownership and bookkeeping
columns. A column literally named ``reason`` (LOA, transfers) is exposed as
``record_reason`` so it does not clash with the override reason.

Derived data is recalculated in the same transaction:
  * room ``available_beds`` / ``is_occupied`` and bed status (admission edit /
    delete, discharge undo, bed edit / delete);
  * admission bill subtotal / tax / total / payer share / status when a billed
    visit, OT schedule or food order is edited or deleted (the bill line is
    found by its source pointer, falling back to name + amount on old bills);
  * room-charge lines of issued bills when the stay changes — admission date /
    room / bed / rate / status, discharge date, bed transfers, LOA.

Money records (deposits, refunds, bills, splits, packages, ancillary charges,
scheme approvals, pre-auth) are owned by admin_override_inpatient_finance.py.
"""
import os
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, create_model
from sqlalchemy import Boolean, Date, DateTime, Float, Integer, JSON, Numeric, String, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from config.database import get_db
from app.models.billing import Bill, BillItem, Payment, InsuranceReceivable, InsuranceReceipt
from app.models.canteen import CanteenOrder, CanteenOrderItem
from app.models.inpatient import (
    Admission, AdmissionAncillaryCharge, AdmissionDeposit, AdmissionDischargeSummary,
    AdmissionDocument, AdmissionPackage, AdmissionPayerChange, AdmissionSchemeApproval,
    Bed, BedReservation, BedTransferHistory, BedTurnoverLog, BillSplit, BodyReleaseRecord, CodeBlueEvent,
    Consent, ConsentDocReservation, CriticalLabAlert, DAMARecord, DischargeRecord, FluidBalance,
    FoodOrder, GatePass, InsurancePreAuth, LeaveOfAbsence, MedicationAdministration,
    NurseAssignment, NursingNote, OTSchedule, PatientVisit, RoomMaintenance, RoomManagement,
    RoomType, ShiftHandover, VitalSigns,
)
from app.models.lab import PatientLabOrder
from app.models.pharmacy import PharmacySale, Prescription
from app.models.prescriptions_simple import SimplePrescription
from app.models.user import User
from app.routes.inpatient import (
    CONSENT_TYPES, VALID_BED_STATUSES,
    _compute_admission_charges, _compute_draft_final_bill_total, _evaluate_vitals, _scoped_admission_query,
    compute_news2, reconcile_admission_bill_statuses,
)
from app.utils.temperature import MAX_BODY_C, MAX_BODY_F, MIN_BODY_C, MIN_BODY_F
from app.utils.admin_override import (
    OverrideEdit, OverrideReason, apply_changes, audit_override, changes,
    require_admin_override, snapshot,
)
from app.utils.time import to_system_local
from app.services import admission_bill_lines as bl

router = APIRouter()

# Columns never editable through the generic edit body.
BASE_EXCLUDE = {"id", "hospital_id", "admission_id", "patient_id", "created_by_id", "created_at", "updated_at"}
SHIFTS = {"morning", "afternoon", "night"}


# ---------------------------------------------------------------------------
# Entity registry
# ---------------------------------------------------------------------------

@dataclass
class Spec:
    entity: str                      # URL segment
    model: Any
    label: str                       # audit resource_type
    editable: Optional[List[str]] = None   # explicit allow-list (else all columns - exclude)
    exclude: Tuple[str, ...] = ()
    choices: Dict[str, set] = field(default_factory=dict)
    edit: Optional[Callable] = None  # (db, user, obj, data) -> (diff, extra)
    delete: Optional[Callable] = None  # (db, user, obj) -> extra
    lookup: Optional[Callable] = None  # (db, user, ref) -> obj
    id_type: type = int
    allow_edit: bool = True
    allow_delete: bool = True

    def columns(self) -> List[Any]:
        cols = list(self.model.__table__.columns)
        if self.editable is not None:
            return [c for c in cols if c.key in self.editable]
        skip = BASE_EXCLUDE | set(self.exclude)
        return [c for c in cols if c.key not in skip and not c.primary_key]


def _body_name(col_name: str) -> str:
    return "record_reason" if col_name == "reason" else col_name


def _py_type(col) -> Any:
    t = col.type
    if isinstance(t, Boolean):
        return bool
    if isinstance(t, Integer):
        return int
    if isinstance(t, (Float, Numeric)):
        return float
    if isinstance(t, DateTime):
        return datetime
    if isinstance(t, Date):
        return date
    if isinstance(t, JSON):
        return Any
    return str


def _build_edit_model(spec: Spec):
    fields = {}
    for col in spec.columns():
        py = _py_type(col)
        length = getattr(col.type, "length", None) if isinstance(col.type, String) else None
        default = Field(default=None, max_length=length) if length else None
        fields[_body_name(col.key)] = (Optional[py], default)
    name = "AdminEdit" + "".join(p.title() for p in spec.entity.replace("-", "_").split("_"))
    return create_model(name, __base__=OverrideEdit, **fields)


# ---------------------------------------------------------------------------
# Scoping / lookup
# ---------------------------------------------------------------------------

def _scoped_admission_ids(db: Session, user):
    sub = _scoped_admission_query(db, user).with_entities(Admission.id).subquery()
    return select(sub.c.id)


def _scope_query(db: Session, user, model):
    hid = getattr(user, "hospital_id", None)
    if model is Admission:
        return _scoped_admission_query(db, user)
    q = db.query(model)
    if hid is None:
        return q
    if hasattr(model, "hospital_id"):
        return q.filter(model.hospital_id == hid)
    if model is Bed:
        return q.join(RoomManagement, RoomManagement.id == Bed.room_id).filter(RoomManagement.hospital_id == hid)
    if hasattr(model, "admission_id"):
        return q.filter(model.admission_id.in_(_scoped_admission_ids(db, user)))
    return q


def _get(spec: Spec, db: Session, user, ref):
    obj = spec.lookup(db, user, ref) if spec.lookup else (
        _scope_query(db, user, spec.model).filter(spec.model.id == ref).first()
    )
    if obj is None:
        raise HTTPException(status_code=404, detail=f"{spec.label} not found")
    return obj


def _normalize(spec: Spec, db: Session, raw: Dict[str, Any]) -> Dict[str, Any]:
    table = spec.model.__table__
    out: Dict[str, Any] = {}
    for key, val in raw.items():
        col_name = "reason" if key == "record_reason" else key
        col = table.c[col_name]
        if val is None:
            if not col.nullable:
                raise HTTPException(status_code=400, detail=f"'{key}' cannot be empty")
        else:
            if isinstance(col.type, DateTime):
                val = to_system_local(val)
            if isinstance(val, str) and not col.nullable and not val.strip():
                raise HTTPException(status_code=400, detail=f"'{key}' cannot be empty")
            allowed = spec.choices.get(col_name)
            if allowed and val not in allowed:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid {key} '{val}'. Allowed: {', '.join(sorted(allowed))}",
                )
            for fk in col.foreign_keys:
                target = fk.column
                found = db.execute(select(target).where(target == val)).first()
                if not found:
                    raise HTTPException(status_code=400, detail=f"Unknown {key} {val}")
        out[col_name] = val
    return out


# ---------------------------------------------------------------------------
# Shared recalculation helpers
# ---------------------------------------------------------------------------

def _room_has_beds(db: Session, room_id: Optional[int]) -> bool:
    return bool(room_id) and db.query(Bed.id).filter(Bed.room_id == room_id).first() is not None


def _sync_room_counts(db: Session, room_ids) -> None:
    """Recompute bed_count / available_beds / is_occupied (structured rooms
    from Bed rows; legacy rooms only re-derive is_occupied)."""
    db.flush()
    for rid in {r for r in room_ids if r}:
        room = db.query(RoomManagement).filter(RoomManagement.id == rid).first()
        if not room:
            continue
        n = db.query(Bed).filter(Bed.room_id == rid).count()
        if n > 0:
            room.bed_count = n
            room.available_beds = db.query(Bed).filter(Bed.room_id == rid, Bed.status == "available").count()
        room.is_occupied = (room.available_beds or 0) == 0


def _legacy_room_adjust(db: Session, room_id: Optional[int], delta: int) -> bool:
    """±1 on a legacy (no Bed rows) room. No-op for structured rooms.
    Returns False when a decrement would go below zero."""
    if not room_id or _room_has_beds(db, room_id):
        return True
    room = db.query(RoomManagement).filter(RoomManagement.id == room_id).first()
    if not room:
        return True
    current = room.available_beds or 0
    if delta < 0 and current <= 0:
        return False
    new = current + delta
    if room.bed_count is not None:
        new = min(new, room.bed_count)
    room.available_beds = max(new, 0)
    room.is_occupied = room.available_beds == 0
    return True


def _live_bill(db: Session, bill_id: Optional[int]) -> Optional[Bill]:
    if not bill_id:
        return None
    bill = db.query(Bill).filter(Bill.id == bill_id).first()
    return bill if bill and bill.status != "cancelled" else None


def _find_bill_item(db: Session, bill_id: int, source_type: str, source_id: int,
                    item_type: str, name_prefix: str, amount: float):
    """Bill line for a source record: exact source pointer first, legacy
    (pre-linkage) name + amount match on unstamped lines second."""
    return bl.find_source_line(db, bill_id, source_type, source_id, item_type=item_type,
                               name_prefix=name_prefix, amount=amount)


def _recalc_bill(db: Session, bill: Bill) -> Dict[str, Any]:
    """Re-total a bill from its BillItems. Keeps the bill's flat discount
    (capped at the new subtotal) and its effective tax rate, then runs the
    same subtotal→discount→tax→total math as the bill generator
    (_compute_draft_final_bill_total) and re-derives the bill status."""
    db.flush()
    items = db.query(BillItem).filter(BillItem.bill_id == bill.id).all()
    old_total = float(bill.total_amount or 0)
    old_sub = float(bill.subtotal or 0)
    old_disc = float(bill.discount_amount or 0)
    old_tax = float(bill.tax_amount or 0)
    base_old = max(old_sub - old_disc, 0.0)
    tax_pct = (old_tax / base_old * 100) if base_old > 0 else 0.0

    subtotal = round(sum(float(i.total_price or 0) for i in items), 2)
    discount = min(max(old_disc, 0.0), subtotal)
    total = _compute_draft_final_bill_total({"subtotal": subtotal}, discount, "flat", tax_pct)
    bill.subtotal = subtotal
    bill.discount_amount = round(discount, 2)
    bill.tax_amount = round(total - max(subtotal - discount, 0.0), 2)
    bill.total_amount = total
    if bill.payer_share_amount is not None:
        bill.payer_share_amount = min(float(bill.payer_share_amount or 0), total)
    db.flush()
    if bill.bill_type == "admission" and bill.reference_id:
        reconcile_admission_bill_statuses(db, bill.reference_id)
    return {
        "bill_id": bill.id,
        "bill_number": bill.bill_number,
        "total_before": round(old_total, 2),
        "total_after": round(total, 2),
    }


def _billed_hooks(source_type, item_type_fn, label_fn, amount_fn):
    """Edit/delete hooks for source rows stamped with bill_id (visits, OT, food)."""

    def _line(db, bill, obj):
        if not bill:
            return None
        return _find_bill_item(db, bill.id, source_type, obj.id, item_type_fn(obj),
                               label_fn(db, obj), amount_fn(obj))

    def edit(db: Session, user, obj, data):
        bill = _live_bill(db, obj.bill_id)
        item = _line(db, bill, obj)
        diff = apply_changes(obj, data)
        extra: Dict[str, Any] = {}
        if bill and diff:
            db.flush()
            if item is not None:
                new_amt = round(float(amount_fn(obj) or 0), 2)
                suffix = " (excess stay)" if (item.item_name or "").endswith(" (excess stay)") else ""
                if new_amt <= 0:
                    db.delete(item)
                else:
                    item.item_type = item_type_fn(obj)
                    item.item_name = label_fn(db, obj) + suffix
                    item.source_ref_type, item.source_ref_id = source_type, obj.id
                    item.quantity = 1
                    item.unit_price = new_amt
                    item.total_price = new_amt
                extra["bill"] = _recalc_bill(db, bill)
            else:
                extra["bill"] = {
                    "bill_id": bill.id, "bill_number": bill.bill_number,
                    "note": "No separate line for this record on the bill (package-covered or merged); total unchanged",
                }
        return diff, extra

    def delete(db: Session, user, obj):
        bill = _live_bill(db, obj.bill_id)
        item = _line(db, bill, obj)
        db.delete(obj)
        extra: Dict[str, Any] = {}
        if bill:
            if item is not None:
                db.delete(item)
            extra["bill"] = _recalc_bill(db, bill)
        return extra

    return edit, delete


_visit_label = bl.visit_label


# Admission columns that change room-day pricing.
ROOM_PRICING_FIELDS = {"admission_date", "room_id", "bed_id", "initial_room_charge_per_day",
                       "is_observation", "status"}


def _refresh_discharge_total(db: Session, adm: Admission) -> None:
    dr = db.query(DischargeRecord).filter(DischargeRecord.admission_id == adm.id).first()
    if dr is None:
        return
    try:
        dr.total_charges = float(_compute_admission_charges(db, adm).get("subtotal") or 0)
    except Exception:
        pass


def _reprice_room(db: Session, admission_id: Optional[int]) -> Dict[str, Any]:
    """Rewrite room-charge lines on the admission's live bills from the
    current stay (dates / room / transfers / LOA) and re-total those bills.
    Returns {"bills": [{bill_id, total_before, total_after}, ...]} when any
    bill changed."""
    if not admission_id:
        return {}
    db.flush()
    adm = db.query(Admission).filter(Admission.id == admission_id).first()
    if adm is None:
        return {}
    db.refresh(adm, attribute_names=["discharge"])
    touched = bl.rebuild_room_lines(db, adm)
    results = [_recalc_bill(db, b) for b in touched]
    _refresh_discharge_total(db, adm)
    return {"bills": results} if results else {}


def _stay_edit(db: Session, user, obj, data):
    """Edit of a row that shapes the stay timeline (transfer, LOA, discharge
    date): re-price room lines on issued bills."""
    diff = apply_changes(obj, data)
    extra = _reprice_room(db, obj.admission_id) if diff else {}
    return diff, extra


def _stay_delete(db: Session, user, obj):
    aid = obj.admission_id
    db.delete(obj)
    db.flush()
    return _reprice_room(db, aid)


def _discharge_edit(db: Session, user, dr: DischargeRecord, data):
    diff = apply_changes(dr, data)
    extra = _reprice_room(db, dr.admission_id) if "discharge_date" in diff else {}
    return diff, extra

_visit_edit, _visit_delete = _billed_hooks(
    "visit", lambda v: v.visit_type, _visit_label, lambda v: float(v.charge_amount or 0),
)
_ot_edit, _ot_delete = _billed_hooks(
    "ot", lambda o: "ot_procedure", lambda db, o: f"OT: {o.procedure_name}", lambda o: o.total_charges,
)
_food_edit, _food_delete = _billed_hooks(
    "food_order", lambda f: "food",
    lambda db, f: f"Meal: {(f.meal_type or '').title()} on {f.meal_date.isoformat() if f.meal_date else ''}",
    lambda f: float(f.price or 0),
)


def _uploads_path(rel: Optional[str]) -> Optional[str]:
    if not rel:
        return None
    from app.utils.paths import get_uploads_dir
    root = os.path.abspath(get_uploads_dir())
    full = os.path.abspath(os.path.join(root, rel))
    return full if full.startswith(root + os.sep) else None


# ---------------------------------------------------------------------------
# Admission
# ---------------------------------------------------------------------------

def _admission_edit(db: Session, user, adm: Admission, data: Dict[str, Any]):
    """Admin correction of an admission. Room/bed changes are treated as a
    correction (not a transfer): the old bed is freed, the new bed claimed,
    no BedTransferHistory row is written. Status changes to/from 'admitted'
    release or claim the bed."""
    old_room_id, old_bed_id, old_status = adm.room_id, adm.bed_id, adm.status
    new_room_id = data.get("room_id", old_room_id)
    room_changed = new_room_id != old_room_id
    if room_changed:
        hid = getattr(user, "hospital_id", None)
        rq = db.query(RoomManagement).filter(RoomManagement.id == new_room_id)
        if hid is not None:
            rq = rq.filter(RoomManagement.hospital_id == hid)
        if not rq.first():
            raise HTTPException(status_code=404, detail="Room not found")
        if "bed_id" not in data:
            data["bed_id"] = None
        if "bed_number" not in data:
            data["bed_number"] = None
    new_bed_id = data.get("bed_id", old_bed_id)
    new_status = data.get("status", old_status)

    new_bed = None
    if new_bed_id:
        new_bed = db.query(Bed).filter(Bed.id == new_bed_id, Bed.room_id == new_room_id).first()
        if not new_bed:
            raise HTTPException(status_code=400, detail="Bed does not belong to the selected room")
        if new_bed_id != old_bed_id and "bed_number" not in data:
            data["bed_number"] = new_bed.bed_label

    held = db.query(Bed).filter(Bed.current_admission_id == adm.id).all()
    new_holds = new_status == "admitted" or (new_status == "draft" and bool(held))
    for b in held:
        if b.id != new_bed_id or not new_holds:
            b.status = "available"
            b.current_admission_id = None
    if new_holds and new_bed is not None and not any(b.id == new_bed.id for b in held):
        if (new_bed.current_admission_id and new_bed.current_admission_id != adm.id) or \
                new_bed.status not in ("available", "cleaning"):
            raise HTTPException(
                status_code=409,
                detail=f"Bed '{new_bed.bed_label}' is not free (status: {new_bed.status})",
            )
        new_bed.status = "occupied"
        new_bed.current_admission_id = adm.id

    # Legacy rooms (no Bed rows) track a plain counter.
    old_legacy_hold = old_status == "admitted" and not adm.is_catch_up
    new_legacy_hold = new_status == "admitted" and not adm.is_catch_up
    if old_legacy_hold and (room_changed or not new_legacy_hold):
        _legacy_room_adjust(db, old_room_id, +1)
    if new_legacy_hold and (room_changed or not old_legacy_hold):
        if not _legacy_room_adjust(db, new_room_id, -1):
            raise HTTPException(status_code=409, detail="No free bed in the selected room")

    # A room correction with no transfer history re-prices the whole stay at
    # the new room's rate unless the admin set the rate explicitly.
    if room_changed and "initial_room_charge_per_day" not in data:
        has_transfers = db.query(BedTransferHistory.id).filter(
            BedTransferHistory.admission_id == adm.id,
            BedTransferHistory.status.in_(["completed", "accepted"]),
        ).first() is not None
        if not has_transfers:
            new_room = db.query(RoomManagement).filter(RoomManagement.id == new_room_id).first()
            if new_room is not None:
                data["initial_room_charge_per_day"] = float(new_room.room_charge_per_day or 0)

    diff = apply_changes(adm, data)
    _sync_room_counts(db, {old_room_id, new_room_id})
    extra = _reprice_room(db, adm.id) if set(diff) & ROOM_PRICING_FIELDS else {}
    return diff, extra


def _admission_delete(db: Session, user, adm: Admission):
    """Hard-delete an admission and everything that exists only for it.
    Records owned by other modules (lab orders, pharmacy prescriptions / POS
    sales, simple prescriptions, insurance pre-auths) are detached (FK set to
    NULL) rather than deleted."""
    aid = adm.id
    counts: Dict[str, int] = {}

    def _del(name, model, *crit):
        n = db.query(model).filter(*crit).delete(synchronize_session=False)
        if n:
            counts[name] = counts.get(name, 0) + n

    def _null(name, model, crit, values):
        n = db.query(model).filter(crit).update(values, synchronize_session=False)
        if n:
            counts[name] = counts.get(name, 0) + n

    files = [d.file_path for d in db.query(AdmissionDocument).filter(AdmissionDocument.admission_id == aid).all()]
    files += [s.document_path for s in db.query(AdmissionSchemeApproval).filter(
        AdmissionSchemeApproval.admission_id == aid).all() if s.document_path]

    # ---- bills (admission bills + credit notes against them) ----
    bill_ids = [r[0] for r in db.query(Bill.id).filter(
        Bill.bill_type == "admission", Bill.reference_id == aid).all()]
    if bill_ids:
        bill_ids += [r[0] for r in db.query(Bill.id).filter(Bill.parent_bill_id.in_(bill_ids)).all()]
    rec_q = db.query(InsuranceReceivable.id).filter(InsuranceReceivable.admission_id == aid)
    if bill_ids:
        rec_q = db.query(InsuranceReceivable.id).filter(
            (InsuranceReceivable.admission_id == aid) | (InsuranceReceivable.bill_id.in_(bill_ids)))
    rec_ids = [r[0] for r in rec_q.all()]
    if rec_ids:
        _del("insurance_receipts", InsuranceReceipt, InsuranceReceipt.receivable_id.in_(rec_ids))
        _del("insurance_receivables", InsuranceReceivable, InsuranceReceivable.id.in_(rec_ids))
    if bill_ids:
        _del("bill_splits", BillSplit, BillSplit.bill_id.in_(bill_ids))
        _null("payments_unlinked", Payment, Payment.parent_payment_id.in_(
            select(Payment.id).where(Payment.bill_id.in_(bill_ids))), {Payment.parent_payment_id: None})
        _del("payments", Payment, Payment.bill_id.in_(bill_ids))
        _del("bill_items", BillItem, BillItem.bill_id.in_(bill_ids))
        _null("lab_orders_unbilled", PatientLabOrder, PatientLabOrder.inpatient_bill_id.in_(bill_ids),
              {PatientLabOrder.inpatient_bill_id: None})
        _null("prescriptions_unbilled", Prescription, Prescription.inpatient_bill_id.in_(bill_ids),
              {Prescription.inpatient_bill_id: None})
        _null("pharmacy_sales_unbilled", PharmacySale, PharmacySale.inpatient_bill_id.in_(bill_ids),
              {PharmacySale.inpatient_bill_id: None})

    # ---- detach records owned by other modules ----
    _null("lab_orders_detached", PatientLabOrder, PatientLabOrder.admission_id == aid,
          {PatientLabOrder.admission_id: None})
    _null("prescriptions_detached", Prescription, Prescription.admission_id == aid,
          {Prescription.admission_id: None})
    _null("pharmacy_sales_detached", PharmacySale, PharmacySale.admission_id == aid,
          {PharmacySale.admission_id: None})
    _null("simple_prescriptions_detached", SimplePrescription, SimplePrescription.admission_id == aid,
          {SimplePrescription.admission_id: None})
    _null("preauths_detached", InsurancePreAuth, InsurancePreAuth.admission_id == aid,
          {InsurancePreAuth.admission_id: None})
    _null("reservations_detached", BedReservation, BedReservation.related_admission_id == aid,
          {BedReservation.related_admission_id: None})
    _null("readmission_links_cleared", Admission, Admission.previous_admission_id == aid,
          {Admission.previous_admission_id: None})

    # ---- canteen orders exist only for this admission ----
    co_ids = [r[0] for r in db.query(CanteenOrder.id).filter(CanteenOrder.admission_id == aid).all()]
    if co_ids:
        _del("canteen_order_items", CanteenOrderItem, CanteenOrderItem.order_id.in_(co_ids))
        _del("canteen_orders", CanteenOrder, CanteenOrder.id.in_(co_ids))

    # ---- inpatient-owned children ----
    consent_ids = [r[0] for r in db.query(Consent.id).filter(Consent.admission_id == aid).all()]
    if consent_ids:
        _null("consent_doc_reservations_unlinked", ConsentDocReservation,
              ConsentDocReservation.consumed_consent_id.in_(consent_ids),
              {ConsentDocReservation.consumed_consent_id: None})
    for name, model in (
        ("dama_records", DAMARecord), ("body_release_records", BodyReleaseRecord),
        ("discharge_records", DischargeRecord), ("discharge_summaries", AdmissionDischargeSummary),
        ("visits", PatientVisit), ("ot_schedules", OTSchedule), ("documents", AdmissionDocument),
        ("nursing_notes", NursingNote), ("code_blue_events", CodeBlueEvent),
        ("shift_handovers", ShiftHandover), ("leave_of_absences", LeaveOfAbsence),
        ("vitals", VitalSigns), ("mar_entries", MedicationAdministration),
        ("deposits", AdmissionDeposit), ("ancillary_charges", AdmissionAncillaryCharge),
        ("package", AdmissionPackage), ("io_entries", FluidBalance),
        ("critical_alerts", CriticalLabAlert), ("consents", Consent),
        ("transfers", BedTransferHistory), ("nurse_assignments", NurseAssignment),
        ("payer_changes", AdmissionPayerChange), ("scheme_approvals", AdmissionSchemeApproval),
        ("gate_passes", GatePass), ("food_orders", FoodOrder),
    ):
        _del(name, model, model.admission_id == aid)
    if bill_ids:
        _del("bills", Bill, Bill.id.in_(bill_ids))

    # ---- release bed / room ----
    room_ids = {adm.room_id}
    for b in db.query(Bed).filter(Bed.current_admission_id == aid).all():
        b.status = "available"
        b.current_admission_id = None
        room_ids.add(b.room_id)
    if adm.status == "admitted" and not adm.is_catch_up:
        _legacy_room_adjust(db, adm.room_id, +1)

    db.flush()
    db.query(Admission).filter(Admission.id == aid).delete(synchronize_session=False)
    db.expunge(adm)
    _sync_room_counts(db, room_ids)
    return {"deleted": counts, "_files": files}


# ---------------------------------------------------------------------------
# Discharge (edit record / undo discharge) & mortality
# ---------------------------------------------------------------------------

MORTALITY_FIELDS = [
    "cause_of_death", "time_of_death", "death_certificate_number", "mlc_required", "mlc_number",
    "autopsy_done", "autopsy_findings", "body_handed_over_to", "body_handover_relationship",
    "body_handover_time", "body_handover_id_proof",
]


def _discharge_delete(db: Session, user, dr: DischargeRecord):
    """Undo a discharge: admission back to 'admitted', bed re-occupied (409 if
    someone else took it), discharge summary unlocked, DAMA / body-release
    rows tied to this discharge removed."""
    adm = db.query(Admission).filter(Admission.id == dr.admission_id).first()
    others = db.query(DischargeRecord.id).filter(
        DischargeRecord.admission_id == dr.admission_id, DischargeRecord.id != dr.id).count()
    extra: Dict[str, Any] = {}
    if adm is not None and adm.status == "discharged" and others == 0:
        if adm.bed_id:
            bed = db.query(Bed).filter(Bed.id == adm.bed_id).first()
            if bed is None:
                adm.bed_id = None
            else:
                taken = bed.current_admission_id not in (None, adm.id)
                if taken or (bed.current_admission_id is None and bed.status not in ("available", "cleaning")):
                    raise HTTPException(
                        status_code=409,
                        detail=(f"Bed '{bed.bed_label}' is no longer free (status: {bed.status}). "
                                "Free that bed or change this admission's bed, then undo the discharge."),
                    )
                if bed.status != "occupied":
                    db.add(BedTurnoverLog(
                        bed_id=bed.id, status_from=bed.status, status_to="occupied",
                        changed_by_id=user.id, notes="Admin override: discharge undone",
                    ))
                bed.status = "occupied"
                bed.current_admission_id = adm.id
        elif not adm.is_catch_up and not _legacy_room_adjust(db, adm.room_id, -1):
            raise HTTPException(
                status_code=409,
                detail="No free bed left in the patient's room. Free a bed first, then undo the discharge.",
            )
        adm.status = "admitted"
        summary = db.query(AdmissionDischargeSummary).filter(
            AdmissionDischargeSummary.admission_id == adm.id).first()
        if summary and summary.status == "locked":
            summary.status = "ready"
            summary.locked_at = None
        extra["admission_status"] = "admitted"
    db.query(DAMARecord).filter(DAMARecord.discharge_id == dr.id).delete(synchronize_session=False)
    db.query(BodyReleaseRecord).filter(BodyReleaseRecord.discharge_id == dr.id).delete(synchronize_session=False)
    db.delete(dr)
    if adm is not None:
        _sync_room_counts(db, {adm.room_id})
        reconcile_admission_bill_statuses(db, adm.id)
    extra["admission_id"] = dr.admission_id
    return extra


def _mortality_clear(db: Session, user, dr: DischargeRecord):
    for f in MORTALITY_FIELDS:
        col = DischargeRecord.__table__.c[f]
        setattr(dr, f, False if isinstance(col.type, Boolean) else None)
    return {"cleared": MORTALITY_FIELDS}


# ---------------------------------------------------------------------------
# Beds / room types
# ---------------------------------------------------------------------------

def _bed_edit(db: Session, user, bed: Bed, data):
    if "bed_label" in data:
        dup = db.query(Bed).filter(Bed.room_id == bed.room_id, Bed.bed_label == data["bed_label"],
                                   Bed.id != bed.id).first()
        if dup:
            raise HTTPException(status_code=400, detail=f"Bed '{data['bed_label']}' already exists in this room")
    extra = {}
    if data.get("status") and data["status"] != "occupied" and bed.current_admission_id:
        adm = db.query(Admission).filter(Admission.id == bed.current_admission_id).first()
        if adm and adm.bed_id == bed.id:
            adm.bed_id = None
        extra["detached_admission_id"] = bed.current_admission_id
        bed.current_admission_id = None
    diff = apply_changes(bed, data)
    _sync_room_counts(db, {bed.room_id})
    return diff, extra


def _bed_delete(db: Session, user, bed: Bed):
    """Delete a bed even if it has history. Admissions keep their free-text
    bed_number; structured references are cleared."""
    bid, room_id = bed.id, bed.room_id
    n_adm = db.query(Admission).filter(Admission.bed_id == bid).update(
        {Admission.bed_id: None}, synchronize_session=False)
    db.query(BedTransferHistory).filter(BedTransferHistory.from_bed_id == bid).update(
        {BedTransferHistory.from_bed_id: None}, synchronize_session=False)
    db.query(BedTransferHistory).filter(BedTransferHistory.to_bed_id == bid).update(
        {BedTransferHistory.to_bed_id: None}, synchronize_session=False)
    db.query(RoomMaintenance).filter(RoomMaintenance.bed_id == bid).update(
        {RoomMaintenance.bed_id: None}, synchronize_session=False)
    db.query(BedReservation).filter(BedReservation.bed_id == bid).update(
        {BedReservation.bed_id: None}, synchronize_session=False)
    n_log = db.query(BedTurnoverLog).filter(BedTurnoverLog.bed_id == bid).delete(synchronize_session=False)
    db.delete(bed)
    _sync_room_counts(db, {room_id})
    return {"admissions_unlinked": n_adm, "turnover_logs_deleted": n_log}


def _room_type_lookup(db: Session, user, ref: str):
    q = db.query(RoomType)
    hid = getattr(user, "hospital_id", None)
    if hid is not None:
        q = q.filter(RoomType.hospital_id == hid)
    if str(ref).isdigit():
        row = q.filter(RoomType.id == int(ref)).first()
        if row:
            return row
    return q.filter(RoomType.key == str(ref)).first()


def _room_type_delete(db: Session, user, rt: RoomType):
    in_use = db.query(RoomManagement.id).filter(
        RoomManagement.hospital_id == rt.hospital_id, RoomManagement.room_type == rt.key).count()
    db.delete(rt)
    return {"rooms_using_type": in_use}


# ---------------------------------------------------------------------------
# Misc hooks
# ---------------------------------------------------------------------------

def _vitals_edit(db: Session, user, v: VitalSigns, data):
    diff = apply_changes(v, data)
    if "temperature_c" in diff and v.temperature_c is not None and not MIN_BODY_C <= v.temperature_c <= MAX_BODY_C:
        raise HTTPException(status_code=400, detail=f"Temperature must be between {MIN_BODY_F:.0f} and {MAX_BODY_F:.0f} °F")
    merged = {col.name: getattr(v, col.name) for col in v.__table__.columns}
    is_abnormal, flags = _evaluate_vitals(merged)
    v.is_abnormal = is_abnormal
    v.abnormal_flags = flags or None
    news = compute_news2(merged)
    v.news2_score, v.news2_risk = news["score"], news["risk"]
    return diff, {}


def _consent_delete(db: Session, user, c: Consent):
    db.query(ConsentDocReservation).filter(ConsentDocReservation.consumed_consent_id == c.id).update(
        {ConsentDocReservation.consumed_consent_id: None}, synchronize_session=False)
    db.delete(c)
    return {}


def _document_delete(db: Session, user, doc: AdmissionDocument):
    path = doc.file_path
    db.delete(doc)
    return {"_files": [path]}


def _body_release_delete(db: Session, user, rec: BodyReleaseRecord):
    db.delete(rec)
    return {}


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

SPECS: List[Spec] = [
    Spec("admissions", Admission, "Admission",
         exclude=("is_readmission",),
         choices={
             "status": {"draft", "admitted", "discharged", "transferred", "cancelled"},
             "admission_type": {"emergency", "elective", "transfer"},
             "claim_status": {"none", "draft", "submitted", "approved", "rejected"},
             "acceptance_status": {"pending", "accepted", "rejected"},
             "condition_on_admission": {"stable", "critical", "serious"},
         },
         edit=_admission_edit, delete=_admission_delete),
    Spec("room-types", RoomType, "RoomType", editable=["label", "is_active"],
         lookup=_room_type_lookup, id_type=str, delete=_room_type_delete),
    Spec("beds", Bed, "Bed", editable=["bed_label", "status"],
         choices={"status": set(VALID_BED_STATUSES)}, edit=_bed_edit, delete=_bed_delete),
    Spec("maintenance", RoomMaintenance, "RoomMaintenance",
         exclude=("reported_by_id", "updated_by_id"),
         choices={"status": {"open", "in_progress", "completed", "deferred"},
                  "issue_type": {"electrical", "plumbing", "hvac", "equipment", "structural", "cleaning", "other"}}),
    Spec("loa", LeaveOfAbsence, "LeaveOfAbsence",
         choices={"status": {"active", "returned", "no_show", "cancelled"}},
         edit=_stay_edit, delete=_stay_delete),
    Spec("handovers", ShiftHandover, "ShiftHandover",
         choices={"from_shift": SHIFTS, "to_shift": SHIFTS}),
    Spec("code-blue", CodeBlueEvent, "CodeBlueEvent", choices={"event_type": {"code_blue", "rrt"}}),
    Spec("gate-passes", GatePass, "GatePass"),
    Spec("dama", DAMARecord, "DAMARecord", exclude=("discharge_id",)),
    Spec("discharges", DischargeRecord, "DischargeRecord",
         exclude=tuple(MORTALITY_FIELDS),
         choices={"discharge_type": {"normal", "against_advice", "transfer", "death"}},
         edit=_discharge_edit, delete=_discharge_delete),
    Spec("mortality", DischargeRecord, "MortalityDetails", editable=MORTALITY_FIELDS,
         delete=_mortality_clear),
    Spec("body-release", BodyReleaseRecord, "BodyReleaseRecord", exclude=("discharge_id",),
         delete=_body_release_delete),
    Spec("consents", Consent, "Consent", exclude=("doc_number",),
         choices={"consent_type": set(CONSENT_TYPES)}, delete=_consent_delete),
    Spec("documents", AdmissionDocument, "AdmissionDocument",
         editable=["document_name", "document_type", "notes"], delete=_document_delete),
    Spec("io", FluidBalance, "FluidBalance",
         choices={"io_type": {"intake", "output"}, "shift": SHIFTS}),
    Spec("mar", MedicationAdministration, "MedicationAdministration"),
    Spec("visits", PatientVisit, "PatientVisit", exclude=("bill_id", "billed", "auto_posted"),
         choices={"visit_type": {"doctor_visit", "duty_doctor_visit", "nurse_visit", "procedure"}},
         edit=_visit_edit, delete=_visit_delete),
    Spec("vitals", VitalSigns, "VitalSigns",
         exclude=("is_abnormal", "abnormal_flags", "news2_score", "news2_risk"),
         choices={"shift": SHIFTS}, edit=_vitals_edit),
    Spec("nursing-notes", NursingNote, "NursingNote",
         choices={"shift": SHIFTS,
                  "note_type": {"observation", "medication", "vitals", "procedure", "handover", "general"}}),
    Spec("reservations", BedReservation, "BedReservation",
         choices={"status": {"active", "converted", "cancelled", "expired"}}),
    Spec("transfers", BedTransferHistory, "BedTransferHistory", edit=_stay_edit, delete=_stay_delete),
    Spec("nurse-assignments", NurseAssignment, "NurseAssignment", choices={"shift": SHIFTS}),
    Spec("ot", OTSchedule, "OTSchedule", exclude=("bill_id", "billed"),
         choices={"status": {"scheduled", "in_progress", "completed", "cancelled", "postponed"}},
         edit=_ot_edit, delete=_ot_delete),
    Spec("food-orders", FoodOrder, "FoodOrder", exclude=("bill_id", "billed"),
         choices={"meal_type": {"breakfast", "lunch", "dinner", "snacks"},
                  "status": {"ordered", "delivered", "cancelled"}},
         edit=_food_edit, delete=_food_delete),
]


# ---------------------------------------------------------------------------
# Generic endpoint bodies
# ---------------------------------------------------------------------------

def _public(extra: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in extra.items() if not k.startswith("_")}


def _remove_files(paths) -> List[str]:
    removed = []
    for rel in paths or []:
        full = _uploads_path(rel)
        try:
            if full and os.path.exists(full):
                os.remove(full)
                removed.append(rel)
        except OSError:
            pass
    return removed


def _do_edit(spec: Spec, ref, body: OverrideEdit, user, db: Session):
    obj = _get(spec, db, user, ref)
    raw = changes(body)
    if not raw:
        raise HTTPException(status_code=400, detail="No fields to change")
    data = _normalize(spec, db, raw)
    before = snapshot(obj)
    try:
        diff, extra = (spec.edit or (lambda d, u, o, dt: (apply_changes(o, dt), {})))(db, user, obj, data)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="This change conflicts with an existing record")
    except Exception:
        db.rollback()
        raise
    db.refresh(obj)
    after = snapshot(obj)
    audit_override(
        db, user, action="admin_edit", resource_type=spec.label, resource_id=obj.id,
        reason=body.reason, before=before, after=after, extra={"changes": diff, **_public(extra)},
    )
    return {"message": f"{spec.label} #{obj.id} updated", "id": obj.id, "changes": diff,
            "record": after, **_public(extra)}


def _do_delete(spec: Spec, ref, body: OverrideReason, user, db: Session):
    obj = _get(spec, db, user, ref)
    before = snapshot(obj)
    oid = obj.id
    try:
        extra = (spec.delete or (lambda d, u, o: (d.delete(o), {})[1]))(db, user, obj) or {}
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Could not delete: other records still reference it")
    except Exception:
        db.rollback()
        raise
    removed = _remove_files(extra.pop("_files", []))
    if removed:
        extra["files_removed"] = removed
    audit_override(
        db, user, action="admin_delete", resource_type=spec.label, resource_id=oid,
        reason=body.reason, before=before, extra=_public(extra),
    )
    return {"message": f"{spec.label} #{oid} deleted", "id": oid, **_public(extra)}


def _register(spec: Spec) -> None:
    path = f"/{spec.entity}/{{item_id}}"
    slug = spec.entity.replace("-", "_")
    id_type = spec.id_type

    if spec.allow_edit:
        edit_model = _build_edit_model(spec)

        def edit_endpoint(
            item_id: id_type,  # type: ignore[valid-type]
            body: edit_model,  # type: ignore[valid-type]
            current_user: User = Depends(require_admin_override),
            db: Session = Depends(get_db),
        ):
            return _do_edit(spec, item_id, body, current_user, db)

        router.add_api_route(path, edit_endpoint, methods=["PUT"], name=f"admin_edit_{slug}",
                             summary=f"Admin edit {spec.label}")

    if spec.allow_delete:
        def delete_endpoint(
            item_id: id_type,  # type: ignore[valid-type]
            body: OverrideReason,
            current_user: User = Depends(require_admin_override),
            db: Session = Depends(get_db),
        ):
            return _do_delete(spec, item_id, body, current_user, db)

        router.add_api_route(path, delete_endpoint, methods=["DELETE"], name=f"admin_delete_{slug}",
                             summary=f"Admin hard-delete {spec.label}")


for _spec in SPECS:
    _register(_spec)
