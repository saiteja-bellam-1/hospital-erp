"""Additional pharmacy reports (work package A1).

Mounted under /api/pharmacy in main.py. Read-only registers:

- GET /reports/sale-returns         sale-return register (+ /pdf)
- GET /reports/purchase-returns     purchase-return register (+ /pdf)
- GET /reports/discount-register    per-invoice or per-cashier discounts (+ /pdf)
- GET /reports/void-register        voids / cancellations / revokes (+ /pdf)

All guarded by the pharmacy `view_reports` permission, hospital-scoped and
store-filtered via resolve_report_store_filter (same as the reports in
pharmacy.py).
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func as sa_func, or_
from sqlalchemy.orm import Session

from config.database import get_db
from app.models.pharmacy import (
    PharmacyDebitNote,
    PharmacyPurchase,
    PharmacyPurchaseReturn,
    PharmacySale,
    PharmacySaleReturn,
    PharmacyStore,
    PharmacySupplier,
    PharmacySupplierCreditNote,
)
from app.models.user import User
from app.routes.pharmacy import (
    _date_range,
    _hospital_info_for_pdf,
    _pdf_response,
    _report_pdf_meta,
    _report_period,
)
from app.services.pharmacy_store_service import resolve_report_store_filter
from app.utils.auth import Modules
from app.utils.dependencies import require_feature_permission
from app.utils.pdf_service import pdf_service
from app.utils.pdf_settings import pdf_gen_kwargs

router = APIRouter()

_VIEW_REPORTS = require_feature_permission(Modules.PHARMACY, "view_reports")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _user_names(db: Session, ids) -> Dict[int, str]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    out: Dict[int, str] = {}
    for uid, fn, ln, un in db.query(User.id, User.first_name, User.last_name, User.username).filter(
        User.id.in_(ids),
    ).all():
        out[uid] = f"{fn or ''} {ln or ''}".strip() or un
    return out


def _store_names(db: Session, hospital_id: int) -> Dict[int, str]:
    return dict(db.query(PharmacyStore.id, PharmacyStore.name).filter(
        PharmacyStore.hospital_id == hospital_id,
    ).all())


def _r2(v) -> float:
    return round(float(v or 0), 2)


def _totals_row(rows: List[dict], label_key: str, sum_keys: List[str], label: str = "TOTAL") -> dict:
    tot = {label_key: label}
    for k in sum_keys:
        tot[k] = round(sum(float(r.get(k) or 0) for r in rows), 2)
    return tot


def _fmt_date(v) -> str:
    if v is None:
        return "—"
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, date):
        return v.isoformat()
    return str(v)


def _pdf(db: Session, user: User, *, title: str, period, columns, rows=None,
         sections=None, store_id: Optional[int] = None, meta: Optional[dict] = None,
         filename: str):
    hi = _hospital_info_for_pdf(db, user.hospital_id)
    buf = pdf_service.generate_pharmacy_report_pdf(
        title=title, period=period, columns=columns, rows=rows, sections=sections,
        hospital_info=hi, **pdf_gen_kwargs(db, user.hospital_id, 'pharmacy_report'),
        meta=_report_pdf_meta(db, user, store_id, meta),
    )
    return _pdf_response(buf, filename)


# ---------------------------------------------------------------------------
# Sale-return register
# ---------------------------------------------------------------------------

class SaleReturnRegisterRow(BaseModel):
    id: int
    return_number: str
    return_date: date
    sale_number: Optional[str] = None
    patient_name: Optional[str] = None
    patient_phone: Optional[str] = None
    doctor_name: Optional[str] = None
    store_name: Optional[str] = None
    items_count: int
    subtotal: float
    discount_total: float
    taxable_value: float
    tax_total: float
    grand_total: float
    settlement_method: Optional[str] = None
    settlement_amount: float
    status: str
    reason: Optional[str] = None
    confirmed_by_name: Optional[str] = None


@router.get("/reports/sale-returns", response_model=List[SaleReturnRegisterRow])
def sale_return_register(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    store_id: Optional[int] = None,
    patient: Optional[str] = Query(None, description="Matches patient name / phone / IP id"),
    status: str = Query("confirmed", pattern="^(confirmed|draft|cancelled|all)$"),
    db: Session = Depends(get_db),
    current_user: User = Depends(_VIEW_REPORTS),
):
    hid = current_user.hospital_id
    report_store = resolve_report_store_filter(db, current_user, store_id)
    q = db.query(PharmacySaleReturn).filter(PharmacySaleReturn.hospital_id == hid)
    if status != "all":
        q = q.filter(PharmacySaleReturn.status == status)
    if report_store is not None:
        q = q.filter(PharmacySaleReturn.store_id == report_store)
    if date_from:
        q = q.filter(PharmacySaleReturn.return_date >= date_from)
    if date_to:
        q = q.filter(PharmacySaleReturn.return_date <= date_to)
    if patient and patient.strip():
        like = f"%{patient.strip()}%"
        q = q.filter(or_(
            PharmacySaleReturn.patient_name.ilike(like),
            PharmacySaleReturn.patient_phone.ilike(like),
            PharmacySaleReturn.patient_ip_id.ilike(like),
        ))
    rets = q.order_by(PharmacySaleReturn.return_date.asc(), PharmacySaleReturn.id.asc()).all()

    sale_ids = {r.sale_id for r in rets if r.sale_id}
    sale_nums = dict(db.query(PharmacySale.id, PharmacySale.sale_number).filter(
        PharmacySale.id.in_(sale_ids),
    ).all()) if sale_ids else {}
    names = _user_names(db, {r.confirmed_by for r in rets})
    stores = _store_names(db, hid)

    out: List[SaleReturnRegisterRow] = []
    for r in rets:
        grand = _r2(r.grand_total)
        tax = _r2(r.tax_total)
        out.append(SaleReturnRegisterRow(
            id=r.id, return_number=r.return_number, return_date=r.return_date,
            sale_number=sale_nums.get(r.sale_id),
            patient_name=r.patient_name, patient_phone=r.patient_phone,
            doctor_name=r.doctor_name, store_name=stores.get(r.store_id),
            items_count=len(r.items),
            subtotal=_r2(r.subtotal), discount_total=_r2(r.discount_total),
            # grand_total is tax-inclusive in both modes (line_total carries tax)
            taxable_value=round(grand - tax, 2), tax_total=tax, grand_total=grand,
            settlement_method=r.settlement_method,
            settlement_amount=_r2(r.settlement_amount),
            status=r.status, reason=r.reason,
            confirmed_by_name=names.get(r.confirmed_by),
        ))
    return out


_SALE_RETURN_SUM_KEYS = ["subtotal", "discount_total", "taxable_value", "tax_total",
                         "grand_total", "settlement_amount"]


@router.get("/reports/sale-returns/pdf")
def sale_return_register_pdf(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    store_id: Optional[int] = None,
    patient: Optional[str] = None,
    status: str = Query("confirmed", pattern="^(confirmed|draft|cancelled|all)$"),
    db: Session = Depends(get_db),
    current_user: User = Depends(_VIEW_REPORTS),
):
    rows = [r.model_dump() for r in sale_return_register(
        date_from=date_from, date_to=date_to, store_id=store_id, patient=patient,
        status=status, db=db, current_user=current_user,
    )]
    if rows:
        rows.append(_totals_row(rows, "return_number", _SALE_RETURN_SUM_KEYS))
    cols = [
        {"key": "return_number", "label": "Return #", "width": 1.4},
        {"key": "return_date", "label": "Date", "width": 1, "formatter": _fmt_date},
        {"key": "sale_number", "label": "Sale #", "width": 1.4},
        {"key": "patient_name", "label": "Patient", "width": 2},
        {"key": "subtotal", "label": "Subtotal", "align": "RIGHT", "width": 1.1},
        {"key": "discount_total", "label": "Discount", "align": "RIGHT", "width": 1},
        {"key": "taxable_value", "label": "Taxable", "align": "RIGHT", "width": 1.1},
        {"key": "tax_total", "label": "Tax", "align": "RIGHT", "width": 1},
        {"key": "grand_total", "label": "Total", "align": "RIGHT", "width": 1.1},
        {"key": "settlement_method", "label": "Refund via", "width": 0.9},
        {"key": "settlement_amount", "label": "Refunded", "align": "RIGHT", "width": 1.1},
        {"key": "reason", "label": "Reason", "width": 1.8},
    ]
    meta = {"Status": status}
    if patient:
        meta["Patient"] = patient
    return _pdf(db, current_user, title="SALE RETURN REGISTER",
                period=_report_period(date_from, date_to), columns=cols, rows=rows,
                store_id=store_id, meta=meta, filename="pharmacy_sale_returns.pdf")


# ---------------------------------------------------------------------------
# Purchase-return register
# ---------------------------------------------------------------------------

class PurchaseReturnRegisterRow(BaseModel):
    id: int
    return_number: str
    return_date: date
    supplier_id: int
    supplier_name: Optional[str] = None
    supplier_gstin: Optional[str] = None
    purchase_number: Optional[str] = None
    supplier_invoice: Optional[str] = None
    store_name: Optional[str] = None
    items_count: int
    subtotal: float
    total_discount: float
    taxable_value: float
    total_tax: float
    grand_total: float
    credit_note_total: float
    debit_note_total: float
    status: str
    reason: Optional[str] = None


_PR_INACTIVE = ("draft", "cancelled")


@router.get("/reports/purchase-returns", response_model=List[PurchaseReturnRegisterRow])
def purchase_return_register(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    store_id: Optional[int] = None,
    supplier_id: Optional[int] = None,
    supplier: Optional[str] = Query(None, description="Matches supplier name"),
    status: str = Query("active", description="active (excl. draft/cancelled) | all | <exact status>"),
    db: Session = Depends(get_db),
    current_user: User = Depends(_VIEW_REPORTS),
):
    hid = current_user.hospital_id
    report_store = resolve_report_store_filter(db, current_user, store_id)
    q = db.query(PharmacyPurchaseReturn, PharmacySupplier).outerjoin(
        PharmacySupplier, PharmacySupplier.id == PharmacyPurchaseReturn.supplier_id,
    ).filter(PharmacyPurchaseReturn.hospital_id == hid)
    if status == "active":
        q = q.filter(PharmacyPurchaseReturn.status.notin_(_PR_INACTIVE))
    elif status != "all":
        q = q.filter(PharmacyPurchaseReturn.status == status)
    if report_store is not None:
        q = q.filter(PharmacyPurchaseReturn.store_id == report_store)
    if date_from:
        q = q.filter(PharmacyPurchaseReturn.return_date >= date_from)
    if date_to:
        q = q.filter(PharmacyPurchaseReturn.return_date <= date_to)
    if supplier_id is not None:
        q = q.filter(PharmacyPurchaseReturn.supplier_id == supplier_id)
    if supplier and supplier.strip():
        q = q.filter(PharmacySupplier.name.ilike(f"%{supplier.strip()}%"))
    pairs = q.order_by(PharmacyPurchaseReturn.return_date.asc(), PharmacyPurchaseReturn.id.asc()).all()

    rids = [r.id for r, _ in pairs]
    cn_map: dict = {}
    dn_map: dict = {}
    if rids:
        cn_map = dict(db.query(
            PharmacySupplierCreditNote.purchase_return_id,
            sa_func.coalesce(sa_func.sum(PharmacySupplierCreditNote.amount), 0),
        ).filter(PharmacySupplierCreditNote.purchase_return_id.in_(rids)).group_by(
            PharmacySupplierCreditNote.purchase_return_id,
        ).all())
        dn_map = dict(db.query(
            PharmacyDebitNote.purchase_return_id,
            sa_func.coalesce(sa_func.sum(PharmacyDebitNote.amount), 0),
        ).filter(
            PharmacyDebitNote.purchase_return_id.in_(rids),
            PharmacyDebitNote.status == "issued",
        ).group_by(PharmacyDebitNote.purchase_return_id).all())
    pids = {r.purchase_id for r, _ in pairs if r.purchase_id}
    purchases = {
        pid: (num, inv) for pid, num, inv in db.query(
            PharmacyPurchase.id, PharmacyPurchase.purchase_number, PharmacyPurchase.invoice_number,
        ).filter(PharmacyPurchase.id.in_(pids)).all()
    } if pids else {}
    stores = _store_names(db, hid)

    out: List[PurchaseReturnRegisterRow] = []
    for r, sup in pairs:
        grand = _r2(r.grand_total)
        tax = _r2(r.total_tax)
        pnum, pinv = purchases.get(r.purchase_id, (None, None))
        cn_total = float(cn_map.get(r.id) or 0)
        if not cn_total and r.supplier_credit_note_amount:
            # legacy single-CN column predates the credit-note table
            cn_total = float(r.supplier_credit_note_amount or 0)
        out.append(PurchaseReturnRegisterRow(
            id=r.id, return_number=r.return_number, return_date=r.return_date,
            supplier_id=r.supplier_id,
            supplier_name=sup.name if sup else None,
            supplier_gstin=(sup.gstin_no or sup.gstin) if sup else None,
            purchase_number=pnum, supplier_invoice=pinv,
            store_name=stores.get(r.store_id),
            items_count=len(r.items),
            subtotal=_r2(r.subtotal), total_discount=_r2(r.total_discount),
            taxable_value=round(grand - tax, 2), total_tax=tax, grand_total=grand,
            credit_note_total=round(cn_total, 2),
            debit_note_total=round(float(dn_map.get(r.id) or 0), 2),
            status=r.status, reason=r.reason,
        ))
    return out


_PR_SUM_KEYS = ["subtotal", "total_discount", "taxable_value", "total_tax", "grand_total",
                "credit_note_total", "debit_note_total"]


@router.get("/reports/purchase-returns/pdf")
def purchase_return_register_pdf(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    store_id: Optional[int] = None,
    supplier_id: Optional[int] = None,
    supplier: Optional[str] = None,
    status: str = "active",
    db: Session = Depends(get_db),
    current_user: User = Depends(_VIEW_REPORTS),
):
    rows = [r.model_dump() for r in purchase_return_register(
        date_from=date_from, date_to=date_to, store_id=store_id, supplier_id=supplier_id,
        supplier=supplier, status=status, db=db, current_user=current_user,
    )]
    if rows:
        rows.append(_totals_row(rows, "return_number", _PR_SUM_KEYS))
    cols = [
        {"key": "return_number", "label": "Return #", "width": 1.4},
        {"key": "return_date", "label": "Date", "width": 1, "formatter": _fmt_date},
        {"key": "supplier_name", "label": "Supplier", "width": 2.2},
        {"key": "supplier_gstin", "label": "GSTIN", "width": 1.4},
        {"key": "purchase_number", "label": "Purchase #", "width": 1.3},
        {"key": "taxable_value", "label": "Taxable", "align": "RIGHT", "width": 1.1},
        {"key": "total_tax", "label": "Tax", "align": "RIGHT", "width": 1},
        {"key": "grand_total", "label": "Total", "align": "RIGHT", "width": 1.1},
        {"key": "credit_note_total", "label": "Supplier CN", "align": "RIGHT", "width": 1.1},
        {"key": "debit_note_total", "label": "Debit Note", "align": "RIGHT", "width": 1.1},
        {"key": "status", "label": "Status", "width": 1.2},
    ]
    meta = {"Status": status}
    if supplier:
        meta["Supplier"] = supplier
    return _pdf(db, current_user, title="PURCHASE RETURN REGISTER",
                period=_report_period(date_from, date_to), columns=cols, rows=rows,
                store_id=store_id, meta=meta, filename="pharmacy_purchase_returns.pdf")


# ---------------------------------------------------------------------------
# Discount register
# ---------------------------------------------------------------------------

class DiscountRegisterRow(BaseModel):
    # group_by=invoice → one row per sale; group_by=cashier → one row per cashier
    bucket: str                        # sale number or cashier name
    sale_id: Optional[int] = None
    sale_date: Optional[datetime] = None
    cashier_id: Optional[int] = None
    cashier_name: Optional[str] = None
    patient_name: Optional[str] = None
    invoices_count: int = 1
    gross_amount: float                # subtotal before any discount
    line_discount: float
    bill_discount: float
    discount_total: float
    discount_pct: float                # discount_total / gross_amount * 100
    max_discount_pct: Optional[float] = None   # cashier rows only
    grand_total: float


def _discount_rows(
    db: Session, user: User, *, date_from, date_to, store_id, cashier_id, min_discount_pct,
):
    report_store = resolve_report_store_filter(db, user, store_id)
    q = db.query(PharmacySale).filter(
        PharmacySale.hospital_id == user.hospital_id,
        PharmacySale.status == "completed",
        PharmacySale.discount_total > 0,
    )
    if report_store is not None:
        q = q.filter(PharmacySale.store_id == report_store)
    start, end = _date_range(date_from, date_to)
    if start:
        q = q.filter(PharmacySale.sale_date >= start)
    if end:
        q = q.filter(PharmacySale.sale_date <= end)
    if cashier_id is not None:
        q = q.filter(PharmacySale.created_by == cashier_id)
    sales = q.order_by(PharmacySale.sale_date.asc(), PharmacySale.id.asc()).all()
    names = _user_names(db, {s.created_by for s in sales})
    rows = []
    for s in sales:
        gross = float(s.subtotal or 0)
        disc = float(s.discount_total or 0)
        bill = float(s.bill_discount_amount or 0)
        pct = (disc / gross * 100.0) if gross > 0 else 0.0
        if min_discount_pct and pct + 1e-9 < float(min_discount_pct):
            continue
        rows.append({
            "sale": s, "cashier_name": names.get(s.created_by),
            "gross": gross, "disc": disc, "bill": bill, "pct": pct,
        })
    return rows


@router.get("/reports/discount-register", response_model=List[DiscountRegisterRow])
def discount_register(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    group_by: str = Query("invoice", pattern="^(invoice|cashier)$"),
    store_id: Optional[int] = None,
    cashier_id: Optional[int] = None,
    min_discount_pct: float = Query(0.0, ge=0, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(_VIEW_REPORTS),
):
    """Discounted completed sales. `discount_total` on a sale already includes
    the flat bill discount; `line_discount` is the per-line portion."""
    raw = _discount_rows(db, current_user, date_from=date_from, date_to=date_to,
                         store_id=store_id, cashier_id=cashier_id,
                         min_discount_pct=min_discount_pct)
    if group_by == "invoice":
        return [DiscountRegisterRow(
            bucket=x["sale"].sale_number, sale_id=x["sale"].id, sale_date=x["sale"].sale_date,
            cashier_id=x["sale"].created_by, cashier_name=x["cashier_name"],
            patient_name=x["sale"].patient_name, invoices_count=1,
            gross_amount=_r2(x["gross"]), line_discount=_r2(x["disc"] - x["bill"]),
            bill_discount=_r2(x["bill"]), discount_total=_r2(x["disc"]),
            discount_pct=round(x["pct"], 2), grand_total=_r2(x["sale"].grand_total),
        ) for x in raw]

    agg: dict = {}
    for x in raw:
        cid = x["sale"].created_by
        a = agg.setdefault(cid, {"name": x["cashier_name"], "n": 0, "gross": 0.0, "disc": 0.0,
                                 "bill": 0.0, "grand": 0.0, "max": 0.0})
        a["n"] += 1
        a["gross"] += x["gross"]
        a["disc"] += x["disc"]
        a["bill"] += x["bill"]
        a["grand"] += float(x["sale"].grand_total or 0)
        a["max"] = max(a["max"], x["pct"])
    out = [DiscountRegisterRow(
        bucket=a["name"] or "(unknown)", cashier_id=cid, cashier_name=a["name"],
        invoices_count=a["n"], gross_amount=_r2(a["gross"]),
        line_discount=_r2(a["disc"] - a["bill"]), bill_discount=_r2(a["bill"]),
        discount_total=_r2(a["disc"]),
        discount_pct=round(a["disc"] / a["gross"] * 100.0, 2) if a["gross"] > 0 else 0.0,
        max_discount_pct=round(a["max"], 2), grand_total=_r2(a["grand"]),
    ) for cid, a in agg.items()]
    out.sort(key=lambda r: r.bucket)
    return out


@router.get("/reports/discount-register/pdf")
def discount_register_pdf(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    group_by: str = Query("invoice", pattern="^(invoice|cashier)$"),
    store_id: Optional[int] = None,
    cashier_id: Optional[int] = None,
    min_discount_pct: float = Query(0.0, ge=0, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(_VIEW_REPORTS),
):
    """Always prints the per-cashier summary; adds the invoice list when
    group_by=invoice."""
    kw = dict(date_from=date_from, date_to=date_to, store_id=store_id, cashier_id=cashier_id,
              min_discount_pct=min_discount_pct, db=db, current_user=current_user)
    pct_fmt = lambda v: "—" if v is None else f"{float(v):.2f}%"  # noqa: E731
    sum_keys = ["gross_amount", "line_discount", "bill_discount", "discount_total", "grand_total"]

    cashier_rows = [r.model_dump() for r in discount_register(group_by="cashier", **kw)]
    if cashier_rows:
        tot = _totals_row(cashier_rows, "bucket", sum_keys)
        tot["invoices_count"] = sum(int(r["invoices_count"] or 0) for r in cashier_rows)
        tot["discount_pct"] = (round(tot["discount_total"] / tot["gross_amount"] * 100.0, 2)
                               if tot["gross_amount"] else 0.0)
        tot["max_discount_pct"] = max((r["max_discount_pct"] or 0) for r in cashier_rows)
        cashier_rows.append(tot)
    sections = [{
        "title": "Per-cashier totals",
        "columns": [
            {"key": "bucket", "label": "Cashier", "width": 2.5},
            {"key": "invoices_count", "label": "Invoices", "align": "RIGHT", "width": 1},
            {"key": "gross_amount", "label": "Gross", "align": "RIGHT", "width": 1.4},
            {"key": "line_discount", "label": "Line Disc.", "align": "RIGHT", "width": 1.3},
            {"key": "bill_discount", "label": "Bill Disc.", "align": "RIGHT", "width": 1.3},
            {"key": "discount_total", "label": "Total Disc.", "align": "RIGHT", "width": 1.3},
            {"key": "discount_pct", "label": "Avg %", "align": "RIGHT", "width": 1, "formatter": pct_fmt},
            {"key": "max_discount_pct", "label": "Max %", "align": "RIGHT", "width": 1, "formatter": pct_fmt},
            {"key": "grand_total", "label": "Billed", "align": "RIGHT", "width": 1.4},
        ],
        "rows": cashier_rows,
    }]
    if group_by == "invoice":
        inv_rows = [r.model_dump() for r in discount_register(group_by="invoice", **kw)]
        if inv_rows:
            tot = _totals_row(inv_rows, "bucket", sum_keys)
            tot["discount_pct"] = (round(tot["discount_total"] / tot["gross_amount"] * 100.0, 2)
                                   if tot["gross_amount"] else 0.0)
            inv_rows.append(tot)
        sections.append({
            "title": "Discounted invoices",
            "columns": [
                {"key": "bucket", "label": "Invoice #", "width": 1.5},
                {"key": "sale_date", "label": "Date", "width": 1.4, "formatter": _fmt_date},
                {"key": "cashier_name", "label": "Cashier", "width": 1.6},
                {"key": "patient_name", "label": "Patient", "width": 1.8},
                {"key": "gross_amount", "label": "Gross", "align": "RIGHT", "width": 1.1},
                {"key": "line_discount", "label": "Line Disc.", "align": "RIGHT", "width": 1.1},
                {"key": "bill_discount", "label": "Bill Disc.", "align": "RIGHT", "width": 1.1},
                {"key": "discount_total", "label": "Total Disc.", "align": "RIGHT", "width": 1.1},
                {"key": "discount_pct", "label": "Disc %", "align": "RIGHT", "width": 0.9, "formatter": pct_fmt},
                {"key": "grand_total", "label": "Billed", "align": "RIGHT", "width": 1.1},
            ],
            "rows": inv_rows,
        })
    meta = {"Min discount %": f"{min_discount_pct:g}"}
    return _pdf(db, current_user, title="DISCOUNT REGISTER",
                period=_report_period(date_from, date_to), columns=None, sections=sections,
                store_id=store_id, meta=meta, filename="pharmacy_discount_register.pdf")


# ---------------------------------------------------------------------------
# Void / cancellation register
# ---------------------------------------------------------------------------

class VoidRegisterRow(BaseModel):
    doc_type: str                 # sale_void | sale_return_cancel | purchase_return_cancel | purchase_revoke
    doc_id: int
    doc_number: str
    doc_date: Optional[date] = None
    event_at: Optional[datetime] = None   # when it was voided / cancelled / revoked
    created_by_name: Optional[str] = None
    actioned_by_name: Optional[str] = None
    party: Optional[str] = None           # patient (sales) or supplier (purchases)
    store_name: Optional[str] = None
    amount: float
    reason: Optional[str] = None


_VOID_DOC_TYPES = ("sale_void", "sale_return_cancel", "purchase_return_cancel", "purchase_revoke")


def _in_range(q, col, start, end):
    if start:
        q = q.filter(col >= start)
    if end:
        q = q.filter(col <= end)
    return q


@router.get("/reports/void-register", response_model=List[VoidRegisterRow])
def void_register(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    doc_type: str = Query("all", pattern="^(all|sale_void|sale_return_cancel|purchase_return_cancel|purchase_revoke)$"),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_VIEW_REPORTS),
):
    """Voided POS sales plus cancelled sale/purchase returns and revoked
    purchases, filtered on the date the void/cancel happened."""
    hid = current_user.hospital_id
    report_store = resolve_report_store_filter(db, current_user, store_id)
    start, end = _date_range(date_from, date_to)
    want = set(_VOID_DOC_TYPES) if doc_type == "all" else {doc_type}
    raw: list = []

    if "sale_void" in want:
        q = db.query(PharmacySale).filter(PharmacySale.hospital_id == hid, PharmacySale.status == "voided")
        if report_store is not None:
            q = q.filter(PharmacySale.store_id == report_store)
        # legacy rows may lack voided_at — fall back to the sale date
        q = _in_range(q, sa_func.coalesce(PharmacySale.voided_at, PharmacySale.sale_date), start, end)
        for s in q.all():
            raw.append(dict(
                doc_type="sale_void", doc_id=s.id, doc_number=s.sale_number,
                doc_date=s.sale_date.date() if s.sale_date else None,
                event_at=s.voided_at, created_by=s.created_by, actioned_by=s.voided_by,
                party=s.patient_name, store_id=s.store_id, amount=s.grand_total, reason=s.void_reason,
            ))

    if "sale_return_cancel" in want:
        q = db.query(PharmacySaleReturn).filter(
            PharmacySaleReturn.hospital_id == hid, PharmacySaleReturn.status == "cancelled",
        )
        if report_store is not None:
            q = q.filter(PharmacySaleReturn.store_id == report_store)
        q = _in_range(q, PharmacySaleReturn.cancelled_at, start, end)
        for r in q.all():
            raw.append(dict(
                doc_type="sale_return_cancel", doc_id=r.id, doc_number=r.return_number,
                doc_date=r.return_date, event_at=r.cancelled_at, created_by=r.created_by,
                actioned_by=r.cancelled_by, party=r.patient_name, store_id=r.store_id,
                amount=r.grand_total, reason=r.cancel_reason,
            ))

    if "purchase_return_cancel" in want:
        q = db.query(PharmacyPurchaseReturn, PharmacySupplier).outerjoin(
            PharmacySupplier, PharmacySupplier.id == PharmacyPurchaseReturn.supplier_id,
        ).filter(
            PharmacyPurchaseReturn.hospital_id == hid, PharmacyPurchaseReturn.status == "cancelled",
        )
        if report_store is not None:
            q = q.filter(PharmacyPurchaseReturn.store_id == report_store)
        q = _in_range(q, PharmacyPurchaseReturn.cancelled_at, start, end)
        for r, sup in q.all():
            raw.append(dict(
                doc_type="purchase_return_cancel", doc_id=r.id, doc_number=r.return_number,
                doc_date=r.return_date, event_at=r.cancelled_at, created_by=r.created_by,
                actioned_by=r.cancelled_by, party=sup.name if sup else None, store_id=r.store_id,
                amount=r.grand_total, reason=r.cancel_reason,
            ))

    if "purchase_revoke" in want:
        q = db.query(PharmacyPurchase, PharmacySupplier).outerjoin(
            PharmacySupplier, PharmacySupplier.id == PharmacyPurchase.supplier_id,
        ).filter(
            PharmacyPurchase.hospital_id == hid,
            PharmacyPurchase.status.in_(("revoked", "revoked_partial")),
        )
        if report_store is not None:
            q = q.filter(PharmacyPurchase.store_id == report_store)
        q = _in_range(q, PharmacyPurchase.revoked_at, start, end)
        for p, sup in q.all():
            raw.append(dict(
                doc_type="purchase_revoke", doc_id=p.id, doc_number=p.purchase_number,
                doc_date=p.entry_date, event_at=p.revoked_at, created_by=p.created_by,
                actioned_by=p.revoked_by, party=sup.name if sup else None, store_id=p.store_id,
                amount=p.grand_total, reason=p.revoke_reason,
            ))

    names = _user_names(db, {x["created_by"] for x in raw} | {x["actioned_by"] for x in raw})
    stores = _store_names(db, hid)
    out = [VoidRegisterRow(
        doc_type=x["doc_type"], doc_id=x["doc_id"], doc_number=x["doc_number"],
        doc_date=x["doc_date"], event_at=x["event_at"],
        created_by_name=names.get(x["created_by"]), actioned_by_name=names.get(x["actioned_by"]),
        party=x["party"], store_name=stores.get(x["store_id"]),
        amount=_r2(x["amount"]), reason=x["reason"],
    ) for x in raw]
    out.sort(key=lambda r: (r.event_at or datetime.min, r.doc_type, r.doc_id))
    return out


@router.get("/reports/void-register/pdf")
def void_register_pdf(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    doc_type: str = Query("all", pattern="^(all|sale_void|sale_return_cancel|purchase_return_cancel|purchase_revoke)$"),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_VIEW_REPORTS),
):
    rows = [r.model_dump() for r in void_register(
        date_from=date_from, date_to=date_to, doc_type=doc_type, store_id=store_id,
        db=db, current_user=current_user,
    )]
    if rows:
        rows.append(_totals_row(rows, "doc_type", ["amount"]))
    labels = {
        "sale_void": "Sale void", "sale_return_cancel": "Sale return cancel",
        "purchase_return_cancel": "Purchase return cancel", "purchase_revoke": "Purchase revoke",
    }
    cols = [
        {"key": "doc_type", "label": "Type", "width": 1.5, "formatter": lambda v: labels.get(v, v or "—")},
        {"key": "doc_number", "label": "Doc #", "width": 1.4},
        {"key": "doc_date", "label": "Doc Date", "width": 1, "formatter": _fmt_date},
        {"key": "event_at", "label": "Voided At", "width": 1.4, "formatter": _fmt_date},
        {"key": "created_by_name", "label": "Created By", "width": 1.4},
        {"key": "actioned_by_name", "label": "Voided By", "width": 1.4},
        {"key": "party", "label": "Patient / Supplier", "width": 1.8},
        {"key": "amount", "label": "Amount", "align": "RIGHT", "width": 1.1},
        {"key": "reason", "label": "Reason", "width": 2.2},
    ]
    return _pdf(db, current_user, title="VOID / CANCELLATION REGISTER",
                period=_report_period(date_from, date_to), columns=cols, rows=rows,
                store_id=store_id, meta={"Type": labels.get(doc_type, "All")},
                filename="pharmacy_void_register.pdf")
