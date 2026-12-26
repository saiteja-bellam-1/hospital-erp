from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, joinedload, selectinload
from sqlalchemy import func as sql_func, cast, Date
from pydantic import BaseModel, Field
from typing import List, Optional
from datetime import datetime, date, timedelta
from io import BytesIO
import os
import uuid
import json

from config.database import get_db
from app.models.user import User
from app.models.hospital import Hospital
from app.models.permissions import HospitalSettings
from app.models.patient import Patient
from app.models.outpatient import Appointment
from app.services import service_payments as _svc_pay
from app.models.ehr import Consultation
from app.models.lab import PatientLabOrder, LabTest, LabTestCategory, LabTestPackage
from app.models.billing import Bill, BillItem, Payment
from app.models.inpatient import Admission, BillSplit
from app.models.pharmacy import PharmacySale
from app.models.settlement import (
    Settlement, SettlementConfig, SETTLEMENT_UNITS, DEFAULT_PAYOUT_PERCENTAGE,
)
from app.utils.dependencies import get_current_user
from app.utils.pdf_settings import bill_pdf_gen_kwargs, pdf_gen_kwargs

from app.utils.paths import get_uploads_dir

UPLOAD_DIR = os.path.join(get_uploads_dir(), "module-config")

router = APIRouter()

# Pydantic models for API requests/responses
class HospitalInfoResponse(BaseModel):
    id: int
    hospital_id: str
    name: str
    address: Optional[str]
    city: Optional[str]
    state: Optional[str]
    postal_code: Optional[str]
    country: Optional[str]
    phone: Optional[str]
    fax: Optional[str]
    email: Optional[str]
    website: Optional[str]
    license_number: Optional[str]
    registration_number: Optional[str]
    tax_id: Optional[str]
    gstin: Optional[str] = None
    gst_state_code: Optional[str] = None
    logo_url: Optional[str]
    favicon_url: Optional[str] = None
    description: Optional[str]
    established_date: Optional[datetime]
    mrn_prefix: Optional[str] = None
    is_active: bool

    class Config:
        from_attributes = True

class HospitalInfoUpdateRequest(BaseModel):
    name: Optional[str]
    address: Optional[str]
    city: Optional[str]
    state: Optional[str]
    postal_code: Optional[str]
    country: Optional[str]
    phone: Optional[str]
    fax: Optional[str]
    email: Optional[str]
    website: Optional[str]
    license_number: Optional[str]
    registration_number: Optional[str]
    tax_id: Optional[str]
    logo_url: Optional[str]
    description: Optional[str]
    established_date: Optional[datetime]

class DoctorProfileUpdateRequest(BaseModel):
    license_number: Optional[str]
    consultation_fee_inr: Optional[str]
    inpatient_fee_inr: Optional[str]
    emergency_fee_inr: Optional[str]
    specialization: Optional[str]
    qualification: Optional[str]
    experience_years: Optional[int]

class DoctorProfileResponse(BaseModel):
    id: int
    user_id: str
    username: str
    first_name: str
    last_name: str
    email: str
    phone: Optional[str]
    license_number: Optional[str]
    consultation_fee_inr: Optional[str]
    inpatient_fee_inr: Optional[str]
    emergency_fee_inr: Optional[str]
    specialization: Optional[str]
    qualification: Optional[str]
    experience_years: Optional[int]
    is_active: bool

def require_hospital_admin(current_user: User = Depends(get_current_user)):
    """Dependency to ensure only hospital admin or super admin can access these endpoints"""
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin']):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Hospital admin access required"
        )
    return current_user


def require_super_admin(current_user: User = Depends(get_current_user)):
    """Only super_admin may change app branding (logo, favicon, display name)."""
    if 'super_admin' not in current_user.role_names:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super admin access required",
        )
    return current_user


def require_print_settings_editor(current_user: User = Depends(get_current_user)):
    """Hospital admin, super admin, or receptionist may edit print settings."""
    if not any(
        r in current_user.role_names
        for r in ['super_admin', 'hospital_admin', 'receptionist']
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Print settings access required",
        )
    return current_user


CUSTOMISATION_DENIED = "Customisation is not included in this license"


def _require_customisation_license(db):
    """Paid add-on for white-label branding only (not print/document settings)."""
    from app.services.license_service import license_allows_customisation
    if not license_allows_customisation(db):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=CUSTOMISATION_DENIED)


def _category_split(items) -> dict:
    """Group saved inpatient bill lines into settlement reporting buckets."""
    totals = {"lab": 0.0, "pharmacy": 0.0, "canteen": 0.0, "hospital": 0.0}
    for item in items:
        item_type = (item.item_type or "").lower()
        amount = float(item.total_price or 0)
        if item_type == "lab_test":
            totals["lab"] += amount
        elif item_type == "pharmacy":
            totals["pharmacy"] += amount
        elif item_type == "food":
            totals["canteen"] += amount
        else:
            totals["hospital"] += amount

    rounded = {key: round(value, 2) for key, value in totals.items()}
    rounded["total"] = round(sum(rounded.values()), 2)
    return rounded


UNIT_LABELS = {"lab": "Laboratory", "pharmacy": "Pharmacy", "canteen": "Canteen"}


def _settlement_bill_rows(db, hospital_id, period_from, period_to):
    """Finalized, non-cancelled inpatient bills in range with their items.

    Shared source of truth for the summary view and payout computation so the
    figures always line up.
    """
    bill_rows = (
        db.query(Bill, Patient, Admission)
        .join(Patient, Bill.patient_id == Patient.id)
        .outerjoin(Admission, Admission.id == Bill.reference_id)
        .filter(
            Patient.hospital_id == hospital_id,
            Bill.bill_type == "admission",
            Bill.bill_subtype == "final",
            Bill.status != "cancelled",
            sql_func.date(Bill.bill_date) >= period_from,
            sql_func.date(Bill.bill_date) <= period_to,
        )
        .order_by(Bill.bill_date.desc(), Bill.id.desc())
        .all()
    )
    bill_ids = [bill.id for bill, _, _ in bill_rows]
    items_by_bill = {bill_id: [] for bill_id in bill_ids}
    if bill_ids:
        for item in db.query(BillItem).filter(BillItem.bill_id.in_(bill_ids)).all():
            items_by_bill[item.bill_id].append(item)
    return bill_rows, items_by_bill


def _get_payout_config(db, hospital_id) -> dict:
    """Return {unit: payout_percentage} for the fixed units, defaulting to 100."""
    config = {unit: DEFAULT_PAYOUT_PERCENTAGE for unit in SETTLEMENT_UNITS}
    for row in db.query(SettlementConfig).filter(SettlementConfig.hospital_id == hospital_id).all():
        if row.unit in config:
            config[row.unit] = float(row.payout_percentage)
    return config


def _unit_gross_for_period(db, hospital_id, unit, period_from, period_to):
    """Compute a business unit's gross revenue + contributing bills for a period."""
    bill_rows, items_by_bill = _settlement_bill_rows(db, hospital_id, period_from, period_to)
    gross = 0.0
    contributing = []
    for bill, patient, admission in bill_rows:
        split = _category_split(items_by_bill.get(bill.id, []))
        amount = split.get(unit, 0.0)
        if amount <= 0:
            continue
        gross += amount
        contributing.append({
            "bill_id": bill.id,
            "bill_number": bill.bill_number,
            "bill_date": bill.bill_date.isoformat() if bill.bill_date else None,
            "patient_name": f"{patient.first_name} {patient.last_name}".strip(),
            "amount": round(amount, 2),
        })
    return round(gross, 2), contributing


def _next_settlement_number(db) -> str:
    """Generate a unique STL-YYYYMM-#### settlement number."""
    prefix = f"STL-{date.today().strftime('%Y%m')}-"
    last = (
        db.query(Settlement)
        .filter(Settlement.settlement_number.like(f"{prefix}%"))
        .order_by(Settlement.id.desc())
        .first()
    )
    seq = 1
    if last and last.settlement_number.startswith(prefix):
        try:
            seq = int(last.settlement_number.rsplit("-", 1)[-1]) + 1
        except (ValueError, IndexError):
            seq = 1
    return f"{prefix}{seq:04d}"


def _serialize_settlement(s: Settlement) -> dict:
    return {
        "id": s.id,
        "settlement_number": s.settlement_number,
        "unit": s.unit,
        "unit_label": UNIT_LABELS.get(s.unit, s.unit.title()),
        "period_from": s.period_from.isoformat() if s.period_from else None,
        "period_to": s.period_to.isoformat() if s.period_to else None,
        "gross_amount": round(float(s.gross_amount or 0), 2),
        "payout_percentage": float(s.payout_percentage or 0),
        "payout_amount": round(float(s.payout_amount or 0), 2),
        "hospital_share": round(float(s.hospital_share or 0), 2),
        "bill_count": s.bill_count or 0,
        "status": s.status,
        "payment_method": s.payment_method,
        "payment_reference": s.payment_reference,
        "payment_date": s.payment_date.isoformat() if s.payment_date else None,
        "notes": s.notes,
        "created_at": s.created_at.isoformat() if s.created_at else None,
    }


class SettlementConfigUpdate(BaseModel):
    lab: Optional[float] = None
    pharmacy: Optional[float] = None
    canteen: Optional[float] = None


class SettlementCreate(BaseModel):
    unit: str
    date_from: date = Field(alias="from")
    date_to: date = Field(alias="to")
    payment_method: Optional[str] = None
    payment_reference: Optional[str] = None
    payment_date: Optional[date] = None
    notes: Optional[str] = None

    class Config:
        populate_by_name = True


class SettlementCancel(BaseModel):
    reason: Optional[str] = None


# HOSPITAL INFORMATION ENDPOINTS
@router.get("/info", response_model=HospitalInfoResponse)
async def get_hospital_info(
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db)
):
    """Get hospital information"""
    # For single hospital system, get the first hospital
    hospital = db.query(Hospital).first()
    if not hospital:
        # Create default hospital if none exists
        hospital = Hospital(
            hospital_id="HOSP-001",
            name="General Hospital",
            address="123 Main Street",
            city="New York",
            state="NY",
            country="USA",
            phone="+1-555-0123",
            email="admin@generalhospital.com",
            license_number="LIC-2024-001",
            is_active=True
        )
        db.add(hospital)
        db.commit()
        db.refresh(hospital)
    
    return hospital

class HospitalInfoPartialUpdateRequest(BaseModel):
    name: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    postal_code: Optional[str] = None
    country: Optional[str] = None
    phone: Optional[str] = None
    fax: Optional[str] = None
    email: Optional[str] = None
    website: Optional[str] = None
    license_number: Optional[str] = None
    registration_number: Optional[str] = None
    tax_id: Optional[str] = None
    gstin: Optional[str] = None
    gst_state_code: Optional[str] = None
    logo_url: Optional[str] = None
    description: Optional[str] = None
    established_date: Optional[datetime] = None
    mrn_prefix: Optional[str] = None

@router.put("/info", response_model=HospitalInfoResponse)
async def update_hospital_info(
    hospital_data: HospitalInfoPartialUpdateRequest,
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db)
):
    """Update hospital information"""
    hospital = db.query(Hospital).first()
    if not hospital:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Hospital not found"
        )
    
    # Update fields that are provided
    if hospital_data.name is not None:
        hospital.name = hospital_data.name
    if hospital_data.address is not None:
        hospital.address = hospital_data.address
    if hospital_data.city is not None:
        hospital.city = hospital_data.city
    if hospital_data.state is not None:
        hospital.state = hospital_data.state
    if hospital_data.postal_code is not None:
        hospital.postal_code = hospital_data.postal_code
    if hospital_data.country is not None:
        hospital.country = hospital_data.country
    if hospital_data.phone is not None:
        hospital.phone = hospital_data.phone
    if hospital_data.fax is not None:
        hospital.fax = hospital_data.fax
    if hospital_data.email is not None:
        hospital.email = hospital_data.email
    if hospital_data.website is not None:
        hospital.website = hospital_data.website
    if hospital_data.license_number is not None:
        hospital.license_number = hospital_data.license_number
    if hospital_data.registration_number is not None:
        hospital.registration_number = hospital_data.registration_number
    if hospital_data.tax_id is not None:
        hospital.tax_id = hospital_data.tax_id
    if hospital_data.gstin is not None:
        hospital.gstin = hospital_data.gstin.strip() or None
    if hospital_data.gst_state_code is not None:
        code = (hospital_data.gst_state_code or "").strip()
        hospital.gst_state_code = code[:2] or None
    if hospital_data.logo_url is not None:
        # Hospital / PDF letterhead logo — independent of app chrome branding
        hospital.logo_url = hospital_data.logo_url.strip() or None
    if hospital_data.description is not None:
        hospital.description = hospital_data.description
    if hospital_data.established_date is not None:
        hospital.established_date = hospital_data.established_date
    if hospital_data.mrn_prefix is not None:
        import re
        new_prefix = (hospital_data.mrn_prefix or "").strip().upper()
        if new_prefix and not re.fullmatch(r"[A-Z]{2,8}", new_prefix):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="MRN prefix must be 2-8 uppercase letters (A-Z only)",
            )
        # Note: prefix change is non-retroactive — existing MRNs are immutable.
        # Only patients registered after this point use the new prefix.
        hospital.mrn_prefix = new_prefix or None

    db.commit()
    db.refresh(hospital)
    return hospital

# DOCTOR MANAGEMENT ENDPOINTS
@router.get("/doctors", response_model=List[DoctorProfileResponse])
async def get_all_doctors(
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db)
):
    """Get all doctors in the hospital"""
    # Super admin can see all doctors, hospital admin sees only their hospital's doctors
    if current_user.has_role('super_admin'):
        doctors = db.query(User).join(User.role).filter(
            User.role.has(name='doctor')
        ).all()
    else:
        doctors = db.query(User).join(User.role).filter(
            User.role.has(name='doctor'),
            User.hospital_id == current_user.hospital_id
        ).all()
    
    return [
        DoctorProfileResponse(
            id=doctor.id,
            user_id=doctor.user_id,
            username=doctor.username,
            first_name=doctor.first_name,
            last_name=doctor.last_name,
            email=doctor.email,
            phone=doctor.phone,
            license_number=doctor.license_number,
            consultation_fee_inr=doctor.consultation_fee_inr,
            inpatient_fee_inr=doctor.inpatient_fee_inr,
            emergency_fee_inr=doctor.emergency_fee_inr,
            specialization=doctor.specialization,
            qualification=doctor.qualification,
            experience_years=doctor.experience_years,
            is_active=doctor.is_active
        )
        for doctor in doctors
    ]

@router.put("/doctors/{doctor_id}/profile", response_model=DoctorProfileResponse)
async def update_doctor_profile(
    doctor_id: int,
    profile_data: DoctorProfileUpdateRequest,
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db)
):
    """Update doctor profile including consultation fees"""
    doctor = db.query(User).filter(User.id == doctor_id).first()
    if not doctor:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Doctor not found"
        )
    
    # Verify it's a doctor
    if doctor.role.name != 'doctor':
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User is not a doctor"
        )
    
    # Update profile fields
    if profile_data.license_number is not None:
        doctor.license_number = profile_data.license_number
    if profile_data.consultation_fee_inr is not None:
        doctor.consultation_fee_inr = profile_data.consultation_fee_inr
    if profile_data.inpatient_fee_inr is not None:
        doctor.inpatient_fee_inr = profile_data.inpatient_fee_inr
    if profile_data.emergency_fee_inr is not None:
        doctor.emergency_fee_inr = profile_data.emergency_fee_inr
    if profile_data.specialization is not None:
        doctor.specialization = profile_data.specialization
    if profile_data.qualification is not None:
        doctor.qualification = profile_data.qualification
    if profile_data.experience_years is not None:
        doctor.experience_years = profile_data.experience_years
    
    db.commit()
    db.refresh(doctor)
    
    return DoctorProfileResponse(
        id=doctor.id,
        user_id=doctor.user_id,
        username=doctor.username,
        first_name=doctor.first_name,
        last_name=doctor.last_name,
        email=doctor.email,
        phone=doctor.phone,
        consultation_fee=doctor.consultation_fee,
        specialization=doctor.specialization,
        qualification=doctor.qualification,
        experience_years=doctor.experience_years,
        is_active=doctor.is_active
    )

# MODULE CONFIGURATION ENDPOINTS
@router.get("/module-settings/{module_name}")
async def get_module_settings(
    module_name: str,
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db)
):
    """Get configuration settings for a specific module"""
    settings = db.query(HospitalSettings).filter(
        HospitalSettings.setting_category == module_name
    ).all()
    
    return [
        {
            "id": setting.id,
            "setting_key": setting.setting_key,
            "setting_value": setting.setting_value,
            "setting_type": setting.setting_type,
            "description": setting.description
        }
        for setting in settings
    ]

class ModuleSettingRequest(BaseModel):
    setting_key: str
    setting_value: str
    setting_type: str = "string"
    description: Optional[str] = None

@router.post("/module-settings/{module_name}")
async def create_or_update_module_setting(
    module_name: str,
    setting_data: ModuleSettingRequest,
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db)
):
    """Create or update a module setting"""
    # Check if setting already exists
    existing_setting = db.query(HospitalSettings).filter(
        HospitalSettings.setting_category == module_name,
        HospitalSettings.setting_key == setting_data.setting_key
    ).first()
    
    if existing_setting:
        # Update existing
        existing_setting.setting_value = setting_data.setting_value
        existing_setting.setting_type = setting_data.setting_type
        existing_setting.description = setting_data.description
        db.commit()
        db.refresh(existing_setting)
        return {
            "id": existing_setting.id,
            "setting_key": existing_setting.setting_key,
            "setting_value": existing_setting.setting_value,
            "setting_type": existing_setting.setting_type,
            "description": existing_setting.description,
            "message": "Setting updated successfully"
        }
    else:
        # Create new
        setting = HospitalSettings(
            setting_category=module_name,
            setting_key=setting_data.setting_key,
            setting_value=setting_data.setting_value,
            setting_type=setting_data.setting_type,
            description=setting_data.description,
            created_by=current_user.id
        )
        
        db.add(setting)
        db.commit()
        db.refresh(setting)
        return {
            "id": setting.id,
            "setting_key": setting.setting_key,
            "setting_value": setting.setting_value,
            "setting_type": setting.setting_type,
            "description": setting.description,
            "message": "Setting created successfully"
        }


# FILE UPLOAD ENDPOINT
@router.post("/upload-file")
async def upload_module_file(
    file: UploadFile = File(...),
    current_user: User = Depends(require_hospital_admin),
):
    """Upload a file (logo, signature image) for module config."""
    allowed_types = [
        "image/png", "image/jpeg", "image/jpg", "image/webp",
        "image/x-icon", "image/vnd.microsoft.icon",
    ]
    if file.content_type not in allowed_types:
        raise HTTPException(status_code=400, detail="Only PNG, JPEG, and WebP images are allowed")

    content = await file.read()

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    ext = file.filename.rsplit(".", 1)[-1] if "." in file.filename else "png"
    filename = f"{uuid.uuid4().hex}.{ext}"
    filepath = os.path.join(UPLOAD_DIR, filename)

    with open(filepath, "wb") as f:
        f.write(content)

    file_url = f"/uploads/module-config/{filename}"
    return {"url": file_url, "filename": filename}


# STRUCTURED MODULE CONFIG ENDPOINTS

# Lab config fields
LAB_CONFIG_FIELDS = [
    "provider_name", "provider_address", "provider_city", "provider_state",
    "provider_pincode", "provider_phone", "provider_email", "provider_logo",
    "registration_number", "nabl_number", "license_number", "gst_number",
    "use_hospital_gstin",
    "pathologist_name", "pathologist_qualification", "signature_image",
]

# Pharmacy config fields (same as lab + pharmacy-specific)
PHARMACY_CONFIG_FIELDS = LAB_CONFIG_FIELDS + [
    "drug_license_number", "pharmacist_name",
]


class ModuleConfigUpdate(BaseModel):
    config: dict  # Key-value pairs of config fields


@router.get("/module-config/{module_name}")
async def get_module_config(
    module_name: str,
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db),
):
    """Get structured config for a module (lab, pharmacy)."""
    if module_name not in ("lab", "pharmacy"):
        raise HTTPException(status_code=400, detail="Config only available for lab and pharmacy")

    settings = db.query(HospitalSettings).filter(
        HospitalSettings.setting_category == f"{module_name}_config"
    ).all()

    config = {}
    for s in settings:
        config[s.setting_key] = s.setting_value

    return {"module": module_name, "config": config}


@router.put("/module-config/{module_name}")
async def update_module_config(
    module_name: str,
    data: ModuleConfigUpdate,
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db),
):
    """Save structured config for a module (lab, pharmacy)."""
    if module_name not in ("lab", "pharmacy"):
        raise HTTPException(status_code=400, detail="Config only available for lab and pharmacy")

    allowed_fields = LAB_CONFIG_FIELDS if module_name == "lab" else PHARMACY_CONFIG_FIELDS
    category = f"{module_name}_config"

    for key, value in data.config.items():
        if key not in allowed_fields:
            continue

        existing = db.query(HospitalSettings).filter(
            HospitalSettings.setting_category == category,
            HospitalSettings.setting_key == key,
        ).first()

        if existing:
            existing.setting_value = str(value)
        else:
            db.add(HospitalSettings(
                setting_category=category,
                setting_key=key,
                setting_value=str(value),
                setting_type="string",
                created_by=current_user.id,
            ))

    db.commit()
    return {"message": f"{module_name.title()} configuration saved successfully"}


