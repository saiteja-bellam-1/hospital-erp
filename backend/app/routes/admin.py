from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import List, Optional

from config.database import get_db
from app.models.hospital import Hospital
from app.models.user import User, UserRole, UserPermission
from app.models.system import SystemModule, SystemSettings
from app.utils.dependencies import get_current_user
from app.utils.auth import get_password_hash
from app.services.account_lockout import clear_lock, locked_minutes_left
from app.services.user_csv_import import USER_ROUNDTRIP_HEADERS as _USER_EXPORT_HEADERS

router = APIRouter()

# Pydantic models for API requests/responses
class ModuleResponse(BaseModel):
    id: int
    module_name: str
    display_name: str
    description: Optional[str]
    is_enabled: bool
    is_always_enabled: bool
    is_licensed: bool = True

    class Config:
        from_attributes = True

class ModuleUpdate(BaseModel):
    is_enabled: bool

_VALID_FEE_CHARGE_MODES = {"per_day", "per_visit"}


def _normalize_fee_charge_mode(value: Optional[str], default: str = "per_day") -> str:
    mode = (value or default).strip().lower()
    return mode if mode in _VALID_FEE_CHARGE_MODES else default


class UserCreateRequest(BaseModel):
    username: str
    email: str
    password: str
    first_name: str
    last_name: str
    phone: Optional[str] = None
    license_number: Optional[str] = None    # For doctors
    consultation_fee_inr: Optional[str] = None  # For doctors - consultation fees in INR
    inpatient_fee_inr: Optional[str] = None     # For doctors - inpatient fees in INR
    inpatient_fee_charge_mode: Optional[str] = "per_day"  # per_day | per_visit (doctors)
    emergency_fee_inr: Optional[str] = None     # For doctors - emergency fees in INR
    specialization: Optional[str] = None    # For doctors
    qualification: Optional[str] = None     # For doctors
    experience_years: Optional[int] = None  # For doctors
    role_id: int
    is_active: bool = True

class UserUpdateRequest(BaseModel):
    username: Optional[str]
    email: Optional[str]
    first_name: Optional[str]
    last_name: Optional[str]
    phone: Optional[str]
    license_number: Optional[str]    # For doctors
    consultation_fee_inr: Optional[str]  # For doctors - consultation fees in INR
    inpatient_fee_inr: Optional[str]     # For doctors - inpatient fees in INR
    inpatient_fee_charge_mode: Optional[str] = None  # per_day | per_visit (doctors)
    emergency_fee_inr: Optional[str]     # For doctors - emergency fees in INR
    specialization: Optional[str]    # For doctors
    qualification: Optional[str]     # For doctors
    experience_years: Optional[int]  # For doctors
    role_id: Optional[int]
    is_active: Optional[bool]

class UserResponse(BaseModel):
    id: int
    user_id: str
    username: str
    email: str
    first_name: str
    last_name: str
    phone: Optional[str] = None
    license_number: Optional[str] = None    # For doctors
    consultation_fee_inr: Optional[str] = None  # For doctors - consultation fees in INR
    inpatient_fee_inr: Optional[str] = None     # For doctors - inpatient fees in INR
    inpatient_fee_charge_mode: Optional[str] = "per_day"
    emergency_fee_inr: Optional[str] = None     # For doctors - emergency fees in INR
    specialization: Optional[str] = None    # For doctors  
    qualification: Optional[str] = None     # For doctors
    experience_years: Optional[int] = None  # For doctors
    is_active: bool
    user_role: dict
    user_roles: Optional[list] = None
    is_locked: bool = False  # locked out after too many wrong passwords

class RoleCreateRequest(BaseModel):
    name: str
    description: Optional[str]

class RoleResponse(BaseModel):
    id: int
    name: str
    description: Optional[str]
    
    class Config:
        from_attributes = True

_VISIT_FEE_ROLES = {"doctor", "nurse"}


def _role_requires_visit_fee(db: Session, role_id: Optional[int]) -> bool:
    """True when the role is one for which inpatient/visit fee is mandatory (doctor or nurse)."""
    if role_id is None:
        return False
    role = db.query(UserRole).filter(UserRole.id == role_id).first()
    return bool(role and role.name in _VISIT_FEE_ROLES)


def _parse_positive_fee(value: Optional[str]) -> Optional[float]:
    """Parse a fee string and return the float if > 0, else None."""
    if value is None:
        return None
    try:
        v = float(str(value).strip())
    except (ValueError, TypeError):
        return None
    return v if v > 0 else None


def _ensure_visit_fee_for_role(db: Session, role_id: Optional[int], fee_str: Optional[str]):
    """Raise 400 if the role needs a visit fee and the supplied value is missing or non-positive."""
    if not _role_requires_visit_fee(db, role_id):
        return
    if _parse_positive_fee(fee_str) is None:
        role = db.query(UserRole).filter(UserRole.id == role_id).first()
        role_name = role.name if role else "doctor/nurse"
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Inpatient/visit fee (inpatient_fee_inr) is required and must be greater than 0 for {role_name} users."
        )


def require_super_admin(current_user: User = Depends(get_current_user)):
    """Dependency to ensure only super admin can access these endpoints"""
    if not current_user.has_role('super_admin'):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super admin access required"
        )
    return current_user

def require_admin_access(current_user: User = Depends(get_current_user)):
    """Dependency for super admin or hospital admin access"""
    if not any(r in current_user.role_names for r in ['super_admin', 'hospital_admin']):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required"
        )
    return current_user


def _guard_super_admin_target(target: User, current_user: User):
    """The vendor super admin account is immutable by anyone but itself.

    super_admin is reserved for the software vendor: exactly one such account
    exists (created by the installer seed) and no other admin — including
    hospital_admin — may alter it in any way."""
    if target.has_role('super_admin') and current_user.id != target.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The super admin account is reserved for the software vendor and cannot be modified"
        )

