"""Regression tests for receipt / inpatient-document PDF fixes.

Covers: deposit/refund receipts, credit note, consent, case sheet, death
certificate, DAMA, gate pass, doctor productivity, monthly outcomes,
handover, census, MLC register and body release.
"""
import io
import uuid
from datetime import datetime

import pytest
from PyPDF2 import PdfReader
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfbase.pdfmetrics import stringWidth

import app.utils.pdf_service as ps
from app.utils.pdf_service import PDFService

HOSPITAL = {"name": "Test Hospital", "address": "1 Main Road", "phone": "999", "email": "a@b.c"}
LONG = ("very long free text " * 1200)  # ~24k chars


def _text(buf) -> str:
    data = buf.getvalue() if hasattr(buf, "getvalue") else buf
    reader = PdfReader(io.BytesIO(data))
    return "\n".join(p.extract_text() or "" for p in reader.pages)


def _pages(buf) -> int:
    return len(PdfReader(io.BytesIO(buf.getvalue())).pages)


@pytest.fixture()
def svc():
    return PDFService()


@pytest.fixture()
def tables(monkeypatch):
    """Record every Table the generators build."""
    made = []
    base = ps.Table

    class Rec(base):
        def __init__(self, data, *a, **k):
            super().__init__(data, *a, **k)
            self._kt_styles = []
            made.append(self)

        def setStyle(self, tblstyle):
            cmds = tblstyle.getCommands() if hasattr(tblstyle, "getCommands") else list(tblstyle or [])
            self._kt_styles.extend(cmds)
            return super().setStyle(tblstyle)

    monkeypatch.setattr(ps, "Table", Rec)
    return made


@pytest.fixture()
def spacers(monkeypatch):
    heights = []
    orig = ps._spacer

    def rec(w, h, *a, **k):
        heights.append(h)
        return orig(w, h, *a, **k)

    monkeypatch.setattr(ps, "_spacer", rec)
    return heights


# ---------------------------------------------------------------- receipts

class TestDepositReceipt:
    def test_none_amount_and_words(self, svc):
        out = _text(svc.generate_deposit_receipt_pdf(
            {"deposit_number": None, "amount": None, "deposit_type": None,
             "payment_method": None, "notes": "line1\nline2 <b & c>"}, HOSPITAL))
        assert "Rupees Zero Only" in out
        assert "line1" in out and "line2 <b & c>" in out

    def test_paise_and_crores_in_words(self, svc):
        out = _text(svc.generate_deposit_receipt_pdf(
            {"deposit_number": "D1", "amount": "123456789.50", "deposit_type": "initial"}, HOSPITAL))
        flat = " ".join(out.split())
        assert "Twelve Crore Thirty Four Lakh" in flat
        assert "Fifty Paise Only" in flat

    def test_refund_copy_uses_positive_words(self, svc):
        out = _text(svc.generate_deposit_receipt_pdf(
            {"deposit_number": "DEP-R1", "amount": -200, "deposit_type": "refund",
             "received_at": "05/12/2026"}, HOSPITAL))
        flat = " ".join(out.split())
        assert "REFUND RECEIPT" in flat
        assert "Refunded Amt" in flat
        assert "Rupees Two Hundred Only" in flat
        assert "Minus" not in flat
        assert "DEP-R1" in flat and "05/12/2026" in flat


class TestRefundReceipt:
    def test_unknown_original_amount_is_not_zero(self, svc):
        out = _text(svc.generate_refund_receipt_pdf(
            {"refund_number": "R-1", "amount": 50, "payment_method": None,
             "reason": "first\nsecond", "original_amount": None}, HOSPITAL))
        assert "Rs. 0.00" not in out
        assert "Rs. 50.00" in out
        assert "first" in out and "second" in out

    def test_known_original_amount(self, svc):
        out = _text(svc.generate_refund_receipt_pdf(
            {"refund_number": "R-2", "amount": 50, "original_amount": 1500}, HOSPITAL))
        assert "Rs. 1,500.00" in out


