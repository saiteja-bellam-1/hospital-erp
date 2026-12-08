"""Background medicine-catalog imports.

A file of about 1,000 rows or less is imported inside the upload request.
A larger file is stored and processed on a daemon thread. The screen polls
the job for progress and can be closed while the import continues.
"""
from __future__ import annotations

import os
import threading
import uuid
from datetime import timedelta
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.pharmacy import PharmacyImportJob
from app.models.user import User
from app.services.pharmacy_import import _count_file_lines, import_medicines
from app.utils.paths import get_uploads_dir
from app.utils.time import system_now

# At or under both limits the request waits and returns the result.
# Over either limit the work moves to a background thread.
SYNC_MAX_ROWS = 1000
SYNC_MAX_BYTES = 400 * 1024

_session_factory = None
_start_lock = threading.Lock()


def set_session_factory(factory) -> None:
    """Tests point this at the temporary database. Production uses SessionLocal."""
    global _session_factory
    _session_factory = factory


def open_job_session() -> Session:
    if _session_factory is not None:
        return _session_factory()
    from config.database import SessionLocal
    return SessionLocal()


def medicine_import_runs_in_background(content: bytes, filename: str) -> bool:
    if len(content) > SYNC_MAX_BYTES:
        return True
    try:
        line_count = _count_file_lines(content, filename)
    except Exception:
        return True
    return line_count > SYNC_MAX_ROWS + 1


def _empty_job_view() -> dict:
    return {
        "dry_run": False,
        "total_rows": 0,
        "created": 0,
        "updated": 0,
        "skipped": 0,
        "error_count": 0,
        "masters_created": [],
        "errors": [],
        "preview": [],
        "preview_omitted": 0,
        "background": False,
        "job_id": None,
        "job_status": None,
        "phase": None,
        "processed": 0,
        "message": None,
        "form": None,
        "unmatched_medicines": [],
    }


def job_summary(job: PharmacyImportJob) -> dict:
    view = _empty_job_view()
    view.update({
        "dry_run": bool(job.dry_run),
        "total_rows": job.total_rows or 0,
        "created": job.created_count or 0,
        "updated": job.updated_count or 0,
        "skipped": job.skipped_count or 0,
        "error_count": job.error_count or 0,
        "masters_created": list(job.masters_created or []),
        "errors": list(job.errors or []),
        "preview": list(job.preview or []),
        "preview_omitted": job.preview_omitted or 0,
        "background": True,
        "job_id": job.id,
        "job_status": job.status,
        "phase": job.phase,
        "processed": job.processed or 0,
        "message": job.message,
    })
    return view


def _store_upload(content: bytes, filename: str) -> str:
    folder = os.path.join(get_uploads_dir(), "pharmacy_imports")
    os.makedirs(folder, exist_ok=True)
    safe = os.path.basename(filename or "medicines.csv").replace("..", "")
    if not safe:
        safe = "medicines.csv"
    path = os.path.join(folder, f"{uuid.uuid4().hex}_{safe}")
    with open(path, "wb") as handle:
        handle.write(content)
    return path


def _remove_file(path: Optional[str]) -> None:
    if path and os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _running_job(db: Session, hospital_id: int) -> Optional[PharmacyImportJob]:
    return (
        db.query(PharmacyImportJob)
        .filter(
            PharmacyImportJob.hospital_id == hospital_id,
            PharmacyImportJob.kind == "medicines",
            PharmacyImportJob.status.in_(("queued", "running")),
        )
        .order_by(PharmacyImportJob.id.desc())
        .first()
    )


def visible_medicine_import_job(db: Session, hospital_id: int) -> Optional[PharmacyImportJob]:
    """The in-progress import, or the one that finished in the last 10 minutes."""
    current = _running_job(db, hospital_id)
    if current:
        return current
    cutoff = system_now() - timedelta(minutes=10)
    return (
        db.query(PharmacyImportJob)
        .filter(
            PharmacyImportJob.hospital_id == hospital_id,
            PharmacyImportJob.kind == "medicines",
            PharmacyImportJob.status.in_(("completed", "failed")),
            PharmacyImportJob.finished_at.isnot(None),
            PharmacyImportJob.finished_at >= cutoff,
        )
        .order_by(PharmacyImportJob.id.desc())
        .first()
    )


def get_medicine_import_job(db: Session, hospital_id: int, job_id: int) -> PharmacyImportJob:
    job = (
        db.query(PharmacyImportJob)
        .filter(
            PharmacyImportJob.id == job_id,
            PharmacyImportJob.hospital_id == hospital_id,
        )
        .first()
    )
    if not job:
        raise HTTPException(status_code=404, detail="Import job not found")
    return job


def ensure_medicine_import_available(db: Session, hospital_id: int) -> None:
    if _running_job(db, hospital_id):
        raise HTTPException(
            status_code=409,
            detail="A medicine import is already running. Wait for it to finish, then try again.",
        )


