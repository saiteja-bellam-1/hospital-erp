"""Bills and receipts for 80 mm and 58 mm thermal rolls.

Each builder takes the same data dict as its A4 generator in pdf_service and
follows the same rules for which totals are shown, so the two papers can never
disagree about money. Output is one page as long as the bill.

The hospital name is always printed: a roll has no pre-printed letterhead, so
the "letterhead off" setting (blank gap for stationery) does not apply here.
"""
from __future__ import annotations

import os
from io import BytesIO
from typing import Any, Callable, Dict, List, Optional, Tuple

from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

from app.utils.barcode_draw import fit_label_symbol
from app.utils.print_paper import THERMAL_WIDTHS_MM
from app.utils.svg_canvas import SvgCanvas, paint_drawing, print_page_html

REGULAR, BOLD = "Helvetica", "Helvetica-Bold"

DEFAULT_RECEIPT_OPTIONS = {
    "show_logo": False,
    "footer_text": "Thank you. Get well soon.",
    # Blank tail so the last line clears the cutter / tear bar.
    "feed_mm": 8.0,
}


def normalize_receipt_options(raw: Any) -> Dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULT_RECEIPT_OPTIONS)
    if "show_logo" in data:
        out["show_logo"] = bool(data["show_logo"])
    if data.get("footer_text") is not None:
        out["footer_text"] = str(data["footer_text"]).strip()[:200]
    try:
        out["feed_mm"] = max(0.0, min(40.0, float(data.get("feed_mm", out["feed_mm"]))))
    except (TypeError, ValueError):
        pass
    return out


def _text(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())


