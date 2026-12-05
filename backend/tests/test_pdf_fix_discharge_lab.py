"""Layout fixes for the combined lab report, discharge summary and detailed
admission summary PDFs."""
import io

import pytest
from reportlab.lib.pagesizes import A4, letter
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from app.utils import pdf_service as ps

HOSPITAL = {
    "name": "Test Hospital",
    "address": "1 Test Road",
    "phone": "9999999999",
    "email": "test@hospital.test",
}
DATE = "06/12/2026 14:30"


def _pdf_text(buffer) -> str:
    from PyPDF2 import PdfReader

    reader = PdfReader(io.BytesIO(buffer.getvalue()))
    return "\n".join((p.extract_text() or "") for p in reader.pages)


def _page_count(buffer) -> int:
    from PyPDF2 import PdfReader

    return len(PdfReader(io.BytesIO(buffer.getvalue())).pages)


@pytest.fixture
def spy(monkeypatch):
    """Records canvas text calls and where tables/paragraphs are drawn."""
    rec = {"text": [], "flow": [], "pagesize": []}

    for name in ("drawString", "drawCentredString", "drawRightString"):
        orig = getattr(Canvas, name)

        def make(orig, name):
            def f(self, x, y, text, *a, **k):
                rec["text"].append({
                    "page": self.getPageNumber(), "kind": name, "x": x, "y": y,
                    "text": text, "font": self._fontname, "size": self._fontsize,
                })
                rec["pagesize"].append(tuple(self._pagesize))
                return orig(self, x, y, text, *a, **k)
            return f
        monkeypatch.setattr(Canvas, name, make(orig, name))

    for cls in (ps.Table, ps.Paragraph):
        orig_draw = cls.drawOn

        def make_draw(orig_draw):
            def drawOn(self, canvas, x, y, _sW=0):
                if isinstance(self, ps.Table):
                    w, h = sum(self._colWidths), sum(self._rowHeights)
                else:
                    w, h = self.width, self.height
                rec["flow"].append({
                    "page": canvas.getPageNumber(), "obj": self, "x": x, "y": y,
                    "w": w, "h": h, "pagesize": tuple(canvas._pagesize),
                })
                return orig_draw(self, canvas, x, y, _sW)
            return drawOn
        monkeypatch.setattr(cls, "drawOn", make_draw(orig_draw))
    return rec


def _tables(rec):
    seen, out = set(), []
    for f in rec["flow"]:
        if isinstance(f["obj"], ps.Table) and id(f["obj"]) not in seen:
            seen.add(id(f["obj"]))
            out.append(f)
    return out


def _cell_text(cell):
    items = cell if isinstance(cell, (list, tuple)) else [cell]
    return " ".join(i.getPlainText() if hasattr(i, "getPlainText") else str(i) for i in items)


def _first(cell):
    return cell[0] if isinstance(cell, (list, tuple)) else cell


def _top_of_content(rec, page):
    tops = [f["y"] + f["h"] for f in rec["flow"] if f["page"] == page]
    return max(tops) if tops else None


# ---------------------------------------------------------------- combined lab
def _lab_report(name="Complete Blood Count", **extra):
    base = {
        "patient_name": "Ravi Kumar",
        "patient_gender": "Male",
        "age": 40,
        "mrn": "MRN-1",
        "order_date": "2026-12-05T10:00:00",
        "test_name": name,
        "test_code": "CBC",
        "results": [
            {"parameter_name": "Hemoglobin", "value": "13.5", "unit": "g/dL",
             "reference_min": 13, "reference_max": 17},
            {"parameter_name": "WBC", "value": "7000", "unit": "/cumm",
             "reference_min": 4000, "reference_max": 11000},
        ],
    }
    base.update(extra)
    return base