def test_refund_deposit_route_prints_deposit_fields(client, auth_headers, db_session, seed_data):
    """Refund-type deposits go through the deposit template's refund branch."""
    from datetime import date
    from app.models.inpatient import Admission, AdmissionDeposit, RoomManagement
    from app.models.patient import Patient

    hid = seed_data["hospital_id"]
    stamp = uuid.uuid4().hex[:6]
    # Own patient + discharged admission so the shared seed patient is not
    # left with an active admission for later tests.
    patient = Patient(patient_id=str(uuid.uuid4()), first_name="Refund", last_name=f"Pt{stamp}",
                      date_of_birth=date(1980, 1, 1), gender="male",
                      primary_phone="8" + str(uuid.uuid4().int)[:9], hospital_id=hid)
    db_session.add(patient)
    room = RoomManagement(room_number=f"RF{stamp}", room_type="general",
                          room_charge_per_day=100, hospital_id=hid)
    db_session.add(room)
    db_session.flush()
    adm = Admission(admission_number=f"ADM-RF-{stamp}", patient_id=patient.id,
                    admitting_doctor_id=seed_data["doctor_user_id"], room_id=room.id,
                    admission_type="elective", status="discharged")
    db_session.add(adm)
    db_session.flush()
    dep = AdmissionDeposit(admission_id=adm.id, deposit_number=f"DEP-RF-{stamp}",
                           amount=750, deposit_type="refund", payment_method="cash",
                           notes="Refund at discharge\nbalance returned",
                           received_at=datetime(2026, 3, 4, 10), hospital_id=hid,
                           received_by_id=seed_data["admin_user_id"])
    db_session.add(dep)
    db_session.commit()

    r = client.get(f"/api/inpatient/deposits/{dep.id}/receipt/pdf", headers=auth_headers)
    assert r.status_code == 200, r.text
    flat = " ".join(_text(r.content).split())
    assert "REFUND RECEIPT" in flat
    assert f"DEP-RF-{stamp}" in flat
    assert "04/03/2026" in flat
    assert "Refund at discharge" in flat and "balance returned" in flat
    assert "Seven Hundred and Fifty" in flat or "Seven Hundred Fifty" in flat
    assert "Original Amt" not in flat
    assert "Rs. 0.00" not in flat


class TestCreditNote:
    def test_long_items_repeat_header_and_none_values(self, svc):
        items = [{"name": f"Item {i}", "qty": None, "unit_price": None, "total": "1,000"} for i in range(80)]
        buf = svc.generate_credit_note_pdf(
            {"credit_note_number": "CN-1", "amount": None, "parent_bill_total": None,
             "reason": "a\nb", "items": items}, HOSPITAL)
        out = _text(buf)
        assert _pages(buf) >= 2
        assert out.count("Unit (Rs.)") >= 2


# ---------------------------------------------------------------- consent

class TestConsent:
    def test_none_fields_and_newlines(self, svc):
        out = _text(svc.generate_consent_pdf(
            {"consent_type": None, "signed_by": None, "patient_name": None,
             "template_content": "Line <one>\nLine & two",
             "risks_explained": "risk a\nrisk b", "withdrawn_at": "2026-01-01",
             "withdrawal_reason": "why\nnot"}, HOSPITAL))
        assert "CONSENT FORM" in out
        assert "Line <one>" in out and "Line & two" in out
        assert "risk a" in out and "risk b" in out
        assert "why" in out and "not" in out

    def test_guardian_signed_by_title(self, svc):
        out = _text(svc.generate_consent_pdf(
            {"consent_type": "surgical", "signed_by": "legal_guardian",
             "guardian_name": None, "guardian_relationship": None}, HOSPITAL))
        assert "Legal Guardian on behalf of patient" in out

    def test_header_centred_without_doc_number(self, svc, tables):
        svc.generate_consent_pdf({"consent_type": "general"}, HOSPITAL)
        header = tables[0]
        assert len(header._colWidths) == 1  # no reserved doc-no column

    def test_header_symmetric_with_doc_number(self, svc, tables):
        svc.generate_consent_pdf({"consent_type": "general", "doc_number": "DOC-77"}, HOSPITAL)
        widths = tables[0]._colWidths
        assert len(widths) == 3 and widths[0] == widths[2]
        assert sum(widths) == pytest.approx(A4[0] - 80)

    def test_extreme_procedure_does_not_raise(self, svc):
        buf = svc.generate_consent_pdf(
            {"consent_type": "surgical", "procedure_name": LONG,
             "template_content": LONG, "risks_explained": LONG}, HOSPITAL)
        assert _pages(buf) >= 2


