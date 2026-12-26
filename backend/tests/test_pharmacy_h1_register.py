"""Schedule H / H1 register: exact layout, filters and access. Uses 2015 dates."""
import uuid
from datetime import date, datetime

import pytest

from app.utils.auth import create_access_token

URL = "/api/pharmacy/reports/h1-register"
PERIOD = {"date_from": "2015-04-01", "date_to": "2015-12-24"}


def _headers(username):
    return {"Authorization": f"Bearer {create_access_token(data={'sub': username})}"}


@pytest.fixture(scope="module")
def sales(client, seed_data, TestSessionLocal):
    from app.models.pharmacy import (
        Medicine, MedicineCategory, PharmacyCompany, PharmacyInventory, PharmacySale, PharmacySaleItem,
    )
    db = TestSessionLocal()
    hid = seed_data["hospital_id"]
    cat = MedicineCategory(name=f"H1-{uuid.uuid4().hex[:6]}", hospital_id=hid)
    maker = PharmacyCompany(name="SUN PHARMACEUTICALS", hospital_id=hid)
    db.add_all([cat, maker])
    db.flush()

    def med(name, **kw):
        m = Medicine(medicine_code=uuid.uuid4().hex[:10], name=name, unit_price=1, category_id=cat.id,
                     hospital_id=hid, **kw)
        db.add(m)
        db.flush()
        b = PharmacyInventory(medicine_id=m.id, batch_number="SIG2280A", expiry_date=date(2027, 10, 31),
                              quantity_in_stock=99, cost_price=1, selling_price=1, hospital_id=hid)
        db.add(b)
        db.flush()
        return m, b

    h1 = med("GLUCORYL-M1 (1*15) TAB 1*15", is_schedule_h1=True, company_id=maker.id, strip_conversion_factor=15)
    h = med("BENDEX SUSPENSION 10ML", is_schedule_h=True, manufacturer="CIPLA")
    plain = med("PLAIN CREAM")

    def sale(number, when, lines, status="completed", **kw):
        s = PharmacySale(sale_number=number, sale_date=when, status=status, hospital_id=hid,
                         subtotal=0, grand_total=0, **kw)
        db.add(s)
        db.flush()
        for (m, b), qty, total, extra in lines:
            db.add(PharmacySaleItem(sale_id=s.id, medicine_id=m.id, batch_id=b.id, quantity=qty, rate=1,
                                    line_total=total, **extra))

    party = dict(doctor_name="DR.A.RAVI KANTH MD,DM", doctor_number="40161", patient_name="V.RAMESH",
                 patient_phone="9000000000", patient_address="KOTHAGUDEM")
    # Entered out of date order on purpose.
    sale("SALE-150902-0001", datetime(2015, 9, 2, 10), [(h, 3, 50, {})], patient_name="K.RAJABABU")
    sale("SALE-150407-0007", datetime(2015, 4, 7, 23, 30), [
        (h1, 60, 100, {}), (h1, 30, 200, {"sale_qty_strips": 2}), (plain, 1, 999, {}),
    ], bill_discount_amount=129.9, **party)
    sale("SALE-150408-0001", datetime(2015, 4, 8), [(h1, 5, 500, {})], status="voided", **party)
    db.commit()
    db.close()


def _get(client, user="testreceptionist", **params):
    r = client.get(URL, headers=_headers(user), params={**PERIOD, **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_layout_matches_the_printed_register(client, sales):
    lines = _get(client)["lines"]
    assert lines[2] == " " * 12 + "(Schedule H & H1 Drugs - From 01/04/2015 to 24/12/2015)"
    assert lines[3] == " " * 36 + "(SALES)"
    rule = "-" * 132
    assert lines[4:7] == [
        rule,
        "S.No. B.No/Date    Doctor/Patient Name & Address    Medicine Name            Type"
        "     Qty Batchno      Mfg. By   Expiry    Signature",
        rule,
    ]
    assert lines[7:] == [
        "    1 150407-0007  Dr:DR.A.RAVI KANTH MD,DM         GLUCORYL-M1 (1*15) TAB 1* TAB      60 SIG2280A     SUN PHARM Oct,2027",
        "      07/04/2015   Regno.:40161                     GLUCORYL-M1 (1*15) TAB 1* STR       2 SIG2280A     SUN PHARM Oct,2027",
        "                   Pt:V.RAMESH",
        "                   Ph:9000000000",
        "                   KOTHAGUDEM",
        "",
        "    2 150902-0001  Dr:                              BENDEX SUSPENSION 10ML    SYP       3 SIG2280A     CIPLA     Oct,2027",
        "      02/09/2015   Pt:K.RAJABABU",
        rule,
        " " * 83 + "Total :" + "320.00".rjust(12),  # 10% bill discount on the first bill
        rule,
        "*** End of Report ***",
    ]


def test_schedule_choice(client, sales):
    assert _get(client, schedule="h1")["bills"] == 1
    assert _get(client, schedule="h")["total"] == 50
    every = _get(client, schedule="all")
    assert any("PLAIN CREAM" in line for line in every["lines"]) and every["marked_medicines"] is None
    empty = _get(client, date_from="2015-01-01", date_to="2015-01-02")
    assert empty["bills"] == 0 and empty["marked_medicines"] >= 2


def test_pdf_pages_and_unsupported_letters():
    from app.services.pharmacy_h1_register import _clean, register_pdf
    assert register_pdf([_clean("రమేష్ x")] * 73).getvalue().count(b"/Type /Page\n") == 1
    assert register_pdf(["x"] * 74).getvalue().count(b"/Type /Page\n") == 2
    assert register_pdf(["x"] * (73 + 76 + 1)).getvalue().count(b"/Type /Page\n") == 3


def test_access_and_limits(client, sales):
    for path in (URL, f"{URL}/pdf"):
        assert client.get(path, headers=_headers("testreceptionist"), params=PERIOD).status_code == 200
        assert client.get(path, headers=_headers("testdoctor"), params=PERIOD).status_code == 403
    h = _headers("testreceptionist")
    assert client.get(URL, headers=h, params={"date_from": "2015-01-02", "date_to": "2015-01-01"}).status_code == 400
    assert client.get(URL, headers=h, params={"date_from": "2013-01-01", "date_to": "2015-01-01"}).status_code == 400
    assert client.get(URL, headers=h, params={**PERIOD, "schedule": "x"}).status_code == 422
