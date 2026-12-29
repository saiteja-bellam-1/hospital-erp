from fastapi import FastAPI, Depends, HTTPException, status, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPBearer
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
import uvicorn
import os

from app.utils.paths import get_uploads_dir, get_frontend_dir

from config.database import get_db, create_tables
from config.settings import settings
from app.utils.dependencies import get_current_user
from app.version import APP_VERSION

# Import all models to ensure proper relationship setup
from app.models.user import User, UserRole, UserPermission
from app.models.permissions import ModulePermission, RoleModulePermission, HospitalSettings, ModuleTemplate, ModuleRates
from app.models.system import SystemModule, SystemSettings
from app.models.hospital import Hospital, HospitalModule
from app.models.prescriptions_simple import SimplePrescription
from app.models.doctor_availability import DoctorAvailability, DoctorSpecialSchedule, DoctorAvailabilityStatus
from app.models.license import License
from app.models.inpatient import (
    RoomManagement, Admission, DischargeRecord, PatientVisit, InpatientRateConfig,
    OTSchedule, Bed, AdmissionDocument, NursingNote, VitalSigns, MedicationAdministration,
    AdmissionDeposit, AncillaryServiceCatalog, AdmissionAncillaryCharge, Procedure,
    SurgeryPackage, AdmissionPackage, InsurancePreAuth, InsurancePreAuthExpansion,
    TPACompany, BillSplit,
    BedTransferHistory, BedTurnoverLog, BedReservation, NurseAssignment, NurseShiftRoster,
    ConsentTemplate, Consent,
    FluidBalance, CriticalLabAlert,
    AdmissionSchemeApproval,
)
from app.models.billing import InsuranceReceivable, InsuranceReceipt  # noqa: F401
from app.models.patient import PatientAllergy
from app.models.canteen import (  # noqa: F401
    CanteenCategory, CanteenItem, CanteenOrder, CanteenOrderItem,
    CanteenSale, CanteenSaleItem,
)
from app.models.physiotherapy import (  # noqa: F401
    PhysioService, PhysioPackageTemplate, PhysioPatientPackage, PhysioPackageLedger,
    PhysioTherapistAvailability, PhysioTherapistSpecialSchedule, PhysioAppointment,
    PhysioDocument,
)
from app.models.art import (  # noqa: F401
    ArtCentre, ArtService, ArtPackageTemplate, ArtCase, ArtWorkup, ArtCounsellorNote,
    ArtDocument, ArtCycle, ArtStimulationDay, ArtAppointment, ArtConsent, ArtCharge,
    ArtQueueEntry, ArtSpecimen, ArtWitnessLog, ArtTankLog, ArtPartnerBank, ArtDonor,
    ArtBankUnit, ArtEquipment, ArtGrievance,
)
from app.models.settlement import Settlement, SettlementConfig  # noqa: F401
from app.models.whatsapp import WhatsAppMessageLog  # noqa: F401
from app.models.expense import FrontDeskExpense  # noqa: F401
from app.models.certificate import IssuedCertificate  # noqa: F401

# Import route modules
from app.routes import auth, patients, admin, system, module_admin, hospital_admin, onboarding, appointments, prescriptions, medicines, consultations, prescriptions_simple, doctor_availability, lab, ehr, license, backup, referrals, audit, inpatient, outpatient_procedures, pharmacy, canteen, catch_up, physiotherapy, art, expenses, whatsapp, certificates
from app.middleware.license_middleware import LicenseMiddleware
from app.middleware.audit_middleware import AuditMiddleware
from app.middleware.maintenance import MaintenanceMiddleware
from app.utils.print_paper import PrintPaperMiddleware

app = FastAPI(
    title=settings.app_name,
    description="Complete KT HEALTH ERP System",
    version=APP_VERSION
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Allow all origins (LAN access from any device + dev server)
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "X-License-Status", "X-Total-Count",
        "X-Label-Symbol", "X-Label-Count", "X-Print-Paper", "X-Print-Papers", "X-Print-Document",
    ],
)

