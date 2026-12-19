"""Admin (super_admin / hospital_admin) edit + hard-delete overrides for
inpatient clinical & admission records — /api/admin-override/inpatient/*."""
import json
import os
import uuid
from datetime import date, datetime, timedelta

import pytest

from admin_override_helpers import delete_with_reason, hospital_admin_headers, non_admin_headers

API = "/api/inpatient"
AO = "/api/admin-override/inpatient"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _insert(S, model, **kw):
    s = S()
    try:
        obj = model(**kw)
        s.add(obj)
        s.commit()
        return obj.id
    finally:
        s.close()


def _row(S, model, rid):
    s = S()
    try:
        obj = s.query(model).filter(model.id == rid).first()
        if obj is not None:
            s.expunge(obj)
        return obj
    finally:
        s.close()


def _count(S, model, *crit):
    s = S()
    try:
        return s.query(model).filter(*crit).count()
    finally:
        s.close()


def _audit(S, action, resource_type, resource_id):
    from app.models.audit import AuditLog
    s = S()
    try:
        return s.query(AuditLog).filter(
            AuditLog.category == "admin_override",
            AuditLog.action == action,
            AuditLog.resource_type == resource_type,
            AuditLog.resource_id == str(resource_id),
        ).order_by(AuditLog.id.desc()).first()
    finally:
        s.close()


def _assert_audit(S, action, resource_type, resource_id, reason):
    row = _audit(S, action, resource_type, resource_id)
    assert row is not None, f"no audit row for {action} {resource_type} #{resource_id}"
    assert json.loads(row.details)["reason"] == reason


def _new_patient(S, seed):
    from app.models.patient import Patient
    return _insert(S, Patient, patient_id=str(uuid.uuid4()), first_name="Ovr",
                   last_name=uuid.uuid4().hex[:6], date_of_birth=date(1985, 5, 5),
                   gender="female", primary_phone="9000000000", hospital_id=seed["hospital_id"])


def _room(client, headers, beds=0, count=3):
    r = client.post(f"{API}/rooms", json={
        "room_number": f"AO-{uuid.uuid4().hex[:6]}", "room_type": "general",
        "bed_count": count, "room_charge_per_day": 100.0,
    }, headers=headers)
    assert r.status_code == 201, r.text
    room_id = r.json()["id"]
    bed_ids = []
    for i in range(beds):
        b = client.post(f"{API}/rooms/{room_id}/beds", json={"bed_label": f"B{i}"}, headers=headers)
        assert b.status_code == 201, b.text
        bed_ids.append(b.json()["id"])
    return room_id, bed_ids


def _room_state(S, room_id):
    from app.models.inpatient import RoomManagement
    r = _row(S, RoomManagement, room_id)
    return r.available_beds, r.is_occupied


