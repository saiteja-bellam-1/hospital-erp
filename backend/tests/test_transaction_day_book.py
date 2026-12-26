"""Day Book: every transaction with its date and user. Data lives in 2016 to avoid other tests."""
import uuid
from datetime import date, datetime

import pytest

from app.utils.auth import create_access_token

URL = "/api/hospital/billing/reports/transaction-day-book"
PERIOD = {"date_from": "2016-03-01", "date_to": "2016-03-31"}


def _uid(p):
    return f"{p}-{uuid.uuid4().hex[:10]}"


def _headers(username):
    return {"Authorization": f"Bearer {create_access_token(data={'sub': username})}"}


@pytest.fixture(scope="module")
def book(client, seed_data, TestSessionLocal):
    from app.models.billing import Bill, InsuranceReceipt, InsuranceReceivable, Payment, ServicePayment
    from app.models.expense import FrontDeskExpense
    from app.models.lab import LabTest, LabTestCategory, PatientLabOrder
    from app.models.pharmacy import PharmacySale, PharmacySaleReturn, PharmacySupplier, PharmacySupplierPayment
    from app.models.user import User
    db = TestSessionLocal()
    hid, admin, pid = seed_data["hospital_id"], seed_data["admin_user_id"], seed_data["patient_id"]
    desk = db.query(User).filter_by(username="testreceptionist").first().id

    def bill(total, when):
        b = Bill(bill_number=_uid("B"), patient_id=pid, bill_type="consultation", bill_subtype="final",
                 reference_id=0, subtotal=total, total_amount=total, status="paid", bill_date=when,
                 created_by_id=admin, hospital_id=hid)
        db.add(b)
        db.flush()
        return b

    b1 = bill(500, datetime(2016, 3, 5, 9))
    for amount, when, method, user in (
        (500, datetime(2016, 3, 5, 9, 30), "cash", desk),
        (-100, datetime(2016, 3, 6, 11), "cash", admin),
    ):
        db.add(Payment(payment_number=_uid("P"), bill_id=b1.id, amount_paid=amount, payment_method_name=method,
                       payment_date=when, received_by_id=user))

    # One lab bill with two tests, paid together.
    cat = LabTestCategory(name=_uid("Cat"), hospital_id=hid)
    db.add(cat)
    db.flush()
    group = _uid("G")
    for amount in (200, 300):
        test = LabTest(name=_uid("T"), test_code=_uid("C")[:20], category_id=cat.id, cost=amount,
                       hospital_id=hid, is_active=True)
        db.add(test)
        db.flush()
        o = PatientLabOrder(order_number=_uid("L"), patient_id=pid, test_id=test.id,
                            doctor_id=seed_data["doctor_user_id"], status="completed", amount=amount,
                            payment_status="paid", amount_paid=amount, order_date=datetime(2016, 3, 5, 10),
                            payment_date=datetime(2016, 3, 5, 10), lab_bill_group_id=group, lab_bill_number="LB-77")
        db.add(o)
        db.flush()
        db.add(ServicePayment(hospital_id=hid, source_type="lab_order", source_id=o.id, amount=amount,
                              payment_method="upi", payment_date=datetime(2016, 3, 5, 10), received_by_id=desk))

    sale = PharmacySale(sale_number=_uid("S"), sale_date=datetime(2016, 3, 6, 12), subtotal=90, grand_total=90,
                        payment_type="cash", status="completed", patient_name="Walk In", created_by=desk,
                        hospital_id=hid)
    db.add(sale)
    db.flush()
    db.add(PharmacySaleReturn(return_number=_uid("SR"), return_date=date(2016, 3, 7), sale_id=sale.id,
                              patient_name="Walk In", status="confirmed", settlement_method="cash",
                              settlement_amount=40, grand_total=40, confirmed_by=admin,
                              confirmed_at=datetime(2016, 3, 7, 9), hospital_id=hid))
    recv = InsuranceReceivable(hospital_id=hid, bill_id=b1.id, payer_name="Star", approved_amount=1000, status="partial")
    db.add(recv)
    db.flush()
    db.add(InsuranceReceipt(receivable_id=recv.id, amount=1000, payment_method="neft",
                            payment_date=datetime(2016, 3, 8, 10), received_by_id=admin))
    db.add(FrontDeskExpense(hospital_id=hid, expense_date=date(2016, 3, 5), amount=50, category="Tea",
                            description="Staff tea", payment_method="cash", created_by_id=desk))
    sup = PharmacySupplier(name=_uid("Sup"), hospital_id=hid)
    db.add(sup)
    db.flush()
    for status, amount in (("recorded", 700), ("voided", 999)):
        db.add(PharmacySupplierPayment(payment_number=_uid("SP"), supplier_id=sup.id, paid_on=date(2016, 3, 8),
                                       amount=amount, mode="neft", status=status, hospital_id=hid))
    db.commit()
    db.close()
    return {"desk": desk, "admin": admin, "hid": hid}


