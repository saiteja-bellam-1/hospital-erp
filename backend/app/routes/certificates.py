"""Front desk: issue, reprint and cancel certificates, consents and forms."""
import re
from datetime import date, datetime, time, timedelta
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.models.certificate import IssuedCertificate
from app.models.hospital import Hospital
from app.models.patient import Patient
from app.models.user import User
from app.services import certificates as service
from app.services.audit_service import log_action
from app.services.certificate_catalog import BY_KEY, GROUPS, RELATIONS, display_name, public_catalog
from app.utils.dependencies import get_current_user
from app.utils.pdf_service import PDFService
from app.utils.pdf_settings import pdf_gen_kwargs
from app.utils.time import system_now
from config.database import get_db

router = APIRouter()
pdf_service = PDFService()


class CertificateIn(BaseModel):
    certificate_type: str
    patient_id: str = Field(..., description="Patient.patient_id (UUID)")
    doctor_id: Optional[int] = None
    certificate_date: Optional[date] = None
    guardian_relation: str = ""
    guardian_name: str = Field("", max_length=150)
    values: dict[str, Any] = Field(default_factory=dict)


class CertificateCancel(BaseModel):
    reason: str = Field(..., min_length=3, max_length=300)


def certificate_user(current_user: User = Depends(get_current_user)) -> User:
    if not service.user_can_issue(current_user):
        raise HTTPException(status_code=403, detail="Certificates are issued by reception")
    if not current_user.hospital_id:
        raise HTTPException(status_code=400, detail="User not assigned to a hospital")
    return current_user


def _checked(payload: CertificateIn, db: Session, user: User) -> dict:
    """Everything needed to print or save, or a readable 4xx."""
    if payload.certificate_type not in BY_KEY:
        raise HTTPException(status_code=404, detail="Unknown certificate")
    patient = db.query(Patient).filter(
        Patient.patient_id == payload.patient_id, Patient.hospital_id == user.hospital_id,
    ).first()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    doctor = None
    if payload.doctor_id:
        doctor = next((d for d in service.list_doctors(db, user.hospital_id) if d.id == payload.doctor_id), None)
        if not doctor:
            raise HTTPException(status_code=404, detail="Doctor not found")
    if not service.valid_relation(payload.guardian_relation):
        raise HTTPException(status_code=400, detail="Choose the relation from the list")
    on = payload.certificate_date or system_now().date()
    if on > system_now().date():
        raise HTTPException(status_code=400, detail="The certificate date cannot be in the future")
    try:
        values = service.clean_values(payload.certificate_type, payload.values)
    except service.CertificateError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {
        "certificate_type": payload.certificate_type, "patient": patient, "doctor": doctor,
        "certificate_date": on, "guardian_relation": payload.guardian_relation,
        "guardian_name": payload.guardian_name.strip(), "values": values,
    }


