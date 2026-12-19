"""Pharmacy sale-rate adjustment.

1. PATCH /api/pharmacy/batches/{id}/rates — permanent batch MRP / Rate A / B
   edit for pharmacy_admin / hospital_admin / super_admin.
2. Per-sale strip-rate override at the POS (create + edit sale), same roles.
"""
import json
import uuid
from datetime import date, timedelta

import pytest

from app.utils.auth import create_access_token, get_password_hash
from app.services.db_seed import _PHARMACY_ALL, _PHARMACIST_DEFAULT


_ctx: dict = {}


def _headers(username):
    return {"Authorization": f"Bearer {create_access_token({'sub': username})}"}


@pytest.fixture(scope="module")
def rate_setup(seed_data, TestSessionLocal):
    from app.models.user import User, UserRole
    from app.models.permissions import RoleModulePermission
    from app.models.system import SystemModule
    from app.models.pharmacy import PharmacyUserStore
    from app.services.pharmacy_store_service import get_default_store

    hid = seed_data["hospital_id"]
    db = TestSessionLocal()
    try:
        mod = db.query(SystemModule).filter(SystemModule.module_name == "pharmacy").first()
        if not mod:
            db.add(SystemModule(
                module_name="pharmacy", display_name="Pharmacy", description="Pharmacy",
                is_enabled=True, is_always_enabled=False,
            ))
        else:
            mod.is_enabled = True
        db.flush()

        def _role(name, perms=None):
            role = db.query(UserRole).filter(UserRole.name == name).first()
            if not role:
                role = UserRole(name=name, is_system_role=True)
                db.add(role)
                db.flush()
            if perms is not None:
                rp = db.query(RoleModulePermission).filter(
                    RoleModulePermission.role_id == role.id,
                    RoleModulePermission.module_name == "pharmacy",
                ).first()
                if rp:
                    rp.permissions = list(perms)
                else:
                    db.add(RoleModulePermission(
                        role_id=role.id, module_name="pharmacy", permissions=list(perms),
                    ))
            return role

        roles = {
            "pharmacy_admin": _role("pharmacy_admin", _PHARMACY_ALL),
            "hospital_admin": _role("hospital_admin"),
            # pharmacist gets edit_sale too so the edit-preservation path is reachable
            "pharmacist": _role("pharmacist", list(_PHARMACIST_DEFAULT) + ["edit_sale"]),
            "receptionist": _role("receptionist"),
        }
        store = get_default_store(db, hid)
        users = {}
        for role_name, username in (
            ("pharmacy_admin", "ra_pharm_admin"),
            ("hospital_admin", "ra_hosp_admin"),
            ("pharmacist", "ra_pharmacist"),
            ("receptionist", "ra_receptionist"),
        ):
            u = db.query(User).filter(User.username == username).first()
            if not u:
                u = User(
                    username=username, password_hash=get_password_hash("x12345"),
                    email=f"{username}@test.com", first_name=username, last_name="U",
                    role_id=roles[role_name].id, hospital_id=hid, is_active=True,
                )
                db.add(u)
                db.flush()
            users[username] = u.id
            if not db.query(PharmacyUserStore).filter(
                PharmacyUserStore.user_id == u.id, PharmacyUserStore.store_id == store.id,
            ).first():
                db.add(PharmacyUserStore(user_id=u.id, store_id=store.id, hospital_id=hid))
        db.commit()
        _ctx.update({"store_id": store.id, "hospital_id": hid, "users": users})
    finally:
        db.close()
    yield _ctx


@pytest.fixture(autouse=True)
def _pharmacy_module_open(rate_setup, db_session, monkeypatch):
    """Isolate from license / module state left behind by other test files.

    Earlier tests may install a license whose features omit ``pharmacy`` or
    toggle the module off; this file is about role gating, so neutralise both.
    """
    from app.models.system import SystemModule
    import app.services.license_service as license_service

    monkeypatch.setattr(license_service, "license_denies_module", lambda db, module: False)
    mod = db_session.query(SystemModule).filter(SystemModule.module_name == "pharmacy").first()
    if mod and not mod.is_enabled:
        mod.is_enabled = True
        db_session.commit()
    yield


