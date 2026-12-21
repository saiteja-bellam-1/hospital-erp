from fastapi import APIRouter, Depends, HTTPException, status, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, selectinload
from sqlalchemy import func
from pydantic import BaseModel, Field
from typing import List, Optional
from datetime import datetime, date, time, timedelta
import io

from config.database import get_db
from app.utils.pdf_settings import bill_pdf_gen_kwargs, pdf_gen_kwargs
from app.models.user import User
from app.models.patient import Patient
from app.models.outpatient import Appointment
from app.models.hospital import Hospital
from app.models.permissions import HospitalSettings
from app.utils.dependencies import get_current_user, require_permission
from app.utils.auth import Modules
from app.utils.pdf_service import pdf_service
from app.utils.patient_age import format_patient_age, patient_age_years_int
from app.services.availability_service import AvailabilityService
from app.services.service_payments import ServicePaymentIn
from app.services import service_payments as _sp

router = APIRouter()

class DoctorForAppointment(BaseModel):
    id: int
    first_name: str
    last_name: str
    specialization: Optional[str] = None
    consultation_fee_inr: Optional[str] = None
    emergency_fee_inr: Optional[str] = None

    class Config:
        from_attributes = True

class AppointmentCreate(BaseModel):
    patient_id: str
    doctor_id: int
    appointment_date: date
    appointment_time: Optional[time] = None
    duration_minutes: int = Field(default=10, ge=2, le=180)
    appointment_type: str = Field(default="consultation", pattern="^(consultation|followup|checkup)$")
    reason: Optional[str] = None
    priority: str = Field(default="normal", pattern="^(normal|urgent|emergency)$")
    notes: Optional[str] = None
    
    # Payment fields
    payment_status: str = Field(default="pending")
    payment_method: Optional[str] = Field(None, pattern="^(cash|card|upi|cheque|online|insurance)$")
    # Amount received at booking. Omitted -> derived from payment_status
    # (paid = full fee, pending = nothing). Less than the fee -> "partial".
    amount_paid: Optional[float] = Field(None, ge=0)
    payment_reference: Optional[str] = Field(None, max_length=100)
    discount_amount: float = Field(default=0.0, ge=0)
    payment_notes: Optional[str] = None
    referred_by: Optional[str] = Field(None, max_length=100)

    # Availability override — receptionist / hospital_admin / super_admin only.
    # Bypasses doctor schedule constraints (off-days, leave, holiday, outside hours,
    # breaks, doctor status). Does NOT bypass existing-appointment conflicts.
    override_availability: bool = False
    override_reason: Optional[str] = Field(None, max_length=500)

class AppointmentResponse(BaseModel):
    id: int
    appointment_number: str
    patient_id: int
    doctor_id: int
    appointment_date: date
    appointment_time: Optional[time] = None
    duration_minutes: int
    appointment_type: str
    reason: Optional[str]
    status: str
    priority: str
    notes: Optional[str]
    patient_name: Optional[str] = None
    patient_uuid: Optional[str] = None
    patient_mrn: Optional[str] = None
    doctor_name: Optional[str] = None

    # Queue / check-in fields
    token_number: Optional[int] = None
    queue_position: Optional[int] = None
    checked_in_at: Optional[datetime] = None
    checked_out_at: Optional[datetime] = None
    cancellation_reason: Optional[str] = None

    # Payment fields
    consultation_fee: float = 0.0
    registration_fee: float = 0.0
    payment_status: str = "pending"
    payment_method: Optional[str] = None
    payment_date: Optional[datetime] = None
    payment_notes: Optional[str] = None
    discount_amount: float = 0.0
    final_amount: float = 0.0
    amount_paid: Optional[float] = None
    balance_due: Optional[float] = None
    referred_by: Optional[str] = None
    override_availability: bool = False
    override_reason: Optional[str] = None

    created_at: datetime

    class Config:
        from_attributes = True

class AppointmentUpdate(BaseModel):
    appointment_date: Optional[date] = None
    appointment_time: Optional[time] = None
    duration_minutes: Optional[int] = Field(None, ge=10, le=180)
    appointment_type: Optional[str] = Field(None, pattern="^(consultation|followup|checkup)$")
    reason: Optional[str] = None
    priority: Optional[str] = Field(None, pattern="^(normal|urgent|emergency)$")
    notes: Optional[str] = None
    status: Optional[str] = Field(None, pattern="^(scheduled|confirmed|in_progress|completed|cancelled|no_show)$")

    # Payment update fields
    payment_status: Optional[str] = None
    payment_method: Optional[str] = Field(None, pattern="^(cash|card|upi|cheque|online|insurance)$")
    discount_amount: Optional[float] = Field(None, ge=0)
    payment_notes: Optional[str] = None

class CancelAppointment(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)

class RescheduleAppointment(BaseModel):
    new_date: date
    new_time: time

def _parse_fee_inr(fee_value: Optional[str]) -> float:
    """Parse a doctor fee string like '₹1,500' into a float (0.0 when unset/invalid)."""
    if not fee_value:
        return 0.0
    fee_str = str(fee_value).replace('₹', '').replace(',', '').strip()
    try:
        return float(fee_str)
    except ValueError:
        return 0.0

@router.get("/doctors", response_model=List[DoctorForAppointment])
async def get_available_doctors(
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "read")),
    db: Session = Depends(get_db)
):
    """Get available doctors for appointment booking"""
    doctors = db.query(User).join(User.role).filter(
        User.role.has(name='doctor'),
        User.hospital_id == current_user.hospital_id,
        User.is_active == True
    ).all()
    
    return [
        DoctorForAppointment(
            id=doctor.id,
            first_name=doctor.first_name,
            last_name=doctor.last_name,
            specialization=doctor.specialization,
            consultation_fee_inr=doctor.consultation_fee_inr,
            emergency_fee_inr=doctor.emergency_fee_inr
        )
        for doctor in doctors
    ]

@router.get("/patient-fee-info/{patient_uuid}")
async def get_patient_fee_info(
    patient_uuid: str,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "read")),
    db: Session = Depends(get_db)
):
    """Check if patient is new and return applicable registration fee"""
    patient = db.query(Patient).filter(Patient.patient_id == patient_uuid).first()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")

    existing_appointments = db.query(Appointment).filter(
        Appointment.patient_id == patient.id
    ).count()

    is_new_patient = existing_appointments == 0
    registration_fee = 0.0

    if is_new_patient:
        fee_setting = db.query(HospitalSettings).filter(
            HospitalSettings.setting_category == "billing",
            HospitalSettings.setting_key == "registration_fee"
        ).first()
        if fee_setting:
            try:
                registration_fee = float(fee_setting.setting_value)
            except (ValueError, TypeError):
                registration_fee = 0.0

    return {
        "is_new_patient": is_new_patient,
        "registration_fee": registration_fee
    }

@router.get("/doctors/{doctor_id}/availability")
async def check_doctor_availability(
    doctor_id: int,
    appointment_date: date,
    appointment_time: time,
    duration_minutes: int = 10,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "read")),
    db: Session = Depends(get_db)
):
    """Check if doctor is available for specific date and time"""
    # Verify doctor exists and belongs to same hospital
    doctor = db.query(User).filter(User.id == doctor_id).first()
    if not doctor or doctor.role.name != 'doctor':
        raise HTTPException(status_code=404, detail="Doctor not found")
    
    if doctor.hospital_id != current_user.hospital_id:
        raise HTTPException(status_code=403, detail="Access denied")
    
    availability_service = AvailabilityService(db)
    is_available, reason = availability_service.is_doctor_available(
        doctor_id, appointment_date, appointment_time, duration_minutes
    )
    
    return {
        "doctor_id": doctor_id,
        "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}",
        "appointment_date": appointment_date,
        "appointment_time": appointment_time,
        "duration_minutes": duration_minutes,
        "is_available": is_available,
        "reason": reason
    }

