"""Schedule H / H1 drug sales register in the usual fixed-width pharmacy layout.

The page is plain Courier text, 132 characters wide, so the screen preview and
the PDF print exactly the same lines.
"""
from __future__ import annotations

import io
import re
import textwrap
from datetime import date
from typing import Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session, selectinload

from app.models.pharmacy import Medicine, PharmacySale, PharmacySaleItem
from app.services.collection_by_method import day_range
from app.services.pharmacy_margin import kept_ratio

SCHEDULES = {
    "h_h1": ("Schedule H & H1 Drugs", (Medicine.is_schedule_h, Medicine.is_schedule_h1)),
    "h1": ("Schedule H1 Drugs", (Medicine.is_schedule_h1,)),
    "h": ("Schedule H Drugs", (Medicine.is_schedule_h,)),
    "all": ("All Medicines", ()),
}

WIDTH = 132
HEADING_WIDTH = 80  # the title block is centred over the first 80 columns
RULE = "-" * WIDTH
# Column starts: S.No 0, bill 6, doctor/patient 19, medicine 52, type 78,
# qty (right aligned) 82-88, batch 90, maker 103, expiry 113, signature 123.
COLUMNS = (
    "S.No. B.No/Date    Doctor/Patient Name & Address    Medicine Name            Type"
    "     Qty Batchno      Mfg. By   Expiry    Signature"
)
BILL_WIDTH, PARTY_WIDTH = 12, 32

_TYPES = {
    "TAB": "TAB", "TABS": "TAB", "TABLET": "TAB", "TABLETS": "TAB",
    "CAP": "CAP", "CAPS": "CAP", "CAPSULE": "CAP", "CAPSULES": "CAP",
    "SYP": "SYP", "SYR": "SYP", "SYRUP": "SYP", "SUSP": "SYP", "SUSPENSION": "SYP",
    "INJ": "INJ", "INJECTION": "INJ", "VIAL": "INJ", "AMP": "INJ", "AMPOULE": "INJ",
    "DROP": "DRP", "DROPS": "DRP", "CREAM": "CRM", "OINT": "ONT", "OINTMENT": "ONT", "GEL": "GEL",
    "LOTION": "LOT", "POWDER": "PWD", "SACHET": "SAC", "INHALER": "INH", "SPRAY": "SPR",
}


def _medicine_type(med: Medicine) -> str:
    """Three-letter form from the dosage form, else from a word in the name."""
    form = (med.dosage_form or "").strip().upper()
    if form:
        return _TYPES.get(form) or form[:3]
    for word in re.findall(r"[A-Z]+", (med.name or "").upper()):
        if word in _TYPES:
            return _TYPES[word]
    return ""


def _type_and_qty(item: PharmacySaleItem, med: Medicine) -> tuple[str, str]:
    """Whole strips print as STR; anything else as the units taken from stock."""
    units = float(item.quantity or 0) + float(item.free_quantity or 0)
    strips = float(item.sale_qty_strips or 0)
    per_strip = max(1, int(med.strip_conversion_factor or 1))
    if strips > 0 and not item.sale_qty_tabs and abs(strips * per_strip - units) < 0.001:
        return "STR", f"{strips:g}"
    return _medicine_type(med), f"{units:.10g}"


def _clean(value) -> str:
    """One printable line: the PDF's Courier font only covers Windows-1252."""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text.encode("cp1252", "replace").decode("cp1252")


def _party_lines(sale: PharmacySale) -> list[str]:
    lines = [f"Dr:{_clean(sale.doctor_name)}"[:PARTY_WIDTH]]
    if _clean(sale.doctor_number):
        lines.append(f"Regno.:{_clean(sale.doctor_number)}"[:PARTY_WIDTH])
    lines.append(f"Pt:{_clean(sale.patient_name)}"[:PARTY_WIDTH])
    if _clean(sale.patient_phone):
        lines.append(f"Ph:{_clean(sale.patient_phone)}"[:PARTY_WIDTH])
    return lines + textwrap.wrap(_clean(sale.patient_address), PARTY_WIDTH)


def _medicine_line(item: PharmacySaleItem) -> str:
    med, batch = item.medicine, item.batch
    kind, qty = _type_and_qty(item, med)
    maker = med.company.name if med.company and med.company.name else med.manufacturer
    expiry = batch.expiry_date.strftime("%b,%Y") if batch and batch.expiry_date else ""
    return (
        f"{_clean(med.name)[:25]:<25} {kind:<3} {qty:>7} "
        f"{_clean(batch.batch_number if batch else '')[:12]:<12} {_clean(maker)[:9]:<9} {expiry}"
    )