def test_art_consent_extreme_field(svc):
    buf = svc.generate_art_consent_form_pdf(
        {"title": "ART", "fields": [("Notes", LONG), ("Blank", None)],
         "paragraphs": ["p1\np2"], "signers": [{"role": "Wife", "name": None}]}, HOSPITAL)
    assert _pages(buf) >= 1


def test_case_sheet_signature_heading_keeps_with_next(svc, monkeypatch):
    seen = []
    orig = ps.Paragraph

    class P(orig):
        def __init__(self, text, style=None, *a, **k):
            super().__init__(text, style, *a, **k)
            seen.append((str(text), getattr(self.style, "keepWithNext", 0)))

    monkeypatch.setattr(ps, "Paragraph", P)
    svc.generate_admission_case_sheet_pdf(
        {"patient_name": None, "chief_complaint": "fever\n<cough>", "age": None}, HOSPITAL)
    assert ("SIGNATURES", 1) in seen
    assert ("CHIEF COMPLAINTS", 1) in seen


# ---------------------------------------------------------------- death / DAMA / gate pass

def test_death_certificate_extreme_cause(svc):
    buf = svc.generate_death_certificate_pdf(
        {"patient_name": None, "gender": None, "cause_of_death": "Cardiac arrest\n" + LONG,
         "mlc_required": True, "mlc_number": None, "body_handed_over_to": "Son"}, HOSPITAL)
    out = _text(buf)
    assert "Cardiac arrest" in out


def test_dama_notes_before_signatures(svc):
    out = _text(svc.generate_dama_pdf(
        {"patient_name": "P", "signed_by": "guardian", "guardian_name": None,
         "primary_signature_type": "typed", "primary_signature": "<Ravi>",
         "language_used": None, "notes": "family insisted\nleft at night",
         "medical_advice_given": "stay\n<rest>"}, HOSPITAL))
    flat = " ".join(out.split())
    assert flat.index("ADDITIONAL NOTES") < flat.index("Guardian Signature")
    assert "<Ravi>" in flat and "<rest>" in flat


def test_gate_pass_none_values(svc):
    out = _text(svc.generate_gate_pass_pdf(
        {"pass_number": None, "admission_number": 123, "override_balance": True,
         "outstanding_at_issue": None, "override_reason": "r1\nr2", "notes": "n1\nn2"}, HOSPITAL))
    assert "Pass Number" in out and "None" not in out
    assert "r1" in out and "r2" in out and "n1" in out and "n2" in out


# ---------------------------------------------------------------- reports

PRODUCTIVITY_ROW = {
    "doctor_name": None, "admissions": 3, "discharges": None, "deaths": 0,
    "readmissions_30d": 1, "ot_as_surgeon": 2, "ot_as_anaesthetist": 0, "visits": 10,
    "average_los_days": None, "visit_fees_billed": None, "ot_surgeon_fees": 12000.5,
    "ot_anaesthetist_fees": "3,000", "total_billed_attributable": None,
}


class TestDoctorProductivity:
    def test_none_values(self, svc):
        out = _text(svc.generate_doctor_productivity_pdf(
            {"date_from": "2026-01-01", "date_to": "2026-01-31", "doctor_count": 1,
             "rows": [PRODUCTIVITY_ROW]}, HOSPITAL))
        assert "12,001" in out and "3,000" in out and "None" not in out

    def test_headers_fit_and_width_matches_frame(self, svc, tables):
        rows = [dict(PRODUCTIVITY_ROW, doctor_name=f"Dr {i}") for i in range(60)]
        buf = svc.generate_doctor_productivity_pdf({"rows": rows}, HOSPITAL)
        assert _pages(buf) >= 2
        t = next(x for x in tables if len(x._colWidths) == 13)
        assert t.repeatRows == 1
        assert sum(t._colWidths) == pytest.approx(landscape(A4)[0] - 40)
        for ci, cell in enumerate(t._cellvalues[0]):
            text = cell[0].text
            words = text.split()
            inner = t._colWidths[ci] - 8  # 4pt left + right padding
            for w in words:
                assert stringWidth(w, "Helvetica-Bold", 7.5) <= inner, (text, inner)

    def test_letterhead_gap(self, svc, spacers):
        svc.generate_doctor_productivity_pdf({"rows": []}, HOSPITAL,
                                             include_header=False, letterhead_gap_pt=123)
        assert 123 in spacers


