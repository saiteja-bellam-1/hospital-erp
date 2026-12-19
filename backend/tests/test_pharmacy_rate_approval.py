"""On-the-spot admin approval for a non-admin seller's POS rate override.

POST /api/pharmacy/rate-override/approve issues a single-use token; the sale
create / edit line carries it in ``rate_override_approval``.
"""
import json
import time
import uuid

import pytest
from jose import jwt

from app.utils.auth import get_password_hash
from tests.test_pharmacy_rate_adjust import (  # noqa: F401  (fixtures)
    _ctx,
    _edit_body,
    _headers,
    _pharmacy_module_open,
    _sale_body,
    med_batch,
    rate_setup,
)

PW = "x12345"
APPROVE = "/api/pharmacy/rate-override/approve"
_users: dict = {}


@pytest.fixture(scope="module")
def approval_users(rate_setup, TestSessionLocal):
    from app.models.hospital import Hospital
    from app.models.pharmacy import PharmacyUserStore
    from app.models.user import User, UserRole

    db = TestSessionLocal()
    try:
        role = {r.name: r for r in db.query(UserRole).all()}
        other = Hospital(
            hospital_id=str(uuid.uuid4()), name="Other Hospital",
            address="x", phone="1", email="other@h.com",
        )
        db.add(other); db.flush()

        def _user(username, role_name, *, hospital_id=None, active=True, extra_roles=()):
            u = db.query(User).filter(User.username == username).first()
            if not u:
                u = User(
                    username=username, password_hash=get_password_hash(PW),
                    email=f"{username}@test.com", first_name=username, last_name="U",
                    role_id=role[role_name].id,
                    hospital_id=hospital_id or rate_setup["hospital_id"], is_active=active,
                )
                for r in extra_roles:
                    u.roles.append(role[r])
                db.add(u); db.flush()
            if (hospital_id or rate_setup["hospital_id"]) == rate_setup["hospital_id"] and not (
                db.query(PharmacyUserStore).filter(
                    PharmacyUserStore.user_id == u.id,
                    PharmacyUserStore.store_id == rate_setup["store_id"],
                ).first()
            ):
                db.add(PharmacyUserStore(
                    user_id=u.id, store_id=rate_setup["store_id"],
                    hospital_id=rate_setup["hospital_id"],
                ))
            _users[username] = u.id
            return u

        _user("ap_inactive_admin", "pharmacy_admin", active=False)
        _user("ap_other_admin", "hospital_admin", hospital_id=other.id)
        _user("ap_pharmacist2", "pharmacist")
        # Primary role pharmacist, pharmacy_admin via the many-to-many roles.
        _user("ap_multi_admin", "pharmacist", extra_roles=("pharmacy_admin",))
        db.commit()
        _users.update(rate_setup["users"])
        su = db.query(User).filter(User.username == "testadmin").first()
        _users["testadmin"] = su.id
    finally:
        db.close()
    return _users


@pytest.fixture(autouse=True)
def _fresh_limiter(approval_users):
    from app.services import rate_override_approval as appr
    appr.reset_state()
    yield
    appr.reset_state()


def _approve(client, mb, *, requester="ra_pharmacist", approver="ra_pharm_admin",
             password=PW, rate=80, batch=True, reason="Loyal customer"):
    return client.post(APPROVE, headers=_headers(requester), json={
        "approver_username": approver,
        "approver_password": password,
        "medicine_id": mb["medicine_id"],
        "batch_id": mb["batch_id"] if batch else None,
        "strip_rate": rate,
        "reason": reason,
        "store_id": _ctx["store_id"],
    })


def _token_sale(mb, token, *, rate=80, strips=2, batch=True):
    body = _sale_body(mb, strips=strips, rate=rate)
    if not batch:
        body["items"][0].pop("batch_id")
    body["items"][0]["rate_override_approval"] = token
    return body


# ---------------------------------------------------------------------------
# Approve endpoint
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("approver,password", [
    ("ra_pharm_admin", PW), ("ra_hosp_admin", PW), ("testadmin", "admin123"),
    ("ap_multi_admin", PW),
])
def test_approve_success_for_admin_roles(client, med_batch, approver, password):
    r = _approve(client, med_batch, approver=approver, password=password)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["approval_token"] and d["approver_name"] and d["expires_at"]
    assert d["approver_id"] == _users[approver]
    assert d["catalog_strip_rate"] == 90.0
    claims = jwt.get_unverified_claims(d["approval_token"])
    assert claims["requester_id"] == _users["ra_pharmacist"]
    assert claims["medicine_id"] == med_batch["medicine_id"]
    assert claims["batch_id"] == med_batch["batch_id"]
    assert claims["strip_rate"] == 80.0
    assert claims["reason"] == "Loyal customer"
    assert claims["jti"]
    assert 500 < claims["exp"] - time.time() <= 600


