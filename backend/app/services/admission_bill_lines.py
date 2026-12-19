"""Admission-bill line plumbing for admin overrides.

* ``find_source_line`` — the BillItem written for a source record (visit, OT,
  ancillary, lab order, food order, package, room). Lines written since
  source linkage exist carry ``source_ref_type`` / ``source_ref_id`` (see the
  ``BILL_SRC_*`` constants in routes/inpatient.py) and are matched exactly.
  Bills written before that have NULL pointers; for those the old
  name-prefix + amount match is used, restricted to unstamped lines, and the
  matched line is stamped so the next lookup is exact.
* ``rebuild_room_lines`` — re-price the room-charge lines of an admission's
  live bills after the stay changed (dates, room, transfers, LOA, package).
* ``package_coverage`` / ``reprice_package_change`` — re-price the items a
  package covered when the package is removed or swapped after billing.

Bill re-totalling is left to the caller (each override router owns its
``_recalc_bill``); the functions here return the bills they touched.
"""
from __future__ import annotations

from datetime import datetime
from typing import Dict, Iterable, List, Optional, Set

from sqlalchemy.orm import Session

from app.models.billing import Bill, BillItem

EPS = 0.01

# Coverage keys used by package_coverage(); they double as source_ref_type
# values for the non-pharmacy kinds.
COVERAGE_KINDS = ("visit", "ot", "ancillary", "lab_order", "prescription", "pharmacy_sale")


def _ip():
    from app.routes import inpatient as ip
    return ip


# ---------------------------------------------------------------------------
# Line lookup
# ---------------------------------------------------------------------------
def find_source_line(
    db: Session,
    bill_id: Optional[int],
    source_type: str,
    source_id: Optional[int],
    *,
    item_type: Optional[str] = None,
    name_prefix: Optional[str] = None,
    name_contains: Optional[str] = None,
    amount: Optional[float] = None,
) -> Optional[BillItem]:
    """Exact (source_type, source_id) match first; legacy name match second."""
    if not bill_id:
        return None
    if source_id is not None:
        line = db.query(BillItem).filter(
            BillItem.bill_id == bill_id,
            BillItem.source_ref_type == source_type,
            BillItem.source_ref_id == source_id,
        ).order_by(BillItem.id.asc()).first()
        if line is not None:
            return line
    if name_prefix is None and name_contains is None:
        return None
    q = db.query(BillItem).filter(BillItem.bill_id == bill_id, BillItem.source_ref_type.is_(None))
    if item_type:
        q = q.filter(BillItem.item_type == item_type)
    rows = q.order_by(BillItem.id.asc()).all()
    cands = [
        r for r in rows
        if (name_prefix is not None and (r.item_name or "").startswith(name_prefix))
        or (name_contains is not None and name_contains in (r.item_name or ""))
    ]
    found = None
    if amount is not None:
        for r in cands:
            if abs(float(r.total_price or 0) - float(amount or 0)) < EPS:
                found = r
                break
    if found is None and len(cands) == 1:
        found = cands[0]
    if found is not None and source_id is not None:
        # Backfill the pointer so later overrides on this bill match exactly.
        found.source_ref_type = source_type
        found.source_ref_id = source_id
    return found


def visit_label(db: Session, v) -> str:
    """Label the bill writer uses for a visit line (without the excess suffix)."""
    from app.models.user import User
    visitor = db.query(User).filter(User.id == v.visitor_id).first()
    vt = v.visit_type or ""
    return f"{vt.replace('_', ' ').title()} - {visitor.first_name} {visitor.last_name}" if visitor else vt


def ancillary_prefix(db: Session, charge) -> str:
    from app.models.inpatient import AncillaryServiceCatalog
    svc = db.query(AncillaryServiceCatalog).filter(AncillaryServiceCatalog.id == charge.service_id).first()
    return (svc.service_name if svc else "Service") or ""


def find_visit_line(db: Session, bill_id, v, amount: Optional[float] = None):
    return find_source_line(db, bill_id, "visit", v.id, item_type=v.visit_type,
                            name_prefix=visit_label(db, v),
                            amount=float(v.charge_amount or 0) if amount is None else amount)


def find_ot_line(db: Session, bill_id, ot, amount: Optional[float] = None):
    return find_source_line(db, bill_id, "ot", ot.id, item_type="ot_procedure",
                            name_prefix=f"OT: {ot.procedure_name}",
                            amount=float(ot.total_charges or 0) if amount is None else amount)


def find_ancillary_line(db: Session, bill_id, charge, amount: Optional[float] = None):
    return find_source_line(db, bill_id, "ancillary", charge.id, item_type="ancillary",
                            name_prefix=ancillary_prefix(db, charge),
                            amount=float(charge.total_amount or 0) if amount is None else amount)


def find_lab_line(db: Session, bill_id, order):
    contains = f"({order.order_number})" if order.order_number else None
    return find_source_line(db, bill_id, "lab_order", order.id, item_type="lab_test",
                            name_contains=contains)


