"""Admin (super_admin / hospital_admin) edit + hard-delete overrides for
inpatient money records — /api/admin-override/inpatient/...

Every endpoint: success, 403 non-admin, 422 missing/blank reason, 404 unknown
id, DB really changed/gone, audit row (category admin_override + reason),
bill recalculation and day-wise collection before/after.
"""
import json
import uuid
from datetime import date

import pytest

from app.models.audit import AuditLog
from app.models.billing import Bill, BillItem, InsuranceReceivable, Payment
from app.models.inpatient import (
    Admission,
    AdmissionAncillaryCharge,
    AdmissionDeposit,
    AdmissionPackage,
    AdmissionSchemeApproval,
    BillSplit,
    InsurancePreAuth,
    InsurancePreAuthExpansion,
)
from app.models.patient import Patient
from app.utils.time import system_now
from tests.admin_override_helpers import delete_with_reason, hospital_admin_headers, non_admin_headers

API = "/api/inpatient"
AO = "/api/admin-override/inpatient"
TODAY = system_now().date().isoformat()

ENDPOINTS = [
    "deposits", "refunds", "bills", "bill-payments", "ancillary-charges",
    "scheme-approvals", "bill-splits", "preauth", "preauth-expansions", "admission-packages",
]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def ha_headers(TestSessionLocal, seed_data):
    return hospital_admin_headers(TestSessionLocal, seed_data)


@pytest.fixture(scope="module")
def na_headers(TestSessionLocal, seed_data):
    return non_admin_headers(TestSessionLocal, seed_data)


def _new_patient(TestSessionLocal, seed_data) -> int:
    s = TestSessionLocal()
    try:
        p = Patient(
            patient_id=str(uuid.uuid4()),
            first_name="Override",
            last_name=f"Fin{uuid.uuid4().hex[:6]}",
            date_of_birth=date(1985, 5, 5),
            gender="female",
            primary_phone="9" + uuid.uuid4().int.__str__()[:9],
            hospital_id=seed_data["hospital_id"],
        )
        s.add(p)
        s.commit()
        return p.id
    finally:
        s.close()


def _admit(client, h, TestSessionLocal, seed_data, rate=500.0):
    pid = _new_patient(TestSessionLocal, seed_data)
    room = client.post(f"{API}/rooms", json={
        "room_number": f"AOF-{uuid.uuid4().hex[:8]}", "room_type": "general",
        "bed_count": 1, "room_charge_per_day": rate,
    }, headers=h)
    assert room.status_code == 201, room.text
    adm = client.post(f"{API}/admissions", json={
        "patient_id": pid, "admitting_doctor_id": seed_data["doctor_user_id"],
        "room_id": room.json()["id"], "admission_type": "elective",
        "admission_reason": "admin override finance test", "condition_on_admission": "stable",
    }, headers=h)
    assert adm.status_code == 201, adm.text
    return adm.json()["id"], pid