@pytest.mark.parametrize("approver,password", [
    ("ra_pharm_admin", "wrong"),        # wrong password
    ("no_such_user", PW),               # unknown user
    ("ap_inactive_admin", PW),          # inactive approver
    ("ap_other_admin", PW),             # other hospital
])
def test_approve_bad_credentials_generic_401(client, med_batch, approver, password):
    r = _approve(client, med_batch, approver=approver, password=password)
    assert r.status_code == 401, r.text
    assert r.json()["detail"] == "Invalid admin username or password"


def test_approve_non_admin_approver_403(client, med_batch):
    r = _approve(client, med_batch, approver="ap_pharmacist2")
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == "This user cannot approve rate changes"


def test_self_approval_by_non_admin_rejected(client, med_batch):
    r = _approve(client, med_batch, requester="ra_pharmacist", approver="ra_pharmacist")
    assert r.status_code == 403, r.text
    assert "own" in r.json()["detail"]


def test_approve_requires_reason_and_sales_permission(client, med_batch):
    r = _approve(client, med_batch, reason="  ")
    assert r.status_code == 422
    # Receptionist has no pharmacy sale permission.
    r = _approve(client, med_batch, requester="ra_receptionist")
    assert r.status_code == 403


def test_rate_limit_per_requester(client, med_batch):
    for _ in range(5):
        assert _approve(client, med_batch, password="bad").status_code == 401
    # Even the right password is refused while locked.
    r = _approve(client, med_batch)
    assert r.status_code == 429, r.text
    # Another requester using another approver is unaffected.
    ok = _approve(client, med_batch, requester="ap_pharmacist2", approver="ra_hosp_admin")
    assert ok.status_code == 200, ok.text


def test_rate_limit_per_approver_username(client, med_batch):
    for i in range(5):
        requester = "ap_pharmacist2" if i % 2 else "ra_pharmacist"
        assert _approve(client, med_batch, requester=requester,
                        approver="ra_hosp_admin", password="bad").status_code == 401
    r = _approve(client, med_batch, requester="ap_pharmacist2", approver="ra_hosp_admin")
    assert r.status_code == 429, r.text


def test_rate_limit_expires(client, med_batch, monkeypatch):
    from app.services import rate_override_approval as appr
    for _ in range(5):
        _approve(client, med_batch, password="bad")
    assert _approve(client, med_batch).status_code == 429
    real = time.time
    monkeypatch.setattr(appr, "_now", lambda: real() + appr.LOCKOUT_SECONDS + 5)
    assert _approve(client, med_batch).status_code == 200


def test_approval_attempts_are_audited_without_password(client, med_batch, db_session):
    from app.models.audit import AuditLog

    secret = "Sup3rSecretPw!"
    assert _approve(client, med_batch, password=secret).status_code == 401
    assert _approve(client, med_batch).status_code == 200
    rows = db_session.query(AuditLog).filter(
        AuditLog.action == "sale_rate_override_approval",
        AuditLog.resource_id == str(med_batch["medicine_id"]),
    ).order_by(AuditLog.id).all()
    outcomes = [json.loads(r.details)["outcome"] for r in rows]
    assert outcomes == ["invalid_credentials", "approved"]
    for r in rows:
        blob = (r.details or "") + (r.description or "")
        assert secret not in blob and PW not in blob
        d = json.loads(r.details)
        assert d["requester_id"] == _users["ra_pharmacist"]
        assert d["approver_username"] == "ra_pharm_admin"
        assert d["catalog_strip_rate"] == 90.0 and d["requested_strip_rate"] == 80.0
    assert json.loads(rows[1].details)["approver_id"] == _users["ra_pharm_admin"]


# ---------------------------------------------------------------------------
# Sale create with approval token
# ---------------------------------------------------------------------------

