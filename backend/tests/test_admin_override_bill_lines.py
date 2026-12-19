"""Admission-bill line source linkage + admin re-pricing.

* every line the bill writer emits carries source_ref_type / source_ref_id;
* admin edit / delete of a visit, OT, food order, ancillary charge or lab
  order hits its own line even when another line has the same name + amount;
* legacy bills (pointers NULL) still resolve via the name + amount fallback;
* admission date / room edits, bed-transfer delete and discharge-date edits
  rewrite room lines and totals on issued bills;
* removing a package after billing re-prices what it covered.
"""
import uuid
from datetime import date, datetime, timedelta

import pytest

from app.models.billing import Bill, BillItem, Payment
from app.models.inpatient import (
    AdmissionAncillaryCharge, BedTransferHistory, DischargeRecord, FoodOrder, OTSchedule, PatientVisit,
)
from app.models.lab import LabTest, LabTestCategory, PatientLabOrder
from app.models.patient import Patient
from app.utils.time import system_now
from tests.admin_override_helpers import delete_with_reason

API = "/api/inpatient"
AO = "/api/admin-override/inpatient"
LAB_AO = "/api/admin-override/lab"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _uid(p=""):
    return f"{p}{uuid.uuid4().hex[:8]}"


def _insert(S, model, **kw):
    s = S()
    try:
        obj = model(**kw)
        s.add(obj)
        s.commit()
        return obj.id
    finally:
        s.close()


def _row(S, model, rid):
    s = S()
    try:
        obj = s.query(model).filter(model.id == rid).first()
        if obj is not None:
            s.expunge(obj)
        return obj
    finally:
        s.close()


def _lines(S, bill_id):
    s = S()
    try:
        rows = s.query(BillItem).filter(BillItem.bill_id == bill_id).order_by(BillItem.id).all()
        for r in rows:
            s.expunge(r)
        return rows
    finally:
        s.close()


def _line_for(S, bill_id, src_type, src_id):
    return [l for l in _lines(S, bill_id) if l.source_ref_type == src_type and l.source_ref_id == src_id]


def _total(S, bill_id):
    return round(float(_row(S, Bill, bill_id).total_amount), 2)


