from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File
from fastapi.responses import Response
from sqlalchemy import text
from sqlalchemy.orm import Session
from typing import List
from pydantic import BaseModel
import os

from config.database import get_db
from app.models.system import SystemModule
from app.utils.dependencies import get_current_user
from app.models.user import User
from app.services.license_service import licensed_feature_names

router = APIRouter()

class EnabledModule(BaseModel):
    module_name: str
    is_enabled: bool

@router.get("/enabled-modules", response_model=List[EnabledModule])
async def get_enabled_modules(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get list of enabled modules for navigation.
    A module is enabled only if BOTH the admin toggle is on AND the license includes it.
    """
    modules = db.query(SystemModule).all()

    # None means no license and no active trial: admin toggle only.
    # An active trial supplies every product module. A paid license wins.
    licensed_features = licensed_feature_names(db)

    result = []
    for module in modules:
        # Module is enabled only if admin enabled it AND the grant covers it.
        if licensed_features is not None:
            enabled = module.is_enabled and module.module_name in licensed_features
        else:
            enabled = module.is_enabled

        result.append(EnabledModule(module_name=module.module_name, is_enabled=enabled))

    from app.services.license_service import FEATURE_CUSTOMISATION, license_allows_customisation
    result.append(EnabledModule(
        module_name=FEATURE_CUSTOMISATION,
        is_enabled=license_allows_customisation(db),
    ))

    return result


@router.get("/version")
async def get_app_version():
    """Get application version. Public — no auth required."""
    from main import app as _app
    return {"version": _app.version}


@router.get("/network-info")
async def get_network_info(current_user: User = Depends(get_current_user)):
    """Return LAN IP addresses other users can use to reach this server."""
    import socket
    ips = []
    try:
        # One reliable method: open a UDP socket towards a public address
        # (no packet actually sent) — the OS picks the outbound interface IP.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ips.append(s.getsockname()[0])
    except Exception:
        pass

    # Also enumerate all interface addresses to catch multi-homed machines.
    try:
        hostname = socket.gethostname()
        for addr in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = addr[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except Exception:
        pass

    return {"ips": ips, "port": 8000}


@router.get("/diagnostics")
async def get_install_diagnostics(current_user: User = Depends(get_current_user)):
    """Installer-side diagnostics: desktop-shortcut outcome + schema migration
    history. Admin only.
    """
    if not any(r in current_user.role_names for r in ("super_admin", "hospital_admin")):
        raise HTTPException(status_code=403, detail="Admin access required")

    import json as _json
    import sys as _sys
    from app.utils.paths import get_state_dir
    from app.utils.schema_migrations import get_history, get_last_failure
    from config.database import engine as _engine

    diagnostics = {"bundled": bool(getattr(_sys, "frozen", False))}
    state_dir = get_state_dir()

    status_path = os.path.join(state_dir, ".shortcut_status.json")
    if os.path.isfile(status_path):
        try:
            with open(status_path) as f:
                diagnostics["desktop_shortcut"] = _json.load(f)
        except Exception as e:
            diagnostics["desktop_shortcut"] = {"status": "unreadable", "error": str(e)}
    else:
        diagnostics["desktop_shortcut"] = {"status": "not_attempted"}

    try:
        diagnostics["migrations"] = {
            "history": get_history(_engine, limit=20),
            "last_failure": get_last_failure(_engine),
        }
    except Exception as e:
        diagnostics["migrations"] = {"error": str(e)}

    # Upgrade history (written by launcher.check_version_bump)
    upgrade_path = os.path.join(state_dir, ".upgrade_history.json")
    if os.path.isfile(upgrade_path):
        try:
            with open(upgrade_path) as f:
                diagnostics["upgrade_history"] = _json.load(f)
        except Exception as e:
            diagnostics["upgrade_history"] = {"error": str(e)}
    else:
        diagnostics["upgrade_history"] = []

    version_path = os.path.join(state_dir, "version.txt")
    if os.path.isfile(version_path):
        try:
            with open(version_path) as f:
                diagnostics["recorded_version"] = f.read().strip()
        except Exception:
            pass

    return diagnostics


@router.get("/logs")
async def get_recent_logs(
    lines: int = 200,
    source: str = "launcher",
    current_user: User = Depends(get_current_user),
):
    """Return the last N lines of a server log file. Admin only.
    Used by the Diagnostics page for in-app log inspection without sshing
    into the box.

    source:
      'launcher' -> data/logs/launcher.log  (launcher's own logging calls)
      'server'   -> data/logs/server.log    (stdout/stderr captured when the
                    bundled exe runs windowless)
    """
    if not any(r in current_user.role_names for r in ("super_admin", "hospital_admin")):
        raise HTTPException(status_code=403, detail="Admin access required")

    from app.utils.paths import get_state_dir
    filename = "server.log" if source == "server" else "launcher.log"
    log_path = os.path.join(get_state_dir(), "logs", filename)
    if not os.path.isfile(log_path):
        return {"path": log_path, "source": source, "exists": False, "lines": []}

    # Cap the request so an unbounded `lines=999999` can't OOM the box
    lines = max(10, min(lines, 5000))
    try:
        # Read tail efficiently for typical log sizes (<10MB)
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            tail = f.readlines()[-lines:]
        return {"path": log_path, "source": source, "exists": True, "lines": tail}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not read log: {e}")


@router.get("/health-check")
async def post_install_health_check(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Green/red checklist for the post-install wizard / admin dashboard.
    Probes the load-bearing pieces of the install:
      - DB read + write
      - schema migrations have all succeeded
      - license is present and not expired
      - frontend assets are reachable (when bundled)
      - every configured backup destination is writable

    Admin only. Returns 200 even when items fail — the response payload
    carries pass/fail per check.
    """
    if not any(r in current_user.role_names for r in ("super_admin", "hospital_admin")):
        raise HTTPException(status_code=403, detail="Admin access required")

    import sys as _sys
    from app.utils.config import (
        get_configured_db_path, get_per_location_status, get_backup_locations,
    )
    from app.utils.paths import get_frontend_dir
    from app.utils.schema_migrations import get_last_failure
    from config.database import engine as _engine
    from app.services.license_service import (
        get_current_license,
        compute_license_status,
        STATUS_EXPIRED,
        get_license_status,
    )

    checks: list[dict] = []

    def _add(name: str, ok: bool, detail: str = ""):
        checks.append({"name": name, "ok": ok, "detail": detail})

    # 1. DB readable
    db_path = get_configured_db_path()
    try:
        row = db.execute(text("SELECT 1")).first()
        _add("Database is reachable", bool(row), f"path={db_path}")
    except Exception as e:
        _add("Database is reachable", False, str(e))

    # 2. DB writable — write + read back a sentinel into a transient table
    try:
        db.execute(text("CREATE TABLE IF NOT EXISTS _health_check_probe (k TEXT PRIMARY KEY, v TEXT)"))
        db.execute(text("DELETE FROM _health_check_probe"))
        db.execute(text("INSERT INTO _health_check_probe (k, v) VALUES ('h', 'ok')"))
        db.commit()
        val = db.execute(text("SELECT v FROM _health_check_probe WHERE k='h'")).scalar()
        _add("Database is writable", val == "ok", f"sentinel={val}")
    except Exception as e:
        _add("Database is writable", False, str(e))

    # 3. Migrations all succeeded
    try:
        last_fail = get_last_failure(_engine)
        if last_fail:
            _add("Schema migrations succeeded", False,
                 f"last failure: {last_fail.get('name')} — {last_fail.get('error', '')[:200]}")
        else:
            _add("Schema migrations succeeded", True)
    except Exception as e:
        _add("Schema migrations succeeded", False, str(e))

    # 4. License present and not expired. An active trial counts as installed.
    try:
        info = get_license_status(db)
        if info.get("status") == "trial":
            _add("License is installed", True, f"Trial — {info.get('days_remaining', 0)} days remaining")
        elif info.get("status") == "trial_expired":
            _add("License is installed", False, "Trial ended — upload a license from Dashboard > License")
        else:
            lic = get_current_license(db)
            if not lic:
                _add("License is installed", False, "No license found — upload one from Dashboard > License")
            else:
                status = compute_license_status(lic.expires_at)
                if status == STATUS_EXPIRED:
                    _add("License is installed", False, f"License {lic.license_id} has expired")
                else:
                    _add("License is installed", True, f"{lic.hospital_name} — status {status}")
    except Exception as e:
        _add("License is installed", False, str(e))

    # 5. Frontend assets reachable (only meaningful in bundled mode where the
    #    backend serves the React build)
    if getattr(_sys, "frozen", False):
        fe_index = os.path.join(get_frontend_dir(), "index.html")
        _add("Frontend assets bundled", os.path.isfile(fe_index),
             fe_index if os.path.isfile(fe_index) else f"missing: {fe_index}")
    else:
        _add("Frontend assets bundled", True, "dev mode — frontend served by react-scripts")

    # 6. Backup destinations writable (per-destination)
    locations = get_backup_locations()
    if not locations:
        _add("Backup destinations configured", False,
             "No backup locations — configure under Backup Management")
    else:
        per_loc = get_per_location_status()
        all_ok = True
        for loc in locations:
            snap = per_loc.get(loc, {})
            ok = snap.get("writable", False)
            all_ok = all_ok and ok
            _add(
                f"Backup destination writable — {loc}", ok,
                snap.get("last_error") or
                (f"last success: {snap.get('last_success')}" if snap.get("last_success") else "not yet synced"),
            )

    overall_ok = all(c["ok"] for c in checks)
    return {
        "ok": overall_ok,
        "checks": checks,
    }


@router.get("/desktop-shortcut")
async def download_desktop_shortcut(request: Request, current_user: User = Depends(get_current_user)):
    """Generate a .url shortcut file pointing to this server. Works for all users (server + LAN clients)."""
    # Determine the server URL the client should use
    # Use the Host header from the request — this is what the client used to reach us
    host = request.headers.get("host", "localhost:8000")
    scheme = request.headers.get("x-forwarded-proto", "http")
    server_url = f"{scheme}://{host}"
    icon_url = f"{server_url}/api/system/app-icon"

    # Generate Windows .url shortcut content
    url_content = (
        "[InternetShortcut]\r\n"
        f"URL={server_url}\r\n"
        f"IconFile={icon_url}\r\n"
        "IconIndex=0\r\n"
    )

    return Response(
        content=url_content,
        media_type="application/internet-shortcut",
        headers={
            "Content-Disposition": f'attachment; filename="{__import__("app.brand", fromlist=["display_name"]).display_name()}.url"',
        }
    )


@router.get("/app-icon")
async def get_app_icon():
    """Serve the application icon (ico format) for desktop shortcuts."""
    from app.utils.paths import get_base_dir, get_bundle_dir
    import sys

    # Try persistent assets first (next to exe), then bundled, then dev
    search_paths = [
        os.path.join(get_base_dir(), "assets", "icon.ico"),
    ]
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        search_paths.append(os.path.join(sys._MEIPASS, "assets", "icon.ico"))
    search_paths.append(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "assets", "icon.ico"))

    for icon_path in search_paths:
        if os.path.isfile(icon_path):
            return Response(
                content=open(icon_path, "rb").read(),
                media_type="image/x-icon",
                headers={"Cache-Control": "public, max-age=86400"},
            )

    raise HTTPException(status_code=404, detail="Icon not found")


# ============================================================
# In-app self-update
# ============================================================

def _require_admin(current_user: User):
    if not any(r in current_user.role_names for r in ("super_admin", "hospital_admin")):
        raise HTTPException(status_code=403, detail="Admin access required")


async def _optional_json(request: Request) -> dict:
    """JSON object body, or {} when the client posted nothing.

    The original update buttons posted an empty body. A missing or empty
    body must keep meaning "the newest version" / "do not restore a snapshot".
    """
    ctype = request.headers.get("content-type", "")
    if "application/json" not in ctype:
        return {}
    try:
        payload = await request.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


@router.get("/update/check")
async def update_check(current_user: User = Depends(get_current_user)):
    """List signed GitHub releases and compare them with the installed build.
    Admin only. `releases` includes older versions and whether a database
    copy is saved for each one."""
    _require_admin(current_user)
    from app.services import update_service
    result = update_service.check_for_update()
    # Drop internal keys before returning.
    return {k: v for k, v in result.items() if not k.startswith("_")}


@router.post("/update/download")
async def update_download(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Start a background download of one signed installer. Admin only.

    Body ``{"version": "1.2.1"}`` selects that release (newer or, when a
    database copy exists, older). An empty body downloads the newest stable
    release newer than the one installed. Poll GET /update/status for progress.
    """
    _require_admin(current_user)
    from app.services import update_service
    body = await _optional_json(request)
    version = body.get("version")
    if version is not None:
        version = str(version).strip() or None
    return update_service.start_download(version)


@router.get("/update/status")
async def update_status(current_user: User = Depends(get_current_user)):
    """Current download/staging state — idle | downloading | verifying | ready | error."""
    _require_admin(current_user)
    from app.services import update_service
    return update_service.get_download_status()


@router.post("/update/apply")
async def update_apply(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Launch the staged installer (one UAC prompt) and exit so it can replace
    the running binary. Windows + bundled only. Admin only.

    Body ``{"restore_snapshot": true}`` replaces the live database with the
    copy saved for the staged version. An older staged version always
    restores that copy. An empty body keeps the live database and lets the
    new build migrate it forward.
    """
    _require_admin(current_user)
    from app.services import update_service
    body = await _optional_json(request)
    try:
        return update_service.apply_update(restore_snapshot=bool(body.get("restore_snapshot")))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/update/upload")
async def update_upload(
    installer: UploadFile = File(...),
    manifest: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """Offline update path for air-gapped sites: upload an installer .exe plus
    its signed manifest.json. The manifest signature and the installer SHA-256
    are verified exactly as in the online flow. Admin only."""
    _require_admin(current_user)
    from app.services import update_service
    installer_bytes = await installer.read()
    manifest_text = (await manifest.read()).decode("utf-8", errors="replace")
    try:
        return update_service.stage_offline_update(installer_bytes, manifest_text)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/shutdown")
async def shutdown_server(current_user: User = Depends(get_current_user)):
    """Stop the server process. Admin only.

    The bundled exe runs windowless (no console window to close), so operators
    need an in-app way to stop it. Returns 200 immediately, then hard-exits
    ~1s later — the same handoff pattern as the self-update flow. SQLite is
    safe to stop this way: each request commits its own transaction and the
    mirror-backup thread uses the atomic .backup() API."""
    _require_admin(current_user)

    import threading
    import logging as _logging
    _logging.getLogger("launcher").warning(
        "Server shutdown requested by user '%s'",
        getattr(current_user, "username", "?"),
    )

    threading.Timer(1.0, lambda: os._exit(0)).start()
    return {"shutting_down": True}