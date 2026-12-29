"""Certificates issued by reception: catalog, printing, numbering, permissions."""
import re
import uuid
from datetime import date, datetime, timedelta

import pytest

from app.models.certificate import IssuedCertificate
from app.models.patient import Patient
from app.models.user import User, UserRole
from app.services import certificates as service
from app.services.certificate_catalog import BY_KEY, CERTIFICATES, GROUPS
from app.utils.auth import create_access_token, get_password_hash
from app.utils.certificate_pdf import _TOKEN, _Body, info_rows
from app.utils.pdf_service import PDFService

URL = "/api/certificates"
BUILT_IN = {"patient", "relation", "address", "doctor", "declarant", "certificate_date", "attendant_or_patient",
            "witness", "he_she", "his_her", "him_her"}


def _headers(username):
    return {"Authorization": f"Bearer {create_access_token({'sub': username})}"}


@pytest.fixture()
def reception(client, seed_data):
    return _headers("testreceptionist")


@pytest.fixture()
def patient(db_session, seed_data):
    row = Patient(
        patient_id=str(uuid.uuid4()), first_name="Sunitha", last_name="Reddy", gender="female", age=32,
        date_of_birth=date(1994, 5, 1), primary_phone="9000000001", mrn=f"M{uuid.uuid4().hex[:8]}",
        village="Tosham", mandal="Tosham", district="Bhiwani", hospital_id=seed_data["hospital_id"],
    )
    db_session.add(row)
    db_session.commit()
    return row


def _sample(field):
    return {
        "select": lambda: field["options"][0], "yesno": lambda: "No", "checks": lambda: field["options"][:2],
        "date": lambda: "2026-01-05", "datetime": lambda: "2026-01-05T14:30", "time": lambda: "14:30",
        "textarea": lambda: "typed <b & text " * 6, "text": lambda: "typed & text",
        "rows": lambda: [{c["key"]: "x" for c in field["columns"]}] * 12,
    }[field["type"]]()


def _data(key, values, **over):
    now = datetime(2026, 1, 5, 9, 30)
    return {
        "type": key, "number": "X-2026-0001", "date": now.date(), "date_time": now,
        "guardian_relation": "", "guardian_name": "", "values": values, "doctor": {},
        "patient": {"name": "Sunitha Reddy", "gender": "Female", "address": "Tosham, Bhiwani"}, **over,
    }


def _strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for v in node.values():
            yield from _strings(v)
    elif isinstance(node, (list, tuple)):
        for v in node:
            yield from _strings(v)


def test_catalog_covers_every_form_once():
    assert len(CERTIFICATES) == 19
    assert len({c["key"] for c in CERTIFICATES}) == len({c["prefix"] for c in CERTIFICATES}) == 19
    assert {c["group"] for c in CERTIFICATES} == {k for k, _ in GROUPS}


@pytest.mark.parametrize("cert", CERTIFICATES, ids=lambda c: c["key"])
def test_every_field_prints_and_every_token_exists(cert):
    keys = {f["key"] for f in cert["fields"]}
    assert len(keys) == len(cert["fields"])
    tokens = {m.group(1).lower() for s in _strings(cert["body"]) for m in _TOKEN.finditer(s)}
    assert tokens <= {k.lower() for k in keys} | BUILT_IN
    used = {s for s in _strings(cert["body"])} | tokens | {cert.get("title_field")}
    if used & {"declarant", "attendant_or_patient", "witness"}:
        used |= {"guardian_signatory", "attendant_name", "witness_name", "witness_mobile"}
    if any(b[0] == "sign" and "attendant_name" in _strings(b) for b in cert["body"]):
        used.add("attendant_relation")  # printed under the attendant's name
    assert keys <= used, f"typed but never printed: {keys - used}"


@pytest.mark.parametrize("header", [True, False], ids=["letterhead", "preprinted"])
@pytest.mark.parametrize("cert", CERTIFICATES, ids=lambda c: c["key"])
def test_prints_blank_and_filled(cert, header):
    svc = PDFService()
    pages = []
    for values in ({}, {f["key"]: _sample(f) for f in cert["fields"]}):
        pdf = svc.generate_certificate_pdf(_data(cert["key"], values), {"name": "Test"}, include_header=header)
        raw = pdf.getvalue()
        assert raw.startswith(b"%PDF")
        pages.append(len(re.findall(rb"/Type /Page\b", raw)))
    expected = {"consent_restraint": 3, "emergency_detailed": 2}.get(cert["key"], 1)
    assert pages[0] == expected


