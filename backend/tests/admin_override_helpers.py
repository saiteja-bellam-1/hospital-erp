"""Auth headers for admin-override tests.

``auth_headers`` (conftest) is a super_admin. These add a hospital_admin (must
be allowed) and a billing_admin (non-override role, must get 403).
"""
from app.models.user import User, UserRole
from app.utils.auth import create_access_token, get_password_hash


def _user_headers(TestSessionLocal, seed_data, username: str, role_name: str) -> dict:
    session = TestSessionLocal()
    try:
        role = session.query(UserRole).filter_by(name=role_name).first()
        if role is None:
            role = UserRole(name=role_name, is_system_role=True)
            session.add(role)
            session.flush()
        if session.query(User).filter_by(username=username).first() is None:
            session.add(User(
                username=username,
                password_hash=get_password_hash("override123"),
                email=f"{username}@test.com",
                first_name=role_name.replace("_", " ").title(),
                last_name="Override",
                role_id=role.id,
                hospital_id=seed_data["hospital_id"],
                is_active=True,
            ))
        session.commit()
    finally:
        session.close()
    return {"Authorization": f"Bearer {create_access_token(data={'sub': username})}"}


def hospital_admin_headers(TestSessionLocal, seed_data) -> dict:
    return _user_headers(TestSessionLocal, seed_data, "ao_hospital_admin", "hospital_admin")


def non_admin_headers(TestSessionLocal, seed_data) -> dict:
    """billing_admin: has wide module access but is NOT an override role."""
    return _user_headers(TestSessionLocal, seed_data, "ao_billing_admin", "billing_admin")


def delete_with_reason(client, url: str, headers: dict, reason: str = "Entered in error"):
    """TestClient.delete() can't send a JSON body; use request()."""
    return client.request("DELETE", url, json={"reason": reason}, headers=headers)