@pytest.fixture()
def med_batch(rate_setup, db_session):
    """Medicine 10 tabs/strip, MRP 100, Rate A 90 / Rate B 85 per strip, 12% GST."""
    from app.models.pharmacy import Medicine, PharmacyHSN, PharmacyInventory

    hid = rate_setup["hospital_id"]
    hsn = PharmacyHSN(code=f"RA{uuid.uuid4().hex[:4]}", sgst_pct=6, cgst_pct=6, hospital_id=hid)
    db_session.add(hsn); db_session.flush()
    med = Medicine(
        medicine_code=f"RA{uuid.uuid4().hex[:6]}", name=f"RateMed-{uuid.uuid4().hex[:5]}",
        unit_price=90.0, mrp=100.0, rate_a=90.0, rate_b=85.0, strip_conversion_factor=10,
        hsn_id=hsn.id, requires_prescription=False, hospital_id=hid,
    )
    db_session.add(med); db_session.flush()
    inv = PharmacyInventory(
        medicine_id=med.id, batch_number=f"RB-{uuid.uuid4().hex[:5]}",
        expiry_date=date.today() + timedelta(days=400), quantity_in_stock=1000,
        cost_price=5.0, selling_price=90.0, mrp=100.0, rate_a=90.0, rate_b=85.0,
        strip_conversion_factor=10, store_id=rate_setup["store_id"], hsn_id=hsn.id,
        hospital_id=hid, is_active=True,
    )
    db_session.add(inv); db_session.commit()
    return {"medicine_id": med.id, "batch_id": inv.id, "name": med.name}


def _sale_body(mb, *, strips=2, rate=None, tier="A", store_id=None):
    line = {
        "medicine_id": mb["medicine_id"], "batch_id": mb["batch_id"],
        "qty_strips": strips, "rate_tier": tier,
    }
    if rate is not None:
        line["rate"] = rate
        line["rate_override_reason"] = "Loyal customer"
    return {
        "payment_type": "cash", "tax_mode": "inclusive",
        "store_id": store_id or _ctx["store_id"],
        "patient_name": "Rate Patient", "items": [line],
    }


