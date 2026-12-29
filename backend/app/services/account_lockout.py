"""Sign-in lockout and the super admin's single unlock password.

Lockout
-------
``MAX_FAILED_LOGINS`` wrong passwords in a row lock an account for
``LOCK_MINUTES``. The lock ends by itself, when an admin unlocks the user, or
through the "Forgot password?" form on the sign-in page.

Unlock password
---------------
The super admin sets ONE unlock password that works for every other user. Typed
on the "Forgot password?" form it unlocks the named account and, optionally,
sets a new password for it. It is not a sign-in password: it never opens a
session as somebody else, so the audit log keeps naming the real person.
It does not work on the super admin account itself, otherwise anyone who was
told the unlock password could take over the highest account.

Only its bcrypt hash is stored, on the super admin's own user row.

Wrong unlock passwords are counted in memory (per computer and overall); a
backend restart clears those counters.
"""
from __future__ import annotations

import math
import threading
import time
from collections import deque
from datetime import timedelta
from typing import Deque, Dict, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.user import User
from app.utils.auth import verify_password
from app.utils.time import system_now

MAX_FAILED_LOGINS = 5
LOCK_MINUTES = 15

RECOVERY_WINDOW_SECONDS = 15 * 60
MAX_RECOVERY_FAILURES_PER_CLIENT = 5
MAX_RECOVERY_FAILURES_TOTAL = 20

MIN_UNLOCK_PASSWORD_LENGTH = 8
MIN_PASSWORD_LENGTH = 6
MAX_PASSWORD_BYTES = 72  # bcrypt ignores or rejects anything longer


# ---------------------------------------------------------------------------
# Sign-in lockout
# ---------------------------------------------------------------------------

def locked_minutes_left(user: User) -> int:
    """Whole minutes until the account unlocks (0 = not locked)."""
    if not user.locked_until:
        return 0
    left = (user.locked_until - system_now()).total_seconds()
    # More than a full lock left means the computer's clock was moved back.
    if left <= 0 or left > LOCK_MINUTES * 60:
        return 0
    return math.ceil(left / 60)


def locked_message(minutes: int) -> str:
    return (
        f"Account locked after too many wrong passwords. Try again in {minutes} "
        f"minute{'s' if minutes != 1 else ''}, or use \"Forgot password?\" with "
        "your super admin to unlock it now."
    )


def clear_lock(user: User) -> None:
    """Forget failed attempts and any lock. Caller commits."""
    user.failed_login_count = 0
    user.locked_until = None


def record_failed_login(db: Session, user: User) -> bool:
    """Count one wrong password. Returns True when it locked the account."""
    if user.locked_until:  # an earlier lock that has run out: start afresh
        clear_lock(user)
        db.flush()
    # Counted in SQL so simultaneous attempts cannot overwrite each other.
    db.query(User).filter(User.id == user.id).update(
        {User.failed_login_count: func.coalesce(User.failed_login_count, 0) + 1},
        synchronize_session=False,
    )
    db.flush()
    db.refresh(user)
    locked = user.failed_login_count >= MAX_FAILED_LOGINS
    if locked:
        user.locked_until = system_now() + timedelta(minutes=LOCK_MINUTES)
    db.commit()
    return locked


# ---------------------------------------------------------------------------
# Unlock password
# ---------------------------------------------------------------------------

def password_problem(password: str, minimum: int, label: str) -> Optional[str]:
    if len(password) < minimum:
        return f"{label} must be at least {minimum} characters"
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        return f"{label} is too long"
    return None


def unlock_password_holder(db: Session) -> Optional[User]:
    """The active super admin who has set an unlock password, if any."""
    rows = db.query(User).filter(
        User.unlock_password_hash.isnot(None), User.is_active == True  # noqa: E712
    ).all()
    return next((u for u in rows if u.has_role("super_admin")), None)


def unlock_password_matches(holder: User, password: str) -> bool:
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        return False
    return verify_password(password, holder.unlock_password_hash)


# ---------------------------------------------------------------------------
# Guess limiter for the unlock password
# ---------------------------------------------------------------------------

_TOTAL = "*"
_lock = threading.Lock()
_failures: Dict[str, Deque[float]] = {}


def _now() -> float:
    return time.time()


def reset_recovery_limiter() -> None:
    with _lock:
        _failures.clear()


def recovery_blocked(client: str) -> bool:
    cutoff = _now() - RECOVERY_WINDOW_SECONDS
    with _lock:
        for key in list(_failures):
            q = _failures[key]
            while q and q[0] < cutoff:
                q.popleft()
            if not q:
                del _failures[key]
        return (
            len(_failures.get(client, ())) >= MAX_RECOVERY_FAILURES_PER_CLIENT
            or len(_failures.get(_TOTAL, ())) >= MAX_RECOVERY_FAILURES_TOTAL
        )


def record_recovery_failure(client: str) -> None:
    now = _now()
    with _lock:
        for key in (client, _TOTAL):
            _failures.setdefault(key, deque()).append(now)


def record_recovery_success(client: str) -> None:
    with _lock:
        _failures.pop(client, None)
