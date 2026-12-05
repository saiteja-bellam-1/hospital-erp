"""Tests for app/routes/pharmacy_inventory_reports.py (inventory / procurement analytics).

The session DB is shared with other tests, so every assertion is scoped to the
medicines / suppliers / doctor created by this module's fixture.
"""

import uuid
from datetime import date, timedelta

import pytest

TODAY = date.today()
YESTERDAY = TODAY - timedelta(days=1)


def _u(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:6]}"


@pytest.fixture(scope="module")
def inv_setup(client, auth_headers, seed_data, TestSessionLocal):
    """Build a small, isolated data set via the real API."""
    from app.models.pharmacy import (
        Medicine, MedicineCategory, PharmacyHSN, PharmacyInventory, PharmacyStore, PharmacySupplier,
        Prescription, PrescriptionItem,
    )
    from app.models.user import User, UserRole
    from app.utils.auth import get_password_hash

    H = auth_headers
    hid = seed_data["hospital_id"]
    db = TestSessionLocal()
    try:
        master = db.query(PharmacyStore).filter(
            PharmacyStore.hospital_id == hid, PharmacyStore.store_type == "master",
            PharmacyStore.is_active == True,  # noqa: E712
        ).order_by(PharmacyStore.is_default.desc(), PharmacyStore.id.asc()).first()
        if not master:
            master = PharmacyStore(hospital_id=hid, name="Main Store", code="MAIN", store_type="master",
                                   is_default=True, is_active=True, can_receive_supplier_purchase=True)
            db.add(master)
            db.flush()
        sat = PharmacyStore(hospital_id=hid, name=_u("Ward"), code=_u("W")[:10], store_type="satellite",
                            parent_store_id=master.id, is_active=True)
        db.add(sat)
        cat = MedicineCategory(name=_u("InvCat"), hospital_id=hid)
        db.add(cat)
        db.flush()
        hsn = PharmacyHSN(code=_u("H")[:8], sgst_pct=6, cgst_pct=6, hospital_id=hid)
        db.add(hsn)
        db.flush()

        def _med(name, **kw):
            m = Medicine(medicine_code=_u("IR")[:12], name=_u(name), unit_price=20.0, rate_a=25.0,
                         category_id=cat.id, hsn_id=hsn.id, hospital_id=hid, **kw)
            db.add(m)
            db.flush()
            return m

        med_fast = _med("FastMover", min_qty=500, reorder_qty=100)
        med_dead = _med("DeadItem")
        med_exp = _med("ExpItem")
        sup = PharmacySupplier(name=_u("InvSup"), hospital_id=hid, opening_balance=100.0,
                               opening_balance_dr_cr="Dr", mobile="9000000001")
        sup2 = PharmacySupplier(name=_u("InvSup2"), hospital_id=hid)
        db.add_all([sup, sup2])
        doc_role = db.query(UserRole).filter_by(name="doctor").first()
        doctor = User(username=_u("rxdoc"), password_hash=get_password_hash("x12345"),
                      email=f"{_u('d')}@t.com", first_name="Conv", last_name="Doctor",
                      role_id=doc_role.id, hospital_id=hid, is_active=True)
        db.add(doctor)
        db.commit()
        ids = {
            "hid": hid, "master": master.id, "sat": sat.id, "hsn": hsn.id,
            "fast": med_fast.id, "dead": med_dead.id, "exp": med_exp.id,
            "fast_name": med_fast.name, "sup": sup.id, "sup2": sup2.id, "sup_name": sup.name,
            "doctor": doctor.id,
        }
    finally:
        db.close()

    def purchase(med_id, qty, rate, supplier, payment_type="credit", expiry="2030-12-31", mrp=30.0):
        body = {
            "entry_date": TODAY.isoformat(), "supplier_id": supplier,
            "invoice_number": _u("INV"), "payment_type": payment_type, "purchase_type": "local",
            "store_id": ids["master"],
            "items": [{"medicine_id": med_id, "batch_number": _u("B"), "expiry_date": expiry,
                       "mrp": mrp, "quantity": qty, "free_quantity": 0, "purchase_rate": rate,
                       "discount_pct": 0, "hsn_id": ids["hsn"]}],
        }
        r = client.post("/api/pharmacy/purchases", headers=H, json=body)
        assert r.status_code == 201, r.text
        pid = r.json()["id"]
        c = client.post(f"/api/pharmacy/purchases/{pid}/confirm", headers=H)
        assert c.status_code == 200, c.text
        return client.get(f"/api/pharmacy/purchases/{pid}", headers=H).json()

    # Fast mover: two purchases (rate 10 -> 12 = +20%), one sale of 7.
    p1 = purchase(ids["fast"], 40, 10.0, ids["sup"])
    p2 = purchase(ids["fast"], 20, 12.0, ids["sup"])
    fast_batch = p1["items"][0]["inventory_id"]
    s = client.post("/api/pharmacy/sales", headers=H, json={
        "payment_type": "cash", "patient_name": "Inv Patient", "store_id": ids["master"],
        "items": [{"medicine_id": ids["fast"], "quantity": 7, "rate": 25.0, "rate_tier": "A",
                   "batch_id": fast_batch}],
    })
    assert s.status_code in (200, 201), s.text
    # Adjustment -2 on the fast batch.
    a = client.post("/api/pharmacy/inventory/adjust", headers=H,
                    json={"batch_id": fast_batch, "qty_change": -2, "reason": "Breakage"})
    assert a.status_code == 201, a.text
    # Transfer 5 to satellite (confirmed) and a draft transfer of 3.
    t = client.post("/api/pharmacy/transfers", headers=H, json={
        "entry_date": TODAY.isoformat(), "from_store_id": ids["master"], "to_store_id": ids["sat"],
        "items": [{"source_batch_id": fast_batch, "quantity": 5}],
    })
    assert t.status_code == 201, t.text
    tc = client.post(f"/api/pharmacy/transfers/{t.json()['id']}/confirm", headers=H)
    assert tc.status_code == 200, tc.text
    td = client.post("/api/pharmacy/transfers", headers=H, json={
        "entry_date": TODAY.isoformat(), "from_store_id": ids["master"], "to_store_id": ids["sat"],
        "items": [{"source_batch_id": fast_batch, "quantity": 3}],
    })
    assert td.status_code == 201, td.text

    # Dead item: purchased (cash, other supplier), never sold.
    purchase(ids["dead"], 15, 8.0, ids["sup2"], payment_type="cash")

    # Expiry item: one batch expiring in 20 days, one expired (write off), one expired kept.
    e1 = purchase(ids["exp"], 10, 5.0, ids["sup"], expiry=(TODAY + timedelta(days=20)).isoformat())
    e2 = purchase(ids["exp"], 4, 5.0, ids["sup"], expiry="2030-12-31")
    e3 = purchase(ids["exp"], 6, 5.0, ids["sup"], expiry="2030-12-31")
    db = TestSessionLocal()
    try:
        for p in (e2, e3):
            b = db.get(PharmacyInventory, p["items"][0]["inventory_id"])
            b.expiry_date = TODAY - timedelta(days=5)
        db.commit()
    finally:
        db.close()
    w = client.post("/api/pharmacy/inventory/expire-writeoff", headers=H,
                    json={"batch_ids": [e2["items"][0]["inventory_id"]], "reason": "Expired"})
    assert w.status_code == 201, w.text

    # Supplier payment 200 against p1.
    pay = client.post("/api/pharmacy/supplier-payments", headers=H, json={
        "supplier_id": ids["sup"], "amount": 200.0, "mode": "neft", "reference": "UTR-INV",
        "allocations": [{"purchase_id": p1["id"], "amount": 200.0}],
    })
    assert pay.status_code == 201, pay.text

    # Prescriptions by a dedicated doctor: one fully dispensed, one partial, one none, one cancelled.
    db = TestSessionLocal()
    try:
        def rx(status, lines):
            r = Prescription(prescription_number=_u("RXI"), patient_id=seed_data["patient_id"],
                             doctor_id=ids["doctor"], status=status)
            db.add(r)
            db.flush()
            for mid, qp, qd in lines:
                db.add(PrescriptionItem(prescription_id=r.id, medicine_id=mid, quantity_prescribed=qp,
                                        quantity_dispensed=qd, unit_price=2.0, total_price=qp * 2.0))
        rx("dispensed", [(ids["fast"], 10, 10)])
        rx("partial", [(ids["fast"], 10, 4), (ids["dead"], 5, 0)])
        rx("pending", [(ids["dead"], 6, 0)])
        rx("cancelled", [(ids["fast"], 8, 0)])
        db.commit()
    finally:
        db.close()

    ids.update({"p1": p1, "p2": p2, "fast_batch": fast_batch, "exp_soon_batch": e1["items"][0]["inventory_id"],
                "exp_writeoff_batch": e2["items"][0]["inventory_id"],
                "exp_kept_batch": e3["items"][0]["inventory_id"]})
    return ids


