"""Medicine item insights: KPIs, margin math (discounts + returns), sales
history, purchase ledger, stock by batch and supplier comparison.

Scenario (HSN 6% + 6% = 12%, tax-inclusive POS, 1 tab per strip):
  * Purchase P1 from supplier A: 10 strips @ ₹10 → cost_price ₹10/tab
  * Purchase P2 from supplier B: 20 strips @ ₹12 + 4 free → ₹10/tab effective
  * Sale S1 (batch P1): 5 @ ₹28, 20% line discount → line_total 112 incl. tax
      ex-tax revenue = 112 / 1.12 = 100.00 ; cost 5 × 10 = 50
  * Sale S2 (batch P1): 2 @ ₹28, bill discount ₹6.72 → line_total 56
      ex-tax 50.00 × (1 − 6.72/56 = 0.88) = 44.00 ; cost 2 × 10 = 20
  * Return R1 against S1: 1 @ ₹28, 20% disc, 12% tax → line_total 22.40
      ex-tax 20.00 ; restocked → cost reversal 10
  revenue = 100 + 44 − 20 = 124 ; COGS = 50 + 20 − 10 = 60
  margin = 64 ; margin % = 64 / 124 = 51.61
"""

import uuid
from datetime import date

import pytest


@pytest.fixture()
def ins_setup(db_session, seed_data):
    from app.models.pharmacy import (
        MedicineCategory, Medicine, PharmacySupplier, PharmacyHSN, PharmacyStore,
    )
    hid = seed_data["hospital_id"]
    master = db_session.query(PharmacyStore).filter(
        PharmacyStore.hospital_id == hid,
        PharmacyStore.is_default == True,  # noqa: E712
    ).first()
    if not master:
        master = PharmacyStore(
            hospital_id=hid, name="Main Store", code="MAIN",
            is_default=True, is_active=True, can_receive_supplier_purchase=True,
        )
        db_session.add(master)
        db_session.flush()
    cat = MedicineCategory(name=f"InsCat-{uuid.uuid4().hex[:5]}", hospital_id=hid)
    db_session.add(cat)
    db_session.flush()
    hsn = PharmacyHSN(code=f"I{uuid.uuid4().hex[:4]}", sgst_pct=6, cgst_pct=6, hospital_id=hid)
    db_session.add(hsn)
    db_session.flush()
    med = Medicine(
        medicine_code=f"IM{uuid.uuid4().hex[:6]}",
        name=f"InsMed-{uuid.uuid4().hex[:4]}",
        unit_price=20.0, rate_a=28.0, mrp=30.0, category_id=cat.id, hsn_id=hsn.id,
        hospital_id=hid,
    )
    db_session.add(med)
    sup_a = PharmacySupplier(name=f"SupA-{uuid.uuid4().hex[:4]}", hospital_id=hid)
    sup_b = PharmacySupplier(name=f"SupB-{uuid.uuid4().hex[:4]}", hospital_id=hid)
    db_session.add_all([sup_a, sup_b])
    db_session.commit()
    return {
        "medicine_id": med.id, "supplier_a": sup_a.id, "supplier_b": sup_b.id,
        "supplier_a_name": sup_a.name, "supplier_b_name": sup_b.name,
        "hsn_id": hsn.id, "store_id": master.id,
    }


def _purchase(client, H, s, supplier_id, *, qty, rate, free=0, batch=None, invoice=None):
    body = {
        "entry_date": date.today().isoformat(),
        "supplier_id": supplier_id,
        "invoice_number": invoice or f"INV-{uuid.uuid4().hex[:6]}",
        "payment_type": "cash",
        "purchase_type": "local",
        "store_id": s["store_id"],
        "items": [{
            "medicine_id": s["medicine_id"],
            "batch_number": batch or f"B-{uuid.uuid4().hex[:5]}",
            "expiry_date": "2028-12-31",
            "mrp": 30.0,
            "quantity": qty,
            "free_quantity": free,
            "purchase_rate": rate,
            "discount_pct": 0,
            "hsn_id": s["hsn_id"],
        }],
    }
    p = client.post("/api/pharmacy/purchases", headers=H, json=body)
    assert p.status_code == 201, p.text
    pid = p.json()["id"]
    c = client.post(f"/api/pharmacy/purchases/{pid}/confirm", headers=H)
    assert c.status_code == 200, c.text
    return client.get(f"/api/pharmacy/purchases/{pid}", headers=H).json()


def _sale(client, H, s, *, qty, rate, batch_id, discount_pct=0.0, bill_discount=0.0,
          patient="Pat One", doctor="Dr Who"):
    r = client.post("/api/pharmacy/sales", headers=H, json={
        "payment_type": "cash",
        "patient_name": patient,
        "patient_phone": "9000000001",
        "doctor_name": doctor,
        "store_id": s["store_id"],
        "tax_mode": "inclusive",
        "bill_discount_amount": bill_discount,
        "items": [{
            "medicine_id": s["medicine_id"], "quantity": qty, "rate": rate,
            "rate_tier": "A", "batch_id": batch_id, "discount_pct": discount_pct,
        }],
    })
    assert r.status_code in (200, 201), r.text
    return r.json()


