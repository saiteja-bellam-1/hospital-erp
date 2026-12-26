"""
A1 — pharmacy sales reporting correctness + new registers.

- Sales / margin / daily-closeout are net of confirmed sale returns.
- Sales report group_by patient / manufacturer / category / store.
- Sale-return + purchase-return registers, discount register, void register
  (all under /api/pharmacy/reports/*, served by pharmacy_reports_ext.py).
"""

import uuid
from datetime import date

import pytest

from tests.test_pharmacy_reports import _confirm_purchase, reports_setup  # noqa: F401


def _sale(client, headers, setup, *, qty=5, rate=30.0, patient=None, discount_pct=0.0):
    r = client.post("/api/pharmacy/sales", headers=headers, json={
        "payment_type": "cash",
        "patient_name": patient or f"Pt-{uuid.uuid4().hex[:6]}",
        "patient_phone": "9000000002", "patient_address": "Addr",
        "doctor_name": "Dr Ext", "doctor_number": "REG-2",
        "items": [{
            "medicine_id": setup["medicine_id"], "quantity": qty,
            "rate": rate, "rate_tier": "A", "discount_pct": discount_pct,
        }],
    })
    assert r.status_code == 201, r.text
    return r.json()


def _return(client, headers, setup, sale, *, qty=2, confirm=True, method="cash"):
    it = sale["items"][0]
    d = client.post("/api/pharmacy/sale-returns", headers=headers, json={
        "sale_id": sale["id"],
        "reason": "unused",
        "items": [{
            "sale_item_id": it["id"], "medicine_id": setup["medicine_id"],
            "batch_id": it["batch_id"], "quantity": qty, "rate": it["rate"],
            "discount_pct": it.get("discount_pct") or 0, "restock": True,
            # the return screen copies the sale line's GST
            "sgst_pct": it.get("sgst_pct") or 0, "cgst_pct": it.get("cgst_pct") or 0,
        }],
    })
    assert d.status_code == 201, d.text
    rid = d.json()["id"]
    if confirm:
        c = client.post(f"/api/pharmacy/sale-returns/{rid}/confirm", headers=headers, json={
            "settlement_method": method,
        })
        assert c.status_code == 200, c.text
        return c.json()
    return d.json()


def _med_name(db_session, setup):
    from app.models.pharmacy import Medicine
    return db_session.query(Medicine).filter(Medicine.id == setup["medicine_id"]).one().name


# --------------------------------------------------------------------------
# P1 — returns netting
# --------------------------------------------------------------------------

def test_sales_report_nets_confirmed_returns(client, auth_headers, reports_setup, db_session):
    H = auth_headers
    _confirm_purchase(client, H, reports_setup, qty=20, rate=10.0)
    sale = _sale(client, H, reports_setup, qty=5, rate=30.0)
    ret = _return(client, H, reports_setup, sale, qty=2)
    # a draft return must not be netted
    _return(client, H, reports_setup, sale, qty=1, confirm=False)
    name = _med_name(db_session, reports_setup)

    rows = client.get("/api/pharmacy/reports/sales", headers=H,
                      params={"group_by": "medicine"}).json()
    row = next(r for r in rows if r["bucket"] == name)
    assert abs(row["grand_total"] - 150.0) < 0.01
    assert row["returns_count"] == 1
    assert abs(row["returns_total"] - ret["grand_total"]) < 0.01
    assert abs(row["returns_total"] - 60.0) < 0.01
    assert abs(row["net_total"] - 90.0) < 0.01


def test_sales_report_returns_bucketed_by_return_date(client, auth_headers, reports_setup):
    H = auth_headers
    _confirm_purchase(client, H, reports_setup, qty=20, rate=10.0)
    sale = _sale(client, H, reports_setup, qty=3, rate=30.0)
    _return(client, H, reports_setup, sale, qty=1)
    today = date.today().isoformat()
    rows = client.get("/api/pharmacy/reports/sales", headers=H,
                      params={"group_by": "day", "date_from": today, "date_to": today}).json()
    row = next(r for r in rows if r["bucket"] == today)
    assert row["returns_count"] >= 1
    assert abs(row["net_total"] - (row["grand_total"] - row["returns_total"])) < 0.01