def _deposit(client, h, adm_id, amount, method="cash"):
    r = client.post(f"{API}/admissions/{adm_id}/deposits",
                    json={"amount": amount, "payment_method": method, "deposit_type": "topup"}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["id"]


_svc = {}


def _service(client, h):
    if "id" not in _svc:
        r = client.post(f"{API}/ancillary-services", json={
            "service_name": "AOF Oxygen", "category": "oxygen", "default_charge": 500.0,
        }, headers=h)
        assert r.status_code == 201, r.text
        _svc["id"] = r.json()["id"]
    return _svc["id"]


def _charge(client, h, adm_id, qty=2, price=500.0):
    r = client.post(f"{API}/admissions/{adm_id}/ancillary-charges", json={
        "service_id": _service(client, h), "quantity": qty, "unit_price": price,
    }, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _finalize(client, h, adm_id, **body):
    r = client.post(f"{API}/admissions/{adm_id}/bill/finalize", json=body or None, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _get(TestSessionLocal, model, row_id):
    s = TestSessionLocal()
    try:
        return s.query(model).filter(model.id == row_id).first()
    finally:
        s.close()


def _bill_lines(TestSessionLocal, bill_id):
    s = TestSessionLocal()
    try:
        return s.query(BillItem).filter(BillItem.bill_id == bill_id).order_by(BillItem.id).all()
    finally:
        s.close()


def _assert_audit(TestSessionLocal, action, resource_type, resource_id, reason):
    s = TestSessionLocal()
    try:
        row = s.query(AuditLog).filter(
            AuditLog.action == action,
            AuditLog.resource_type == resource_type,
            AuditLog.resource_id == str(resource_id),
        ).order_by(AuditLog.id.desc()).first()
    finally:
        s.close()
    assert row is not None, f"no audit row for {action} {resource_type} #{resource_id}"
    assert row.category == "admin_override"
    assert json.loads(row.details)["reason"] == reason
    return json.loads(row.details)


def _collection(client, h, patient_id, day=TODAY):
    r = client.get("/api/hospital/billing/reports/daily-collection",
                   params={"date_from": day, "date_to": day, "patient_id": patient_id}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    by_method = {}
    for row in body["rows"]:
        for k, v in row["by_method"].items():
            by_method[k] = round(by_method.get(k, 0) + v, 2)
    return body["totals"]["net_collected"], by_method


def _balance(client, h, adm_id):
    r = client.get(f"{API}/admissions/{adm_id}/balance", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _bills(client, h, adm_id):
    r = client.get(f"{API}/admissions/{adm_id}/bills", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _put(client, url, h, reason="Admin correction", **fields):
    return client.put(url, json={"reason": reason, **fields}, headers=h)


# ---------------------------------------------------------------------------
# Generic guards for every endpoint
# ---------------------------------------------------------------------------
class TestGuards:
    @pytest.mark.parametrize("entity", ENDPOINTS)
    def test_non_admin_forbidden(self, client, na_headers, entity):
        r = client.put(f"{AO}/{entity}/1", json={"reason": "not allowed"}, headers=na_headers)
        assert r.status_code == 403, r.text
        r = delete_with_reason(client, f"{AO}/{entity}/1", na_headers)
        assert r.status_code == 403, r.text

    @pytest.mark.parametrize("entity", ENDPOINTS)
    def test_reason_required(self, client, auth_headers, entity):
        url = f"{AO}/{entity}/99999999"
        assert client.put(url, json={}, headers=auth_headers).status_code == 422
        assert client.put(url, json={"reason": "   "}, headers=auth_headers).status_code == 422
        assert client.request("DELETE", url, json={}, headers=auth_headers).status_code == 422
        assert client.request("DELETE", url, json={"reason": " x "}, headers=auth_headers).status_code == 422
        assert client.request("DELETE", url, headers=auth_headers).status_code == 422

    @pytest.mark.parametrize("entity", ENDPOINTS)
    def test_unknown_id_404(self, client, auth_headers, ha_headers, entity):
        url = f"{AO}/{entity}/99999999"
        assert client.put(url, json={"reason": "fix it"}, headers=auth_headers).status_code == 404
        assert delete_with_reason(client, url, ha_headers).status_code == 404

    def test_unknown_field_rejected(self, client, auth_headers):
        r = client.put(f"{AO}/deposits/1", json={"reason": "fix", "bogus": 1}, headers=auth_headers)
        assert r.status_code == 422


# ---------------------------------------------------------------------------
# Deposits
# ---------------------------------------------------------------------------
class TestDeposits:
    def test_edit_and_delete_deposit_moves_collection(self, client, auth_headers, ha_headers,
                                                      TestSessionLocal, seed_data):
        adm_id, pid = _admit(client, auth_headers, TestSessionLocal, seed_data)
        d1 = _deposit(client, auth_headers, adm_id, 1000, "cash")
        d2 = _deposit(client, auth_headers, adm_id, 500, "upi")
        net, by = _collection(client, auth_headers, pid)
        assert net == 1500 and by.get("cash") == 1000 and by.get("upi") == 500
        old_day = "2026-01-05"
        assert _collection(client, auth_headers, pid, old_day)[0] == 0

        # hospital_admin: amount + method + backdate (no 24h limit applies)
        r = _put(client, f"{AO}/deposits/{d1}", ha_headers, reason="Wrong amount keyed",
                 amount=800, payment_method="card", received_at=f"{old_day}T10:00:00", reference_number="REF-X")
        assert r.status_code == 200, r.text
        assert r.json()["balance"]["cash_deposits"] == 1300
        row = _get(TestSessionLocal, AdmissionDeposit, d1)
        assert row.amount == 800 and row.payment_method == "card" and row.reference_number == "REF-X"
        assert row.received_at.date().isoformat() == old_day
        det = _assert_audit(TestSessionLocal, "admin_edit", "AdmissionDeposit", d1, "Wrong amount keyed")
        assert det["before"]["amount"] == 1000 and det["after"]["amount"] == 800

        net, by = _collection(client, auth_headers, pid)
        assert net == 500 and "cash" not in by
        net_old, by_old = _collection(client, auth_headers, pid, old_day)
        assert net_old == 800 and by_old == {"card": 800}

        # super_admin hard delete of an old (>24h) deposit
        r = delete_with_reason(client, f"{AO}/deposits/{d1}", auth_headers, "Duplicate entry")
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, AdmissionDeposit, d1) is None
        _assert_audit(TestSessionLocal, "admin_delete", "AdmissionDeposit", d1, "Duplicate entry")
        assert _collection(client, auth_headers, pid, old_day)[0] == 0

        r = delete_with_reason(client, f"{AO}/deposits/{d2}", ha_headers, "Bounced UPI")
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, AdmissionDeposit, d2) is None
        assert _collection(client, auth_headers, pid)[0] == 0
        assert _balance(client, auth_headers, adm_id)["cash_deposits"] == 0

    def test_deposit_change_recalculates_bill_status(self, client, auth_headers, TestSessionLocal, seed_data):
        adm_id, _ = _admit(client, auth_headers, TestSessionLocal, seed_data)
        fin = _finalize(client, auth_headers, adm_id)
        total = fin["total_amount"]
        d = _deposit(client, auth_headers, adm_id, total, "cash")
        assert _get(TestSessionLocal, Bill, fin["bill_id"]).status == "paid"
        r = _put(client, f"{AO}/deposits/{d}", auth_headers, amount=round(total / 2, 2))
        assert r.status_code == 200
        assert _get(TestSessionLocal, Bill, fin["bill_id"]).status == "partial"
        assert delete_with_reason(client, f"{AO}/deposits/{d}", auth_headers).status_code == 200
        assert _get(TestSessionLocal, Bill, fin["bill_id"]).status == "pending"
        assert _balance(client, auth_headers, adm_id)["patient_due"] == total

    def test_refund_ids_not_reachable_via_deposits(self, client, auth_headers, TestSessionLocal, seed_data):
        adm_id, _ = _admit(client, auth_headers, TestSessionLocal, seed_data)
        d = _deposit(client, auth_headers, adm_id, 2000)
        rf = client.post(f"{API}/admissions/{adm_id}/refund", json={"amount": 100}, headers=auth_headers)
        assert rf.status_code == 201, rf.text
        assert _put(client, f"{AO}/deposits/{rf.json()['id']}", auth_headers).status_code == 404
        assert _put(client, f"{AO}/refunds/{d}", auth_headers).status_code == 404


# ---------------------------------------------------------------------------
# Refunds
# ---------------------------------------------------------------------------
class TestRefunds:
    def test_edit_and_delete_refund(self, client, auth_headers, ha_headers, TestSessionLocal, seed_data):
        adm_id, pid = _admit(client, auth_headers, TestSessionLocal, seed_data)
        _deposit(client, auth_headers, adm_id, 2000, "cash")
        rf = client.post(f"{API}/admissions/{adm_id}/refund",
                         json={"amount": 500, "payment_method": "cash"}, headers=auth_headers)
        assert rf.status_code == 201, rf.text
        rid = rf.json()["id"]
        assert _collection(client, auth_headers, pid)[0] == 1500

        r = _put(client, f"{AO}/refunds/{rid}", ha_headers, reason="Refund was 300", amount=300)
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, AdmissionDeposit, rid).amount == 300
        assert _get(TestSessionLocal, AdmissionDeposit, rid).deposit_type == "refund"
        assert _collection(client, auth_headers, pid)[0] == 1700
        assert r.json()["balance"]["cash_deposits"] == 1700
        _assert_audit(TestSessionLocal, "admin_edit", "AdmissionRefund", rid, "Refund was 300")

        r = delete_with_reason(client, f"{AO}/refunds/{rid}", auth_headers, "Refund never paid out")
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, AdmissionDeposit, rid) is None
        assert _collection(client, auth_headers, pid)[0] == 2000
        _assert_audit(TestSessionLocal, "admin_delete", "AdmissionRefund", rid, "Refund never paid out")


# ---------------------------------------------------------------------------
# Admission bills
# ---------------------------------------------------------------------------
class TestBills:
    def test_edit_final_bill_recalculates(self, client, auth_headers, ha_headers, TestSessionLocal, seed_data):
        adm_id, _ = _admit(client, auth_headers, TestSessionLocal, seed_data)
        _charge(client, auth_headers, adm_id, qty=2, price=500)
        fin = _finalize(client, auth_headers, adm_id, discount_type="flat", discount_value=100, tax_percentage=10)
        bill_id = fin["bill_id"]
        sub = fin["subtotal"]
        assert fin["discount_amount"] == 100
        assert fin["total_amount"] == round((sub - 100) * 1.1, 2)
        _deposit(client, auth_headers, adm_id, fin["total_amount"])
        assert _get(TestSessionLocal, Bill, bill_id).status == "paid"  # settled bill

        lines = _bill_lines(TestSessionLocal, bill_id)
        anc = next(l for l in lines if l.item_type == "ancillary")
        r = _put(client, f"{AO}/bills/{bill_id}", ha_headers, reason="Agreed concession",
                 discount_percentage=50, tax_percentage=0, notes="Revised",
                 items=[{"id": anc.id, "unit_price": 250}])
        assert r.status_code == 200, r.text
        new_sub = round(sub - 1000 + 500, 2)
        b = _get(TestSessionLocal, Bill, bill_id)
        assert b.subtotal == new_sub
        assert b.discount_amount == round(new_sub * 0.5, 2)
        assert b.tax_amount == 0
        assert b.total_amount == round(new_sub - b.discount_amount, 2)
        assert b.notes == "Revised"
        line = _get(TestSessionLocal, BillItem, anc.id)
        assert line.unit_price == 250 and line.total_price == 500
        bal = r.json()["balance"]
        assert bal["charges"] == b.total_amount
        # Deposit now exceeds the bill → still paid, patient has credit.
        assert b.status == "paid" and bal["balance"] > 0
        det = _assert_audit(TestSessionLocal, "admin_edit", "Bill", bill_id, "Agreed concession")
        assert det["before"]["total_amount"] == fin["total_amount"]

        # Flat discount, keep tax rate, remove a line
        room = next(l for l in lines if l.item_type == "room_charge")
        r = _put(client, f"{AO}/bills/{bill_id}", auth_headers, discount_amount=0, tax_percentage=5,
                 remove_item_ids=[room.id])
        assert r.status_code == 200, r.text
        b = _get(TestSessionLocal, Bill, bill_id)
        assert b.subtotal == 500 and b.discount_amount == 0 and b.tax_amount == 25 and b.total_amount == 525
        assert _get(TestSessionLocal, BillItem, room.id) is None

        # Line on another bill → 404; both discount kinds → 422
        assert _put(client, f"{AO}/bills/{bill_id}", auth_headers,
                    items=[{"id": 99999999, "unit_price": 1}]).status_code == 404
        assert _put(client, f"{AO}/bills/{bill_id}", auth_headers,
                    discount_amount=1, discount_percentage=1).status_code == 422

    def test_delete_final_bill_unlinks_items(self, client, auth_headers, ha_headers, TestSessionLocal, seed_data):
        adm_id, _ = _admit(client, auth_headers, TestSessionLocal, seed_data)
        cid = _charge(client, auth_headers, adm_id)
        fin = _finalize(client, auth_headers, adm_id)
        bill_id = fin["bill_id"]
        _deposit(client, auth_headers, adm_id, fin["total_amount"])
        assert _get(TestSessionLocal, AdmissionAncillaryCharge, cid).bill_id == bill_id
        assert _balance(client, auth_headers, adm_id)["final_bill_id"] == bill_id

        r = delete_with_reason(client, f"{AO}/bills/{bill_id}", ha_headers, "Bill raised on wrong patient")
        assert r.status_code == 200, r.text
        assert r.json()["released"]["admission_ancillary_charges"] == 1
        assert _get(TestSessionLocal, Bill, bill_id) is None
        assert _bill_lines(TestSessionLocal, bill_id) == []
        c = _get(TestSessionLocal, AdmissionAncillaryCharge, cid)
        assert c.bill_id is None and c.billed is False
        assert _bills(client, auth_headers, adm_id) == []
        bal = _balance(client, auth_headers, adm_id)
        assert bal["final_bill_id"] is None and bal["billed_on_bills"] == 0
        assert bal["unbilled_charges"] >= 1000
        _assert_audit(TestSessionLocal, "admin_delete", "Bill", bill_id, "Bill raised on wrong patient")

        # Items are billable again → a new final bill can be issued.
        fin2 = _finalize(client, auth_headers, adm_id)
        assert fin2["total_amount"] == fin["total_amount"]
        assert _get(TestSessionLocal, AdmissionAncillaryCharge, cid).bill_id == fin2["bill_id"]

    def test_delete_bill_with_payments_and_receivable(self, client, auth_headers, TestSessionLocal, seed_data):
        adm_id, _ = _admit(client, auth_headers, TestSessionLocal, seed_data)
        ap = client.post(f"{API}/admissions/{adm_id}/scheme-approvals", data={"amount": "100"}, headers=auth_headers)
        assert ap.status_code == 201, ap.text
        fin = _finalize(client, auth_headers, adm_id)
        bill_id = fin["bill_id"]
        s = TestSessionLocal()
        try:
            rec = s.query(InsuranceReceivable).filter(InsuranceReceivable.bill_id == bill_id).first()
            assert rec is not None and rec.approved_amount == 100
            p = Payment(payment_number=f"PAY-AOF-{uuid.uuid4().hex[:8]}", bill_id=bill_id, amount_paid=50,
                        payment_method_name="cash", received_by_id=seed_data["admin_user_id"])
            s.add(p)
            s.commit()
            pay_id, rec_id = p.id, rec.id
        finally:
            s.close()
        r = delete_with_reason(client, f"{AO}/bills/{bill_id}", auth_headers)
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, Payment, pay_id) is None
        assert _get(TestSessionLocal, InsuranceReceivable, rec_id) is None


# ---------------------------------------------------------------------------
# Payments on admission bills
# ---------------------------------------------------------------------------
class TestBillPayments:
    def test_edit_and_delete_collect_payment(self, client, auth_headers, ha_headers, TestSessionLocal, seed_data):
        adm_id, _ = _admit(client, auth_headers, TestSessionLocal, seed_data)
        fin = _finalize(client, auth_headers, adm_id)
        bill_id, total = fin["bill_id"], fin["total_amount"]
        s = TestSessionLocal()
        try:
            p = Payment(payment_number=f"PAY-AOF-{uuid.uuid4().hex[:8]}", bill_id=bill_id, amount_paid=10,
                        payment_method_name="cash", received_by_id=seed_data["admin_user_id"])
            s.add(p)
            s.commit()
            pay_id = p.id
        finally:
            s.close()

        r = _put(client, f"{AO}/bill-payments/{pay_id}", ha_headers, reason="Full amount received",
                 amount_paid=total, transaction_reference="CASH-1")
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, Payment, pay_id).amount_paid == total
        assert _get(TestSessionLocal, Bill, bill_id).status == "paid"
        assert r.json()["balance"]["patient_due"] == 0
        _assert_audit(TestSessionLocal, "admin_edit", "Payment", pay_id, "Full amount received")

        r = delete_with_reason(client, f"{AO}/bill-payments/{pay_id}", auth_headers, "Payment never received")
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, Payment, pay_id) is None
        assert _get(TestSessionLocal, Bill, bill_id).status == "pending"
        assert _balance(client, auth_headers, adm_id)["patient_due"] == total
        _assert_audit(TestSessionLocal, "admin_delete", "Payment", pay_id, "Payment never received")