# Middleware. Order matters: MaintenanceMiddleware runs first so writes get
# blocked before the audit middleware records them.
app.add_middleware(LicenseMiddleware)
app.add_middleware(AuditMiddleware)
app.add_middleware(MaintenanceMiddleware)
app.add_middleware(PrintPaperMiddleware)  # outermost: labels the finished response

security = HTTPBearer()

def _run_schema_bootstrap():
    """Create missing tables and apply idempotent column/index migrations.

    Always runs — must NOT be gated on setup_complete. A stale or
    cross-machine config.db_path used to make is_setup_complete() false while
    the live engine still served an older local DB, which skipped migrations
    and caused runtime 500s (missing columns on login, lab orders, etc.).
    """
    create_tables()
    print("Database tables created successfully")
    # Run migrations under the schema-migrations tracker. A failed
    # migration is now LOUD: we abort startup instead of silently
    # serving a half-migrated DB. The recorded failure stays in
    # schema_migrations for the admin Diagnostics page.
    from config.database import engine as _engine
    from app.utils.schema_migrations import run_migration
    try:
        from migrate_patient_fields import migrate as _patient_migrate
        run_migration(_engine, "migrate_patient_fields", _patient_migrate)
    except Exception as e:
        raise RuntimeError(
            f"Schema migration migrate_patient_fields failed — refusing to boot. "
            f"See schema_migrations table for details. Error: {e}"
        )
    try:
        from migrate_inpatient_indexes import migrate_indexes as _idx_migrate
        run_migration(_engine, "migrate_inpatient_indexes", _idx_migrate)
    except Exception as e:
        raise RuntimeError(
            f"Schema migration migrate_inpatient_indexes failed — refusing to boot. Error: {e}"
        )
    try:
        from migrate_drop_incidents_diet import migrate_drop_incidents_diet as _drop_migrate
        run_migration(_engine, "migrate_drop_incidents_diet",
                      lambda: _drop_migrate(_engine))
    except Exception as e:
        raise RuntimeError(
            f"Schema migration migrate_drop_incidents_diet failed — refusing to boot. Error: {e}"
        )
    try:
        from migrate_pharmacy import migrate as _pharmacy_migrate
        run_migration(_engine, "migrate_pharmacy", _pharmacy_migrate)
    except Exception as e:
        raise RuntimeError(
            f"Schema migration migrate_pharmacy failed — refusing to boot. Error: {e}"
        )
    try:
        from migrate_pharmacy_stores import migrate as _pharmacy_stores_migrate
        run_migration(_engine, "migrate_pharmacy_stores", _pharmacy_stores_migrate)
    except Exception as e:
        raise RuntimeError(
            f"Schema migration migrate_pharmacy_stores failed — refusing to boot. Error: {e}"
        )
    try:
        from migrate_barcodes import migrate as _barcode_migrate
        run_migration(_engine, "migrate_barcodes", _barcode_migrate)
    except Exception as e:
        raise RuntimeError(
            f"Schema migration migrate_barcodes failed — refusing to boot. Error: {e}"
        )