@router.get("/super-dashboard")
async def get_super_admin_dashboard(
    current_user: User = Depends(require_super_admin),
    db: Session = Depends(get_db)
):
    """System-level dashboard for super admin."""
    from sqlalchemy import func as sql_func, distinct
    from datetime import date, timedelta, datetime
    from app.models.audit import AuditLog
    from app.models.system import SystemModule
    from app.models.license import License

    today = date.today()
    now = datetime.now()
    week_ago = today - timedelta(days=7)
    # Index-friendly timestamp ranges (audit_logs.timestamp is indexed; wrapping
    # it in date() forces a full scan of the whole audit table on every call).
    today_start = datetime.combine(today, datetime.min.time())
    tomorrow_start = today_start + timedelta(days=1)
    week_ago_start = datetime.combine(week_ago, datetime.min.time())

    # --- Users ---
    total_users = db.query(sql_func.count(User.id)).scalar() or 0
    active_users = db.query(sql_func.count(User.id)).filter(User.is_active == True).scalar() or 0
    inactive_users = total_users - active_users

    # Users by role
    role_breakdown = {}
    all_users = db.query(User).filter(User.is_active == True).all()
    for u in all_users:
        rname = u.role.name if u.role else "unknown"
        role_breakdown[rname] = role_breakdown.get(rname, 0) + 1

    # --- Active sessions (users who logged in today via audit logs) ---
    logged_in_today = 0
    recent_logins = []
    try:
        logged_in_today = db.query(sql_func.count(distinct(AuditLog.user_id))).filter(
            AuditLog.timestamp >= today_start,
            AuditLog.timestamp < tomorrow_start,
            AuditLog.action == "login"
        ).scalar() or 0

        logins = db.query(AuditLog).filter(
            AuditLog.action == "login",
            AuditLog.timestamp >= today_start,
            AuditLog.timestamp < tomorrow_start,
        ).order_by(AuditLog.timestamp.desc()).limit(10).all()
        recent_logins = [
            {"user_name": l.user_name, "user_role": l.user_role or "", "time": l.timestamp.isoformat() if l.timestamp else "", "ip": l.ip_address or ""}
            for l in logins
        ]
    except Exception:
        pass

    # --- Audit summary ---
    total_audit_logs = 0
    today_audit_logs = 0
    audit_categories = {}
    try:
        total_audit_logs = db.query(sql_func.count(AuditLog.id)).scalar() or 0
        today_audit_logs = db.query(sql_func.count(AuditLog.id)).filter(
            AuditLog.timestamp >= today_start,
            AuditLog.timestamp < tomorrow_start,
        ).scalar() or 0
        cats = db.query(AuditLog.category, sql_func.count(AuditLog.id)).filter(
            AuditLog.timestamp >= week_ago_start
        ).group_by(AuditLog.category).all()
        audit_categories = {c: n for c, n in cats if c}
    except Exception:
        pass

    # --- License (paid license wins; otherwise the machine trial) ---
    license_info = {"status": "no_license", "days_remaining": 0, "plan": None, "expires_at": None}
    try:
        from app.services.license_service import get_license_status
        info = get_license_status(db)
        license_info = {
            "status": info.get("status") or "no_license",
            "days_remaining": info.get("days_remaining") or 0,
            "plan": info.get("plan"),
            "expires_at": info.get("expires_at"),
            "hospital_name": info.get("hospital_name"),
            "max_users": info.get("max_users"),
        }
    except Exception:
        pass

    # --- Modules ---
    modules = []
    try:
        mods = db.query(SystemModule).all()
        modules = [{"name": m.module_name, "display_name": m.display_name, "enabled": m.is_enabled, "always_on": m.is_always_enabled} for m in mods]
    except Exception:
        pass

    # --- Activity trend (last 7 days) ---
    daily_activity = []
    try:
        # One grouped query over the 7-day window instead of 7 full-table scans.
        trend_start = datetime.combine(today - timedelta(days=6), datetime.min.time())
        day_col = sql_func.date(AuditLog.timestamp)
        per_day = {
            str(day): int(n or 0)
            for day, n in db.query(day_col, sql_func.count(AuditLog.id))
            .filter(AuditLog.timestamp >= trend_start, AuditLog.timestamp < tomorrow_start)
            .group_by(day_col)
            .all()
        }
        for i in range(6, -1, -1):
            d = today - timedelta(days=i)
            count = per_day.get(d.isoformat(), 0)
            daily_activity.append({"date": d.isoformat(), "day": d.strftime("%a"), "count": count})
    except Exception:
        pass

    # --- Recent system actions ---
    recent_actions = []
    try:
        actions = db.query(AuditLog).filter(
            AuditLog.category.in_(["admin", "auth", "billing"])
        ).order_by(AuditLog.timestamp.desc()).limit(8).all()
        recent_actions = [
            {"user_name": a.user_name, "action": a.action, "category": a.category,
             "description": a.description, "time": a.timestamp.isoformat() if a.timestamp else ""}
            for a in actions
        ]
    except Exception:
        pass

    return {
        "users": {
            "total": total_users,
            "active": active_users,
            "inactive": inactive_users,
            "logged_in_today": logged_in_today,
            "by_role": role_breakdown,
        },
        "license": license_info,
        "modules": modules,
        "audit": {
            "total_logs": total_audit_logs,
            "today_logs": today_audit_logs,
            "categories_this_week": audit_categories,
            "daily_activity": daily_activity,
        },
        "recent_logins": recent_logins,
        "recent_actions": recent_actions,
    }


# MODULE MANAGEMENT ENDPOINTS
@router.get("/modules", response_model=List[ModuleResponse])
async def get_system_modules(
    current_user: User = Depends(require_super_admin),
    db: Session = Depends(get_db)
):
    """Get all system modules with their enable/disable status and license info"""
    from app.services.license_service import licensed_feature_names
    modules = db.query(SystemModule).all()

    licensed_features = licensed_feature_names(db)

    result = []
    for module in modules:
        resp = ModuleResponse.model_validate(module)
        # Always-enabled modules are always considered licensed.
        # A paid license or an active trial supplies the feature set.
        # No grant yet: treat all as licensed (first-time setup grace).
        if module.is_always_enabled:
            resp.is_licensed = True
        elif licensed_features is not None:
            resp.is_licensed = module.module_name in licensed_features
        else:
            resp.is_licensed = True
        result.append(resp)

    return result

