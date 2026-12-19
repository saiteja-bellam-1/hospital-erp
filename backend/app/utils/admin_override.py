"""Shared plumbing for super_admin / hospital_admin edit & hard-delete overrides.

Every admin-override endpoint (routers ``admin_override_inpatient``,
``admin_override_lab``, ``admin_override_billing``) follows the same contract:

* Only ``super_admin`` / ``hospital_admin`` may call it
  (``Depends(require_admin_override)``).
* The request body carries a mandatory ``reason`` (min 3 chars):
    - edits:   ``PUT  .../{id}``  body = ``{"reason": "...", <changed fields>}``
    - deletes: ``DELETE .../{id}`` body = ``{"reason": "..."}``
* Admins bypass business locks (billed / finalised / discharged / 24h windows).
  Rows are hard-deleted; anything derived from them (bill totals, room/bed
  counts, day-wise collections) must be recalculated in the same transaction.
* After commit, call ``audit_override`` so the reason + before/after snapshot
  lands in the audit log (category ``admin_override``).
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, Iterable, Optional

from fastapi import Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.user import User
from app.services.audit_service import log_action
from app.utils.auth import UserRoles
from app.utils.dependencies import get_current_user

ADMIN_OVERRIDE_ROLES = (UserRoles.SUPER_ADMIN, UserRoles.HOSPITAL_ADMIN)
AUDIT_CATEGORY = "admin_override"


def is_override_admin(user: User) -> bool:
    return bool(set(getattr(user, "role_names", []) or []) & set(ADMIN_OVERRIDE_ROLES))


def require_admin_override(current_user: User = Depends(get_current_user)) -> User:
    """Allow only super_admin / hospital_admin."""
    if not is_override_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Super Admin or Hospital Admin can edit or delete this record",
        )
    return current_user


class OverrideReason(BaseModel):
    """Body for admin DELETE calls (and base class for admin edit bodies)."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=3, max_length=500)

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, v: str) -> str:
        v = (v or "").strip()
        if len(v) < 3:
            raise ValueError("A reason of at least 3 characters is required")
        return v


class OverrideEdit(OverrideReason):
    """Base for admin edit bodies. Subclass and add Optional fields; read the
    changes with ``changes(body)`` so only fields the client sent are applied."""


def changes(body: OverrideEdit) -> Dict[str, Any]:
    """Fields the client actually sent, minus ``reason``."""
    data = body.model_dump(exclude_unset=True)
    data.pop("reason", None)
    return data


def _plain(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def snapshot(obj: Any, fields: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Column values of a SQLAlchemy row, for before/after audit details."""
    if obj is None:
        return {}
    cols = fields or [c.key for c in obj.__table__.columns]
    return {f: _plain(getattr(obj, f, None)) for f in cols}


def apply_changes(obj: Any, data: Dict[str, Any]) -> Dict[str, Any]:
    """setattr each change; return {field: [old, new]} for those that differed."""
    diff = {}
    for key, new in data.items():
        old = getattr(obj, key, None)
        if _plain(old) != _plain(new):
            diff[key] = [_plain(old), _plain(new)]
            setattr(obj, key, new)
    return diff


def audit_override(
    db,
    user: User,
    *,
    action: str,              # e.g. "admin_edit" / "admin_delete"
    resource_type: str,       # model / feature name, e.g. "AdmissionDeposit"
    resource_id: Any,
    reason: str,
    description: str = "",
    before: Optional[Dict[str, Any]] = None,
    after: Optional[Dict[str, Any]] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """Write the override to the audit log (never raises)."""
    details = {"reason": reason}
    if before is not None:
        details["before"] = before
    if after is not None:
        details["after"] = after
    if extra:
        details.update(extra)
    log_action(
        db, user, action, AUDIT_CATEGORY, resource_type, resource_id,
        description or f"{action} {resource_type} #{resource_id} — {reason}",
        details=details,
    )
