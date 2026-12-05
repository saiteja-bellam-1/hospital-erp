"""Per-medicine insights for the pharmacy item page.

Prefix: /api/pharmacy (registered in main.py)

Endpoints
---------
GET /medicines/{mid}/insights         KPIs, monthly trend, stock by store/batch,
                                      supplier comparison, top doctors/patients
GET /medicines/{mid}/sales-history    paginated line-level sales with cost/margin
GET /medicines/{mid}/purchase-ledger  paginated purchase lines with tax, effective
                                      cost and % rate change vs previous purchase

Money conventions (match POS — see ``compute_line_tax``)
-------------------------------------------------------
* ``PharmacySaleItem.line_total`` is tax-inclusive in both tax modes, so the
  taxable (ex-tax) value is ``line_total / (1 + tax_pct/100)``.
* A sale-level ``bill_discount_amount`` is apportioned to each line by its share
  of the sale's summed ``line_total`` (the same base POS subtracts it from).
* Revenue = ex-tax value after line + bill discount. Returns are subtracted at
  their own ex-tax value (scaled by the original sale's bill-discount ratio).
* COGS = (paid qty + free qty) × batch ``cost_price`` (per-tablet effective
  cost, free goods already spread in). Restocked returns reverse their COGS;
  non-restocked returns keep it (the goods are lost).
* Voided sales and non-confirmed returns are excluded.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func as sa_func
from sqlalchemy.orm import Session

from config.database import get_db
from app.models.pharmacy import (
    Medicine,
    PharmacyInventory,
    PharmacyPurchase,
    PharmacyPurchaseItem,
    PharmacySale,
    PharmacySaleItem,
    PharmacySaleReturn,
    PharmacySaleReturnItem,
    PharmacyStore,
    PharmacySupplier,
)
from app.models.user import User
from app.services.pharmacy_store_service import resolve_report_store_filter
from app.utils.auth import Modules
from app.utils.dependencies import require_feature_permission

router = APIRouter()

# Cost/margin data is commercially sensitive: POS operators and transfer clerks
# hold ``view_catalog`` but not ``view_reports``; pharmacists, satellite admins
# and pharmacy admins do. So the item insights use the reports permission.
_PERM = "view_reports"

_EXPIRY_SENTINEL = date(2099, 12, 31)
_PURCHASE_STATUSES = ("confirmed", "revoked_partial")
_PURCHASE_LEDGER_STATUSES = ("confirmed", "revoked", "revoked_partial")


def _r2(v: float) -> float:
    return round(float(v or 0) + 0.0, 2)


def _r3(v: float) -> float:
    return round(float(v or 0) + 0.0, 3)


def _ex_tax(line_total: float, tax_pct: float) -> float:
    pct = max(0.0, float(tax_pct or 0))
    total = float(line_total or 0)
    return total / (1 + pct / 100.0) if pct > 0 else total


def _start(d: Optional[date]) -> Optional[datetime]:
    return datetime.combine(d, datetime.min.time()) if d else None


def _end(d: Optional[date]) -> Optional[datetime]:
    return datetime.combine(d, datetime.max.time()) if d else None


def _get_medicine(db: Session, mid: int, hospital_id: int) -> Medicine:
    med = db.query(Medicine).filter(
        Medicine.id == mid, Medicine.hospital_id == hospital_id,
    ).first()
    if not med:
        raise HTTPException(status_code=404, detail="Medicine not found")
    return med


def _user_name(u: Optional[User]) -> Optional[str]:
    if not u:
        return None
    name = f"{u.first_name or ''} {u.last_name or ''}".strip()
    return name or u.username


def _purchase_tax_pct(item: PharmacyPurchaseItem) -> float:
    split = float(item.sgst_pct or 0) + float(item.cgst_pct or 0)
    return max(split, float(item.igst_pct or 0))


def _effective_tab_cost(item: PharmacyPurchaseItem) -> float:
    scf = max(1, int(item.strip_conversion_factor or 1))
    strips = float(item.quantity or 0) + float(item.free_quantity or 0)
    if strips <= 0:
        return 0.0
    return float(item.quantity or 0) * float(item.purchase_rate or 0) / (strips * scf)


# ---------------------------------------------------------------------------
# Sale / return line loaders (shared by insights + sales history)
# ---------------------------------------------------------------------------

class _SaleLine:
    __slots__ = (
        "item", "sale", "batch", "gross", "line_disc", "bill_disc", "tax",
        "revenue", "cost", "returned_qty",
    )


def _bill_ratio(db: Session, sales: List[PharmacySale]) -> Dict[int, float]:
    """sale_id -> fraction of the summed line_total kept after bill discount."""
    ids = [s.id for s in sales if float(s.bill_discount_amount or 0) > 0]
    out: Dict[int, float] = {}
    if not ids:
        return out
    sums = dict(db.query(
        PharmacySaleItem.sale_id, sa_func.coalesce(sa_func.sum(PharmacySaleItem.line_total), 0),
    ).filter(PharmacySaleItem.sale_id.in_(ids)).group_by(PharmacySaleItem.sale_id).all())
    for s in sales:
        total = float(sums.get(s.id) or 0)
        disc = float(s.bill_discount_amount or 0)
        if s.id in sums and total > 0 and disc > 0:
            out[s.id] = max(0.0, 1.0 - min(disc, total) / total)
    return out


def _load_sale_lines(
    db: Session,
    mid: int,
    hospital_id: int,
    store_id: Optional[int],
    start: Optional[datetime],
    end: Optional[datetime],
    *,
    with_returns: bool = False,
) -> List[_SaleLine]:
    q = db.query(PharmacySaleItem, PharmacySale, PharmacyInventory).join(
        PharmacySale, PharmacySale.id == PharmacySaleItem.sale_id,
    ).outerjoin(
        PharmacyInventory, PharmacyInventory.id == PharmacySaleItem.batch_id,
    ).filter(
        PharmacySaleItem.medicine_id == mid,
        PharmacySale.hospital_id == hospital_id,
        PharmacySale.status == "completed",
    )
    if store_id is not None:
        q = q.filter(PharmacySale.store_id == store_id)
    if start:
        q = q.filter(PharmacySale.sale_date >= start)
    if end:
        q = q.filter(PharmacySale.sale_date <= end)
    rows = q.order_by(PharmacySale.sale_date.desc(), PharmacySaleItem.id.desc()).all()

    ratios = _bill_ratio(db, list({s.id: s for _, s, _ in rows}.values()))
    returned: Dict[int, float] = {}
    if with_returns and rows:
        item_ids = [it.id for it, _, _ in rows]
        for sid, qty in db.query(
            PharmacySaleReturnItem.sale_item_id,
            sa_func.coalesce(sa_func.sum(PharmacySaleReturnItem.quantity), 0),
        ).join(
            PharmacySaleReturn, PharmacySaleReturn.id == PharmacySaleReturnItem.sale_return_id,
        ).filter(
            PharmacySaleReturn.status == "confirmed",
            PharmacySaleReturnItem.sale_item_id.in_(item_ids),
        ).group_by(PharmacySaleReturnItem.sale_item_id).all():
            returned[sid] = float(qty or 0)

    out: List[_SaleLine] = []
    for it, sale, batch in rows:
        ln = _SaleLine()
        ln.item, ln.sale, ln.batch = it, sale, batch
        qty = float(it.quantity or 0)
        free = float(it.free_quantity or 0)
        ln.gross = qty * float(it.rate or 0)
        ln.line_disc = ln.gross * float(it.discount_pct or 0) / 100.0
        ratio = ratios.get(sale.id, 1.0)
        ln.bill_disc = float(it.line_total or 0) * (1.0 - ratio)
        ex_tax = _ex_tax(it.line_total, it.tax_pct)
        ln.revenue = ex_tax * ratio
        ln.tax = (float(it.line_total or 0) - ex_tax) * ratio
        ln.cost = (qty + free) * float((batch.cost_price if batch else 0) or 0)
        ln.returned_qty = returned.get(it.id, 0.0)
        out.append(ln)
    return out


class _ReturnLine:
    __slots__ = ("item", "ret", "qty", "revenue", "cost")


def _load_return_lines(
    db: Session,
    mid: int,
    hospital_id: int,
    store_id: Optional[int],
    start: Optional[date],
    end: Optional[date],
) -> List[_ReturnLine]:
    q = db.query(PharmacySaleReturnItem, PharmacySaleReturn, PharmacyInventory).join(
        PharmacySaleReturn, PharmacySaleReturn.id == PharmacySaleReturnItem.sale_return_id,
    ).outerjoin(
        PharmacyInventory, PharmacyInventory.id == PharmacySaleReturnItem.batch_id,
    ).filter(
        PharmacySaleReturnItem.medicine_id == mid,
        PharmacySaleReturn.hospital_id == hospital_id,
        PharmacySaleReturn.status == "confirmed",
    )
    if store_id is not None:
        q = q.filter(PharmacySaleReturn.store_id == store_id)
    if start:
        q = q.filter(PharmacySaleReturn.return_date >= start)
    if end:
        q = q.filter(PharmacySaleReturn.return_date <= end)
    rows = q.all()
    sale_ids = {r.sale_id for _, r, _ in rows if r.sale_id}
    sales = db.query(PharmacySale).filter(PharmacySale.id.in_(sale_ids)).all() if sale_ids else []
    ratios = _bill_ratio(db, sales)

    out: List[_ReturnLine] = []
    for it, ret, batch in rows:
        ln = _ReturnLine()
        ln.item, ln.ret = it, ret
        ln.qty = float(it.quantity or 0)
        ratio = ratios.get(ret.sale_id, 1.0) if ret.sale_id else 1.0
        ln.revenue = _ex_tax(it.line_total, it.tax_pct) * ratio
        cost_price = float((batch.cost_price if batch else 0) or 0)
        ln.cost = ln.qty * cost_price if it.restock else 0.0
        out.append(ln)
    return out


# ---------------------------------------------------------------------------
# Insights
# ---------------------------------------------------------------------------

class InsightsKpis(BaseModel):
    qty_sold: float
    free_qty_given: float
    qty_returned: float
    net_qty: float
    gross_sales: float          # qty × rate, before any discount (as billed: incl. tax in inclusive mode)
    discount: float             # line + apportioned bill discount
    revenue: float              # net of discount and returns, excl. tax
    returns_value: float        # ex-tax value of returns (already netted from revenue)
    tax: float
    cogs: float
    margin: float
    margin_pct: float
    avg_selling_price: float    # revenue / net_qty (per tablet, ex-tax)
    avg_purchase_cost: Optional[float] = None   # weighted per-tablet effective cost, purchases in range
    avg_purchase_rate: Optional[float] = None   # weighted per-strip purchase rate, purchases in range
    qty_purchased: float = 0.0  # tablets (paid + free) received in range
    invoices: int
    last_sale_date: Optional[datetime] = None
    last_purchase_date: Optional[date] = None
    last_purchase_supplier: Optional[str] = None
    last_purchase_rate: Optional[float] = None
    last_purchase_number: Optional[str] = None


class StockBatchRow(BaseModel):
    batch_id: int
    batch_number: str
    expiry_date: Optional[date] = None
    days_to_expiry: Optional[int] = None
    store_id: Optional[int] = None
    store_name: Optional[str] = None
    quantity: float
    strip_conversion_factor: int
    cost_price: float           # per tablet
    mrp: float                  # per strip
    value_cost: float
    value_mrp: float
    supplier_name: Optional[str] = None
    purchase_date: Optional[date] = None


class StockStoreRow(BaseModel):
    store_id: Optional[int] = None
    store_name: Optional[str] = None
    quantity: float
    value_cost: float
    value_mrp: float
    batches: int


class StockSummary(BaseModel):
    quantity: float
    value_cost: float
    value_mrp: float
    avg_daily_sales_30d: float
    days_of_cover: Optional[float] = None
    nearest_expiry: Optional[date] = None
    by_store: List[StockStoreRow]
    by_batch: List[StockBatchRow]


class TrendRow(BaseModel):
    month: str                  # YYYY-MM
    qty: float                  # net of returns
    revenue: float
    cogs: float
    margin: float


class SupplierRow(BaseModel):
    supplier_id: int
    supplier_name: str
    purchases: int
    qty_strips: float
    free_strips: float
    avg_rate: float             # weighted per-strip purchase rate
    min_rate: float
    max_rate: float
    avg_effective_cost: float   # per tablet, free goods spread in
    last_rate: float
    last_date: Optional[date] = None


class TopPartyRow(BaseModel):
    name: str
    phone: Optional[str] = None
    qty: float
    revenue: float
    invoices: int


class MedicineInsightsOut(BaseModel):
    medicine_id: int
    medicine_code: Optional[str] = None
    name: str
    generic_name: Optional[str] = None
    manufacturer: Optional[str] = None
    strip_conversion_factor: int = 1
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    store_id: Optional[int] = None
    kpis: InsightsKpis
    stock: StockSummary
    monthly_trend: List[TrendRow]
    suppliers: List[SupplierRow]
    top_doctors: List[TopPartyRow]
    top_patients: List[TopPartyRow]


def _month_key(d) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def _last_12_months(anchor: date) -> List[str]:
    keys = []
    y, m = anchor.year, anchor.month
    for _ in range(12):
        keys.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return list(reversed(keys))


@router.get("/medicines/{mid}/insights", response_model=MedicineInsightsOut)
def medicine_insights(
    mid: int,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    store_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, _PERM)),
):
    hid = current_user.hospital_id
    med = _get_medicine(db, mid, hid)
    store = resolve_report_store_filter(db, current_user, store_id)
    today = date.today()

    # ---- sales & returns in range -------------------------------------
    sale_lines = _load_sale_lines(db, mid, hid, store, _start(date_from), _end(date_to))
    ret_lines = _load_return_lines(db, mid, hid, store, date_from, date_to)

    qty_sold = sum(float(l.item.quantity or 0) for l in sale_lines)
    free_qty = sum(float(l.item.free_quantity or 0) for l in sale_lines)
    qty_ret = sum(l.qty for l in ret_lines)
    gross = sum(l.gross for l in sale_lines)
    discount = sum(l.line_disc + l.bill_disc for l in sale_lines)
    sales_rev = sum(l.revenue for l in sale_lines)
    ret_rev = sum(l.revenue for l in ret_lines)
    revenue = sales_rev - ret_rev
    cogs = sum(l.cost for l in sale_lines) - sum(l.cost for l in ret_lines)
    tax = sum(l.tax for l in sale_lines)
    margin = revenue - cogs
    net_qty = qty_sold - qty_ret
    last_sale = db.query(sa_func.max(PharmacySale.sale_date)).join(
        PharmacySaleItem, PharmacySaleItem.sale_id == PharmacySale.id,
    ).filter(
        PharmacySaleItem.medicine_id == mid,
        PharmacySale.hospital_id == hid,
        PharmacySale.status == "completed",
        *( [PharmacySale.store_id == store] if store is not None else [] ),
    ).scalar()

    # ---- purchases ----------------------------------------------------
    pq = db.query(PharmacyPurchaseItem, PharmacyPurchase, PharmacySupplier).join(
        PharmacyPurchase, PharmacyPurchase.id == PharmacyPurchaseItem.purchase_id,
    ).outerjoin(
        PharmacySupplier, PharmacySupplier.id == PharmacyPurchase.supplier_id,
    ).filter(
        PharmacyPurchaseItem.medicine_id == mid,
        PharmacyPurchase.hospital_id == hid,
        PharmacyPurchase.status.in_(_PURCHASE_STATUSES),
    )
    if store is not None:
        pq = pq.filter(PharmacyPurchase.store_id == store)
    purchases = pq.order_by(
        PharmacyPurchase.entry_date.asc(), PharmacyPurchase.id.asc(), PharmacyPurchaseItem.id.asc(),
    ).all()

    in_range = [
        (it, p) for it, p, _ in purchases
        if (not date_from or p.entry_date >= date_from) and (not date_to or p.entry_date <= date_to)
    ]
    paid_value = sum(float(it.quantity or 0) * float(it.purchase_rate or 0) for it, _ in in_range)
    paid_strips = sum(float(it.quantity or 0) for it, _ in in_range)
    tabs_in = sum(
        (float(it.quantity or 0) + float(it.free_quantity or 0)) * max(1, int(it.strip_conversion_factor or 1))
        for it, _ in in_range
    )
    last_p = purchases[-1] if purchases else None

    suppliers: Dict[int, dict] = {}
    for it, p, sup in purchases:
        s = suppliers.setdefault(p.supplier_id, {
            "name": (sup.name if sup else None) or f"#{p.supplier_id}",
            "pids": set(), "qty": 0.0, "free": 0.0, "value": 0.0, "tabs": 0.0,
            "rates": [], "last_rate": 0.0, "last_date": None,
        })
        rate = float(it.purchase_rate or 0)
        s["pids"].add(p.id)
        s["qty"] += float(it.quantity or 0)
        s["free"] += float(it.free_quantity or 0)
        s["value"] += float(it.quantity or 0) * rate
        s["tabs"] += (float(it.quantity or 0) + float(it.free_quantity or 0)) * max(1, int(it.strip_conversion_factor or 1))
        s["rates"].append(rate)
        s["last_rate"] = rate  # ordered ascending → final assignment is the latest
        s["last_date"] = p.entry_date
    supplier_rows = [
        SupplierRow(
            supplier_id=sid, supplier_name=s["name"], purchases=len(s["pids"]),
            qty_strips=_r3(s["qty"]), free_strips=_r3(s["free"]),
            avg_rate=_r2(s["value"] / s["qty"]) if s["qty"] else 0.0,
            min_rate=_r2(min(s["rates"])), max_rate=_r2(max(s["rates"])),
            avg_effective_cost=round(s["value"] / s["tabs"], 4) if s["tabs"] else 0.0,
            last_rate=_r2(s["last_rate"]), last_date=s["last_date"],
        )
        for sid, s in suppliers.items()
    ]
    supplier_rows.sort(key=lambda r: (r.avg_rate, r.supplier_name))

    # ---- stock --------------------------------------------------------
    iq = db.query(PharmacyInventory, PharmacyStore).outerjoin(
        PharmacyStore, PharmacyStore.id == PharmacyInventory.store_id,
    ).filter(
        PharmacyInventory.medicine_id == mid,
        PharmacyInventory.hospital_id == hid,
        PharmacyInventory.is_active == True,  # noqa: E712
        PharmacyInventory.quantity_in_stock > 0,
    )
    if store is not None:
        iq = iq.filter(PharmacyInventory.store_id == store)
    batch_rows: List[StockBatchRow] = []
    by_store: Dict[Optional[int], dict] = {}
    for inv, st in iq.order_by(PharmacyInventory.expiry_date.asc(), PharmacyInventory.id.asc()).all():
        qty = float(inv.quantity_in_stock or 0)
        scf = max(1, int(inv.strip_conversion_factor or 1))
        cost = float(inv.cost_price or 0)
        mrp = float(inv.mrp or 0)
        v_cost = qty * cost
        v_mrp = qty * mrp / scf   # batch MRP is per strip; stock is in tablets
        exp = inv.expiry_date if inv.expiry_date and inv.expiry_date != _EXPIRY_SENTINEL else None
        batch_rows.append(StockBatchRow(
            batch_id=inv.id, batch_number=inv.batch_number, expiry_date=exp,
            days_to_expiry=(exp - today).days if exp else None,
            store_id=inv.store_id, store_name=st.name if st else None,
            quantity=qty, strip_conversion_factor=scf,
            cost_price=round(cost, 4), mrp=_r2(mrp),
            value_cost=_r2(v_cost), value_mrp=_r2(v_mrp),
            supplier_name=inv.supplier, purchase_date=inv.purchase_date,
        ))
        b = by_store.setdefault(inv.store_id, {
            "name": st.name if st else None, "qty": 0.0, "cost": 0.0, "mrp": 0.0, "n": 0,
        })
        b["qty"] += qty
        b["cost"] += v_cost
        b["mrp"] += v_mrp
        b["n"] += 1
    stock_qty = sum(b.quantity for b in batch_rows)

    since30 = today - timedelta(days=29)
    l30 = _load_sale_lines(db, mid, hid, store, _start(since30), _end(today))
    r30 = _load_return_lines(db, mid, hid, store, since30, today)
    net30 = sum(float(l.item.quantity or 0) + float(l.item.free_quantity or 0) for l in l30) - sum(l.qty for l in r30)
    avg_daily = max(0.0, net30 / 30.0)

    stock = StockSummary(
        quantity=_r3(stock_qty),
        value_cost=_r2(sum(b["cost"] for b in by_store.values())),
        value_mrp=_r2(sum(b["mrp"] for b in by_store.values())),
        avg_daily_sales_30d=_r3(avg_daily),
        days_of_cover=round(stock_qty / avg_daily, 1) if avg_daily > 0 else None,
        nearest_expiry=min((b.expiry_date for b in batch_rows if b.expiry_date), default=None),
        by_store=[
            StockStoreRow(
                store_id=sid, store_name=b["name"], quantity=_r3(b["qty"]),
                value_cost=_r2(b["cost"]), value_mrp=_r2(b["mrp"]), batches=b["n"],
            ) for sid, b in sorted(by_store.items(), key=lambda kv: (kv[1]["name"] or ""))
        ],
        by_batch=batch_rows,
    )

    # ---- monthly trend: 12 months ending at date_to (or today) --------
    anchor = date_to or today
    months = _last_12_months(anchor)
    first_month = date(int(months[0][:4]), int(months[0][5:]), 1)
    trend_sales = _load_sale_lines(db, mid, hid, store, _start(first_month), _end(anchor))
    trend_rets = _load_return_lines(db, mid, hid, store, first_month, anchor)
    tb = {k: {"qty": 0.0, "rev": 0.0, "cogs": 0.0} for k in months}
    for l in trend_sales:
        k = _month_key(l.sale.sale_date)
        if k in tb:
            tb[k]["qty"] += float(l.item.quantity or 0)
            tb[k]["rev"] += l.revenue
            tb[k]["cogs"] += l.cost
    for l in trend_rets:
        k = _month_key(l.ret.return_date)
        if k in tb:
            tb[k]["qty"] -= l.qty
            tb[k]["rev"] -= l.revenue
            tb[k]["cogs"] -= l.cost
    trend = [
        TrendRow(month=k, qty=_r3(v["qty"]), revenue=_r2(v["rev"]), cogs=_r2(v["cogs"]),
                 margin=_r2(v["rev"] - v["cogs"]))
        for k, v in tb.items()
    ]

    # ---- top doctors / patients (gross of returns) --------------------
    def _top(key_fn, limit=5) -> List[TopPartyRow]:
        agg: Dict[tuple, dict] = defaultdict(lambda: {"qty": 0.0, "rev": 0.0, "sales": set()})
        for l in sale_lines:
            key = key_fn(l.sale)
            if not key or not key[0]:
                continue
            a = agg[key]
            a["qty"] += float(l.item.quantity or 0)
            a["rev"] += l.revenue
            a["sales"].add(l.sale.id)
        rows = [
            TopPartyRow(name=k[0], phone=k[1] if len(k) > 1 else None,
                        qty=_r3(v["qty"]), revenue=_r2(v["rev"]), invoices=len(v["sales"]))
            for k, v in agg.items()
        ]
        rows.sort(key=lambda r: (-r.qty, -r.revenue, r.name))
        return rows[:limit]

    top_doctors = _top(lambda s: ((s.doctor_name or "").strip(),))
    top_patients = _top(lambda s: ((s.patient_name or "").strip(), (s.patient_phone or "").strip() or None))

    kpis = InsightsKpis(
        qty_sold=_r3(qty_sold), free_qty_given=_r3(free_qty), qty_returned=_r3(qty_ret),
        net_qty=_r3(net_qty), gross_sales=_r2(gross), discount=_r2(discount),
        revenue=_r2(revenue), returns_value=_r2(ret_rev), tax=_r2(tax),
        cogs=_r2(cogs), margin=_r2(margin),
        margin_pct=_r2(margin / revenue * 100.0) if revenue > 0 else 0.0,
        avg_selling_price=round(revenue / net_qty, 4) if net_qty > 0 else 0.0,
        avg_purchase_cost=round(paid_value / tabs_in, 4) if tabs_in > 0 else None,
        avg_purchase_rate=_r2(paid_value / paid_strips) if paid_strips > 0 else None,
        qty_purchased=_r3(tabs_in),
        invoices=len({l.sale.id for l in sale_lines}),
        last_sale_date=last_sale,
        last_purchase_date=last_p[1].entry_date if last_p else None,
        last_purchase_supplier=(last_p[2].name if last_p and last_p[2] else None),
        last_purchase_rate=_r2(last_p[0].purchase_rate) if last_p else None,
        last_purchase_number=last_p[1].purchase_number if last_p else None,
    )

    return MedicineInsightsOut(
        medicine_id=med.id, medicine_code=med.medicine_code, name=med.name,
        generic_name=med.generic_name,
        manufacturer=(med.company.name if getattr(med, "company", None) else None) or med.manufacturer,
        strip_conversion_factor=max(1, int(getattr(med, "strip_conversion_factor", 1) or 1)),
        date_from=date_from, date_to=date_to, store_id=store,
        kpis=kpis, stock=stock, monthly_trend=trend, suppliers=supplier_rows,
        top_doctors=top_doctors, top_patients=top_patients,
    )


# ---------------------------------------------------------------------------
# Sales history
# ---------------------------------------------------------------------------

class SalesHistoryRow(BaseModel):
    sale_item_id: int
    sale_id: int
    sale_date: Optional[datetime] = None
    sale_number: str
    patient_name: Optional[str] = None
    patient_phone: Optional[str] = None
    doctor_name: Optional[str] = None
    batch_id: Optional[int] = None
    batch_number: Optional[str] = None
    quantity: float
    free_quantity: float
    rate: float                 # per tablet, as billed
    discount_pct: float
    discount: float             # line discount + apportioned bill discount
    tax_pct: float
    tax: float
    line_total: float           # after bill discount, incl. tax
    net_amount: float           # ex-tax revenue for the line
    cost: float
    margin: float
    margin_pct: float
    returned_qty: float
    store_id: Optional[int] = None
    store_name: Optional[str] = None
    cashier: Optional[str] = None
    billing_mode: Optional[str] = None


class SalesHistoryTotals(BaseModel):
    quantity: float
    free_quantity: float
    returned_qty: float
    discount: float
    tax: float
    line_total: float
    net_amount: float
    cost: float
    margin: float
    margin_pct: float


class SalesHistoryOut(BaseModel):
    total: int
    page: int
    page_size: int
    rows: List[SalesHistoryRow]
    totals: SalesHistoryTotals  # over all matching lines (gross of returns)


@router.get("/medicines/{mid}/sales-history", response_model=SalesHistoryOut)
def medicine_sales_history(
    mid: int,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    store_id: Optional[int] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, _PERM)),
):
    hid = current_user.hospital_id
    _get_medicine(db, mid, hid)
    store = resolve_report_store_filter(db, current_user, store_id)
    lines = _load_sale_lines(db, mid, hid, store, _start(date_from), _end(date_to), with_returns=True)

    total_rev = sum(l.revenue for l in lines)
    total_cost = sum(l.cost for l in lines)
    totals = SalesHistoryTotals(
        quantity=_r3(sum(float(l.item.quantity or 0) for l in lines)),
        free_quantity=_r3(sum(float(l.item.free_quantity or 0) for l in lines)),
        returned_qty=_r3(sum(l.returned_qty for l in lines)),
        discount=_r2(sum(l.line_disc + l.bill_disc for l in lines)),
        tax=_r2(sum(l.tax for l in lines)),
        line_total=_r2(sum(l.revenue + l.tax for l in lines)),
        net_amount=_r2(total_rev), cost=_r2(total_cost), margin=_r2(total_rev - total_cost),
        margin_pct=_r2((total_rev - total_cost) / total_rev * 100.0) if total_rev > 0 else 0.0,
    )

    page_lines = lines[(page - 1) * page_size: page * page_size]
    store_ids = {l.sale.store_id for l in page_lines if l.sale.store_id}
    user_ids = {l.sale.created_by for l in page_lines if l.sale.created_by}
    stores = {s.id: s.name for s in db.query(PharmacyStore).filter(PharmacyStore.id.in_(store_ids)).all()} if store_ids else {}
    users = {u.id: _user_name(u) for u in db.query(User).filter(User.id.in_(user_ids)).all()} if user_ids else {}

    rows = []
    for l in page_lines:
        it, s = l.item, l.sale
        m = l.revenue - l.cost
        rows.append(SalesHistoryRow(
            sale_item_id=it.id, sale_id=s.id, sale_date=s.sale_date, sale_number=s.sale_number,
            patient_name=s.patient_name, patient_phone=s.patient_phone, doctor_name=s.doctor_name,
            batch_id=it.batch_id, batch_number=l.batch.batch_number if l.batch else None,
            quantity=_r3(it.quantity), free_quantity=_r3(it.free_quantity),
            rate=round(float(it.rate or 0), 4), discount_pct=_r2(it.discount_pct),
            discount=_r2(l.line_disc + l.bill_disc), tax_pct=_r2(it.tax_pct), tax=_r2(l.tax),
            line_total=_r2(l.revenue + l.tax), net_amount=_r2(l.revenue),
            cost=_r2(l.cost), margin=_r2(m),
            margin_pct=_r2(m / l.revenue * 100.0) if l.revenue > 0 else 0.0,
            returned_qty=_r3(l.returned_qty),
            store_id=s.store_id, store_name=stores.get(s.store_id),
            cashier=users.get(s.created_by), billing_mode=s.billing_mode,
        ))
    return SalesHistoryOut(total=len(lines), page=page, page_size=page_size, rows=rows, totals=totals)


# ---------------------------------------------------------------------------
# Purchase ledger (enriched purchase history)
# ---------------------------------------------------------------------------

class PurchaseLedgerRow(BaseModel):
    purchase_item_id: int
    purchase_id: int
    purchase_number: str
    entry_date: date
    invoice_number: Optional[str] = None
    bill_date: Optional[date] = None
    status: str
    supplier_id: int
    supplier_name: str
    batch_number: str
    expiry_date: Optional[date] = None
    quantity: float             # strips/packs
    free_quantity: float
    strip_conversion_factor: int
    purchase_rate: float        # per strip
    discount_pct: float
    mrp: float
    rate_a: float
    tax_pct: float
    tax_amount: float
    line_total: float
    effective_cost_per_tab: float
    rate_change_pct: Optional[float] = None   # vs previous purchase of this medicine
    store_id: Optional[int] = None
    store_name: Optional[str] = None


class PurchaseLedgerOut(BaseModel):
    total: int
    page: int
    page_size: int
    rows: List[PurchaseLedgerRow]


@router.get("/medicines/{mid}/purchase-ledger", response_model=PurchaseLedgerOut)
def medicine_purchase_ledger(
    mid: int,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    store_id: Optional[int] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature_permission(Modules.PHARMACY, _PERM)),
):
    hid = current_user.hospital_id
    _get_medicine(db, mid, hid)
    store = resolve_report_store_filter(db, current_user, store_id)
    q = db.query(PharmacyPurchaseItem, PharmacyPurchase, PharmacySupplier, PharmacyStore).join(
        PharmacyPurchase, PharmacyPurchase.id == PharmacyPurchaseItem.purchase_id,
    ).outerjoin(
        PharmacySupplier, PharmacySupplier.id == PharmacyPurchase.supplier_id,
    ).outerjoin(
        PharmacyStore, PharmacyStore.id == PharmacyPurchase.store_id,
    ).filter(
        PharmacyPurchaseItem.medicine_id == mid,
        PharmacyPurchase.hospital_id == hid,
        PharmacyPurchase.status.in_(_PURCHASE_LEDGER_STATUSES),
    )
    if store is not None:
        q = q.filter(PharmacyPurchase.store_id == store)
    rows_all = q.order_by(
        PharmacyPurchase.entry_date.asc(), PharmacyPurchase.id.asc(), PharmacyPurchaseItem.id.asc(),
    ).all()

    out: List[PurchaseLedgerRow] = []
    prev_rate: Optional[float] = None
    for it, p, sup, st in rows_all:
        rate = float(it.purchase_rate or 0)
        change = None
        if prev_rate and prev_rate > 0:
            change = _r2((rate - prev_rate) / prev_rate * 100.0)
        if p.status != "revoked":
            prev_rate = rate
        if (date_from and p.entry_date < date_from) or (date_to and p.entry_date > date_to):
            continue
        exp = it.expiry_date if it.expiry_date and it.expiry_date != _EXPIRY_SENTINEL else None
        out.append(PurchaseLedgerRow(
            purchase_item_id=it.id, purchase_id=p.id, purchase_number=p.purchase_number,
            entry_date=p.entry_date, invoice_number=p.invoice_number, bill_date=p.bill_date,
            status=p.status or "", supplier_id=p.supplier_id,
            supplier_name=(sup.name if sup else None) or "",
            batch_number=it.batch_number, expiry_date=exp,
            quantity=_r3(it.quantity), free_quantity=_r3(it.free_quantity),
            strip_conversion_factor=max(1, int(it.strip_conversion_factor or 1)),
            purchase_rate=_r2(rate), discount_pct=_r2(it.discount_pct), mrp=_r2(it.mrp),
            rate_a=_r2(it.rate_a), tax_pct=_r2(_purchase_tax_pct(it)),
            tax_amount=_r2(it.tax_amount), line_total=_r2(it.line_total),
            effective_cost_per_tab=round(_effective_tab_cost(it), 4),
            rate_change_pct=change,
            store_id=p.store_id, store_name=st.name if st else None,
        ))
    out.reverse()  # newest first
    total = len(out)
    return PurchaseLedgerOut(
        total=total, page=page, page_size=page_size,
        rows=out[(page - 1) * page_size: page * page_size],
    )
