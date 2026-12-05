"""Edge cases for the OPD bill, IP bill, prescription and lab report PDFs:
long content that must split across pages, None / string amounts,
typed newlines, empty vitals and logo / signature images."""
from io import BytesIO

import pytest
from PyPDF2 import PdfReader

from app.utils import pdf_service as ps
from app.utils.pdf_service import PDFService

HOSPITAL = {"name": "Test Hospital", "address": "1 Main Rd", "phone": "999"}


def _pages(buf):
    return PdfReader(BytesIO(buf.getvalue())).pages


def _text(buf):
    return "\n".join((p.extract_text() or "") for p in _pages(buf))


def _words(n, prefix="w"):
    return " ".join(f"{prefix}{i:04d}" for i in range(n))


@pytest.fixture
def svc():
    return PDFService()


def _rx(**over):
    data = {
        "prescription_number": "RX-1",
        "prescription_date": "2026-01-01T10:00:00",
        "patient_name": "Test Patient",
        "patient_age": 30,
        "patient_gender": "Male",
        "mrn": "MRN1",
        "doctor_name": "Dr. Who",
        "doctor_specialization": "General",
        "diagnosis": "Fever",
        "notes": "Rest",
        "items": [
            {"medicine_name": "Paracetamol", "dosage": "500mg",
             "frequency_schedule": "1-0-1", "food_timing": "after_food",
             "duration": "5 days"},
        ],
        "vitals": {"vital_signs": {"blood_pressure": "120/80", "heart_rate": 72}},
    }
    data.update(over)
    return data


def _meds(n, note=True):
    return [
        {"medicine_name": f"Medicine {i}", "dosage": "1 tab",
         "frequency_schedule": "1-0-1", "food_timing": "before_food",
         "duration": "5 days",
         "instructions": "Take with plenty of water and avoid driving after the dose" if note else ""}
        for i in range(1, n + 1)
    ]


# ------------------------------------------------------------ prescription
@pytest.mark.parametrize("position", ["left", "right", "top"])
def test_rx_sixty_medicines_with_notes_split_across_pages(svc, position):
    rx = _rx(items=_meds(60), lab_tests=[{"test_name": f"Test {i}", "status": "ordered"} for i in range(40)])
    buf = svc.generate_prescription_pdf(
        rx, HOSPITAL, include_header=False, vitals_layout="show", vitals_position=position,
        pdf_layout={"sections": {"prescription": {"medicine_notes": True}}},
    )
    pages = _pages(buf)
    assert len(pages) >= 2
    text = _text(buf)
    assert "Medicine 1" in text and "Medicine 60" in text
    # The medicines header row repeats on every page the table spans.
    assert text.count("Medicine Name") >= 2


def test_rx_top_vitals_with_all_values_empty(svc):
    rx = _rx(vitals={"vital_signs": {"blood_pressure": "", "heart_rate": None}})
    buf = svc.generate_prescription_pdf(rx, HOSPITAL, vitals_layout="show", vitals_position="top")
    assert "No vitals recorded" in _text(buf)


def test_rx_side_vitals_with_all_values_empty(svc):
    rx = _rx(vitals={"vital_signs": {"blood_pressure": ""}})
    buf = svc.generate_prescription_pdf(rx, HOSPITAL, vitals_layout="show", vitals_position="left")
    assert "No vitals recorded" in _text(buf)


def test_rx_huge_diagnosis_and_instructions_split(svc):
    rx = _rx(diagnosis=_words(8000, "d"), notes=_words(8000, "n"),
             consultation={"chief_complaint": _words(500, "c"), "follow_up_date": "2026-02-01"})
    buf = svc.generate_prescription_pdf(rx, HOSPITAL, vitals_position="top")
    assert len(_pages(buf)) > 5
    text = _text(buf)
    assert "d7999" in text and "n7999" in text


def test_rx_newlines_and_none_fields(svc):
    rx = _rx(diagnosis="Line one\nLine two", notes="Step A\nStep B",
             doctor_specialization=None, patient_phone=None, referred_by=None,
             consultation={"examination_findings": "Chest clear\nNo edema"},
             items=[{"medicine_name": "A&B <Syrup>", "dosage": None, "duration": None,
                     "frequency_schedule": None, "food_timing": None}])
    buf = svc.generate_prescription_pdf(rx, {"name": None}, vitals_position="left")
    lines = [ln.strip() for ln in _text(buf).splitlines()]
    assert "Line two" in lines and "Step B" in lines
    assert "No edema" in lines
    text = _text(buf)
    assert "A&B <Syrup>" in text
    assert "Blood\nPressure" in text or "Blood Pressure" not in text  # BP label wraps by <br/>
    assert "None" not in text
    assert "HOSPITAL" in text


