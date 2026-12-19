"""On-the-spot admin approval for POS per-line rate overrides.

Flow
----
1. A non-admin seller enters a custom strip rate at the sales counter. The
   dialog asks for an approving admin's username + password and calls
   ``POST /api/pharmacy/rate-override/approve``.
2. That endpoint verifies the admin's credentials and returns a short-lived
   signed approval token (HS256 JWT, app ``settings.secret_key``) binding
   approver, requester, hospital, medicine, batch, strip rate and reason.
3. The sale create / edit line carries the token in ``rate_override_approval``.
   ``_process_sale_lines`` verifies it and consumes its ``jti`` (single use).

State kept in memory (per backend process)
------------------------------------------
* Failed approval attempts — a sliding 10-minute window keyed by requester id
  and by approver username. ``MAX_FAILURES`` failures lock that key for
  ``LOCKOUT_SECONDS`` (HTTP 429). A backend restart clears the counters.
* Used token ids — ``jti -> exp``; entries are pruned once the token would have
  expired anyway. A restart inside the 10-minute token lifetime would allow a
  token to be reused once more; accepted trade-off (the backend is a single
  process on the hospital LAN and the token is still bound to one requester,
  medicine, batch and rate).
"""
from __future__ import annotations

import secrets
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Deque, Dict, Iterable, Optional, Tuple

from jose import ExpiredSignatureError, JWTError, jwt

from config.settings import settings

TOKEN_TYPE = "pharmacy_rate_override_approval"
TOKEN_TTL_SECONDS = 10 * 60

MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 10 * 60
LOCKOUT_SECONDS = 10 * 60

_lock = threading.Lock()
_failures: Dict[Tuple[str, str], Deque[float]] = {}
_locked_until: Dict[Tuple[str, str], float] = {}
_used_jtis: Dict[str, float] = {}


def _now() -> float:
    return time.time()


def reset_state() -> None:
    """Clear limiter + used-token memory (tests)."""
    with _lock:
        _failures.clear()
        _locked_until.clear()
        _used_jtis.clear()


# ---------------------------------------------------------------------------
# Brute-force limiter
# ---------------------------------------------------------------------------

def _keys(requester_id: int, approver_username: str) -> Tuple[Tuple[str, str], ...]:
    return (
        ("requester", str(requester_id)),
        ("approver", (approver_username or "").strip().lower()),
    )


def locked_seconds_left(requester_id: int, approver_username: str) -> int:
    """Seconds until the requester / approver key unlocks (0 = not locked)."""
    now = _now()
    left = 0.0
    with _lock:
        for key in _keys(requester_id, approver_username):
            until = _locked_until.get(key)
            if until is None:
                continue
            if until <= now:
                _locked_until.pop(key, None)
                _failures.pop(key, None)
                continue
            left = max(left, until - now)
    return int(left + 0.999) if left else 0


def record_failure(requester_id: int, approver_username: str) -> None:
    now = _now()
    with _lock:
        for key in _keys(requester_id, approver_username):
            q = _failures.setdefault(key, deque())
            while q and now - q[0] > FAILURE_WINDOW_SECONDS:
                q.popleft()
            q.append(now)
            if len(q) >= MAX_FAILURES:
                _locked_until[key] = now + LOCKOUT_SECONDS


def record_success(requester_id: int, approver_username: str) -> None:
    with _lock:
        for key in _keys(requester_id, approver_username):
            _failures.pop(key, None)


# ---------------------------------------------------------------------------
# Approval tokens
# ---------------------------------------------------------------------------

def issue_token(
    *,
    approver_id: int,
    requester_id: int,
    hospital_id: int,
    medicine_id: int,
    batch_id: Optional[int],
    strip_rate: float,
    reason: str,
) -> Tuple[str, datetime]:
    exp = int(_now()) + TOKEN_TTL_SECONDS
    payload = {
        "typ": TOKEN_TYPE,
        "approver_id": int(approver_id),
        "requester_id": int(requester_id),
        "hospital_id": int(hospital_id),
        "medicine_id": int(medicine_id),
        "batch_id": int(batch_id) if batch_id else None,
        "strip_rate": round(float(strip_rate), 2),
        "reason": reason,
        "jti": secrets.token_hex(16),
        "exp": exp,
    }
    token = jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)
    return token, datetime.fromtimestamp(exp, tz=timezone.utc)


class ApprovalError(Exception):
    """Token missing / invalid / mismatched. ``expired`` marks a stale token."""

    def __init__(self, message: str, *, expired: bool = False):
        super().__init__(message)
        self.expired = expired


def decode_token(token: str) -> dict:
    """Signature + expiry + type check. Raises ApprovalError."""
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
    except ExpiredSignatureError:
        raise ApprovalError("expired", expired=True)
    except JWTError:
        raise ApprovalError("invalid")
    if payload.get("typ") != TOKEN_TYPE or not payload.get("jti"):
        raise ApprovalError("invalid")
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or exp <= _now():
        raise ApprovalError("expired", expired=True)
    return payload


def token_matches(
    payload: dict, *, requester_id: int, hospital_id: int,
    medicine_id: int, batch_id: Optional[int], strip_rate: float,
) -> bool:
    return (
        payload.get("requester_id") == requester_id
        and payload.get("hospital_id") == hospital_id
        and payload.get("medicine_id") == medicine_id
        and (payload.get("batch_id") or None) == (batch_id or None)
        and abs(float(payload.get("strip_rate") or 0) - round(float(strip_rate), 2)) < 0.005
    )


def reserve_jti(jti: str, exp: float) -> bool:
    """Atomically mark a token id as used. False when it was already used."""
    now = _now()
    with _lock:
        for k in [k for k, e in _used_jtis.items() if e <= now]:
            _used_jtis.pop(k, None)
        if jti in _used_jtis:
            return False
        _used_jtis[jti] = float(exp)
        return True


def release_jtis(jtis: Iterable[str]) -> None:
    """Give tokens back when the sale that consumed them was not saved."""
    with _lock:
        for j in jtis:
            _used_jtis.pop(j, None)
