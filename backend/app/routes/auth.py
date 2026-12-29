from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional, List
from datetime import datetime, timedelta

from config.database import get_db
from app.models.user import User, UserRole
from app.utils.auth import verify_password, create_access_token, get_password_hash
from app.utils.dependencies import get_current_user
from app.services import account_lockout as lockout
from app.services.license_service import is_license_valid_for_login, get_license_status

router = APIRouter()

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")

class UserLogin(BaseModel):
    username: str
    password: str

class UserResponse(BaseModel):
    id: int  # Integer ID used for database relationships
    user_id: str
    username: str
    email: str
    full_name: str
    role: str  # Primary role (backward compat)
    roles: List[str] = []  # All assigned roles
    hospital_id: Optional[int]
    is_active: bool
    must_change_password: bool = False


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class UnlockPasswordRequest(BaseModel):
    current_password: str  # the super admin's own sign-in password
    unlock_password: str


class RecoverAccountRequest(BaseModel):
    username: str
    unlock_password: str
    # Left out when the user remembers their password and only needs unlocking
    new_password: Optional[str] = None


class LicenseInfo(BaseModel):
    status: str
    message: str
    days_remaining: int
    features: list = []
    expires_at: Optional[str] = None
    max_users: int = 0
    seller_info: Optional[dict] = None
    support_contact: Optional[dict] = None

class TokenResponse(BaseModel):
    access_token: str
    token_type: str
    user: UserResponse
    license: Optional[LicenseInfo] = None

@router.post("/login", response_model=TokenResponse)
async def login(user_credentials: UserLogin, db: Session = Depends(get_db)):
    # Find user by username
    user = db.query(User).filter(User.username == user_credentials.username).first()

    # Check inactive separately so we can give a specific message,
    # but keep "not found" and "wrong password" identical to prevent username enumeration.
    if user and not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your account has been disabled. Please contact your administrator."
        )

    if not user:
        # Log failed attempt for non-existent user
        try:
            from app.services.audit_service import log_action
            log_action(db, None, "login_failed", "auth", "User", None,
                       f"Failed login attempt for unknown username: {user_credentials.username}")
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password"
        )

    # A locked account refuses even the right password until it is unlocked
    minutes_left = lockout.locked_minutes_left(user)
    if minutes_left:
        raise HTTPException(
            status_code=status.HTTP_423_LOCKED,
            detail=lockout.locked_message(minutes_left),
        )

    # Verify password
    if not verify_password(user_credentials.password, user.password_hash):
        # Log failed attempt
        try:
            from app.services.audit_service import log_action
            log_action(db, user, "login_failed", "auth", "User", user.id,
                       f"Failed login attempt for user: {user.username} (wrong password)")
        except Exception:
            pass
        if lockout.record_failed_login(db, user):
            from app.services.audit_service import log_action
            log_action(db, user, "account_locked", "auth", "User", user.id,
                       f"Account locked after {lockout.MAX_FAILED_LOGINS} wrong passwords: {user.username}")
            raise HTTPException(
                status_code=status.HTTP_423_LOCKED,
                detail=lockout.locked_message(lockout.LOCK_MINUTES),
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password"
        )

    if user.failed_login_count or user.locked_until:
        lockout.clear_lock(user)
        db.commit()

    # Check license validity — check all roles, allow if ANY role is permitted
    license_allowed = False
    license_reason = ""
    for role_name in user.role_names:
        allowed, reason = is_license_valid_for_login(db, role_name)
        if allowed:
            license_allowed = True
            break
        license_reason = reason
    if not license_allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=license_reason
        )

    # Log successful login
    try:
        from app.services.audit_service import log_action
        log_action(db, user, "login", "auth", "User", user.id,
                   f"{user.first_name} {user.last_name} logged in")
    except Exception:
        pass

    # Create access token
    access_token = create_access_token(data={"sub": user.username})
    
    # Prepare user response
    user_response = UserResponse(
        id=user.id,
        user_id=user.user_id,
        username=user.username,
        email=user.email,
        full_name=f"{user.first_name} {user.last_name}",
        role=user.role.name,
        roles=user.role_names,
        hospital_id=user.hospital_id,
        is_active=user.is_active,
        must_change_password=bool(getattr(user, "must_change_password", False)),
    )
    
    # Get license info
    lic_status = get_license_status(db)
    license_info = LicenseInfo(
        status=lic_status["status"],
        message=lic_status["message"],
        days_remaining=lic_status["days_remaining"],
        features=lic_status.get("features", []),
        expires_at=lic_status.get("expires_at"),
        max_users=lic_status.get("max_users", 0),
        seller_info=lic_status.get("seller_info"),
        support_contact=lic_status.get("support_contact"),
    )

    return TokenResponse(
        access_token=access_token,
        token_type="bearer",
        user=user_response,
        license=license_info,
    )

@router.post("/logout")
async def logout(current_user: User = Depends(get_current_user)):
    return {"message": "Successfully logged out"}

