"""Medicine catalog import: preview does not write, duplicates collapse, large files run as a job."""
import os
import time
import uuid

from app.models.pharmacy import Medicine, MedicineCategory, PharmacyImportJob
from app.services.pharmacy_import import import_medicines
def _csv(*rows):
    return ("\n".join(rows) + "\n").encode("utf-8")


def _user(seed_data):
    from types import SimpleNamespace
    return SimpleNamespace(
        hospital_id=seed_data["hospital_id"],
        id=seed_data["admin_user_id"],
        role_names=["super_admin"],
        role=None,
        roles=[],
    )


def _wait_for_job(client, auth_headers, job_id, timeout=15):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        res = client.get(
            f"/api/pharmacy/medicines/import/jobs/{job_id}",
            headers=auth_headers,
        )
        assert res.status_code == 200, res.text
        last = res.json()
        if last["job_status"] in ("completed", "failed"):
            return last
        time.sleep(0.2)
    raise AssertionError(f"import job {job_id} did not finish: {last}")


def test_dry_run_does_not_insert_medicines_or_masters(db_session, seed_data):
    code = f"DR{uuid.uuid4().hex[:8]}".upper()
    category = f"DryCat{uuid.uuid4().hex[:6]}"
    content = _csv(
        "medicine_code,name,category,mrp",
        f"{code},Preview Only,{category},12",
    )
    summary = import_medicines(
        db_session, _user(seed_data), content, "preview.csv",
        dry_run=True, on_duplicate="skip",
    )
    assert summary["created"] == 1
    assert summary["error_count"] == 0
    assert any(item.startswith("category:") for item in summary["masters_created"])
    assert db_session.query(Medicine).filter(Medicine.medicine_code == code).first() is None
    assert db_session.query(MedicineCategory).filter(MedicineCategory.name == category).first() is None
    db_session.rollback()


def test_duplicate_codes_in_one_file_create_one_medicine(db_session, seed_data):
    code = f"DP{uuid.uuid4().hex[:8]}".upper()
    content = _csv(
        "medicine_code,name,category,mrp",
        f"{code},First Name,General,10",
        f"{code},Second Name,General,11",
    )
    summary = import_medicines(
        db_session, _user(seed_data), content, "dupes.csv",
        dry_run=False, on_duplicate="skip",
    )
    assert summary["created"] == 1
    assert summary["skipped"] == 1
    rows = db_session.query(Medicine).filter(Medicine.medicine_code == code).all()
    assert len(rows) == 1
    assert rows[0].name == "First Name"
    db_session.rollback()


def test_preview_and_errors_are_capped(db_session, seed_data):
    lines = ["medicine_code,name,category,mrp"]
    for i in range(101):
        lines.append(f"CAP{i:04d},Cap {i},General,5")
    summary = import_medicines(
        db_session, _user(seed_data), _csv(*lines), "capped.csv",
        dry_run=True, on_duplicate="skip",
    )
    assert summary["created"] == 101
    assert len(summary["preview"]) == 100
    assert summary["preview_omitted"] == 1
    db_session.rollback()


