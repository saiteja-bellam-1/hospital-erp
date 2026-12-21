"""Audit log viewing and management endpoints."""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import func as sql_func, desc
from typing import Optional
from datetime import datetime, date, timedelta
from io import StringIO
import csv

from config.database import get_db
from app.models.user import User
from app.models.audit import AuditLog
from app.models.permissions import HospitalSettings
from app.utils.dependencies import get_current_user
from app.services.audit_service import cleanup_old_logs, get_retention_days

router = APIRouter()

ADMIN_ROLES = ['super_admin', 'hospital_admin']


def _require_admin(user):
    if not any(r in user.role_names for r in ADMIN_ROLES):
        raise HTTPException(status_code=403, detail="Admin access required")


def _apply_date_range(query, date_from: Optional[str], date_to: Optional[str]):
    """Filter AuditLog.timestamp by calendar day.

    Uses a plain range on the indexed timestamp column (index-friendly) instead
    of date(timestamp), which forced a full scan of audit_logs. Falls back to the
    old expression if a value isn't an ISO date.
    """
    if date_from:
        try:
            start = datetime.combine(date.fromisoformat(date_from), datetime.min.time())
            query = query.filter(AuditLog.timestamp >= start)
        except (TypeError, ValueError):
            query = query.filter(sql_func.date(AuditLog.timestamp) >= date_from)
    if date_to:
        try:
            end = datetime.combine(date.fromisoformat(date_to), datetime.min.time()) + timedelta(days=1)
            query = query.filter(AuditLog.timestamp < end)
        except (TypeError, ValueError):
            query = query.filter(sql_func.date(AuditLog.timestamp) <= date_to)
    return query


@router.get("/logs")
async def get_audit_logs(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    user_id: Optional[int] = None,
    category: Optional[str] = None,
    action: Optional[str] = None,
    resource_type: Optional[str] = None,
    resource_id: Optional[str] = None,
    search: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_admin(current_user)

    query = db.query(AuditLog)

    query = _apply_date_range(query, date_from, date_to)
    if user_id:
        query = query.filter(AuditLog.user_id == user_id)
    if category and category != 'all':
        query = query.filter(AuditLog.category == category)
    if action and action != 'all':
        query = query.filter(AuditLog.action == action)
    if resource_type and resource_type != 'all':
        query = query.filter(AuditLog.resource_type == resource_type)
    if resource_id:
        query = query.filter(AuditLog.resource_id == str(resource_id))
    if search:
        q = f"%{search}%"
        query = query.filter(
            AuditLog.description.ilike(q) |
            AuditLog.user_name.ilike(q) |
            AuditLog.resource_type.ilike(q)
        )

    total = query.count()
    logs = query.order_by(desc(AuditLog.timestamp)).offset((page - 1) * page_size).limit(page_size).all()

    return {
        "logs": [
            {
                "id": log.id,
                "timestamp": log.timestamp.isoformat() if log.timestamp else "",
                "user_id": log.user_id,
                "user_name": log.user_name,
                "user_role": log.user_role,
                "action": log.action,
                "category": log.category,
                "resource_type": log.resource_type,
                "resource_id": log.resource_id,
                "description": log.description,
                "ip_address": log.ip_address,
                "details": log.details,
            }
            for log in logs
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


@router.get("/logs/export")
async def export_audit_logs(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    category: Optional[str] = None,
    user_id: Optional[int] = None,
    action: Optional[str] = None,
    resource_type: Optional[str] = None,
    resource_id: Optional[str] = None,
    search: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_admin(current_user)

    query = db.query(AuditLog)
    query = _apply_date_range(query, date_from, date_to)
    if category and category != 'all':
        query = query.filter(AuditLog.category == category)
    if user_id:
        query = query.filter(AuditLog.user_id == user_id)
    if action and action != 'all':
        query = query.filter(AuditLog.action == action)
    if resource_type and resource_type != 'all':
        query = query.filter(AuditLog.resource_type == resource_type)
    if resource_id:
        query = query.filter(AuditLog.resource_id == str(resource_id))
    if search:
        q = f"%{search}%"
        query = query.filter(
            AuditLog.description.ilike(q) |
            AuditLog.user_name.ilike(q) |
            AuditLog.resource_type.ilike(q)
        )

    logs = query.order_by(desc(AuditLog.timestamp)).all()

    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(['Timestamp', 'User', 'Role', 'Action', 'Category', 'Resource', 'Resource ID', 'Description', 'IP'])
    for log in logs:
        writer.writerow([
            log.timestamp.isoformat() if log.timestamp else "",
            log.user_name, log.user_role, log.action, log.category,
            log.resource_type, log.resource_id, log.description, log.ip_address,
        ])

    output.seek(0)
    filename = f"audit_logs_{date_from or 'all'}_{date_to or 'all'}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


@router.get("/stats")
async def get_audit_stats(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_admin(current_user)

    today = date.today()
    today_start = datetime.combine(today, datetime.min.time())
    tomorrow_start = today_start + timedelta(days=1)
    total = db.query(sql_func.count(AuditLog.id)).scalar()
    # Range on the indexed timestamp column instead of date(timestamp) (full scan).
    today_count = db.query(sql_func.count(AuditLog.id)).filter(
        AuditLog.timestamp >= today_start, AuditLog.timestamp < tomorrow_start
    ).scalar()

    # Category breakdown
    categories = db.query(
        AuditLog.category, sql_func.count(AuditLog.id)
    ).group_by(AuditLog.category).all()

    # Active users today
    active_users = db.query(sql_func.count(sql_func.distinct(AuditLog.user_id))).filter(
        AuditLog.timestamp >= today_start, AuditLog.timestamp < tomorrow_start
    ).scalar()

    retention = get_retention_days(db)

    return {
        "total_logs": total,
        "today_logs": today_count,
        "active_users_today": active_users,
        "retention_days": retention,
        "categories": {cat: count for cat, count in categories if cat},
    }


@router.get("/distinct-values")
async def get_distinct_values(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_admin(current_user)
    cats = db.query(AuditLog.category).distinct().order_by(AuditLog.category).all()
    actions = db.query(AuditLog.action).distinct().order_by(AuditLog.action).all()
    rtypes = db.query(AuditLog.resource_type).distinct().order_by(AuditLog.resource_type).all()
    return {
        "categories": [c[0] for c in cats if c[0]],
        "actions": [a[0] for a in actions if a[0]],
        "resource_types": [r[0] for r in rtypes if r[0]],
    }


@router.get("/retention")
async def get_retention_config(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_admin(current_user)
    return {"retention_days": get_retention_days(db)}


@router.put("/retention")
async def set_retention_config(
    data: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_admin(current_user)
    days = data.get("retention_days", 90)
    if days < 7:
        raise HTTPException(status_code=400, detail="Minimum retention is 7 days")

    setting = db.query(HospitalSettings).filter(
        HospitalSettings.setting_key == "audit_retention_days"
    ).first()

    if setting:
        setting.setting_value = str(days)
    else:
        setting = HospitalSettings(
            setting_key="audit_retention_days",
            setting_value=str(days),
            setting_category="audit",
        )
        db.add(setting)

    db.commit()
    return {"message": f"Retention set to {days} days", "retention_days": days}


@router.post("/cleanup")
async def run_cleanup(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_admin(current_user)
    retention = get_retention_days(db)
    deleted = cleanup_old_logs(db, retention)
    return {"message": f"Deleted {deleted} old log entries", "deleted": deleted}