@pytest.fixture()
def scenario(client, auth_headers, ins_setup, db_session):
    from app.models.pharmacy import PharmacyInventory

    H, s = auth_headers, ins_setup
    p1 = _purchase(client, H, s, s["supplier_a"], qty=10, rate=10.0, batch="BATCH-A")
    p2 = _purchase(client, H, s, s["supplier_b"], qty=20, rate=12.0, free=4, batch="BATCH-B")
    b1 = p1["items"][0]["inventory_id"]
    b2 = p2["items"][0]["inventory_id"]
    inv1 = db_session.query(PharmacyInventory).filter(PharmacyInventory.id == b1).one()
    inv2 = db_session.query(PharmacyInventory).filter(PharmacyInventory.id == b2).one()
    assert float(inv1.cost_price) == pytest.approx(10.0)
    assert float(inv2.cost_price) == pytest.approx(10.0)

    s1 = _sale(client, H, s, qty=5, rate=28.0, batch_id=b1, discount_pct=20.0)
    assert s1["items"][0]["line_total"] == pytest.approx(112.0)
    s2 = _sale(client, H, s, qty=2, rate=28.0, batch_id=b1, bill_discount=6.72,
               patient="Pat Two", doctor="Dr Strange")
    assert s2["grand_total"] == pytest.approx(49.28)

    draft = client.post("/api/pharmacy/sale-returns", headers=H, json={
        "sale_id": s1["id"], "store_id": s["store_id"], "reason": "unused",
        "tax_mode": "inclusive",
        "items": [{
            "sale_item_id": s1["items"][0]["id"], "medicine_id": s["medicine_id"],
            "batch_id": b1, "quantity": 1, "rate": 28.0, "discount_pct": 20.0,
            "sgst_pct": 6, "cgst_pct": 6, "restock": True,
        }],
    })
    assert draft.status_code == 201, draft.text
    assert draft.json()["grand_total"] == pytest.approx(22.4)
    conf = client.post(f"/api/pharmacy/sale-returns/{draft.json()['id']}/confirm", headers=H, json={
        "settlement_method": "cash", "settlement_amount": 22.4,
    })
    assert conf.status_code == 200, conf.text
    return {"s1": s1, "s2": s2, "b1": b1, "b2": b2, "p1": p1, "p2": p2}


def test_insights_margin_math(client, auth_headers, ins_setup, scenario):
    mid = ins_setup["medicine_id"]
    r = client.get(f"/api/pharmacy/medicines/{mid}/insights", headers=auth_headers)
    assert r.status_code == 200, r.text
    d = r.json()
    k = d["kpis"]
    assert k["qty_sold"] == 7
    assert k["qty_returned"] == 1
    assert k["net_qty"] == 6
    assert k["invoices"] == 2
    assert k["revenue"] == pytest.approx(124.0)
    assert k["returns_value"] == pytest.approx(20.0)
    assert k["cogs"] == pytest.approx(60.0)
    assert k["margin"] == pytest.approx(64.0)
    assert k["margin_pct"] == pytest.approx(51.61)
    assert k["avg_selling_price"] == pytest.approx(124.0 / 6, abs=1e-3)
    # gross 196; line disc 28; bill disc 6.72
    assert k["gross_sales"] == pytest.approx(196.0)
    assert k["discount"] == pytest.approx(34.72)
    # tax: S1 12.00 + S2 6.00 × 0.88 = 5.28
    assert k["tax"] == pytest.approx(17.28)
    # purchases: (10×10 + 20×12) / (10 + 24) tabs = 340 / 34 = 10/tab ; per-strip 340 / 30
    assert k["avg_purchase_cost"] == pytest.approx(10.0)
    assert k["avg_purchase_rate"] == pytest.approx(11.33)
    assert k["qty_purchased"] == 34
    assert k["last_purchase_supplier"] == ins_setup["supplier_b_name"]
    assert k["last_purchase_rate"] == pytest.approx(12.0)
    assert k["last_sale_date"]

    # stock: batch A 10 − 7 + 1 = 4 ; batch B 24
    st = d["stock"]
    by_batch = {b["batch_number"]: b for b in st["by_batch"]}
    assert by_batch["BATCH-A"]["quantity"] == 4
    assert by_batch["BATCH-B"]["quantity"] == 24
    assert st["quantity"] == 28
    assert st["value_cost"] == pytest.approx(280.0)
    assert st["value_mrp"] == pytest.approx(28 * 30.0)
    assert by_batch["BATCH-A"]["expiry_date"] == "2028-12-31"
    assert len(st["by_store"]) == 1 and st["by_store"][0]["quantity"] == 28
    # 30-day net movement 7 − 1 = 6 tabs → 0.2/day → 140 days of cover
    assert st["avg_daily_sales_30d"] == pytest.approx(0.2)
    assert st["days_of_cover"] == pytest.approx(140.0)

    # monthly trend: 12 buckets, current month carries everything
    trend = d["monthly_trend"]
    assert len(trend) == 12
    cur = trend[-1]
    assert cur["month"] == date.today().strftime("%Y-%m")
    assert cur["qty"] == 6
    assert cur["revenue"] == pytest.approx(124.0)
    assert cur["margin"] == pytest.approx(64.0)
    assert all(t["qty"] == 0 for t in trend[:-1])

    sups = {x["supplier_name"]: x for x in d["suppliers"]}
    a = sups[ins_setup["supplier_a_name"]]
    b = sups[ins_setup["supplier_b_name"]]
    assert a["avg_rate"] == pytest.approx(10.0) and a["qty_strips"] == 10
    assert b["avg_rate"] == pytest.approx(12.0) and b["free_strips"] == 4
    assert b["avg_effective_cost"] == pytest.approx(10.0)
    assert d["suppliers"][0]["supplier_name"] == ins_setup["supplier_a_name"]  # cheapest first

    docs = {x["name"]: x for x in d["top_doctors"]}
    assert docs["Dr Who"]["qty"] == 5 and docs["Dr Who"]["revenue"] == pytest.approx(100.0)
    assert docs["Dr Strange"]["revenue"] == pytest.approx(44.0)
    assert d["top_patients"][0]["name"] == "Pat One"