def test_short_file_finishes_in_the_request(client, auth_headers, db_session, seed_data):
    code = f"SH{uuid.uuid4().hex[:8]}".upper()
    content = _csv(
        "medicine_code,name,category,mrp",
        f"{code},Short Med,General,9",
    )
    res = client.post(
        "/api/pharmacy/medicines/import",
        headers=auth_headers,
        files={"file": ("short.csv", content, "text/csv")},
        data={"dry_run": "false", "on_duplicate": "skip"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["background"] is False
    assert body["job_id"] is None
    assert body["created"] == 1
    db_session.rollback()
    med = db_session.query(Medicine).filter(Medicine.medicine_code == code).first()
    assert med is not None
    assert med.name == "Short Med"


def test_large_file_runs_as_a_background_job(client, auth_headers, db_session, seed_data, monkeypatch):
    monkeypatch.setattr(
        "app.services.pharmacy_import_jobs.SYNC_MAX_ROWS",
        0,
    )

    code = f"BG{uuid.uuid4().hex[:8]}".upper()
    content = _csv(
        "medicine_code,name,category,mrp",
        f"{code},Background Med,General,15",
    )
    files = {"file": ("large.csv", content, "text/csv")}

    preview = client.post(
        "/api/pharmacy/medicines/import",
        headers=auth_headers,
        files=files,
        data={"dry_run": "true", "on_duplicate": "skip"},
    )
    assert preview.status_code == 200, preview.text
    queued = preview.json()
    assert queued["background"] is True
    assert queued["job_status"] == "queued"
    assert queued["job_id"]

    checked = _wait_for_job(client, auth_headers, queued["job_id"])
    assert checked["job_status"] == "completed", checked.get("message")
    assert checked["dry_run"] is True
    assert checked["created"] == 1
    db_session.rollback()
    assert db_session.query(Medicine).filter(Medicine.medicine_code == code).first() is None

    saved = client.post(
        "/api/pharmacy/medicines/import",
        headers=auth_headers,
        files=files,
        data={"dry_run": "false", "on_duplicate": "skip"},
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["background"] is True
    finished = _wait_for_job(client, auth_headers, body["job_id"])
    assert finished["job_status"] == "completed", finished.get("message")
    assert finished["created"] == 1
    assert finished["dry_run"] is False

    db_session.rollback()
    med = db_session.query(Medicine).filter(Medicine.medicine_code == code).first()
    assert med is not None
    assert med.name == "Background Med"

    job = db_session.query(PharmacyImportJob).filter(PharmacyImportJob.id == body["job_id"]).one()
    assert job.stored_path
    assert not os.path.isfile(job.stored_path)

    active = client.get("/api/pharmacy/medicines/import/jobs/active", headers=auth_headers)
    assert active.status_code == 200
    assert active.json()["job_id"] == body["job_id"]


def test_medicine_list_pages_past_five_hundred(client, auth_headers):
    prefix = f"PG{uuid.uuid4().hex[:6]}".upper()
    lines = ["medicine_code,name,category,mrp"]
    for i in range(3):
        lines.append(f"{prefix}{i},{prefix} Name {i},General,5")
    imported = client.post(
        "/api/pharmacy/medicines/import",
        headers=auth_headers,
        files={"file": ("page.csv", _csv(*lines), "text/csv")},
        data={"dry_run": "false", "on_duplicate": "skip"},
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["created"] == 3

    first = client.get(
        "/api/pharmacy/medicines",
        headers=auth_headers,
        params={"search": prefix, "limit": 2, "offset": 0, "include_hidden": True},
    )
    assert first.status_code == 200, first.text
    assert first.headers["x-total-count"] == "3"
    assert len(first.json()) == 2

    second = client.get(
        "/api/pharmacy/medicines",
        headers=auth_headers,
        params={"search": prefix, "limit": 2, "offset": 2, "include_hidden": True},
    )
    assert second.status_code == 200, second.text
    assert len(second.json()) == 1
    assert second.json()[0]["medicine_code"].startswith(prefix)


def test_second_import_is_rejected_while_one_is_queued(client, auth_headers, db_session, seed_data):
    job = PharmacyImportJob(
        hospital_id=seed_data["hospital_id"],
        user_id=seed_data["admin_user_id"],
        kind="medicines",
        status="queued",
        phase="queued",
        filename="blocked.csv",
        stored_path="",
        dry_run=False,
        on_duplicate="skip",
    )
    db_session.add(job)
    db_session.commit()
    try:
        content = _csv("medicine_code,name,category", "BLK1,Blocked,General")
        res = client.post(
            "/api/pharmacy/medicines/import",
            headers=auth_headers,
            files={"file": ("blocked.csv", content, "text/csv")},
            data={"dry_run": "true", "on_duplicate": "skip"},
        )
        assert res.status_code == 409, res.text
        assert "already running" in res.json()["detail"]
    finally:
        db_session.delete(job)
        db_session.commit()