# ---------------------------------------------------------------------------
# Bill splits (+ their payments) and the day-wise collection
# ---------------------------------------------------------------------------
class TestBillSplits:
    def test_split_edit_payment_edit_and_deletes(self, client, auth_headers, ha_headers, TestSessionLocal, seed_data):
        adm_id, pid = _admit(client, auth_headers, TestSessionLocal, seed_data)
        _charge(client, auth_headers, adm_id, qty=2, price=1000)
        fin = _finalize(client, auth_headers, adm_id)
        bill_id, total = fin["bill_id"], fin["total_amount"]
        tpa = client.post(f"{API}/tpa", json={"tpa_name": f"AOF TPA {uuid.uuid4().hex[:5]}"}, headers=auth_headers)
        assert tpa.status_code == 201, tpa.text
        sp = client.post(f"{API}/bills/{bill_id}/split", json={"splits": [
            {"payer_type": "cash", "payer_name": "Patient", "amount": round(total - 1000, 2)},
            {"payer_type": "tpa", "payer_name": "TPA", "tpa_id": tpa.json()["id"], "amount": 1000},
        ]}, headers=auth_headers)
        assert sp.status_code == 200, sp.text
        cash_split = next(x for x in sp.json() if x["payer_type"] == "cash")["id"]
        tpa_split = next(x for x in sp.json() if x["payer_type"] == "tpa")["id"]
        rc = client.patch(f"{API}/bill-splits/{tpa_split}/payment", headers=auth_headers)
        assert rc.status_code == 200, rc.text
        pay_id = rc.json()["payment_id"]
        assert pay_id
        net, by = _collection(client, auth_headers, pid)
        assert net == 1000 and by.get("insurance") == 1000

        # Edit a received split (locked for normal users) → linked payment follows
        r = _put(client, f"{AO}/bill-splits/{tpa_split}", ha_headers, reason="TPA settled lower",
                 amount=700, payment_reference="UTR-1")
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, BillSplit, tpa_split).amount == 700
        p = _get(TestSessionLocal, Payment, pay_id)
        assert p.amount_paid == 700 and p.transaction_reference == "UTR-1"
        assert _collection(client, auth_headers, pid)[0] == 700
        _assert_audit(TestSessionLocal, "admin_edit", "BillSplit", tpa_split, "TPA settled lower")

        # Edit the split's payment: amount + day
        r = _put(client, f"{AO}/bill-payments/{pay_id}", auth_headers, amount_paid=600,
                 payment_date="2026-01-06T11:00:00")
        assert r.status_code == 200, r.text
        assert _collection(client, auth_headers, pid)[0] == 0
        assert _collection(client, auth_headers, pid, "2026-01-06") == (600, {"insurance": 600})

        # Delete payment → split back to pending, collection gone
        r = delete_with_reason(client, f"{AO}/bill-payments/{pay_id}", ha_headers)
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, Payment, pay_id) is None
        s = _get(TestSessionLocal, BillSplit, tpa_split)
        assert s.payment_status == "pending" and s.payment_id is None
        assert _collection(client, auth_headers, pid, "2026-01-06")[0] == 0

        # Receive again then hard-delete the split → its payment goes too
        rc = client.patch(f"{API}/bill-splits/{tpa_split}/payment", headers=auth_headers)
        assert rc.status_code == 200, rc.text
        pay2 = rc.json()["payment_id"]
        assert _collection(client, auth_headers, pid)[0] == 700
        r = delete_with_reason(client, f"{AO}/bill-splits/{tpa_split}", auth_headers, "Split entered twice")
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, BillSplit, tpa_split) is None
        assert _get(TestSessionLocal, Payment, pay2) is None
        assert _collection(client, auth_headers, pid)[0] == 0
        _assert_audit(TestSessionLocal, "admin_delete", "BillSplit", tpa_split, "Split entered twice")

        r = delete_with_reason(client, f"{AO}/bill-splits/{cash_split}", ha_headers)
        assert r.status_code == 200
        assert _get(TestSessionLocal, BillSplit, cash_split) is None
        assert _get(TestSessionLocal, Bill, bill_id) is not None