def test_margin_report_reverses_returned_cost(client, auth_headers, reports_setup, db_session):
    H = auth_headers
    _confirm_purchase(client, H, reports_setup, qty=10, rate=10.0)
    sale = _sale(client, H, reports_setup, qty=5, rate=30.0)
    _return(client, H, reports_setup, sale, qty=2)
    name = _med_name(db_session, reports_setup)

    rows = client.get("/api/pharmacy/reports/margin", headers=H,
                      params={"group_by": "medicine"}).json()
    row = next(r for r in rows if r["bucket"] == name)
    # gross fields are before returns; revenue excludes the 12% GST in the price
    assert abs(row["revenue"] - 150.0 / 1.12) < 0.01
    assert abs(row["units_sold"] - 5) < 0.001
    cost_unit = row["cost"] / 5
    assert cost_unit > 0
    assert abs(row["returned_units"] - 2) < 0.001
    assert abs(row["returns_revenue"] - 60.0 / 1.12) < 0.01
    assert abs(row["returns_cost"] - 2 * cost_unit) < 0.01
    assert abs(row["net_revenue"] - 90.0 / 1.12) < 0.01
    assert abs(row["net_cost"] - 3 * cost_unit) < 0.01
    assert abs(row["margin"] - (90.0 / 1.12 - 3 * cost_unit)) < 0.01
    assert abs(row["gross_margin"] - (150.0 / 1.12 - 5 * cost_unit)) < 0.01


def test_daily_closeout_shows_refunds_and_net_cash(client, auth_headers, reports_setup):
    H = auth_headers
    _confirm_purchase(client, H, reports_setup, qty=20, rate=10.0)
    sale = _sale(client, H, reports_setup, qty=4, rate=25.0)

    me = client.get("/api/auth/me", headers=H).json()["id"]

    def _my_row():
        # the test user both sold and confirmed the return; filter by them so
        # rows left by other tests in the shared DB don't interfere
        rows = client.get("/api/pharmacy/reports/daily-closeout", headers=H,
                          params={"cashier_id": me}).json()
        return next(r for r in rows if r["cashier_id"] == me)

    before = _my_row()
    _return(client, H, reports_setup, sale, qty=1, method="cash")
    row = _my_row()
    assert row["returns_count"] == before["returns_count"] + 1
    assert abs(row["returns_total"] - before["returns_total"] - 25.0) < 0.01
    assert abs(row["cash_refunded"] - before["cash_refunded"] - 25.0) < 0.01
    assert any(b["payment_type"] == "cash" for b in row["refunds_by_method"])
    assert abs(row["net_cash"] - (row["cash_collected"] - row["cash_refunded"])) < 0.01
    assert abs(row["net_after_returns"] - (row["net"] - row["returns_total"])) < 0.01


# --------------------------------------------------------------------------
# New group_by dimensions
# --------------------------------------------------------------------------

def test_sales_report_new_group_by(client, auth_headers, reports_setup, db_session):
    from app.models.pharmacy import Medicine, MedicineCategory
    H = auth_headers
    mfr = f"Mfr-{uuid.uuid4().hex[:6]}"
    med = db_session.query(Medicine).filter(Medicine.id == reports_setup["medicine_id"]).one()
    med.manufacturer = mfr
    db_session.commit()
    cat_name = db_session.query(MedicineCategory).filter(
        MedicineCategory.id == reports_setup["category_id"]).one().name

    _confirm_purchase(client, H, reports_setup, qty=20, rate=10.0)
    patient = f"GrpPt-{uuid.uuid4().hex[:6]}"
    sale = _sale(client, H, reports_setup, qty=2, rate=40.0, patient=patient)
    _return(client, H, reports_setup, sale, qty=1)

    def rows_for(g):
        r = client.get("/api/pharmacy/reports/sales", headers=H, params={"group_by": g})
        assert r.status_code == 200, r.text
        return r.json()

    p = next(r for r in rows_for("patient") if r["bucket"].startswith(patient))
    assert abs(p["grand_total"] - 80.0) < 0.01 and abs(p["net_total"] - 40.0) < 0.01

    m = next(r for r in rows_for("manufacturer") if r["bucket"] == mfr)
    assert abs(m["net_total"] - 40.0) < 0.01

    c = next(r for r in rows_for("category") if r["bucket"] == cat_name)
    assert abs(c["returns_total"] - 40.0) < 0.01

    stores = rows_for("store")
    assert stores and all("net_total" in r for r in stores)


