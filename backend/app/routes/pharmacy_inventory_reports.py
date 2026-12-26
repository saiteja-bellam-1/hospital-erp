"""Pharmacy inventory / procurement analytics reports.

Mounted at /api/pharmacy (see main.py). Every report has a JSON endpoint and a
matching ``/pdf`` variant rendered through
``pdf_service.generate_pharmacy_report_pdf`` (multi-section where useful).

Reports
-------
- /reports/expiry                      expired + expiring stock, monthly expiry
                                       loss (ledger write-offs), return-to-supplier list
- /reports/dead-stock                  stock > 0 with no sales in the last N days
- /reports/stock-statement             opening + movements = closing for a date range
- /reports/stock-valuation             qty / value as of a past date
- /reports/reorder-suggestions         velocity-based reorder quantities
- /reports/adjustment-transfer-register stock adjustments / write-offs + transfers
- /reports/supplier-ledger             running supplier statement with opening balance
- /reports/purchase-price-history      per-medicine purchase rate changes
- /reports/rx-conversion               prescriptions written vs dispensed

Units: all stock quantities are base units (tablets / pcs) as stored on
``pharmacy_inventory.quantity_in_stock`` and ``pharmacy_stock_ledger.qty_delta``.
Values at cost use the batch ``cost_price`` (effective cost per base unit).

Historical stock approximation (stock statement / valuation)
-------------------------------------------------------------
Historical quantities are *anchored on current batch stock*: qty at time T =
current qty − Σ ledger deltas recorded after T. This guarantees that
opening + movements = closing and that "closing as of today" equals the live
stock. Caveats:
- Batches are valued at their *current* ``cost_price`` (the ledger carries no
  cost snapshot; purchase edits / transfer merges can change a batch cost).
- Stock changes that never wrote a ledger row (legacy data, deleted legacy
  ledger rows) are attributed to the opening balance of every period.
- Confirmed purchase edits rewrite the original ``purchase`` ledger row in
  place, so edits are reflected on the original purchase date.
- Ledger rows without a batch_id are ignored (current code always sets one).
"""
from collections import defaultdict
from datetime import date, datetime, timedelta
from math import ceil
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func as sa_func, or_
from sqlalchemy.orm import Session

from config.database import get_db
from app.models.hospital import Hospital
from app.models.pharmacy import (
    Medicine,
    PharmacyDebitNote,
    PharmacyInventory,
    PharmacyPurchase,
    PharmacyPurchaseItem,
    PharmacySale,
    PharmacySaleItem,
    PharmacyStockLedger,
    PharmacyStore,
    PharmacySupplier,
    PharmacySupplierPayment,
    PharmacyTransfer,
    PharmacyTransferItem,
    Prescription,
    PrescriptionItem,
)
from app.models.user import User
from app.services.pharmacy_store_service import resolve_report_store_filter
from app.utils.auth import Modules
from app.utils.dependencies import require_feature_permission
from app.utils.pdf_service import pdf_service
from app.utils.pdf_settings import pdf_gen_kwargs
from app.utils.supplier_account_groups import account_group_key, normalize_account_group

router = APIRouter()

_PERM = require_feature_permission(Modules.PHARMACY, "view_reports")

# Purchases without an expiry carry this sentinel (see pharmacy.py).
_EXPIRY_SENTINEL = date(2099, 12, 31)

# Ledger txn types that represent consumption by patients (net of reversals).
_CONSUMPTION_TYPES = ("sale", "rx_dispense", "return_in", "rx_cancel", "sale_return")
_SALE_TYPES = ("sale", "rx_dispense")

# txn_type -> (statement column, sign applied to qty_delta)
_STATEMENT_MAP = {
    "purchase": ("purchase_in", 1),
    "purchase_edit_reverse": ("purchase_in", 1),
    "purchase_revoke": ("purchase_in", 1),
    "opening_stock": ("adjustment", 1),
    "adjustment": ("adjustment", 1),
    "sale": ("sale_out", -1),
    "rx_dispense": ("sale_out", -1),
    "return_in": ("sale_out", -1),      # sale void / edit restock
    "rx_cancel": ("sale_out", -1),      # Rx cancel restock
    "sale_return": ("sale_return_in", 1),
    "return_out": ("purchase_return_out", -1),
    "transfer_in": ("transfer_in", 1),
    "transfer_revoke_out": ("transfer_in", 1),
    "transfer_out": ("transfer_out", -1),
    "transfer_revoke_in": ("transfer_out", -1),
    "expiry_writeoff": ("expiry_writeoff", -1),
}
_STATEMENT_COLS = (
    "purchase_in", "sale_out", "sale_return_in", "purchase_return_out",
    "transfer_in", "transfer_out", "adjustment", "expiry_writeoff", "other",
)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _r2(v) -> float:
    return round(float(v or 0), 2)


def _r3(v) -> float:
    return round(float(v or 0), 3)


def _day_start(d: date) -> datetime:
    return datetime.combine(d, datetime.min.time())


def _day_end(d: date) -> datetime:
    return datetime.combine(d, datetime.max.time())


def _as_date(v) -> Optional[date]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return datetime.fromisoformat(str(v)).date()
    except ValueError:
        return None


def _store_label(db: Session, store_id: Optional[int]) -> Optional[str]:
    if not store_id:
        return None
    s = db.query(PharmacyStore).filter(PharmacyStore.id == store_id).first()
    return f"{s.code} — {s.name}" if s else None


def _store_names(db: Session, hospital_id: int) -> Dict[int, str]:
    return {
        sid: (name or code or f"#{sid}")
        for sid, code, name in db.query(
            PharmacyStore.id, PharmacyStore.code, PharmacyStore.name,
        ).filter(PharmacyStore.hospital_id == hospital_id).all()
    }


def _user_names(db: Session, ids) -> Dict[int, str]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {
        uid: f"{fn or ''} {ln or ''}".strip() or f"User #{uid}"
        for uid, fn, ln in db.query(User.id, User.first_name, User.last_name).filter(User.id.in_(ids)).all()
    }


def _medicine_map(db: Session, hospital_id: int) -> Dict[int, Medicine]:
    return {m.id: m for m in db.query(Medicine).filter(Medicine.hospital_id == hospital_id).all()}


def _medicine_filter_ids(db: Session, hospital_id: int, medicine_id: Optional[int],
                         medicine_q: Optional[str]) -> Optional[set]:
    """None = no medicine filter; otherwise the allowed medicine ids."""
    if not medicine_id and not (medicine_q or "").strip():
        return None
    q = db.query(Medicine.id).filter(Medicine.hospital_id == hospital_id)
    if medicine_id:
        q = q.filter(Medicine.id == medicine_id)
    if (medicine_q or "").strip():
        like = f"%{medicine_q.strip()}%"
        q = q.filter(or_(Medicine.name.ilike(like), Medicine.medicine_code.ilike(like),
                         Medicine.generic_name.ilike(like)))
    return {r[0] for r in q.all()}


def _hospital_info(db: Session, hospital_id: int) -> dict:
    h = db.query(Hospital).filter(Hospital.id == hospital_id).first()
    return {
        "name": h.name if h else "PHARMACY",
        "address": getattr(h, "address", "") if h else "",
        "phone": getattr(h, "phone", "") if h else "",
        "email": getattr(h, "email", "") if h else "",
    }