# ---------------------------------------------------------------------------
# Batch rate edit
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("who", ["ra_pharm_admin", "ra_hosp_admin", "super"])
def test_batch_rate_edit_allowed_roles(client, auth_headers, med_batch, who):
    headers = auth_headers if who == "super" else _headers(who)
    r = client.patch(
        f"/api/pharmacy/batches/{med_batch['batch_id']}/rates", headers=headers,
        json={"mrp": 110, "rate_a": 95.5, "rate_b": 88, "reason": "Supplier price revision"},
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["mrp"] == 110 and d["rate_a"] == 95.5 and d["rate_b"] == 88
    assert d["changed"] is True
    assert d["warnings"] == []


@pytest.mark.parametrize("who", ["ra_pharmacist", "ra_receptionist"])
def test_batch_rate_edit_forbidden_roles(client, rate_setup, med_batch, who):
    r = client.patch(
        f"/api/pharmacy/batches/{med_batch['batch_id']}/rates", headers=_headers(who),
        json={"rate_a": 50, "reason": "Should fail"},
    )
    assert r.status_code == 403, r.text


@pytest.mark.parametrize("body", [
    {"rate_a": 50},                              # missing reason
    {"rate_a": 50, "reason": "ab"},              # reason too short
    {"rate_a": 50, "reason": "   "},             # blank reason
    {"rate_a": -1, "reason": "negative rate"},
    {"mrp": -5, "reason": "negative mrp"},
    {"rate_b": -0.5, "reason": "negative rate b"},
])
def test_batch_rate_edit_validation(client, auth_headers, med_batch, body):
    r = client.patch(
        f"/api/pharmacy/batches/{med_batch['batch_id']}/rates",
        headers=auth_headers, json=body,
    )
    assert r.status_code == 422, r.text


def test_batch_rate_edit_requires_a_field(client, auth_headers, med_batch):
    r = client.patch(
        f"/api/pharmacy/batches/{med_batch['batch_id']}/rates",
        headers=auth_headers, json={"reason": "nothing to change"},
    )
    assert r.status_code == 400


def test_batch_rate_edit_warns_above_mrp(client, auth_headers, med_batch):
    r = client.patch(
        f"/api/pharmacy/batches/{med_batch['batch_id']}/rates",
        headers=auth_headers, json={"rate_a": 120, "reason": "Testing warning"},
    )
    assert r.status_code == 200, r.text
    assert any("Rate A" in w for w in r.json()["warnings"])


def test_batch_rate_edit_audit_and_next_sale(client, auth_headers, med_batch, db_session):
    from app.models.audit import AuditLog

    before = client.post("/api/pharmacy/sales", headers=auth_headers, json=_sale_body(med_batch))
    assert before.status_code == 201, before.text
    assert before.json()["grand_total"] == 180.0

    r = client.patch(
        f"/api/pharmacy/batches/{med_batch['batch_id']}/rates",
        headers=_headers("ra_pharm_admin"),
        json={"rate_a": 70, "reason": "Price drop"},
    )
    assert r.status_code == 200, r.text

    row = db_session.query(AuditLog).filter(
        AuditLog.action == "update_batch_rates",
        AuditLog.resource_id == str(med_batch["batch_id"]),
    ).order_by(AuditLog.id.desc()).first()
    assert row is not None
    details = json.loads(row.details)
    assert details["before"]["rate_a"] == 90.0
    assert details["after"]["rate_a"] == 70.0
    assert details["reason"] == "Price drop"

    after = client.post("/api/pharmacy/sales", headers=auth_headers, json=_sale_body(med_batch))
    assert after.status_code == 201, after.text
    assert after.json()["grand_total"] == 140.0
    assert after.json()["items"][0]["rate_overridden"] is False
    # Existing sale untouched
    old = client.get(f"/api/pharmacy/sales/{before.json()['id']}", headers=auth_headers).json()
    assert old["grand_total"] == 180.0


# ---------------------------------------------------------------------------
# Per-sale POS override
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("who", ["ra_pharm_admin", "ra_hosp_admin", "super"])
def test_pos_override_allowed(client, auth_headers, med_batch, who, db_session):
    from app.models.audit import AuditLog

    headers = auth_headers if who == "super" else _headers(who)
    r = client.post("/api/pharmacy/sales", headers=headers,
                    json=_sale_body(med_batch, strips=2, rate=80))
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["grand_total"] == 160.0
    # 12% inclusive on 160 → taxable 142.86, tax 17.14
    assert d["tax_total"] == pytest.approx(17.14, abs=0.01)
    it = d["items"][0]
    assert it["rate"] == 8.0
    assert it["rate_overridden"] is True
    assert it["original_strip_rate"] == 90.0
    assert it["override_strip_rate"] == 80.0
    assert it["rate_override_reason"] == "Loyal customer"
    assert it["line_total"] == 160.0
    log = db_session.query(AuditLog).filter(
        AuditLog.action == "sale_rate_override",
        AuditLog.resource_id == str(d["id"]),
    ).first()
    assert log is not None
    assert json.loads(log.details)["lines"][0]["override_strip_rate"] == 80.0


def test_pos_override_forbidden_for_pharmacist(client, med_batch):
    r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                    json=_sale_body(med_batch, rate=80))
    assert r.status_code == 403, r.text
    assert "needs admin approval" in r.json()["detail"]


