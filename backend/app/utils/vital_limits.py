"""Readings outside these limits are typing mistakes. Same limits as VitalSignsCreate (inpatient)
and frontend/src/utils/vitalLimits.js."""
from __future__ import annotations

from typing import Optional

from app.utils.temperature import body_temperature_f_error

# outpatient vital_signs key -> (label, min, max, unit)
OUTPATIENT_LIMITS = {
    "heart_rate": ("Heart rate", 20, 300, "bpm"),
    "respiratory_rate": ("Respiratory rate", 4, 80, "/min"),
    "oxygen_saturation": ("SpO2", 40, 100, "%"),
    "pain_scale": ("Pain scale", 0, 10, ""),
    "weight": ("Weight", 0.5, 500, "kg"),
    "height": ("Height", 20, 250, "cm"),
}
SYSTOLIC = ("BP systolic", 40, 300, "mmHg")
DIASTOLIC = ("BP diastolic", 20, 200, "mmHg")


def _limit_error(value, label: str, low: float, high: float, unit: str) -> Optional[str]:
    if value is None or str(value).strip() == "":
        return None
    try:
        ok = low <= float(value) <= high
    except (TypeError, ValueError):
        return f"{label} must be a number"
    return None if ok else f"{label} must be between {low} and {high} {unit}".strip()


def outpatient_vitals_error(vitals: dict) -> Optional[str]:
    """Why these outpatient vitals can't be saved, or None. Blank readings are fine."""
    systolic, _, diastolic = str(vitals.get("blood_pressure") or "").partition("/")
    checks = [_limit_error(systolic, *SYSTOLIC), _limit_error(diastolic, *DIASTOLIC)]
    checks += [_limit_error(vitals.get(key), *limit) for key, limit in OUTPATIENT_LIMITS.items()]
    checks.append(body_temperature_f_error(vitals.get("temperature")))
    return next((error for error in checks if error), None)
