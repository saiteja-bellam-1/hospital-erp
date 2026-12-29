"""Sign-in lockout, the "Forgot password?" form and the super admin's unlock password."""
from datetime import timedelta

import pytest

from app.models.audit import AuditLog
from app.models.user import User, UserRole
from app.services import account_lockout as lockout
from app.utils.auth import create_access_token, get_password_hash
from app.utils.time import system_now

PW = "right-pass-1"
UNLOCK = "open-sesame-9"


def _headers(username):
    return {"Authorization": f"Bearer {create_access_token(data={'sub': username})}"}


@pytest.fixture()
def people(db_session, seed_data):
    lockout.reset_recovery_limiter()
    names = {"lk_super": "super_admin", "lk_admin": "hospital_admin", "lk_user": "receptionist"}
    for username, role_name in names.items():
        role = db_session.query(UserRole).filter_by(name=role_name).first()
        if role is None:
            role = UserRole(name=role_name, is_system_role=True)
            db_session.add(role)
            db_session.flush()
        db_session.add(User(
            username=username, email=f"{username}@test.com", first_name=username, last_name="X",
            password_hash=get_password_hash(PW), role_id=role.id,
            hospital_id=seed_data["hospital_id"], is_active=True))
    db_session.commit()
    ids = {n: db_session.query(User.id).filter_by(username=n).scalar() for n in names}
    yield ids
    db_session.rollback()
    for user_id in ids.values():
        db_session.query(User).filter_by(id=user_id).delete()
    db_session.commit()
    lockout.reset_recovery_limiter()


@pytest.fixture()
def unlock_set(client, people):
    res = client.put("/api/auth/unlock-password", headers=_headers("lk_super"),
                     json={"current_password": PW, "unlock_password": UNLOCK})
    assert res.status_code == 200, res.text
    return people


@pytest.fixture(autouse=True)
def _licensed(monkeypatch):
    monkeypatch.setattr("app.routes.auth.is_license_valid_for_login", lambda db, role: (True, ""))


def _login(client, username="lk_user", password=PW):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def _lock(client, username="lk_user"):
    for _ in range(lockout.MAX_FAILED_LOGINS):
        res = _login(client, username, "wrong")
    assert res.status_code == 423
    return res


def _recover(client, **over):
    body = {"username": "lk_user", "unlock_password": UNLOCK, **over}
    return client.post("/api/auth/recover-account", json=body)


def test_locks_after_five_wrong_passwords_and_expires(client, people, db_session):
    for _ in range(4):
        assert _login(client, password="wrong").status_code == 401
    assert _login(client, password="wrong").status_code == 423
    refused = _login(client)
    assert refused.status_code == 423 and "locked" in refused.json()["detail"].lower()

    user = db_session.get(User, people["lk_user"])
    user.locked_until = system_now() - timedelta(seconds=1)
    db_session.commit()
    # A run-out lock gives a fresh set of attempts, not an instant re-lock
    assert _login(client, password="wrong").status_code == 401
    assert _login(client).status_code == 200


def test_successful_login_resets_the_count(client, people):
    for _ in range(2):
        for _ in range(4):
            assert _login(client, password="wrong").status_code == 401
        assert _login(client).status_code == 200


def test_admin_sees_lock_and_unlocks(client, people):
    _lock(client)
    admin = _headers("lk_admin")
    row = lambda: next(u for u in client.get("/api/admin/users", headers=admin).json()
                       if u["username"] == "lk_user")
    assert row()["is_locked"] is True
    url = f"/api/admin/users/{people['lk_user']}/unlock"
    assert client.put(url, headers=_headers("lk_user")).status_code == 403
    assert client.put(url, headers=admin).status_code == 200
    assert row()["is_locked"] is False
    assert _login(client).status_code == 200
    assert client.put(f"/api/admin/users/{people['lk_super']}/unlock", headers=admin).status_code == 403


def test_admin_reset_password_also_unlocks(client, people):
    _lock(client)
    assert client.put(f"/api/admin/users/{people['lk_user']}/reset-password",
                      headers=_headers("lk_admin"), json={"new_password": "temp1234"}).status_code == 200
    assert _login(client, password="temp1234").status_code == 200


def test_only_super_admin_sets_unlock_password(client, people, db_session):
    body = {"current_password": PW, "unlock_password": UNLOCK}
    for name in ("lk_admin", "lk_user"):
        assert client.put("/api/auth/unlock-password", headers=_headers(name), json=body).status_code == 403
        assert client.get("/api/auth/unlock-password", headers=_headers(name)).status_code == 403
    assert client.put("/api/auth/unlock-password", json=body).status_code in (401, 403)
    sa = _headers("lk_super")
    assert client.get("/api/auth/unlock-password", headers=sa).json() == {"is_set": False}
    for bad in ({"current_password": "nope"}, {"unlock_password": "short"}, {"unlock_password": PW},
                {"unlock_password": "x" * 73}):
        assert client.put("/api/auth/unlock-password", headers=sa, json={**body, **bad}).status_code == 400
    assert _recover(client).status_code == 400  # none set yet
    assert client.put("/api/auth/unlock-password", headers=sa, json=body).status_code == 200
    assert client.get("/api/auth/unlock-password", headers=sa).json() == {"is_set": True}
    assert UNLOCK not in db_session.get(User, people["lk_super"]).unlock_password_hash


@pytest.mark.parametrize("username", ["lk_user", "lk_admin"])
def test_recover_sets_new_password(client, unlock_set, db_session, username):
    _lock(client, username)
    res = _recover(client, username=username, new_password="brand-new-1")
    assert res.status_code == 200, res.text
    assert "access_token" not in res.json()
    assert _login(client, username, "brand-new-1").status_code == 200
    assert _login(client, username, PW).status_code == 401
    log = db_session.query(AuditLog).filter_by(
        action="account_recovered", resource_id=str(unlock_set[username])).one()
    assert UNLOCK not in log.description and "brand-new-1" not in log.description


def test_recover_can_only_unlock(client, unlock_set):
    _lock(client)
    assert _recover(client).status_code == 200
    assert _login(client).status_code == 200


def test_unlock_password_is_not_a_login(client, unlock_set):
    assert _login(client, password=UNLOCK).status_code == 401


def test_recover_refusals(client, unlock_set, db_session):
    assert _recover(client, username="lk_super", new_password="takeover-1").status_code == 403
    assert _login(client, "lk_super").status_code == 200
    assert _recover(client, username="nobody").status_code == 404
    assert _recover(client, new_password="abc").status_code == 400
    assert _recover(client, new_password=UNLOCK).status_code == 400
    # Without the unlock password, real and made-up usernames look the same
    real, fake = _recover(client, unlock_password="bad"), _recover(client, username="nobody", unlock_password="bad")
    assert (real.status_code, real.json()) == (fake.status_code, fake.json())
    db_session.get(User, unlock_set["lk_user"]).is_active = False
    db_session.commit()
    assert _recover(client).status_code == 403


def test_guessing_the_unlock_password_is_limited(client, unlock_set, monkeypatch):
    for _ in range(lockout.MAX_RECOVERY_FAILURES_PER_CLIENT):
        assert _recover(client, unlock_password="bad").status_code == 400
    assert _recover(client).status_code == 429  # even the right one
    real = lockout._now
    monkeypatch.setattr(lockout, "_now", lambda: real() + lockout.RECOVERY_WINDOW_SECONDS + 1)
    assert _recover(client).status_code == 200
