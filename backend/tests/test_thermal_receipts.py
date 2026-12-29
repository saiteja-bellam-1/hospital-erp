"""80 mm / 58 mm bills: same money as A4, right page size, chosen per print."""
import re
from datetime import datetime

import pytest

from app.utils import print_preview as samples
from app.utils.pdf_service import pdf_service
from app.utils.pdf_settings import THERMAL_REPORT_KEYS, normalize_bill_paper
from app.utils.print_paper import PrintRequest, _request
from app.utils.thermal_receipt import RECEIPT_BUILDERS

HOSPITAL = {"name": "KT Hospital", "address": "1 Main Road, Guntur", "phone": "0863 1234567", "gstin": "37ABCDE1234F1Z5"}


@pytest.fixture()
def html_print():
    req = PrintRequest(html=True)
    token = _request.set(req)
    yield req
    _request.reset(token)


def lines(buf):
    return re.findall(r"<text[^>]*>([^<]*)</text>", buf.getvalue().decode())


def media_box(pdf):
    return [float(v) for v in re.search(rb"/MediaBox \[ ?([\d. ]+)\]", pdf).group(1).split()]


def test_bill_totals_and_page_size(html_print):
    bill = samples._sample_bill()
    out = pdf_service.generate_bill_pdf(bill, HOSPITAL, paper="80mm")
    text = lines(out)
    assert "Rs. 1,400.00" in text and "- 100.00" in text and "PREVIEW-001" in " ".join(text)
    assert "Tax" not in text  # zero tax is not a line
    assert "size: 80.000mm" in out.getvalue().decode()
    assert html_print.used_paper == "80mm" and html_print.served_html
    assert "₹" not in "".join(text)


def test_compact_bill_still_shows_money_owed(html_print):
    bill = {**samples._sample_bill(), "amount_paid": 400, "balance_due": 1000}
    assert "1,000.00" in lines(pdf_service.generate_bill_pdf(bill, HOSPITAL, paper="58mm", detailed_billing=False))
    bill["hide_payment_summary"] = True
    assert "Balance" not in lines(pdf_service.generate_bill_pdf(bill, HOSPITAL, paper="58mm", detailed_billing=False))


@pytest.mark.parametrize("change,banner", [({"status": "cancelled"}, "CANCELLED"), ({}, "INTERIM"),
                                           ({"bill_subtype": "charges to date"}, "NOT FINAL")])
def test_inpatient_marks(html_print, change, banner):
    text = lines(pdf_service.generate_inpatient_bill_pdf({**samples._sample_inpatient_bill(), **change}, HOSPITAL, paper="80mm"))
    assert banner in text
    assert "900.00" in text  # balance


def test_inpatient_refund_due(html_print):
    bill = {**samples._sample_inpatient_bill(), "deposits_total": 2000, "balance_due": -600}
    text = lines(pdf_service.generate_inpatient_bill_pdf(bill, HOSPITAL, paper="80mm"))
    assert text[text.index("Refund Due") + 1] == "600.00"


def test_voided_pharmacy_sale(html_print):
    sale = {**samples._sample_pharmacy_sale(), "status": "voided", "void_reason": "Wrong patient", "balance_due": 12.5}
    text = lines(pdf_service.generate_pharmacy_sale_invoice_pdf(sale, HOSPITAL, paper="80mm"))
    assert "VOIDED" in text and "Reason: Wrong patient" in text and "12.50" in text
    assert any("37ABCDE1234F1Z5" in t for t in text)


@pytest.mark.parametrize("paper,width", [("80mm", 226.77), ("58mm", 164.41)])
def test_long_names_stay_on_the_paper(paper, width):
    bill = samples._sample_bill()
    bill["items"] = [{"item_name": "Ultrasonography abdomen and pelvis with doppler " * 3 + "X" * 90,
                      "total_price": 1234567.5}] * 40
    token = _request.set(PrintRequest(html=True))
    try:
        html = pdf_service.generate_bill_pdf(bill, HOSPITAL, paper=paper).getvalue().decode()
    finally:
        _request.reset(token)
    for x, anchor, length in re.findall(
            r'<text x="([\d.]+)"[^>]*?(?:text-anchor="(\w+)" )?textLength="([\d.]+)"', html):
        x, length = float(x), float(length)
        left = x - length if anchor == "end" else x - length / 2 if anchor == "middle" else x
        assert left >= 0 and left + length <= width
    pdf = pdf_service.generate_bill_pdf(bill, HOSPITAL, paper=paper).getvalue()
    assert media_box(pdf)[2] == pytest.approx(width, abs=0.1)
    assert len(re.findall(rb"/Type\s*/Page\b", pdf)) == 1  # one continuous slip


