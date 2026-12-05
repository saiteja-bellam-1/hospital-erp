"""Billing audit reports: aging, cashier collection, refund / discount /
bill-change registers and revenue by service.

The session DB is shared, so every test writes rows on its own date in 2016
(or for its own patient) and asserts on that slice only.
"""
import json
import uuid
from datetime import date, datetime

import pytest

BASE = "/api/hospital/billing/reports"


def _stamp():
    return uuid.uuid4().hex[:8]


def _user(db, seed_data, first="Cash", last="Ier"):
    from app.models.user import User, UserRole
    role = db.query(UserRole).filter_by(name="receptionist").first()
    u = User(
        username=f"cashier_{_stamp()}",
        password_hash="x",
        email=f"{_stamp()}@cash.test",
        first_name=first,
        last_name=last,
        role_id=role.id,
        hospital_id=seed_data["hospital_id"],
        is_active=True,
    )
    db.add(u)
    db.flush()
    return u


def _patient(db, seed_data, first="Aging", phone=None):
    from app.models.patient import Patient
    p = Patient(
        patient_id=str(uuid.uuid4()),
        first_name=first,
        last_name=_stamp(),
        date_of_birth=date(1985, 5, 5),
        gender="female",
        primary_phone=phone or ("9" + uuid.uuid4().int.__str__()[:9]),
        hospital_id=seed_data["hospital_id"],
    )
    db.add(p)
    db.flush()
    return p


def _bill(db, seed_data, patient_id, when, total, *, bill_type="consultation", status="pending",
          discount=0.0, subtotal=None, created_by=None, items=None, notes=None):
    from app.models.billing import Bill, BillItem
    b = Bill(
        bill_number=f"AUD-{_stamp()}",
        patient_id=patient_id,
        bill_type=bill_type,
        reference_id=0,
        subtotal=subtotal if subtotal is not None else total + discount,
        tax_amount=0,
        discount_amount=discount,
        total_amount=total,
        status=status,
        bill_date=when,
        created_by_id=created_by or seed_data["admin_user_id"],
        hospital_id=seed_data["hospital_id"],
        notes=notes,
    )
    db.add(b)
    db.flush()
    for name, item_type, qty, price in items or []:
        db.add(BillItem(bill_id=b.id, item_type=item_type, item_name=name, quantity=qty,
                        unit_price=price, total_price=qty * price))
    db.flush()
    return b


def _pay(db, bill, amount, when, user_id, method="cash", parent=None, notes=None):
    from app.models.billing import Payment
    p = Payment(
        payment_number=f"AP-{_stamp()}",
        bill_id=bill.id,
        amount_paid=amount,
        payment_method_name=method,
        payment_date=when,
        received_by_id=user_id,
        parent_payment_id=parent.id if parent is not None else None,
        notes=notes,
    )
    db.add(p)
    db.flush()
    return p