def _text(key, values, **over):
    return " ".join(
        getattr(f, "text", "") for f in _Body(PDFService(), _data(key, values, **over), 500).build()
    )


def test_wording_follows_the_patient_and_what_was_typed():
    text = _text("medical", {"diagnosis": "viral fever.", "rest_days": "5"},
                 guardian_relation="W/o", guardian_name="Ashok")
    assert "W/o <b>Ashok</b>" in text
    assert "she is suffering from <b>viral fever.</b>" in text and ".</b>." not in text
    assert "<b>5</b> days" in text and "her health" in text
    assert "he / she is suffering from ......" in _text("medical", {}, patient={"name": "A"})


def test_blank_choices_print_as_choices():
    assert "delivered a Male / Female baby" in _text("birth", {})
    assert "delivered a <b>Female</b> baby" in _text("birth", {"baby_sex": "Female"})


def test_cath_lab_statement_matches_the_hospital():
    assert "does not have a cardiac cath lab" in _text("consent_thrombolysis_mi", {})
    assert "does not have" not in _text("consent_thrombolysis_mi", {"cath_lab": "Available"})


def test_issue_reprint_and_cancel(client, reception, patient, seed_data, db_session):
    body = {
        "certificate_type": "medical", "patient_id": patient.patient_id, "doctor_id": seed_data["doctor_user_id"],
        "guardian_relation": "W/o", "guardian_name": " Ashok ", "values": {"rest_days": 5, "unknown": "x"},
    }
    first = client.post(URL, json=body, headers=reception)
    assert first.status_code == 201, first.text
    first = first.json()
    second = client.post(URL, json=body, headers=reception).json()
    numbers = [int(c["certificate_number"].rsplit("-", 1)[1]) for c in (first, second)]
    assert first["certificate_number"].startswith(f"MC-{date.today().year}-")
    assert numbers[1] == numbers[0] + 1

    detail = client.get(f"{URL}/{first['id']}", headers=reception).json()
    assert detail["values"] == {"rest_days": "5"} and detail["guardian_name"] == "Ashok"
    assert detail["patient"]["patient_id"] == patient.patient_id

    # A later change to the patient must not change what was issued.
    patient.first_name = "Renamed"
    db_session.commit()
    row = db_session.get(IssuedCertificate, first["id"])
    assert service.print_data_for(row)["patient"]["name"] == "Sunitha Reddy"
    assert row.snapshot["patient"]["address"] == "Tosham, Bhiwani"

    pdf = client.get(f"{URL}/{first['id']}/pdf", headers=reception)
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")

    assert client.post(f"{URL}/{first['id']}/cancel", json={"reason": "   "}, headers=reception).status_code == 400
    done = client.post(f"{URL}/{first['id']}/cancel", json={"reason": "Wrong patient"}, headers=reception).json()
    assert done["cancel_reason"] == "Wrong patient" and done["cancelled_by"] == "Rita Reception"
    assert client.post(f"{URL}/{first['id']}/cancel", json={"reason": "again"}, headers=reception).status_code == 409
    assert client.get(f"{URL}/{first['id']}/pdf", headers=reception).content != pdf.content
    # Its number is not given out again.
    third = client.post(URL, json=body, headers=reception).json()
    assert int(third["certificate_number"].rsplit("-", 1)[1]) == numbers[1] + 1


def test_number_taken_by_another_desk_is_skipped(db_session, patient, seed_data, monkeypatch):
    user = db_session.query(User).filter_by(username="testreceptionist").one()
    args = dict(user=user, certificate_type="general", patient=patient, doctor=None, certificate_date=date.today(),
                guardian_relation="", guardian_name="", values={})
    first = service.issue(db_session, **args)
    real, calls = db_session.query, []

    def stale_once(*entities, **kw):
        q = real(*entities, **kw)
        if not calls and "max" in str(entities[0]).lower():
            calls.append(1)
            return q.filter(IssuedCertificate.sequence < first.sequence)
        return q

    monkeypatch.setattr(db_session, "query", stale_once)
    second = service.issue(db_session, **args)
    assert calls and second.sequence == first.sequence + 1


