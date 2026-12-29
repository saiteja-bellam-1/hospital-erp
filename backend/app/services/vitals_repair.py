"""Correct inpatient temperatures that were typed in °F into the old °C box."""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy.orm import Session

from app.models.audit import AuditLog
from app.models.inpatient import VitalSigns
from app.services.early_warning import compute_news2, evaluate_vitals
from app.utils.temperature import MAX_BODY_F, MIN_BODY_F


def _snapshot(v: VitalSigns) -> dict:
    return {"temperature_c": v.temperature_c, "is_abnormal": v.is_abnormal, "abnormal_flags": v.abnormal_flags,
            "news2_score": v.news2_score, "news2_risk": v.news2_risk}


def repair_fahrenheit_temperatures(db: Session) -> int:
    """Convert readings that can only be °F, then redo the abnormal flags and NEWS2.

    77-113 is impossible as °C and is the whole range accepted as °F, so a
    second run finds nothing. Other impossible values are left for a person.
    Each change is audited with the old values, in the same transaction.
    """
    rows = db.query(VitalSigns).filter(VitalSigns.temperature_c.between(MIN_BODY_F, MAX_BODY_F)).all()
    for v in rows:
        before = _snapshot(v)
        v.temperature_c = round((v.temperature_c - 32) * 5 / 9, 2)
        readings = {c.name: getattr(v, c.name) for c in v.__table__.columns}
        v.is_abnormal, flags = evaluate_vitals(readings)
        v.abnormal_flags = flags or None
        if v.news2_score is not None:  # rows older than NEWS2 stay unscored
            news = compute_news2(readings)
            v.news2_score, v.news2_risk = news["score"], news["risk"]
        db.add(AuditLog(
            timestamp=datetime.now(), user_name="System", user_role="",
            action="correct_temperature_unit", category="inpatient",
            resource_type="VitalSigns", resource_id=str(v.id),
            description=f"Corrected vitals #{v.id} (admission #{v.admission_id}): "
                        f"{before['temperature_c']} was entered in °F but stored as °C",
            details=json.dumps({"before": before, "after": _snapshot(v)}),
        ))
    db.commit()
    return len(rows)
