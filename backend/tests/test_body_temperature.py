"""°F at every input and print-out, °C in the inpatient table, wrong units refused."""
import json
from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.audit import AuditLog
from app.models.inpatient import VitalSigns
from app.routes.inpatient import VitalSignsCreate, _format_vitals_block
from app.services.early_warning import compute_news2
from app.services.vitals_repair import repair_fahrenheit_temperatures
from app.utils.temperature import body_temperature_f_error, stored_c_to_f
from app.utils.vital_limits import DIASTOLIC, OUTPATIENT_LIMITS, SYSTOLIC, outpatient_vitals_error
from config.database import Base


@pytest.mark.parametrize("stored, shown", [(37.0, 98.6), (38.06, 100.5), (36.11, 97.0), (98.6, 98.6), (None, None)])
def test_stored_celsius_reads_as_fahrenheit(stored, shown):
    assert stored_c_to_f(stored) == shown


def test_every_fahrenheit_reading_survives_the_round_trip():
    for tenths in range(770, 1131):
        f = tenths / 10
        assert stored_c_to_f(round((f - 32) * 5 / 9, 2)) == f


def test_discharge_text_never_converts_a_fahrenheit_number_again():
    assert "98.6°F" in _format_vitals_block(VitalSigns(temperature_c=98.6))
    assert "100.4°F" in _format_vitals_block(VitalSigns(temperature_c=38.0))


@pytest.mark.parametrize("celsius, points", [(38.0, 0), (38.06, 1), (39.06, 2), (36.04, 1), (35.04, 3), (37.0, 0)])
def test_news2_has_no_gap_between_temperature_bands(celsius, points):
    assert compute_news2({"temperature_c": celsius})["components"]["temperature_c"] == points


def test_inpatient_refuses_fahrenheit_in_the_celsius_field():
    VitalSignsCreate(temperature_c=37.0)
    with pytest.raises(ValueError):
        VitalSignsCreate(temperature_c=98.6)


@pytest.mark.parametrize("value, ok", [("98.6", True), (104, True), ("", True), (None, True), ("37", False), ("986", False), ("abc", False)])
def test_outpatient_fahrenheit_check(value, ok):
    assert (body_temperature_f_error(value) is None) is ok


def test_outpatient_vitals_endpoint_refuses_celsius(client, auth_headers, seed_data, db_session):
    from app.models.patient import Patient
    patient_uuid = db_session.query(Patient).filter(Patient.id == seed_data["patient_id"]).first().patient_id

    def save(temp):
        return client.post("/api/patients/vitals", headers=auth_headers, json={
            "patient_id": patient_uuid, "vital_signs": json.dumps({"temperature": temp}),
        })
    refused = save("37")
    assert refused.status_code == 400 and "98.6" in refused.json()["detail"]
    assert save("98.6").status_code == 200


@pytest.mark.parametrize("vitals, problem", [
    ({"heart_rate": "72", "blood_pressure": "120/80", "oxygen_saturation": "98", "weight": "3.25"}, None),
    ({"blood_pressure": "120/", "heart_rate": ""}, None),
    ({"heart_rate": "725"}, "Heart rate"),
    ({"blood_pressure": "1200/80"}, "BP systolic"),
    ({"blood_pressure": "120/8"}, "BP diastolic"),
    ({"oxygen_saturation": "988"}, "SpO2"),
    ({"pain_scale": "11"}, "Pain"),
    ({"weight": "abc"}, "Weight"),
])
def test_outpatient_limits(vitals, problem):
    error = outpatient_vitals_error(vitals)
    assert error is None if problem is None else error.startswith(problem)


def test_outpatient_limits_match_inpatient():
    names = {"heart_rate": "heart_rate", "respiratory_rate": "respiratory_rate", "oxygen_saturation": "spo2",
             "pain_scale": "pain_score", "weight": "weight_kg", "height": "height_cm"}
    pairs = [(limit, names[key]) for key, limit in OUTPATIENT_LIMITS.items()]
    for (_, low, high, _), field in pairs + [(SYSTOLIC, "bp_systolic"), (DIASTOLIC, "bp_diastolic")]:
        rules = VitalSignsCreate.model_fields[field].metadata
        assert (low, high) == (next(r.ge for r in rules if hasattr(r, "ge")), next(r.le for r in rules if hasattr(r, "le")))


def test_old_fahrenheit_rows_are_corrected_once_and_audited():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    common = dict(admission_id=1, patient_id=1, recorded_by_id=1, hospital_id=1, recorded_at=datetime(2026, 12, 1))
    wrong_flag = dict(is_abnormal=True, abnormal_flags=["temperature_c"], news2_score=2, news2_risk="low")
    with Session(engine) as db:
        db.add_all([
            VitalSigns(id=1, temperature_c=98.6, heart_rate=72, **wrong_flag, **common),
            VitalSigns(id=2, temperature_c=103.0, **wrong_flag, **common),
            VitalSigns(id=3, temperature_c=38.5, **{**wrong_flag, "news2_score": 1}, **common),
            VitalSigns(id=4, temperature_c=986.0, **wrong_flag, **common),
            VitalSigns(id=5, temperature_c=98.6, is_abnormal=True, **common),
        ])
        db.commit()
        assert repair_fahrenheit_temperatures(db) == 3
        rows = {v.id: v for v in db.query(VitalSigns)}
        assert (rows[1].temperature_c, rows[1].is_abnormal, rows[1].abnormal_flags, rows[1].news2_score) == (37.0, False, None, 0)
        assert (rows[2].temperature_c, rows[2].is_abnormal, rows[2].news2_score) == (39.44, True, 2)
        assert (rows[3].temperature_c, rows[4].temperature_c) == (38.5, 986.0)
        assert (rows[5].is_abnormal, rows[5].news2_score) == (False, None)
        entries = db.query(AuditLog).filter(AuditLog.action == "correct_temperature_unit").all()
        assert len(entries) == 3 and json.loads(entries[0].details)["before"]["temperature_c"] == 98.6
        assert repair_fahrenheit_temperatures(db) == 0


def test_startup_migration_runs_the_correction(tmp_path, monkeypatch):
    """Through the lazy engine proxy and a real file, as at startup."""
    import migrate_patient_fields
    from config import database
    real = create_engine(f"sqlite:///{tmp_path}/t.db", connect_args={"timeout": 1})
    Base.metadata.create_all(real)
    monkeypatch.setattr(database, "_engine", real)
    assert migrate_patient_fields.engine is database.engine
    with Session(real) as db:
        db.add(VitalSigns(id=1, temperature_c=98.6, admission_id=1, patient_id=1, recorded_by_id=1, hospital_id=1,
                          recorded_at=datetime(2026, 12, 1), is_abnormal=True, news2_score=2, news2_risk="low"))
        db.commit()
    migrate_patient_fields.migrate()
    with Session(real) as db:
        assert db.get(VitalSigns, 1).temperature_c == 37.0
        assert db.query(AuditLog).filter(AuditLog.action == "correct_temperature_unit").count() == 1
