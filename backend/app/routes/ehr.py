from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload, selectinload
from typing import Optional
import json

from config.database import get_db
from app.models.patient import Patient, PatientMedicalHistory, PatientAllergy
from app.models.ehr import Consultation, Diagnosis, TreatmentPlan, MedicalNote
from app.models.prescriptions_simple import SimplePrescription
from app.models.lab import PatientLabOrder, LabTest, LabReport, LabTestParameter
from app.models.outpatient import Appointment
from app.models.inpatient import Admission
from app.models.billing import Bill, Payment
from app.models.pharmacy import PharmacySale
from app.models.physiotherapy import PhysioAppointment
from app.models.user import User
from app.utils.dependencies import get_current_user
from app.utils.patient_age import resolve_age_days, resolve_age_parts

router = APIRouter()


def _patient_age_fields(patient: Patient) -> dict:
    """Age from DOB when present, otherwise the stored age/age_months/age_days fields."""
    years, months, _ = resolve_age_parts(patient)
    return {"age": years, "age_months": months, "age_days": resolve_age_days(patient)}


def _require_ehr_access(current_user: User):
    """Clinical + front-desk roles that look up longitudinal patient records."""
    allowed = [
        'doctor', 'hospital_admin', 'super_admin',
        'receptionist', 'frontdesk', 'nurse', 'inpatient_admin', 'billing_admin',
        'physiotherapist',
    ]
    if not any(r in current_user.role_names for r in allowed):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to EHR records"
        )