def _bill_lines(sale: PharmacySale) -> list[str]:
    # "SALE-" is dropped so the number fits its column; longer ones wrap.
    number = _clean(sale.sale_number).removeprefix("SALE-")
    return (textwrap.wrap(number, BILL_WIDTH) or [""]) + [sale.sale_date.strftime("%d/%m/%Y")]


def _sale_block(serial: int, sale: PharmacySale, items: list) -> list[str]:
    left, middle = _bill_lines(sale), _party_lines(sale)
    right = [_medicine_line(it) for it in items]
    out = []
    for i in range(max(len(left), len(middle), len(right))):
        def cell(col):
            return col[i] if i < len(col) else ""
        number = str(serial) if i == 0 else ""
        out.append(f"{number:>5} {cell(left):<{BILL_WIDTH}} {cell(middle):<{PARTY_WIDTH}} {cell(right)}".rstrip())
    return out


def h1_register(
    db: Session, hospital_id: int, d_from: date, d_to: date, *,
    schedule: str, name: str, address: str, store_id: Optional[int] = None,
) -> dict:
    """Completed sales of the chosen drugs, oldest first. Voided bills are left out."""
    title, flags = SCHEDULES[schedule]
    q = db.query(PharmacySale).filter(
        PharmacySale.hospital_id == hospital_id,
        PharmacySale.status == "completed",
        day_range(PharmacySale.sale_date, d_from, d_to),
    )
    if store_id is not None:
        q = q.filter(PharmacySale.store_id == store_id)
    if flags:
        q = q.filter(PharmacySale.items.any(PharmacySaleItem.medicine.has(or_(*(f.is_(True) for f in flags)))))
    items = selectinload(PharmacySale.items)
    q = q.options(
        items.joinedload(PharmacySaleItem.medicine).joinedload(Medicine.company),
        items.joinedload(PharmacySaleItem.batch),
    ).order_by(func.date(PharmacySale.sale_date), PharmacySale.sale_number, PharmacySale.id)

    lines = [
        _clean(name)[:HEADING_WIDTH].center(HEADING_WIDTH).rstrip(),
        _clean(address)[:HEADING_WIDTH].center(HEADING_WIDTH).rstrip(),
        f"({title} - From {d_from:%d/%m/%Y} to {d_to:%d/%m/%Y})".center(HEADING_WIDTH).rstrip(),
        "(SALES)".center(HEADING_WIDTH).rstrip(),
        RULE, COLUMNS, RULE,
    ]
    count, total = 0, 0.0
    for sale in q:
        wanted = [it for it in sale.items if not flags or any(getattr(it.medicine, f.key) for f in flags)]
        if not wanted:
            continue
        if count:
            lines.append("")
        count += 1
        lines += _sale_block(count, sale, wanted)
        total += sum(float(it.line_total or 0) for it in wanted) * kept_ratio(sale)
    if not count:
        lines.append("No sales found".center(WIDTH).rstrip())
    lines += [RULE, f"{'Total :':>90}{total:>12.2f}", RULE, "*** End of Report ***"]

    marked = None
    if flags:
        marked = db.query(func.count(Medicine.id)).filter(
            Medicine.hospital_id == hospital_id, or_(*(f.is_(True) for f in flags)),
        ).scalar()
    return {"lines": lines, "bills": count, "total": round(total, 2), "marked_medicines": marked}


def register_pdf(lines: list[str]) -> io.BytesIO:
    """A4 portrait, Courier 7pt on a 10.5pt line, like the printed register."""
    from reportlab.pdfgen import canvas
    left, first, bottom, step = 20.75, 816.99, 29.0, 10.5
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, pagesize=(594.75, 841.5))
    pdf.setTitle("Schedule H / H1 Drug Register")
    pdf.setFont("Courier", 7)
    y = first - 3 * step  # page 1 starts three lines lower
    for line in lines:
        if y < bottom:
            pdf.showPage()
            pdf.setFont("Courier", 7)
            y = first
        pdf.drawString(left, y, line)
        y -= step
    pdf.save()
    buf.seek(0)
    return buf
