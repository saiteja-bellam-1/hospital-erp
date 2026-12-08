"""Pharmacy medicine packages: catalog CRUD and POS lookup quantities."""
import uuid
from datetime import date


def _masters(client, headers, tag):
    sup = client.post(
        "/api/pharmacy/suppliers",
        json={"name": f"Pkg Sup {tag}", "is_active": True},
        headers=headers,
    )
    assert sup.status_code == 201, sup.text
    hsn = client.post(
        "/api/pharmacy/hsn",
        json={
            "code": f"3{tag[:7]}",
            "description": "Pkg HSN",
            "sgst_pct": 0.0,
            "cgst_pct": 0.0,
            "is_active": True,
        },
        headers=headers,
    )
    assert hsn.status_code == 201, hsn.text
    cat = client.post(
        "/api/pharmacy/categories",
        json={"name": f"Pkg Cat {tag}", "is_active": True},
        headers=headers,
    )
    assert cat.status_code == 201, cat.text
    company = client.post(
        "/api/pharmacy/companies",
        json={"name": f"Pkg Co {tag}", "is_active": True},
        headers=headers,
    )
    assert company.status_code == 201, company.text
    return {
        "supplier_id": sup.json()["id"],
        "hsn_id": hsn.json()["id"],
        "category_id": cat.json()["id"],
        "company_id": company.json()["id"],
    }


def _medicine(client, headers, masters, tag, code, name, rate, **extra):
    body = {
        "medicine_code": code,
        "name": name,
        "category_id": masters["category_id"],
        "company_id": masters["company_id"],
        "hsn_id": masters["hsn_id"],
        "dosage_form": "tablet",
        "strength": "500mg",
        "unit_price": 0,
        "mrp": rate,
        "rate_a": rate,
        "rate_b": rate,
        "min_qty": 0,
        "is_active": True,
    }
    body.update(extra)
    r = client.post("/api/pharmacy/medicines", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _stock(client, headers, masters, medicine_id, tag, qty=100):
    pur = client.post(
        "/api/pharmacy/purchases",
        json={
            "entry_date": date.today().isoformat(),
            "supplier_id": masters["supplier_id"],
            "invoice_number": f"INV-PKG-{tag}-{medicine_id}",
            "bill_date": None,
            "payment_type": "cash",
            "purchase_type": "local",
            "items": [{
                "medicine_id": medicine_id,
                "batch_number": f"B-{tag}-{medicine_id}",
                "expiry_date": "2031-12-31",
                "mrp": 20.0,
                "quantity": qty,
                "free_quantity": 0,
                "purchase_rate": 5.0,
                "discount_pct": 0,
                "hsn_id": masters["hsn_id"],
            }],
        },
        headers=headers,
    )
    assert pur.status_code == 201, pur.text
    confirm = client.post(f"/api/pharmacy/purchases/{pur.json()['id']}/confirm", headers=headers)
    assert confirm.status_code == 200, confirm.text


def test_package_crud_lookup_and_sale(client, auth_headers):
    H = auth_headers
    tag = uuid.uuid4().hex[:8]
    masters = _masters(client, H, tag)
    para = _medicine(client, H, masters, tag, f"P-{tag[:4]}A", f"Para {tag}", 10.0)
    azi = _medicine(client, H, masters, tag, f"P-{tag[:4]}B", f"Azi {tag}", 5.0)
    _stock(client, H, masters, para, tag)
    _stock(client, H, masters, azi, tag)

    created = client.post(
        "/api/pharmacy/packages",
        json={
            "package_code": f"KIT-{tag[:4]}",
            "name": f"Fever kit {tag}",
            "description": "Counter bundle",
            "package_price": 30,
            "items": [
                {"medicine_id": para, "quantity": 2},
                {"medicine_id": azi, "quantity": 4},
            ],
        },
        headers=H,
    )
    assert created.status_code == 201, created.text
    pkg = created.json()
    # 2×10 + 4×5 = 40 catalog, package price 30 → 25% off
    assert pkg["actual_price"] == 40
    assert pkg["package_price"] == 30
    assert pkg["discount_percentage"] == 25
    assert [it["quantity"] for it in pkg["items"]] == [2, 4]

    dup = client.post(
        "/api/pharmacy/packages",
        json={
            "package_code": f"KIT2-{tag[:3]}",
            "name": "Bad kit",
            "package_price": 10,
            "items": [
                {"medicine_id": para, "quantity": 1},
                {"medicine_id": para, "quantity": 2},
            ],
        },
        headers=H,
    )
    assert dup.status_code == 400

    frac = client.post(
        "/api/pharmacy/packages",
        json={
            "package_code": f"KIT3-{tag[:3]}",
            "name": "Half tab",
            "package_price": 5,
            "items": [{"medicine_id": para, "quantity": 1.5}],
        },
        headers=H,
    )
    assert frac.status_code == 400

    listed = client.get("/api/pharmacy/packages", params={"search": f"Fever kit {tag}"}, headers=H)
    assert listed.status_code == 200
    assert any(row["id"] == pkg["id"] for row in listed.json())

    lookup = client.get(
        "/api/pharmacy/packages/lookup",
        params={"q": f"Fever kit {tag}"},
        headers=H,
    )
    assert lookup.status_code == 200, lookup.text
    hit = lookup.json()[0]
    assert hit["kind"] == "package"
    assert hit["item_count"] == 2
    by_id = {it["medicine"]["id"]: it["quantity"] for it in hit["items"]}
    assert by_id[para] == 2
    assert by_id[azi] == 4

    sale = client.post(
        "/api/pharmacy/sales",
        json={
            "payment_type": "cash",
            "patient_name": "Package Buyer",
            "patient_phone": "9000000001",
            "items": [
                {
                    "medicine_id": it["medicine"]["id"],
                    "qty_tabs": it["quantity"],
                    "rate_tier": "A",
                    "discount_pct": hit["discount_percentage"],
                }
                for it in hit["items"]
            ],
        },
        headers=H,
    )
    assert sale.status_code == 201, sale.text
    assert abs(sale.json()["grand_total"] - 30) < 0.05

    for mid, left in ((para, 98), (azi, 96)):
        batches = client.get(
            "/api/pharmacy/inventory/batches",
            params={"medicine_id": mid},
            headers=H,
        )
        assert batches.status_code == 200
        assert batches.json()[0]["quantity_in_stock"] == left

    gone = client.delete(f"/api/pharmacy/packages/{pkg['id']}", headers=H)
    assert gone.status_code == 200
    hidden = client.get(
        "/api/pharmacy/packages/lookup",
        params={"q": f"Fever kit {tag}"},
        headers=H,
    )
    assert hidden.json() == []


def test_strip_quantity_uses_strip_rate(client, auth_headers):
    H = auth_headers
    tag = uuid.uuid4().hex[:8]
    masters = _masters(client, H, tag)
    med = _medicine(
        client, H, masters, tag, f"S-{tag[:4]}", f"Strip med {tag}", 100.0,
        strip_conversion_factor=10,
    )
    created = client.post(
        "/api/pharmacy/packages",
        json={
            "package_code": f"STR-{tag[:4]}",
            "name": f"Strip kit {tag}",
            "package_price": 100,
            "items": [{"medicine_id": med, "quantity": 10}],
        },
        headers=H,
    )
    assert created.status_code == 201, created.text
    # 10 tabs = 1 strip at Rate A ₹100, not 10 × ₹100
    assert created.json()["actual_price"] == 100
    assert created.json()["items"][0]["line_amount"] == 100
    assert created.json()["items"][0]["quantity"] == 10
