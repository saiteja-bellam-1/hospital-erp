"""
KT HEALTH ERP — License Manager
Standalone internal tool for generating and managing license files.
"""
from fastapi import FastAPI, HTTPException, UploadFile, File, Depends, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, model_validator, field_validator
from typing import Optional, List, Literal
from datetime import datetime, timedelta, timezone
import calendar
import sqlite3
import secrets
import json
import os
import sys
import base64
import re
from urllib.parse import quote
import jwt
import bcrypt

app = FastAPI(title="KT HEALTH ERP — License Manager", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# When running as frozen .exe, store data (DB + keys) next to the .exe, not in temp dir
if getattr(sys, 'frozen', False):
    DATA_DIR = os.path.dirname(sys.executable)
else:
    DATA_DIR = BASE_DIR

DB_PATH = os.path.join(DATA_DIR, "licenses.db")

# JWT for login sessions (local internal tool)
JWT_SECRET = os.environ.get("LICENSE_MANAGER_JWT_SECRET", "kt-license-manager-dev-secret-change-me")
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = 24
VALID_ROLES = ("admin", "support_agent")
SUPPORT_STATUSES = ("open", "in_progress", "resolved", "closed")


# ============================================================
# Database
# ============================================================

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def _verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except Exception:
        return False


def _seed_default_admin(conn):
    """Create default admin if no users exist yet."""
    count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if count:
        return
    conn.execute(
        "INSERT INTO users (username, password_hash, full_name, role, is_active) VALUES (?, ?, ?, ?, 1)",
        ("admin", _hash_password("admin123"), "Administrator", "admin"),
    )


# Unambiguous alphabet — no 0/O, 1/I/L — so IDs can be read over the phone.
LICENSE_ID_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
LICENSE_ID_LENGTH = 8
CUSTOMER_CODE_PREFIX = "C"
CUSTOMER_CODE_LENGTH = 8
TERMINAL_LICENSE_STATUSES = ("renewed", "rebound", "revoked")


def generate_license_id() -> str:
    return "".join(secrets.choice(LICENSE_ID_ALPHABET) for _ in range(LICENSE_ID_LENGTH))


def generate_unique_license_id(conn) -> str:
    while True:
        candidate = generate_license_id()
        row = conn.execute("SELECT 1 FROM licenses WHERE license_id = ?", (candidate,)).fetchone()
        if row is None:
            return candidate


def generate_customer_code() -> str:
    """Public customer code: C plus 7 unambiguous characters (8 total)."""
    random_len = CUSTOMER_CODE_LENGTH - len(CUSTOMER_CODE_PREFIX)
    suffix = "".join(secrets.choice(LICENSE_ID_ALPHABET) for _ in range(random_len))
    return f"{CUSTOMER_CODE_PREFIX}{suffix}"


def generate_unique_customer_code(conn) -> str:
    while True:
        candidate = generate_customer_code()
        row = conn.execute(
            "SELECT 1 FROM customers WHERE customer_code = ?", (candidate,)
        ).fetchone()
        if row is None:
            return candidate


def _ensure_customer_codes(conn):
    try:
        conn.execute("ALTER TABLE customers ADD COLUMN customer_code TEXT")
    except Exception:
        pass
    missing = conn.execute(
        "SELECT id FROM customers WHERE customer_code IS NULL OR TRIM(customer_code) = ''"
    ).fetchall()
    for row in missing:
        code = generate_unique_customer_code(conn)
        conn.execute(
            "UPDATE customers SET customer_code = ? WHERE id = ?",
            (code, row["id"]),
        )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_customers_customer_code ON customers(customer_code)"
    )


def _parse_license_predecessor(notes: str):
    text = (notes or "").strip()
    if text.startswith("Renewed from "):
        token = text[len("Renewed from "):].strip().split()
        return "renewed", (token[0] if token else None)
    if text.startswith("Rebound from "):
        token = text[len("Rebound from "):].strip().split()
        return "rebound", (token[0] if token else None)
    return None, None


def _backfill_license_history(conn):
    """Fill predecessor links and events for licenses created before the timeline existed."""
    rows = conn.execute(
        "SELECT license_id, customer_id, notes, created_at, issued_at, supersedes_license_id FROM licenses"
    ).fetchall()
    for row in rows:
        event_type, related = _parse_license_predecessor(row["notes"] or "")
        if related and not row["supersedes_license_id"]:
            conn.execute(
                "UPDATE licenses SET supersedes_license_id = ? WHERE license_id = ?",
                (related, row["license_id"]),
            )
        existing = conn.execute(
            "SELECT 1 FROM license_events WHERE license_id = ? LIMIT 1",
            (row["license_id"],),
        ).fetchone()
        if existing:
            continue
        created = row["created_at"] or row["issued_at"]
        conn.execute(
            """INSERT INTO license_events
               (customer_id, license_id, event_type, related_license_id, actor, summary, created_at)
               VALUES (?, ?, 'issued', NULL, NULL, ?, ?)""",
            (row["customer_id"], row["license_id"], "License issued", created),
        )
        if event_type and related:
            conn.execute(
                """INSERT INTO license_events
                   (customer_id, license_id, event_type, related_license_id, actor, summary, created_at)
                   VALUES (?, ?, ?, ?, NULL, ?, ?)""",
                (row["customer_id"], row["license_id"], event_type, related, row["notes"], created),
            )