class Receipt:
    """Collects lines top to bottom, then draws them once the length is known."""

    def __init__(self, paper: str):
        self.width_mm = THERMAL_WIDTHS_MM[paper]
        narrow = self.width_mm < 70
        # Heads print 72 mm of an 80 mm roll and 48 mm of a 58 mm roll.
        self.margin = (5.0 if narrow else 4.0) * mm
        self.inner = self.width_mm * mm - 2 * self.margin
        self.size = 7.5 if narrow else 8.5
        self._blocks: List[Tuple[float, Callable]] = []

    # -- layout helpers
    def _wrap(self, text: Any, font: str, size: float, width: float) -> List[str]:
        lines: List[str] = []
        current = ""
        for word in _text(text).split(" "):
            candidate = f"{current} {word}".strip()
            if stringWidth(candidate, font, size) <= width:
                current = candidate
                continue
            if current:
                lines.append(current)
            while stringWidth(word, font, size) > width and len(word) > 1:
                cut = len(word) - 1
                while cut > 1 and stringWidth(word[:cut], font, size) > width:
                    cut -= 1
                lines.append(word[:cut])
                word = word[cut:]
            current = word
        if current:
            lines.append(current)
        return lines

    def _add(self, height: float, draw: Callable) -> None:
        self._blocks.append((height, draw))

    # -- content
    def gap(self, height_mm: float = 1.0) -> None:
        self._add(height_mm * mm, lambda c, top: None)

    def rule(self, solid: bool = False) -> None:
        def draw(c, top):
            c.setLineWidth(0.8)
            c.setDash([] if solid else [2, 2])
            y = top - 1.1 * mm
            c.line(self.margin, y, self.margin + self.inner, y)
            c.setDash([])
        self._add(2.2 * mm, draw)

    def text(self, value: Any, *, bold=False, scale=1.0, align="left") -> None:
        font, size = (BOLD if bold else REGULAR), self.size * scale
        for line in self._wrap(value, font, size, self.inner):
            def draw(c, top, line=line):
                c.setFont(font, size)
                y = top - size * 0.95
                if align == "center":
                    c.drawCentredString(self.margin + self.inner / 2, y, line)
                else:
                    c.drawString(self.margin, y, line)
            self._add(size * 1.25, draw)

    def pair(self, left: Any, right: Any, *, bold=False, scale=1.0) -> None:
        """Left text (wrapped) with a right-aligned amount on its last line."""
        font, size = (BOLD if bold else REGULAR), self.size * scale
        right = _text(right)
        right_w = stringWidth(right, font, size)
        lines = self._wrap(left, font, size, self.inner - right_w - 2 * mm) or [""]
        for index, line in enumerate(lines):
            last = index == len(lines) - 1

            def draw(c, top, line=line, last=last):
                c.setFont(font, size)
                y = top - size * 0.95
                c.drawString(self.margin, y, line)
                if last:
                    c.drawRightString(self.margin + self.inner, y, right)
            self._add(size * 1.25, draw)

    def field(self, label: str, value: Any) -> None:
        if _text(value):
            self.text(f"{label}: {_text(value)}")

    def banner(self, value: str) -> None:
        """Boxed notice for VOIDED / CANCELLED / INTERIM (a watermark would
        turn to mush on a 1-bit head)."""
        size = self.size * 1.5
        height = size * 1.7

        def draw(c, top):
            c.setLineWidth(1.4)
            left, right, bottom = self.margin + 1, self.margin + self.inner - 1, top - height + 2
            for x1, y1, x2, y2 in ((left, top - 2, right, top - 2), (left, bottom, right, bottom),
                                   (left, bottom, left, top - 2), (right, bottom, right, top - 2)):
                c.line(x1, y1, x2, y2)
            c.setFont(BOLD, size)
            c.drawCentredString(self.margin + self.inner / 2, bottom + (height - 4 - size * 0.72) / 2, value)
        self._add(height, draw)
        self.gap()

    def image(self, path: str, max_height_mm: float = 14.0) -> None:
        try:
            width_px, height_px = ImageReader(path).getSize()
            scale = min(self.inner * 0.6 / width_px, max_height_mm * mm / height_px)
        except Exception:
            return
        w, h = width_px * scale, height_px * scale
        self._add(h + 1.5 * mm, lambda c, top: c.drawImage(
            path, self.margin + (self.inner - w) / 2, top - h, w, h, mask="auto"))

    def barcode(self, value: Any) -> None:
        symbol = fit_label_symbol([_text(value)], bars_width=self.inner, bars_height=9 * mm, qr_size=18 * mm)
        if symbol is None:
            return
        w, h = symbol.drawing.width, symbol.drawing.height
        self.gap()
        self._add(h, lambda c, top: paint_drawing(c, symbol.drawing, self.margin + (self.inner - w) / 2, top - h))
        self.text(value, align="center", scale=0.9)

    # -- output
    def render(self, *, html: bool, feed_mm: float, title: str) -> bytes:
        self.gap(max(1.0, feed_mm))
        top_pad = 2.0 * mm
        height = top_pad + sum(h for h, _ in self._blocks)
        width = self.width_mm * mm
        buf = BytesIO()
        c = SvgCanvas(width, height) if html else canvas.Canvas(buf, pagesize=(width, height))
        top = height - top_pad
        for block_h, draw in self._blocks:
            draw(c, top)
            top -= block_h
        if html:
            return print_page_html([c.markup()], self.width_mm, height / mm, title=title).encode("utf-8")
        c.setTitle(title)
        c.save()
        return buf.getvalue()


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------

def _svc():
    # Imported late: pdf_service imports this module.
    from app.utils import pdf_service
    return pdf_service


