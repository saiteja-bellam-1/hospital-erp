"""Super Admin / Hospital Admin edit + hard-delete overrides for the lab module.

Covers /api/admin-override/lab/*: permissions (403), mandatory reason (422),
unknown ids (404), real DB changes, audit rows, bill / balance recalculation
and the day-wise collection report before/after.
"""
import json
import uuid
from datetime import date, datetime, timedelta

import pytest

from admin_override_helpers import delete_with_reason, hospital_admin_headers, non_admin_headers
from app.models.audit import AuditLog
from app.models.billing import Bill, BillItem, Payment, ServicePayment
from app.models.inpatient import Admission, CriticalLabAlert, RoomManagement
from app.models.lab import LabPartner, LabReport, LabTest, LabTestCategory, PatientLabOrder
from app.models.patient import Patient

BASE = "/api/admin-override/lab"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _uid(prefix=""):
    return f"{prefix}{uuid.uuid4().hex[:8]}"


@pytest.fixture()
def ha_headers(TestSessionLocal, seed_data):
    return hospital_admin_headers(TestSessionLocal, seed_data)


@pytest.fixture()
def na_headers(TestSessionLocal, seed_data):
    return non_admin_headers(TestSessionLocal, seed_data)


def _patient(db, seed):
    p = Patient(
        patient_id=str(uuid.uuid4()), first_name="Lab", last_name=_uid("P"),
        date_of_birth=date(1985, 5, 5), gender="female",
        primary_phone="9" + uuid.uuid4().hex[:9].translate(str.maketrans("abcdef", "123456")),
        hospital_id=seed["hospital_id"],
    )
    db.add(p)
    db.commit()
    return p.id


def _tests(db, seed, costs=(100.0, 200.0)):
    hid = seed["hospital_id"]
    cat = db.query(LabTestCategory).filter_by(hospital_id=hid).first()
    if not cat:
        cat = LabTestCategory(name="General", hospital_id=hid)
        db.add(cat)
        db.flush()
    out = []
    for c in costs:
        t = LabTest(name=_uid("Test-"), test_code=_uid("T")[:20], category_id=cat.id,
                    cost=c, hospital_id=hid, is_active=True)
        db.add(t)
        out.append(t)
    db.commit()
    return [t.id for t in out]


def _book(client, headers, patient_id, test_ids, **extra):
    body = {"patient_id": patient_id, "test_ids": test_ids, "payment_method": "cash", "force": True}
    body.update(extra)
    res = client.post("/api/lab/orders/reception-book", json=body, headers=headers)
    assert res.status_code == 200, res.text
    return [int(x) for x in res.headers["x-order-ids"].split(",") if x]


def _order(db, oid):
    db.expire_all()
    return db.query(PatientLabOrder).filter(PatientLabOrder.id == oid).first()