def test_rx_top_vitals_grid_fits_its_cell(svc, monkeypatch):
    seen = []
    orig = ps.Table.__init__

    def spy(self, data, *a, **k):
        orig(self, data, *a, **k)
        seen.append(self)

    monkeypatch.setattr(ps.Table, "__init__", spy)
    svc.generate_prescription_pdf(_rx(), HOSPITAL, vitals_position="top")
    def _first(cell):
        return cell[0] if isinstance(cell, (list, tuple)) and cell else cell

    outer = [t for t in seen if len(t._colWidths) == 1 and len(t._cellvalues) == 2
             and isinstance(_first(t._cellvalues[1][0]), ps.Table)]
    assert outer
    inner = _first(outer[0]._cellvalues[1][0])
    assert sum(inner._colWidths) <= outer[0]._colWidths[0] - 4 + 0.01


# ----------------------------------------------------------------- OPD bill
def _opd(**over):
    data = {
        "bill_number": "B-1", "bill_date": "2026-01-01T10:00:00", "patient_name": "P",
        "mrn": "M1", "payment_method": "Cash",
        "items": [{"item_name": "Consultation", "total_price": 500}],
        "subtotal": 500, "discount_amount": 0, "tax_amount": 0, "amount_paid": 500,
        "balance_due": 0, "total_amount": 500,
    }
    data.update(over)
    return data


@pytest.mark.parametrize("detailed", [True, False])
def test_opd_bill_none_and_string_amounts(svc, detailed):
    bill = _opd(items=[{"item_name": "X", "total_price": None}, {"item_name": "Y", "total_price": "250.5"}],
                subtotal=None, discount_amount=None, tax_amount="10", amount_paid=None,
                balance_due="260.50", total_amount=None)
    buf = svc.generate_bill_pdf(bill, {"name": None}, detailed_billing=detailed)
    text = _text(buf)
    assert "250.50" in text and "260.50" in text
    assert "HOSPITAL" in text


def test_opd_bill_long_notes_and_newlines(svc):
    buf = svc.generate_bill_pdf(_opd(notes=_words(8000, "x")), HOSPITAL)
    assert len(_pages(buf)) > 3
    assert "x7999" in _text(buf)
    lines = [ln.strip() for ln in _text(svc.generate_bill_pdf(_opd(notes="First\nSecond"), HOSPITAL)).splitlines()]
    assert "Second" in lines


def test_opd_bill_many_items_repeat_header(svc):
    items = [{"item_name": f"Item {i}", "total_price": 10} for i in range(120)]
    pages = _pages(svc.generate_bill_pdf(_opd(items=items), HOSPITAL))
    assert len(pages) >= 2
    assert "Description" in (pages[1].extract_text() or "")


def test_opd_bill_amount_in_words(svc):
    text = _text(svc.generate_bill_pdf(_opd(total_amount=1575.5), HOSPITAL))
    assert "One Thousand Five Hundred Seventy Five and Fifty Paise Only" in " ".join(text.split())


# ------------------------------------------------------------------ IP bill
def _ip(**over):
    data = {
        "bill_number": "IP-1", "bill_date": "2026-01-01", "status": "final", "bill_subtype": "final",
        "patient": {"name": "P", "mrn": "M", "address": "12 Gandhi Street", "village": "Rampur",
                    "district": "Guntur"},
        "admission": {"admission_number": "A1", "ward": "General", "room_number": 101,
                      "bed_label": 3, "admitting_doctor": None},
        "items": [{"description": "Room", "qty": 2, "rate": "1,000", "amount": "2000"}],
        "subtotal": 2000, "total": 2000,
        "deposits": [{"amount": None, "deposit_number": None}, {"amount": "500", "method": "upi"}],
        "deposits_total": 500, "prepared_by_name": "Clerk",
    }
    data.update(over)
    return data


def test_ip_bill_int_room_none_amounts_and_street_address(svc):
    bill = _ip(items=[{"description": "Room\nDay 1", "qty": None, "rate": None, "amount": None},
                      {"description": "Lab", "qty": 1, "rate": "abc", "amount": "300"}],
               subtotal=None, discount="10", tax=None, total=None, balance_due=None, payer_share=None)
    buf = svc.generate_inpatient_bill_pdf(bill, {"name": None})
    text = _text(buf)
    flat = " ".join(text.split())
    assert "General / 101 / 3" in flat
    assert "12 Gandhi Street, Rampur, Guntur" in flat
    assert "Day 1" in text and "HOSPITAL" in text


