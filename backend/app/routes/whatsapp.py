"""WhatsApp (via Web sidecar) — admin controls and staff-triggered sends."""
import json
from datetime import date, datetime, time, timedelta
from typing import List, Optional

from sqlalchemy import func

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.models.hospital import Hospital
from app.models.user import User
from app.models.whatsapp import WhatsAppMessageLog
from app.services import whatsapp_service as wa
from app.services.audit_service import log_action
from app.utils.dependencies import _user_has_any_role, get_current_user, require_hospital_admin_or_above
from app.utils.auth import UserRoles
from config.database import get_db

router = APIRouter()

MAX_FILE_BYTES = 15 * 1024 * 1024
QUEUE_FULL_MSG = "WhatsApp queue is full, try again shortly"
MAX_FILES = 5
ALLOWED_MIME = {"application/pdf", "image/png", "image/jpeg"}


class SettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    default_country_code: Optional[str] = None
    templates: Optional[dict] = None


@router.get("/status")
def status(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Lightweight flag for the UI: show WhatsApp buttons only when enabled + linked."""
    enabled = wa.is_enabled(db)
    # Served from the poller's in-memory snapshot: never a sidecar round trip.
    # Sending works while any linked number (primary or backup) is connected.
    if enabled:
        wa.start_poller()  # self-heal if the poller is not running; cheap no-op otherwise
    slots = wa.connected_slots() if enabled else []
    return {"enabled": enabled, "connected": bool(slots), "connected_slots": slots}


@router.get("/settings")
def get_settings(admin: User = Depends(require_hospital_admin_or_above), db: Session = Depends(get_db)):
    return wa.get_settings(db)


@router.put("/settings")
def update_settings(
    body: SettingsUpdate,
    admin: User = Depends(require_hospital_admin_or_above),
    db: Session = Depends(get_db),
):
    try:
        wa.save_settings(
            db,
            enabled=body.enabled,
            default_country_code=body.default_country_code,
            templates=body.templates,
            user_id=admin.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if body.enabled is True:
        wa.start_poller()      # starts the sidecar in the background
        wa.request_refresh()
    elif body.enabled is False:
        wa.stop_poller()
        wa.stop_sidecar()
        wa._reset_status_cache()
    log_action(db, admin, "update_whatsapp_settings", "settings", "whatsapp", None,
               "WhatsApp settings updated", details={"enabled": body.enabled})
    return wa.get_settings(db)


@router.get("/connection")
def connection(watch: bool = False, admin: User = Depends(require_hospital_admin_or_above),
               db: Session = Depends(get_db)):
    """Connection state + QR (data URL) for every linked-number slot.

    Top-level fields describe the primary; ``sessions`` has one entry per
    slot (primary, secondary) and ``slots`` gives the failover order.
    Served from the status cache. ``watch=1`` (the settings page) makes the
    poller refresh faster and keeps un-linked numbers showing a QR code.
    """
    if not wa.is_enabled(db):
        return {"state": "disabled", "slots": list(wa.SLOTS), "sessions": {}}
    wa.start_poller()
    if watch:
        wa.note_admin_watching()
    ok, msg = wa.service_health()
    conn = wa.get_connection()
    if conn.get("state") == "stopped":
        if not ok:
            conn["state"] = "unavailable"
            conn["message"] = msg
        elif not conn.get("message"):
            conn["state"] = "starting"
        for sess in conn["sessions"].values():
            sess["state"] = conn["state"]
    conn["slots"] = list(wa.SLOTS)
    # Service health: what the sidecar reports about itself plus what the ERP
    # knows about the process (spawns, exit codes, paths).
    conn["service"] = {
        "running": "version" in conn,
        **(conn.get("service") or {}),
        "host": wa.service_diagnostics(),
    }
    return conn


@router.get("/diagnostics")
def diagnostics(lines: int = 80, admin: User = Depends(require_hospital_admin_or_above),
                db: Session = Depends(get_db)):
    """Everything needed to debug a stuck connection, including the sidecar log tail."""
    conn = wa.get_connection()
    sessions = {
        slot: {k: v for k, v in (sess or {}).items() if k != "qr"}
        for slot, sess in (conn.get("sessions") or {}).items()
    }
    return {
        "enabled": wa.is_enabled(db),
        "running": "version" in conn,
        "sidecar": conn.get("service"),
        "sessions": sessions,
        "host": wa.service_diagnostics(),
        "status_age_s": (round(wa.status_age(), 1) if wa.status_age() is not None else None),
        "poller_running": wa.poller_running(),
        "send_queue": wa.queue_size(),
        "log": wa.log_tail(max(1, min(lines, 500))),
    }


@router.post("/service/restart")
def restart_service(admin: User = Depends(require_hospital_admin_or_above), db: Session = Depends(get_db)):
    """Stop and relaunch the WhatsApp sidecar. Linked numbers stay linked."""
    if not wa.is_enabled(db):
        raise HTTPException(status_code=403, detail="Enable WhatsApp first")
    ok, msg = wa.restart_sidecar()
    wa.request_refresh()
    log_action(db, admin, "whatsapp_service_restart", "settings", "whatsapp", None,
               f"WhatsApp service restarted ({msg})")
    if not ok:
        raise HTTPException(status_code=502, detail=msg)
    return {"ok": True, "message": msg}


@router.post("/connection/{slot}/reconnect")
def reconnect_slot(slot: str, reset_session: bool = False,
                   admin: User = Depends(require_hospital_admin_or_above), db: Session = Depends(get_db)):
    """Retry a number now; ``reset_session`` discards its saved login so a fresh QR is shown."""
    _slot_or_422(slot)
    if not wa.is_enabled(db):
        raise HTTPException(status_code=403, detail="Enable WhatsApp first")
    try:
        result = wa.reconnect(slot, reset_session)
    except wa.WhatsAppError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    wa.request_refresh()
    if reset_session:
        label = wa.SLOT_LABELS.get(slot, slot)
        log_action(db, admin, "whatsapp_reset_session", "settings", "whatsapp", None,
                   f"WhatsApp {label} saved session reset")
    return result


def _slot_or_422(slot: str) -> str:
    if slot not in wa.SLOTS:
        raise HTTPException(status_code=422, detail="Unknown WhatsApp slot")
    return slot


@router.post("/connection/{slot}/start")
def start_linking(slot: str, admin: User = Depends(require_hospital_admin_or_above),
                  db: Session = Depends(get_db)):
    """Show a QR for a backup number (the primary always runs)."""
    _slot_or_422(slot)
    if not wa.is_enabled(db):
        raise HTTPException(status_code=403, detail="Enable WhatsApp first")
    wa.ensure_sidecar_running()
    try:
        result = wa.start_slot(slot)
    except wa.WhatsAppError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    wa.request_refresh()
    return result


@router.post("/logout")
def logout(slot: str = wa.PRIMARY, admin: User = Depends(require_hospital_admin_or_above),
           db: Session = Depends(get_db)):
    _slot_or_422(slot)
    try:
        wa.logout(slot)
    except wa.WhatsAppError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    wa.request_refresh()
    label = wa.SLOT_LABELS.get(slot, slot)
    log_action(db, admin, "whatsapp_unlink", "settings", "whatsapp", None, f"WhatsApp {label} number unlinked")
    return {"ok": True}


@router.post("/send", status_code=202)
def send_message(
    phone: str = Form(...),
    kind: str = Form("custom"),
    message: Optional[str] = Form(None),
    patient_name: str = Form(""),
    patient_id: Optional[str] = Form(None),
    context: Optional[str] = Form(None),  # JSON object of template placeholders
    files: List[UploadFile] = File(default=[]),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Validate and queue a message; a background worker sends it.

    Returns 202 ``{ok, id, status: "queued"}`` right away. Poll
    ``GET /api/whatsapp/messages/{id}`` for the outcome. A plain ``def`` so
    nothing here ever blocks the event loop.
    """
    if not wa.is_enabled(db):
        raise HTTPException(status_code=403, detail="WhatsApp messaging is disabled by the administrator")
    if kind not in wa.TEMPLATE_KINDS:
        raise HTTPException(status_code=422, detail="Unknown message kind")
    try:
        number = wa.normalize_phone(phone, wa.get_country_code(db))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    ctx = {}
    if context:
        try:
            parsed = json.loads(context)
            ctx = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            raise HTTPException(status_code=422, detail="context must be JSON")
    if message and message.strip():
        text = message.strip()  # staff-edited text wins over the template
    else:
        hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
        ctx["message"] = ctx.get("message", "")
        text = wa.render_message(
            db, kind, patient_name=patient_name,
            hospital_name=hospital.name if hospital else "", context=ctx,
        )
    if len(files) > MAX_FILES:
        raise HTTPException(status_code=422, detail=f"At most {MAX_FILES} attachments per message")
    if not text and not files:
        raise HTTPException(status_code=422, detail="Nothing to send")

    attachments = []
    for f in files:
        data = f.file.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise HTTPException(status_code=413, detail=f"{f.filename or 'Attachment'} is too large (15 MB max)")
        mimetype = f.content_type or "application/pdf"
        if mimetype not in ALLOWED_MIME:
            raise HTTPException(status_code=415, detail="Only PDF, PNG or JPEG attachments are allowed")
        if mimetype == "application/pdf" and not data.startswith(b"%PDF"):
            raise HTTPException(status_code=422, detail=f"{f.filename or 'Attachment'} is not a valid PDF")
        attachments.append((data, f.filename or "document.pdf", mimetype))

    if wa.queue_full():
        raise HTTPException(status_code=503, detail=QUEUE_FULL_MSG)
    row = WhatsAppMessageLog(
        kind=kind, status=wa.STATUS_QUEUED, attachments=len(attachments), delivered=0,
        user_id=current_user.id, patient_ref=(patient_id or None), phone_last4=number[-4:],
    )
    db.add(row)
    db.commit()
    job = wa.SendJob(log_id=row.id, user_id=current_user.id, kind=kind, patient_ref=patient_id or None,
                     number=number, text=text, attachments=attachments, bind=db.get_bind())
    try:
        wa.enqueue(job)
    except wa.QueueFull:
        db.delete(row)  # never queued: not a message attempt
        db.commit()
        raise HTTPException(status_code=503, detail=QUEUE_FULL_MSG)
    return JSONResponse(status_code=202, content={
        "ok": True, "id": row.id, "status": wa.STATUS_QUEUED, "attachments": len(attachments)})


def _message_view(row: WhatsAppMessageLog) -> dict:
    via = row.sent_via or None
    error = row.error or None
    if row.status == wa.STATUS_FAILED and error and (row.delivered or 0) and row.attachments:
        error = f"{error} ({row.delivered} of {row.attachments} attachments were already delivered)"
    return {
        "id": row.id,
        "status": row.status,
        "kind": row.kind,
        "error": error,
        "sent_via": via,
        "failover": bool(via) and row.status == wa.STATUS_SENT and via != wa.PRIMARY,
        "attachments": row.attachments or 0,
        "delivered": row.delivered or 0,
        "phone_last4": row.phone_last4,
    }


@router.get("/messages/{message_id}")
def message_status(message_id: int, current_user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)):
    """Outcome of a queued send. Visible to the sender and to hospital admins."""
    row = db.get(WhatsAppMessageLog, message_id)
    is_admin = _user_has_any_role(current_user, [UserRoles.SUPER_ADMIN, UserRoles.HOSPITAL_ADMIN])
    if row is None or (row.user_id != current_user.id and not is_admin):
        raise HTTPException(status_code=404, detail="Message not found")
    return _message_view(row)