def _header(r: Receipt, hospital: Dict[str, Any], title: str, options: Dict[str, Any]) -> None:
    svc = _svc()
    if options["show_logo"] and hospital.get("logo_url"):
        relative = str(hospital["logo_url"]).lstrip("/")
        if relative.startswith("uploads/"):
            relative = relative[len("uploads/"):]
        path = os.path.join(svc._get_uploads_base(), relative)
        if os.path.isfile(path):
            r.image(path)
    r.text(_text(hospital.get("name") or "HOSPITAL").upper(), bold=True, scale=1.35, align="center")
    r.text(hospital.get("hospital_subname"), align="center")
    r.text(hospital.get("address"), align="center", scale=0.92)
    if _text(hospital.get("phone")):
        r.text(f"Ph: {_text(hospital['phone'])}", align="center", scale=0.92)
    if _text(hospital.get("gstin")):
        r.text(f"GSTIN: {_text(hospital['gstin'])}", align="center", scale=0.92)
    if _text(hospital.get("drug_license_number")):
        r.text(f"D.L. No: {_text(hospital['drug_license_number'])}", align="center", scale=0.92)
    r.gap()
    r.text(title, bold=True, scale=1.1, align="center")
    r.rule()


def _item(r: Receipt, name: Any, amount: Any, detail: str = "") -> None:
    money = _svc()._money
    if detail:
        r.text(name)
        r.pair(f"  {detail}", money(amount))
    else:
        r.pair(name, money(amount))


def _qty(value: Any) -> str:
    return f"{value:g}" if isinstance(value, (int, float)) else _text(value)


def _items_heading(r: Receipt) -> None:
    r.rule()
    r.pair("Item", "Amount (Rs.)", bold=True)
    r.rule()


def _bill(r: Receipt, d: Dict[str, Any], hospital, opts, kw) -> None:
    svc = _svc()
    on, num, money = svc._section_on, svc._num, svc._money
    _header(r, hospital, "RECEIPT CUM REQUISITION", opts)
    if d.get("token_number") and on("bill", "token"):
        r.text(f"TOKEN  {d['token_number']}", bold=True, scale=1.8, align="center")
        r.gap()
    r.field("Bill No", d.get("bill_number"))
    r.field("Date", svc._fmt_bill_date(d.get("bill_date"), empty="") or svc._fmt_bill_date(svc.system_now()))
    r.field("Name", d.get("patient_name"))
    r.field("Age / Gender", svc._age_gender_str(d, gender=d.get("patient_gender", "")))
    r.field("MRN", d.get("mrn"))
    if on("bill", "phone"):
        r.field("Phone", d.get("patient_phone"))
    if on("bill", "address"):
        r.field("Address", svc._patient_address_line(d))
    if on("bill", "referral"):
        if d.get("doctor_name"):
            r.field("Doctor", d["doctor_name"])
        else:
            r.field("Referred By", d.get("referred_by") or "Self")
    r.field("Pay Mode", d.get("payment_method") or "Cash")
    for label, value in svc._extra_lines("bill", svc._bill_extra_specs(d)):
        r.field(label, value)
    _items_heading(r)
    for item in d.get("items") or []:
        detail = []
        if on("bill", "item_code") and _text(item.get("item_code")):
            detail.append(_text(item["item_code"]))
        if on("bill", "quantity") and item.get("quantity") is not None:
            detail.append(f"Qty {_qty(item['quantity'])}")
        _item(r, item.get("item_name"), item.get("total_price"), "  ".join(detail))
    r.rule()

    detailed = kw.get("detailed_billing", True)
    subtotal, discount = num(d.get("subtotal")), num(d.get("discount_amount"))
    tax, paid, balance = num(d.get("tax_amount")), num(d.get("amount_paid")), num(d.get("balance_due"))
    net = num(d.get("total_amount"), None)
    if net is None:
        net = round(subtotal + tax - discount, 2)
    if detailed or discount > 0 or tax > 0:
        r.pair("Sub Total", money(subtotal))
        if discount > 0:
            r.pair("Discount", f"- {money(discount)}")
        if tax:
            r.pair("Tax", money(tax))
    r.pair("TOTAL", f"Rs. {money(net)}", bold=True, scale=1.25)
    # Same rule as the A4 bill: compact layouts still show money that is owed.
    if not d.get("hide_payment_summary") and (detailed or balance > 0.005):
        r.pair("Paid", money(paid))
        r.pair("Balance", money(balance), bold=balance > 0.005)
    if on("bill", "amount_in_words"):
        r.gap()
        r.text(svc._amount_in_words(net), scale=0.92)
    r.field("Notes", d.get("notes"))
    if kw.get("include_footer", True):
        r.field("Prepared by", d.get("prepared_by"))
    if kw.get("show_patient_barcode") and _text(d.get("mrn")):
        r.barcode(d["mrn"])