@router.get("/doctors/{doctor_id}/available-slots")
async def get_doctor_available_slots(
    doctor_id: int,
    appointment_date: date,
    duration_minutes: int = 10,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "read")),
    db: Session = Depends(get_db)
):
    """Get all available time slots for a doctor on specific date"""
    # Verify doctor exists and belongs to same hospital
    doctor = db.query(User).filter(User.id == doctor_id).first()
    if not doctor or doctor.role.name != 'doctor':
        raise HTTPException(status_code=404, detail="Doctor not found")
    
    if doctor.hospital_id != current_user.hospital_id:
        raise HTTPException(status_code=403, detail="Access denied")
    
    availability_service = AvailabilityService(db)
    available_slots = availability_service.get_available_slots(doctor_id, appointment_date, duration_minutes)
    schedule_info = availability_service.get_doctor_schedule_for_date(doctor_id, appointment_date)

    # Include doctor's configured consultation duration
    from app.models.doctor_availability import DoctorAvailability
    avail = db.query(DoctorAvailability).filter(DoctorAvailability.doctor_id == doctor_id).first()
    configured_duration = avail.default_consultation_duration if avail and avail.default_consultation_duration else 10

    return {
        "doctor_id": doctor_id,
        "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}",
        "appointment_date": appointment_date,
        "available_slots": available_slots,
        "schedule_info": schedule_info,
        "default_consultation_duration": configured_duration,
    }


@router.get("/doctors/{doctor_id}/appointments/pdf")
async def download_doctor_appointments_pdf(
    doctor_id: int,
    appointment_date: Optional[date] = Query(None),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    include_header: Optional[bool] = Query(None),
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "read")),
    db: Session = Depends(get_db),
):
    """Printable PDF of active appointments for a doctor (single day or date range).

    Active = scheduled, confirmed, or in_progress (excludes completed/cancelled/no_show).
    """
    doctor = db.query(User).filter(User.id == doctor_id).first()
    if not doctor or not doctor.role or doctor.role.name != "doctor":
        raise HTTPException(status_code=404, detail="Doctor not found")
    if doctor.hospital_id != current_user.hospital_id:
        raise HTTPException(status_code=403, detail="Access denied")

    if appointment_date is not None:
        start = end = appointment_date
    elif date_from is not None and date_to is not None:
        start, end = date_from, date_to
    elif date_from is not None:
        start = end = date_from
    elif date_to is not None:
        start = end = date_to
    else:
        raise HTTPException(
            status_code=400,
            detail="Provide appointment_date or date_from/date_to",
        )

    if end < start:
        raise HTTPException(status_code=400, detail="date_to must be on or after date_from")
    if (end - start).days > 61:
        raise HTTPException(status_code=400, detail="Date range cannot exceed 62 days")

    active_statuses = ("scheduled", "confirmed", "in_progress")
    appointments = (
        db.query(Appointment)
        .join(Patient)
        .filter(
            Appointment.doctor_id == doctor_id,
            Patient.hospital_id == current_user.hospital_id,
            func.date(Appointment.appointment_date) >= start,
            func.date(Appointment.appointment_date) <= end,
            Appointment.status.in_(active_statuses),
        )
        .options(selectinload(Appointment.patient))
        .order_by(
            Appointment.appointment_date,
            Appointment.appointment_time,
            Appointment.token_number,
        )
        .all()
    )

    rows = []
    for apt in appointments:
        patient = apt.patient
        apt_time = apt.appointment_time
        if apt_time is None:
            time_str = ""
        elif hasattr(apt_time, "strftime"):
            time_str = apt_time.strftime("%H:%M")
        else:
            time_str = str(apt_time)[:5]

        apt_date = apt.appointment_date
        if isinstance(apt_date, datetime):
            apt_date_value = apt_date.date().isoformat()
        elif hasattr(apt_date, "isoformat"):
            apt_date_value = apt_date.isoformat()
        else:
            apt_date_value = str(apt_date)[:10]

        rows.append({
            "date": apt_date_value,
            "token_number": apt.token_number,
            "appointment_number": apt.appointment_number,
            "time": time_str,
            "patient_name": (
                f"{patient.first_name} {patient.last_name}" if patient else "—"
            ),
            "patient_phone": (patient.primary_phone if patient else None) or "",
            "appointment_type": apt.appointment_type or "",
            "status": apt.status or "",
            "priority": apt.priority or "normal",
            "reason": apt.reason or "",
        })

    payload = {
        "doctor_id": doctor_id,
        "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}",
        "specialization": doctor.specialization or "",
        "date_from": start.isoformat(),
        "date_to": end.isoformat(),
        # Keep legacy key for single-day callers / PDF header fallback
        "appointment_date": start.isoformat() if start == end else None,
        "appointments": rows,
        "total": len(rows),
    }

    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    hospital_info = {
        "name": hospital.name if hospital else "Hospital",
        "address": hospital.address if hospital else "",
        "phone": hospital.phone if hospital else "",
        "email": hospital.email if hospital else "",
        "website": getattr(hospital, "website", "") or "",
        "logo_url": getattr(hospital, "logo_url", "") or "",
        "hospital_subname": getattr(hospital, "hospital_subname", "") or "",
    }

    pdf_buffer = pdf_service.generate_doctor_appointments_pdf(
        payload,
        hospital_info,
        **pdf_gen_kwargs(
            db,
            current_user.hospital_id,
            "doctor_appointments",
            query_include_header=include_header,
        ),
    )
    filename = (
        f"appointments_{doctor_id}_{start.isoformat()}.pdf"
        if start == end
        else f"appointments_{doctor_id}_{start.isoformat()}_{end.isoformat()}.pdf"
    )
    return StreamingResponse(
        pdf_buffer,
        media_type="application/pdf",
        headers={"Content-Disposition": f"inline; filename={filename}"},
    )


def generate_appointment_number() -> str:
    """Generate unique appointment number"""
    import uuid
    return f"APT-{str(uuid.uuid4())[:8].upper()}"


def _enrich_appointment_dict(apt: Appointment) -> dict:
    """Build a consistent appointment payload for list/create responses."""
    patient = apt.patient
    doctor = apt.doctor
    apt_date = apt.appointment_date
    if isinstance(apt_date, datetime):
        apt_date_value = apt_date.date()
    else:
        apt_date_value = apt_date

    return {
        "id": apt.id,
        "appointment_number": apt.appointment_number,
        "patient_id": apt.patient_id,
        "doctor_id": apt.doctor_id,
        "appointment_date": apt_date_value,
        "appointment_time": apt.appointment_time,
        "duration_minutes": apt.duration_minutes,
        "appointment_type": apt.appointment_type,
        "reason": apt.reason,
        "status": apt.status,
        "priority": apt.priority,
        "notes": apt.notes,
        "created_at": apt.created_at,
        "patient_name": (
            f"{patient.first_name} {patient.last_name}" if patient else None
        ),
        "patient_uuid": patient.patient_id if patient else None,
        "patient_mrn": patient.mrn if patient else None,
        "doctor_name": (
            f"Dr. {doctor.first_name} {doctor.last_name}"
            if doctor else None
        ),
        "token_number": apt.token_number,
        "queue_position": apt.queue_position,
        "token_status": apt.token_status,
        "priority_boost": apt.priority_boost or 0,
        "checked_in_at": apt.checked_in_at,
        "checked_out_at": apt.checked_out_at,
        "cancellation_reason": apt.cancellation_reason,
        "consultation_fee": apt.consultation_fee or 0.0,
        "registration_fee": apt.registration_fee or 0.0,
        "payment_status": apt.payment_status or "pending",
        "payment_method": apt.payment_method,
        "payment_date": apt.payment_date,
        "payment_notes": apt.payment_notes,
        "discount_amount": apt.discount_amount or 0.0,
        "final_amount": apt.final_amount or 0.0,
        "amount_paid": _sp.effective_paid(_sp.APPOINTMENT, apt),
        "balance_due": _sp.balance_due(_sp.APPOINTMENT, apt),
        "referred_by": apt.referred_by,
        "override_availability": bool(apt.override_availability),
        "override_reason": apt.override_reason,
    }