@router.put("/modules/{module_id}", response_model=ModuleResponse)
async def update_module_status(
    module_id: int,
    module_update: ModuleUpdate,
    current_user: User = Depends(require_super_admin),
    db: Session = Depends(get_db)
):
    """Enable or disable a module"""
    module = db.query(SystemModule).filter(SystemModule.id == module_id).first()
    if not module:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Module not found"
        )
    
    # Prevent disabling always-enabled modules
    if module.is_always_enabled and not module_update.is_enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Module '{module.display_name}' cannot be disabled"
        )

    # Prevent enabling modules the current grant does not cover.
    if module_update.is_enabled and not module.is_always_enabled:
        from app.services.license_service import license_denies_module
        if license_denies_module(db, module.module_name):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Module '{module.display_name}' is not included in your license"
            )

    module.is_enabled = module_update.is_enabled
    db.commit()
    db.refresh(module)
    return module

# USER MANAGEMENT ENDPOINTS
@router.get("/user-limit")
async def get_user_limit(
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db)
):
    """Get current user count vs license limit."""
    from app.services.license_service import get_current_license
    license_record = get_current_license(db)
    max_users = license_record.max_users if license_record and license_record.max_users else 0

    super_admin_role = db.query(UserRole).filter(UserRole.name == 'super_admin').first()
    active_count = db.query(User).filter(
        User.is_active == True,
        User.role_id != (super_admin_role.id if super_admin_role else -1)
    ).count()

    return {
        "active_users": active_count,
        "max_users": max_users,
        "remaining": max(max_users - active_count, 0) if max_users else None,
        "unlimited": max_users == 0,
    }


@router.get("/users", response_model=List[UserResponse])
async def get_all_users(
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db)
):
    """Get all users in the system.

    The vendor super admin account is hidden from non-super-admin callers."""
    users = db.query(User).all()
    if not current_user.has_role('super_admin'):
        users = [u for u in users if not u.has_role('super_admin')]
    return [
        UserResponse(
            id=user.id,
            user_id=user.user_id,
            username=user.username,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
            phone=user.phone,
            license_number=user.license_number,
        consultation_fee_inr=user.consultation_fee_inr,
        inpatient_fee_inr=user.inpatient_fee_inr,
        inpatient_fee_charge_mode=_normalize_fee_charge_mode(
            getattr(user, "inpatient_fee_charge_mode", None)
        ),
        emergency_fee_inr=user.emergency_fee_inr,
            specialization=user.specialization,
            qualification=user.qualification,
            experience_years=user.experience_years,
            is_active=user.is_active,
            is_locked=locked_minutes_left(user) > 0,
            user_role={"id": user.role.id, "name": user.role.name, "description": user.role.description},
        user_roles=[{"id": r.id, "name": r.name} for r in user.roles] if user.roles else [{"id": user.role.id, "name": user.role.name}]
        )
        for user in users
    ]


_USER_EXPORT_WIDTHS = {
    "username": 18,
    "email": 28,
    "first_name": 16,
    "last_name": 16,
    "phone": 16,
    "role": 20,
    "additional_roles": 28,
    "password": 14,
    "status": 12,
    "license_number": 20,
    "specialization": 22,
    "qualification": 24,
    "experience_years": 18,
    "consultation_fee_inr": 22,
    "inpatient_fee_inr": 20,
    "inpatient_fee_charge_mode": 26,
    "emergency_fee_inr": 20,
    "default_consultation_duration": 28,
    "must_change_password": 22,
    "created_at": 20,
}


def _visible_users(db: Session, current_user: User):
    """Same visibility as the user list: hide the vendor super admin from other admins."""
    users = db.query(User).all()
    if not current_user.has_role("super_admin"):
        users = [u for u in users if not u.has_role("super_admin")]
    return users


def _user_export_roles(user: User):
    primary = user.role.name if user.role else ""
    additional = sorted(
        {r.name for r in (user.roles or []) if r.name and r.name != primary}
    )
    return primary, "; ".join(additional)


def _user_export_row(user: User) -> list:
    """One data row in ``_USER_EXPORT_HEADERS`` order. Password is always blank."""
    primary, additional = _user_export_roles(user)
    role_names = {primary} | {part.strip() for part in additional.split(";") if part.strip()}
    is_doctor = "doctor" in role_names
    avail = user.availability_settings if is_doctor else None
    duration = ""
    if is_doctor and avail is not None and avail.default_consultation_duration is not None:
        duration = avail.default_consultation_duration
    created = user.created_at.strftime("%Y-%m-%d %H:%M") if user.created_at else ""
    values = {
        "username": user.username,
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "phone": user.phone or "",
        "role": primary,
        "additional_roles": additional,
        "password": "",
        "status": "Active" if user.is_active else "Inactive",
        "license_number": user.license_number or "",
        "specialization": user.specialization or "",
        "qualification": user.qualification or "",
        "experience_years": user.experience_years if user.experience_years is not None else "",
        "consultation_fee_inr": user.consultation_fee_inr or "",
        "inpatient_fee_inr": user.inpatient_fee_inr or "",
        "inpatient_fee_charge_mode": (
            _normalize_fee_charge_mode(getattr(user, "inpatient_fee_charge_mode", None))
            if is_doctor else ""
        ),
        "emergency_fee_inr": user.emergency_fee_inr or "",
        "default_consultation_duration": duration,
        "must_change_password": "Yes" if user.must_change_password else "No",
        "created_at": created,
    }
    return [values[name] for name in _USER_EXPORT_HEADERS]


def _build_users_workbook(users):
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    sheet = wb.active
    sheet.title = "Users"
    sheet.append(list(_USER_EXPORT_HEADERS))

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F4E79")
    for cell in sheet[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(vertical="center")

    ordered = sorted(
        users,
        key=lambda u: (
            (u.last_name or "").lower(),
            (u.first_name or "").lower(),
            (u.username or "").lower(),
        ),
    )
    for user in ordered:
        sheet.append(_user_export_row(user))

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(_USER_EXPORT_HEADERS))}{max(sheet.max_row, 1)}"
    for idx, name in enumerate(_USER_EXPORT_HEADERS, start=1):
        sheet.column_dimensions[get_column_letter(idx)].width = _USER_EXPORT_WIDTHS[name]

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