def _run_operational_startup():
    """Seeds, data heals, and background jobs for an already-bootstrapped install."""
    # Seed default payer schemes (Cash, Aarogyasri, Teachers, Govt Employee, Private Insurance, TPA)
    _ensure_payer_schemes()
    # Heal existing rows from the old `bill_type='procedure'` label to the
    # current `day_care` value, so the central billing dashboard groups them
    # under the right type after the rename.
    try:
        from config.database import get_db as _get_db
        from sqlalchemy import text as _sql_text
        _db = next(_get_db())
        res = _db.execute(_sql_text(
            "UPDATE bills SET bill_type = 'day_care' WHERE bill_type = 'procedure'"
        ))
        if res.rowcount:
            print(f"Renamed {res.rowcount} legacy 'procedure' bills to 'day_care'")
        _db.commit()
        _db.close()
    except Exception as _e:
        print(f"Warning: could not rename legacy procedure bills: {_e}")
    # Seed face-sheet + case-sheet consent templates with placeholder content
    _ensure_admission_consent_templates()
    # Cleanup old audit logs based on retention config
    try:
        from app.services.audit_service import cleanup_old_logs, get_retention_days
        from config.database import get_db as _get_db
        _db = next(_get_db())
        retention = get_retention_days(_db)
        deleted = cleanup_old_logs(_db, retention)
        if deleted > 0:
            print(f"Cleaned up {deleted} old audit log entries (>{retention} days)")
        _db.close()
    except Exception:
        pass
    # Start real-time mirror backup
    locations = []
    try:
        from app.utils.config import start_mirror_backup, get_backup_locations
        locations = get_backup_locations()
        if locations:
            start_mirror_backup(interval_seconds=60)
            print(f"Mirror backup started — syncing every 60s to {len(locations)} location(s)")
        else:
            print("No backup locations configured — mirror backup not started")
    except Exception as e:
        print(f"Mirror backup note: {e}")
    # Start scheduled snapshot backup
    try:
        from app.utils.config import start_snapshot_backup, load_config as _load_cfg
        _cfg = _load_cfg()
        snap_interval = _cfg.get("snapshot_interval_minutes", 30)
        if locations:
            start_snapshot_backup(interval_minutes=snap_interval)
            print(f"Snapshot backup started — every {snap_interval} min")
    except Exception as e:
        print(f"Snapshot backup note: {e}")
    # Start Google Drive backup thread
    try:
        from app.utils.config import start_gdrive_backup
        start_gdrive_backup(interval_minutes=10)
        print("Google Drive backup thread started — checking every 10 min")
    except Exception as e:
        print(f"Google Drive backup note: {e}")
    # Inpatient daily charges auto-post (one doctor visit per admitted
    # patient per day at the admitting doctor's fee). Idempotent — manually
    # recorded visits supersede the auto-post.
    try:
        from app.services.inpatient_daily_charges import start_daily_charges_thread
        start_daily_charges_thread(check_interval_seconds=3600)
        print("Inpatient daily-charges thread started — hourly check")
    except Exception as e:
        print(f"Daily-charges note: {e}")
    try:
        from app.services.pharmacy_import_jobs import fail_interrupted_medicine_imports
        interrupted = fail_interrupted_medicine_imports()
        if interrupted:
            print(f"Marked {interrupted} interrupted medicine import(s) as failed")
    except Exception as e:
        print(f"Medicine import recovery note: {e}")


@app.on_event("startup")
async def startup_event():
    from app.utils.config import is_setup_complete

    # Schema bootstrap is unconditional. setup_complete only gates operational
    # seeds/backup threads — never column migrations.
    from app.services.db_repair import is_corruption_error, repair_database, repair_if_flagged
    repair_if_flagged()
    corrupt = False
    try:
        _run_schema_bootstrap()
    except Exception as e:
        if not is_corruption_error(e):
            raise
        corrupt = True
    if corrupt:
        # Outside the except block, so the traceback no longer holds a
        # connection to the file that is about to be replaced.
        try:
            repair_database()
        except Exception as e:
            raise RuntimeError(
                f"DATABASE FILE IS CORRUPT and could not be repaired automatically: {e}. "
                "Restarting or reinstalling will not fix it. Keep the data folder as it is "
                "(including the -wal file) and contact support."
            ) from e
        _run_schema_bootstrap()

    # Module catalog heal is also unconditional. Software Update upgrades
    # replace the .exe without writing install_seed.json; if we only seeded
    # modules inside the setup_complete gate, physiotherapy (and future
    # modules) never appeared in Module Management on upgraded installs.
    _ensure_modules()
    # Roles + physio permission catalog must land even when setup_complete is
    # briefly false after an in-place upgrade.
    _ensure_role_permissions()

    if is_setup_complete():
        _run_operational_startup()
    else:
        print(
            "Setup not complete — schema is up to date; "
            "first launch will apply install_seed.json via bootstrap_from_seed"
        )

    # Introduction site on its own port. ERP login stays on 3000 in development.
    try:
        from app.utils.website_server import erp_login_port, start_website_server
        start_website_server(erp_login_port())
    except Exception as e:
        print(f"Website note: {e}")

    # WhatsApp: fail sends a previous run left queued, then (if enabled) start
    # the status poller thread, which launches the sidecar in the background.
    # No sidecar I/O here so startup never waits on node.
    try:
        from config.database import SessionLocal
        from app.services import whatsapp_service
        _db = SessionLocal()
        try:
            whatsapp_service.on_startup(_db)
        finally:
            _db.close()
    except Exception as e:
        print(f"WhatsApp note: {e}")


