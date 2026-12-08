"""Insurance receivables: approval closes the patient bill, insurer payment is separate."""
import uuid
from datetime import date, datetime

from app.services.collection_by_method import collection_by_method

BASE = "/api/hospital/billing/insurance-receivables"
CLAIMS = "/api/hospital/billing/reports/insurance-claims"


def _uid(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _admission(db, seed, when, **kw):
    from app.models.inpatient import Admission, RoomManagement
    from app.models.patient import Patient
    patient = Patient(
        patient_id=str(uuid.uuid4()), first_name="Ins", last_name=_uid("Pt"),
        date_of_birth=date(1982, 4, 1), gender="male", primary_phone="9000001111",
        hospital_id=seed["hospital_id"],
    )
    db.add(patient)
    db.flush()
    room = RoomManagement(
        room_number=_uid("R")[:20], room_type="general", room_charge_per_day=1000,
        hospital_id=seed["hospital_id"], bed_count=1, available_beds=1,
    )
    db.add(room)
    db.flush()
    adm = Admission(
        admission_number=_uid("ADM"),
        patient_id=patient.id,
        admitting_doctor_id=seed["doctor_user_id"],
        room_id=room.id,
        admission_date=when,
        admission_type="elective",
        status="discharged",
        **kw,
    )
    db.add(adm)
    db.flush()
    return adm


def _final_bill(db, seed, admission, when, total, payer_share, ref="TPA-100"):
    from app.models.billing import Bill
    bill = Bill(
        bill_number=_uid("BILL"),
        patient_id=admission.patient_id,
        bill_type="admission",
        bill_subtype="final",
        reference_id=admission.id,
        subtotal=total,
        tax_amount=0,
        discount_amount=0,
        total_amount=total,
        status="paid",
        bill_date=when,
        created_by_id=seed["admin_user_id"],
        hospital_id=seed["hospital_id"],
        payer_share_amount=payer_share,
        payer_approval_status="approved" if payer_share else None,
        payer_approval_ref=ref if payer_share else None,
    )
    db.add(bill)
    db.flush()
    return bill


def test_approval_stays_outstanding_until_marked_received(client, auth_headers, db_session, seed_data):
    from app.models.billing import Payment
    insurer = _uid("Star")
    adm = _admission(
        db_session, seed_data, datetime(2015, 4, 2, 9),
        insurance_provider=insurer, payer_type="tpa",
        scheme_approval_status="approved", scheme_approval_amount=8000,
        scheme_approval_ref="APR-77",
        claim_status="submitted", claim_amount=8000,
        claim_submitted_at=datetime(2015, 4, 3, 9),
    )
    bill = _final_bill(db_session, seed_data, adm, datetime(2015, 4, 4, 12), 20000, 8000, "APR-77")
    cash = _admission(db_session, seed_data, datetime(2015, 4, 2, 10), payer_type="cash")
    _final_bill(db_session, seed_data, cash, datetime(2015, 4, 4, 13), 3000, 0, None)
    db_session.commit()

    listed = client.get(BASE, headers=auth_headers)
    assert listed.status_code == 200, listed.text
    rows = {r["bill_id"]: r for r in listed.json()["rows"]}
    assert bill.id in rows
    assert cash.id not in {r["admission_id"] for r in listed.json()["rows"]}
    row = rows[bill.id]
    assert row["status"] == "pending"
    assert row["payer_name"] == insurer
    assert row["approval_reference"] == "APR-77"
    assert row["approvals"][0]["reference"] == "APR-77"
    assert row["approved_amount"] == 8000
    assert row["outstanding"] == 8000
    assert row["received_amount"] == 0

    again = client.get(BASE, headers=auth_headers)
    assert sum(1 for r in again.json()["rows"] if r["bill_id"] == bill.id) == 1

    payments_before = db_session.query(Payment).count()
    partial = client.post(
        f"{BASE}/{row['id']}/receipts",
        json={"amount": 3000, "payment_method": "neft", "payment_date": "2015-04-20", "reference": "UTR1"},
        headers=auth_headers,
    )
    assert partial.status_code == 201, partial.text
    body = partial.json()
    assert body["status"] == "partial"
    assert body["received_amount"] == 3000
    assert body["outstanding"] == 5000
    assert db_session.query(Payment).count() == payments_before

    over = client.post(
        f"{BASE}/{row['id']}/receipts",
        json={"amount": 9000, "payment_method": "neft", "payment_date": "2015-04-21"},
        headers=auth_headers,
    )
    assert over.status_code == 400

    done = client.post(
        f"{BASE}/{row['id']}/receipts",
        json={"amount": 5000, "payment_method": "cheque", "payment_date": "2015-04-21", "reference": "CHQ9"},
        headers=auth_headers,
    )
    assert done.status_code == 201, done.text
    assert done.json()["status"] == "received"
    assert done.json()["outstanding"] == 0

    collected = collection_by_method(
        db_session, seed_data["hospital_id"], date(2015, 4, 20), date(2015, 4, 21),
    )
    assert collected["by_method"].get("insurance") == 8000

    claims = client.get(CLAIMS, params={"date_from": "2015-04-01", "date_to": "2015-04-30"}, headers=auth_headers)
    assert claims.status_code == 200, claims.text
    claim = next(r for r in claims.json()["rows"] if r["admission_id"] == adm.id)
    assert claim["settled"] == 8000
    assert claim["outstanding"] == 0
    assert claim["settlement_status"] == "settled"

    receipt_id = done.json()["receipts"][0]["id"]
    voided = client.post(
        f"{BASE}/{row['id']}/receipts/{receipt_id}/void",
        json={"reason": "entered on the wrong bill"},
        headers=auth_headers,
    )
    assert voided.status_code == 200, voided.text
    assert voided.json()["status"] == "partial"
    assert voided.json()["outstanding"] == done.json()["receipts"][0]["amount"]

    blocked = client.post(
        f"/api/inpatient/admissions/{adm.id}/bills/{bill.id}/cancel",
        json={"reason": "redo the bill"},
        headers=auth_headers,
    )
    assert blocked.status_code == 409
    assert "Insurance" in blocked.json()["detail"] or "insurance" in blocked.json()["detail"]

    for receipt in voided.json()["receipts"]:
        if not receipt["voided_at"]:
            client.post(
                f"{BASE}/{row['id']}/receipts/{receipt['id']}/void",
                json={"reason": "bill cancelled"},
                headers=auth_headers,
            )
    cancelled = client.post(
        f"/api/inpatient/admissions/{adm.id}/bills/{bill.id}/cancel",
        json={"reason": "redo the bill"},
        headers=auth_headers,
    )
    assert cancelled.status_code == 200, cancelled.text
    after = client.get(BASE, params={"status": "all"}, headers=auth_headers)
    assert all(r["bill_id"] != bill.id for r in after.json()["rows"])


def test_each_approval_reference_is_listed(client, auth_headers, db_session, seed_data):
    from app.models.inpatient import AdmissionSchemeApproval
    adm = _admission(db_session, seed_data, datetime(2015, 5, 2, 9), payer_type="tpa")
    bill = _final_bill(db_session, seed_data, adm, datetime(2015, 5, 3, 12), 15000, 9000, None)
    for ref, amount in (("CLM-100", 4000), ("CLM-240", 5000)):
        db_session.add(AdmissionSchemeApproval(
            admission_id=adm.id, amount=amount, approval_reference=ref, status="approved",
            created_by_id=seed_data["admin_user_id"], hospital_id=seed_data["hospital_id"],
        ))
    db_session.commit()

    listed = client.get(BASE, params={"q": bill.bill_number}, headers=auth_headers)
    assert listed.status_code == 200, listed.text
    row = next(r for r in listed.json()["rows"] if r["bill_id"] == bill.id)
    assert [a["reference"] for a in row["approvals"]] == ["CLM-100", "CLM-240"]
    assert row["approval_reference"] == "CLM-100, CLM-240"