def enqueue_medicine_import(
    db: Session,
    user: User,
    content: bytes,
    filename: str,
    *,
    dry_run: bool,
    on_duplicate: str,
    column_mapping: Optional[dict],
    row_start: Optional[int],
    row_end: Optional[int],
    header_row: Optional[int] = None,
) -> dict:
    with _start_lock:
        if _running_job(db, user.hospital_id):
            raise HTTPException(
                status_code=409,
                detail="A medicine import is already running. Wait for it to finish, then try again.",
            )
        path = _store_upload(content, filename)
        job = PharmacyImportJob(
            hospital_id=user.hospital_id,
            user_id=user.id,
            kind="medicines",
            status="queued",
            phase="queued",
            filename=os.path.basename(filename or "medicines.csv"),
            stored_path=path,
            dry_run=bool(dry_run),
            on_duplicate=on_duplicate,
            column_mapping=column_mapping,
            row_start=row_start,
            row_end=row_end,
            header_row=header_row,
            message="This file is large, so the import runs in the background. You can leave this screen.",
        )
        db.add(job)
        db.commit()
        db.refresh(job)
        job_id = job.id
        summary = job_summary(job)

    thread = threading.Thread(
        target=_run_medicine_import_job,
        args=(job_id,),
        daemon=True,
        name=f"medicine-import-{job_id}",
    )
    thread.start()
    return summary


def _apply_snapshot(job: PharmacyImportJob, snap: dict) -> None:
    job.phase = snap.get("phase") or job.phase
    job.processed = snap.get("processed") or 0
    job.total_rows = snap.get("total_rows") or 0
    job.created_count = snap.get("created") or 0
    job.updated_count = snap.get("updated") or 0
    job.skipped_count = snap.get("skipped") or 0
    job.error_count = snap.get("error_count") or 0
    if job.status == "queued":
        job.status = "running"


def _run_medicine_import_job(job_id: int) -> None:
    db = open_job_session()
    progress = open_job_session()
    stored_path = ""
    try:
        job = progress.query(PharmacyImportJob).filter(PharmacyImportJob.id == job_id).first()
        if not job:
            return
        stored_path = job.stored_path or ""
        job.status = "running"
        job.phase = "reading"
        progress.commit()
        dry_run = bool(job.dry_run)
        on_duplicate = job.on_duplicate or "skip"
        column_mapping = job.column_mapping
        row_start = job.row_start
        row_end = job.row_end
        header_row = job.header_row
        filename = job.filename or "medicines.csv"
        user_id = job.user_id

        try:
            with open(stored_path, "rb") as handle:
                content = handle.read()
        except OSError as exc:
            raise RuntimeError(f"Could not read the uploaded file: {exc}") from exc

        actor = db.query(User).filter(User.id == user_id).first()
        if actor is None:
            raise RuntimeError("The user who started this import is no longer available")

        def on_progress(snap: dict) -> None:
            row = progress.query(PharmacyImportJob).filter(PharmacyImportJob.id == job_id).first()
            if not row:
                return
            _apply_snapshot(row, snap)
            progress.commit()

        summary = import_medicines(
            db,
            actor,
            content,
            filename,
            dry_run=dry_run,
            on_duplicate=on_duplicate,
            column_mapping=column_mapping,
            row_start=row_start,
            row_end=row_end,
            header_row=header_row,
            batch_commit=not dry_run,
            on_progress=on_progress,
        )
        if dry_run:
            db.rollback()
        else:
            db.commit()
            try:
                from app.services.audit_service import log_action
                log_action(
                    db, actor, "import_pharmacy_medicines", "pharmacy", "medicine", None,
                    description=(
                        f"Pharmacy import: {summary['created']} created, "
                        f"{summary['updated']} updated, {summary['skipped']} skipped"
                    ),
                    details={
                        "created": summary["created"],
                        "updated": summary["updated"],
                        "skipped": summary["skipped"],
                        "error_count": summary["error_count"],
                        "background": True,
                    },
                )
            except Exception:
                pass

        final = progress.query(PharmacyImportJob).filter(PharmacyImportJob.id == job_id).first()
        if final:
            final.status = "completed"
            final.phase = "completed"
            final.total_rows = summary.get("total_rows") or summary.get("processed") or 0
            final.processed = summary.get("processed") or final.total_rows
            final.created_count = summary.get("created") or 0
            final.updated_count = summary.get("updated") or 0
            final.skipped_count = summary.get("skipped") or 0
            final.error_count = summary.get("error_count") or 0
            final.preview_omitted = summary.get("preview_omitted") or 0
            final.errors = summary.get("errors") or []
            final.preview = summary.get("preview") or []
            final.masters_created = summary.get("masters_created") or []
            final.message = None
            final.finished_at = system_now()
            progress.commit()
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        failed = progress.query(PharmacyImportJob).filter(PharmacyImportJob.id == job_id).first()
        if failed:
            failed.status = "failed"
            failed.phase = "failed"
            failed.message = (
                f"{exc}. Rows saved before the failure were kept. "
                "Import the file again and skip codes that already exist."
            )
            failed.finished_at = system_now()
            progress.commit()
    finally:
        _remove_file(stored_path)
        try:
            db.close()
        except Exception:
            pass
        try:
            progress.close()
        except Exception:
            pass


def fail_interrupted_medicine_imports() -> int:
    """Mark jobs that were still running when the server stopped."""
    db = open_job_session()
    try:
        rows = (
            db.query(PharmacyImportJob)
            .filter(PharmacyImportJob.status.in_(("queued", "running")))
            .all()
        )
        for job in rows:
            job.status = "failed"
            job.phase = "failed"
            job.message = (
                "The server restarted before this import finished. "
                "Rows saved before the restart were kept. Import the file again to continue."
            )
            job.finished_at = system_now()
            _remove_file(job.stored_path)
        if rows:
            db.commit()
        return len(rows)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return 0
    finally:
        db.close()
