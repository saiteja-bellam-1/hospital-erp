"""Excel export of the user roster. Passwords must never appear in the file."""
import csv
import io
from io import BytesIO

import pytest
from openpyxl import load_workbook

from app.models.doctor_availability import DoctorAvailability
from app.models.user import User, UserRole
from app.services.user_csv_import import USER_ROUNDTRIP_HEADERS
from app.utils.auth import create_access_token, get_password_hash


@pytest.fixture(scope="module")
def hospital_admin(TestSessionLocal, seed_data):
    session = TestSessionLocal()
    try:
        role = session.query(UserRole).filter_by(name="hospital_admin").first()
        if role is None:
            role = UserRole(name="hospital_admin", is_system_role=True)
            session.add(role)
            session.flush()
        user = session.query(User).filter_by(username="testhospadmin").first()
        if user is None:
            user = User(
                username="testhospadmin",
                password_hash=get_password_hash("hosp123"),
                email="hospadmin@test.com",
                first_name="Hosp",
                last_name="Admin",
                role_id=role.id,
                hospital_id=seed_data["hospital_id"],
                is_active=True,
            )
            session.add(user)
            session.commit()
        token = create_access_token(data={"sub": "testhospadmin"})
        return {"Authorization": f"Bearer {token}"}
    finally:
        session.close()


def _sheet(client, headers):
    res = client.get("/api/admin/users/export/xlsx", headers=headers)
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    wb = load_workbook(BytesIO(res.content))
    sheet = wb.active
    header = [cell.value for cell in sheet[1]]
    rows = list(sheet.iter_rows(min_row=2, values_only=True))
    return header, rows


def test_export_includes_roster_without_passwords(client, auth_headers):
    header, rows = _sheet(client, auth_headers)
    assert header == list(USER_ROUNDTRIP_HEADERS)
    # Importer-compatible: password column exists but is always blank.
    pw = header.index("password")
    assert all(not row[pw] for row in rows)
    by_username = {row[0]: row for row in rows}
    assert "testadmin" in by_username
    assert "testdoctor" in by_username
    assert by_username["testdoctor"][2:4] == ("Dr", "Smith")
    assert by_username["testdoctor"][header.index("role")] == "doctor"
    joined = " ".join(str(cell or "") for row in rows for cell in row).lower()
    assert "doctor123" not in joined
    assert "admin123" not in joined


def test_hospital_admin_export_hides_vendor_account(client, hospital_admin):
    header, rows = _sheet(client, hospital_admin)
    usernames = {row[0] for row in rows}
    assert "testadmin" not in usernames
    assert "testdoctor" in usernames
    assert all(not row[header.index("password")] for row in rows)


def test_non_admin_cannot_export_users(client):
    token = create_access_token(data={"sub": "testreceptionist"})
    res = client.get(
        "/api/admin/users/export/xlsx",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res.status_code == 403


def _upload(client, headers, wb):
    buf = BytesIO()
    wb.save(buf)
    return client.post(
        "/api/admin/users/bulk-import",
        headers=headers,
        files={"file": ("users.xlsx", buf.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    ).json()


def test_exported_file_round_trips_into_import(client, auth_headers):
    """Export -> rename identities -> import must be accepted (was: missing role/password)."""
    res = client.get("/api/admin/users/export/xlsx", headers=auth_headers)
    wb = load_workbook(BytesIO(res.content))
    sheet = wb.active
    header = [c.value for c in sheet[1]]
    u, e, r = header.index("username"), header.index("email"), header.index("role")
    keep = []
    for row in list(sheet.iter_rows(min_row=2)):
        if row[r].value == "doctor":
            row[u].value = "rt_" + row[u].value
            row[e].value = "rt_" + row[e].value
            keep.append(row[u].value)
    assert keep, "fixture must contain a doctor"
    for row in list(sheet.iter_rows(min_row=2)):
        if not str(row[u].value).startswith("rt_"):
            sheet.delete_rows(row[0].row)
    # Doctors need specialization/license in the import; make sure they're present.
    for row in sheet.iter_rows(min_row=2):
        row[header.index("specialization")].value = row[header.index("specialization")].value or "General"
        row[header.index("license_number")].value = row[header.index("license_number")].value or "LIC-RT-1"
        row[header.index("status")].value = "Inactive"
        row[header.index("inpatient_fee_charge_mode")].value = "per_visit"
        row[header.index("default_consultation_duration")].value = 20
    out = _upload(client, auth_headers, wb)
    assert out["ok"], out
    assert set(out["usernames"]) == set(keep)
    # Blank password => temp password generated for every row.
    assert set(out["generated_passwords"]) == set(keep)
    assert all(len(p) >= 8 for p in out["generated_passwords"].values())


def test_export_header_matches_import_sample(client, auth_headers):
    header, _rows = _sheet(client, auth_headers)
    sample = client.get("/api/admin/users/bulk-import-sample/all", headers=auth_headers)
    assert sample.status_code == 200
    sample_header = next(csv.reader(io.StringIO(sample.text)))
    assert sample_header == header == list(USER_ROUNDTRIP_HEADERS)


def test_exported_file_keeps_status_charge_mode_and_duration(client, auth_headers, db_session):
    """Values written into the export columns must survive a re-import."""
    res = client.get("/api/admin/users/export/xlsx", headers=auth_headers)
    wb = load_workbook(BytesIO(res.content))
    sheet = wb.active
    header = [c.value for c in sheet[1]]
    u, e, r = header.index("username"), header.index("email"), header.index("role")
    kept = None
    data_rows = list(sheet.iter_rows(min_row=2))
    for row in data_rows:
        if row[r].value == "doctor" and kept is None:
            row[u].value = "rtfee_" + row[u].value
            row[e].value = "rtfee_" + row[e].value
            row[header.index("specialization")].value = "Cardiology"
            row[header.index("license_number")].value = "LIC-FEE-1"
            row[header.index("status")].value = "Inactive"
            row[header.index("inpatient_fee_charge_mode")].value = "per_visit"
            row[header.index("default_consultation_duration")].value = 20
            row[header.index("consultation_fee_inr")].value = "900"
            kept = row[u].value
    assert kept
    for row in reversed(data_rows):
        if row[u].value != kept:
            sheet.delete_rows(row[0].row)
    out = _upload(client, auth_headers, wb)
    assert out["ok"], out
    user = db_session.query(User).filter_by(username=kept).one()
    assert user.is_active is False
    assert user.inpatient_fee_charge_mode == "per_visit"
    assert user.consultation_fee_inr == "900"
    assert user.must_change_password is True
    avail = db_session.query(DoctorAvailability).filter_by(doctor_id=user.id).one()
    assert avail.default_consultation_duration == 20


def test_import_rejects_super_admin_row(client, auth_headers):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["username", "email", "first_name", "last_name", "role"])
    ws.append(["sa_x", "sa_x@t.com", "S", "A", "super_admin"])
    out = _upload(client, auth_headers, wb)
    assert out["ok"] is False
    assert any(err["field"] == "role" for err in out["errors"])