def test_ip_bill_address_not_duplicated(svc):
    bill = _ip()
    bill["patient"]["address"] = "12 Gandhi Street, Rampur"
    flat = " ".join(_text(svc.generate_inpatient_bill_pdf(bill, HOSPITAL)).split())
    assert "12 Gandhi Street, Rampur, Guntur" in flat
    assert flat.count("Rampur") == 1


def test_ip_bill_amount_in_words_uses_total(svc):
    flat = " ".join(_text(svc.generate_inpatient_bill_pdf(_ip(total=2000, balance_due=1500), HOSPITAL)).split())
    assert "Rupees Two Thousand Only" in flat


def test_ip_bill_many_items_repeat_header(svc):
    items = [{"description": f"Charge {i}", "qty": 1, "rate": 10, "amount": 10} for i in range(150)]
    pages = _pages(svc.generate_inpatient_bill_pdf(_ip(items=items), HOSPITAL))
    assert len(pages) >= 2
    assert "Description" in (pages[1].extract_text() or "")


# --------------------------------------------------------------- lab report
def _lab(**over):
    data = {
        "patient_name": "P", "patient_gender": "Female", "mrn": "M", "order_number": "L-1",
        "test_name": "CBC", "test_code": "CBC01",
        "results": [{"parameter_name": "Hb", "value": "13", "unit": "g/dL", "reference_range": "12-16"}],
        "technician_name": "Tech",
    }
    data.update(over)
    return data


def test_lab_report_long_single_line_interpretation_wraps(svc):
    words = _words(300, "i")
    buf = svc.generate_lab_report_pdf(_lab(interpretation=words, test_description=_words(300, "r")), HOSPITAL)
    lines = _text(buf).splitlines()
    first = next(i for i, ln in enumerate(lines) if "i0000" in ln)
    last = next(i for i, ln in enumerate(lines) if "i0299" in ln)
    assert last > first  # wrapped onto several lines, not one clipped line
    assert any("r0299" in ln for ln in lines)


def test_lab_report_huge_interpretation_splits(svc):
    buf = svc.generate_lab_report_pdf(_lab(interpretation=_words(8000, "i")), HOSPITAL)
    assert len(_pages(buf)) > 3
    assert "i7999" in _text(buf)


def test_lab_report_none_fields_and_newlines(svc):
    buf = svc.generate_lab_report_pdf(
        _lab(test_name=None, test_code=None, technician_name=None, patient_phone=None,
             interpretation="Normal\nNo action"),
        {"name": None}, lab_config={"provider_name": None},
    )
    text = _text(buf)
    lines = [ln.strip() for ln in text.splitlines()]
    assert "No action" in lines
    assert "None" not in text


def _png(path, size=(400, 100)):
    from PIL import Image as PILImage
    PILImage.new("RGB", size, (200, 30, 30)).save(path)


def _image_count(buf):
    n = 0
    for page in _pages(buf):
        res = page.get("/Resources") or {}
        xo = res.get("/XObject") or {}
        n += sum(1 for k in xo if xo[k].get_object().get("/Subtype") == "/Image")
    return n


def test_lab_report_signature_without_header(svc, tmp_path, monkeypatch):
    monkeypatch.setattr(ps, "_get_uploads_base", lambda: str(tmp_path))
    _png(tmp_path / "sig.png", (300, 60))
    buf = svc.generate_lab_report_pdf(
        _lab(), HOSPITAL, include_header=False,
        lab_config={"signature_image": "/uploads/sig.png", "pathologist_name": "Dr. Path"},
    )
    assert _image_count(buf) == 1
    assert "Dr. Path" in _text(buf)


def test_logo_keeps_aspect_and_bad_logo_is_skipped(svc, tmp_path, monkeypatch):
    monkeypatch.setattr(ps, "_get_uploads_base", lambda: str(tmp_path))
    _png(tmp_path / "logo.png", (400, 100))
    (tmp_path / "bad.png").write_bytes(b"not an image")
    seen = []
    orig = ps.Image.__init__

    def spy(self, *a, **k):
        orig(self, *a, **k)
        seen.append(self)

    monkeypatch.setattr(ps.Image, "__init__", spy)
    hi = dict(HOSPITAL, logo_url="/uploads/logo.png")
    for gen, data in ((svc.generate_bill_pdf, _opd()), (svc.generate_inpatient_bill_pdf, _ip()),
                      (svc.generate_prescription_pdf, _rx()), (svc.generate_lab_report_pdf, _lab())):
        seen.clear()
        assert _image_count(gen(data, hi)) == 1
        img = seen[0]
        assert abs(img.drawWidth / img.drawHeight - 4.0) < 0.01
        bad = dict(HOSPITAL, logo_url="/uploads/bad.png")
        assert _image_count(gen(data, bad)) == 0