LONG_LAB = {
    "provider_name": "Sri Venkateswara Advanced Diagnostic Laboratory And Molecular Research Centre Private Limited",
    "provider_address": "Plot No 1234, Survey No 56/7A, Opposite Old Bus Stand, Beside State Bank Of India, "
                        "Near Clock Tower Junction, Main Road, Industrial Development Area",
    "provider_city": "Visakhapatnam",
    "provider_state": "Andhra Pradesh",
    "provider_pincode": "530001",
    "provider_phone": "0891-2345678, 9876543210, 9123456780",
    "provider_email": "reports.and.enquiries@sriventkateswaradiagnostics.example.com",
    "registration_number": "AP/REG/2026/000123456",
    "nabl_number": "MC-1234567",
    "license_number": "LIC/AP/2026/987654321",
}


def _assert_header_within(rec, page_w, page_h, left=30, right=30, min_x=None, budget=100):
    centred = [t for t in rec["text"] if t["kind"] == "drawCentredString" and t["y"] > page_h - budget - 1]
    assert centred, "header text was not drawn"
    lo = min_x if min_x is not None else left
    for t in centred:
        w = stringWidth(t["text"], t["font"], t["size"])
        assert t["x"] - w / 2 >= lo - 0.5, (t["text"], t["x"] - w / 2, lo)
        assert t["x"] + w / 2 <= page_w - right + 0.5, (t["text"], t["x"] + w / 2)
        assert page_h - budget <= t["y"] <= page_h, t
    return centred


def test_combined_lab_header_fits_letter_paper(spy):
    buf = ps.PDFService().generate_combined_lab_report_pdf(
        [_lab_report()], HOSPITAL, lab_config=dict(LONG_LAB), pdf_layout={"paper": "letter"})
    assert set(spy["pagesize"]) == {tuple(letter)}
    page_w, page_h = letter
    lines = _assert_header_within(spy, page_w, page_h)
    # Long name wraps instead of running off the page.
    assert any(t["text"].startswith("SRI VENKATESWARA") for t in lines)
    assert sum(1 for t in lines if t["font"].endswith("Bold")) >= 2
    assert "Hemoglobin" in _pdf_text(buf)


def test_combined_lab_header_clears_logo(spy, tmp_path, monkeypatch):
    from PIL import Image as PILImage

    PILImage.new("RGB", (60, 60), "red").save(tmp_path / "logo.png")
    monkeypatch.setattr(ps, "_get_uploads_base", lambda: str(tmp_path))
    cfg = dict(LONG_LAB, provider_logo="/uploads/logo.png")
    ps.PDFService().generate_combined_lab_report_pdf([_lab_report()], HOSPITAL, lab_config=cfg)
    page_w, page_h = A4
    # Logo occupies x 35..90; centred text must stay right of it.
    _assert_header_within(spy, page_w, page_h, min_x=90)


def test_combined_lab_none_names_do_not_crash(spy):
    buf = ps.PDFService().generate_combined_lab_report_pdf(
        [_lab_report(name=None, test_code=None)],
        {"name": None, "address": None},
        lab_config={"provider_name": None},
    )
    assert "HOSPITAL" in _pdf_text(buf)


def test_combined_lab_empty_list_renders_notice():
    buf = ps.PDFService().generate_combined_lab_report_pdf([], HOSPITAL)
    assert "No test reports available" in _pdf_text(buf)


def test_combined_lab_same_columns_for_every_test(spy):
    with_method = _lab_report("Lipid Profile", results=[
        {"parameter_name": "Cholesterol", "value": "180", "unit": "mg/dL", "method": "CHOD-PAP"},
    ])
    with_notes = _lab_report("Thyroid", results=[
        {"parameter_name": "TSH", "value": "2.1", "unit": "uIU/mL", "notes": "Fasting"},
    ])
    plain = _lab_report("Blood Sugar")
    ps.PDFService().generate_combined_lab_report_pdf([plain, with_method, with_notes], HOSPITAL)
    result_tables = [
        f["obj"] for f in _tables(spy)
        if f["obj"]._cellvalues and "PARAMETER" in _cell_text(f["obj"]._cellvalues[0][0])
    ]
    assert len(result_tables) == 3
    layouts = {tuple(round(w, 2) for w in t._colWidths) for t in result_tables}
    assert len(layouts) == 1
    headers = [_cell_text(c) for c in result_tables[0]._cellvalues[0]]
    assert headers == ["PARAMETER", "RESULT", "BIO. REF. RANGE", "METHOD", "NOTES"]