@router.post("/", response_model=AppointmentResponse)
async def create_appointment(
    appointment_data: AppointmentCreate,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "write")),
    db: Session = Depends(get_db)
):
    """Create a new appointment"""
    # Verify patient exists
    patient = db.query(Patient).filter(Patient.patient_id == appointment_data.patient_id).first()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    
    if patient.hospital_id != current_user.hospital_id:
        raise HTTPException(status_code=403, detail="Access denied")

    from app.services.patient_referral import apply_patient_referral
    referral_name = apply_patient_referral(patient, appointment_data.referred_by)
    
    # Verify doctor exists and belongs to same hospital
    doctor = db.query(User).filter(User.id == appointment_data.doctor_id).first()
    if not doctor or doctor.role.name != 'doctor':
        raise HTTPException(status_code=404, detail="Doctor not found")
    
    if doctor.hospital_id != current_user.hospital_id:
        raise HTTPException(status_code=403, detail="Doctor not available")
    
    # Availability check — receptionist / hospital_admin / super_admin can
    # override the doctor schedule (off-days, leave, breaks, hours, status),
    # but existing-appointment conflicts are NEVER bypassed.
    availability_service = AvailabilityService(db)
    allowed_override_roles = {"receptionist", "hospital_admin", "super_admin"}
    user_roles = set(getattr(current_user, "role_names", None) or [])
    if current_user.role and current_user.role.name:
        user_roles.add(current_user.role.name)

    if appointment_data.appointment_time is not None:
        if appointment_data.override_availability:
            if not (user_roles & allowed_override_roles):
                raise HTTPException(status_code=403, detail="You are not allowed to override doctor availability")
            if not (appointment_data.override_reason and appointment_data.override_reason.strip()):
                raise HTTPException(status_code=400, detail="A reason is required when overriding doctor availability")
            # Still block double-booking
            has_conflict, conflict_reason = availability_service.has_appointment_conflict(
                doctor_id=appointment_data.doctor_id,
                appointment_date=appointment_data.appointment_date,
                appointment_time=appointment_data.appointment_time,
                duration_minutes=appointment_data.duration_minutes,
            )
            if has_conflict:
                raise HTTPException(status_code=400, detail=f"Cannot override: {conflict_reason}")
        else:
            is_available, reason = availability_service.is_doctor_available(
                doctor_id=appointment_data.doctor_id,
                appointment_date=appointment_data.appointment_date,
                appointment_time=appointment_data.appointment_time,
                duration_minutes=appointment_data.duration_minutes
            )
            if not is_available:
                raise HTTPException(status_code=400, detail=f"Doctor not available: {reason}")
    
    # Calculate consultation fee from doctor's rates.
    # Follow-up visits are free — the patient already paid for the initial
    # consultation, the follow-up is part of the same care episode.
    # Emergency bookings are charged at the doctor's emergency rate instead
    # (falling back to the regular consultation fee when no emergency rate is
    # configured), and are never treated as free follow-ups.
    consultation_fee = 0.0
    if appointment_data.priority == "emergency":
        consultation_fee = _parse_fee_inr(doctor.emergency_fee_inr)
        if consultation_fee == 0.0:
            consultation_fee = _parse_fee_inr(doctor.consultation_fee_inr)
    elif appointment_data.appointment_type != "followup":
        consultation_fee = _parse_fee_inr(doctor.consultation_fee_inr)

    # Check if patient is new (no previous appointments) → add registration fee
    registration_fee = 0.0
    existing_appointments = db.query(Appointment).filter(
        Appointment.patient_id == patient.id
    ).count()
    if existing_appointments == 0:
        fee_setting = db.query(HospitalSettings).filter(
            HospitalSettings.setting_category == "billing",
            HospitalSettings.setting_key == "registration_fee"
        ).first()
        if fee_setting:
            try:
                registration_fee = float(fee_setting.setting_value)
            except (ValueError, TypeError):
                registration_fee = 0.0

    # Calculate final amount after discount
    final_amount = consultation_fee + registration_fee - appointment_data.discount_amount

    # Create appointment — store date at local midnight for reliable day filtering
    appointment = Appointment(
        appointment_number=generate_appointment_number(),
        patient_id=patient.id,
        doctor_id=appointment_data.doctor_id,
        appointment_date=datetime.combine(appointment_data.appointment_date, time.min),
        appointment_time=appointment_data.appointment_time,
        duration_minutes=appointment_data.duration_minutes,
        appointment_type=appointment_data.appointment_type,
        reason=appointment_data.reason,
        priority=appointment_data.priority,
        notes=appointment_data.notes,
        booked_by_id=current_user.id,
        # Payment fields
        consultation_fee=consultation_fee,
        registration_fee=registration_fee,
        payment_status=appointment_data.payment_status,
        payment_method=appointment_data.payment_method,
        payment_notes=appointment_data.payment_notes,
        discount_amount=appointment_data.discount_amount,
        final_amount=final_amount,
        referred_by=referral_name,
        override_availability=bool(appointment_data.override_availability),
        override_reason=(appointment_data.override_reason.strip()
                         if appointment_data.override_availability and appointment_data.override_reason
                         else None),
    )
    
    db.add(appointment)
    db.flush()
    if (appointment_data.payment_status or "").lower() not in ("waived", "cancelled"):
        from app.services import service_payments as sp
        initial = sp.resolve_initial_amount(
            final_amount, appointment_data.amount_paid, appointment_data.payment_status,
        )
        sp.set_initial_payment(
            db, sp.APPOINTMENT, appointment, initial,
            method=appointment_data.payment_method or "cash",
            received_by_id=current_user.id,
            hospital_id=current_user.hospital_id,
            reference=appointment_data.payment_reference,
        )
    db.commit()
    db.refresh(appointment)

    # Assign token at booking time (per-doctor, per-date sequence).
    # The bill PDF printed right after booking acts as the patient's token slip.
    try:
        token = _generate_token_number(db, appointment.doctor_id, appointment_data.appointment_date)
        appointment.token_number = token
        appointment.queue_position = token
        appointment.token_status = "waiting"
        db.commit()
        db.refresh(appointment)
    except Exception:
        pass

    # Audit log
    try:
        from app.services.audit_service import log_action
        doctor_name = f"Dr. {appointment.doctor.first_name} {appointment.doctor.last_name}" if appointment.doctor else "N/A"
        patient_name = f"{patient.first_name} {patient.last_name}"
        override_suffix = (
            f" [AVAILABILITY OVERRIDDEN — reason: {appointment.override_reason}]"
            if appointment.override_availability else ""
        )
        emergency_suffix = " [EMERGENCY]" if appointment.priority == "emergency" else ""
        time_label = (
            f" at {appointment_data.appointment_time}"
            if appointment_data.appointment_time is not None else ""
        )
        log_action(db, current_user, "book_appointment", "appointment", "Appointment", appointment.id,
            f"Booked appointment for {patient_name} with {doctor_name} on {appointment_data.appointment_date}{time_label}, Fee: ₹{appointment.final_amount or 0}{emergency_suffix}{override_suffix}",
            details={"patient": patient_name, "doctor": doctor_name, "date": str(appointment_data.appointment_date), "amount": appointment.final_amount,
                     "priority": appointment.priority,
                     "override_availability": appointment.override_availability, "override_reason": appointment.override_reason})
    except Exception:
        pass

    return _enrich_appointment_dict(appointment)

