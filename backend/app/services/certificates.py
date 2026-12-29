"""Issuing certificates: who may, checking what was typed, numbering, and print data."""
from __future__ import annotations

from datetime import date, datetime, time
from typing import Any, Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.certificate import IssuedCertificate
from app.models.patient import Patient
from app.models.user import User, UserRole
from app.services.certificate_catalog import BY_KEY, MAX_LENGTH, MAX_ROWS, RELATIONS
from app.utils.patient_age import format_patient_age
from app.utils.time import system_now

CERTIFICATE_ROLES = ("receptionist", "frontdesk", "hospital_admin", "super_admin")


class CertificateError(ValueError):
    """Message is safe to show to the user."""


def user_can_issue(user) -> bool:
    names = getattr(user, "role_names", None) or []
    return any(role in names for role in CERTIFICATE_ROLES)


def _clean_text(value: Any, limit: int, label: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise CertificateError(f"{label}: enter text")
    text = str(value).replace("\r\n", "\n").strip()
    if len(text) > limit:
        raise CertificateError(f"{label}: keep it under {limit} characters")
    return text


_PARSERS = {
    "date": (date.fromisoformat, "a date"),
    "datetime": (datetime.fromisoformat, "a date and time"),
    "time": (time.fromisoformat, "a time"),
}


def _clean_field(field: dict, value: Any) -> Any:
    kind, label = field["type"], field["label"]
    options = field.get("options") or []
    if kind == "checks":
        if value in (None, ""):
            return []
        if not isinstance(value, list) or any(v not in options for v in value):
            raise CertificateError(f"{label}: choose from the list")
        return [o for o in options if o in value]
    if kind == "rows":
        if value in (None, ""):
            return []
        if not isinstance(value, list) or any(not isinstance(r, dict) for r in value):
            raise CertificateError(f"{label}: could not read the rows")
        if len(value) > MAX_ROWS:
            raise CertificateError(f"{label}: up to {MAX_ROWS} rows")
        rows = [
            {c["key"]: _clean_text(r.get(c["key"]), MAX_LENGTH["text"], c["label"]) for c in field["columns"]}
            for r in value
        ]
        return [r for r in rows if any(r.values())]
    text = _clean_text(value, MAX_LENGTH.get(kind, MAX_LENGTH["text"]), label)
    if not text:
        return ""
    if kind in ("select", "yesno") and text not in options:
        raise CertificateError(f"{label}: choose from the list")
    if kind in _PARSERS:
        parse, what = _PARSERS[kind]
        try:
            parse(text)
        except ValueError:
            raise CertificateError(f"{label}: enter {what}") from None
    return text


def clean_values(certificate_type: str, values: Optional[dict]) -> dict:
    """Known fields only, checked by type. Empty ones are left out."""
    values = values or {}
    cleaned = {}
    for field in BY_KEY[certificate_type]["fields"]:
        value = _clean_field(field, values.get(field["key"]))
        if value not in ("", []):
            cleaned[field["key"]] = value
    return cleaned


def list_doctors(db: Session, hospital_id: int) -> list[User]:
    return (
        db.query(User)
        .filter(User.hospital_id == hospital_id, User.is_active.is_(True))
        .filter(User.role.has(UserRole.name == "doctor") | User.roles.any(UserRole.name == "doctor"))
        .order_by(User.first_name, User.last_name)
        .all()
    )


def doctor_display_name(user: User) -> str:
    name = f"{user.first_name or ''} {user.last_name or ''}".strip()
    return name if name.lower().startswith(("dr.", "dr ")) else f"Dr. {name}"


def patient_name(patient: Patient) -> str:
    return " ".join(p for p in ((patient.first_name or "").strip(), (patient.last_name or "").strip()) if p)


def _address(patient: Patient) -> str:
    parts = [patient.address_line1, patient.address_line2, patient.village, patient.mandal, patient.district]
    parts = [p.strip() for p in parts if p and p.strip()]
    if not parts:
        return (patient.address or "").strip()
    # Village and mandal are often typed the same
    return ", ".join(dict.fromkeys(parts))


def build_snapshot(patient: Patient, doctor: Optional[User]) -> dict:
    return {
        "patient": {
            "name": patient_name(patient),
            "mrn": patient.mrn or "",
            "age": format_patient_age(patient) or "",
            "gender": (patient.gender or "").strip().title(),
            "date_of_birth": patient.date_of_birth.isoformat() if patient.date_of_birth else "",
            "marital_status": (patient.marital_status or "").strip().title(),
            "phone": patient.primary_phone or "",
            "address": _address(patient),
        },
        "doctor": {
            "name": doctor_display_name(doctor),
            "qualification": (doctor.qualification or "").strip(),
            "registration": (doctor.license_number or "").strip(),
        } if doctor else {},
    }


def issue(db: Session, *, user: User, certificate_type: str, patient: Patient, doctor: Optional[User],
          certificate_date: date, guardian_relation: str, guardian_name: str, values: dict) -> IssuedCertificate:
    """Save with the next number for this form and year. Numbers are never reused."""
    prefix = BY_KEY[certificate_type]["prefix"]
    snapshot = build_snapshot(patient, doctor)
    hospital_id, user_id, patient_id = user.hospital_id, user.id, patient.id
    doctor_id = doctor.id if doctor else None
    for _ in range(5):  # another desk may take the same number first
        now = system_now()
        last = db.query(func.max(IssuedCertificate.sequence)).filter(
            IssuedCertificate.hospital_id == hospital_id,
            IssuedCertificate.certificate_type == certificate_type,
            IssuedCertificate.year == now.year,
        ).scalar() or 0
        row = IssuedCertificate(
            hospital_id=hospital_id, certificate_type=certificate_type,
            certificate_number=f"{prefix}-{now.year}-{last + 1:04d}", year=now.year, sequence=last + 1,
            certificate_date=certificate_date, patient_id=patient_id, doctor_id=doctor_id,
            guardian_relation=guardian_relation or None, guardian_name=guardian_name or None,
            field_values=values, snapshot=snapshot, created_by_id=user_id, created_at=now,
        )
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            continue
        db.refresh(row)
        return row
    raise CertificateError("Another desk is issuing at the same moment. Try again.")


def print_data(*, certificate_type: str, number: str, certificate_date: date, issued_at: datetime,
               guardian_relation: str, guardian_name: str, values: dict, snapshot: dict) -> dict:
    """Payload for PDFService.generate_certificate_pdf."""
    # The signing time is only known when the form is dated the day it is issued.
    same_day = issued_at.date() == certificate_date
    return {
        "type": certificate_type,
        "number": number,
        "date": certificate_date,
        "date_time": issued_at if same_day else certificate_date,
        "guardian_relation": guardian_relation or "",
        "guardian_name": guardian_name or "",
        "patient": snapshot.get("patient") or {},
        "doctor": snapshot.get("doctor") or {},
        "values": values or {},
    }


def print_data_for(row: IssuedCertificate) -> dict:
    return print_data(
        certificate_type=row.certificate_type, number=row.certificate_number,
        certificate_date=row.certificate_date, issued_at=row.created_at,
        guardian_relation=row.guardian_relation, guardian_name=row.guardian_name,
        values=row.field_values, snapshot=row.snapshot or {},
    )


def valid_relation(value: str) -> bool:
    return not value or value in RELATIONS