def test_sale_with_valid_token_applies_override(client, med_batch, db_session):
    from app.models.audit import AuditLog

    token = _approve(client, med_batch).json()["approval_token"]
    r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                    json=_token_sale(med_batch, token))
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["grand_total"] == 160.0
    assert d["tax_total"] == pytest.approx(17.14, abs=0.01)
    it = d["items"][0]
    assert it["rate_overridden"] is True
    assert it["original_strip_rate"] == 90.0 and it["override_strip_rate"] == 80.0
    assert it["rate_overridden_by_id"] == _users["ra_pharm_admin"]
    assert it["rate_override_requested_by_id"] == _users["ra_pharmacist"]
    assert it["rate_overridden_by_name"] == "ra_pharm_admin U"
    assert it["rate_override_reason"] == "Loyal customer"
    log = db_session.query(AuditLog).filter(
        AuditLog.action == "sale_rate_override",
        AuditLog.resource_id == str(d["id"]),
    ).first()
    line = json.loads(log.details)["lines"][0]
    assert line["approved_by_id"] == _users["ra_pharm_admin"]
    assert line["requested_by_id"] == _users["ra_pharmacist"]
    assert line["approval"] == "admin_approved"
    assert line["approved_by"] and line["requested_by"]


def test_sale_fifo_line_without_batch(client, med_batch):
    token = _approve(client, med_batch, batch=False).json()["approval_token"]
    r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                    json=_token_sale(med_batch, token, batch=False))
    assert r.status_code == 201, r.text
    assert r.json()["grand_total"] == 160.0
    # A batch-less approval does not cover a fixed-batch line.
    token = _approve(client, med_batch, batch=False).json()["approval_token"]
    r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                    json=_token_sale(med_batch, token))
    assert r.status_code == 403


def test_sale_missing_token_403(client, med_batch):
    r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                    json=_sale_body(med_batch, rate=80))
    assert r.status_code == 403
    assert "needs admin approval" in r.json()["detail"]


def test_sale_garbage_or_login_token_403(client, med_batch):
    from app.utils.auth import create_access_token
    for bad in ("not-a-token", create_access_token({"sub": "ra_pharm_admin"})):
        r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                        json=_token_sale(med_batch, bad))
        assert r.status_code == 403, r.text


def test_token_mismatch_403(client, med_batch, rate_setup, db_session):
    from app.models.pharmacy import PharmacyInventory

    token = _approve(client, med_batch, rate=80).json()["approval_token"]
    # different rate
    r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                    json=_token_sale(med_batch, token, rate=70))
    assert r.status_code == 403
    # different batch of the same medicine
    src = db_session.query(PharmacyInventory).get(med_batch["batch_id"])
    other = PharmacyInventory(
        medicine_id=src.medicine_id, batch_number=f"RB2-{uuid.uuid4().hex[:4]}",
        expiry_date=src.expiry_date, quantity_in_stock=100, cost_price=5.0,
        selling_price=90.0, mrp=100.0, rate_a=90.0, rate_b=85.0,
        strip_conversion_factor=10, store_id=src.store_id, hsn_id=src.hsn_id,
        hospital_id=src.hospital_id, is_active=True,
    )
    db_session.add(other); db_session.commit()
    body = _token_sale(med_batch, token)
    body["items"][0]["batch_id"] = other.id
    r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"), json=body)
    assert r.status_code == 403
    # different requester
    r = client.post("/api/pharmacy/sales", headers=_headers("ap_pharmacist2"),
                    json=_token_sale(med_batch, token))
    assert r.status_code == 403
    # failed attempts did not burn the token
    r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                    json=_token_sale(med_batch, token))
    assert r.status_code == 201, r.text


def test_token_for_different_medicine_403(client, med_batch, rate_setup, db_session):
    from app.models.pharmacy import Medicine, PharmacyInventory

    med = db_session.query(Medicine).get(med_batch["medicine_id"])
    med2 = Medicine(
        medicine_code=f"RX{uuid.uuid4().hex[:6]}", name=f"RateMed2-{uuid.uuid4().hex[:4]}",
        unit_price=90.0, mrp=100.0, rate_a=90.0, rate_b=85.0, strip_conversion_factor=10,
        hsn_id=med.hsn_id, requires_prescription=False, hospital_id=med.hospital_id,
    )
    db_session.add(med2); db_session.flush()
    src = db_session.query(PharmacyInventory).get(med_batch["batch_id"])
    inv2 = PharmacyInventory(
        medicine_id=med2.id, batch_number=f"RM2-{uuid.uuid4().hex[:4]}",
        expiry_date=src.expiry_date, quantity_in_stock=100, cost_price=5.0,
        selling_price=90.0, mrp=100.0, rate_a=90.0, rate_b=85.0,
        strip_conversion_factor=10, store_id=src.store_id, hsn_id=src.hsn_id,
        hospital_id=src.hospital_id, is_active=True,
    )
    db_session.add(inv2); db_session.commit()
    token = _approve(client, med_batch).json()["approval_token"]
    other = {"medicine_id": med2.id, "batch_id": inv2.id, "name": med2.name}
    r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                    json=_token_sale(other, token))
    assert r.status_code == 403
    assert med2.name in r.json()["detail"]