@router.get("/", response_model=List[AppointmentResponse])
async def get_appointments(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    doctor_id: Optional[int] = None,
    patient_id: Optional[str] = None,
    status: Optional[str] = None,
    skip: int = 0,
    limit: int = 100,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "read")),
    db: Session = Depends(get_db)
):
    """Get appointments with optional filters"""
    query = db.query(Appointment).join(Patient).join(User, Appointment.doctor_id == User.id)
    
    # Filter by hospital
    query = query.filter(Patient.hospital_id == current_user.hospital_id)
    
    # Apply filters — compare calendar dates so override/off-hours bookings still match
    if date_from:
        query = query.filter(func.date(Appointment.appointment_date) >= date_from)
    if date_to:
        query = query.filter(func.date(Appointment.appointment_date) <= date_to)
    if doctor_id:
        query = query.filter(Appointment.doctor_id == doctor_id)
    if patient_id:
        patient = db.query(Patient).filter(Patient.patient_id == patient_id).first()
        if patient:
            query = query.filter(Appointment.patient_id == patient.id)
    if status:
        query = query.filter(Appointment.status == status)
    
    # Order by appointment date and time
    query = query.order_by(Appointment.appointment_date, Appointment.appointment_time)
    
    # Batch-load patient + doctor (2 queries total) instead of a lazy load per row.
    appointments = query.options(
        selectinload(Appointment.patient), selectinload(Appointment.doctor)
    ).offset(skip).limit(limit).all()

    return [_enrich_appointment_dict(apt) for apt in appointments]

@router.get("/{appointment_id}", response_model=AppointmentResponse)
async def get_appointment(
    appointment_id: int,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "read")),
    db: Session = Depends(get_db)
):
    """Get appointment by ID"""
    appointment = db.query(Appointment).join(Patient).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()
    
    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")

    # Build response with patient_uuid
    response = AppointmentResponse.model_validate(appointment)
    response.patient_uuid = appointment.patient.patient_id if appointment.patient else None
    response.patient_name = f"{appointment.patient.first_name} {appointment.patient.last_name}" if appointment.patient else None
    response.doctor_name = f"Dr. {appointment.doctor.first_name} {appointment.doctor.last_name}" if appointment.doctor else None
    return response

@router.put("/{appointment_id}", response_model=AppointmentResponse)
async def update_appointment(
    appointment_id: int,
    appointment_update: AppointmentUpdate,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "write")),
    db: Session = Depends(get_db)
):
    """Update appointment"""
    appointment = db.query(Appointment).join(Patient).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()
    
    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")
    
    # Update fields
    update_data = {k: v for k, v in appointment_update.dict().items() if v is not None}

    # Marking a part-paid / unpaid ledger appointment "paid" records the
    # outstanding balance as a real collection so reports see the money.
    from app.services import service_payments as sp
    if (
        update_data.get("payment_status") == "paid"
        and appointment.amount_paid is not None
        and sp.balance_due(sp.APPOINTMENT, appointment) > sp.EPS
    ):
        sp.record_payment(
            db, sp.APPOINTMENT, appointment, sp.balance_due(sp.APPOINTMENT, appointment),
            method=update_data.get("payment_method") or appointment.payment_method or "cash",
            received_by_id=current_user.id,
            hospital_id=current_user.hospital_id,
        )
        update_data.pop("payment_status")

    for field, value in update_data.items():
        setattr(appointment, field, value)

    # If priority/type/discount changed on an unpaid appointment, recompute the
    # fee so switching to/from an emergency booking charges the correct doctor
    # rate. Paid/partial bills are left untouched to preserve the payment record.
    fee_affecting_change = any(f in update_data for f in ("priority", "appointment_type", "discount_amount"))
    if fee_affecting_change and appointment.payment_status == "pending":
        doctor = db.query(User).filter(User.id == appointment.doctor_id).first()
        if doctor:
            if appointment.priority == "emergency":
                appointment.consultation_fee = _parse_fee_inr(doctor.emergency_fee_inr)
                if appointment.consultation_fee == 0.0:
                    appointment.consultation_fee = _parse_fee_inr(doctor.consultation_fee_inr)
            elif appointment.appointment_type == "followup":
                appointment.consultation_fee = 0.0
            else:
                appointment.consultation_fee = _parse_fee_inr(doctor.consultation_fee_inr)
            appointment.final_amount = (
                appointment.consultation_fee
                + (appointment.registration_fee or 0.0)
                - (appointment.discount_amount or 0.0)
            )

    db.commit()
    db.refresh(appointment)

    return appointment

@router.get("/doctor/{doctor_id}", response_model=List[AppointmentResponse])
async def get_doctor_appointments(
    doctor_id: int,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    status: Optional[str] = None,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "read")),
    db: Session = Depends(get_db)
):
    """Get appointments for a specific doctor"""
    # Verify doctor exists and has access
    doctor = db.query(User).filter(User.id == doctor_id).first()
    if not doctor:
        raise HTTPException(status_code=404, detail="Doctor not found")
    
    if doctor.hospital_id != current_user.hospital_id:
        raise HTTPException(status_code=403, detail="Access denied")
    
    query = db.query(Appointment).join(Patient).filter(
        Appointment.doctor_id == doctor_id,
        Patient.hospital_id == current_user.hospital_id
    )
    
    # Apply date filters
    if date_from:
        query = query.filter(func.date(Appointment.appointment_date) >= date_from)
    if date_to:
        query = query.filter(func.date(Appointment.appointment_date) <= date_to)
    if status:
        query = query.filter(Appointment.status == status)
    
    appointments = query.options(selectinload(Appointment.patient)).order_by(
        Appointment.appointment_date, Appointment.appointment_time
    ).all()
    
    # Enhance with patient names
    result = []
    for apt in appointments:
        apt_dict = {
            "id": apt.id,
            "appointment_number": apt.appointment_number,
            "patient_id": apt.patient_id,
            "doctor_id": apt.doctor_id,
            "appointment_date": apt.appointment_date,
            "appointment_time": apt.appointment_time,
            "duration_minutes": apt.duration_minutes,
            "appointment_type": apt.appointment_type,
            "reason": apt.reason,
            "status": apt.status,
            "priority": apt.priority,
            "notes": apt.notes,
            "created_at": apt.created_at,
            "patient_name": f"{apt.patient.first_name} {apt.patient.last_name}",
            "patient_uuid": apt.patient.patient_id if apt.patient else None,
            "patient_mrn": apt.patient.mrn if apt.patient else None,
            "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}",
            # Queue / check-in fields
            "token_number": apt.token_number,
            "queue_position": apt.queue_position,
            "token_status": apt.token_status,
            "priority_boost": apt.priority_boost or 0,
            "checked_in_at": apt.checked_in_at,
            "checked_out_at": apt.checked_out_at,
            "cancellation_reason": apt.cancellation_reason,
        }
        result.append(apt_dict)

    return result

def _generate_token_number(db: Session, doctor_id: int, appointment_date: date) -> int:
    """Generate next token number for a doctor on a given date"""
    from sqlalchemy import func as sqlfunc
    max_token = db.query(sqlfunc.max(Appointment.token_number)).filter(
        Appointment.doctor_id == doctor_id,
        Appointment.appointment_date == datetime.combine(appointment_date, datetime.min.time()),
        Appointment.token_number.isnot(None)
    ).scalar()
    return (max_token or 0) + 1