def _get(client, headers, **params):
    r = client.get(URL, headers=headers, params={**PERIOD, **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_lists_every_transaction_in_date_order_with_user(client, book):
    body = _get(client, _headers("testreceptionist"))  # reception can open it
    rows = body["rows"]
    assert [(r["date"], r["received"], r["paid"]) for r in rows] == [
        ("2016-03-05", 500, None), ("2016-03-05", 500, None), ("2016-03-05", None, 50),
        ("2016-03-06", None, 100), ("2016-03-06", 90, None),
        ("2016-03-07", None, 40),
        ("2016-03-08", 1000, None), ("2016-03-08", None, 700),
    ]
    lab = next(r for r in rows if r["module"] == "lab")
    assert lab["number"] == "LB-77" and lab["received"] == 500 and lab["method_label"] == "UPI"
    assert rows[0]["time"] == "09:30" and rows[0]["user_id"] == book["desk"] and rows[0]["party"]
    assert rows[3]["type"].endswith("refund") and rows[3]["user_id"] == book["admin"]
    assert rows[-1]["user_name"] == "Not recorded"
    assert body["totals"] == {"count": 8, "received": 2090, "paid": 890, "net": 1200}
    assert [(d["date"], d["received"], d["paid"]) for d in body["days"]][0] == ("2016-03-05", 1000, 50)
    for part in ("days", "by_user", "by_module", "by_method"):
        assert sum(x["net"] for x in body[part]) == pytest.approx(1200)


def test_receipts_match_daily_collection(client, book, db_session):
    from app.services.collection_by_method import collection_by_method
    daily = collection_by_method(db_session, book["hid"], date(2016, 3, 1), date(2016, 3, 31))["totals"]["net_collected"]
    outgoing = {"expense", "supplier_payment", "settlement", "referral_commission"}
    rows = [r for r in _get(client, _headers("testreceptionist"))["rows"]
            if r["module"] not in outgoing and r["particulars"] != "Pharmacy return"]
    assert sum((r["received"] or 0) - (r["paid"] or 0) for r in rows) == pytest.approx(daily)


def test_filters_keep_all_choices(client, book):
    h = _headers("testreceptionist")
    mine = _get(client, h, user_id=book["desk"])
    assert mine["rows"] and {r["user_id"] for r in mine["rows"]} == {book["desk"]}
    assert {u["id"] for u in mine["choices"]["users"]} == {0, book["desk"], book["admin"]}
    assert len(_get(client, h, user_id=0)["rows"]) == 1
    assert {r["module"] for r in _get(client, h, module="pharmacy")["rows"]} == {"pharmacy"}
    assert _get(client, h, method="upi")["totals"]["received"] == 500


def test_exports_access_and_limits(client, book):
    h = _headers("testreceptionist")
    assert client.get(f"{URL}.xlsx", headers=h, params=PERIOD).content[:2] == b"PK"
    assert client.get(f"{URL}.pdf", headers=h, params=PERIOD).content[:4] == b"%PDF"
    empty = {"date_from": "2016-01-01", "date_to": "2016-01-01"}
    assert client.get(f"{URL}.pdf", headers=h, params=empty).status_code == 200
    for suffix in ("", ".xlsx", ".pdf"):
        assert client.get(URL + suffix, headers=_headers("testdoctor"), params=PERIOD).status_code == 403
    assert client.get(URL, headers=h, params={"date_from": "2014-01-01", "date_to": "2016-01-01"}).status_code == 400
    today = client.get(URL, headers=h).json()
    assert today["date_from"] == today["date_to"] == date.today().isoformat()