def test_combined_lab_long_interpretation_wraps_and_splits(spy):
    long_text = ("Line with a very long sentence about the interpretation of results " * 6 + "\n") * 60
    rep = _lab_report(interpretation="  indented first line\n" + long_text,
                      test_description="Reference <info> & notes\nsecond line")
    buf = ps.PDFService().generate_combined_lab_report_pdf([rep], HOSPITAL)
    assert _page_count(buf) >= 3
    page_w = A4[0]
    for f in spy["flow"]:
        assert f["x"] + f["w"] <= page_w - 30 + 0.5
    text = _pdf_text(buf)
    assert "Reference <info> & notes" in text


# ------------------------------------------------------------ discharge summary
def _discharge(**extra):
    base = {
        "patient_name": "Sita Devi",
        "mrn": "MRN-9",
        "admission_number": "ADM-77",
        "gender": "Female",
        "age": 52,
        "admission_date": "01-Dec-2026 10:00",
        "discharge_date": "06-Dec-2026 14:30",
        "discharge_type": "normal",
        "doctor_name": "Dr. Rao",
        "diagnosis": "Community acquired pneumonia",
    }
    base.update(extra)
    return base


def _meds(n):
    return [
        {"medicine_name": f"Medicine number {i} with a fairly long brand and generic name 500mg",
         "dosage": "1 tab", "route": "Oral", "frequency_schedule": "1-0-1",
         "food_timing": "after_food", "duration": "5 days"}
        for i in range(1, n + 1)
    ]


def _med_table(rec):
    for f in _tables(rec):
        cells = f["obj"]._cellvalues
        if cells and _cell_text(cells[0][0]) == "S.No":
            return f
    return None


def test_discharge_medications_table_full_width_and_repeats_header(spy):
    meds = _meds(60) + ["Paracetamol 650mg SOS", None, "  "]
    buf = ps.PDFService().generate_discharge_summary_pdf(
        _discharge(take_home_medications=meds), HOSPITAL)
    f = _med_table(spy)
    assert f is not None
    assert abs(f["obj"]._colWidths and sum(f["obj"]._colWidths) - (A4[0] - 60)) < 0.5
    assert f["obj"].repeatRows == 1
    assert _page_count(buf) >= 3
    # header repeated on the continuation pages
    header_pages = {
        g["page"] for g in spy["flow"]
        if isinstance(g["obj"], ps.Table) and g["obj"]._cellvalues
        and _cell_text(g["obj"]._cellvalues[0][0]) == "S.No"
    }
    assert len(header_pages) >= 2
    text = _pdf_text(buf)
    assert "Paracetamol 650mg SOS" in text
    assert "Medicine number 60" in text


def test_discharge_medications_string_json(spy):
    buf = ps.PDFService().generate_discharge_summary_pdf(
        _discharge(take_home_medications='["Tab Dolo 650", {"medicine_name": "Cap Omez"}]'), HOSPITAL)
    text = _pdf_text(buf)
    assert "Tab Dolo 650" in text and "Cap Omez" in text


def test_discharge_med_cells_scale_with_large_size(spy):
    ps.PDFService().generate_discharge_summary_pdf(
        _discharge(take_home_medications=_meds(2)), HOSPITAL, pdf_layout={"size": "large"})
    cell = _first(_med_table(spy)["obj"]._cellvalues[1][1])
    assert cell.style.fontSize > 8


def test_discharge_string_consultants(spy):
    buf = ps.PDFService().generate_discharge_summary_pdf(
        _discharge(consultants=["Dr. A Kumar (Medicine)", "Dr. B Rao"], secondary_doctor_name="Dr. C"),
        HOSPITAL)
    text = _pdf_text(buf)
    assert "Dr. A Kumar (Medicine)" in text and "Dr. B Rao" in text