def test_pharmacist_catalog_rate_is_not_an_override(client, med_batch):
    """Re-sending the catalog rate is fine for any seller."""
    r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                    json=_sale_body(med_batch, rate=90))
    assert r.status_code == 201, r.text
    assert r.json()["items"][0]["rate_overridden"] is False
    plain = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                        json=_sale_body(med_batch))
    assert plain.status_code == 201, plain.text
    assert plain.json()["grand_total"] == 180.0


def test_pos_override_rate_b_tier(client, auth_headers, med_batch):
    r = client.post("/api/pharmacy/sales", headers=auth_headers,
                    json=_sale_body(med_batch, rate=70, tier="B"))
    assert r.status_code == 201, r.text
    it = r.json()["items"][0]
    assert it["original_strip_rate"] == 85.0
    assert it["override_strip_rate"] == 70.0


def test_pos_override_negative_rate_rejected(client, auth_headers, med_batch):
    r = client.post("/api/pharmacy/sales", headers=auth_headers,
                    json=_sale_body(med_batch, rate=-10))
    assert r.status_code == 422


def _edit_body(mb, *, rate=None, strips=2):
    body = _sale_body(mb, strips=strips, rate=rate)
    body["reason"] = "Edit test"
    return body


def test_sale_edit_keeps_and_changes_override(client, auth_headers, med_batch):
    created = client.post("/api/pharmacy/sales", headers=auth_headers,
                          json=_sale_body(med_batch, rate=80)).json()
    sid = created["id"]

    # Pharmacist re-saves the same override (e.g. changes qty) → allowed, kept.
    r = client.put(f"/api/pharmacy/sales/{sid}", headers=_headers("ra_pharmacist"),
                   json=_edit_body(med_batch, rate=80, strips=3))
    assert r.status_code == 200, r.text
    it = r.json()["items"][0]
    assert it["rate_overridden"] is True and it["override_strip_rate"] == 80.0
    assert r.json()["grand_total"] == 240.0
    assert it["rate_override_reason"] == "Loyal customer"

    # Pharmacist cannot pick a new override rate without an admin approval.
    r = client.put(f"/api/pharmacy/sales/{sid}", headers=_headers("ra_pharmacist"),
                   json=_edit_body(med_batch, rate=60, strips=3))
    assert r.status_code == 403, r.text

    # Admin changes the override.
    r = client.put(f"/api/pharmacy/sales/{sid}", headers=_headers("ra_pharm_admin"),
                   json=_edit_body(med_batch, rate=60, strips=3))
    assert r.status_code == 200, r.text
    assert r.json()["grand_total"] == 180.0
    assert r.json()["items"][0]["override_strip_rate"] == 60.0

    # Dropping the rate reverts to catalog pricing.
    r = client.put(f"/api/pharmacy/sales/{sid}", headers=auth_headers,
                   json=_edit_body(med_batch, strips=3))
    assert r.status_code == 200, r.text
    assert r.json()["grand_total"] == 270.0
    assert r.json()["items"][0]["rate_overridden"] is False


def test_sales_and_tax_reports_reflect_override(client, auth_headers, med_batch):
    r = client.post("/api/pharmacy/sales", headers=auth_headers,
                    json=_sale_body(med_batch, strips=1, rate=50))
    assert r.status_code == 201, r.text
    today = date.today().isoformat()
    rep = client.get("/api/pharmacy/reports/sales", headers=auth_headers, params={
        "date_from": today, "date_to": today, "group_by": "medicine",
        "store_id": _ctx["store_id"],
    })
    assert rep.status_code == 200, rep.text
    row = next(x for x in rep.json() if x["bucket"] == med_batch["name"])
    assert row["grand_total"] == 50.0
    assert row["subtotal"] == pytest.approx(50.0, abs=0.01)

    tax = client.get("/api/pharmacy/reports/tax-summary", headers=auth_headers, params={
        "date_from": today, "date_to": today, "store_id": _ctx["store_id"],
    })
    assert tax.status_code == 200, tax.text
