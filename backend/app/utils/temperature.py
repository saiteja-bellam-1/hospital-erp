"""Body temperature: staff read and type °F everywhere; inpatient vitals are stored in °C."""
from __future__ import annotations

from typing import Optional

# Outside these no living patient's reading is possible, so the unit is wrong or it's a typo.
MIN_BODY_C, MAX_BODY_C = 25.0, 45.0
MIN_BODY_F, MAX_BODY_F = 77.0, 113.0


def stored_c_to_f(value: Optional[float]) -> Optional[float]:
    """Stored inpatient temperature as °F.

    The °C box used to accept anything, so older rows can hold a °F number
    (98.6). Nothing above 45 can be °C: show those as they were typed.
    """
    if value is None:
        return None
    return round(value if value > MAX_BODY_C else value * 9 / 5 + 32, 1)


def body_temperature_f_error(value) -> Optional[str]:
    """Why an outpatient °F reading can't be saved, or None when it is fine or blank."""
    if value is None or str(value).strip() == "":
        return None
    try:
        reading = float(value)
    except (TypeError, ValueError):
        return "Temperature must be a number in °F"
    if MIN_BODY_F <= reading <= MAX_BODY_F:
        return None
    if MIN_BODY_C <= reading <= MAX_BODY_C:
        return f"Temperature {value} looks like °C. Enter it in °F ({reading * 9 / 5 + 32:.1f})"
    return f"Temperature must be between {MIN_BODY_F:.0f} and {MAX_BODY_F:.0f} °F"
