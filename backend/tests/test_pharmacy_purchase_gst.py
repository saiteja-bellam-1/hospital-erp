"""Purchase GST follows the supplier's GST registration / type.

- registered + local      → CGST + SGST
- registered + interstate → IGST
- unregistered / composition supplier → no GST at all (tax 0, no GST columns on the bill)
- pharmacy sale invoice header prints the Drug License number from pharmacy config
"""

import uuid
from datetime import date, timedelta

import pytest


@pytest.fixture()
def gst_setup(db_session, seed_data):
    from app.models.pharmacy import MedicineCategory, Medicine, PharmacyHSN, PharmacySupplier
    hid = seed_data["hospital_id"]
    cat = MedicineCategory(name=f"Cat-{uuid.uuid4().hex[:6]}", hospital_id=hid)
    db_session.add(cat); db_session.flush()
    hsn = PharmacyHSN(code=f"H{uuid.uuid4().hex[:4]}", sgst_pct=6, cgst_pct=6, igst_pct=12, hospital_id=hid)
    db_session.add(hsn); db_session.flush()
    med = Medicine(
        medicine_code=f"M{uuid.uuid4().hex[:6]}", name=f"Med-{uuid.uuid4().hex[:4]}",
        unit_price=10.0, category_id=cat.id, hsn_id=hsn.id, hospital_id=hid,
    )
    db_session.add(med); db_session.flush()

    def supplier(ledger_type, gst_heading):
        s = PharmacySupplier(
            name=f"Sup-{uuid.uuid4().hex[:4]}", hospital_id=hid,
            ledger_type=ledger_type, gst_heading=gst_heading,
        )
        db_session.add(s); db_session.flush()
        return s.id

    out = {
        "medicine_id": med.id, "hsn_id": hsn.id,
        "local": supplier("registered", "local"),
        "inter": supplier("registered", "interstate"),
        "unreg": supplier("unregistered", "local"),
        "composition": supplier("composition", "local"),
    }
    db_session.commit()
    return out


def _payload(setup, supplier_id, tax_mode="exclusive"):
    return {
        "entry_date": date.today().isoformat(),
        "supplier_id": supplier_id,
        "invoice_number": None,
        "payment_type": "cash",
        "tax_mode": tax_mode,
        "items": [{
            "medicine_id": setup["medicine_id"],
            "batch_number": f"B-{uuid.uuid4().hex[:5]}",
            "expiry_date": (date.today() + timedelta(days=365)).isoformat(),
            "mrp": 30.0, "quantity": 10, "free_quantity": 0,
            "purchase_rate": 10.0, "discount_pct": 0,
            "hsn_id": setup["hsn_id"],
        }],
    }


def _create(client, auth_headers, setup, key, tax_mode="exclusive"):
    r = client.post("/api/pharmacy/purchases", json=_payload(setup, setup[key], tax_mode), headers=auth_headers)
    assert r.status_code == 201, r.text
    return r.json()


def test_local_registered_supplier_charges_cgst_sgst(client, auth_headers, gst_setup):
    p = _create(client, auth_headers, gst_setup, "local")
    assert p["gst_treatment"] == "intra"
    assert p["total_tax"] == pytest.approx(12.0)
    assert p["grand_total"] == pytest.approx(112.0)
    it = p["items"][0]
    assert (it["sgst_pct"], it["cgst_pct"], it["igst_pct"]) == (6, 6, 0)


def test_interstate_supplier_charges_igst(client, auth_headers, gst_setup):
    p = _create(client, auth_headers, gst_setup, "inter")
    assert p["gst_treatment"] == "inter"
    assert p["total_tax"] == pytest.approx(12.0)
    it = p["items"][0]
    assert (it["sgst_pct"], it["cgst_pct"], it["igst_pct"]) == (0, 0, 12)


