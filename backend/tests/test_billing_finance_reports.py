"""Billing finance reports: claims, deposits, doctor payouts, day book, P&L, Tally.

Each test writes its data into its own month in 2018/2019 so the shared
session DB from other test files does not disturb exact totals.
"""
import uuid
import xml.etree.ElementTree as ET
from datetime import date, datetime, time

import pytest

BASE = "/api/hospital/billing/reports"


def _uid(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _room(db, seed):
    from app.models.inpatient import RoomManagement
    room = RoomManagement(
        room_number=_uid("R")[:20], room_type="general", room_charge_per_day=1000,
        hospital_id=seed["hospital_id"], bed_count=1, available_beds=1,
    )
    db.add(room)
    db.flush()
    return room


def _own_patient(db, seed):
    """Fresh patient so an 'admitted' row never blocks other tests' admissions."""
    from app.models.patient import Patient
    p = Patient(
        patient_id=str(uuid.uuid4()), first_name="Fin", last_name=_uid("Rpt"),
        date_of_birth=date(1980, 1, 1), gender="female", primary_phone="9000000000",
        hospital_id=seed["hospital_id"],
    )
    db.add(p)
    db.flush()
    return p.id


def _admission(db, seed, when, **kw):
    from app.models.inpatient import Admission
    adm = Admission(
        admission_number=_uid("ADM"),
        patient_id=_own_patient(db, seed),
        admitting_doctor_id=seed["doctor_user_id"],
        room_id=_room(db, seed).id,
        admission_date=when,
        admission_type="elective",
        status=kw.pop("status", "discharged"),
        **kw,
    )
    db.add(adm)
    db.flush()
    return adm


def _bill(db, seed, when, total, *, bill_type="consultation", tax=0.0, subtype="final",
          reference_id=0, parent_bill_id=None, status="paid", patient_id=None):
    from app.models.billing import Bill
    b = Bill(
        bill_number=_uid("B"), patient_id=patient_id or seed["patient_id"], bill_type=bill_type,
        bill_subtype=subtype, reference_id=reference_id,
        subtotal=abs(total) - abs(tax), tax_amount=tax, discount_amount=0, total_amount=total,
        status=status, bill_date=when, created_by_id=seed["admin_user_id"],
        hospital_id=seed["hospital_id"], parent_bill_id=parent_bill_id,
    )
    db.add(b)
    db.flush()
    return b


def _payment(db, seed, bill, amount, when, method="cash"):
    from app.models.billing import Payment
    db.add(Payment(
        payment_number=_uid("P"), bill_id=bill.id, amount_paid=amount,
        payment_method_name=method, payment_date=when, received_by_id=seed["admin_user_id"],
    ))
    db.flush()


def _medicine_batch(db, seed, cost=5.0):
    from app.models.pharmacy import Medicine, PharmacyInventory
    med = Medicine(medicine_code=_uid("M")[:20], name=_uid("Med"), unit_price=12.0, hospital_id=seed["hospital_id"])
    db.add(med)
    db.flush()
    batch = PharmacyInventory(
        medicine_id=med.id, batch_number=_uid("BT"), expiry_date=date(2030, 1, 1),
        quantity_in_stock=100, cost_price=cost, selling_price=12.0, hospital_id=seed["hospital_id"],
    )
    db.add(batch)
    db.flush()
    return med, batch


def _supplier(db, seed, name=None):
    from app.models.pharmacy import PharmacySupplier
    s = PharmacySupplier(name=name or _uid("Supplier"), hospital_id=seed["hospital_id"])
    db.add(s)
    db.flush()
    return s


class TestInsuranceClaims:
    def test_claims_by_status_insurer_and_settlement(self, client, auth_headers, db_session, seed_data):
        from app.models.inpatient import BillSplit
        insurer = _uid("StarHealth")
        adm = _admission(
            db_session, seed_data, datetime(2019, 1, 5, 10),
            insurance_provider=insurer, claim_status="submitted", claim_amount=50000,
            claim_reference="CLM-1", claim_submitted_at=datetime(2019, 1, 10, 9),
        )
        bill = _bill(db_session, seed_data, datetime(2019, 1, 9), 60000, bill_type="admission",
                     reference_id=adm.id, status="partial", patient_id=adm.patient_id)
        db_session.add(BillSplit(bill_id=bill.id, payer_type="insurance", payer_name=insurer,
                                 amount=45000, payment_status="received"))
        rejected = _admission(
            db_session, seed_data, datetime(2019, 1, 12, 10),
            insurance_provider=insurer, claim_status="rejected", claim_amount=10000,
            claim_submitted_at=datetime(2019, 1, 15),
        )
        # Not an insured admission: excluded
        _admission(db_session, seed_data, datetime(2019, 1, 14, 10))
        db_session.commit()

        r = client.get(f"{BASE}/insurance-claims", params={"date_from": "2019-01-01", "date_to": "2019-01-31"},
                       headers=auth_headers)
        assert r.status_code == 200, r.text
        body = r.json()
        rows = {row["admission_id"]: row for row in body["rows"]}
        assert set(rows) == {adm.id, rejected.id}
        main = rows[adm.id]
        assert main["claimed"] == 50000
        assert main["billed_to_payer"] == 45000
        assert main["settled"] == 45000
        assert main["outstanding"] == 0
        assert main["settlement_status"] == "settled"
        rej = rows[rejected.id]
        assert rej["outstanding"] == 0 and rej["settlement_status"] == "rejected"
        ins = next(g for g in body["by_insurer"] if g["insurer"] == insurer)
        assert ins["count"] == 2 and ins["claimed"] == 60000
        statuses = {g["claim_status"]: g["count"] for g in body["by_status"]}
        assert statuses == {"submitted": 1, "rejected": 1}

        # Filter by status
        r2 = client.get(f"{BASE}/insurance-claims",
                        params={"date_from": "2019-01-01", "date_to": "2019-01-31", "status": "rejected"},
                        headers=auth_headers)
        assert [x["admission_id"] for x in r2.json()["rows"]] == [rejected.id]

    def test_pending_claim_has_age(self, client, auth_headers, db_session, seed_data):
        insurer = _uid("TPAco")
        adm = _admission(
            db_session, seed_data, datetime(2019, 3, 1, 10), payer_type="tpa",
            insurance_provider=insurer, claim_status="submitted", claim_amount=8000,
            claim_submitted_at=datetime(2019, 3, 2),
        )
        db_session.commit()
        body = client.get(f"{BASE}/insurance-claims", params={"date_from": "2019-03-01", "date_to": "2019-03-03"},
                          headers=auth_headers).json()
        row = next(x for x in body["rows"] if x["admission_id"] == adm.id)
        assert row["outstanding"] == 8000
        assert row["pending_age_days"] == (date.today() - date(2019, 3, 2)).days
        assert row["age_bucket"] == "90+"

    def test_exports(self, client, auth_headers):
        p = {"date_from": "2019-01-01", "date_to": "2019-01-31"}
        x = client.get(f"{BASE}/insurance-claims.xlsx", params=p, headers=auth_headers)
        assert x.status_code == 200, x.text
        assert x.content[:2] == b"PK"
        pdf = client.get(f"{BASE}/insurance-claims.pdf", params=p, headers=auth_headers)
        assert pdf.status_code == 200, pdf.text
        assert pdf.content[:4] == b"%PDF"


class TestDepositRegister:
    def test_received_refunded_applied_unutilised(self, client, auth_headers, db_session, seed_data):
        from app.models.inpatient import AdmissionDeposit
        adm = _admission(db_session, seed_data, datetime(2019, 2, 1, 9))
        held = _admission(db_session, seed_data, datetime(2019, 2, 3, 9), status="admitted")
        for a, num, amt, typ, when, method in (
            (adm, "D1", 5000, "initial", datetime(2019, 2, 1, 10), "cash"),
            (adm, "D2", 2000, "topup", datetime(2019, 2, 4, 10), "upi"),
            (adm, "D3", 1000, "refund", datetime(2019, 2, 6, 10), "cash"),
            (adm, "D4", 3000, "initial", datetime(2019, 2, 2, 10), "scheme_approval"),
            (held, "D5", 1500, "initial", datetime(2019, 2, 3, 10), "card"),
        ):
            db_session.add(AdmissionDeposit(
                admission_id=a.id, deposit_number=_uid(num), amount=amt if typ != "refund" else -amt,
                deposit_type=typ, payment_method=method, received_by_id=seed_data["admin_user_id"],
                received_at=when, hospital_id=seed_data["hospital_id"],
            ))
        _bill(db_session, seed_data, datetime(2019, 2, 6, 12), 4000, bill_type="admission",
              reference_id=adm.id, status="pending", patient_id=adm.patient_id)
        db_session.commit()

        r = client.get(f"{BASE}/deposit-register", params={"date_from": "2019-02-01", "date_to": "2019-02-28"},
                       headers=auth_headers)
        assert r.status_code == 200, r.text
        body = r.json()
        rows = {row["admission_id"]: row for row in body["rows"]}
        main = rows[adm.id]
        assert main["received_total"] == 7000
        assert main["refunded_total"] == 1000
        assert main["net_deposit"] == 6000
        assert main["final_bill"] is True
        assert main["applied"] == 4000
        assert main["unutilised"] == 2000
        assert main["status"] == "refund_due"
        h = rows[held.id]
        assert h["applied"] == 0 and h["unutilised"] == 1500 and h["status"] == "held"
        # scheme approval row is not a cash entry
        assert not any(e["method"] == "scheme_approval" for e in body["entries"])
        assert body["totals"]["received_in_period"] == 8500
        assert body["totals"]["refunded_in_period"] == 1000
        assert body["totals"]["refund_due"] == 2000

        # Period that only sees the refund
        r2 = client.get(f"{BASE}/deposit-register", params={"date_from": "2019-02-06", "date_to": "2019-02-06"},
                        headers=auth_headers).json()
        assert [x["admission_id"] for x in r2["rows"]] == [adm.id]
        assert r2["rows"][0]["received_in_period"] == 0 and r2["rows"][0]["refunded_in_period"] == 1000

    def test_exports(self, client, auth_headers):
        p = {"date_from": "2019-02-01", "date_to": "2019-02-28"}
        assert client.get(f"{BASE}/deposit-register.xlsx", params=p, headers=auth_headers).content[:2] == b"PK"
        assert client.get(f"{BASE}/deposit-register.pdf", params=p, headers=auth_headers).content[:4] == b"%PDF"


class TestDoctorPayouts:
    def test_streams_and_share(self, client, auth_headers, db_session, seed_data):
        from app.models.outpatient import Appointment
        from app.models.inpatient import OTSchedule, PatientVisit
        doc = seed_data["doctor_user_id"]
        anaes = seed_data["admin_user_id"]
        db_session.add(Appointment(
            appointment_number=_uid("APT"), patient_id=seed_data["patient_id"], doctor_id=doc,
            appointment_date=datetime(2019, 4, 3, 10), appointment_time=time(10, 0),
            consultation_fee=500, registration_fee=100, discount_amount=100, payment_status="paid",
        ))
        db_session.add(Appointment(  # cancelled: ignored
            appointment_number=_uid("APT"), patient_id=seed_data["patient_id"], doctor_id=doc,
            appointment_date=datetime(2019, 4, 4, 10), appointment_time=time(10, 0),
            consultation_fee=500, payment_status="cancelled",
        ))
        adm = _admission(db_session, seed_data, datetime(2019, 4, 1, 9))
        db_session.add(PatientVisit(
            admission_id=adm.id, patient_id=adm.patient_id, visitor_id=doc,
            visit_type="doctor_visit", visit_datetime=datetime(2019, 4, 2, 9), charge_amount=300,
            created_by_id=doc, hospital_id=seed_data["hospital_id"],
        ))
        db_session.add(PatientVisit(  # nurse visit: ignored
            admission_id=adm.id, patient_id=adm.patient_id, visitor_id=anaes,
            visit_type="nurse_visit", visit_datetime=datetime(2019, 4, 2, 10), charge_amount=100,
            created_by_id=doc, hospital_id=seed_data["hospital_id"],
        ))
        for status in ("completed", "cancelled"):
            db_session.add(OTSchedule(
                admission_id=adm.id, patient_id=adm.patient_id, surgeon_id=doc,
                anaesthetist_id=anaes, ot_room_number="OT1", procedure_name="Appendectomy",
                scheduled_date=datetime(2019, 4, 5, 8), status=status,
                surgeon_fee=2000, anaesthetist_fee=800, hospital_id=seed_data["hospital_id"],
                created_by_id=doc,
            ))
        db_session.commit()

        p = {"date_from": "2019-04-01", "date_to": "2019-04-30", "share_pct": 60, "ot_share_pct": 50}
        r = client.get(f"{BASE}/doctor-payouts", params=p, headers=auth_headers)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["computed"] is True
        rows = {row["doctor_id"]: row for row in body["rows"]}
        d = rows[doc]
        assert d["consultation_count"] == 1 and d["consultation_amount"] == 400
        assert d["ip_visit_count"] == 1 and d["ip_visit_amount"] == 300
        assert d["ot_surgeon_count"] == 1 and d["ot_surgeon_amount"] == 2000
        assert d["gross_attributable"] == 2700
        assert d["payout"] == pytest.approx(400 * 0.6 + 300 * 0.6 + 2000 * 0.5)
        a = rows[anaes]
        assert a["ot_anaesthetist_amount"] == 800 and a["payout"] == 400
        assert a["ip_visit_count"] == 0
        assert body["totals"]["gross_attributable"] == 3500

        # default share is 100%
        full = client.get(f"{BASE}/doctor-payouts", params={"date_from": "2019-04-01", "date_to": "2019-04-30",
                                                             "doctor_id": doc}, headers=auth_headers).json()
        assert [x["doctor_id"] for x in full["rows"]] == [doc]
        assert full["rows"][0]["payout"] == 2700

        bad = client.get(f"{BASE}/doctor-payouts", params={"share_pct": 150}, headers=auth_headers)
        assert bad.status_code == 400

        assert client.get(f"{BASE}/doctor-payouts.xlsx", params=p, headers=auth_headers).content[:2] == b"PK"
        assert client.get(f"{BASE}/doctor-payouts.pdf", params=p, headers=auth_headers).content[:4] == b"%PDF"


class TestDayBook:
    def test_receipts_payments_and_cash_balance(self, client, auth_headers, db_session, seed_data):
        from app.models.expense import FrontDeskExpense
        from app.models.pharmacy import PharmacySupplierPayment
        b_prev = _bill(db_session, seed_data, datetime(2019, 4, 20, 9), 300)
        _payment(db_session, seed_data, b_prev, 300, datetime(2019, 4, 20, 9), "cash")
        b1 = _bill(db_session, seed_data, datetime(2019, 5, 10, 9), 700)
        _payment(db_session, seed_data, b1, 700, datetime(2019, 5, 10, 9), "cash")
        b2 = _bill(db_session, seed_data, datetime(2019, 5, 11, 9), 400)
        _payment(db_session, seed_data, b2, 400, datetime(2019, 5, 11, 9), "upi")
        db_session.add(FrontDeskExpense(
            hospital_id=seed_data["hospital_id"], expense_date=date(2019, 5, 10), amount=200,
            category="Tea", description="Staff tea", payment_method="cash",
            created_by_id=seed_data["admin_user_id"],
        ))
        sup = _supplier(db_session, seed_data)
        db_session.add(PharmacySupplierPayment(
            payment_number=_uid("SP"), supplier_id=sup.id, paid_on=date(2019, 5, 11), amount=1000,
            mode="cash", status="recorded", hospital_id=seed_data["hospital_id"],
        ))
        db_session.add(PharmacySupplierPayment(  # voided: ignored
            payment_number=_uid("SP"), supplier_id=sup.id, paid_on=date(2019, 5, 11), amount=999,
            mode="cash", status="voided", hospital_id=seed_data["hospital_id"],
        ))
        db_session.commit()

        p = {"date_from": "2019-05-01", "date_to": "2019-05-31", "opening_balance": 1000}
        r = client.get(f"{BASE}/day-book", params=p, headers=auth_headers)
        assert r.status_code == 200, r.text
        body = r.json()
        t = body["totals"]
        assert t["receipts"] == 1100
        assert t["payments"] == 1200
        assert t["cash_receipts"] == 700 and t["cash_payments"] == 1200
        assert body["closing_cash"] == pytest.approx(body["opening_cash"] + 700 - 1200)
        dates = [e["date"] for e in body["entries"]]
        assert dates == sorted(dates)
        kinds = {(e["source"], e["method"]) for e in body["entries"]}
        assert ("opd", "cash") in kinds and ("opd", "upi") in kinds
        assert ("expense", "cash") in kinds and ("supplier_payment", "cash") in kinds
        day10 = next(d for d in body["days"] if d["date"] == "2019-05-10")
        assert day10["opening_cash"] == body["opening_cash"]
        assert day10["closing_cash"] == pytest.approx(day10["opening_cash"] + 500)
        day11 = next(d for d in body["days"] if d["date"] == "2019-05-11")
        assert day11["opening_cash"] == day10["closing_cash"]

        # Opening cash picks up the 20-Apr cash receipt.
        earlier = client.get(f"{BASE}/day-book", params={**p, "date_from": "2019-04-20", "date_to": "2019-04-20"},
                             headers=auth_headers).json()
        assert body["opening_cash"] - earlier["opening_cash"] == pytest.approx(300)

        assert client.get(f"{BASE}/day-book.xlsx", params=p, headers=auth_headers).content[:2] == b"PK"
        assert client.get(f"{BASE}/day-book.pdf", params=p, headers=auth_headers).content[:4] == b"%PDF"


class TestProfitLoss:
    def test_pnl_with_comparisons(self, client, auth_headers, db_session, seed_data):
        from app.models.expense import FrontDeskExpense
        from app.models.pharmacy import PharmacySale, PharmacySaleItem
        cur = _bill(db_session, seed_data, datetime(2019, 7, 5, 10), 1180, tax=180)
        _bill(db_session, seed_data, datetime(2019, 7, 6, 10), -100, bill_type="credit_note",
              parent_bill_id=cur.id, status="paid")
        med, batch = _medicine_batch(db_session, seed_data, cost=5.0)
        sale = PharmacySale(sale_number=_uid("S"), sale_date=datetime(2019, 7, 7, 11), subtotal=100,
                            tax_total=18, grand_total=118, status="completed", hospital_id=seed_data["hospital_id"])
        db_session.add(sale)
        db_session.flush()
        db_session.add(PharmacySaleItem(sale_id=sale.id, medicine_id=med.id, batch_id=batch.id,
                                        quantity=10, rate=10, tax_pct=18, line_total=118))
        db_session.add(FrontDeskExpense(
            hospital_id=seed_data["hospital_id"], expense_date=date(2019, 7, 8), amount=50,
            category="Stationery", description="Pens", payment_method="cash",
            created_by_id=seed_data["admin_user_id"],
        ))
        _bill(db_session, seed_data, datetime(2019, 6, 15, 10), 500)   # previous month
        _bill(db_session, seed_data, datetime(2018, 7, 15, 10), 250)   # same month last year
        db_session.commit()

        r = client.get(f"{BASE}/profit-loss", params={"date_from": "2019-07-01", "date_to": "2019-07-31"},
                       headers=auth_headers)
        assert r.status_code == 200, r.text
        body = r.json()
        rev = {x["module"]: x for x in body["revenue"]}
        assert rev["opd"]["gross_billed"] == 1180 and rev["opd"]["gst"] == 180
        assert rev["opd"]["returns"] == 100 and rev["opd"]["net_revenue"] == 900
        assert rev["pharmacy"]["net_revenue"] == 100
        assert body["total_revenue"] == 1000
        assert body["cogs"]["net_cogs"] == 50
        assert body["gross_profit"] == 950
        assert body["total_expenses"] == 50
        assert body["net_profit"] == 900
        comp = body["comparisons"]
        assert comp["previous_month"]["date_from"] == "2019-06-01"
        assert comp["previous_month"]["date_to"] == "2019-06-30"
        assert comp["previous_month"]["total_revenue"] == 500
        assert comp["last_year"]["date_from"] == "2018-07-01"
        assert comp["last_year"]["total_revenue"] == 250
        line = next(x for x in body["lines"] if x["key"] == "total_revenue")
        assert line["previous_month"] == 500 and line["change_vs_previous_month_pct"] == 100.0
        assert line["change_vs_last_year_pct"] == 300.0

        p = {"date_from": "2019-07-01", "date_to": "2019-07-31"}
        assert client.get(f"{BASE}/profit-loss.xlsx", params=p, headers=auth_headers).content[:2] == b"PK"
        assert client.get(f"{BASE}/profit-loss.pdf", params=p, headers=auth_headers).content[:4] == b"%PDF"


class TestTallyExport:
    def _seed(self, db, seed):
        from app.models.pharmacy import PharmacyPurchase, PharmacyPurchaseItem
        b = _bill(db, seed, datetime(2019, 9, 3, 10), 1180, tax=180)
        _payment(db, seed, b, 1180, datetime(2019, 9, 3, 10), "cash")
        b2 = _bill(db, seed, datetime(2019, 9, 3, 11), 500)
        _payment(db, seed, b2, 500, datetime(2019, 9, 3, 11), "card")
        med, _ = _medicine_batch(db, seed)
        sup = _supplier(db, seed, name="Acme & Sons Pharma")
        pur = PharmacyPurchase(purchase_number=_uid("PU"), entry_date=date(2019, 9, 4), supplier_id=sup.id,
                               invoice_number="INV-9", status="confirmed", grand_total=1120.01,
                               hospital_id=seed["hospital_id"], tax_mode="exclusive")
        db.add(pur)
        db.flush()
        db.add(PharmacyPurchaseItem(purchase_id=pur.id, medicine_id=med.id, batch_number="X1",
                                    expiry_date=date(2030, 1, 1), quantity=10, purchase_rate=100,
                                    sgst_pct=6, cgst_pct=6))
        db.commit()
        return sup

    @staticmethod
    def _vouchers(xml_bytes):
        root = ET.fromstring(xml_bytes)
        assert root.tag == "ENVELOPE"
        assert root.find("HEADER/TALLYREQUEST").text == "Import Data"
        vouchers = root.findall("BODY/IMPORTDATA/REQUESTDATA/TALLYMESSAGE/VOUCHER")
        for v in vouchers:
            amounts = [float(e.find("AMOUNT").text) for e in v.findall("ALLLEDGERENTRIES.LIST")]
            assert abs(sum(amounts)) < 0.001, (v.find("VOUCHERNUMBER").text, amounts)
            for e in v.findall("ALLLEDGERENTRIES.LIST"):
                amt = float(e.find("AMOUNT").text)
                assert e.find("ISDEEMEDPOSITIVE").text == ("Yes" if amt < 0 else "No")
        return root, vouchers

    def test_xml_parses_and_balances(self, client, auth_headers, db_session, seed_data):
        self._seed(db_session, seed_data)
        p = {"date_from": "2019-09-01", "date_to": "2019-09-30", "company": "Test Hospital",
             "income_opd": "Consultation Fees", "cash_ledger": "Cash Counter"}
        r = client.get(f"{BASE}/tally-export.xml", params=p, headers=auth_headers)
        assert r.status_code == 200, r.text
        assert "attachment" in r.headers["content-disposition"] and ".xml" in r.headers["content-disposition"]
        root, vouchers = self._vouchers(r.content)
        assert root.find("BODY/IMPORTDATA/REQUESTDESC/STATICVARIABLES/SVCURRENTCOMPANY").text == "Test Hospital"
        by_type = {}
        for v in vouchers:
            by_type.setdefault(v.get("VCHTYPE"), []).append(v)
        assert set(by_type) >= {"Sales", "Receipt", "Purchase"}

        sales = by_type["Sales"]
        assert len(sales) == 1  # daily granularity: one OPD voucher for the day
        ents = {e.find("LEDGERNAME").text: float(e.find("AMOUNT").text) for e in sales[0].findall("ALLLEDGERENTRIES.LIST")}
        assert ents["Patient Debtors"] == -1680.0
        assert ents["Consultation Fees"] == 1500.0
        assert ents["Output CGST"] == 90.0 and ents["Output SGST"] == 90.0

        receipts = {v.find("VOUCHERNUMBER").text: v for v in by_type["Receipt"]}
        cash = receipts["RCPT-CASH-20190903"]
        cash_ents = {e.find("LEDGERNAME").text: float(e.find("AMOUNT").text) for e in cash.findall("ALLLEDGERENTRIES.LIST")}
        assert cash_ents == {"Patient Debtors": 1180.0, "Cash Counter": -1180.0}
        card = receipts["RCPT-CARD-20190903"]
        assert {e.find("LEDGERNAME").text for e in card.findall("ALLLEDGERENTRIES.LIST")} == {"Patient Debtors", "Bank Account"}

        pur = by_type["Purchase"][0]
        assert pur.find("PARTYLEDGERNAME").text == "Acme & Sons Pharma"
        assert pur.find("REFERENCE").text == "INV-9"
        pents = {e.find("LEDGERNAME").text: float(e.find("AMOUNT").text) for e in pur.findall("ALLLEDGERENTRIES.LIST")}
        assert pents["Acme & Sons Pharma"] == 1120.01
        assert pents["Pharmacy Purchases"] == -1000.0
        assert pents["Input CGST"] == -60.0 and pents["Input SGST"] == -60.0
        assert pents["Round Off"] == pytest.approx(-0.01)

    def test_summary_masters_and_invoice_granularity(self, client, auth_headers, db_session, seed_data):
        p = {"date_from": "2019-09-01", "date_to": "2019-09-30"}
        s = client.get(f"{BASE}/tally-export", params=p, headers=auth_headers)
        assert s.status_code == 200, s.text
        body = s.json()
        assert body["voucher_count"] >= 4
        assert body["default_ledgers"]["debtor"] == "Patient Debtors"
        assert any(l["ledger"] == "OPD Income" and l["group"] == "Sales Accounts" for l in body["ledgers"])

        x = client.get(f"{BASE}/tally-export.xml",
                       params={**p, "granularity": "invoice", "include": "sales", "include_masters": "true"},
                       headers=auth_headers)
        root, vouchers = self._vouchers(x.content)
        assert {v.get("VCHTYPE") for v in vouchers} == {"Sales"}
        assert len(vouchers) == 2
        names = {l.get("NAME") for l in root.findall("BODY/IMPORTDATA/REQUESTDATA/TALLYMESSAGE/LEDGER")}
        assert {"Patient Debtors", "OPD Income", "Output CGST"} <= names

        bad = client.get(f"{BASE}/tally-export.xml", params={"include": "bogus"}, headers=auth_headers)
        assert bad.status_code == 400


def test_finance_reports_require_billing_role(client, seed_data):
    from app.utils.auth import create_access_token
    hdr = {"Authorization": f"Bearer {create_access_token(data={'sub': 'testdoctor'})}"}
    for name in ("insurance-claims", "deposit-register", "doctor-payouts", "day-book", "profit-loss",
                 "tally-export", "tally-export.xml", "profit-loss.xlsx"):
        assert client.get(f"{BASE}/{name}", headers=hdr).status_code == 403, name