# --------------------------------------------------------------------------
# Registers
# --------------------------------------------------------------------------

def test_sale_return_register(client, auth_headers, reports_setup):
    H = auth_headers
    _confirm_purchase(client, H, reports_setup, qty=20, rate=10.0)
    patient = f"RegPt-{uuid.uuid4().hex[:6]}"
    sale = _sale(client, H, reports_setup, qty=3, rate=30.0, patient=patient)
    ret = _return(client, H, reports_setup, sale, qty=2)
    draft = _return(client, H, reports_setup, sale, qty=1, confirm=False)

    rows = client.get("/api/pharmacy/reports/sale-returns", headers=H,
                      params={"patient": patient}).json()
    nums = {r["return_number"] for r in rows}
    assert ret["return_number"] in nums
    assert draft["return_number"] not in nums
    row = next(r for r in rows if r["return_number"] == ret["return_number"])
    assert row["sale_number"] == sale["sale_number"]
    assert abs(row["grand_total"] - 60.0) < 0.01
    assert abs(row["taxable_value"] + row["tax_total"] - row["grand_total"]) < 0.01
    assert row["settlement_method"] == "cash"

    all_rows = client.get("/api/pharmacy/reports/sale-returns", headers=H,
                          params={"patient": patient, "status": "all"}).json()
    assert draft["return_number"] in {r["return_number"] for r in all_rows}


def test_purchase_return_register(client, auth_headers, reports_setup):
    H = auth_headers
    p = _confirm_purchase(client, H, reports_setup, qty=20, rate=10.0)
    detail = client.get(f"/api/pharmacy/purchases/{p['id']}", headers=H).json()
    item = detail["items"][0]
    d = client.post("/api/pharmacy/purchase-returns", headers=H, json={
        "supplier_id": reports_setup["supplier_id"], "purchase_id": p["id"],
        "reason": "Damaged",
        "items": [{
            "purchase_item_id": item["id"], "medicine_id": reports_setup["medicine_id"],
            "batch_id": item["inventory_id"], "quantity": 4, "purchase_rate": 10.0,
        }],
    })
    assert d.status_code == 201, d.text
    rid = d.json()["id"]

    rows = client.get("/api/pharmacy/reports/purchase-returns", headers=H,
                      params={"supplier_id": reports_setup["supplier_id"]}).json()
    assert rid not in {r["id"] for r in rows}, "drafts are excluded by default"

    assert client.post(f"/api/pharmacy/purchase-returns/{rid}/confirm", headers=H).status_code == 200
    rows = client.get("/api/pharmacy/reports/purchase-returns", headers=H,
                      params={"supplier_id": reports_setup["supplier_id"]}).json()
    row = next(r for r in rows if r["id"] == rid)
    assert row["purchase_number"] == p["purchase_number"]
    assert row["grand_total"] > 0
    assert abs(row["taxable_value"] + row["total_tax"] - row["grand_total"]) < 0.01