def _inpatient_bill(r: Receipt, d: Dict[str, Any], hospital, opts, kw) -> None:
    svc = _svc()
    on, num, money = svc._section_on, svc._num, svc._money
    patient, adm = d.get("patient") or {}, d.get("admission") or {}
    subtype = _text(d.get("bill_subtype")).lower()
    _header(r, hospital, "INPATIENT BILL", opts)
    if _text(d.get("status")).lower() == "cancelled":
        r.banner("CANCELLED")
    elif subtype == "charges to date":
        r.banner("NOT FINAL")
    elif subtype == "interim":
        r.banner("INTERIM")
    r.field("Bill No", d.get("bill_number"))
    r.field("Date", svc._fmt_bill_date(d.get("bill_date"), empty="") or svc._fmt_bill_date(svc.system_now()))
    r.field("Name", patient.get("name"))
    r.field("Age / Gender", svc._age_gender_str(patient, gender=patient.get("gender", ""), age_key="age"))
    r.field("MRN", patient.get("mrn"))
    if on("bill", "phone"):
        r.field("Phone", patient.get("phone"))
    r.field("Admission No", adm.get("admission_number"))
    r.field("Room / Bed", " / ".join(p for p in (_text(adm.get("room_number")), _text(adm.get("bed_label"))) if p))
    r.field("Admitted", svc._fmt_bill_date(adm.get("admitted_at"), empty=""))
    r.field("Discharged", svc._fmt_bill_date(adm.get("discharged_at"), empty=""))
    r.field("Doctor", adm.get("attending_doctor") or adm.get("admitting_doctor"))
    r.field("Payer", adm.get("payer"))
    _items_heading(r)
    for item in d.get("items") or []:
        qty = item.get("qty")
        detail = f"{_qty(qty)} x {money(item.get('rate'))}" if qty is not None and num(qty) != 1 else ""
        _item(r, item.get("description"), item.get("amount"), detail)
    r.rule()

    deposits = d.get("deposits") or []
    if deposits:
        r.text("Deposits / Payments Received", bold=True)
        for dep in deposits:
            amount = num(dep.get("amount"))
            refund = dep.get("deposit_type") == "refund" or amount < 0
            label = " ".join(p for p in (_text(dep.get("deposit_number")), _text(dep.get("date")),
                                         _text(dep.get("method")).title()) if p)
            r.pair(label, f"({money(abs(amount))})" if refund else money(amount))
        r.rule()

    subtotal, discount, tax = num(d.get("subtotal")), num(d.get("discount")), num(d.get("tax"))
    total = num(d.get("total"), None) or subtotal - discount + tax
    deposits_total, payer_share = num(d.get("deposits_total")), num(d.get("payer_share"))
    balance = num(d.get("balance_due"), None)
    if balance is None:
        balance = total - payer_share - deposits_total
    if discount > 0 or tax > 0:
        r.pair("Sub Total", money(subtotal))
        if discount > 0:
            r.pair("Discount", f"- {money(discount)}")
        if tax > 0:
            r.pair("Tax", money(tax))
    r.pair("BILL TOTAL", f"Rs. {money(total)}", bold=True, scale=1.25)
    if kw.get("detailed_billing", True):
        if payer_share > 0.01:
            r.pair("Payer share", money(payer_share))
        r.pair("Deposits", money(deposits_total))
        r.pair("Refund Due" if balance < -0.01 else "Balance", money(abs(balance)), bold=True)
    if on("bill", "amount_in_words"):
        r.gap()
        r.text(svc._amount_in_words(total), scale=0.92)
    r.field("Prepared by", d.get("prepared_by_name"))


