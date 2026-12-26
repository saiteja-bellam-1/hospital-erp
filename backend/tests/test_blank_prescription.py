"""Tests for blank prescription issue + download."""
from __future__ import annotations

import io
from datetime import datetime, time

import uuid

import pytest

from app.models.lab import LabTest, LabTestCategory, PatientLabOrder
from app.models.outpatient import Appointment
from app.models.patient import Patient
from app.models.pharmacy import Prescription, PrescriptionItem
from app.models.prescriptions_simple import SimplePrescription


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    from PyPDF2 import PdfReader
    reader = PdfReader(io.BytesIO(pdf_bytes))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def _create_appointment(db_session, seed_data) -> Appointment:
    apt = Appointment(
        appointment_number=f"APT-TEST-{datetime.now().strftime('%H%M%S%f')}",
        patient_id=seed_data["patient_id"],
        doctor_id=seed_data["doctor_user_id"],
        appointment_date=datetime.now(),
        appointment_time=time(10, 0),
        duration_minutes=10,
        appointment_type="consultation",
        status="scheduled",
        consultation_fee=0,
    )
    db_session.add(apt)
    db_session.commit()
    db_session.refresh(apt)
    return apt


def test_issue_blank_prescription_creates_record(client, auth_headers, db_session, seed_data):
    patient = db_session.query(Patient).filter(Patient.id == seed_data["patient_id"]).first()
    appointment = _create_appointment(db_session, seed_data)
    assert patient is not None

    response = client.post(
        "/api/prescriptions-simple/blank",
        json={
            "patient_id": patient.patient_id,
            "doctor_id": seed_data["doctor_user_id"],
            "appointment_id": appointment.id,
        },
        headers=auth_headers,
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.content[:4] == b"%PDF"
    rx_id = response.headers["x-prescription-id"]
    assert rx_id == f"RX-{appointment.appointment_number}"

    row = db_session.query(SimplePrescription).filter(
        SimplePrescription.prescription_id == rx_id
    ).first()
    assert row is not None
    assert row.status == "blank"
    assert row.medicines == []
    assert row.appointment_id == appointment.id


def test_blank_prescription_layout(client, auth_headers, db_session, seed_data):
    """Blank Rx: section headers only (no ruled blank lines); Rx + appointment on slip."""
    patient = db_session.query(Patient).filter(Patient.id == seed_data["patient_id"]).first()
    patient.referred_by = "Dr. Referral Test"
    appointment = _create_appointment(db_session, seed_data)
    db_session.commit()

    response = client.post(
        "/api/prescriptions-simple/blank",
        json={
            "patient_id": patient.patient_id,
            "doctor_id": seed_data["doctor_user_id"],
            "appointment_id": appointment.id,
        },
        headers=auth_headers,
    )
    assert response.status_code == 200
    text = _extract_pdf_text(response.content)
    rx_id = response.headers["x-prescription-id"]

    assert "Rx No" in text
    assert rx_id in text
    assert appointment.appointment_number in text
    assert "Reg. No" not in text
    assert "Referred By" in text
    assert "Dr. Referral Test" in text
    assert "Vitals" in text
    assert "Height" in text
    assert "Weight" in text
    assert "Pulse" in text
    assert "SpO2" in text
    assert "Medicines" in text
    assert "Diagnosis" in text
    assert "Instructions" not in text
    assert "Appointment Reason" not in text
    # No long ruled placeholder lines
    assert "_" * 20 not in text

    vitals_pos = text.find("Vitals")
    medicines_pos = text.find("Medicines")
    diagnosis_pos = text.find("Diagnosis")
    assert vitals_pos < medicines_pos < diagnosis_pos


def test_doctor_save_reuses_blank_prescription_id(client, auth_headers, db_session, seed_data):
    """Doctor POST fills the same Rx record created by reception blank print."""
    patient = db_session.query(Patient).filter(Patient.id == seed_data["patient_id"]).first()
    appointment = _create_appointment(db_session, seed_data)

    blank = client.post(
        "/api/prescriptions-simple/blank",
        json={
            "patient_id": patient.patient_id,
            "doctor_id": seed_data["doctor_user_id"],
            "appointment_id": appointment.id,
        },
        headers=auth_headers,
    )
    assert blank.status_code == 200
    blank_rx_id = blank.headers["x-prescription-id"]

    filled = client.post(
        "/api/prescriptions-simple/",
        json={
            "patient_id": patient.patient_id,
            "appointment_id": appointment.id,
            "medicines": [
                {
                    "name": "Paracetamol 500mg",
                    "dosage": "1 tab twice daily",
                    "duration": "3 days",
                }
            ],
            "diagnosis": "Fever",
            "notes": "Rest and fluids",
        },
        headers=auth_headers,
    )
    assert filled.status_code == 200
    data = filled.json()
    assert data["prescription_id"] == blank_rx_id
    assert data["status"] == "active"
    assert len(data["medicines"]) == 1

    rows = db_session.query(SimplePrescription).filter(
        SimplePrescription.appointment_id == appointment.id
    ).all()
    assert len(rows) == 1
    assert rows[0].prescription_id == blank_rx_id
    assert rows[0].pharmacy_prescription_id is not None

    pharmacy_rx = db_session.query(Prescription).filter(
        Prescription.id == rows[0].pharmacy_prescription_id
    ).first()
    assert pharmacy_rx is not None
    assert pharmacy_rx.patient_id == patient.id
    assert pharmacy_rx.admission_id is None
    assert pharmacy_rx.status == "pending"
    pharmacy_items = db_session.query(PrescriptionItem).filter(
        PrescriptionItem.prescription_id == pharmacy_rx.id
    ).all()
    assert len(pharmacy_items) == 1
    assert pharmacy_items[0].quantity_prescribed == 1

    pending = client.get(
        "/api/pharmacy/prescriptions/pending",
        params={"patient_id": patient.patient_id},
        headers=auth_headers,
    )
    assert pending.status_code == 200
    matched = next(row for row in pending.json() if row["id"] == pharmacy_rx.id)
    assert matched["patient_id"] == patient.patient_id
    assert matched["admission_id"] is None
    assert matched["items"][0]["medicine_name"] == "Paracetamol 500mg"


def test_blank_prescription_ignores_lab_orders_and_status(
    client, auth_headers, db_session, seed_data
):
    """Blank Rx must not list existing lab orders or their statuses."""
    patient = db_session.query(Patient).filter(Patient.id == seed_data["patient_id"]).first()
    appointment = _create_appointment(db_session, seed_data)
    suffix = uuid.uuid4().hex[:8]

    category = LabTestCategory(
        name=f"Blank Rx labs {suffix}",
        hospital_id=seed_data["hospital_id"],
    )
    db_session.add(category)
    db_session.flush()

    linked_test = LabTest(
        name=f"BlankRxLinkedCBC {suffix}",
        test_code=f"BL{suffix[:6]}",
        category_id=category.id,
        cost=100.0,
        hospital_id=seed_data["hospital_id"],
        is_active=True,
    )
    other_test = LabTest(
        name=f"BlankRxWalkinLFT {suffix}",
        test_code=f"BW{suffix[:6]}",
        category_id=category.id,
        cost=80.0,
        hospital_id=seed_data["hospital_id"],
        is_active=True,
    )
    db_session.add_all([linked_test, other_test])
    db_session.flush()

    db_session.add_all([
        PatientLabOrder(
            order_number=f"LAB-BLANK-APT-{suffix}",
            patient_id=patient.id,
            test_id=linked_test.id,
            doctor_id=seed_data["doctor_user_id"],
            appointment_id=appointment.id,
            status="processing",
            payment_status="paid",
            amount=100.0,
            priority="normal",
        ),
        PatientLabOrder(
            order_number=f"LAB-BLANK-PT-{suffix}",
            patient_id=patient.id,
            test_id=other_test.id,
            doctor_id=seed_data["doctor_user_id"],
            status="completed",
            payment_status="paid",
            amount=80.0,
            priority="normal",
        ),
    ])
    db_session.commit()

    response = client.post(
        "/api/prescriptions-simple/blank",
        json={
            "patient_id": patient.patient_id,
            "doctor_id": seed_data["doctor_user_id"],
            "appointment_id": appointment.id,
        },
        headers=auth_headers,
    )
    assert response.status_code == 200
    text = _extract_pdf_text(response.content)

    assert linked_test.name not in text
    assert other_test.name not in text
    assert "Tests Ordered" not in text
    assert "Processing" not in text
    assert "Completed" not in text
    assert "Lab Tests" not in text


def test_issue_blank_prescription_requires_doctor(client, auth_headers, db_session, seed_data):
    patient = db_session.query(Patient).filter(Patient.id == seed_data["patient_id"]).first()
    response = client.post(
        "/api/prescriptions-simple/blank",
        json={"patient_id": patient.patient_id},
        headers=auth_headers,
    )
    assert response.status_code == 400


def test_doctor_put_fills_blank_prescription_and_download_shows_medicines(
    client, auth_headers, db_session, seed_data
):
    """PUT on a reception-issued blank Rx must produce a filled PDF, not blank layout."""
    patient = db_session.query(Patient).filter(Patient.id == seed_data["patient_id"]).first()
    appointment = _create_appointment(db_session, seed_data)

    blank = client.post(
        "/api/prescriptions-simple/blank",
        json={
            "patient_id": patient.patient_id,
            "doctor_id": seed_data["doctor_user_id"],
            "appointment_id": appointment.id,
        },
        headers=auth_headers,
    )
    assert blank.status_code == 200
    blank_rx_id = blank.headers["x-prescription-id"]

    filled = client.put(
        f"/api/prescriptions-simple/{blank_rx_id}",
        json={
            "medicines": [
                {
                    "name": "Paracetamol 500mg",
                    "dosage": "1 tab twice daily",
                    "duration": "3 days",
                }
            ],
            "diagnosis": "Fever",
            "notes": "Rest and fluids",
        },
        headers=auth_headers,
    )
    assert filled.status_code == 200
    data = filled.json()
    assert data["status"] == "active"
    assert len(data["medicines"]) == 1

    download = client.get(
        f"/api/prescriptions-simple/{blank_rx_id}/download",
        headers=auth_headers,
    )
    assert download.status_code == 200
    text = _extract_pdf_text(download.content)
    assert "Paracetamol 500mg" in text
    assert "Fever" in text


def test_download_blank_prescription_by_id(client, auth_headers, db_session, seed_data):
    """Blank forms must use the dedicated blank download API, not /{id}/download."""
    patient = db_session.query(Patient).filter(Patient.id == seed_data["patient_id"]).first()
    appointment = _create_appointment(db_session, seed_data)
    issue = client.post(
        "/api/prescriptions-simple/blank",
        json={
            "patient_id": patient.patient_id,
            "doctor_id": seed_data["doctor_user_id"],
            "appointment_id": appointment.id,
        },
        headers=auth_headers,
    )
    rx_id = issue.headers["x-prescription-id"]

    download = client.get(
        f"/api/prescriptions-simple/{rx_id}/download",
        headers=auth_headers,
    )
    assert download.status_code == 409

    blank_download = client.get(
        "/api/prescriptions-simple/blank/download",
        params={
            "patient_id": patient.patient_id,
            "doctor_id": seed_data["doctor_user_id"],
            "appointment_id": appointment.id,
        },
        headers=auth_headers,
    )
    assert blank_download.status_code == 200
    assert blank_download.headers["content-type"] == "application/pdf"
    assert blank_download.content[:4] == b"%PDF"


# ---------------------------------------------------------------------------
# Blank Rx formats
# ---------------------------------------------------------------------------

SETTINGS_URL = "/api/hospital/print-settings"


@pytest.fixture
def restore_blank_rx_formats(db_session):
    """Print settings live in the shared test DB; drop what a test saved."""
    from app.models.permissions import HospitalSettings
    from app.utils.pdf_settings import PRINT_BLANK_RX_FORMATS_KEY
    yield
    db_session.query(HospitalSettings).filter(
        HospitalSettings.setting_key == PRINT_BLANK_RX_FORMATS_KEY
    ).delete()
    db_session.commit()


def _blank_text(client, headers, appointment, **params):
    r = client.get("/api/prescriptions-simple/blank/download", headers=headers,
                   params={"appointment_id": appointment.id, **params})
    assert r.status_code == 200, r.text
    return _extract_pdf_text(r.content), r.headers["x-prescription-id"]


def test_default_formats_full_and_header_only(client, auth_headers, db_session, seed_data):
    formats = client.get(SETTINGS_URL, headers=auth_headers).json()["blank_rx_formats"]
    assert [f["id"] for f in formats] == ["full", "header_only"]
    apt = _create_appointment(db_session, seed_data)

    default, rx_id = _blank_text(client, auth_headers, apt)
    full, _ = _blank_text(client, auth_headers, apt, format_id="full")
    for text in (default, full):
        assert all(word in text for word in ("Vitals", "Medicines", "Diagnosis"))
        assert "Lab Tests" not in text  # off unless a hospital switches it on

    header, header_rx_id = _blank_text(client, auth_headers, apt, format_id="header_only")
    assert header_rx_id == rx_id  # both formats print the same prescription
    assert rx_id in header and apt.appointment_number in header
    assert not any(word in header for word in ("Vitals", "Lab Tests", "Medicines", "Diagnosis", "Height", "Generated on"))
    assert "Generated on" in full


def test_unknown_format_is_rejected_without_creating_a_record(client, auth_headers, db_session, seed_data):
    apt = _create_appointment(db_session, seed_data)
    r = client.post("/api/prescriptions-simple/blank", headers=auth_headers,
                    json={"appointment_id": apt.id, "format_id": "gone"})
    assert r.status_code == 400
    assert db_session.query(SimplePrescription).filter(
        SimplePrescription.appointment_id == apt.id).count() == 0


def test_custom_formats_are_saved_and_printed(
    client, auth_headers, db_session, seed_data, restore_blank_rx_formats,
):
    r = client.put(SETTINGS_URL, headers=auth_headers, json={"blank_rx_formats": [
        {"id": "labs", "name": " Labs  only ", "sections": {"lab_tests": True, "bogus": True}},
        {"id": "labs", "name": "Medicines", "sections": {"patient_details": True, "medicines": True}},
    ]})
    assert r.status_code == 200, r.text
    first, second = client.get(SETTINGS_URL, headers=auth_headers).json()["blank_rx_formats"]
    assert first["name"] == "Labs only" and "bogus" not in first["sections"]
    assert second["id"] != "labs"  # duplicate ids are replaced

    apt = _create_appointment(db_session, seed_data)
    labs, _ = _blank_text(client, auth_headers, apt)  # first format is the default
    assert "Lab Tests" in labs
    assert not any(word in labs for word in ("Vitals", "Medicines", "Diagnosis", "Prescribed By"))
    meds, _ = _blank_text(client, auth_headers, apt, format_id=second["id"])
    assert "Medicines" in meds and "Prescribed By" in meds
    assert not any(word in meds for word in ("Vitals", "Lab Tests", "Diagnosis"))

    assert client.put(SETTINGS_URL, headers=auth_headers, json={"blank_rx_formats": []}).status_code == 422


def test_blank_format_preview_uses_unsaved_sections(client, auth_headers):
    def preview(sections):
        r = client.post(f"{SETTINGS_URL}/preview", headers=auth_headers,
                        json={"report_type": "prescription", "blank_rx_sections": sections})
        assert r.status_code == 200, r.text
        return _extract_pdf_text(r.content)
    text = preview({"patient_details": True, "vitals": True})
    assert "Vitals" in text and "Medicines" not in text
    assert "Sample Medicine" in preview(None)  # normal prescription preview is unchanged