# REGISTRATION FEE ENDPOINTS
@router.get("/registration-fee")
async def get_registration_fee(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get the current patient registration fee"""
    setting = db.query(HospitalSettings).filter(
        HospitalSettings.setting_category == "billing",
        HospitalSettings.setting_key == "registration_fee"
    ).first()
    return {"registration_fee": float(setting.setting_value) if setting else 0.0}


class RegistrationFeeRequest(BaseModel):
    registration_fee: float


@router.put("/registration-fee")
async def set_registration_fee(
    data: RegistrationFeeRequest,
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db)
):
    """Set the patient registration fee (hospital admin only)"""
    existing = db.query(HospitalSettings).filter(
        HospitalSettings.setting_category == "billing",
        HospitalSettings.setting_key == "registration_fee"
    ).first()

    if existing:
        existing.setting_value = str(data.registration_fee)
    else:
        db.add(HospitalSettings(
            setting_category="billing",
            setting_key="registration_fee",
            setting_value=str(data.registration_fee),
            setting_type="number",
            description="One-time registration fee for new patients",
            created_by=current_user.id,
        ))

    db.commit()
    return {"message": "Registration fee updated", "registration_fee": data.registration_fee}


# PRINT / PDF SETTINGS
@router.get("/print-settings")
async def get_print_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Hospital print settings: letterhead default, gap, per-report overrides."""
    from app.utils.pdf_settings import get_print_settings_payload
    from app.services.license_service import license_allows_customisation

    payload = get_print_settings_payload(db, current_user.hospital_id)
    payload["customisation_licensed"] = license_allows_customisation(db)
    return payload


@router.get("/print-settings/test-label.pdf")
async def download_test_label_pdf(
    width_mm: Optional[float] = None,
    height_mm: Optional[float] = None,
    labels_per_row: Optional[int] = None,
    labels_per_column: Optional[int] = None,
    margin_top_mm: Optional[float] = None,
    margin_left_mm: Optional[float] = None,
    gutter_mm: Optional[float] = None,
    sheet_mode: Optional[str] = None,
    sheet_width_mm: Optional[float] = None,
    sheet_height_mm: Optional[float] = None,
    dpi: Optional[int] = None,
    label_kind: Optional[str] = Query("pharmacy"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Calibration sticker PDF (Code128 + 10 mm ruler) for thermal printer setup."""
    from app.utils.label_pdf_service import (
        build_label_pdf,
        layout_overrides_from_params,
        merge_label_layout,
    )
    from app.utils.pdf_settings import (
        get_lab_label_settings,
        get_patient_file_label_settings,
        get_pharmacy_label_settings,
    )

    kind = (label_kind or "pharmacy").strip().lower()
    if kind == "lab":
        base = get_lab_label_settings(db, current_user.hospital_id)
    elif kind in ("patient_file", "patient"):
        base = get_patient_file_label_settings(db, current_user.hospital_id)
    else:
        base = get_pharmacy_label_settings(db, current_user.hospital_id)
    layout = merge_label_layout(
        base,
        layout_overrides_from_params(
            width_mm=width_mm,
            height_mm=height_mm,
            labels_per_row=labels_per_row,
            labels_per_column=labels_per_column,
            margin_top_mm=margin_top_mm,
            margin_left_mm=margin_left_mm,
            gutter_mm=gutter_mm,
            sheet_mode=sheet_mode or "thermal",
            sheet_width_mm=sheet_width_mm,
            sheet_height_mm=sheet_height_mm,
            dpi=dpi,
        ),
        single_label=True,
    )
    pdf_bytes = build_label_pdf([{}], layout, "test")
    return StreamingResponse(
        BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Content-Disposition": "inline; filename=test_label.pdf",
            "Cache-Control": "no-store",
            "X-Label-Layout-Version": "barcode-fit-v5",
        },
    )


@router.get("/print-settings/test-label.html")
async def download_test_label_html(
    width_mm: Optional[float] = None,
    height_mm: Optional[float] = None,
    labels_per_row: Optional[int] = None,
    labels_per_column: Optional[int] = None,
    margin_top_mm: Optional[float] = None,
    margin_left_mm: Optional[float] = None,
    gutter_mm: Optional[float] = None,
    sheet_mode: Optional[str] = None,
    sheet_width_mm: Optional[float] = None,
    sheet_height_mm: Optional[float] = None,
    dpi: Optional[int] = None,
    label_kind: Optional[str] = Query("pharmacy"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Calibration sticker HTML (@page mm) for browser thermal print."""
    from fastapi.responses import HTMLResponse
    from app.utils.label_pdf_service import (
        build_label_html,
        layout_overrides_from_params,
        merge_label_layout,
    )
    from app.utils.pdf_settings import (
        get_lab_label_settings,
        get_patient_file_label_settings,
        get_pharmacy_label_settings,
    )

    kind = (label_kind or "pharmacy").strip().lower()
    if kind == "lab":
        base = get_lab_label_settings(db, current_user.hospital_id)
    elif kind in ("patient_file", "patient"):
        base = get_patient_file_label_settings(db, current_user.hospital_id)
    else:
        base = get_pharmacy_label_settings(db, current_user.hospital_id)
    layout = merge_label_layout(
        base,
        layout_overrides_from_params(
            width_mm=width_mm,
            height_mm=height_mm,
            labels_per_row=labels_per_row,
            labels_per_column=labels_per_column,
            margin_top_mm=margin_top_mm,
            margin_left_mm=margin_left_mm,
            gutter_mm=gutter_mm,
            sheet_mode=sheet_mode or "thermal",
            sheet_width_mm=sheet_width_mm,
            sheet_height_mm=sheet_height_mm,
            dpi=dpi,
        ),
        single_label=True,
    )
    if str(layout.sheet_mode).lower() == "avery":
        raise HTTPException(
            status_code=400,
            detail="HTML thermal print is for roll labels; use the PDF test label for Avery",
        )
    html_body = build_label_html([{}], layout, "test")
    return HTMLResponse(
        content=html_body,
        headers={"Cache-Control": "no-store", "X-Label-Layout-Version": "barcode-fit-v5"},
    )


@router.get("/vitals-config")
async def get_vitals_config(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Vitals fields configured for OPD collection and prescription display.

    Readable by any authenticated hospital user (reception, nurse, doctor, admin)
    so Record Vitals forms can show only the hospital's selected fields.
    """
    from app.utils.pdf_settings import (
        PRESCRIPTION_VITAL_CATALOG,
        get_prescription_vital_fields,
    )

    return {
        "vital_fields": get_prescription_vital_fields(db, current_user.hospital_id),
        "vital_catalog": PRESCRIPTION_VITAL_CATALOG,
    }


class BlankRxFormatIn(BaseModel):
    id: Optional[str] = None
    name: str = Field(..., min_length=1, max_length=40)
    sections: dict[str, bool] = {}


class PrintSettingsUpdate(BaseModel):
    include_header_on_pdfs: Optional[bool] = None
    include_footer_on_pdfs: Optional[bool] = None
    detailed_billing_on_pdfs: Optional[bool] = None
    prescription_include_vitals: Optional[bool] = None
    prescription_vitals_layout: Optional[str] = None
    prescription_vitals_position: Optional[str] = None
    prescription_vitals_column_width_in: Optional[float] = None
    prescription_vital_fields: Optional[list[str]] = None
    letterhead_gap_mm: Optional[float] = None
    footer_gap_mm: Optional[float] = None
    report_header_overrides: Optional[dict[str, str]] = None
    report_footer_overrides: Optional[dict[str, str]] = None
    lab_label_settings: Optional[dict] = None
    pharmacy_label_settings: Optional[dict] = None
    patient_file_label_settings: Optional[dict] = None
    show_patient_barcode_on_pdfs: Optional[bool] = None
    pdf_layout: Optional[dict] = None
    blank_rx_formats: Optional[list[BlankRxFormatIn]] = Field(None, min_length=1, max_length=8)


class PrintSettingsPreviewRequest(BaseModel):
    report_type: str = "opd_bill"
    include_header_on_pdfs: bool = True
    include_footer_on_pdfs: bool = True
    detailed_billing_on_pdfs: bool = True
    prescription_include_vitals: bool = True
    prescription_vitals_layout: Optional[str] = None
    prescription_vitals_position: Optional[str] = None
    prescription_vitals_column_width_in: Optional[float] = None
    prescription_vital_fields: Optional[list[str]] = None
    letterhead_gap_mm: float = 35.0
    footer_gap_mm: float = 0.0
    report_header_overrides: Optional[dict[str, str]] = None
    report_footer_overrides: Optional[dict[str, str]] = None
    pdf_layout: Optional[dict] = None
    blank_rx_sections: Optional[dict[str, bool]] = None  # set: preview a blank slip


@router.post("/print-settings/preview")
async def preview_print_settings(
    data: PrintSettingsPreviewRequest,
    current_user: User = Depends(require_print_settings_editor),
    db: Session = Depends(get_db),
):
    """Return a sample PDF using draft settings (no save required)."""
    from fastapi.responses import Response
    from app.utils.pdf_settings import (
        MAX_FOOTER_GAP_MM,
        MAX_LETTERHEAD_GAP_MM,
        MAX_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN,
        MIN_FOOTER_GAP_MM,
        MIN_LETTERHEAD_GAP_MM,
        MIN_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN,
        PRESCRIPTION_VITALS_LAYOUTS,
        PRESCRIPTION_VITALS_POSITIONS,
        normalize_prescription_vitals_layout,
        normalize_prescription_vitals_position,
    )
    from app.utils.print_preview import generate_print_preview_pdf

    if not (MIN_LETTERHEAD_GAP_MM <= data.letterhead_gap_mm <= MAX_LETTERHEAD_GAP_MM):
        raise HTTPException(
            status_code=400,
            detail=f"letterhead_gap_mm must be between {MIN_LETTERHEAD_GAP_MM} and {MAX_LETTERHEAD_GAP_MM}",
        )
    if not (MIN_FOOTER_GAP_MM <= data.footer_gap_mm <= MAX_FOOTER_GAP_MM):
        raise HTTPException(
            status_code=400,
            detail=f"footer_gap_mm must be between {MIN_FOOTER_GAP_MM} and {MAX_FOOTER_GAP_MM}",
        )
    layout = data.prescription_vitals_layout
    if layout is None:
        layout = "show" if data.prescription_include_vitals else "blank"
    layout = normalize_prescription_vitals_layout(layout)
    if layout not in PRESCRIPTION_VITALS_LAYOUTS:
        raise HTTPException(status_code=400, detail="Invalid prescription_vitals_layout")
    position = normalize_prescription_vitals_position(data.prescription_vitals_position)
    if position not in PRESCRIPTION_VITALS_POSITIONS:
        raise HTTPException(status_code=400, detail="Invalid prescription_vitals_position")
    width_in = data.prescription_vitals_column_width_in
    if width_in is not None and not (
        MIN_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN
        <= width_in
        <= MAX_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"prescription_vitals_column_width_in must be between "
                f"{MIN_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN} and "
                f"{MAX_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN} inches"
            ),
        )
    buf = generate_print_preview_pdf(
        db,
        current_user.hospital_id,
        report_type=data.report_type,
        include_header_on_pdfs=data.include_header_on_pdfs,
        include_footer_on_pdfs=data.include_footer_on_pdfs,
        detailed_billing_on_pdfs=data.detailed_billing_on_pdfs,
        prescription_include_vitals=data.prescription_include_vitals,
        prescription_vitals_layout=layout,
        prescription_vitals_position=position,
        prescription_vitals_column_width_in=width_in,
        prescription_vital_fields=data.prescription_vital_fields,
        letterhead_gap_mm=data.letterhead_gap_mm,
        footer_gap_mm=data.footer_gap_mm,
        report_header_overrides=data.report_header_overrides,
        report_footer_overrides=data.report_footer_overrides,
        pdf_layout=data.pdf_layout,
        blank_rx_sections=data.blank_rx_sections,
    )
    return Response(
        content=buf.getvalue(),
        media_type="application/pdf",
        headers={"Content-Disposition": 'inline; filename="print-preview.pdf"'},
    )


class PrintCalibrationRequest(BaseModel):
    pdf_layout: Optional[dict] = None
    include_header_on_pdfs: bool = True
    letterhead_gap_mm: float = 0.0
    footer_gap_mm: float = 0.0


@router.post("/print-settings/calibration")
async def print_settings_calibration_page(
    data: PrintCalibrationRequest,
    current_user: User = Depends(require_print_settings_editor),
):
    """One-page alignment test (rulers + crosshairs) using the draft layout."""
    from fastapi.responses import Response
    from app.utils.pdf_calibration import generate_calibration_pdf
    from app.utils.pdf_settings import clamp_footer_gap_mm, clamp_letterhead_gap_mm

    try:
        buf = generate_calibration_pdf(
            data.pdf_layout,
            include_header=data.include_header_on_pdfs,
            letterhead_gap_mm=clamp_letterhead_gap_mm(data.letterhead_gap_mm),
            footer_gap_mm=clamp_footer_gap_mm(data.footer_gap_mm),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return Response(
        content=buf.getvalue(),
        media_type="application/pdf",
        headers={"Content-Disposition": 'inline; filename="print-alignment-test.pdf"'},
    )


@router.put("/print-settings")
async def update_print_settings(
    data: PrintSettingsUpdate,
    current_user: User = Depends(require_print_settings_editor),
    db: Session = Depends(get_db),
):
    from app.utils.pdf_settings import (
        MAX_FOOTER_GAP_MM,
        MAX_LETTERHEAD_GAP_MM,
        MAX_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN,
        MIN_FOOTER_GAP_MM,
        MIN_LETTERHEAD_GAP_MM,
        MIN_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN,
        PRESCRIPTION_VITALS_LAYOUTS,
        PRESCRIPTION_VITALS_POSITIONS,
        normalize_prescription_vitals_layout,
        normalize_prescription_vitals_position,
        update_print_settings as save_print_settings,
    )

    if data.letterhead_gap_mm is not None:
        if not (MIN_LETTERHEAD_GAP_MM <= data.letterhead_gap_mm <= MAX_LETTERHEAD_GAP_MM):
            raise HTTPException(
                status_code=400,
                detail=f"letterhead_gap_mm must be between {MIN_LETTERHEAD_GAP_MM} and {MAX_LETTERHEAD_GAP_MM}",
            )
    if data.footer_gap_mm is not None:
        if not (MIN_FOOTER_GAP_MM <= data.footer_gap_mm <= MAX_FOOTER_GAP_MM):
            raise HTTPException(
                status_code=400,
                detail=f"footer_gap_mm must be between {MIN_FOOTER_GAP_MM} and {MAX_FOOTER_GAP_MM}",
            )
    layout = data.prescription_vitals_layout
    if layout is not None:
        layout = normalize_prescription_vitals_layout(layout)
        if layout not in PRESCRIPTION_VITALS_LAYOUTS:
            raise HTTPException(status_code=400, detail="Invalid prescription_vitals_layout")
    position = data.prescription_vitals_position
    if position is not None:
        position = normalize_prescription_vitals_position(position)
        if position not in PRESCRIPTION_VITALS_POSITIONS:
            raise HTTPException(status_code=400, detail="Invalid prescription_vitals_position")
    if data.prescription_vitals_column_width_in is not None:
        if not (
            MIN_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN
            <= data.prescription_vitals_column_width_in
            <= MAX_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"prescription_vitals_column_width_in must be between "
                    f"{MIN_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN} and "
                    f"{MAX_PRESCRIPTION_VITALS_COLUMN_WIDTH_IN} inches"
                ),
            )
    payload = save_print_settings(
        db,
        current_user.hospital_id,
        include_header_on_pdfs=data.include_header_on_pdfs,
        include_footer_on_pdfs=data.include_footer_on_pdfs,
        detailed_billing_on_pdfs=data.detailed_billing_on_pdfs,
        prescription_include_vitals=data.prescription_include_vitals,
        prescription_vitals_layout=layout,
        prescription_vitals_position=position,
        prescription_vitals_column_width_in=data.prescription_vitals_column_width_in,
        prescription_vital_fields=data.prescription_vital_fields,
        letterhead_gap_mm=data.letterhead_gap_mm,
        footer_gap_mm=data.footer_gap_mm,
        report_header_overrides=data.report_header_overrides,
        report_footer_overrides=data.report_footer_overrides,
        lab_label_settings=data.lab_label_settings,
        pharmacy_label_settings=data.pharmacy_label_settings,
        patient_file_label_settings=data.patient_file_label_settings,
        show_patient_barcode_on_pdfs=data.show_patient_barcode_on_pdfs,
        pdf_layout=data.pdf_layout,
        blank_rx_formats=(
            [f.model_dump() for f in data.blank_rx_formats]
            if data.blank_rx_formats is not None else None
        ),
        created_by=current_user.id,
    )
    db.commit()
    from app.services.audit_service import log_action
    log_action(db, current_user, "update_print_settings", "hospital", details=payload)
    db.commit()
    return {"message": "Print settings updated", **payload}


# UI / APPEARANCE SETTINGS
class UiSettingsUpdate(BaseModel):
    nav_layout: Optional[str] = None


@router.get("/ui-settings")
async def get_ui_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Hospital-wide UI chrome settings (nav layout). Readable by any authenticated user."""
    from app.utils.ui_settings import get_ui_settings_payload

    return get_ui_settings_payload(db, current_user.hospital_id)


@router.put("/ui-settings")
async def update_ui_settings(
    data: UiSettingsUpdate,
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db),
):
    from app.utils.ui_settings import (
        VALID_NAV_LAYOUTS,
        update_ui_settings as save_ui_settings,
    )

    if data.nav_layout is not None:
        layout = str(data.nav_layout).strip().lower()
        if layout not in VALID_NAV_LAYOUTS:
            raise HTTPException(
                status_code=400,
                detail=f"nav_layout must be one of: {', '.join(sorted(VALID_NAV_LAYOUTS))}",
            )
    payload = save_ui_settings(
        db,
        current_user.hospital_id,
        nav_layout=data.nav_layout,
        created_by=current_user.id,
    )
    db.commit()
    from app.services.audit_service import log_action
    log_action(db, current_user, "update_ui_settings", "hospital", details=payload)
    db.commit()
    return {"message": "UI settings updated", **payload}


# BRANDING (app chrome: name, logo, favicon)
class BrandingUpdateRequest(BaseModel):
    name: Optional[str] = None
    logo_url: Optional[str] = None
    favicon_url: Optional[str] = None


@router.get("/branding/public")
async def get_branding_public(db: Session = Depends(get_db)):
    """Public branding for login page — no auth required."""
    from app.utils.branding import get_branding_payload

    return get_branding_payload(db)


@router.post("/branding/upload")
async def upload_branding_image(
    kind: str = Query(..., description="logo or favicon"),
    file: UploadFile = File(...),
    current_user: User = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    """Upload an app logo or tab icon after dimension checks."""
    _require_customisation_license(db)
    from app.utils.branding import validate_branding_image

    kind = (kind or "").strip().lower()
    if kind not in ("logo", "favicon"):
        raise HTTPException(status_code=400, detail="kind must be logo or favicon")

    allowed_types = {
        "image/png", "image/jpeg", "image/jpg", "image/webp",
        "image/x-icon", "image/vnd.microsoft.icon",
    }
    if kind == "logo":
        allowed_types = {"image/png", "image/jpeg", "image/jpg", "image/webp"}
    if file.content_type not in allowed_types:
        raise HTTPException(
            status_code=400,
            detail="Logo must be PNG, JPEG, or WebP" if kind == "logo"
            else "Tab icon must be PNG, JPEG, WebP, or ICO",
        )

    content = await file.read()
    try:
        width, height = validate_branding_image(content, kind)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    ext = file.filename.rsplit(".", 1)[-1] if file.filename and "." in file.filename else "png"
    filename = f"{uuid.uuid4().hex}.{ext.lower()}"
    filepath = os.path.join(UPLOAD_DIR, filename)
    with open(filepath, "wb") as fh:
        fh.write(content)

    return {
        "url": f"/uploads/module-config/{filename}",
        "filename": filename,
        "width": width,
        "height": height,
        "kind": kind,
    }


@router.get("/branding")
async def get_branding(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Authenticated branding payload for app chrome."""
    from app.utils.branding import get_branding_payload

    _ = current_user
    return get_branding_payload(db)


@router.put("/branding")
async def update_branding(
    data: BrandingUpdateRequest,
    current_user: User = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    """Update hospital app branding (super_admin only)."""
    _require_customisation_license(db)
    hospital = db.query(Hospital).first()
    if not hospital:
        raise HTTPException(status_code=404, detail="Hospital not found")

    if data.name is not None:
        name = data.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Hospital name cannot be empty")
        hospital.name = name
    if data.logo_url is not None:
        # App chrome logo — separate from hospital/PDF letterhead (logo_url)
        hospital.app_logo_url = data.logo_url.strip() or None
    if data.favicon_url is not None:
        hospital.favicon_url = data.favicon_url.strip() or None

    db.commit()
    db.refresh(hospital)

    from app.utils.branding import get_branding_payload
    from app.services.audit_service import log_action

    payload = get_branding_payload(db)
    log_action(db, current_user, "update_branding", "hospital", details=payload)
    db.commit()
    return {"message": "Branding updated", **payload}


@router.get("/dashboard-overview")
async def get_dashboard_overview(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Aggregated dashboard data for hospital admin."""
    import traceback
    if not any(r in current_user.role_names for r in ("super_admin", "hospital_admin")):
        raise HTTPException(status_code=403, detail="Not authorized")

    try:
        return _get_dashboard_data(current_user, db)
    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/inpatient-settlements-summary")
async def get_inpatient_settlements_summary(
    date_from: Optional[date] = Query(default=None, alias="from"),
    date_to: Optional[date] = Query(default=None, alias="to"),
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db),
):
    """Summarize final inpatient bill lines for settlement visibility."""
    today = date.today()
    period_from = date_from or today.replace(day=1)
    period_to = date_to or today
    if period_from > period_to:
        raise HTTPException(status_code=400, detail="'from' date must be on or before 'to' date")

    bill_rows, items_by_bill = _settlement_bill_rows(
        db, current_user.hospital_id, period_from, period_to
    )

    totals = {"lab": 0.0, "pharmacy": 0.0, "canteen": 0.0, "hospital": 0.0, "total": 0.0}
    bills = []
    for bill, patient, admission in bill_rows:
        split = _category_split(items_by_bill.get(bill.id, []))
        for key in totals:
            totals[key] += split[key]
        bills.append({
            "bill_id": bill.id,
            "bill_number": bill.bill_number,
            "bill_date": bill.bill_date.isoformat() if bill.bill_date else None,
            "patient_id": patient.patient_id,
            "patient_mrn": patient.mrn,
            "patient_name": f"{patient.first_name} {patient.last_name}".strip(),
            "admission_id": bill.reference_id,
            "admission_number": admission.admission_number if admission else "",
            **split,
        })

    rounded_totals = {key: round(value, 2) for key, value in totals.items()}

    # Per-unit payout preview for the fixed business units, using the
    # configured payout percentage (hospital keeps the remainder).
    config = _get_payout_config(db, current_user.hospital_id)
    units = []
    for unit in SETTLEMENT_UNITS:
        gross = rounded_totals.get(unit, 0.0)
        pct = config.get(unit, DEFAULT_PAYOUT_PERCENTAGE)
        payout = round(gross * pct / 100.0, 2)
        units.append({
            "unit": unit,
            "unit_label": UNIT_LABELS.get(unit, unit.title()),
            "gross_amount": gross,
            "payout_percentage": pct,
            "payout_amount": payout,
            "hospital_share": round(gross - payout, 2),
        })

    return {
        "period": {"from": period_from.isoformat(), "to": period_to.isoformat()},
        "bill_count": len(bills),
        "totals": rounded_totals,
        "bills": bills,
        "config": config,
        "units": units,
    }


@router.get("/settlement-config")
async def get_settlement_config(
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db),
):
    """Payout percentages for the fixed business units."""
    return {"config": _get_payout_config(db, current_user.hospital_id)}


@router.put("/settlement-config")
async def update_settlement_config(
    payload: SettlementConfigUpdate,
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db),
):
    """Set payout percentages (0–100) per business unit."""
    updates = payload.model_dump(exclude_none=True)
    for unit, pct in updates.items():
        if unit not in SETTLEMENT_UNITS:
            continue
        try:
            pct_val = float(pct)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"Invalid percentage for {unit}")
        if pct_val < 0 or pct_val > 100:
            raise HTTPException(
                status_code=400,
                detail=f"Payout percentage for {UNIT_LABELS.get(unit, unit)} must be between 0 and 100",
            )
        row = (
            db.query(SettlementConfig)
            .filter(
                SettlementConfig.hospital_id == current_user.hospital_id,
                SettlementConfig.unit == unit,
            )
            .first()
        )
        if row:
            row.payout_percentage = pct_val
            row.updated_by_id = current_user.id
        else:
            db.add(SettlementConfig(
                hospital_id=current_user.hospital_id,
                unit=unit,
                payout_percentage=pct_val,
                updated_by_id=current_user.id,
            ))
    db.commit()

    from app.services.audit_service import log_action
    log_action(db, current_user, "update_settlement_config", "billing",
               "SettlementConfig", details=updates)
    return {"config": _get_payout_config(db, current_user.hospital_id)}


@router.get("/settlements")
async def list_settlements(
    date_from: Optional[date] = Query(default=None, alias="from"),
    date_to: Optional[date] = Query(default=None, alias="to"),
    unit: Optional[str] = Query(default=None),
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db),
):
    """Recorded settlement payouts, newest first."""
    query = db.query(Settlement).filter(Settlement.hospital_id == current_user.hospital_id)
    if unit:
        query = query.filter(Settlement.unit == unit)
    if date_from:
        query = query.filter(Settlement.period_to >= date_from)
    if date_to:
        query = query.filter(Settlement.period_from <= date_to)
    rows = query.order_by(Settlement.created_at.desc(), Settlement.id.desc()).all()
    return {"settlements": [_serialize_settlement(s) for s in rows]}


@router.post("/settlements")
async def create_settlement(
    payload: SettlementCreate,
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db),
):
    """Record a payout to a business unit for a date range.

    Computes the unit's gross revenue for the period from finalized inpatient
    bills, applies the configured payout percentage, and stores a snapshot.
    Rejects overlaps with existing (non-cancelled) settlements for the same
    unit so revenue is not paid out twice.
    """
    unit = (payload.unit or "").lower()
    if unit not in SETTLEMENT_UNITS:
        raise HTTPException(status_code=400, detail="Unknown business unit")
    if payload.date_from > payload.date_to:
        raise HTTPException(status_code=400, detail="'from' date must be on or before 'to' date")

    # Overlap guard: [from, to] must not intersect an active settlement's range.
    overlap = (
        db.query(Settlement)
        .filter(
            Settlement.hospital_id == current_user.hospital_id,
            Settlement.unit == unit,
            Settlement.status != "cancelled",
            Settlement.period_from <= payload.date_to,
            Settlement.period_to >= payload.date_from,
        )
        .first()
    )
    if overlap:
        raise HTTPException(
            status_code=409,
            detail=(
                f"This period overlaps an existing settlement "
                f"({overlap.settlement_number}, {overlap.period_from} to {overlap.period_to}) "
                f"for {UNIT_LABELS.get(unit, unit)}."
            ),
        )

    gross, contributing = _unit_gross_for_period(
        db, current_user.hospital_id, unit, payload.date_from, payload.date_to
    )
    if gross <= 0:
        raise HTTPException(
            status_code=400,
            detail=f"No {UNIT_LABELS.get(unit, unit)} revenue to settle in this period.",
        )

    config = _get_payout_config(db, current_user.hospital_id)
    pct = config.get(unit, DEFAULT_PAYOUT_PERCENTAGE)
    payout = round(gross * pct / 100.0, 2)

    settlement = Settlement(
        settlement_number=_next_settlement_number(db),
        hospital_id=current_user.hospital_id,
        unit=unit,
        period_from=payload.date_from,
        period_to=payload.date_to,
        gross_amount=gross,
        payout_percentage=pct,
        payout_amount=payout,
        hospital_share=round(gross - payout, 2),
        bill_count=len(contributing),
        status="paid",
        payment_method=payload.payment_method,
        payment_reference=payload.payment_reference,
        payment_date=payload.payment_date,
        notes=payload.notes,
        created_by_id=current_user.id,
    )
    db.add(settlement)
    db.commit()
    db.refresh(settlement)

    from app.services.audit_service import log_action
    log_action(db, current_user, "record_settlement", "billing", "Settlement",
               settlement.id, details={
                   "unit": unit, "gross": gross, "payout": payout,
                   "period": f"{payload.date_from} to {payload.date_to}",
               })
    return _serialize_settlement(settlement)


@router.post("/settlements/{settlement_id}/cancel")
async def cancel_settlement(
    settlement_id: int,
    payload: SettlementCancel,
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db),
):
    """Void a recorded settlement (frees its period to be settled again)."""
    settlement = (
        db.query(Settlement)
        .filter(
            Settlement.id == settlement_id,
            Settlement.hospital_id == current_user.hospital_id,
        )
        .first()
    )
    if not settlement:
        raise HTTPException(status_code=404, detail="Settlement not found")
    if settlement.status == "cancelled":
        raise HTTPException(status_code=400, detail="Settlement is already cancelled")

    settlement.status = "cancelled"
    settlement.cancelled_at = datetime.now()
    settlement.cancelled_by_id = current_user.id
    settlement.cancelled_reason = payload.reason
    db.commit()
    db.refresh(settlement)

    from app.services.audit_service import log_action
    log_action(db, current_user, "cancel_settlement", "billing", "Settlement",
               settlement.id, details={"reason": payload.reason})
    return _serialize_settlement(settlement)


@router.get("/settlements/{settlement_id}/pdf")
async def settlement_statement_pdf(
    settlement_id: int,
    current_user: User = Depends(require_hospital_admin),
    db: Session = Depends(get_db),
):
    """Printable settlement statement to hand/send to the business unit."""
    settlement = (
        db.query(Settlement)
        .filter(
            Settlement.id == settlement_id,
            Settlement.hospital_id == current_user.hospital_id,
        )
        .first()
    )
    if not settlement:
        raise HTTPException(status_code=404, detail="Settlement not found")

    # Contributing bills are recomputed from the stored period for the detail
    # table; the headline amounts come from the stored snapshot.
    _, contributing = _unit_gross_for_period(
        db, current_user.hospital_id, settlement.unit,
        settlement.period_from, settlement.period_to,
    )

    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    hospital_info = {
        "name": hospital.name if hospital else "HOSPITAL",
        "address": hospital.address if hospital else "",
        "phone": hospital.phone if hospital else "",
        "email": hospital.email if hospital else "",
        "logo_url": getattr(hospital, "logo_url", "") if hospital else "",
        "hospital_subname": getattr(hospital, "hospital_subname", "") if hospital else "",
    }
    statement = {
        "settlement_number": settlement.settlement_number,
        "unit_label": UNIT_LABELS.get(settlement.unit, settlement.unit.title()),
        "status": settlement.status,
        "period_from": settlement.period_from.strftime("%d/%m/%Y") if settlement.period_from else "",
        "period_to": settlement.period_to.strftime("%d/%m/%Y") if settlement.period_to else "",
        "gross_amount": float(settlement.gross_amount or 0),
        "payout_percentage": float(settlement.payout_percentage or 0),
        "payout_amount": float(settlement.payout_amount or 0),
        "hospital_share": float(settlement.hospital_share or 0),
        "bill_count": settlement.bill_count or 0,
        "payment_method": settlement.payment_method,
        "payment_reference": settlement.payment_reference,
        "payment_date": settlement.payment_date.strftime("%d/%m/%Y") if settlement.payment_date else None,
        "notes": settlement.notes,
        "generated_at": datetime.now().strftime("%d/%m/%Y %I:%M %p"),
        "bills": [{
            "bill_number": b["bill_number"],
            "bill_date": (b["bill_date"][:10] if b.get("bill_date") else ""),
            "patient_name": b["patient_name"],
            "amount": b["amount"],
        } for b in contributing],
    }

    from app.utils.pdf_service import pdf_service
    buf = pdf_service.generate_settlement_statement_pdf(
        statement, hospital_info,
        **pdf_gen_kwargs(db, current_user.hospital_id, "settlement_statement"),
    )
    return StreamingResponse(
        buf, media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{settlement.settlement_number}.pdf"'},
    )


