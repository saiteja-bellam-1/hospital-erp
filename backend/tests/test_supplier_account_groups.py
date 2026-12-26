"""Supplier account group: validation, listing, ledger grouping, import and Tally export."""
import io
import uuid
import xml.etree.ElementTree as ET
from datetime import date

import openpyxl
import pytest

SUP = "/api/pharmacy/suppliers"
LEDGER = "/api/pharmacy/reports/supplier-ledger"


def _u(p):
    return f"{p}-{uuid.uuid4().hex[:8]}"


def _create(client, h, **kw):
    r = client.post(SUP, headers=h, json={"name": _u("AG"), **kw})
    assert r.status_code == 201, r.text
    return r.json()


def test_group_is_normalized_and_validated(client, auth_headers):
    h = auth_headers
    assert _create(client, h)["account_group"] == "Sundry Creditors"
    assert _create(client, h, account_group="  ")["account_group"] == "Sundry Creditors"
    assert _create(client, h, account_group=" sundry   CREDITORS ")["account_group"] == "Sundry Creditors"
    assert _create(client, h, account_group=" Local   Stockists ")["account_group"] == "Local Stockists"
    assert client.post(SUP, headers=h, json={"name": _u("AG"), "account_group": "x" * 61}).status_code == 422


def test_legacy_blank_and_long_groups_do_not_break_the_list(client, auth_headers, db_session, seed_data):
    from app.models.pharmacy import PharmacySupplier
    blank = PharmacySupplier(name=_u("AG"), hospital_id=seed_data["hospital_id"])
    long = PharmacySupplier(name=_u("AG"), hospital_id=seed_data["hospital_id"], account_group="L" * 80)
    db_session.add_all([blank, long])
    db_session.flush()
    blank.account_group = None
    db_session.commit()
    r = client.get(SUP, headers=auth_headers)
    assert r.status_code == 200, r.text
    got = {s["name"]: s["account_group"] for s in r.json()}
    assert got[blank.name] == "Sundry Creditors" and got[long.name] == "L" * 80


def test_group_list_merges_case_and_counts_active(client, auth_headers):
    h, g = auth_headers, _u("Grp")
    _create(client, h, account_group=g)
    _create(client, h, account_group=g.upper())
    gone = _create(client, h, account_group=g)
    assert client.delete(f"{SUP}/{gone['id']}", headers=h).status_code == 204
    data = client.get(f"{SUP}/account-groups", headers=h).json()
    assert data[0]["name"] == "Sundry Creditors" and data[0]["is_standard"]
    mine = [x for x in data if x["name"].lower() == g.lower()]
    assert mine == [{"name": g, "is_standard": False, "supplier_count": 2}]


def test_ledger_report_groups_and_filters(client, auth_headers):
    h, g = auth_headers, _u("Grp")
    a = _create(client, h, account_group=g, opening_balance=100)
    b = _create(client, h, account_group=g.upper(), opening_balance=50)
    other = _create(client, h, opening_balance=7)

    everything = client.get(LEDGER, headers=h).json()
    group = next(x for x in everything["groups"] if x["account_group"].lower() == g.lower())
    assert group["suppliers"] == 2 and group["closing_balance"] == pytest.approx(150)
    assert sum(x["closing_balance"] for x in everything["groups"]) == pytest.approx(
        everything["summary"]["closing_balance"])

    only = client.get(LEDGER, headers=h, params={"account_group": g}).json()
    assert {r["supplier_id"] for r in only["rows"]} == {a["id"], b["id"]}
    assert only["summary"]["closing_balance"] == pytest.approx(150)
    assert other["id"] not in {r["supplier_id"] for r in only["rows"]}

    for params in ({}, {"account_group": g}, {"account_group": "no such group"}):
        r = client.get(f"{LEDGER}/pdf", headers=h, params=params)
        assert r.status_code == 200 and r.content.startswith(b"%PDF")


def test_import_normalizes_and_rejects_long_group(client, auth_headers):
    good, bad = _u("Imp"), _u("Imp")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Suppliers"
    ws.append(["name", "account_group"])
    ws.append([good, " sundry debtors "])
    ws.append([bad, "x" * 61])
    buf = io.BytesIO()
    wb.save(buf)
    r = client.post(f"{SUP}/import", headers=auth_headers, params={"dry_run": "false"},
                    files={"file": ("s.xlsx", buf.getvalue(), "application/octet-stream")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] == 1 and "account_group" in body["errors"][0]["message"]
    got = {s["name"]: s["account_group"] for s in client.get(SUP, headers=auth_headers).json()}
    assert got[good] == "Sundry Debtors" and bad not in got


def test_tally_export_places_suppliers_under_their_group(client, auth_headers, db_session, seed_data):
    from app.models.pharmacy import PharmacyPurchase
    custom = _u("Grp")
    s1 = _create(client, auth_headers, account_group=custom)
    s2 = _create(client, auth_headers, account_group="Current Liabilities")
    for s in (s1, s2):
        db_session.add(PharmacyPurchase(
            purchase_number=_u("PU"), entry_date=date(2017, 2, 3), supplier_id=s["id"],
            status="confirmed", grand_total=100, hospital_id=seed_data["hospital_id"], tax_mode="exclusive"))
    db_session.commit()

    def export(**extra):
        r = client.get("/api/hospital/billing/reports/tally-export.xml", headers=auth_headers, params={
            "date_from": "2017-02-01", "date_to": "2017-02-28", "include": "purchases",
            "include_masters": "true", **extra})
        assert r.status_code == 200, r.text
        root = ET.fromstring(r.content)
        kinds = [m[0].tag for m in root.iter("TALLYMESSAGE")]
        return (kinds, {x.get("NAME"): x.find("PARENT").text for x in root.iter("LEDGER")},
                {x.get("NAME"): x.find("PARENT").text for x in root.iter("GROUP")})

    kinds, ledgers, groups = export()
    assert ledgers[s1["name"]] == custom and ledgers[s2["name"]] == "Current Liabilities"
    assert groups == {custom: "Sundry Creditors"}  # built-in groups are never re-created
    assert kinds.index("GROUP") < kinds.index("LEDGER")

    _, ledgers, groups = export(use_supplier_ledgers="false")
    assert groups == {} and s1["name"] not in ledgers
