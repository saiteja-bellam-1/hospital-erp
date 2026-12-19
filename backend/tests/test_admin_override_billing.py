"""Super Admin / Hospital Admin edit + hard-delete overrides for billing.

Every money change is checked against the day-wise collection report and the
billing dashboard before/after, using deltas so other tests' rows don't matter.
"""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta

import pytest

from admin_override_helpers import delete_with_reason, hospital_admin_headers, non_admin_headers
from app.models.audit import AuditLog
from app.models.billing import (
    Bill, BillItem, InsuranceReceipt, InsuranceReceivable, Payment, ServicePayment,
)

API = "/api/admin-override/billing"
HB = "/api/hospital/billing"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _day(offset: int) -> str:
    return (date.today() - timedelta(days=offset)).isoformat()


def _collection(client, headers, day, module=None):
    qs = f"date_from={day}&date_to={day}" + (f"&module={module}" if module else "")
    r = client.get(f"{HB}/reports/daily-collection?{qs}", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    return {
        "net": body["totals"]["net_collected"],
        "refunds": body["totals"]["refunds"],
        "expenses": body["totals"].get("expenses", 0.0),
        "after": body["totals"].get("net_after_expenses", body["totals"]["net_collected"]),
        "by_method": body["by_method"],
    }


def _dashboard(client, headers, day):
    r = client.get(f"{HB}/dashboard?date_from={day}&date_to={day}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["totals"]


def _sales_billed(client, headers, day):
    r = client.get(f"{HB}/reports/sales-summary?date_from={day}&date_to={day}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["totals"]["billed"]


def _misc_bill(client, headers, seed, svc_off=20, pay_off=None, amount=100, method="cash"):
    pay_off = svc_off if pay_off is None else pay_off
    r = client.post(
        "/api/admin/catch-up/misc-bill",
        headers=headers,
        json={
            "patient_id": seed["patient_id"],
            "service_date": _day(svc_off),
            "payment_date": _day(pay_off),
            "payment_method": method,
            "items": [{"item_name": f"Dressing {uuid.uuid4().hex[:4]}", "quantity": 1, "unit_price": amount}],
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def _last_audit(db, resource_type, resource_id):
    db.expire_all()
    row = (
        db.query(AuditLog)
        .filter(
            AuditLog.category == "admin_override",
            AuditLog.resource_type == resource_type,
            AuditLog.resource_id == str(resource_id),
        )
        .order_by(AuditLog.id.desc())
        .first()
    )
    assert row is not None, f"no admin_override audit for {resource_type} #{resource_id}"
    return row, json.loads(row.details or "{}")


@pytest.fixture(scope="module")
def ha_headers(TestSessionLocal, seed_data):
    return hospital_admin_headers(TestSessionLocal, seed_data)


@pytest.fixture(scope="module")
def na_headers(TestSessionLocal, seed_data):
    return non_admin_headers(TestSessionLocal, seed_data)


# ---------------------------------------------------------------------------
# Guards on every endpoint: 403 non-admin, 422 reason, 404 unknown id
# ---------------------------------------------------------------------------

EDIT_ENDPOINTS = [
    ("bills", {"notes": "x"}),
    ("payments", {"notes": "x"}),
    ("service-payments", {"notes": "x"}),
    ("appointment-bills", {"discount_amount": 0}),
    ("credit-notes", {"notes": "x"}),
    ("insurance-receipts", {"notes": "x"}),
    ("insurance-receivables", {"payer_name": "X"}),
    ("expenses", {"description": "x"}),
    ("expense-categories", {"name": "Renamed"}),
]
DELETE_ENDPOINTS = [
    "bills", "payments", "service-payments", "appointment-bills", "canteen-sales",
    "credit-notes", "insurance-receipts", "insurance-receivables", "expenses", "expense-categories",
]
MISSING = 99_999_999


@pytest.mark.parametrize("entity,payload", EDIT_ENDPOINTS)
def test_edit_guards(client, auth_headers, na_headers, entity, payload):
    url = f"{API}/{entity}/{MISSING}"
    r = client.put(url, json={**payload, "reason": "Correcting entry"}, headers=na_headers)
    assert r.status_code == 403, r.text
    assert client.put(url, json=payload, headers=auth_headers).status_code == 422
    assert client.put(url, json={**payload, "reason": "  "}, headers=auth_headers).status_code == 422
    r = client.put(url, json={**payload, "reason": "Correcting entry"}, headers=auth_headers)
    assert r.status_code == 404, r.text


@pytest.mark.parametrize("entity", DELETE_ENDPOINTS)
def test_delete_guards(client, auth_headers, na_headers, entity):
    url = f"{API}/{entity}/{MISSING}"
    assert delete_with_reason(client, url, na_headers).status_code == 403
    assert client.request("DELETE", url, json={}, headers=auth_headers).status_code == 422
    assert delete_with_reason(client, url, auth_headers, reason="no").status_code == 422
    assert delete_with_reason(client, url, auth_headers).status_code == 404


def test_credit_note_list_guards(client, auth_headers, na_headers):
    assert client.get(f"{API}/bills/{MISSING}/credit-notes", headers=na_headers).status_code == 403
    assert client.get(f"{API}/bills/{MISSING}/credit-notes", headers=auth_headers).status_code == 404


# ---------------------------------------------------------------------------
# Bills
# ---------------------------------------------------------------------------

class TestBillEdit:
    def test_edit_paid_bill_items_recalculates(self, client, auth_headers, seed_data, db_session):
        day = _day(31)
        made = _misc_bill(client, auth_headers, seed_data, svc_off=31, amount=100)
        bill_id = made["bill_id"]
        item_id = db_session.query(BillItem).filter(BillItem.bill_id == bill_id).first().id
        coll0 = _collection(client, auth_headers, day)
        billed0 = _sales_billed(client, auth_headers, day)

        r = client.put(f"{API}/bills/{bill_id}", headers=auth_headers, json={
            "reason": "Second dressing missed",
            "items": [
                {"id": item_id, "item_name": "Dressing", "quantity": 1, "unit_price": 100},
                {"item_name": "Injection", "quantity": 2, "unit_price": 25},
            ],
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["subtotal"] == 150 and body["total_amount"] == 150
        assert body["status"] == "partial"
        assert body["amount_paid"] == 100 and body["balance_due"] == 50
        assert len(body["items"]) == 2

        # Billed moves, cash received does not.
        assert _sales_billed(client, auth_headers, day) == pytest.approx(billed0 + 50)
        assert _collection(client, auth_headers, day)["net"] == pytest.approx(coll0["net"])

        _, details = _last_audit(db_session, "Bill", bill_id)
        assert details["reason"] == "Second dressing missed"
        assert details["before"]["total_amount"] == 100
        assert details["after"]["total_amount"] == 150

    def test_discount_tax_percentages_and_metadata(self, client, ha_headers, seed_data, db_session):
        made = _misc_bill(client, ha_headers, seed_data, svc_off=32, amount=200)
        bill_id = made["bill_id"]
        new_day = _day(33)
        r = client.put(f"{API}/bills/{bill_id}", headers=ha_headers, json={
            "reason": "Senior citizen discount + GST",
            "discount_percentage": 10,
            "tax_percentage": 5,
            "bill_date": new_day,
            "notes": "fixed",
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["discount_amount"] == 20
        assert body["tax_amount"] == 9  # 5% of 180
        assert body["total_amount"] == 189
        assert body["status"] == "paid"  # 200 paid >= 189
        assert body["bill_date"].startswith(new_day)
        db_session.expire_all()
        assert db_session.query(Bill).get(bill_id).notes == "fixed"
        _last_audit(db_session, "Bill", bill_id)

    def test_cancelled_bill_editable_and_flat_amounts(self, client, auth_headers, seed_data, db_session):
        made = _misc_bill(client, auth_headers, seed_data, svc_off=34, amount=300)
        bill = db_session.query(Bill).get(made["bill_id"])
        bill.status = "cancelled"
        db_session.commit()
        r = client.put(f"{API}/bills/{bill.id}", headers=auth_headers,
                       json={"reason": "Fix cancelled", "discount_amount": 50, "tax_amount": 10})
        assert r.status_code == 200, r.text
        assert r.json()["total_amount"] == 260
        assert r.json()["status"] == "cancelled"

    def test_discount_above_subtotal_rejected(self, client, auth_headers, seed_data):
        made = _misc_bill(client, auth_headers, seed_data, svc_off=35, amount=50)
        r = client.put(f"{API}/bills/{made['bill_id']}", headers=auth_headers,
                       json={"reason": "bad", "discount_amount": 60})
        assert r.status_code == 400

    def test_unknown_patient_404(self, client, auth_headers, seed_data):
        made = _misc_bill(client, auth_headers, seed_data, svc_off=35, amount=50)
        r = client.put(f"{API}/bills/{made['bill_id']}", headers=auth_headers,
                       json={"reason": "move", "patient_id": MISSING})
        assert r.status_code == 404


class TestBillDelete:
    def test_delete_paid_misc_bill_updates_collections(self, client, auth_headers, seed_data, db_session):
        day = _day(36)
        coll0 = _collection(client, auth_headers, day)
        dash0 = _dashboard(client, auth_headers, day)
        made = _misc_bill(client, auth_headers, seed_data, svc_off=36, amount=275, method="upi")
        bill_id = made["bill_id"]
        coll1 = _collection(client, auth_headers, day)
        dash1 = _dashboard(client, auth_headers, day)
        assert coll1["net"] == pytest.approx(coll0["net"] + 275)
        assert dash1["net_receipts"] == pytest.approx(dash0["net_receipts"] + 275)
        assert dash1["billed"] == pytest.approx(dash0["billed"] + 275)

        r = delete_with_reason(client, f"{API}/bills/{bill_id}", auth_headers, reason="Duplicate entry")
        assert r.status_code == 200, r.text
        db_session.expire_all()
        assert db_session.query(Bill).get(bill_id) is None
        assert db_session.query(BillItem).filter(BillItem.bill_id == bill_id).count() == 0
        assert db_session.query(Payment).filter(Payment.bill_id == bill_id).count() == 0

        coll2 = _collection(client, auth_headers, day)
        dash2 = _dashboard(client, auth_headers, day)
        assert coll2["net"] == pytest.approx(coll0["net"])
        assert coll2["by_method"].get("upi", 0) == pytest.approx(coll0["by_method"].get("upi", 0))
        assert dash2["net_receipts"] == pytest.approx(dash0["net_receipts"])
        assert dash2["billed"] == pytest.approx(dash0["billed"])
        _, details = _last_audit(db_session, "Bill", bill_id)
        assert details["reason"] == "Duplicate entry"
        assert details["before"]["payments"]

    def test_delete_catch_up_consultation_purges_source(self, client, ha_headers, seed_data, db_session):
        from app.models.outpatient import Appointment
        day = _day(37)
        coll0 = _collection(client, ha_headers, day)
        r = client.post("/api/admin/catch-up/consultation", headers=ha_headers, json={
            "patient_id": seed_data["patient_id"], "doctor_id": seed_data["doctor_user_id"],
            "consultation_fee": 400, "registration_fee": 100,
            "service_date": day, "payment_date": day,
        })
        assert r.status_code == 200, r.text
        made = r.json()
        assert _collection(client, ha_headers, day)["net"] == pytest.approx(coll0["net"] + 500)

        r = delete_with_reason(client, f"{API}/bills/{made['bill_id']}", ha_headers)
        assert r.status_code == 200, r.text
        db_session.expire_all()
        assert db_session.query(Bill).get(made["bill_id"]) is None
        assert db_session.query(Appointment).get(made["appointment_id"]).payment_status == "deleted"
        # The appointment must not come back as an unlinked "paid" receipt.
        assert _collection(client, ha_headers, day)["net"] == pytest.approx(coll0["net"])

    def test_delete_catch_up_pharmacy_restores_stock(self, client, auth_headers, seed_data, db_session):
        from app.models.pharmacy import (
            Medicine, MedicineCategory, PharmacyHSN, PharmacyInventory, PharmacySale, PharmacySupplier,
        )
        hid = seed_data["hospital_id"]
        cat = MedicineCategory(name=f"AOB-{uuid.uuid4().hex[:6]}", hospital_id=hid)
        db_session.add(cat)
        db_session.flush()
        hsn = PharmacyHSN(code=f"A{uuid.uuid4().hex[:4]}", sgst_pct=6, cgst_pct=6, hospital_id=hid)
        db_session.add(hsn)
        db_session.flush()
        med = Medicine(medicine_code=f"M{uuid.uuid4().hex[:6]}", name=f"AOMed-{uuid.uuid4().hex[:4]}",
                       unit_price=10.0, category_id=cat.id, hsn_id=hsn.id, hospital_id=hid)
        db_session.add(med)
        db_session.flush()
        sup = PharmacySupplier(name=f"AOS-{uuid.uuid4().hex[:4]}", hospital_id=hid)
        db_session.add(sup)
        db_session.commit()
        p = client.post("/api/pharmacy/purchases", headers=auth_headers, json={
            "entry_date": date.today().isoformat(), "supplier_id": sup.id,
            "invoice_number": f"AO-{uuid.uuid4().hex[:6]}", "payment_type": "cash", "purchase_type": "local",
            "items": [{"medicine_id": med.id, "batch_number": f"AB-{uuid.uuid4().hex[:5]}", "mrp": 40.0,
                       "quantity": 20, "free_quantity": 0, "purchase_rate": 22.0, "discount_pct": 0,
                       "hsn_id": hsn.id, "expiry_date": "2031-06-30"}],
        })
        assert p.status_code in (200, 201), p.text
        assert client.post(f"/api/pharmacy/purchases/{p.json()['id']}/confirm", headers=auth_headers).status_code == 200
        batch = db_session.query(PharmacyInventory).filter(PharmacyInventory.medicine_id == med.id).first()
        stock0 = int(batch.quantity_in_stock or 0)

        day = _day(38)
        coll0 = _collection(client, auth_headers, day)
        r = client.post("/api/admin/catch-up/pharmacy-sale", headers=auth_headers, json={
            "patient_id": seed_data["patient_id"], "service_date": day, "payment_date": day,
            "affect_stock": True,
            "items": [{"item_name": med.name, "quantity": 4, "unit_price": 30,
                       "medicine_id": med.id, "batch_id": batch.id}],
        })
        assert r.status_code == 200, r.text
        made = r.json()
        db_session.refresh(batch)
        assert int(batch.quantity_in_stock) == stock0 - 4

        r = delete_with_reason(client, f"{API}/bills/{made['bill_id']}", auth_headers)
        assert r.status_code == 200, r.text
        db_session.expire_all()
        assert db_session.query(Bill).get(made["bill_id"]) is None
        assert db_session.query(PharmacySale).get(made["sale_id"]).status == "voided"
        assert int(db_session.query(PharmacyInventory).get(batch.id).quantity_in_stock) == stock0
        assert _collection(client, auth_headers, day)["net"] == pytest.approx(coll0["net"])

    def test_delete_catch_up_canteen_voids_sale(self, client, auth_headers, seed_data, db_session):
        from app.models.canteen import CanteenSale
        day = _day(39)
        coll0 = _collection(client, auth_headers, day)
        r = client.post("/api/admin/catch-up/canteen-sale", headers=auth_headers, json={
            "patient_id": seed_data["patient_id"], "service_date": day, "payment_date": day,
            "items": [{"item_name": "Tea", "quantity": 2, "unit_price": 15}],
        })
        assert r.status_code == 200, r.text
        made = r.json()
        assert _collection(client, auth_headers, day)["net"] == pytest.approx(coll0["net"] + 30)
        r = delete_with_reason(client, f"{API}/bills/{made['bill_id']}", auth_headers)
        assert r.status_code == 200, r.text
        db_session.expire_all()
        assert db_session.query(CanteenSale).get(made["sale_id"]).status == "voided"
        assert _collection(client, auth_headers, day)["net"] == pytest.approx(coll0["net"])

    def test_delete_consolidated_releases_sources(self, client, auth_headers, seed_data, db_session):
        from app.models.outpatient import Appointment
        apt = Appointment(
            appointment_number=f"APT-AO{uuid.uuid4().hex[:6]}", patient_id=seed_data["patient_id"],
            doctor_id=seed_data["doctor_user_id"], appointment_date=datetime.now(),
            consultation_fee=300, final_amount=300, payment_status="consolidated",
        )
        db_session.add(apt)
        db_session.flush()
        bill = Bill(
            bill_number=f"CB-AO-{uuid.uuid4().hex[:6]}", patient_id=seed_data["patient_id"],
            bill_type="consolidated", subtotal=300, total_amount=300, status="paid",
            created_by_id=seed_data["admin_user_id"], hospital_id=seed_data["hospital_id"],
        )
        db_session.add(bill)
        db_session.flush()
        db_session.add(BillItem(bill_id=bill.id, item_type="consultation", item_name="Consult",
                                item_code=f"APT-{apt.id}", quantity=1, unit_price=300, total_price=300))
        db_session.add(Payment(payment_number=f"PAY-AO-{uuid.uuid4().hex[:6]}", bill_id=bill.id,
                               amount_paid=300, payment_method_name="cash",
                               received_by_id=seed_data["admin_user_id"]))
        db_session.commit()
        bill_id, apt_id = bill.id, apt.id
        r = delete_with_reason(client, f"{API}/bills/{bill_id}", auth_headers)
        assert r.status_code == 200, r.text
        assert r.json()["released"]["consolidated_sources"] == 1
        db_session.expire_all()
        assert db_session.query(Bill).get(bill_id) is None
        assert db_session.query(Appointment).get(apt_id).payment_status == "pending"


# ---------------------------------------------------------------------------
# Payments + refunds
# ---------------------------------------------------------------------------

class TestPayments:
    def test_edit_payment_amount_method_date(self, client, auth_headers, seed_data, db_session):
        d_old, d_new = _day(40), _day(41)
        made = _misc_bill(client, auth_headers, seed_data, svc_off=40, amount=500)
        pid = made["payment_id"]
        old0 = _collection(client, auth_headers, d_old)
        new0 = _collection(client, auth_headers, d_new)

        r = client.put(f"{API}/payments/{pid}", headers=auth_headers, json={
            "reason": "Was a part payment by card, next day",
            "amount": 200, "payment_method": "card", "payment_date": d_new,
            "transaction_reference": "CARD-1",
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["amount_paid"] == 200
        assert body["bill_status"] == "partial"
        assert body["bill_balance_due"] == 300

        old1 = _collection(client, auth_headers, d_old)
        new1 = _collection(client, auth_headers, d_new)
        assert old1["net"] == pytest.approx(old0["net"] - 500)
        assert old1["by_method"].get("cash", 0) == pytest.approx(old0["by_method"].get("cash", 0) - 500)
        assert new1["net"] == pytest.approx(new0["net"] + 200)
        assert new1["by_method"].get("card", 0) == pytest.approx(new0["by_method"].get("card", 0) + 200)
        db_session.expire_all()
        assert db_session.query(Bill).get(made["bill_id"]).status == "partial"
        _, details = _last_audit(db_session, "Payment", pid)
        assert details["before"]["amount_paid"] == 500 and details["after"]["amount_paid"] == 200

    def test_delete_payment_and_collect_again(self, client, ha_headers, seed_data, db_session):
        day = _day(42)
        made = _misc_bill(client, ha_headers, seed_data, svc_off=42, amount=120)
        coll0 = _collection(client, ha_headers, day)
        dash0 = _dashboard(client, ha_headers, day)
        r = delete_with_reason(client, f"{API}/payments/{made['payment_id']}", ha_headers)
        assert r.status_code == 200, r.text
        assert r.json()["bill_status"] == "pending"
        db_session.expire_all()
        assert db_session.query(Payment).get(made["payment_id"]) is None
        assert db_session.query(Bill).get(made["bill_id"]).status == "pending"
        assert _collection(client, ha_headers, day)["net"] == pytest.approx(coll0["net"] - 120)
        dash1 = _dashboard(client, ha_headers, day)
        assert dash1["net_receipts"] == pytest.approx(dash0["net_receipts"] - 120)
        assert dash1["outstanding"] == pytest.approx(dash0["outstanding"] + 120)
        _last_audit(db_session, "Payment", made["payment_id"])

    def test_delete_last_payment_on_catch_up_consultation(self, client, auth_headers, seed_data, db_session):
        """Source appointment must not resurface as paid once the CU bill has no payment."""
        from app.models.outpatient import Appointment
        day = _day(43)
        coll0 = _collection(client, auth_headers, day)
        r = client.post("/api/admin/catch-up/consultation", headers=auth_headers, json={
            "patient_id": seed_data["patient_id"], "doctor_id": seed_data["doctor_user_id"],
            "consultation_fee": 350, "service_date": day, "payment_date": day,
        })
        assert r.status_code == 200, r.text
        made = r.json()
        r = delete_with_reason(client, f"{API}/payments/{made['payment_id']}", auth_headers)
        assert r.status_code == 200, r.text
        db_session.expire_all()
        assert db_session.query(Appointment).get(made["appointment_id"]).payment_status == "pending"
        assert _collection(client, auth_headers, day)["net"] == pytest.approx(coll0["net"])

    def test_refund_edit_and_delete(self, client, auth_headers, seed_data, db_session):
        day = _day(44)
        made = _misc_bill(client, auth_headers, seed_data, svc_off=44, amount=400)
        today = date.today().isoformat()
        r = client.post(f"{HB}/payments/{made['payment_id']}/refund", headers=auth_headers,
                        json={"amount": 400, "reason": "Full refund"})
        assert r.status_code == 200, r.text
        refund_id = r.json()["refund_id"]
        db_session.expire_all()
        assert db_session.query(Payment).get(made["payment_id"]).reversed_at is not None
        t0 = _collection(client, auth_headers, today)

        # Edit refund down to 150 and back-date it.
        r = client.put(f"{API}/payments/{refund_id}", headers=auth_headers,
                       json={"reason": "Only part refunded", "amount": 150, "payment_date": day})
        assert r.status_code == 200, r.text
        assert r.json()["amount_paid"] == -150
        assert r.json()["bill_status"] == "partial"
        db_session.expire_all()
        assert db_session.query(Payment).get(made["payment_id"]).reversed_at is None
        t1 = _collection(client, auth_headers, today)
        assert t1["refunds"] == pytest.approx(t0["refunds"] - 400)
        assert t1["net"] == pytest.approx(t0["net"] + 400)
        d1 = _collection(client, auth_headers, day)
        assert d1["refunds"] >= 150

        # Delete the refund: bill back to paid, refunds gone from the day.
        r = delete_with_reason(client, f"{API}/payments/{refund_id}", auth_headers)
        assert r.status_code == 200, r.text
        assert r.json()["bill_status"] == "paid"
        d2 = _collection(client, auth_headers, day)
        assert d2["refunds"] == pytest.approx(d1["refunds"] - 150)
        assert d2["net"] == pytest.approx(d1["net"] + 150)
        _last_audit(db_session, "Payment", refund_id)

    def test_delete_original_takes_refunds_with_it(self, client, auth_headers, seed_data, db_session):
        made = _misc_bill(client, auth_headers, seed_data, svc_off=45, amount=90)
        r = client.post(f"{HB}/payments/{made['payment_id']}/refund", headers=auth_headers,
                        json={"amount": 40, "reason": "Part"})
        refund_id = r.json()["refund_id"]
        r = delete_with_reason(client, f"{API}/payments/{made['payment_id']}", auth_headers)
        assert r.status_code == 200, r.text
        assert set(r.json()["payment_ids"]) == {made["payment_id"], refund_id}
        db_session.expire_all()
        assert db_session.query(Payment).filter(Payment.bill_id == made["bill_id"]).count() == 0


# ---------------------------------------------------------------------------
# Credit notes
# ---------------------------------------------------------------------------

class TestCreditNotes:
    def _bill_with_cn(self, client, headers, seed, db):
        bill = Bill(
            bill_number=f"DC-AO-{uuid.uuid4().hex[:6]}", patient_id=seed["patient_id"],
            bill_type="day_care", subtotal=1000, total_amount=1000, status="pending",
            created_by_id=seed["admin_user_id"], hospital_id=seed["hospital_id"], bill_date=datetime.now(),
        )
        db.add(bill)
        db.flush()
        db.add(BillItem(bill_id=bill.id, item_type="day_care", item_name="Procedure",
                        quantity=1, unit_price=1000, total_price=1000))
        db.commit()
        r = client.post(f"{HB}/bills/{bill.id}/payment", headers=headers, json={"amount_paid": 600})
        assert r.status_code == 200, r.text
        r = client.post(f"{HB}/bills/{bill.id}/credit-note", headers=headers, json={
            "items": [{"item_name": "Waived", "quantity": 1, "unit_price": 300}], "reason": "Waiver",
        })
        assert r.status_code == 200, r.text
        assert r.json()["parent_bill_status"] == "partial"
        return bill.id, r.json()["credit_note_id"]

    def test_list_edit_delete(self, client, auth_headers, ha_headers, seed_data, db_session):
        bill_id, cn_id = self._bill_with_cn(client, auth_headers, seed_data, db_session)
        listed = client.get(f"{API}/bills/{bill_id}/credit-notes", headers=auth_headers)
        assert listed.status_code == 200 and listed.json()[0]["amount"] == 300

        today = date.today().isoformat()
        c0 = _collection(client, auth_headers, today)
        # Grow the credit to 400 → 600 paid + 400 credit settles the bill.
        r = client.put(f"{API}/credit-notes/{cn_id}", headers=ha_headers, json={
            "reason": "Waiver was 400", "items": [{"item_name": "Waived", "quantity": 2, "unit_price": 200}],
        })
        assert r.status_code == 200, r.text
        assert r.json()["amount"] == 400
        assert r.json()["parent_bill_status"] == "paid"
        db_session.expire_all()
        cn_pay = db_session.query(Payment).filter(
            Payment.bill_id == bill_id, Payment.payment_method_name == "credit_note",
        ).one()
        assert cn_pay.amount_paid == 400
        # Credit notes are not cash.
        assert _collection(client, auth_headers, today)["net"] == pytest.approx(c0["net"])
        _last_audit(db_session, "CreditNote", cn_id)

        r = delete_with_reason(client, f"{API}/credit-notes/{cn_id}", ha_headers)
        assert r.status_code == 200, r.text
        assert r.json()["parent_bill_status"] == "partial"
        db_session.expire_all()
        assert db_session.query(Bill).get(cn_id) is None
        assert db_session.query(Payment).filter(
            Payment.bill_id == bill_id, Payment.payment_method_name == "credit_note",
        ).count() == 0
        _last_audit(db_session, "CreditNote", cn_id)

    def test_bill_delete_routes_credit_note_and_payment_row_guarded(self, client, auth_headers, seed_data, db_session):
        bill_id, cn_id = self._bill_with_cn(client, auth_headers, seed_data, db_session)
        cn_pay = db_session.query(Payment).filter(
            Payment.bill_id == bill_id, Payment.payment_method_name == "credit_note",
        ).one()
        assert delete_with_reason(client, f"{API}/payments/{cn_pay.id}", auth_headers).status_code == 400
        assert client.put(f"{API}/bills/{cn_id}", headers=auth_headers,
                          json={"reason": "x-x", "notes": "n"}).status_code == 400
        r = delete_with_reason(client, f"{API}/bills/{cn_id}", auth_headers)
        assert r.status_code == 200, r.text
        assert r.json()["parent_bill_status"] == "partial"

        # Deleting the parent also removes remaining credit notes.
        r = client.post(f"{HB}/bills/{bill_id}/credit-note", headers=auth_headers, json={
            "items": [{"item_name": "W", "quantity": 1, "unit_price": 100}], "reason": "Again",
        })
        cn2 = r.json()["credit_note_id"]
        assert delete_with_reason(client, f"{API}/bills/{bill_id}", auth_headers).status_code == 200
        db_session.expire_all()
        assert db_session.query(Bill).get(cn2) is None


# ---------------------------------------------------------------------------
# Service-ledger rows: OPD consultation + canteen counter
# ---------------------------------------------------------------------------

def _opd_appointment(db, seed, fee=600):
    from app.models.outpatient import Appointment
    apt = Appointment(
        appointment_number=f"APT-AO{uuid.uuid4().hex[:6]}", patient_id=seed["patient_id"],
        doctor_id=seed["doctor_user_id"], appointment_date=datetime.now(),
        consultation_fee=fee, registration_fee=0, final_amount=fee, payment_status="pending",
        amount_paid=0.0,
    )
    db.add(apt)
    db.commit()
    return apt


class TestServicePayments:
    def test_edit_and_delete_opd_payment(self, client, auth_headers, seed_data, db_session):
        from app.models.outpatient import Appointment
        apt = _opd_appointment(db_session, seed_data)
        today = date.today().isoformat()
        c0 = _collection(client, auth_headers, today)
        r = client.post(f"{HB}/rows/APT-{apt.id}/payments", headers=auth_headers,
                        json={"amount": 600, "payment_method": "cash"})
        assert r.status_code == 200, r.text
        sp = db_session.query(ServicePayment).filter(
            ServicePayment.source_type == "appointment", ServicePayment.source_id == apt.id,
        ).one()
        sp_id = sp.id
        assert _collection(client, auth_headers, today)["net"] == pytest.approx(c0["net"] + 600)

        r = client.put(f"{API}/service-payments/{sp.id}", headers=auth_headers,
                       json={"reason": "Was 250 by UPI", "amount": 250, "payment_method": "upi"})
        assert r.status_code == 200, r.text
        assert r.json()["source"]["payment_state"] == "partial"
        db_session.expire_all()
        a = db_session.query(Appointment).get(apt.id)
        assert a.amount_paid == 250 and a.payment_status == "partial"
        c1 = _collection(client, auth_headers, today)
        assert c1["net"] == pytest.approx(c0["net"] + 250)
        assert c1["by_method"].get("upi", 0) == pytest.approx(c0["by_method"].get("upi", 0) + 250)
        _last_audit(db_session, "ServicePayment", sp.id)

        r = delete_with_reason(client, f"{API}/service-payments/{sp_id}", auth_headers)
        assert r.status_code == 200, r.text
        db_session.expire_all()
        a = db_session.query(Appointment).get(apt.id)
        assert a.amount_paid == 0 and a.payment_status == "pending"
        assert db_session.query(ServicePayment).get(sp_id) is None
        assert _collection(client, auth_headers, today)["net"] == pytest.approx(c0["net"])

    def test_appointment_bill_edit_and_delete(self, client, ha_headers, seed_data, db_session):
        from app.models.outpatient import Appointment
        apt = _opd_appointment(db_session, seed_data, fee=500)
        today = date.today().isoformat()
        client.post(f"{HB}/rows/APT-{apt.id}/payments", headers=ha_headers, json={"amount": 500})
        c0 = _collection(client, ha_headers, today)

        r = client.put(f"{API}/appointment-bills/{apt.id}", headers=ha_headers,
                       json={"reason": "Fee was 700", "consultation_fee": 700, "discount_amount": 50})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["final_amount"] == 650
        assert body["payment_state"] == "partial" and body["balance_due"] == 150
        _last_audit(db_session, "AppointmentBill", apt.id)

        r = delete_with_reason(client, f"{API}/appointment-bills/{apt.id}", ha_headers)
        assert r.status_code == 200, r.text
        db_session.expire_all()
        assert db_session.query(Appointment).get(apt.id).payment_status == "deleted"
        assert _collection(client, ha_headers, today)["net"] == pytest.approx(c0["net"] - 500)
        listed = client.get(f"{HB}?date_from={today}&date_to={today}", headers=ha_headers).json()
        assert f"APT-{apt.id}" not in {b["id"] for b in listed["bills"]}

    def test_canteen_sale_delete(self, client, auth_headers, seed_data, db_session):
        from app.models.canteen import CanteenSale, CanteenSaleItem
        sale = CanteenSale(hospital_id=seed_data["hospital_id"], sale_number=f"CS-AO{uuid.uuid4().hex[:6]}",
                           sale_date=datetime.now(), status="completed", payment_type="cash",
                           subtotal=80, discount_amount=0, grand_total=80, amount_paid=0.0)
        db_session.add(sale)
        db_session.flush()
        db_session.add(CanteenSaleItem(sale_id=sale.id, item_name="Meal", unit_price=80, quantity=1, line_total=80))
        db_session.commit()
        sale_id = sale.id
        today = date.today().isoformat()
        c0 = _collection(client, auth_headers, today)
        r = client.post(f"{HB}/rows/CAN-{sale.id}/payments", headers=auth_headers, json={"amount": 80})
        assert r.status_code == 200, r.text
        assert _collection(client, auth_headers, today)["net"] == pytest.approx(c0["net"] + 80)
        r = delete_with_reason(client, f"{API}/canteen-sales/{sale_id}", auth_headers)
        assert r.status_code == 200, r.text
        db_session.expire_all()
        assert db_session.query(CanteenSale).get(sale_id) is None
        assert db_session.query(ServicePayment).filter(
            ServicePayment.source_type == "canteen_sale", ServicePayment.source_id == sale_id,
        ).count() == 0
        assert _collection(client, auth_headers, today)["net"] == pytest.approx(c0["net"])
        _last_audit(db_session, "CanteenSale", sale_id)


# ---------------------------------------------------------------------------
# Insurance receivables
# ---------------------------------------------------------------------------

class TestInsurance:
    def _receivable(self, client, headers, seed, db, when):
        from test_insurance_receivables import _admission, _final_bill
        adm = _admission(db, seed, when, insurance_provider=f"Ins-{uuid.uuid4().hex[:5]}", payer_type="tpa",
                         scheme_approval_status="approved", scheme_approval_amount=5000)
        bill = _final_bill(db, seed, adm, when, 9000, 5000, "APR-AO")
        db.commit()
        rows = client.get(f"{HB}/insurance-receivables?status=all", headers=headers).json()["rows"]
        rec = next(r for r in rows if r["bill_id"] == bill.id)
        return rec["id"], bill

    def test_receipt_edit_delete_and_receivable(self, client, auth_headers, ha_headers, seed_data, db_session):
        rec_id, _bill = self._receivable(client, auth_headers, seed_data, db_session, datetime(2014, 3, 3, 10))
        r = client.post(f"{HB}/insurance-receivables/{rec_id}/receipts", headers=auth_headers,
                        json={"amount": 2000, "payment_method": "neft", "payment_date": "2014-03-10"})
        assert r.status_code == 201, r.text
        receipt_id = db_session.query(InsuranceReceipt).filter(InsuranceReceipt.receivable_id == rec_id).one().id
        d1, d2 = "2014-03-10", "2014-03-11"
        c1 = _collection(client, auth_headers, d1, module="inpatient")
        c2 = _collection(client, auth_headers, d2, module="inpatient")

        r = client.put(f"{API}/insurance-receipts/{receipt_id}", headers=ha_headers,
                       json={"reason": "Insurer paid all next day", "amount": 5000, "payment_date": d2})
        assert r.status_code == 200, r.text
        assert r.json()["receivable_status"] == "received"
        assert _collection(client, auth_headers, d1, module="inpatient")["net"] == pytest.approx(c1["net"] - 2000)
        assert _collection(client, auth_headers, d2, module="inpatient")["by_method"].get("insurance", 0) == \
            pytest.approx(c2["by_method"].get("insurance", 0) + 5000)
        _last_audit(db_session, "InsuranceReceipt", receipt_id)

        r = delete_with_reason(client, f"{API}/insurance-receipts/{receipt_id}", ha_headers)
        assert r.status_code == 200, r.text
        assert r.json()["receivable_status"] == "pending"
        assert _collection(client, auth_headers, d2, module="inpatient")["net"] == pytest.approx(c2["net"])
        db_session.expire_all()
        assert db_session.query(InsuranceReceipt).get(receipt_id) is None

        r = client.put(f"{API}/insurance-receivables/{rec_id}", headers=auth_headers,
                       json={"reason": "Approval revised", "approved_amount": 4500, "payer_name": "New TPA"})
        assert r.status_code == 200, r.text
        assert r.json()["approved_amount"] == 4500 and r.json()["payer_name"] == "New TPA"
        _last_audit(db_session, "InsuranceReceivable", rec_id)

    def test_receivable_delete_removes_receipts(self, client, auth_headers, seed_data, db_session):
        rec_id, bill = self._receivable(client, auth_headers, seed_data, db_session, datetime(2014, 4, 4, 10))
        client.post(f"{HB}/insurance-receivables/{rec_id}/receipts", headers=auth_headers,
                    json={"amount": 1000, "payment_method": "neft", "payment_date": "2014-04-12"})
        c0 = _collection(client, auth_headers, "2014-04-12", module="inpatient")
        r = delete_with_reason(client, f"{API}/insurance-receivables/{rec_id}", auth_headers)
        assert r.status_code == 200, r.text
        assert r.json()["receipts_deleted"] == 1
        db_session.expire_all()
        assert db_session.query(InsuranceReceivable).get(rec_id) is None
        assert db_session.query(InsuranceReceipt).filter(InsuranceReceipt.receivable_id == rec_id).count() == 0
        assert _collection(client, auth_headers, "2014-04-12", module="inpatient")["net"] == \
            pytest.approx(c0["net"] - 1000)
        _last_audit(db_session, "InsuranceReceivable", rec_id)


    def test_receivable_delete_sticks_and_moves_amount_to_patient(
            self, client, auth_headers, ha_headers, seed_data, db_session):
        from app.models.inpatient import Admission, AdmissionDeposit, AdmissionSchemeApproval
        rec_id, bill = self._receivable(client, auth_headers, seed_data, db_session, datetime(2014, 5, 5, 10))
        bill_id, adm_id = bill.id, bill.reference_id
        db_session.add(AdmissionSchemeApproval(
            admission_id=adm_id, amount=5000, approval_reference="APR-AO", status="approved",
            created_by_id=seed_data["admin_user_id"], hospital_id=seed_data["hospital_id"],
        ))
        # Patient paid exactly their 4000 portion.
        db_session.add(AdmissionDeposit(
            admission_id=adm_id, deposit_number=f"DEP-AO-{uuid.uuid4().hex[:8]}", amount=4000,
            deposit_type="initial", payment_method="cash", received_by_id=seed_data["admin_user_id"],
            received_at=datetime(2014, 5, 5, 11), hospital_id=seed_data["hospital_id"],
        ))
        db_session.commit()

        r = delete_with_reason(client, f"{API}/insurance-receivables/{rec_id}", ha_headers,
                               reason="Insurer rejected the claim")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["cleared_payer_share"] == pytest.approx(5000)
        assert body["bill_status"] == "partial"
        assert body["patient_balance_due"] == pytest.approx(5000)

        # Reloading the page runs the sync_missing backfill: it must not come back.
        rows = client.get(f"{HB}/insurance-receivables?status=all", headers=auth_headers).json()["rows"]
        assert not [row for row in rows if row["bill_id"] == bill_id]
        db_session.expire_all()
        assert db_session.query(InsuranceReceivable).filter(InsuranceReceivable.bill_id == bill_id).count() == 0
        b = db_session.query(Bill).get(bill_id)
        assert float(b.payer_share_amount) == 0 and b.payer_approval_ref is None
        assert b.status == "partial"
        assert db_session.query(AdmissionSchemeApproval).filter(
            AdmissionSchemeApproval.admission_id == adm_id, AdmissionSchemeApproval.status == "approved",
        ).count() == 0
        assert db_session.query(Admission).get(adm_id).scheme_approval_amount is None

        bal = client.get(f"/api/inpatient/admissions/{adm_id}/balance", headers=auth_headers)
        assert bal.status_code == 200, bal.text
        assert bal.json()["payer_share"] == pytest.approx(0)
        assert bal.json()["patient_due"] == pytest.approx(5000)

        _row, details = _last_audit(db_session, "InsuranceReceivable", rec_id)
        assert details["cleared_claim"]["cleared_payer_share"] == pytest.approx(5000)
        assert details["cleared_claim"]["voided_scheme_approvals"][0]["amount"] == pytest.approx(5000)
        assert details["reason"] == "Insurer rejected the claim"

    def test_approved_amount_edit_syncs_bill_share(self, client, auth_headers, seed_data, db_session):
        from app.models.inpatient import AdmissionDeposit
        rec_id, bill = self._receivable(client, auth_headers, seed_data, db_session, datetime(2014, 6, 6, 10))
        bill_id = bill.id
        db_session.add(AdmissionDeposit(
            admission_id=bill.reference_id, deposit_number=f"DEP-AO-{uuid.uuid4().hex[:8]}", amount=4000,
            deposit_type="initial", payment_method="cash", received_by_id=seed_data["admin_user_id"],
            received_at=datetime(2014, 6, 6, 11), hospital_id=seed_data["hospital_id"],
        ))
        db_session.commit()

        url = f"{API}/insurance-receivables/{rec_id}"
        assert client.put(url, headers=auth_headers, json={"reason": "x too", "approved_amount": 9500}).status_code == 400
        assert client.put(url, headers=auth_headers, json={"reason": "zero it", "approved_amount": 0}).status_code == 400

        r = client.put(url, headers=auth_headers, json={"reason": "Insurer cut approval", "approved_amount": 4500})
        assert r.status_code == 200, r.text
        assert r.json()["approved_amount"] == 4500
        assert r.json()["bill_payer_share_amount"] == 4500
        assert r.json()["bill_status"] == "partial"  # patient portion 4500, deposits 4000
        db_session.expire_all()
        assert float(db_session.query(Bill).get(bill_id).payer_share_amount) == 4500
        rows = client.get(f"{HB}/insurance-receivables?status=all", headers=auth_headers).json()["rows"]
        mine = [row for row in rows if row["bill_id"] == bill_id]
        assert len(mine) == 1 and mine[0]["approved_amount"] == 4500
        _row, details = _last_audit(db_session, "InsuranceReceivable", rec_id)
        assert details["bill_payer_share_before"] == 5000 and details["bill_payer_share_after"] == 4500

        r = client.put(url, headers=auth_headers, json={"reason": "Restored", "approved_amount": 5000})
        assert r.status_code == 200 and r.json()["bill_status"] == "paid"


# ---------------------------------------------------------------------------
# Front-desk expenses
# ---------------------------------------------------------------------------

class TestExpenses:
    def _expense(self, client, headers, day, amount, category):
        r = client.post(f"/api/hospital/front-desk-expenses", headers=headers, json={
            "expense_date": day, "amount": amount, "category": category,
            "description": "Courier", "payment_method": "cash",
        })
        assert r.status_code == 200, r.text
        return r.json()

    def test_edit_and_delete_expense_moves_daily_net(self, client, auth_headers, ha_headers, db_session):
        from app.models.expense import FrontDeskExpense
        d1, d2 = _day(50), _day(51)
        e0_1 = _collection(client, auth_headers, d1)
        e0_2 = _collection(client, auth_headers, d2)
        exp = self._expense(client, auth_headers, d1, 120, f"Courier-{uuid.uuid4().hex[:4]}")
        assert _collection(client, auth_headers, d1)["expenses"] == pytest.approx(e0_1["expenses"] + 120)

        r = client.put(f"{API}/expenses/{exp['id']}", headers=ha_headers, json={
            "reason": "Wrong day and amount", "amount": 90, "expense_date": d2, "payment_method": "upi",
        })
        assert r.status_code == 200, r.text
        assert r.json()["amount"] == 90
        a1 = _collection(client, auth_headers, d1)
        a2 = _collection(client, auth_headers, d2)
        assert a1["expenses"] == pytest.approx(e0_1["expenses"])
        assert a2["expenses"] == pytest.approx(e0_2["expenses"] + 90)
        assert a2["after"] == pytest.approx(e0_2["after"] - 90)
        dash = _dashboard(client, auth_headers, d2)
        assert dash["expenses"] == pytest.approx(a2["expenses"])
        _last_audit(db_session, "FrontDeskExpense", exp["id"])

        r = delete_with_reason(client, f"{API}/expenses/{exp['id']}", ha_headers)
        assert r.status_code == 200, r.text
        db_session.expire_all()
        assert db_session.query(FrontDeskExpense).get(exp["id"]) is None
        assert _collection(client, auth_headers, d2)["expenses"] == pytest.approx(e0_2["expenses"])
        _last_audit(db_session, "FrontDeskExpense", exp["id"])

    def test_restore_voided_expense(self, client, auth_headers, db_session):
        d = _day(52)
        exp = self._expense(client, auth_headers, d, 70, f"Misc-{uuid.uuid4().hex[:4]}")
        client.post(f"/api/hospital/front-desk-expenses/{exp['id']}/void", headers=auth_headers,
                    json={"reason": "oops removed"})
        e0 = _collection(client, auth_headers, d)
        r = client.put(f"{API}/expenses/{exp['id']}", headers=auth_headers,
                       json={"reason": "Removed by mistake", "restore": True})
        assert r.status_code == 200, r.text
        assert r.json()["voided_at"] is None
        assert _collection(client, auth_headers, d)["expenses"] == pytest.approx(e0["expenses"] + 70)

    def test_category_rename_and_delete(self, client, auth_headers, db_session):
        from app.models.expense import FrontDeskExpense, FrontDeskExpenseCategory
        name = f"Stationery-{uuid.uuid4().hex[:4]}"
        exp = self._expense(client, auth_headers, _day(53), 40, name)
        cat_id = exp["category_id"]
        other = self._expense(client, auth_headers, _day(53), 10, f"Other-{uuid.uuid4().hex[:4]}")

        clash = client.put(f"{API}/expense-categories/{cat_id}", headers=auth_headers,
                           json={"reason": "rename", "name": other["category"]})
        assert clash.status_code == 409
        new_name = f"Office {uuid.uuid4().hex[:4]}"
        r = client.put(f"{API}/expense-categories/{cat_id}", headers=auth_headers,
                       json={"reason": "Better name", "name": new_name})
        assert r.status_code == 200, r.text
        assert r.json()["expenses_renamed"] == 1
        db_session.expire_all()
        assert db_session.query(FrontDeskExpense).get(exp["id"]).category == new_name
        _last_audit(db_session, "FrontDeskExpenseCategory", cat_id)

        r = delete_with_reason(client, f"{API}/expense-categories/{cat_id}", auth_headers)
        assert r.status_code == 200, r.text
        db_session.expire_all()
        assert db_session.query(FrontDeskExpenseCategory).get(cat_id) is None
        row = db_session.query(FrontDeskExpense).get(exp["id"])
        assert row.category_id is None and row.category == new_name
        _last_audit(db_session, "FrontDeskExpenseCategory", cat_id)


# ---------------------------------------------------------------------------
# Admission bills: only catch-up stays are handled by the billing override
# ---------------------------------------------------------------------------

class TestAdmissionScope:
    def test_regular_admission_bill_rejected(self, client, auth_headers, seed_data, db_session):
        from test_insurance_receivables import _admission, _final_bill
        adm = _admission(db_session, seed_data, datetime(2013, 5, 5, 9))
        bill = _final_bill(db_session, seed_data, adm, datetime(2013, 5, 6, 9), 5000, 0, None)
        db_session.commit()
        assert client.put(f"{API}/bills/{bill.id}", headers=auth_headers,
                          json={"reason": "try edit", "notes": "x"}).status_code == 400
        assert delete_with_reason(client, f"{API}/bills/{bill.id}", auth_headers).status_code == 400

    def test_catch_up_admission_bill_delete_releases_and_edit(self, client, auth_headers, seed_data, db_session):
        from test_insurance_receivables import _admission, _final_bill
        from app.models.inpatient import AdmissionAncillaryCharge, AncillaryServiceCatalog
        adm = _admission(db_session, seed_data, datetime(2013, 6, 5, 9), is_catch_up=True)
        bill = _final_bill(db_session, seed_data, adm, datetime(2013, 6, 6, 9), 2000, 0, None)
        svc = AncillaryServiceCatalog(hospital_id=seed_data["hospital_id"], service_name="Dressing",
                                      category="other", default_charge=2000)
        db_session.add(svc)
        db_session.flush()
        charge = AdmissionAncillaryCharge(
            admission_id=adm.id, service_id=svc.id, quantity=1, unit_price=2000, total_amount=2000,
            billed=True, bill_id=bill.id, hospital_id=seed_data["hospital_id"], created_by_id=seed_data["admin_user_id"],
        )
        db_session.add(charge)
        # A real (non catch-up) deposit keeps the admission when its bill goes.
        from app.models.inpatient import AdmissionDeposit
        db_session.add(AdmissionDeposit(
            admission_id=adm.id, deposit_number=f"DEP-AO-{uuid.uuid4().hex[:8]}", amount=300,
            deposit_type="initial", payment_method="cash", received_by_id=seed_data["admin_user_id"],
            received_at=datetime(2013, 6, 6, 10), hospital_id=seed_data["hospital_id"],
        ))
        db_session.commit()
        charge_id = charge.id
        bill_id = bill.id
        r = client.put(f"{API}/bills/{bill_id}", headers=auth_headers,
                       json={"reason": "Catch-up fix", "discount_amount": 100})
        assert r.status_code == 200, r.text
        assert r.json()["total_amount"] == 1900
        r = delete_with_reason(client, f"{API}/bills/{bill_id}", auth_headers)
        assert r.status_code == 200, r.text
        db_session.expire_all()
        assert db_session.query(Bill).get(bill_id) is None
        c = db_session.query(AdmissionAncillaryCharge).get(charge_id)
        assert c.bill_id is None and c.billed is False
        assert r.json()["catch_up_stay"]["admission_deleted"] is False
        from app.models.inpatient import Admission
        assert db_session.query(Admission).get(adm.id) is not None


def _fresh_patient(db, seed):
    from app.models.patient import Patient
    p = Patient(
        patient_id=str(uuid.uuid4()), first_name="CU", last_name=f"Stay{uuid.uuid4().hex[:5]}",
        date_of_birth=date(1980, 1, 1), gender="female", primary_phone="9000002222",
        hospital_id=seed["hospital_id"],
    )
    db.add(p)
    db.commit()
    return p.id


def _catch_up_stay(client, headers, seed, db, day_off, visit_charge=700, deposits=None):
    room = client.post("/api/inpatient/rooms", headers=headers, json={
        "room_number": f"AO-CU-{uuid.uuid4().hex[:6]}", "room_type": "general", "floor": "1",
        "department": "General Ward", "bed_count": 1, "room_charge_per_day": 1000.0,
    })
    assert room.status_code == 201, room.text
    day = date.today() - timedelta(days=day_off)
    admit = datetime.combine(day - timedelta(days=2), datetime.min.time()) + timedelta(hours=9)
    discharge = datetime.combine(day, datetime.min.time()) + timedelta(hours=11)
    r = client.post("/api/admin/catch-up/inpatient-stay", headers=headers, json={
        "patient_id": _fresh_patient(db, seed),
        "admitting_doctor_id": seed["doctor_user_id"],
        "room_id": room.json()["id"],
        "admission_date": admit.isoformat(),
        "discharge_date": discharge.isoformat(),
        "service_date": day.isoformat(),
        "payment_date": day.isoformat(),
        "visits": [{"visit_type": "doctor_visit", "visitor_id": seed["doctor_user_id"],
                    "visit_datetime": (admit + timedelta(days=1)).isoformat(), "charge_amount": visit_charge}],
        "ancillary": [], "canteen_orders": [], "pharmacy_lines": [],
        "deposits": deposits or [],
    })
    assert r.status_code == 200, r.text
    return r.json(), day.isoformat()


class TestCatchUpStayDelete:
    def test_stay_bill_delete_removes_deposits_and_admission(self, client, auth_headers, seed_data, db_session):
        from app.models.inpatient import Admission, AdmissionDeposit, PatientVisit
        day = _day(27)
        c0 = _collection(client, auth_headers, day)
        stay, day = _catch_up_stay(client, auth_headers, seed_data, db_session, 27, deposits=[
            {"amount": 1000, "deposit_type": "initial", "payment_method": "upi"},
        ])
        total = float(stay["total"])
        c1 = _collection(client, auth_headers, day)
        assert c1["net"] == pytest.approx(c0["net"] + total)
        adm_id, bill_id = stay["admission_id"], stay["bill_id"]
        deps = db_session.query(AdmissionDeposit).filter(AdmissionDeposit.admission_id == adm_id).all()
        assert len(deps) == 2 and all(d.deposit_number.startswith("DEP-CU-") for d in deps)

        r = delete_with_reason(client, f"{API}/bills/{bill_id}", auth_headers, reason="Duplicate catch-up stay")
        assert r.status_code == 200, r.text
        info = r.json()["catch_up_stay"]
        assert info["admission_deleted"] is True
        assert sum(d["amount"] for d in info["deposits_deleted"]) == pytest.approx(total)
        db_session.expire_all()
        assert db_session.query(Bill).get(bill_id) is None
        assert db_session.query(AdmissionDeposit).filter(AdmissionDeposit.admission_id == adm_id).count() == 0
        assert db_session.query(Admission).get(adm_id) is None
        assert db_session.query(PatientVisit).filter(PatientVisit.admission_id == adm_id).count() == 0
        c2 = _collection(client, auth_headers, day)
        assert c2["net"] == pytest.approx(c0["net"])
        _row, details = _last_audit(db_session, "Bill", bill_id)
        assert details["catch_up_stay"]["admission_deleted"] is True
        assert len(details["catch_up_stay"]["deposits_deleted"]) == 2

    def test_append_charges_then_delete(self, client, auth_headers, seed_data, db_session):
        from app.models.inpatient import Admission, AdmissionDeposit, AncillaryServiceCatalog
        day = _day(24)
        append_day = _day(23)
        c0 = _collection(client, auth_headers, day)
        a0 = _collection(client, auth_headers, append_day)
        stay, day = _catch_up_stay(client, auth_headers, seed_data, db_session, 24)
        adm_id, old_bill_id = stay["admission_id"], stay["bill_id"]
        svc = AncillaryServiceCatalog(hospital_id=seed_data["hospital_id"], service_name="AO Append",
                                      category="consumable", default_charge=250.0, is_active=True)
        db_session.add(svc)
        db_session.commit()
        r = client.post(f"/api/admin/catch-up/inpatient/{adm_id}/append-charges", headers=auth_headers, json={
            "service_date": append_day, "payment_date": append_day, "reason": "Forgot dressing",
            "ancillary": [{"service_id": svc.id, "quantity": 1, "unit_price": 250.0}],
        })
        assert r.status_code == 200, r.text
        new_bill_id, new_total = r.json()["bill_id"], float(r.json()["total"])
        both = _collection(client, auth_headers, day)["net"] - c0["net"] + \
            _collection(client, auth_headers, append_day)["net"] - a0["net"]
        assert both == pytest.approx(new_total)

        # Deleting the cancelled earlier bill keeps the deposits the live bill relies on.
        r = delete_with_reason(client, f"{API}/bills/{old_bill_id}", auth_headers, reason="Old cancelled copy")
        assert r.status_code == 200, r.text
        assert r.json()["catch_up_stay"]["deposits_deleted"] == []
        assert r.json()["catch_up_stay"]["admission_deleted"] is False
        db_session.expire_all()
        assert db_session.query(AdmissionDeposit).filter(AdmissionDeposit.admission_id == adm_id).count() == 2
        assert db_session.query(Bill).get(new_bill_id).status == "paid"

        r = delete_with_reason(client, f"{API}/bills/{new_bill_id}", auth_headers, reason="Whole stay was a test")
        assert r.status_code == 200, r.text
        assert r.json()["catch_up_stay"]["admission_deleted"] is True
        db_session.expire_all()
        assert db_session.query(AdmissionDeposit).filter(AdmissionDeposit.admission_id == adm_id).count() == 0
        assert db_session.query(Admission).get(adm_id) is None
        assert _collection(client, auth_headers, day)["net"] == pytest.approx(c0["net"])
        assert _collection(client, auth_headers, append_day)["net"] == pytest.approx(a0["net"])

    def test_delete_live_bill_with_cancelled_sibling_deletes_admission(
            self, client, ha_headers, seed_data, db_session):
        from app.models.inpatient import Admission, AdmissionDeposit, AncillaryServiceCatalog
        day = _day(21)
        c0 = _collection(client, ha_headers, day)
        stay, day = _catch_up_stay(client, ha_headers, seed_data, db_session, 21)
        adm_id, old_bill_id = stay["admission_id"], stay["bill_id"]
        svc = AncillaryServiceCatalog(hospital_id=seed_data["hospital_id"], service_name="AO Append 2",
                                      category="consumable", default_charge=90.0, is_active=True)
        db_session.add(svc)
        db_session.commit()
        r = client.post(f"/api/admin/catch-up/inpatient/{adm_id}/append-charges", headers=ha_headers, json={
            "service_date": day, "payment_date": day,
            "ancillary": [{"service_id": svc.id, "quantity": 1, "unit_price": 90.0}],
        })
        assert r.status_code == 200, r.text
        new_bill_id = r.json()["bill_id"]
        r = delete_with_reason(client, f"{API}/bills/{new_bill_id}", ha_headers)
        assert r.status_code == 200, r.text
        assert r.json()["catch_up_stay"]["admission_deleted"] is True
        db_session.expire_all()
        assert db_session.query(Bill).get(old_bill_id) is None
        assert db_session.query(Admission).get(adm_id) is None
        assert db_session.query(AdmissionDeposit).filter(AdmissionDeposit.admission_id == adm_id).count() == 0
        assert _collection(client, ha_headers, day)["net"] == pytest.approx(c0["net"])