# ---------------------------------------------------------------------------
# Ancillary charges
# ---------------------------------------------------------------------------
class TestAncillary:
    def test_billed_charge_edit_and_delete_recalc_bill(self, client, auth_headers, ha_headers,
                                                       TestSessionLocal, seed_data):
        adm_id, _ = _admit(client, auth_headers, TestSessionLocal, seed_data)
        cid = _charge(client, auth_headers, adm_id, qty=2, price=500)
        fin = _finalize(client, auth_headers, adm_id, tax_percentage=10)
        bill_id, sub = fin["bill_id"], fin["subtotal"]

        # Normal route refuses (billed); admin bypasses
        assert client.put(f"{API}/ancillary-charges/{cid}", json={"quantity": 3},
                          headers=ha_headers).status_code == 409
        r = _put(client, f"{AO}/ancillary-charges/{cid}", ha_headers, reason="Was 3 cylinders", quantity=3)
        assert r.status_code == 200, r.text
        c = _get(TestSessionLocal, AdmissionAncillaryCharge, cid)
        assert c.quantity == 3 and c.total_amount == 1500 and c.bill_id == bill_id
        b = _get(TestSessionLocal, Bill, bill_id)
        assert b.subtotal == round(sub + 500, 2)
        assert b.tax_amount == round(b.subtotal * 0.10, 2)
        assert b.total_amount == round(b.subtotal * 1.10, 2)
        assert _balance(client, auth_headers, adm_id)["charges"] == b.total_amount
        _assert_audit(TestSessionLocal, "admin_edit", "AdmissionAncillaryCharge", cid, "Was 3 cylinders")

        r = delete_with_reason(client, f"{AO}/ancillary-charges/{cid}", auth_headers, "Not given")
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, AdmissionAncillaryCharge, cid) is None
        b = _get(TestSessionLocal, Bill, bill_id)
        assert b.subtotal == round(sub - 1000, 2)
        assert all(l.item_type != "ancillary" for l in _bill_lines(TestSessionLocal, bill_id))
        _assert_audit(TestSessionLocal, "admin_delete", "AdmissionAncillaryCharge", cid, "Not given")

    def test_unbilled_charge_edit_moves_live_bill(self, client, auth_headers, TestSessionLocal, seed_data):
        adm_id, _ = _admit(client, auth_headers, TestSessionLocal, seed_data)
        cid = _charge(client, auth_headers, adm_id, qty=1, price=400)
        before = client.get(f"{API}/admissions/{adm_id}/bill", headers=auth_headers).json()["grand_total"]
        assert _put(client, f"{AO}/ancillary-charges/{cid}", auth_headers, unit_price=900).status_code == 200
        after = client.get(f"{API}/admissions/{adm_id}/bill", headers=auth_headers).json()["grand_total"]
        assert round(after - before, 2) == 500


