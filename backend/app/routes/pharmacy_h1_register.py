"""Schedule H / H1 register for reception and for pharmacy users with the narcotic register permission."""
from datetime import date
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from app.models.system import SystemModule
from app.models.user import User
from app.services.license_service import license_denies_module
from app.services.pharmacy_h1_register import h1_register, register_pdf
from app.services.pharmacy_store_service import resolve_report_store_filter
from app.utils.auth import Modules
from app.utils.dependencies import get_current_user, user_has_feature_permission
from config.database import get_db

router = APIRouter()

_MAX_DAYS = 366


def _store_scope(db: Session, user: User) -> Optional[int]:
    """Check access; return the store to limit to, or None for every store."""
    module = db.query(SystemModule).filter(SystemModule.module_name == Modules.PHARMACY).first()
    if (module and not module.is_enabled) or license_denies_module(db, Modules.PHARMACY):
        raise HTTPException(status_code=403, detail="The pharmacy module is not enabled")
    if {"receptionist", "hospital_admin", "super_admin"} & set(user.role_names):
        return None
    if user_has_feature_permission(db, user, Modules.PHARMACY, "view_narcotic_register"):
        return resolve_report_store_filter(db, user, None)
    raise HTTPException(status_code=403, detail="Not authorized to view the H1 report")


def _register(
    date_from: date, date_to: date, schedule: Literal["h_h1", "h1", "h", "all"] = "h_h1",
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
) -> dict:
    from app.routes.pharmacy import _pharmacy_hospital_info_for_pdf
    store_id = _store_scope(db, current_user)
    if date_to < date_from:
        raise HTTPException(status_code=400, detail="The To date is before the From date")
    if (date_to - date_from).days >= _MAX_DAYS:
        raise HTTPException(status_code=400, detail="Choose a period of one year or less")
    info = _pharmacy_hospital_info_for_pdf(db, current_user.hospital_id)
    return h1_register(
        db, current_user.hospital_id, date_from, date_to, schedule=schedule,
        name=info["name"], address=info["address"], store_id=store_id,
    )


@router.get("/reports/h1-register")
def get_h1_register(data: dict = Depends(_register)):
    return data


@router.get("/reports/h1-register/pdf")
def get_h1_register_pdf(data: dict = Depends(_register)):
    return Response(
        content=register_pdf(data["lines"]).getvalue(), media_type="application/pdf",
        headers={"Content-Disposition": 'inline; filename="h1_register.pdf"'},
    )
