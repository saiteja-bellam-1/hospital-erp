"""Billing audit reports (mounted under /api/hospital).

/billing/reports/receivables-aging   patient-wise outstanding by age bucket
/billing/reports/cashier-collection  receipts / refunds per user per day
/billing/reports/refund-register     every refund across modules
/billing/reports/discount-register   discounts / concessions per bill
/billing/reports/bill-changes        cancelled, voided, edited bills
/billing/reports/revenue-by-service  revenue by service / category / department / package

Each report also has ``.xlsx`` and ``.pdf`` variants with the same filters.
Business logic lives in ``app/services/billing_audit_reports.py``.
"""
from dataclasses import dataclass
from datetime import date, datetime
from io import BytesIO
from typing import Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.orm import Session

from config.database import get_db
from app.models.user import User
from app.services import billing_audit_reports as svc
from app.utils.dependencies import get_current_user
from app.utils.pdf_settings import pdf_gen_kwargs

router = APIRouter()

PDF_REPORT_TYPE = "billing_sales_summary"  # header/letterhead overrides for billing summaries


class ReportParams:
    """Union of the filters these reports accept; each report reads its own."""

    def __init__(
        self,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        as_of: Optional[str] = None,
        module: Optional[str] = None,
        patient_id: Optional[int] = None,
        user_id: Optional[int] = None,
        time_from: Optional[str] = Query(None, description="Shift start HH:MM"),
        time_to: Optional[str] = Query(None, description="Shift end HH:MM"),
        min_pct: Optional[float] = Query(None, ge=0, le=100),
        mode: Optional[str] = None,
        event: Optional[str] = None,
        group_by: str = "service",
        include_header: Optional[bool] = Query(None),
    ):
        self.date_from = date_from
        self.date_to = date_to
        self.as_of = as_of
        self.module = module
        self.patient_id = patient_id
        self.user_id = user_id
        self.time_from = time_from
        self.time_to = time_to
        self.min_pct = min_pct
        self.mode = mode
        self.event = event
        self.group_by = group_by
        self.include_header = include_header


def _auth(user: User):
    from app.routes.hospital_admin import _report_auth
    _report_auth(user)


def _range(p: ReportParams):
    from app.routes.hospital_admin import _parse_date_range
    try:
        return _parse_date_range(p.date_from, p.date_to)
    except ValueError:
        raise HTTPException(status_code=400, detail="Dates must be YYYY-MM-DD")