@router.get("/me", response_model=UserResponse)
async def get_current_user_profile(current_user: User = Depends(get_current_user)):
    return UserResponse(
        id=current_user.id,
        user_id=current_user.user_id,
        username=current_user.username,
        email=current_user.email,
        full_name=f"{current_user.first_name} {current_user.last_name}",
        role=current_user.role.name,
        roles=current_user.role_names,
        hospital_id=current_user.hospital_id,
        is_active=current_user.is_active,
        must_change_password=bool(getattr(current_user, "must_change_password", False)),
    )


@router.post("/change-password")
async def change_password(
    payload: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Authenticated password change. Clears the must_change_password flag.

    Used both for the forced first-login change and for any user updating
    their own password later.
    """
    if not verify_password(payload.current_password, current_user.password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    if len(payload.new_password) < 6:
        raise HTTPException(status_code=400, detail="New password must be at least 6 characters")
    if payload.new_password == payload.current_password:
        raise HTTPException(status_code=400, detail="New password must be different from the current password")

    current_user.password_hash = get_password_hash(payload.new_password)
    current_user.must_change_password = False
    db.commit()

    try:
        from app.services.audit_service import log_action
        log_action(db, current_user, "change_password", "auth", "User", current_user.id,
                   f"{current_user.username} changed their own password")
    except Exception:
        pass

    return {"success": True, "message": "Password updated"}


def _require_super_admin(current_user: User = Depends(get_current_user)) -> User:
    if not current_user.has_role("super_admin"):
        raise HTTPException(status_code=403, detail="Super admin access required")
    return current_user


@router.get("/unlock-password")
async def unlock_password_status(current_user: User = Depends(_require_super_admin)):
    """Whether the super admin has set the unlock password (never its value)."""
    return {"is_set": bool(current_user.unlock_password_hash)}


@router.put("/unlock-password")
async def set_unlock_password(
    payload: UnlockPasswordRequest,
    current_user: User = Depends(_require_super_admin),
    db: Session = Depends(get_db),
):
    """Set or replace the one password that unlocks any user."""
    if not verify_password(payload.current_password, current_user.password_hash):
        raise HTTPException(status_code=400, detail="Your sign-in password is incorrect")
    problem = lockout.password_problem(
        payload.unlock_password, lockout.MIN_UNLOCK_PASSWORD_LENGTH, "Unlock password")
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    if payload.unlock_password == payload.current_password:
        raise HTTPException(
            status_code=400,
            detail="The unlock password must be different from your sign-in password")

    current_user.unlock_password_hash = get_password_hash(payload.unlock_password)
    db.commit()

    from app.services.audit_service import log_action
    log_action(db, current_user, "set_unlock_password", "auth", "User", current_user.id,
               f"{current_user.username} set the unlock password")
    return {"success": True, "message": "Unlock password saved"}


@router.post("/recover-account")
async def recover_account(
    payload: RecoverAccountRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """"Forgot password?" on the sign-in page.

    Needs the super admin's unlock password. Unlocks the user and, when
    ``new_password`` is given, sets it. Does not sign anyone in. The unlock
    password is checked before the username so that nothing about which
    accounts exist is revealed to someone who does not have it.
    """
    from app.services.audit_service import log_action

    client = request.client.host if request.client else "unknown"
    if lockout.recovery_blocked(client):
        raise HTTPException(
            status_code=429,
            detail="Too many wrong unlock passwords. Please wait 15 minutes and try again.")

    holder = lockout.unlock_password_holder(db)
    if holder is None:
        raise HTTPException(
            status_code=400,
            detail="The super admin has not set an unlock password yet. "
                   "Ask an administrator to reset your password from Users.")

    if not lockout.unlock_password_matches(holder, payload.unlock_password):
        lockout.record_recovery_failure(client)
        log_action(db, None, "account_recovery_failed", "auth", "User", None,
                   f"Wrong unlock password entered for username: {payload.username[:50]}",
                   ip_address=client)
        raise HTTPException(status_code=400, detail="Unlock password is incorrect")
    lockout.record_recovery_success(client)

    user = db.query(User).filter(User.username == payload.username).first()
    if user is None:
        raise HTTPException(status_code=404, detail="No user with that username")
    if user.has_role("super_admin"):
        raise HTTPException(
            status_code=403,
            detail="The unlock password cannot be used on the super admin account")
    if not user.is_active:
        raise HTTPException(
            status_code=403,
            detail="This account has been disabled. An administrator must restore it from Users.")

    if payload.new_password is not None:
        problem = lockout.password_problem(
            payload.new_password, lockout.MIN_PASSWORD_LENGTH, "New password")
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        if lockout.unlock_password_matches(holder, payload.new_password):
            raise HTTPException(
                status_code=400,
                detail="New password must be different from the unlock password")
        user.password_hash = get_password_hash(payload.new_password)
        user.must_change_password = False
    lockout.clear_lock(user)
    db.commit()

    done = "Password changed and account unlocked" if payload.new_password is not None else "Account unlocked"
    log_action(db, None, "account_recovered", "auth", "User", user.id,
               f"{done} with the unlock password: {user.username}", ip_address=client)
    return {"success": True, "message": f"{done}. You can sign in now."}