@router.post("/{appointment_id}/check-in")
async def check_in_appointment(
    appointment_id: int,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "write")),
    db: Session = Depends(get_db)
):
    """Check in a patient for their appointment and assign a token number"""
    appointment = db.query(Appointment).join(Patient).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()

    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")

    if appointment.checked_in_at:
        raise HTTPException(status_code=400, detail="Patient already checked in")

    if appointment.status in ["cancelled", "completed", "no_show"]:
        raise HTTPException(status_code=400, detail=f"Cannot check in a {appointment.status} appointment")

    # Token is assigned at booking; only generate here if it's somehow missing
    if not appointment.token_number:
        apt_date = appointment.appointment_date.date() if isinstance(appointment.appointment_date, datetime) else appointment.appointment_date
        token = _generate_token_number(db, appointment.doctor_id, apt_date)
        appointment.token_number = token
        appointment.queue_position = token
    appointment.token_status = "waiting"
    appointment.checked_in_at = datetime.now()
    appointment.status = "confirmed"

    db.commit()
    db.refresh(appointment)

    return {
        "message": "Patient checked in successfully",
        "appointment_id": appointment.id,
        "token_number": appointment.token_number,
        "checked_in_at": appointment.checked_in_at.isoformat()
    }


@router.post("/{appointment_id}/check-out")
async def check_out_appointment(
    appointment_id: int,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "write")),
    db: Session = Depends(get_db)
):
    """Check out a patient after consultation"""
    appointment = db.query(Appointment).join(Patient).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()

    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")

    if not appointment.checked_in_at:
        raise HTTPException(status_code=400, detail="Patient has not checked in yet")

    if appointment.checked_out_at:
        raise HTTPException(status_code=400, detail="Patient already checked out")

    appointment.checked_out_at = datetime.now()
    appointment.status = "completed"
    appointment.token_status = "completed"
    appointment.consultation_ended_at = datetime.now()

    db.commit()
    db.refresh(appointment)

    return {
        "message": "Patient checked out successfully",
        "appointment_id": appointment.id,
        "checked_out_at": appointment.checked_out_at.isoformat()
    }


@router.post("/{appointment_id}/cancel")
async def cancel_appointment(
    appointment_id: int,
    cancel_data: CancelAppointment,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "write")),
    db: Session = Depends(get_db)
):
    """Cancel an appointment with a reason"""
    appointment = db.query(Appointment).join(Patient).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()

    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")

    if appointment.status in ["completed", "cancelled"]:
        raise HTTPException(status_code=400, detail=f"Cannot cancel a {appointment.status} appointment")

    appointment.status = "cancelled"
    appointment.cancellation_reason = cancel_data.reason

    db.commit()
    db.refresh(appointment)

    return {
        "message": "Appointment cancelled successfully",
        "appointment_id": appointment.id,
        "cancellation_reason": appointment.cancellation_reason
    }


@router.post("/{appointment_id}/reschedule")
async def reschedule_appointment(
    appointment_id: int,
    reschedule_data: RescheduleAppointment,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "write")),
    db: Session = Depends(get_db)
):
    """Reschedule an appointment to a new date/time"""
    appointment = db.query(Appointment).join(Patient).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()

    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")

    if appointment.status in ["completed", "cancelled", "in_progress"]:
        raise HTTPException(status_code=400, detail=f"Cannot reschedule a {appointment.status} appointment")

    # Check availability for new slot
    availability_service = AvailabilityService(db)
    is_available, reason = availability_service.is_doctor_available(
        appointment.doctor_id, reschedule_data.new_date,
        reschedule_data.new_time, appointment.duration_minutes
    )

    if not is_available:
        raise HTTPException(status_code=400, detail=f"New slot not available: {reason}")

    # Cancel old appointment
    appointment.status = "cancelled"
    appointment.cancellation_reason = "Rescheduled"

    # Create new appointment
    new_appointment = Appointment(
        appointment_number=generate_appointment_number(),
        patient_id=appointment.patient_id,
        doctor_id=appointment.doctor_id,
        appointment_date=reschedule_data.new_date,
        appointment_time=reschedule_data.new_time,
        duration_minutes=appointment.duration_minutes,
        appointment_type=appointment.appointment_type,
        reason=appointment.reason,
        priority=appointment.priority,
        notes=appointment.notes,
        booked_by_id=current_user.id,
        consultation_fee=appointment.consultation_fee,
        payment_status=appointment.payment_status,
        payment_method=appointment.payment_method,
        payment_notes=appointment.payment_notes,
        discount_amount=appointment.discount_amount,
        final_amount=appointment.final_amount,
        referred_by=appointment.referred_by,
        rescheduled_from_id=appointment.id
    )

    db.add(new_appointment)
    db.flush()
    # Money already collected moves with the booking, so it is reported once.
    if appointment.amount_paid is not None:
        from app.models.billing import ServicePayment
        db.query(ServicePayment).filter(
            ServicePayment.source_type == _sp.APPOINTMENT,
            ServicePayment.source_id == appointment.id,
        ).update({ServicePayment.source_id: new_appointment.id}, synchronize_session=False)
        new_appointment.amount_paid = appointment.amount_paid
        new_appointment.payment_date = appointment.payment_date
        appointment.amount_paid = 0.0
        appointment.payment_status = "cancelled"
    db.commit()
    db.refresh(new_appointment)

    return {
        "message": "Appointment rescheduled successfully",
        "old_appointment_id": appointment.id,
        "new_appointment": {
            "id": new_appointment.id,
            "appointment_number": new_appointment.appointment_number,
            "appointment_date": new_appointment.appointment_date.isoformat() if isinstance(new_appointment.appointment_date, datetime) else str(new_appointment.appointment_date),
            "appointment_time": str(new_appointment.appointment_time),
            "token_number": new_appointment.token_number,
            "status": new_appointment.status
        }
    }


@router.get("/queue/{doctor_id}")
async def get_doctor_queue(
    doctor_id: int,
    queue_date: Optional[date] = None,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "read")),
    db: Session = Depends(get_db)
):
    """Get the current queue for a doctor on a given date"""
    target_date = queue_date or date.today()
    date_start = datetime.combine(target_date, datetime.min.time())
    date_end = datetime.combine(target_date, datetime.max.time())

    appointments = db.query(Appointment).join(Patient).filter(
        Appointment.doctor_id == doctor_id,
        Appointment.appointment_date >= date_start,
        Appointment.appointment_date <= date_end,
        Appointment.token_number.isnot(None),
        Patient.hospital_id == current_user.hospital_id
    ).options(selectinload(Appointment.patient)).order_by(
        Appointment.priority_boost.desc(), Appointment.token_number
    ).all()

    queue = []
    for apt in appointments:
        queue.append({
            "appointment_id": apt.id,
            "token_number": apt.token_number,
            "patient_name": f"{apt.patient.first_name} {apt.patient.last_name}",
            "appointment_time": str(apt.appointment_time),
            "status": apt.status,
            "token_status": apt.token_status,
            "priority_boost": apt.priority_boost or 0,
            "checked_in_at": apt.checked_in_at.isoformat() if apt.checked_in_at else None,
            "checked_out_at": apt.checked_out_at.isoformat() if apt.checked_out_at else None,
            "token_called_at": apt.token_called_at.isoformat() if apt.token_called_at else None,
            "token_skipped_at": apt.token_skipped_at.isoformat() if apt.token_skipped_at else None,
            "token_recalled_at": apt.token_recalled_at.isoformat() if apt.token_recalled_at else None,
        })

    # Find current/next patient
    current_patient = None
    next_patient = None
    for item in queue:
        if item["status"] == "in_progress":
            current_patient = item
        elif item["status"] in ["confirmed"] and item["token_status"] != "skipped" and not item["checked_out_at"] and not next_patient:
            next_patient = item

    return {
        "doctor_id": doctor_id,
        "date": target_date.isoformat(),
        "total_in_queue": len(queue),
        "current_patient": current_patient,
        "next_patient": next_patient,
        "queue": queue
    }


