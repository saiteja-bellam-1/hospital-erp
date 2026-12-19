"""Code Blue list is per hospital; body-release GET no longer creates a record
and every body-release route is scoped to the caller's hospital."""
import uuid
from datetime import date, datetime

import pytest

from app.models.hospital import Hospital
from app.models.inpatient import (
    Admission, BodyReleaseRecord, CodeBlueEvent, DischargeRecord, RoomManagement,
)
from app.models.patient import Patient
from app.models.user import User, UserRole
from app.utils.auth import create_access_token, get_password_hash

API = "/api/inpatient"


def _add(S, obj):
    s = S()
    try:
        s.add(obj)
        s.commit()
        s.refresh(obj)
        return obj.id
    finally:
        s.close()


@pytest.fixture(scope="module")
def other_hospital_headers(TestSessionLocal):
    """hospital_admin of a second hospital sharing the database."""
    S = TestSessionLocal
    hid = _add(S, Hospital(hospital_id=str(uuid.uuid4()), name="Other Hospital", address="x",
                           phone="1", email="other@h.com"))
    s = S()
    try:
        role = s.query(UserRole).filter_by(name="hospital_admin").first()
        if role is None:
            role = UserRole(name="hospital_admin", is_system_role=True)
            s.add(role)
            s.flush()
        s.add(User(username="scoping_other_admin", password_hash=get_password_hash("x12345"),
                   email="scoping_other@h.com", first_name="Other", last_name="Admin",
                   role_id=role.id, hospital_id=hid, is_active=True))
        s.commit()
    finally:
        s.close()
    return {"Authorization": f"Bearer {create_access_token(data={'sub': 'scoping_other_admin'})}"}, hid


@pytest.fixture(scope="module")
def death_admission(TestSessionLocal, seed_data):
    S = TestSessionLocal
    pid = _add(S, Patient(patient_id=str(uuid.uuid4()), first_name="Late", last_name="Patient",
                          gender="male", date_of_birth=date(1950, 1, 1), primary_phone="9000000001",
                          hospital_id=seed_data["hospital_id"]))
    rid = _add(S, RoomManagement(room_number=f"SC-{uuid.uuid4().hex[:6]}", room_type="general", floor="1",
                                 department="Ward", bed_count=1, available_beds=1, room_charge_per_day=100.0,
                                 hospital_id=seed_data["hospital_id"], is_active=True))
    adm = _add(S, Admission(admission_number=f"ADM-SC-{uuid.uuid4().hex[:8]}", patient_id=pid,
                            admitting_doctor_id=seed_data["doctor_user_id"], room_id=rid,
                            admission_type="emergency", status="discharged"))
    _add(S, DischargeRecord(admission_id=adm, discharge_type="death",
                            discharge_approved_by_id=seed_data["admin_user_id"]))
    return adm


def _body_release_rows(S, adm):
    s = S()
    try:
        return s.query(BodyReleaseRecord).filter(BodyReleaseRecord.admission_id == adm).count()
    finally:
        s.close()


def test_code_blue_list_and_stats_are_per_hospital(client, auth_headers, seed_data, TestSessionLocal,
                                                   other_hospital_headers):
    other_headers, other_hid = other_hospital_headers
    S = TestSessionLocal
    mine = _add(S, CodeBlueEvent(event_datetime=datetime.now(), location="ICU bed 1",
                                 activated_by_id=seed_data["admin_user_id"], outcome="rosc",
                                 hospital_id=seed_data["hospital_id"], created_by_id=seed_data["admin_user_id"]))
    theirs = _add(S, CodeBlueEvent(event_datetime=datetime.now(), location="Other ER",
                                   activated_by_id=seed_data["admin_user_id"], outcome="false_alarm",
                                   hospital_id=other_hid, created_by_id=seed_data["admin_user_id"]))

    ids = {e["id"] for e in client.get(f"{API}/code-blue", headers=auth_headers).json()}
    assert mine in ids and theirs not in ids
    other_ids = {e["id"] for e in client.get(f"{API}/code-blue", headers=other_headers).json()}
    assert theirs in other_ids and mine not in other_ids

    r = client.get(f"{API}/reports/code-blue", headers=other_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total_events"] == 1


def test_body_release_get_does_not_create_a_record(client, auth_headers, TestSessionLocal, death_admission):
    S = TestSessionLocal
    r = client.get(f"{API}/admissions/{death_admission}/body-release", headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["id"] is None
    assert r.json()["admission_id"] == death_admission
    assert _body_release_rows(S, death_admission) == 0

    # Printing before anything is saved uses the same unsaved defaults.
    pdf = client.get(f"{API}/admissions/{death_admission}/body-release/pdf", headers=auth_headers)
    assert pdf.status_code == 200, pdf.text
    assert pdf.content[:4] == b"%PDF"
    assert _body_release_rows(S, death_admission) == 0

    # Saving details creates exactly one record; later GETs return it.
    put = client.put(f"{API}/admissions/{death_admission}/body-release",
                     json={"mortuary_slot": "M3"}, headers=auth_headers)
    assert put.status_code == 200, put.text
    assert _body_release_rows(S, death_admission) == 1
    again = client.get(f"{API}/admissions/{death_admission}/body-release", headers=auth_headers)
    assert again.json()["id"] is not None and again.json()["mortuary_slot"] == "M3"


def test_body_release_routes_are_hospital_scoped(client, other_hospital_headers, death_admission):
    other_headers, _ = other_hospital_headers
    for method, path, kw in (
        ("GET", "", {}),
        ("GET", "/pdf", {}),
        ("PUT", "", {"json": {"mortuary_slot": "X"}}),
        ("POST", "/release", {"json": {
            "released_to_name": "Kin", "released_to_relationship": "Son",
            "released_to_id_proof_type": "aadhar", "released_to_id_proof_number": "1234",
            "witness_name": "Witness",
        }}),
    ):
        r = client.request(method, f"{API}/admissions/{death_admission}/body-release{path}",
                           headers=other_headers, **kw)
        assert r.status_code == 404, (method, path, r.status_code, r.text)