def test_discount_register(client, auth_headers, reports_setup):
    H = auth_headers
    _confirm_purchase(client, H, reports_setup, qty=20, rate=10.0)
    sale = _sale(client, H, reports_setup, qty=2, rate=50.0, discount_pct=10)
    assert sale["discount_total"] > 0

    rows = client.get("/api/pharmacy/reports/discount-register", headers=H).json()
    row = next(r for r in rows if r["sale_id"] == sale["id"])
    assert abs(row["discount_pct"] - 10.0) < 0.01
    assert abs(row["discount_total"] - 10.0) < 0.01
    assert row["cashier_name"]

    high = client.get("/api/pharmacy/reports/discount-register", headers=H,
                      params={"min_discount_pct": 50}).json()
    assert sale["id"] not in {r["sale_id"] for r in high}

    by_cashier = client.get("/api/pharmacy/reports/discount-register", headers=H,
                            params={"group_by": "cashier"}).json()
    assert by_cashier and by_cashier[0]["invoices_count"] >= 1
    assert by_cashier[0]["max_discount_pct"] >= 10.0 - 0.01


def test_void_register(client, auth_headers, reports_setup):
    H = auth_headers
    _confirm_purchase(client, H, reports_setup, qty=20, rate=10.0)
    sale = _sale(client, H, reports_setup, qty=1, rate=30.0)
    reason = f"wrong patient {uuid.uuid4().hex[:4]}"
    v = client.post(f"/api/pharmacy/sales/{sale['id']}/void", headers=H, json={"reason": reason})
    assert v.status_code == 200, v.text

    rows = client.get("/api/pharmacy/reports/void-register", headers=H,
                      params={"doc_type": "sale_void"}).json()
    row = next(r for r in rows if r["doc_id"] == sale["id"])
    assert row["reason"] == reason
    assert row["actioned_by_name"]
    assert abs(row["amount"] - 30.0) < 0.01
    assert all(r["doc_type"] == "sale_void" for r in rows)


@pytest.mark.parametrize("path,params", [
    ("/api/pharmacy/reports/sale-returns/pdf", {}),
    ("/api/pharmacy/reports/purchase-returns/pdf", {}),
    ("/api/pharmacy/reports/discount-register/pdf", {}),
    ("/api/pharmacy/reports/discount-register/pdf", {"group_by": "cashier"}),
    ("/api/pharmacy/reports/void-register/pdf", {}),
    ("/api/pharmacy/reports/sales/pdf", {"group_by": "patient"}),
    ("/api/pharmacy/reports/sales/pdf", {"group_by": "manufacturer"}),
])
def test_ext_report_pdf_smoke(client, auth_headers, reports_setup, path, params):
    _confirm_purchase(client, auth_headers, reports_setup, qty=5, rate=10.0)
    r = client.get(path, headers=auth_headers, params=params)
    assert r.status_code == 200, (path, r.text[:300])
    assert r.headers["content-type"].startswith("application/pdf")
    assert len(r.content) > 500


def test_stock_on_hand_mrp_value_per_tablet(client, auth_headers, reports_setup):
    """Batch MRP is per strip; stock is in tablets. 2 strips x 10 tabs at
    MRP 50/strip, purchase rate 20/strip -> value@MRP 100, value@cost 40."""
    H = auth_headers
    body = {
        "entry_date": date.today().isoformat(),
        "supplier_id": reports_setup["supplier_id"],
        "invoice_number": f"SOH-{uuid.uuid4().hex[:6]}",
        "payment_type": "cash",
        "items": [{
            "medicine_id": reports_setup["medicine_id"],
            "batch_number": f"S-{uuid.uuid4().hex[:5]}",
            "expiry_date": date(date.today().year + 2, 1, 1).isoformat(),
            "mrp": 50.0, "quantity": 2, "free_quantity": 0,
            "purchase_rate": 20.0, "strip_conversion_factor": 10,
            "hsn_id": reports_setup["hsn_id"],
        }],
    }
    p = client.post("/api/pharmacy/purchases", headers=H, json=body)
    assert p.status_code in (200, 201), p.text
    assert client.post(f"/api/pharmacy/purchases/{p.json()['id']}/confirm", headers=H).status_code == 200

    rows = client.get("/api/pharmacy/reports/stock-on-hand", headers=H).json()
    row = next(r for r in rows if r["medicine_id"] == reports_setup["medicine_id"])
    assert abs(row["total_stock"] - 20) < 0.001
    assert abs(row["stock_value_mrp"] - 100.0) < 0.01
    assert abs(row["stock_value_cost"] - 40.0) < 0.01