@router.get("/users/export/xlsx")
async def export_users_xlsx(
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    """Download the user roster as an Excel workbook. Passwords are never included."""
    users = _visible_users(db, current_user)
    try:
        from app.services.audit_service import log_action
        log_action(
            db, current_user, "export_users", "admin", "User", None,
            f"Exported {len(users)} users to Excel",
            details={"count": len(users)},
        )
    except Exception:
        pass

    buf = _build_users_workbook(users)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=users.xlsx"},
    )


@router.post("/users", response_model=UserResponse)
async def create_user(
    user_data: UserCreateRequest,
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db)
):
    """Create a new user"""
    # Check user limit from license
    from app.services.license_service import get_current_license
    license_record = get_current_license(db)
    if license_record and license_record.max_users:
        super_admin_role = db.query(UserRole).filter(UserRole.name == 'super_admin').first()
        active_count = db.query(User).filter(
            User.is_active == True,
            User.role_id != (super_admin_role.id if super_admin_role else -1)
        ).count()
        if active_count >= license_record.max_users:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"User limit reached ({active_count}/{license_record.max_users}). Upgrade your license to add more users."
            )

    # Check if username or email already exists
    if db.query(User).filter(User.username == user_data.username).first():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username already exists"
        )
    
    if db.query(User).filter(User.email == user_data.email).first():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already exists"
        )
    
    # Verify role exists
    role = db.query(UserRole).filter(UserRole.id == user_data.role_id).first()
    if not role:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Role not found"
        )

    # super_admin can only be created via the install seed, never through the API
    if role.name == 'super_admin':
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="super_admin users cannot be created through this form"
        )

    # Doctor/nurse users must have a positive inpatient/visit fee.
    _ensure_visit_fee_for_role(db, user_data.role_id, user_data.inpatient_fee_inr)

    charge_mode = _normalize_fee_charge_mode(user_data.inpatient_fee_charge_mode)

    # Create user
    user = User(
        username=user_data.username,
        email=user_data.email,
        password_hash=get_password_hash(user_data.password),
        first_name=user_data.first_name,
        last_name=user_data.last_name,
        phone=user_data.phone,
        license_number=user_data.license_number,
        consultation_fee_inr=user_data.consultation_fee_inr,
        inpatient_fee_inr=user_data.inpatient_fee_inr,
        inpatient_fee_charge_mode=charge_mode,
        emergency_fee_inr=user_data.emergency_fee_inr,
        specialization=user_data.specialization,
        qualification=user_data.qualification,
        experience_years=user_data.experience_years,
        role_id=user_data.role_id,
        is_active=user_data.is_active,
        hospital_id=1  # Single hospital system
    )
    
    db.add(user)
    db.commit()
    db.refresh(user)

    # Audit log
    try:
        from app.services.audit_service import log_action
        log_action(db, current_user, "create_user", "admin", "User", user.id,
            f"Created user: {user.first_name} {user.last_name} (@{user.username}), Role: {user.role.name}",
            details={"username": user.username, "email": user.email, "role": user.role.name})
    except Exception:
        pass

    return UserResponse(
        id=user.id,
        user_id=user.user_id,
        username=user.username,
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        phone=user.phone,
        license_number=user.license_number,
        consultation_fee_inr=user.consultation_fee_inr,
        inpatient_fee_inr=user.inpatient_fee_inr,
        inpatient_fee_charge_mode=_normalize_fee_charge_mode(
            getattr(user, "inpatient_fee_charge_mode", None)
        ),
        emergency_fee_inr=user.emergency_fee_inr,
        specialization=user.specialization,
        qualification=user.qualification,
        experience_years=user.experience_years,
        is_active=user.is_active,
        user_role={"id": user.role.id, "name": user.role.name, "description": user.role.description},
        user_roles=[{"id": r.id, "name": r.name} for r in user.roles] if user.roles else [{"id": user.role.id, "name": user.role.name}]
    )

@router.put("/users/{user_id}", response_model=UserResponse)
async def update_user(
    user_id: int,
    user_data: UserUpdateRequest,
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db)
):
    """Update an existing user"""
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    _guard_super_admin_target(user, current_user)

    # Even for the vendor themselves, the account's login identity, role, and
    # active flag are frozen through this endpoint — prevents demotion/lockout.
    if user.has_role('super_admin'):
        if user_data.username is not None and user_data.username != user.username:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="The super admin username cannot be changed"
            )
        if user_data.role_id is not None and user_data.role_id != user.role_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="The super admin role cannot be changed"
            )
        if user_data.is_active is not None and bool(user_data.is_active) != bool(user.is_active):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="The super admin account cannot be deactivated"
            )

    # Update fields that are provided
    if user_data.username is not None:
        # Check if new username already exists (excluding current user)
        existing_user = db.query(User).filter(
            User.username == user_data.username,
            User.id != user_id
        ).first()
        if existing_user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Username already exists"
            )
        user.username = user_data.username
    
    if user_data.email is not None:
        # Check if new email already exists (excluding current user)
        existing_user = db.query(User).filter(
            User.email == user_data.email,
            User.id != user_id
        ).first()
        if existing_user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email already exists"
            )
        user.email = user_data.email
    
    if user_data.first_name is not None:
        user.first_name = user_data.first_name
    if user_data.last_name is not None:
        user.last_name = user_data.last_name
    if user_data.phone is not None:
        user.phone = user_data.phone
    if user_data.license_number is not None:
        user.license_number = user_data.license_number
    if user_data.consultation_fee_inr is not None:
        user.consultation_fee_inr = user_data.consultation_fee_inr
    if user_data.inpatient_fee_inr is not None:
        user.inpatient_fee_inr = user_data.inpatient_fee_inr
    if user_data.inpatient_fee_charge_mode is not None:
        user.inpatient_fee_charge_mode = _normalize_fee_charge_mode(
            user_data.inpatient_fee_charge_mode
        )
    if user_data.emergency_fee_inr is not None:
        user.emergency_fee_inr = user_data.emergency_fee_inr
    if user_data.specialization is not None:
        user.specialization = user_data.specialization
    if user_data.qualification is not None:
        user.qualification = user_data.qualification
    if user_data.experience_years is not None:
        user.experience_years = user_data.experience_years
    if user_data.role_id is not None:
        # Verify role exists
        role = db.query(UserRole).filter(UserRole.id == user_data.role_id).first()
        if not role:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Role not found"
            )
        # Prevent assigning super_admin via the API — it is seeded only.
        if role.name == 'super_admin' and not user.has_role('super_admin'):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="super_admin cannot be assigned through this form"
            )
        user.role_id = user_data.role_id
    if user_data.is_active is not None:
        user.is_active = user_data.is_active

    # If the resulting role is doctor/nurse, the inpatient fee must be set and > 0.
    _ensure_visit_fee_for_role(db, user.role_id, user.inpatient_fee_inr)

    db.commit()
    db.refresh(user)
    
    return UserResponse(
        id=user.id,
        user_id=user.user_id,
        username=user.username,
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        phone=user.phone,
        license_number=user.license_number,
        consultation_fee_inr=user.consultation_fee_inr,
        inpatient_fee_inr=user.inpatient_fee_inr,
        inpatient_fee_charge_mode=_normalize_fee_charge_mode(
            getattr(user, "inpatient_fee_charge_mode", None)
        ),
        emergency_fee_inr=user.emergency_fee_inr,
        specialization=user.specialization,
        qualification=user.qualification,
        experience_years=user.experience_years,
        is_active=user.is_active,
        user_role={"id": user.role.id, "name": user.role.name, "description": user.role.description},
        user_roles=[{"id": r.id, "name": r.name} for r in user.roles] if user.roles else [{"id": user.role.id, "name": user.role.name}]
    )