@app.on_event("shutdown")
async def _stop_whatsapp_sidecar():
    try:
        from app.services import whatsapp_service
        whatsapp_service.on_shutdown()
    except Exception:
        pass


def _ensure_role_permissions():
    """Seed/update roles, module-permission catalog, and role permissions on every startup."""
    from config.database import SessionLocal
    from app.models.permissions import RoleModulePermission, ModulePermission
    from app.models.user import UserRole
    from app.services.db_seed import _seed_role_permissions, _seed_roles, _seed_module_permissions
    db = SessionLocal()
    try:
        # Ensure all system roles exist (heals pre-existing DBs that lack inpatient_admin etc.)
        _seed_roles(db, UserRole)
        # Ensure the module-permission catalog is fully populated
        _seed_module_permissions(db, ModulePermission)
        db.flush()
        # Always upsert role permissions (creates missing, updates existing)
        _seed_role_permissions(db, UserRole, RoleModulePermission)
        db.commit()
        print("Roles, module permissions, and role permissions synced")

        # Fix outpatient: make it toggleable (not always-on) for existing installs
        from app.models.system import SystemModule
        outpatient = db.query(SystemModule).filter(SystemModule.module_name == "outpatient").first()
        if outpatient and outpatient.is_always_enabled:
            outpatient.is_always_enabled = False
            db.commit()
            print("Updated outpatient module: now toggleable")
    except Exception as e:
        print(f"Warning: Could not seed role permissions: {e}")
        db.rollback()
    finally:
        db.close()


def _ensure_payer_schemes():
    """Seed default payer schemes per hospital, if missing. Idempotent."""
    from config.database import SessionLocal
    from app.models.inpatient import PayerScheme
    from app.models.hospital import Hospital
    defaults = [
        ("CASH",      "Cash",                          "cash"),
        ("PRIVATE",   "Private Insurance",             "private_insurance"),
        ("TPA",       "TPA (Third Party Administrator)", "tpa"),
        ("AAROGYASRI","Aarogyasri",                    "govt_scheme"),
        ("TEACHERS",  "Teachers' Health Scheme",       "govt_scheme"),
        ("EJHS",      "Employee Health Scheme",        "govt_scheme"),
    ]
    db = SessionLocal()
    try:
        hospitals = db.query(Hospital).all()
        for hospital in hospitals:
            for code, name, scheme_type in defaults:
                existing = db.query(PayerScheme).filter(
                    PayerScheme.hospital_id == hospital.id,
                    PayerScheme.code == code,
                ).first()
                if not existing:
                    db.add(PayerScheme(
                        hospital_id=hospital.id,
                        code=code, name=name, scheme_type=scheme_type,
                        active=True,
                    ))
        db.commit()
    except Exception as e:
        print(f"Warning: Could not seed payer schemes: {e}")
        db.rollback()
    finally:
        db.close()


_FACE_SHEET_PLACEHOLDER = """\
ADMISSION FORM — IDENTIFICATION

Patient: {{patient_name}}              Age / Sex: {{age}} / {{gender}}
Admission No: {{admission_number}}     Admission Date: {{admission_date}}
Ward / Room / Bed: {{ward}} / {{room}} / {{bed}}
Admitting Doctor: {{admitting_doctor}}
Referring Doctor: {{referring_doctor}}
Diagnosis on Admission: {{admission_reason}}

Responsible person (attendant):
Name: {{admitting_person_name}}
Relationship to patient: {{admitting_person_relationship}}
Address: {{admitting_person_address}}
Phone: {{admitting_person_phone}}
ID Proof type / number: {{admitting_person_id_proof}}

Declaration:
I confirm that the identification details above are correct to the best of
my knowledge and that I am the person responsible for this patient's stay
at the hospital.

Signature of patient / attendant: __________________   Date: __________
Signature of admitting officer:   __________________   Date: __________
"""