def _own(db: Session, user: User, certificate_id: int) -> IssuedCertificate:
    row = db.query(IssuedCertificate).filter(
        IssuedCertificate.id == certificate_id, IssuedCertificate.hospital_id == user.hospital_id,
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Certificate not found")
    return row


def _pdf(db: Session, user: User, data: dict, filename: str, include_header: Optional[bool],
         watermark: Optional[str]) -> Response:
    hospital = db.query(Hospital).filter(Hospital.id == user.hospital_id).first()
    if not hospital:
        raise HTTPException(status_code=404, detail="Hospital not configured")
    info = {
        "name": hospital.name, "address": hospital.address or "", "phone": hospital.phone or "",
        "email": hospital.email or "", "logo_url": getattr(hospital, "logo_url", "") or "",
        "hospital_subname": getattr(hospital, "hospital_subname", "") or "",
    }
    buffer = pdf_service.generate_certificate_pdf(
        data, info, watermark=watermark,
        **pdf_gen_kwargs(db, user.hospital_id, "certificate", query_include_header=include_header),
    )
    return Response(
        content=buffer.getvalue(), media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


def _person(user: Optional[User]) -> str:
    return f"{user.first_name or ''} {user.last_name or ''}".strip() if user else ""


def _serialize(row: IssuedCertificate) -> dict:
    snapshot = row.snapshot or {}
    patient, doctor = snapshot.get("patient") or {}, snapshot.get("doctor") or {}
    cert = BY_KEY.get(row.certificate_type)
    return {
        "id": row.id,
        "certificate_number": row.certificate_number,
        "certificate_type": row.certificate_type,
        "name": display_name(cert) if cert else row.certificate_type,
        "certificate_date": row.certificate_date.isoformat(),
        "patient_name": patient.get("name", ""),
        "mrn": patient.get("mrn", ""),
        "phone": patient.get("phone", ""),
        "doctor_name": doctor.get("name", ""),
        "issued_by": _person(row.created_by),
        "issued_at": row.created_at.isoformat(),
        "cancelled_at": row.cancelled_at.isoformat() if row.cancelled_at else None,
        "cancelled_by": _person(row.cancelled_by),
        "cancel_reason": row.cancel_reason or "",
    }


@router.get("/options")
def certificate_options(user: User = Depends(certificate_user), db: Session = Depends(get_db)):
    """Forms, their fields, and doctors who can sign."""
    return {
        "groups": [{"key": k, "label": label} for k, label in GROUPS],
        "relations": list(RELATIONS),
        "types": public_catalog(),
        "doctors": [
            {"id": d.id, "name": service.doctor_display_name(d), "specialization": d.specialization or ""}
            for d in service.list_doctors(db, user.hospital_id)
        ],
    }


@router.post("/preview")
def preview_certificate(
    payload: CertificateIn,
    include_header: Optional[bool] = Query(None),
    user: User = Depends(certificate_user),
    db: Session = Depends(get_db),
):
    """The document as it would print, marked DRAFT. Nothing is saved."""
    checked = _checked(payload, db, user)
    patient, doctor = checked.pop("patient"), checked.pop("doctor")
    data = service.print_data(
        number="", issued_at=system_now(), snapshot=service.build_snapshot(patient, doctor), **checked)
    return _pdf(db, user, data, "certificate-draft.pdf", include_header, "DRAFT")


@router.post("", status_code=201)
def issue_certificate(
    payload: CertificateIn,
    user: User = Depends(certificate_user),
    db: Session = Depends(get_db),
):
    checked = _checked(payload, db, user)
    try:
        row = service.issue(db, user=user, **checked)
    except service.CertificateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    result = _serialize(row)
    log_action(
        db, user=user, action="issue", category="certificate", resource_type="certificate", resource_id=row.id,
        description=f"Issued {result['name']} {row.certificate_number} for {result['patient_name']}",
    )
    return result


@router.get("")
def list_certificates(
    search: str = "",
    certificate_type: str = "",
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    user: User = Depends(certificate_user),
    db: Session = Depends(get_db),
):
    """Issued certificates, newest first. Dates are the day of issue."""
    q = db.query(IssuedCertificate).filter(IssuedCertificate.hospital_id == user.hospital_id)
    if certificate_type:
        q = q.filter(IssuedCertificate.certificate_type == certificate_type)
    if date_from:
        q = q.filter(IssuedCertificate.created_at >= datetime.combine(date_from, time.min))
    if date_to:
        q = q.filter(IssuedCertificate.created_at < datetime.combine(date_to + timedelta(days=1), time.min))
    if search.strip():
        q = q.join(Patient, Patient.id == IssuedCertificate.patient_id)
        for word in search.split():
            like = "%" + re.sub(r"([\\%_])", r"\\\1", word) + "%"
            q = q.filter(or_(*(
                col.ilike(like, escape="\\")
                for col in (IssuedCertificate.certificate_number, Patient.first_name, Patient.last_name,
                            Patient.mrn, Patient.primary_phone)
            )))
    total = q.count()
    rows = (
        q.options(joinedload(IssuedCertificate.created_by), joinedload(IssuedCertificate.cancelled_by))
        .order_by(IssuedCertificate.created_at.desc(), IssuedCertificate.id.desc())
        .offset(offset).limit(limit).all()
    )
    return {"total": total, "items": [_serialize(r) for r in rows]}


@router.get("/{certificate_id}")
def get_certificate(certificate_id: int, user: User = Depends(certificate_user), db: Session = Depends(get_db)):
    """One certificate with what was typed, to start a corrected copy from."""
    row = _own(db, user, certificate_id)
    patient = row.patient
    return {
        **_serialize(row),
        "doctor_id": row.doctor_id,
        "guardian_relation": row.guardian_relation or "",
        "guardian_name": row.guardian_name or "",
        "values": row.field_values or {},
        "patient": {
            "id": patient.id, "patient_id": patient.patient_id, "first_name": patient.first_name,
            "last_name": patient.last_name, "mrn": patient.mrn, "primary_phone": patient.primary_phone,
            "gender": patient.gender,
        },
    }


@router.get("/{certificate_id}/pdf")
def certificate_pdf(
    certificate_id: int,
    include_header: Optional[bool] = Query(None),
    user: User = Depends(certificate_user),
    db: Session = Depends(get_db),
):
    row = _own(db, user, certificate_id)
    if row.certificate_type not in BY_KEY:
        raise HTTPException(status_code=404, detail="This form is no longer available")
    return _pdf(db, user, service.print_data_for(row), f"{row.certificate_number}.pdf", include_header,
                "CANCELLED" if row.cancelled_at else None)


@router.post("/{certificate_id}/cancel")
def cancel_certificate(
    certificate_id: int,
    payload: CertificateCancel,
    user: User = Depends(certificate_user),
    db: Session = Depends(get_db),
):
    row = _own(db, user, certificate_id)
    if row.cancelled_at:
        raise HTTPException(status_code=409, detail="This certificate is already cancelled")
    reason = payload.reason.strip()
    if len(reason) < 3:
        raise HTTPException(status_code=400, detail="Enter the reason for cancelling")
    row.cancelled_at, row.cancelled_by_id, row.cancel_reason = system_now(), user.id, reason
    db.commit()
    db.refresh(row)
    log_action(
        db, user=user, action="cancel", category="certificate", resource_type="certificate", resource_id=row.id,
        description=f"Cancelled {row.certificate_number}: {reason}",
    )
    return _serialize(row)