@router.get("/templates/preview")
def preview(kind: str, patient_name: str = "Patient", current_user: User = Depends(get_current_user),
            db: Session = Depends(get_db)):
    """Render the saved template so the UI can prefill an editable message."""
    if kind not in wa.TEMPLATE_KINDS:
        raise HTTPException(status_code=422, detail="Unknown message kind")
    hospital = db.query(Hospital).filter(Hospital.id == current_user.hospital_id).first()
    return {"message": wa.render_message(db, kind, patient_name=patient_name,
                                         hospital_name=hospital.name if hospital else "")}


def _count(db: Session, start: Optional[datetime], end: Optional[datetime]) -> dict:
    q = db.query(
        WhatsAppMessageLog.kind, WhatsAppMessageLog.status,
        func.count(WhatsAppMessageLog.id), func.coalesce(func.sum(WhatsAppMessageLog.delivered), 0),
    )
    if start:
        q = q.filter(WhatsAppMessageLog.created_at >= start)
    if end:
        q = q.filter(WhatsAppMessageLog.created_at < end)
    by_kind = {k: {"kind": k, "sent": 0, "failed": 0, "whatsapp_messages": 0} for k in wa.TEMPLATE_KINDS}
    pending = 0
    for kind, status, n, delivered in q.group_by(WhatsAppMessageLog.kind, WhatsAppMessageLog.status).all():
        row = by_kind.setdefault(kind, {"kind": kind, "sent": 0, "failed": 0, "whatsapp_messages": 0})
        if status in wa.PENDING_STATUSES:
            pending += int(n)  # still in the send queue: neither sent nor failed yet
            continue
        row["sent" if status == "sent" else "failed"] += int(n)
        row["whatsapp_messages"] += int(delivered or 0)
    rows = list(by_kind.values())
    # Successful sends per linked number (shows how often the backup was used).
    vq = db.query(WhatsAppMessageLog.sent_via, func.count(WhatsAppMessageLog.id)).filter(
        WhatsAppMessageLog.status == "sent")
    if start:
        vq = vq.filter(WhatsAppMessageLog.created_at >= start)
    if end:
        vq = vq.filter(WhatsAppMessageLog.created_at < end)
    by_number = {slot: 0 for slot in wa.SLOTS}
    for via, n in vq.group_by(WhatsAppMessageLog.sent_via).all():
        for slot in (via or wa.PRIMARY).split(","):  # rows before failover existed = primary
            by_number[slot] = by_number.get(slot, 0) + int(n)
    return {
        "by_kind": rows,
        "by_number": by_number,
        "sent": sum(r["sent"] for r in rows),
        "failed": sum(r["failed"] for r in rows),
        "whatsapp_messages": sum(r["whatsapp_messages"] for r in rows),
        "pending": pending,
    }


@router.get("/stats")
def stats(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    admin: User = Depends(require_hospital_admin_or_above),
    db: Session = Depends(get_db),
):
    """Usage counts per topic for a date range (inclusive), plus today / month / all-time totals.

    `sent` = successful send actions (one per Send press); `whatsapp_messages` also counts each
    extra attachment, since WhatsApp delivers every attached file as its own message.
    """
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from must be on or before date_to")
    start = datetime.combine(date_from, time.min) if date_from else None
    end = datetime.combine(date_to + timedelta(days=1), time.min) if date_to else None
    today = date.today()
    today_start = datetime.combine(today, time.min)
    month_start = datetime.combine(today.replace(day=1), time.min)
    tomorrow = today_start + timedelta(days=1)

    def brief(c: dict) -> dict:
        return {k: c[k] for k in ("sent", "failed", "whatsapp_messages")}

    return {
        "range": {"date_from": date_from, "date_to": date_to},
        **_count(db, start, end),
        "summary": {
            "today": brief(_count(db, today_start, tomorrow)),
            "this_month": brief(_count(db, month_start, tomorrow)),
            "all_time": brief(_count(db, None, None)),
        },
    }