def _expiry(value: Any) -> str:
    text = str(value or "")[:10]
    parts = text.split("-")
    return f"{parts[1]}/{parts[0][2:]}" if len(parts) == 3 and len(parts[0]) == 4 else text


def _pharmacy_sale(r: Receipt, d: Dict[str, Any], hospital, opts, kw) -> None:
    svc = _svc()
    num, money = svc._num, svc._money
    pay = _text(d.get("payment_type") or "cash").lower()
    _header(r, hospital, "CREDIT BILL" if pay == "credit" else "CASH BILL", opts)
    voided = d.get("status") == "voided"
    if voided:
        r.banner("VOIDED")
        r.field("Reason", d.get("void_reason") or "no reason recorded")
    r.field("Bill No", d.get("sale_number"))
    r.field("Date", svc._fmt_bill_date(d.get("sale_date"), empty=""))
    r.field("Patient", d.get("patient_name"))
    r.field("MRN", d.get("uhid"))
    r.field("Doctor", d.get("doctor_name"))
    r.field("Payment", pay.replace("_", " ").upper())
    _items_heading(r)
    for item in d.get("items") or []:
        qty = _text(item.get("qty_display")) or _qty(num(item.get("quantity")))
        r.text(item.get("medicine_name"))
        info = [f"B: {_text(item['batch_number'])}" if _text(item.get("batch_number")) else "",
                f"Exp: {_expiry(item.get('expiry_date'))}" if item.get("expiry_date") else "",
                f"HSN: {_text(item['hsn_code'])}" if _text(item.get("hsn_code")) else ""]
        gst = num(item.get("sgst_pct")) + num(item.get("cgst_pct"))
        if gst:
            info.append(f"GST {gst:g}%")
        r.text("  " + "  ".join(p for p in info if p), scale=0.88)
        r.pair(f"  {qty} x {money(item.get('rate'))}", money(item.get("line_total")))
    r.rule()
    grand = d.get("grand_total")
    total = num(d["total_amt"] if d.get("total_amt") is not None else grand)
    net = num(d["net_amt"] if d.get("net_amt") is not None else grand)
    paid = num(d.get("paid_amt")) if d.get("paid_amt") is not None else net
    balance = num(d.get("balance_due"))
    r.pair("Total", money(total))
    if num(d.get("discount_total")) > 0:
        r.pair("Discount", money(d.get("discount_total")))
    if num(d.get("sgst_tax")) or num(d.get("cgst_tax")):
        r.pair("SGST", money(d.get("sgst_tax")))
        r.pair("CGST", money(d.get("cgst_tax")))
    r.pair("NET AMOUNT", f"Rs. {money(net)}", bold=True, scale=1.25)
    r.pair("Paid", money(paid))
    if balance > 0.005:
        r.pair("Balance", money(balance), bold=True)
    r.field("Prepared by", d.get("prepared_by"))
    r.rule()
    for line in ("Goods once sold will be exchanged within one week only.",
                 "Loose tablets will not be taken back. No cash returns."):
        r.text(line, scale=0.85)