# ---------------------------------------------------------------------------
# Scheme approvals
# ---------------------------------------------------------------------------
class TestSchemeApprovals:
    def test_edit_and_delete_recalc_payer_share(self, client, auth_headers, ha_headers, TestSessionLocal, seed_data):
        adm_id, _ = _admit(client, auth_headers, TestSessionLocal, seed_data)
        _charge(client, auth_headers, adm_id, qty=2, price=500)
        a1 = client.post(f"{API}/admissions/{adm_id}/scheme-approvals",
                         data={"amount": "300", "approval_reference": "APR-1"}, headers=auth_headers)
        a2 = client.post(f"{API}/admissions/{adm_id}/scheme-approvals",
                         data={"amount": "100", "approval_reference": "APR-2"}, headers=auth_headers)
        assert a1.status_code == 201 and a2.status_code == 201
        a1, a2 = a1.json()["id"], a2.json()["id"]
        fin = _finalize(client, auth_headers, adm_id)
        bill_id, total = fin["bill_id"], fin["total_amount"]
        assert _get(TestSessionLocal, Bill, bill_id).payer_share_amount == 400

        # Void a2 via edit (hospital admin) → share 300
        r = _put(client, f"{AO}/scheme-approvals/{a2}", ha_headers, reason="Expansion withdrawn", status="voided")
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, AdmissionSchemeApproval, a2).status == "voided"
        # Edit amount a1 → 200
        r = _put(client, f"{AO}/scheme-approvals/{a1}", auth_headers, reason="Insurer approved 200", amount=200)
        assert r.status_code == 200, r.text
        assert r.json()["scheme_approval_amount"] == 200
        assert _get(TestSessionLocal, Admission, adm_id).scheme_approval_amount == 200
        b = _get(TestSessionLocal, Bill, bill_id)
        assert b.payer_share_amount == 200
        s = TestSessionLocal()
        try:
            rec = s.query(InsuranceReceivable).filter(InsuranceReceivable.bill_id == bill_id).first()
            assert rec.approved_amount == 200
        finally:
            s.close()
        bal = _balance(client, auth_headers, adm_id)
        assert bal["payer_share"] == 200 and bal["patient_due"] == round(total - 200, 2)
        _assert_audit(TestSessionLocal, "admin_edit", "AdmissionSchemeApproval", a1, "Insurer approved 200")

        # Hard delete both
        for aid in (a1, a2):
            r = delete_with_reason(client, f"{AO}/scheme-approvals/{aid}", ha_headers, "Approval rescinded")
            assert r.status_code == 200, r.text
            assert _get(TestSessionLocal, AdmissionSchemeApproval, aid) is None
            _assert_audit(TestSessionLocal, "admin_delete", "AdmissionSchemeApproval", aid, "Approval rescinded")
        assert not _get(TestSessionLocal, Admission, adm_id).scheme_approval_amount
        assert _get(TestSessionLocal, Bill, bill_id).payer_share_amount == 0
        s = TestSessionLocal()
        try:
            assert s.query(InsuranceReceivable).filter(InsuranceReceivable.bill_id == bill_id).first() is None
        finally:
            s.close()
        bal = _balance(client, auth_headers, adm_id)
        assert bal["payer_share"] == 0 and bal["patient_due"] == total