def _get(client, H, path, **params):
    r = client.get(path, headers=H, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _pdf(client, H, path, **params):
    r = client.get(path, headers=H, params=params)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/pdf")
    assert r.content[:4] == b"%PDF"


def test_expiry_report(client, auth_headers, inv_setup):
    s = inv_setup
    data = _get(client, auth_headers, "/api/pharmacy/reports/expiry", days=30, store_id=s["master"])
    expired_ids = {r["batch_id"] for r in data["expired"]}
    assert s["exp_kept_batch"] in expired_ids
    assert s["exp_writeoff_batch"] not in expired_ids  # written off -> qty 0
    kept = next(r for r in data["expired"] if r["batch_id"] == s["exp_kept_batch"])
    assert kept["qty"] == 6 and kept["cost_value"] == pytest.approx(30.0)
    assert kept["days_to_expiry"] == -5
    soon = next(r for r in data["expiring"] if r["batch_id"] == s["exp_soon_batch"])
    assert soon["days_to_expiry"] == 20 and soon["supplier_name"] == s["sup_name"]
    rts = next(r for r in data["return_to_supplier"] if r["batch_id"] == s["exp_soon_batch"])
    assert rts["purchase_number"] and rts["supplier_phone"] == "9000000001"
    month = TODAY.strftime("%Y-%m")
    loss = next(m for m in data["monthly_loss"] if m["month"] == month)
    assert loss["qty_written_off"] >= 4 and loss["loss_value_cost"] >= 20.0

    # A 10-day window excludes the batch expiring in 20 days.
    narrow = _get(client, auth_headers, "/api/pharmacy/reports/expiry", days=10)
    assert s["exp_soon_batch"] not in {r["batch_id"] for r in narrow["expiring"]}
    _pdf(client, auth_headers, "/api/pharmacy/reports/expiry/pdf", days=30)


def test_dead_stock(client, auth_headers, inv_setup):
    s = inv_setup
    data = _get(client, auth_headers, "/api/pharmacy/reports/dead-stock", days=90)
    by_id = {r["medicine_id"]: r for r in data["rows"]}
    assert s["dead"] in by_id
    assert s["fast"] not in by_id  # sold today
    dead = by_id[s["dead"]]
    assert dead["last_sale_date"] is None
    assert dead["stock_qty"] == 15 and dead["value_cost"] == pytest.approx(120.0)
    assert dead["last_purchase_date"] == TODAY.isoformat()
    assert dead["recently_purchased"] is True
    hidden = _get(client, auth_headers, "/api/pharmacy/reports/dead-stock", days=90,
                  exclude_recent_purchases=True)
    assert s["dead"] not in {r["medicine_id"] for r in hidden["rows"]}
    _pdf(client, auth_headers, "/api/pharmacy/reports/dead-stock/pdf", days=90)


def test_stock_statement_reconciles(client, auth_headers, inv_setup):
    s = inv_setup
    data = _get(client, auth_headers, "/api/pharmacy/reports/stock-statement",
                date_from=TODAY.isoformat(), date_to=TODAY.isoformat(), medicine_q=s["fast_name"])
    row = next(r for r in data["rows"] if r["medicine_id"] == s["fast"])
    assert row["opening_qty"] == 0
    assert row["purchase_in"] == 60
    assert row["sale_out"] == 7
    assert row["adjustment"] == -2
    # All stores: transfer appears as both out (master) and in (satellite).
    assert row["transfer_out"] == 5 and row["transfer_in"] == 5
    expected = (row["opening_qty"] + row["purchase_in"] - row["sale_out"] + row["sale_return_in"]
                - row["purchase_return_out"] + row["transfer_in"] - row["transfer_out"]
                + row["adjustment"] - row["expiry_writeoff"] + row["other"])
    assert row["closing_qty"] == pytest.approx(expected) == pytest.approx(51)
    # Value: batch1 (40 @10) now 26 tablets, batch2 20 @12, satellite batch 5 @10.
    assert row["closing_value"] == pytest.approx(26 * 10 + 20 * 12 + 5 * 10)

    # Master store only: transfer is only outward.
    m = _get(client, auth_headers, "/api/pharmacy/reports/stock-statement",
             date_from=TODAY.isoformat(), medicine_id=s["fast"], store_id=s["master"])
    mrow = m["rows"][0]
    assert mrow["transfer_out"] == 5 and mrow["transfer_in"] == 0 and mrow["closing_qty"] == 46

    # Expiry item: write-off column.
    e = _get(client, auth_headers, "/api/pharmacy/reports/stock-statement",
             date_from=TODAY.isoformat(), medicine_id=s["exp"])
    assert e["rows"][0]["expiry_writeoff"] == 4 and e["rows"][0]["closing_qty"] == 16

    # Yesterday: everything happened today, so nothing was in stock.
    y = _get(client, auth_headers, "/api/pharmacy/reports/stock-statement",
             date_from=YESTERDAY.isoformat(), date_to=YESTERDAY.isoformat(), medicine_id=s["fast"])
    assert y["rows"] == []

    bad = client.get("/api/pharmacy/reports/stock-statement", headers=auth_headers,
                     params={"date_from": TODAY.isoformat(), "date_to": YESTERDAY.isoformat()})
    assert bad.status_code == 400
    _pdf(client, auth_headers, "/api/pharmacy/reports/stock-statement/pdf",
         date_from=TODAY.isoformat(), medicine_q=s["fast_name"])


def test_stock_valuation_as_of(client, auth_headers, inv_setup):
    s = inv_setup
    now = _get(client, auth_headers, "/api/pharmacy/reports/stock-valuation", medicine_q=s["fast_name"])
    row = next(r for r in now["rows"] if r["medicine_id"] == s["fast"])
    assert row["qty"] == 51 and row["value_cost"] == pytest.approx(550.0)
    past = _get(client, auth_headers, "/api/pharmacy/reports/stock-valuation",
                as_of=YESTERDAY.isoformat(), medicine_q=s["fast_name"])
    assert s["fast"] not in {r["medicine_id"] for r in past["rows"]}
    _pdf(client, auth_headers, "/api/pharmacy/reports/stock-valuation/pdf", as_of=TODAY.isoformat())


def test_reorder_suggestions(client, auth_headers, inv_setup):
    s = inv_setup
    data = _get(client, auth_headers, "/api/pharmacy/reports/reorder-suggestions",
                window_days=7, lead_time_days=7, cover_days=30, store_id=s["master"])
    row = next(r for r in data["rows"] if r["medicine_id"] == s["fast"])
    assert row["avg_daily_sales"] == pytest.approx(1.0)  # 7 sold / 7 days
    assert row["stock_on_hand"] == 46
    assert row["reorder_point"] == 500  # min_qty dominates
    # target = max(1*37, 500+100) = 600 -> 600 - 46
    assert row["suggested_qty"] == 554
    assert row["last_supplier"] == s["sup_name"] and row["preferred_supplier"] == s["sup_name"]
    assert row["last_purchase_rate"] == 12.0
    # Dead item has no consumption and no levels -> not suggested.
    assert s["dead"] not in {r["medicine_id"] for r in data["rows"]}
    _pdf(client, auth_headers, "/api/pharmacy/reports/reorder-suggestions/pdf", window_days=7)


def test_adjustment_transfer_register(client, auth_headers, inv_setup):
    s = inv_setup
    data = _get(client, auth_headers, "/api/pharmacy/reports/adjustment-transfer-register",
                date_from=TODAY.isoformat(), date_to=TODAY.isoformat())
    adj = [r for r in data["adjustments"] if r["type"] == "adjustment" and r["medicine_name"] == s["fast_name"]]
    assert adj and adj[0]["qty_change"] == -2 and adj[0]["value_change"] == pytest.approx(-20.0)
    assert adj[0]["reason"] == "Breakage"
    assert any(r["type"] == "expiry_writeoff" and r["qty_change"] == -4 for r in data["adjustments"])
    mine = [r for r in data["transfers"] if r["medicine_name"] == s["fast_name"]]
    assert {r["status"] for r in mine} == {"confirmed", "draft"}
    draft = next(r for r in mine if r["status"] == "draft")
    assert draft["value"] == pytest.approx(30.0)
    assert data["summary"]["pending_transfer_value"] >= 30.0
    sat = _get(client, auth_headers, "/api/pharmacy/reports/adjustment-transfer-register",
               store_id=s["sat"])
    assert all(r["direction"] == "in" for r in sat["transfers"])
    assert sat["adjustments"] == [] or all(r["store"] for r in sat["adjustments"])
    _pdf(client, auth_headers, "/api/pharmacy/reports/adjustment-transfer-register/pdf")


def test_supplier_ledger(client, auth_headers, inv_setup):
    s = inv_setup
    p1, p2 = s["p1"], s["p2"]
    data = _get(client, auth_headers, "/api/pharmacy/reports/supplier-ledger", supplier_id=s["sup"])
    summ = data["summary"]
    assert summ["opening_balance"] == pytest.approx(100.0)
    purchases = [r for r in data["rows"] if r["type"] == "purchase"]
    assert len(purchases) == 5  # p1, p2 + three expiry-item purchases
    assert summ["payments"] == pytest.approx(200.0)
    assert summ["closing_balance"] == pytest.approx(100.0 + summ["purchases"] - 200.0)
    assert data["rows"][-1]["balance"] == pytest.approx(summ["closing_balance"])
    assert any(r["credit"] == pytest.approx(p1["grand_total"]) for r in purchases)
    assert any(r["credit"] == pytest.approx(p2["grand_total"]) for r in purchases)

    # Period starting tomorrow: everything rolls into the opening balance.
    later = _get(client, auth_headers, "/api/pharmacy/reports/supplier-ledger", supplier_id=s["sup"],
                 date_from=(TODAY + timedelta(days=1)).isoformat())
    assert later["rows"] == []
    assert later["summary"]["opening_balance"] == pytest.approx(summ["closing_balance"])

    # Cash purchase supplier nets to zero.
    cash = _get(client, auth_headers, "/api/pharmacy/reports/supplier-ledger", supplier_id=s["sup2"])
    assert cash["summary"]["closing_balance"] == pytest.approx(0.0)
    assert {r["type"] for r in cash["rows"]} == {"purchase", "cash_purchase_payment"}

    allsup = _get(client, auth_headers, "/api/pharmacy/reports/supplier-ledger")
    row = next(r for r in allsup["rows"] if r["supplier_id"] == s["sup"])
    assert row["closing_balance"] == pytest.approx(summ["closing_balance"])
    assert client.get("/api/pharmacy/reports/supplier-ledger", headers=auth_headers,
                      params={"supplier_id": 999999}).status_code == 404
    _pdf(client, auth_headers, "/api/pharmacy/reports/supplier-ledger/pdf", supplier_id=s["sup"])
    _pdf(client, auth_headers, "/api/pharmacy/reports/supplier-ledger/pdf")


def test_purchase_price_history(client, auth_headers, inv_setup):
    s = inv_setup
    data = _get(client, auth_headers, "/api/pharmacy/reports/purchase-price-history",
                medicine_id=s["fast"], threshold_pct=10)
    rows = data["rows"]
    assert len(rows) == 2
    assert rows[0]["prev_rate"] is None and rows[0]["flagged"] is False
    assert rows[1]["purchase_rate"] == 12.0 and rows[1]["prev_rate"] == 10.0
    assert rows[1]["rate_change_pct"] == pytest.approx(20.0)
    assert rows[1]["flagged"] is True
    assert data["summary"]["flagged"] == 1
    high = _get(client, auth_headers, "/api/pharmacy/reports/purchase-price-history",
                medicine_id=s["fast"], threshold_pct=25, only_flagged=True)
    assert high["rows"] == []
    other_sup = _get(client, auth_headers, "/api/pharmacy/reports/purchase-price-history",
                     medicine_id=s["fast"], supplier_id=s["sup2"])
    assert other_sup["rows"] == []
    _pdf(client, auth_headers, "/api/pharmacy/reports/purchase-price-history/pdf", medicine_q=s["fast_name"])


def test_rx_conversion(client, auth_headers, inv_setup):
    s = inv_setup
    data = _get(client, auth_headers, "/api/pharmacy/reports/rx-conversion", doctor_id=s["doctor"])
    summ = data["summary"]
    assert summ["rx_written"] == 4 and summ["rx_cancelled"] == 1
    assert summ["rx_fully_dispensed"] == 1 and summ["rx_partially_dispensed"] == 1
    assert summ["rx_not_dispensed"] == 1
    assert summ["rx_conversion_pct"] == pytest.approx(66.7)
    # qty: prescribed 10+10+5+6 = 31, dispensed 14
    assert summ["qty_prescribed"] == 31 and summ["qty_dispensed"] == 14
    assert summ["qty_conversion_pct"] == pytest.approx(45.2)
    assert summ["value_lost"] == pytest.approx(17 * 2.0)
    doc = data["by_doctor"][0]
    assert doc["doctor_id"] == s["doctor"] and doc["doctor_name"] == "Conv Doctor"
    lost = {r["medicine_id"]: r for r in data["lost_medicines"]}
    assert lost[s["dead"]]["qty_lost"] == 11 and lost[s["dead"]]["rx_count"] == 2
    assert lost[s["fast"]]["qty_lost"] == 6
    ip = _get(client, auth_headers, "/api/pharmacy/reports/rx-conversion", doctor_id=s["doctor"], source="ip")
    assert ip["summary"]["rx_written"] == 0
    _pdf(client, auth_headers, "/api/pharmacy/reports/rx-conversion/pdf", doctor_id=s["doctor"])
