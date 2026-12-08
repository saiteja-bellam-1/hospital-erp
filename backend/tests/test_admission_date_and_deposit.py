"""Admission date is chosen on the form. The first deposit uses its own date."""

from datetime import datetime, timedelta

from inpatient_test_helpers import discharge_active_admissions

API = "/api/inpatient"


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat(timespec="seconds")


def _parse(value: str) -> datetime:
    text = (value or "").replace("Z", "")
    if "+" in text[10:]:
        text = text[: text.rfind("+")]
    return datetime.fromisoformat(text)


def test_admission_date_and_deposit_date_are_independent(client, auth_headers, seed_data):
    discharge_active_admissions(client, auth_headers, seed_data["patient_id"])
    listed = client.get(f"{API}/admissions", params={"status": "draft"}, headers=auth_headers)
    for adm in listed.json().get("items", []):
        if adm.get("patient_id") == seed_data["patient_id"]:
            client.post(
                f"{API}/admissions/{adm['id']}/cancel",
                json={"reason": "test cleanup"},
                headers=auth_headers,
            )

    room = client.post(
        f"{API}/rooms",
        json={
            "room_number": "ADT-DATE-1",
            "room_type": "general",
            "bed_count": 1,
            "room_charge_per_day": 800.0,
        },
        headers=auth_headers,
    )
    assert room.status_code == 201, room.text
    room_id = room.json()["id"]

    admit_at = datetime.now().replace(microsecond=0) - timedelta(days=3)
    deposit_at = datetime.now().replace(microsecond=0) - timedelta(hours=5)

    created = client.post(
        f"{API}/admissions",
        json={
            "patient_id": seed_data["patient_id"],
            "admitting_doctor_id": seed_data["doctor_user_id"],
            "room_id": room_id,
            "admission_type": "elective",
            "admission_reason": "Backdated admission",
            "admission_date": _iso(admit_at),
            "save_as_draft": True,
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    admission_id = body["id"]
    assert _parse(body["admission_date"]) == admit_at

    future = client.put(
        f"{API}/admissions/{admission_id}/draft",
        json={"admission_date": _iso(datetime.now() + timedelta(days=2))},
        headers=auth_headers,
    )
    assert future.status_code == 400, future.text

    activated = client.post(
        f"{API}/admissions/{admission_id}/activate",
        json={
            "deposit_amount": 1500,
            "deposit_method": "cash",
            "deposit_received_at": _iso(deposit_at),
        },
        headers=auth_headers,
    )
    assert activated.status_code == 200, activated.text
    assert _parse(activated.json()["admission_date"]) == admit_at

    deposits = client.get(
        f"{API}/admissions/{admission_id}/deposits",
        headers=auth_headers,
    )
    assert deposits.status_code == 200, deposits.text
    rows = [d for d in deposits.json() if d.get("deposit_type") == "initial"]
    assert len(rows) == 1
    assert _parse(rows[0]["received_at"]) == deposit_at
    assert _parse(rows[0]["received_at"]) != admit_at

    client.post(
        f"{API}/admissions/{admission_id}/cancel",
        json={"reason": "test cleanup"},
        headers=auth_headers,
    )
