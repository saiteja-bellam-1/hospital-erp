from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session, joinedload
from typing import Optional
from config.database import get_db
from app.models.user import User, UserRole, UserPermission
from app.utils.auth import verify_token, has_permission, UserRoles, Modules

security = HTTPBearer()

def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db)
) -> User:
    token = credentials.credentials
    payload = verify_token(token)

    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    username: str = payload.get("sub")
    if username is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = (
        db.query(User)
        .options(joinedload(User.role))
        .filter(User.username == username)
        .first()
    )
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return user


def _role_ids(user: User) -> list:
    """Multi-role ids plus the legacy primary role_id, de-duplicated, in order."""
    ids = [r.id for r in (user.roles or [])]
    if user.role_id and user.role_id not in ids:
        ids.append(user.role_id)
    return ids


def _role_module_permissions(db: Session, role_ids, module: str) -> dict:
    """{role_id: permissions list} for one module, fetched in a single query
    (previously one query per role). Keeps the first row per role, matching
    the old per-role ``.first()``."""
    from app.models.permissions import RoleModulePermission
    ids = [rid for rid in role_ids if rid]
    if not ids:
        return {}
    rows = (
        db.query(RoleModulePermission.role_id, RoleModulePermission.permissions)
        .filter(
            RoleModulePermission.role_id.in_(ids),
            RoleModulePermission.module_name == module,
        )
        .order_by(RoleModulePermission.id)
        .all()
    )
    out: dict = {}
    for rid, perms in rows:
        out.setdefault(rid, perms)
    return out


def _user_has_any_role(user: User, role_names: list) -> bool:
    """Check if user has ANY of the given roles (checks both primary and multi-role)."""
    user_roles = set(user.role_names)
    return bool(user_roles & set(role_names))


def require_permission(module: str, action: str):
    def permission_checker(
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db)
    ):
        user_roles = set(current_user.role_names)

        if UserRoles.SUPER_ADMIN in user_roles:
            return current_user

        if UserRoles.HOSPITAL_ADMIN in user_roles:
            return current_user

        # Lab admin gets full lab-module decorator access; technicians use role grants.
        if module == Modules.LAB and UserRoles.LAB_ADMIN in user_roles:
            return current_user

        # Check if module is enabled in system settings
        from app.models.system import SystemModule
        sys_module = db.query(SystemModule).filter(
            SystemModule.module_name == module
        ).first()
        if sys_module and not sys_module.is_enabled:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Module '{module}' is not enabled"
            )

        # Check if module is covered by the license or an active trial
        from app.services.license_service import license_denies_module
        if license_denies_module(db, module):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Module '{module}' is not included in your license"
            )

        perm_map = _role_module_permissions(
            db, [r.id for r in (current_user.roles or [])] + [current_user.role_id], module
        )

        # Check role-based permissions for ALL of the user's roles
        for r in (current_user.roles or []):
            role_permissions = perm_map.get(r.id)

            if role_permissions:
                action_mapping = {
                    'read': ['view_appointments', 'view_patients', 'view_schedules', 'read',
                             'view_reports', 'view_records', 'view_history', 'view_prescriptions',
                             'view_occupancy', 'view_financial_reports', 'view_system_reports',
                             'view_vitals', 'view_mar'],
                    'write': ['schedule_appointments', 'register_patients', 'manage_queues', 'write',
                              'update_appointments', 'create_reports', 'edit_records', 'create_prescriptions',
                              'process_payments', 'generate_invoices', 'dispense_medications',
                              'admit_patients', 'discharge_patients', 'manage_tests', 'set_rates',
                              'manage_inventory', 'manage_templates', 'manage_equipment', 'generate_reports',
                              'record_vitals', 'administer_medications', 'manage_nursing_notes',
                              'manage_allergies'],
                    'delete': ['cancel_appointments', 'schedule_appointments', 'delete',
                               'handle_refunds', 'manage_tests', 'manage_inventory'],
                    'admin': ['manage_schedules', 'admin', 'manage_users', 'manage_roles',
                              'manage_modules', 'manage_settings', 'manage_suppliers',
                              'manage_insurance', 'manage_beds', 'manage_wards', 'set_room_rates']
                }

                required_perms = action_mapping.get(action, [action])
                for perm in required_perms:
                    if perm in role_permissions:
                        return current_user

        # Also check primary role_id permissions (backward compat)
        role_permissions = perm_map.get(current_user.role_id)
        if role_permissions:
            action_mapping = {
                'read': ['view_appointments', 'view_patients', 'view_schedules', 'read',
                         'view_reports', 'view_records', 'view_history', 'view_prescriptions',
                         'view_occupancy', 'view_financial_reports', 'view_system_reports'],
                'write': ['schedule_appointments', 'register_patients', 'manage_queues', 'write',
                          'update_appointments', 'create_reports', 'edit_records', 'create_prescriptions',
                          'process_payments', 'generate_invoices', 'dispense_medications',
                          'admit_patients', 'discharge_patients', 'manage_tests', 'set_rates',
                          'manage_inventory', 'manage_templates', 'manage_equipment', 'generate_reports'],
                'delete': ['cancel_appointments', 'schedule_appointments', 'delete',
                           'handle_refunds', 'manage_tests', 'manage_inventory'],
                'admin': ['manage_schedules', 'admin', 'manage_users', 'manage_roles',
                          'manage_modules', 'manage_settings', 'manage_suppliers',
                          'manage_insurance', 'manage_beds', 'manage_wards', 'set_room_rates']
            }
            required_perms = action_mapping.get(action, [action])
            for perm in required_perms:
                if perm in role_permissions:
                    return current_user

        # Fallback to user-specific permissions
        user_permissions = db.query(UserPermission).filter(
            UserPermission.user_id == current_user.id
        ).all()

        if not has_permission(user_permissions, module, action):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Insufficient permissions for {action} on {module}"
            )

        return current_user

    return permission_checker