@pytest.mark.parametrize("key", ["unreg", "composition"])
@pytest.mark.parametrize("tax_mode", ["exclusive", "inclusive"])
def test_unregistered_supplier_has_no_gst(client, auth_headers, gst_setup, key, tax_mode):
    p = _create(client, auth_headers, gst_setup, key, tax_mode)
    assert p["gst_treatment"] == "none"
    assert p["total_tax"] == 0
    assert p["grand_total"] == pytest.approx(100.0)
    it = p["items"][0]
    assert (it["sgst_pct"], it["cgst_pct"], it["igst_pct"]) == (0, 0, 0)


def test_switching_supplier_on_edit_recomputes_gst(client, auth_headers, gst_setup):
    p = _create(client, auth_headers, gst_setup, "local")
    body = _payload(gst_setup, gst_setup["unreg"])
    r = client.put(f"/api/pharmacy/purchases/{p['id']}", json=body, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["gst_treatment"] == "none"
    assert r.json()["total_tax"] == 0


def test_confirm_picks_up_supplier_gst_change(client, auth_headers, gst_setup, db_session):
    from app.models.pharmacy import PharmacySupplier
    p = _create(client, auth_headers, gst_setup, "local")
    sup = db_session.query(PharmacySupplier).get(gst_setup["local"])
    sup.ledger_type = "unregistered"
    db_session.commit()
    r = client.post(f"/api/pharmacy/purchases/{p['id']}/confirm", headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["gst_treatment"] == "none"
    assert r.json()["grand_total"] == pytest.approx(100.0)


def _pdf_text(content: bytes) -> str:
    """Raw text of a ReportLab PDF's content streams (ASCII85 + Flate decoded)."""
    import base64
    import re
    import zlib
    out = []
    for m in re.finditer(rb"<<([^<>]*)>>\s*stream\r?\n(.*?)endstream", content, re.S):
        head, data = m.group(1), m.group(2).strip()
        try:
            if b"ASCII85Decode" in head:
                data = data.removeprefix(b"<~").removesuffix(b"~>")
                data = base64.a85decode(data)
            if b"FlateDecode" in head:
                data = zlib.decompress(data)
        except Exception:
            continue
        out.append(data.decode("latin-1"))
    return "\n".join(out)


def test_purchase_pdf_hides_gst_for_unregistered(client, auth_headers, gst_setup):
    p = _create(client, auth_headers, gst_setup, "unreg")
    r = client.get(f"/api/pharmacy/purchases/{p['id']}/pdf", headers=auth_headers)
    assert r.status_code == 200
    text = _pdf_text(r.content)
    assert "SGST" not in text and "CGST" not in text and "IGST" not in text
    assert "GST not applicable" in text


def test_purchase_pdf_shows_igst_for_interstate(client, auth_headers, gst_setup):
    p = _create(client, auth_headers, gst_setup, "inter")
    r = client.get(f"/api/pharmacy/purchases/{p['id']}/pdf", headers=auth_headers)
    assert r.status_code == 200
    text = _pdf_text(r.content)
    assert "IGST" in text
    assert "SGST" not in text


def test_purchase_pdf_shows_cgst_sgst_for_local(client, auth_headers, gst_setup):
    p = _create(client, auth_headers, gst_setup, "local")
    r = client.get(f"/api/pharmacy/purchases/{p['id']}/pdf", headers=auth_headers)
    text = _pdf_text(r.content)
    assert "SGST" in text and "CGST" in text


def test_sale_invoice_header_shows_drug_license(db_session):
    """generate_pharmacy_sale_invoice_pdf prints D.L. No from hospital_info."""
    from app.utils.pdf_service import pdf_service
    sale = {
        "sale_number": "S-1", "sale_date": date.today().isoformat(), "status": "completed",
        "items": [], "grand_total": 0,
    }
    hi = {"name": "Test Pharmacy", "gstin": "36AABCU9603R1ZM", "drug_license_number": "TS/HYD/20B-1234"}
    text = _pdf_text(pdf_service.generate_pharmacy_sale_invoice_pdf(sale, hi).getvalue())
    assert "D.L. No" in text and "TS/HYD/20B-1234" in text
    text_no_header = _pdf_text(
        pdf_service.generate_pharmacy_sale_invoice_pdf(sale, hi, include_header=False).getvalue()
    )
    assert "TS/HYD/20B-1234" in text_no_header