def _pdf_response(buffer, filename: str) -> StreamingResponse:
    return StreamingResponse(
        buffer, media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


def _render_pdf(db: Session, user: User, *, title: str, filename: str,
                period: Optional[dict] = None, meta: Optional[dict] = None,
                sections: Optional[list] = None, columns: Optional[list] = None,
                rows: Optional[list] = None, store_id: Optional[int] = None,
                store_scoped: bool = True):
    meta = dict(meta or {})
    if store_scoped:
        label = _store_label(db, resolve_report_store_filter(db, user, store_id))
        if label:
            meta["Store"] = label
    buf = pdf_service.generate_pharmacy_report_pdf(
        title=title, period=period, columns=columns, rows=rows, sections=sections,
        hospital_info=_hospital_info(db, user.hospital_id),
        **pdf_gen_kwargs(db, user.hospital_id, "pharmacy_report"),
        meta=meta,
    )
    return _pdf_response(buf, filename)


def _fmt_date(v) -> str:
    if not v:
        return "—"
    return v.isoformat()[:10] if hasattr(v, "isoformat") else str(v)[:10]


def _fmt_num(v) -> str:
    if v is None:
        return "—"
    return f"{float(v):,.2f}"


def _fmt_qty(v) -> str:
    if v is None:
        return "—"
    f = float(v)
    return f"{f:g}" if abs(f - round(f)) > 1e-9 else f"{int(round(f))}"


def _fmt_pct(v) -> str:
    return "—" if v is None else f"{float(v):.1f}%"


def _period(date_from, date_to) -> dict:
    return {"from": _fmt_date(date_from) if date_from else None,
            "to": _fmt_date(date_to) if date_to else None}


def _purchase_rate_unit(item: PharmacyPurchaseItem) -> float:
    scf = max(1, int(item.strip_conversion_factor or 1))
    return float(item.purchase_rate or 0) / scf


# ===========================================================================
# 1. Expiry report
# ===========================================================================

@router.get("/reports/expiry")
def expiry_report(
    days: int = Query(90, ge=1, le=730, description="Expiring-within window (days)"),
    return_window_days: Optional[int] = Query(None, ge=1, le=730,
                                              description="Return-to-supplier window; defaults to `days`"),
    date_from: Optional[date] = Query(None, description="Monthly loss from (default: 12 months back)"),
    date_to: Optional[date] = Query(None, description="Monthly loss to (default: today)"),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    """Expired stock on hand, stock expiring within `days`, monthly expiry-loss
    summary (from `expiry_writeoff` ledger rows), and a return-to-supplier list
    of unexpired batches inside `return_window_days` with their supplier."""
    hid = current_user.hospital_id
    report_store = resolve_report_store_filter(db, current_user, store_id)
    today = date.today()
    horizon = today + timedelta(days=days)
    rtn_horizon = today + timedelta(days=return_window_days or days)
    meds = _medicine_map(db, hid)
    stores = _store_names(db, hid)

    q = db.query(PharmacyInventory).filter(
        PharmacyInventory.hospital_id == hid,
        PharmacyInventory.is_active == True,  # noqa: E712
        PharmacyInventory.quantity_in_stock > 0,
        PharmacyInventory.expiry_date < _EXPIRY_SENTINEL,
        PharmacyInventory.expiry_date <= max(horizon, rtn_horizon),
    )
    if report_store is not None:
        q = q.filter(PharmacyInventory.store_id == report_store)
    batches = q.order_by(PharmacyInventory.expiry_date.asc(), PharmacyInventory.id.asc()).all()

    purchase_ids = {b.purchase_id for b in batches if b.purchase_id}
    purchases = {
        p.id: p for p in db.query(PharmacyPurchase).filter(PharmacyPurchase.id.in_(purchase_ids)).all()
    } if purchase_ids else {}
    sup_ids = {b.supplier_id for b in batches if b.supplier_id} | {p.supplier_id for p in purchases.values()}
    suppliers = {
        s.id: s for s in db.query(PharmacySupplier).filter(PharmacySupplier.id.in_(sup_ids)).all()
    } if sup_ids else {}

    def _row(b: PharmacyInventory) -> dict:
        med = meds.get(b.medicine_id)
        pur = purchases.get(b.purchase_id)
        sid = b.supplier_id or (pur.supplier_id if pur else None)
        sup = suppliers.get(sid)
        qty = float(b.quantity_in_stock or 0)
        return {
            "batch_id": b.id,
            "medicine_id": b.medicine_id,
            "medicine_name": med.name if med else f"#{b.medicine_id}",
            "batch_number": b.batch_number,
            "expiry_date": b.expiry_date,
            "days_to_expiry": (b.expiry_date - today).days,
            "qty": _r3(qty),
            "cost_price": _r2(b.cost_price),
            "cost_value": _r2(qty * float(b.cost_price or 0)),
            "mrp_value": _r2(qty * float(b.mrp or 0) / max(1, int(b.strip_conversion_factor or 1))),
            "store": stores.get(b.store_id) if b.store_id else None,
            "supplier_id": sid,
            "supplier_name": sup.name if sup else (b.supplier or None),
            "supplier_phone": (sup.mobile or sup.phone or sup.phone_office) if sup else None,
            "purchase_number": pur.purchase_number if pur else None,
            "invoice_number": pur.invoice_number if pur else None,
            "purchase_date": pur.entry_date if pur else b.purchase_date,
        }

    expired, expiring, rts = [], [], []
    for b in batches:
        row = _row(b)
        if b.expiry_date < today:
            expired.append(row)
        else:
            if b.expiry_date <= horizon:
                expiring.append(row)
            if b.expiry_date <= rtn_horizon:
                rts.append(row)
    rts.sort(key=lambda r: ((r["supplier_name"] or "~").lower(), r["expiry_date"]))

    # Monthly expiry loss from write-off ledger rows.
    loss_from = date_from or (today.replace(day=1) - timedelta(days=335)).replace(day=1)
    loss_to = date_to or today
    lq = db.query(PharmacyStockLedger, PharmacyInventory.cost_price).outerjoin(
        PharmacyInventory, PharmacyInventory.id == PharmacyStockLedger.batch_id,
    ).filter(
        PharmacyStockLedger.hospital_id == hid,
        PharmacyStockLedger.txn_type == "expiry_writeoff",
        PharmacyStockLedger.created_at >= _day_start(loss_from),
        PharmacyStockLedger.created_at <= _day_end(loss_to),
    )
    if report_store is not None:
        lq = lq.filter(PharmacyStockLedger.store_id == report_store)
    months: dict = {}
    for led, cost in lq.all():
        key = led.created_at.strftime("%Y-%m") if led.created_at else "?"
        m = months.setdefault(key, {"month": key, "batches": set(), "medicines": set(), "qty": 0.0, "value": 0.0})
        qty = -float(led.qty_delta or 0)
        m["batches"].add(led.batch_id)
        m["medicines"].add(led.medicine_id)
        m["qty"] += qty
        m["value"] += qty * float(cost or 0)
    monthly_loss = [{
        "month": k, "batches_written_off": len(v["batches"]), "medicines": len(v["medicines"]),
        "qty_written_off": _r3(v["qty"]), "loss_value_cost": _r2(v["value"]),
    } for k, v in sorted(months.items())]

    summary = {
        "as_of": today,
        "expired_batches": len(expired),
        "expired_qty": _r3(sum(r["qty"] for r in expired)),
        "expired_value_cost": _r2(sum(r["cost_value"] for r in expired)),
        "expiring_batches": len(expiring),
        "expiring_qty": _r3(sum(r["qty"] for r in expiring)),
        "expiring_value_cost": _r2(sum(r["cost_value"] for r in expiring)),
        "return_to_supplier_value_cost": _r2(sum(r["cost_value"] for r in rts)),
        "writeoff_loss_value_cost": _r2(sum(r["loss_value_cost"] for r in monthly_loss)),
        "loss_period_from": loss_from,
        "loss_period_to": loss_to,
    }
    return {
        "summary": summary,
        "expired": expired,
        "expiring": expiring,
        "monthly_loss": monthly_loss,
        "return_to_supplier": rts,
    }


_EXPIRY_BATCH_COLS = [
    {"key": "medicine_name", "label": "Medicine", "width": 3},
    {"key": "batch_number", "label": "Batch", "width": 1.3},
    {"key": "expiry_date", "label": "Expiry", "width": 1.1, "formatter": _fmt_date},
    {"key": "days_to_expiry", "label": "Days", "align": "RIGHT", "width": 0.7},
    {"key": "qty", "label": "Qty", "align": "RIGHT", "width": 0.8, "formatter": _fmt_qty},
    {"key": "cost_value", "label": "Value @ Cost", "align": "RIGHT", "width": 1.3, "formatter": _fmt_num},
    {"key": "supplier_name", "label": "Supplier", "width": 2, "formatter": lambda v: v or "—"},
    {"key": "store", "label": "Store", "width": 1.3, "formatter": lambda v: v or "—"},
]


@router.get("/reports/expiry/pdf")
def expiry_report_pdf(
    days: int = Query(90, ge=1, le=730),
    return_window_days: Optional[int] = Query(None, ge=1, le=730),
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    data = expiry_report(days=days, return_window_days=return_window_days, date_from=date_from,
                         date_to=date_to, store_id=store_id, db=db, current_user=current_user)
    s = data["summary"]
    rts_cols = [c for c in _EXPIRY_BATCH_COLS if c["key"] != "store"] + [
        {"key": "purchase_number", "label": "Purchase", "width": 1.3, "formatter": lambda v: v or "—"},
        {"key": "supplier_phone", "label": "Phone", "width": 1.2, "formatter": lambda v: v or "—"},
    ]
    sections = [
        {"title": f"Expired stock on hand — {s['expired_batches']} batch(es), ₹{_fmt_num(s['expired_value_cost'])}",
         "columns": _EXPIRY_BATCH_COLS, "rows": data["expired"]},
        {"title": f"Expiring within {days} days — {s['expiring_batches']} batch(es), ₹{_fmt_num(s['expiring_value_cost'])}",
         "columns": _EXPIRY_BATCH_COLS, "rows": data["expiring"]},
        {"title": "Return to supplier before expiry", "columns": rts_cols, "rows": data["return_to_supplier"]},
        {"title": f"Monthly expiry loss (write-offs {_fmt_date(s['loss_period_from'])} to {_fmt_date(s['loss_period_to'])})",
         "columns": [
             {"key": "month", "label": "Month", "width": 1.5},
             {"key": "batches_written_off", "label": "Batches", "align": "RIGHT", "width": 1},
             {"key": "medicines", "label": "Medicines", "align": "RIGHT", "width": 1},
             {"key": "qty_written_off", "label": "Qty", "align": "RIGHT", "width": 1, "formatter": _fmt_qty},
             {"key": "loss_value_cost", "label": "Loss @ Cost", "align": "RIGHT", "width": 1.5, "formatter": _fmt_num},
         ], "rows": data["monthly_loss"]},
    ]
    return _render_pdf(db, current_user, title="EXPIRY REPORT", filename="pharmacy_expiry.pdf",
                       meta={"As of": _fmt_date(s["as_of"])}, sections=sections, store_id=store_id)


# ===========================================================================
# 2. Dead / non-moving stock
# ===========================================================================

@router.get("/reports/dead-stock")
def dead_stock_report(
    days: int = Query(90, ge=1, le=1095),
    exclude_recent_purchases: bool = Query(False, description="Hide items first purchased inside the window"),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    """Medicines with stock > 0 and no sale / Rx dispense in the last `days` days.

    Last-sale date is the latest of the `sale` / `rx_dispense` ledger rows and
    completed POS sale lines (covers historical imports without ledger rows).
    """
    hid = current_user.hospital_id
    report_store = resolve_report_store_filter(db, current_user, store_id)
    now = datetime.now()
    cutoff = now - timedelta(days=days)

    inv_q = db.query(
        PharmacyInventory.medicine_id,
        sa_func.sum(PharmacyInventory.quantity_in_stock),
        sa_func.sum(PharmacyInventory.quantity_in_stock * PharmacyInventory.cost_price),
        sa_func.count(PharmacyInventory.id),
        sa_func.min(PharmacyInventory.expiry_date),
    ).filter(
        PharmacyInventory.hospital_id == hid,
        PharmacyInventory.is_active == True,  # noqa: E712
        PharmacyInventory.quantity_in_stock > 0,
    )
    if report_store is not None:
        inv_q = inv_q.filter(PharmacyInventory.store_id == report_store)
    stock = {r[0]: r for r in inv_q.group_by(PharmacyInventory.medicine_id).all()}
    if not stock:
        return {"summary": {"days": days, "items": 0, "qty": 0.0, "value_cost": 0.0}, "rows": []}

    led_q = db.query(PharmacyStockLedger.medicine_id, sa_func.max(PharmacyStockLedger.created_at)).filter(
        PharmacyStockLedger.hospital_id == hid,
        PharmacyStockLedger.txn_type.in_(_SALE_TYPES),
        PharmacyStockLedger.medicine_id.in_(stock.keys()),
    )
    if report_store is not None:
        led_q = led_q.filter(PharmacyStockLedger.store_id == report_store)
    last_sale: dict = {mid: _as_date(ts) for mid, ts in led_q.group_by(PharmacyStockLedger.medicine_id).all()}

    sale_q = db.query(PharmacySaleItem.medicine_id, sa_func.max(PharmacySale.sale_date)).join(
        PharmacySale, PharmacySale.id == PharmacySaleItem.sale_id,
    ).filter(
        PharmacySale.hospital_id == hid,
        PharmacySale.status == "completed",
        PharmacySaleItem.medicine_id.in_(stock.keys()),
    )
    if report_store is not None:
        sale_q = sale_q.filter(PharmacySale.store_id == report_store)
    for mid, ts in sale_q.group_by(PharmacySaleItem.medicine_id).all():
        d = _as_date(ts)
        if d and (last_sale.get(mid) is None or d > last_sale[mid]):
            last_sale[mid] = d

    pur_q = db.query(
        PharmacyPurchaseItem.medicine_id,
        sa_func.max(PharmacyPurchase.entry_date),
        sa_func.min(PharmacyPurchase.entry_date),
    ).join(PharmacyPurchase, PharmacyPurchase.id == PharmacyPurchaseItem.purchase_id).filter(
        PharmacyPurchase.hospital_id == hid,
        PharmacyPurchase.status == "confirmed",
        PharmacyPurchaseItem.medicine_id.in_(stock.keys()),
    )
    if report_store is not None:
        pur_q = pur_q.filter(PharmacyPurchase.store_id == report_store)
    purchases = {mid: (last, first) for mid, last, first in pur_q.group_by(PharmacyPurchaseItem.medicine_id).all()}

    meds = _medicine_map(db, hid)
    cutoff_d = cutoff.date()
    rows = []
    for mid, (_, qty, value, batches, nearest) in stock.items():
        ls = last_sale.get(mid)
        if ls and ls >= cutoff_d:
            continue
        med = meds.get(mid)
        last_pur, first_pur = purchases.get(mid, (None, None))
        if last_pur is None and med is not None:
            last_pur = med.last_purchase_date
        recent = bool(first_pur and first_pur >= cutoff_d)
        if exclude_recent_purchases and recent:
            continue
        rows.append({
            "medicine_id": mid,
            "medicine_code": med.medicine_code if med else None,
            "medicine_name": med.name if med else f"#{mid}",
            "stock_qty": _r3(qty),
            "batches": int(batches or 0),
            "value_cost": _r2(value),
            "last_sale_date": ls,
            "days_since_last_sale": (now.date() - ls).days if ls else None,
            "last_purchase_date": last_pur,
            "nearest_expiry": nearest if nearest and nearest < _EXPIRY_SENTINEL else None,
            "recently_purchased": recent,
        })
    rows.sort(key=lambda r: -r["value_cost"])
    return {
        "summary": {
            "days": days,
            "items": len(rows),
            "never_sold": sum(1 for r in rows if r["last_sale_date"] is None),
            "qty": _r3(sum(r["stock_qty"] for r in rows)),
            "value_cost": _r2(sum(r["value_cost"] for r in rows)),
        },
        "rows": rows,
    }


@router.get("/reports/dead-stock/pdf")
def dead_stock_pdf(
    days: int = Query(90, ge=1, le=1095),
    exclude_recent_purchases: bool = False,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    data = dead_stock_report(days=days, exclude_recent_purchases=exclude_recent_purchases,
                             store_id=store_id, db=db, current_user=current_user)
    cols = [
        {"key": "medicine_code", "label": "Code", "width": 1.1, "formatter": lambda v: v or "—"},
        {"key": "medicine_name", "label": "Medicine", "width": 3},
        {"key": "stock_qty", "label": "Qty", "align": "RIGHT", "width": 0.9, "formatter": _fmt_qty},
        {"key": "batches", "label": "Batches", "align": "RIGHT", "width": 0.8},
        {"key": "value_cost", "label": "Value @ Cost", "align": "RIGHT", "width": 1.3, "formatter": _fmt_num},
        {"key": "last_sale_date", "label": "Last Sale", "width": 1.1, "formatter": lambda v: _fmt_date(v) if v else "Never"},
        {"key": "days_since_last_sale", "label": "Days Idle", "align": "RIGHT", "width": 0.9,
         "formatter": lambda v: "—" if v is None else str(v)},
        {"key": "last_purchase_date", "label": "Last Purchase", "width": 1.1, "formatter": _fmt_date},
        {"key": "nearest_expiry", "label": "Nearest Expiry", "width": 1.1, "formatter": _fmt_date},
    ]
    s = data["summary"]
    return _render_pdf(db, current_user, title=f"DEAD / NON-MOVING STOCK — no sales in {days} days",
                       filename="pharmacy_dead_stock.pdf", columns=cols, rows=data["rows"],
                       meta={"Items": s["items"], "Value @ Cost": _fmt_num(s["value_cost"])},
                       store_id=store_id)


# ===========================================================================
# 3. Stock statement + valuation as of date (ledger-derived)
# ===========================================================================

def _batches_in_scope(db: Session, hid: int, report_store: Optional[int],
                      med_ids: Optional[set]) -> Dict[int, PharmacyInventory]:
    q = db.query(PharmacyInventory).filter(PharmacyInventory.hospital_id == hid)
    if report_store is not None:
        q = q.filter(PharmacyInventory.store_id == report_store)
    if med_ids is not None:
        if not med_ids:
            return {}
        q = q.filter(PharmacyInventory.medicine_id.in_(med_ids))
    return {b.id: b for b in q.all()}


def _ledger_sum_after(db: Session, hid: int, batch_ids, after: datetime) -> Dict[int, float]:
    if not batch_ids:
        return {}
    out: Dict[int, float] = defaultdict(float)
    ids = list(batch_ids)
    for i in range(0, len(ids), 500):
        for bid, total in db.query(PharmacyStockLedger.batch_id, sa_func.sum(PharmacyStockLedger.qty_delta)).filter(
            PharmacyStockLedger.hospital_id == hid,
            PharmacyStockLedger.batch_id.in_(ids[i:i + 500]),
            PharmacyStockLedger.created_at > after,
        ).group_by(PharmacyStockLedger.batch_id).all():
            out[bid] += float(total or 0)
    return out


def _qty_as_of(batches: Dict[int, PharmacyInventory], after_sums: Dict[int, float]) -> Dict[int, float]:
    return {bid: float(b.quantity_in_stock or 0) - after_sums.get(bid, 0.0) for bid, b in batches.items()}


@router.get("/reports/stock-statement")
def stock_statement_report(
    date_from: date = Query(..., description="Period start (inclusive)"),
    date_to: Optional[date] = Query(None, description="Period end (inclusive); default today"),
    medicine_id: Optional[int] = None,
    medicine_q: Optional[str] = Query(None, description="Medicine name / code contains"),
    include_zero: bool = Query(False, description="Include medicines with no opening, movement or closing"),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    """Per-medicine stock statement: opening + in − out = closing, in base units
    and value at batch cost. See module docstring for the approximation used."""
    hid = current_user.hospital_id
    date_to = date_to or date.today()
    if date_to < date_from:
        raise HTTPException(status_code=400, detail="date_to must be on or after date_from")
    report_store = resolve_report_store_filter(db, current_user, store_id)
    med_ids = _medicine_filter_ids(db, hid, medicine_id, medicine_q)
    batches = _batches_in_scope(db, hid, report_store, med_ids)
    start, end = _day_start(date_from), _day_end(date_to)

    after_end = _ledger_sum_after(db, hid, batches.keys(), end)
    closing_qty = _qty_as_of(batches, after_end)

    moves: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))  # batch -> col -> qty
    ids = list(batches.keys())
    for i in range(0, len(ids), 500):
        for bid, txn, total in db.query(
            PharmacyStockLedger.batch_id, PharmacyStockLedger.txn_type, sa_func.sum(PharmacyStockLedger.qty_delta),
        ).filter(
            PharmacyStockLedger.hospital_id == hid,
            PharmacyStockLedger.batch_id.in_(ids[i:i + 500]),
            PharmacyStockLedger.created_at >= start,
            PharmacyStockLedger.created_at <= end,
        ).group_by(PharmacyStockLedger.batch_id, PharmacyStockLedger.txn_type).all():
            col, sign = _STATEMENT_MAP.get(txn, ("other", 1))
            moves[bid][col] += sign * float(total or 0)
            moves[bid]["_net"] += float(total or 0)

    meds = _medicine_map(db, hid)
    per_med: Dict[int, dict] = {}
    for bid, b in batches.items():
        cost = float(b.cost_price or 0)
        close_q = closing_qty.get(bid, 0.0)
        mv = moves.get(bid, {})
        open_q = close_q - mv.get("_net", 0.0)
        r = per_med.setdefault(b.medicine_id, {
            "opening_qty": 0.0, "opening_value": 0.0, "closing_qty": 0.0, "closing_value": 0.0,
            "inward_value": 0.0, "outward_value": 0.0,
            **{c: 0.0 for c in _STATEMENT_COLS},
        })
        r["opening_qty"] += open_q
        r["opening_value"] += open_q * cost
        r["closing_qty"] += close_q
        r["closing_value"] += close_q * cost
        for c in _STATEMENT_COLS:
            r[c] += mv.get(c, 0.0)
        r["inward_value"] += cost * (mv.get("purchase_in", 0) + mv.get("sale_return_in", 0) + mv.get("transfer_in", 0))
        r["outward_value"] += cost * (mv.get("sale_out", 0) + mv.get("purchase_return_out", 0)
                                      + mv.get("transfer_out", 0) + mv.get("expiry_writeoff", 0))

    rows = []
    for mid, r in per_med.items():
        if not include_zero and all(abs(r[k]) < 1e-9 for k in ("opening_qty", "closing_qty", *_STATEMENT_COLS)):
            continue
        med = meds.get(mid)
        row = {
            "medicine_id": mid,
            "medicine_code": med.medicine_code if med else None,
            "medicine_name": med.name if med else f"#{mid}",
            "opening_qty": _r3(r["opening_qty"]),
            "opening_value": _r2(r["opening_value"]),
        }
        for c in _STATEMENT_COLS:
            row[c] = _r3(r[c])
        row.update({
            "closing_qty": _r3(r["closing_qty"]),
            "closing_value": _r2(r["closing_value"]),
            "inward_value": _r2(r["inward_value"]),
            "outward_value": _r2(r["outward_value"]),
        })
        rows.append(row)
    rows.sort(key=lambda r: (r["medicine_name"] or "").lower())

    totals = {k: _r3(sum(r[k] for r in rows)) for k in ("opening_qty", *_STATEMENT_COLS, "closing_qty")}
    for k in ("opening_value", "closing_value", "inward_value", "outward_value"):
        totals[k] = _r2(sum(r[k] for r in rows))
    return {
        "date_from": date_from,
        "date_to": date_to,
        "summary": {"items": len(rows), **totals},
        "rows": rows,
        "notes": [
            "Quantities are base units (tablets/pcs). closing = opening + purchase_in − sale_out + sale_return_in "
            "− purchase_return_out + transfer_in − transfer_out + adjustment − expiry_writeoff + other.",
            "Historical quantities are anchored on current batch stock minus later ledger movements; "
            "values use each batch's current cost price.",
            "sale_out is net of sale voids/edits and Rx cancellations; purchase_in is net of purchase revokes; "
            "adjustment includes opening-stock imports.",
        ],
    }


_STATEMENT_PDF_COLS = [
    {"key": "medicine_name", "label": "Medicine", "width": 2.8},
    {"key": "opening_qty", "label": "Open Qty", "align": "RIGHT", "width": 0.9, "formatter": _fmt_qty},
    {"key": "opening_value", "label": "Open Val", "align": "RIGHT", "width": 1.1, "formatter": _fmt_num},
    {"key": "purchase_in", "label": "Purch", "align": "RIGHT", "width": 0.8, "formatter": _fmt_qty},
    {"key": "sale_out", "label": "Sold", "align": "RIGHT", "width": 0.8, "formatter": _fmt_qty},
    {"key": "sale_return_in", "label": "Sale Ret", "align": "RIGHT", "width": 0.8, "formatter": _fmt_qty},
    {"key": "purchase_return_out", "label": "Pur Ret", "align": "RIGHT", "width": 0.8, "formatter": _fmt_qty},
    {"key": "transfer_in", "label": "Trf In", "align": "RIGHT", "width": 0.8, "formatter": _fmt_qty},
    {"key": "transfer_out", "label": "Trf Out", "align": "RIGHT", "width": 0.8, "formatter": _fmt_qty},
    {"key": "adjustment", "label": "Adj", "align": "RIGHT", "width": 0.7, "formatter": _fmt_qty},
    {"key": "expiry_writeoff", "label": "Expired", "align": "RIGHT", "width": 0.8, "formatter": _fmt_qty},
    {"key": "closing_qty", "label": "Close Qty", "align": "RIGHT", "width": 0.9, "formatter": _fmt_qty},
    {"key": "closing_value", "label": "Close Val", "align": "RIGHT", "width": 1.1, "formatter": _fmt_num},
]


@router.get("/reports/stock-statement/pdf")
def stock_statement_pdf(
    date_from: date = Query(...),
    date_to: Optional[date] = None,
    medicine_id: Optional[int] = None,
    medicine_q: Optional[str] = None,
    include_zero: bool = False,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    data = stock_statement_report(date_from=date_from, date_to=date_to, medicine_id=medicine_id,
                                  medicine_q=medicine_q, include_zero=include_zero, store_id=store_id,
                                  db=db, current_user=current_user)
    s = data["summary"]
    total_row = {"medicine_name": "TOTAL", **{k: s.get(k) for k in s}}
    return _render_pdf(
        db, current_user, title="STOCK STATEMENT", filename="pharmacy_stock_statement.pdf",
        period=_period(data["date_from"], data["date_to"]),
        columns=_STATEMENT_PDF_COLS, rows=data["rows"] + ([total_row] if data["rows"] else []),
        meta={"Opening value": _fmt_num(s["opening_value"]), "Closing value": _fmt_num(s["closing_value"]),
              "Basis": "ledger, current batch cost"},
        store_id=store_id,
    )


@router.get("/reports/stock-valuation")
def stock_valuation_report(
    as_of: Optional[date] = Query(None, description="Valuation date (end of day); default today"),
    medicine_q: Optional[str] = None,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    """Stock quantity and value at cost per medicine as of the end of `as_of`."""
    hid = current_user.hospital_id
    as_of = as_of or date.today()
    report_store = resolve_report_store_filter(db, current_user, store_id)
    med_ids = _medicine_filter_ids(db, hid, None, medicine_q)
    batches = _batches_in_scope(db, hid, report_store, med_ids)
    qty_map = _qty_as_of(batches, _ledger_sum_after(db, hid, batches.keys(), _day_end(as_of)))
    meds = _medicine_map(db, hid)

    per_med: Dict[int, dict] = {}
    for bid, b in batches.items():
        q = qty_map.get(bid, 0.0)
        if abs(q) < 1e-9:
            continue
        r = per_med.setdefault(b.medicine_id, {"qty": 0.0, "value": 0.0, "mrp_value": 0.0, "batches": 0})
        r["qty"] += q
        r["value"] += q * float(b.cost_price or 0)
        r["mrp_value"] += q * float(b.mrp or 0) / max(1, int(b.strip_conversion_factor or 1))
        r["batches"] += 1
    rows = []
    for mid, r in per_med.items():
        med = meds.get(mid)
        rows.append({
            "medicine_id": mid,
            "medicine_code": med.medicine_code if med else None,
            "medicine_name": med.name if med else f"#{mid}",
            "batches": r["batches"],
            "qty": _r3(r["qty"]),
            "value_cost": _r2(r["value"]),
            "value_mrp": _r2(r["mrp_value"]),
        })
    rows.sort(key=lambda r: (r["medicine_name"] or "").lower())
    return {
        "as_of": as_of,
        "summary": {
            "items": len(rows),
            "qty": _r3(sum(r["qty"] for r in rows)),
            "value_cost": _r2(sum(r["value_cost"] for r in rows)),
            "value_mrp": _r2(sum(r["value_mrp"] for r in rows)),
        },
        "rows": rows,
        "notes": ["Quantity as of date = current batch stock − ledger movements after that date; "
                  "valued at each batch's current cost price (MRP value per base unit)."],
    }


@router.get("/reports/stock-valuation/pdf")
def stock_valuation_pdf(
    as_of: Optional[date] = None,
    medicine_q: Optional[str] = None,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    data = stock_valuation_report(as_of=as_of, medicine_q=medicine_q, store_id=store_id,
                                  db=db, current_user=current_user)
    s = data["summary"]
    cols = [
        {"key": "medicine_code", "label": "Code", "width": 1.2, "formatter": lambda v: v or "—"},
        {"key": "medicine_name", "label": "Medicine", "width": 3.5},
        {"key": "batches", "label": "Batches", "align": "RIGHT", "width": 0.8},
        {"key": "qty", "label": "Qty", "align": "RIGHT", "width": 1, "formatter": _fmt_qty},
        {"key": "value_cost", "label": "Value @ Cost", "align": "RIGHT", "width": 1.4, "formatter": _fmt_num},
        {"key": "value_mrp", "label": "Value @ MRP", "align": "RIGHT", "width": 1.4, "formatter": _fmt_num},
    ]
    rows = data["rows"] + ([{"medicine_name": "TOTAL", "batches": "", "qty": s["qty"],
                             "value_cost": s["value_cost"], "value_mrp": s["value_mrp"]}] if data["rows"] else [])
    return _render_pdf(db, current_user, title="STOCK VALUATION", filename="pharmacy_stock_valuation.pdf",
                       columns=cols, rows=rows,
                       meta={"As of": _fmt_date(data["as_of"]), "Basis": "ledger, current batch cost"},
                       store_id=store_id)


# ===========================================================================
# 4. Reorder suggestions
# ===========================================================================

def _purchase_history_by_medicine(db: Session, hid: int, report_store: Optional[int]):
    """medicine_id -> list of (entry_date, purchase_id, supplier_id, item) for confirmed purchases."""
    q = db.query(PharmacyPurchaseItem, PharmacyPurchase).join(
        PharmacyPurchase, PharmacyPurchase.id == PharmacyPurchaseItem.purchase_id,
    ).filter(
        PharmacyPurchase.hospital_id == hid,
        PharmacyPurchase.status == "confirmed",
    )
    if report_store is not None:
        q = q.filter(PharmacyPurchase.store_id == report_store)
    out = defaultdict(list)
    for it, p in q.all():
        out[it.medicine_id].append((p.entry_date, p.id, p.supplier_id, it, p))
    for v in out.values():
        v.sort(key=lambda t: (t[0] or date.min, t[1]))
    return out


@router.get("/reports/reorder-suggestions")
def reorder_suggestions_report(
    window_days: int = Query(30, ge=1, le=365, description="Sales averaging window"),
    lead_time_days: int = Query(7, ge=0, le=180),
    cover_days: int = Query(30, ge=0, le=365, description="Days of stock to hold after the order lands"),
    safety_days: int = Query(0, ge=0, le=90),
    only_needed: bool = Query(True, description="Only rows with a suggested qty > 0"),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    """Suggested order quantity per medicine.

    avg_daily = net consumption (sales + Rx dispenses − returns/voids) over the
    window ÷ window_days. reorder_point = max(min_qty, avg × (lead + safety)).
    target = avg × (lead + cover + safety), at least max_qty / min_qty+reorder_qty
    for items with configured levels. suggested = target − usable stock when
    stock ≤ reorder_point (never below the medicine's reorder_qty).
    Expired batches are not counted as usable stock.
    """
    hid = current_user.hospital_id
    report_store = resolve_report_store_filter(db, current_user, store_id)
    today = date.today()
    window_start = datetime.now() - timedelta(days=window_days)

    cq = db.query(PharmacyStockLedger.medicine_id, sa_func.sum(PharmacyStockLedger.qty_delta)).filter(
        PharmacyStockLedger.hospital_id == hid,
        PharmacyStockLedger.txn_type.in_(_CONSUMPTION_TYPES),
        PharmacyStockLedger.created_at >= window_start,
    )
    if report_store is not None:
        cq = cq.filter(PharmacyStockLedger.store_id == report_store)
    consumption = {mid: max(0.0, -float(t or 0)) for mid, t in cq.group_by(PharmacyStockLedger.medicine_id).all()}

    sq = db.query(PharmacyInventory).filter(
        PharmacyInventory.hospital_id == hid,
        PharmacyInventory.is_active == True,  # noqa: E712
        PharmacyInventory.quantity_in_stock > 0,
    )
    if report_store is not None:
        sq = sq.filter(PharmacyInventory.store_id == report_store)
    usable: Dict[int, float] = defaultdict(float)
    expired: Dict[int, float] = defaultdict(float)
    for b in sq.all():
        if b.expiry_date and b.expiry_date < today:
            expired[b.medicine_id] += float(b.quantity_in_stock or 0)
        else:
            usable[b.medicine_id] += float(b.quantity_in_stock or 0)

    history = _purchase_history_by_medicine(db, hid, report_store)
    sup_names = {s.id: s.name for s in db.query(PharmacySupplier.id, PharmacySupplier.name).filter(
        PharmacySupplier.hospital_id == hid).all()}

    meds = db.query(Medicine).filter(
        Medicine.hospital_id == hid,
        Medicine.is_active == True,  # noqa: E712
    ).all()
    rows = []
    for med in meds:
        mid = med.id
        consumed = consumption.get(mid, 0.0)
        avg = consumed / window_days
        stock = usable.get(mid, 0.0)
        min_qty = float(med.min_qty or 0)
        max_qty = float(med.max_qty or 0)
        reorder_qty = float(med.reorder_qty or 0)
        lead_demand = avg * (lead_time_days + safety_days)
        reorder_point = max(min_qty, lead_demand)
        target = avg * (lead_time_days + cover_days + safety_days)
        if max_qty > 0:
            target = max(target, max_qty) if avg <= 0 else target
        if min_qty > 0:
            target = max(target, min_qty + reorder_qty)
        needs = reorder_point > 0 and stock <= reorder_point
        suggested = max(0.0, target - stock) if needs else 0.0
        if needs and reorder_qty > suggested:
            suggested = reorder_qty
        suggested = float(ceil(suggested - 1e-9)) if suggested > 0 else 0.0
        if only_needed and suggested <= 0:
            continue
        scf = max(1, int(med.strip_conversion_factor or 1))
        hist = history.get(mid, [])
        last = hist[-1] if hist else None
        counts: Dict[int, int] = defaultdict(int)
        for _d, _pid, sid, _it, _p in hist:
            counts[sid] += 1
        preferred = max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0] if counts else None
        rows.append({
            "medicine_id": mid,
            "medicine_code": med.medicine_code,
            "medicine_name": med.name,
            "window_consumption": _r3(consumed),
            "avg_daily_sales": round(avg, 3),
            "stock_on_hand": _r3(stock),
            "expired_qty": _r3(expired.get(mid, 0.0)),
            "days_of_cover": round(stock / avg, 1) if avg > 0 else None,
            "min_qty": min_qty,
            "reorder_qty": reorder_qty,
            "reorder_point": _r3(reorder_point),
            "suggested_qty": suggested,
            "suggested_strips": ceil(suggested / scf) if suggested > 0 else 0,
            "strip_size": scf,
            "last_supplier": sup_names.get(last[2]) if last else None,
            "preferred_supplier": sup_names.get(preferred) if preferred else None,
            "last_purchase_date": last[0] if last else med.last_purchase_date,
            "last_purchase_rate": _r2(last[3].purchase_rate) if last else _r2(med.purchase_rate),
            "last_mrp": _r2(last[3].mrp) if last else _r2(med.mrp),
            "est_order_value": _r2(ceil(suggested / scf) * float(last[3].purchase_rate or 0)) if (last and suggested > 0) else None,
        })
    rows.sort(key=lambda r: (r["days_of_cover"] if r["days_of_cover"] is not None else -1, (r["medicine_name"] or "").lower()))
    return {
        "params": {"window_days": window_days, "lead_time_days": lead_time_days,
                   "cover_days": cover_days, "safety_days": safety_days},
        "summary": {
            "items": len(rows),
            "items_to_order": sum(1 for r in rows if r["suggested_qty"] > 0),
            "est_order_value": _r2(sum(r["est_order_value"] or 0 for r in rows)),
        },
        "rows": rows,
    }


@router.get("/reports/reorder-suggestions/pdf")
def reorder_suggestions_pdf(
    window_days: int = Query(30, ge=1, le=365),
    lead_time_days: int = Query(7, ge=0, le=180),
    cover_days: int = Query(30, ge=0, le=365),
    safety_days: int = Query(0, ge=0, le=90),
    only_needed: bool = True,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    data = reorder_suggestions_report(window_days=window_days, lead_time_days=lead_time_days,
                                      cover_days=cover_days, safety_days=safety_days,
                                      only_needed=only_needed, store_id=store_id,
                                      db=db, current_user=current_user)
    cols = [
        {"key": "medicine_name", "label": "Medicine", "width": 2.8},
        {"key": "avg_daily_sales", "label": "Avg/Day", "align": "RIGHT", "width": 0.8},
        {"key": "stock_on_hand", "label": "Stock", "align": "RIGHT", "width": 0.8, "formatter": _fmt_qty},
        {"key": "days_of_cover", "label": "Cover d", "align": "RIGHT", "width": 0.8,
         "formatter": lambda v: "—" if v is None else f"{v:.1f}"},
        {"key": "reorder_point", "label": "ROP", "align": "RIGHT", "width": 0.8, "formatter": _fmt_qty},
        {"key": "suggested_qty", "label": "Order Qty", "align": "RIGHT", "width": 0.9, "formatter": _fmt_qty},
        {"key": "suggested_strips", "label": "Packs", "align": "RIGHT", "width": 0.7},
        {"key": "last_supplier", "label": "Last Supplier", "width": 1.8, "formatter": lambda v: v or "—"},
        {"key": "last_purchase_rate", "label": "Last Rate", "align": "RIGHT", "width": 0.9, "formatter": _fmt_num},
        {"key": "est_order_value", "label": "Est. Value", "align": "RIGHT", "width": 1.1, "formatter": _fmt_num},
    ]
    p = data["params"]
    return _render_pdf(db, current_user, title="REORDER SUGGESTIONS", filename="pharmacy_reorder.pdf",
                       columns=cols, rows=data["rows"],
                       meta={"Window": f"{p['window_days']} d", "Lead time": f"{p['lead_time_days']} d",
                             "Cover": f"{p['cover_days']} d",
                             "Est. value": _fmt_num(data["summary"]["est_order_value"])},
                       store_id=store_id)


# ===========================================================================
# 5. Stock adjustment & transfer register
# ===========================================================================

_ADJ_TYPES = ("adjustment", "expiry_writeoff", "opening_stock")


@router.get("/reports/adjustment-transfer-register")
def adjustment_transfer_register(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    transfer_status: Optional[str] = Query(None, pattern="^(draft|confirmed|revoked|revoked_partial)$"),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    """Stock adjustments / expiry write-offs / opening-stock imports (from the
    ledger) and inter-store transfer lines, valued at batch cost.

    There is no separate in-transit state — confirming a transfer moves stock
    atomically — so `pending_transfer_value` is the value of draft transfers
    (stock still sitting in the source store)."""
    hid = current_user.hospital_id
    report_store = resolve_report_store_filter(db, current_user, store_id)
    meds = _medicine_map(db, hid)
    stores = _store_names(db, hid)

    aq = db.query(PharmacyStockLedger, PharmacyInventory).outerjoin(
        PharmacyInventory, PharmacyInventory.id == PharmacyStockLedger.batch_id,
    ).filter(
        PharmacyStockLedger.hospital_id == hid,
        PharmacyStockLedger.txn_type.in_(_ADJ_TYPES),
        PharmacyStockLedger.qty_delta != 0,
    )
    if date_from:
        aq = aq.filter(PharmacyStockLedger.created_at >= _day_start(date_from))
    if date_to:
        aq = aq.filter(PharmacyStockLedger.created_at <= _day_end(date_to))
    if report_store is not None:
        aq = aq.filter(PharmacyStockLedger.store_id == report_store)
    adj_pairs = aq.order_by(PharmacyStockLedger.created_at.asc(), PharmacyStockLedger.id.asc()).all()
    users = _user_names(db, [led.performed_by for led, _ in adj_pairs])
    adjustments = []
    for led, batch in adj_pairs:
        cost = float(batch.cost_price or 0) if batch else 0.0
        qty = float(led.qty_delta or 0)
        med = meds.get(led.medicine_id)
        adjustments.append({
            "ledger_id": led.id,
            "date": led.created_at,
            "type": led.txn_type,
            "medicine_name": med.name if med else f"#{led.medicine_id}",
            "batch_number": batch.batch_number if batch else None,
            "store": stores.get(led.store_id) if led.store_id else None,
            "qty_change": _r3(qty),
            "cost_price": _r2(cost),
            "value_change": _r2(qty * cost),
            "reason": led.notes,
            "performed_by": users.get(led.performed_by),
        })

    tq = db.query(PharmacyTransfer).filter(PharmacyTransfer.hospital_id == hid)
    if date_from:
        tq = tq.filter(PharmacyTransfer.entry_date >= date_from)
    if date_to:
        tq = tq.filter(PharmacyTransfer.entry_date <= date_to)
    if transfer_status:
        tq = tq.filter(PharmacyTransfer.status == transfer_status)
    if report_store is not None:
        tq = tq.filter(or_(PharmacyTransfer.from_store_id == report_store,
                           PharmacyTransfer.to_store_id == report_store))
    transfers_hdr = tq.order_by(PharmacyTransfer.entry_date.asc(), PharmacyTransfer.id.asc()).all()
    src_ids = {it.source_batch_id for t in transfers_hdr for it in t.items}
    src_cost = {
        bid: float(c or 0) for bid, c in db.query(PharmacyInventory.id, PharmacyInventory.cost_price).filter(
            PharmacyInventory.id.in_(src_ids)).all()
    } if src_ids else {}
    transfers = []
    by_status: Dict[str, dict] = {}
    for t in transfers_hdr:
        st = by_status.setdefault(t.status or "draft", {"status": t.status or "draft", "transfers": 0, "qty": 0.0, "value": 0.0})
        st["transfers"] += 1
        for it in t.items:
            cost = src_cost.get(it.source_batch_id, 0.0)
            qty = float(it.quantity or 0)
            med = meds.get(it.medicine_id)
            if report_store is None:
                direction = "—"
            else:
                direction = "out" if t.from_store_id == report_store else "in"
            transfers.append({
                "transfer_id": t.id,
                "transfer_number": t.transfer_number,
                "date": t.entry_date,
                "status": t.status,
                "from_store": stores.get(t.from_store_id),
                "to_store": stores.get(t.to_store_id),
                "direction": direction,
                "medicine_name": med.name if med else f"#{it.medicine_id}",
                "batch_number": it.batch_number,
                "expiry_date": it.expiry_date,
                "qty": _r3(qty),
                "cost_price": _r2(cost),
                "value": _r2(qty * cost),
            })
            st["qty"] += qty
            st["value"] += qty * cost

    def _sum(rows, key, pred=lambda r: True):
        return sum(r[key] for r in rows if pred(r))

    summary = {
        "adjustment_entries": len(adjustments),
        "qty_added": _r3(_sum(adjustments, "qty_change", lambda r: r["qty_change"] > 0)),
        "qty_removed": _r3(-_sum(adjustments, "qty_change", lambda r: r["qty_change"] < 0)),
        "value_added": _r2(_sum(adjustments, "value_change", lambda r: r["value_change"] > 0)),
        "value_removed": _r2(-_sum(adjustments, "value_change", lambda r: r["value_change"] < 0)),
        "net_adjustment_value": _r2(_sum(adjustments, "value_change")),
        "transfers": len(transfers_hdr),
        "transfer_lines": len(transfers),
        "transfer_value": _r2(_sum(transfers, "value", lambda r: r["status"] == "confirmed")),
        "pending_transfer_value": _r2(by_status.get("draft", {}).get("value", 0.0)),
    }
    return {
        "summary": summary,
        "adjustments": adjustments,
        "transfers": transfers,
        "transfers_by_status": [
            {"status": v["status"], "transfers": v["transfers"], "qty": _r3(v["qty"]), "value": _r2(v["value"])}
            for v in by_status.values()
        ],
    }


@router.get("/reports/adjustment-transfer-register/pdf")
def adjustment_transfer_register_pdf(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    transfer_status: Optional[str] = Query(None, pattern="^(draft|confirmed|revoked|revoked_partial)$"),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    data = adjustment_transfer_register(date_from=date_from, date_to=date_to, transfer_status=transfer_status,
                                        store_id=store_id, db=db, current_user=current_user)
    s = data["summary"]
    sections = [
        {"title": f"Stock adjustments & write-offs — net value {_fmt_num(s['net_adjustment_value'])}",
         "columns": [
             {"key": "date", "label": "Date", "width": 1.1, "formatter": _fmt_date},
             {"key": "type", "label": "Type", "width": 1.2},
             {"key": "medicine_name", "label": "Medicine", "width": 2.6},
             {"key": "batch_number", "label": "Batch", "width": 1.1, "formatter": lambda v: v or "—"},
             {"key": "qty_change", "label": "Qty", "align": "RIGHT", "width": 0.8, "formatter": _fmt_qty},
             {"key": "value_change", "label": "Value", "align": "RIGHT", "width": 1.1, "formatter": _fmt_num},
             {"key": "reason", "label": "Reason", "width": 2.5, "formatter": lambda v: v or "—"},
             {"key": "performed_by", "label": "By", "width": 1.3, "formatter": lambda v: v or "—"},
         ], "rows": data["adjustments"]},
        {"title": (f"Transfers — confirmed {_fmt_num(s['transfer_value'])}, "
                   f"pending (draft) {_fmt_num(s['pending_transfer_value'])}"),
         "columns": [
             {"key": "date", "label": "Date", "width": 1, "formatter": _fmt_date},
             {"key": "transfer_number", "label": "Transfer #", "width": 1.3},
             {"key": "status", "label": "Status", "width": 1},
             {"key": "from_store", "label": "From", "width": 1.4, "formatter": lambda v: v or "—"},
             {"key": "to_store", "label": "To", "width": 1.4, "formatter": lambda v: v or "—"},
             {"key": "medicine_name", "label": "Medicine", "width": 2.4},
             {"key": "batch_number", "label": "Batch", "width": 1},
             {"key": "qty", "label": "Qty", "align": "RIGHT", "width": 0.8, "formatter": _fmt_qty},
             {"key": "value", "label": "Value", "align": "RIGHT", "width": 1.1, "formatter": _fmt_num},
         ], "rows": data["transfers"]},
    ]
    return _render_pdf(db, current_user, title="STOCK ADJUSTMENT & TRANSFER REGISTER",
                       filename="pharmacy_adjustment_transfer_register.pdf",
                       period=_period(date_from, date_to), sections=sections, store_id=store_id)


# ===========================================================================
# 6. Supplier ledger
# ===========================================================================

def _supplier_opening_master(sup: PharmacySupplier) -> float:
    # Same convention as GET /suppliers/{id}/payables: Dr opening is positive.
    ob = float(sup.opening_balance or 0)
    return -ob if (sup.opening_balance_dr_cr or "Dr").upper() == "CR" else ob


def _supplier_entries(db: Session, hid: int, supplier_ids: Optional[set]) -> Dict[int, list]:
    """supplier_id -> list of entry dicts (date, seq, type, ref, description, debit, credit).

    credit = increases amount payable (purchases); debit = reduces it
    (payments, debit notes, cash settled at purchase)."""
    out: Dict[int, list] = defaultdict(list)

    pq = db.query(PharmacyPurchase).filter(
        PharmacyPurchase.hospital_id == hid,
        PharmacyPurchase.status == "confirmed",
    )
    if supplier_ids is not None:
        pq = pq.filter(PharmacyPurchase.supplier_id.in_(supplier_ids))
    for p in pq.all():
        amt = float(p.grand_total or 0)
        inv = f" / Inv {p.invoice_number}" if p.invoice_number else ""
        out[p.supplier_id].append({
            "date": p.entry_date, "seq": (0, p.id), "type": "purchase",
            "reference": p.purchase_number,
            "description": f"Purchase ({p.payment_type or 'cash'}){inv}",
            "debit": 0.0, "credit": amt,
        })
        if (p.payment_type or "cash") != "credit":
            out[p.supplier_id].append({
                "date": p.entry_date, "seq": (1, p.id), "type": "cash_purchase_payment",
                "reference": p.purchase_number,
                "description": "Paid at purchase (cash)",
                "debit": amt, "credit": 0.0,
            })

    payq = db.query(PharmacySupplierPayment).filter(
        PharmacySupplierPayment.hospital_id == hid,
        PharmacySupplierPayment.status == "recorded",
    )
    if supplier_ids is not None:
        payq = payq.filter(PharmacySupplierPayment.supplier_id.in_(supplier_ids))
    for pay in payq.all():
        ref = f" ({pay.reference})" if pay.reference else ""
        out[pay.supplier_id].append({
            "date": pay.paid_on, "seq": (2, pay.id), "type": "payment",
            "reference": pay.payment_number,
            "description": f"Payment — {(pay.mode or '').upper()}{ref}",
            "debit": float(pay.amount or 0), "credit": 0.0,
        })

    dnq = db.query(PharmacyDebitNote).filter(
        PharmacyDebitNote.hospital_id == hid,
        PharmacyDebitNote.status == "issued",
    )
    if supplier_ids is not None:
        dnq = dnq.filter(PharmacyDebitNote.supplier_id.in_(supplier_ids))
    for dn in dnq.all():
        pr = dn.purchase_return
        out[dn.supplier_id].append({
            "date": dn.debit_note_date, "seq": (3, dn.id), "type": "debit_note",
            "reference": dn.debit_note_number,
            "description": f"Debit note (purchase return {pr.return_number})" if pr else "Debit note",
            "debit": float(dn.amount or 0), "credit": 0.0,
        })
    for v in out.values():
        v.sort(key=lambda e: (e["date"] or date.min, e["seq"]))
    return out


_LEDGER_AMOUNT_KEYS = ("opening_balance", "purchases", "payments", "debit_notes", "closing_balance")


@router.get("/reports/supplier-ledger")
def supplier_ledger_report(
    supplier_id: Optional[int] = Query(None, description="Omit for an all-supplier summary"),
    account_group: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    """Running supplier statement. Balance = amount payable to the supplier
    (opening master balance + purchases − payments − debit notes). Cash
    purchases appear as a purchase plus an equal 'paid at purchase' line.
    Without `supplier_id` returns one summary row per supplier plus `groups`,
    the same totals per account group; `account_group` limits both to one group
    (ignored when `supplier_id` is given)."""
    hid = current_user.hospital_id
    sq = db.query(PharmacySupplier).filter(PharmacySupplier.hospital_id == hid)
    if supplier_id:
        sq = sq.filter(PharmacySupplier.id == supplier_id)
    suppliers = sq.order_by(PharmacySupplier.name.asc()).all()
    if supplier_id and not suppliers:
        raise HTTPException(status_code=404, detail="Supplier not found")
    by_group = bool(account_group and account_group.strip()) and not supplier_id
    if by_group:
        wanted = account_group_key(account_group)
        suppliers = [s for s in suppliers if account_group_key(s.account_group) == wanted]
    entries = _supplier_entries(db, hid, {s.id for s in suppliers} if supplier_id or by_group else None)

    def _in_range(d):
        if d is None:
            return date_from is None
        return (date_from is None or d >= date_from) and (date_to is None or d <= date_to)

    def _before(d):
        return date_from is not None and d is not None and d < date_from

    summary_rows = []
    detail = None
    for sup in suppliers:
        opening = _supplier_opening_master(sup)
        rows = []
        purchases = payments = dns = 0.0
        for e in entries.get(sup.id, []):
            if _before(e["date"]):
                opening += e["credit"] - e["debit"]
            elif _in_range(e["date"]):
                rows.append(e)
                if e["type"] == "purchase":
                    purchases += e["credit"]
                elif e["type"] == "debit_note":
                    dns += e["debit"]
                else:
                    payments += e["debit"]
        bal = opening
        ledger_rows = []
        for e in rows:
            bal += e["credit"] - e["debit"]
            ledger_rows.append({
                "date": e["date"], "type": e["type"], "reference": e["reference"],
                "description": e["description"],
                "debit": _r2(e["debit"]), "credit": _r2(e["credit"]), "balance": _r2(bal),
            })
        srow = {
            "supplier_id": sup.id,
            "supplier_name": sup.name,
            "account_group": normalize_account_group(sup.account_group),
            "opening_balance": _r2(opening),
            "purchases": _r2(purchases),
            "payments": _r2(payments),
            "debit_notes": _r2(dns),
            "closing_balance": _r2(bal),
        }
        if supplier_id:
            detail = {"supplier": srow, "rows": ledger_rows}
        elif ledger_rows or abs(opening) > 0.005:
            summary_rows.append(srow)

    if supplier_id:
        return {
            "date_from": date_from, "date_to": date_to,
            "summary": detail["supplier"],
            "rows": detail["rows"],
        }

    def _totals(rows):
        return {"suppliers": len(rows),
                **{k: _r2(sum(r[k] for r in rows)) for k in _LEDGER_AMOUNT_KEYS}}

    grouped: Dict[str, list] = defaultdict(list)
    for r in summary_rows:
        grouped[account_group_key(r["account_group"])].append(r)
    return {
        "date_from": date_from, "date_to": date_to,
        "summary": _totals(summary_rows),
        "rows": summary_rows,
        "groups": [{"account_group": rows[0]["account_group"], **_totals(rows)}
                   for _, rows in sorted(grouped.items())],
    }


@router.get("/reports/supplier-ledger/pdf")
def supplier_ledger_pdf(
    supplier_id: Optional[int] = None,
    account_group: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    data = supplier_ledger_report(supplier_id=supplier_id, account_group=account_group,
                                  date_from=date_from, date_to=date_to,
                                  db=db, current_user=current_user)
    s = data["summary"]
    if supplier_id:
        cols = [
            {"key": "date", "label": "Date", "width": 1.1, "formatter": _fmt_date},
            {"key": "reference", "label": "Ref", "width": 1.5, "formatter": lambda v: v or "—"},
            {"key": "description", "label": "Particulars", "width": 3.5},
            {"key": "debit", "label": "Debit (paid)", "align": "RIGHT", "width": 1.3, "formatter": _fmt_num},
            {"key": "credit", "label": "Credit (billed)", "align": "RIGHT", "width": 1.3, "formatter": _fmt_num},
            {"key": "balance", "label": "Balance", "align": "RIGHT", "width": 1.4, "formatter": _fmt_num},
        ]
        rows = (
            [{"date": date_from, "reference": "", "description": "Opening balance",
              "debit": None, "credit": None, "balance": s["opening_balance"]}]
            + data["rows"]
            + [{"date": date_to, "reference": "", "description": "Closing balance",
                "debit": s["payments"] + s["debit_notes"], "credit": s["purchases"],
                "balance": s["closing_balance"]}]
        )
        title = f"SUPPLIER LEDGER — {s['supplier_name']}"
        meta = {"Opening": _fmt_num(s["opening_balance"]), "Closing": _fmt_num(s["closing_balance"])}
    else:
        cols = [
            {"key": "supplier_name", "label": "Supplier", "width": 3},
            {"key": "opening_balance", "label": "Opening", "align": "RIGHT", "width": 1.3, "formatter": _fmt_num},
            {"key": "purchases", "label": "Purchases", "align": "RIGHT", "width": 1.3, "formatter": _fmt_num},
            {"key": "payments", "label": "Payments", "align": "RIGHT", "width": 1.3, "formatter": _fmt_num},
            {"key": "debit_notes", "label": "Debit Notes", "align": "RIGHT", "width": 1.3, "formatter": _fmt_num},
            {"key": "closing_balance", "label": "Closing", "align": "RIGHT", "width": 1.3, "formatter": _fmt_num},
        ]
        # One block per account group, each closed by its own subtotal.
        rows = []
        for g in data["groups"]:
            key = account_group_key(g["account_group"])
            rows += [r for r in data["rows"] if account_group_key(r["account_group"]) == key]
            rows.append({"supplier_name": f"Subtotal: {g['account_group']}",
                         **{k: g[k] for k in _LEDGER_AMOUNT_KEYS}})
        if rows:
            rows.append({"supplier_name": "TOTAL", **{k: s[k] for k in _LEDGER_AMOUNT_KEYS}})
        title = "SUPPLIER LEDGER — SUMMARY"
        meta = {"Suppliers": s["suppliers"]}
        if account_group and account_group.strip():
            meta["Account group"] = normalize_account_group(account_group)
    meta["Balance"] = "payable to supplier"
    return _render_pdf(db, current_user, title=title, filename="pharmacy_supplier_ledger.pdf",
                       period=_period(date_from, date_to), columns=cols, rows=rows, meta=meta,
                       store_scoped=False)


# ===========================================================================
# 7. Purchase price history
# ===========================================================================

@router.get("/reports/purchase-price-history")
def purchase_price_history_report(
    medicine_id: Optional[int] = None,
    medicine_q: Optional[str] = Query(None, description="Medicine name / code contains"),
    supplier_id: Optional[int] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    threshold_pct: float = Query(10.0, ge=0, le=1000, description="Flag rate increases above this %"),
    only_changes: bool = Query(False, description="Only rows where the rate or MRP changed"),
    only_flagged: bool = Query(False),
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    """Every confirmed purchase line per medicine in date order with the change
    versus the previous purchase of that medicine (same supplier when
    `supplier_id` is set). Rates are compared per base unit so pack-size changes
    don't look like price changes; % changes > `threshold_pct` are flagged."""
    hid = current_user.hospital_id
    report_store = resolve_report_store_filter(db, current_user, store_id)
    med_ids = _medicine_filter_ids(db, hid, medicine_id, medicine_q)
    q = db.query(PharmacyPurchaseItem, PharmacyPurchase).join(
        PharmacyPurchase, PharmacyPurchase.id == PharmacyPurchaseItem.purchase_id,
    ).filter(
        PharmacyPurchase.hospital_id == hid,
        PharmacyPurchase.status == "confirmed",
    )
    if med_ids is not None:
        if not med_ids:
            return {"summary": {"lines": 0, "medicines": 0, "flagged": 0}, "rows": []}
        q = q.filter(PharmacyPurchaseItem.medicine_id.in_(med_ids))
    if supplier_id:
        q = q.filter(PharmacyPurchase.supplier_id == supplier_id)
    if report_store is not None:
        q = q.filter(PharmacyPurchase.store_id == report_store)
    if date_to:
        q = q.filter(PharmacyPurchase.entry_date <= date_to)  # date_from applied after prev calc
    pairs = q.all()
    pairs.sort(key=lambda t: (t[0].medicine_id, t[1].entry_date or date.min, t[1].id, t[0].id))

    meds = _medicine_map(db, hid)
    sup_names = {s.id: s.name for s in db.query(PharmacySupplier.id, PharmacySupplier.name).filter(
        PharmacySupplier.hospital_id == hid).all()}

    rows = []
    prev: Dict[int, tuple] = {}
    for it, p in pairs:
        unit = _purchase_rate_unit(it)
        scf = max(1, int(it.strip_conversion_factor or 1))
        mrp_unit = float(it.mrp or 0) / scf
        last = prev.get(it.medicine_id)
        prev[it.medicine_id] = (unit, mrp_unit, it.purchase_rate, it.mrp, sup_names.get(p.supplier_id))
        if date_from and p.entry_date and p.entry_date < date_from:
            continue
        rate_chg = mrp_chg = None
        if last:
            if last[0] > 0:
                rate_chg = round((unit - last[0]) / last[0] * 100.0, 2)
            if last[1] > 0:
                mrp_chg = round((mrp_unit - last[1]) / last[1] * 100.0, 2)
        changed = bool(last) and ((rate_chg or 0) != 0 or (mrp_chg or 0) != 0)
        flagged = rate_chg is not None and rate_chg > threshold_pct
        if only_changes and not changed:
            continue
        if only_flagged and not flagged:
            continue
        med = meds.get(it.medicine_id)
        rows.append({
            "medicine_id": it.medicine_id,
            "medicine_name": med.name if med else f"#{it.medicine_id}",
            "date": p.entry_date,
            "purchase_number": p.purchase_number,
            "invoice_number": p.invoice_number,
            "supplier_id": p.supplier_id,
            "supplier_name": sup_names.get(p.supplier_id),
            "batch_number": it.batch_number,
            "pack_size": scf,
            "quantity": _r3(it.quantity),
            "purchase_rate": _r2(it.purchase_rate),
            "mrp": _r2(it.mrp),
            "discount_pct": _r2(it.discount_pct),
            "prev_rate": _r2(last[2]) if last else None,
            "prev_supplier": last[4] if last else None,
            "rate_change_pct": rate_chg,
            "mrp_change_pct": mrp_chg,
            "flagged": flagged,
        })
    rows.sort(key=lambda r: ((r["medicine_name"] or "").lower(), r["date"] or date.min))
    return {
        "threshold_pct": threshold_pct,
        "summary": {
            "lines": len(rows),
            "medicines": len({r["medicine_id"] for r in rows}),
            "flagged": sum(1 for r in rows if r["flagged"]),
            "increases": sum(1 for r in rows if (r["rate_change_pct"] or 0) > 0),
            "decreases": sum(1 for r in rows if (r["rate_change_pct"] or 0) < 0),
        },
        "rows": rows,
    }


@router.get("/reports/purchase-price-history/pdf")
def purchase_price_history_pdf(
    medicine_id: Optional[int] = None,
    medicine_q: Optional[str] = None,
    supplier_id: Optional[int] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    threshold_pct: float = Query(10.0, ge=0, le=1000),
    only_changes: bool = False,
    only_flagged: bool = False,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    data = purchase_price_history_report(
        medicine_id=medicine_id, medicine_q=medicine_q, supplier_id=supplier_id,
        date_from=date_from, date_to=date_to, threshold_pct=threshold_pct,
        only_changes=only_changes, only_flagged=only_flagged, store_id=store_id,
        db=db, current_user=current_user,
    )
    cols = [
        {"key": "medicine_name", "label": "Medicine", "width": 2.6},
        {"key": "date", "label": "Date", "width": 1, "formatter": _fmt_date},
        {"key": "supplier_name", "label": "Supplier", "width": 2, "formatter": lambda v: v or "—"},
        {"key": "purchase_number", "label": "Purchase", "width": 1.3},
        {"key": "pack_size", "label": "Pack", "align": "RIGHT", "width": 0.6},
        {"key": "purchase_rate", "label": "Rate", "align": "RIGHT", "width": 0.9, "formatter": _fmt_num},
        {"key": "prev_rate", "label": "Prev Rate", "align": "RIGHT", "width": 0.9, "formatter": _fmt_num},
        {"key": "rate_change_pct", "label": "Rate Δ%", "align": "RIGHT", "width": 0.9, "formatter": _fmt_pct},
        {"key": "mrp", "label": "MRP", "align": "RIGHT", "width": 0.9, "formatter": _fmt_num},
        {"key": "mrp_change_pct", "label": "MRP Δ%", "align": "RIGHT", "width": 0.9, "formatter": _fmt_pct},
        {"key": "flagged", "label": "Flag", "align": "CENTER", "width": 0.6, "formatter": lambda v: "▲" if v else ""},
    ]
    s = data["summary"]
    return _render_pdf(db, current_user, title="PURCHASE PRICE HISTORY", filename="pharmacy_price_history.pdf",
                       period=_period(date_from, date_to), columns=cols, rows=data["rows"],
                       meta={"Flag above": f"{threshold_pct:g}%", "Flagged": s["flagged"]},
                       store_id=store_id)


# ===========================================================================
# 8. Prescription -> pharmacy conversion
# ===========================================================================

@router.get("/reports/rx-conversion")
def rx_conversion_report(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    doctor_id: Optional[int] = None,
    source: str = Query("all", pattern="^(all|op|ip)$", description="op = no admission, ip = admission Rx"),
    lost_limit: int = Query(100, ge=1, le=1000),
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    """Prescriptions written (pharmacy Rx queue, which mirrors doctor OP/IP
    prescriptions) vs quantities dispensed by the pharmacy.

    Cancelled Rx are counted separately and excluded from conversion %.
    rx_conversion_pct = Rx with any quantity dispensed ÷ non-cancelled Rx.
    qty_conversion_pct = qty dispensed ÷ qty prescribed. Lost medicines are the
    undispensed remainder of non-cancelled Rx, valued at the Rx unit price.
    """
    from app.models.patient import Patient

    hid = current_user.hospital_id
    q = db.query(Prescription).join(Patient, Patient.id == Prescription.patient_id).filter(
        Patient.hospital_id == hid,
    )
    if date_from:
        q = q.filter(Prescription.prescription_date >= _day_start(date_from))
    if date_to:
        q = q.filter(Prescription.prescription_date <= _day_end(date_to))
    if doctor_id:
        q = q.filter(Prescription.doctor_id == doctor_id)
    if source == "op":
        q = q.filter(Prescription.admission_id.is_(None))
    elif source == "ip":
        q = q.filter(Prescription.admission_id.isnot(None))
    rxs = q.all()
    rx_ids = [r.id for r in rxs]
    items_by_rx: Dict[int, list] = defaultdict(list)
    for i in range(0, len(rx_ids), 500):
        for it in db.query(PrescriptionItem).filter(PrescriptionItem.prescription_id.in_(rx_ids[i:i + 500])).all():
            items_by_rx[it.prescription_id].append(it)
    doctors = _user_names(db, [r.doctor_id for r in rxs])
    meds = _medicine_map(db, hid)

    def _blank():
        return {"rx_written": 0, "rx_cancelled": 0, "rx_fully_dispensed": 0, "rx_partially_dispensed": 0,
                "rx_not_dispensed": 0, "items_prescribed": 0, "items_dispensed": 0,
                "qty_prescribed": 0.0, "qty_dispensed": 0.0, "value_prescribed": 0.0, "value_lost": 0.0}

    by_doc: Dict[int, dict] = defaultdict(_blank)
    overall = _blank()
    lost: Dict[int, dict] = {}
    for rx in rxs:
        items = items_by_rx.get(rx.id, [])
        for bucket in (by_doc[rx.doctor_id], overall):
            bucket["rx_written"] += 1
        if (rx.status or "") == "cancelled":
            for bucket in (by_doc[rx.doctor_id], overall):
                bucket["rx_cancelled"] += 1
            continue
        pres = sum(float(i.quantity_prescribed or 0) for i in items)
        disp = sum(min(float(i.quantity_dispensed or 0), float(i.quantity_prescribed or 0)) for i in items)
        any_disp = disp > 0
        full = items and all(float(i.quantity_dispensed or 0) >= float(i.quantity_prescribed or 0) - 1e-9 for i in items)
        for bucket in (by_doc[rx.doctor_id], overall):
            if any_disp and full:
                bucket["rx_fully_dispensed"] += 1
            elif any_disp:
                bucket["rx_partially_dispensed"] += 1
            else:
                bucket["rx_not_dispensed"] += 1
            bucket["items_prescribed"] += len(items)
            bucket["items_dispensed"] += sum(1 for i in items if float(i.quantity_dispensed or 0) > 0)
            bucket["qty_prescribed"] += pres
            bucket["qty_dispensed"] += disp
        for i in items:
            qp = float(i.quantity_prescribed or 0)
            qd = min(float(i.quantity_dispensed or 0), qp)
            price = float(i.unit_price or 0)
            rem = max(0.0, qp - qd)
            for bucket in (by_doc[rx.doctor_id], overall):
                bucket["value_prescribed"] += qp * price
                bucket["value_lost"] += rem * price
            if rem > 0:
                m = lost.setdefault(i.medicine_id, {"qty_prescribed": 0.0, "qty_dispensed": 0.0,
                                                    "qty_lost": 0.0, "value_lost": 0.0, "rx": set()})
                m["qty_lost"] += rem
                m["value_lost"] += rem * price
                m["rx"].add(rx.id)
            if i.medicine_id in lost:
                lost[i.medicine_id]["qty_prescribed"] += qp
                lost[i.medicine_id]["qty_dispensed"] += qd

    def _finish(b: dict) -> dict:
        active = b["rx_written"] - b["rx_cancelled"]
        converted = b["rx_fully_dispensed"] + b["rx_partially_dispensed"]
        out = {k: (_r3(v) if isinstance(v, float) else v) for k, v in b.items()}
        out["value_prescribed"] = _r2(b["value_prescribed"])
        out["value_lost"] = _r2(b["value_lost"])
        out["rx_conversion_pct"] = round(converted / active * 100.0, 1) if active else None
        out["qty_conversion_pct"] = round(b["qty_dispensed"] / b["qty_prescribed"] * 100.0, 1) if b["qty_prescribed"] else None
        return out

    doctor_rows = []
    for did, b in by_doc.items():
        doctor_rows.append({"doctor_id": did, "doctor_name": doctors.get(did, f"#{did}"), **_finish(b)})
    doctor_rows.sort(key=lambda r: -r["rx_written"])

    lost_rows = []
    for mid, m in lost.items():
        med = meds.get(mid)
        lost_rows.append({
            "medicine_id": mid,
            "medicine_name": med.name if med else f"#{mid}",
            "rx_count": len(m["rx"]),
            "qty_prescribed": _r3(m["qty_prescribed"]),
            "qty_dispensed": _r3(m["qty_dispensed"]),
            "qty_lost": _r3(m["qty_lost"]),
            "value_lost": _r2(m["value_lost"]),
        })
    lost_rows.sort(key=lambda r: (-r["value_lost"], -r["qty_lost"]))
    return {
        "date_from": date_from, "date_to": date_to, "source": source,
        "summary": _finish(overall),
        "by_doctor": doctor_rows,
        "lost_medicines": lost_rows[:lost_limit],
    }


@router.get("/reports/rx-conversion/pdf")
def rx_conversion_pdf(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    doctor_id: Optional[int] = None,
    source: str = Query("all", pattern="^(all|op|ip)$"),
    lost_limit: int = Query(100, ge=1, le=1000),
    db: Session = Depends(get_db),
    current_user: User = Depends(_PERM),
):
    data = rx_conversion_report(date_from=date_from, date_to=date_to, doctor_id=doctor_id, source=source,
                                lost_limit=lost_limit, db=db, current_user=current_user)
    s = data["summary"]
    doc_cols = [
        {"key": "doctor_name", "label": "Doctor", "width": 2.5},
        {"key": "rx_written", "label": "Rx", "align": "RIGHT", "width": 0.7},
        {"key": "rx_cancelled", "label": "Cancelled", "align": "RIGHT", "width": 0.9},
        {"key": "rx_fully_dispensed", "label": "Full", "align": "RIGHT", "width": 0.7},
        {"key": "rx_partially_dispensed", "label": "Partial", "align": "RIGHT", "width": 0.7},
        {"key": "rx_not_dispensed", "label": "None", "align": "RIGHT", "width": 0.7},
        {"key": "rx_conversion_pct", "label": "Rx Conv %", "align": "RIGHT", "width": 0.9, "formatter": _fmt_pct},
        {"key": "qty_conversion_pct", "label": "Qty Conv %", "align": "RIGHT", "width": 0.9, "formatter": _fmt_pct},
        {"key": "value_prescribed", "label": "Rx Value", "align": "RIGHT", "width": 1.1, "formatter": _fmt_num},
        {"key": "value_lost", "label": "Lost Value", "align": "RIGHT", "width": 1.1, "formatter": _fmt_num},
    ]
    total_row = {"doctor_name": "OVERALL", **s}
    sections = [
        {"title": "By doctor", "columns": doc_cols,
         "rows": data["by_doctor"] + ([total_row] if data["by_doctor"] else [])},
        {"title": "Lost medicines (prescribed, not dispensed)", "columns": [
            {"key": "medicine_name", "label": "Medicine", "width": 3},
            {"key": "rx_count", "label": "Rx", "align": "RIGHT", "width": 0.7},
            {"key": "qty_prescribed", "label": "Prescribed", "align": "RIGHT", "width": 1, "formatter": _fmt_qty},
            {"key": "qty_dispensed", "label": "Dispensed", "align": "RIGHT", "width": 1, "formatter": _fmt_qty},
            {"key": "qty_lost", "label": "Lost Qty", "align": "RIGHT", "width": 1, "formatter": _fmt_qty},
            {"key": "value_lost", "label": "Lost Value", "align": "RIGHT", "width": 1.2, "formatter": _fmt_num},
        ], "rows": data["lost_medicines"]},
    ]
    return _render_pdf(db, current_user, title="PRESCRIPTION → PHARMACY CONVERSION",
                       filename="pharmacy_rx_conversion.pdf", period=_period(date_from, date_to),
                       sections=sections,
                       meta={"Source": source.upper(), "Rx conversion": _fmt_pct(s["rx_conversion_pct"]),
                             "Qty conversion": _fmt_pct(s["qty_conversion_pct"])},
                       store_scoped=False)