# ---------------------------------------------------------------------------
# Pre-auth + expansions
# ---------------------------------------------------------------------------
class TestPreAuth:
    def test_preauth_and_expansion_edit_delete(self, client, auth_headers, ha_headers, TestSessionLocal, seed_data):
        adm_id, pid = _admit(client, auth_headers, TestSessionLocal, seed_data)
        p = client.post(f"{API}/preauth", json={
            "admission_id": adm_id, "patient_id": pid, "insurance_provider": "Star", "requested_amount": 6000,
        }, headers=auth_headers)
        assert p.status_code == 201, p.text
        pa = p.json()["id"]
        assert client.post(f"{API}/preauth/{pa}/decision", json={"status": "approved", "approved_amount": 5000},
                           headers=auth_headers).status_code == 200
        ex = client.post(f"{API}/preauth/{pa}/expansion-request", json={"requested_amount": 2000},
                         headers=auth_headers)
        assert ex.status_code == 201, ex.text
        ex = ex.json()["id"]
        assert client.post(f"{API}/preauth/expansions/{ex}/decision",
                           json={"status": "approved", "approved_amount": 1500},
                           headers=auth_headers).status_code == 200
        assert _get(TestSessionLocal, InsurancePreAuth, pa).approved_amount == 6500

        r = _put(client, f"{AO}/preauth/{pa}", ha_headers, reason="Insurer revised", approved_amount=7000,
                 policy_number="POL-9", notes="revised letter")
        assert r.status_code == 200, r.text
        row = _get(TestSessionLocal, InsurancePreAuth, pa)
        assert row.approved_amount == 7000 and row.policy_number == "POL-9"
        _assert_audit(TestSessionLocal, "admin_edit", "InsurancePreAuth", pa, "Insurer revised")

        r = _put(client, f"{AO}/preauth-expansions/{ex}", auth_headers, reason="Expansion was 1000",
                 approved_amount=1000)
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, InsurancePreAuthExpansion, ex).approved_amount == 1000
        assert _get(TestSessionLocal, InsurancePreAuth, pa).approved_amount == 6500
        _assert_audit(TestSessionLocal, "admin_edit", "InsurancePreAuthExpansion", ex, "Expansion was 1000")

        r = delete_with_reason(client, f"{AO}/preauth-expansions/{ex}", ha_headers, "Duplicate expansion")
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, InsurancePreAuthExpansion, ex) is None
        row = _get(TestSessionLocal, InsurancePreAuth, pa)
        assert row.approved_amount == 5500 and row.status == "approved"
        _assert_audit(TestSessionLocal, "admin_delete", "InsurancePreAuthExpansion", ex, "Duplicate expansion")

        ex2 = client.post(f"{API}/preauth/{pa}/expansion-request", json={"requested_amount": 100},
                          headers=auth_headers).json()["id"]
        r = delete_with_reason(client, f"{AO}/preauth/{pa}", auth_headers, "Wrong patient")
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, InsurancePreAuth, pa) is None
        assert _get(TestSessionLocal, InsurancePreAuthExpansion, ex2) is None
        _assert_audit(TestSessionLocal, "admin_delete", "InsurancePreAuth", pa, "Wrong patient")