def require_feature_permission(module: str, permission_name: str):
    """Require a specific permission key on the given module (fine-grained auth).

    Unlike `require_permission(module, action)` which matches any permission in
    an action bucket, this checks for one specific permission name. Super_admin
    and hospital_admin bypass. Module-enabled and license gates still apply."""
    def feature_checker(
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ):
        user_roles = set(current_user.role_names)

        if UserRoles.SUPER_ADMIN in user_roles:
            return current_user
        if UserRoles.HOSPITAL_ADMIN in user_roles:
            return current_user

        # Module-enabled check
        from app.models.system import SystemModule
        sys_module = db.query(SystemModule).filter(
            SystemModule.module_name == module
        ).first()
        if sys_module and not sys_module.is_enabled:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Module '{module}' is not enabled",
            )

        # License / trial feature gate
        from app.services.license_service import license_denies_module
        if license_denies_module(db, module):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Module '{module}' is not included in your license",
            )

        from app.models.permissions import RoleModulePermission

        # Collect all role ids the user has (multi-role + legacy primary role_id)
        perms_by_role = _role_module_permissions(db, _role_ids(current_user), module)
        for perms in perms_by_role.values():
            if perms and permission_name in perms:
                return current_user

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Permission '{permission_name}' required on {module}",
        )
    return feature_checker


def user_has_feature_permission(
    db: Session,
    current_user: User,
    module: str,
    permission_name: str,
) -> bool:
    """Return True if the user holds a specific module permission (admins bypass)."""
    user_roles = set(current_user.role_names)
    if UserRoles.SUPER_ADMIN in user_roles or UserRoles.HOSPITAL_ADMIN in user_roles:
        return True

    from app.models.system import SystemModule
    sys_module = db.query(SystemModule).filter(
        SystemModule.module_name == module
    ).first()
    if sys_module and not sys_module.is_enabled:
        return False

    from app.services.license_service import license_denies_module
    if license_denies_module(db, module):
        return False

    from app.models.permissions import RoleModulePermission

    perms_by_role = _role_module_permissions(db, _role_ids(current_user), module)
    for perms in perms_by_role.values():
        if perms and permission_name in perms:
            return True
    return False


def require_feature_permission_any(module: str, *permission_names: str):
    """Require at least one of the listed permission keys on the module."""
    names = tuple(permission_names)
    if not names:
        raise ValueError("require_feature_permission_any needs at least one permission")

    def feature_checker(
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ):
        user_roles = set(current_user.role_names)
        if UserRoles.SUPER_ADMIN in user_roles or UserRoles.HOSPITAL_ADMIN in user_roles:
            return current_user

        from app.models.system import SystemModule
        sys_module = db.query(SystemModule).filter(
            SystemModule.module_name == module
        ).first()
        if sys_module and not sys_module.is_enabled:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Module '{module}' is not enabled",
            )

        from app.services.license_service import license_denies_module
        if license_denies_module(db, module):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Module '{module}' is not included in your license",
            )

        # Module + license gates were checked above; fetch role grants once
        # instead of re-running every gate per permission name.
        perms_by_role = _role_module_permissions(db, _role_ids(current_user), module)
        for perms in perms_by_role.values():
            if perms and any(name in perms for name in names):
                return current_user

        joined = "', '".join(names)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"One of '{joined}' required on {module}",
        )

    return feature_checker


def require_canteen_permission(permission_name: str):
    """Canteen permission check gated by the inpatient module.

    Canteen is always available when inpatient is enabled/licensed — there is
    no separate license feature or SystemModule row for canteen. Permission
    keys still live under module_name=\"canteen\".

    Do NOT call user_has_feature_permission() here: that helper also requires
    the module name to appear in license.features, which would always deny
    canteen (it is not a licensed feature).
    """
    def checker(
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ):
        user_roles = set(current_user.role_names)
        if UserRoles.SUPER_ADMIN in user_roles or UserRoles.HOSPITAL_ADMIN in user_roles:
            return current_user

        from app.models.system import SystemModule
        sys_module = db.query(SystemModule).filter(
            SystemModule.module_name == Modules.INPATIENT
        ).first()
        if sys_module and not sys_module.is_enabled:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Inpatient module is not enabled (required for canteen)",
            )

        from app.services.license_service import license_denies_module
        if license_denies_module(db, Modules.INPATIENT):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Inpatient is not included in your license (required for canteen)",
            )

        from app.models.permissions import RoleModulePermission

        perms_by_role = _role_module_permissions(db, _role_ids(current_user), Modules.CANTEEN)
        for perms in perms_by_role.values():
            if perms and permission_name in perms:
                return current_user

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Permission '{permission_name}' required on canteen",
        )

    return checker


def require_role(required_roles: list):
    def role_checker(current_user: User = Depends(get_current_user)):
        if not _user_has_any_role(current_user, required_roles):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient role permissions"
            )
        return current_user

    return role_checker

def require_super_admin(current_user: User = Depends(get_current_user)):
    if not current_user.has_role(UserRoles.SUPER_ADMIN):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super admin access required"
        )
    return current_user

def require_hospital_admin_or_above(current_user: User = Depends(get_current_user)):
    if not _user_has_any_role(current_user, [UserRoles.SUPER_ADMIN, UserRoles.HOSPITAL_ADMIN]):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Hospital admin or super admin access required"
        )
    return current_user