def init_db():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS customers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_code TEXT,
            hospital_name TEXT NOT NULL,
            hospital_id TEXT,
            contact_person TEXT,
            phone TEXT,
            email TEXT,
            address TEXT,
            gst_number TEXT,
            machine_id TEXT,
            notes TEXT,
            is_active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS licenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            license_id TEXT UNIQUE NOT NULL,
            customer_id INTEGER,
            hospital_id TEXT NOT NULL,
            hospital_name TEXT NOT NULL,
            machine_id TEXT NOT NULL,
            plan TEXT DEFAULT 'standard',
            max_users INTEGER DEFAULT 50,
            features TEXT DEFAULT '[]',
            modules TEXT DEFAULT '[]',
            issued_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            days INTEGER DEFAULT 365,
            status TEXT DEFAULT 'active',
            lic_file_content TEXT,
            notes TEXT,
            supersedes_license_id TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (customer_id) REFERENCES customers(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL,
            license_id TEXT,
            payment_type TEXT DEFAULT 'license',
            payment_mode TEXT DEFAULT 'cash',
            amount REAL NOT NULL,
            invoice_number TEXT,
            description TEXT,
            payment_date TEXT DEFAULT CURRENT_TIMESTAMP,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (customer_id) REFERENCES customers(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sellers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            address TEXT,
            phone TEXT,
            is_active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            full_name TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'support_agent',
            is_active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS support_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL,
            operator_name TEXT NOT NULL,
            cell_no TEXT,
            problem TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            start_time TEXT,
            end_time TEXT,
            assistant_user_id INTEGER,
            created_by_user_id INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (customer_id) REFERENCES customers(id),
            FOREIGN KEY (assistant_user_id) REFERENCES users(id),
            FOREIGN KEY (created_by_user_id) REFERENCES users(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS license_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER,
            license_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            related_license_id TEXT,
            actor TEXT,
            summary TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (customer_id) REFERENCES customers(id)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_license_events_customer ON license_events(customer_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_license_events_license ON license_events(license_id)"
    )
    # Add customer_id column to licenses if missing (migration for existing DBs)
    try:
        conn.execute("ALTER TABLE licenses ADD COLUMN customer_id INTEGER REFERENCES customers(id)")
    except Exception:
        pass
    # Add gst_number column to customers if missing (migration for existing DBs)
    try:
        conn.execute("ALTER TABLE customers ADD COLUMN gst_number TEXT")
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE licenses ADD COLUMN supersedes_license_id TEXT")
    except Exception:
        pass
    _ensure_customer_codes(conn)
    _backfill_license_history(conn)
    for _col, _typedef in (("logo_mime", "TEXT"), ("logo_data", "TEXT"), ("email", "TEXT")):
        try:
            conn.execute(f"ALTER TABLE sellers ADD COLUMN {_col} {_typedef}")
        except Exception:
            pass
    _seed_default_admin(conn)
    conn.commit()
    conn.close()


init_db()


# ============================================================
# Auth / RBAC
# ============================================================

def _user_public(row) -> dict:
    return {
        "id": row["id"],
        "username": row["username"],
        "full_name": row["full_name"],
        "role": row["role"],
        "is_active": row["is_active"],
        "created_at": row["created_at"] if "created_at" in row.keys() else None,
    }


def create_access_token(user_id: int, role: str) -> str:
    payload = {
        "sub": str(user_id),
        "role": role,
        "exp": datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRE_HOURS),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def get_current_user(authorization: Optional[str] = Header(None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Authentication required")
    token = authorization[7:].strip()
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        user_id = int(payload.get("sub", 0))
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE id = ? AND is_active = 1", (user_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=401, detail="User not found or inactive")
    return _user_public(row)


def require_admin(user: dict = Depends(get_current_user)) -> dict:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


def is_admin(user: dict) -> bool:
    return user.get("role") == "admin"


# ============================================================
# Crypto — Keys embedded directly (single source of truth)
# ============================================================

PRIVATE_KEY_PEM = """-----BEGIN PRIVATE KEY-----
MC4CAQAwBQYDK2VwBCIEIDYWgUAsDV5wahp2+aCkZ0wAnkS9A/jNKDqVJTfsVYw+
-----END PRIVATE KEY-----"""

PUBLIC_KEY_PEM = """-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAxtFBGBmkF6F6hdfnaC4KSVD1wbJoO5G3dP6U0juNzfs=
-----END PUBLIC KEY-----"""


def _license_brand_id() -> str:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "brand.json")
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        brand = str((data or {}).get("id") or "").strip()
        if brand:
            return brand
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return "kt"


def _read_brand_pem(filename: str, fallback: str) -> str:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read().strip()
        if "BEGIN " in text:
            return text
    except OSError:
        pass
    return fallback


def sign_license_data(license_data: dict) -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization

    private_key = serialization.load_pem_private_key(
        _read_brand_pem("brand_private_key.pem", PRIVATE_KEY_PEM).strip().encode(), password=None
    )
    if not isinstance(private_key, Ed25519PrivateKey):
        raise ValueError("Invalid key type: expected Ed25519 private key")

    license_json = json.dumps(license_data, sort_keys=True, default=str)
    license_bytes = license_json.encode("utf-8")
    signature = private_key.sign(license_bytes)

    license_b64 = base64.b64encode(license_bytes).decode("utf-8")
    signature_b64 = base64.b64encode(signature).decode("utf-8")
    return f"{license_b64}\n{signature_b64}"


def _ascii_filename_token(value: str, fallback: str) -> str:
    cleaned = re.sub(r"[^\w.\-]+", "_", value or "", flags=re.ASCII).strip("._")
    return cleaned or fallback


def license_content_disposition(hospital_name: str, machine_id: str) -> str:
    """RFC 5987 Content-Disposition so names with &, quotes, or Unicode don't crash Starlette headers."""
    ascii_name = (
        f"{_ascii_filename_token(hospital_name, 'kthealth')}"
        f"_{_ascii_filename_token(machine_id, 'machine')}.lic"
    )
    display = re.sub(
        r'[\x00-\x1f\\/:*?"<>|]+',
        "_",
        f"{hospital_name or 'kthealth'}_{machine_id or 'machine'}.lic",
    )
    display = re.sub(r"\s+", "_", display)
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(display)}'


# ============================================================
# Schemas
# ============================================================

class CustomerCreate(BaseModel):
    hospital_name: str = Field(..., min_length=1, max_length=200)
    hospital_id: Optional[str] = None
    contact_person: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    address: Optional[str] = None
    gst_number: Optional[str] = Field(default=None, max_length=15)
    machine_id: Optional[str] = None
    notes: Optional[str] = None

    @field_validator("hospital_name")
    @classmethod
    def _strip_hospital_name(cls, v: str) -> str:
        name = (v or "").strip()
        if not name:
            raise ValueError("Hospital name is required")
        return name


class CustomerUpdate(BaseModel):
    hospital_name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    hospital_id: Optional[str] = None
    contact_person: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    address: Optional[str] = None
    gst_number: Optional[str] = Field(default=None, max_length=15)
    machine_id: Optional[str] = None
    notes: Optional[str] = None
    is_active: Optional[int] = None

    @field_validator("hospital_name")
    @classmethod
    def _strip_hospital_name(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        name = v.strip()
        if not name:
            raise ValueError("Hospital name is required")
        return name


class PaymentCreate(BaseModel):
    customer_id: int
    license_id: Optional[str] = None
    payment_type: str = Field(default="license")
    payment_mode: str = Field(default="cash")
    amount: float = Field(..., gt=0)
    invoice_number: Optional[str] = None
    description: Optional[str] = None


MAX_VENDOR_LOGO_BYTES = 150 * 1024


def _sniff_image_mime(raw: bytes) -> Optional[str]:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def canonical_vendor_logo(logo: str, mime: Optional[str]) -> tuple:
    """Return (base64, mime) or raise ValueError. Empty input is rejected."""
    text = (logo or "").strip()
    declared = (mime or "").split(";")[0].strip().lower()
    if text.startswith("data:"):
        header, _, b64part = text.partition(",")
        header_mime = header[5:].split(";")[0].strip().lower()
        if not declared:
            declared = header_mime
        text = b64part
    if declared == "image/jpg":
        declared = "image/jpeg"
    compact = "".join(text.split())
    if not compact or len(compact) > MAX_VENDOR_LOGO_BYTES * 2:
        raise ValueError("Vendor logo must be 150 KB or smaller")
    try:
        raw = base64.b64decode(compact, validate=True)
    except Exception as exc:
        raise ValueError("Vendor logo image is invalid") from exc
    if not raw or len(raw) > MAX_VENDOR_LOGO_BYTES:
        raise ValueError("Vendor logo must be 150 KB or smaller")
    sniffed = _sniff_image_mime(raw)
    if sniffed is None:
        raise ValueError("Vendor logo must be PNG, JPEG, or WebP")
    if declared and declared != sniffed:
        raise ValueError("Vendor logo type does not match the file")
    return base64.b64encode(raw).decode("ascii"), sniffed


def _blank_to_none(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def _clean_email(value):
    value = _blank_to_none(value)
    if value is None:
        return None
    if "@" not in value or "." not in value.split("@")[-1]:
        raise ValueError("Enter a valid email")
    return value


class SellerInfo(BaseModel):
    name: str = Field(..., max_length=200)
    address: Optional[str] = Field(None, max_length=500)
    phone: Optional[str] = Field(None, max_length=40)
    email: Optional[str] = Field(None, max_length=200)
    logo: Optional[str] = None
    logo_mime: Optional[str] = None

    @field_validator("address", "phone", mode="before")
    @classmethod
    def _blank_text(cls, value):
        return _blank_to_none(value)

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, value):
        return _clean_email(value)

    @field_validator("logo", mode="before")
    @classmethod
    def _blank_logo(cls, value):
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _check_logo(self):
        if not self.logo:
            self.logo_mime = None
            return self
        try:
            encoded, mime = canonical_vendor_logo(self.logo, self.logo_mime)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        self.logo = encoded
        self.logo_mime = mime
        return self


def add_months(dt: datetime, months: int) -> datetime:
    """Add calendar months to a datetime, clamping the day to the target month's length."""
    if not months:
        return dt
    total = dt.month - 1 + months
    year = dt.year + total // 12
    month = total % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def compute_expiry(start: datetime, months: int = 0, days: int = 0) -> datetime:
    """Expiry = start + calendar months + extra days."""
    return add_months(start, months) + timedelta(days=days)


class LicenseCreate(BaseModel):
    customer_id: Optional[int] = None
    hospital_id: str = Field(..., max_length=20)
    hospital_name: str = Field(..., min_length=1, max_length=200)
    machine_id: str = Field(..., max_length=20)
    plan: str = Field(default="standard")
    max_users: int = Field(default=50)
    months: int = Field(default=0, ge=0)
    days: int = Field(default=365, ge=0)
    features: List[str] = [
        "outpatient", "lab", "ehr", "admin", "billing", "physiotherapy",
    ]
    modules: List[str] = []
    notes: Optional[str] = None
    seller: Optional[SellerInfo] = None
    gdrive_backup_enabled: bool = False

    @field_validator("hospital_name")
    @classmethod
    def _strip_hospital_name(cls, v: str) -> str:
        name = (v or "").strip()
        if not name:
            raise ValueError("Hospital name is required")
        return name

    @model_validator(mode="after")
    def _check_duration(self):
        if self.months <= 0 and self.days <= 0:
            raise ValueError("Duration must be at least 1 day")
        return self


class LicenseRenew(BaseModel):
    months: int = Field(default=0, ge=0)
    days: int = Field(default=365, ge=0)
    plan: Optional[str] = None
    max_users: Optional[int] = None
    features: Optional[List[str]] = None
    seller: Optional[SellerInfo] = None
    gdrive_backup_enabled: Optional[bool] = None

    @model_validator(mode="after")
    def _check_duration(self):
        if self.months <= 0 and self.days <= 0:
            raise ValueError("Duration must be at least 1 day")
        return self


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=80)
    password: str = Field(..., min_length=1, max_length=200)


class UserCreate(BaseModel):
    username: str = Field(..., min_length=2, max_length=80)
    password: str = Field(..., min_length=6, max_length=200)
    full_name: str = Field(..., min_length=1, max_length=200)
    role: Literal["admin", "support_agent"] = "support_agent"


class UserUpdate(BaseModel):
    full_name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    role: Optional[Literal["admin", "support_agent"]] = None
    is_active: Optional[int] = None
    password: Optional[str] = Field(default=None, min_length=6, max_length=200)


class SupportLogCreate(BaseModel):
    operator_name: str = Field(..., min_length=1, max_length=200)
    cell_no: str = Field(..., min_length=1, max_length=30)
    problem: str = Field(..., min_length=1, max_length=4000)
    status: Literal["open", "in_progress", "resolved", "closed"] = "open"
    assistant_user_id: Optional[int] = None

    @field_validator("operator_name", "cell_no", "problem")
    @classmethod
    def _strip_required(cls, v: str) -> str:
        text = (v or "").strip()
        if not text:
            raise ValueError("Required")
        return text


class SupportLogUpdate(BaseModel):
    operator_name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    cell_no: Optional[str] = Field(default=None, min_length=1, max_length=30)
    problem: Optional[str] = Field(default=None, min_length=1, max_length=4000)
    status: Optional[Literal["open", "in_progress", "resolved", "closed"]] = None
    assistant_user_id: Optional[int] = None


# ============================================================
# API Endpoints
# ============================================================

@app.get("/api/health")
def health():
    """Unauthenticated liveness check for packaging smoke tests / probes."""
    return {"status": "ok"}


@app.post("/api/auth/login")
def login(data: LoginRequest):
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
        (data.username.strip(),),
    ).fetchone()
    conn.close()
    if not row or not row["is_active"] or not _verify_password(data.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid username or password")
    user = _user_public(row)
    return {"access_token": create_access_token(user["id"], user["role"]), "token_type": "bearer", "user": user}


@app.get("/api/auth/me")
def auth_me(user: dict = Depends(get_current_user)):
    return user


@app.get("/api/users")
def list_users(user: dict = Depends(get_current_user), active_only: bool = True):
    """List users for assistant picker (all roles) and user management (admin)."""
    conn = get_db()
    if is_admin(user) and not active_only:
        rows = conn.execute("SELECT * FROM users ORDER BY full_name").fetchall()
    else:
        rows = conn.execute("SELECT * FROM users WHERE is_active = 1 ORDER BY full_name").fetchall()
    conn.close()
    return [_user_public(r) for r in rows]


@app.post("/api/users")
def create_user(data: UserCreate, _admin: dict = Depends(require_admin)):
    username = data.username.strip().lower()
    conn = get_db()
    existing = conn.execute("SELECT id FROM users WHERE username = ? COLLATE NOCASE", (username,)).fetchone()
    if existing:
        conn.close()
        raise HTTPException(status_code=400, detail="Username already exists")
    cur = conn.execute(
        "INSERT INTO users (username, password_hash, full_name, role, is_active) VALUES (?, ?, ?, ?, 1)",
        (username, _hash_password(data.password), data.full_name.strip(), data.role),
    )
    conn.commit()
    uid = cur.lastrowid
    row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    conn.close()
    return {"message": "User created", "user": _user_public(row)}


@app.put("/api/users/{user_id}")
def update_user(user_id: int, data: UserUpdate, _admin: dict = Depends(require_admin)):
    conn = get_db()
    existing = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not existing:
        conn.close()
        raise HTTPException(status_code=404, detail="User not found")
    updates = data.model_dump(exclude_unset=True)
    if "password" in updates:
        updates["password_hash"] = _hash_password(updates.pop("password"))
    if "full_name" in updates and updates["full_name"] is not None:
        updates["full_name"] = updates["full_name"].strip()
    if updates:
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(f"UPDATE users SET {set_clause} WHERE id = ?", (*updates.values(), user_id))
        conn.commit()
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    conn.close()
    return {"message": "User updated", "user": _user_public(row)}


def _support_log_row(conn, row) -> dict:
    rec = dict(row)
    assistant = None
    if rec.get("assistant_user_id"):
        a = conn.execute(
            "SELECT id, username, full_name, role FROM users WHERE id = ?",
            (rec["assistant_user_id"],),
        ).fetchone()
        if a:
            assistant = {"id": a["id"], "username": a["username"], "full_name": a["full_name"], "role": a["role"]}
    created_by = None
    if rec.get("created_by_user_id"):
        c = conn.execute(
            "SELECT id, username, full_name, role FROM users WHERE id = ?",
            (rec["created_by_user_id"],),
        ).fetchone()
        if c:
            created_by = {"id": c["id"], "username": c["username"], "full_name": c["full_name"], "role": c["role"]}
    rec["assistant"] = assistant
    rec["created_by"] = created_by
    return rec


@app.get("/api/customers/{customer_id}/support-logs")
def list_support_logs(
    customer_id: int,
    mine_only: bool = False,
    user: dict = Depends(get_current_user),
):
    conn = get_db()
    customer = conn.execute("SELECT id FROM customers WHERE id = ?", (customer_id,)).fetchone()
    if not customer:
        conn.close()
        raise HTTPException(status_code=404, detail="Customer not found")

    # Support agents see their own activity by default when mine_only; otherwise full customer history
    if mine_only or (user["role"] == "support_agent" and mine_only):
        rows = conn.execute(
            """SELECT * FROM support_logs
               WHERE customer_id = ? AND (assistant_user_id = ? OR created_by_user_id = ?)
               ORDER BY COALESCE(start_time, created_at) DESC""",
            (customer_id, user["id"], user["id"]),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT * FROM support_logs WHERE customer_id = ?
               ORDER BY COALESCE(start_time, created_at) DESC""",
            (customer_id,),
        ).fetchall()
    results = [_support_log_row(conn, r) for r in rows]
    conn.close()
    return results


@app.post("/api/customers/{customer_id}/support-logs")
def create_support_log(customer_id: int, data: SupportLogCreate, user: dict = Depends(get_current_user)):
    conn = get_db()
    customer = conn.execute("SELECT id FROM customers WHERE id = ?", (customer_id,)).fetchone()
    if not customer:
        conn.close()
        raise HTTPException(status_code=404, detail="Customer not found")

    assistant_id = data.assistant_user_id or user["id"]
    assistant = conn.execute(
        "SELECT id FROM users WHERE id = ? AND is_active = 1", (assistant_id,)
    ).fetchone()
    if not assistant:
        conn.close()
        raise HTTPException(status_code=400, detail="Assistant user not found")

    now = datetime.now(timezone.utc).isoformat()
    status = data.status or "open"
    # Received time is stamped at create; closed time only when opened already closed
    end_time = now if status == "closed" else None
    cur = conn.execute(
        """INSERT INTO support_logs
           (customer_id, operator_name, cell_no, problem, status, start_time, end_time,
            assistant_user_id, created_by_user_id, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            customer_id,
            data.operator_name,
            data.cell_no,
            data.problem,
            status,
            now,  # received time
            end_time,
            assistant_id,
            user["id"],
            now,
            now,
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM support_logs WHERE id = ?", (cur.lastrowid,)).fetchone()
    result = _support_log_row(conn, row)
    conn.close()
    return {"message": "Support log created", "log": result}


@app.put("/api/support-logs/{log_id}")
def update_support_log(log_id: int, data: SupportLogUpdate, user: dict = Depends(get_current_user)):
    conn = get_db()
    existing = conn.execute("SELECT * FROM support_logs WHERE id = ?", (log_id,)).fetchone()
    if not existing:
        conn.close()
        raise HTTPException(status_code=404, detail="Support log not found")

    # Agents may edit only logs they created or assisted on
    if not is_admin(user):
        if existing["created_by_user_id"] != user["id"] and existing["assistant_user_id"] != user["id"]:
            conn.close()
            raise HTTPException(status_code=403, detail="You can only edit your own support logs")

    updates = data.model_dump(exclude_unset=True)
    if "assistant_user_id" in updates and updates["assistant_user_id"] is not None:
        a = conn.execute(
            "SELECT id FROM users WHERE id = ? AND is_active = 1",
            (updates["assistant_user_id"],),
        ).fetchone()
        if not a:
            conn.close()
            raise HTTPException(status_code=400, detail="Assistant user not found")

    now = datetime.now(timezone.utc).isoformat()
    if "status" in updates:
        new_status = updates["status"]
        # Stamp closed time when ticket is closed; clear it if reopened
        if new_status == "closed" and existing["status"] != "closed":
            updates["end_time"] = now
        elif new_status != "closed" and existing["status"] == "closed":
            updates["end_time"] = None

    if updates:
        updates["updated_at"] = now
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(f"UPDATE support_logs SET {set_clause} WHERE id = ?", (*updates.values(), log_id))
        conn.commit()
    row = conn.execute("SELECT * FROM support_logs WHERE id = ?", (log_id,)).fetchone()
    result = _support_log_row(conn, row)
    conn.close()
    return {"message": "Support log updated", "log": result}


@app.delete("/api/support-logs/{log_id}")
def delete_support_log(log_id: int, user: dict = Depends(get_current_user)):
    conn = get_db()
    existing = conn.execute("SELECT * FROM support_logs WHERE id = ?", (log_id,)).fetchone()
    if not existing:
        conn.close()
        raise HTTPException(status_code=404, detail="Support log not found")
    if not is_admin(user) and existing["created_by_user_id"] != user["id"]:
        conn.close()
        raise HTTPException(status_code=403, detail="You can only delete support logs you created")
    conn.execute("DELETE FROM support_logs WHERE id = ?", (log_id,))
    conn.commit()
    conn.close()
    return {"message": "Support log deleted"}


def _support_log_with_customer(conn, row) -> dict:
    """Hydrate a support_logs join row (must include customer hospital fields if selected)."""
    rec = _support_log_row(conn, row)
    # sqlite3.Row may already expose hospital_* from JOIN; keep explicit for clarity
    keys = row.keys()
    rec["hospital_name"] = row["hospital_name"] if "hospital_name" in keys else None
    rec["hospital_id"] = row["hospital_id"] if "hospital_id" in keys else None
    rec["customer_code"] = row["customer_code"] if "customer_code" in keys else None
    rec["customer_phone"] = row["customer_phone"] if "customer_phone" in keys else None
    return rec


def _support_dashboard_stats(conn, user: dict = None, mine_only: bool = False) -> dict:
    """Aggregate support KPIs. When mine_only, scope to the given user's tickets."""
    where = ""
    params: list = []
    if mine_only and user:
        where = " WHERE (assistant_user_id = ? OR created_by_user_id = ?)"
        params = [user["id"], user["id"]]

    def _count(extra_sql="", extra_params=()):
        clause = where
        all_params = list(params)
        if extra_sql:
            clause = f"{where}{' AND' if where else ' WHERE'} {extra_sql}"
            all_params.extend(extra_params)
        return conn.execute(f"SELECT COUNT(*) FROM support_logs{clause}", all_params).fetchone()[0]

    by_status = {
        s: _count("status = ?", (s,))
        for s in SUPPORT_STATUSES
    }
    total = _count()
    open_active = by_status.get("open", 0) + by_status.get("in_progress", 0)

    # Per-agent breakdown (full roster for admin; agent view skipped)
    by_agent = []
    if not mine_only:
        agent_rows = conn.execute(
            """SELECT u.id, u.full_name, u.username,
                      COUNT(s.id) AS total_logs,
                      SUM(CASE WHEN s.status IN ('open', 'in_progress') THEN 1 ELSE 0 END) AS open_logs
               FROM users u
               LEFT JOIN support_logs s
                 ON (s.assistant_user_id = u.id OR s.created_by_user_id = u.id)
               WHERE u.role IN ('admin', 'support_agent') AND u.is_active = 1
               GROUP BY u.id
               HAVING total_logs > 0
               ORDER BY open_logs DESC, total_logs DESC"""
        ).fetchall()
        by_agent = [
            {
                "id": r["id"],
                "full_name": r["full_name"],
                "username": r["username"],
                "total_logs": r["total_logs"] or 0,
                "open_logs": r["open_logs"] or 0,
            }
            for r in agent_rows
        ]

    # Recent tickets with customer name
    recent_sql = f"""
        SELECT s.*, c.hospital_name, c.hospital_id, c.customer_code, c.phone AS customer_phone
        FROM support_logs s
        JOIN customers c ON c.id = s.customer_id
        {"WHERE (s.assistant_user_id = ? OR s.created_by_user_id = ?)" if mine_only and user else ""}
        ORDER BY COALESCE(s.start_time, s.created_at) DESC
        LIMIT 15
    """
    recent_rows = conn.execute(
        recent_sql,
        ([user["id"], user["id"]] if mine_only and user else []),
    ).fetchall()
    recent = [_support_log_with_customer(conn, r) for r in recent_rows]

    return {
        "support_total": total,
        "support_open": by_status.get("open", 0),
        "support_in_progress": by_status.get("in_progress", 0),
        "support_resolved": by_status.get("resolved", 0),
        "support_closed": by_status.get("closed", 0),
        "open_support": open_active,
        "support_by_status": by_status,
        "support_by_agent": by_agent,
        "recent_support": recent,
    }


@app.get("/api/support-logs")
def list_all_support_logs(
    status: Optional[str] = None,
    search: Optional[str] = None,
    assistant_user_id: Optional[int] = None,
    mine_only: bool = False,
    user: dict = Depends(get_current_user),
):
    """Global support ticket list for the Support dashboard."""
    conn = get_db()
    clauses = []
    params: list = []

    # Agents default to their own tickets; admins see everything unless mine_only
    if mine_only or not is_admin(user):
        clauses.append("(s.assistant_user_id = ? OR s.created_by_user_id = ?)")
        params.extend([user["id"], user["id"]])
    elif assistant_user_id:
        clauses.append("(s.assistant_user_id = ? OR s.created_by_user_id = ?)")
        params.extend([assistant_user_id, assistant_user_id])

    if status:
        if status not in SUPPORT_STATUSES and status != "active":
            conn.close()
            raise HTTPException(status_code=400, detail="Invalid status filter")
        if status == "active":
            clauses.append("s.status IN ('open', 'in_progress')")
        else:
            clauses.append("s.status = ?")
            params.append(status)

    if search:
        q = f"%{search.strip()}%"
        clauses.append(
            "(c.hospital_name LIKE ? OR c.hospital_id LIKE ? OR c.customer_code LIKE ? OR s.operator_name LIKE ? "
            "OR s.cell_no LIKE ? OR s.problem LIKE ?)"
        )
        params.extend([q, q, q, q, q, q])

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""SELECT s.*, c.hospital_name, c.hospital_id, c.customer_code, c.phone AS customer_phone
            FROM support_logs s
            JOIN customers c ON c.id = s.customer_id
            {where}
            ORDER BY
              CASE s.status
                WHEN 'open' THEN 0
                WHEN 'in_progress' THEN 1
                WHEN 'resolved' THEN 2
                ELSE 3
              END,
              COALESCE(s.start_time, s.created_at) DESC""",
        params,
    ).fetchall()
    results = [_support_log_with_customer(conn, r) for r in rows]
    conn.close()
    return results


@app.get("/api/dashboard")
def dashboard(user: dict = Depends(get_current_user)):
    conn = get_db()
    now = datetime.now(timezone.utc).isoformat()
    total_customers = conn.execute("SELECT COUNT(*) FROM customers WHERE is_active=1").fetchone()[0]

    if is_admin(user):
        total = conn.execute("SELECT COUNT(*) FROM licenses").fetchone()[0]
        active = conn.execute("SELECT COUNT(*) FROM licenses WHERE expires_at > ? AND status='active'", (now,)).fetchone()[0]
        soon_date = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
        expiring_soon = conn.execute(
            "SELECT COUNT(*) FROM licenses WHERE expires_at <= ? AND expires_at > ? AND status='active'",
            (soon_date, now)
        ).fetchone()[0]
        expired = conn.execute("SELECT COUNT(*) FROM licenses WHERE expires_at <= ? OR status='expired'", (now,)).fetchone()[0]
        total_revenue = conn.execute("SELECT COALESCE(SUM(amount),0) FROM payments").fetchone()[0]
        support = _support_dashboard_stats(conn)
        conn.close()
        return {
            "total": total,
            "active": active,
            "expiring_soon": expiring_soon,
            "expired": expired,
            "total_customers": total_customers,
            "total_revenue": total_revenue,
            "role": user["role"],
            **support,
        }

    # Support agent dashboard — customers + their support activity
    my_logs = conn.execute(
        """SELECT COUNT(*) FROM support_logs
           WHERE assistant_user_id = ? OR created_by_user_id = ?""",
        (user["id"], user["id"]),
    ).fetchone()[0]
    my_open = conn.execute(
        """SELECT COUNT(*) FROM support_logs
           WHERE (assistant_user_id = ? OR created_by_user_id = ?)
             AND status IN ('open', 'in_progress')""",
        (user["id"], user["id"]),
    ).fetchone()[0]
    support = _support_dashboard_stats(conn, user=user, mine_only=True)
    conn.close()
    return {
        "total": 0,
        "active": 0,
        "expiring_soon": 0,
        "expired": 0,
        "total_customers": total_customers,
        "total_revenue": 0,
        "my_support_logs": my_logs,
        "my_open_support": my_open,
        "role": user["role"],
        **support,
    }


def _license_days_and_status(expires_at: str, stored_status: str, now: datetime):
    exp = datetime.fromisoformat(expires_at).replace(tzinfo=timezone.utc)
    days_left = (exp - now).days
    if stored_status in TERMINAL_LICENSE_STATUSES:
        return days_left, stored_status
    if days_left > 30:
        return days_left, "active"
    if days_left > 0:
        return days_left, "expiring_soon"
    return days_left, "expired"


def _actor_name(user: Optional[dict]) -> Optional[str]:
    if not user:
        return None
    return user.get("full_name") or user.get("username")


def _record_license_event(
    conn,
    *,
    customer_id,
    license_id: str,
    event_type: str,
    related_license_id: Optional[str] = None,
    actor: Optional[str] = None,
    summary: Optional[str] = None,
    created_at: Optional[str] = None,
):
    conn.execute(
        """INSERT INTO license_events
           (customer_id, license_id, event_type, related_license_id, actor, summary, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            customer_id,
            license_id,
            event_type,
            related_license_id,
            actor,
            summary,
            created_at or datetime.now(timezone.utc).isoformat(),
        ),
    )


def _customer_code_for(conn, customer_pk: Optional[int]) -> Optional[str]:
    """Return the public customer code, assigning one if a legacy row is missing it."""
    if customer_pk is None:
        return None
    row = conn.execute(
        "SELECT id, customer_code FROM customers WHERE id = ?", (customer_pk,)
    ).fetchone()
    if not row:
        return None
    if row["customer_code"]:
        return row["customer_code"]
    code = generate_unique_customer_code(conn)
    conn.execute("UPDATE customers SET customer_code = ? WHERE id = ?", (code, row["id"]))
    return code


def _stamp_customer_code(license_data: dict, customer_code: Optional[str]) -> None:
    if customer_code:
        license_data["customer_id"] = customer_code
    else:
        license_data.pop("customer_id", None)


@app.get("/api/licenses")
def list_licenses(
    search: Optional[str] = None,
    status: Optional[str] = None,
    _admin: dict = Depends(require_admin),
):
    conn = get_db()
    rows = conn.execute(
        """SELECT licenses.*, customers.customer_code AS customer_code
           FROM licenses
           LEFT JOIN customers ON customers.id = licenses.customer_id
           ORDER BY licenses.created_at DESC"""
    ).fetchall()
    conn.close()

    now = datetime.now(timezone.utc)
    results = []
    for r in rows:
        days_left, computed_status = _license_days_and_status(r["expires_at"], r["status"], now)

        record = dict(r)
        record.pop("lic_file_content", None)
        record["days_left"] = days_left
        record["computed_status"] = computed_status
        record["features"] = json.loads(record["features"]) if record["features"] else []
        record["modules"] = json.loads(record["modules"]) if record["modules"] else []

        if status and status != "all" and computed_status != status:
            continue
        if search:
            q = search.lower()
            haystack = " ".join(
                str(record.get(key) or "")
                for key in (
                    "hospital_name",
                    "hospital_id",
                    "machine_id",
                    "license_id",
                    "customer_code",
                    "supersedes_license_id",
                )
            ).lower()
            if q not in haystack:
                continue

        results.append(record)

    return results


def _product_support_from_db(conn) -> Optional[dict]:
    """Product support contact stored in License Manager settings."""
    row = conn.execute("SELECT value FROM settings WHERE key='support_contact'").fetchone()
    if not row or not row[0]:
        return None
    try:
        data = json.loads(row[0])
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    name = _blank_to_none(data.get("name"))
    if not name:
        return None
    out = {"name": name}
    for key in ("phone", "email", "address"):
        value = _blank_to_none(data.get(key))
        if value:
            out[key] = value
    return out


def _apply_license_contact(license_data: dict, conn, seller) -> None:
    """Vendor licenses carry the seller. Direct and customisation licenses carry the stored product contact."""
    dumped = None
    if seller is not None:
        dumped = seller.model_dump(exclude_none=True) if hasattr(seller, "model_dump") else dict(seller)
        dumped = {key: value for key, value in dumped.items() if value is not None}
        if not _blank_to_none(dumped.get("name")):
            dumped = None
    if dumped:
        license_data["seller"] = dumped
        license_data.pop("support", None)
        return
    license_data.pop("seller", None)
    support = _product_support_from_db(conn)
    if support:
        license_data["support"] = support
    else:
        license_data.pop("support", None)


@app.post("/api/licenses")
def create_license(data: LicenseCreate, admin: dict = Depends(require_admin)):
    now = datetime.now(timezone.utc)
    conn = get_db()

    if data.customer_id is None:
        conn.close()
        raise HTTPException(status_code=400, detail="A customer is required")
    customer = conn.execute("SELECT id FROM customers WHERE id = ?", (data.customer_id,)).fetchone()
    if not customer:
        conn.close()
        raise HTTPException(status_code=404, detail="Customer not found")
    customer_code = _customer_code_for(conn, data.customer_id)

    license_id = generate_unique_license_id(conn)
    expires_at = compute_expiry(now, data.months, data.days)
    total_days = (expires_at - now).days

    license_data = {
        "license_id": license_id,
        "hospital_id": data.hospital_id,
        "hospital_name": data.hospital_name,
        "machine_id": data.machine_id,
        "plan": data.plan,
        "max_users": data.max_users,
        "features": data.features,
        "issued_at": now.isoformat(),
        "expires_at": expires_at.isoformat(),
        "brand_id": _license_brand_id(),
    }
    _stamp_customer_code(license_data, customer_code)
    _apply_license_contact(license_data, conn, data.seller)

    # Embed Google Drive backup config if enabled
    if data.gdrive_backup_enabled:
        conn2 = get_db()
        folder_id = conn2.execute("SELECT value FROM settings WHERE key='gdrive_folder_id'").fetchone()
        rt = conn2.execute("SELECT value FROM settings WHERE key='gdrive_refresh_token'").fetchone()
        ci = conn2.execute("SELECT value FROM settings WHERE key='gdrive_client_id'").fetchone()
        cs = conn2.execute("SELECT value FROM settings WHERE key='gdrive_client_secret'").fetchone()
        conn2.close()
        if folder_id and folder_id[0] and rt and rt[0] and ci and cs:
            license_data["gdrive_backup_enabled"] = True
            license_data["gdrive_folder_id"] = folder_id[0]
            license_data["gdrive_refresh_token"] = rt[0]
            license_data["gdrive_client_id"] = ci[0]
            license_data["gdrive_client_secret"] = cs[0]

    lic_content = sign_license_data(license_data)

    conn.execute("""
        INSERT INTO licenses (license_id, customer_id, hospital_id, hospital_name, machine_id, plan, max_users,
            features, modules, issued_at, expires_at, days, status, lic_file_content, notes, supersedes_license_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, NULL)
    """, (
        license_id, data.customer_id, data.hospital_id, data.hospital_name, data.machine_id,
        data.plan, data.max_users,
        json.dumps(data.features), json.dumps(data.modules),
        now.isoformat(), expires_at.isoformat(),
        total_days, lic_content, data.notes,
    ))
    _record_license_event(
        conn,
        customer_id=data.customer_id,
        license_id=license_id,
        event_type="issued",
        actor=_actor_name(admin),
        summary="License issued",
        created_at=now.isoformat(),
    )
    conn.commit()
    conn.close()

    return {"message": "License generated", "license_id": license_id, "customer_id": customer_code}


@app.post("/api/licenses/{license_id}/renew")
def renew_license(license_id: str, data: LicenseRenew, admin: dict = Depends(require_admin)):
    conn = get_db()
    row = conn.execute("SELECT * FROM licenses WHERE license_id = ?", (license_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="License not found")
    if row["status"] in TERMINAL_LICENSE_STATUSES:
        conn.close()
        raise HTTPException(status_code=400, detail=f"License is already {row['status']}")

    now = datetime.now(timezone.utc)
    new_license_id = generate_unique_license_id(conn)
    expires_at = compute_expiry(now, data.months, data.days)
    total_days = (expires_at - now).days

    # Use provided values or fall back to old license values
    new_plan = data.plan or row["plan"]
    new_max_users = data.max_users if data.max_users is not None else row["max_users"]
    old_features = json.loads(row["features"]) if row["features"] else []
    new_features = data.features if data.features is not None else old_features

    license_data = {
        "license_id": new_license_id,
        "hospital_id": row["hospital_id"],
        "hospital_name": row["hospital_name"],
        "machine_id": row["machine_id"],
        "plan": new_plan,
        "max_users": new_max_users,
        "features": new_features,
        "issued_at": now.isoformat(),
        "expires_at": expires_at.isoformat(),
        "brand_id": _license_brand_id(),
    }
    customer_code = _customer_code_for(conn, row["customer_id"])
    _stamp_customer_code(license_data, customer_code)

    _apply_license_contact(license_data, conn, data.seller)

    # Google Drive backup config
    gdrive_enabled = data.gdrive_backup_enabled
    if gdrive_enabled is None:
        # Check if old license had gdrive (look in lic_file_content)
        try:
            old_lic = row["lic_file_content"]
            if old_lic:
                import base64
                old_data = json.loads(base64.b64decode(old_lic.split('\n')[0]).decode())
                gdrive_enabled = old_data.get("gdrive_backup_enabled", False)
        except Exception:
            gdrive_enabled = False

    if gdrive_enabled:
        conn2 = get_db()
        sa_json = conn2.execute("SELECT value FROM settings WHERE key='gdrive_service_account_json'").fetchone()
        folder_id = conn2.execute("SELECT value FROM settings WHERE key='gdrive_folder_id'").fetchone()
        conn2.close()
        if sa_json and folder_id:
            license_data["gdrive_backup_enabled"] = True
            license_data["gdrive_folder_id"] = folder_id[0]
            rt = conn2.execute("SELECT value FROM settings WHERE key='gdrive_refresh_token'").fetchone()
            ci = conn2.execute("SELECT value FROM settings WHERE key='gdrive_client_id'").fetchone()
            cs = conn2.execute("SELECT value FROM settings WHERE key='gdrive_client_secret'").fetchone()
            if rt and rt[0] and ci and cs:
                license_data["gdrive_refresh_token"] = rt[0]
                license_data["gdrive_client_id"] = ci[0]
                license_data["gdrive_client_secret"] = cs[0]

    lic_content = sign_license_data(license_data)

    # Mark old as expired
    conn.execute("UPDATE licenses SET status = 'renewed' WHERE license_id = ?", (license_id,))

    # Insert new (carry over the customer link from the old license)
    renewal_note = f"Renewed from {license_id}"
    conn.execute("""
        INSERT INTO licenses (license_id, customer_id, hospital_id, hospital_name, machine_id, plan, max_users,
            features, modules, issued_at, expires_at, days, status, lic_file_content, notes, supersedes_license_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
    """, (
        new_license_id, row["customer_id"], row["hospital_id"], row["hospital_name"], row["machine_id"],
        new_plan, new_max_users,
        json.dumps(new_features), row["modules"],
        now.isoformat(), expires_at.isoformat(),
        total_days, lic_content, renewal_note, license_id,
    ))
    _record_license_event(
        conn,
        customer_id=row["customer_id"],
        license_id=new_license_id,
        event_type="renewed",
        related_license_id=license_id,
        actor=_actor_name(admin),
        summary=renewal_note,
        created_at=now.isoformat(),
    )
    conn.commit()
    conn.close()

    return {"message": "License renewed", "license_id": new_license_id, "customer_id": customer_code}


@app.post("/api/licenses/process-rebind")
async def process_rebind_request(file: UploadFile = File(...), admin: dict = Depends(require_admin)):
    """Consume a .rebind.json request file produced by a hospital running this
    product, verify it against the original license stored in this manager's
    DB, then re-issue a fresh .lic for the new machine ID. The original
    license is marked as rebound and a new license_id is created.

    The request file format is documented in the hospital backend's
    /api/license/rebind-request endpoint.
    """
    import hashlib
    raw = await file.read()
    try:
        req = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Rebind file is not valid JSON")

    if req.get("request_type") != "license_rebind":
        raise HTTPException(status_code=400, detail="Not a license_rebind request")

    license_id = req.get("license_id")
    new_machine_id = req.get("new_machine_id")
    proof = req.get("license_signature_proof_sha256")
    if not (license_id and new_machine_id and proof):
        raise HTTPException(status_code=400, detail="Rebind request is missing required fields")

    conn = get_db()
    row = conn.execute("SELECT * FROM licenses WHERE license_id = ?", (license_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail=f"Original license {license_id} not found in this manager")

    # Verify the signature proof — confirms the requester actually has the
    # original signed .lic, not just metadata scraped from elsewhere.
    expected_proof = hashlib.sha256((row["lic_file_content"] or "").encode("utf-8")).hexdigest()
    if expected_proof != proof:
        conn.close()
        raise HTTPException(
            status_code=403,
            detail="Signature proof mismatch — the rebind request does not correspond to the stored license",
        )

    if row["status"] in TERMINAL_LICENSE_STATUSES:
        conn.close()
        raise HTTPException(status_code=400, detail=f"License is already {row['status']} — re-issue from the new license instead")

    # Re-issue a new .lic carrying over plan/features/expiry but bound to the new machine
    now = datetime.now(timezone.utc)
    try:
        old_expires = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
        if old_expires.tzinfo is None:
            old_expires = old_expires.replace(tzinfo=timezone.utc)
    except Exception:
        old_expires = now + timedelta(days=int(row["days"] or 365))

    new_license_id = generate_unique_license_id(conn)
    features = json.loads(row["features"]) if row["features"] else []

    license_data = {
        "license_id": new_license_id,
        "hospital_id": row["hospital_id"],
        "hospital_name": row["hospital_name"],
        "machine_id": new_machine_id,
        "plan": row["plan"],
        "max_users": row["max_users"],
        "features": features,
        "issued_at": now.isoformat(),
        "expires_at": old_expires.isoformat(),
        "brand_id": _license_brand_id(),
    }
    customer_code = _customer_code_for(conn, row["customer_id"])
    _stamp_customer_code(license_data, customer_code)
    # Vendor licenses keep the seller block. Direct sales pick up the current
    # product support contact, falling back to whatever the old file carried.
    old_payload = {}
    try:
        old_payload = json.loads(base64.b64decode((row["lic_file_content"] or "").split("\n")[0]).decode("utf-8"))
    except Exception:
        old_payload = {}
    if isinstance(old_payload, dict) and old_payload.get("seller"):
        _apply_license_contact(license_data, conn, old_payload["seller"])
    else:
        _apply_license_contact(license_data, conn, None)
        if "support" not in license_data and isinstance(old_payload, dict) and old_payload.get("support"):
            license_data["support"] = old_payload["support"]

    new_lic = sign_license_data(license_data)

    rebound_note = (
        f"Rebound from {license_id} (machine {req.get('old_machine_id') or 'unknown'} -> {new_machine_id})"
    )
    conn.execute("UPDATE licenses SET status = 'rebound' WHERE license_id = ?", (license_id,))
    conn.execute("""
        INSERT INTO licenses (license_id, customer_id, hospital_id, hospital_name, machine_id,
            plan, max_users, features, modules, issued_at, expires_at, days, status,
            lic_file_content, notes, supersedes_license_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
    """, (
        new_license_id, row["customer_id"], row["hospital_id"], row["hospital_name"], new_machine_id,
        row["plan"], row["max_users"], row["features"], row["modules"],
        now.isoformat(), old_expires.isoformat(),
        row["days"], new_lic, rebound_note, license_id,
    ))
    _record_license_event(
        conn,
        customer_id=row["customer_id"],
        license_id=new_license_id,
        event_type="rebound",
        related_license_id=license_id,
        actor=_actor_name(admin),
        summary=rebound_note,
        created_at=now.isoformat(),
    )
    conn.commit()
    conn.close()

    safe_name = _ascii_filename_token(row["hospital_name"] or "kthealth", "kthealth")
    filename = f"{safe_name}_{_ascii_filename_token(new_machine_id, 'machine')}.lic"
    return Response(
        content=new_lic,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": license_content_disposition(row["hospital_name"], new_machine_id),
            "X-New-License-Id": new_license_id,
            "X-Rebound-From": license_id,
            "X-Customer-Id": customer_code or "",
            "X-Filename": filename,
        },
    )


@app.get("/api/licenses/{license_id}/download")
def download_license(license_id: str, _admin: dict = Depends(require_admin)):
    conn = get_db()
    row = conn.execute("SELECT * FROM licenses WHERE license_id = ?", (license_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="License not found")

    return Response(
        content=row["lic_file_content"],
        media_type="application/octet-stream",
        headers={"Content-Disposition": license_content_disposition(row["hospital_name"], row["machine_id"])}
    )


@app.delete("/api/licenses/{license_id}")
def delete_license(license_id: str, admin: dict = Depends(require_admin)):
    """Keep the license row and mark it revoked so the ID stays on the customer timeline."""
    conn = get_db()
    row = conn.execute("SELECT * FROM licenses WHERE license_id = ?", (license_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="License not found")
    if row["status"] in TERMINAL_LICENSE_STATUSES:
        conn.close()
        raise HTTPException(status_code=400, detail=f"License is already {row['status']}")
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("UPDATE licenses SET status = 'revoked' WHERE license_id = ?", (license_id,))
    _record_license_event(
        conn,
        customer_id=row["customer_id"],
        license_id=license_id,
        event_type="revoked",
        actor=_actor_name(admin),
        summary="License revoked",
        created_at=now,
    )
    conn.commit()
    conn.close()
    return {"message": "License revoked"}


@app.get("/api/keys/status")
def keys_status(_admin: dict = Depends(require_admin)):
    return {
        "private_key_exists": True,
        "public_key_exists": True,
        "public_key": _read_brand_pem("brand_public_key.pem", PUBLIC_KEY_PEM).strip(),
    }


# ============================================================
# Customer Endpoints
# ============================================================

@app.get("/api/customers")
def list_customers(search: Optional[str] = None, _user: dict = Depends(get_current_user)):
    conn = get_db()
    rows = conn.execute("SELECT * FROM customers ORDER BY created_at DESC").fetchall()
    conn.close()
    results = []
    for r in rows:
        rec = dict(r)
        if search:
            q = search.lower()
            haystack = " ".join(
                str(rec.get(key) or "")
                for key in (
                    "hospital_name",
                    "contact_person",
                    "phone",
                    "email",
                    "gst_number",
                    "hospital_id",
                    "customer_code",
                )
            ).lower()
            if q not in haystack:
                continue
        results.append(rec)
    return results


@app.post("/api/customers")
def create_customer(data: CustomerCreate, _admin: dict = Depends(require_admin)):
    conn = get_db()
    customer_code = generate_unique_customer_code(conn)
    cur = conn.execute("""
        INSERT INTO customers (customer_code, hospital_name, hospital_id, contact_person, phone, email, address, gst_number, machine_id, notes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        customer_code, data.hospital_name, data.hospital_id, data.contact_person, data.phone,
        data.email, data.address, data.gst_number, data.machine_id, data.notes,
    ))
    conn.commit()
    cid = cur.lastrowid
    conn.close()
    return {"message": "Customer created", "id": cid, "customer_code": customer_code}


@app.get("/api/customers/{customer_id}")
def get_customer(customer_id: int, user: dict = Depends(get_current_user)):
    conn = get_db()
    customer = conn.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
    if not customer:
        conn.close()
        raise HTTPException(status_code=404, detail="Customer not found")

    now = datetime.now(timezone.utc)
    licenses = conn.execute("SELECT * FROM licenses WHERE customer_id = ? ORDER BY created_at DESC", (customer_id,)).fetchall()
    payments = conn.execute("SELECT * FROM payments WHERE customer_id = ? ORDER BY payment_date DESC", (customer_id,)).fetchall() if is_admin(user) else []
    support_count = conn.execute(
        "SELECT COUNT(*) FROM support_logs WHERE customer_id = ?", (customer_id,)
    ).fetchone()[0]
    my_support_count = conn.execute(
        """SELECT COUNT(*) FROM support_logs
           WHERE customer_id = ? AND (assistant_user_id = ? OR created_by_user_id = ?)""",
        (customer_id, user["id"], user["id"]),
    ).fetchone()[0]
    conn.close()

    lic_list = []
    for r in licenses:
        rec = dict(r)
        rec["days_left"], rec["computed_status"] = _license_days_and_status(
            rec["expires_at"], rec["status"], now
        )
        rec["features"] = json.loads(rec["features"]) if rec["features"] else []
        # Support agents get license status only — never the signed file
        if not is_admin(user):
            rec.pop("lic_file_content", None)
        lic_list.append(rec)

    total_paid = sum(dict(p)["amount"] for p in payments) if is_admin(user) else 0
    active_licenses = sum(1 for l in lic_list if l["computed_status"] in ("active", "expiring_soon"))

    return {
        "customer": dict(customer),
        "licenses": lic_list if is_admin(user) else [
            {
                "license_id": l["license_id"],
                "plan": l["plan"],
                "computed_status": l["computed_status"],
                "days_left": l["days_left"],
                "expires_at": l["expires_at"],
                "issued_at": l["issued_at"],
            }
            for l in lic_list
        ],
        "payments": [dict(p) for p in payments],
        "summary": {
            "total_licenses": len(lic_list),
            "active_licenses": active_licenses,
            "total_paid": total_paid,
            "total_payments": len(payments),
            "support_logs": support_count,
            "my_support_logs": my_support_count,
        }
    }


@app.put("/api/customers/{customer_id}")
def update_customer(customer_id: int, data: CustomerUpdate, _admin: dict = Depends(require_admin)):
    conn = get_db()
    existing = conn.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
    if not existing:
        conn.close()
        raise HTTPException(status_code=404, detail="Customer not found")

    # Apply exactly the fields the client sent (exclude_unset), so values can be
    # cleared and is_active can be toggled off. Fields not sent are left untouched.
    updates = data.dict(exclude_unset=True)
    if updates:
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(f"UPDATE customers SET {set_clause} WHERE id = ?", (*updates.values(), customer_id))
        conn.commit()
    conn.close()
    return {"message": "Customer updated"}


@app.delete("/api/customers/{customer_id}")
def delete_customer(customer_id: int, _admin: dict = Depends(require_admin)):
    conn = get_db()
    conn.execute(
        """DELETE FROM license_events
           WHERE customer_id = ?
              OR license_id IN (SELECT license_id FROM licenses WHERE customer_id = ?)""",
        (customer_id, customer_id),
    )
    conn.execute("DELETE FROM support_logs WHERE customer_id = ?", (customer_id,))
    conn.execute("DELETE FROM payments WHERE customer_id = ?", (customer_id,))
    conn.execute("DELETE FROM licenses WHERE customer_id = ?", (customer_id,))
    conn.execute("DELETE FROM customers WHERE id = ?", (customer_id,))
    conn.commit()
    conn.close()
    return {"message": "Customer and related records deleted"}


# ============================================================
# Seller Endpoints
# ============================================================

class SellerCreate(BaseModel):
    name: str = Field(..., max_length=200)
    address: Optional[str] = Field(None, max_length=500)
    phone: Optional[str] = Field(None, max_length=40)
    email: Optional[str] = Field(None, max_length=200)
    logo: Optional[str] = None
    logo_mime: Optional[str] = None

    @field_validator("address", "phone", mode="before")
    @classmethod
    def _blank_text(cls, value):
        return _blank_to_none(value)

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, value):
        return _clean_email(value)


def _seller_public(row) -> dict:
    keys = row.keys()
    logo = row["logo_data"] if "logo_data" in keys else None
    mime = row["logo_mime"] if "logo_mime" in keys else None
    return {
        "id": row["id"],
        "name": row["name"],
        "address": row["address"],
        "phone": row["phone"],
        "email": row["email"] if "email" in keys else None,
        "is_active": row["is_active"],
        "created_at": row["created_at"],
        "logo": logo or None,
        "logo_mime": mime or None,
        "has_logo": bool(logo),
    }


def _logo_to_store(logo: Optional[str], mime: Optional[str], existing_mime=None, existing_data=None):
    """None keeps the current logo. A blank string clears it."""
    if logo is None:
        return existing_mime, existing_data
    if isinstance(logo, str) and not logo.strip():
        return None, None
    encoded, stored_mime = canonical_vendor_logo(logo, mime)
    return stored_mime, encoded


@app.get("/api/sellers")
def list_sellers(_admin: dict = Depends(require_admin)):
    conn = get_db()
    rows = conn.execute("SELECT * FROM sellers WHERE is_active=1 ORDER BY name").fetchall()
    conn.close()
    return [_seller_public(r) for r in rows]


@app.post("/api/sellers")
def create_seller(data: SellerCreate, _admin: dict = Depends(require_admin)):
    try:
        mime, blob = _logo_to_store(data.logo, data.logo_mime)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    conn = get_db()
    conn.execute(
        "INSERT INTO sellers (name, address, phone, email, logo_mime, logo_data) VALUES (?, ?, ?, ?, ?, ?)",
        (data.name, data.address, data.phone, data.email, mime, blob),
    )
    conn.commit()
    conn.close()
    return {"message": "Seller created"}


@app.put("/api/sellers/{seller_id}")
def update_seller(seller_id: int, data: SellerCreate, _admin: dict = Depends(require_admin)):
    conn = get_db()
    row = conn.execute("SELECT logo_mime, logo_data FROM sellers WHERE id=?", (seller_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Seller not found")
    try:
        mime, blob = _logo_to_store(data.logo, data.logo_mime, row["logo_mime"], row["logo_data"])
    except ValueError as exc:
        conn.close()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    conn.execute(
        "UPDATE sellers SET name=?, address=?, phone=?, email=?, logo_mime=?, logo_data=? WHERE id=?",
        (data.name, data.address, data.phone, data.email, mime, blob, seller_id),
    )
    conn.commit()
    conn.close()
    return {"message": "Seller updated"}


@app.delete("/api/sellers/{seller_id}")
def delete_seller(seller_id: int, _admin: dict = Depends(require_admin)):
    conn = get_db()
    conn.execute("UPDATE sellers SET is_active=0 WHERE id=?", (seller_id,))
    conn.commit()
    conn.close()
    return {"message": "Seller deactivated"}


# ============================================================
# Product support contact (direct sales and customisation licenses)
# ============================================================

class SupportContactIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    phone: Optional[str] = Field(None, max_length=40)
    email: Optional[str] = Field(None, max_length=200)
    address: Optional[str] = Field(None, max_length=500)

    @field_validator("name", mode="before")
    @classmethod
    def _name(cls, value):
        value = _blank_to_none(value)
        if not value:
            raise ValueError("Name is required")
        return value

    @field_validator("phone", "address", mode="before")
    @classmethod
    def _blank_text(cls, value):
        return _blank_to_none(value)

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, value):
        return _clean_email(value)


@app.get("/api/settings/support")
def get_support_contact(_admin: dict = Depends(require_admin)):
    conn = get_db()
    payload = _product_support_from_db(conn)
    conn.close()
    return payload or {"name": "", "phone": "", "email": "", "address": ""}


@app.put("/api/settings/support")
def update_support_contact(data: SupportContactIn, _admin: dict = Depends(require_admin)):
    stored = {
        "name": data.name,
    }
    for key in ("phone", "email", "address"):
        value = getattr(data, key)
        if value:
            stored[key] = value
    conn = get_db()
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES ('support_contact', ?)",
        (json.dumps(stored),),
    )
    conn.commit()
    conn.close()
    return stored


# ============================================================
# Google Drive Settings Endpoints (OAuth only)
# ============================================================

@app.get("/api/settings/gdrive")
def get_gdrive_settings(_admin: dict = Depends(require_admin)):
    conn = get_db()
    folder_id = conn.execute("SELECT value FROM settings WHERE key='gdrive_folder_id'").fetchone()
    refresh_token = conn.execute("SELECT value FROM settings WHERE key='gdrive_refresh_token'").fetchone()
    client_id = conn.execute("SELECT value FROM settings WHERE key='gdrive_client_id'").fetchone()
    conn.close()
    connected = bool(refresh_token and refresh_token[0] and client_id)
    return {
        "configured": bool(folder_id and folder_id[0] and connected),
        "connected": connected,
        "has_credentials": bool(client_id),
        "folder_id": folder_id[0] if folder_id else "",
    }


@app.post("/api/settings/gdrive")
def update_gdrive_settings(data: dict, _admin: dict = Depends(require_admin)):
    conn = get_db()
    if "folder_id" in data:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('gdrive_folder_id', ?)", (data["folder_id"],))
    conn.commit()
    conn.close()
    return {"message": "Settings updated"}


@app.post("/api/settings/gdrive/oauth-credentials")
def save_oauth_credentials(data: dict, _admin: dict = Depends(require_admin)):
    """Save OAuth client ID and secret from Google Cloud Console."""
    client_id = data.get("client_id", "").strip()
    client_secret = data.get("client_secret", "").strip()
    if not client_id or not client_secret:
        raise HTTPException(status_code=400, detail="Both client_id and client_secret required")
    conn = get_db()
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('gdrive_client_id', ?)", (client_id,))
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('gdrive_client_secret', ?)", (client_secret,))
    conn.commit()
    conn.close()
    return {"message": "OAuth credentials saved"}


@app.get("/api/settings/gdrive/auth-url")
def get_gdrive_auth_url(_admin: dict = Depends(require_admin)):
    """Generate Google OAuth URL for admin to authorize Drive access."""
    conn = get_db()
    client_id = conn.execute("SELECT value FROM settings WHERE key='gdrive_client_id'").fetchone()
    conn.close()
    if not client_id:
        raise HTTPException(status_code=400, detail="Set OAuth Client ID first")
    redirect_uri = "http://localhost:9000/api/settings/gdrive/oauth-callback"
    return {"auth_url": (
        f"https://accounts.google.com/o/oauth2/v2/auth?client_id={client_id[0]}"
        f"&redirect_uri={redirect_uri}&response_type=code"
        f"&scope=https://www.googleapis.com/auth/drive&access_type=offline&prompt=consent"
    )}


@app.get("/api/settings/gdrive/oauth-callback")
def gdrive_oauth_callback(code: str = ""):
    """Handle Google OAuth callback — exchange code for refresh token."""
    from starlette.responses import HTMLResponse
    if not code:
        return HTMLResponse("<h3>Error: No authorization code received</h3>")

    conn = get_db()
    client_id = conn.execute("SELECT value FROM settings WHERE key='gdrive_client_id'").fetchone()
    client_secret = conn.execute("SELECT value FROM settings WHERE key='gdrive_client_secret'").fetchone()
    conn.close()
    if not client_id or not client_secret:
        return HTMLResponse("<h3>Error: OAuth credentials not configured</h3>")

    import requests as req
    resp = req.post("https://oauth2.googleapis.com/token", data={
        "code": code, "client_id": client_id[0], "client_secret": client_secret[0],
        "redirect_uri": "http://localhost:9000/api/settings/gdrive/oauth-callback",
        "grant_type": "authorization_code",
    }, timeout=15)
    if resp.status_code != 200:
        return HTMLResponse(f"<h3>Authorization failed</h3><pre>{resp.text[:500]}</pre>")

    tokens = resp.json()
    refresh_token = tokens.get("refresh_token", "")
    if not refresh_token:
        return HTMLResponse("<h3>Error: No refresh token received. Try revoking access and reconnecting.</h3>")

    conn = get_db()
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('gdrive_refresh_token', ?)", (refresh_token,))
    conn.commit()
    conn.close()

    return HTMLResponse(
        "<html><body style='font-family:sans-serif;text-align:center;padding:60px'>"
        "<h2 style='color:#10b981'>Google Drive Connected!</h2>"
        "<p style='color:#666'>Refresh token saved. You can close this tab.</p>"
        "<script>setTimeout(()=>window.close(),3000)</script></body></html>"
    )


@app.post("/api/settings/gdrive/disconnect")
def disconnect_gdrive(_admin: dict = Depends(require_admin)):
    """Remove OAuth tokens."""
    conn = get_db()
    conn.execute("DELETE FROM settings WHERE key='gdrive_refresh_token'")
    conn.commit()
    conn.close()
    return {"message": "Google Drive disconnected"}


@app.get("/api/settings/gdrive/health")
def check_gdrive_health(_admin: dict = Depends(require_admin)):
    """Test Google Drive connection using OAuth refresh token."""
    conn = get_db()
    folder_id_row = conn.execute("SELECT value FROM settings WHERE key='gdrive_folder_id'").fetchone()
    refresh_token = conn.execute("SELECT value FROM settings WHERE key='gdrive_refresh_token'").fetchone()
    client_id = conn.execute("SELECT value FROM settings WHERE key='gdrive_client_id'").fetchone()
    client_secret = conn.execute("SELECT value FROM settings WHERE key='gdrive_client_secret'").fetchone()
    conn.close()

    if not folder_id_row or not folder_id_row[0]:
        return {"healthy": False, "error": "No folder ID configured"}
    if not refresh_token or not refresh_token[0]:
        return {"healthy": False, "error": "Not connected. Click 'Connect Google Drive' first."}
    if not client_id or not client_secret:
        return {"healthy": False, "error": "OAuth credentials not configured"}

    import requests as req
    try:
        resp = req.post("https://oauth2.googleapis.com/token", data={
            "grant_type": "refresh_token", "refresh_token": refresh_token[0],
            "client_id": client_id[0], "client_secret": client_secret[0],
        }, timeout=10)
        if resp.status_code != 200:
            return {"healthy": False, "error": f"Token refresh failed ({resp.status_code}). Reconnect Google Drive."}

        access_token = resp.json()["access_token"]
        folder_resp = req.get(
            f"https://www.googleapis.com/drive/v3/files/{folder_id_row[0]}",
            params={"fields": "id,name,mimeType", "supportsAllDrives": "true"},
            headers={"Authorization": f"Bearer {access_token}"}, timeout=10,
        )
        if folder_resp.status_code == 404:
            return {"healthy": False, "error": "Folder not found. Check folder ID."}
        if folder_resp.status_code != 200:
            return {"healthy": False, "error": f"Folder access failed ({folder_resp.status_code})"}

        fi = folder_resp.json()
        return {"healthy": True, "folder_name": fi.get("name"), "folder_id": folder_id_row[0]}
    except Exception as e:
        return {"healthy": False, "error": str(e)}


# ============================================================
# Payment Endpoints
# ============================================================

@app.post("/api/payments")
def create_payment(data: PaymentCreate, _admin: dict = Depends(require_admin)):
    conn = get_db()
    customer = conn.execute("SELECT * FROM customers WHERE id = ?", (data.customer_id,)).fetchone()
    if not customer:
        conn.close()
        raise HTTPException(status_code=404, detail="Customer not found")

    conn.execute("""
        INSERT INTO payments (customer_id, license_id, payment_type, payment_mode, amount, invoice_number, description)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (data.customer_id, data.license_id, data.payment_type, data.payment_mode, data.amount, data.invoice_number, data.description))
    conn.commit()
    conn.close()
    return {"message": "Payment recorded"}


@app.delete("/api/payments/{payment_id}")
def delete_payment(payment_id: int, _admin: dict = Depends(require_admin)):
    conn = get_db()
    conn.execute("DELETE FROM payments WHERE id = ?", (payment_id,))
    conn.commit()
    conn.close()
    return {"message": "Payment deleted"}


# Serve frontend
if getattr(sys, 'frozen', False):
    frontend_dir = os.path.join(sys._MEIPASS, 'frontend_build')
else:
    frontend_dir = os.path.join(os.path.dirname(BASE_DIR), "frontend", "build")
if os.path.isdir(frontend_dir):
    app.mount("/static", StaticFiles(directory=os.path.join(frontend_dir, "static")), name="static")

    @app.get("/{full_path:path}")
    async def serve_frontend(full_path: str):
        file_path = os.path.join(frontend_dir, full_path)
        if os.path.isfile(file_path):
            return FileResponse(file_path)
        return FileResponse(os.path.join(frontend_dir, "index.html"))