def _parse_day(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Dates must be YYYY-MM-DD")


def _col(key, label, money=False, width=1.2):
    c = {"key": key, "label": label, "width": width}
    if money:
        c["align"] = "RIGHT"
    return c


# ---------------------------------------------------------------------------
# Report specs: run(db, hospital_id, params) -> (data, meta, sheets)
# ---------------------------------------------------------------------------

def _run_aging(db, hid, p):
    as_of = _parse_day(p.as_of) or date.today()
    data = svc.receivables_aging(
        db, hid, as_of, date_from=_parse_day(p.date_from), module=p.module, patient_id=p.patient_id,
    )
    period = {"from": data["date_from"] or "start", "to": data["as_of"]}
    sheets = [
        {
            "title": "Patient aging",
            "columns": [
                _col("patient_name", "Patient", width=2.0), _col("patient_code", "MRN / ID"),
                _col("phone", "Phone"), _col("invoices", "Invoices", True, 0.8),
                _col("oldest_invoice_date", "Oldest invoice"), _col("oldest_invoice_number", "Oldest no."),
                _col("b_0_30", "0-30", True), _col("b_31_60", "31-60", True),
                _col("b_61_90", "61-90", True), _col("b_90_plus", "90+", True), _col("total", "Total", True),
            ],
            "rows": data["rows"],
            "total_row": {"patient_name": "Total", **data["totals"], "invoices": data["totals"]["invoices"]},
        },
        {
            "title": "Invoices",
            "columns": [
                _col("date", "Date"), _col("number", "Number", width=1.5), _col("module_label", "Module"),
                _col("patient_name", "Patient", width=2.0), _col("phone", "Phone"),
                _col("age_days", "Age (days)", True, 0.8), _col("billed", "Billed", True),
                _col("outstanding", "Outstanding", True),
            ],
            "rows": data["invoices"],
        },
    ]
    return data, period, {"As of": data["as_of"], "Module": p.module or "all"}, sheets


def _run_cashier(db, hid, p):
    d_from, d_to = _range(p)
    try:
        data = svc.collection_by_cashier(
            db, hid, d_from, d_to, module=p.module, user_id=p.user_id,
            time_from=p.time_from, time_to=p.time_to,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    money = [_col(m, m.upper() if m != "other" else "Other", True) for m in svc.MODE_BUCKETS]
    tail = [_col("collected", "Collected", True), _col("refunds", "Refunds", True), _col("net", "Net", True)]
    meta = {"Module": p.module or "all"}
    if p.time_from or p.time_to:
        meta["Shift"] = f"{p.time_from or '00:00'} - {p.time_to or '23:59'}"
    sheets = [
        {
            "title": "By user and day",
            "columns": [_col("date", "Date"), _col("user_name", "User", width=1.8),
                        _col("receipts", "Receipts", True, 0.8), *money, *tail],
            "rows": data["rows"],
            "total_row": {"date": "Total", **data["totals"]},
        },
        {
            "title": "By user",
            "columns": [_col("user_name", "User", width=1.8), _col("receipts", "Receipts", True, 0.8),
                        *money, *tail],
            "rows": data["by_user"],
            "total_row": {"user_name": "Total", **data["totals"]},
        },
    ]
    return data, {"from": data["date_from"], "to": data["date_to"]}, meta, sheets


def _run_refunds(db, hid, p):
    d_from, d_to = _range(p)
    data = svc.refund_register(
        db, hid, d_from, d_to, module=p.module, patient_id=p.patient_id, user_id=p.user_id, mode=p.mode,
    )
    sheets = [{
        "title": "Refunds",
        "columns": [
            _col("date", "Date", width=1.4), _col("module_label", "Module"),
            _col("receipt_number", "Refund no.", width=1.5), _col("bill_number", "Bill / receipt", width=1.5),
            _col("patient_name", "Patient", width=1.8), _col("amount", "Amount", True),
            _col("mode", "Mode", width=0.8), _col("user_name", "By", width=1.4), _col("reason", "Reason", width=2.2),
        ],
        "rows": data["rows"],
        "total_row": {"date": "Total", "amount": data["totals"]["amount"]},
    }]
    return data, {"from": data["date_from"], "to": data["date_to"]}, {"Module": p.module or "all"}, sheets


def _run_discounts(db, hid, p):
    d_from, d_to = _range(p)
    data = svc.discount_register(
        db, hid, d_from, d_to, module=p.module, patient_id=p.patient_id, user_id=p.user_id, min_pct=p.min_pct,
    )
    group_cols = [
        _col("label", "Name", width=2.0), _col("count", "Bills", True, 0.8), _col("gross", "Gross", True),
        _col("discount", "Discount", True), _col("discount_pct", "Disc %", True, 0.8),
    ]
    sheets = [
        {
            "title": "Discounts",
            "columns": [
                _col("date", "Date", width=1.4), _col("module_label", "Module"), _col("number", "Bill no.", width=1.5),
                _col("patient_name", "Patient", width=1.8), _col("gross", "Gross", True),
                _col("discount", "Discount", True), _col("discount_pct", "Disc %", True, 0.8),
                _col("net", "Net", True), _col("user_name", "Given by", width=1.4),
                _col("approved_by", "Approved by", width=1.1), _col("reason", "Reason", width=2.0),
            ],
            "rows": data["rows"],
            "total_row": {"date": "Total", **data["totals"]},
        },
        {"title": "By user", "columns": group_cols, "rows": data["by_user"]},
        {"title": "By module", "columns": group_cols, "rows": data["by_module"]},
    ]
    meta = {"Module": p.module or "all"}
    if p.min_pct is not None:
        meta["Min discount %"] = p.min_pct
    return data, {"from": data["date_from"], "to": data["date_to"]}, meta, sheets


def _run_changes(db, hid, p):
    d_from, d_to = _range(p)
    data = svc.bill_change_register(db, hid, d_from, d_to, module=p.module, event=p.event, user_id=p.user_id)
    sheets = [
        {
            "title": "Bill changes",
            "columns": [
                _col("at", "When", width=1.4), _col("event_label", "Event"), _col("module_label", "Module"),
                _col("number", "Bill no.", width=1.5), _col("bill_date", "Bill date", width=1.3),
                _col("patient_name", "Patient", width=1.8), _col("previous_amount", "Previous", True),
                _col("amount", "Amount", True), _col("user_name", "By", width=1.4),
                _col("reason", "Reason", width=2.2),
            ],
            "rows": data["rows"],
        },
        {
            "title": "By event",
            "columns": [_col("event_label", "Event"), _col("count", "Count", True, 0.8), _col("amount", "Amount", True)],
            "rows": data["by_event"],
        },
    ]
    return data, {"from": data["date_from"], "to": data["date_to"]}, {"Module": p.module or "all"}, sheets


def _run_revenue(db, hid, p):
    d_from, d_to = _range(p)
    data = svc.revenue_by_service(db, hid, d_from, d_to, module=p.module, group_by=p.group_by)
    money = [_col("bills", "Bills", True, 0.7), _col("qty", "Qty", True, 0.7), _col("gross", "Gross", True),
             _col("discount", "Discount", True), _col("net", "Net", True)]
    total = {k: data["totals"][k] for k in ("gross", "discount", "net")}
    sheets = [
        {
            "title": "By service",
            "columns": [_col("service", "Service", width=2.4), _col("category", "Category", width=1.4),
                        _col("module_label", "Module"), _col("department", "Department", width=1.4), *money],
            "rows": data["by_service"],
            "total_row": {"service": "Total", **total},
        },
        {"title": "By category", "columns": [_col("category", "Category", width=2.0), *money],
         "rows": data["by_category"]},
        {"title": "By department", "columns": [_col("department", "Department", width=2.0), *money],
         "rows": data["by_department"]},
        {"title": "By module", "columns": [_col("module_label", "Module", width=2.0), *money],
         "rows": data["by_module"]},
        {
            "title": "Packages",
            "columns": [_col("package_name", "Package", width=2.4), _col("package_code", "Code"),
                        _col("admissions", "Admissions", True, 0.8), _col("base_price", "Base price", True),
                        _col("agreed_total", "Agreed total", True), _col("average_price", "Average", True)],
            "rows": data["packages"],
        },
    ]
    return data, {"from": data["date_from"], "to": data["date_to"]}, {"Module": p.module or "all"}, sheets


@dataclass(frozen=True)
class _Spec:
    title: str
    run: Callable


REPORTS = {
    "receivables-aging": _Spec("RECEIVABLES AGING", _run_aging),
    "cashier-collection": _Spec("COLLECTION BY CASHIER", _run_cashier),
    "refund-register": _Spec("REFUND REGISTER", _run_refunds),
    "discount-register": _Spec("DISCOUNT / CONCESSION REGISTER", _run_discounts),
    "bill-changes": _Spec("CANCELLED / VOIDED / EDITED BILLS", _run_changes),
    "revenue-by-service": _Spec("REVENUE BY SERVICE", _run_revenue),
}


def _with_total(sheet):
    rows = list(sheet.get("rows") or [])
    if sheet.get("total_row") and rows:
        rows.append(sheet["total_row"])
    return rows


def _make_json(spec: _Spec):
    # Sync on purpose: the report queries block. async def would freeze other pages.
    def endpoint(
        params: ReportParams = Depends(),
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ):
        _auth(current_user)
        data, *_ = spec.run(db, current_user.hospital_id, params)
        return data
    return endpoint


def _make_xlsx(name: str, spec: _Spec):
    def endpoint(
        params: ReportParams = Depends(),
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ):
        from app.routes.hospital_admin import _build_summary_xlsx
        from app.utils.export_branding import hospital_brand_dict

        _auth(current_user)
        _data, period, meta, sheets = spec.run(db, current_user.hospital_id, params)
        meta_rows = [("Report", spec.title.title()), ("Period", f"{period['from']} to {period['to']}")]
        meta_rows.extend((k, v) for k, v in meta.items())
        content = _build_summary_xlsx(
            [{"title": s["title"], "columns": s["columns"], "rows": _with_total(s)} for s in sheets],
            hospital_brand_dict(db, current_user.hospital_id),
            meta_rows,
        )
        fname = name.replace("-", "_")
        return StreamingResponse(
            BytesIO(content),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{fname}.xlsx"'},
        )
    return endpoint


def _make_pdf(name: str, spec: _Spec):
    def endpoint(
        params: ReportParams = Depends(),
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ):
        from app.routes.hospital_admin import _summary_hospital_info
        from app.utils.pdf_service import PDFService

        _auth(current_user)
        _data, period, meta, sheets = spec.run(db, current_user.hospital_id, params)
        sections = [
            {"title": s["title"], "columns": s["columns"], "rows": _with_total(s)}
            for s in sheets if s.get("rows")
        ] or [{"title": sheets[0]["title"], "columns": sheets[0]["columns"], "rows": []}]
        buf = PDFService().generate_pharmacy_report_pdf(
            title=spec.title,
            period=period,
            sections=sections,
            hospital_info=_summary_hospital_info(db, current_user.hospital_id, pharmacy=False),
            meta=meta,
            **pdf_gen_kwargs(
                db, current_user.hospital_id, PDF_REPORT_TYPE,
                query_include_header=params.include_header,
            ),
        )
        fname = name.replace("-", "_")
        return Response(
            content=buf.getvalue(),
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{fname}.pdf"'},
        )
    return endpoint


for _name, _spec in REPORTS.items():
    # Register the export variants first so ".xlsx"/".pdf" never fall through
    # to a JSON route.
    router.add_api_route(f"/billing/reports/{_name}.xlsx", _make_xlsx(_name, _spec), methods=["GET"],
                         summary=f"{_spec.title.title()} (Excel)")
    router.add_api_route(f"/billing/reports/{_name}.pdf", _make_pdf(_name, _spec), methods=["GET"],
                         summary=f"{_spec.title.title()} (PDF)")
    router.add_api_route(f"/billing/reports/{_name}", _make_json(_spec), methods=["GET"],
                         summary=_spec.title.title())
