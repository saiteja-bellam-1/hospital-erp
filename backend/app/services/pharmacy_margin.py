"""Pharmacy sales margin, on the same basis as the medicine Insights screen.

revenue = line total excluding GST, less its share of the flat bill discount
cost    = (sold + free quantity) x the batch's cost per tablet
margin  = revenue - cost, and margin % = margin / revenue

A batch with no cost price would look like 100% margin, so it is reported as
missing rather than treated as free stock.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

from sqlalchemy.orm import Session, selectinload

from app.models.pharmacy import PharmacyInventory, PharmacySale


@dataclass
class LineMoney:
    item: object
    revenue: float
    cost: float
    cost_missing: bool


def margin_pct(margin: float, revenue: float) -> float:
    return round(margin / revenue * 100.0, 2) if revenue > 0 else 0.0


def batch_costs(db: Session, docs: Iterable) -> dict:
    """batch_id -> cost per tablet for every line of the given sales / returns."""
    ids = {it.batch_id for d in docs for it in d.items if it.batch_id}
    if not ids:
        return {}
    return {
        bid: float(cost or 0) for bid, cost in
        db.query(PharmacyInventory.id, PharmacyInventory.cost_price).filter(PharmacyInventory.id.in_(ids))
    }


def _ex_tax(line_total, tax_pct) -> float:
    return float(line_total or 0) / (1 + max(0.0, float(tax_pct or 0)) / 100.0)


def kept_ratio(sale: PharmacySale) -> float:
    """Fraction of the bill left after its flat discount."""
    discount = float(sale.bill_discount_amount or 0)
    total = sum(float(it.line_total or 0) for it in sale.items)
    if discount <= 0 or total <= 0:
        return 1.0
    return 1.0 - min(discount, total) / total


def sale_lines(sale: PharmacySale, costs: dict) -> list[LineMoney]:
    ratio = kept_ratio(sale)
    out = []
    for it in sale.items:
        qty = float(it.quantity or 0) + float(it.free_quantity or 0)
        unit_cost = costs.get(it.batch_id, 0.0)
        out.append(LineMoney(it, _ex_tax(it.line_total, it.tax_pct) * ratio, qty * unit_cost,
                             qty > 0 and unit_cost <= 0))
    return out


def linked_sale_ratios(db: Session, returns: Iterable) -> dict:
    """sale_id -> bill-discount ratio of the sales these returns came from."""
    ids = {r.sale_id for r in returns if r.sale_id}
    if not ids:
        return {}
    sales = db.query(PharmacySale).options(selectinload(PharmacySale.items)).filter(
        PharmacySale.id.in_(ids), PharmacySale.bill_discount_amount > 0,
    )
    return {s.id: kept_ratio(s) for s in sales}


def return_lines(ret, costs: dict, ratios: dict) -> list[LineMoney]:
    """Goods that were not put back into stock keep their cost."""
    ratio = ratios.get(ret.sale_id, 1.0)
    out = []
    for it in ret.items:
        qty = float(it.quantity or 0) if it.restock else 0.0
        unit_cost = costs.get(it.batch_id, 0.0)
        out.append(LineMoney(it, _ex_tax(it.line_total, it.tax_pct) * ratio, qty * unit_cost,
                             qty > 0 and unit_cost <= 0))
    return out


def sale_margin(sale: PharmacySale, costs: dict) -> Optional[dict]:
    """Margin of one bill as sold (before any later return). None when voided."""
    if sale.status != "completed":
        return None
    lines = sale_lines(sale, costs)
    revenue = sum(ln.revenue for ln in lines)
    margin = revenue - sum(ln.cost for ln in lines)
    return {
        "margin_amount": round(margin, 2),
        "margin_pct": margin_pct(margin, revenue),
        "margin_cost_missing": any(ln.cost_missing for ln in lines),
    }