class ResetPasswordRequest(BaseModel):
    new_password: str = Field(..., min_length=4)


@router.put("/users/{user_id}/reset-password")
async def reset_user_password(
    user_id: int,
    data: ResetPasswordRequest,
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db)
):
    """Reset a user's password. Admin only."""
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # The vendor account's password can only be reset from within that account
    _guard_super_admin_target(user, current_user)

    user.password_hash = get_password_hash(data.new_password)
    # Force the recipient to choose their own password on next login
    user.must_change_password = True
    clear_lock(user)
    db.commit()

    try:
        from app.services.audit_service import log_action
        log_action(db, current_user, "reset_password", "admin", "User", user.id,
            f"Reset password for user {user.username}",
            details={"target_user": user.username})
    except Exception:
        pass

    return {"message": f"Password reset successfully for {user.username}"}


@router.put("/users/{user_id}/unlock")
async def unlock_user(
    user_id: int,
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db)
):
    """Unlock a user locked out by wrong passwords. Their password is unchanged."""
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    _guard_super_admin_target(user, current_user)

    clear_lock(user)
    db.commit()

    from app.services.audit_service import log_action
    log_action(db, current_user, "unlock_user", "admin", "User", user.id,
        f"Unlocked user {user.username}")
    return {"message": f"{user.username} can sign in again"}


@router.put("/users/{user_id}/roles")
async def update_user_roles(
    user_id: int, data: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Assign multiple roles to a user."""
    require_admin_access(current_user)
    from app.models.user import user_role_association
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    role_ids = data.get('role_ids', [])
    if not role_ids:
        raise HTTPException(status_code=400, detail="At least one role is required")

    # The vendor super admin account's role set is frozen: nobody else may
    # touch it, and even the vendor cannot change it. An identical resubmission
    # from the vendor is a no-op — the shared user form always calls this
    # endpoint after saving, and rejecting it would break the vendor's own
    # profile edit flow.
    if user.has_role('super_admin'):
        current_ids = sorted({r.id for r in (user.roles or [])} | {user.role_id})
        if current_user.id != user.id or sorted(role_ids) != current_ids:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="The super admin account's roles cannot be modified"
            )
        return {
            "message": "Roles unchanged",
            "roles": [{"id": r.id, "name": r.name} for r in user.roles] if user.roles
                     else [{"id": user.role.id, "name": user.role.name}],
        }

    # Verify all roles exist
    roles = db.query(UserRole).filter(UserRole.id.in_(role_ids)).all()
    if len(roles) != len(role_ids):
        raise HTTPException(status_code=400, detail="One or more roles not found")

    # Prevent granting super_admin via the API to a user that doesn't already hold it
    if any(r.name == 'super_admin' for r in roles) and not user.has_role('super_admin'):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="super_admin cannot be assigned through this form"
        )

    # Update primary role_id to the first role
    user.role_id = role_ids[0]
    # Update many-to-many
    user.roles = roles

    db.commit()
    db.refresh(user)
    return {
        "message": "Roles updated",
        "roles": [{"id": r.id, "name": r.name} for r in user.roles],
    }

@router.get("/users/{user_id}/roles")
async def get_user_roles(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get all roles assigned to a user."""
    require_admin_access(current_user)
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    _guard_super_admin_target(user, current_user)
    return {
        "user_id": user.id,
        "primary_role": {"id": user.role.id, "name": user.role.name},
        "roles": [{"id": r.id, "name": r.name} for r in user.roles] if user.roles else [{"id": user.role.id, "name": user.role.name}],
    }

@router.delete("/users/{user_id}")
async def archive_user(
    user_id: int,
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db)
):
    """Archive a user (set is_active=False). Does not delete from DB."""
    if current_user.id == user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot archive your own account"
        )

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    if user.has_role('super_admin'):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot archive a super admin account"
        )

    user.is_active = False
    db.commit()
    return {"message": "User archived successfully"}


@router.put("/users/{user_id}/restore")
async def restore_user(
    user_id: int,
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db)
):
    """Restore an archived user (set is_active=True)."""
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    _guard_super_admin_target(user, current_user)

    user.is_active = True
    db.commit()
    return {"message": "User restored successfully"}

# ---------------------------------------------------------------------------
# Bulk user import (doctors / nurses / staff) — Excel or CSV upload
# ---------------------------------------------------------------------------
#
# Installer-time "normal users" bulk import lives in the Inno Setup wizard
# (see app.services.bootstrap_from_seed). Doctors and nurses are intentionally
# excluded from that path because they have role-specific profile columns
# (specialization, license number, default consultation duration, etc) and
# benefit from being added after the hospital is up and running.
#
# Both endpoints share the same pattern: read the upload, run the role-
# specific validator, and BLOCK the whole batch if any row fails — duplicates
# never apply partially. The frontend is expected to surface row-level errors
# from the response.

USER_IMPORT_MAX_BYTES = 5 * 1024 * 1024