def _collection(client, headers, patient_id, day=None):
    day = (day or date.today()).isoformat()
    res = client.get(
        "/api/hospital/billing/reports/daily-collection",
        params={"date_from": day, "date_to": day, "module": "lab", "patient_id": patient_id},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    return res.json()["totals"]["net_collected"]


def _bill_view(client, headers, group_id):
    res = client.get(f"/api/lab/bills/{group_id}/payments", headers=headers)
    assert res.status_code == 200, res.text
    return res.json()


def _audit(db, resource_type, resource_id):
    db.expire_all()
    row = (
        db.query(AuditLog)
        .filter(AuditLog.category == "admin_override", AuditLog.resource_type == resource_type,
                AuditLog.resource_id == str(resource_id))
        .order_by(AuditLog.id.desc())
        .first()
    )
    assert row is not None, f"no audit row for {resource_type} {resource_id}"
    return row, json.loads(row.details)


def _admission(db, seed):
    room = RoomManagement(room_number=_uid("R"), room_type="general", room_charge_per_day=1000,
                          hospital_id=seed["hospital_id"], bed_count=1, available_beds=1)
    db.add(room)
    db.flush()
    adm = Admission(admission_number=_uid("ADM"), patient_id=_patient(db, seed),
                    admitting_doctor_id=seed["doctor_user_id"], room_id=room.id,
                    admission_date=datetime.now(), admission_type="elective", status="admitted")
    db.add(adm)
    db.commit()
    return adm


# ---------------------------------------------------------------------------
# permission / validation / 404 matrix — every endpoint
# ---------------------------------------------------------------------------

ENDPOINTS = [
    ("PUT", "orders/{id}", {"notes": "x"}),
    ("DELETE", "orders/{id}", {}),
    ("PUT", "package-bookings/{id}", {"notes": "x"}),
    ("DELETE", "package-bookings/{id}", {}),
    ("PUT", "reports/{id}", {"interpretation": "x"}),
    ("DELETE", "reports/{id}", {}),
    ("PUT", "bill-payments/{id}", {"payment_method": "upi"}),
    ("DELETE", "bill-payments/{id}", {}),
    ("PUT", "bills/{id}", {"referred_by": "x"}),
    ("DELETE", "bills/{id}", {}),
    ("PUT", "partners/{id}", {"notes": "x"}),
    ("DELETE", "partners/{id}", {}),
    ("PUT", "partner-settlements/{id}", {"partner_invoice_ref": "x"}),
    ("DELETE", "partner-settlements/{id}", {}),
]


@pytest.mark.parametrize("method,path,fields", ENDPOINTS)
def test_non_admin_forbidden(client, na_headers, method, path, fields):
    url = f"{BASE}/{path.format(id=1)}"
    res = client.request(method, url, json={"reason": "Valid reason", **fields}, headers=na_headers)
    assert res.status_code == 403, res.text


@pytest.mark.parametrize("method,path,fields", ENDPOINTS)
def test_reason_required(client, auth_headers, method, path, fields):
    url = f"{BASE}/{path.format(id=1)}"
    assert client.request(method, url, json=fields, headers=auth_headers).status_code == 422
    assert client.request(method, url, json={"reason": "   ", **fields}, headers=auth_headers).status_code == 422
    assert client.request(method, url, json={"reason": "ab", **fields}, headers=auth_headers).status_code == 422


@pytest.mark.parametrize("method,path,fields", ENDPOINTS)
def test_unknown_id_404(client, auth_headers, ha_headers, method, path, fields):
    url = f"{BASE}/{path.format(id=987654321)}"
    for headers in (auth_headers, ha_headers):
        res = client.request(method, url, json={"reason": "Valid reason", **fields}, headers=headers)
        assert res.status_code == 404, res.text


# ---------------------------------------------------------------------------
# orders
# ---------------------------------------------------------------------------

def test_edit_order_amount_recalcs_bill_balance(client, auth_headers, db_session, seed_data):
    pid = _patient(db_session, seed_data)
    t1, t2 = _tests(db_session, seed_data)
    o1, o2 = _book(client, auth_headers, pid, [t1, t2], payment_status="pending")
    gid = _order(db_session, o1).lab_bill_group_id
    res = client.post(f"/api/lab/bills/{gid}/payments", json={"amount": 150, "payment_method": "cash"},
                      headers=auth_headers)
    assert res.status_code == 200, res.text
    assert _bill_view(client, auth_headers, gid)["balance_due"] == 150.0

    res = client.put(f"{BASE}/orders/{o2}", headers=auth_headers, json={
        "reason": "Wrong price charged", "amount": 250, "priority": "urgent", "referred_by": "Dr. Ref",
    })
    assert res.status_code == 200, res.text
    assert res.json()["amount"] == 250
    view = _bill_view(client, auth_headers, gid)
    assert view["total_amount"] == 350.0
    assert view["amount_paid"] == 150.0
    assert view["balance_due"] == 200.0
    o = _order(db_session, o2)
    assert o.priority == "urgent" and o.referred_by == "Dr. Ref"
    row, details = _audit(db_session, "LabOrder", o2)
    assert details["reason"] == "Wrong price charged"
    assert details["before"]["amount"] == 200.0 and details["after"]["amount"] == 250


def test_edit_completed_cancelled_order_bypasses_locks(client, ha_headers, auth_headers, db_session, seed_data):
    pid = _patient(db_session, seed_data)
    (t1,) = _tests(db_session, seed_data, costs=(100.0,))
    (o1,) = _book(client, auth_headers, pid, [t1])
    o = _order(db_session, o1)
    o.status = "cancelled"
    db_session.commit()
    res = client.put(f"{BASE}/orders/{o1}", headers=ha_headers, json={
        "reason": "Reopen for processing", "status": "completed", "sample_id": "S-ADMIN-1",
        "discount_amount": 20,
    })
    assert res.status_code == 200, res.text
    o = _order(db_session, o1)
    assert o.status == "completed" and o.sample_id == "S-ADMIN-1"
    assert o.cancelled_at is None
    # 100 paid against a net of 80: fully settled
    assert o.payment_status == "paid"
    _audit(db_session, "LabOrder", o1)


def test_edit_order_validation(client, auth_headers, db_session, seed_data):
    pid = _patient(db_session, seed_data)
    (t1,) = _tests(db_session, seed_data, costs=(100.0,))
    (o1,) = _book(client, auth_headers, pid, [t1])
    url = f"{BASE}/orders/{o1}"
    assert client.put(url, json={"reason": "Nothing"}, headers=auth_headers).status_code == 400
    assert client.put(url, json={"reason": "Bad test", "test_id": 99999999}, headers=auth_headers).status_code == 400
    assert client.put(url, json={"reason": "Big disc", "discount_amount": 500}, headers=auth_headers).status_code == 400
    assert client.put(url, json={"reason": "Bad field", "bogus": 1}, headers=auth_headers).status_code == 422


def test_delete_order_removes_report_and_collection(client, auth_headers, db_session, seed_data):
    pid = _patient(db_session, seed_data)
    t1, t2 = _tests(db_session, seed_data)
    o1, o2 = _book(client, auth_headers, pid, [t1, t2])
    gid = _order(db_session, o1).lab_bill_group_id
    assert _collection(client, auth_headers, pid) == 300.0
    db_session.add(LabReport(order_id=o2, result_values=[], technician_id=seed_data["admin_user_id"]))
    o = _order(db_session, o2)
    o.status = "completed"
    db_session.add(CriticalLabAlert(lab_order_id=o2, patient_id=pid, parameter_name="Hb",
                                    hospital_id=seed_data["hospital_id"]))
    db_session.commit()

    res = delete_with_reason(client, f"{BASE}/orders/{o2}", auth_headers, "Booked by mistake")
    assert res.status_code == 200, res.text
    assert _order(db_session, o2) is None
    assert db_session.query(LabReport).filter_by(order_id=o2).count() == 0
    assert db_session.query(CriticalLabAlert).filter_by(lab_order_id=o2).count() == 0
    assert db_session.query(ServicePayment).filter_by(source_type="lab_order", source_id=o2).count() == 0
    view = _bill_view(client, auth_headers, gid)
    assert view["total_amount"] == 100.0 and view["balance_due"] == 0.0
    assert _collection(client, auth_headers, pid) == 100.0
    _, details = _audit(db_session, "LabOrder", o2)
    assert details["reason"] == "Booked by mistake"
    assert details["before"]["id"] == o2


def test_hospital_admin_deletes_order(client, auth_headers, ha_headers, db_session, seed_data):
    pid = _patient(db_session, seed_data)
    (t1,) = _tests(db_session, seed_data, costs=(120.0,))
    (o1,) = _book(client, auth_headers, pid, [t1])
    assert _collection(client, auth_headers, pid) == 120.0
    res = delete_with_reason(client, f"{BASE}/orders/{o1}", ha_headers, "Duplicate entry")
    assert res.status_code == 200, res.text
    assert _order(db_session, o1) is None
    assert _collection(client, auth_headers, pid) == 0.0
    row, _ = _audit(db_session, "LabOrder", o1)
    assert "hospital_admin" in (row.user_role or "")


def test_catch_up_lab_order_edit_and_delete_rebuild_central_bill(client, auth_headers, db_session, seed_data):
    pid = _patient(db_session, seed_data)
    t1, t2 = _tests(db_session, seed_data)
    today = date.today().isoformat()
    res = client.post("/api/admin/catch-up/lab", headers=auth_headers, json={
        "patient_id": pid, "test_ids": [t1, t2], "service_date": today, "payment_date": today,
        "payment_method": "cash", "reason": "paper bill",
    })
    assert res.status_code == 200, res.text
    body = res.json()
    o1, o2 = body["order_ids"]
    bill_id = body["bill_id"]
    assert _collection(client, auth_headers, pid) == 300.0

    res = client.put(f"{BASE}/orders/{o2}", headers=auth_headers, json={"reason": "Rate fix", "amount": 150})
    assert res.status_code == 200, res.text
    db_session.expire_all()
    bill = db_session.query(Bill).get(bill_id)
    assert bill.total_amount == 250.0
    assert db_session.query(Payment).filter_by(bill_id=bill_id).one().amount_paid == 250.0
    assert _collection(client, auth_headers, pid) == 250.0

    # Deleting the first order (the bill's reference) keeps the bill on the other one.
    assert delete_with_reason(client, f"{BASE}/orders/{o1}", auth_headers, "Not done").status_code == 200
    db_session.expire_all()
    bill = db_session.query(Bill).get(bill_id)
    assert bill.total_amount == 150.0 and bill.reference_id == o2
    assert db_session.query(BillItem).filter_by(bill_id=bill_id).count() == 1
    assert _collection(client, auth_headers, pid) == 150.0

    assert delete_with_reason(client, f"{BASE}/orders/{o2}", auth_headers, "Not done").status_code == 200
    db_session.expire_all()
    assert db_session.query(Bill).get(bill_id) is None
    assert db_session.query(Payment).filter_by(bill_id=bill_id).count() == 0
    assert _collection(client, auth_headers, pid) == 0.0


def test_admission_billed_lab_order_recalcs_admission_bill(client, auth_headers, db_session, seed_data):
    adm = _admission(db_session, seed_data)
    (t1,) = _tests(db_session, seed_data, costs=(400.0,))
    order = PatientLabOrder(order_number=_uid("LAB-"), patient_id=adm.patient_id, test_id=t1,
                            admission_id=adm.id, amount=400.0, status="completed")
    db_session.add(order)
    db_session.flush()
    bill = Bill(bill_number=_uid("BILL-ADM-"), patient_id=adm.patient_id, bill_type="admission",
                bill_subtype="final", reference_id=adm.id, subtotal=1400.0, total_amount=1400.0,
                status="pending", created_by_id=seed_data["admin_user_id"], hospital_id=seed_data["hospital_id"])
    db_session.add(bill)
    db_session.flush()
    db_session.add_all([
        BillItem(bill_id=bill.id, item_type="room_charge", item_name="Room", quantity=1,
                 unit_price=1000.0, total_price=1000.0),
        BillItem(bill_id=bill.id, item_type="lab_test", item_name=f"Lab: CBC ({order.order_number})",
                 quantity=1, unit_price=400.0, total_price=400.0),
    ])
    order.inpatient_bill_id = bill.id
    db_session.commit()
    oid, bid = order.id, bill.id

    res = client.put(f"{BASE}/orders/{oid}", headers=auth_headers, json={"reason": "Rate change", "amount": 500})
    assert res.status_code == 200, res.text
    db_session.expire_all()
    assert db_session.query(Bill).get(bid).total_amount == 1500.0

    res = delete_with_reason(client, f"{BASE}/orders/{oid}", auth_headers, "Test not done")
    assert res.status_code == 200, res.text
    assert bid in res.json()["recalculated"]["admission_bills"]
    db_session.expire_all()
    bill = db_session.query(Bill).get(bid)
    assert bill.total_amount == 1000.0 and bill.subtotal == 1000.0
    assert db_session.query(BillItem).filter_by(bill_id=bid, item_type="lab_test").count() == 0


def test_receive_in_order_delete(client, auth_headers, db_session, seed_data):
    pid = _patient(db_session, seed_data)
    (t1,) = _tests(db_session, seed_data, costs=(90.0,))
    partner = LabPartner(hospital_id=seed_data["hospital_id"], name=_uid("Partner-"))
    db_session.add(partner)
    db_session.commit()
    res = client.post("/api/lab/orders/receive-in", headers=auth_headers, json={
        "partner_id": partner.id, "patient_id": pid, "test_ids": [t1], "force": True})
    assert res.status_code == 200, res.text
    oid = res.json()[0]["id"]
    assert delete_with_reason(client, f"{BASE}/orders/{oid}", auth_headers, "Partner withdrew").status_code == 200
    assert _order(db_session, oid) is None


# ---------------------------------------------------------------------------
# package bookings
# ---------------------------------------------------------------------------

def _book_package(client, headers, db, seed, pid):
    from app.models.lab import LabTestPackage, LabTestPackageCategory, LabTestPackageItem
    hid = seed["hospital_id"]
    t1, t2 = _tests(db, seed, costs=(300.0, 300.0))
    cat = db.query(LabTestPackageCategory).filter_by(hospital_id=hid).first()
    if not cat:
        cat = LabTestPackageCategory(name="Checkup", hospital_id=hid, is_active=True)
        db.add(cat)
        db.flush()
    pkg = LabTestPackage(package_code=_uid("PK")[:20], name=_uid("Pkg-"), category_id=cat.id,
                         package_price=500.0, actual_price=600.0, hospital_id=hid, is_active=True)
    db.add(pkg)
    db.flush()
    db.add_all([LabTestPackageItem(package_id=pkg.id, test_id=t) for t in (t1, t2)])
    db.commit()
    res = client.post(f"/api/lab/packages/{pkg.id}/book", headers=headers,
                      json={"patient_id": pid, "payment_method": "cash", "force": True})
    assert res.status_code == 200, res.text
    ids = [int(x) for x in res.headers["x-order-ids"].split(",")]
    return ids, _order(db, ids[0]).package_booking_id


def test_package_booking_edit_and_delete(client, auth_headers, ha_headers, db_session, seed_data):
    pid = _patient(db_session, seed_data)
    ids, booking = _book_package(client, auth_headers, db_session, seed_data, pid)
    gid = _order(db_session, ids[0]).lab_bill_group_id
    assert _collection(client, auth_headers, pid) == 500.0

    res = client.put(f"{BASE}/package-bookings/{booking}", headers=ha_headers,
                     json={"reason": "Package price revised", "total_amount": 600, "priority": "stat"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["net_total"] == 600.0 and body["balance_due"] == 100.0
    db_session.expire_all()
    orders = db_session.query(PatientLabOrder).filter(PatientLabOrder.id.in_(ids)).all()
    assert round(sum(o.amount for o in orders), 2) == 600.0
    assert all(o.priority == "stat" for o in orders)
    assert _bill_view(client, auth_headers, gid)["balance_due"] == 100.0
    _, details = _audit(db_session, "LabPackageBooking", booking)
    assert details["reason"] == "Package price revised"

    res = delete_with_reason(client, f"{BASE}/package-bookings/{booking}", auth_headers, "Patient left")
    assert res.status_code == 200, res.text
    assert res.json()["orders_deleted"] == 2
    db_session.expire_all()
    assert db_session.query(PatientLabOrder).filter(PatientLabOrder.id.in_(ids)).count() == 0
    assert _collection(client, auth_headers, pid) == 0.0
    _audit(db_session, "LabPackageBooking", booking)


# ---------------------------------------------------------------------------
# reports
# ---------------------------------------------------------------------------

def _order_with_report(client, headers, db, seed):
    pid = _patient(db, seed)
    (t1,) = _tests(db, seed, costs=(100.0,))
    (oid,) = _book(client, headers, pid, [t1])
    rep = LabReport(order_id=oid, result_values=[{"parameter_id": 1, "value": "12", "manual_abnormal": True}],
                    technician_id=seed["admin_user_id"], is_verified=True, verification_date=datetime.now())
    db.add(rep)
    o = _order(db, oid)
    o.status = "completed"
    o.completion_date = datetime.now()
    o.collection_date = datetime.now()
    db.commit()
    return oid, rep.id


def test_edit_finalized_report(client, auth_headers, ha_headers, db_session, seed_data):
    oid, rid = _order_with_report(client, auth_headers, db_session, seed_data)
    res = client.put(f"{BASE}/reports/{rid}", headers=ha_headers, json={
        "reason": "Transcription error",
        "result_values": [{"parameter_id": 1, "value": "13.5", "remarks": "rechecked"}],
        "interpretation": "Normal",
    })
    assert res.status_code == 200, res.text
    db_session.expire_all()
    rep = db_session.query(LabReport).get(rid)
    assert rep.result_values[0]["value"] == "13.5" and rep.interpretation == "Normal"
    assert rep.is_verified is True
    assert rep.result_values[0]["manual_abnormal"] is True  # omitted -> kept
    _, details = _audit(db_session, "LabReport", rid)
    assert details["reason"] == "Transcription error"
    assert details["before"]["result_values"][0]["value"] == "12"


def test_delete_report_returns_order_to_pending_results(client, auth_headers, db_session, seed_data):
    oid, rid = _order_with_report(client, auth_headers, db_session, seed_data)
    res = delete_with_reason(client, f"{BASE}/reports/{rid}", auth_headers, "Wrong sample")
    assert res.status_code == 200, res.text
    db_session.expire_all()
    assert db_session.query(LabReport).get(rid) is None
    o = _order(db_session, oid)
    assert o.status == "collected" and o.completion_date is None
    _audit(db_session, "LabReport", rid)
    # Results can be entered again through the normal endpoint.
    res = client.get(f"/api/lab/orders/{oid}/entry-form", headers=auth_headers)
    assert res.status_code == 200


# ---------------------------------------------------------------------------
# bill payments
# ---------------------------------------------------------------------------

def _pending_group(client, headers, db, seed, collect=200):
    pid = _patient(db, seed)
    t1, t2 = _tests(db, seed)
    o1, o2 = _book(client, headers, pid, [t1, t2], payment_status="pending")
    gid = _order(db, o1).lab_bill_group_id
    res = client.post(f"/api/lab/bills/{gid}/payments", json={"amount": collect, "payment_method": "cash"},
                      headers=headers)
    assert res.status_code == 200, res.text
    pay_id = res.json()["payments"][0]["id"]
    return pid, gid, (o1, o2), pay_id


def test_edit_payment_amount_method_date(client, auth_headers, ha_headers, db_session, seed_data):
    pid, gid, (o1, o2), pay_id = _pending_group(client, auth_headers, db_session, seed_data, collect=200)
    # 200 split across two orders: 100 + 100
    assert db_session.query(ServicePayment).filter(
        ServicePayment.source_id.in_([o1, o2]), ServicePayment.source_type == "lab_order").count() == 2
    assert _collection(client, auth_headers, pid) == 200.0

    res = client.put(f"{BASE}/bill-payments/{pay_id}", headers=ha_headers,
                     json={"reason": "Actually received 250", "amount": 250})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["amount_paid"] == 250.0 and body["balance_due"] == 50.0
    assert len(body["payments"]) == 1 and body["payments"][0]["amount"] == 250.0
    assert _collection(client, auth_headers, pid) == 250.0
    assert _order(db_session, o1).payment_status == "paid"
    assert _order(db_session, o2).payment_status == "partial"
    _, details = _audit(db_session, "LabBillPayment", pay_id)
    assert details["before"]["amount"] == 200.0 and details["after"]["amount"] == 250.0

    new_id = body["payments"][0]["id"]
    yesterday = datetime.now() - timedelta(days=1)
    res = client.put(f"{BASE}/bill-payments/{new_id}", headers=auth_headers, json={
        "reason": "Collected yesterday via UPI", "payment_method": "upi",
        "payment_date": yesterday.isoformat(),
    })
    assert res.status_code == 200, res.text
    assert res.json()["payments"][0]["payment_method"] == "upi"
    assert _collection(client, auth_headers, pid) == 0.0
    assert _collection(client, auth_headers, pid, day=yesterday.date()) == 250.0

    res = client.put(f"{BASE}/bill-payments/{new_id}", headers=auth_headers,
                     json={"reason": "Too much", "amount": 9999})
    assert res.status_code == 400
    assert _collection(client, auth_headers, pid, day=yesterday.date()) == 250.0


def test_delete_payment_restores_balance_and_collection(client, auth_headers, db_session, seed_data):
    pid, gid, (o1, o2), pay_id = _pending_group(client, auth_headers, db_session, seed_data, collect=300)
    assert _bill_view(client, auth_headers, gid)["balance_due"] == 0.0
    assert _collection(client, auth_headers, pid) == 300.0
    res = delete_with_reason(client, f"{BASE}/bill-payments/{pay_id}", auth_headers, "Cheque bounced")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["amount_paid"] == 0.0 and body["balance_due"] == 300.0 and body["payments"] == []
    assert _order(db_session, o1).payment_status == "pending"
    assert _collection(client, auth_headers, pid) == 0.0
    _, details = _audit(db_session, "LabBillPayment", pay_id)
    assert details["reason"] == "Cheque bounced"


# ---------------------------------------------------------------------------
# lab bills
# ---------------------------------------------------------------------------

def test_edit_bill_discount_recalcs_balance(client, auth_headers, ha_headers, db_session, seed_data):
    pid, gid, (o1, o2), _ = _pending_group(client, auth_headers, db_session, seed_data, collect=200)
    res = client.put(f"{BASE}/bills/{gid}", headers=ha_headers,
                     json={"reason": "Senior citizen discount", "discount_amount": 60, "referred_by": "Camp"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total_amount"] == 240.0 and body["balance_due"] == 40.0
    db_session.expire_all()
    orders = db_session.query(PatientLabOrder).filter(PatientLabOrder.lab_bill_group_id == gid).all()
    assert round(sum(o.discount_amount or 0 for o in orders), 2) == 60.0
    assert all(o.referred_by == "Camp" for o in orders)
    _, details = _audit(db_session, "LabBill", gid)
    assert details["after"]["discount_amount"] == 60.0
    assert client.put(f"{BASE}/bills/{gid}", headers=auth_headers,
                      json={"reason": "Too big", "discount_amount": 5000}).status_code == 400


def test_delete_bill_unbills_orders(client, auth_headers, db_session, seed_data):
    pid, gid, (o1, o2), _ = _pending_group(client, auth_headers, db_session, seed_data, collect=300)
    assert _collection(client, auth_headers, pid) == 300.0
    res = delete_with_reason(client, f"{BASE}/bills/{gid}", auth_headers, "Bill raised twice")
    assert res.status_code == 200, res.text
    assert res.json()["payments_removed"] == 2
    for oid in (o1, o2):
        o = _order(db_session, oid)
        assert o is not None
        assert o.lab_bill_group_id is None and o.lab_bill_number is None
        assert o.payment_status == "pending" and o.amount_paid == 0.0
    assert _collection(client, auth_headers, pid) == 0.0
    assert client.get(f"/api/lab/bills/{gid}/payments", headers=auth_headers).status_code == 404
    _, details = _audit(db_session, "LabBill", gid)
    assert details["reason"] == "Bill raised twice"


def test_delete_catch_up_bill_removes_central_bill(client, auth_headers, db_session, seed_data):
    pid = _patient(db_session, seed_data)
    (t1,) = _tests(db_session, seed_data, costs=(100.0,))
    today = date.today().isoformat()
    res = client.post("/api/admin/catch-up/lab", headers=auth_headers, json={
        "patient_id": pid, "test_ids": [t1], "service_date": today, "payment_date": today})
    assert res.status_code == 200, res.text
    gid, bill_id = res.json()["lab_bill_group_id"], res.json()["bill_id"]
    assert _collection(client, auth_headers, pid) == 100.0
    res = delete_with_reason(client, f"{BASE}/bills/{gid}", auth_headers, "Entered twice")
    assert res.status_code == 200, res.text
    assert res.json()["central_bill_deleted"] == bill_id
    db_session.expire_all()
    assert db_session.query(Bill).get(bill_id) is None
    assert _collection(client, auth_headers, pid) == 0.0


# ---------------------------------------------------------------------------
# partners + settlements
# ---------------------------------------------------------------------------

def test_partner_edit_and_delete_detaches_references(client, auth_headers, ha_headers, db_session, seed_data):
    pid = _patient(db_session, seed_data)
    (t1,) = _tests(db_session, seed_data, costs=(80.0,))
    partner = LabPartner(hospital_id=seed_data["hospital_id"], name=_uid("Ref Lab "))
    other = LabPartner(hospital_id=seed_data["hospital_id"], name=_uid("Other Lab "))
    db_session.add_all([partner, other])
    db_session.commit()
    test = db_session.query(LabTest).get(t1)
    test.default_partner_id = partner.id
    db_session.commit()
    res = client.post("/api/lab/orders/receive-in", headers=auth_headers, json={
        "partner_id": partner.id, "patient_id": pid, "test_ids": [t1], "force": True})
    assert res.status_code == 200, res.text
    oid = res.json()[0]["id"]

    res = client.put(f"{BASE}/partners/{partner.id}", headers=ha_headers,
                     json={"reason": "Renamed", "phone": "12345", "is_active": False})
    assert res.status_code == 200, res.text
    assert res.json()["phone"] == "12345" and res.json()["is_active"] is False
    _audit(db_session, "LabPartner", partner.id)
    assert client.put(f"{BASE}/partners/{partner.id}", headers=ha_headers,
                      json={"reason": "Clash", "name": other.name}).status_code == 400

    pid_ = partner.id
    res = delete_with_reason(client, f"{BASE}/partners/{pid_}", auth_headers, "Contract ended")
    assert res.status_code == 200, res.text
    assert res.json()["orders_detached"] == 1 and res.json()["tests_detached"] == 1
    db_session.expire_all()
    assert db_session.query(LabPartner).get(pid_) is None
    assert _order(db_session, oid).partner_id is None
    assert db_session.query(LabTest).get(t1).default_partner_id is None
    _, details = _audit(db_session, "LabPartner", pid_)
    assert details["reason"] == "Contract ended"


def test_partner_settlement_edit_and_revert(client, auth_headers, ha_headers, db_session, seed_data):
    pid = _patient(db_session, seed_data)
    (t1,) = _tests(db_session, seed_data, costs=(150.0,))
    partner = LabPartner(hospital_id=seed_data["hospital_id"], name=_uid("Settle Lab "))
    db_session.add(partner)
    db_session.commit()
    res = client.post("/api/lab/orders/receive-in", headers=auth_headers, json={
        "partner_id": partner.id, "patient_id": pid, "test_ids": [t1], "force": True})
    oid = res.json()[0]["id"]

    # Not yet settled -> 400
    assert delete_with_reason(client, f"{BASE}/partner-settlements/{oid}", auth_headers,
                              "Revert").status_code == 400

    res = client.post("/api/lab/partner-orders/settle", headers=auth_headers,
                      json={"order_ids": [oid], "invoice_ref": "INV-1"})
    assert res.status_code == 200, res.text
    assert _order(db_session, oid).payment_status == "partner_settled"

    res = client.put(f"{BASE}/partner-settlements/{oid}", headers=ha_headers,
                     json={"reason": "Invoice number typo", "partner_invoice_ref": "INV-2"})
    assert res.status_code == 200, res.text
    assert _order(db_session, oid).partner_invoice_ref == "INV-2"
    _, details = _audit(db_session, "LabPartnerSettlement", oid)
    assert details["after"]["partner_invoice_ref"] == "INV-2"

    res = delete_with_reason(client, f"{BASE}/partner-settlements/{oid}", auth_headers, "Invoice disputed")
    assert res.status_code == 200, res.text
    o = _order(db_session, oid)
    assert o.partner_settlement_status == "unsettled"
    assert o.partner_invoice_ref is None and o.partner_settled_at is None
    assert o.payment_status == "pending"
    _, details = _audit(db_session, "LabPartnerSettlement", oid)
    assert details["reason"] == "Invoice disputed"
    res = client.get("/api/lab/partner-orders", params={"fulfillment": "receive_in", "settlement": "unsettled"},
                     headers=auth_headers)
    assert oid in [r["id"] for r in res.json()]