def test_expired_token_403(client, med_batch, monkeypatch):
    from app.services import rate_override_approval as appr

    real = time.time
    monkeypatch.setattr(appr, "_now", lambda: real() - appr.TOKEN_TTL_SECONDS - 60)
    token = _approve(client, med_batch).json()["approval_token"]
    monkeypatch.setattr(appr, "_now", real)
    r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                    json=_token_sale(med_batch, token))
    assert r.status_code == 403
    assert "Approval expired, ask the admin again" in r.json()["detail"]


def test_reused_token_403(client, med_batch):
    token = _approve(client, med_batch).json()["approval_token"]
    first = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                        json=_token_sale(med_batch, token))
    assert first.status_code == 201, first.text
    again = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                        json=_token_sale(med_batch, token))
    assert again.status_code == 403
    assert "already used" in again.json()["detail"]


def test_failed_sale_releases_token(client, med_batch):
    token = _approve(client, med_batch).json()["approval_token"]
    # Too many strips → 400 after the token was verified; the token stays usable.
    r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                    json=_token_sale(med_batch, token, strips=5000))
    assert r.status_code == 400, r.text
    r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                    json=_token_sale(med_batch, token))
    assert r.status_code == 201, r.text


def test_token_revoked_when_approver_loses_admin(client, med_batch, db_session):
    from app.models.user import User

    token = _approve(client, med_batch, approver="ap_multi_admin").json()["approval_token"]
    u = db_session.query(User).get(_users["ap_multi_admin"])
    u.is_active = False
    db_session.commit()
    try:
        r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                        json=_token_sale(med_batch, token))
        assert r.status_code == 403
    finally:
        u.is_active = True
        db_session.commit()


def test_admin_without_token_still_works(client, med_batch):
    r = client.post("/api/pharmacy/sales", headers=_headers("ra_pharm_admin"),
                    json=_sale_body(med_batch, rate=80))
    assert r.status_code == 201, r.text
    it = r.json()["items"][0]
    assert it["rate_overridden_by_id"] == _users["ra_pharm_admin"]
    assert it["rate_override_requested_by_id"] == _users["ra_pharm_admin"]


# ---------------------------------------------------------------------------
# Sale edit
# ---------------------------------------------------------------------------

def test_sale_edit_unchanged_ok_changed_needs_token(client, med_batch):
    token = _approve(client, med_batch).json()["approval_token"]
    sid = client.post("/api/pharmacy/sales", headers=_headers("ra_pharmacist"),
                      json=_token_sale(med_batch, token)).json()["id"]

    # Unchanged override, qty changed: no new approval; approver/requester kept.
    r = client.put(f"/api/pharmacy/sales/{sid}", headers=_headers("ra_pharmacist"),
                   json=_edit_body(med_batch, rate=80, strips=3))
    assert r.status_code == 200, r.text
    it = r.json()["items"][0]
    assert r.json()["grand_total"] == 240.0
    assert it["rate_overridden_by_id"] == _users["ra_pharm_admin"]
    assert it["rate_override_requested_by_id"] == _users["ra_pharmacist"]

    # New rate without approval → 403.
    r = client.put(f"/api/pharmacy/sales/{sid}", headers=_headers("ra_pharmacist"),
                   json=_edit_body(med_batch, rate=60, strips=3))
    assert r.status_code == 403
    assert "needs admin approval" in r.json()["detail"]

    # New rate with a fresh approval → OK.
    token2 = _approve(client, med_batch, approver="ra_hosp_admin", rate=60).json()["approval_token"]
    body = _edit_body(med_batch, rate=60, strips=3)
    body["items"][0]["rate_override_approval"] = token2
    r = client.put(f"/api/pharmacy/sales/{sid}", headers=_headers("ra_pharmacist"), json=body)
    assert r.status_code == 200, r.text
    it = r.json()["items"][0]
    assert r.json()["grand_total"] == 180.0
    assert it["override_strip_rate"] == 60.0
    assert it["rate_overridden_by_id"] == _users["ra_hosp_admin"]