# ---------------------------------------------------------------------------
# Applied surgery package
# ---------------------------------------------------------------------------
class TestAdmissionPackage:
    def test_package_edit_and_delete_recalc_bill(self, client, auth_headers, ha_headers, TestSessionLocal, seed_data):
        adm_id, _ = _admit(client, auth_headers, TestSessionLocal, seed_data)
        pkg = client.post(f"{API}/packages", json={
            "package_name": f"AOF Pkg {uuid.uuid4().hex[:5]}", "base_price": 10000,
            "included_services": ["room"], "included_stay_days": 5,
        }, headers=auth_headers)
        assert pkg.status_code == 201, pkg.text
        ap = client.post(f"{API}/admissions/{adm_id}/package",
                         json={"package_id": pkg.json()["id"], "agreed_price": 9000}, headers=auth_headers)
        assert ap.status_code == 201, ap.text
        ap_id = ap.json()["id"]
        fin = _finalize(client, auth_headers, adm_id)
        bill_id, sub = fin["bill_id"], fin["subtotal"]
        assert any(l.item_type == "package" and l.total_price == 9000 for l in _bill_lines(TestSessionLocal, bill_id))

        r = _put(client, f"{AO}/admission-packages/{ap_id}", ha_headers, reason="Negotiated 8000",
                 agreed_price=8000)
        assert r.status_code == 200, r.text
        assert _get(TestSessionLocal, AdmissionPackage, ap_id).agreed_price == 8000
        b = _get(TestSessionLocal, Bill, bill_id)
        assert b.subtotal == round(sub - 1000, 2) and b.total_amount == round(sub - 1000, 2)
        assert _balance(client, auth_headers, adm_id)["charges"] == b.total_amount
        _assert_audit(TestSessionLocal, "admin_edit", "AdmissionPackage", ap_id, "Negotiated 8000")

        r = delete_with_reason(client, f"{AO}/admission-packages/{ap_id}", auth_headers, "Package not applicable")
        assert r.status_code == 200, r.text
        assert "warning" not in r.json()
        assert _get(TestSessionLocal, AdmissionPackage, ap_id) is None
        b = _get(TestSessionLocal, Bill, bill_id)
        # Package fee (8000) gone; the room the package covered is re-priced
        # at the normal rate (1 day @ 500).
        assert b.subtotal == round(sub - 1000 - 8000 + 500, 2)
        lines = _bill_lines(TestSessionLocal, bill_id)
        assert all(l.item_type != "package" for l in lines)
        room = [l for l in lines if l.item_type == "room_charge"]
        assert len(room) == 1 and room[0].total_price == 500
        assert room[0].source_ref_type == "room" and room[0].source_ref_id == adm_id
        assert r.json()["bills"][0]["total_after"] == b.total_amount
        _assert_audit(TestSessionLocal, "admin_delete", "AdmissionPackage", ap_id, "Package not applicable")