def test_standard_paper_is_untouched():
    pdf = pdf_service.generate_bill_pdf(samples._sample_bill(), HOSPITAL, paper="standard").getvalue()
    assert media_box(pdf)[2] == pytest.approx(595.27, abs=0.1)


def test_settings_normalise():
    out = normalize_bill_paper({"default": "80MM", "overrides": {"opd_bill": "58mm", "lab_report": "80mm", "x": 1},
                                "receipt": {"feed_mm": 999}})
    assert out["default"] == "80mm" and out["overrides"] == {"opd_bill": "58mm"}
    assert out["receipt"]["feed_mm"] == 40
    assert normalize_bill_paper("junk")["default"] == "standard"


@pytest.mark.parametrize("report", THERMAL_REPORT_KEYS)
@pytest.mark.parametrize("paper", ["80mm", "58mm"])
def test_every_document_previews_on_a_roll(client, auth_headers, report, paper):
    res = client.post("/api/hospital/print-settings/preview", headers=auth_headers,
                      json={"report_type": report, "bill_paper": {"default": paper}})
    assert res.status_code == 200, res.text
    assert res.headers["x-print-paper"] == paper
    assert media_box(res.content)[2] < 230
    page = client.post("/api/hospital/print-settings/preview?format=html", headers=auth_headers,
                       json={"report_type": report, "bill_paper": {"default": paper}})
    assert page.headers["content-type"].startswith("text/html") and "@page" in page.text


def test_request_beats_setting_and_reports_stay_a4(client, auth_headers):
    url = "/api/hospital/print-settings/preview"
    body = {"report_type": "opd_bill", "bill_paper": {"default": "80mm"}}
    res = client.post(url + "?paper=standard&format=html", json=body, headers=auth_headers)
    assert res.headers["x-print-paper"] == "standard"
    assert res.headers["content-type"].startswith("application/pdf")
    res = client.post(url + "?paper=80mm", json={**body, "report_type": "lab_report"}, headers=auth_headers)
    assert "x-print-paper" not in res.headers and media_box(res.content)[2] > 590


def test_saved_setting_drives_real_bills(client, auth_headers, db_session, seed_data):
    from app.models.billing import Bill, BillItem
    from app.models.patient import Patient
    patient = db_session.query(Patient).filter(Patient.id == seed_data["patient_id"]).first()
    bill = Bill(bill_number=f"B-TH-{datetime.now():%f}", patient_id=patient.id, hospital_id=patient.hospital_id,
                bill_date=datetime.now(), bill_type="procedure", subtotal=500, total_amount=500,
                created_by_id=seed_data["doctor_user_id"])
    db_session.add(bill)
    db_session.flush()
    db_session.add(BillItem(bill_id=bill.id, item_type="procedure", item_name="Dressing", quantity=1,
                            unit_price=500, total_price=500))
    db_session.commit()
    settings, url = "/api/hospital/print-settings", f"/api/hospital/billing/bills/{bill.id}/pdf"
    try:
        saved = client.put(settings, json={"bill_paper": {"default": "80mm"}}, headers=auth_headers)
        assert saved.status_code == 200, saved.text
        assert client.get(settings, headers=auth_headers).json()["bill_paper"]["default"] == "80mm"
        res = client.get(url, headers=auth_headers)
        assert res.status_code == 200, res.text
        assert res.headers["x-print-paper"] == "80mm" and media_box(res.content)[2] < 230
        assert client.get(url + "?paper=standard", headers=auth_headers).headers["x-print-paper"] == "standard"
        assert "Dressing" in client.get(url + "?format=html", headers=auth_headers).text
    finally:
        client.put(settings, json={"bill_paper": {"default": "standard"}}, headers=auth_headers)


def test_every_builder_has_a_generator():
    for name in RECEIPT_BUILDERS:
        assert callable(getattr(pdf_service, name))