_CASE_SHEET_PLACEHOLDER = """\
CONSENT FORM — GENERAL CONSENT FOR TREATMENT

I, ______________________________________________ (patient / guardian),
admitted under Dr. ______________________________________ on
___________________ at this hospital, hereby acknowledge and declare:

 1. I have been informed in a language I understand about the patient's
    current condition, the proposed plan of care, the expected duration
    of admission, and the anticipated costs.

 2. I authorise the doctors, nurses, and other hospital staff to carry
    out such examinations, investigations, treatments, procedures, and
    administration of medicines/anaesthetics as they consider necessary
    during this admission.

 3. I understand that medicine is not an exact science and that no
    guarantee has been given to me regarding the outcome of treatment.
    Despite the best efforts of the treating team, complications may
    arise that are beyond anyone's control.

 4. I take responsibility for safekeeping of personal belongings,
    valuables, money, and electronic devices brought into the hospital.
    The hospital is not responsible for loss or damage to these items.

 5. I understand that the hospital follows infection-control, visiting,
    and safety protocols and I agree to abide by them.

 6. I agree to settle hospital dues as per the tariff communicated to
    me at the time of admission and as updated during the stay.

Patient signature: __________________________   Date: __________
Guardian signature (if patient is unable to sign): __________________________
Guardian relationship: __________________   ID proof: __________________
Witness signature: __________________________   Name: ________________
Counter-signed by admitting officer: __________________________
"""


def _ensure_admission_consent_templates():
    """Seed the admission-form and consent-form templates per hospital.
    Idempotent — only creates rows when matching consent_type is missing.
    Content is placeholder; admin updates via the existing templates UI."""
    from config.database import SessionLocal
    from app.models.inpatient import ConsentTemplate
    from app.models.hospital import Hospital
    # consent_type keys stay stable; template_name is the display label.
    defaults = [
        ("face_sheet", "Admission Form — Identification", _FACE_SHEET_PLACEHOLDER),
        ("case_sheet_declaration", "Consent Form — General Consent for Treatment", _CASE_SHEET_PLACEHOLDER),
    ]
    # Old display names → new (idempotent rename for upgrades)
    rename_map = {
        "face_sheet": {
            "Face Sheet — Admission Identification",
            "Face Sheet",
        },
        "case_sheet_declaration": {
            "Case Sheet — General Consent / Declaration",
            "Case Sheet — Declaration & General Consent for Treatment",
            "Case Sheet Declaration",
        },
    }
    db = SessionLocal()
    try:
        hospitals = db.query(Hospital).all()
        for hospital in hospitals:
            for ctype, name, content in defaults:
                existing = db.query(ConsentTemplate).filter(
                    ConsentTemplate.hospital_id == hospital.id,
                    ConsentTemplate.consent_type == ctype,
                ).first()
                if not existing:
                    db.add(ConsentTemplate(
                        hospital_id=hospital.id,
                        consent_type=ctype,
                        template_name=name,
                        content=content,
                        language="english",
                        is_active=True,
                    ))
                else:
                    if existing.template_name in rename_map.get(ctype, set()):
                        existing.template_name = name
                    # Upgrade stock title lines when admin has not customized body
                    if ctype == "face_sheet" and existing.content and existing.content.lstrip().startswith(
                        "FACE SHEET — ADMISSION IDENTIFICATION"
                    ):
                        existing.content = content
                    elif ctype == "case_sheet_declaration" and existing.content and existing.content.lstrip().startswith(
                        "CASE SHEET — DECLARATION"
                    ):
                        existing.content = content
                    elif ctype == "face_sheet" and existing.content and "Name: ____________________________________________" in existing.content:
                        # Upgrade legacy face-sheet attendant block to tokenized fields.
                        existing.content = content
                    elif existing.content and "[PLACEHOLDER CONTENT" in existing.content:
                        # One-shot cleanup of the bracketed placeholder banner
                        # left over from previous seeds. Preserves any edits the
                        # admin made to the rest of the template.
                        import re as _re
                        existing.content = _re.sub(
                            r"\[PLACEHOLDER CONTENT[^\]]*\]\s*\n?",
                            "",
                            existing.content,
                        )
        db.commit()
    except Exception as e:
        print(f"Warning: Could not seed admission consent templates: {e}")
        db.rollback()
    finally:
        db.close()