async def _read_csv_upload(file: UploadFile) -> str:
    raw = await file.read()
    if len(raw) > USER_IMPORT_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Import file too large (max 5 MB)")
    filename = (file.filename or "").lower()
    if filename.endswith(".xlsx"):
        import csv
        import io
        import openpyxl

        try:
            from app.services.user_csv_import import _norm_header

            workbook = openpyxl.load_workbook(
                io.BytesIO(raw), read_only=True, data_only=True
            )
            worksheet = workbook["Data"] if "Data" in workbook.sheetnames else workbook.active
            rows = [
                ["" if value is None else value for value in row]
                for row in worksheet.iter_rows(values_only=True)
            ]
            # Export workbooks may put a title block above the header. The header
            # is the first row that carries the shared identity columns.
            header_at = 0
            for i, row in enumerate(rows):
                norm = [_norm_header(str(cell)) for cell in row]
                if "username" in norm and "email" in norm and "role" in norm:
                    header_at = i
                    break
            text = io.StringIO()
            writer = csv.writer(text)
            for row in rows[header_at:]:
                writer.writerow(row)
            return text.getvalue()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not read Excel file: {exc}")
    try:
        # Tolerate Excel-saved UTF-8 BOM.
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="Upload an .xlsx file or a UTF-8 CSV")


def _resolve_hospital_id(db: Session) -> int:
    hospital = db.query(Hospital).first()
    if hospital is None:
        raise HTTPException(status_code=500, detail="No hospital row in DB — finish setup first")
    return hospital.id