def _get(client, headers, name, **params):
    r = client.get(f"{BASE}/{name}", params=params, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def _exports_ok(client, headers, name, **params):
    x = client.get(f"{BASE}/{name}.xlsx", params=params, headers=headers)
    assert x.status_code == 200, x.text
    assert x.content[:2] == b"PK"
    p = client.get(f"{BASE}/{name}.pdf", params=params, headers=headers)
    assert p.status_code == 200, p.text
    assert p.content[:4] == b"%PDF"


class TestReceivablesAging:

    def test_buckets_and_totals(self, client, auth_headers, db_session, seed_data):
        pat = _patient(db_session, seed_data)
        uid = seed_data["admin_user_id"]
        b1 = _bill(db_session, seed_data, pat.id, datetime(2016, 6, 20, 10), 1000, status="partial")
        _pay(db_session, b1, 400, datetime(2016, 6, 20, 10), uid)
        _bill(db_session, seed_data, pat.id, datetime(2016, 4, 1, 10), 500)      # 90 days
        _bill(db_session, seed_data, pat.id, datetime(2016, 1, 1, 10), 300)      # 181 days
        b4 = _bill(db_session, seed_data, pat.id, datetime(2016, 5, 15, 10), 200, status="paid")
        _pay(db_session, b4, 200, datetime(2016, 5, 15, 10), uid)
        db_session.commit()

        body = _get(client, auth_headers, "receivables-aging", as_of="2016-06-30", patient_id=pat.id)
        assert len(body["rows"]) == 1
        row = body["rows"][0]
        assert row["phone"] == pat.primary_phone
        assert row["invoices"] == 3
        assert row["b_0_30"] == 600
        assert row["b_31_60"] == 0
        assert row["b_61_90"] == 500
        assert row["b_90_plus"] == 300
        assert row["total"] == 1400
        assert row["oldest_invoice_date"] == "2016-01-01"
        assert body["totals"]["total"] == 1400

        # Invoices after as_of are not part of the aging.
        early = _get(client, auth_headers, "receivables-aging", as_of="2016-03-31", patient_id=pat.id)
        assert early["totals"]["total"] == 300
        assert early["rows"][0]["b_61_90"] == 300

        # Module filter: no lab invoices for this patient.
        lab = _get(client, auth_headers, "receivables-aging", as_of="2016-06-30",
                   patient_id=pat.id, module="lab")
        assert lab["rows"] == []
        _exports_ok(client, auth_headers, "receivables-aging", as_of="2016-06-30", patient_id=pat.id)


class TestCashierCollection:

    def test_per_user_modes_refunds_and_shift(self, client, auth_headers, db_session, seed_data):
        from app.models.billing import ServicePayment
        from app.models.canteen import CanteenSale
        from app.models.inpatient import Admission, AdmissionDeposit, RoomManagement

        hid = seed_data["hospital_id"]
        a = _user(db_session, seed_data, "Anita", "Cash")
        b = _user(db_session, seed_data, "Bala", "Upi")
        day = date(2016, 7, 10)
        b1 = _bill(db_session, seed_data, seed_data["patient_id"], datetime(2016, 7, 10, 9), 800, status="paid")
        p1 = _pay(db_session, b1, 500, datetime(2016, 7, 10, 9, 0), a.id, "cash")
        _pay(db_session, b1, 300, datetime(2016, 7, 10, 15, 0), b.id, "upi")
        _pay(db_session, b1, -100, datetime(2016, 7, 10, 10, 0), a.id, "cash", parent=p1,
             notes="Refund of payment X: overcharged")

        sale = CanteenSale(hospital_id=hid, sale_number=f"CAN-AUD-{_stamp()}",
                           sale_date=datetime(2016, 7, 10, 11), payment_type="cash",
                           subtotal=50, grand_total=50, status="completed", amount_paid=50,
                           created_by_id=a.id)
        db_session.add(sale)
        db_session.flush()
        db_session.add(ServicePayment(hospital_id=hid, source_type="canteen_sale", source_id=sale.id,
                                      amount=50, payment_method="cash",
                                      payment_date=datetime(2016, 7, 10, 11), received_by_id=a.id))

        room = RoomManagement(room_number=f"A{_stamp()[:5]}", room_type="general",
                              room_charge_per_day=100, hospital_id=hid)
        db_session.add(room)
        db_session.flush()
        adm = Admission(admission_number=f"ADM-AUD-{_stamp()}", patient_id=_patient(db_session, seed_data).id,
                        admitting_doctor_id=seed_data["doctor_user_id"], room_id=room.id,
                        admission_type="elective", status="discharged")
        db_session.add(adm)
        db_session.flush()
        db_session.add(AdmissionDeposit(admission_id=adm.id, deposit_number=f"DEP-AUD-{_stamp()}",
                                        amount=1000, deposit_type="initial", payment_method="card",
                                        received_by_id=b.id, received_at=datetime(2016, 7, 10, 16),
                                        hospital_id=hid))
        db_session.add(AdmissionDeposit(admission_id=adm.id, deposit_number=f"DEP-AUD-{_stamp()}",
                                        amount=200, deposit_type="refund", payment_method="cash",
                                        received_by_id=b.id, received_at=datetime(2016, 7, 10, 17),
                                        hospital_id=hid))
        db_session.commit()

        body = _get(client, auth_headers, "cashier-collection", date_from="2016-07-10", date_to="2016-07-10")
        users = {r["user_id"]: r for r in body["by_user"]}
        ua, ub = users[a.id], users[b.id]
        assert ua["cash"] == 450 and ua["refunds"] == 100 and ua["collected"] == 550 and ua["net"] == 450
        assert ua["user_name"] == "Anita Cash"
        assert ub["upi"] == 300 and ub["card"] == 1000 and ub["cash"] == -200
        assert ub["refunds"] == 200 and ub["net"] == 1100
        assert {r["date"] for r in body["rows"]} == {day.isoformat()}

        # Matches the Daily collection net for the same day (no pharmacy returns here).
        daily = _get(client, auth_headers, "daily-collection", date_from="2016-07-10", date_to="2016-07-10")
        assert body["totals"]["net"] == pytest.approx(daily["totals"]["net_collected"])

        # Shift window and user filter.
        morning = _get(client, auth_headers, "cashier-collection", date_from="2016-07-10",
                       date_to="2016-07-10", time_from="08:00", time_to="12:00")
        assert {r["user_id"] for r in morning["by_user"]} == {a.id}
        assert morning["totals"]["net"] == 450
        only_b = _get(client, auth_headers, "cashier-collection", date_from="2016-07-10",
                      date_to="2016-07-10", user_id=b.id)
        assert only_b["totals"]["net"] == 1100

        # Module filter keeps only inpatient deposits.
        ip = _get(client, auth_headers, "cashier-collection", date_from="2016-07-10",
                  date_to="2016-07-10", module="inpatient")
        assert ip["totals"]["net"] == 800

        bad = client.get(f"{BASE}/cashier-collection", params={"time_from": "9am"}, headers=auth_headers)
        assert bad.status_code == 400
        _exports_ok(client, auth_headers, "cashier-collection", date_from="2016-07-10", date_to="2016-07-10")


class TestRefundRegister:

    def test_lists_refunds_across_sources(self, client, auth_headers, db_session, seed_data):
        from app.models.inpatient import Admission, AdmissionDeposit, RoomManagement

        hid = seed_data["hospital_id"]
        pat = _patient(db_session, seed_data, "Refund")
        b1 = _bill(db_session, seed_data, pat.id, datetime.now(), 1000, status="paid")
        p1 = _pay(db_session, b1, 1000, datetime.now(), seed_data["admin_user_id"], "upi")
        db_session.commit()
        r = client.post(f"/api/hospital/billing/payments/{p1.id}/refund",
                        json={"amount": 250, "reason": "duplicate charge"}, headers=auth_headers)
        assert r.status_code == 200, r.text

        room = RoomManagement(room_number=f"R{_stamp()[:5]}", room_type="general",
                              room_charge_per_day=100, hospital_id=hid)
        db_session.add(room)
        db_session.flush()
        adm = Admission(admission_number=f"ADM-RF-{_stamp()}", patient_id=pat.id,
                        admitting_doctor_id=seed_data["doctor_user_id"], room_id=room.id,
                        admission_type="elective", status="discharged")
        db_session.add(adm)
        db_session.flush()
        db_session.add(AdmissionDeposit(admission_id=adm.id, deposit_number=f"DEP-RF-{_stamp()}",
                                        amount=300, deposit_type="refund", payment_method="cash",
                                        received_by_id=seed_data["admin_user_id"],
                                        received_at=datetime.now(), notes="Excess deposit returned",
                                        hospital_id=hid))
        db_session.commit()

        today = date.today().isoformat()
        body = _get(client, auth_headers, "refund-register", date_from=today, date_to=today, patient_id=pat.id)
        assert body["totals"]["count"] == 2
        assert body["totals"]["amount"] == 550
        by_source = {row["source"]: row for row in body["rows"]}
        pay_row = by_source["payment"]
        assert pay_row["amount"] == 250 and pay_row["mode"] == "upi"
        assert pay_row["reason"] == "duplicate charge"
        assert pay_row["bill_number"] == b1.bill_number
        assert pay_row["user_name"] == "Test Admin"
        dep_row = by_source["deposit_refund"]
        assert dep_row["module"] == "inpatient" and dep_row["reason"] == "Excess deposit returned"

        ip = _get(client, auth_headers, "refund-register", date_from=today, date_to=today,
                  patient_id=pat.id, module="inpatient")
        assert ip["totals"]["amount"] == 300
        cash = _get(client, auth_headers, "refund-register", date_from=today, date_to=today,
                    patient_id=pat.id, mode="cash")
        assert cash["totals"]["amount"] == 300
        _exports_ok(client, auth_headers, "refund-register", date_from=today, date_to=today, patient_id=pat.id)


class TestDiscountRegister:

    def test_bill_discounts_by_user_and_min_pct(self, client, auth_headers, db_session, seed_data):
        from app.models.canteen import CanteenSale

        hid = seed_data["hospital_id"]
        giver = _user(db_session, seed_data, "Disc", "Giver")
        when = datetime(2016, 8, 5, 12)
        _bill(db_session, seed_data, seed_data["patient_id"], when, 900, discount=100,
              subtotal=1000, created_by=giver.id, bill_type="day_care")   # 10%
        noted = _bill(db_session, seed_data, seed_data["patient_id"], when, 750, discount=250,
                      subtotal=1000, bill_type="physiotherapy",
                      notes="[DISCOUNT by user %d on 2016-08-05T12:00:00]: Rs. 250.00 — staff family"
                      % seed_data["admin_user_id"])                       # 25%
        db_session.add(CanteenSale(hospital_id=hid, sale_number=f"CAN-DSC-{_stamp()}", sale_date=when,
                                   payment_type="cash", subtotal=200, discount_amount=20,
                                   grand_total=180, status="completed", created_by_id=giver.id))
        db_session.commit()

        body = _get(client, auth_headers, "discount-register", date_from="2016-08-05", date_to="2016-08-05")
        assert body["totals"]["count"] == 3
        assert body["totals"]["discount"] == 370
        rows = {r["number"]: r for r in body["rows"]}
        nr = rows[noted.bill_number]
        assert nr["discount_pct"] == 25.0
        assert nr["reason"] == "staff family"
        assert nr["user_id"] == seed_data["admin_user_id"] and nr["given_by_basis"] == "bill_notes"
        assert nr["approved_by"] is None
        users = {g["key"]: g for g in body["by_user"]}
        assert users[giver.id]["discount"] == 120 and users[giver.id]["count"] == 2
        mods = {g["key"]: g for g in body["by_module"]}
        assert mods["canteen"]["discount"] == 20

        high = _get(client, auth_headers, "discount-register", date_from="2016-08-05",
                    date_to="2016-08-05", min_pct=20)
        assert [r["number"] for r in high["rows"]] == [noted.bill_number]
        _exports_ok(client, auth_headers, "discount-register", date_from="2016-08-05", date_to="2016-08-05")

    def test_apply_discount_endpoint_is_attributed_from_audit(self, client, auth_headers, db_session, seed_data):
        b = _bill(db_session, seed_data, seed_data["patient_id"], datetime.now(), 1000,
                  subtotal=1000, bill_type="day_care")
        db_session.commit()
        r = client.patch(f"/api/hospital/billing/bills/{b.id}/discount",
                         json={"discount_percentage": 15, "reason": "senior citizen"}, headers=auth_headers)
        assert r.status_code == 200, r.text
        today = date.today().isoformat()
        body = _get(client, auth_headers, "discount-register", date_from=today, date_to=today)
        row = next(x for x in body["rows"] if x["number"] == b.bill_number)
        assert row["discount"] == 150 and row["discount_pct"] == 15.0
        assert row["given_by_basis"] == "audit_log" and row["reason"] == "senior citizen"


class TestBillChanges:

    def test_cancel_void_edit_and_credit_note(self, client, auth_headers, db_session, seed_data):
        from app.models.audit import AuditLog
        from app.models.canteen import CanteenSale
        from app.models.outpatient import Appointment

        hid = seed_data["hospital_id"]
        uid = seed_data["admin_user_id"]
        when = datetime(2016, 9, 9, 11)
        apt = Appointment(appointment_number=f"APT-AUD-{_stamp()}", patient_id=seed_data["patient_id"],
                          doctor_id=seed_data["doctor_user_id"], appointment_date=when,
                          consultation_fee=400, final_amount=400, payment_status="cancelled",
                          bill_cancelled_at=when, bill_cancelled_by=uid, bill_cancelled_reason="wrong doctor")
        db_session.add(apt)
        db_session.add(CanteenSale(hospital_id=hid, sale_number=f"CAN-VOID-{_stamp()}", sale_date=when,
                                   payment_type="cash", subtotal=60, grand_total=60, status="voided",
                                   voided_at=when, voided_by_id=uid, void_reason="duplicate"))
        cancelled = _bill(db_session, seed_data, seed_data["patient_id"], when, 700,
                          bill_type="day_care", status="cancelled")
        edited = _bill(db_session, seed_data, seed_data["patient_id"], when, 900, bill_type="day_care")
        for action, rtype, rid, details in (
            ("cancel_bill", "day_care", cancelled.id, {"reason": "patient left"}),
            ("edit_bill", "Bill", edited.id, {"reason": "fee correction", "total_amount": 900}),
        ):
            db_session.add(AuditLog(timestamp=datetime(2016, 9, 9, 12), user_id=uid, user_name="Test Admin",
                                    action=action, category="billing", resource_type=rtype,
                                    resource_id=str(rid), description=details["reason"],
                                    details=json.dumps(details)))
        parent = _bill(db_session, seed_data, seed_data["patient_id"], when, 500, bill_type="day_care",
                       status="paid")
        cn = _bill(db_session, seed_data, seed_data["patient_id"], when, -120, subtotal=-120,
                   bill_type="credit_note", status="paid", notes="Returned item")
        cn.parent_bill_id = parent.id
        db_session.commit()

        body = _get(client, auth_headers, "bill-changes", date_from="2016-09-09", date_to="2016-09-09")
        rows = {(r["event"], r["number"]): r for r in body["rows"]}
        apt_row = rows[("cancelled", apt.appointment_number)]
        assert apt_row["reason"] == "wrong doctor" and apt_row["amount"] == 400
        assert apt_row["user_name"] == "Test Admin"
        assert rows[("cancelled", cancelled.bill_number)]["reason"] == "patient left"
        assert rows[("cancelled", cancelled.bill_number)]["module"] == "day_care"
        assert rows[("edited", edited.bill_number)]["reason"] == "fee correction"
        assert any(e == "voided" for e, _ in rows)
        cn_row = rows[("credit_note", cn.bill_number)]
        assert cn_row["amount"] == 120 and cn_row["parent_bill_number"] == parent.bill_number

        only_cancel = _get(client, auth_headers, "bill-changes", date_from="2016-09-09",
                           date_to="2016-09-09", event="cancelled")
        assert {r["event"] for r in only_cancel["rows"]} == {"cancelled"}
        assert only_cancel["totals"]["count"] == 2
        _exports_ok(client, auth_headers, "bill-changes", date_from="2016-09-09", date_to="2016-09-09")


class TestRevenueByService:

    def test_groups_lines_and_packages(self, client, auth_headers, db_session, seed_data):
        from app.models.inpatient import Admission, AdmissionPackage, RoomManagement, SurgeryPackage
        from app.models.outpatient import Appointment
        from app.models.user import User

        hid = seed_data["hospital_id"]
        when = datetime(2016, 10, 3, 10)
        doctor = db_session.query(User).get(seed_data["doctor_user_id"])
        old_spec = doctor.specialization
        doctor.specialization = "Cardiology"
        db_session.add(Appointment(appointment_number=f"APT-REV-{_stamp()}", patient_id=seed_data["patient_id"],
                                   doctor_id=doctor.id, appointment_date=when, consultation_fee=500,
                                   registration_fee=100, discount_amount=60, final_amount=540,
                                   payment_status="paid"))
        _bill(db_session, seed_data, seed_data["patient_id"], when, 1800, discount=200, subtotal=2000,
              bill_type="day_care", status="paid",
              items=[("Dressing", "procedure", 2, 500), ("Nebulisation", "procedure", 1, 1000)])
        _bill(db_session, seed_data, seed_data["patient_id"], when, 999, status="cancelled",
              bill_type="day_care", items=[("Dressing", "procedure", 1, 999)])

        room = RoomManagement(room_number=f"P{_stamp()[:5]}", room_type="general",
                              room_charge_per_day=100, hospital_id=hid)
        db_session.add(room)
        db_session.flush()
        adm = Admission(admission_number=f"ADM-PKG-{_stamp()}", patient_id=_patient(db_session, seed_data).id,
                        admitting_doctor_id=doctor.id, room_id=room.id, admission_type="elective", status="discharged")
        pkg = SurgeryPackage(hospital_id=hid, package_name=f"Appendectomy {_stamp()}", base_price=40000)
        db_session.add_all([adm, pkg])
        db_session.flush()
        db_session.add(AdmissionPackage(admission_id=adm.id, package_id=pkg.id, agreed_price=38000,
                                        applied_at=when, applied_by_id=seed_data["admin_user_id"]))
        db_session.commit()
        try:
            body = _get(client, auth_headers, "revenue-by-service", date_from="2016-10-03", date_to="2016-10-03")
            svc = {(r["service"], r["module"]): r for r in body["by_service"]}
            dressing = svc[("Dressing", "day_care")]
            assert dressing["qty"] == 2 and dressing["gross"] == 1000
            assert dressing["discount"] == 100 and dressing["net"] == 900   # bill discount pro rata
            consult = svc[("Consultation", "opd")]
            assert consult["gross"] == 500 and consult["discount"] == 50
            assert consult["department"] == "Cardiology"
            assert svc[("Registration fee", "opd")]["net"] == 90
            depts = {r["department"]: r for r in body["by_department"]}
            assert depts["Cardiology"]["net"] == 540
            assert body["totals"]["net"] == 2340
            assert body["packages"][0]["package_name"] == pkg.package_name
            assert body["packages"][0]["agreed_total"] == 38000

            dc = _get(client, auth_headers, "revenue-by-service", date_from="2016-10-03",
                      date_to="2016-10-03", module="day_care", group_by="category")
            assert dc["group_by"] == "category" and dc["totals"]["net"] == 1800
            assert dc["packages"] == []
            _exports_ok(client, auth_headers, "revenue-by-service", date_from="2016-10-03", date_to="2016-10-03")
        finally:
            doctor.specialization = old_spec
            db_session.commit()


class TestAuth:

    def test_non_billing_role_is_rejected(self, client):
        from app.utils.auth import create_access_token
        token = create_access_token(data={"sub": "testdoctor"})
        r = client.get(f"{BASE}/refund-register", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 403