def _ensure_modules():
    """Ensure system_modules rows exist; on post-upgrade flag, sync with license."""
    from app.services.system_modules import heal_system_modules
    heal_system_modules()


@app.get("/")
async def root():
    # Home URL is the hospital app. The introduction site is hosted separately.
    frontend_index = os.path.join(get_frontend_dir(), "index.html")
    if os.path.isfile(frontend_index):
        return FileResponse(frontend_index)
    return {"message": "KT HEALTH ERP API is running"}

@app.get("/health")
async def health_check():
    return {"status": "healthy", "version": "1.0.0"}

@app.get("/profile")
async def get_user_profile(current_user: User = Depends(get_current_user)):
    return {
        "id": current_user.id,
        "user_id": current_user.user_id,
        "username": current_user.username,
        "email": current_user.email,
        "full_name": f"{current_user.first_name} {current_user.last_name}",
        "role": current_user.role.name,
        "roles": current_user.role_names,
        "hospital_id": current_user.hospital_id,
        "is_active": current_user.is_active,
        "must_change_password": bool(getattr(current_user, "must_change_password", False)),
    }

# Include routers
app.include_router(auth.router, prefix="/api/auth", tags=["Authentication"])
app.include_router(patients.router, prefix="/api/patients", tags=["Patients"])
app.include_router(admin.router, prefix="/api/admin", tags=["Administration"])
app.include_router(system.router, prefix="/api/system", tags=["System"])
app.include_router(module_admin.router, prefix="/api/modules", tags=["Module Administration"])
app.include_router(hospital_admin.router, prefix="/api/hospital", tags=["Hospital Administration"])
app.include_router(expenses.router, prefix="/api/hospital", tags=["Front desk expenses"])
app.include_router(certificates.router, prefix="/api/certificates", tags=["Certificates"])
from app.routes import billing_audit_reports as _billing_audit_reports  # noqa: E402
app.include_router(_billing_audit_reports.router, prefix="/api/hospital", tags=["Billing audit reports"])
from app.routes import billing_finance_reports as _billing_finance_reports  # noqa: E402
app.include_router(_billing_finance_reports.router, prefix="/api/hospital", tags=["Billing finance reports"])
from app.routes import insurance_receivables as _insurance_receivables  # noqa: E402
app.include_router(_insurance_receivables.router, prefix="/api/hospital", tags=["Insurance receivables"])
app.include_router(onboarding.router, prefix="/api/onboarding", tags=["Hospital Onboarding"])
app.include_router(appointments.router, prefix="/api/appointments", tags=["Appointments"])
app.include_router(consultations.router, prefix="/api/consultations", tags=["Consultations"])
app.include_router(prescriptions.router, prefix="/api/prescriptions", tags=["Prescriptions"])
app.include_router(prescriptions_simple.router, prefix="/api/prescriptions-simple", tags=["Simple Prescriptions"])
app.include_router(medicines.router, prefix="/api/medicines", tags=["Medicines"])
app.include_router(doctor_availability.router, prefix="/api/doctor-availability", tags=["Doctor Availability"])
app.include_router(lab.router, prefix="/api/lab", tags=["Laboratory"])
app.include_router(pharmacy.router, prefix="/api/pharmacy", tags=["Pharmacy"])
from app.routes import pharmacy_packages as _pharmacy_packages  # noqa: E402
app.include_router(_pharmacy_packages.router, prefix="/api/pharmacy", tags=["Pharmacy packages"])
from app.routes import pharmacy_reports_ext as _pharmacy_reports_ext  # noqa: E402
app.include_router(_pharmacy_reports_ext.router, prefix="/api/pharmacy", tags=["Pharmacy reports"])
from app.routes import pharmacy_item_insights as _pharmacy_item_insights  # noqa: E402
app.include_router(_pharmacy_item_insights.router, prefix="/api/pharmacy", tags=["Pharmacy item insights"])
from app.routes import pharmacy_inventory_reports as _pharmacy_inventory_reports  # noqa: E402
app.include_router(_pharmacy_inventory_reports.router, prefix="/api/pharmacy", tags=["Pharmacy inventory reports"])
# Additional module routers will be added as they are implemented
# app.include_router(billing.router, prefix="/api/billing", tags=["Billing"])
app.include_router(ehr.router, prefix="/api/ehr", tags=["EHR"])
app.include_router(license.router, prefix="/api/license", tags=["License"])
app.include_router(backup.router, prefix="/api/backup", tags=["Backup"])
app.include_router(referrals.router, prefix="/api/referrals", tags=["Referrals"])
app.include_router(audit.router, prefix="/api/audit", tags=["Audit Logs"])
# app.include_router(outpatient.router, prefix="/api/outpatient", tags=["Outpatient"])
app.include_router(inpatient.router, prefix="/api/inpatient", tags=["Inpatient"])
app.include_router(canteen.router, prefix="/api/canteen", tags=["Canteen"])
app.include_router(physiotherapy.router, prefix="/api/physiotherapy", tags=["Physiotherapy"])
app.include_router(whatsapp.router, prefix="/api/whatsapp", tags=["WhatsApp"])
app.include_router(art.router, prefix="/api/art", tags=["Fertility ART"])
app.include_router(catch_up.router, prefix="/api/admin/catch-up", tags=["Catch-up Bills"])
app.include_router(outpatient_procedures.router, prefix="/api/outpatient", tags=["Outpatient Procedures"])
from app.routes import admin_override_inpatient as _ao_inpatient  # noqa: E402
from app.routes import admin_override_lab as _ao_lab  # noqa: E402
from app.routes import admin_override_billing as _ao_billing  # noqa: E402
app.include_router(_ao_inpatient.router, prefix="/api/admin-override/inpatient", tags=["Admin overrides"])
from app.routes import admin_override_inpatient_finance as _ao_inpatient_fin  # noqa: E402
app.include_router(_ao_inpatient_fin.router, prefix="/api/admin-override/inpatient", tags=["Admin overrides"])
app.include_router(_ao_lab.router, prefix="/api/admin-override/lab", tags=["Admin overrides"])
app.include_router(_ao_billing.router, prefix="/api/admin-override/billing", tags=["Admin overrides"])