@router.post("/queue/{doctor_id}/call-next")
async def call_next_patient(
    doctor_id: int,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "write")),
    db: Session = Depends(get_db)
):
    """Move to the next patient in queue for a doctor"""
    today = date.today()
    date_start = datetime.combine(today, datetime.min.time())
    date_end = datetime.combine(today, datetime.max.time())

    # Complete current in_progress appointment
    current = db.query(Appointment).join(Patient).filter(
        Appointment.doctor_id == doctor_id,
        Appointment.appointment_date >= date_start,
        Appointment.appointment_date <= date_end,
        Appointment.status == "in_progress",
        Patient.hospital_id == current_user.hospital_id
    ).first()

    if current:
        current.status = "completed"
        current.token_status = "completed"
        current.consultation_ended_at = datetime.now()
        current.checked_out_at = datetime.now()

    # Find next checked-in patient (priority-boosted first, then by token order;
    # skip any token currently in 'skipped' state — they require explicit recall)
    next_apt = db.query(Appointment).join(Patient).filter(
        Appointment.doctor_id == doctor_id,
        Appointment.appointment_date >= date_start,
        Appointment.appointment_date <= date_end,
        Appointment.status == "confirmed",
        Appointment.checked_in_at.isnot(None),
        Appointment.checked_out_at.is_(None),
        (Appointment.token_status != "skipped") | (Appointment.token_status.is_(None)),
        Patient.hospital_id == current_user.hospital_id
    ).order_by(Appointment.priority_boost.desc(), Appointment.token_number).first()

    if not next_apt:
        db.commit()
        return {"message": "No more patients in queue", "current_patient": None}

    next_apt.status = "in_progress"
    next_apt.token_status = "in_consult"
    next_apt.token_called_at = datetime.now()
    next_apt.consultation_started_at = datetime.now()

    db.commit()
    db.refresh(next_apt)

    return {
        "message": f"Now serving token #{next_apt.token_number}",
        "current_patient": {
            "appointment_id": next_apt.id,
            "token_number": next_apt.token_number,
            "patient_name": f"{next_apt.patient.first_name} {next_apt.patient.last_name}",
            "appointment_time": str(next_apt.appointment_time),
        }
    }


def _get_queued_appointment(db: Session, doctor_id: int, appointment_id: int, hospital_id: int) -> Appointment:
    today = date.today()
    date_start = datetime.combine(today, datetime.min.time())
    date_end = datetime.combine(today, datetime.max.time())
    apt = db.query(Appointment).join(Patient).filter(
        Appointment.id == appointment_id,
        Appointment.doctor_id == doctor_id,
        Appointment.appointment_date >= date_start,
        Appointment.appointment_date <= date_end,
        Patient.hospital_id == hospital_id,
    ).first()
    if not apt:
        raise HTTPException(status_code=404, detail="Appointment not in today's queue for this doctor")
    if apt.token_number is None:
        raise HTTPException(status_code=400, detail="Patient has not been checked in yet")
    return apt


@router.post("/queue/{doctor_id}/skip/{appointment_id}")
async def skip_token(
    doctor_id: int,
    appointment_id: int,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "write")),
    db: Session = Depends(get_db)
):
    """Skip a token — patient didn't respond. Excluded from call-next until recalled."""
    apt = _get_queued_appointment(db, doctor_id, appointment_id, current_user.hospital_id)
    if apt.status in ("completed", "cancelled", "no_show"):
        raise HTTPException(status_code=400, detail=f"Cannot skip a {apt.status} appointment")

    apt.token_status = "skipped"
    apt.token_skipped_at = datetime.now()
    # If they were in_progress, roll back to confirmed so the doctor can call next
    if apt.status == "in_progress":
        apt.status = "confirmed"
        apt.consultation_started_at = None

    db.commit()
    db.refresh(apt)

    try:
        from app.services.audit_service import log_action
        log_action(db, current_user, "skip_token", "appointment", "Appointment", apt.id,
                   f"Skipped token #{apt.token_number}")
    except Exception:
        pass

    return {
        "message": f"Token #{apt.token_number} skipped",
        "appointment_id": apt.id,
        "token_status": apt.token_status,
    }


@router.post("/queue/{doctor_id}/recall/{appointment_id}")
async def recall_token(
    doctor_id: int,
    appointment_id: int,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "write")),
    db: Session = Depends(get_db)
):
    """Recall a previously skipped token — patient is now present."""
    apt = _get_queued_appointment(db, doctor_id, appointment_id, current_user.hospital_id)
    if apt.token_status != "skipped":
        raise HTTPException(status_code=400, detail="Only skipped tokens can be recalled")

    apt.token_status = "recalled"
    apt.token_recalled_at = datetime.now()
    # Ensure they're eligible for call-next again
    if apt.status != "confirmed":
        apt.status = "confirmed"

    db.commit()
    db.refresh(apt)

    try:
        from app.services.audit_service import log_action
        log_action(db, current_user, "recall_token", "appointment", "Appointment", apt.id,
                   f"Recalled token #{apt.token_number}")
    except Exception:
        pass

    return {
        "message": f"Token #{apt.token_number} recalled — eligible for next call",
        "appointment_id": apt.id,
        "token_status": apt.token_status,
    }


@router.post("/queue/{doctor_id}/boost/{appointment_id}")
async def boost_token(
    doctor_id: int,
    appointment_id: int,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "write")),
    db: Session = Depends(get_db)
):
    """Boost priority — emergency override. Higher priority_boost is served first."""
    apt = _get_queued_appointment(db, doctor_id, appointment_id, current_user.hospital_id)
    if apt.status in ("completed", "cancelled", "no_show"):
        raise HTTPException(status_code=400, detail=f"Cannot boost a {apt.status} appointment")

    apt.priority_boost = (apt.priority_boost or 0) + 1

    db.commit()
    db.refresh(apt)

    try:
        from app.services.audit_service import log_action
        log_action(db, current_user, "boost_token", "appointment", "Appointment", apt.id,
                   f"Boosted token #{apt.token_number} to priority {apt.priority_boost}")
    except Exception:
        pass

    return {
        "message": f"Token #{apt.token_number} boosted",
        "appointment_id": apt.id,
        "priority_boost": apt.priority_boost,
    }


@router.post("/{appointment_id}/start-consultation")
async def start_consultation(
    appointment_id: int,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "write")),
    db: Session = Depends(get_db)
):
    """Start consultation for a checked-in patient"""
    appointment = db.query(Appointment).join(Patient).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()

    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")

    if appointment.status == "in_progress":
        raise HTTPException(status_code=400, detail="Consultation already in progress")

    if appointment.status in ["completed", "cancelled", "no_show"]:
        raise HTTPException(status_code=400, detail=f"Cannot start consultation for {appointment.status} appointment")

    # Auto check-in if not already checked in (doctor starting consultation implies patient is present)
    if not appointment.checked_in_at:
        appointment.checked_in_at = datetime.now()

    appointment.status = "in_progress"
    appointment.token_status = "in_consult"
    appointment.token_called_at = datetime.now()
    appointment.consultation_started_at = datetime.now()

    db.commit()
    db.refresh(appointment)

    return {
        "message": "Consultation started",
        "appointment_id": appointment.id,
        "consultation_started_at": appointment.consultation_started_at.isoformat()
    }