@pytest.mark.parametrize("name,payload", [
    ("generate_monthly_outcomes_pdf", {"month": "2026-01", "totals": {"admissions": None}}),
    ("generate_census_pdf", {"as_of": "2026-01-01", "totals": {"total_beds": 10},
                             "by_department": [{"department": None, "rooms": 1}],
                             "by_room_type": [{"room_type": "ICU"}]}),
    ("generate_handover_pdf", {"patient_name": "P", "notes": "a\nb"}),
])
def test_report_letterhead_gap(svc, spacers, name, payload):
    getattr(svc, name)(payload, HOSPITAL, include_header=False, letterhead_gap_pt=111)
    assert 111 in spacers


class TestTiles:
    def _check_tiles(self, tables, page_width):
        row = next(x for x in tables
                   if len(x._colWidths) == 5 and all(isinstance(c[0], ps._RLTable) for c in x._cellvalues[0]))
        cell_w = page_width / 5
        assert row._colWidths == [pytest.approx(cell_w)] * 5
        pads = {c[0]: c[3] for c in row._kt_styles if c[0] in ("LEFTPADDING", "RIGHTPADDING")}
        for (tile,) in row._cellvalues[0]:
            assert tile._colWidths[0] == pytest.approx(cell_w - pads["LEFTPADDING"] - pads["RIGHTPADDING"])
        assert pads["LEFTPADDING"] == pads["RIGHTPADDING"]
        return row

    def test_census_tiles_sized_and_styled(self, svc, tables):
        svc.generate_census_pdf(
            {"totals": {"total_beds": 40, "occupied": None, "occupancy_pct": 52.5},
             "by_department": [{"department": "Ward A", "rooms": 2, "total_beds": 10,
                                "occupied": 4, "free": 6, "cleaning": 0}] * 80,
             "by_room_type": []}, HOSPITAL)
        row = self._check_tiles(tables, A4[0] - 60)
        for (tile,) in row._cellvalues[0]:
            assert any(c[0] == "BOX" for c in tile._kt_styles)
        dept = next(x for x in tables if len(x._colWidths) == 7)
        assert sum(dept._colWidths) == pytest.approx(A4[0] - 60)
        assert dept.repeatRows == 1

    def test_monthly_outcomes_tiles(self, svc, tables):
        svc.generate_monthly_outcomes_pdf(
            {"month": "2026-01", "totals": {"admissions": 5, "mortality_rate_pct": None},
             "mortality": {"by_department": {None: 1, "Ward <A>": 2}}}, HOSPITAL)
        self._check_tiles(tables, A4[0] - 60)


def test_handover_none_and_newlines(svc):
    out = _text(svc.generate_handover_pdf(
        {"patient_name": None, "from_shift": None, "to_nurse": None,
         "pending_tasks": "give meds\n<check BP>", "notes": 42}, HOSPITAL))
    assert "give meds" in out and "<check BP>" in out and "42" in out
    assert "(unassigned)" in out


def test_mlc_extreme_address_and_newlines(svc):
    buf = svc.generate_mlc_register_pdf(
        {"mlc_number": None, "mlc_type": None, "address": LONG, "brought_by": LONG,
         "chief_complaint": "pain\n<head>", "ambulance_details": "AMB 1\nKA-01"}, HOSPITAL)
    out = _text(buf)
    assert "<head>" in out and "KA-01" in out


class TestBodyRelease:
    def test_witness_and_notes_printed(self, svc):
        out = _text(svc.generate_body_release_pdf(
            {"patient_name": "P", "is_mlc": True, "mlc_number": None,
             "released_to_id_proof_type": None, "embalming_done": True, "embalmed_by": None,
             "witness_name": "Ramesh Kumar", "witness_phone": "9876500000",
             "witness_id_proof": "Aadhaar XXXX1234", "transport_details": "Van\nKA-02",
             "notes": "Handed over\nwith belongings"}, HOSPITAL))
        flat = " ".join(out.split())
        assert "WITNESS" in flat and "Ramesh Kumar" in flat
        assert "9876500000" in flat and "Aadhaar XXXX1234" in flat
        assert "NOTES" in flat and "with belongings" in flat
        assert "KA-02" in flat
        assert "MLC: Yes" in flat

    def test_extreme_address(self, svc):
        buf = svc.generate_body_release_pdf({"released_to_address": LONG}, HOSPITAL)
        assert _pages(buf) >= 1
