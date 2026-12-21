"""Admission case-sheet API: save at draft admit time, visible on discharge summary."""


class TestAdmissionCaseSheet:
    def test_case_sheet_on_draft_and_prefill_summary(
        self, client, auth_headers, seed_data, TestSessionLocal,
    ):
        # Dedicated room so we don't collide with other smoke tests sharing the session DB
        room = client.post(
            "/api/inpatient/rooms",
            json={
                "room_number": "CS-201",
                "room_type": "general",
                "floor": "2",
                "department": "Case Sheet Ward",
                "bed_count": 2,
                "room_charge_per_day": 400.0,
            },
            headers=auth_headers,
        )
        assert room.status_code == 201, room.text
        room_id = room.json()["id"]

        # Create draft admission (wizard step 3 path)
        adm = client.post(
            "/api/inpatient/admissions",
            json={
                "patient_id": seed_data["patient_id"],
                "admitting_doctor_id": seed_data["doctor_user_id"],
                "room_id": room_id,
                "admission_type": "elective",
                "admission_reason": "Fever for 3 days",
                "save_as_draft": True,
            },
            headers=auth_headers,
        )
        assert adm.status_code == 201, adm.text
        admission_id = adm.json()["id"]
        assert adm.json()["status"] == "draft"

        # Activate (claim bed) — still draft until complete-admission
        act = client.post(
            f"/api/inpatient/admissions/{admission_id}/activate",
            json={"deposit_amount": 0, "deposit_waived": True, "deposit_waiver_reason": "test"},
            headers=auth_headers,
        )
        assert act.status_code == 200, act.text
        assert act.json()["status"] == "draft"

        # GET prefills chief complaint from admission_reason
        get_cs = client.get(
            f"/api/inpatient/admissions/{admission_id}/admission-case-sheet",
            headers=auth_headers,
        )
        assert get_cs.status_code == 200, get_cs.text
        assert get_cs.json()["chief_complaint"] == "Fever for 3 days"
        assert get_cs.json()["summary_id"] is None

        # PUT clinical case sheet while still draft
        put_cs = client.put(
            f"/api/inpatient/admissions/{admission_id}/admission-case-sheet",
            json={
                "chief_complaint": "High fever with chills",
                "present_medical_history": "Onset 3 days ago",
                "past_history": "Diabetes mellitus",
                "family_history": "Father — HTN",
                "provisional_diagnosis": "Viral fever",
                "physical_examination_notes": "Febrile, tachycardic",
                "findings_at_admission": "Temp 102F",
            },
            headers=auth_headers,
        )
        assert put_cs.status_code == 200, put_cs.text
        body = put_cs.json()
        assert body["summary_id"] is not None
        assert body["chief_complaint"] == "High fever with chills"
        assert body["past_history"] == "Diabetes mellitus"
        assert body["provisional_diagnosis"] == "Viral fever"

        # Complete admission
        done = client.post(
            f"/api/inpatient/admissions/{admission_id}/complete-admission",
            headers=auth_headers,
        )
        assert done.status_code == 200, done.text
        assert done.json()["status"] == "admitted"

        # Discharge summary GET should show the same Complaints & History fields
        summary = client.get(
            f"/api/inpatient/admissions/{admission_id}/discharge-summary",
            headers=auth_headers,
        )
        assert summary.status_code == 200, summary.text
        s = summary.json()
        assert s["chief_complaint"] == "High fever with chills"
        assert s["present_medical_history"] == "Onset 3 days ago"
        assert s["past_history"] == "Diabetes mellitus"
        assert s["family_history"] == "Father — HTN"
        assert s["provisional_diagnosis"] == "Viral fever"
        assert s["physical_examination_notes"] == "Febrile, tachycardic"
        assert s["findings_at_admission"] == "Temp 102F"
        assert s["status"] == "draft"

        # Case sheet PDF is a valid PDF response
        pdf = client.get(
            f"/api/inpatient/admissions/{admission_id}/admission-case-sheet/pdf",
            headers=auth_headers,
        )
        assert pdf.status_code == 200, pdf.text
        assert pdf.headers.get("content-type", "").startswith("application/pdf")
        assert pdf.content[:4] == b"%PDF"
        assert len(pdf.content) > 500

        # Hand-off path: reception skips the case sheet; completing is blocked
        # until a nurse (no admit_patients) fills it in.
        room2 = client.post(
            "/api/inpatient/rooms",
            json={
                "room_number": "CS-202",
                "room_type": "general",
                "floor": "2",
                "department": "Case Sheet Ward",
                "bed_count": 1,
                "room_charge_per_day": 400.0,
            },
            headers=auth_headers,
        )
        assert room2.status_code == 201, room2.text

        # Need another patient — create via seed helper pattern
        from app.models.patient import Patient
        from datetime import date
        import uuid
        session = TestSessionLocal()
        try:
            p = Patient(
                patient_id=str(uuid.uuid4()),
                first_name="Skip",
                last_name="Case",
                gender="female",
                date_of_birth=date(1990, 1, 1),
                primary_phone="9999999999",
                hospital_id=seed_data["hospital_id"],
            )
            session.add(p)
            session.commit()
            session.refresh(p)
            patient2_id = p.id
        finally:
            session.close()

        adm2 = client.post(
            "/api/inpatient/admissions",
            json={
                "patient_id": patient2_id,
                "admitting_doctor_id": seed_data["doctor_user_id"],
                "room_id": room2.json()["id"],
                "admission_type": "elective",
                "admission_reason": "Checkup",
                "save_as_draft": True,
            },
            headers=auth_headers,
        )
        assert adm2.status_code == 201, adm2.text
        aid2 = adm2.json()["id"]
        act2 = client.post(
            f"/api/inpatient/admissions/{aid2}/activate",
            json={"deposit_amount": 0, "deposit_waived": True, "deposit_waiver_reason": "test"},
            headers=auth_headers,
        )
        assert act2.status_code == 200, act2.text
        blocked = client.post(
            f"/api/inpatient/admissions/{aid2}/complete-admission",
            headers=auth_headers,
        )
        assert blocked.status_code == 400, blocked.text
        detail = blocked.json()["detail"]
        for label in ("Chief Complaints", "History of Present Illness",
                      "Past History", "Provisional Diagnosis"):
            assert label in detail

        nurse_headers = _nurse_headers(TestSessionLocal, seed_data)

        partial = client.put(
            f"/api/inpatient/admissions/{aid2}/admission-case-sheet",
            json={"chief_complaint": "Routine checkup", "past_history": "  "},
            headers=nurse_headers,
        )
        assert partial.status_code == 200, partial.text
        still_blocked = client.post(
            f"/api/inpatient/admissions/{aid2}/complete-admission",
            headers=nurse_headers,
        )
        assert still_blocked.status_code == 400, still_blocked.text
        assert "Chief Complaints" not in still_blocked.json()["detail"]
        assert "Past History" in still_blocked.json()["detail"]

        filled = client.put(
            f"/api/inpatient/admissions/{aid2}/admission-case-sheet",
            json={
                "present_medical_history": "Mild fatigue for a week",
                "past_history": "Hypothyroid on thyroxine",
                "provisional_diagnosis": "Observation",
            },
            headers=nurse_headers,
        )
        assert filled.status_code == 200, filled.text
        done2 = client.post(
            f"/api/inpatient/admissions/{aid2}/complete-admission",
            headers=nurse_headers,
        )
        assert done2.status_code == 200, done2.text
        assert done2.json()["status"] == "admitted"


    def test_handoff_completes_admission_without_case_sheet(
        self, client, auth_headers, seed_data, TestSessionLocal,
    ):
        """Reception's "Hand off to doctor / nurse": skip the case sheet, admit now."""
        from app.models.patient import Patient
        from datetime import date
        import uuid

        room = client.post(
            "/api/inpatient/rooms",
            json={
                "room_number": "CS-HANDOFF",
                "room_type": "general",
                "floor": "2",
                "department": "Case Sheet Ward",
                "bed_count": 1,
                "room_charge_per_day": 400.0,
            },
            headers=auth_headers,
        )
        assert room.status_code == 201, room.text
        session = TestSessionLocal()
        try:
            p = Patient(
                patient_id=str(uuid.uuid4()),
                first_name="Handoff",
                last_name="Case",
                gender="male",
                date_of_birth=date(1985, 5, 5),
                primary_phone="9888888888",
                hospital_id=seed_data["hospital_id"],
            )
            session.add(p)
            session.commit()
            patient_id = p.id
        finally:
            session.close()

        adm = client.post(
            "/api/inpatient/admissions",
            json={
                "patient_id": patient_id,
                "admitting_doctor_id": seed_data["doctor_user_id"],
                "room_id": room.json()["id"],
                "admission_type": "elective",
                "admission_reason": "Abdominal pain",
                "save_as_draft": True,
            },
            headers=auth_headers,
        )
        assert adm.status_code == 201, adm.text
        aid = adm.json()["id"]

        act = client.post(
            f"/api/inpatient/admissions/{aid}/activate",
            json={"deposit_amount": 0, "deposit_waived": True, "deposit_waiver_reason": "test"},
            headers=auth_headers,
        )
        assert act.status_code == 200, act.text

        # Partial case sheet entered at the desk, then handed off.
        cs = client.put(
            f"/api/inpatient/admissions/{aid}/admission-case-sheet",
            json={"chief_complaint": "Abdominal pain"},
            headers=auth_headers,
        )
        assert cs.status_code == 200, cs.text

        # Without the flag the old rule still applies.
        blocked = client.post(
            f"/api/inpatient/admissions/{aid}/complete-admission",
            headers=auth_headers,
        )
        assert blocked.status_code == 400, blocked.text

        done = client.post(
            f"/api/inpatient/admissions/{aid}/complete-admission",
            json={"case_sheet_handoff": True},
            headers=auth_headers,
        )
        assert done.status_code == 200, done.text
        assert done.json()["status"] == "admitted"

        # Clinicians can still fill the case sheet on the admitted patient.
        nurse_headers = _nurse_headers(TestSessionLocal, seed_data)
        later = client.put(
            f"/api/inpatient/admissions/{aid}/admission-case-sheet",
            json={
                "present_medical_history": "Pain since morning",
                "past_history": "Nil",
                "provisional_diagnosis": "Gastritis",
            },
            headers=nurse_headers,
        )
        assert later.status_code == 200, later.text
        assert later.json()["chief_complaint"] == "Abdominal pain"