# Serve uploaded files
_uploads_dir = get_uploads_dir()
os.makedirs(_uploads_dir, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=_uploads_dir), name="uploads")

# Serve React frontend build (for bundled mode or when build exists)
_frontend_dir = get_frontend_dir()
if os.path.isdir(_frontend_dir):
    # Mount static assets (JS/CSS/images)
    _static_dir = os.path.join(_frontend_dir, "static")
    if os.path.isdir(_static_dir):
        app.mount("/static", StaticFiles(directory=_static_dir), name="frontend_static")

    # SPA catch-all: serve index.html for non-API routes.
    # Registered for every method so a missing API path returns 404 instead of
    # 405 from a GET-only catch-all (Starlette matches the path before the handler runs).
    @app.api_route(
        "/{full_path:path}",
        methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    )
    async def serve_spa(request: Request, full_path: str):
        if full_path.startswith("api/") or full_path.startswith("uploads/"):
            raise HTTPException(status_code=404, detail="Not found")

        # Try to serve the exact file first (e.g., favicon.ico, manifest.json)
        file_path = os.path.join(_frontend_dir, full_path)
        if full_path and os.path.isfile(file_path):
            return FileResponse(file_path)

        # Otherwise serve index.html for SPA routing
        index_path = os.path.join(_frontend_dir, "index.html")
        if os.path.isfile(index_path):
            return FileResponse(index_path)
        raise HTTPException(status_code=404)

if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
        reload_dirs=["./"]
    )