@router.get("/patients/search")
async def search_patients_ehr(
    q: str = Query("", description="Search by name, phone, or patient ID"),
    limit: int = 200,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Search patients for EHR lookup. Returns all patients when q is empty."""
    _require_ehr_access(current_user)

    query = db.query(Patient).filter(
        Patient.hospital_id == current_user.hospital_id,
        Patient.is_active == True
    )

    if q.strip():
        from app.services.patient_service import patient_search_match_clause
        query = query.filter(patient_search_match_clause(q))

    patients = query.order_by(Patient.first_name).limit(limit).all()

    return [
        {
            "id": p.id,
            "patient_id": p.patient_id,
            "mrn": p.mrn,
            "first_name": p.first_name,
            "last_name": p.last_name,
            "full_name": f"{p.first_name} {p.last_name}",
            "date_of_birth": p.date_of_birth.isoformat() if p.date_of_birth else None,
            **_patient_age_fields(p),
            "gender": p.gender,
            "blood_group": p.blood_group,
            "primary_phone": p.primary_phone,
            "address": p.address,
        }
        for p in patients
    ]


def _get_patient_or_404(db: Session, patient_id: str, hospital_id: int) -> Patient:
    patient = db.query(Patient).filter(
        Patient.patient_id == patient_id,
        Patient.hospital_id == hospital_id,
    ).first()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    return patient


def _build_patient_history(db: Session, patient: Patient, hospital_id: int) -> dict:
    """Assemble the full patient chart payload used by history + Excel export."""
    # Memoised lookups: the chart used to run one User query per consultation,
    # prescription, lab order, appointment, admission and physio session, and
    # one LabTestParameter query per result value. Cache by id instead.
    _user_cache: dict = {}

    def _get_user(uid):
        if uid not in _user_cache:
            _user_cache[uid] = db.query(User).filter(User.id == uid).first()
        return _user_cache[uid]

    _param_cache: dict = {}

    def _get_param(pid):
        if pid not in _param_cache:
            _param_cache[pid] = db.query(LabTestParameter).filter(
                LabTestParameter.id == pid
            ).first()
        return _param_cache[pid]

    # --- Patient info ---
    patient_info = {
        "id": patient.id,
        "patient_id": patient.patient_id,
        "mrn": patient.mrn,
        "first_name": patient.first_name,
        "last_name": patient.last_name,
        "full_name": f"{patient.first_name} {patient.last_name}",
        "date_of_birth": patient.date_of_birth.isoformat() if patient.date_of_birth else None,
        **_patient_age_fields(patient),
        "gender": patient.gender,
        "blood_group": patient.blood_group,
        "primary_phone": patient.primary_phone,
        "emergency_contact_phone": patient.emergency_contact_phone,
        "address": patient.address,
    }

    # --- Medical history ---
    med_history = db.query(PatientMedicalHistory).filter(
        PatientMedicalHistory.patient_id == patient.id
    ).order_by(PatientMedicalHistory.created_at.desc()).all()

    medical_history = [
        {
            "id": mh.id,
            "condition": mh.condition,
            "diagnosed_date": mh.diagnosed_date.isoformat() if mh.diagnosed_date else None,
            "status": mh.status,
            "notes": mh.notes,
        }
        for mh in med_history
    ]

    # --- Consultations (exclude vitals_recording type) ---
    consultations_db = db.query(Consultation).filter(
        Consultation.patient_id == patient.id,
        Consultation.consultation_type != "vitals_recording"
    ).options(
        selectinload(Consultation.diagnoses),
        selectinload(Consultation.treatment_plans),
        selectinload(Consultation.medical_notes),
    ).order_by(Consultation.consultation_date.desc()).all()

    consultations = []
    for c in consultations_db:
        doctor = _get_user(c.doctor_id)

        # Parse vital_signs JSON
        vitals = None
        if c.vital_signs:
            try:
                vitals = json.loads(c.vital_signs)
            except Exception:
                vitals = None

        # Diagnoses
        diagnoses = []
        if hasattr(c, 'diagnoses') and c.diagnoses:
            for d in c.diagnoses:
                diagnoses.append({
                    "diagnosis_name": d.diagnosis_name,
                    "diagnosis_code": d.diagnosis_code,
                    "diagnosis_type": d.diagnosis_type,
                    "severity": d.severity,
                    "status": d.status,
                    "notes": d.notes,
                })

        # Treatment plans
        treatments = []
        if hasattr(c, 'treatment_plans') and c.treatment_plans:
            for t in c.treatment_plans:
                treatments.append({
                    "treatment_type": t.treatment_type,
                    "description": t.description,
                    "instructions": t.instructions,
                    "status": t.status,
                })

        # Medical notes
        notes = []
        if hasattr(c, 'medical_notes') and c.medical_notes:
            for n in c.medical_notes:
                notes.append({
                    "note_type": n.note_type,
                    "title": n.title,
                    "content": n.content,
                    "created_at": n.created_at.isoformat() if n.created_at else None,
                })

        consultations.append({
            "id": c.id,
            "consultation_number": c.consultation_number,
            "consultation_date": c.consultation_date.isoformat() if c.consultation_date else None,
            "consultation_type": c.consultation_type,
            "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else "Unknown",
            "doctor_specialization": doctor.specialization if doctor and hasattr(doctor, 'specialization') else None,
            "chief_complaint": c.chief_complaint,
            "present_history": c.present_history,
            "examination_findings": c.examination_findings,
            "vital_signs": vitals,
            "status": c.status,
            "consultation_fee": c.consultation_fee,
            "follow_up_date": c.follow_up_date.isoformat() if c.follow_up_date else None,
            "notes": c.notes,
            "diagnoses": diagnoses,
            "treatment_plans": treatments,
            "medical_notes": notes,
        })

    # --- Prescriptions ---
    prescriptions_db = db.query(SimplePrescription).filter(
        SimplePrescription.patient_id == patient.patient_id,
        SimplePrescription.hospital_id == hospital_id
    ).order_by(SimplePrescription.prescription_date.desc()).all()

    prescriptions = []
    for rx in prescriptions_db:
        doctor = _get_user(rx.doctor_id)
        prescriptions.append({
            "id": rx.id,
            "prescription_id": rx.prescription_id,
            "prescription_date": rx.prescription_date.isoformat() if rx.prescription_date else None,
            "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else "Unknown",
            "diagnosis": rx.diagnosis,
            "medicines": rx.medicines,
            "notes": rx.notes,
            "status": rx.status,
        })

    # --- Lab orders ---
    lab_orders_db = db.query(PatientLabOrder, LabTest).join(
        LabTest, PatientLabOrder.test_id == LabTest.id
    ).filter(
        PatientLabOrder.patient_id == patient.id
    ).order_by(PatientLabOrder.order_date.desc()).all()

    # One query for all completed orders' reports (was one per order).
    completed_ids = [o.id for o, _t in lab_orders_db if o.status == 'completed']
    reports_by_order = {}
    if completed_ids:
        # Newest->oldest so the lowest id (what .first() returned) wins.
        for rep in db.query(LabReport).filter(
            LabReport.order_id.in_(completed_ids)
        ).order_by(LabReport.id.desc()).all():
            reports_by_order[rep.order_id] = rep

    lab_orders = []
    for order, test in lab_orders_db:
        doctor = _get_user(order.doctor_id) if order.doctor_id else None

        # Get report if completed
        report_data = None
        if order.status == 'completed':
            report = reports_by_order.get(order.id)
            if report:
                # Parse results with parameter names
                results = []
                if report.result_values:
                    try:
                        raw_results = json.loads(report.result_values) if isinstance(report.result_values, str) else report.result_values
                        for rv in raw_results:
                            param = _get_param(rv.get('parameter_id'))
                            results.append({
                                "parameter_name": param.parameter_name if param else f"Param {rv.get('parameter_id')}",
                                "value": rv.get('value', ''),
                                "unit": param.unit if param else '',
                                "reference_range": f"{param.reference_min_default or ''} - {param.reference_max_default or ''}" if param else '',
                                "is_abnormal": rv.get('is_abnormal', False),
                            })
                    except Exception:
                        pass

                report_data = {
                    "id": report.id,
                    "report_date": report.report_date.isoformat() if report.report_date else None,
                    "interpretation": report.interpretation,
                    "is_verified": report.is_verified,
                    "results": results,
                }

        lab_orders.append({
            "id": order.id,
            "order_number": order.order_number,
            "order_date": order.order_date.isoformat() if order.order_date else None,
            "test_name": test.name,
            "test_code": test.test_code,
            "status": order.status,
            "priority": order.priority,
            "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else None,
            "notes": order.notes,
            "completion_date": order.completion_date.isoformat() if order.completion_date else None,
            "report": report_data,
        })

    # --- Allergies (patient-level, carries across encounters) ---
    allergies_db = db.query(PatientAllergy).filter(
        PatientAllergy.patient_id == patient.id
    ).order_by(PatientAllergy.is_active.desc(), PatientAllergy.recorded_at.desc()).all()

    allergies = [
        {
            "id": a.id,
            "allergy_type": a.allergy_type,
            "allergen": a.allergen,
            "severity": a.severity,
            "reaction": a.reaction,
            "notes": a.notes,
            "is_active": a.is_active,
            "recorded_at": a.recorded_at.isoformat() if a.recorded_at else None,
        }
        for a in allergies_db
    ]

    # --- Appointments (outpatient encounters) ---
    appointments_db = db.query(Appointment).filter(
        Appointment.patient_id == patient.id
    ).order_by(Appointment.appointment_date.desc()).all()

    appointments = []
    for ap in appointments_db:
        doctor = _get_user(ap.doctor_id)
        appointments.append({
            "id": ap.id,
            "appointment_number": ap.appointment_number,
            "appointment_date": ap.appointment_date.isoformat() if ap.appointment_date else None,
            "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else "Unknown",
            "status": ap.status,
            "payment_status": ap.payment_status,
            "final_amount": ap.final_amount,
        })

    # --- Admissions (inpatient encounters) ---
    admissions_db = db.query(Admission).filter(
        Admission.patient_id == patient.id
    ).order_by(Admission.admission_date.desc()).all()

    admissions = []
    for adm in admissions_db:
        doctor = _get_user(adm.admitting_doctor_id)
        discharge = adm.discharge  # DischargeRecord or None
        has_summary = adm.discharge_summary_doc is not None
        admissions.append({
            "id": adm.id,
            "admission_number": adm.admission_number,
            "admission_date": adm.admission_date.isoformat() if adm.admission_date else None,
            "discharge_date": discharge.discharge_date.isoformat() if discharge and discharge.discharge_date else None,
            "admission_type": adm.admission_type,
            "status": adm.status,
            "bed_number": adm.bed_number,
            "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else "Unknown",
            "reason": adm.admission_reason,
            "has_discharge_summary": has_summary,
        })

    # --- Billing rollup (Bill-table based patient financial summary) ---
    # NOTE: this is a rollup of the `bills` table only. In-progress inpatient
    # interim/unbilled charges (tracked per-admission) are not reflected here.
    bills_db = db.query(Bill).filter(
        Bill.patient_id == patient.id,
        Bill.hospital_id == hospital_id
    ).order_by(Bill.bill_date.desc()).all()

    # One grouped SUM for every bill's payments (was one query per bill).
    paid_by_bill = {}
    bill_ids = [b.id for b in bills_db]
    if bill_ids:
        paid_by_bill = {
            bid: total
            for bid, total in db.query(
                Payment.bill_id, func.coalesce(func.sum(Payment.amount_paid), 0.0)
            ).filter(Payment.bill_id.in_(bill_ids)).group_by(Payment.bill_id).all()
        }

    bills = []
    total_billed = 0.0
    total_paid = 0.0
    for b in bills_db:
        paid = paid_by_bill.get(b.id, 0.0) or 0.0
        is_counted = b.status != "cancelled" and b.bill_type != "credit_note"
        if is_counted:
            total_billed += (b.total_amount or 0.0)
            total_paid += paid
        bills.append({
            "id": b.id,
            "bill_number": b.bill_number,
            "bill_type": b.bill_type,
            "bill_subtype": b.bill_subtype,
            "bill_date": b.bill_date.isoformat() if b.bill_date else None,
            "total_amount": b.total_amount,
            "amount_paid": round(paid, 2),
            "status": b.status,
        })

    outstanding = round(total_billed - total_paid, 2)
    billing = {
        "total_billed": round(total_billed, 2),
        "total_paid": round(total_paid, 2),
        "outstanding": outstanding,
        "bill_count": len(bills),
        "bills": bills,
    }

    # --- Documents (aggregation of existing generated PDFs; no new uploads) ---
    documents = []
    for rx in prescriptions:
        documents.append({
            "type": "prescription",
            "label": f"Prescription — {rx['diagnosis'] or rx['prescription_id']}",
            "date": rx["prescription_date"],
            "download_url": f"/api/prescriptions-simple/{rx['prescription_id']}/download",
        })
    for lo in lab_orders:
        if lo.get("report"):
            documents.append({
                "type": "lab_report",
                "label": f"Lab Report — {lo['test_name']}",
                "date": lo["report"].get("report_date") or lo["order_date"],
                "download_url": f"/api/lab/reports/{lo['report']['id']}/download",
            })
    for adm in admissions:
        if adm["has_discharge_summary"]:
            documents.append({
                "type": "discharge_summary",
                "label": f"Discharge Summary — {adm['admission_number']}",
                "date": adm["discharge_date"] or adm["admission_date"],
                "download_url": f"/api/inpatient/admissions/{adm['id']}/discharge-summary/pdf/preview",
            })
    documents.sort(key=lambda d: d["date"] or "", reverse=True)

    # --- Pharmacy sales (linked by patient UUID and/or phone) ---
    sale_filters = [PharmacySale.patient_ip_id == patient.patient_id]
    if patient.primary_phone:
        sale_filters.append(PharmacySale.patient_phone == patient.primary_phone)
    sales_db = (
        db.query(PharmacySale)
        .filter(
            PharmacySale.hospital_id == hospital_id,
            or_(*sale_filters),
        )
        .order_by(PharmacySale.sale_date.desc())
        .limit(200)
        .all()
    )
    pharmacy_sales = [
        {
            "id": s.id,
            "sale_number": s.sale_number,
            "sale_date": s.sale_date.isoformat() if s.sale_date else None,
            "patient_name": s.patient_name,
            "doctor_name": s.doctor_name,
            "status": s.status,
            "payment_type": s.payment_type,
            "billing_mode": s.billing_mode,
            "grand_total": s.grand_total,
        }
        for s in sales_db
    ]

    # --- Build unified timeline ---
    timeline = []

    for c in consultations:
        timeline.append({
            "type": "consultation",
            "date": c["consultation_date"],
            "data": c,
        })

    for rx in prescriptions:
        timeline.append({
            "type": "prescription",
            "date": rx["prescription_date"],
            "data": rx,
        })

    for lo in lab_orders:
        timeline.append({
            "type": "lab_order",
            "date": lo["order_date"],
            "data": lo,
        })

    for ap in appointments:
        timeline.append({
            "type": "appointment",
            "date": ap["appointment_date"],
            "data": ap,
        })

    for adm in admissions:
        timeline.append({
            "type": "admission",
            "date": adm["admission_date"],
            "data": adm,
        })

    for sale in pharmacy_sales:
        timeline.append({
            "type": "pharmacy_sale",
            "date": sale["sale_date"],
            "data": sale,
        })

    # --- Physiotherapy sessions ---
    physio_db = db.query(PhysioAppointment).filter(
        PhysioAppointment.patient_id == patient.id,
        PhysioAppointment.hospital_id == hospital_id,
    ).order_by(PhysioAppointment.appointment_date.desc()).limit(200).all()

    physio_sessions = []
    for a in physio_db:
        therapist = _get_user(a.therapist_id)
        service_name = a.service.name if a.service else None
        row = {
            "id": a.id,
            "appointment_number": a.appointment_number,
            "appointment_date": a.appointment_date.isoformat() if a.appointment_date else None,
            "appointment_time": a.appointment_time.strftime("%H:%M") if a.appointment_time else None,
            "session_type": a.session_type,
            "status": a.status,
            "therapist_name": f"{therapist.first_name} {therapist.last_name}" if therapist else None,
            "service_name": service_name,
            "session_note": a.session_note,
            "referral_source": a.referral_source,
            "package_id": a.package_id,
            "bill_id": a.bill_id,
        }
        physio_sessions.append(row)
        # Prefer completed_at / appointment_date for timeline ordering
        tl_date = None
        if a.completed_at:
            tl_date = a.completed_at.isoformat()
        elif a.appointment_date:
            tl_date = a.appointment_date.isoformat()
        timeline.append({
            "type": "physio_session",
            "date": tl_date,
            "data": row,
        })

    # Sort timeline by date descending
    timeline.sort(key=lambda x: x["date"] or "", reverse=True)

    summary = {
        "consultation_count": len(consultations),
        "prescription_count": len(prescriptions),
        "lab_order_count": len(lab_orders),
        "appointment_count": len(appointments),
        "admission_count": len(admissions),
        "pharmacy_sale_count": len(pharmacy_sales),
        "physio_session_count": len(physio_sessions),
        "visit_count": len(appointments) + len(admissions) + len(physio_sessions),
        "active_allergy_count": sum(1 for a in allergies if a["is_active"]),
        "total_billed": billing["total_billed"],
        "outstanding": billing["outstanding"],
    }

    return {
        "patient": patient_info,
        "medical_history": medical_history,
        "allergies": allergies,
        "consultations": consultations,
        "prescriptions": prescriptions,
        "lab_orders": lab_orders,
        "appointments": appointments,
        "admissions": admissions,
        "pharmacy_sales": pharmacy_sales,
        "physio_sessions": physio_sessions,
        "billing": billing,
        "documents": documents,
        "summary": summary,
        "timeline": timeline,
    }


@router.get("/patient/{patient_id}/history")
async def get_patient_full_history(
    patient_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get complete patient history: consultations, prescriptions, lab orders, notes"""
    _require_ehr_access(current_user)
    patient = _get_patient_or_404(db, patient_id, current_user.hospital_id)
    return _build_patient_history(db, patient, current_user.hospital_id)


@router.get("/patient/{patient_id}/export.xlsx")
async def export_patient_chart_excel(
    patient_id: str,
    sections: Optional[str] = Query(
        None,
        description="Comma-separated chart tabs: timeline,visits,consultations,prescriptions,lab,pharmacy,billing,documents",
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Download selected patient-chart tabs as a multi-sheet Excel workbook."""
    from fastapi.responses import StreamingResponse
    import io
    from urllib.parse import quote

    from app.services.ehr_excel_export import build_patient_chart_xlsx, parse_sections

    _require_ehr_access(current_user)
    patient = _get_patient_or_404(db, patient_id, current_user.hospital_id)
    selected = parse_sections(sections)
    if not selected:
        raise HTTPException(
            status_code=400,
            detail="Select at least one valid section to export",
        )

    history = _build_patient_history(db, patient, current_user.hospital_id)
    content = build_patient_chart_xlsx(
        db, current_user.hospital_id, history, selected
    )

    safe_name = (patient.first_name or "patient").replace(" ", "_")
    filename = f"patient_chart_{safe_name}_{patient.patient_id[:8]}.xlsx"
    return StreamingResponse(
        io.BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename=\"{filename}\"; filename*=UTF-8''{quote(filename)}"
        },
    )