def _get_dashboard_data(current_user, db):
    hospital_id = current_user.hospital_id
    today = date.today()
    week_ago = today - timedelta(days=7)
    month_start = today.replace(day=1)

    # --- Patient Stats ---
    total_patients = db.query(sql_func.count(Patient.id)).filter(
        Patient.hospital_id == hospital_id
    ).scalar() or 0

    new_patients_today = db.query(sql_func.count(Patient.id)).filter(
        Patient.hospital_id == hospital_id,
        sql_func.date(Patient.created_at) == today
    ).scalar() or 0

    new_patients_this_month = db.query(sql_func.count(Patient.id)).filter(
        Patient.hospital_id == hospital_id,
        sql_func.date(Patient.created_at) >= month_start
    ).scalar() or 0

    # --- Appointment Stats ---
    today_appointments = db.query(Appointment).options(
        joinedload(Appointment.doctor)
    ).filter(
        Appointment.doctor.has(hospital_id=hospital_id),
        sql_func.date(Appointment.appointment_date) == today
    ).all()

    total_today = len(today_appointments)
    appt_by_status = {}
    for a in today_appointments:
        appt_by_status[a.status] = appt_by_status.get(a.status, 0) + 1

    # Revenue today from appointments
    # Partial payments: collected counts what was received, pending the rest.
    _open_apts = [a for a in today_appointments if a.payment_status in ('paid', 'pending', 'partial')]
    revenue_today = sum(_svc_pay.effective_paid(_svc_pay.APPOINTMENT, a) for a in _open_apts)
    revenue_pending = sum(_svc_pay.balance_due(_svc_pay.APPOINTMENT, a) for a in _open_apts)

    # Monthly revenue
    month_appointments = db.query(Appointment).filter(
        Appointment.doctor.has(hospital_id=hospital_id),
        sql_func.date(Appointment.appointment_date) >= month_start,
        Appointment.payment_status.in_(('paid', 'partial'))
    ).all()
    revenue_this_month = sum(_svc_pay.effective_paid(_svc_pay.APPOINTMENT, a) for a in month_appointments)

    # Doctor performance today
    doctor_stats = {}
    for a in today_appointments:
        doc_name = f"Dr. {a.doctor.first_name} {a.doctor.last_name}" if a.doctor else "Unknown"
        if doc_name not in doctor_stats:
            doctor_stats[doc_name] = {"appointments": 0, "completed": 0, "revenue": 0, "specialization": getattr(a.doctor, 'specialization', '') or ''}
        doctor_stats[doc_name]["appointments"] += 1
        if a.status == 'completed':
            doctor_stats[doc_name]["completed"] += 1
        if a.payment_status in ('paid', 'partial'):
            doctor_stats[doc_name]["revenue"] += _svc_pay.effective_paid(_svc_pay.APPOINTMENT, a)

    # --- Lab Stats ---
    lab_orders_today = db.query(sql_func.count(PatientLabOrder.id)).filter(
        PatientLabOrder.patient.has(hospital_id=hospital_id),
        sql_func.date(PatientLabOrder.order_date) == today
    ).scalar() or 0

    lab_pending = db.query(sql_func.count(PatientLabOrder.id)).filter(
        PatientLabOrder.patient.has(hospital_id=hospital_id),
        PatientLabOrder.status.in_(["ordered", "collected", "processing"])
    ).scalar() or 0

    lab_completed_today = db.query(sql_func.count(PatientLabOrder.id)).filter(
        PatientLabOrder.patient.has(hospital_id=hospital_id),
        PatientLabOrder.status == "completed",
        sql_func.date(PatientLabOrder.completion_date) == today
    ).scalar() or 0

    _lab_month = db.query(PatientLabOrder).filter(
        PatientLabOrder.patient.has(hospital_id=hospital_id),
        PatientLabOrder.payment_status.in_(("paid", "partial")),
        sql_func.date(PatientLabOrder.payment_date) >= month_start
    ).all()
    lab_revenue_month = round(sum(_svc_pay.effective_paid(_svc_pay.LAB_ORDER, o) for o in _lab_month), 2)
    lab_revenue_today = round(sum(
        _svc_pay.effective_paid(_svc_pay.LAB_ORDER, o) for o in _lab_month
        if o.payment_date and o.payment_date.date() == today
    ), 2)

    # --- Consultation Stats ---
    consultations_today = db.query(sql_func.count(Consultation.id)).join(
        User, Consultation.doctor_id == User.id
    ).filter(
        User.hospital_id == hospital_id,
        sql_func.date(Consultation.consultation_date) == today
    ).scalar() or 0

    # --- Staff Stats ---
    total_doctors = db.query(sql_func.count(User.id)).filter(
        User.hospital_id == hospital_id, User.role.has(name="doctor"), User.is_active == True
    ).scalar() or 0

    total_staff = db.query(sql_func.count(User.id)).filter(
        User.hospital_id == hospital_id, User.is_active == True
    ).scalar() or 0

    # --- Recent appointments (last 5 completed) ---
    recent_appointments = db.query(Appointment).filter(
        Appointment.doctor.has(hospital_id=hospital_id),
        Appointment.status == "completed",
    ).options(
        joinedload(Appointment.patient), joinedload(Appointment.doctor)
    ).order_by(Appointment.updated_at.desc()).limit(5).all()

    recent_activity = []
    for a in recent_appointments:
        recent_activity.append({
            "type": "appointment",
            "patient": f"{a.patient.first_name} {a.patient.last_name}" if a.patient else "Unknown",
            "doctor": f"Dr. {a.doctor.first_name} {a.doctor.last_name}" if a.doctor else "Unknown",
            "status": a.status,
            "time": a.updated_at.isoformat() if a.updated_at else a.created_at.isoformat(),
            "amount": a.final_amount or 0,
        })

    # --- Pending lab orders (last 5) ---
    pending_labs = db.query(PatientLabOrder).options(
        joinedload(PatientLabOrder.patient), joinedload(PatientLabOrder.test)
    ).filter(
        PatientLabOrder.patient.has(hospital_id=hospital_id),
        PatientLabOrder.status.in_(["ordered", "collected", "processing"])
    ).order_by(PatientLabOrder.order_date.desc()).limit(5).all()

    pending_lab_list = []
    for lo in pending_labs:
        pending_lab_list.append({
            "order_number": lo.order_number,
            "patient": f"{lo.patient.first_name} {lo.patient.last_name}" if lo.patient else "Unknown",
            "test": lo.test.name if lo.test else "Unknown",
            "status": lo.status,
            "payment_status": lo.payment_status,
            "ordered_at": lo.order_date.isoformat() if lo.order_date else "",
        })

    # --- Weekly trend (appointments per day for last 7 days) ---
    # One grouped query for the 7 days instead of one COUNT per day.
    trend_start = today - timedelta(days=6)
    _day = sql_func.date(Appointment.appointment_date)
    trend_counts = {
        str(day): n for day, n in db.query(_day, sql_func.count(Appointment.id)).filter(
            Appointment.doctor.has(hospital_id=hospital_id),
            _day >= trend_start,
            _day <= today,
        ).group_by(_day).all()
    }
    weekly_trend = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        count = trend_counts.get(d.isoformat(), 0)
        weekly_trend.append({"date": d.isoformat(), "day": d.strftime("%a"), "count": count})

    return {
        "patients": {
            "total": total_patients,
            "new_today": new_patients_today,
            "new_this_month": new_patients_this_month,
        },
        "appointments": {
            "total_today": total_today,
            "by_status": appt_by_status,
            "consultations_today": consultations_today,
        },
        "revenue": {
            "today": revenue_today,
            "today_pending": revenue_pending,
            "this_month": revenue_this_month,
            "lab_today": float(lab_revenue_today),
            "lab_this_month": float(lab_revenue_month),
        },
        "lab": {
            "orders_today": lab_orders_today,
            "pending": lab_pending,
            "completed_today": lab_completed_today,
        },
        "staff": {
            "total_doctors": total_doctors,
            "total_staff": total_staff,
        },
        "doctor_performance": [
            {"name": name, **stats} for name, stats in doctor_stats.items()
        ],
        "recent_activity": recent_activity,
        "pending_labs": pending_lab_list,
        "weekly_trend": weekly_trend,
    }


class CancelBillRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)


_LEDGER_CANCEL_TYPES = frozenset({
    "day_care", "consolidated", "catch_up", "canteen", "physiotherapy", "art",
    "pharmacy", "consultation", "misc", "procedure",
})


def _cancel_ledger_bill(
    db: Session,
    *,
    bill: Bill,
    reason: str,
    user: User,
) -> str:
    """Soft-cancel a Bill-table invoice and release linked source rows.

    Blocks when payments have been recorded (refund / credit-note first),
    matching admission-bill cancel policy.
    """
    if bill.bill_type == "credit_note":
        raise HTTPException(status_code=400, detail="Credit notes cannot be cancelled")
    if bill.status == "cancelled":
        raise HTTPException(status_code=400, detail="Bill is already cancelled")

    paid = sum(float(p.amount_paid or 0) for p in (bill.payments or []))
    if paid > 0:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "bill_has_payments",
                "message": "Cannot cancel a bill with recorded payments. Issue a refund or credit note first.",
                "amount_paid": round(paid, 2),
            },
        )

    if bill.bill_type == "admission":
        raise HTTPException(
            status_code=400,
            detail="Cancel admission bills via the inpatient admission bill cancel endpoint",
        )

    # Consolidated: restore source consult / lab rows so they can be re-billed.
    if bill.bill_type == "consolidated":
        items = db.query(BillItem).filter(BillItem.bill_id == bill.id).all()
        for it in items:
            code = (it.item_code or "").strip()
            if code.startswith("APT-"):
                try:
                    aid = int(code.split("-", 1)[1])
                except (ValueError, IndexError):
                    continue
                apt = db.query(Appointment).filter(Appointment.id == aid).first()
                if apt and (apt.payment_status or "") == "consolidated":
                    apt.payment_status = "pending"
            elif code.startswith("LAB-"):
                try:
                    lid = int(code.split("-", 1)[1])
                except (ValueError, IndexError):
                    continue
                order = db.query(PatientLabOrder).filter(PatientLabOrder.id == lid).first()
                if order and (order.payment_status or "") == "consolidated":
                    order.payment_status = "pending"

    # Physiotherapy: clear bill links; block package cancel if sessions used.
    if bill.bill_type == "physiotherapy":
        from app.models.physiotherapy import PhysioAppointment, PhysioPatientPackage

        pkgs = db.query(PhysioPatientPackage).filter(
            PhysioPatientPackage.bill_id == bill.id
        ).all()
        for pkg in pkgs:
            used = int(pkg.sessions_total or 0) - int(pkg.sessions_remaining or 0)
            if used > 0:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Cannot cancel — package '{pkg.name}' already used "
                        f"{used} session(s). Refund remaining sessions from Physiotherapy first."
                    ),
                )
            pkg.status = "refunded"
            pkg.bill_id = None

        db.query(PhysioAppointment).filter(
            PhysioAppointment.bill_id == bill.id
        ).update({PhysioAppointment.bill_id: None}, synchronize_session=False)

    # Canteen orders attached to this ledger bill become re-billable.
    if bill.bill_type in ("canteen", "catch_up"):
        try:
            from app.models.canteen import CanteenOrder
            db.query(CanteenOrder).filter(CanteenOrder.bill_id == bill.id).update(
                {CanteenOrder.billed: False, CanteenOrder.bill_id: None},
                synchronize_session=False,
            )
        except Exception:
            pass

    bill.status = "cancelled"
    cancel_note = (
        f"[CANCELLED by user {user.id} on {datetime.now().isoformat()}]: {reason}"
    )
    bill.notes = (bill.notes + "\n" if bill.notes else "") + cancel_note
    return f"Bill {bill.bill_number}"


def _cancel_lab_orders(orders, reason: str, user_id: int) -> str:
    """Mark one or more lab order payment rows as cancelled."""
    if not orders:
        raise HTTPException(status_code=404, detail="Lab order not found")
    if all((o.payment_status or "") == "cancelled" for o in orders):
        raise HTTPException(status_code=400, detail="Bill is already cancelled")
    now = datetime.now()
    for record in orders:
        if (record.payment_status or "") == "cancelled":
            continue
        record.payment_status = "cancelled"
        record.bill_cancelled_reason = reason
        record.bill_cancelled_by = user_id
        record.bill_cancelled_at = now
    if len(orders) == 1:
        return f"Lab order {orders[0].order_number}"
    gid = getattr(orders[0], "lab_bill_group_id", None) or orders[0].id
    return f"Lab bill group {gid} ({len(orders)} orders)"


