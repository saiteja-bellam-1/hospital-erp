"""Optional nurse administration note on an inpatient medicine line."""
import uuid

from app.models.inpatient import Admission, RoomManagement
from app.models.patient import Patient
from app.models.pharmacy import Medicine


def _admit(db, seed_data):
    patient = Patient(
        patient_id=str(uuid.uuid4()),
        first_name="Nurse",
        last_name="Note",
        gender="female",
        primary_phone="6000000099",
        hospital_id=seed_data["hospital_id"],
    )
    room = RoomManagement(
        room_number=f"NN-{uuid.uuid4().hex[:6]}",
        room_type="general",
        floor="1",
        department="Ward",
        bed_count=1,
        available_beds=1,
        room_charge_per_day=100.0,
        hospital_id=seed_data["hospital_id"],
        is_active=True,
    )
    db.add(patient)
    db.add(room)
    db.flush()
    admission = Admission(
        admission_number=f"ADM-NN-{uuid.uuid4().hex[:8]}",
        patient_id=patient.id,
        admitting_doctor_id=seed_data["doctor_user_id"],
        room_id=room.id,
        bed_number="1",
        admission_type="elective",
        status="admitted",
        acceptance_status="accepted",
    )
    db.add(admission)
    db.commit()
    db.refresh(patient)
    db.refresh(admission)
    return patient, admission


def test_nurse_note_is_optional_and_shown_on_mar(client, auth_headers, seed_data, db_session):
    patient, admission = _admit(db_session, seed_data)
    med = Medicine(
        medicine_code=f"NN{uuid.uuid4().hex[:6].upper()}",
        name="Ceftriaxone",
        unit_price=50.0,
        rate_a=50.0,
        hospital_id=seed_data["hospital_id"],
        is_active=True,
    )
    db_session.add(med)
    db_session.commit()
    db_session.refresh(med)

    created = client.post(
        "/api/prescriptions/",
        headers=auth_headers,
        json={
            "patient_id": patient.id,
            "admission_id": admission.id,
            "items": [
                {
                    "medicine_id": med.id,
                    "quantity_prescribed": 2,
                    "dosage": "1 g",
                    "duration": "2 days",
                    "frequency_schedule": "q8h",
                    "nurse_note": "  Dilute in 100 ml NS and infuse over 30 minutes.  ",
                },
                {
                    "medicine_name": "Paracetamol tablet",
                    "quantity_prescribed": 6,
                    "dosage": "1 tab",
                    "duration": "2 days",
                    "frequency_schedule": "1-0-1",
                    "nurse_note": "   ",
                },
            ],
        },
    )
    assert created.status_code == 200, created.text
    saved = {item["medicine_name"]: item for item in created.json()["items"]}
    assert saved["Ceftriaxone"]["nurse_note"] == "Dilute in 100 ml NS and infuse over 30 minutes."
    assert saved["Paracetamol tablet"]["nurse_note"] is None

    listed = client.get(
        f"/api/inpatient/admissions/{admission.id}/prescriptions",
        headers=auth_headers,
    )
    assert listed.status_code == 200, listed.text
    medicines = {
        med_row["name"]: med_row
        for rx in listed.json()
        for med_row in rx["medicines"]
    }
    assert medicines["Ceftriaxone"]["nurse_note"] == "Dilute in 100 ml NS and infuse over 30 minutes."
    assert medicines["Paracetamol tablet"]["nurse_note"] is None

    generated = client.post(
        f"/api/inpatient/admissions/{admission.id}/mar/generate",
        params={"horizon_hours": 24},
        headers=auth_headers,
    )
    assert generated.status_code == 200, generated.text
    assert generated.json()["created"] >= 1

    history = client.get(
        f"/api/inpatient/admissions/{admission.id}/mar/history",
        headers=auth_headers,
    )
    assert history.status_code == 200, history.text
    by_name = {}
    for dose in history.json():
        by_name.setdefault(dose["medicine_name"], dose["nurse_note"])
    assert by_name["Ceftriaxone"] == "Dilute in 100 ml NS and infuse over 30 minutes."
    assert by_name["Paracetamol tablet"] is None