def test_discharge_free_text_keeps_lines_and_paragraphs(spy):
    data = _discharge(
        follow_up="Review in OPD\nBring reports",
        diet_instructions="Soft diet\nNo spicy food",
        condition_on_discharge="Stable\nAfebrile",
        diagnosis="Line one\n   indented line\n\nSecond paragraph",
    )
    ps.PDFService().generate_discharge_summary_pdf(data, HOSPITAL)
    paras = [f["obj"] for f in spy["flow"] if isinstance(f["obj"], ps.Paragraph)]
    raw = [p.text for p in paras]
    assert any("Review in OPD<br/>Bring reports" in t for t in raw)
    assert any("Soft diet<br/>No spicy food" in t for t in raw)
    assert any("Stable<br/>Afebrile" in t for t in raw)
    assert any("Line one<br/>&nbsp;&nbsp;&nbsp;indented line" in t for t in raw)
    assert any(t == "Second paragraph" for t in raw)


def test_discharge_long_section_splits_and_heading_not_stranded(spy):
    long = "\n\n".join(f"Paragraph {i}: " + "clinical course details " * 40 for i in range(25))
    buf = ps.PDFService().generate_discharge_summary_pdf(_discharge(diagnosis=long), HOSPITAL)
    assert _page_count(buf) >= 2
    by_page = {}
    for f in spy["flow"]:
        by_page.setdefault(f["page"], []).append(f)
    for page, items in by_page.items():
        last = min(items, key=lambda f: f["y"])["obj"]
        if isinstance(last, ps.Paragraph):
            assert not getattr(last.style, "keepWithNext", 0) or page == max(by_page), \
                f"heading stranded at bottom of page {page}"


@pytest.mark.parametrize("include_header", [True, False])
def test_discharge_continuation_pages_clear_of_running_header(spy, include_header):
    long = "\n\n".join("details " * 80 for _ in range(30))
    buf = ps.PDFService().generate_discharge_summary_pdf(
        _discharge(diagnosis=long), HOSPITAL, include_header=include_header, letterhead_gap_pt=100)
    pages = _page_count(buf)
    assert pages >= 2
    page_h = A4[1]
    running = [t for t in spy["text"] if t["kind"] == "drawRightString" and "Sita Devi" in t["text"]]
    assert {t["page"] for t in running} == set(range(2, pages + 1))
    for p in range(2, pages + 1):
        top = _top_of_content(spy, p)
        assert top <= page_h - 28 + 0.5
        if not include_header:
            assert top <= page_h - 100 + 0.5  # pre-printed letterhead gap on every page
        hdr = [t for t in running if t["page"] == p][0]
        assert top < hdr["y"] - 2


def test_discharge_death_shows_time_and_cause(spy):
    buf = ps.PDFService().generate_discharge_summary_pdf(
        _discharge(discharge_type="death", time_of_death="06-Dec-2026 03:10",
                   cause_of_death="Septic shock"), HOSPITAL)
    text = _pdf_text(buf)
    assert "06-Dec-2026 03:10" in text and "Septic shock" in text


def test_legacy_death_payload_includes_time_and_cause():
    import inspect

    from app.routes import inpatient

    src = inspect.getsource(inpatient)
    legacy = src[src.index('"medications": discharge.medications_prescribed') - 3000:
                 src.index('"medications": discharge.medications_prescribed')]
    assert '"time_of_death": format_system_dt(discharge.time_of_death' in legacy
    assert '"cause_of_death": discharge.cause_of_death' in legacy


def test_discharge_none_hospital_name():
    buf = ps.PDFService().generate_discharge_summary_pdf(_discharge(), {"name": None})
    assert "HOSPITAL" in _pdf_text(buf)