def test_preview_saves_nothing(client, reception, patient, db_session):
    before = db_session.query(IssuedCertificate).count()
    res = client.post(f"{URL}/preview", json={"certificate_type": "birth", "patient_id": patient.patient_id},
                      headers=reception)
    assert res.status_code == 200 and res.content.startswith(b"%PDF")
    assert db_session.query(IssuedCertificate).count() == before


@pytest.mark.parametrize("change, status, message", [
    ({"certificate_type": "nope"}, 404, "Unknown"),
    ({"patient_id": "nope"}, 404, "Patient"),
    ({"doctor_id": 999999}, 404, "Doctor"),
    ({"guardian_relation": "Boss"}, 400, "relation"),
    ({"certificate_date": (date.today() + timedelta(days=1)).isoformat()}, 400, "future"),
    ({"values": {"baby_sex": "Other"}}, 400, "Baby"),
    ({"values": {"birth_date": "yesterday"}}, 400, "enter a date"),
    ({"values": {"birth_weight": "x" * 301}}, 400, "under 300"),
    ({"values": {"birth_weight": {"a": 1}}}, 400, "enter text"),
])
def test_bad_input_is_explained(client, reception, patient, change, status, message):
    body = {"certificate_type": "birth", "patient_id": patient.patient_id, **change}
    res = client.post(URL, json=body, headers=reception)
    assert res.status_code == status and message in res.json()["detail"]


def test_search_and_paging(client, reception, patient):
    for _ in range(3):
        client.post(URL, json={"certificate_type": "fitness", "patient_id": patient.patient_id}, headers=reception)

    def find(**params):
        return client.get(URL, params=params, headers=reception).json()

    page = find(search=patient.mrn, limit=2)
    assert page["total"] == 3 and len(page["items"]) == 2
    assert len(find(search=patient.mrn, limit=2, offset=2)["items"]) == 1
    assert find(search=f"reddy {patient.mrn}")["total"] == 3
    assert find(search="%")["total"] == 0
    assert find(search=patient.mrn, certificate_type="birth")["total"] == 0
    today = date.today()
    assert find(search=patient.mrn, date_from=today, date_to=today)["total"] == 3
    assert find(search=patient.mrn, date_to=today - timedelta(days=1))["total"] == 0


def test_only_the_front_desk_and_admins(client, reception, patient, db_session, seed_data):
    body = {"certificate_type": "birth", "patient_id": patient.patient_id}
    issued = client.post(URL, json=body, headers=reception).json()
    doctor = _headers("testdoctor")
    assert client.get(f"{URL}/options", headers=doctor).status_code == 403
    assert client.post(URL, json=body, headers=doctor).status_code == 403
    assert client.get(f"{URL}/{issued['id']}/pdf", headers=doctor).status_code == 403
    assert client.get(f"{URL}/options", headers=_headers("testadmin")).status_code == 200
    assert client.get(f"{URL}/options").status_code in (401, 403)


def test_other_hospital_cannot_see_it(client, reception, patient, db_session):
    from app.models.hospital import Hospital
    issued = client.post(URL, json={"certificate_type": "birth", "patient_id": patient.patient_id},
                         headers=reception).json()
    other = Hospital(hospital_id=str(uuid.uuid4()), name="Other")
    db_session.add(other)
    db_session.flush()
    name = f"desk{uuid.uuid4().hex[:6]}"
    role = db_session.query(UserRole).filter_by(name="receptionist").one()
    db_session.add(User(username=name, password_hash=get_password_hash("x"), email=f"{name}@t.com", first_name="O",
                        last_name="D", role_id=role.id, hospital_id=other.id, is_active=True))
    db_session.commit()
    headers = _headers(name)
    assert client.get(f"{URL}/{issued['id']}/pdf", headers=headers).status_code == 404
    assert client.get(URL, headers=headers).json()["total"] == 0


def test_options_lists_doctors_and_forms(client, reception, seed_data):
    data = client.get(f"{URL}/options", headers=reception).json()
    assert len(data["types"]) == 19
    assert seed_data["doctor_user_id"] in [d["id"] for d in data["doctors"]]
    assert all("body" not in t for t in data["types"])


def test_number_label():
    assert info_rows(_data("birth", {}))[0][1][0] == "Certificate No"
    assert info_rows(_data("consent_dnr", {}))[0][1][0] == "Form No"
    assert BY_KEY["consent_dnr"]["prefix"] == "DNR"