def test_insights_date_filter_excludes_out_of_range(client, auth_headers, ins_setup, scenario):
    mid = ins_setup["medicine_id"]
    r = client.get(f"/api/pharmacy/medicines/{mid}/insights", headers=auth_headers,
                   params={"date_from": "2020-01-01", "date_to": "2020-12-31"})
    assert r.status_code == 200, r.text
    k = r.json()["kpis"]
    assert k["qty_sold"] == 0 and k["revenue"] == 0 and k["margin"] == 0
    assert k["avg_purchase_cost"] is None
    # stock and last-purchase are point-in-time, not range-bound
    assert r.json()["stock"]["quantity"] == 28
    assert k["last_purchase_rate"] == pytest.approx(12.0)


def test_sales_history_lines(client, auth_headers, ins_setup, scenario):
    mid = ins_setup["medicine_id"]
    r = client.get(f"/api/pharmacy/medicines/{mid}/sales-history", headers=auth_headers,
                   params={"page_size": 1})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["total"] == 2 and len(d["rows"]) == 1
    assert d["totals"]["net_amount"] == pytest.approx(144.0)  # gross of returns
    assert d["totals"]["cost"] == pytest.approx(70.0)
    assert d["totals"]["returned_qty"] == 1

    full = client.get(f"/api/pharmacy/medicines/{mid}/sales-history", headers=auth_headers).json()
    rows = {row["sale_number"]: row for row in full["rows"]}
    l1 = rows[scenario["s1"]["sale_number"]]
    assert l1["net_amount"] == pytest.approx(100.0)
    assert l1["tax"] == pytest.approx(12.0)
    assert l1["discount"] == pytest.approx(28.0)
    assert l1["cost"] == pytest.approx(50.0)
    assert l1["margin"] == pytest.approx(50.0)
    assert l1["margin_pct"] == pytest.approx(50.0)
    assert l1["returned_qty"] == 1
    assert l1["batch_number"] == "BATCH-A"
    assert l1["doctor_name"] == "Dr Who"
    assert l1["cashier"]
    l2 = rows[scenario["s2"]["sale_number"]]
    assert l2["net_amount"] == pytest.approx(44.0)
    assert l2["line_total"] == pytest.approx(49.28)
    assert l2["discount"] == pytest.approx(6.72)
    assert l2["margin"] == pytest.approx(24.0)


def test_purchase_ledger_rate_change(client, auth_headers, ins_setup, scenario):
    mid = ins_setup["medicine_id"]
    r = client.get(f"/api/pharmacy/medicines/{mid}/purchase-ledger", headers=auth_headers)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["total"] == 2
    newest, oldest = d["rows"]
    assert newest["batch_number"] == "BATCH-B"
    assert newest["rate_change_pct"] == pytest.approx(20.0)
    assert newest["free_quantity"] == 4
    assert newest["effective_cost_per_tab"] == pytest.approx(10.0)
    assert newest["tax_pct"] == pytest.approx(12.0)
    assert newest["invoice_number"]
    assert oldest["rate_change_pct"] is None
    assert oldest["supplier_name"] == ins_setup["supplier_a_name"]


def test_insights_404_and_permission(client, auth_headers, ins_setup):
    r = client.get("/api/pharmacy/medicines/999999/insights", headers=auth_headers)
    assert r.status_code == 404
    r = client.get(f"/api/pharmacy/medicines/{ins_setup['medicine_id']}/insights")
    assert r.status_code in (401, 403)