def _canteen_sale(r: Receipt, d: Dict[str, Any], hospital, opts, kw) -> None:
    svc = _svc()
    num, money = svc._num, svc._money
    _header(r, hospital, "CANTEEN SALE RECEIPT", opts)
    if d.get("status") == "voided":
        r.banner("VOIDED")
        r.field("Reason", d.get("void_reason"))
    r.field("Sale #", d.get("sale_number"))
    r.field("Date", svc._fmt_bill_date(d.get("sale_date"), empty=""))
    r.field("Customer", d.get("customer_name") or "Walk-in")
    r.field("Phone", d.get("customer_phone"))
    r.field("Payment", _text(d.get("payment_type")).upper())
    _items_heading(r)
    for item in d.get("items") or []:
        _item(r, item.get("item_name"), item.get("line_total"),
              f"{_qty(item.get('quantity'))} x {money(item.get('unit_price'))}")
    r.rule()
    if num(d.get("discount_amount")) > 0:
        r.pair("Subtotal", money(d.get("subtotal")))
        r.pair("Discount", f"- {money(d.get('discount_amount'))}")
    r.pair("TOTAL", f"Rs. {money(d.get('grand_total'))}", bold=True, scale=1.25)
    if num(d.get("balance_due")) > 0.005:
        r.pair("Paid", money(d.get("amount_paid")))
        r.pair("Balance", money(d.get("balance_due")), bold=True)
    r.field("Notes", d.get("notes"))


def _deposit(r: Receipt, d: Dict[str, Any], hospital, opts, kw) -> None:
    svc = _svc()
    refund = _text(d.get("deposit_type")).lower() == "refund"
    amount = abs(svc._num(d.get("amount")))
    _header(r, hospital, "REFUND RECEIPT" if refund else "ADVANCE DEPOSIT RECEIPT", opts)
    r.field("Receipt No", d.get("deposit_number"))
    r.field("Date", svc._fmt_bill_date(d.get("received_at"), empty="") or svc._fmt_bill_date(svc.system_now()))
    r.field("Name", d.get("patient_name"))
    r.field("Phone", d.get("patient_phone"))
    r.field("MRN", d.get("mrn"))
    r.field("Admission No", d.get("admission_number"))
    r.field("Type", _text(d.get("deposit_type")).title())
    r.field("Pay Mode", _text(d.get("payment_method")).title() or "Cash")
    r.field("Reference", d.get("reference_number"))
    r.rule()
    r.pair("REFUNDED" if refund else "RECEIVED", f"Rs. {svc._money(amount)}", bold=True, scale=1.25)
    r.gap()
    r.text(svc._amount_in_words(amount), scale=0.92)
    r.field("Notes", d.get("notes"))
    r.field("Received by" if not refund else "Paid by", d.get("received_by_name"))


def _signature(r: Receipt, label: str) -> None:
    r.gap(9)
    r.rule(solid=True)
    r.text(label, scale=0.92)


def _refund(r: Receipt, d: Dict[str, Any], hospital, opts, kw) -> None:
    svc = _svc()
    _header(r, hospital, "REFUND RECEIPT", opts)
    r.field("Refund No", d.get("refund_number"))
    r.field("Date", d.get("refund_date"))
    r.field("Name", d.get("patient_name"))
    r.field("Phone", d.get("patient_phone"))
    r.field("Bill No", d.get("bill_number"))
    r.field("Original Payment", d.get("original_payment_number"))
    if svc._num(d.get("original_amount")):
        r.field("Original Amount", f"Rs. {svc._money(d.get('original_amount'))}")
    r.field("Pay Mode", _text(d.get("payment_method")).title())
    r.rule()
    r.pair("REFUNDED", f"Rs. {svc._money(d.get('amount'))}", bold=True, scale=1.25)
    r.gap()
    r.text(svc._amount_in_words(d.get("amount")), scale=0.92)
    r.field("Reason", d.get("reason"))
    _signature(r, "Patient / Attendant")


def _credit_note(r: Receipt, d: Dict[str, Any], hospital, opts, kw) -> None:
    svc = _svc()
    _header(r, hospital, "CREDIT NOTE", opts)
    r.field("Credit Note No", d.get("credit_note_number"))
    r.field("Date", d.get("credit_note_date"))
    r.field("Name", d.get("patient_name"))
    r.field("Phone", d.get("patient_phone"))
    r.field("Against Bill", d.get("parent_bill_number"))
    if svc._num(d.get("parent_bill_total")):
        r.field("Bill Total", f"Rs. {svc._money(d.get('parent_bill_total'))}")
    if d.get("items"):
        _items_heading(r)
        for item in d["items"]:
            _item(r, item.get("name"), item.get("total"),
                  f"{_qty(item.get('qty'))} x {svc._money(item.get('unit_price'))}")
    r.rule()
    r.pair("TOTAL CREDITED", f"Rs. {svc._money(d.get('amount'))}", bold=True, scale=1.2)
    r.field("Reason", d.get("reason"))
    _signature(r, "Patient / Attendant")