@router.post("/{appointment_id}/no-show")
async def mark_no_show(
    appointment_id: int,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "write")),
    db: Session = Depends(get_db)
):
    """Mark a patient as no-show"""
    appointment = db.query(Appointment).join(Patient).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()

    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")

    if appointment.status in ["completed", "cancelled", "no_show"]:
        raise HTTPException(status_code=400, detail=f"Cannot mark {appointment.status} appointment as no-show")

    appointment.status = "no_show"

    db.commit()
    db.refresh(appointment)

    return {
        "message": "Appointment marked as no-show",
        "appointment_id": appointment.id
    }


class NotesUpdate(BaseModel):
    notes: str = Field(..., max_length=2000)

@router.put("/{appointment_id}/notes")
async def update_appointment_notes(
    appointment_id: int,
    notes_data: NotesUpdate,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "write")),
    db: Session = Depends(get_db)
):
    """Update notes for an appointment"""
    appointment = db.query(Appointment).join(Patient).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()

    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")

    appointment.notes = notes_data.notes

    db.commit()
    db.refresh(appointment)

    return {
        "message": "Notes updated",
        "appointment_id": appointment.id,
        "notes": appointment.notes
    }


@router.get("/patient/{patient_uuid}/history")
async def get_patient_appointment_history(
    patient_uuid: str,
    skip: int = 0,
    limit: int = 50,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "read")),
    db: Session = Depends(get_db)
):
    """Get appointment history for a patient"""
    patient = db.query(Patient).filter(
        Patient.patient_id == patient_uuid,
        Patient.hospital_id == current_user.hospital_id
    ).first()

    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")

    appointments = db.query(Appointment).filter(
        Appointment.patient_id == patient.id
    ).order_by(Appointment.appointment_date.desc(), Appointment.appointment_time.desc()
    ).offset(skip).limit(limit).all()

    # One query for all doctors on this page instead of one per appointment.
    doctor_ids = {apt.doctor_id for apt in appointments if apt.doctor_id is not None}
    doctors_by_id = (
        {d.id: d for d in db.query(User).filter(User.id.in_(doctor_ids)).all()}
        if doctor_ids else {}
    )

    result = []
    for apt in appointments:
        doctor = doctors_by_id.get(apt.doctor_id)
        result.append({
            "id": apt.id,
            "appointment_number": apt.appointment_number,
            "appointment_date": apt.appointment_date.isoformat() if apt.appointment_date else None,
            "appointment_time": str(apt.appointment_time) if apt.appointment_time else None,
            "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else "Unknown",
            "doctor_specialization": doctor.specialization if doctor else None,
            "appointment_type": apt.appointment_type,
            "status": apt.status,
            "reason": apt.reason,
            "notes": apt.notes,
            "consultation_fee": apt.consultation_fee or 0.0,
            "final_amount": apt.final_amount or 0.0,
            "payment_status": apt.payment_status or "pending",
            "token_number": apt.token_number,
            "cancellation_reason": apt.cancellation_reason,
            "checked_in_at": apt.checked_in_at.isoformat() if apt.checked_in_at else None,
            "checked_out_at": apt.checked_out_at.isoformat() if apt.checked_out_at else None,
        })

    return {
        "patient_id": patient_uuid,
        "patient_name": f"{patient.first_name} {patient.last_name}",
        "total_appointments": len(result),
        "appointments": result
    }


@router.get("/reports/daily-summary")
async def get_daily_summary(
    report_date: Optional[date] = None,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "read")),
    db: Session = Depends(get_db)
):
    """Get daily appointment and revenue summary"""
    target_date = report_date or date.today()
    date_start = datetime.combine(target_date, datetime.min.time())
    date_end = datetime.combine(target_date, datetime.max.time())

    appointments = db.query(Appointment).join(Patient).filter(
        Appointment.appointment_date >= date_start,
        Appointment.appointment_date <= date_end,
        Patient.hospital_id == current_user.hospital_id
    ).options(selectinload(Appointment.doctor)).all()

    total = len(appointments)
    by_status = {}
    by_doctor = {}
    by_type = {}
    total_revenue = 0.0
    total_collected = 0.0
    payment_methods = {}

    from app.services import service_payments as sp
    for apt in appointments:
        apt_paid = sp.effective_paid(sp.APPOINTMENT, apt) if apt.payment_status not in ("cancelled", "refunded", "waived") else 0.0
        # Status counts
        by_status[apt.status] = by_status.get(apt.status, 0) + 1

        # Doctor counts
        doctor_name = f"Dr. {apt.doctor.first_name} {apt.doctor.last_name}" if apt.doctor else "Unknown"
        if doctor_name not in by_doctor:
            by_doctor[doctor_name] = {"count": 0, "revenue": 0.0, "collected": 0.0}
        by_doctor[doctor_name]["count"] += 1
        by_doctor[doctor_name]["revenue"] += apt.final_amount or 0.0
        by_doctor[doctor_name]["collected"] += apt_paid

        # Type counts
        by_type[apt.appointment_type or "consultation"] = by_type.get(apt.appointment_type or "consultation", 0) + 1

        # Revenue
        total_revenue += apt.final_amount or 0.0
        total_collected += apt_paid

        # Payment methods
        if apt_paid > 0 and apt.payment_method:
            method = apt.payment_method
            if method not in payment_methods:
                payment_methods[method] = {"count": 0, "amount": 0.0}
            payment_methods[method]["count"] += 1
            payment_methods[method]["amount"] += apt_paid

    return {
        "date": target_date.isoformat(),
        "total_appointments": total,
        "by_status": by_status,
        "by_doctor": by_doctor,
        "by_type": by_type,
        "revenue": {
            "total_billed": total_revenue,
            "total_collected": total_collected,
            "pending": total_revenue - total_collected
        },
        "payment_methods": payment_methods
    }


@router.delete("/{appointment_id}", status_code=204)
async def delete_appointment(
    appointment_id: int,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "delete")),
    db: Session = Depends(get_db)
):
    """Delete appointment"""
    appointment = db.query(Appointment).join(Patient).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()
    
    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")
    
    # Only allow deletion of scheduled or cancelled appointments
    if appointment.status in ["in_progress", "completed"]:
        raise HTTPException(status_code=400, detail="Cannot delete appointment in progress or completed")
    
    db.delete(appointment)
    db.commit()
    
    return None

def _get_hospital_appointment(db: Session, appointment_id: int, user: User) -> Appointment:
    appointment = db.query(Appointment).join(Patient).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == user.hospital_id,
    ).first()
    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")
    return appointment


@router.get("/{appointment_id}/payments")
async def list_appointment_payments(
    appointment_id: int,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "read")),
    db: Session = Depends(get_db),
):
    """Payment summary + every collection against this appointment's bill."""
    from app.services import service_payments as sp
    appointment = _get_hospital_appointment(db, appointment_id, current_user)
    return {
        **sp.summary(sp.APPOINTMENT, appointment),
        "payments": sp.payment_rows_json(sp.payments_for(db, sp.APPOINTMENT, [appointment.id])),
    }