@router.post("/users/bulk-import-doctors")
async def bulk_import_doctors(
    file: UploadFile = File(...),
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    """Bulk-create doctor users from an Excel or CSV upload.

    Required columns: username, email, first_name, last_name, password,
    specialization, license_number. Optional: phone, qualification,
    consultation_fee_inr, inpatient_fee_inr, emergency_fee_inr,
    experience_years, default_consultation_duration.
    """
    from app.services.user_csv_import import (
        apply_doctors,
        parse_and_validate_doctors,
    )

    csv_text = await _read_csv_upload(file)
    existing_usernames = [u for (u,) in db.query(User.username).all()]
    existing_emails = [e for (e,) in db.query(User.email).all()]

    rows, errors = parse_and_validate_doctors(
        csv_text,
        existing_usernames=existing_usernames,
        existing_emails=existing_emails,
    )
    if errors:
        return {
            "ok": False,
            "created": 0,
            "errors": [e.as_dict() for e in errors],
        }

    hospital_id = _resolve_hospital_id(db)
    try:
        result = apply_doctors(db, rows, hospital_id)
    except ValueError as e:
        return {"ok": False, "created": 0, "errors": [{"line": None, "field": None, "message": str(e)}]}

    try:
        from app.services.audit_service import log_action
        log_action(db, current_user, "bulk_import_doctors", "admin", "User", None,
                   f"Bulk-imported {result['created']} doctor(s) from CSV",
                   details={"usernames": result["usernames"]})
    except Exception:
        pass

    return {"ok": True, "created": result["created"], "usernames": result["usernames"], "errors": []}


@router.post("/users/bulk-import-nurses")
async def bulk_import_nurses(
    file: UploadFile = File(...),
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    """Bulk-create nurse users from an Excel or CSV upload.

    Required columns: username, email, first_name, last_name, password.
    Optional: phone.
    """
    from app.services.user_csv_import import (
        apply_nurses,
        parse_and_validate_nurses,
    )

    csv_text = await _read_csv_upload(file)
    existing_usernames = [u for (u,) in db.query(User.username).all()]
    existing_emails = [e for (e,) in db.query(User.email).all()]

    rows, errors = parse_and_validate_nurses(
        csv_text,
        existing_usernames=existing_usernames,
        existing_emails=existing_emails,
    )
    if errors:
        return {
            "ok": False,
            "created": 0,
            "errors": [e.as_dict() for e in errors],
        }

    hospital_id = _resolve_hospital_id(db)
    try:
        result = apply_nurses(db, rows, hospital_id)
    except ValueError as e:
        return {"ok": False, "created": 0, "errors": [{"line": None, "field": None, "message": str(e)}]}

    try:
        from app.services.audit_service import log_action
        log_action(db, current_user, "bulk_import_nurses", "admin", "User", None,
                   f"Bulk-imported {result['created']} nurse(s) from CSV",
                   details={"usernames": result["usernames"]})
    except Exception:
        pass

    return {"ok": True, "created": result["created"], "usernames": result["usernames"], "errors": []}


@router.post("/users/bulk-import-staff")
async def bulk_import_staff(
    file: UploadFile = File(...),
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    """Bulk-create normal staff users from an Excel or CSV upload.

    Required columns: username, email, first_name, last_name, role, password.
    Optional: phone, additional_roles (semicolon-separated).

    Allowed roles match the installer CSV allow-list (hospital_admin, lab_*,
    pharmacy_*, billing_admin, inpatient_admin, canteen_*, frontdesk,
    receptionist). Doctor and nurse must use their dedicated importers.
    """
    from app.services.user_csv_import import (
        apply_users,
        parse_and_validate_staff,
    )

    csv_text = await _read_csv_upload(file)
    existing_usernames = [u for (u,) in db.query(User.username).all()]
    existing_emails = [e for (e,) in db.query(User.email).all()]

    rows, errors = parse_and_validate_staff(
        csv_text,
        existing_usernames=existing_usernames,
        existing_emails=existing_emails,
    )
    if errors:
        return {
            "ok": False,
            "created": 0,
            "errors": [e.as_dict() for e in errors],
        }

    hospital_id = _resolve_hospital_id(db)
    try:
        result = apply_users(db, rows, hospital_id)
    except ValueError as e:
        return {"ok": False, "created": 0, "errors": [{"line": None, "field": None, "message": str(e)}]}

    try:
        from app.services.audit_service import log_action
        log_action(db, current_user, "bulk_import_staff", "admin", "User", None,
                   f"Bulk-imported {result['created']} staff user(s) from CSV",
                   details={"usernames": result["usernames"]})
    except Exception:
        pass

    return {"ok": True, "created": result["created"], "usernames": result["usernames"], "errors": []}


@router.post("/users/bulk-import")
async def bulk_import_users_mixed(
    file: UploadFile = File(...),
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    """Bulk-create users of any non-super_admin role from one sheet.

    Accepts the file produced by ``GET /users/export/xlsx`` (same headers).
    Required columns: username, email, first_name, last_name, role.
    ``password`` is optional — blank rows get a generated temporary password
    (returned once in ``generated_passwords``). ``status`` is Active or
    Inactive (blank means Active). Doctor rows also need specialization and
    license_number, and may set fees, inpatient_fee_charge_mode
    (per_day or per_visit), and default_consultation_duration.
    ``must_change_password`` and ``created_at`` are ignored: every import
    forces a password change, and created_at is set by the database.
    All-or-nothing: any row error blocks the whole batch.
    """
    from app.services.user_csv_import import apply_mixed, parse_and_validate_mixed

    csv_text = await _read_csv_upload(file)
    existing_usernames = [u for (u,) in db.query(User.username).all()]
    existing_emails = [e for (e,) in db.query(User.email).all()]
    rows, errors = parse_and_validate_mixed(
        csv_text, existing_usernames=existing_usernames, existing_emails=existing_emails,
    )
    if errors:
        return {"ok": False, "created": 0, "errors": [e.as_dict() for e in errors]}
    try:
        result = apply_mixed(db, rows, _resolve_hospital_id(db))
    except ValueError as e:
        return {"ok": False, "created": 0, "errors": [{"line": None, "field": None, "message": str(e)}]}
    try:
        from app.services.audit_service import log_action
        log_action(db, current_user, "bulk_import_users", "admin", "User", None,
                   f"Bulk-imported {result['created']} user(s)",
                   details={"usernames": result["usernames"]})
    except Exception:
        pass
    return {"ok": True, "created": result["created"], "usernames": result["usernames"],
            "generated_passwords": result["generated_passwords"], "errors": []}


@router.get("/users/bulk-import-sample/{role}")
async def bulk_import_sample(
    role: str,
    current_user: User = Depends(require_admin_access),
):
    """Return a sample CSV body for the given role. Used by the in-app
    importer UI to give operators a known-good template they can edit."""
    from fastapi import Response
    if role == "all":
        import csv
        import io
        from app.services.user_csv_import import USER_ROUNDTRIP_HEADERS

        def _sample_row(**fields) -> list:
            row = {name: "" for name in USER_ROUNDTRIP_HEADERS}
            row.update(fields)
            return [row[name] for name in USER_ROUNDTRIP_HEADERS]

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(USER_ROUNDTRIP_HEADERS)
        writer.writerow(_sample_row(
            username="drravi", email="drravi@hospital.in", first_name="Ravi", last_name="Kumar",
            phone="9876543210", role="doctor", status="Active", license_number="MCI-12345",
            specialization="Cardiology", qualification="MBBS MD", experience_years="12",
            consultation_fee_inr="800", inpatient_fee_inr="2000",
            inpatient_fee_charge_mode="per_day", emergency_fee_inr="1500",
            default_consultation_duration="15",
        ))
        writer.writerow(_sample_row(
            username="asha", email="asha.n@hospital.in", first_name="Asha", last_name="Menon",
            phone="9876543220", role="nurse", status="Active",
        ))
        writer.writerow(_sample_row(
            username="neha", email="neha@hospital.in", first_name="Neha", last_name="Iyer",
            phone="9876543212", role="receptionist", additional_roles="frontdesk",
            password="Welcome@123", status="Active",
        ))
        body = buf.getvalue()
        filename = "users_sample.csv"
    elif role == "doctor":
        body = (
            "username,email,first_name,last_name,password,phone,"
            "specialization,license_number,qualification,consultation_fee_inr,"
            "inpatient_fee_inr,emergency_fee_inr,experience_years,"
            "default_consultation_duration\n"
            "drravi,drravi@hospital.in,Ravi,Kumar,Welcome@123,9876543210,"
            "Cardiology,MCI-12345,MBBS MD,800,2000,1500,12,15\n"
            "drmeera,drmeera@hospital.in,Meera,Iyer,Welcome@123,9876543211,"
            "Pediatrics,MCI-67890,MBBS MD DCH,600,1500,1200,8,20\n"
        )
        filename = "doctors_sample.csv"
    elif role == "nurse":
        body = (
            "username,email,first_name,last_name,password,phone\n"
            "asha,asha.n@hospital.in,Asha,Menon,Welcome@123,9876543220\n"
            "priya,priya.n@hospital.in,Priya,Rao,Welcome@123,9876543221\n"
        )
        filename = "nurses_sample.csv"
    elif role == "staff":
        body = (
            "username,email,first_name,last_name,role,password,phone,additional_roles\n"
            "ravi,ravi@hospital.in,Ravi,Kumar,billing_admin,Welcome@123,9876543210,\n"
            "asha,asha@hospital.in,Asha,Menon,receptionist,Welcome@123,9876543211,frontdesk\n"
            "neha,neha@hospital.in,Neha,Iyer,lab_technician,Welcome@123,9876543212,\n"
        )
        filename = "staff_sample.csv"
    else:
        raise HTTPException(status_code=404, detail=f"No sample for role {role!r}")
    return Response(
        content=body,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ROLE MANAGEMENT ENDPOINTS
@router.get("/roles", response_model=List[RoleResponse])
async def get_all_roles(
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db)
):
    """Get all user roles"""
    roles = db.query(UserRole).all()
    return roles

@router.post("/roles", response_model=RoleResponse)
async def create_role(
    role_data: RoleCreateRequest,
    current_user: User = Depends(require_super_admin),
    db: Session = Depends(get_db)
):
    """Create a new role (Super admin only)"""
    # Check if role name already exists
    if db.query(UserRole).filter(UserRole.name == role_data.name).first():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Role name already exists"
        )
    
    role = UserRole(
        name=role_data.name,
        description=role_data.description
    )
    
    db.add(role)
    db.commit()
    db.refresh(role)
    return role

@router.put("/roles/{role_id}", response_model=RoleResponse)
async def update_role(
    role_id: int,
    role_data: RoleCreateRequest,
    current_user: User = Depends(require_super_admin),
    db: Session = Depends(get_db)
):
    """Update a role (Super admin only)"""
    role = db.query(UserRole).filter(UserRole.id == role_id).first()
    if not role:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Role not found"
        )
    
    # Check if new role name already exists (excluding current role)
    existing_role = db.query(UserRole).filter(
        UserRole.name == role_data.name,
        UserRole.id != role_id
    ).first()
    if existing_role:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Role name already exists"
        )
    
    role.name = role_data.name
    role.description = role_data.description
    
    db.commit()
    db.refresh(role)
    return role

@router.delete("/roles/{role_id}")
async def delete_role(
    role_id: int,
    current_user: User = Depends(require_super_admin),
    db: Session = Depends(get_db)
):
    """Delete a role (Super admin only)"""
    role = db.query(UserRole).filter(UserRole.id == role_id).first()
    if not role:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Role not found"
        )
    
    # Check if role is in use
    user_count = db.query(User).filter(User.role_id == role_id).count()
    if user_count > 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot delete role: {user_count} users are assigned to this role"
        )
    
    db.delete(role)
    db.commit()
    return {"message": "Role deleted successfully"}