# ---------------------------------------------------------------------------
# Bills of an admission
# ---------------------------------------------------------------------------
def live_admission_bills(db: Session, admission_id: int) -> List[Bill]:
    return db.query(Bill).filter(
        Bill.bill_type == "admission",
        Bill.reference_id == admission_id,
        Bill.status != "cancelled",
    ).order_by(Bill.id.asc()).all()


def _is_room_line(line: BillItem) -> bool:
    if line.source_ref_type == "room":
        return True
    return line.source_ref_type is None and (line.item_type or "") == "room_charge"


def _room_lines(db: Session, bill_id: int) -> List[BillItem]:
    rows = db.query(BillItem).filter(BillItem.bill_id == bill_id).order_by(BillItem.id.asc()).all()
    return [r for r in rows if _is_room_line(r)]


def rebuild_room_lines(db: Session, admission, *, ensure: bool = False) -> List[Bill]:
    """Re-price room-charge lines on the admission's live bills.

    Bills that carry room lines are rewritten in id order, each from
    ``_compute_admission_charges(unbilled_only=True)`` — the same computation
    the bill writer uses — so a later bill only picks up stay days not
    already on an earlier one. Interim bills are capped at their bill date
    (the stay they covered when issued); final bills run to the discharge
    date (or now). Bills with no room line are left alone (room removed on
    purpose, observation, fully package-covered) unless ``ensure`` is set and
    no bill has a room line at all — then the latest bill receives them
    (used when a package that covered the room is removed).

    Returns the bills whose room lines changed. Caller re-totals them."""
    ip = _ip()
    bills = live_admission_bills(db, admission.id)
    if not bills:
        return []
    existing = {b.id: _room_lines(db, b.id) for b in bills}
    targets = [b for b in bills if existing[b.id]]
    if not targets and ensure:
        finals = [b for b in bills if (b.bill_subtype or "final") == "final"]
        targets = [(finals or bills)[-1]]
    if not targets:
        return []

    def _sig(lines):
        return sorted((l.item_name, round(float(l.quantity or 0), 2), round(float(l.total_price or 0), 2))
                      for l in lines)

    before = {b.id: _sig(existing[b.id]) for b in targets}
    for b in targets:
        for line in existing[b.id]:
            db.delete(line)
    db.flush()

    for b in targets:
        end_at = None if (b.bill_subtype or "final") == "final" else ip._as_naive(b.bill_date)
        breakdown = ip._compute_admission_charges(db, admission, unbilled_only=True, end_at=end_at)
        for spec in ip._room_bill_line_specs(breakdown):
            db.add(BillItem(
                bill_id=b.id,
                item_type="room_charge",
                source_ref_type=ip.BILL_SRC_ROOM,
                source_ref_id=admission.id,
                **spec,
            ))
        db.flush()

    return [b for b in targets if _sig(_room_lines(db, b.id)) != before[b.id]]


# ---------------------------------------------------------------------------
# Package coverage
# ---------------------------------------------------------------------------
def _empty_coverage() -> Dict[str, Set[int]]:
    return {k: set() for k in COVERAGE_KINDS}


def package_coverage(db: Session, admission) -> Dict[str, Set[int]]:
    """Ids of source records the admission's current package covers, by kind.
    Uses the package overlay of _compute_admission_charges (the rule the bill
    writer applies)."""
    ip = _ip()
    cov = _empty_coverage()
    ap, pkg = ip._get_package_assignment(db, admission.id)
    if not ap or not pkg:
        return cov
    bd = ip._compute_admission_charges(db, admission, unbilled_only=False, apply_package=True)
    for vdata in (bd.get("visits") or {}).values():
        for it in vdata.get("items", []):
            if it.get("included_in_package"):
                cov["visit"].add(it["id"])
    for key, entries in (("ot", "ot_entries"), ("ancillary", "ancillary_entries"), ("lab_order", "lab_entries")):
        for e in bd.get(entries) or []:
            if e.get("included_in_package"):
                cov[key].add(e["id"])
    block = bd.get("package") or {}
    boundary = None
    if block.get("boundary_at"):
        try:
            boundary = datetime.fromisoformat(block["boundary_at"])
        except ValueError:
            boundary = None
    if ip._PKG_CAT_PHARMACY in set(block.get("included_services") or []):
        for rx in bd.get("_pharmacy_rxs") or []:
            when = getattr(rx, "dispensed_date", None) or getattr(rx, "prescription_date", None)
            if ip._pkg_covers(boundary, when):
                cov["prescription"].add(rx.id)
        for sale in bd.get("_pharmacy_pos_sales") or []:
            if ip._pkg_covers(boundary, getattr(sale, "sale_date", None)):
                cov["pharmacy_sale"].add(sale.id)
    return cov