def _admit(client, headers, S, seed, room_id, bed_id=None):
    pid = _new_patient(S, seed)
    body = {"patient_id": pid, "admitting_doctor_id": seed["doctor_user_id"], "room_id": room_id,
            "admission_type": "elective", "admission_reason": "admin override test"}
    if bed_id:
        body["bed_id"] = bed_id
    r = client.post(f"{API}/admissions", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["id"], pid


@pytest.fixture(scope="module")
def ha(TestSessionLocal, seed_data):
    return hospital_admin_headers(TestSessionLocal, seed_data)


@pytest.fixture(scope="module")
def na(TestSessionLocal, seed_data):
    return non_admin_headers(TestSessionLocal, seed_data)


@pytest.fixture(scope="module")
def ctx(client, auth_headers, TestSessionLocal, seed_data):
    room_id, bed_ids = _room(client, auth_headers, beds=2)
    adm_id, pid = _admit(client, auth_headers, TestSessionLocal, seed_data, room_id, bed_ids[0])
    c = {"room_id": room_id, "bed_ids": bed_ids, "admission_id": adm_id, "patient_id": pid,
         "hid": seed_data["hospital_id"], "uid": seed_data["admin_user_id"],
         "doc": seed_data["doctor_user_id"], "files": []}
    yield c
    for path in c["files"]:  # uploads written by f_document that a test left behind
        if os.path.exists(path):
            os.remove(path)


# ---------------------------------------------------------------------------
# factories for the generic CRUD matrix
# ---------------------------------------------------------------------------

def _discharge_row(S, c, discharge_type="death"):
    from app.models.inpatient import DischargeRecord
    return _insert(S, DischargeRecord, admission_id=c["admission_id"], discharge_type=discharge_type,
                   discharge_approved_by_id=c["uid"])


def f_maintenance(S, c):
    from app.models.inpatient import RoomMaintenance
    return _insert(S, RoomMaintenance, room_id=c["room_id"], issue_type="plumbing", title="Leak",
                   reported_by_id=c["uid"], hospital_id=c["hid"])


def f_loa(S, c):
    from app.models.inpatient import LeaveOfAbsence
    now = datetime.now()
    return _insert(S, LeaveOfAbsence, admission_id=c["admission_id"], start_datetime=now - timedelta(hours=5),
                   expected_return_datetime=now, reason="Family", approved_by_doctor_id=c["doc"],
                   status="returned", hospital_id=c["hid"], created_by_id=c["uid"])


def f_handover(S, c):
    from app.models.inpatient import ShiftHandover
    return _insert(S, ShiftHandover, admission_id=c["admission_id"], handover_date=datetime.now(),
                   from_shift="morning", from_nurse_id=c["uid"], hospital_id=c["hid"])


def f_code_blue(S, c):
    from app.models.inpatient import CodeBlueEvent
    return _insert(S, CodeBlueEvent, admission_id=c["admission_id"], patient_id=c["patient_id"],
                   event_datetime=datetime.now(), location="Ward", activated_by_id=c["uid"],
                   outcome="rosc", hospital_id=c["hid"], created_by_id=c["uid"])


def f_gate_pass(S, c):
    from app.models.inpatient import GatePass
    return _insert(S, GatePass, admission_id=c["admission_id"], pass_number=f"GP-{uuid.uuid4().hex[:8]}",
                   generated_by_id=c["uid"], hospital_id=c["hid"])


def f_dama(S, c):
    from app.models.inpatient import DAMARecord
    dr = _discharge_row(S, c, "against_advice")
    return _insert(S, DAMARecord, discharge_id=dr, admission_id=c["admission_id"], patient_id=c["patient_id"],
                   attending_doctor_id=c["doc"], medical_advice_given="Stay", risks_explained="Risky",
                   primary_signature="Pt", witness_name="Nurse", witness_signature="N",
                   hospital_id=c["hid"], created_by_id=c["uid"])


def f_body_release(S, c):
    from app.models.inpatient import BodyReleaseRecord
    # body release is unique per admission → use a fresh admission row
    from app.models.inpatient import Admission
    adm = _insert(S, Admission, admission_number=f"ADM-AO-{uuid.uuid4().hex[:8]}", patient_id=c["patient_id"],
                  admitting_doctor_id=c["doc"], room_id=c["room_id"], admission_type="elective",
                  status="discharged", is_catch_up=True)
    from app.models.inpatient import DischargeRecord
    dr = _insert(S, DischargeRecord, admission_id=adm, discharge_type="death", discharge_approved_by_id=c["uid"])
    return _insert(S, BodyReleaseRecord, admission_id=adm, discharge_id=dr, mortuary_slot="M1")


def f_consent(S, c):
    from app.models.inpatient import Consent
    return _insert(S, Consent, admission_id=c["admission_id"], patient_id=c["patient_id"], consent_type="surgical",
                   hospital_id=c["hid"], created_by_id=c["uid"])


def f_document(S, c):
    from app.models.inpatient import AdmissionDocument
    from app.utils.paths import get_uploads_dir
    rel = os.path.join("admission_documents", f"ao_test_{uuid.uuid4().hex}.txt")
    full = os.path.join(get_uploads_dir(), rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as fh:
        fh.write("x")
    c.setdefault("files", []).append(full)
    return _insert(S, AdmissionDocument, admission_id=c["admission_id"], document_type="other",
                   document_name="Scan", file_name=os.path.basename(rel), file_path=rel, uploaded_by_id=c["uid"])


def f_io(S, c):
    from app.models.inpatient import FluidBalance
    return _insert(S, FluidBalance, admission_id=c["admission_id"], patient_id=c["patient_id"],
                   recorded_by_id=c["uid"], shift="morning", io_type="intake", category="oral",
                   amount_ml=200, hospital_id=c["hid"])


def f_mar(S, c):
    from app.models.inpatient import MedicationAdministration
    # an administered dose — normally locked against edit/delete
    return _insert(S, MedicationAdministration, admission_id=c["admission_id"], patient_id=c["patient_id"],
                   status="given", administered_at=datetime.now(), administered_by_id=c["uid"],
                   dose_given="500mg", hospital_id=c["hid"])


def f_vitals(S, c):
    from app.models.inpatient import VitalSigns
    return _insert(S, VitalSigns, admission_id=c["admission_id"], patient_id=c["patient_id"],
                   recorded_by_id=c["uid"], hospital_id=c["hid"])


def f_nursing_note(S, c):
    from app.models.inpatient import NursingNote
    return _insert(S, NursingNote, admission_id=c["admission_id"], patient_id=c["patient_id"], nurse_id=c["uid"],
                   shift="night", note_type="general", content="Slept well", hospital_id=c["hid"])


def f_reservation(S, c):
    from app.models.inpatient import BedReservation
    return _insert(S, BedReservation, room_id=c["room_id"], reserved_for_date=datetime.now() + timedelta(days=1),
                   reserved_by_id=c["uid"], hospital_id=c["hid"])


def f_transfer(S, c):
    from app.models.inpatient import BedTransferHistory
    return _insert(S, BedTransferHistory, admission_id=c["admission_id"], to_room_id=c["room_id"],
                   reason="Ward change", status="accepted", transfer_type="ward_change",
                   transferred_by_id=c["uid"], hospital_id=c["hid"])


def f_nurse_assignment(S, c):
    from app.models.inpatient import NurseAssignment
    return _insert(S, NurseAssignment, admission_id=c["admission_id"], nurse_id=c["uid"], shift="morning",
                   assignment_date=datetime.now(), assigned_by_id=c["uid"], hospital_id=c["hid"])


def f_ot(S, c):
    from app.models.inpatient import OTSchedule
    return _insert(S, OTSchedule, admission_id=c["admission_id"], patient_id=c["patient_id"], surgeon_id=c["doc"],
                   ot_room_number="OT1", procedure_name="Appendectomy", scheduled_date=datetime.now(),
                   created_by_id=c["uid"], hospital_id=c["hid"])


def f_food(S, c):
    from app.models.inpatient import FoodOrder
    return _insert(S, FoodOrder, admission_id=c["admission_id"], hospital_id=c["hid"],
                   meal_date=date.today() - timedelta(days=int(uuid.uuid4().int % 300) + 1),
                   meal_type="lunch", price=80)


def f_visit(S, c):
    from app.models.inpatient import PatientVisit
    return _insert(S, PatientVisit, admission_id=c["admission_id"], patient_id=c["patient_id"],
                   visitor_id=c["doc"], visit_type="doctor_visit", charge_amount=200,
                   created_by_id=c["uid"], hospital_id=c["hid"])


def f_bed(S, c):
    from app.models.inpatient import Bed, BedTurnoverLog
    bid = _insert(S, Bed, room_id=c["room_id"], bed_label=f"X{uuid.uuid4().hex[:4]}", status="available")
    _insert(S, BedTurnoverLog, bed_id=bid, status_from="cleaning", status_to="available", changed_by_id=c["uid"])
    return bid


def f_room_type(S, c):
    from app.models.inpatient import RoomType
    return _insert(S, RoomType, hospital_id=c["hid"], key=f"ao_{uuid.uuid4().hex[:6]}", label="AO Type")


def _model(name):
    from app.models import inpatient as m
    return getattr(m, name)


# entity: (model name, factory, edit payload, column, expected value)
GENERIC = {
    "maintenance": ("RoomMaintenance", f_maintenance, {"status": "completed", "title": "Fixed leak"}, "title", "Fixed leak"),
    "loa": ("LeaveOfAbsence", f_loa, {"record_reason": "Wedding"}, "reason", "Wedding"),
    "handovers": ("ShiftHandover", f_handover, {"from_shift": "night"}, "from_shift", "night"),
    "code-blue": ("CodeBlueEvent", f_code_blue, {"location": "ICU"}, "location", "ICU"),
    "gate-passes": ("GatePass", f_gate_pass, {"pass_number": "GP-EDITED-1"}, "pass_number", "GP-EDITED-1"),
    "dama": ("DAMARecord", f_dama, {"witness_name": "Sister Ann"}, "witness_name", "Sister Ann"),
    "body-release": ("BodyReleaseRecord", f_body_release, {"mortuary_slot": "M9"}, "mortuary_slot", "M9"),
    "consents": ("Consent", f_consent, {"consent_type": "anaesthesia"}, "consent_type", "anaesthesia"),
    "documents": ("AdmissionDocument", f_document, {"document_name": "CT Scan"}, "document_name", "CT Scan"),
    "io": ("FluidBalance", f_io, {"amount_ml": 350}, "amount_ml", 350),
    "mar": ("MedicationAdministration", f_mar, {"dose_given": "250mg"}, "dose_given", "250mg"),
    "vitals": ("VitalSigns", f_vitals, {"heart_rate": 150}, "is_abnormal", True),
    "nursing-notes": ("NursingNote", f_nursing_note, {"content": "Corrected"}, "content", "Corrected"),
    "reservations": ("BedReservation", f_reservation, {"status": "cancelled"}, "status", "cancelled"),
    "transfers": ("BedTransferHistory", f_transfer, {"record_reason": "Corrected reason"}, "reason", "Corrected reason"),
    "nurse-assignments": ("NurseAssignment", f_nurse_assignment, {"shift": "night"}, "shift", "night"),
    "ot": ("OTSchedule", f_ot, {"surgeon_fee": 500}, "surgeon_fee", 500),
    "food-orders": ("FoodOrder", f_food, {"meal_type": "dinner"}, "meal_type", "dinner"),
    "visits": ("PatientVisit", f_visit, {"charge_amount": 250}, "charge_amount", 250),
    "beds": ("Bed", f_bed, {"bed_label": "ZZ1"}, "bed_label", "ZZ1"),
    "room-types": ("RoomType", f_room_type, {"label": "Renamed Type"}, "label", "Renamed Type"),
}


@pytest.mark.parametrize("entity", list(GENERIC.keys()))
def test_generic_edit_and_delete(entity, client, auth_headers, ha, na, ctx, TestSessionLocal):
    S = TestSessionLocal
    model_name, factory, payload, col, expected = GENERIC[entity]
    model = _model(model_name)
    rid = factory(S, ctx)
    url = f"{AO}/{entity}/{rid}"

    # Non-admin roles are refused.
    assert client.put(url, json={"reason": "fix typo", **payload}, headers=na).status_code == 403
    assert delete_with_reason(client, url, na).status_code == 403
    # Reason is mandatory.
    assert client.put(url, json=payload, headers=auth_headers).status_code == 422
    assert client.put(url, json={"reason": "   ", **payload}, headers=auth_headers).status_code == 422
    assert client.request("DELETE", url, json={}, headers=auth_headers).status_code == 422
    assert delete_with_reason(client, url, auth_headers, reason="  ").status_code == 422
    # Unknown fields rejected.
    assert client.put(url, json={"reason": "fix typo", "no_such_field": 1}, headers=auth_headers).status_code == 422
    # Unknown id.
    missing = f"{AO}/{entity}/987654"
    assert client.put(missing, json={"reason": "fix typo", **payload}, headers=auth_headers).status_code == 404
    assert delete_with_reason(client, missing, auth_headers).status_code == 404

    # Edit as hospital_admin.
    r = client.put(url, json={"reason": "fix typo", **payload}, headers=ha)
    assert r.status_code == 200, r.text
    row = _row(S, model, rid)
    got = getattr(row, col)
    assert (float(got) if isinstance(expected, (int, float)) and not isinstance(expected, bool) else got) == expected
    _assert_audit(S, "admin_edit", model_name, rid, "fix typo")

    # Hard delete as super_admin.
    r = delete_with_reason(client, url, auth_headers, reason="Duplicate entry")
    assert r.status_code == 200, r.text
    assert _row(S, model, rid) is None
    _assert_audit(S, "admin_delete", model_name, rid, "Duplicate entry")


def test_room_type_addressable_by_key(client, auth_headers, ctx, TestSessionLocal):
    from app.models.inpatient import RoomType
    rid = f_room_type(TestSessionLocal, ctx)
    key = _row(TestSessionLocal, RoomType, rid).key
    r = client.put(f"{AO}/room-types/{key}", json={"reason": "rename", "label": "By Key"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert _row(TestSessionLocal, RoomType, rid).label == "By Key"


def test_document_delete_removes_file(client, auth_headers, ctx, TestSessionLocal):
    rid = f_document(TestSessionLocal, ctx)
    full = ctx["files"][-1]
    assert os.path.exists(full)
    r = delete_with_reason(client, f"{AO}/documents/{rid}", auth_headers)
    assert r.status_code == 200, r.text
    assert not os.path.exists(full)


def test_invalid_choice_and_empty_required(client, auth_headers, ctx, TestSessionLocal):
    rid = f_nursing_note(TestSessionLocal, ctx)
    url = f"{AO}/nursing-notes/{rid}"
    assert client.put(url, json={"reason": "fix", "shift": "evening"}, headers=auth_headers).status_code == 400
    assert client.put(url, json={"reason": "fix", "content": None}, headers=auth_headers).status_code == 400
    assert client.put(url, json={"reason": "fix", "nurse_id": 999999}, headers=auth_headers).status_code == 400
    assert client.put(url, json={"reason": "fix"}, headers=auth_headers).status_code == 400


# ---------------------------------------------------------------------------
# Mortality (delete = clear) and discharge (delete = undo)
# ---------------------------------------------------------------------------

def test_mortality_edit_and_clear(client, auth_headers, ha, na, ctx, TestSessionLocal):
    from app.models.inpatient import DischargeRecord
    S = TestSessionLocal
    dr = _discharge_row(S, ctx, "death")
    url = f"{AO}/mortality/{dr}"
    assert client.put(url, json={"reason": "fix", "cause_of_death": "x"}, headers=na).status_code == 403
    assert client.put(url, json={"cause_of_death": "x"}, headers=auth_headers).status_code == 422
    assert client.put(f"{AO}/mortality/987654", json={"reason": "fix", "cause_of_death": "x"},
                      headers=auth_headers).status_code == 404
    r = client.put(url, json={"reason": "certificate", "cause_of_death": "Cardiac arrest",
                              "autopsy_done": True, "death_certificate_number": "DC-1"}, headers=ha)
    assert r.status_code == 200, r.text
    assert _row(S, DischargeRecord, dr).cause_of_death == "Cardiac arrest"
    # discharge edit body must not accept mortality fields
    assert client.put(f"{AO}/discharges/{dr}", json={"reason": "x y z", "cause_of_death": "a"},
                      headers=auth_headers).status_code == 422
    r = delete_with_reason(client, url, auth_headers, reason="wrong patient")
    assert r.status_code == 200, r.text
    row = _row(S, DischargeRecord, dr)
    assert row is not None  # the discharge itself stays
    assert row.cause_of_death is None and row.death_certificate_number is None and row.autopsy_done is False
    _assert_audit(S, "admin_delete", "MortalityDetails", dr, "wrong patient")
    # clean up so the ctx admission keeps a single discharge state
    s = S()
    s.query(DischargeRecord).filter(DischargeRecord.id == dr).delete()
    s.commit()
    s.close()


def _discharge_via_api(client, headers, adm_id):
    r = client.post(f"{API}/admissions/{adm_id}/discharge", json={
        "discharge_type": "against_advice", "condition_on_discharge": "stable",
        "force_outstanding_balance": True, "force_unacknowledged_alerts": True,
        "force_missing_consents": True, "force_no_final_bill": True, "override_reason": "test",
    }, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_discharge_edit_and_undo_reoccupies_bed(client, auth_headers, ha, na, TestSessionLocal, seed_data):
    from app.models.inpatient import Admission, Bed, DischargeRecord
    S = TestSessionLocal
    room_id, beds = _room(client, auth_headers, beds=2)
    adm, _ = _admit(client, auth_headers, S, seed_data, room_id, beds[0])
    assert _room_state(S, room_id)[0] == 1
    dr = _discharge_via_api(client, auth_headers, adm)
    assert _row(S, Bed, beds[0]).status == "cleaning"
    assert _room_state(S, room_id)[0] == 1  # cleaning beds are not available

    url = f"{AO}/discharges/{dr}"
    assert client.put(url, json={"reason": "fix", "discharge_type": "normal"}, headers=na).status_code == 403
    assert client.put(url, json={"discharge_type": "normal"}, headers=auth_headers).status_code == 422
    r = client.put(url, json={"reason": "wrong type", "discharge_type": "normal",
                              "diagnosis_on_discharge": "Viral fever"}, headers=ha)
    assert r.status_code == 200, r.text
    assert _row(S, DischargeRecord, dr).discharge_type == "normal"

    assert delete_with_reason(client, f"{AO}/discharges/987654", auth_headers).status_code == 404
    r = delete_with_reason(client, url, auth_headers, reason="discharged by mistake")
    assert r.status_code == 200, r.text
    assert r.json()["admission_status"] == "admitted"
    assert _row(S, DischargeRecord, dr) is None
    assert _row(S, Admission, adm).status == "admitted"
    bed = _row(S, Bed, beds[0])
    assert bed.status == "occupied" and bed.current_admission_id == adm
    avail, occupied = _room_state(S, room_id)
    assert avail == 1 and occupied is False
    _assert_audit(S, "admin_delete", "DischargeRecord", dr, "discharged by mistake")


def test_discharge_undo_conflicts_when_bed_taken(client, auth_headers, TestSessionLocal, seed_data):
    from app.models.inpatient import Admission, Bed, DischargeRecord
    S = TestSessionLocal
    room_id, beds = _room(client, auth_headers, beds=1)
    adm, _ = _admit(client, auth_headers, S, seed_data, room_id, beds[0])
    dr = _discharge_via_api(client, auth_headers, adm)
    # housekeeping frees the bed and a new patient takes it
    s = S()
    from app.models.inpatient import RoomManagement
    s.query(Bed).filter(Bed.id == beds[0]).update({Bed.status: "available"})
    s.query(RoomManagement).filter(RoomManagement.id == room_id).update({RoomManagement.available_beds: 1})
    s.commit()
    s.close()
    other, _ = _admit(client, auth_headers, S, seed_data, room_id, beds[0])
    r = delete_with_reason(client, f"{AO}/discharges/{dr}", auth_headers, reason="undo")
    assert r.status_code == 409, r.text
    assert "no longer free" in r.json()["detail"]
    assert _row(S, DischargeRecord, dr) is not None
    assert _row(S, Admission, adm).status == "discharged"
    assert _row(S, Bed, beds[0]).current_admission_id == other


def test_discharge_undo_legacy_room_counts(client, auth_headers, TestSessionLocal, seed_data):
    S = TestSessionLocal
    room_id, _ = _room(client, auth_headers, beds=0, count=2)
    adm, _ = _admit(client, auth_headers, S, seed_data, room_id)
    assert _room_state(S, room_id)[0] == 1
    dr = _discharge_via_api(client, auth_headers, adm)
    assert _room_state(S, room_id)[0] == 2
    r = delete_with_reason(client, f"{AO}/discharges/{dr}", auth_headers, reason="undo")
    assert r.status_code == 200, r.text
    assert _room_state(S, room_id)[0] == 1


# ---------------------------------------------------------------------------
# Admission edit / delete
# ---------------------------------------------------------------------------

def test_admission_edit_moves_bed_and_recounts(client, auth_headers, ha, na, TestSessionLocal, seed_data):
    from app.models.inpatient import Admission, Bed
    S = TestSessionLocal
    room_a, beds_a = _room(client, auth_headers, beds=2)
    room_b, _ = _room(client, auth_headers, beds=0, count=2)
    adm, _ = _admit(client, auth_headers, S, seed_data, room_a, beds_a[0])
    url = f"{AO}/admissions/{adm}"
    assert client.put(url, json={"reason": "fix", "admission_type": "emergency"}, headers=na).status_code == 403
    assert client.put(url, json={"admission_type": "emergency"}, headers=auth_headers).status_code == 422
    assert client.put(f"{AO}/admissions/987654", json={"reason": "fix", "admission_type": "emergency"},
                      headers=auth_headers).status_code == 404

    # bed-only correction inside the room
    new_date = (datetime.now() - timedelta(days=2)).replace(microsecond=0)
    r = client.put(url, json={"reason": "wrong bed", "bed_id": beds_a[1], "admission_type": "emergency",
                              "admission_date": new_date.isoformat()}, headers=ha)
    assert r.status_code == 200, r.text
    row = _row(S, Admission, adm)
    assert row.bed_id == beds_a[1] and row.admission_type == "emergency"
    assert row.admission_date.replace(tzinfo=None) == new_date
    assert _row(S, Bed, beds_a[0]).status == "available"
    assert _row(S, Bed, beds_a[1]).current_admission_id == adm
    assert _room_state(S, room_a)[0] == 1
    _assert_audit(S, "admin_edit", "Admission", adm, "wrong bed")

    # move to a legacy room: structured bed freed, legacy counter decremented
    r = client.put(url, json={"reason": "wrong room", "room_id": room_b}, headers=auth_headers)
    assert r.status_code == 200, r.text
    row = _row(S, Admission, adm)
    assert row.room_id == room_b and row.bed_id is None
    assert _room_state(S, room_a)[0] == 2
    assert _room_state(S, room_b)[0] == 1

    # status change away from admitted frees the legacy slot
    r = client.put(url, json={"reason": "never arrived", "status": "cancelled"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert _room_state(S, room_b)[0] == 2

    assert client.put(url, json={"reason": "bad", "status": "bogus"}, headers=auth_headers).status_code == 400


def test_admission_edit_bed_taken_conflict(client, auth_headers, TestSessionLocal, seed_data):
    S = TestSessionLocal
    room, beds = _room(client, auth_headers, beds=2)
    a1, _ = _admit(client, auth_headers, S, seed_data, room, beds[0])
    _admit(client, auth_headers, S, seed_data, room, beds[1])
    r = client.put(f"{AO}/admissions/{a1}", json={"reason": "swap", "bed_id": beds[1]}, headers=auth_headers)
    assert r.status_code == 409, r.text


def test_admission_hard_delete_cascades_and_releases_bed(client, auth_headers, ha, na, TestSessionLocal, seed_data):
    from app.models.billing import Bill, BillItem, Payment
    from app.models.canteen import CanteenOrder
    from app.models.inpatient import (
        Admission, AdmissionDeposit, Bed, DischargeRecord, NursingNote, PatientVisit, VitalSigns,
        AdmissionDocument, BedReservation,
    )
    S = TestSessionLocal
    room, beds = _room(client, auth_headers, beds=2)
    adm, pid = _admit(client, auth_headers, S, seed_data, room, beds[0])
    assert _room_state(S, room)[0] == 1
    c = {"admission_id": adm, "patient_id": pid, "hid": seed_data["hospital_id"],
         "uid": seed_data["admin_user_id"], "doc": seed_data["doctor_user_id"], "room_id": room}
    visit = f_visit(S, c)
    f_vitals(S, c)
    f_nursing_note(S, c)
    f_consent(S, c)
    f_mar(S, c)
    f_io(S, c)
    f_loa(S, c)
    f_transfer(S, c)
    f_gate_pass(S, c)
    f_food(S, c)
    f_ot(S, c)
    doc = f_document(S, c)
    doc_file = c["files"][-1]
    _insert(S, AdmissionDeposit, admission_id=adm, deposit_number=f"DEP-{uuid.uuid4().hex[:8]}", amount=500,
            payment_method="cash", received_by_id=c["uid"], hospital_id=c["hid"])
    bill = _insert(S, Bill, bill_number=f"BILL-AO-{uuid.uuid4().hex[:8]}", patient_id=pid, bill_type="admission",
                   reference_id=adm, subtotal=200, total_amount=200, created_by_id=c["uid"], hospital_id=c["hid"])
    _insert(S, BillItem, bill_id=bill, item_type="doctor_visit", item_name="v", unit_price=200, total_price=200)
    _insert(S, Payment, payment_number=f"PAY-AO-{uuid.uuid4().hex[:8]}", bill_id=bill, amount_paid=50,
            received_by_id=c["uid"])
    _insert(S, CanteenOrder, hospital_id=c["hid"], admission_id=adm, patient_id=pid)
    readmit = _insert(S, Admission, admission_number=f"ADM-AO-{uuid.uuid4().hex[:8]}", patient_id=pid,
                      admitting_doctor_id=c["doc"], room_id=room, admission_type="elective",
                      status="discharged", is_catch_up=True, is_readmission=True, previous_admission_id=adm)
    res = _insert(S, BedReservation, room_id=room, reserved_for_date=datetime.now(), reserved_by_id=c["uid"],
                  hospital_id=c["hid"], related_admission_id=adm)

    url = f"{AO}/admissions/{adm}"
    assert delete_with_reason(client, url, na).status_code == 403
    assert client.request("DELETE", url, json={}, headers=auth_headers).status_code == 422
    r = delete_with_reason(client, url, ha, reason="Created for wrong patient")
    assert r.status_code == 200, r.text
    deleted = r.json()["deleted"]
    assert deleted["visits"] == 1 and deleted["bills"] == 1 and deleted["deposits"] == 1

    assert _row(S, Admission, adm) is None
    assert _count(S, PatientVisit, PatientVisit.admission_id == adm) == 0
    assert _count(S, VitalSigns, VitalSigns.admission_id == adm) == 0
    assert _count(S, NursingNote, NursingNote.admission_id == adm) == 0
    assert _count(S, AdmissionDeposit, AdmissionDeposit.admission_id == adm) == 0
    assert _count(S, AdmissionDocument, AdmissionDocument.id == doc) == 0
    assert _count(S, DischargeRecord, DischargeRecord.admission_id == adm) == 0
    assert _count(S, CanteenOrder, CanteenOrder.admission_id == adm) == 0
    assert _row(S, Bill, bill) is None
    assert _count(S, BillItem, BillItem.bill_id == bill) == 0
    assert _count(S, Payment, Payment.bill_id == bill) == 0
    assert not os.path.exists(doc_file)
    # other-module records detached, not deleted
    assert _row(S, Admission, readmit).previous_admission_id is None
    assert _row(S, BedReservation, res).related_admission_id is None
    # bed + room released
    bed = _row(S, Bed, beds[0])
    assert bed.status == "available" and bed.current_admission_id is None
    assert _room_state(S, room) == (2, False)
    assert visit  # created
    _assert_audit(S, "admin_delete", "Admission", adm, "Created for wrong patient")


def test_admission_delete_legacy_room_counter(client, auth_headers, TestSessionLocal, seed_data):
    S = TestSessionLocal
    room, _ = _room(client, auth_headers, beds=0, count=1)
    adm, _ = _admit(client, auth_headers, S, seed_data, room)
    assert _room_state(S, room) == (0, True)
    r = delete_with_reason(client, f"{AO}/admissions/{adm}", auth_headers)
    assert r.status_code == 200, r.text
    assert _room_state(S, room) == (1, False)


# ---------------------------------------------------------------------------
# Beds with history / occupied
# ---------------------------------------------------------------------------

def test_bed_delete_with_history_and_occupant(client, auth_headers, TestSessionLocal, seed_data):
    from app.models.inpatient import Admission, Bed, BedTurnoverLog
    S = TestSessionLocal
    room, beds = _room(client, auth_headers, beds=2)
    adm, _ = _admit(client, auth_headers, S, seed_data, room, beds[0])
    _insert(S, BedTurnoverLog, bed_id=beds[0], status_from="available", status_to="occupied")
    r = delete_with_reason(client, f"{AO}/beds/{beds[0]}", auth_headers, reason="bed removed")
    assert r.status_code == 200, r.text
    assert _row(S, Bed, beds[0]) is None
    assert _count(S, BedTurnoverLog, BedTurnoverLog.bed_id == beds[0]) == 0
    assert _row(S, Admission, adm).bed_id is None
    from app.models.inpatient import RoomManagement
    room_row = _row(S, RoomManagement, room)
    assert room_row.bed_count == 1 and room_row.available_beds == 1


# ---------------------------------------------------------------------------
# Billed records → bill recalculation
# ---------------------------------------------------------------------------

def _billed_admission(client, headers, S, seed):
    from app.models.inpatient import OTSchedule, PatientVisit, FoodOrder
    room, _ = _room(client, headers, beds=0, count=2)
    adm, pid = _admit(client, headers, S, seed, room)
    c = {"admission_id": adm, "patient_id": pid, "hid": seed["hospital_id"], "uid": seed["admin_user_id"],
         "doc": seed["doctor_user_id"], "room_id": room}
    visit = _insert(S, PatientVisit, admission_id=adm, patient_id=pid, visitor_id=c["doc"],
                    visit_type="doctor_visit", charge_amount=300, created_by_id=c["uid"], hospital_id=c["hid"],
                    visit_datetime=datetime.now())
    ot = _insert(S, OTSchedule, admission_id=adm, patient_id=pid, surgeon_id=c["doc"], ot_room_number="OT1",
                 procedure_name="Hernia repair", scheduled_date=datetime.now(), status="completed",
                 surgeon_fee=1000, created_by_id=c["uid"], hospital_id=c["hid"])
    food = _insert(S, FoodOrder, admission_id=adm, hospital_id=c["hid"], meal_date=date.today(),
                   meal_type="breakfast", price=60, status="delivered")
    r = client.post(f"{API}/admissions/{adm}/bill/finalize", json={"tax_percentage": 10}, headers=headers)
    assert r.status_code == 200, r.text
    bill_id = r.json()["bill_id"]
    assert _row(S, PatientVisit, visit).bill_id == bill_id
    assert _row(S, OTSchedule, ot).bill_id == bill_id
    return {"adm": adm, "visit": visit, "ot": ot, "food": food, "bill": bill_id}


def _bill_total(S, bill_id):
    from app.models.billing import Bill
    return round(float(_row(S, Bill, bill_id).total_amount), 2)


def test_billed_visit_edit_and_delete_recalculate_bill(client, auth_headers, ha, TestSessionLocal, seed_data):
    from app.models.inpatient import PatientVisit
    S = TestSessionLocal
    b = _billed_admission(client, auth_headers, S, seed_data)
    t0 = _bill_total(S, b["bill"])

    r = client.put(f"{AO}/visits/{b['visit']}", json={"reason": "wrong fee", "charge_amount": 500}, headers=ha)
    assert r.status_code == 200, r.text
    t1 = _bill_total(S, b["bill"])
    assert t1 == round(t0 + 200 * 1.10, 2)
    assert r.json()["bill"]["total_after"] == t1

    r = delete_with_reason(client, f"{AO}/visits/{b['visit']}", auth_headers, reason="visit never happened")
    assert r.status_code == 200, r.text
    assert _row(S, PatientVisit, b["visit"]) is None
    t2 = _bill_total(S, b["bill"])
    assert t2 == round(t1 - 500 * 1.10, 2)
    _assert_audit(S, "admin_delete", "PatientVisit", b["visit"], "visit never happened")


def test_billed_ot_and_food_delete_recalculate_bill(client, auth_headers, TestSessionLocal, seed_data):
    from app.models.billing import BillItem
    S = TestSessionLocal
    b = _billed_admission(client, auth_headers, S, seed_data)
    t0 = _bill_total(S, b["bill"])
    r = delete_with_reason(client, f"{AO}/ot/{b['ot']}", auth_headers, reason="OT cancelled")
    assert r.status_code == 200, r.text
    t1 = _bill_total(S, b["bill"])
    assert t1 == round(t0 - 1000 * 1.10, 2)
    assert _count(S, BillItem, BillItem.bill_id == b["bill"], BillItem.item_type == "ot_procedure") == 0

    r = delete_with_reason(client, f"{AO}/food-orders/{b['food']}", auth_headers, reason="meal not served")
    assert r.status_code == 200, r.text
    assert _bill_total(S, b["bill"]) == round(t1 - 60 * 1.10, 2)


def test_billed_ot_edit_updates_bill_line(client, auth_headers, TestSessionLocal, seed_data):
    S = TestSessionLocal
    b = _billed_admission(client, auth_headers, S, seed_data)
    t0 = _bill_total(S, b["bill"])
    r = client.put(f"{AO}/ot/{b['ot']}", json={"reason": "fee correction", "anaesthetist_fee": 400},
                   headers=auth_headers)
    assert r.status_code == 200, r.text
    assert _bill_total(S, b["bill"]) == round(t0 + 400 * 1.10, 2)