# ============================================================
# Role-permission management (granular per-feature auth)
# ============================================================

class ModulePermissionResponse(BaseModel):
    id: int
    module_name: str
    permission_name: str
    permission_description: Optional[str] = None
    category: Optional[str] = None

    class Config:
        from_attributes = True


class RolePermissionsByModule(BaseModel):
    module_name: str
    permissions: List[str]  # permission_name strings the role has


class RolePermissionsResponse(BaseModel):
    role_id: int
    role_name: str
    grants: List[RolePermissionsByModule]


class RolePermissionsUpdate(BaseModel):
    module_name: str
    permissions: List[str]


@router.get("/me/permissions")
async def get_my_permissions(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Effective permissions for the current user, grouped by module.

    Used by the frontend to gate UI elements (hide/disable buttons the user
    can't act on). Super_admin and hospital_admin get a wildcard `["*"]`
    against every module, mirroring the bypass that
    `require_feature_permission` and `require_permission` honour.
    """
    from app.models.permissions import RoleModulePermission
    from app.utils.auth import UserRoles
    user_roles = set(current_user.role_names)
    if {UserRoles.SUPER_ADMIN, UserRoles.HOSPITAL_ADMIN} & user_roles:
        return {"is_admin": True, "roles": list(user_roles), "modules": {"*": ["*"]}}

    role_ids = [r.id for r in (current_user.roles or [])]
    if current_user.role_id and current_user.role_id not in role_ids:
        role_ids.append(current_user.role_id)

    grants = db.query(RoleModulePermission).filter(
        RoleModulePermission.role_id.in_(role_ids)
    ).all()
    modules: dict[str, set[str]] = {}
    for g in grants:
        if not g.permissions:
            continue
        modules.setdefault(g.module_name, set()).update(g.permissions)
    return {
        "is_admin": False,
        "roles": list(user_roles),
        "modules": {m: sorted(perms) for m, perms in modules.items()},
    }


@router.get("/module-permissions", response_model=List[ModulePermissionResponse])
async def list_module_permissions(
    module_name: Optional[str] = None,
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    """Catalog of all defined module permissions (the vocabulary)."""
    from app.models.permissions import ModulePermission
    q = db.query(ModulePermission)
    if module_name:
        q = q.filter(ModulePermission.module_name == module_name)
    return q.order_by(ModulePermission.module_name, ModulePermission.permission_name).all()


@router.get("/roles/{role_id}/permissions", response_model=RolePermissionsResponse)
async def get_role_permissions(
    role_id: int,
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    """Get all module-permission grants for a role."""
    from app.models.permissions import RoleModulePermission
    role = db.query(UserRole).filter(UserRole.id == role_id).first()
    if not role:
        raise HTTPException(status_code=404, detail="Role not found")

    rows = db.query(RoleModulePermission).filter(
        RoleModulePermission.role_id == role_id
    ).all()
    grants = [
        RolePermissionsByModule(module_name=r.module_name, permissions=list(r.permissions or []))
        for r in rows
    ]
    return RolePermissionsResponse(
        role_id=role.id, role_name=role.name, grants=grants,
    )


@router.put("/roles/{role_id}/permissions", response_model=RolePermissionsByModule)
async def update_role_permissions(
    role_id: int,
    data: RolePermissionsUpdate,
    current_user: User = Depends(require_admin_access),
    db: Session = Depends(get_db),
):
    """Replace the permission list for (role, module) with the provided set."""
    from app.models.permissions import RoleModulePermission, ModulePermission
    role = db.query(UserRole).filter(UserRole.id == role_id).first()
    if not role:
        raise HTTPException(status_code=404, detail="Role not found")

    if role.name in ("super_admin", "hospital_admin"):
        raise HTTPException(
            status_code=400,
            detail=f"'{role.name}' bypasses permission checks; its grants cannot be narrowed",
        )

    # Validate each requested permission exists in the catalog for that module
    catalog = {
        p.permission_name for p in db.query(ModulePermission).filter(
            ModulePermission.module_name == data.module_name
        ).all()
    }
    unknown = [p for p in data.permissions if p not in catalog]
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown permissions for module '{data.module_name}': {', '.join(unknown)}",
        )

    existing = db.query(RoleModulePermission).filter(
        RoleModulePermission.role_id == role_id,
        RoleModulePermission.module_name == data.module_name,
    ).first()
    previous = list(existing.permissions or []) if existing else []

    if existing:
        existing.permissions = data.permissions
    else:
        existing = RoleModulePermission(
            role_id=role_id,
            module_name=data.module_name,
            permissions=data.permissions,
        )
        db.add(existing)

    db.commit()
    db.refresh(existing)

    # Audit
    added = sorted(set(data.permissions) - set(previous))
    removed = sorted(set(previous) - set(data.permissions))
    try:
        from app.services.audit_service import log_action
        log_action(
            db, current_user, "update_role_permissions", "admin",
            "RoleModulePermission", existing.id,
            f"Updated '{role.name}' permissions on '{data.module_name}': +{len(added)} / -{len(removed)}",
            details={"role": role.name, "module": data.module_name,
                     "added": added, "removed": removed},
        )
    except Exception:
        pass

    return RolePermissionsByModule(module_name=existing.module_name, permissions=list(existing.permissions or []))