def _bill_sources(db: Session, bill_id: int, kind: str, ids: Iterable[int]):
    from app.models.inpatient import AdmissionAncillaryCharge, OTSchedule, PatientVisit
    from app.models.lab import PatientLabOrder
    from app.models.pharmacy import PharmacySale, Prescription
    ids = list(ids)
    if not ids:
        return []
    model, col = {
        "visit": (PatientVisit, PatientVisit.bill_id),
        "ot": (OTSchedule, OTSchedule.bill_id),
        "ancillary": (AdmissionAncillaryCharge, AdmissionAncillaryCharge.bill_id),
        "lab_order": (PatientLabOrder, PatientLabOrder.inpatient_bill_id),
        "prescription": (Prescription, Prescription.inpatient_bill_id),
        "pharmacy_sale": (PharmacySale, PharmacySale.inpatient_bill_id),
    }[kind]
    return db.query(model).filter(col == bill_id, model.id.in_(ids)).order_by(model.id.asc()).all()


def _pharmacy_lines(db: Session, bill_id: int, kind: str, src) -> List[BillItem]:
    from app.models.pharmacy import PharmacySaleItem, PrescriptionItem
    if kind == "prescription":
        ref, item_ids = "prescription_item", [r[0] for r in db.query(PrescriptionItem.id).filter(
            PrescriptionItem.prescription_id == src.id).all()]
        whole = "prescription"
    else:
        ref, item_ids = "pharmacy_sale_item", [r[0] for r in db.query(PharmacySaleItem.id).filter(
            PharmacySaleItem.sale_id == src.id).all()]
        whole = "pharmacy_sale"
    q = db.query(BillItem).filter(BillItem.bill_id == bill_id)
    rows = q.filter(BillItem.source_ref_type == ref, BillItem.source_ref_id.in_(item_ids)).all() if item_ids else []
    rows += q.filter(BillItem.source_ref_type == whole, BillItem.source_ref_id == src.id).all()
    return rows


def _existing_line(db: Session, bill_id: int, kind: str, src, amount: Optional[float] = None):
    if kind == "visit":
        return find_visit_line(db, bill_id, src, amount)
    if kind == "ot":
        return find_ot_line(db, bill_id, src)
    if kind == "ancillary":
        return find_ancillary_line(db, bill_id, src)
    if kind == "lab_order":
        return find_lab_line(db, bill_id, src)
    rows = _pharmacy_lines(db, bill_id, kind, src)
    return rows[0] if rows else None


def reprice_package_change(
    db: Session, admission, old_cov: Dict[str, Set[int]], new_cov: Dict[str, Set[int]],
) -> List[Bill]:
    """After a package was removed / swapped: items no longer covered get a
    full-price line on the bill that consumed them; items newly covered lose
    their line. Manual lines and lines of unaffected items are untouched.
    Room lines are re-priced too (``rebuild_room_lines(ensure=True)``).
    Returns touched bills; caller re-totals them."""
    ip = _ip()
    touched: Dict[int, Bill] = {}
    uncovered = {k: old_cov.get(k, set()) - new_cov.get(k, set()) for k in COVERAGE_KINDS}
    covered = {k: new_cov.get(k, set()) - old_cov.get(k, set()) for k in COVERAGE_KINDS}

    for bill in live_admission_bills(db, admission.id):
        # ---- items that lost coverage → bill them at the normal rate
        add = {k: [] for k in COVERAGE_KINDS}
        for kind in COVERAGE_KINDS:
            for src in _bill_sources(db, bill.id, kind, uncovered[kind]):
                if _existing_line(db, bill.id, kind, src) is None:
                    add[kind].append(src)
        if add["visit"]:
            from app.models.inpatient import PatientVisit
            on_bill = db.query(PatientVisit).filter(PatientVisit.bill_id == bill.id).all()
            billable = ip._apply_per_day_visit_billing(on_bill)
            for v in add["visit"]:
                v._billable_amount = billable.get(v.id, float(v.charge_amount or 0))
        if any(add.values()):
            ip._emit_breakdown_bill_lines(db, bill, admission, {
                "_package": None, "_package_obj": None,
                "_visits": add["visit"], "_ot": add["ot"], "_ancillary": add["ancillary"],
                "_pharmacy_rxs": add["prescription"], "_pharmacy_pos_sales": add["pharmacy_sale"],
                "_lab_orders": add["lab_order"], "_food_orders": [], "_canteen_orders": [],
            }, include_room=False)
            touched[bill.id] = bill

        # ---- items that gained coverage → drop their line
        for kind in COVERAGE_KINDS:
            for src in _bill_sources(db, bill.id, kind, covered[kind]):
                if kind in ("prescription", "pharmacy_sale"):
                    lines = _pharmacy_lines(db, bill.id, kind, src)
                else:
                    line = _existing_line(db, bill.id, kind, src)
                    lines = [line] if line is not None else []
                for line in lines:
                    db.delete(line)
                    touched[bill.id] = bill
        db.flush()

    for b in rebuild_room_lines(db, admission, ensure=True):
        touched[b.id] = b
    return sorted(touched.values(), key=lambda b: b.id)