def _nurse_headers(TestSessionLocal, seed_data):
    """A nurse with the default clinical grants — no admit_patients."""
    from app.models.permissions import RoleModulePermission
    from app.models.user import User, UserRole
    from app.utils.auth import create_access_token, get_password_hash

    session = TestSessionLocal()
    try:
        role = session.query(UserRole).filter_by(name="nurse").first()
        if role is None:
            role = UserRole(name="nurse", is_system_role=True)
            session.add(role)
            session.flush()
        rp = session.query(RoleModulePermission).filter_by(
            role_id=role.id, module_name="inpatient",
        ).first()
        perms = ["view_occupancy", "manage_nursing_notes", "record_consent"]
        if rp is None:
            session.add(RoleModulePermission(
                role_id=role.id, module_name="inpatient", permissions=perms,
            ))
        else:
            rp.permissions = sorted(set(rp.permissions or []) | set(perms))
        user = session.query(User).filter_by(username="testnurse_cs").first()
        if user is None:
            session.add(User(
                username="testnurse_cs",
                password_hash=get_password_hash("nurse123"),
                email="nurse_cs@test.com",
                first_name="Nina",
                last_name="Nurse",
                role_id=role.id,
                hospital_id=seed_data["hospital_id"],
                is_active=True,
            ))
        session.commit()
    finally:
        session.close()
    token = create_access_token(data={"sub": "testnurse_cs"})
    return {"Authorization": f"Bearer {token}"}
