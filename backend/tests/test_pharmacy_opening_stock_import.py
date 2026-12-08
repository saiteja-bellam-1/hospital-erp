"""Opening stock import: column mapping, new fields (name / manufacturer /
strip conversion / qty unit) and code + name cross-verification.
"""

import io
import json
import uuid

import openpyxl
import pytest


@pytest.fixture()
def os_setup(db_session, seed_data):
    from app.models.pharmacy import (
        MedicineCategory, Medicine, PharmacyStore, PharmacyCompany,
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
    cat = MedicineCategory(name=f"OSCat-{uuid.uuid4().hex[:5]}", hospital_id=hid)
    co = PharmacyCompany(name=f"Cipla-{uuid.uuid4().hex[:4]}", hospital_id=hid, is_active=True)
    db_session.add_all([cat, co])
    db_session.flush()
    tag = uuid.uuid4().hex[:5]
    para = Medicine(
        medicine_code=f"OP{tag}", name=f"Paracetamol {tag} 500mg Tablet",
        unit_price=2.0, rate_a=2.5, mrp=3.0, purchase_rate=1.5, strip_conversion_factor=10,
        category_id=cat.id, company_id=co.id, hospital_id=hid,
    )
    amox = Medicine(
        medicine_code=f"OA{tag}", name=f"Amoxicillin {tag} 250mg Capsule",
        unit_price=5.0, rate_a=6.0, mrp=7.0, purchase_rate=4.0, strip_conversion_factor=10,
        category_id=cat.id, manufacturer="Sun Pharma", hospital_id=hid,
    )
    db_session.add_all([para, amox])
    db_session.commit()
    return {"tag": tag, "para": para, "amox": amox, "company": co.name, "store_id": master.id}


def _xlsx(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _post(client, H, content, *, dry_run=True, mapping=None, row_start=None, **form):
    data = {"dry_run": "true" if dry_run else "false"}
    if mapping is not None:
        data["column_mapping"] = json.dumps(mapping)
    if row_start is not None:
        data["row_start"] = str(row_start)
    data.update(form)
    r = client.post(
        "/api/pharmacy/opening-stock/import", headers=H, data=data,
        files={"file": ("stock.xlsx", content,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert r.status_code == 200, r.text
    return r.json()


# Vendor-style file: columns in arbitrary order with non-ERP headers.
VENDOR_HEADER = ["Item Name", "Item Code", "Mfr", "Batch", "Exp", "Qty", "Unit", "Conv", "MRP"]
MAPPING = {
    "medicine_name": "A", "medicine_code": "B", "manufacturer": "C", "batch_number": "D",
    "expiry_date": "E", "quantity": "F", "qty_unit": "G", "strip_conversion_factor": "H", "mrp": "I",
}


def _by_row(summary):
    return {p["row"]: p for p in summary["preview"]}


def test_inspect_suggests_mapping(client, auth_headers, os_setup):
    content = _xlsx([VENDOR_HEADER, ["x", "y", "z", "B1", "2028-01-31", 5, "", "", ""]])
    r = client.post(
        "/api/pharmacy/opening-stock/import/inspect", headers=auth_headers,
        files={"file": ("stock.xlsx", content, "application/octet-stream")},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    sug = body["suggested_letter_mapping"]
    assert sug.get("medicine_name") == "A"
    assert sug.get("medicine_code") == "B"
    assert sug.get("batch_number") == "D"
    assert sug.get("quantity") == "F"
    assert body["suggested_row_start"] == 2
    assert set(body["required_fields"]) == {"batch_number", "expiry_date", "quantity"}


def test_cross_verification_statuses(client, auth_headers, os_setup):
    s = os_setup
    para, amox, tag = s["para"], s["amox"], s["tag"]
    content = _xlsx([
        VENDOR_HEADER,
        # 2: exact code + name, strips → 3 × 10 = 30 tabs
        [para.name, para.medicine_code, s["company"], "PB1", "2028-01-31", 3, "strip", "", 3],
        # 3: code ok, name slightly different (punctuation/case)
        [f"PARACETAMOL {tag} 500 MG TAB", para.medicine_code, "", "PB2", "2028-01-31", 10, "", "", ""],
        # 4: code belongs to Paracetamol but name says Amoxicillin → mismatch
        [amox.name, para.medicine_code, "", "PB3", "2028-01-31", 10, "", "", ""],
        # 5: no code, matched by name; manufacturer + strip conversion differ
        [amox.name, "", "Unknown Labs", "AB1", "2028-01-31", 20, "", 15, ""],
        # 6: unknown code, name matches
        [amox.name, "ZZZ999", "", "AB2", "2028-01-31", 20, "", "", ""],
        # 7: nothing matches → unmatched medicine for quick add
        [f"Ghostcillin {tag}", f"GH{tag}", "Ghost Pharma", "GB1", "2028-01-31", 5, "", 10, 9],
        # 8: code only
        ["", amox.medicine_code, "", "AB3", "2028-01-31", 4, "", "", ""],
    ])
    out = _post(client, auth_headers, content, mapping=MAPPING, row_start=2)
    rows = _by_row(out)

    assert rows[2]["match_status"] == "matched"
    assert rows[2]["status"] == "new"
    assert rows[2]["quantity"] == 30
    assert rows[2]["warnings"] == []

    assert rows[3]["match_status"] == "name_similar"
    assert rows[3]["status"] == "new"

    assert rows[4]["match_status"] == "name_differs"
    assert rows[4]["status"] == "skip"
    assert rows[4]["matched_name"] == para.name

    assert rows[5]["match_status"] == "name_only"
    assert rows[5]["matched_code"] == amox.medicine_code
    joined = " ".join(rows[5]["warnings"])
    assert "Manufacturer differs" in joined and "Strip conversion 15" in joined

    assert rows[6]["match_status"] == "code_not_found_name_matched"
    assert rows[6]["status"] == "new"

    assert rows[7]["match_status"] == "not_found"
    assert rows[7]["status"] == "error"
    um = out["unmatched_medicines"]
    assert len(um) == 1 and um[0]["name"] == f"Ghostcillin {tag}"
    assert um[0]["manufacturer"] == "Ghost Pharma" and um[0]["strip_conversion_factor"] == 10

    assert rows[8]["match_status"] == "code_only"

    mc = out["match_counts"]
    assert mc["matched"] == 1 and mc["name_differs"] == 1 and mc["not_found"] == 1
    assert out["dry_run"] is True


def test_mismatch_use_code_and_commit(client, auth_headers, os_setup, db_session):
    from app.models.pharmacy import PharmacyInventory, PharmacyStockLedger
    s = os_setup
    para, amox = s["para"], s["amox"]
    content = _xlsx([
        VENDOR_HEADER,
        [para.name, para.medicine_code, "", "PX1", "2028-01-31", 2, "strip", 12, ""],
        [amox.name, para.medicine_code, "", "PX2", "2028-01-31", 7, "", "", ""],
    ])
    out = _post(client, auth_headers, content, mapping=MAPPING, row_start=2,
                dry_run=False, on_name_mismatch="use_code")
    assert out["created"] == 2, out
    b1 = db_session.query(PharmacyInventory).filter(
        PharmacyInventory.medicine_id == para.id, PharmacyInventory.batch_number == "PX1",
    ).one()
    # 2 strips × file conversion 12 (overrides catalog 10)
    assert b1.quantity_in_stock == 24
    assert b1.strip_conversion_factor == 12
    b2 = db_session.query(PharmacyInventory).filter(
        PharmacyInventory.medicine_id == para.id, PharmacyInventory.batch_number == "PX2",
    ).one()
    assert b2.quantity_in_stock == 7
    assert db_session.query(PharmacyStockLedger).filter(
        PharmacyStockLedger.batch_id == b1.id, PharmacyStockLedger.txn_type == "opening_stock",
    ).count() == 1


def test_duplicate_rows_in_same_file(client, auth_headers, os_setup):
    para = os_setup["para"]
    content = _xlsx([
        VENDOR_HEADER,
        [para.name, para.medicine_code, "", "DUP1", "2028-01-31", 5, "", "", ""],
        [para.name, para.medicine_code, "", "DUP1", "2028-01-31", 6, "", "", ""],
    ])
    out = _post(client, auth_headers, content, mapping=MAPPING, row_start=2)
    rows = _by_row(out)
    assert rows[2]["status"] == "new"
    # same batch + same expiry → quantities merged into one batch
    assert rows[3]["status"] == "merged"
    assert out["merged"] == 1


def test_mapping_requires_code_or_name(client, auth_headers, os_setup):
    content = _xlsx([VENDOR_HEADER, ["a", "b", "c", "B", "2028-01-31", 1, "", "", ""]])
    m = {k: v for k, v in MAPPING.items() if k not in ("medicine_code", "medicine_name")}
    out = _post(client, auth_headers, content, mapping=m, row_start=2)
    assert out["error_count"] == 1
    assert "medicine_code" in out["errors"][0]["message"]


def test_named_template_still_works_and_roundtrips(client, auth_headers, os_setup):
    para = os_setup["para"]
    tpl = client.get("/api/pharmacy/opening-stock/import/template", headers=auth_headers)
    assert tpl.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(tpl.content))
    headers = [c.value for c in wb["OpeningStock"][1]]
    for h in ("medicine_code", "medicine_name", "manufacturer", "strip_conversion_factor", "qty_unit"):
        assert h in headers
    content = _xlsx([
        headers,
        [{"medicine_code": para.medicine_code, "medicine_name": para.name,
          "batch_number": "TPL1", "expiry_date": "2028-01-31", "quantity": 40}.get(h) for h in headers],
    ])
    # Named-header parse expects the OpeningStock sheet title.
    wb2 = openpyxl.load_workbook(io.BytesIO(content))
    wb2.active.title = "OpeningStock"
    buf = io.BytesIO()
    wb2.save(buf)
    out = _post(client, auth_headers, buf.getvalue())
    assert out["created"] == 1, out
    assert out["preview"][0]["match_status"] == "matched"

    exp = client.get("/api/pharmacy/opening-stock/export/xlsx", headers=auth_headers)
    assert exp.status_code == 200
    ews = openpyxl.load_workbook(io.BytesIO(exp.content))["OpeningStock"]
    eh = [c.value for c in ews[1]]
    assert eh == headers
    assert len([c.value for c in ews[2]]) == len(eh)


def test_saved_mappings(client, auth_headers, os_setup):
    r = client.post("/api/pharmacy/opening-stock/import/mappings", headers=auth_headers, json={
        "name": f"Old software {uuid.uuid4().hex[:4]}", "column_mapping": MAPPING,
        "default_row_start": 2,
    })
    assert r.status_code == 201, r.text
    mid = r.json()["id"]
    lst = client.get("/api/pharmacy/opening-stock/import/mappings", headers=auth_headers).json()
    assert any(m["id"] == mid for m in lst)
    # medicines mappings list must not include it
    meds = client.get("/api/pharmacy/medicines/import/mappings", headers=auth_headers).json()
    assert all(m["id"] != mid for m in meds)
    d = client.delete(f"/api/pharmacy/opening-stock/import/mappings/{mid}", headers=auth_headers)
    assert d.status_code == 204


def test_commit_imports_matched_rows_and_leaves_out_unmatched(client, auth_headers, os_setup, db_session):
    from app.models.pharmacy import PharmacyInventory
    s = os_setup
    para, amox, tag = s["para"], s["amox"], s["tag"]
    content = _xlsx([
        VENDOR_HEADER,
        [para.name, para.medicine_code, "", "PM1", "2028-01-31", 9, "", "", ""],
        [f"Nomatch {tag}", f"NM{tag}", "", "NM1", "2028-01-31", 5, "", "", ""],
        [amox.name, para.medicine_code, "", "PM2", "2028-01-31", 4, "", "", ""],  # name mismatch → skipped
        [amox.name, amox.medicine_code, "", "AM1", "2028-01-31", 6, "", "", ""],
    ])
    out = _post(client, auth_headers, content, mapping=MAPPING, row_start=2, dry_run=False)
    assert out["created"] == 2 and out["skipped"] == 1 and out["error_count"] == 1, out
    assert len(out["unmatched_medicines"]) == 1
    got = {
        b.batch_number for b in db_session.query(PharmacyInventory).filter(
            PharmacyInventory.batch_number.in_(["PM1", "NM1", "PM2", "AM1"]),
        ).all()
    }
    assert got == {"PM1", "AM1"}


@pytest.mark.parametrize("raw,expected", [
    ("Sep-31", "2031-09-30"), ("SEP 2031", "2031-09-30"), ("Sept'28", "2028-09-30"),
    ("30-Sep-2031", "2031-09-30"), ("12-Sep-2031", "2031-09-12"), ("09/31", "2031-09-30"),
    ("30/09/2031", "2031-09-30"), ("2031-09-30", "2031-09-30"),
])
def test_cell_date_vendor_formats(raw, expected):
    from app.services.pharmacy_import import _cell_date
    assert _cell_date(raw).isoformat() == expected


def test_import_accepts_month_name_expiry(client, auth_headers, os_setup, db_session):
    from app.models.pharmacy import PharmacyInventory
    para = os_setup["para"]
    content = _xlsx([
        VENDOR_HEADER,
        [para.name, para.medicine_code, "", "MN1", "Sep-31", 5, "", "", ""],
        [para.name, para.medicine_code, "", "MN2", "31-Sep-2031", 5, "", "", ""],
    ])
    out = _post(client, auth_headers, content, mapping=MAPPING, row_start=2, dry_run=False)
    rows = _by_row(out)
    assert rows[2]["status"] == "new"
    assert rows[3]["status"] == "error" and "not a valid date" in rows[3]["message"]
    b = db_session.query(PharmacyInventory).filter(PharmacyInventory.batch_number == "MN1").one()
    assert b.expiry_date.isoformat() == "2031-09-30"


# Real-world "current inventory" export: name only, pack prices, units/pack.
INV_HEADER = ["Med Name", "Invoice No.", "Batch", "Pack(Price)", "Pack(MRP)",
              "Units(Per Pack)", "Units(Price)", "Units in Stock", "Expiry", "%(Discount)", "%(GST)"]
INV_MAP = {"medicine_name": "A", "batch_number": "C", "purchase_rate": "D", "mrp": "E",
           "strip_conversion_factor": "F", "quantity": "H", "expiry_date": "I",
           "discount_pct": "J", "gst_pct": "K"}


def test_inventory_export_creates_missing_merges_and_skips(client, auth_headers, os_setup, db_session):
    from app.models.pharmacy import Medicine, PharmacyInventory, PharmacyHSN
    tag = os_setup["tag"]
    hid = os_setup["para"].hospital_id
    hsn5 = PharmacyHSN(code=f"H5{tag}", sgst_pct=2.5, cgst_pct=2.5, hospital_id=hid, is_active=True)
    db_session.add(hsn5)
    db_session.commit()
    new_name = f"Cefolac {tag} 400MG TABLET"
    content = _xlsx([
        INV_HEADER,
        [new_name, "INV1", "CB1", 181, 237.56, 10, 23.76, 300, "Oct-28", 0, 5],    # 2 create
        [new_name, "INV2", "CB1", 181, 237.56, 10, 23.76, 150, "Oct-28", 0, 5],    # 3 merge into 2
        [new_name, "", "CB1", 181, 237.56, 10, 23.76, 0, "Oct-28", 0, 5],          # 4 zero stock
        [f"Hyfer {tag} 650", "", "HB1", 50, 60, 10, 6, 20, "Nov--0001", 0, 5],     # 5 no expiry
        [new_name, "", "CB2", 181, 237.56, 10, 23.76, 40, "Sep-28", 0, 5],         # 6 new batch same med
        [new_name, "", "CB1", 181, 237.56, 10, 23.76, 5, "Sep-28", 0, 5],          # 7 same batch, other expiry
    ])
    # Without the flag the new medicine rows are "not found"
    dry = _post(client, auth_headers, content, mapping=INV_MAP, row_start=2)
    assert dry["created"] == 0 and dry["match_counts"].get("not_found")

    out = _post(client, auth_headers, content, mapping=INV_MAP, row_start=2,
                dry_run=False, create_missing_medicines="true")
    rows = _by_row(out)
    assert rows[2]["status"] == "new" and rows[2]["match_status"] == "created"
    assert any(f"HSN {hsn5.code}" in w for w in rows[2]["warnings"])
    assert rows[3]["status"] == "merged"
    assert rows[4]["status"] == "skip" and "Zero stock" in rows[4]["message"]
    assert rows[5]["status"] == "error" and "No expiry date" in rows[5]["message"]
    assert rows[6]["status"] == "new"
    assert rows[7]["status"] == "error" and "different expiry" in rows[7]["message"]
    assert out["merged"] == 1 and out["created"] == 2

    med = db_session.query(Medicine).filter(Medicine.name == new_name).one()
    assert med.strip_conversion_factor == 10 and med.hsn_id == hsn5.id
    assert db_session.query(Medicine).filter(Medicine.name == f"Hyfer {tag} 650").count() == 0
    b = db_session.query(PharmacyInventory).filter(
        PharmacyInventory.medicine_id == med.id, PharmacyInventory.batch_number == "CB1",
    ).one()
    assert b.quantity_in_stock == 450
    # cost is per tablet: pack price 181 / 10 units
    assert b.cost_price == pytest.approx(18.1)
    assert b.purchase_rate == pytest.approx(181)


def test_inspect_maps_inventory_export_headers(client, auth_headers, os_setup):
    content = _xlsx([INV_HEADER, ["x", "", "B", 1, 2, 10, 0.2, 5, "Sep-31", 0, 5]])
    r = client.post(
        "/api/pharmacy/opening-stock/import/inspect", headers=auth_headers,
        files={"file": ("stock.xlsx", content, "application/octet-stream")},
    )
    assert r.json()["suggested_letter_mapping"] == INV_MAP


def test_wrong_expiry_column_gets_mapping_hint_and_samples(client, auth_headers, os_setup):
    content = _xlsx([INV_HEADER, ["x", "AS26-27/2840", "B", 1, 2, 10, 0.2, 5, "May-31", 0, 5]])
    insp = client.post(
        "/api/pharmacy/opening-stock/import/inspect", headers=auth_headers,
        files={"file": ("stock.xlsx", content, "application/octet-stream")},
    ).json()
    samples = {c["letter"]: c["value"] for c in insp["sample_preview"]}
    assert samples["I"] == "May-31" and samples["K"] == "5"
    bad = dict(INV_MAP, expiry_date="K", medicine_code="B")
    bad.pop("gst_pct")
    out = _post(client, auth_headers, content, mapping=bad, row_start=2)
    msg = out["preview"][0]["message"]
    assert "not a valid date" in msg and "check that Expiry is mapped" in msg



def test_excel_mangled_mon_yy_expiry_is_repaired(client, auth_headers, os_setup, db_session):
    """Excel turns text 'May-31' into 31-May-<this year> (format d-mmm) and
    'Sep-31' into 01-Sep-1931 (format mmm-yy). Both must come back as 2031."""
    import datetime as dt
    from app.models.pharmacy import PharmacyInventory
    para = os_setup["para"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Sr", "Code", "Med Name", "Batch", "Expiry", "Units in Stock"])
    ws.append([1, "", para.name, "XL1", dt.datetime(dt.date.today().year, 5, 31), 10])
    ws["E2"].number_format = "d-mmm"
    ws.append([2, "", para.name, "XL2", dt.datetime(1931, 9, 1), 10])
    ws["E3"].number_format = "mmm-yy"
    ws.append([3, "", para.name, "XL3", dt.datetime(2030, 6, 15), 10])
    ws["E4"].number_format = "dd-mm-yyyy"
    buf = io.BytesIO()
    wb.save(buf)
    insp = client.post(
        "/api/pharmacy/opening-stock/import/inspect", headers=auth_headers,
        files={"file": ("stock.xlsx", buf.getvalue(), "application/octet-stream")},
    ).json()
    sug = insp["suggested_letter_mapping"]
    # leading Sr / Code columns are kept: Med Name is C, Expiry is E
    assert sug["medicine_name"] == "C" and sug["expiry_date"] == "E" and sug["quantity"] == "F"
    out = _post(client, auth_headers, buf.getvalue(), mapping=sug, row_start=1, dry_run=False)
    assert out["created"] == 3, out   # header row (row 1) recognised and dropped
    exp = {
        b.batch_number: b.expiry_date.isoformat()
        for b in db_session.query(PharmacyInventory).filter(
            PharmacyInventory.batch_number.in_(["XL1", "XL2", "XL3"])).all()
    }
    assert exp == {"XL1": "2031-05-31", "XL2": "2031-09-30", "XL3": "2030-06-15"}


def test_categ_code_layout_with_excel_csv_dates(client, auth_headers, os_setup, db_session):
    """User's file after adding CATEG + CODE in front and re-saving from Excel
    (expiry 'May-31' written back as '31-May')."""
    from app.models.pharmacy import Medicine, MedicineCategory, PharmacyInventory
    tag = os_setup["tag"]
    header = ["CATEG", "CODE"] + INV_HEADER
    name = f"Transpore {tag} 1in"
    csv_text = "\n".join([
        ",".join(header),
        ",".join(["TAB", f"C{tag}", name, "AS26-27/2840", f"RT{tag}", "56.25", "199.68", "1", "199.68", "24", "31-May", "0", "5"]),
    ]).encode()
    insp = client.post(
        "/api/pharmacy/opening-stock/import/inspect", headers=auth_headers,
        files={"file": ("stock.csv", csv_text, "text/csv")},
    ).json()
    sug = insp["suggested_letter_mapping"]
    assert sug["category"] == "A" and sug["medicine_code"] == "B" and sug["medicine_name"] == "C"
    assert sug["expiry_date"] == "K" and sug["quantity"] == "J" and sug["gst_pct"] == "M"
    r = client.post(
        "/api/pharmacy/opening-stock/import", headers=auth_headers,
        data={"dry_run": "false", "column_mapping": json.dumps(sug), "row_start": "2",
              "create_missing_medicines": "true"},
        files={"file": ("stock.csv", csv_text, "text/csv")},
    )
    out = r.json()
    assert out["created"] == 1, out
    med = db_session.query(Medicine).filter(Medicine.name == name).one()
    assert med.medicine_code == f"C{tag}"
    cat = db_session.query(MedicineCategory).filter(MedicineCategory.id == med.category_id).one()
    assert cat.name == "TAB"
    b = db_session.query(PharmacyInventory).filter(PharmacyInventory.batch_number == f"RT{tag}").one()
    assert b.expiry_date.isoformat() == "2031-05-31" and b.quantity_in_stock == 24
