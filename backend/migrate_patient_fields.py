#!/usr/bin/env python3
"""
Migration: Add new columns to existing tables.
Safe to run multiple times — skips columns that already exist.
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config.database import engine

NEW_COLUMNS = [
    ("vital_signs", "consciousness", "VARCHAR(20)"),
    ("vital_signs", "on_supplemental_o2", "BOOLEAN"),
    ("vital_signs", "news2_score", "INTEGER"),
    ("vital_signs", "news2_risk", "VARCHAR(20)"),
    ("patients", "marital_status", "VARCHAR(20)"),
    ("patients", "abha_id", "VARCHAR(30)"),
    ("patients", "aadhaar_number", "VARCHAR(12)"),
    ("patients", "email", "VARCHAR(100)"),
    ("patients", "emergency_contact_name", "VARCHAR(100)"),
    ("patients", "emergency_contact_relation", "VARCHAR(50)"),
    ("patients", "address_line1", "VARCHAR(255)"),
    ("patients", "address_line2", "VARCHAR(255)"),
    ("patients", "village", "VARCHAR(100)"),
    ("patients", "mandal", "VARCHAR(100)"),
    ("patients", "district", "VARCHAR(100)"),
    ("appointments", "registration_fee", "FLOAT DEFAULT 0.0"),
    ("consultations", "appointment_id", "INTEGER REFERENCES appointments(id)"),
    ("patients", "age", "INTEGER"),
    ("patients", "age_months", "INTEGER"),
    ("patients", "age_days", "INTEGER"),
    ("lab_test_parameters", "method", "VARCHAR(200)"),
    ("lab_test_parameters", "section", "VARCHAR(200)"),
    ("patient_lab_orders", "package_id", "INTEGER REFERENCES lab_test_packages(id)"),
    ("patient_lab_orders", "package_booking_id", "VARCHAR(50)"),
    ("patients", "referred_by", "VARCHAR(100)"),
    ("appointments", "referred_by", "VARCHAR(100)"),
    ("payments", "payment_method_name", "VARCHAR(50) DEFAULT 'cash'"),
    ("patient_lab_orders", "sample_id", "VARCHAR(50)"),
    ("lab_test_parameters", "reference_ranges", "JSON"),
    ("lab_test_parameters", "abnormal_values", "JSON"),
    ("lab_test_parameters", "normal_value", "VARCHAR(100)"),
    ("patient_lab_orders", "referred_by", "VARCHAR(100)"),
    ("lab_test_parameters", "reference_min_child", "FLOAT"),
    ("lab_test_parameters", "reference_max_child", "FLOAT"),
    ("lab_test_parameters", "notes", "VARCHAR(500)"),
    ("licenses", "seller_info", "JSON"),
    ("licenses", "support_info", "JSON"),
    ("appointments", "bill_cancelled_reason", "TEXT"),
    ("appointments", "bill_cancelled_by", "INTEGER REFERENCES users(id)"),
    ("appointments", "bill_cancelled_at", "DATETIME"),
    ("patient_lab_orders", "bill_cancelled_reason", "TEXT"),
    ("patient_lab_orders", "bill_cancelled_by", "INTEGER REFERENCES users(id)"),
    ("patient_lab_orders", "bill_cancelled_at", "DATETIME"),
    ("licenses", "gdrive_config", "JSON"),
    ("licenses", "customer_id", "VARCHAR(20)"),
    ("payments", "insurance_provider", "VARCHAR(200)"),
    ("payments", "policy_number", "VARCHAR(100)"),
    ("payments", "claim_reference", "VARCHAR(100)"),
    ("payments", "parent_payment_id", "INTEGER REFERENCES payments(id)"),
    ("payments", "reversed_by_id", "INTEGER REFERENCES users(id)"),
    ("payments", "reversed_at", "DATETIME"),
    ("payments", "reversal_reason", "TEXT"),
    ("bills", "parent_bill_id", "INTEGER REFERENCES bills(id)"),
    ("bills", "referred_by", "VARCHAR(100)"),
    ("prescriptions", "admission_id", "INTEGER"),
    ("prescriptions_simple", "admission_id", "INTEGER"),
    ("prescriptions_simple", "appointment_id", "INTEGER REFERENCES appointments(id)"),
    ("prescriptions_simple", "pharmacy_prescription_id", "INTEGER REFERENCES prescriptions(id)"),
    ("admissions", "insurance_provider", "VARCHAR(200)"),
    ("admissions", "policy_number", "VARCHAR(100)"),
    ("admissions", "claim_reference", "VARCHAR(100)"),
    ("admissions", "claim_status", "VARCHAR(20) DEFAULT 'none'"),
    ("admissions", "claim_amount", "FLOAT"),
    ("admissions", "claim_submitted_at", "DATETIME"),
    ("admissions", "claim_notes", "TEXT"),
    ("patient_lab_orders", "admission_id", "INTEGER REFERENCES admissions(id)"),
    ("admissions", "bed_id", "INTEGER REFERENCES beds(id)"),
    # MAR scheduling on prescription_items (Phase 1 — Inpatient expansion)
    ("prescription_items", "frequency", "VARCHAR(50)"),
    ("prescription_items", "schedule_times", "JSON"),
    ("prescription_items", "duration_days", "INTEGER"),
    ("prescription_items", "route", "VARCHAR(30)"),
    ("prescription_items", "is_prn", "BOOLEAN DEFAULT 0"),
    # Phase 2 — Billing & financial maturity
    ("bills", "bill_subtype", "VARCHAR(20) DEFAULT 'final'"),
    ("patient_visits", "bill_id", "INTEGER REFERENCES bills(id)"),
    ("ot_schedules", "surgeon_fee", "FLOAT DEFAULT 0.0"),
    ("ot_schedules", "anaesthetist_fee", "FLOAT DEFAULT 0.0"),
    ("ot_schedules", "ot_room_charge", "FLOAT DEFAULT 0.0"),
    ("ot_schedules", "equipment_charge", "FLOAT DEFAULT 0.0"),
    ("ot_schedules", "consumables_charge", "FLOAT DEFAULT 0.0"),
    ("ot_schedules", "other_charges", "FLOAT DEFAULT 0.0"),
    ("ot_schedules", "billed", "BOOLEAN DEFAULT 0"),
    ("ot_schedules", "bill_id", "INTEGER REFERENCES bills(id)"),
    ("prescriptions", "inpatient_bill_id", "INTEGER REFERENCES bills(id)"),
    ("prescriptions", "pharmacy_sale_id", "INTEGER REFERENCES pharmacy_sales(id)"),
    ("pharmacy_sales", "admission_id", "INTEGER REFERENCES admissions(id)"),
    ("pharmacy_sales", "billing_mode", "VARCHAR(30) DEFAULT 'cash_at_pharmacy'"),
    ("pharmacy_sales", "inpatient_bill_id", "INTEGER REFERENCES bills(id)"),
    ("patient_lab_orders", "inpatient_bill_id", "INTEGER REFERENCES bills(id)"),
    # Outpatient lab bill grouping — shared across all orders on the same
    # combined bill so the Billing dashboard can render one row per bill
    # instead of one row per test.
    ("patient_lab_orders", "lab_bill_group_id", "VARCHAR(64)"),
    ("patient_lab_orders", "lab_bill_number", "VARCHAR(64)"),
    # Clinical cancellation metadata (separate from bill cancellation).
    ("patient_lab_orders", "cancelled_reason", "TEXT"),
    ("patient_lab_orders", "cancelled_by", "INTEGER REFERENCES users(id)"),
    ("patient_lab_orders", "cancelled_at", "DATETIME"),
    # Phase 3 — no new columns on existing tables; new tables created via create_all
    # Phase 4 — compliance & quality
    ("admissions", "is_readmission", "BOOLEAN DEFAULT 0"),
    ("admissions", "previous_admission_id", "INTEGER REFERENCES admissions(id)"),
    ("admissions", "days_since_last_discharge", "INTEGER"),
    ("discharge_records", "cause_of_death", "TEXT"),
    ("discharge_records", "time_of_death", "DATETIME"),
    ("discharge_records", "death_certificate_number", "VARCHAR(100)"),
    ("discharge_records", "mlc_required", "BOOLEAN DEFAULT 0"),
    ("discharge_records", "mlc_number", "VARCHAR(100)"),
    ("discharge_records", "autopsy_done", "BOOLEAN DEFAULT 0"),
    ("discharge_records", "autopsy_findings", "TEXT"),
    ("discharge_records", "body_handed_over_to", "VARCHAR(200)"),
    ("discharge_records", "body_handover_relationship", "VARCHAR(100)"),
    ("discharge_records", "body_handover_time", "DATETIME"),
    ("discharge_records", "body_handover_id_proof", "VARCHAR(200)"),
    # ICU add-ons: critical lab thresholds
    ("lab_test_parameters", "critical_low", "FLOAT"),
    ("lab_test_parameters", "critical_high", "FLOAT"),
    # Procedure catalog refactor (rate management)
    ("ot_schedules", "procedure_id", "INTEGER REFERENCES procedures(id)"),
    ("ot_schedules", "procedure_charge", "FLOAT DEFAULT 0.0"),
    # Sample type grouping for lab tests
    ("lab_tests", "sample_type_id", "INTEGER REFERENCES sample_types(id)"),
    # Daily auto-post tracking on patient visits (idempotency for nightly job)
    ("patient_visits", "auto_posted", "BOOLEAN DEFAULT 0"),
    # Room-rate snapshots per stay segment — eliminates the bug where a
    # mid-stay room change re-rates the entire stay at the latest rate.
    ("admissions", "initial_room_charge_per_day", "FLOAT"),
    ("bed_transfer_history", "from_room_charge_per_day", "FLOAT"),
    ("bed_transfer_history", "to_room_charge_per_day", "FLOAT"),
    # Medicine safety flags — narcotic + high-alert. Used by MAR safety wraps.
    ("medicines", "is_narcotic", "BOOLEAN DEFAULT 0"),
    ("medicines", "is_high_alert", "BOOLEAN DEFAULT 0"),
    # Doctor ward-round checklist on PatientVisit
    ("patient_visits", "vitals_reviewed", "BOOLEAN DEFAULT 0"),
    ("patient_visits", "labs_reviewed", "BOOLEAN DEFAULT 0"),
    ("patient_visits", "pain_assessed", "BOOLEAN DEFAULT 0"),
    ("patient_visits", "mobility_checked", "BOOLEAN DEFAULT 0"),
    ("patient_visits", "plan_for_today", "TEXT"),
    ("patient_visits", "family_updated", "BOOLEAN DEFAULT 0"),
    # Force-change-password flag (Installer Phase 1 — security baseline)
    ("users", "must_change_password", "BOOLEAN DEFAULT 0"),
    # Sign-in lockout + super admin's unlock password
    ("users", "failed_login_count", "INTEGER DEFAULT 0"),
    ("users", "locked_until", "DATETIME"),
    ("users", "unlock_password_hash", "VARCHAR(255)"),
    # B7 — Emergency / casualty workflow
    ("admissions", "triage_level", "INTEGER"),
    ("admissions", "chief_complaint", "TEXT"),
    ("admissions", "arrival_mode", "VARCHAR(20)"),
    ("admissions", "ambulance_details", "TEXT"),
    ("admissions", "is_mlc", "BOOLEAN DEFAULT 0"),
    ("admissions", "mlc_number", "VARCHAR(50)"),
    ("admissions", "mlc_type", "VARCHAR(30)"),
    ("admissions", "police_station_informed", "VARCHAR(200)"),
    ("admissions", "mlc_informed_at", "DATETIME"),
    ("patients", "registration_complete", "BOOLEAN DEFAULT 1"),
    # B7.6 — Observation cases
    ("admissions", "is_observation", "BOOLEAN DEFAULT 0"),
    # B7.7 — Deposit waiver
    ("discharge_records", "take_home_medications", "JSON"),
    ("admissions", "deposit_waived", "BOOLEAN DEFAULT 0"),
    ("admissions", "deposit_waiver_reason", "TEXT"),
    ("admissions", "deposit_waived_by_id", "INTEGER REFERENCES users(id)"),
    ("admissions", "deposit_waived_at", "DATETIME"),
    # MRN — human-readable patient identifier (PREFIX-YYYY-NNNNN)
    ("patients", "mrn", "VARCHAR(32)"),
    ("hospitals", "mrn_prefix", "VARCHAR(8)"),
    # B1 — Payer scheme on admission
    ("admissions", "payer_scheme_id", "INTEGER REFERENCES payer_schemes(id)"),
    ("admissions", "payer_type", "VARCHAR(30)"),
    ("admissions", "scheme_member_id", "VARCHAR(100)"),
    ("admissions", "scheme_approval_status", "VARCHAR(20) DEFAULT 'none'"),
    ("admissions", "scheme_approval_ref", "VARCHAR(100)"),
    ("admissions", "scheme_approval_amount", "FLOAT"),
    # B3 — Referring doctor + accept handshake. acceptance_status defaults to
    # 'accepted' so any pre-existing admissions remain editable.
    ("admissions", "referring_doctor_id", "INTEGER REFERENCES users(id)"),
    ("admissions", "referring_external_name", "VARCHAR(200)"),
    ("admissions", "acceptance_status", "VARCHAR(20) DEFAULT 'accepted'"),
    ("admissions", "accepted_by_doctor_id", "INTEGER REFERENCES users(id)"),
    ("admissions", "accepted_at", "DATETIME"),
    ("admissions", "rejection_reason", "TEXT"),
    # Person admitting / accompanying patient (face sheet)
    ("admissions", "admitting_person_name", "VARCHAR(200)"),
    ("admissions", "admitting_person_relationship", "VARCHAR(100)"),
    ("admissions", "admitting_person_address", "TEXT"),
    ("admissions", "admitting_person_phone", "VARCHAR(20)"),
    ("admissions", "admitting_person_id_proof", "VARCHAR(200)"),
    # B4 — Duty-doctor visit rate (separate from consultant per-visit fee)
    ("inpatient_rate_configs", "duty_visit_rate", "NUMERIC(10, 2) DEFAULT 0.00"),
    # Room-level ward assignment and per-room nursing charge
    ("room_management", "ward", "VARCHAR(100)"),
    ("room_management", "nursing_charge_per_visit", "NUMERIC(10, 2) DEFAULT 0.00"),
    # Expanded room metadata: infection-control flag and gender policy
    ("room_management", "is_isolation", "BOOLEAN DEFAULT 0"),
    ("room_management", "gender_policy", "VARCHAR(10) DEFAULT 'mixed'"),
    # Sequential document number printed on face-sheet / case-sheet PDFs
    ("consents", "doc_number", "VARCHAR(50)"),
    # Granular lab-test inclusion inside a Surgery Package: when mode='selected'
    # only the LabTest IDs in included_lab_test_ids are covered, the rest bill.
    ("surgery_packages", "lab_coverage_mode", "VARCHAR(20) DEFAULT 'all'"),
    ("surgery_packages", "included_lab_test_ids", "TEXT"),
    # Outpatient token lifecycle — skip/recall/priority-boost queue management
    ("appointments", "token_status", "VARCHAR(20)"),
    ("appointments", "token_called_at", "DATETIME"),
    ("appointments", "token_skipped_at", "DATETIME"),
    ("appointments", "token_recalled_at", "DATETIME"),
    ("appointments", "priority_boost", "INTEGER DEFAULT 0"),
    # Availability override — receptionist/admin force-book outside doctor schedule
    ("appointments", "override_availability", "BOOLEAN DEFAULT 0"),
    ("appointments", "override_reason", "TEXT"),
    # Pharmacy hardening (P1.3): stop older back-dated purchases from clobbering
    # the medicine master price; only entries newer than this date win.
    ("medicines", "last_purchase_date", "DATE"),
    # Pharmacy: confirmed purchases can be revoked (proportional reversal of
    # the un-sold portion). Confirmed/draft/revoked/revoked_partial are the
    # possible statuses going forward.
    ("pharmacy_purchases", "revoked_by", "INTEGER REFERENCES users(id)"),
    ("pharmacy_purchases", "revoked_at", "DATETIME"),
    ("pharmacy_purchases", "revoke_reason", "TEXT"),
    ("pharmacy_purchases", "edited_by", "INTEGER REFERENCES users(id)"),
    ("pharmacy_purchases", "edited_at", "DATETIME"),
    ("pharmacy_purchases", "edit_reason", "TEXT"),
    # P2.1: snapshot HSN tax breakdown onto line items so historical reports
    # are stable even when the HSN master rates change later.
    ("pharmacy_sale_items", "sgst_pct", "FLOAT DEFAULT 0.0"),
    ("pharmacy_sale_items", "cgst_pct", "FLOAT DEFAULT 0.0"),
    ("pharmacy_sale_items", "igst_pct", "FLOAT DEFAULT 0.0"),
    # Per-sale rate override at the POS (admin roles only).
    ("pharmacy_sale_items", "rate_overridden", "BOOLEAN DEFAULT 0"),
    ("pharmacy_sale_items", "original_strip_rate", "FLOAT"),
    ("pharmacy_sale_items", "override_strip_rate", "FLOAT"),
    ("pharmacy_sale_items", "rate_overridden_by_id", "INTEGER REFERENCES users(id)"),
    ("pharmacy_sale_items", "rate_override_reason", "VARCHAR(300)"),
    ("pharmacy_sale_items", "rate_override_requested_by_id", "INTEGER REFERENCES users(id)"),
    ("pharmacy_purchase_items", "sgst_pct", "FLOAT DEFAULT 0.0"),
    ("pharmacy_purchase_items", "cgst_pct", "FLOAT DEFAULT 0.0"),
    ("pharmacy_purchase_items", "igst_pct", "FLOAT DEFAULT 0.0"),
    ("pharmacy_purchases", "tax_mode", "VARCHAR(20) DEFAULT 'exclusive'"),
    ("pharmacy_purchases", "bill_discount_amount", "FLOAT DEFAULT 0.0"),
    ("pharmacy_purchases", "bill_discount_pct", "FLOAT DEFAULT 0.0"),
    # Supplier GST treatment snapshot: intra | inter | none (NULL = intra)
    ("pharmacy_purchases", "gst_treatment", "VARCHAR(10)"),
    ("pharmacy_sales", "tax_mode", "VARCHAR(20) DEFAULT 'exclusive'"),
    ("pharmacy_sales", "bill_discount_amount", "FLOAT DEFAULT 0.0"),
    # Phase 3 pharmacy settings — per-hospital void window + tax-on-free toggle.
    ("hospitals", "pharmacy_void_window_days", "INTEGER DEFAULT 0"),
    ("hospitals", "pharmacy_tax_on_free", "BOOLEAN DEFAULT 0"),
    # Pharmacy P0 #1 — Rx cancellation + bill reversal.
    # Prescription cancel metadata: who/when/why so we can audit and emit
    # credit-notes against bills that already shipped to the patient.
    ("prescriptions", "cancelled_at", "DATETIME"),
    ("prescriptions", "cancelled_by_id", "INTEGER REFERENCES users(id)"),
    ("prescriptions", "cancel_reason", "TEXT"),
    # Source ref on bill items so a cancel can find and reverse the exact
    # line(s) without name-matching. Backfilled forward-only for new bills.
    ("bill_items", "source_ref_type", "VARCHAR(50)"),
    ("bill_items", "source_ref_id", "INTEGER"),
    # Admission draft / cancel workflow
    ("admissions", "cancelled_at", "DATETIME"),
    ("admissions", "cancelled_by_id", "INTEGER REFERENCES users(id)"),
    ("admissions", "cancellation_reason", "TEXT"),
    # Discharge summary — extended clinical sections (Yashoda-style template)
    ("admission_discharge_summaries", "chief_complaint", "TEXT"),
    ("admission_discharge_summaries", "family_history", "TEXT"),
    ("admission_discharge_summaries", "physical_examination_notes", "TEXT"),
    ("admission_discharge_summaries", "include_admission_vitals", "BOOLEAN DEFAULT 1"),
    ("admission_discharge_summaries", "emergency_instructions", "TEXT"),
    ("admission_discharge_summaries", "custom_fields", "TEXT"),
    # Admin catch-up: historical IP stays reconstructed without live bed claim
    ("admissions", "is_catch_up", "BOOLEAN DEFAULT 0"),
    # Doctor IP visit billing mode: per_day (default) | per_visit
    ("users", "inpatient_fee_charge_mode", "VARCHAR(20) DEFAULT 'per_day'"),
    # Historical pharmacy sales import — False skips stock restore on void/edit
    ("pharmacy_sales", "stock_affected", "BOOLEAN DEFAULT 1"),
    # Reuse purchase mapping presets for medicines / sales imports
    ("pharmacy_purchase_import_mappings", "import_kind", "VARCHAR(30) DEFAULT 'purchases'"),
    # Billing hub / GST audit
    ("hospitals", "gstin", "VARCHAR(20)"),
    ("hospitals", "gst_state_code", "VARCHAR(2)"),
    ("patients", "gstin", "VARCHAR(20)"),
    ("bills", "customer_gstin", "VARCHAR(20)"),
    ("bill_items", "hsn_sac", "VARCHAR(20)"),
    ("bill_items", "tax_category", "VARCHAR(20)"),
    ("bill_items", "sgst_pct", "FLOAT DEFAULT 0.0"),
    ("bill_items", "cgst_pct", "FLOAT DEFAULT 0.0"),
    ("bill_items", "igst_pct", "FLOAT DEFAULT 0.0"),
    ("bill_items", "sgst_amount", "FLOAT DEFAULT 0.0"),
    ("bill_items", "cgst_amount", "FLOAT DEFAULT 0.0"),
    ("bill_items", "igst_amount", "FLOAT DEFAULT 0.0"),
    ("pharmacy_sales", "customer_gstin", "VARCHAR(20)"),
    # Barcode labels — lab samples + pharmacy batch labels
    ("patients", "mrn_ean13", "VARCHAR(13)"),
    ("patient_lab_orders", "sample_ean13", "VARCHAR(13)"),
    ("hospitals", "favicon_url", "VARCHAR(255)"),
    ("hospitals", "app_logo_url", "VARCHAR(255)"),
    # Link BillSplit → Payment when Mark Received posts cash to the bill
    ("bill_splits", "payment_id", "INTEGER REFERENCES payments(id)"),
    # Payer share locked onto an admission final bill
    ("bills", "payer_share_amount", "FLOAT"),
    ("bills", "payer_approval_status", "VARCHAR(20)"),
    ("bills", "payer_approval_ref", "VARCHAR(100)"),
    # Referral payout rates (percent of bill value), by service
    ("referrals", "op_commission_pct", "FLOAT DEFAULT 0"),
    ("referrals", "lab_commission_pct", "FLOAT DEFAULT 0"),
    ("referrals", "ip_commission_pct", "FLOAT DEFAULT 0"),
    ("referrals", "pharmacy_commission_pct", "FLOAT DEFAULT 0"),
    # Lab rate cards (A/B) and third-party fulfillment
    ("lab_tests", "default_fulfillment", "VARCHAR(20) DEFAULT 'in_house'"),
    ("lab_tests", "default_partner_id", "INTEGER REFERENCES lab_partners(id)"),
    ("lab_tests", "default_partner_cost", "FLOAT"),
    ("patient_lab_orders", "rate_card_id", "INTEGER REFERENCES lab_rate_cards(id)"),
    ("patient_lab_orders", "fulfillment", "VARCHAR(20) DEFAULT 'in_house'"),
    ("patient_lab_orders", "partner_id", "INTEGER REFERENCES lab_partners(id)"),
    ("patient_lab_orders", "partner_cost", "FLOAT"),
    ("patient_lab_orders", "partner_status", "VARCHAR(30)"),
    ("patient_lab_orders", "partner_reference", "VARCHAR(100)"),
    ("patient_lab_orders", "bill_to", "VARCHAR(20) DEFAULT 'patient'"),
    ("patient_lab_orders", "partner_settlement_status", "VARCHAR(20)"),
    ("patient_lab_orders", "partner_invoice_ref", "VARCHAR(100)"),
    ("patient_lab_orders", "partner_settled_at", "DATETIME"),
    ("admission_discharge_summaries", "dama_medical_advice", "TEXT"),
    ("admission_discharge_summaries", "dama_risks_explained", "TEXT"),
    ("admission_discharge_summaries", "dama_advice_acknowledged", "BOOLEAN DEFAULT 0"),
    ("admission_discharge_summaries", "dama_absolves_acknowledged", "BOOLEAN DEFAULT 0"),
    ("admission_discharge_summaries", "time_of_death", "DATETIME"),
    ("admission_discharge_summaries", "cause_of_death", "TEXT"),
    ("admission_discharge_summaries", "transfer_facility", "VARCHAR(200)"),
    ("admission_discharge_summaries", "transfer_reason", "TEXT"),
    ("admission_discharge_summaries", "transfer_contact", "VARCHAR(200)"),
    # Front-desk expenses saved before categories were a hospital list
    ("front_desk_expenses", "category_id", "INTEGER REFERENCES front_desk_expense_categories(id)"),
    # Partial payments: running total collected via service_payments.
    # NULL = row predates the ledger; collection derives from payment_status.
    ("appointments", "amount_paid", "FLOAT"),
    ("patient_lab_orders", "amount_paid", "FLOAT"),
    # Share of a reception bill discount allocated to this order (NULL = none)
    ("patient_lab_orders", "discount_amount", "FLOAT"),
    ("pharmacy_sales", "amount_paid", "FLOAT"),
    ("canteen_sales", "amount_paid", "FLOAT"),
    # WhatsApp failover: which linked number sent the message
    ("whatsapp_message_log", "sent_via", "VARCHAR(20)"),
    # Optional prescriber directions for the nurse giving an inpatient dose.
    ("prescription_items", "nurse_note", "TEXT"),
    # Heading row chosen for a background medicine import (column names line).
    ("pharmacy_import_jobs", "header_row", "INTEGER"),
]

# B6 — body release table is created via create_all on startup; no column adds.


def _migrate_appointments_time_nullable(conn):
    """Allow appointments without a scheduled time (SQLite table rebuild)."""
    from sqlalchemy import text

    rows = conn.execute(text("PRAGMA table_info(appointments)")).fetchall()
    time_col = next((r for r in rows if r[1] == "appointment_time"), None)
    if not time_col or time_col[3] == 0:
        print("  appointments.appointment_time already nullable")
        return

    print("  Migrating appointments.appointment_time to nullable...")
    colnames = [r[1] for r in rows]
    cols_csv = ", ".join(colnames)

    conn.execute(text("PRAGMA foreign_keys=OFF"))
    conn.execute(text("""
        CREATE TABLE appointments_new (
            id INTEGER NOT NULL PRIMARY KEY,
            appointment_number VARCHAR(50) NOT NULL UNIQUE,
            patient_id INTEGER NOT NULL REFERENCES patients(id),
            doctor_id INTEGER NOT NULL REFERENCES users(id),
            appointment_date DATETIME NOT NULL,
            appointment_time TIME,
            duration_minutes INTEGER,
            appointment_type VARCHAR(20),
            reason TEXT,
            status VARCHAR(20),
            priority VARCHAR(10),
            notes TEXT,
            booking_source VARCHAR(20),
            booked_by_id INTEGER REFERENCES users(id),
            confirmed_at DATETIME,
            checked_in_at DATETIME,
            consultation_started_at DATETIME,
            consultation_ended_at DATETIME,
            checked_out_at DATETIME,
            token_number INTEGER,
            queue_position INTEGER,
            cancellation_reason TEXT,
            rescheduled_from_id INTEGER REFERENCES appointments(id),
            consultation_fee FLOAT,
            registration_fee FLOAT,
            payment_status VARCHAR(20),
            payment_method VARCHAR(50),
            payment_date DATETIME,
            payment_notes TEXT,
            discount_amount FLOAT,
            final_amount FLOAT,
            referred_by VARCHAR(100),
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME,
            bill_cancelled_reason TEXT,
            bill_cancelled_by INTEGER REFERENCES users(id),
            bill_cancelled_at DATETIME,
            token_status VARCHAR(20),
            token_called_at DATETIME,
            token_skipped_at DATETIME,
            token_recalled_at DATETIME,
            priority_boost INTEGER DEFAULT 0,
            override_availability BOOLEAN DEFAULT 0,
            override_reason TEXT
        )
    """))
    conn.execute(text(
        f"INSERT INTO appointments_new ({cols_csv}) SELECT {cols_csv} FROM appointments"
    ))
    conn.execute(text("DROP TABLE appointments"))
    conn.execute(text("ALTER TABLE appointments_new RENAME TO appointments"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_appointments_id ON appointments (id)"))
    conn.execute(text("PRAGMA foreign_keys=ON"))
    print("  appointments.appointment_time is now nullable")


def _ensure_inpatient_integrity_indexes(conn):
    """Idempotent: dedupe then enforce one MAR slot per (order item, time), plus
    read-path indexes for high-traffic inpatient lookups."""
    from sqlalchemy import text
    def has_table(t):
        return conn.execute(text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:n"), {"n": t}).first() is not None
    try:
        if has_table("medication_administrations"):
            # Remove duplicate untouched slots (keep the lowest id) before the unique index
            conn.execute(text(
                "DELETE FROM medication_administrations WHERE status='scheduled' AND administered_at IS NULL "
                "AND prescription_item_id IS NOT NULL AND scheduled_time IS NOT NULL AND id NOT IN ("
                "SELECT MIN(id) FROM medication_administrations WHERE prescription_item_id IS NOT NULL "
                "AND scheduled_time IS NOT NULL GROUP BY prescription_item_id, scheduled_time)"))
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_mar_item_slot "
                "ON medication_administrations (prescription_item_id, scheduled_time)"))
    except Exception as e:
        print(f"  Note (MAR unique slot index): {e}")
    for tbl, name, cols in [
        ("medication_administrations", "ix_mar_adm_sched", "admission_id, scheduled_time"),
        ("vital_signs", "ix_vitals_adm_time", "admission_id, recorded_at"),
        ("nursing_notes", "ix_nursing_notes_adm", "admission_id"),
        ("fluid_balance_entries", "ix_fluid_balance_adm", "admission_id"),
        ("patient_visits", "ix_patient_visits_adm", "admission_id"),
        ("admissions", "ix_admissions_status", "status"),
        ("admissions", "ix_admissions_patient", "patient_id"),
    ]:
        try:
            if has_table(tbl):
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON {tbl} ({cols})"))
        except Exception as e:
            print(f"  Note (index {name}): {e}")


# Read-path indexes found by the 2026-12 query-performance review. Each entry
# is (table, index_name, columns). Idempotent (IF NOT EXISTS); skipped when the
# table or any column is missing (older DBs). Creating them is a one-time cost
# on the first startup after upgrade.
PERFORMANCE_INDEXES = [
    # Lab
    ("lab_reports", "ix_perf_lab_reports_order", "order_id"),
    ("patient_lab_orders", "ix_perf_plo_patient_date", "patient_id, order_date"),
    ("patient_lab_orders", "ix_perf_plo_order_date", "order_date"),
    ("patient_lab_orders", "ix_perf_plo_status_priority", "status, priority"),
    ("patient_lab_orders", "ix_perf_plo_admission", "admission_id"),
    ("patient_lab_orders", "ix_perf_plo_test", "test_id"),
    ("lab_test_parameters", "ix_perf_ltp_test_active", "test_id, is_active"),
    ("lab_tests", "ix_perf_lab_tests_hosp_active", "hospital_id, is_active"),
    ("lab_test_package_items", "ix_perf_ltpi_package", "package_id"),
    # Billing (shared by every module's bill lookup)
    ("bills", "ix_perf_bills_type_ref", "bill_type, reference_id"),
    ("bills", "ix_perf_bills_patient_date", "patient_id, bill_date"),
    ("bill_items", "ix_perf_bill_items_bill", "bill_id"),
    ("payments", "ix_perf_payments_bill", "bill_id"),
    ("bill_splits", "ix_perf_bill_splits_payment", "payment_id"),
    # Outpatient / patients
    ("appointments", "ix_perf_appt_created", "created_at"),
    ("appointments", "ix_perf_appt_doctor_date", "doctor_id, appointment_date"),
    ("patients", "ix_perf_patients_hosp_created", "hospital_id, created_at"),
    # Inpatient
    ("admissions", "ix_perf_adm_room_status", "room_id, status"),
    ("admissions", "ix_perf_adm_date", "admission_date"),
    ("admission_deposits", "ix_perf_adm_deposits_adm", "admission_id"),
    ("admission_ancillary_charges", "ix_perf_anc_charges_adm", "admission_id"),
    ("beds", "ix_perf_beds_room", "room_id"),
    ("beds", "ix_perf_beds_status", "status"),
    ("bed_turnover_log", "ix_perf_bed_turnover_bed_time", "bed_id, changed_at"),
    ("bed_transfer_history", "ix_perf_bed_transfer_adm", "admission_id"),
    ("bed_transfer_history", "ix_perf_bed_transfer_status", "status"),
    ("leave_of_absences", "ix_perf_loa_adm_status", "admission_id, status"),
    ("ot_schedules", "ix_perf_ot_adm_status", "admission_id, status"),
    ("nurse_assignments", "ix_perf_nurse_assign_nurse_date", "nurse_id, assignment_date"),
    # Prescriptions / pharmacy
    ("prescriptions", "ix_perf_rx_admission_dispensed", "admission_id, dispensed_date"),
    ("prescriptions", "ix_perf_rx_pharmacy_sale", "pharmacy_sale_id"),
    ("prescriptions", "ix_perf_rx_status_date", "status, prescription_date"),
    ("prescription_items", "ix_perf_rx_items_rx", "prescription_id"),
    ("pharmacy_inventory", "ix_perf_inv_hosp_store_med", "hospital_id, store_id, medicine_id, is_active"),
    ("pharmacy_inventory", "ix_perf_inv_hosp_store_expiry", "hospital_id, store_id, expiry_date"),
    ("pharmacy_inventory", "ix_perf_inv_medicine", "medicine_id"),
    ("pharmacy_sale_items", "ix_perf_sale_items_sale", "sale_id"),
    ("pharmacy_sale_items", "ix_perf_sale_items_medicine", "medicine_id"),
    ("pharmacy_sales", "ix_perf_sales_hosp_date", "hospital_id, sale_date"),
    ("pharmacy_purchase_items", "ix_perf_purchase_items_purchase", "purchase_id"),
    ("pharmacy_purchases", "ix_perf_purchases_hosp_entry", "hospital_id, entry_date"),
    ("pharmacy_stock_ledger", "ix_perf_ledger_hosp_created", "hospital_id, created_at"),
    ("pharmacy_stock_ledger", "ix_perf_ledger_hosp_store_created", "hospital_id, store_id, created_at"),
    ("medicines", "ix_perf_medicines_catalog", "hospital_id, is_active, is_hidden, name"),
    ("pharmacy_sales", "ix_perf_sales_hosp_ip", "hospital_id, patient_ip_id"),
    ("pharmacy_sales", "ix_perf_sales_hosp_phone", "hospital_id, patient_phone"),
    ("pharmacy_sales", "ix_perf_sales_inpatient_bill", "inpatient_bill_id"),
    # Permission check — runs on every non-admin API request
    ("role_module_permissions", "ix_perf_rmp_role_module", "role_id, module_name"),
    ("audit_logs", "ix_perf_audit_user_time", "user_id, timestamp"),
    # Outpatient / EHR chart
    ("appointments", "ix_perf_appt_patient_date", "patient_id, appointment_date"),
    ("appointments", "ix_perf_appt_date", "appointment_date"),
    ("consultations", "ix_perf_consult_patient", "patient_id, consultation_type, consultation_date"),
    ("consultations", "ix_perf_consult_doctor_date", "doctor_id, consultation_date"),
    ("consultations", "ix_perf_consult_appt", "appointment_id"),
    ("prescriptions_simple", "ix_perf_rxs_hosp_date", "hospital_id, prescription_date"),
    ("prescriptions_simple", "ix_perf_rxs_consult", "consultation_id"),
    ("prescriptions_simple", "ix_perf_rxs_patient", "patient_id"),
    ("prescriptions", "ix_perf_rx_patient", "patient_id"),
    ("patient_lab_orders", "ix_perf_plo_consult", "consultation_id"),
    ("bills", "ix_perf_bills_hosp_type_date", "hospital_id, bill_type, bill_date"),
    ("patients", "ix_perf_patients_hosp_active_name", "hospital_id, is_active, first_name"),
    ("patients", "ix_perf_patients_phone", "primary_phone"),
    ("patients", "ix_perf_patients_hosp_referred", "hospital_id, referred_by"),
    ("patient_allergies", "ix_perf_allergies_patient", "patient_id, is_active"),
    # Physio / ART / canteen
    ("physio_appointments", "ix_perf_physio_appt_hosp_date", "hospital_id, appointment_date"),
    ("physio_patient_packages", "ix_perf_physio_pkg_hosp_status", "hospital_id, status"),
    ("physio_patient_packages", "ix_perf_physio_pkg_bill", "bill_id"),
    ("art_specimens", "ix_perf_art_spec_hosp_disp", "hospital_id, disposition"),
    ("art_bank_units", "ix_perf_art_bank_case", "case_id"),
    ("canteen_sales", "ix_perf_canteen_sales_hosp_date", "hospital_id, sale_date"),
    ("canteen_orders", "ix_perf_canteen_orders_hosp_time", "hospital_id, ordered_at"),
    # Doctor slot generation / referrals
    ("doctor_availability", "ix_perf_doc_avail_doctor", "doctor_id"),
    ("doctor_special_schedules", "ix_perf_doc_special_doctor_date", "doctor_id, date"),
    ("doctor_availability_status", "ix_perf_doc_avail_status_doctor", "doctor_id"),
    ("referral_commissions", "ix_perf_ref_comm_referral", "referral_id"),
    # Billing hub / GST / collections reports (date-range scans)
    ("bills", "ix_perf_bills_hosp_date", "hospital_id, bill_date"),
    ("bills", "ix_perf_bills_hosp_type_subtype", "hospital_id, bill_type, bill_subtype"),
    ("payments", "ix_perf_payments_date", "payment_date"),
    ("service_payments", "ix_perf_svc_pay_source", "source_type, source_id"),
    ("appointments", "ix_perf_appt_payment_date", "payment_date"),
    ("patient_lab_orders", "ix_perf_plo_created", "created_at"),
    ("pharmacy_sale_returns", "ix_perf_sale_returns_hosp_date", "hospital_id, return_date"),
    ("pharmacy_sale_return_items", "ix_perf_sale_return_items_ret", "sale_return_id"),
    ("admission_deposits", "ix_perf_adm_deposits_hosp_recv", "hospital_id, received_at"),
    ("discharge_records", "ix_perf_discharge_type_date", "discharge_type, discharge_date"),
    ("audit_logs", "ix_perf_audit_resource", "resource_type, resource_id"),
    ("patient_visits", "ix_perf_visits_hosp_time", "hospital_id, visit_datetime"),
    ("ot_schedules", "ix_perf_ot_hosp_date", "hospital_id, scheduled_date"),
    ("front_desk_expenses", "ix_perf_fd_exp_hosp_date", "hospital_id, expense_date"),
    ("pharmacy_supplier_payments", "ix_perf_supp_pay_hosp_paid", "hospital_id, paid_on"),
    ("referral_commissions", "ix_perf_ref_comm_hosp_paid", "hospital_id, payment_date"),
    ("admission_scheme_approvals", "ix_perf_scheme_appr_adm_status", "admission_id, status"),
]


def _ensure_performance_indexes(conn):
    """Create PERFORMANCE_INDEXES, then refresh planner statistics."""
    from sqlalchemy import text
    cols_cache = {}

    def table_cols(t):
        if t not in cols_cache:
            rows = conn.execute(text(f"PRAGMA table_info({t})")).fetchall()
            cols_cache[t] = {r[1] for r in rows}
        return cols_cache[t]

    created = 0
    for tbl, name, cols in PERFORMANCE_INDEXES:
        try:
            have = table_cols(tbl)
            if not have or any(c.strip() not in have for c in cols.split(",")):
                continue
            exists = conn.execute(
                text("SELECT 1 FROM sqlite_master WHERE type='index' AND name=:n"), {"n": name}
            ).first()
            if exists:
                continue
            conn.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON {tbl} ({cols})"))
            created += 1
        except Exception as e:
            print(f"  Note (index {name}): {e}")
    if created:
        print(f"  Created {created} performance index(es)")
    try:
        # Lets the query planner pick the new indexes; cheap and bounded.
        conn.execute(text("PRAGMA analysis_limit=1000"))
        conn.execute(text("PRAGMA optimize"))
    except Exception as e:
        print(f"  Note (optimize): {e}")


def _backfill_supplier_gst_registration(conn):
    """One-time: mark existing suppliers as GST-registered.

    `ledger_type` defaulted to 'unregistered' but had no effect on purchases
    until purchase GST started following it. Flip the old default to
    'registered' so existing suppliers keep charging GST; operators then mark
    the genuinely unregistered ones. Runs only in the migration that adds
    pharmacy_purchases.gst_treatment, so later choices are never overwritten.
    """
    from sqlalchemy import text
    updated = conn.execute(text(
        "UPDATE pharmacy_suppliers SET ledger_type = 'registered' "
        "WHERE ledger_type IS NULL OR ledger_type = '' OR ledger_type = 'unregistered'"
    ))
    if updated.rowcount:
        print(f"  Marked {updated.rowcount} existing supplier(s) as GST-registered")


def migrate():
    from sqlalchemy import text
    with engine.connect() as conn:
        purchase_cols = {
            row[1] for row in conn.execute(text("PRAGMA table_info(pharmacy_purchases)")).fetchall()
        }
        needs_supplier_gst_backfill = bool(purchase_cols) and "gst_treatment" not in purchase_cols
        for table, col, col_type in NEW_COLUMNS:
            # Get existing columns for this table
            result = conn.execute(text(f"PRAGMA table_info({table})"))
            existing = {row[1] for row in result.fetchall()}
            if not existing:
                print(f"  Skip missing table: {table}")
                continue

            if col not in existing:
                conn.execute(text(
                    f"ALTER TABLE {table} ADD COLUMN {col} {col_type}"
                ))
                print(f"  Added column: {table}.{col}")
            else:
                print(f"  Already exists: {table}.{col}")

        # One-time: copy hospital logo into app_logo_url so existing white-label
        # installs keep their login/nav logo after the fields were split.
        try:
            result = conn.execute(text("PRAGMA table_info(hospitals)"))
            hospital_cols = {row[1] for row in result.fetchall()}
            if "app_logo_url" in hospital_cols and "logo_url" in hospital_cols:
                copied = conn.execute(text(
                    """
                    UPDATE hospitals
                    SET app_logo_url = logo_url
                    WHERE (app_logo_url IS NULL OR app_logo_url = '')
                      AND logo_url IS NOT NULL AND logo_url != ''
                    """
                ))
                if copied.rowcount:
                    print(f"  Copied logo_url → app_logo_url for {copied.rowcount} hospital(s)")
        except Exception as e:
            print(f"  Note (app_logo_url backfill): {e}")

        if needs_supplier_gst_backfill:
            try:
                _backfill_supplier_gst_registration(conn)
            except Exception as e:
                print(f"  Note (supplier GST backfill): {e}")

        _migrate_appointments_time_nullable(conn)

        # Remove unique constraint on patients.primary_phone (SQLite requires table rebuild)
        try:
            result = conn.execute(text("PRAGMA index_list(patients)"))
            has_unique_phone = False
            for row in result.fetchall():
                index_name = row[1]
                idx_info = conn.execute(text(f"PRAGMA index_info({index_name})"))
                cols = [r[2] for r in idx_info.fetchall()]
                if 'primary_phone' in cols and row[2] == 1:
                    has_unique_phone = True
                    break
            if has_unique_phone:
                # SQLite: rebuild table without unique constraint
                conn.execute(text("CREATE TABLE IF NOT EXISTS patients_backup AS SELECT * FROM patients"))
                conn.execute(text("DROP TABLE patients"))
                # Get column info to recreate
                conn.execute(text("""
                    CREATE TABLE patients (
                        id INTEGER PRIMARY KEY,
                        patient_id VARCHAR(36) NOT NULL UNIQUE,
                        first_name VARCHAR(50) NOT NULL,
                        last_name VARCHAR(50) NOT NULL,
                        date_of_birth DATE,
                        age INTEGER,
                        gender VARCHAR(10),
                        blood_group VARCHAR(5),
                        marital_status VARCHAR(20),
                        abha_id VARCHAR(30),
                        email VARCHAR(100),
                        primary_phone VARCHAR(15) NOT NULL,
                        emergency_contact_phone VARCHAR(15),
                        emergency_contact_name VARCHAR(100),
                        emergency_contact_relation VARCHAR(50),
                        address_line1 VARCHAR(255),
                        address_line2 VARCHAR(255),
                        village VARCHAR(100),
                        mandal VARCHAR(100),
                        district VARCHAR(100),
                        address TEXT,
                        is_active BOOLEAN DEFAULT 1,
                        hospital_id INTEGER NOT NULL REFERENCES hospitals(id),
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME
                    )
                """))
                conn.execute(text("""
                    INSERT INTO patients SELECT * FROM patients_backup
                """))
                conn.execute(text("DROP TABLE patients_backup"))
                print("  Removed unique constraint from patients.primary_phone")
        except Exception as e:
            print(f"  Note (phone constraint): {e}")

        # Remove unique constraint on patient_lab_orders.sample_id (needed for sample grouping)
        try:
            result = conn.execute(text("PRAGMA index_list(patient_lab_orders)"))
            rows = result.fetchall()
            for row in rows:
                index_name = row[1]
                is_unique = row[2]
                idx_info = conn.execute(text(f"PRAGMA index_info({index_name})"))
                cols = [r[2] for r in idx_info.fetchall()]
                if 'sample_id' in cols and is_unique == 1:
                    if index_name.startswith('sqlite_autoindex_'):
                        # Auto-index from CREATE TABLE can't be dropped — must rebuild table
                        # Read all column definitions from the existing table
                        table_info = conn.execute(text("PRAGMA table_info(patient_lab_orders)")).fetchall()
                        col_defs = []
                        for ci in table_info:
                            cid, cname, ctype, notnull, default_val, pk = ci
                            parts = [cname, ctype or 'TEXT']
                            if pk:
                                parts.append("PRIMARY KEY")
                            if notnull and not pk:
                                parts.append("NOT NULL")
                            if default_val is not None:
                                parts.append(f"DEFAULT {default_val}")
                            col_defs.append(" ".join(parts))
                        # Rebuild without unique on sample_id
                        col_names = ", ".join([ci[1] for ci in table_info])
                        col_def_str = ", ".join(col_defs)
                        conn.execute(text("ALTER TABLE patient_lab_orders RENAME TO _plo_backup"))
                        conn.execute(text(f"CREATE TABLE patient_lab_orders ({col_def_str})"))
                        conn.execute(text(f"INSERT INTO patient_lab_orders SELECT {col_names} FROM _plo_backup"))
                        conn.execute(text("DROP TABLE _plo_backup"))
                        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_patient_lab_orders_sample_id ON patient_lab_orders(sample_id)"))
                        print("  Rebuilt patient_lab_orders to remove unique constraint on sample_id")
                    else:
                        conn.execute(text(f"DROP INDEX IF EXISTS {index_name}"))
                        print(f"  Dropped unique index {index_name} on patient_lab_orders.sample_id")
                        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_patient_lab_orders_sample_id ON patient_lab_orders(sample_id)"))
                        print("  Created non-unique index on patient_lab_orders.sample_id")
                    break
        except Exception as e:
            print(f"  Note (sample_id index): {e}")

        _ensure_inpatient_integrity_indexes(conn)
        _ensure_performance_indexes(conn)

        conn.commit()

    # MRN backfill — assign human-readable IDs to any patient where mrn IS NULL.
    # Idempotent: only touches rows that don't yet have an MRN.
    try:
        backfill_patient_mrns()
    except Exception as e:
        print(f"  Note (mrn backfill): {e}")

    try:
        backfill_patient_referrals()
    except Exception as e:
        print(f"  Note (referral backfill): {e}")

    # Inpatient temperatures typed in °F into the old °C box. Idempotent:
    # a corrected reading no longer matches.
    try:
        from sqlalchemy.orm import Session
        from app.services.vitals_repair import repair_fahrenheit_temperatures
        # One real connection: a Session on the lazy engine proxy opens several and locks itself out.
        with engine.connect() as conn, Session(bind=conn) as session:
            fixed = repair_fahrenheit_temperatures(session)
        if fixed:
            print(f"  Corrected {fixed} inpatient temperature(s) stored in the wrong unit")
    except Exception as e:
        print(f"  Note (temperature correction): {e}")

    print("Migration complete.")


def backfill_patient_referrals():
    """Copy a booking referral onto patients who were registered without one.

    A patient keeps a single referral. When registration left it blank and a
    later appointment, lab order, or bill recorded one, that name becomes the
    patient's referral. Blank orders are then stamped with the patient referral
    so bills and revenue stay on the same referrer.
    """
    from sqlalchemy import text
    with engine.connect() as conn:
        try:
            conn.execute(text("SELECT referred_by FROM patients LIMIT 0"))
            conn.execute(text("SELECT referred_by FROM appointments LIMIT 0"))
        except Exception:
            return

        blank_patients = conn.execute(text("""
            SELECT id FROM patients
            WHERE referred_by IS NULL OR trim(referred_by) = ''
        """)).fetchall()
        for (pid,) in blank_patients:
            name = conn.execute(text("""
                SELECT referred_by FROM (
                    SELECT trim(referred_by) AS referred_by,
                           COALESCE(created_at, '9999-12-31') AS ts
                    FROM appointments
                    WHERE patient_id = :pid
                      AND referred_by IS NOT NULL AND trim(referred_by) != ''
                    UNION ALL
                    SELECT trim(referred_by), COALESCE(order_date, '9999-12-31')
                    FROM patient_lab_orders
                    WHERE patient_id = :pid
                      AND referred_by IS NOT NULL AND trim(referred_by) != ''
                    UNION ALL
                    SELECT trim(referred_by), COALESCE(bill_date, '9999-12-31')
                    FROM bills
                    WHERE patient_id = :pid
                      AND referred_by IS NOT NULL AND trim(referred_by) != ''
                )
                ORDER BY ts ASC
                LIMIT 1
            """), {"pid": pid}).scalar()
            if name:
                conn.execute(text("""
                    UPDATE patients
                    SET referred_by = :name
                    WHERE id = :pid
                      AND (referred_by IS NULL OR trim(referred_by) = '')
                """), {"name": str(name)[:100], "pid": pid})

        for table in ("appointments", "patient_lab_orders", "bills"):
            conn.execute(text(f"""
                UPDATE {table}
                SET referred_by = (
                    SELECT trim(p.referred_by) FROM patients p
                    WHERE p.id = {table}.patient_id
                )
                WHERE (referred_by IS NULL OR trim(referred_by) = '')
                  AND patient_id IN (
                    SELECT id FROM patients
                    WHERE referred_by IS NOT NULL AND trim(referred_by) != ''
                  )
            """))
        conn.commit()


def backfill_patient_mrns():
    """Assign MRNs to patients with mrn IS NULL.

    Format: {hospital.mrn_prefix or 'KTH'}-{YYYY}-{NNNNN}
    Sequence is per (hospital_id, year), based on registration year (created_at).
    Patients are processed in id-ascending order within each (hospital, year).
    """
    from sqlalchemy import text
    with engine.connect() as conn:
        # Verify both columns exist (older DBs without the migration won't have hospitals.mrn_prefix yet)
        try:
            conn.execute(text("SELECT mrn FROM patients LIMIT 0"))
            conn.execute(text("SELECT mrn_prefix FROM hospitals LIMIT 0"))
        except Exception:
            return  # columns missing — nothing to backfill

        hospitals = conn.execute(text("SELECT id, mrn_prefix FROM hospitals")).fetchall()
        for h_id, h_prefix in hospitals:
            prefix = (h_prefix or "KTH").strip().upper() or "KTH"

            # Find the highest existing sequence per year for this hospital, so
            # backfill picks up where any prior partial run left off.
            existing = conn.execute(text(
                """
                SELECT mrn FROM patients
                WHERE hospital_id = :hid AND mrn IS NOT NULL
                """
            ), {"hid": h_id}).fetchall()
            year_seq = {}
            for (m,) in existing:
                try:
                    parts = m.rsplit("-", 2)
                    if len(parts) >= 2:
                        y = int(parts[-2])
                        s = int(parts[-1])
                        if y not in year_seq or s > year_seq[y]:
                            year_seq[y] = s
                except Exception:
                    continue

            # Process unassigned patients in id-ascending order
            rows = conn.execute(text(
                """
                SELECT id, created_at FROM patients
                WHERE hospital_id = :hid AND (mrn IS NULL OR mrn = '')
                ORDER BY id ASC
                """
            ), {"hid": h_id}).fetchall()

            for pid, created_at in rows:
                # Derive year from created_at; fall back to current year on bad data
                year = None
                if isinstance(created_at, str):
                    try:
                        year = int(created_at[:4])
                    except Exception:
                        year = None
                elif hasattr(created_at, "year"):
                    year = created_at.year
                if not year:
                    from datetime import datetime as _dt
                    year = _dt.now().year

                next_seq = year_seq.get(year, 0) + 1
                year_seq[year] = next_seq
                mrn = f"{prefix}-{year}-{next_seq:05d}"

                conn.execute(text(
                    "UPDATE patients SET mrn = :mrn WHERE id = :pid"
                ), {"mrn": mrn, "pid": pid})

            if rows:
                print(f"  MRN backfill: assigned {len(rows)} MRN(s) for hospital_id={h_id} (prefix={prefix})")

        conn.commit()


if __name__ == "__main__":
    migrate()