def _room(client, h, rate=100.0):
    r = client.post(f"{API}/rooms", json={
        "room_number": _uid("BL-"), "room_type": "general", "bed_count": 3, "room_charge_per_day": rate,
    }, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _admit(client, h, S, seed, room_id):
    pid = _insert(S, Patient, patient_id=str(uuid.uuid4()), first_name="Line", last_name=_uid(),
                  date_of_birth=date(1980, 1, 1), gender="male", primary_phone="9111111111",
                  hospital_id=seed["hospital_id"])
    r = client.post(f"{API}/admissions", json={
        "patient_id": pid, "admitting_doctor_id": seed["doctor_user_id"], "room_id": room_id,
        "admission_type": "elective", "admission_reason": "bill line test",
    }, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["id"], pid


def _set_admission_date(S, adm_id, when):
    from app.models.inpatient import Admission
    s = S()
    try:
        s.query(Admission).filter(Admission.id == adm_id).update({Admission.admission_date: when})
        s.commit()
    finally:
        s.close()


_svc = {}


def _service(client, h):
    if "id" not in _svc:
        r = client.post(f"{API}/ancillary-services", json={
            "service_name": "BL Nebulisation", "category": "procedure", "default_charge": 250.0,
        }, headers=h)
        assert r.status_code == 201, r.text
        _svc["id"] = r.json()["id"]
    return _svc["id"]


def _lab_test(S, seed, cost=400.0):
    s = S()
    try:
        hid = seed["hospital_id"]
        cat = s.query(LabTestCategory).filter_by(hospital_id=hid).first()
        if not cat:
            cat = LabTestCategory(name="General", hospital_id=hid)
            s.add(cat)
            s.flush()
        t = LabTest(name=_uid("BLTest-"), test_code=_uid("T"), category_id=cat.id, cost=cost,
                    hospital_id=hid, is_active=True)
        s.add(t)
        s.commit()
        return t.id
    finally:
        s.close()


def _sources(client, h, S, seed, adm, pid, *, twins=True):
    """Visits / OT / food / ancillary / lab — two identical of each when twins
    (food orders are unique per meal slot, so the twins differ by meal type)."""
    c = {"hid": seed["hospital_id"], "uid": seed["admin_user_id"], "doc": seed["doctor_user_id"]}
    n = 2 if twins else 1
    now = datetime.now()
    out = {"visit": [], "ot": [], "food_order": [], "ancillary": [], "lab_order": []}
    for i in range(n):
        # procedure visits bill per visit (no per-day collapse)
        out["visit"].append(_insert(S, PatientVisit, admission_id=adm, patient_id=pid, visitor_id=c["doc"],
                                    visit_type="procedure", charge_amount=300, created_by_id=c["uid"],
                                    hospital_id=c["hid"], visit_datetime=now))
        out["ot"].append(_insert(S, OTSchedule, admission_id=adm, patient_id=pid, surgeon_id=c["doc"],
                                 ot_room_number="OT1", procedure_name="Dressing", scheduled_date=now,
                                 status="completed", surgeon_fee=700, created_by_id=c["uid"],
                                 hospital_id=c["hid"]))
        out["food_order"].append(_insert(S, FoodOrder, admission_id=adm, hospital_id=c["hid"],
                                         meal_date=date.today(), meal_type=("lunch", "dinner")[i], price=80,
                                         status="delivered"))
        r = client.post(f"{API}/admissions/{adm}/ancillary-charges", json={
            "service_id": _service(client, h), "quantity": 1, "unit_price": 250.0,
        }, headers=h)
        assert r.status_code == 201, r.text
        out["ancillary"].append(r.json()["id"])
    test_id = _lab_test(S, seed)
    for _ in range(n):
        out["lab_order"].append(_insert(S, PatientLabOrder, order_number=_uid("BLLAB-"), patient_id=pid,
                                        test_id=test_id, admission_id=adm, amount=400.0,
                                        status="completed"))
    return out


def _finalize(client, h, adm, **body):
    r = client.post(f"{API}/admissions/{adm}/bill/finalize", json=body or None, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["bill_id"]


@pytest.fixture
def billed(client, auth_headers, TestSessionLocal, seed_data):
    S = TestSessionLocal
    room = _room(client, auth_headers)
    adm, pid = _admit(client, auth_headers, S, seed_data, room)
    src = _sources(client, auth_headers, S, seed_data, adm, pid)
    bill = _finalize(client, auth_headers, adm, tax_percentage=10)
    return {"adm": adm, "pid": pid, "room": room, "src": src, "bill": bill}


# ---------------------------------------------------------------------------
# Gap 5 — stamping
# ---------------------------------------------------------------------------
def test_new_bill_lines_carry_source(billed, TestSessionLocal):
    S = TestSessionLocal
    lines = _lines(S, billed["bill"])
    assert lines and all(l.source_ref_type for l in lines), [(l.item_name, l.source_ref_type) for l in lines]
    for kind, ids in billed["src"].items():
        for sid in ids:
            assert len(_line_for(S, billed["bill"], kind, sid)) == 1, (kind, sid)
    room = [l for l in lines if l.item_type == "room_charge"]
    assert room and all(l.source_ref_type == "room" and l.source_ref_id == billed["adm"] for l in room)


def test_reviewed_lines_path_stamps_sources(client, auth_headers, TestSessionLocal, seed_data):
    S = TestSessionLocal
    room = _room(client, auth_headers)
    adm, pid = _admit(client, auth_headers, S, seed_data, room)
    src = _sources(client, auth_headers, S, seed_data, adm, pid, twins=False)
    items = [
        {"source": "room", "item_type": "room_charge", "item_name": "Room", "quantity": 1,
         "unit_price": 100, "total_price": 100},
        {"source": "visit", "source_id": src["visit"][0], "item_type": "procedure",
         "item_name": "Visit", "unit_price": 300, "total_price": 300},
        {"source": "ancillary", "source_id": src["ancillary"][0], "item_type": "ancillary",
         "item_name": "Neb", "unit_price": 250, "total_price": 250},
        {"source": "custom", "item_type": "misc", "item_name": "Custom", "unit_price": 5, "total_price": 5},
    ]
    r = client.post(f"{API}/admissions/{adm}/bill/finalize", json={"items_override": items},
                    headers=auth_headers)
    assert r.status_code == 200, r.text
    bill = r.json()["bill_id"]
    by_name = {l.item_name: l for l in _lines(S, bill)}
    assert (by_name["Room"].source_ref_type, by_name["Room"].source_ref_id) == ("room", adm)
    assert (by_name["Visit"].source_ref_type, by_name["Visit"].source_ref_id) == ("visit", src["visit"][0])
    assert by_name["Neb"].source_ref_type == "ancillary"
    assert by_name["Custom"].source_ref_type is None


# ---------------------------------------------------------------------------
# Gap 5 — overrides hit the right twin line
# ---------------------------------------------------------------------------
CLINICAL = [
    ("visit", "visits", {"charge_amount": 450}, 450),
    ("ot", "ot", {"surgeon_fee": 900}, 900),
    ("food_order", "food-orders", {"price": 120}, 120),
]


@pytest.mark.parametrize("kind,entity,change,new_amt", CLINICAL)
def test_clinical_edit_and_delete_hit_own_line(kind, entity, change, new_amt, client, auth_headers,
                                                billed, TestSessionLocal):
    S = TestSessionLocal
    first, second = billed["src"][kind]
    twin_before = _line_for(S, billed["bill"], kind, first)[0]
    old_amt = float(_line_for(S, billed["bill"], kind, second)[0].total_price)
    t0 = _total(S, billed["bill"])

    r = client.put(f"{AO}/{entity}/{second}", json={"reason": "fee fix", **change}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert float(_line_for(S, billed["bill"], kind, second)[0].total_price) == new_amt
    twin = _line_for(S, billed["bill"], kind, first)[0]
    assert (twin.id, float(twin.total_price)) == (twin_before.id, float(twin_before.total_price))
    t1 = _total(S, billed["bill"])
    assert t1 == round(t0 + (new_amt - old_amt) * 1.10, 2)

    r = delete_with_reason(client, f"{AO}/{entity}/{second}", auth_headers)
    assert r.status_code == 200, r.text
    assert _line_for(S, billed["bill"], kind, second) == []
    assert _line_for(S, billed["bill"], kind, first)[0].id == twin_before.id
    assert _total(S, billed["bill"]) == round(t1 - new_amt * 1.10, 2)


def test_ancillary_edit_and_delete_hit_own_line(client, auth_headers, billed, TestSessionLocal):
    S = TestSessionLocal
    first, second = billed["src"]["ancillary"]
    twin_id = _line_for(S, billed["bill"], "ancillary", first)[0].id
    r = client.put(f"{AO}/ancillary-charges/{second}",
                   json={"reason": "qty fix", "quantity": 3}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert float(_line_for(S, billed["bill"], "ancillary", second)[0].total_price) == 750
    assert float(_line_for(S, billed["bill"], "ancillary", first)[0].total_price) == 250
    r = delete_with_reason(client, f"{AO}/ancillary-charges/{second}", auth_headers)
    assert r.status_code == 200, r.text
    assert _line_for(S, billed["bill"], "ancillary", second) == []
    assert _line_for(S, billed["bill"], "ancillary", first)[0].id == twin_id


def test_lab_edit_and_delete_hit_own_line(client, auth_headers, billed, TestSessionLocal):
    S = TestSessionLocal
    first, second = billed["src"]["lab_order"]
    t0 = _total(S, billed["bill"])
    r = client.put(f"{LAB_AO}/orders/{second}", json={"reason": "rate", "amount": 600}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert float(_line_for(S, billed["bill"], "lab_order", second)[0].total_price) == 600
    assert float(_line_for(S, billed["bill"], "lab_order", first)[0].total_price) == 400
    r = delete_with_reason(client, f"{LAB_AO}/orders/{second}", auth_headers)
    assert r.status_code == 200, r.text
    assert _line_for(S, billed["bill"], "lab_order", second) == []
    assert len(_line_for(S, billed["bill"], "lab_order", first)) == 1
    assert _total(S, billed["bill"]) < t0


def test_legacy_bill_without_pointers_still_resolves(client, auth_headers, billed, TestSessionLocal):
    """Bills written before linkage have NULL pointers → name + amount fallback,
    and the matched line gets stamped."""
    S = TestSessionLocal
    s = S()
    try:
        s.query(BillItem).filter(BillItem.bill_id == billed["bill"]).update(
            {BillItem.source_ref_type: None, BillItem.source_ref_id: None}, synchronize_session=False)
        s.commit()
    finally:
        s.close()
    t0 = _total(S, billed["bill"])
    ot = billed["src"]["ot"][0]
    r = client.put(f"{AO}/ot/{ot}", json={"reason": "fee", "surgeon_fee": 1000}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert _total(S, billed["bill"]) == round(t0 + 300 * 1.10, 2)
    assert float(_line_for(S, billed["bill"], "ot", ot)[0].total_price) == 1000  # stamped on match

    anc = billed["src"]["ancillary"][1]
    r = delete_with_reason(client, f"{AO}/ancillary-charges/{anc}", auth_headers)
    assert r.status_code == 200, r.text
    assert sum(1 for l in _lines(S, billed["bill"]) if l.item_type == "ancillary") == 1

    visit = billed["src"]["visit"][0]
    r = delete_with_reason(client, f"{AO}/visits/{visit}", auth_headers)
    assert r.status_code == 200, r.text
    assert sum(1 for l in _lines(S, billed["bill"]) if l.item_type == "procedure") == 1


# ---------------------------------------------------------------------------
# Gap 3 — room lines follow stay corrections
# ---------------------------------------------------------------------------
def _room_lines(S, bill_id):
    return [l for l in _lines(S, bill_id) if l.item_type == "room_charge"]


def _room_total(S, bill_id):
    return round(sum(float(l.total_price) for l in _room_lines(S, bill_id)), 2)


def test_admission_date_edit_rewrites_room_lines(client, auth_headers, TestSessionLocal, seed_data):
    S = TestSessionLocal
    room = _room(client, auth_headers, rate=200.0)
    adm, pid = _admit(client, auth_headers, S, seed_data, room)
    bill = _finalize(client, auth_headers, adm)
    assert _room_total(S, bill) == 200.0
    t0 = _total(S, bill)

    new_date = (system_now() - timedelta(days=3, hours=1)).replace(microsecond=0)
    r = client.put(f"{AO}/admissions/{adm}", json={"reason": "admitted earlier",
                                                   "admission_date": new_date.isoformat()},
                   headers=auth_headers)
    assert r.status_code == 200, r.text
    assert _room_total(S, bill) == 600.0
    assert _total(S, bill) == round(t0 + 400, 2)
    info = r.json()["bills"][0]
    assert info["bill_id"] == bill and info["total_before"] == t0 and info["total_after"] == t0 + 400
    assert all(l.source_ref_type == "room" for l in _room_lines(S, bill))


def test_admission_room_edit_reprices_room(client, auth_headers, TestSessionLocal, seed_data):
    S = TestSessionLocal
    room_a = _room(client, auth_headers, rate=100.0)
    room_b = _room(client, auth_headers, rate=350.0)
    adm, pid = _admit(client, auth_headers, S, seed_data, room_a)
    _set_admission_date(S, adm, datetime.now() - timedelta(days=2, hours=1))
    bill = _finalize(client, auth_headers, adm)
    assert _room_total(S, bill) == 200.0
    r = client.put(f"{AO}/admissions/{adm}", json={"reason": "wrong room", "room_id": room_b},
                   headers=auth_headers)
    assert r.status_code == 200, r.text
    assert _room_total(S, bill) == 700.0
    assert r.json()["bills"][0]["total_after"] == _total(S, bill)


def test_transfer_delete_and_discharge_date_edit_rewrite_room(client, auth_headers, TestSessionLocal, seed_data):
    S = TestSessionLocal
    room_a = _room(client, auth_headers, rate=100.0)
    room_b = _room(client, auth_headers, rate=500.0)
    adm, pid = _admit(client, auth_headers, S, seed_data, room_a)
    admitted = datetime.now() - timedelta(days=3, hours=2)
    _set_admission_date(S, adm, admitted)
    tr = _insert(S, BedTransferHistory, admission_id=adm, from_room_id=room_a, to_room_id=room_b,
                 reason="upgrade", transferred_at=admitted + timedelta(days=1, hours=1),
                 transferred_by_id=seed_data["admin_user_id"], status="completed",
                 from_room_charge_per_day=100.0, to_room_charge_per_day=500.0,
                 hospital_id=seed_data["hospital_id"])
    bill = _finalize(client, auth_headers, adm)
    # A stay-day belongs to the room held when it starts: days 1-2 in A, day 3 in B
    assert _room_total(S, bill) == 700.0
    t0 = _total(S, bill)

    r = delete_with_reason(client, f"{AO}/transfers/{tr}", auth_headers, "transfer never happened")
    assert r.status_code == 200, r.text
    assert _room_total(S, bill) == 300.0
    assert _total(S, bill) == round(t0 - 400, 2)
    assert r.json()["bills"][0]["total_before"] == t0

    # Discharge, bill, then move the discharge date back one day.
    s = S()
    try:
        s.add(DischargeRecord(admission_id=adm, discharge_type="normal",
                              discharge_date=admitted + timedelta(days=3, hours=1),
                              discharge_approved_by_id=seed_data["admin_user_id"]))
        from app.models.inpatient import Admission
        s.query(Admission).filter(Admission.id == adm).update({Admission.status: "discharged"})
        s.commit()
        dr = s.query(DischargeRecord).filter_by(admission_id=adm).first().id
    finally:
        s.close()
    r = client.put(f"{AO}/discharges/{dr}", json={
        "reason": "left a day earlier",
        "discharge_date": (admitted + timedelta(days=2, hours=1)).isoformat(),
    }, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert _room_total(S, bill) == 200.0
    assert float(_row(S, DischargeRecord, dr).total_charges) == round(_row(S, Bill, bill).subtotal, 2)


def test_interim_bill_room_capped_at_its_date(client, auth_headers, TestSessionLocal, seed_data):
    """Interim bills (legacy — no longer issued) keep covering only the stay up
    to their bill date when room lines are re-priced."""
    S = TestSessionLocal
    room = _room(client, auth_headers, rate=100.0)
    adm, pid = _admit(client, auth_headers, S, seed_data, room)
    _set_admission_date(S, adm, datetime.now() - timedelta(days=2, hours=1))
    interim = _finalize(client, auth_headers, adm)
    assert _room_total(S, interim) == 200.0
    s = S()
    try:
        s.query(Bill).filter(Bill.id == interim).update({
            Bill.bill_subtype: "interim", Bill.bill_date: datetime.now() - timedelta(days=1),
            Bill.payer_share_amount: None,
        })
        s.commit()
    finally:
        s.close()
    r = client.put(f"{AO}/admissions/{adm}", json={
        "reason": "earlier", "admission_date": (system_now() - timedelta(days=4, hours=1)).isoformat(),
    }, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert _room_total(S, interim) == 300.0  # 3 full days up to the interim's date, not 4


def test_room_rewrite_keeps_daily_collection(client, auth_headers, TestSessionLocal, seed_data):
    S = TestSessionLocal
    room = _room(client, auth_headers, rate=200.0)
    adm, pid = _admit(client, auth_headers, S, seed_data, room)
    bill = _finalize(client, auth_headers, adm)
    total = _total(S, bill)
    r = client.post(f"{API}/admissions/{adm}/deposits",
                    json={"amount": total, "payment_method": "cash", "deposit_type": "topup"},
                    headers=auth_headers)
    assert r.status_code == 201, r.text
    day = system_now().date().isoformat()

    def collected():
        rr = client.get("/api/hospital/billing/reports/daily-collection",
                        params={"date_from": day, "date_to": day, "patient_id": pid}, headers=auth_headers)
        assert rr.status_code == 200, rr.text
        return rr.json()["totals"]["net_collected"]

    c0 = collected()
    assert _row(S, Bill, bill).status == "paid"
    r = client.put(f"{AO}/admissions/{adm}", json={
        "reason": "earlier", "admission_date": (system_now() - timedelta(days=2, hours=1)).isoformat(),
    }, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert _total(S, bill) == round(total + 200, 2)
    assert collected() == c0  # money received is unchanged
    assert _row(S, Bill, bill).status in ("partial", "pending")  # bill now under-paid
    s = S()
    try:
        assert s.query(Payment).filter(Payment.bill_id == bill).count() == 0
    finally:
        s.close()


# ---------------------------------------------------------------------------
# Gap 4 — package removal re-prices covered items
# ---------------------------------------------------------------------------
def test_package_delete_reprices_covered_items(client, auth_headers, TestSessionLocal, seed_data):
    S = TestSessionLocal
    room = _room(client, auth_headers, rate=150.0)
    adm, pid = _admit(client, auth_headers, S, seed_data, room)
    _set_admission_date(S, adm, datetime.now() - timedelta(days=2, hours=1))
    src = _sources(client, auth_headers, S, seed_data, adm, pid, twins=False)
    pkg = client.post(f"{API}/packages", json={
        "package_name": _uid("BL Pkg "), "base_price": 5000,
        "included_services": ["room", "ot", "ancillary", "lab"], "included_stay_days": 0,
    }, headers=auth_headers)
    assert pkg.status_code == 201, pkg.text
    ap = client.post(f"{API}/admissions/{adm}/package",
                     json={"package_id": pkg.json()["id"], "agreed_price": 4000}, headers=auth_headers)
    assert ap.status_code == 201, ap.text
    bill = _finalize(client, auth_headers, adm)

    lines = _lines(S, bill)
    assert [l.item_type for l in lines if l.item_type == "package"] == ["package"]
    for kind in ("ot", "ancillary", "lab_order"):
        assert _line_for(S, bill, kind, src[kind][0]) == []  # covered → no line
    assert _room_lines(S, bill) == []
    sub0 = round(_row(S, Bill, bill).subtotal, 2)

    r = delete_with_reason(client, f"{AO}/admission-packages/{ap.json()['id']}", auth_headers, "no package")
    assert r.status_code == 200, r.text
    assert "warning" not in r.json()
    assert float(_line_for(S, bill, "ot", src["ot"][0])[0].total_price) == 700
    assert float(_line_for(S, bill, "ancillary", src["ancillary"][0])[0].total_price) == 250
    assert float(_line_for(S, bill, "lab_order", src["lab_order"][0])[0].total_price) == 400
    assert _room_total(S, bill) == 300.0
    # visit / food were never covered → untouched single lines
    assert len(_line_for(S, bill, "visit", src["visit"][0])) == 1
    assert len(_line_for(S, bill, "food_order", src["food_order"][0])) == 1
    sub1 = round(_row(S, Bill, bill).subtotal, 2)
    assert sub1 == round(sub0 - 4000 + 700 + 250 + 400 + 300, 2)
    info = r.json()["bills"][0]
    assert info["total_before"] == sub0 and info["total_after"] == sub1


def test_package_swap_reprices_coverage(client, auth_headers, TestSessionLocal, seed_data):
    S = TestSessionLocal
    room = _room(client, auth_headers, rate=150.0)
    adm, pid = _admit(client, auth_headers, S, seed_data, room)
    src = _sources(client, auth_headers, S, seed_data, adm, pid, twins=False)
    p1 = client.post(f"{API}/packages", json={"package_name": _uid("P1 "), "base_price": 1000,
                                              "included_services": ["ot"], "included_stay_days": 0},
                     headers=auth_headers).json()["id"]
    p2 = client.post(f"{API}/packages", json={"package_name": _uid("P2 "), "base_price": 1000,
                                              "included_services": ["ancillary"], "included_stay_days": 0},
                     headers=auth_headers).json()["id"]
    ap = client.post(f"{API}/admissions/{adm}/package", json={"package_id": p1, "agreed_price": 1000},
                     headers=auth_headers)
    assert ap.status_code == 201, ap.text
    bill = _finalize(client, auth_headers, adm)
    assert _line_for(S, bill, "ot", src["ot"][0]) == []
    assert len(_line_for(S, bill, "ancillary", src["ancillary"][0])) == 1

    r = client.put(f"{AO}/admission-packages/{ap.json()['id']}",
                   json={"reason": "wrong package", "package_id": p2}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert float(_line_for(S, bill, "ot", src["ot"][0])[0].total_price) == 700
    assert _line_for(S, bill, "ancillary", src["ancillary"][0]) == []
    assert r.json()["bills"][0]["total_after"] == _total(S, bill)