def _pharmacy_document(r: Receipt, d: Dict[str, Any], hospital, opts, kw) -> None:
    """Sales-return credit note (the only customer-facing document of this kind)."""
    svc = _svc()
    num, money = svc._num, svc._money
    _header(r, hospital, d.get("document_title") or "PHARMACY DOCUMENT", opts)
    if _text(d.get("status")).lower() == "cancelled":
        r.banner("CANCELLED")
    r.field("No", d.get("doc_number") or d.get("return_number"))
    r.field("Date", svc._fmt_bill_date(d.get("return_date"), empty=""))
    r.field("Name", d.get("patient_name"))
    r.field("Against Bill", d.get("sale_number"))
    r.field("Settlement", _text(d.get("settlement_method")).replace("_", " ").title())
    _items_heading(r)
    for item in d.get("items") or []:
        rate = item.get("rate") if item.get("rate") is not None else item.get("purchase_rate")
        _item(r, item.get("medicine_name"), item.get("line_total"),
              f"{_qty(num(item.get('quantity')))} x {money(rate)}")
    r.rule()
    r.pair("TOTAL", f"Rs. {money(d.get('grand_total') or d.get('amount'))}", bold=True, scale=1.25)
    r.field("Notes", d.get("reason") or d.get("notes"))


def _dispense_slip(r: Receipt, d: Dict[str, Any], hospital, opts, kw) -> None:
    _header(r, hospital, "DISPENSE SLIP", opts)
    r.field("Rx #", d.get("prescription_number"))
    r.field("Patient", d.get("patient_name"))
    r.field("Doctor", d.get("doctor_name"))
    r.field("Store", d.get("store_name"))
    r.rule()
    r.pair("Medicine", "Qty", bold=True)
    r.rule()
    for line in d.get("lines") or []:
        r.pair(line.get("medicine_name"), _qty(line.get("quantity")))
        if _text(line.get("batch_number")):
            r.text(f"  B: {_text(line['batch_number'])}", scale=0.88)
    r.rule()
    r.field("Dispensed by", d.get("dispensed_by"))
    r.field("Notes", d.get("notes"))


RECEIPT_BUILDERS: Dict[str, Callable] = {
    "generate_bill_pdf": _bill,
    "generate_inpatient_bill_pdf": _inpatient_bill,
    "generate_pharmacy_sale_invoice_pdf": _pharmacy_sale,
    "generate_canteen_sale_receipt_pdf": _canteen_sale,
    "generate_deposit_receipt_pdf": _deposit,
    "generate_refund_receipt_pdf": _refund,
    "generate_credit_note_pdf": _credit_note,
    "generate_pharmacy_document_pdf": _pharmacy_document,
    "generate_pharmacy_dispense_slip_pdf": _dispense_slip,
}


def build_receipt(
    generator: str, data: Dict[str, Any], hospital: Optional[Dict[str, Any]], paper: str,
    *, html: bool, options: Optional[Dict[str, Any]] = None, kwargs: Optional[Dict[str, Any]] = None,
) -> BytesIO:
    opts = normalize_receipt_options(options)
    receipt = Receipt(paper)
    RECEIPT_BUILDERS[generator](receipt, data, hospital or {}, opts, kwargs or {})
    if opts["footer_text"]:
        receipt.gap()
        receipt.text(opts["footer_text"], align="center")
    return BytesIO(receipt.render(html=html, feed_mm=opts["feed_mm"], title="Receipt"))