@router.post("/billing/cancel/{bill_type}/{bill_id}")
async def cancel_bill(
    bill_type: str,
    bill_id: int,
    data: CancelBillRequest,
    lab_bill_group_id: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Cancel a bill across modules.

    Supports: consultation (appointment or CU ledger), lab (single or group),
    pharmacy ledger catch-up, physiotherapy, day_care, consolidated, canteen,
    catch_up. Pharmacy POS sales must be voided via ``/api/pharmacy/sales/{id}/void``
    (stock restore). Admission bills use the inpatient cancel endpoint.
    """
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin']):
        raise HTTPException(status_code=403, detail="Only admins can cancel bills")

    hospital_id = current_user.hospital_id
    label = None

    if bill_type == "consultation":
        # Catch-up / CU consultation bills live on the Bill table.
        bill = db.query(Bill).join(Patient, Bill.patient_id == Patient.id).filter(
            Bill.id == bill_id,
            Patient.hospital_id == hospital_id,
            Bill.bill_type == "consultation",
        ).first()
        if bill:
            label = _cancel_ledger_bill(db, bill=bill, reason=data.reason, user=current_user)
        else:
            record = db.query(Appointment).join(Patient).filter(
                Appointment.id == bill_id,
                Patient.hospital_id == hospital_id,
            ).first()
            if not record:
                raise HTTPException(status_code=404, detail="Appointment not found")
            if record.payment_status == "cancelled":
                raise HTTPException(status_code=400, detail="Bill is already cancelled")
            if (record.payment_status or "") == "consolidated":
                raise HTTPException(
                    status_code=400,
                    detail="This consultation is on a consolidated bill; cancel that bill instead",
                )
            record.payment_status = "cancelled"
            record.bill_cancelled_reason = data.reason
            record.bill_cancelled_by = current_user.id
            record.bill_cancelled_at = datetime.now()
            label = f"Appointment {record.appointment_number}"

    elif bill_type == "lab":
        if lab_bill_group_id:
            orders = db.query(PatientLabOrder).join(Patient).filter(
                PatientLabOrder.lab_bill_group_id == lab_bill_group_id,
                Patient.hospital_id == hospital_id,
            ).all()
            label = _cancel_lab_orders(orders, data.reason, current_user.id)
        else:
            record = db.query(PatientLabOrder).join(Patient).filter(
                PatientLabOrder.id == bill_id,
                Patient.hospital_id == hospital_id,
            ).first()
            if not record:
                raise HTTPException(status_code=404, detail="Lab order not found")
            if (record.payment_status or "") == "consolidated":
                raise HTTPException(
                    status_code=400,
                    detail="This lab bill is on a consolidated bill; cancel that bill instead",
                )
            # Prefer cancelling the whole bill group when present.
            gid = getattr(record, "lab_bill_group_id", None)
            if gid:
                orders = db.query(PatientLabOrder).join(Patient).filter(
                    PatientLabOrder.lab_bill_group_id == gid,
                    Patient.hospital_id == hospital_id,
                ).all()
                label = _cancel_lab_orders(orders, data.reason, current_user.id)
            else:
                label = _cancel_lab_orders([record], data.reason, current_user.id)

    elif bill_type == "pharmacy":
        # Catch-up / ledger pharmacy bills on Bill table; POS sales void elsewhere.
        bill = db.query(Bill).join(Patient, Bill.patient_id == Patient.id).filter(
            Bill.id == bill_id,
            Patient.hospital_id == hospital_id,
            Bill.bill_type.in_(("pharmacy", "catch_up")),
        ).first()
        if bill:
            label = _cancel_ledger_bill(db, bill=bill, reason=data.reason, user=current_user)
        else:
            sale = db.query(PharmacySale).filter(
                PharmacySale.id == bill_id,
                PharmacySale.hospital_id == hospital_id,
            ).first()
            if not sale:
                raise HTTPException(status_code=404, detail="Pharmacy bill not found")
            raise HTTPException(
                status_code=400,
                detail=(
                    "Pharmacy counter sales must be voided (not soft-cancelled) so stock "
                    "is restored. Use Cancel from Billing — the client calls the pharmacy void API."
                ),
            )

    elif bill_type in _LEDGER_CANCEL_TYPES or bill_type == "admission":
        bill = db.query(Bill).join(Patient, Bill.patient_id == Patient.id).filter(
            Bill.id == bill_id,
            Patient.hospital_id == hospital_id,
        ).first()
        if not bill:
            raise HTTPException(status_code=404, detail="Bill not found")
        label = _cancel_ledger_bill(db, bill=bill, reason=data.reason, user=current_user)

    else:
        raise HTTPException(
            status_code=400,
            detail=(
                "Invalid bill type. Use consultation, lab, pharmacy, physiotherapy, art, "
                "day_care, consolidated, catch_up, or canteen."
            ),
        )

    db.commit()

    try:
        from app.services.audit_service import log_action
        log_action(db, current_user, "cancel_bill", "billing", bill_type, bill_id,
            f"Cancelled bill for {label}: {data.reason}",
            details={
                "bill_type": bill_type,
                "bill_id": bill_id,
                "reason": data.reason,
                "lab_bill_group_id": lab_bill_group_id,
            })
    except Exception:
        pass

    return {"message": f"Bill cancelled: {label}"}


def _hard_delete_bill_row(db: Session, bill: Bill) -> None:
    """Permanently remove a Bill and its dependent payment / item / split rows."""
    from app.models.inpatient import BillSplit

    # Delete credit notes that reference this bill first.
    for child in db.query(Bill).filter(Bill.parent_bill_id == bill.id).all():
        _hard_delete_bill_row(db, child)

    db.query(Payment).filter(Payment.bill_id == bill.id).delete(synchronize_session=False)
    db.query(BillItem).filter(BillItem.bill_id == bill.id).delete(synchronize_session=False)
    db.query(BillSplit).filter(BillSplit.bill_id == bill.id).delete(synchronize_session=False)
    db.delete(bill)


@router.delete("/billing/{bill_type}/{bill_id}")
async def delete_cancelled_bill(
    bill_type: str,
    bill_id: int,
    lab_bill_group_id: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Permanently remove a cancelled (or voided) bill from the billing ledger.

    Consultation / lab rows are soft-purged (``payment_status='deleted'``) so
    clinical history is preserved. Pharmacy voided sales and cancelled Bill
    table rows (day-care, consolidated, admission, catch-up, etc.) are hard
    deleted. Only admins may purge.
    """
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin']):
        raise HTTPException(status_code=403, detail="Only admins can delete cancelled bills")

    hospital_id = current_user.hospital_id
    label = None

    if bill_type == "consultation":
        # Catch-up consultation bills (CU-*) live on the Bill table; normal
        # OPD consults are Appointment payment rows.
        bill = db.query(Bill).join(Patient, Bill.patient_id == Patient.id).filter(
            Bill.id == bill_id,
            Patient.hospital_id == hospital_id,
            Bill.bill_type == "consultation",
        ).first()
        if bill:
            if bill.status != "cancelled":
                raise HTTPException(status_code=400, detail="Only cancelled bills can be deleted")
            label = f"Bill {bill.bill_number}"
            _hard_delete_bill_row(db, bill)
        else:
            record = db.query(Appointment).join(Patient).filter(
                Appointment.id == bill_id,
                Patient.hospital_id == hospital_id,
            ).first()
            if not record:
                raise HTTPException(status_code=404, detail="Appointment bill not found")
            if record.payment_status != "cancelled":
                raise HTTPException(status_code=400, detail="Only cancelled bills can be deleted")
            label = f"Appointment {record.appointment_number}"
            record.payment_status = "deleted"

    elif bill_type == "lab":
        if lab_bill_group_id:
            orders = db.query(PatientLabOrder).join(Patient).filter(
                PatientLabOrder.lab_bill_group_id == lab_bill_group_id,
                Patient.hospital_id == hospital_id,
            ).all()
            if not orders:
                raise HTTPException(status_code=404, detail="Lab bill group not found")
            if any((o.payment_status or "") != "cancelled" for o in orders):
                raise HTTPException(status_code=400, detail="Only cancelled bills can be deleted")
            for o in orders:
                o.payment_status = "deleted"
            label = f"Lab bill group {lab_bill_group_id}"
        else:
            record = db.query(PatientLabOrder).join(Patient).filter(
                PatientLabOrder.id == bill_id,
                Patient.hospital_id == hospital_id,
            ).first()
            if not record:
                raise HTTPException(status_code=404, detail="Lab order bill not found")
            if record.payment_status != "cancelled":
                raise HTTPException(status_code=400, detail="Only cancelled bills can be deleted")
            label = f"Lab order {record.order_number}"
            record.payment_status = "deleted"

    elif bill_type == "pharmacy":
        # Catch-up / ledger pharmacy bills live on the Bill table; counter
        # sales live on PharmacySale. Prefer the Bill row when present.
        bill = db.query(Bill).join(Patient, Bill.patient_id == Patient.id).filter(
            Bill.id == bill_id,
            Patient.hospital_id == hospital_id,
            Bill.bill_type.in_(("pharmacy", "catch_up")),
        ).first()
        if bill:
            if bill.status != "cancelled":
                raise HTTPException(status_code=400, detail="Only cancelled bills can be deleted")
            label = f"Bill {bill.bill_number}"
            _hard_delete_bill_row(db, bill)
        else:
            sale = db.query(PharmacySale).filter(
                PharmacySale.id == bill_id,
                PharmacySale.hospital_id == hospital_id,
            ).first()
            if not sale:
                raise HTTPException(status_code=404, detail="Pharmacy sale not found")
            if sale.status != "voided":
                raise HTTPException(status_code=400, detail="Only voided / cancelled pharmacy bills can be deleted")
            label = f"Pharmacy sale {sale.sale_number}"
            # Soft-purge so any sale-return FK rows stay valid.
            sale.status = "deleted"

    elif bill_type in ("day_care", "consolidated", "admission", "catch_up", "canteen", "consultation_ledger", "physiotherapy", "art"):
        mapped_type = "consultation" if bill_type == "consultation_ledger" else bill_type
        bill = db.query(Bill).join(Patient, Bill.patient_id == Patient.id).filter(
            Bill.id == bill_id,
            Patient.hospital_id == hospital_id,
            Bill.bill_type == mapped_type,
        ).first()
        if not bill:
            # Catch-up pharmacy/canteen/misc may arrive with their real bill_type.
            bill = db.query(Bill).join(Patient, Bill.patient_id == Patient.id).filter(
                Bill.id == bill_id,
                Patient.hospital_id == hospital_id,
            ).first()
        if not bill:
            raise HTTPException(status_code=404, detail="Bill not found")
        if bill.status != "cancelled":
            raise HTTPException(status_code=400, detail="Only cancelled bills can be deleted")
        label = f"Bill {bill.bill_number}"
        _hard_delete_bill_row(db, bill)

    else:
        raise HTTPException(
            status_code=400,
            detail="Invalid bill type. Use consultation, lab, pharmacy, day_care, consolidated, admission, or catch_up.",
        )

    db.commit()

    try:
        from app.services.audit_service import log_action
        log_action(
            db, current_user, "delete_cancelled_bill", "billing", bill_type, bill_id,
            f"Deleted cancelled bill {label}",
            details={"bill_type": bill_type, "bill_id": bill_id, "lab_bill_group_id": lab_bill_group_id},
        )
    except Exception:
        pass

    return {"message": f"Cancelled bill deleted: {label}"}


def _methods_from_payments(payments) -> str:
    """Comma-separated tender names on a bill, in the order they were taken."""
    seen = []
    for payment in payments or []:
        if abs(float(payment.amount_paid or 0)) < 0.005:
            continue
        name = (payment.payment_method_name or "cash").strip().lower()
        if name in ("credit_note", "scheme_approval"):
            continue
        if name not in seen:
            seen.append(name)
    return ", ".join(seen)


def _admission_tender_label(deposit_children, split_received: float) -> str:
    """Tenders on an admission: deposits, plus insurance when a payer split was received."""
    seen = []
    for deposit in deposit_children or []:
        name = (deposit.get("method") or "cash").strip().lower()
        if name in ("scheme_approval", "") or name in seen:
            continue
        seen.append(name)
    if float(split_received or 0) > 0.01 and "insurance" not in seen:
        seen.append("insurance")
    return ", ".join(seen)


@router.get("/billing")
async def get_all_bills(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    patient_search: Optional[str] = None,
    bill_type: Optional[str] = None,
    payment_status: Optional[str] = None,
    doctor_id: Optional[int] = None,
    referred_by: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Centralised billing view — consultation, lab, pharmacy, and admission bills."""
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin', 'receptionist', 'billing_admin']):
        raise HTTPException(status_code=403, detail="Not authorized")

    hospital_id = current_user.hospital_id
    today = date.today()
    d_from = date_from or today.isoformat()
    d_to = date_to or today.isoformat()

    bills = []

    # Request-local lookup caches. Rows are bulk-loaded per section with one
    # IN query instead of one query per bill row (N+1).
    _row_cache: dict = {User: {}, Patient: {}, LabTest: {}, LabTestPackage: {}, Admission: {}}

    def _prefetch(model, ids):
        cache = _row_cache[model]
        missing = list({i for i in ids if i and i not in cache})
        for i in range(0, len(missing), 500):
            chunk = missing[i:i + 500]
            for row in db.query(model).filter(model.id.in_(chunk)).all():
                cache[row.id] = row
            for mid in chunk:
                cache.setdefault(mid, None)

    def _get(model, row_id):
        if not row_id:
            return None
        if row_id not in _row_cache[model]:
            _prefetch(model, [row_id])
        return _row_cache[model][row_id]

    def _items_by_bill(bill_ids) -> dict:
        out: dict = {}
        ids = list({b for b in bill_ids if b})
        for i in range(0, len(ids), 500):
            for it in (
                db.query(BillItem)
                .filter(BillItem.bill_id.in_(ids[i:i + 500]))
                .order_by(BillItem.id)
                .all()
            ):
                out.setdefault(it.bill_id, []).append(it)
        return out

    # --- Appointment bills ---
    # Sources rolled into a consolidated bill stay on the appointment row with
    # payment_status='consolidated'; hide them so the CB-* row is the only
    # ledger entry for those charges.
    apt_query = db.query(Appointment).join(Patient).filter(
        Patient.hospital_id == hospital_id,
        sql_func.date(Appointment.created_at) >= d_from,
        sql_func.date(Appointment.created_at) <= d_to,
        Appointment.payment_status != "consolidated",
        Appointment.payment_status != "deleted",
    )
    if payment_status:
        apt_query = apt_query.filter(Appointment.payment_status == payment_status)
    if patient_search:
        q = f"%{patient_search}%"
        apt_query = apt_query.filter(
            (Patient.first_name.ilike(q)) | (Patient.last_name.ilike(q)) | (Patient.primary_phone.ilike(q))
        )
    if bill_type and bill_type not in ('appointment', 'consultation'):
        apt_query = apt_query.filter(False)  # skip
    if doctor_id:
        apt_query = apt_query.filter(Appointment.doctor_id == doctor_id)
    if referred_by:
        apt_query = apt_query.filter(Appointment.referred_by.ilike(f"%{referred_by}%"))

    apt_rows = apt_query.options(joinedload(Appointment.patient)).order_by(Appointment.created_at.desc()).all()
    # Catch-up consultations also create a Bill (CU-CONS-*); show that ledger
    # row instead so Service Date drives the dashboard date. One query for all
    # appointments instead of one per row.
    apt_ids = [a.id for a in apt_rows]
    cu_apt_ids = set()
    for i in range(0, len(apt_ids), 500):
        cu_apt_ids.update(
            r[0] for r in db.query(Bill.reference_id).filter(
                Bill.bill_type == "consultation",
                Bill.reference_id.in_(apt_ids[i:i + 500]),
                Bill.bill_number.like("CU-%"),
            ).all()
        )
    _prefetch(User, [a.doctor_id for a in apt_rows] + [getattr(a, 'bill_cancelled_by', None) for a in apt_rows])
    for apt in apt_rows:
        if apt.id in cu_apt_ids:
            continue
        p = apt.patient
        doctor = _get(User, apt.doctor_id) if apt.doctor_id else None
        cancelled_by_user = _get(User, apt.bill_cancelled_by) if getattr(apt, 'bill_cancelled_by', None) else None
        bills.append({
            "id": f"APT-{apt.id}",
            "bill_id": apt.id,
            "type": "consultation",
            "date": apt.created_at.isoformat() if apt.created_at else "",
            "patient_name": f"{p.first_name} {p.last_name}" if p else "Unknown",
            "patient_phone": p.primary_phone if p else "",
            "patient_id": p.patient_id if p else "",
            "_doctor_id": apt.doctor_id,
            "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else "",
            "reference": apt.appointment_number,
            "items": f"Consultation{' + Registration' if apt.registration_fee else ''}",
            "subtotal": (apt.consultation_fee or 0) + (apt.registration_fee or 0),
            "discount": apt.discount_amount or 0,
            "amount": apt.final_amount or 0,
            "amount_paid": _svc_pay.effective_paid(_svc_pay.APPOINTMENT, apt),
            "balance_due": _svc_pay.balance_due(_svc_pay.APPOINTMENT, apt),
            "payment_status": apt.payment_status or "pending",
            "payment_method": apt.payment_method or "",
            "referred_by": apt.referred_by or "",
            "cancel_reason": getattr(apt, 'bill_cancelled_reason', None) or "",
            "cancelled_by": f"{cancelled_by_user.first_name} {cancelled_by_user.last_name}" if cancelled_by_user else "",
            "cancelled_at": apt.bill_cancelled_at.isoformat() if getattr(apt, 'bill_cancelled_at', None) else "",
        })

    # --- Lab order bills (OPD only) ---
    # Inpatient lab orders are charged on the admission bill; consolidated
    # sources are represented by the CB-* row. Exclude both so the Lab tab
    # does not double-list the same charge.
    lab_query = db.query(PatientLabOrder).join(Patient).filter(
        Patient.hospital_id == hospital_id,
        sql_func.date(PatientLabOrder.order_date) >= d_from,
        sql_func.date(PatientLabOrder.order_date) <= d_to,
        PatientLabOrder.admission_id.is_(None),
        PatientLabOrder.payment_status != "consolidated",
        PatientLabOrder.payment_status != "deleted",
        PatientLabOrder.payment_status != "partner_settled",
    )
    from sqlalchemy import or_ as _or
    lab_query = lab_query.filter(_or(
        PatientLabOrder.bill_to.is_(None),
        PatientLabOrder.bill_to == "patient",
    ))
    if patient_search:
        q = f"%{patient_search}%"
        lab_query = lab_query.filter(
            (Patient.first_name.ilike(q)) | (Patient.last_name.ilike(q)) | (Patient.primary_phone.ilike(q))
        )
    if bill_type and bill_type != 'lab':
        lab_query = lab_query.filter(False)
    if doctor_id:
        lab_query = lab_query.filter(PatientLabOrder.doctor_id == doctor_id)
    if referred_by:
        lab_query = lab_query.filter(PatientLabOrder.referred_by.ilike(f"%{referred_by}%"))

    # Coalesce lab orders by lab_bill_group_id so each real bill renders as
    # ONE row. Orders with no group (legacy rows from before the grouping
    # columns existed) keep the historical one-row-per-test behavior.
    lab_orders_all = lab_query.order_by(PatientLabOrder.order_date.desc()).all()
    _prefetch(Patient, [o.patient_id for o in lab_orders_all])
    _prefetch(User, [o.doctor_id for o in lab_orders_all] + [getattr(o, 'bill_cancelled_by', None) for o in lab_orders_all])
    _prefetch(LabTest, [o.test_id for o in lab_orders_all])
    _prefetch(LabTestPackage, [o.package_id for o in lab_orders_all])
    grouped: dict = {}
    ungrouped: list = []
    for lo in lab_orders_all:
        gid = getattr(lo, "lab_bill_group_id", None)
        if gid:
            grouped.setdefault(gid, []).append(lo)
        else:
            ungrouped.append(lo)

    def _row_for_group(group_orders):
        first = group_orders[0]
        p = _get(Patient, first.patient_id)
        lab_doctor = _get(User, first.doctor_id) if first.doctor_id else None
        lab_cancelled_by = _get(User, first.bill_cancelled_by) if getattr(first, 'bill_cancelled_by', None) else None
        # Description: package name if all orders share the same package,
        # otherwise a comma-joined list of test names (truncated).
        pkg_ids = {o.package_id for o in group_orders if o.package_id}
        items_text = ""
        if len(pkg_ids) == 1 and None not in pkg_ids:
            pkg_obj = _get(LabTestPackage, first.package_id)
            if pkg_obj:
                items_text = f"{pkg_obj.name} (Package, {len(group_orders)} test{'s' if len(group_orders) > 1 else ''})"
        if not items_text:
            test_names = []
            for o in group_orders[:3]:
                t = _get(LabTest, o.test_id)
                if t:
                    test_names.append(t.name)
            items_text = ", ".join(test_names)
            if len(group_orders) > 3:
                items_text += f" +{len(group_orders) - 3} more"
        # Subtotal/amount: package mode shows package_price; otherwise sum.
        subtotal = sum((o.amount or 0) for o in group_orders)
        discount = round(sum((o.discount_amount or 0) for o in group_orders), 2)
        amount = round(subtotal - discount, 2)
        # Status: paid only if every order in the group is paid; cancelled
        # if every order is cancelled; otherwise driven by money collected.
        statuses = {o.payment_status for o in group_orders}
        g_paid = round(sum(_svc_pay.effective_paid(_svc_pay.LAB_ORDER, o) for o in group_orders), 2)
        g_due = round(sum(_svc_pay.balance_due(_svc_pay.LAB_ORDER, o) for o in group_orders), 2)
        if statuses == {"paid"}:
            payment_status = "paid"
        elif statuses == {"cancelled"}:
            payment_status = "cancelled"
        elif g_due <= _svc_pay.EPS and statuses & {"paid", "partial"}:
            payment_status = "paid"
        elif g_paid > _svc_pay.EPS:
            payment_status = "partial"
        elif "pending" in statuses:
            payment_status = "pending"
        else:
            payment_status = "partial"
        # Reference / source label.
        source = "Package" if any(o.package_id for o in group_orders) else (
            "Appointment" if any(o.appointment_id for o in group_orders) else "Direct"
        )
        return {
            "id": f"LBG-{first.lab_bill_group_id}",
            "bill_id": first.id,
            "lab_bill_group_id": first.lab_bill_group_id,
            "type": "lab",
            "date": first.order_date.isoformat() if first.order_date else "",
            "patient_name": f"{p.first_name} {p.last_name}" if p else "Unknown",
            "patient_phone": p.primary_phone if p else "",
            "patient_id": p.patient_id if p else "",
            "_doctor_id": first.doctor_id,
            "doctor_name": f"Dr. {lab_doctor.first_name} {lab_doctor.last_name}" if lab_doctor else "",
            "reference": first.lab_bill_number or first.order_number,
            "items": f"{items_text} ({source})",
            "subtotal": subtotal,
            "discount": discount,
            "amount": amount,
            "amount_paid": g_paid,
            "balance_due": g_due,
            "payment_status": payment_status,
            "payment_method": first.payment_method or "",
            "referred_by": first.referred_by or "",
            "cancel_reason": getattr(first, 'bill_cancelled_reason', None) or "",
            "cancelled_by": f"{lab_cancelled_by.first_name} {lab_cancelled_by.last_name}" if lab_cancelled_by else "",
            "cancelled_at": first.bill_cancelled_at.isoformat() if getattr(first, 'bill_cancelled_at', None) else "",
        }

    for gid, group_orders in grouped.items():
        _grow = _row_for_group(group_orders)
        if payment_status and _grow["payment_status"] != payment_status:
            continue
        bills.append(_grow)

    # Backward-compat: legacy ungrouped orders still surface as one row each.
    for lo in ungrouped:
        if payment_status and (lo.payment_status or "pending") != payment_status:
            continue
        p = _get(Patient, lo.patient_id)
        test = _get(LabTest, lo.test_id)
        lab_doctor = _get(User, lo.doctor_id) if lo.doctor_id else None
        lab_cancelled_by = _get(User, lo.bill_cancelled_by) if getattr(lo, 'bill_cancelled_by', None) else None
        source = "Package" if lo.package_id else "Appointment" if lo.appointment_id else "Direct"
        bills.append({
            "id": f"LAB-{lo.id}",
            "bill_id": lo.id,
            "lab_bill_group_id": None,
            "type": "lab",
            "date": lo.order_date.isoformat() if lo.order_date else "",
            "patient_name": f"{p.first_name} {p.last_name}" if p else "Unknown",
            "patient_phone": p.primary_phone if p else "",
            "patient_id": p.patient_id if p else "",
            "_doctor_id": lo.doctor_id,
            "doctor_name": f"Dr. {lab_doctor.first_name} {lab_doctor.last_name}" if lab_doctor else "",
            "reference": lo.order_number,
            "items": f"{test.name if test else 'Lab Test'} ({source})",
            "subtotal": lo.amount or 0,
            "discount": lo.discount_amount or 0,
            "amount": _svc_pay.total_for(_svc_pay.LAB_ORDER, lo),
            "amount_paid": _svc_pay.effective_paid(_svc_pay.LAB_ORDER, lo),
            "balance_due": _svc_pay.balance_due(_svc_pay.LAB_ORDER, lo),
            "payment_status": lo.payment_status or "pending",
            "payment_method": lo.payment_method or "",
            "referred_by": lo.referred_by or "",
            "cancel_reason": getattr(lo, 'bill_cancelled_reason', None) or "",
            "cancelled_by": f"{lab_cancelled_by.first_name} {lab_cancelled_by.last_name}" if lab_cancelled_by else "",
            "cancelled_at": lo.bill_cancelled_at.isoformat() if getattr(lo, 'bill_cancelled_at', None) else "",
        })

    # --- Pharmacy counter sales ---
    # Deferred inpatient sales are consumed by admission bills and must not be
    # listed separately here, otherwise the same medicines are double-counted.
    # Pharmacy stores patient/doctor details as sale-time free text, so the
    # ID-based doctor and referral filters intentionally exclude these rows.
    if bill_type in (None, 'pharmacy') and not doctor_id and not referred_by:
        pharmacy_query = db.query(PharmacySale).filter(
            PharmacySale.hospital_id == hospital_id,
            PharmacySale.billing_mode == "cash_at_pharmacy",
            PharmacySale.status != "deleted",
            sql_func.date(PharmacySale.sale_date) >= d_from,
            sql_func.date(PharmacySale.sale_date) <= d_to,
        )
        if patient_search:
            q = f"%{patient_search}%"
            pharmacy_query = pharmacy_query.filter(
                (PharmacySale.patient_name.ilike(q))
                | (PharmacySale.patient_phone.ilike(q))
                | (PharmacySale.patient_ip_id.ilike(q))
            )
        if payment_status:
            if payment_status == "cancelled":
                pharmacy_query = pharmacy_query.filter(PharmacySale.status == "voided")
            elif payment_status in ("paid", "pending", "partial"):
                pharmacy_query = pharmacy_query.filter(PharmacySale.status == "completed")
            else:
                pharmacy_query = pharmacy_query.filter(False)

        from app.models.pharmacy import PharmacySaleItem
        for sale in pharmacy_query.options(
            selectinload(PharmacySale.items).joinedload(PharmacySaleItem.medicine)
        ).order_by(PharmacySale.sale_date.desc()).all():
            medicine_names = [
                item.medicine.name
                for item in sale.items[:3]
                if item.medicine and item.medicine.name
            ]
            items_text = ", ".join(medicine_names)
            if len(sale.items) > 3:
                items_text += f" +{len(sale.items) - 3} more"
            sale_status = _svc_pay.payment_state(_svc_pay.PHARMACY_SALE, sale)
            if payment_status and sale_status != payment_status:
                continue
            bills.append({
                "id": f"PHARM-{sale.id}",
                "bill_id": sale.id,
                "type": "pharmacy",
                "date": sale.sale_date.isoformat() if sale.sale_date else "",
                "patient_name": sale.patient_name or "Walk-in customer",
                "patient_phone": sale.patient_phone or "",
                "patient_id": sale.patient_ip_id or "",
                "_doctor_id": None,
                "doctor_name": sale.doctor_name or "",
                "reference": sale.sale_number,
                "items": items_text or "Pharmacy medicines",
                "subtotal": float(sale.subtotal or 0),
                "discount": float(sale.discount_total or 0),
                "amount": float(sale.grand_total or 0),
                "amount_paid": _svc_pay.effective_paid(_svc_pay.PHARMACY_SALE, sale),
                "balance_due": _svc_pay.balance_due(_svc_pay.PHARMACY_SALE, sale),
                "payment_status": sale_status,
                "payment_method": sale.payment_type or "",
                "referred_by": "",
                "cancel_reason": sale.void_reason or "",
                "cancelled_by": "",
                "cancelled_at": sale.voided_at.isoformat() if sale.voided_at else "",
            })

    # --- Canteen counter sales (not already represented by a catch-up bill) ---
    if bill_type in (None, 'canteen') and not doctor_id and not referred_by:
        from app.models.canteen import CanteenSale
        linked_canteen = {
            row[0]
            for row in db.query(Bill.reference_id).filter(
                Bill.hospital_id == hospital_id,
                Bill.bill_type == "canteen",
                Bill.reference_id.isnot(None),
            ).all()
        }
        canteen_query = db.query(CanteenSale).filter(
            CanteenSale.hospital_id == hospital_id,
            CanteenSale.status == "completed",
            sql_func.date(CanteenSale.sale_date) >= d_from,
            sql_func.date(CanteenSale.sale_date) <= d_to,
        )
        if patient_search:
            q = f"%{patient_search}%"
            canteen_query = canteen_query.filter(
                (CanteenSale.customer_name.ilike(q)) | (CanteenSale.customer_phone.ilike(q))
            )
        for sale in canteen_query.options(
            selectinload(CanteenSale.items)
        ).order_by(CanteenSale.sale_date.desc()).all():
            if sale.id in linked_canteen:
                continue
            can_status = _svc_pay.payment_state(_svc_pay.CANTEEN_SALE, sale)
            if payment_status and can_status != payment_status:
                continue
            item_names = [item.item_name for item in (sale.items or [])[:3] if item.item_name]
            items_text = ", ".join(item_names)
            if len(sale.items or []) > 3:
                items_text += f" +{len(sale.items) - 3} more"
            bills.append({
                "id": f"CAN-{sale.id}",
                "bill_id": sale.id,
                "type": "canteen",
                "date": sale.sale_date.isoformat() if sale.sale_date else "",
                "patient_name": sale.customer_name or "Walk-in",
                "patient_phone": sale.customer_phone or "",
                "patient_id": "",
                "_doctor_id": None,
                "doctor_name": "",
                "reference": sale.sale_number,
                "items": items_text or "Canteen sale",
                "subtotal": float(sale.subtotal or 0),
                "discount": float(sale.discount_amount or 0),
                "amount": float(sale.grand_total or 0),
                "amount_paid": _svc_pay.effective_paid(_svc_pay.CANTEEN_SALE, sale),
                "balance_due": _svc_pay.balance_due(_svc_pay.CANTEEN_SALE, sale),
                "payment_status": can_status,
                "payment_method": sale.payment_type or "cash",
                "referred_by": "",
                "cancel_reason": "",
                "cancelled_by": "",
                "cancelled_at": "",
            })

    # --- Admission (inpatient) bills — one summary row per admission ---
    # Each admission is represented by a single row whose amount = total of all
    # non-cancelled bills for that admission (no double-counting across interim
    # and final bills). Deposits/refunds appear as inline child rows beneath it.
    if bill_type in (None, 'admission', 'inpatient', 'deposit'):
        from app.models.inpatient import AdmissionDeposit

        # Gather all admission bills in the date window (any subtype).
        adm_bill_q = db.query(Bill).join(Patient, Bill.patient_id == Patient.id).filter(
            Patient.hospital_id == hospital_id,
            Bill.bill_type == "admission",
            sql_func.date(Bill.bill_date) >= d_from,
            sql_func.date(Bill.bill_date) <= d_to,
        )
        # Also gather admissions with deposits in the date window so deposit-only
        # admissions (no bill yet) still surface when filter is 'deposit'.
        dep_adm_ids_q = db.query(AdmissionDeposit.admission_id).join(
            Admission, Admission.id == AdmissionDeposit.admission_id
        ).join(Patient, Patient.id == Admission.patient_id).filter(
            Patient.hospital_id == hospital_id,
            sql_func.date(AdmissionDeposit.received_at) >= d_from,
            sql_func.date(AdmissionDeposit.received_at) <= d_to,
        )
        if patient_search:
            q = f"%{patient_search}%"
            adm_bill_q = adm_bill_q.filter(
                (Patient.first_name.ilike(q)) | (Patient.last_name.ilike(q)) | (Patient.primary_phone.ilike(q))
            )
            dep_adm_ids_q = dep_adm_ids_q.filter(
                (Patient.first_name.ilike(q)) | (Patient.last_name.ilike(q)) | (Patient.primary_phone.ilike(q))
            )

        # Group bills by admission_id.
        adm_bills_by_adm: dict = {}
        for b in adm_bill_q.options(selectinload(Bill.payments), selectinload(Bill.splits)).all():
            adm_bills_by_adm.setdefault(b.reference_id, []).append(b)

        # Union of admission IDs from bills and from deposits.
        adm_ids_from_bills = set(adm_bills_by_adm.keys())
        adm_ids_from_deps = {row[0] for row in dep_adm_ids_q.all()}
        all_adm_ids = adm_ids_from_bills | adm_ids_from_deps

        # Bulk-load admissions, patients, doctors, representative-bill items
        # and deposits once instead of per admission.
        _prefetch(Admission, all_adm_ids)
        _adms = [a for a in (_row_cache[Admission].get(i) for i in all_adm_ids if i is not None) if a]
        _prefetch(Patient, [a.patient_id for a in _adms])
        _prefetch(User, [a.admitting_doctor_id for a in _adms])
        _adm_items = _items_by_bill(b.id for bl in adm_bills_by_adm.values() for b in bl)
        _deps_by_adm: dict = {}
        _dep_ids = [i for i in all_adm_ids if i is not None]
        for i in range(0, len(_dep_ids), 500):
            for d in db.query(AdmissionDeposit).filter(
                AdmissionDeposit.admission_id.in_(_dep_ids[i:i + 500]),
            ).order_by(AdmissionDeposit.received_at, AdmissionDeposit.id).all():
                _deps_by_adm.setdefault(d.admission_id, []).append(d)

        for adm_id in all_adm_ids:
            if adm_id is None:
                continue
            admission = _get(Admission, adm_id)
            if not admission:
                continue
            p = _get(Patient, admission.patient_id)
            admitting_doc = None
            if admission.admitting_doctor_id:
                admitting_doc = _get(User, admission.admitting_doctor_id)

            adm_bill_list = adm_bills_by_adm.get(adm_id, [])
            active_bills = [b for b in adm_bill_list if b.status != "cancelled"]
            final_bill = next((b for b in active_bills if b.bill_subtype == "final"), None)
            # Representative bill number: final bill if exists, else latest interim.
            rep_bill = final_bill or (sorted(active_bills, key=lambda b: b.id, reverse=True)[0] if active_bills else None)
            bill_subtype = "final" if final_bill else ("interim" if active_bills else "none")

            # Total charges: when a comprehensive final bill exists, its total
            # already includes prior interim charges — use it alone to avoid
            # double-counting (interim ₹X + final ₹X = ₹2X). Fall back to
            # summing all active bills when only interim bills exist.
            if final_bill:
                total_charges = float(final_bill.total_amount or 0)
            else:
                total_charges = sum(float(b.total_amount or 0) for b in active_bills)

            # Build items description from the representative bill's items.
            if rep_bill:
                items_list = _adm_items.get(rep_bill.id, [])
                items_text = ", ".join(it.item_name for it in items_list[:3])
                if len(items_list) > 3:
                    items_text += f" +{len(items_list) - 3} more"
                if not items_text:
                    items_text = "Admission charges"
            else:
                items_text = "Admission charges"

            # Deposits and refunds for this admission.
            dep_rows = _deps_by_adm.get(adm_id, [])
            net_deposits = sum(
                float(d.amount or 0) if d.deposit_type != "refund" else -abs(float(d.amount or 0))
                for d in dep_rows
            )

            # Same four numbers as the admission balance.
            from app.routes.inpatient import _admission_balance_summary
            summary = _admission_balance_summary(db, admission)
            total_charges = float(summary["charges"])
            net_deposits = float(summary["patient_deposits"])
            amount_paid = float(summary["amount_applied"])
            balance_due = round(max(0.0, float(summary["patient_due"])), 2)
            payer_share = float(summary["payer_share"])

            payments_sum = 0.0
            split_recv_sum = 0.0
            for b in active_bills:
                payments_sum += sum(float(p.amount_paid or 0) for p in (b.payments or []))
                for sp in (b.splits or []):
                    if (sp.payment_status or "") == "received":
                        split_recv_sum += float(sp.amount or 0)

            # Admission-level status — based on financial balance, not bill status.
            if total_charges <= 0 or balance_due <= 0:
                adm_status = "paid"
            elif amount_paid > 0:
                adm_status = "partial"
            else:
                adm_status = "pending"

            # Apply payment_status filter against the derived status.
            if payment_status and payment_status != adm_status:
                continue
            # Skip admission-only rows when filter is 'deposit' (deposits handle separately).
            if bill_type == 'deposit' and not dep_rows:
                continue

            # Representative date: final bill date, else latest active bill date, else admission date.
            rep_date = (
                (rep_bill.bill_date.isoformat() if rep_bill and rep_bill.bill_date else None)
                or (admission.admission_date.isoformat() if admission.admission_date else "")
            )

            deposit_children = []
            for d in dep_rows:
                deposit_children.append({
                    "deposit_number": d.deposit_number or "",
                    "date": d.received_at.isoformat() if d.received_at else "",
                    "deposit_type": d.deposit_type or "initial",
                    "amount": float(d.amount or 0),
                    "method": d.payment_method or "cash",
                    "reference": d.reference_number or "",
                })

            bills.append({
                "id": f"ADM-{adm_id}",
                "bill_id": rep_bill.id if rep_bill else None,
                "type": "admission",
                "bill_subtype": bill_subtype,
                "date": rep_date,
                "patient_name": f"{p.first_name} {p.last_name}" if p else "Unknown",
                "patient_phone": p.primary_phone if p else "",
                "patient_id": p.patient_id if p else "",
                "_doctor_id": admission.admitting_doctor_id,
                "doctor_name": f"Dr. {admitting_doc.first_name} {admitting_doc.last_name}" if admitting_doc else "",
                "reference": rep_bill.bill_number if rep_bill else admission.admission_number or "",
                "items": items_text,
                "subtotal": total_charges,
                "discount": 0,
                "amount": total_charges,
                "payment_status": adm_status,
                "payment_method": _admission_tender_label(deposit_children, split_recv_sum),
                "referred_by": "",
                "cancel_reason": "",
                "cancelled_by": "",
                "cancelled_at": "",
                "amount_paid": amount_paid,
                "balance_due": balance_due,
                "payer_share": payer_share,
                "patient_deposits": net_deposits,
                "admission_id": adm_id,
                "deposits": deposit_children,
                "net_deposits": round(net_deposits, 2),
                "payments_recorded": round(payments_sum, 2),
                "splits_received": round(split_recv_sum, 2),
            })

    # --- Day-care bills from bills table (outpatient day-care services) ---
    # Backwards-compat: still accept the old 'procedure' filter value so any
    # external callers/links keep working after the rename.
    if bill_type in (None, 'day_care', 'procedure'):
        proc_query = db.query(Bill).join(Patient, Bill.patient_id == Patient.id).filter(
            Patient.hospital_id == hospital_id,
            Bill.bill_type == "day_care",
            sql_func.date(Bill.bill_date) >= d_from,
            sql_func.date(Bill.bill_date) <= d_to,
        )
        if payment_status:
            mapped = {"paid": "paid", "pending": "pending", "cancelled": "cancelled"}.get(payment_status, payment_status)
            proc_query = proc_query.filter(Bill.status == mapped)
        if patient_search:
            q = f"%{patient_search}%"
            proc_query = proc_query.filter(
                (Patient.first_name.ilike(q)) | (Patient.last_name.ilike(q)) | (Patient.primary_phone.ilike(q))
            )
        _sec_bills = proc_query.options(selectinload(Bill.payments)).order_by(Bill.bill_date.desc()).all()
        _prefetch(Patient, [b.patient_id for b in _sec_bills])
        _sec_items = _items_by_bill(b.id for b in _sec_bills)
        for b in _sec_bills:
            p = _get(Patient, b.patient_id)
            items_list = _sec_items.get(b.id, [])
            items_text = ", ".join(it.item_name for it in items_list[:3])
            if len(items_list) > 3:
                items_text += f" +{len(items_list) - 3} more"
            paid_total = sum(float(pay.amount_paid) for pay in (b.payments or []))
            bills.append({
                "id": f"DC-{b.id}",
                "bill_id": b.id,
                "type": "day_care",
                "date": b.bill_date.isoformat() if b.bill_date else "",
                "patient_name": f"{p.first_name} {p.last_name}" if p else "Unknown",
                "patient_phone": p.primary_phone if p else "",
                "patient_id": p.patient_id if p else "",
                "_doctor_id": None,
                "doctor_name": "",
                "reference": b.bill_number,
                "items": items_text or "Day care services",
                "subtotal": float(b.subtotal or 0),
                "discount": float(b.discount_amount or 0),
                "amount": float(b.total_amount or 0),
                "payment_status": b.status or "pending",
                "payment_method": _methods_from_payments(b.payments),
                "referred_by": b.referred_by or "",
                "cancel_reason": "",
                "cancelled_by": "",
                "cancelled_at": "",
                "amount_paid": paid_total,
                "balance_due": float(b.total_amount or 0) - paid_total,
                "admission_id": None,
            })

    # --- Physiotherapy clinic bills ---
    if bill_type in (None, 'physiotherapy', 'physio'):
        physio_query = db.query(Bill).join(Patient, Bill.patient_id == Patient.id).filter(
            Patient.hospital_id == hospital_id,
            Bill.bill_type == "physiotherapy",
            sql_func.date(Bill.bill_date) >= d_from,
            sql_func.date(Bill.bill_date) <= d_to,
        )
        if payment_status:
            mapped = {"paid": "paid", "pending": "pending", "cancelled": "cancelled", "partial": "partial"}.get(payment_status, payment_status)
            physio_query = physio_query.filter(Bill.status == mapped)
        if patient_search:
            q = f"%{patient_search}%"
            physio_query = physio_query.filter(
                (Patient.first_name.ilike(q)) | (Patient.last_name.ilike(q)) | (Patient.primary_phone.ilike(q))
            )
        _sec_bills = physio_query.options(selectinload(Bill.payments)).order_by(Bill.bill_date.desc()).all()
        _prefetch(Patient, [b.patient_id for b in _sec_bills])
        _sec_items = _items_by_bill(b.id for b in _sec_bills)
        for b in _sec_bills:
            p = _get(Patient, b.patient_id)
            items_list = _sec_items.get(b.id, [])
            items_text = ", ".join(it.item_name for it in items_list[:3])
            if len(items_list) > 3:
                items_text += f" +{len(items_list) - 3} more"
            paid_total = sum(float(pay.amount_paid) for pay in (b.payments or []))
            bills.append({
                "id": f"PHY-{b.id}",
                "bill_id": b.id,
                "type": "physiotherapy",
                "date": b.bill_date.isoformat() if b.bill_date else "",
                "patient_name": f"{p.first_name} {p.last_name}" if p else "Unknown",
                "patient_phone": p.primary_phone if p else "",
                "patient_id": p.patient_id if p else "",
                "_doctor_id": None,
                "doctor_name": "",
                "reference": b.bill_number,
                "items": items_text or "Physiotherapy",
                "subtotal": float(b.subtotal or 0),
                "discount": float(b.discount_amount or 0),
                "amount": float(b.total_amount or 0),
                "payment_status": b.status or "pending",
                "payment_method": _methods_from_payments(b.payments),
                "referred_by": b.referred_by or "",
                "cancel_reason": "",
                "cancelled_by": "",
                "cancelled_at": "",
                "amount_paid": paid_total,
                "balance_due": float(b.total_amount or 0) - paid_total,
                "admission_id": None,
            })

    # --- Consolidated bills from bills table ---
    if bill_type in (None, 'consolidated'):
        cons_query = db.query(Bill).join(Patient, Bill.patient_id == Patient.id).filter(
            Patient.hospital_id == hospital_id,
            Bill.bill_type == "consolidated",
            sql_func.date(Bill.bill_date) >= d_from,
            sql_func.date(Bill.bill_date) <= d_to,
        )
        if payment_status:
            mapped = {"paid": "paid", "pending": "pending", "cancelled": "cancelled"}.get(payment_status, payment_status)
            cons_query = cons_query.filter(Bill.status == mapped)
        if patient_search:
            q = f"%{patient_search}%"
            cons_query = cons_query.filter(
                (Patient.first_name.ilike(q)) | (Patient.last_name.ilike(q)) | (Patient.primary_phone.ilike(q))
            )
        _sec_bills = cons_query.options(selectinload(Bill.payments)).order_by(Bill.bill_date.desc()).all()
        _prefetch(Patient, [b.patient_id for b in _sec_bills])
        _sec_items = _items_by_bill(b.id for b in _sec_bills)
        for b in _sec_bills:
            p = _get(Patient, b.patient_id)
            items_list = _sec_items.get(b.id, [])
            items_text = ", ".join(it.item_name for it in items_list[:3])
            if len(items_list) > 3:
                items_text += f" +{len(items_list) - 3} more"
            paid_total = sum(float(pay.amount_paid) for pay in (b.payments or []))
            bills.append({
                "id": f"CONS-{b.id}",
                "bill_id": b.id,
                "type": "consolidated",
                "date": b.bill_date.isoformat() if b.bill_date else "",
                "patient_name": f"{p.first_name} {p.last_name}" if p else "Unknown",
                "patient_phone": p.primary_phone if p else "",
                "patient_id": p.patient_id if p else "",
                "_doctor_id": None,
                "doctor_name": "",
                "reference": b.bill_number,
                "items": items_text or "Consolidated charges",
                "subtotal": float(b.subtotal or 0),
                "discount": float(b.discount_amount or 0),
                "amount": float(b.total_amount or 0),
                "payment_status": b.status or "pending",
                "payment_method": _methods_from_payments(b.payments),
                "referred_by": "",
                "cancel_reason": "",
                "cancelled_by": "",
                "cancelled_at": "",
                "amount_paid": paid_total,
                "balance_due": float(b.total_amount or 0) - paid_total,
                "admission_id": None,
            })

    # --- Catch-up / POS ledger bills (Bill rows with Service Date on bill_date) ---
    # Consultation catch-up: CU-* bills (source Appointment skipped above).
    # Misc / pharmacy / canteen catch-up: bill_type catch_up|pharmacy|canteen.
    # Lab catch-up already surfaces via PatientLabOrder.order_date — skip Bill.lab.
    if bill_type in (None, 'catch_up', 'pharmacy', 'canteen', 'consultation', 'misc'):
        ledger_types = []
        if bill_type in (None, 'catch_up', 'misc'):
            ledger_types.append("catch_up")
        if bill_type in (None, 'pharmacy'):
            ledger_types.append("pharmacy")
        if bill_type in (None, 'canteen'):
            ledger_types.append("canteen")
        if bill_type in (None, 'consultation'):
            ledger_types.append("consultation")

        if ledger_types:
            ledger_q = db.query(Bill).join(Patient, Bill.patient_id == Patient.id).filter(
                Patient.hospital_id == hospital_id,
                Bill.bill_type.in_(ledger_types),
                sql_func.date(Bill.bill_date) >= d_from,
                sql_func.date(Bill.bill_date) <= d_to,
            )
            # Consultation ledger: only CU-* catch-up bills (normal consults stay on Appointment)
            if "consultation" in ledger_types and bill_type != "consultation":
                pass  # filter per-row below
            if patient_search:
                q = f"%{patient_search}%"
                ledger_q = ledger_q.filter(
                    (Patient.first_name.ilike(q)) | (Patient.last_name.ilike(q)) | (Patient.primary_phone.ilike(q))
                )
            if payment_status:
                mapped = {"paid": "paid", "pending": "pending", "cancelled": "cancelled"}.get(
                    payment_status, payment_status
                )
                ledger_q = ledger_q.filter(Bill.status == mapped)

            _ledger_bills = [
                b for b in ledger_q.options(selectinload(Bill.payments)).order_by(Bill.bill_date.desc()).all()
                if not (b.bill_type == "consultation" and not (b.bill_number or "").startswith("CU-"))
            ]
            _prefetch(Patient, [b.patient_id for b in _ledger_bills])
            _ledger_items = _items_by_bill(b.id for b in _ledger_bills)
            for b in _ledger_bills:
                p = _get(Patient, b.patient_id)
                items_list = _ledger_items.get(b.id, [])
                items_text = ", ".join(it.item_name for it in items_list[:3])
                if len(items_list) > 3:
                    items_text += f" +{len(items_list) - 3} more"
                paid_total = sum(float(pay.amount_paid) for pay in (b.payments or []))
                row_type = b.bill_type if b.bill_type != "catch_up" else "catch_up"
                bills.append({
                    "id": f"CU-{b.id}",
                    "bill_id": b.id,
                    "type": row_type,
                    "date": b.bill_date.isoformat() if b.bill_date else "",
                    "patient_name": f"{p.first_name} {p.last_name}" if p else "Unknown",
                    "patient_phone": p.primary_phone if p else "",
                    "patient_id": p.patient_id if p else "",
                    "_doctor_id": None,
                    "doctor_name": "",
                    "reference": b.bill_number,
                    "items": items_text or "Catch-up bill",
                    "subtotal": float(b.subtotal or 0),
                    "discount": float(b.discount_amount or 0),
                    "amount": float(b.total_amount or 0),
                    "payment_status": b.status or "pending",
                    "payment_method": _methods_from_payments(b.payments),
                    "referred_by": b.referred_by or "",
                    "cancel_reason": "",
                    "cancelled_by": "",
                    "cancelled_at": "",
                    "amount_paid": paid_total,
                    "balance_due": float(b.total_amount or 0) - paid_total,
                    "admission_id": None,
                    "is_catch_up": True,
                })

    # Sort all by date descending
    bills.sort(key=lambda b: b["date"], reverse=True)

    # Summary — exclude cancelled from totals.
    # Admission rows already carry the consolidated total (no double-counting
    # across interim+final). For admissions, "paid" = balance_due <= 0.
    active_bills = [b for b in bills if b["payment_status"] != "cancelled"]
    total_billed = sum(b["amount"] for b in active_bills)
    total_paid = sum(
        (b.get("amount_paid") if b["type"] == "admission" else b["amount"])
        for b in active_bills if b["payment_status"] == "paid"
    )
    # Part-paid rows: count what was actually collected as paid and only the
    # remaining balance as pending.
    total_paid += sum(
        float(b.get("amount_paid") or 0)
        for b in active_bills if b["payment_status"] == "partial"
    )
    total_pending = sum(
        (float(b["balance_due"]) if (b["payment_status"] == "partial" and b.get("balance_due") is not None)
         else b["amount"])
        for b in active_bills if b["payment_status"] in ("pending", "partial")
    )
    cancelled_count = sum(1 for b in bills if b["payment_status"] == "cancelled")
    apt_count = sum(1 for b in bills if b["type"] == "consultation")
    lab_count = sum(1 for b in bills if b["type"] == "lab")
    pharmacy_count = sum(1 for b in bills if b["type"] == "pharmacy")
    adm_count = sum(1 for b in bills if b["type"] == "admission")
    physio_count = sum(1 for b in bills if b["type"] == "physiotherapy")

    canteen_count = sum(1 for b in bills if b["type"] == "canteen")

    from app.services.physio_revenue import (
        classify_billing_hub_physio_rows,
        package_bill_id_set,
    )
    physio_rows = [b for b in bills if b["type"] == "physiotherapy"]
    physio_revenue_by_type = classify_billing_hub_physio_rows(
        physio_rows,
        package_bill_ids=package_bill_id_set(db, hospital_id),
    )

    # Extract unique doctors from bills for filter dropdown
    doctor_ids_seen = set()
    doctor_list = []
    for b in bills:
        if b.get("doctor_name") and b.get("_doctor_id") and b["_doctor_id"] not in doctor_ids_seen:
            doctor_ids_seen.add(b["_doctor_id"])
            doctor_list.append({"id": b["_doctor_id"], "name": b["doctor_name"]})
    # Also fetch doctors with doctor role who may not have bills yet
    from app.models.user import UserRole
    doctor_role = db.query(UserRole).filter(UserRole.name == 'doctor').first()
    if doctor_role:
        doc_users = db.query(User).filter(
            User.hospital_id == hospital_id,
            User.is_active == True,
            User.roles.any(id=doctor_role.id)
        ).all()
        for d in doc_users:
            if d.id not in doctor_ids_seen:
                doctor_ids_seen.add(d.id)
                doctor_list.append({"id": d.id, "name": f"Dr. {d.first_name} {d.last_name}"})

    # Fetch referrals for filter dropdown
    from app.models.referral import Referral
    try:
        referral_list = [{"id": r.id, "name": r.name} for r in
            db.query(Referral).filter(Referral.hospital_id == hospital_id, Referral.is_active == True).all()]
    except Exception:
        referral_list = []

    # Remove internal _doctor_id from bill output
    for b in bills:
        b.pop("_doctor_id", None)

    from app.services.collection_by_method import collection_by_method, sources_for
    received = collection_by_method(
        db,
        hospital_id,
        date.fromisoformat(d_from),
        date.fromisoformat(d_to),
        sources=sources_for(bill_type=bill_type),
        patient_search=patient_search,
        doctor_id=doctor_id,
        referred_by=referred_by,
    )

    return {
        "bills": bills,
        "summary": {
            "total_bills": len(bills),
            "total_billed": total_billed,
            "total_paid": total_paid,
            "total_pending": total_pending,
            "appointment_count": apt_count,
            "lab_count": lab_count,
            "pharmacy_count": pharmacy_count,
            "admission_count": adm_count,
            "physiotherapy_count": physio_count,
            "canteen_count": canteen_count,
            "physio_revenue_by_type": physio_revenue_by_type,
            "cancelled_count": cancelled_count,
            "received_by_method": received["by_method"],
            "received_total": received["totals"]["net_collected"],
            "received_refunds": received["totals"]["refunds"],
            **_front_desk_expense_summary(
                db, hospital_id, d_from, d_to, bill_type, patient_search, doctor_id, referred_by,
                float(received["totals"]["net_collected"] or 0),
            ),
        },
        "doctors": doctor_list,
        "referrals": referral_list,
    }


def _format_export_date(value) -> str:
    """Format bill date strings for spreadsheet cells (YYYY-MM-DD when possible)."""
    if not value:
        return ""
    s = str(value)
    if "T" in s:
        return s.split("T", 1)[0]
    return s[:10] if len(s) >= 10 else s


_BILLING_EXPORT_HEADERS = [
    "Date", "Type", "Reference", "Patient", "Phone", "Items",
    "Amount", "Discount", "Final", "Doctor", "Referred By",
    "Status", "Payment Method",
]


def _resolve_export_doctor_name(data: dict, doctor_id: Optional[int]) -> Optional[str]:
    if not doctor_id:
        return None
    for d in data.get("doctors") or []:
        if d.get("id") == doctor_id:
            return d.get("name") or f"Doctor #{doctor_id}"
    return f"Doctor #{doctor_id}"


def _billing_export_meta(
    data: dict,
    *,
    date_from: str,
    date_to: str,
    bill_type: Optional[str] = None,
    payment_status: Optional[str] = None,
    patient_search: Optional[str] = None,
    doctor_id: Optional[int] = None,
    referred_by: Optional[str] = None,
):
    from app.utils.export_branding import build_export_meta
    return build_export_meta(
        date_from=date_from,
        date_to=date_to,
        bill_type=bill_type,
        payment_status=payment_status,
        patient_search=patient_search,
        doctor_name=_resolve_export_doctor_name(data, doctor_id),
        referred_by=referred_by,
        summary=data.get("summary") or {},
    )


def _billing_export_row(b: dict) -> list:
    return [
        _format_export_date(b.get("date")),
        b.get("type") or "",
        b.get("reference") or "",
        b.get("patient_name") or "",
        b.get("patient_phone") or "",
        b.get("items") or "",
        float(b.get("subtotal") or 0),
        float(b.get("discount") or 0),
        float(b.get("amount") or 0),
        b.get("doctor_name") or "",
        b.get("referred_by") or "",
        b.get("payment_status") or "",
        b.get("payment_method") or "",
    ]


def _build_billing_export_xlsx(
    data: dict,
    hospital: dict,
    meta_rows: list,
) -> bytes:
    """Build a branded two-sheet Excel workbook from the unified billing list payload."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, Border, Side, PatternFill
    from openpyxl.utils import get_column_letter
    from app.utils.export_branding import apply_workbook_branding

    wb = Workbook()
    ws = wb.active
    ws.title = "Bills"

    header_font = Font(bold=True)
    header_fill = PatternFill("solid", fgColor="E8EEF5")
    thin = Border(
        left=Side(style="thin", color="CCCCCC"),
        right=Side(style="thin", color="CCCCCC"),
        top=Side(style="thin", color="CCCCCC"),
        bottom=Side(style="thin", color="CCCCCC"),
    )

    data_header_row = apply_workbook_branding(ws, hospital, meta_rows)

    for col, title in enumerate(_BILLING_EXPORT_HEADERS, 1):
        cell = ws.cell(row=data_header_row, column=col, value=title)
        cell.font = header_font
        cell.fill = header_fill
        cell.border = thin

    bills = data.get("bills") or []
    for offset, b in enumerate(bills):
        row_idx = data_header_row + 1 + offset
        for col, val in enumerate(_billing_export_row(b), 1):
            cell = ws.cell(row=row_idx, column=col, value=val)
            cell.border = thin
            if col in (7, 8, 9):
                cell.number_format = "#,##0.00"
                cell.alignment = Alignment(horizontal="right")

    col_widths = [12, 14, 16, 22, 14, 36, 12, 10, 12, 20, 16, 12, 14]
    for i, width in enumerate(col_widths, 1):
        letter = get_column_letter(i)
        # Don't shrink column A if branding already widened it for the logo
        existing = ws.column_dimensions[letter].width or 0
        ws.column_dimensions[letter].width = max(existing, width)

    last_data_row = data_header_row + max(len(bills), 0)
    freeze_row = data_header_row + 1
    ws.freeze_panes = f"A{freeze_row}"
    ws.auto_filter.ref = f"A{data_header_row}:M{max(data_header_row, last_data_row)}"

    # Summary sheet — same hospital brand + filter context, then detailed metrics
    summary = data.get("summary") or {}
    ws2 = wb.create_sheet("Summary")
    summary_start = apply_workbook_branding(ws2, hospital, meta_rows)

    ws2.cell(row=summary_start, column=1, value="Metric").font = header_font
    ws2.cell(row=summary_start, column=2, value="Value").font = header_font
    ws2.cell(row=summary_start, column=1).fill = header_fill
    ws2.cell(row=summary_start, column=2).fill = header_fill

    metrics = [
        ("Total bills", summary.get("total_bills", 0)),
        ("Total billed", float(summary.get("total_billed") or 0)),
        ("Collected", float(summary.get("total_paid") or 0)),
        ("Pending", float(summary.get("total_pending") or 0)),
        ("Consultation bills", summary.get("appointment_count", 0)),
        ("Lab bills", summary.get("lab_count", 0)),
        ("Pharmacy bills", summary.get("pharmacy_count", 0)),
        ("Admission bills", summary.get("admission_count", 0)),
        ("Physiotherapy bills", summary.get("physiotherapy_count", 0)),
        ("Canteen bills", summary.get("canteen_count", 0)),
        ("Cancelled", summary.get("cancelled_count", 0)),
        ("Received (net)", float(summary.get("received_total") or 0)),
    ]
    if summary.get("expenses_applied"):
        metrics.append(("Front-desk expenses", float(summary.get("expenses_total") or 0)))
        metrics.append(("Net after expenses", float(summary.get("net_after_expenses") or 0)))
    for method, amount in (summary.get("received_by_method") or {}).items():
        metrics.append((f"Received — {method}", float(amount or 0)))
    by_type: dict = {}
    for b in bills:
        if b.get("payment_status") == "cancelled":
            continue
        t = b.get("type") or "other"
        by_type[t] = by_type.get(t, 0.0) + float(b.get("amount") or 0)

    for i, (label, value) in enumerate(metrics):
        r = summary_start + 1 + i
        ws2.cell(row=r, column=1, value=label)
        cell = ws2.cell(row=r, column=2, value=value)
        if isinstance(value, float):
            cell.number_format = "#,##0.00"

    start = summary_start + 1 + len(metrics) + 1
    ws2.cell(row=start, column=1, value="Amount by type").font = header_font
    ws2.cell(row=start + 1, column=1, value="Type").font = header_font
    ws2.cell(row=start + 1, column=2, value="Amount").font = header_font
    for i, (t, amt) in enumerate(sorted(by_type.items())):
        ws2.cell(row=start + 2 + i, column=1, value=t)
        cell = ws2.cell(row=start + 2 + i, column=2, value=amt)
        cell.number_format = "#,##0.00"

    ws2.column_dimensions["A"].width = max(ws2.column_dimensions["A"].width or 0, 22)
    ws2.column_dimensions["B"].width = max(ws2.column_dimensions["B"].width or 0, 16)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _build_billing_export_csv(
    data: dict,
    hospital: dict,
    meta_rows: list,
) -> bytes:
    """Build a UTF-8 CSV with hospital name/address + filter/totals header rows."""
    import csv
    from io import StringIO
    from app.utils.export_branding import csv_brand_lines

    out = StringIO()
    writer = csv.writer(out)
    for line in csv_brand_lines(hospital, meta_rows):
        writer.writerow(line)
    writer.writerow(_BILLING_EXPORT_HEADERS)
    for b in data.get("bills") or []:
        writer.writerow(_billing_export_row(b))
    # utf-8-sig so Excel on Windows opens Unicode cleanly
    return ("\ufeff" + out.getvalue()).encode("utf-8")


async def _load_billing_export_bundle(
    *,
    date_from: Optional[str],
    date_to: Optional[str],
    patient_search: Optional[str],
    bill_type: Optional[str],
    payment_status: Optional[str],
    doctor_id: Optional[int],
    referred_by: Optional[str],
    current_user: User,
    db: Session,
):
    """Shared data load for Excel/CSV billing exports."""
    from app.utils.export_branding import hospital_brand_dict

    data = await get_all_bills(
        date_from=date_from,
        date_to=date_to,
        patient_search=patient_search,
        bill_type=bill_type,
        payment_status=payment_status,
        doctor_id=doctor_id,
        referred_by=referred_by,
        current_user=current_user,
        db=db,
    )
    today = date.today()
    d_from = date_from or today.isoformat()
    d_to = date_to or today.isoformat()
    hospital = hospital_brand_dict(db, current_user.hospital_id)
    meta_rows = _billing_export_meta(
        data,
        date_from=d_from,
        date_to=d_to,
        bill_type=bill_type,
        payment_status=payment_status,
        patient_search=patient_search,
        doctor_id=doctor_id,
        referred_by=referred_by,
    )
    return data, d_from, d_to, hospital, meta_rows


@router.get("/billing/export.xlsx")
async def export_billing_xlsx(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    patient_search: Optional[str] = None,
    bill_type: Optional[str] = None,
    payment_status: Optional[str] = None,
    doctor_id: Optional[int] = None,
    referred_by: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Excel export of the unified billing list using the same filters as GET /billing."""
    data, d_from, d_to, hospital, meta_rows = await _load_billing_export_bundle(
        date_from=date_from,
        date_to=date_to,
        patient_search=patient_search,
        bill_type=bill_type,
        payment_status=payment_status,
        doctor_id=doctor_id,
        referred_by=referred_by,
        current_user=current_user,
        db=db,
    )
    content = _build_billing_export_xlsx(data, hospital, meta_rows)
    filename = f"billing_{d_from}_to_{d_to}.xlsx"
    return StreamingResponse(
        BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/billing/export.csv")
async def export_billing_csv(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    patient_search: Optional[str] = None,
    bill_type: Optional[str] = None,
    payment_status: Optional[str] = None,
    doctor_id: Optional[int] = None,
    referred_by: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """CSV export with hospital name/address header and the same filters as GET /billing."""
    data, d_from, d_to, hospital, meta_rows = await _load_billing_export_bundle(
        date_from=date_from,
        date_to=date_to,
        patient_search=patient_search,
        bill_type=bill_type,
        payment_status=payment_status,
        doctor_id=doctor_id,
        referred_by=referred_by,
        current_user=current_user,
        db=db,
    )
    content = _build_billing_export_csv(data, hospital, meta_rows)
    filename = f"billing_{d_from}_to_{d_to}.csv"
    return StreamingResponse(
        BytesIO(content),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --- Bill Detail (from bills table) ---
@router.get("/billing/bills/{bill_id}")
async def get_bill_detail(
    bill_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get full bill detail with items and payments."""
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin', 'receptionist']):
        raise HTTPException(status_code=403, detail="Not authorized")

    bill = db.query(Bill).filter(Bill.id == bill_id).first()
    if not bill:
        raise HTTPException(status_code=404, detail="Bill not found")

    patient = db.query(Patient).filter(Patient.id == bill.patient_id).first()
    items = db.query(BillItem).filter(BillItem.bill_id == bill.id).all()
    payments = db.query(Payment).filter(Payment.bill_id == bill.id).order_by(Payment.payment_date.desc()).all()

    total_paid = sum(float(p.amount_paid) for p in payments)

    # Fold in deposits (admission) + received payer splits. max(payments, splits)
    # avoids double-counting when Mark Received also posted a Payment.
    deposit_alloc = 0.0
    from app.routes.inpatient import (
        _bill_received_splits_total,
        effective_bill_paid,
    )
    split_received = _bill_received_splits_total(db, bill.id)
    pending_splits_total = round(sum(
        float(s.amount or 0)
        for s in db.query(BillSplit).filter(
            BillSplit.bill_id == bill.id,
            BillSplit.payment_status != "received",
        ).all()
    ), 2)
    payer_share = 0.0
    if (bill.bill_type or "") == "admission" and bill.reference_id:
        from app.models.inpatient import Admission
        from app.routes.inpatient import _admission_balance_summary
        adm = db.query(Admission).filter(Admission.id == bill.reference_id).first()
        summary = _admission_balance_summary(db, adm) if adm else None
        if summary:
            deposit_alloc = float(summary["patient_deposits"])
            effective_paid = float(summary["amount_applied"])
            payer_share = float(summary["payer_share"])
            balance_due = round(max(0.0, float(summary["patient_due"])), 2)
        else:
            effective_paid = effective_bill_paid(db, bill)
            balance_due = round(max(0.0, float(bill.total_amount or 0) - effective_paid), 2)
    else:
        effective_paid = round(
            min(float(bill.total_amount or 0), max(total_paid, split_received)),
            2,
        )
        balance_due = round(max(0.0, float(bill.total_amount or 0) - effective_paid), 2)

    total_amt = float(bill.total_amount or 0)

    return {
        "id": bill.id,
        "bill_number": bill.bill_number,
        "bill_type": bill.bill_type,
        "bill_date": bill.bill_date.isoformat() if bill.bill_date else None,
        "patient_name": f"{patient.first_name} {patient.last_name}" if patient else "Unknown",
        "patient_phone": patient.primary_phone if patient else "",
        "status": bill.status,
        "subtotal": float(bill.subtotal or 0),
        "tax_amount": float(bill.tax_amount or 0),
        "discount_amount": float(bill.discount_amount or 0),
        "total_amount": total_amt,
        "amount_paid": round(effective_paid, 2),
        "deposit_applied": round(deposit_alloc, 2),
        "payer_share": round(payer_share, 2),
        "payments_recorded": round(total_paid, 2),
        "splits_received": round(split_received, 2),
        "pending_splits": round(pending_splits_total, 2),
        "balance_due": balance_due,
        "notes": bill.notes,
        "items": [
            {
                "id": it.id,
                "item_type": it.item_type,
                "item_name": it.item_name,
                "item_code": it.item_code,
                "quantity": it.quantity,
                "unit_price": float(it.unit_price),
                "total_price": float(it.total_price),
                "source_ref_type": it.source_ref_type,
                "source_ref_id": it.source_ref_id,
            }
            for it in items
        ],
        "payments": [
            {
                "id": p.id,
                "payment_number": p.payment_number,
                "amount_paid": float(p.amount_paid),
                "payment_method_name": p.payment_method_name or "cash",
                "payment_date": p.payment_date.isoformat() if p.payment_date else None,
                "transaction_reference": p.transaction_reference,
                "notes": p.notes,
                "parent_payment_id": p.parent_payment_id,
                "is_refund": float(p.amount_paid or 0) < 0,
                "reversed_at": p.reversed_at.isoformat() if p.reversed_at else None,
                "reversal_reason": p.reversal_reason,
            }
            for p in payments
        ],
    }


class BillPaymentRequest(BaseModel):
    amount_paid: float = Field(..., gt=0)
    payment_method: str = "cash"
    transaction_reference: Optional[str] = None
    notes: Optional[str] = None


def _sync_admission_item_payment_status(bill: Bill, db: Session) -> None:
    """For an IPD admission bill, cascade Bill.status to the payment_status of
    every PatientLabOrder consumed by it AND run the admission-level
    reconciliation so the deposit pool is folded in correctly. No-op for
    non-admission bills."""
    if (bill.bill_type or "") != "admission":
        return
    # Run the admission-wide reconciler so deposit pool + payments on sibling
    # bills are accounted for. This overrides any locally-computed bill.status.
    if bill.reference_id:
        from app.routes.inpatient import reconcile_admission_bill_statuses
        reconcile_admission_bill_statuses(db, bill.reference_id)
        db.flush()
    # Reconciler already cascades PatientLabOrder.payment_status, but ensure
    # this bill's labs are consistent even if reference_id was missing.
    target = "paid" if (bill.status == "paid") else "pending"
    db.query(PatientLabOrder).filter(
        PatientLabOrder.inpatient_bill_id == bill.id
    ).update({PatientLabOrder.payment_status: target}, synchronize_session=False)


@router.post("/billing/bills/{bill_id}/payment")
async def record_bill_payment(
    bill_id: int,
    req: BillPaymentRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Record a payment against a bill in the bills table."""
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin', 'receptionist']):
        raise HTTPException(status_code=403, detail="Not authorized")

    bill = db.query(Bill).filter(Bill.id == bill_id).first()
    if not bill:
        raise HTTPException(status_code=404, detail="Bill not found")
    if bill.status == "cancelled":
        raise HTTPException(status_code=400, detail="Cannot pay a cancelled bill")

    if (bill.bill_type or "") == "admission" and bill.reference_id:
        from app.models.inpatient import Admission, AdmissionDeposit
        from app.routes.inpatient import (
            _admission_balance_summary,
            _generate_deposit_number,
            _generate_txn_id,
            reconcile_admission_bill_statuses,
        )
        admission = db.query(Admission).filter(Admission.id == bill.reference_id).first()
        if not admission:
            raise HTTPException(status_code=404, detail="Admission not found")
        summary = _admission_balance_summary(db, admission)
        due = round(max(0.0, float(summary["patient_due"])), 2)
        if due <= 0.01:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Nothing due — patient deposits ₹{summary['patient_deposits']:.2f} "
                    f"already cover ₹{summary['patient_responsibility']:.2f}."
                ),
            )
        if req.amount_paid > due + 0.01:
            raise HTTPException(
                status_code=400,
                detail=f"Amount exceeds balance due (₹{due:.2f}).",
            )
        method = req.payment_method or "cash"
        if method not in ("cash", "card", "upi", "cheque", "online", "bank_transfer"):
            method = "cash"
        deposit = AdmissionDeposit(
            admission_id=admission.id,
            deposit_number=_generate_deposit_number(db),
            amount=float(req.amount_paid),
            deposit_type="topup",
            payment_method=method,
            reference_number=req.transaction_reference or _generate_txn_id(db),
            notes=req.notes or f"Collected against {bill.bill_number}",
            received_by_id=current_user.id,
            hospital_id=bill.hospital_id,
        )
        db.add(deposit)
        db.flush()
        reconcile_admission_bill_statuses(db, admission.id)
        _sync_admission_item_payment_status(bill, db)
        db.commit()
        db.refresh(bill)
        after = _admission_balance_summary(db, admission)
        from app.services.audit_service import log_action
        log_action(
            db, current_user, "record_payment", "billing", "AdmissionDeposit", deposit.id,
            f"Collected ₹{req.amount_paid:.2f} as a deposit against {bill.bill_number}",
        )
        return {
            "payment_id": deposit.id,
            "payment_number": deposit.deposit_number,
            "amount_paid": req.amount_paid,
            "bill_status": bill.status,
            "total_paid": after["patient_deposits"],
            "balance_due": round(max(0.0, float(after["patient_due"])), 2),
            "message": "Payment recorded as an admission deposit",
        }

    from app.routes.inpatient import effective_bill_paid, _bill_received_splits_total
    db.refresh(bill, attribute_names=["payments"])
    if (bill.bill_type or "") == "admission":
        existing_paid = effective_bill_paid(db, bill)
    else:
        existing_paid = round(
            max(
                sum(float(p.amount_paid or 0) for p in (bill.payments or [])),
                _bill_received_splits_total(db, bill.id),
            ),
            2,
        )
    total_amt = float(bill.total_amount or 0)
    balance = round(max(0.0, total_amt - existing_paid), 2)

    # Use live remaining, not the stored Bill.status. A pending TPA/insurance
    # split is allocation only — it must not block collecting the cash still due.
    if balance <= 0.01:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Nothing due — ₹{existing_paid:.2f} already received against "
                f"₹{total_amt:.2f}. Pending splits are not cash until Mark Received."
            ),
        )

    if req.amount_paid > balance + 0.01:
        raise HTTPException(
            status_code=400,
            detail=f"Amount exceeds balance due (₹{balance:.2f}). Already received ₹{existing_paid:.2f}.",
        )

    # Generate payment number
    today_str = datetime.now().strftime("%Y%m%d")
    pay_prefix = f"PAY-{today_str}-"
    last_pay = db.query(Payment).filter(
        Payment.payment_number.like(f"{pay_prefix}%")
    ).order_by(Payment.id.desc()).first()
    seq = (int(last_pay.payment_number.split("-")[-1]) + 1) if last_pay else 1
    payment_number = f"{pay_prefix}{seq:04d}"

    payment = Payment(
        payment_number=payment_number,
        bill_id=bill.id,
        amount_paid=req.amount_paid,
        payment_method_name=req.payment_method,
        transaction_reference=req.transaction_reference,
        notes=req.notes,
        received_by_id=current_user.id,
    )
    db.add(payment)
    db.flush()

    if (bill.bill_type or "") == "admission" and bill.reference_id:
        from app.routes.inpatient import reconcile_admission_bill_statuses
        reconcile_admission_bill_statuses(db, bill.reference_id)
    else:
        new_paid = existing_paid + req.amount_paid
        if new_paid >= float(bill.total_amount or 0) - 0.01:
            bill.status = "paid"
        else:
            bill.status = "partial"

    _sync_admission_item_payment_status(bill, db)

    db.commit()

    from app.services.audit_service import log_action
    log_action(db, current_user, "record_payment", "billing", "Payment", payment.id,
               f"Recorded payment {payment_number} of ₹{req.amount_paid:.2f} for bill {bill.bill_number}")

    new_total_paid = existing_paid + req.amount_paid
    return {
        "payment_id": payment.id,
        "payment_number": payment_number,
        "amount_paid": req.amount_paid,
        "bill_status": bill.status,
        "total_paid": new_total_paid,
        "balance_due": float(bill.total_amount or 0) - new_total_paid,
        "message": "Payment recorded successfully",
    }


# ---------------------------------------------------------------------------
# Discount / Tax adjustments
# ---------------------------------------------------------------------------

class BillDiscountRequest(BaseModel):
    discount_amount: Optional[float] = Field(None, ge=0)
    discount_percentage: Optional[float] = Field(None, ge=0, le=100)
    reason: str = Field(..., min_length=2, max_length=500)


class BillTaxRequest(BaseModel):
    tax_percentage: float = Field(..., ge=0, le=100)
    reason: str = Field(..., min_length=2, max_length=500)


def _require_billing_user(current_user: User):
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin', 'receptionist']):
        raise HTTPException(status_code=403, detail="Not authorized")


def _ensure_bill_editable(bill: Bill):
    if bill.status == "cancelled":
        raise HTTPException(status_code=400, detail="Cannot modify a cancelled bill")
    if bill.status == "paid":
        raise HTTPException(status_code=400, detail="Bill is already fully paid; reverse a payment first")
    paid = sum(float(p.amount_paid or 0) for p in (bill.payments or []))
    if paid > 0:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot modify a bill with payments recorded (paid ₹{paid:.2f}). Reverse payments first.",
        )


def _bill_net_paid(bill: Bill, db: Session) -> float:
    """Cash payments plus, for admission bills, deposits and received splits."""
    from app.routes.inpatient import effective_bill_paid, _bill_received_splits_total
    if (bill.bill_type or "") == "admission":
        return effective_bill_paid(db, bill)
    paid = sum(float(p.amount_paid or 0) for p in (bill.payments or []))
    split_recv = _bill_received_splits_total(db, bill.id)
    return round(max(paid, split_recv), 2)


def _recompute_bill_status(bill: Bill, net_paid: float) -> None:
    total = float(bill.total_amount or 0)
    if bill.status == "cancelled":
        return
    if net_paid <= 0.01:
        bill.status = "pending"
    elif net_paid >= total - 0.01:
        bill.status = "paid"
    else:
        bill.status = "partial"


@router.patch("/billing/bills/{bill_id}/discount")
async def apply_bill_discount(
    bill_id: int,
    req: BillDiscountRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Apply (or replace) a flat-amount or percentage discount on a bill.
    Either discount_amount or discount_percentage is required."""
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin']):
        raise HTTPException(status_code=403, detail="Only admins can apply discounts")
    if req.discount_amount is None and req.discount_percentage is None:
        raise HTTPException(status_code=400, detail="Provide discount_amount or discount_percentage")

    bill = db.query(Bill).filter(Bill.id == bill_id).first()
    if not bill:
        raise HTTPException(status_code=404, detail="Bill not found")
    _ensure_bill_editable(bill)

    subtotal = float(bill.subtotal or 0)
    if req.discount_percentage is not None:
        discount = round(subtotal * (req.discount_percentage / 100), 2)
    else:
        discount = round(float(req.discount_amount or 0), 2)
    if discount > subtotal:
        raise HTTPException(status_code=400, detail=f"Discount ₹{discount:.2f} exceeds subtotal ₹{subtotal:.2f}")

    bill.discount_amount = discount
    bill.total_amount = round(subtotal + float(bill.tax_amount or 0) - discount, 2)
    note_line = f"[DISCOUNT by user {current_user.id} on {datetime.now().isoformat()}]: Rs. {discount:.2f} — {req.reason}"
    bill.notes = (bill.notes + "\n" if bill.notes else "") + note_line
    db.commit()

    from app.services.audit_service import log_action
    log_action(db, current_user, "apply_discount", "billing", "Bill", bill.id,
               f"Applied discount ₹{discount:.2f} to bill {bill.bill_number}: {req.reason}",
               details={"discount_amount": discount, "discount_percentage": req.discount_percentage, "reason": req.reason})

    return {
        "bill_id": bill.id,
        "subtotal": subtotal,
        "discount_amount": float(bill.discount_amount),
        "tax_amount": float(bill.tax_amount or 0),
        "total_amount": float(bill.total_amount),
        "message": "Discount applied",
    }


@router.patch("/billing/bills/{bill_id}/tax")
async def apply_bill_tax(
    bill_id: int,
    req: BillTaxRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Apply a percentage tax on (subtotal - discount). Replaces any prior tax_amount."""
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin']):
        raise HTTPException(status_code=403, detail="Only admins can apply tax")

    bill = db.query(Bill).filter(Bill.id == bill_id).first()
    if not bill:
        raise HTTPException(status_code=404, detail="Bill not found")
    _ensure_bill_editable(bill)

    subtotal = float(bill.subtotal or 0)
    discount = float(bill.discount_amount or 0)
    tax = round((subtotal - discount) * (req.tax_percentage / 100), 2)
    bill.tax_amount = tax
    bill.total_amount = round(subtotal + tax - discount, 2)
    note_line = f"[TAX by user {current_user.id} on {datetime.now().isoformat()}]: {req.tax_percentage}% (Rs. {tax:.2f}) — {req.reason}"
    bill.notes = (bill.notes + "\n" if bill.notes else "") + note_line
    db.commit()

    from app.services.audit_service import log_action
    log_action(db, current_user, "apply_tax", "billing", "Bill", bill.id,
               f"Applied {req.tax_percentage}% tax (₹{tax:.2f}) to bill {bill.bill_number}: {req.reason}",
               details={"tax_percentage": req.tax_percentage, "tax_amount": tax, "reason": req.reason})

    return {
        "bill_id": bill.id,
        "subtotal": subtotal,
        "discount_amount": discount,
        "tax_amount": float(bill.tax_amount),
        "total_amount": float(bill.total_amount),
        "message": "Tax applied",
    }


# ---------------------------------------------------------------------------
# Edit bills (line items / fees)
# ---------------------------------------------------------------------------

class BillItemEditRequest(BaseModel):
    id: Optional[int] = None
    item_type: Optional[str] = Field(None, max_length=50)
    item_name: str = Field(..., min_length=1, max_length=200)
    item_code: Optional[str] = Field(None, max_length=50)
    quantity: float = Field(..., gt=0)
    unit_price: float = Field(..., ge=0)


class BillEditRequest(BaseModel):
    items: List[BillItemEditRequest] = Field(..., min_length=1)
    discount_amount: Optional[float] = Field(None, ge=0)
    tax_amount: Optional[float] = Field(None, ge=0)
    notes: Optional[str] = None
    reason: Optional[str] = Field(None, max_length=500)


class ConsultationBillEditRequest(BaseModel):
    consultation_fee: float = Field(..., ge=0)
    registration_fee: float = Field(..., ge=0)
    discount_amount: float = Field(0, ge=0)
    reason: Optional[str] = Field(None, max_length=500)


class LabBillItemEditRequest(BaseModel):
    order_id: int
    amount: float = Field(..., ge=0)


class LabBillEditRequest(BaseModel):
    items: List[LabBillItemEditRequest] = Field(..., min_length=1)
    reason: Optional[str] = Field(None, max_length=500)


def _edit_reason(reason: Optional[str]) -> str:
    text = (reason or "").strip()
    return text if len(text) >= 2 else "Edited from Billing Management"


def _clear_pending_bill_splits(db: Session, bill: Bill, new_total: float) -> None:
    """Block edits when a TPA/cash split has already been received. Drop
    pending splits so they can be re-entered against the new total."""
    splits = db.query(BillSplit).filter(BillSplit.bill_id == bill.id).all()
    if not splits:
        return
    received = [s for s in splits if (s.payment_status or "") == "received"]
    if received:
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot edit — one or more payer splits have already been marked as received. "
                "Reverse those splits first."
            ),
        )
    split_sum = round(sum(float(s.amount or 0) for s in splits), 2)
    if abs(split_sum - round(new_total, 2)) > 0.01:
        for s in splits:
            db.delete(s)


@router.put("/billing/bills/{bill_id}")
async def update_bill(
    bill_id: int,
    req: BillEditRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Replace line items on a bills-table row and recompute totals.
    Cannot reduce the total below amount already paid (refund first).
    Removing a line only changes this invoice; source charges stay consumed."""
    _require_billing_user(current_user)
    reason = _edit_reason(req.reason)

    bill = db.query(Bill).filter(Bill.id == bill_id).first()
    if not bill:
        raise HTTPException(status_code=404, detail="Bill not found")
    patient = db.query(Patient).filter(Patient.id == bill.patient_id).first()
    if not patient or patient.hospital_id != current_user.hospital_id:
        raise HTTPException(status_code=404, detail="Bill not found")
    if bill.status == "cancelled":
        raise HTTPException(status_code=400, detail="Cannot edit a cancelled bill")
    if (bill.bill_type or "") == "credit_note":
        raise HTTPException(status_code=400, detail="Cannot edit a credit note; issue a new one if needed")

    existing = {it.id: it for it in db.query(BillItem).filter(BillItem.bill_id == bill.id).all()}
    keep_ids = set()
    new_items = []

    for row in req.items:
        qty = float(row.quantity)
        rate = round(float(row.unit_price), 2)
        line_total = round(qty * rate, 2)
        if row.id:
            item = existing.get(row.id)
            if not item:
                raise HTTPException(status_code=400, detail=f"Bill item {row.id} does not belong to this bill")
            item.item_name = row.item_name.strip()
            if row.item_type:
                item.item_type = row.item_type
            if row.item_code is not None:
                item.item_code = row.item_code
            item.quantity = qty
            item.unit_price = rate
            item.total_price = line_total
            keep_ids.add(item.id)
        else:
            new_items.append(BillItem(
                bill_id=bill.id,
                item_type=(row.item_type or "miscellaneous").strip() or "miscellaneous",
                item_name=row.item_name.strip(),
                item_code=row.item_code,
                quantity=qty,
                unit_price=rate,
                total_price=line_total,
            ))

    for item_id, item in existing.items():
        if item_id not in keep_ids:
            db.delete(item)
    for item in new_items:
        db.add(item)

    db.flush()
    live_items = db.query(BillItem).filter(BillItem.bill_id == bill.id).all()
    if not live_items:
        raise HTTPException(status_code=400, detail="Bill must have at least one line item")

    subtotal = round(sum(float(it.total_price or 0) for it in live_items), 2)
    discount = round(float(req.discount_amount if req.discount_amount is not None else (bill.discount_amount or 0)), 2)
    tax = round(float(req.tax_amount if req.tax_amount is not None else (bill.tax_amount or 0)), 2)
    if discount > subtotal:
        raise HTTPException(status_code=400, detail=f"Discount ₹{discount:.2f} exceeds subtotal ₹{subtotal:.2f}")
    new_total = round(subtotal + tax - discount, 2)
    if new_total < 0:
        raise HTTPException(status_code=400, detail="Bill total cannot be negative")

    net_paid = _bill_net_paid(bill, db)
    if new_total + 0.01 < net_paid:
        raise HTTPException(
            status_code=400,
            detail=(
                f"New total ₹{new_total:.2f} is less than amount already paid ₹{net_paid:.2f}. "
                "Refund the difference first, then edit."
            ),
        )

    _clear_pending_bill_splits(db, bill, new_total)

    bill.subtotal = subtotal
    bill.discount_amount = discount
    bill.tax_amount = tax
    bill.total_amount = new_total
    note_line = (
        f"[EDIT by user {current_user.id} on {datetime.now().isoformat()}]: "
        f"Rs. {new_total:.2f} — {reason}"
    )
    bill.notes = (bill.notes + "\n" if bill.notes else "") + note_line
    _recompute_bill_status(bill, net_paid)
    _sync_admission_item_payment_status(bill, db)

    db.commit()

    from app.services.audit_service import log_action
    log_action(
        db, current_user, "edit_bill", "billing", "Bill", bill.id,
        f"Edited bill {bill.bill_number}: {reason}",
        details={
            "reason": reason,
            "subtotal": subtotal,
            "discount_amount": discount,
            "tax_amount": tax,
            "total_amount": new_total,
            "item_count": len(live_items),
        },
    )

    return {
        "bill_id": bill.id,
        "bill_number": bill.bill_number,
        "subtotal": subtotal,
        "discount_amount": discount,
        "tax_amount": tax,
        "total_amount": new_total,
        "status": bill.status,
        "amount_paid": net_paid,
        "balance_due": round(max(0.0, new_total - net_paid), 2),
        "message": "Bill updated",
    }


@router.get("/billing/consultation/{appointment_id}")
async def get_consultation_bill_for_edit(
    appointment_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Fee breakdown for an outpatient consultation bill (Appointment ledger)."""
    _require_billing_user(current_user)
    apt = db.query(Appointment).join(Patient).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == current_user.hospital_id,
    ).first()
    if not apt:
        raise HTTPException(status_code=404, detail="Consultation bill not found")
    return {
        "appointment_id": apt.id,
        "reference": apt.appointment_number,
        "payment_status": apt.payment_status,
        "consultation_fee": float(apt.consultation_fee or 0),
        "registration_fee": float(apt.registration_fee or 0),
        "discount_amount": float(apt.discount_amount or 0),
        "final_amount": float(apt.final_amount or 0),
    }


@router.put("/billing/consultation/{appointment_id}")
async def update_consultation_bill(
    appointment_id: int,
    req: ConsultationBillEditRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update consultation / registration fees on an unpaid or paid OPD bill."""
    _require_billing_user(current_user)
    reason = _edit_reason(req.reason)
    apt = db.query(Appointment).join(Patient).filter(
        Appointment.id == appointment_id,
        Patient.hospital_id == current_user.hospital_id,
    ).first()
    if not apt:
        raise HTTPException(status_code=404, detail="Consultation bill not found")
    if (apt.payment_status or "") in ("cancelled", "deleted"):
        raise HTTPException(status_code=400, detail="Cannot edit a cancelled consultation bill")
    if (apt.payment_status or "") == "consolidated":
        raise HTTPException(status_code=400, detail="This consultation is on a consolidated bill; edit that bill instead")

    consult = round(float(req.consultation_fee), 2)
    regist = round(float(req.registration_fee), 2)
    discount = round(float(req.discount_amount), 2)
    subtotal = round(consult + regist, 2)
    if discount > subtotal:
        raise HTTPException(status_code=400, detail=f"Discount ₹{discount:.2f} exceeds subtotal ₹{subtotal:.2f}")
    new_total = round(subtotal - discount, 2)

    old_total = float(apt.final_amount or 0)
    # Snapshot what was collected before the fee changes (legacy rows derive
    # it from status) so the new status reflects real money.
    # A reduction below what was collected stays "paid" (refund separately).
    paid_before = _svc_pay.effective_paid(_svc_pay.APPOINTMENT, apt)
    apt.consultation_fee = consult
    apt.registration_fee = regist
    apt.discount_amount = discount
    apt.final_amount = new_total

    status = apt.payment_status or "pending"
    if status in ("paid", "partial", "pending"):
        if apt.amount_paid is None:
            apt.amount_paid = paid_before
        apt.payment_status = _svc_pay.derive_status(new_total, apt.amount_paid)

    db.commit()

    from app.services.audit_service import log_action
    log_action(
        db, current_user, "edit_bill", "billing", "Appointment", apt.id,
        f"Edited consultation bill {apt.appointment_number}: {reason}",
        details={
            "reason": reason,
            "consultation_fee": consult,
            "registration_fee": regist,
            "discount_amount": discount,
            "final_amount": new_total,
            "previous_amount": old_total,
        },
    )

    return {
        "appointment_id": apt.id,
        "consultation_fee": consult,
        "registration_fee": regist,
        "discount_amount": discount,
        "final_amount": new_total,
        "payment_status": apt.payment_status,
        "message": "Consultation bill updated",
    }


@router.get("/billing/lab/edit")
async def get_lab_bill_for_edit(
    lab_bill_group_id: Optional[str] = None,
    order_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Line items for a grouped or legacy lab bill."""
    _require_billing_user(current_user)
    if not lab_bill_group_id and not order_id:
        raise HTTPException(status_code=400, detail="Provide lab_bill_group_id or order_id")

    q = db.query(PatientLabOrder).join(Patient).filter(Patient.hospital_id == current_user.hospital_id)
    if lab_bill_group_id:
        orders = q.filter(PatientLabOrder.lab_bill_group_id == lab_bill_group_id).order_by(PatientLabOrder.id.asc()).all()
    else:
        orders = q.filter(PatientLabOrder.id == order_id).all()
    if not orders:
        raise HTTPException(status_code=404, detail="Lab bill not found")

    items = []
    for o in orders:
        test = db.query(LabTest).filter(LabTest.id == o.test_id).first()
        items.append({
            "order_id": o.id,
            "test_name": test.name if test else (o.order_number or "Lab test"),
            "amount": float(o.amount or 0),
            "payment_status": o.payment_status,
        })
    return {
        "lab_bill_group_id": orders[0].lab_bill_group_id,
        "reference": orders[0].lab_bill_number or orders[0].order_number,
        "payment_status": orders[0].payment_status,
        "items": items,
        "total_amount": round(sum(it["amount"] for it in items), 2),
    }


@router.put("/billing/lab/edit")
async def update_lab_bill(
    req: LabBillEditRequest,
    lab_bill_group_id: Optional[str] = None,
    order_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update test amounts on a lab bill. Tests cannot be added or removed here."""
    _require_billing_user(current_user)
    reason = _edit_reason(req.reason)
    if not lab_bill_group_id and not order_id:
        raise HTTPException(status_code=400, detail="Provide lab_bill_group_id or order_id")

    q = db.query(PatientLabOrder).join(Patient).filter(Patient.hospital_id == current_user.hospital_id)
    if lab_bill_group_id:
        orders = q.filter(PatientLabOrder.lab_bill_group_id == lab_bill_group_id).all()
    else:
        orders = q.filter(PatientLabOrder.id == order_id).all()
    if not orders:
        raise HTTPException(status_code=404, detail="Lab bill not found")
    if any((o.payment_status or "") in ("cancelled", "deleted") for o in orders):
        raise HTTPException(status_code=400, detail="Cannot edit a cancelled lab bill")
    if any((o.payment_status or "") == "consolidated" for o in orders):
        raise HTTPException(status_code=400, detail="This lab bill is on a consolidated bill; edit that bill instead")

    by_id = {o.id: o for o in orders}
    if {row.order_id for row in req.items} != set(by_id.keys()):
        raise HTTPException(status_code=400, detail="Submit every test on this bill; tests cannot be added or removed here")

    for row in req.items:
        by_id[row.order_id].amount = round(float(row.amount), 2)

    db.commit()

    new_total = round(sum(float(o.amount or 0) for o in orders), 2)
    from app.services.audit_service import log_action
    log_action(
        db, current_user, "edit_bill", "billing", "PatientLabOrder", orders[0].id,
        f"Edited lab bill {orders[0].lab_bill_number or orders[0].order_number}: {reason}",
        details={
            "reason": reason,
            "lab_bill_group_id": orders[0].lab_bill_group_id,
            "total_amount": new_total,
            "order_ids": [o.id for o in orders],
        },
    )

    return {
        "lab_bill_group_id": orders[0].lab_bill_group_id,
        "total_amount": new_total,
        "message": "Lab bill updated",
    }


# ---------------------------------------------------------------------------
# Payment refund / reversal
# ---------------------------------------------------------------------------

class PaymentRefundRequest(BaseModel):
    amount: Optional[float] = Field(None, gt=0, description="Partial refund amount; if omitted, full remaining amount is refunded")
    reason: str = Field(..., min_length=2, max_length=500)


@router.post("/billing/payments/{payment_id}/refund")
async def refund_payment(
    payment_id: int,
    req: PaymentRefundRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Refund (fully or partially) a recorded payment by creating a negative
    Payment row linked back via parent_payment_id. Recomputes bill status."""
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin']):
        raise HTTPException(status_code=403, detail="Only admins can issue refunds")

    original = db.query(Payment).filter(Payment.id == payment_id).first()
    if not original:
        raise HTTPException(status_code=404, detail="Payment not found")
    if (original.amount_paid or 0) <= 0:
        raise HTTPException(status_code=400, detail="Cannot refund a refund row")

    # Sum prior refunds against this original
    prior_refunded = db.query(Payment).filter(Payment.parent_payment_id == original.id).all()
    refunded_so_far = sum(-float(p.amount_paid or 0) for p in prior_refunded)  # refunds are negative
    remaining = float(original.amount_paid) - refunded_so_far
    if remaining <= 0.01:
        raise HTTPException(status_code=400, detail="Payment already fully refunded")

    refund_amount = float(req.amount) if req.amount is not None else remaining
    if refund_amount > remaining + 0.01:
        raise HTTPException(
            status_code=400,
            detail=f"Refund ₹{refund_amount:.2f} exceeds remaining refundable ₹{remaining:.2f}",
        )

    # Build refund payment_number
    today_str = datetime.now().strftime("%Y%m%d")
    rfd_prefix = f"RFD-{today_str}-"
    last = db.query(Payment).filter(Payment.payment_number.like(f"{rfd_prefix}%")).order_by(Payment.id.desc()).first()
    seq = (int(last.payment_number.split("-")[-1]) + 1) if last else 1
    refund_number = f"{rfd_prefix}{seq:04d}"

    refund = Payment(
        payment_number=refund_number,
        bill_id=original.bill_id,
        amount_paid=-round(refund_amount, 2),
        payment_method_name=original.payment_method_name,
        payment_date=datetime.now(),
        notes=f"Refund of payment {original.payment_number}: {req.reason}",
        received_by_id=current_user.id,
        parent_payment_id=original.id,
    )
    db.add(refund)

    # Mark original fully reversed if everything refunded now
    if refund_amount + refunded_so_far >= float(original.amount_paid) - 0.01:
        original.reversed_by_id = current_user.id
        original.reversed_at = datetime.now()
        original.reversal_reason = req.reason

    # Recompute bill status
    bill = db.query(Bill).filter(Bill.id == original.bill_id).first()
    db.flush()
    net_paid = sum(float(p.amount_paid or 0) for p in (bill.payments or []))
    total = float(bill.total_amount or 0)
    if bill.status != "cancelled":
        if net_paid <= 0.01:
            bill.status = "pending"
        elif net_paid >= total - 0.01:
            bill.status = "paid"
        else:
            bill.status = "partial"

    _sync_admission_item_payment_status(bill, db)

    db.commit()

    from app.services.audit_service import log_action
    log_action(db, current_user, "refund_payment", "billing", "Payment", refund.id,
               f"Refunded ₹{refund_amount:.2f} of payment {original.payment_number} (bill {bill.bill_number}): {req.reason}",
               details={
                   "original_payment_id": original.id,
                   "original_payment_number": original.payment_number,
                   "amount_refunded": round(refund_amount, 2),
                   "reason": req.reason,
                   "bill_id": bill.id,
                   "new_bill_status": bill.status,
               })

    return {
        "refund_id": refund.id,
        "refund_number": refund_number,
        "amount_refunded": round(refund_amount, 2),
        "original_payment_id": original.id,
        "bill_status": bill.status,
        "net_paid": net_paid,
        "balance_due": total - net_paid,
        "fully_reversed": original.reversed_at is not None,
        "message": "Refund recorded",
    }


@router.get("/billing/payments/{payment_id}/refund-receipt/pdf")
async def refund_receipt_pdf(
    payment_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Generate a refund receipt PDF for a refund Payment row (negative amount)."""
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin', 'receptionist']):
        raise HTTPException(status_code=403, detail="Not authorized")

    refund = db.query(Payment).filter(Payment.id == payment_id).first()
    if not refund or (refund.amount_paid or 0) >= 0:
        raise HTTPException(status_code=404, detail="Refund payment not found")

    bill = db.query(Bill).filter(Bill.id == refund.bill_id).first()
    patient = db.query(Patient).filter(Patient.id == bill.patient_id).first() if bill else None
    original = db.query(Payment).filter(Payment.id == refund.parent_payment_id).first()
    hospital = db.query(Hospital).filter(Hospital.id == bill.hospital_id).first() if bill else None

    from app.utils.pdf_service import pdf_service
    hospital_info = {
        "name": hospital.name if hospital else "HOSPITAL",
        "address": hospital.address if hospital else "",
        "phone": hospital.phone if hospital else "",
        "email": hospital.email if hospital else "",
    }
    refund_data = {
        "refund_number": refund.payment_number,
        "refund_date": refund.payment_date.strftime("%d/%m/%Y") if refund.payment_date else "",
        "amount": abs(float(refund.amount_paid or 0)),
        "payment_method": refund.payment_method_name or "cash",
        "reason": (refund.notes or "").split(":", 1)[-1].strip() if refund.notes else "",
        "patient_name": f"{patient.first_name} {patient.last_name}" if patient else "Unknown",
        "patient_phone": patient.primary_phone if patient else "",
        "village": (patient.village or "") if patient else "",
        "district": (patient.district or "") if patient else "",
        "bill_number": bill.bill_number if bill else "",
        "original_payment_number": original.payment_number if original else "",
        "original_amount": float(original.amount_paid or 0) if original else 0,
    }
    pdf_buffer = pdf_service.generate_refund_receipt_pdf(refund_data, hospital_info, **pdf_gen_kwargs(db, current_user.hospital_id, 'refund_receipt'))
    from fastapi.responses import Response
    return Response(content=pdf_buffer.getvalue(), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="refund_{refund.payment_number}.pdf"'})


# ---------------------------------------------------------------------------
# Billing reports
# ---------------------------------------------------------------------------

def _report_auth(current_user: User):
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin', 'billing_admin']):
        raise HTTPException(status_code=403, detail="Not authorized to view billing reports")


def _collection_report_auth(current_user: User):
    from app.services.front_desk_expenses import user_can_manage_expenses
    if not user_can_manage_expenses(current_user):
        raise HTTPException(status_code=403, detail="Not authorized to view the daily breakdown")


def _front_desk_expense_summary(
    db, hospital_id, d_from, d_to, bill_type, patient_search, doctor_id, referred_by, received_total,
):
    """Expenses reduce the unfiltered all-modules receipt total only."""
    from app.services.front_desk_expenses import expenses_apply, sum_expenses
    scoped = bool((patient_search or "").strip() or doctor_id or (referred_by or "").strip())
    apply = expenses_apply(bill_type, None) and not scoped
    spent = 0.0
    if apply:
        try:
            spent = sum_expenses(
                db, hospital_id, date.fromisoformat(d_from), date.fromisoformat(d_to),
            )
        except ValueError:
            apply = False
            spent = 0.0
    return {
        "expenses_applied": apply,
        "expenses_total": spent,
        "net_after_expenses": round(float(received_total or 0) - spent, 2),
    }


def _parse_date_range(date_from: Optional[str], date_to: Optional[str]):
    today = datetime.now().date()
    d_to = datetime.strptime(date_to, "%Y-%m-%d").date() if date_to else today
    d_from = datetime.strptime(date_from, "%Y-%m-%d").date() if date_from else (d_to - timedelta(days=30))
    return d_from, d_to


@router.get("/billing/dashboard")
def get_billing_dashboard(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Period overview for the Billing dashboard: billed, receipts, and dues."""
    _report_auth(current_user)
    d_from, d_to = _parse_date_range(date_from, date_to)
    from app.services.billing_dashboard import billing_dashboard
    return billing_dashboard(db, current_user.hospital_id, d_from, d_to)


def _filter_bills_by_module(query, module: Optional[str]):
    from sqlalchemy.sql import false as sql_false
    from app.services.gst_classification import bill_types_for_module
    types = bill_types_for_module(module)
    if types:
        return query.filter(Bill.bill_type.in_(types))
    if module and module not in ("all",):
        return query.filter(sql_false())
    return query


@router.get("/billing/reports/daily-collection")
def report_daily_collection(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    patient_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Per-day collection grouped by payment method.

    Includes the central payment ledger plus tills that store the tender on
    their own rows (OPD, lab, pharmacy cash, canteen, admission deposits).
    Refund rows net against collections so the row reflects net cash in.
    Front-desk expenses are deducted from the all-modules total.
    """
    _collection_report_auth(current_user)
    d_from, d_to = _parse_date_range(date_from, date_to)
    from app.services.collection_by_method import collection_by_method, sources_for
    from app.services.front_desk_expenses import attach_front_desk_expenses
    payload = collection_by_method(
        db,
        current_user.hospital_id,
        d_from,
        d_to,
        sources=sources_for(module=module),
        patient_id=patient_id,
    )
    return attach_front_desk_expenses(
        db,
        current_user.hospital_id,
        payload,
        module=module,
        patient_id=patient_id,
    )


@router.get("/billing/reports/doctor-revenue")
def report_doctor_revenue(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    patient_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Revenue per doctor for consults, admissions, outpatient lab, and pharmacy.

    Lab posted to an admission stays inside admission revenue. Pharmacy posted to
    an admission is Pharmacy (IP), and that amount is taken out of the admission
    column. The pharmacy_ip module shows only those inpatient sales.
    """
    _report_auth(current_user)
    d_from, d_to = _parse_date_range(date_from, date_to)
    from app.services.revenue_reports import doctor_revenue
    return doctor_revenue(
        db, current_user.hospital_id, d_from, d_to,
        module=module, patient_id=patient_id,
    )


@router.get("/billing/reports/patient-revenue")
def report_patient_revenue(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    patient_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Revenue generated by each patient in the period."""
    _report_auth(current_user)
    d_from, d_to = _parse_date_range(date_from, date_to)
    from app.services.revenue_reports import patient_revenue
    return patient_revenue(
        db, current_user.hospital_id, d_from, d_to, patient_id=patient_id,
    )


@router.get("/billing/reports/referral-revenue")
def report_referral_revenue(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    referral_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Revenue generated from each referrer in the period."""
    _report_auth(current_user)
    d_from, d_to = _parse_date_range(date_from, date_to)
    from app.models.referral import Referral
    from app.services.revenue_reports import referral_revenue
    referral_name = None
    if referral_id:
        referral = db.query(Referral).filter(
            Referral.id == referral_id,
            Referral.hospital_id == current_user.hospital_id,
        ).first()
        if not referral:
            raise HTTPException(status_code=404, detail="Referral not found")
        referral_name = referral.name
    return referral_revenue(
        db, current_user.hospital_id, d_from, d_to,
        referral_name=referral_name, referral_id=referral_id,
    )


@router.get("/billing/reports/tax-summary")
def report_tax_summary(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    patient_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Per-day GST/tax register for non-cancelled bills."""
    _report_auth(current_user)
    d_from, d_to = _parse_date_range(date_from, date_to)

    tax_q = db.query(Bill).join(Patient).filter(
        Patient.hospital_id == current_user.hospital_id,
        sql_func.date(Bill.bill_date) >= d_from,
        sql_func.date(Bill.bill_date) <= d_to,
        Bill.status != "cancelled",
        Bill.bill_type != "credit_note",
    )
    if patient_id:
        tax_q = tax_q.filter(Bill.patient_id == patient_id)
    tax_q = _filter_bills_by_module(tax_q, module)
    bills = tax_q.all()

    by_day: dict = {}
    for b in bills:
        day = b.bill_date.date().isoformat() if b.bill_date else "unknown"
        by_day.setdefault(day, {"date": day, "taxable_value": 0.0, "tax_amount": 0.0, "bill_count": 0})
        subtotal = float(b.subtotal or 0)
        discount = float(b.discount_amount or 0)
        tax = float(b.tax_amount or 0)
        by_day[day]["taxable_value"] += max(subtotal - discount, 0)
        by_day[day]["tax_amount"] += tax
        by_day[day]["bill_count"] += 1

    rows = sorted(by_day.values(), key=lambda r: r["date"])
    return {
        "date_from": d_from.isoformat(), "date_to": d_to.isoformat(),
        "rows": [{**r, "taxable_value": round(r["taxable_value"], 2), "tax_amount": round(r["tax_amount"], 2)} for r in rows],
        "totals": {
            "taxable_value": round(sum(r["taxable_value"] for r in rows), 2),
            "tax_amount": round(sum(r["tax_amount"] for r in rows), 2),
            "bill_count": sum(r["bill_count"] for r in rows),
        },
    }


def _gst_dates(date_from, date_to):
    from app.services.gst_report_service import parse_date_range
    return parse_date_range(date_from, date_to)


@router.get("/billing/reports/sales-summary")
def report_sales_summary(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    patient_id: Optional[int] = None,
    group_by: str = Query("day"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Hospital-wide sales with optional module and patient filters."""
    _report_auth(current_user)
    from app.services.gst_report_service import sales_summary
    d_from, d_to = _gst_dates(date_from, date_to)
    return sales_summary(
        db, current_user.hospital_id, d_from, d_to,
        module=module, group_by=group_by, patient_id=patient_id,
    )


@router.get("/billing/reports/outstanding")
def report_outstanding(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    patient_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_report_service import outstanding_by_module
    d_from, d_to = _gst_dates(date_from, date_to)
    return outstanding_by_module(
        db, current_user.hospital_id, d_from, d_to,
        module=module, patient_id=patient_id,
    )


@router.get("/billing/reports/purchase-summary")
def report_purchase_summary(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    group_by: str = Query("day"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_report_service import purchase_summary
    d_from, d_to = _gst_dates(date_from, date_to)
    return purchase_summary(db, current_user.hospital_id, d_from, d_to, group_by=group_by)


@router.get("/billing/reports/bed-occupancy")
def report_bed_occupancy(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Current bed occupancy snapshot (same census as inpatient management reports)."""
    _report_auth(current_user)
    from app.routes.inpatient import _build_census_payload
    return _build_census_payload(db)


@router.get("/billing/reports/doctor-efficiency")
def report_doctor_efficiency(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """IP productivity plus OPD consult counts per doctor."""
    _report_auth(current_user)
    from app.routes.inpatient import _build_doctor_productivity
    d_from, d_to = _parse_date_range(date_from, date_to)
    payload = _build_doctor_productivity(db, d_from, d_to, None)

    appts = db.query(Appointment).join(Patient).filter(
        Patient.hospital_id == current_user.hospital_id,
        Appointment.appointment_date >= d_from,
        Appointment.appointment_date <= datetime.combine(d_to, datetime.max.time()),
        Appointment.payment_status != "cancelled",
    ).all()
    opd_by_doc: dict = {}
    for a in appts:
        doc_id = a.doctor_id or 0
        row = opd_by_doc.setdefault(doc_id, {"opd_consults": 0, "opd_revenue": 0.0})
        row["opd_consults"] += 1
        row["opd_revenue"] += float((a.consultation_fee or 0) + (a.registration_fee or 0))

    by_id = {r["doctor_id"]: r for r in payload.get("rows") or []}
    for doc_id, opd in opd_by_doc.items():
        if not doc_id:
            continue
        if doc_id in by_id:
            by_id[doc_id]["opd_consults"] = opd["opd_consults"]
            by_id[doc_id]["opd_revenue"] = round(opd["opd_revenue"], 2)
        else:
            u = db.query(User).filter(User.id == doc_id).first()
            name = f"Dr. {u.first_name} {u.last_name}" if u else f"User #{doc_id}"
            by_id[doc_id] = {
                "doctor_id": doc_id,
                "doctor_name": name,
                "admissions": 0, "discharges": 0, "deaths": 0,
                "readmissions_30d": 0, "ot_as_surgeon": 0, "ot_as_anaesthetist": 0,
                "visits": 0, "average_los_days": None,
                "visit_fees_billed": 0, "ot_surgeon_fees": 0, "ot_anaesthetist_fees": 0,
                "total_billed_attributable": 0,
                "opd_consults": opd["opd_consults"],
                "opd_revenue": round(opd["opd_revenue"], 2),
            }
    for r in by_id.values():
        r.setdefault("opd_consults", 0)
        r.setdefault("opd_revenue", 0.0)
    rows = sorted(by_id.values(), key=lambda r: -(r.get("opd_consults", 0) + r.get("admissions", 0) + r.get("visits", 0)))
    payload["rows"] = rows
    payload["totals"] = {
        "opd_consults": sum(r.get("opd_consults", 0) for r in rows),
        "opd_revenue": round(sum(r.get("opd_revenue", 0) for r in rows), 2),
        "admissions": sum(r.get("admissions", 0) for r in rows),
        "visits": sum(r.get("visits", 0) for r in rows),
        "ot_as_surgeon": sum(r.get("ot_as_surgeon", 0) for r in rows),
        "total_billed_attributable": round(sum(r.get("total_billed_attributable", 0) for r in rows), 2),
    }
    return payload


@router.get("/billing/reports/monthly-outcomes")
def report_monthly_outcomes(
    month: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """IP monthly occupancy, mortality, readmissions, and length of stay."""
    _report_auth(current_user)
    from app.routes.inpatient import _build_monthly_outcomes
    return _build_monthly_outcomes(db, month)


@router.get("/billing/reports/opd-activity")
def report_opd_activity(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.hub_reports import opd_activity
    d_from, d_to = _parse_date_range(date_from, date_to)
    return opd_activity(db, current_user.hospital_id, d_from, d_to)


@router.get("/billing/reports/lab-volume")
def report_lab_volume(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    test_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.hub_reports import lab_volume
    d_from, d_to = _parse_date_range(date_from, date_to)
    return lab_volume(db, current_user.hospital_id, d_from, d_to, test_id=test_id)


@router.get("/billing/reports/daycare-volume")
def report_daycare_volume(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.hub_reports import daycare_volume
    d_from, d_to = _parse_date_range(date_from, date_to)
    return daycare_volume(db, current_user.hospital_id, d_from, d_to)


@router.get("/billing/reports/canteen-activity")
def report_canteen_activity(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.hub_reports import canteen_activity
    d_from, d_to = _parse_date_range(date_from, date_to)
    return canteen_activity(db, current_user.hospital_id, d_from, d_to)


@router.get("/billing/reports/pharmacy-sales")
def report_pharmacy_sales_ops(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.hub_reports import pharmacy_sales_ops
    d_from, d_to = _parse_date_range(date_from, date_to)
    return pharmacy_sales_ops(db, current_user.hospital_id, d_from, d_to)


@router.get("/billing/reports/pharmacy-stock")
def report_pharmacy_stock_ops(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.hub_reports import pharmacy_stock_ops
    return pharmacy_stock_ops(db, current_user.hospital_id)


@router.get("/billing/reports/physio-summary")
def report_physio_summary(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.hub_reports import physio_summary
    d_from, d_to = _parse_date_range(date_from, date_to)
    return physio_summary(db, current_user.hospital_id, d_from, d_to)


@router.get("/billing/reports/readmissions")
def report_readmissions(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.hub_reports import readmissions
    return readmissions(db, current_user.hospital_id)


@router.get("/billing/reports/mortality")
def report_mortality_hub(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.hub_reports import mortality
    d_from, d_to = _parse_date_range(date_from, date_to)
    return mortality(db, current_user.hospital_id, d_from, d_to)


def _summary_hospital_info(db: Session, hospital_id: int, *, pharmacy: bool = False) -> dict:
    """Hospital letterhead for billing summary PDFs; pharmacy uses provider config when set."""
    from app.utils.export_branding import hospital_brand_dict
    hi = hospital_brand_dict(db, hospital_id)
    if not pharmacy:
        return hi
    settings = db.query(HospitalSettings).filter(
        HospitalSettings.setting_category == "pharmacy_config"
    ).all()
    cfg = {s.setting_key: s.setting_value for s in settings}
    name = (cfg.get("provider_name") or "").strip()
    if name:
        hi = dict(hi)
        hi["name"] = name
        addr_parts = []
        if (cfg.get("provider_address") or "").strip():
            addr_parts.append(cfg["provider_address"].strip())
        city_line = ", ".join(
            p for p in [
                (cfg.get("provider_city") or "").strip(),
                (cfg.get("provider_state") or "").strip(),
                (cfg.get("provider_pincode") or "").strip(),
            ] if p
        )
        if city_line:
            addr_parts.append(city_line)
        if addr_parts:
            hi["address"] = ", ".join(addr_parts)
        if (cfg.get("provider_phone") or "").strip():
            hi["phone"] = cfg["provider_phone"].strip()
        if (cfg.get("gst_number") or "").strip():
            hi["gstin"] = cfg["gst_number"].strip()
    return hi


def _build_summary_xlsx(sheets: list, hospital: dict, meta_rows: list) -> bytes:
    """Branded multi-sheet workbook. sheets = [{title, columns, rows}, ...]."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, Border, Side, PatternFill
    from openpyxl.utils import get_column_letter
    from app.utils.export_branding import apply_workbook_branding

    wb = Workbook()
    header_font = Font(bold=True)
    header_fill = PatternFill("solid", fgColor="E8EEF5")
    thin = Border(
        left=Side(style="thin", color="CCCCCC"),
        right=Side(style="thin", color="CCCCCC"),
        top=Side(style="thin", color="CCCCCC"),
        bottom=Side(style="thin", color="CCCCCC"),
    )

    for idx, sheet in enumerate(sheets):
        ws = wb.active if idx == 0 else wb.create_sheet()
        ws.title = (sheet.get("title") or f"Sheet{idx + 1}")[:31]
        data_header_row = apply_workbook_branding(ws, hospital, meta_rows)
        columns = sheet.get("columns") or []
        rows = sheet.get("rows") or []
        for col, c in enumerate(columns, 1):
            cell = ws.cell(row=data_header_row, column=col, value=c.get("label") or c.get("key"))
            cell.font = header_font
            cell.fill = header_fill
            cell.border = thin
        money_keys = {
            c["key"] for c in columns
            if c.get("align") == "RIGHT" and "count" not in (c.get("key") or "")
        }
        for offset, r in enumerate(rows):
            row_idx = data_header_row + 1 + offset
            for col, c in enumerate(columns, 1):
                key = c["key"]
                val = r.get(key)
                if val is None:
                    val = ""
                cell = ws.cell(row=row_idx, column=col, value=val if val != "" else None)
                cell.border = thin
                if key in money_keys and isinstance(val, (int, float)):
                    cell.number_format = "#,##0.00"
                    cell.alignment = Alignment(horizontal="right")
                elif c.get("align") == "RIGHT":
                    cell.alignment = Alignment(horizontal="right")
        for col, c in enumerate(columns, 1):
            letter = get_column_letter(col)
            width = max(10, min(28, int(float(c.get("width") or 1) * 10)))
            existing = ws.column_dimensions[letter].width or 0
            ws.column_dimensions[letter].width = max(existing, width)
        last = data_header_row + max(len(rows), 0)
        ws.freeze_panes = f"A{data_header_row + 1}"
        if columns:
            end_letter = get_column_letter(len(columns))
            ws.auto_filter.ref = f"A{data_header_row}:{end_letter}{max(data_header_row, last)}"

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue()


@router.get("/billing/reports/sales-summary.pdf")
def report_sales_summary_pdf(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    patient_id: Optional[int] = None,
    group_by: str = Query("day"),
    include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """PDF of sales invoices with GST rate columns and hospital letterhead."""
    from fastapi.responses import Response
    from app.services.gst_report_service import (
        sales_summary, flatten_tax_rate_rows, sales_summary_export_columns,
    )
    from app.utils.pdf_service import PDFService

    _report_auth(current_user)
    d_from, d_to = _gst_dates(date_from, date_to)
    data = sales_summary(
        db, current_user.hospital_id, d_from, d_to,
        module=module, group_by=group_by, patient_id=patient_id,
    )
    rates = data.get("tax_rate_columns") or []
    rows = flatten_tax_rate_rows(data.get("invoices") or [], rates, "amount")
    cols = sales_summary_export_columns(rates)
    hi = _summary_hospital_info(db, current_user.hospital_id, pharmacy=False)
    meta = {
        "Module": module or "all",
        "Bills": data.get("totals", {}).get("count", 0),
    }
    if patient_id:
        meta["Patient ID"] = patient_id
    pdf = PDFService()
    buf = pdf.generate_pharmacy_report_pdf(
        title="SALES SUMMARY",
        period={"from": d_from.isoformat(), "to": d_to.isoformat()},
        columns=cols,
        rows=rows,
        hospital_info=hi,
        meta=meta,
        **pdf_gen_kwargs(
            db, current_user.hospital_id, "billing_sales_summary",
            query_include_header=include_header,
        ),
    )
    return Response(
        content=buf.getvalue(),
        media_type="application/pdf",
        headers={"Content-Disposition": 'inline; filename="sales_summary.pdf"'},
    )


@router.get("/billing/reports/purchase-summary.pdf")
def report_purchase_summary_pdf(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    group_by: str = Query("day"),
    include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """PDF of purchase invoices with GST rate columns and pharmacy/hospital letterhead."""
    from fastapi.responses import Response
    from app.services.gst_report_service import (
        purchase_summary, flatten_tax_rate_rows, purchase_summary_export_columns,
    )
    from app.utils.pdf_service import PDFService

    _report_auth(current_user)
    d_from, d_to = _gst_dates(date_from, date_to)
    data = purchase_summary(db, current_user.hospital_id, d_from, d_to, group_by=group_by)
    rates = data.get("tax_rate_columns") or []
    rows = flatten_tax_rate_rows(
        (data.get("invoices") or []) + (data.get("returns") or []),
        rates,
        "amount",
    )
    cols = purchase_summary_export_columns(rates)
    hi = _summary_hospital_info(db, current_user.hospital_id, pharmacy=True)
    meta = {
        "Documents": data.get("totals", {}).get("count", 0),
    }
    pdf = PDFService()
    buf = pdf.generate_pharmacy_report_pdf(
        title="PURCHASE SUMMARY",
        period={"from": d_from.isoformat(), "to": d_to.isoformat()},
        columns=cols,
        rows=rows,
        hospital_info=hi,
        meta=meta,
        **pdf_gen_kwargs(
            db, current_user.hospital_id, "billing_purchase_summary",
            query_include_header=include_header,
        ),
    )
    return Response(
        content=buf.getvalue(),
        media_type="application/pdf",
        headers={"Content-Disposition": 'inline; filename="purchase_summary.pdf"'},
    )


@router.get("/billing/reports/sales-summary.xlsx")
def report_sales_summary_xlsx(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    patient_id: Optional[int] = None,
    group_by: str = Query("day"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services.gst_report_service import (
        sales_summary, flatten_tax_rate_rows, sales_summary_export_columns,
    )
    from app.utils.export_branding import hospital_brand_dict

    _report_auth(current_user)
    d_from, d_to = _gst_dates(date_from, date_to)
    data = sales_summary(
        db, current_user.hospital_id, d_from, d_to,
        module=module, group_by=group_by, patient_id=patient_id,
    )
    rates = data.get("tax_rate_columns") or []
    hospital = hospital_brand_dict(db, current_user.hospital_id)
    meta = [
        ("Report", "Sales Summary"),
        ("Period", f"{d_from.isoformat()} to {d_to.isoformat()}"),
        ("Module", module or "all"),
    ]
    if patient_id:
        meta.append(("Patient ID", patient_id))
    invoices = flatten_tax_rate_rows(data.get("invoices") or [], rates, "amount")
    content = _build_summary_xlsx(
        [
            {
                "title": "Invoices by tax rate",
                "columns": sales_summary_export_columns(rates),
                "rows": invoices,
            },
        ],
        hospital,
        meta,
    )
    return StreamingResponse(
        BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="sales_summary.xlsx"'},
    )


@router.get("/billing/reports/purchase-summary.xlsx")
def report_purchase_summary_xlsx(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    group_by: str = Query("day"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services.gst_report_service import (
        purchase_summary, flatten_tax_rate_rows, purchase_summary_export_columns,
    )
    from app.utils.export_branding import hospital_brand_dict

    _report_auth(current_user)
    d_from, d_to = _gst_dates(date_from, date_to)
    data = purchase_summary(db, current_user.hospital_id, d_from, d_to, group_by=group_by)
    rates = data.get("tax_rate_columns") or []
    hospital = _summary_hospital_info(db, current_user.hospital_id, pharmacy=True)
    # Ensure brand keys expected by Excel branding
    brand = hospital_brand_dict(db, current_user.hospital_id)
    brand.update({k: v for k, v in hospital.items() if v})
    meta = [
        ("Report", "Purchase Summary"),
        ("Period", f"{d_from.isoformat()} to {d_to.isoformat()}"),
    ]
    invoices = flatten_tax_rate_rows(
        (data.get("invoices") or []) + (data.get("returns") or []),
        rates,
        "amount",
    )
    content = _build_summary_xlsx(
        [
            {
                "title": "Invoices by tax rate",
                "columns": purchase_summary_export_columns(rates),
                "rows": invoices,
            },
        ],
        brand,
        meta,
    )
    return StreamingResponse(
        BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="purchase_summary.xlsx"'},
    )


@router.get("/billing/reports/gst/outward-hsn")
def report_gst_outward_hsn(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_report_service import gst_outward_hsn
    d_from, d_to = _gst_dates(date_from, date_to)
    return gst_outward_hsn(db, current_user.hospital_id, d_from, d_to, module=module)


@router.get("/billing/reports/gst/inward-hsn")
def report_gst_inward_hsn(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_report_service import gst_inward_hsn
    d_from, d_to = _gst_dates(date_from, date_to)
    return gst_inward_hsn(db, current_user.hospital_id, d_from, d_to, module=module)


@router.get("/billing/reports/gst/b2b-b2c")
def report_gst_b2b_b2c(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_report_service import gst_b2b_b2c
    d_from, d_to = _gst_dates(date_from, date_to)
    return gst_b2b_b2c(db, current_user.hospital_id, d_from, d_to, module=module)


@router.get("/billing/reports/gst/exempt")
def report_gst_exempt(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_report_service import gst_exempt_register
    d_from, d_to = _gst_dates(date_from, date_to)
    return gst_exempt_register(db, current_user.hospital_id, d_from, d_to, module=module)


def _gst_working_paper_data(kind: str, db: Session, hospital_id: int, d_from, d_to, module):
    from app.services.gst_report_service import (
        gst_outward_hsn, gst_inward_hsn, gst_b2b_b2c, gst_exempt_register,
        gst_working_paper_export,
    )
    if kind == "outward":
        data = gst_outward_hsn(db, hospital_id, d_from, d_to, module=module)
    elif kind == "inward":
        data = gst_inward_hsn(db, hospital_id, d_from, d_to, module=module)
    elif kind == "b2b":
        data = gst_b2b_b2c(db, hospital_id, d_from, d_to, module=module)
    elif kind == "exempt":
        data = gst_exempt_register(db, hospital_id, d_from, d_to, module=module)
    else:
        raise HTTPException(status_code=400, detail="Unknown GST report")
    return data, gst_working_paper_export(kind, data)


def _gst_working_paper_hospital(db: Session, current_user: User, data: dict, module: Optional[str]):
    from app.utils.export_branding import hospital_brand_dict
    pharmacy = (module or "").lower() in ("pharmacy", "pharmacy_ip")
    hi = dict(_summary_hospital_info(db, current_user.hospital_id, pharmacy=pharmacy))
    brand = hospital_brand_dict(db, current_user.hospital_id)
    brand.update({k: v for k, v in hi.items() if v})
    gstin = (data or {}).get("gstin")
    if gstin:
        brand["gstin"] = gstin
        hi["gstin"] = gstin
    return hi, brand


def _gst_working_paper_xlsx(kind: str, date_from, date_to, module, current_user, db):
    d_from, d_to = _gst_dates(date_from, date_to)
    data, pack = _gst_working_paper_data(kind, db, current_user.hospital_id, d_from, d_to, module)
    _hi, brand = _gst_working_paper_hospital(db, current_user, data, module)
    meta = [
        ("Report", pack["title"]),
        ("Period", f"{d_from.isoformat()} to {d_to.isoformat()}"),
        ("GST registration", data.get("module_label") or module or "all"),
        ("GSTIN", data.get("gstin") or ""),
    ]
    content = _build_summary_xlsx(pack["sheets"], brand, meta)
    filename = f"{pack['filename_slug']}_{_mod_slug(module)}_{d_from.isoformat()}_{d_to.isoformat()}.xlsx"
    return _xlsx_response(content, filename)


def _gst_working_paper_pdf(kind: str, date_from, date_to, module, include_header, current_user, db):
    from fastapi.responses import Response
    from app.utils.pdf_service import PDFService

    d_from, d_to = _gst_dates(date_from, date_to)
    data, pack = _gst_working_paper_data(kind, db, current_user.hospital_id, d_from, d_to, module)
    hi, _brand = _gst_working_paper_hospital(db, current_user, data, module)
    pdf = PDFService()
    buf = pdf.generate_pharmacy_report_pdf(
        title=pack["title"],
        period={"from": d_from.isoformat(), "to": d_to.isoformat()},
        sections=pack["sheets"],
        hospital_info=hi,
        meta={
            "GSTIN": data.get("gstin") or "—",
            "Registration": data.get("module_label") or "All",
        },
        **pdf_gen_kwargs(
            db, current_user.hospital_id, "billing_gst_reports",
            query_include_header=include_header,
        ),
    )
    filename = f"{pack['filename_slug']}.pdf"
    return Response(
        content=buf.getvalue(),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


@router.get("/billing/reports/gst/outward-hsn.xlsx")
def report_gst_outward_hsn_xlsx(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    return _gst_working_paper_xlsx("outward", date_from, date_to, module, current_user, db)


@router.get("/billing/reports/gst/outward-hsn.pdf")
def report_gst_outward_hsn_pdf(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    return _gst_working_paper_pdf("outward", date_from, date_to, module, include_header, current_user, db)


@router.get("/billing/reports/gst/inward-hsn.xlsx")
def report_gst_inward_hsn_xlsx(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    return _gst_working_paper_xlsx("inward", date_from, date_to, module, current_user, db)


@router.get("/billing/reports/gst/inward-hsn.pdf")
def report_gst_inward_hsn_pdf(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    return _gst_working_paper_pdf("inward", date_from, date_to, module, include_header, current_user, db)


@router.get("/billing/reports/gst/b2b-b2c.xlsx")
def report_gst_b2b_b2c_xlsx(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    return _gst_working_paper_xlsx("b2b", date_from, date_to, module, current_user, db)


@router.get("/billing/reports/gst/b2b-b2c.pdf")
def report_gst_b2b_b2c_pdf(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    return _gst_working_paper_pdf("b2b", date_from, date_to, module, include_header, current_user, db)


@router.get("/billing/reports/gst/exempt.xlsx")
def report_gst_exempt_xlsx(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    return _gst_working_paper_xlsx("exempt", date_from, date_to, module, current_user, db)


@router.get("/billing/reports/gst/exempt.pdf")
def report_gst_exempt_pdf(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    module: Optional[str] = None,
    include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    return _gst_working_paper_pdf("exempt", date_from, date_to, module, include_header, current_user, db)


@router.get("/billing/reports/gst/cdnr")
def report_gst_cdnr(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_report_service import gst_cdnr
    d_from, d_to = _gst_dates(date_from, date_to)
    return gst_cdnr(db, current_user.hospital_id, d_from, d_to)


def _gst_hospital(db: Session, current_user: User):
    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    if not hospital:
        hospital = db.query(Hospital).first()
    return hospital


def _gst_return_dates(year, month, date_from, date_to):
    from app.services.gst_return_forms import parse_return_period
    return parse_return_period(year, month, date_from, date_to)


def _gst_module(module: Optional[str]) -> Optional[str]:
    from app.services.gst_return_forms import normalize_module
    return normalize_module(module)


def _mod_slug(module: Optional[str]) -> str:
    return _gst_module(module) or "all"


def _xlsx_response(content: bytes, filename: str):
    return StreamingResponse(
        BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/billing/reports/gst/gstr1")
def report_gstr1(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_return_forms import gstr1_return
    d_from, d_to = _gst_return_dates(year, month, date_from, date_to)
    return gstr1_return(db, _gst_hospital(db, current_user), d_from, d_to, module=_gst_module(module))


@router.get("/billing/reports/gst/gstr1.xlsx")
def report_gstr1_xlsx(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_return_forms import gstr1_return
    from app.services.gst_excel_export import build_gstr1_workbook
    d_from, d_to = _gst_return_dates(year, month, date_from, date_to)
    hospital = _gst_hospital(db, current_user)
    data = gstr1_return(db, hospital, d_from, d_to, module=_gst_module(module))
    filename = f"GSTR1_{_mod_slug(module)}_{d_from.isoformat()}_{d_to.isoformat()}.xlsx"
    return _xlsx_response(build_gstr1_workbook(data), filename)


@router.get("/billing/reports/gst/gstr2")
def report_gstr2(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_return_forms import gstr2_books
    d_from, d_to = _gst_return_dates(year, month, date_from, date_to)
    return gstr2_books(db, _gst_hospital(db, current_user), d_from, d_to, module=_gst_module(module))


@router.get("/billing/reports/gst/gstr2.xlsx")
def report_gstr2_xlsx(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_return_forms import gstr2_books
    from app.services.gst_excel_export import build_gstr2_workbook
    d_from, d_to = _gst_return_dates(year, month, date_from, date_to)
    hospital = _gst_hospital(db, current_user)
    data = gstr2_books(db, hospital, d_from, d_to, module=_gst_module(module))
    filename = f"GSTR2_books_{_mod_slug(module)}_{d_from.isoformat()}_{d_to.isoformat()}.xlsx"
    return _xlsx_response(build_gstr2_workbook(data), filename)


@router.get("/billing/reports/gst/gstr3b")
def report_gstr3b(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_report_service import gstr3b_summary
    d_from, d_to = _gst_return_dates(year, month, date_from, date_to)
    return gstr3b_summary(db, current_user.hospital_id, d_from, d_to, module=_gst_module(module))


@router.get("/billing/reports/gst/gstr3b.xlsx")
def report_gstr3b_xlsx(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_report_service import gstr3b_summary
    from app.services.gst_excel_export import build_gstr3b_workbook
    d_from, d_to = _gst_return_dates(year, month, date_from, date_to)
    data = gstr3b_summary(db, current_user.hospital_id, d_from, d_to, module=_gst_module(module))
    filename = f"GSTR3B_{_mod_slug(module)}_{d_from.isoformat()}_{d_to.isoformat()}.xlsx"
    return _xlsx_response(build_gstr3b_workbook(data), filename)


@router.get("/billing/reports/gst/gstr3b.pdf")
def report_gstr3b_pdf(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
    module: Optional[str] = None,
    include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from fastapi.responses import Response
    from app.services.gst_report_service import gstr3b_summary
    from app.utils.pdf_service import PDFService

    _report_auth(current_user)
    d_from, d_to = _gst_return_dates(year, month, date_from, date_to)
    data = gstr3b_summary(db, current_user.hospital_id, d_from, d_to, module=_gst_module(module))
    hi = dict(_summary_hospital_info(db, current_user.hospital_id, pharmacy=False))
    if data.get("hospital", {}).get("gstin"):
        hi["gstin"] = data["hospital"]["gstin"]
    pdf = PDFService()
    buf = pdf.generate_gstr3b_pdf(
        data, hi,
        **pdf_gen_kwargs(
            db, current_user.hospital_id, "billing_gstr3b",
            query_include_header=include_header,
        ),
    )
    return Response(
        content=buf.getvalue(),
        media_type="application/pdf",
        headers={"Content-Disposition": 'inline; filename="GSTR3B.pdf"'},
    )


@router.get("/billing/reports/gst/gstr9")
def report_gstr9(
    fy_start: Optional[int] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_return_forms import gstr9_annual
    today = date.today()
    year = int(fy_start) if fy_start else (today.year if today.month >= 4 else today.year - 1)
    return gstr9_annual(db, _gst_hospital(db, current_user), year, module=_gst_module(module))


@router.get("/billing/reports/gst/gstr9.xlsx")
def report_gstr9_xlsx(
    fy_start: Optional[int] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _report_auth(current_user)
    from app.services.gst_return_forms import gstr9_annual
    from app.services.gst_excel_export import build_gstr9_workbook
    today = date.today()
    year = int(fy_start) if fy_start else (today.year if today.month >= 4 else today.year - 1)
    data = gstr9_annual(db, _gst_hospital(db, current_user), year, module=_gst_module(module))
    filename = f"GSTR9_{_mod_slug(module)}_FY{year}_{year + 1}.xlsx"
    return _xlsx_response(build_gstr9_workbook(data), filename)


@router.get("/billing/reports/gst/audit.xlsx")
def report_gst_audit_xlsx(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
    module: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """CA-ready multi-sheet GST audit workbook (all working papers)."""
    _report_auth(current_user)
    from app.services.gst_excel_export import build_gst_audit_workbook
    d_from, d_to = _gst_return_dates(year, month, date_from, date_to)
    hospital = _gst_hospital(db, current_user)
    selected = _gst_module(module)
    content = build_gst_audit_workbook(db, hospital, d_from, d_to, module=selected)
    filename = f"gst_audit_{_mod_slug(module)}_{d_from.isoformat()}_{d_to.isoformat()}.xlsx"
    return _xlsx_response(content, filename)


# ---------------------------------------------------------------------------
# Consolidated billing — combine multiple OPD + lab charges into one Bill
# ---------------------------------------------------------------------------

def _consolidate_amount_apt(a: Appointment) -> float:
    """What a consolidated bill should charge for this consultation.

    Ledger rows (amount_paid set) carry only the outstanding balance, so money
    already collected is not billed twice. Legacy rows keep the historical
    gross consultation + registration amount.
    """
    if a.amount_paid is not None:
        return _svc_pay.balance_due(_svc_pay.APPOINTMENT, a)
    return float((a.consultation_fee or 0) + (a.registration_fee or 0))


def _consolidate_amount_lab(o: PatientLabOrder, test) -> float:
    if o.amount_paid is not None:
        return _svc_pay.balance_due(_svc_pay.LAB_ORDER, o)
    # Snapshotted order.amount wins. Older rows that never stored it fall back to the catalog price.
    amount = float(o.amount or 0)
    if amount <= 0 and not getattr(o, "rate_card_id", None) and test:
        amount = float(test.cost or 0)
    return amount


@router.get("/billing/consolidate/preview")
async def consolidate_preview(
    patient_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List a patient's unbilled / pending consultations and lab orders that
    can be folded into a single consolidated bill."""
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin', 'receptionist']):
        raise HTTPException(status_code=403, detail="Not authorized")

    patient = db.query(Patient).filter(Patient.id == patient_id).first()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")

    # Consultations / appointments still owing payment
    appts = db.query(Appointment).filter(
        Appointment.patient_id == patient_id,
        Appointment.payment_status.in_(["pending", "partial"]),
    ).order_by(Appointment.appointment_date.desc()).all()
    consultations = [
        {
            "id": a.id,
            "appointment_number": a.appointment_number,
            "date": a.appointment_date.isoformat() if a.appointment_date else None,
            "consultation_fee": float(a.consultation_fee or 0),
            "registration_fee": float(a.registration_fee or 0),
            "total": _consolidate_amount_apt(a),
            "amount_paid": _svc_pay.effective_paid(_svc_pay.APPOINTMENT, a) if a.amount_paid is not None else 0.0,
            "payment_status": a.payment_status,
        }
        for a in appts if _consolidate_amount_apt(a) > 0
    ]

    lab_orders = db.query(PatientLabOrder).filter(
        PatientLabOrder.patient_id == patient_id,
        PatientLabOrder.payment_status.in_(["pending", "partial"]),
    ).all()
    labs = []
    for o in lab_orders:
        if getattr(o, "bill_to", None) == "partner":
            continue
        test = db.query(LabTest).filter(LabTest.id == o.test_id).first()
        amount = _consolidate_amount_lab(o, test)
        if not test or amount <= 0:
            continue
        labs.append({
            "id": o.id,
            "order_number": o.order_number,
            "test_name": test.name,
            "test_code": test.test_code,
            "cost": amount,
            "payment_status": o.payment_status,
        })

    total_consult = sum(c["total"] for c in consultations)
    total_lab = sum(l["cost"] for l in labs)
    return {
        "patient_id": patient.id,
        "patient_name": f"{patient.first_name} {patient.last_name}",
        "consultations": consultations,
        "lab_orders": labs,
        "totals": {
            "consultation": total_consult,
            "lab": total_lab,
            "grand": total_consult + total_lab,
        },
    }


class ConsolidateBillRequest(BaseModel):
    patient_id: int
    consultation_ids: List[int] = Field(default_factory=list)
    lab_order_ids: List[int] = Field(default_factory=list)
    notes: Optional[str] = None


@router.post("/billing/consolidate")
async def create_consolidated_bill(
    req: ConsolidateBillRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a single Bill row consolidating selected consultations + lab
    orders for a patient. Marks source rows as payment_status='consolidated'
    so they drop out of future consolidation previews."""
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin', 'receptionist']):
        raise HTTPException(status_code=403, detail="Not authorized")
    if not req.consultation_ids and not req.lab_order_ids:
        raise HTTPException(status_code=400, detail="Pick at least one consultation or lab order")

    patient = db.query(Patient).filter(Patient.id == req.patient_id).first()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")

    today_str = datetime.now().strftime("%Y%m%d")
    cb_prefix = f"CB-{today_str}-"
    last = db.query(Bill).filter(Bill.bill_number.like(f"{cb_prefix}%")).order_by(Bill.id.desc()).first()
    seq = (int(last.bill_number.split("-")[-1]) + 1) if last else 1
    bill_number = f"{cb_prefix}{seq:04d}"

    bill = Bill(
        bill_number=bill_number,
        patient_id=patient.id,
        bill_type="consolidated",
        bill_subtype="final",
        reference_id=0,
        subtotal=0,
        tax_amount=0,
        discount_amount=0,
        total_amount=0,
        status="pending",
        bill_date=datetime.now(),
        created_by_id=current_user.id,
        hospital_id=patient.hospital_id,
        notes=req.notes or None,
    )
    db.add(bill)
    db.flush()

    subtotal = 0.0
    appts_to_mark = []
    for aid in req.consultation_ids:
        a = db.query(Appointment).filter(Appointment.id == aid, Appointment.patient_id == patient.id).first()
        if not a:
            continue
        if a.payment_status not in ("pending", "partial"):
            continue
        amount = _consolidate_amount_apt(a)
        if amount <= 0:
            continue
        db.add(BillItem(
            bill_id=bill.id,
            item_type="consultation",
            item_name=f"Consultation {a.appointment_number}",
            item_code=f"APT-{a.id}",
            quantity=1,
            unit_price=amount,
            total_price=amount,
        ))
        subtotal += amount
        appts_to_mark.append(a)

    labs_to_mark = []
    for lid in req.lab_order_ids:
        o = db.query(PatientLabOrder).filter(PatientLabOrder.id == lid, PatientLabOrder.patient_id == patient.id).first()
        if not o:
            continue
        if o.payment_status not in ("pending", "partial"):
            continue
        if getattr(o, "bill_to", None) == "partner":
            continue
        test = db.query(LabTest).filter(LabTest.id == o.test_id).first()
        amount = _consolidate_amount_lab(o, test)
        if not test or amount <= 0:
            continue
        db.add(BillItem(
            bill_id=bill.id,
            item_type="lab_test",
            item_name=test.name,
            item_code=f"LAB-{o.id}",
            quantity=1,
            unit_price=amount,
            total_price=amount,
        ))
        subtotal += amount
        labs_to_mark.append(o)

    if subtotal <= 0:
        db.rollback()
        raise HTTPException(status_code=400, detail="Selected items resolved to zero billable amount")

    bill.subtotal = round(subtotal, 2)
    bill.total_amount = round(subtotal, 2)

    for a in appts_to_mark:
        a.payment_status = "consolidated"
    for o in labs_to_mark:
        o.payment_status = "consolidated"

    db.commit()
    db.refresh(bill)

    from app.services.audit_service import log_action
    log_action(db, current_user, "create_consolidated_bill", "billing", "Bill", bill.id,
               f"Created consolidated bill {bill_number} for {patient.first_name} {patient.last_name} "
               f"({len(appts_to_mark)} consultations + {len(labs_to_mark)} lab orders, ₹{subtotal:.2f})",
               details={
                   "patient_id": patient.id,
                   "consultation_ids": [a.id for a in appts_to_mark],
                   "lab_order_ids": [o.id for o in labs_to_mark],
                   "total": round(subtotal, 2),
               })

    return {
        "bill_id": bill.id,
        "bill_number": bill_number,
        "total_amount": bill.total_amount,
        "consultations_count": len(appts_to_mark),
        "lab_orders_count": len(labs_to_mark),
        "message": "Consolidated bill created",
    }


# ---------------------------------------------------------------------------
# Credit notes
# ---------------------------------------------------------------------------

class CreditNoteItemRequest(BaseModel):
    item_name: str = Field(..., min_length=1, max_length=200)
    item_code: Optional[str] = None
    quantity: int = Field(1, gt=0)
    unit_price: float = Field(..., gt=0)


class CreditNoteRequest(BaseModel):
    items: List[CreditNoteItemRequest] = Field(..., min_length=1)
    reason: str = Field(..., min_length=2, max_length=500)


@router.post("/billing/bills/{bill_id}/credit-note")
async def issue_credit_note(
    bill_id: int,
    req: CreditNoteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Issue a credit note against a bill. Creates a new Bill row with
    bill_type='credit_note', negative total, parent_bill_id pointing to the
    original. Also records a 'credit_note' Payment on the original bill so
    the balance reduces and status recomputes."""
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin']):
        raise HTTPException(status_code=403, detail="Only admins can issue credit notes")

    parent = db.query(Bill).filter(Bill.id == bill_id).first()
    if not parent:
        raise HTTPException(status_code=404, detail="Bill not found")
    if parent.bill_type == "credit_note":
        raise HTTPException(status_code=400, detail="Cannot issue a credit note against another credit note")
    if parent.status == "cancelled":
        raise HTTPException(status_code=400, detail="Cannot issue a credit note for a cancelled bill")

    # Compute net amount available to credit: remaining balance OR remaining total minus prior CNs
    prior_cn_amount = sum(
        abs(float(cn.total_amount or 0))
        for cn in db.query(Bill).filter(Bill.parent_bill_id == parent.id, Bill.bill_type == "credit_note").all()
    )
    parent_total = float(parent.total_amount or 0)
    creditable = parent_total - prior_cn_amount
    if creditable <= 0.01:
        raise HTTPException(status_code=400, detail="Bill already fully credited")

    cn_subtotal = round(sum(it.quantity * it.unit_price for it in req.items), 2)
    if cn_subtotal > creditable + 0.01:
        raise HTTPException(
            status_code=400,
            detail=f"Credit note amount ₹{cn_subtotal:.2f} exceeds creditable balance ₹{creditable:.2f}",
        )

    # Build credit note bill_number
    today_str = datetime.now().strftime("%Y%m%d")
    cn_prefix = f"CN-{today_str}-"
    last = db.query(Bill).filter(Bill.bill_number.like(f"{cn_prefix}%")).order_by(Bill.id.desc()).first()
    seq = (int(last.bill_number.split("-")[-1]) + 1) if last else 1
    cn_number = f"{cn_prefix}{seq:04d}"

    cn = Bill(
        bill_number=cn_number,
        patient_id=parent.patient_id,
        bill_type="credit_note",
        bill_subtype="final",
        reference_id=parent.id,
        parent_bill_id=parent.id,
        subtotal=-cn_subtotal,
        tax_amount=0,
        discount_amount=0,
        total_amount=-cn_subtotal,
        status="paid",  # CN itself is "settled" immediately upon issue
        bill_date=datetime.now(),
        created_by_id=current_user.id,
        hospital_id=parent.hospital_id,
        notes=f"Credit note for bill {parent.bill_number}: {req.reason}",
    )
    db.add(cn)
    db.flush()

    for it in req.items:
        db.add(BillItem(
            bill_id=cn.id,
            item_type="credit",
            item_name=it.item_name,
            item_code=it.item_code,
            quantity=it.quantity,
            unit_price=it.unit_price,
            total_price=round(it.quantity * it.unit_price, 2),
        ))

    # Record a Payment-style entry on the parent so balance reduces and status recomputes.
    today_str2 = datetime.now().strftime("%Y%m%d")
    pay_prefix = f"PAY-{today_str2}-"
    last_pay = db.query(Payment).filter(Payment.payment_number.like(f"{pay_prefix}%")).order_by(Payment.id.desc()).first()
    pay_seq = (int(last_pay.payment_number.split("-")[-1]) + 1) if last_pay else 1
    db.add(Payment(
        payment_number=f"{pay_prefix}{pay_seq:04d}",
        bill_id=parent.id,
        amount_paid=cn_subtotal,
        payment_method_name="credit_note",
        payment_date=datetime.now(),
        notes=f"Credit note {cn_number}: {req.reason}",
        received_by_id=current_user.id,
    ))

    db.flush()
    # Recompute parent status
    parent_paid = sum(float(p.amount_paid or 0) for p in (parent.payments or []))
    if parent.status != "cancelled":
        if parent_paid <= 0.01:
            parent.status = "pending"
        elif parent_paid >= parent_total - 0.01:
            parent.status = "paid"
        else:
            parent.status = "partial"

    _sync_admission_item_payment_status(parent, db)

    db.commit()

    from app.services.audit_service import log_action
    log_action(db, current_user, "issue_credit_note", "billing", "Bill", cn.id,
               f"Issued credit note {cn_number} for ₹{cn_subtotal:.2f} against bill {parent.bill_number}: {req.reason}",
               details={"parent_bill_id": parent.id, "amount": cn_subtotal, "reason": req.reason})

    return {
        "credit_note_id": cn.id,
        "credit_note_number": cn_number,
        "amount": cn_subtotal,
        "parent_bill_id": parent.id,
        "parent_bill_status": parent.status,
        "parent_balance_due": parent_total - parent_paid,
        "message": "Credit note issued",
    }


@router.get("/billing/bills/{bill_id}/pdf")
async def get_bill_pdf(
    bill_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Generic PDF for any Bill row (procedure / consolidated / etc.).

    Pharmacy catch-up (and any central Bill with bill_type='pharmacy') uses the
    same retail invoice layout as the pharmacy module so qty / price / total
    columns match POS prints. Other bill types use the OPD `generate_bill_pdf`.
    """
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin', 'receptionist', 'doctor']):
        raise HTTPException(status_code=403, detail="Not authorized")

    bill = db.query(Bill).filter(Bill.id == bill_id).first()
    if not bill:
        raise HTTPException(status_code=404, detail="Bill not found")

    patient = db.query(Patient).filter(Patient.id == bill.patient_id).first()
    hospital = db.query(Hospital).filter(Hospital.id == bill.hospital_id).first()
    items = db.query(BillItem).filter(BillItem.bill_id == bill.id).all()
    payments = db.query(Payment).filter(Payment.bill_id == bill.id).all()
    paid = sum(float(p.amount_paid or 0) for p in payments)
    created_by = db.query(User).filter(User.id == bill.created_by_id).first() if bill.created_by_id else None
    prepared_by = (f"{created_by.first_name} {created_by.last_name}".strip()
                   or created_by.username) if created_by else ""

    from app.utils.pdf_service import pdf_service
    from fastapi.responses import Response

    # Pharmacy central bills (incl. financial catch-up): retail invoice layout.
    if (bill.bill_type or "").lower() == "pharmacy":
        from app.routes.pharmacy import _pharmacy_hospital_info_for_pdf

        def _qty_display(q) -> str:
            try:
                qf = float(q or 0)
            except (TypeError, ValueError):
                return str(q or 0)
            if qf.is_integer():
                return f"{int(qf)}"
            return f"{qf:g}"

        payment_type = (payments[0].payment_method_name if payments else "cash") or "cash"
        sale_items = []
        for it in items:
            qty = float(it.quantity or 0) or 1.0
            rate = float(it.unit_price or 0)
            line_total = float(it.total_price or 0)
            if not rate and qty:
                rate = round(line_total / qty, 2)
            sale_items.append({
                "medicine_name": it.item_name or "",
                "manufacturer": "",
                "schedule": "",
                "batch_number": "",
                "expiry_date": None,
                "hsn_code": it.item_code or "",
                "sgst_pct": 0,
                "cgst_pct": 0,
                "quantity": qty,
                "qty_display": _qty_display(qty),
                "rate": rate,
                "line_total": line_total,
            })
        grand = float(bill.total_amount or 0)
        sale_data = {
            "sale_number": bill.bill_number,
            "sale_date": bill.bill_date,
            "payment_type": payment_type,
            "status": "completed",
            "sales_type": "OP Sales",
            "category": payment_type.upper(),
            "patient_name": (
                f"{patient.first_name} {patient.last_name}".strip() if patient else "Unknown"
            ),
            "doctor_name": "",
            "uhid": (patient.mrn or "") if patient else "",
            "opno": "0",
            "ipno": "0",
            "items": sale_items,
            "subtotal": float(bill.subtotal or 0),
            "discount_total": float(bill.discount_amount or 0),
            "tax_total": float(bill.tax_amount or 0),
            "grand_total": grand,
            "sgst_tax": 0.0,
            "cgst_tax": 0.0,
            "total_amt": round(sum(float(i["line_total"]) for i in sale_items), 2) or grand,
            "net_amt": grand,
            "paid_amt": paid if paid > 0.01 else grand,
            "prepared_by": (prepared_by or "PHARMACY").upper(),
            "printed_by": (prepared_by or "PHARMACY").upper(),
        }
        hi = _pharmacy_hospital_info_for_pdf(db, bill.hospital_id or current_user.hospital_id)
        buf = pdf_service.generate_pharmacy_sale_invoice_pdf(
            sale_data, hi,
            **pdf_gen_kwargs(db, current_user.hospital_id, 'pharmacy_sale_invoice'),
        )
        return Response(
            content=buf.getvalue(), media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{bill.bill_number}.pdf"'},
        )

    # Hide Paid/Balance for fresh unpaid bills (procedure / consolidated /
    # any bill that has no payments yet) — the printed bill should read as
    # an invoice, not a paid receipt.
    hide_payment_summary = (paid <= 0.01)
    bill_data = {
        "bill_number": bill.bill_number,
        "bill_date": bill.bill_date.isoformat() if bill.bill_date else "",
        "patient_name": f"{patient.first_name} {patient.last_name}" if patient else "Unknown",
        "patient_age": getattr(patient, 'age', None) if patient else None,
        "patient_gender": patient.gender if patient else "",
        "patient_phone": patient.primary_phone if patient else "",
        "mrn": (patient.mrn or "") if patient else "",
        "village": (patient.village or "") if patient else "",
        "district": (patient.district or "") if patient else "",
        "payment_method": (payments[0].payment_method_name if payments else "Cash"),
        "items": [
            {"item_name": it.item_name, "item_code": it.item_code or "",
             "quantity": it.quantity, "total_price": float(it.total_price or 0)}
            for it in items
        ],
        "subtotal": float(bill.subtotal or 0),
        "discount_amount": float(bill.discount_amount or 0),
        "tax_amount": float(bill.tax_amount or 0),
        "total_amount": float(bill.total_amount or 0),
        "amount_paid": paid,
        "balance_due": float(bill.total_amount or 0) - paid,
        "hide_payment_summary": hide_payment_summary,
        "prepared_by": prepared_by,
        "referred_by": bill.referred_by or "",
        "notes": bill.notes or "",
    }
    hospital_info = {
        "name": hospital.name if hospital else "HOSPITAL",
        "address": hospital.address if hospital else "",
        "phone": hospital.phone if hospital else "",
        "email": hospital.email if hospital else "",
        "logo_url": getattr(hospital, "logo_url", "") if hospital else "",
        "hospital_subname": getattr(hospital, "hospital_subname", "") if hospital else "",
    }
    from app.utils.pdf_layout import stamp_patient_pdf_fields
    stamp_patient_pdf_fields(bill_data, patient)
    buf = pdf_service.generate_bill_pdf(bill_data, hospital_info, **bill_pdf_gen_kwargs(db, current_user.hospital_id, 'opd_bill'))
    return Response(content=buf.getvalue(), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{bill.bill_number}.pdf"'})

@router.get("/billing/bills/{bill_id}/credit-note/pdf")
async def credit_note_pdf(
    bill_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """PDF for a credit-note Bill row."""
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin', 'receptionist']):
        raise HTTPException(status_code=403, detail="Not authorized")

    cn = db.query(Bill).filter(Bill.id == bill_id, Bill.bill_type == "credit_note").first()
    if not cn:
        raise HTTPException(status_code=404, detail="Credit note not found")

    parent = db.query(Bill).filter(Bill.id == cn.parent_bill_id).first() if cn.parent_bill_id else None
    patient = db.query(Patient).filter(Patient.id == cn.patient_id).first()
    hospital = db.query(Hospital).filter(Hospital.id == cn.hospital_id).first()
    items = db.query(BillItem).filter(BillItem.bill_id == cn.id).all()

    from app.utils.pdf_service import pdf_service
    hospital_info = {
        "name": hospital.name if hospital else "HOSPITAL",
        "address": hospital.address if hospital else "",
        "phone": hospital.phone if hospital else "",
        "email": hospital.email if hospital else "",
    }
    cn_data = {
        "credit_note_number": cn.bill_number,
        "credit_note_date": cn.bill_date.strftime("%d/%m/%Y") if cn.bill_date else "",
        "amount": abs(float(cn.total_amount or 0)),
        "reason": (cn.notes or "").split(":", 1)[-1].strip() if cn.notes else "",
        "patient_name": f"{patient.first_name} {patient.last_name}" if patient else "Unknown",
        "patient_phone": patient.primary_phone if patient else "",
        "village": (patient.village or "") if patient else "",
        "district": (patient.district or "") if patient else "",
        "parent_bill_number": parent.bill_number if parent else "",
        "parent_bill_total": float(parent.total_amount or 0) if parent else 0,
        "items": [
            {"name": it.item_name, "code": it.item_code or "", "qty": it.quantity,
             "unit_price": float(it.unit_price), "total": float(it.total_price)}
            for it in items
        ],
    }
    pdf_buffer = pdf_service.generate_credit_note_pdf(cn_data, hospital_info, **pdf_gen_kwargs(db, current_user.hospital_id, 'credit_note'))
    from fastapi.responses import Response
    return Response(content=pdf_buffer.getvalue(), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{cn.bill_number}.pdf"'})

# ---------------------------------------------------------------------------
# Collect payment on non-Bill rows of the central billing list
# (APT-*, LBG-*, LAB-*, PHARM-*, CAN-*). Bill-table rows keep using
# POST /billing/bills/{bill_id}/payment.
# ---------------------------------------------------------------------------

class ServiceRowPaymentIn(BaseModel):
    amount: float = Field(..., gt=0)
    payment_method: str = Field(default="cash", max_length=50)
    reference: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = Field(None, max_length=500)


def _require_collect_role(current_user: User) -> None:
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin', 'receptionist', 'frontdesk', 'billing_admin']):
        raise HTTPException(status_code=403, detail="Not authorized")


def _service_row_targets(db: Session, row_id: str, hospital_id: int):
    """Resolve a billing-list row id to (source_type, [objects], label)."""
    prefix, _, key = (row_id or "").partition("-")
    if not key:
        raise HTTPException(status_code=400, detail="Unknown bill row")
    if prefix == "APT":
        apt = db.query(Appointment).join(Patient).filter(
            Appointment.id == int(key), Patient.hospital_id == hospital_id,
        ).first()
        if not apt:
            raise HTTPException(status_code=404, detail="Consultation bill not found")
        return _svc_pay.APPOINTMENT, [apt], apt.appointment_number
    if prefix in ("LBG", "LAB"):
        q = db.query(PatientLabOrder).join(Patient).filter(Patient.hospital_id == hospital_id)
        if prefix == "LBG":
            orders = q.filter(PatientLabOrder.lab_bill_group_id == key).order_by(PatientLabOrder.id).all()
        else:
            orders = q.filter(PatientLabOrder.id == int(key)).all()
        orders = [
            o for o in orders
            if (o.bill_to or "patient") == "patient" and o.admission_id is None
        ]
        if not orders:
            raise HTTPException(status_code=404, detail="Lab bill not found")
        return _svc_pay.LAB_ORDER, orders, (orders[0].lab_bill_number or orders[0].order_number)
    if prefix == "PHARM":
        sale = db.query(PharmacySale).filter(
            PharmacySale.id == int(key), PharmacySale.hospital_id == hospital_id,
        ).first()
        if not sale:
            raise HTTPException(status_code=404, detail="Pharmacy sale not found")
        if (sale.billing_mode or "cash_at_pharmacy") != "cash_at_pharmacy":
            raise HTTPException(status_code=400, detail="Inpatient sales are settled on the admission bill")
        return _svc_pay.PHARMACY_SALE, [sale], sale.sale_number
    if prefix == "CAN":
        from app.models.canteen import CanteenSale
        sale = db.query(CanteenSale).filter(
            CanteenSale.id == int(key), CanteenSale.hospital_id == hospital_id,
        ).first()
        if not sale:
            raise HTTPException(status_code=404, detail="Canteen sale not found")
        return _svc_pay.CANTEEN_SALE, [sale], sale.sale_number
    raise HTTPException(status_code=400, detail="This bill uses the standard bill payment endpoint")


def _service_row_payload(db: Session, row_id: str, source_type: str, objs, label: str) -> dict:
    total = round(sum(_svc_pay.total_for(source_type, o) for o in objs), 2)
    paid = round(sum(_svc_pay.effective_paid(source_type, o) for o in objs), 2)
    due = round(sum(_svc_pay.balance_due(source_type, o) for o in objs), 2)
    rows = _svc_pay.payments_for(db, source_type, [o.id for o in objs])
    merged = {}
    for r in rows:
        k = (r.payment_date, r.payment_method, r.reference)
        if k in merged:
            merged[k]["amount"] = round(merged[k]["amount"] + float(r.amount or 0), 2)
        else:
            merged[k] = _svc_pay.payment_rows_json([r])[0]
    if due <= _svc_pay.EPS:
        state = "paid"
    elif paid > _svc_pay.EPS:
        state = "partial"
    else:
        state = "pending"
    states = {_svc_pay.payment_state(source_type, o) for o in objs}
    if states and states <= {"cancelled", "refunded"}:
        state = "cancelled"
    return {
        "row_id": row_id,
        "reference": label,
        "source_type": source_type,
        "total_amount": total,
        "amount_paid": min(paid, total) if total > 0 else paid,
        "balance_due": due,
        "payment_state": state,
        "payments": list(merged.values()),
    }


@router.get("/billing/rows/{row_id}/payments")
async def get_service_row_payments(
    row_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Paid / balance / receipts for a consultation, lab, pharmacy or canteen row."""
    _require_collect_role(current_user)
    st, objs, label = _service_row_targets(db, row_id, current_user.hospital_id)
    return _service_row_payload(db, row_id, st, objs, label)


@router.post("/billing/rows/{row_id}/payments")
async def collect_service_row_payment(
    row_id: str,
    req: ServiceRowPaymentIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Collect full or partial payment on a consultation, lab, pharmacy or canteen row."""
    _require_collect_role(current_user)
    st, objs, label = _service_row_targets(db, row_id, current_user.hospital_id)
    if st == _svc_pay.CANTEEN_SALE and req.payment_method not in ("cash", "upi", "card"):
        raise HTTPException(status_code=400, detail="Canteen accepts cash, UPI or card")
    kw = dict(
        method=req.payment_method, received_by_id=current_user.id,
        hospital_id=current_user.hospital_id, when=datetime.now(),
        reference=req.reference, notes=req.notes,
    )
    if len(objs) > 1:
        _svc_pay.record_group_payment(db, st, objs, req.amount, **kw)
    else:
        _svc_pay.record_payment(db, st, objs[0], req.amount, **kw)
    db.commit()
    _svc_pay.audit_collection(db, current_user, st, objs[0].id, label, req.amount, req.payment_method)
    return _service_row_payload(db, row_id, st, objs, label)