@router.post("/{appointment_id}/payments")
async def collect_appointment_payment(
    appointment_id: int,
    body: ServicePaymentIn,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "write")),
    db: Session = Depends(get_db),
):
    """Collect full or partial payment against an appointment's consultation bill."""
    from app.services import service_payments as sp
    appointment = _get_hospital_appointment(db, appointment_id, current_user)
    sp.record_payment(
        db, sp.APPOINTMENT, appointment, body.amount,
        method=body.payment_method, received_by_id=current_user.id,
        hospital_id=current_user.hospital_id,
        reference=body.reference, notes=body.notes,
    )
    db.commit()
    db.refresh(appointment)
    sp.audit_collection(db, current_user, sp.APPOINTMENT, appointment.id,
                        appointment.appointment_number, body.amount, body.payment_method)
    return {
        **sp.summary(sp.APPOINTMENT, appointment),
        "payments": sp.payment_rows_json(sp.payments_for(db, sp.APPOINTMENT, [appointment.id])),
    }


@router.get("/{appointment_id}/bill")
async def get_appointment_bill(
    appointment_id: int,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "read")),
    db: Session = Depends(get_db)
):
    """Generate bill data for appointment consultation fee"""
    appointment = db.query(Appointment).join(Patient).join(User, Appointment.doctor_id == User.id).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()
    
    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")
    
    # Generate bill number
    bill_number = f"BILL-APT-{appointment.appointment_number}"
    
    # Prepare bill items
    consult_label = (
        f"Emergency Consultation Fee - {appointment.doctor.specialization or 'General'}"
        if appointment.priority == 'emergency'
        else f"Consultation Fee - {appointment.doctor.specialization or 'General'}"
    )
    items = [
        {
            "item_name": consult_label,
            "item_code": "CONSULT",
            "quantity": 1,
            "unit_price": appointment.consultation_fee or 0.0,
            "total_price": appointment.consultation_fee or 0.0
        }
    ]

    # Add registration fee as separate line item if charged
    reg_fee = getattr(appointment, 'registration_fee', 0.0) or 0.0
    if reg_fee > 0:
        items.append({
            "item_name": "Patient Registration Fee",
            "item_code": "REG",
            "quantity": 1,
            "unit_price": reg_fee,
            "total_price": reg_fee
        })

    subtotal = (appointment.consultation_fee or 0.0) + reg_fee

    patient = appointment.patient
    age_display = format_patient_age(patient)

    # Prepare bill data
    bill_data = {
        "bill_number": bill_number,
        "bill_date": appointment.created_at.isoformat(),
        "patient_name": f"{patient.first_name} {patient.last_name}",
        "patient_age": patient_age_years_int(patient),
        "patient_age_display": age_display,
        "patient_gender": patient.gender or "",
        "doctor_name": f"Dr. {appointment.doctor.first_name} {appointment.doctor.last_name}",
        "token_number": appointment.token_number,
        "status": "generated",
        "items": items,
        "subtotal": subtotal,
        "discount_amount": appointment.discount_amount or 0.0,
        "tax_amount": 0.0,
        "total_amount": appointment.final_amount or 0.0,
    }
    from app.services import service_payments as sp
    pay = sp.summary(sp.APPOINTMENT, appointment)
    bill_data["amount_paid"] = pay["amount_paid"]
    bill_data["balance_due"] = pay["balance_due"]
    bill_data["payment_status"] = pay["payment_state"]
    bill_data["payments"] = sp.payment_rows_json(
        sp.payments_for(db, sp.APPOINTMENT, [appointment.id])
    )

    # Add payment receipt if any payment was made
    if pay["amount_paid"] > 0:
        bill_data["payment_receipt"] = {
            "receipt_number": f"RCP-{appointment.appointment_number}",
            "payment_date": appointment.payment_date.isoformat() if appointment.payment_date else appointment.created_at.isoformat(),
            "amount_paid": pay["amount_paid"],
            "payment_method": appointment.payment_method or "cash",
            "transaction_reference": appointment.appointment_number
        }
    
    return bill_data

@router.get("/{appointment_id}/bill/download")
async def download_appointment_bill(
    appointment_id: int,
    current_user: User = Depends(require_permission(Modules.OUTPATIENT, "read")),
    db: Session = Depends(get_db)
):
    """Download appointment bill as PDF"""
    # Get bill data
    appointment = db.query(Appointment).join(Patient).join(User, Appointment.doctor_id == User.id).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == current_user.hospital_id
    ).first()
    
    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")
    
    # Get hospital info
    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    hospital_info = {
        "name": hospital.name if hospital else "Hospital",
        "address": hospital.address if hospital else "",
        "phone": hospital.phone if hospital else "",
        "email": hospital.email if hospital else "",
        "website": hospital.website if hospital else "",
        "logo_url": hospital.logo_url if hospital else ""
    }
    
    # Generate bill number
    bill_number = f"BILL-APT-{appointment.appointment_number}"
    
    # Get booked by user name
    booked_by_name = ""
    if appointment.booked_by_id:
        booked_by = db.query(User).filter(User.id == appointment.booked_by_id).first()
        if booked_by:
            booked_by_name = f"{booked_by.first_name} {booked_by.last_name}"

    # Prepare bill data for PDF
    patient = appointment.patient
    age_display = format_patient_age(patient)

    bill_data = {
        "bill_number": bill_number,
        "bill_date": appointment.created_at.isoformat(),
        "print_date": datetime.now().isoformat(),
        "patient_name": f"{patient.first_name} {patient.last_name}",
        "patient_phone": patient.primary_phone or "",
        "patient_id": patient.patient_id or "",
        "mrn": patient.mrn or "",
        "patient_age": patient_age_years_int(patient),
        "patient_age_display": age_display,
        "patient_gender": patient.gender or "",
        "village": patient.village or "",
        "district": patient.district or "",
        "reg_no": appointment.appointment_number,
        "token_number": appointment.token_number,
        "doctor_name": f"Dr. {appointment.doctor.first_name} {appointment.doctor.last_name}",
        "doctor_specialization": appointment.doctor.specialization or "General",
        "appointment_type": appointment.appointment_type or "consultation",
        "payment_method": (appointment.payment_method or "cash").capitalize(),
        "payment_status": appointment.payment_status or "pending",
        "prepared_by": booked_by_name,
        "items": [
            {
                "item_name": (
                    f"Emergency Consultation Fee - {appointment.doctor.specialization or 'General'}"
                    if appointment.priority == 'emergency'
                    else f"Consultation Fee - {appointment.doctor.specialization or 'General'}"
                ),
                "item_code": "CONSULT",
                "quantity": 1,
                "unit_price": appointment.consultation_fee or 0.0,
                "total_price": appointment.consultation_fee or 0.0
            }
        ] + ([{
                "item_name": "Patient Registration Fee",
                "item_code": "REG",
                "quantity": 1,
                "unit_price": appointment.registration_fee,
                "total_price": appointment.registration_fee
        }] if getattr(appointment, 'registration_fee', 0) else []),
        "subtotal": (appointment.consultation_fee or 0.0) + (getattr(appointment, 'registration_fee', 0.0) or 0.0),
        "discount_amount": appointment.discount_amount or 0.0,
        "total_amount": appointment.final_amount or 0.0,
    }
    from app.services import service_payments as sp
    pay = sp.summary(sp.APPOINTMENT, appointment)
    bill_data["amount_paid"] = pay["amount_paid"]
    bill_data["balance_due"] = pay["balance_due"]
    bill_data["payment_status"] = pay["payment_state"]

    # Generate PDF
    from app.utils.pdf_layout import stamp_patient_pdf_fields
    stamp_patient_pdf_fields(bill_data, patient)
    pdf_buffer = pdf_service.generate_bill_pdf(bill_data, hospital_info, **bill_pdf_gen_kwargs(db, current_user.hospital_id, 'opd_bill'))

    return StreamingResponse(
        io.BytesIO(pdf_buffer.read()),
        media_type="application/pdf",
        headers={"Content-Disposition": f"inline; filename=appointment_bill_{appointment.appointment_number}.pdf"}
    )