# --------------------------------------------------------- admission detail
def _admission_payload(n_rows=3, long_note=""):
    return {
        "admission_meta": {"patient_name": "Gopal", "mrn": "MRN-5", "admission_number": "ADM-5",
                           "admission_date": DATE, "status": "admitted", "stay_days": 5},
        "visits": [{"visit_datetime": DATE, "visitor_name": "Dr. X", "visit_type": None,
                    "notes": "Line 1\nLine 2"}],
        "vitals": [{"recorded_at": DATE, "bp": "120/80", "heart_rate": 80} for _ in range(n_rows)],
        "inpatient_medications": [{"prescription_date": DATE, "medicine_name": "Inj Ceftriaxone 1g",
                                   "prescriber": "Dr. Very Long Prescriber Name"} for _ in range(n_rows)],
        "mar": [{"scheduled_time": DATE, "administered_at": DATE, "medicine_name": "Inj Ceftriaxone",
                 "status": "given", "notes": long_note} for _ in range(n_rows)],
        "ot_procedures": [{"scheduled_date": DATE, "procedure_name": "Laparoscopic Cholecystectomy",
                           "pre_op_notes": long_note, "post_op_notes": "Uneventful"}],
        "ancillary_procedures": [{"charged_at": DATE, "procedure_name": "Physio", "notes": long_note}],
        "investigations": [{"test_name": "CBC", "order_number": "L1", "status": "verified",
                            "results": [{"parameter_name": "Hb", "value": "12"}]}],
        "nursing_notes": [{"created_at": DATE, "nurse_name": "N1", "content": "a\nb"}],
    }


def test_admission_detail_tables_full_width_and_dates_fit(spy):
    ps.PDFService().generate_admission_detail_pdf(_admission_payload(), HOSPITAL)
    page_w = A4[0] - 60
    tables = [f["obj"] for f in _tables(spy) if f["obj"].repeatRows == 1]
    assert len(tables) == 6
    for t in tables:
        assert abs(sum(t._colWidths) - page_w) < 0.5
        header = _cell_text(t._cellvalues[0][0])
        if header in ("Date/Time", "Date", "Scheduled"):
            cell = _first(t._cellvalues[1][0])
            need = stringWidth(DATE, cell.style.fontName, cell.style.fontSize)
            assert t._colWidths[0] - 6 >= need, header
            assert isinstance(cell, ps.Paragraph)


def test_admission_detail_long_notes_truncated_and_split(spy):
    long_note = "Patient tolerated procedure well. " * 400
    buf = ps.PDFService().generate_admission_detail_pdf(
        _admission_payload(n_rows=80, long_note=long_note), HOSPITAL)
    assert _page_count(buf) >= 3
    assert "[truncated]" in _pdf_text(buf)
    page_h = A4[1]
    for f in spy["flow"]:
        assert f["h"] <= page_h


def test_admission_detail_continuation_pages_letterhead_gap(spy):
    buf = ps.PDFService().generate_admission_detail_pdf(
        _admission_payload(n_rows=120), HOSPITAL, include_header=False, letterhead_gap_pt=90)
    pages = _page_count(buf)
    assert pages >= 2
    for p in range(2, pages + 1):
        assert _top_of_content(spy, p) <= A4[1] - 90 + 0.5


def test_admission_detail_none_hospital_name():
    buf = ps.PDFService().generate_admission_detail_pdf(_admission_payload(), {"name": None})
    assert "HOSPITAL" in _pdf_text(buf)


def test_heading_with_long_block_splits_in_place(spy):
    """keepWithNext must not push a long block (and its heading) to the next
    page, leaving most of page 1 empty."""
    interp = "\n".join(f"Interpretation line {i}" for i in range(120))
    rep = _lab_report(interpretation=interp)
    ps.PDFService().generate_combined_lab_report_pdf([rep], HOSPITAL)
    heading = [f for f in spy["flow"] if isinstance(f["obj"], ps.Paragraph)
               and f["obj"].getPlainText().startswith("Interpretation (")]
    assert heading and heading[0]["page"] == 1


def test_discharge_long_section_starts_on_same_page(spy):
    long = "\n".join(f"Course line {i}" for i in range(150))
    ps.PDFService().generate_discharge_summary_pdf(_discharge(diagnosis=long), HOSPITAL)
    first = [f for f in spy["flow"] if isinstance(f["obj"], ps.Paragraph)
             and f["obj"].getPlainText().startswith("Course line 0")]
    assert first and first[0]["page"] == 1
