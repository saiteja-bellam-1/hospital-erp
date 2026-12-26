"""Billing-hub finance reports: claims, deposits, doctor payouts, day book, P&L, Tally.

Mounted under ``/api/hospital`` so paths are ``/api/hospital/billing/reports/<name>``.
Same access rule as the other billing reports (super_admin / hospital_admin /
billing_admin). Each report has JSON plus ``.xlsx`` and ``.pdf`` exports; the
Tally export downloads ``.xml``.

Handlers are plain functions, not ``async def``. The queries are synchronous;
an async route would run them on the server's only request thread and freeze
every other page until the report finished.
"""
from datetime import date
from typing import Optional
from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from config.database import get_db
from app.models.user import User
from app.utils.dependencies import get_current_user
from app.utils.pdf_settings import pdf_gen_kwargs
from app.services import billing_finance_reports as svc
from app.services.gst_classification import ALL_MODULES

router = APIRouter()

BASE = "/billing/reports"


def _auth(current_user: User):
    from app.routes.hospital_admin import _report_auth
    _report_auth(current_user)


def _dates(date_from: Optional[str], date_to: Optional[str]):
    from app.services.gst_report_service import parse_date_range
    try:
        d_from, d_to = parse_date_range(date_from, date_to)
    except ValueError:
        raise HTTPException(status_code=400, detail="Dates must be YYYY-MM-DD")
    if d_from > d_to:
        raise HTTPException(status_code=400, detail="date_from must be on or before date_to")
    return d_from, d_to


# ---------------------------------------------------------------------------
# Export helpers
# ---------------------------------------------------------------------------

def _xlsx(db: Session, current_user: User, title: str, d_from: date, d_to: date, sheets: list, stem: str):
    from app.routes.hospital_admin import _build_summary_xlsx, _summary_hospital_info, _xlsx_response
    hi = _summary_hospital_info(db, current_user.hospital_id)
    meta = [("Report", title), ("Period", f"{d_from.isoformat()} to {d_to.isoformat()}")]
    content = _build_summary_xlsx(sheets, hi, meta)
    return _xlsx_response(content, f"{stem}_{d_from.isoformat()}_to_{d_to.isoformat()}.xlsx")


def _pdf_fmt(col):
    def fmt(v):
        if v is None or v == "":
            return "—"
        if isinstance(v, bool):
            return "Yes" if v else "No"
        if isinstance(v, float):
            return f"{v:,.2f}"
        if isinstance(v, int):
            return f"{v:,}"
        return escape(str(v))
    return {**col, "formatter": fmt}


def _pdf(db: Session, current_user: User, title: str, d_from: date, d_to: date, sheets: list,
         stem: str, report_type: str, include_header: Optional[bool], meta: Optional[dict] = None):
    from app.routes.hospital_admin import _summary_hospital_info
    from app.utils.pdf_service import PDFService
    hi = _summary_hospital_info(db, current_user.hospital_id)
    sections = [
        {"title": s.get("title"), "columns": [_pdf_fmt(c) for c in s["columns"]], "rows": s["rows"]}
        for s in sheets
    ]
    buf = PDFService().generate_pharmacy_report_pdf(
        title=title,
        period={"from": d_from.isoformat(), "to": d_to.isoformat()},
        sections=sections,
        hospital_info=hi,
        meta=meta or {},
        **pdf_gen_kwargs(db, current_user.hospital_id, report_type, query_include_header=include_header),
    )
    return Response(
        content=buf.getvalue(), media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{stem}.pdf"'},
    )


def _c(key, label, width=1.0, right=False):
    col = {"key": key, "label": label, "width": width}
    if right:
        col["align"] = "RIGHT"
    return col


def _with_total(rows: list, totals: dict, first_key: str) -> list:
    if not rows:
        return rows
    return rows + [{**{k: v for k, v in totals.items() if not isinstance(v, (dict, list))}, first_key: "Total"}]


# ---------------------------------------------------------------------------
# 1. Insurance / TPA claims
# ---------------------------------------------------------------------------

def _claims_sheets(data: dict) -> list:
    cols = [
        _c("admission_number", "Admission", 1.2), _c("patient_name", "Patient", 1.6),
        _c("insurer", "Insurer", 1.5), _c("tpa", "TPA", 1.2), _c("claim_reference", "Claim ref", 1.1),
        _c("claim_status", "Claim status", 1.0), _c("claim_submitted_at", "Submitted", 1.0),
        _c("claimed", "Claimed", 1.0, True), _c("approved", "Approved", 1.0, True),
        _c("billed_to_payer", "Billed to payer", 1.0, True), _c("settled", "Settled", 1.0, True),
        _c("outstanding", "Outstanding", 1.0, True), _c("pending_age_days", "Age (days)", 0.8, True),
        _c("settlement_status", "Settlement", 1.1),
    ]
    grp = [
        _c("count", "Claims", 0.7, True), _c("claimed", "Claimed", 1, True), _c("approved", "Approved", 1, True),
        _c("settled", "Settled", 1, True), _c("outstanding", "Outstanding", 1, True),
    ]
    return [
        {"title": "Claims", "columns": cols, "rows": _with_total(data["rows"], data["totals"], "admission_number")},
        {"title": "By status", "columns": [_c("claim_status", "Status", 1.5)] + grp, "rows": data["by_status"]},
        {"title": "By insurer", "columns": [_c("insurer", "Insurer", 2)] + grp, "rows": data["by_insurer"]},
        {"title": "Pending ageing", "columns": [_c("bucket", "Age (days)", 1), _c("count", "Claims", 1, True),
                                                 _c("outstanding", "Outstanding", 1, True)], "rows": data["aging"]},
    ]


def _claims_data(db, current_user, date_from, date_to, status, insurer):
    d_from, d_to = _dates(date_from, date_to)
    return d_from, d_to, svc.insurance_claims(
        db, current_user.hospital_id, d_from, d_to, status=status, insurer=insurer,
    )


@router.get(f"{BASE}/insurance-claims")
def report_insurance_claims(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    status: Optional[str] = None, insurer: Optional[str] = None,
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    """Insurance / TPA claims by status and insurer with pending age."""
    _auth(current_user)
    return _claims_data(db, current_user, date_from, date_to, status, insurer)[2]


@router.get(f"{BASE}/insurance-claims.xlsx")
def report_insurance_claims_xlsx(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    status: Optional[str] = None, insurer: Optional[str] = None,
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    _auth(current_user)
    d_from, d_to, data = _claims_data(db, current_user, date_from, date_to, status, insurer)
    return _xlsx(db, current_user, "Insurance / TPA claims", d_from, d_to, _claims_sheets(data), "insurance_claims")


@router.get(f"{BASE}/insurance-claims.pdf")
def report_insurance_claims_pdf(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    status: Optional[str] = None, insurer: Optional[str] = None,
    include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    _auth(current_user)
    d_from, d_to, data = _claims_data(db, current_user, date_from, date_to, status, insurer)
    return _pdf(db, current_user, "INSURANCE / TPA CLAIMS", d_from, d_to, _claims_sheets(data),
                "insurance_claims", "billing_insurance_claims", include_header,
                meta={"Claims": data["totals"]["count"], "Outstanding": f"{data['totals']['outstanding']:,.2f}"})


# ---------------------------------------------------------------------------
# 2. Advance / deposit register
# ---------------------------------------------------------------------------

def _deposit_sheets(data: dict) -> list:
    cols = [
        _c("admission_number", "Admission", 1.2), _c("patient_name", "Patient", 1.7),
        _c("admission_status", "Status", 0.9),
        _c("received_in_period", "Received (period)", 1.1, True), _c("refunded_in_period", "Refunded (period)", 1.1, True),
        _c("received_total", "Received (total)", 1.1, True), _c("refunded_total", "Refunded (total)", 1.1, True),
        _c("net_deposit", "Net deposit", 1.0, True), _c("applied", "Applied to bill", 1.0, True),
        _c("unutilised", "Unutilised", 1.0, True), _c("status", "Deposit status", 1.0),
    ]
    ent = [
        _c("date", "Date", 1), _c("deposit_number", "Receipt #", 1.3), _c("admission_number", "Admission", 1.2),
        _c("patient_name", "Patient", 1.7), _c("deposit_type", "Type", 0.8), _c("method", "Method", 0.8),
        _c("reference", "Reference", 1), _c("received", "Received", 1, True), _c("refunded", "Refunded", 1, True),
    ]
    etot = {"received": round(sum(e["received"] for e in data["entries"]), 2),
            "refunded": round(sum(e["refunded"] for e in data["entries"]), 2)}
    return [
        {"title": "Per admission", "columns": cols, "rows": _with_total(data["rows"], data["totals"], "admission_number")},
        {"title": "Deposit entries", "columns": ent, "rows": _with_total(data["entries"], etot, "date")},
    ]


@router.get(f"{BASE}/deposit-register")
def report_deposit_register(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    """Advance deposits received, refunded, applied and unutilised per admission."""
    _auth(current_user)
    d_from, d_to = _dates(date_from, date_to)
    return svc.deposit_register(db, current_user.hospital_id, d_from, d_to)


@router.get(f"{BASE}/deposit-register.xlsx")
def report_deposit_register_xlsx(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    _auth(current_user)
    d_from, d_to = _dates(date_from, date_to)
    data = svc.deposit_register(db, current_user.hospital_id, d_from, d_to)
    return _xlsx(db, current_user, "Advance / deposit register", d_from, d_to, _deposit_sheets(data), "deposit_register")


@router.get(f"{BASE}/deposit-register.pdf")
def report_deposit_register_pdf(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    _auth(current_user)
    d_from, d_to = _dates(date_from, date_to)
    data = svc.deposit_register(db, current_user.hospital_id, d_from, d_to)
    return _pdf(db, current_user, "ADVANCE / DEPOSIT REGISTER", d_from, d_to, _deposit_sheets(data),
                "deposit_register", "billing_deposit_register", include_header,
                meta={"Unutilised": f"{data['totals']['unutilised']:,.2f}"})


# ---------------------------------------------------------------------------
# 3. Doctor payouts (computed)
# ---------------------------------------------------------------------------

def _payout_sheets(data: dict) -> list:
    cols = [_c("doctor_name", "Doctor", 1.8)]
    for key, label in (("consultation", "Consult"), ("ip_visit", "IP visits"),
                       ("ot_surgeon", "OT surgeon"), ("ot_anaesthetist", "OT anaesth.")):
        cols += [_c(f"{key}_count", f"{label} #", 0.6, True), _c(f"{key}_amount", f"{label} fees", 1, True)]
    cols += [_c("gross_attributable", "Gross", 1, True), _c("payout", "Payout (computed)", 1.1, True),
             _c("hospital_share", "Hospital share", 1, True)]
    return [{"title": "Doctor payouts (computed)", "columns": cols,
             "rows": _with_total(data["rows"], data["totals"], "doctor_name")}]


def _payout_data(db, current_user, date_from, date_to, share_pct, consult_share_pct,
                 ip_visit_share_pct, ot_share_pct, doctor_id):
    d_from, d_to = _dates(date_from, date_to)
    for v in (share_pct, consult_share_pct, ip_visit_share_pct, ot_share_pct):
        if v is not None and not (0 <= v <= 100):
            raise HTTPException(status_code=400, detail="Share percentages must be between 0 and 100")
    return d_from, d_to, svc.doctor_payouts(
        db, current_user.hospital_id, d_from, d_to,
        share_pct=share_pct if share_pct is not None else 100.0,
        consult_share_pct=consult_share_pct, ip_visit_share_pct=ip_visit_share_pct,
        ot_share_pct=ot_share_pct, doctor_id=doctor_id,
    )


@router.get(f"{BASE}/doctor-payouts")
def report_doctor_payouts(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    share_pct: Optional[float] = Query(100.0), consult_share_pct: Optional[float] = None,
    ip_visit_share_pct: Optional[float] = None, ot_share_pct: Optional[float] = None,
    doctor_id: Optional[int] = None,
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    """Computed doctor payouts: attributable fees x share % (not a payments ledger)."""
    _auth(current_user)
    return _payout_data(db, current_user, date_from, date_to, share_pct, consult_share_pct,
                        ip_visit_share_pct, ot_share_pct, doctor_id)[2]


@router.get(f"{BASE}/doctor-payouts.xlsx")
def report_doctor_payouts_xlsx(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    share_pct: Optional[float] = Query(100.0), consult_share_pct: Optional[float] = None,
    ip_visit_share_pct: Optional[float] = None, ot_share_pct: Optional[float] = None,
    doctor_id: Optional[int] = None,
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    _auth(current_user)
    d_from, d_to, data = _payout_data(db, current_user, date_from, date_to, share_pct, consult_share_pct,
                                      ip_visit_share_pct, ot_share_pct, doctor_id)
    return _xlsx(db, current_user, "Doctor payouts (computed, not a payments ledger)", d_from, d_to,
                 _payout_sheets(data), "doctor_payouts")


@router.get(f"{BASE}/doctor-payouts.pdf")
def report_doctor_payouts_pdf(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    share_pct: Optional[float] = Query(100.0), consult_share_pct: Optional[float] = None,
    ip_visit_share_pct: Optional[float] = None, ot_share_pct: Optional[float] = None,
    doctor_id: Optional[int] = None, include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    _auth(current_user)
    d_from, d_to, data = _payout_data(db, current_user, date_from, date_to, share_pct, consult_share_pct,
                                      ip_visit_share_pct, ot_share_pct, doctor_id)
    pct = data["share_pct"]
    return _pdf(db, current_user, "DOCTOR PAYOUTS (COMPUTED)", d_from, d_to, _payout_sheets(data),
                "doctor_payouts", "billing_doctor_payouts", include_header,
                meta={"Share %": f"consult {pct['consultation']:g} / visit {pct['ip_visit']:g} / OT {pct['ot_surgeon']:g}",
                      "Basis": "billed fees x share %, not payments made"})


# ---------------------------------------------------------------------------
# 4. Day book / cash book
# ---------------------------------------------------------------------------

def _daybook_sheets(data: dict) -> list:
    ent = [
        _c("date", "Date", 0.9), _c("source_label", "Source", 1.3), _c("description", "Particulars", 2.4),
        _c("method", "Mode", 0.9), _c("reference", "Ref", 0.9),
        _c("receipt", "Receipt", 1, True), _c("payment", "Payment", 1, True), _c("cash_balance", "Cash balance", 1, True),
    ]
    opening = {"date": "", "description": "Opening cash", "cash_balance": data["opening_cash"]}
    t = data["totals"]
    closing = {"date": "Total", "receipt": t["receipts"], "payment": t["payments"], "cash_balance": data["closing_cash"],
               "description": "Closing cash"}
    days = [
        _c("date", "Date", 1), _c("opening_cash", "Opening cash", 1, True), _c("receipts", "Receipts (all modes)", 1, True),
        _c("payments", "Payments (all modes)", 1, True), _c("cash_receipts", "Cash in", 1, True),
        _c("cash_payments", "Cash out", 1, True), _c("closing_cash", "Closing cash", 1, True),
    ]
    meth = [_c("method", "Mode", 1), _c("receipts", "Receipts", 1, True), _c("payments", "Payments", 1, True),
            _c("net", "Net", 1, True)]
    return [
        {"title": "Day book", "columns": ent, "rows": [opening] + data["entries"] + [closing]},
        {"title": "Daily cash summary", "columns": days, "rows": data["days"]},
        {"title": "By mode", "columns": meth, "rows": data["by_method"]},
    ]


@router.get(f"{BASE}/day-book")
def report_day_book(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    opening_balance: float = Query(0.0),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    """Chronological receipts and payments with opening/closing cash."""
    _auth(current_user)
    d_from, d_to = _dates(date_from, date_to)
    return svc.day_book(db, current_user.hospital_id, d_from, d_to, opening_balance=opening_balance)


@router.get(f"{BASE}/day-book.xlsx")
def report_day_book_xlsx(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    opening_balance: float = Query(0.0),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    _auth(current_user)
    d_from, d_to = _dates(date_from, date_to)
    data = svc.day_book(db, current_user.hospital_id, d_from, d_to, opening_balance=opening_balance)
    return _xlsx(db, current_user, "Day book / cash book", d_from, d_to, _daybook_sheets(data), "day_book")


@router.get(f"{BASE}/day-book.pdf")
def report_day_book_pdf(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    opening_balance: float = Query(0.0), include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    _auth(current_user)
    d_from, d_to = _dates(date_from, date_to)
    data = svc.day_book(db, current_user.hospital_id, d_from, d_to, opening_balance=opening_balance)
    return _pdf(db, current_user, "DAY BOOK / CASH BOOK", d_from, d_to, _daybook_sheets(data),
                "day_book", "billing_day_book", include_header,
                meta={"Opening cash": f"{data['opening_cash']:,.2f}", "Closing cash": f"{data['closing_cash']:,.2f}"})


# ---------------------------------------------------------------------------
# 4b. Day Book — every transaction with its user (reception and billing staff)
# ---------------------------------------------------------------------------

_MAX_DAY_BOOK_DAYS = 366


def _transaction_day_book(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    user_id: Optional[int] = Query(None, description="0 = rows with no recorded user"),
    module: Optional[str] = None, method: Optional[str] = None,
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
) -> dict:
    from app.routes.hospital_admin import _collection_report_auth
    from app.services.transaction_day_book import transaction_day_book
    _collection_report_auth(current_user)
    today = date.today().isoformat()
    d_from, d_to = _dates(date_from or date_to or today, date_to or today)
    if (d_to - d_from).days >= _MAX_DAY_BOOK_DAYS:
        raise HTTPException(status_code=400, detail="Choose a period of one year or less")
    return transaction_day_book(
        db, current_user.hospital_id, d_from, d_to, user_id=user_id, module=module, method=method,
    )


def _transaction_day_book_sheets(data: dict) -> list:
    cols = [
        _c("date", "Date", 1.0), _c("time", "Time", 0.6), _c("type", "Type", 1.2), _c("number", "Bill / Ref no.", 1.5),
        _c("party", "Name", 1.5), _c("particulars", "Particulars", 1.5), _c("method_label", "Mode", 0.8),
        _c("user_name", "User", 1.2), _c("received", "Received", 1.0, True), _c("paid", "Paid", 1.0, True),
    ]

    def summary(title, key, label):
        return {"title": title, "rows": _with_total(data[title_keys[title]], data["totals"], key), "columns": [
            _c(key, label, 2), _c("count", "Transactions", 1, True), _c("received", "Received", 1, True),
            _c("paid", "Paid", 1, True), _c("net", "Net", 1, True),
        ]}

    title_keys = {"Date-wise totals": "days", "By type": "by_module", "By mode": "by_method", "By user": "by_user"}
    return [
        {"title": "Transactions", "columns": cols, "rows": _with_total(data["rows"], data["totals"], "date")},
        summary("Date-wise totals", "date", "Date"),
        summary("By type", "module_label", "Type"),
        summary("By mode", "method_label", "Mode"),
        summary("By user", "user_name", "User"),
    ]


@router.get(f"{BASE}/transaction-day-book")
def report_transaction_day_book(data: dict = Depends(_transaction_day_book)):
    """Every receipt, refund and payment, date by date, with the user who recorded it."""
    return data


@router.get(f"{BASE}/transaction-day-book.xlsx")
def report_transaction_day_book_xlsx(
    data: dict = Depends(_transaction_day_book),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    return _xlsx(db, current_user, "Day Book", date.fromisoformat(data["date_from"]),
                 date.fromisoformat(data["date_to"]), _transaction_day_book_sheets(data), "transaction_day_book")


@router.get(f"{BASE}/transaction-day-book.pdf")
def report_transaction_day_book_pdf(
    data: dict = Depends(_transaction_day_book), include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    t = data["totals"]
    return _pdf(db, current_user, "DAY BOOK", date.fromisoformat(data["date_from"]),
                date.fromisoformat(data["date_to"]), _transaction_day_book_sheets(data),
                "transaction_day_book", "billing_day_book", include_header,
                meta={"Transactions": t["count"], "Received": f"{t['received']:,.2f}", "Paid": f"{t['paid']:,.2f}", "Net": f"{t['net']:,.2f}"})


# ---------------------------------------------------------------------------
# 5. Profit & loss
# ---------------------------------------------------------------------------

def _pnl_sheets(data: dict) -> list:
    cols = [_c("line", "Particulars", 2.6), _c("amount", "Current", 1.1, True)]
    if data.get("comparisons"):
        cols += [
            _c("previous_month", "Previous month", 1.1, True), _c("change_vs_previous_month_pct", "Change %", 0.7, True),
            _c("last_year", "Same period last year", 1.1, True), _c("change_vs_last_year_pct", "Change %", 0.7, True),
        ]
    rev = [_c("module_label", "Module", 1.4), _c("count", "Invoices", 0.7, True),
           _c("gross_billed", "Gross billed", 1, True), _c("gst", "GST", 1, True),
           _c("returns", "Returns / credit notes", 1.1, True), _c("net_revenue", "Net revenue", 1, True)]
    p = data["purchases"]
    info = [_c("item", "Item", 2), _c("amount", "Amount", 1, True)]
    info_rows = [
        {"item": "Pharmacy cost of sales", "amount": data["cogs"]["cost_of_sales"]},
        {"item": "Less: restocked returns at cost", "amount": data["cogs"]["returns_at_cost"]},
        {"item": "Purchases taxable value (net of returns)", "amount": p["taxable"]},
        {"item": "Purchases GST", "amount": p["gst"]},
        {"item": "Purchases total", "amount": p["grand_total"]},
        {"item": "Supplier payments made", "amount": p["supplier_payments"]},
    ]
    return [
        {"title": "Profit & loss", "columns": cols, "rows": data["lines"]},
        {"title": "Revenue by module", "columns": rev, "rows": data["revenue"]},
        {"title": "COGS & purchases", "columns": info, "rows": info_rows},
    ]


@router.get(f"{BASE}/profit-loss")
def report_profit_loss(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    compare: bool = Query(True),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    """P&L summary with previous-month and same-period-last-year comparison."""
    _auth(current_user)
    d_from, d_to = _dates(date_from, date_to)
    return svc.profit_and_loss(db, current_user.hospital_id, d_from, d_to, compare=compare)


@router.get(f"{BASE}/profit-loss.xlsx")
def report_profit_loss_xlsx(
    date_from: Optional[str] = None, date_to: Optional[str] = None, compare: bool = Query(True),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    _auth(current_user)
    d_from, d_to = _dates(date_from, date_to)
    data = svc.profit_and_loss(db, current_user.hospital_id, d_from, d_to, compare=compare)
    return _xlsx(db, current_user, "Profit & loss summary", d_from, d_to, _pnl_sheets(data), "profit_loss")


@router.get(f"{BASE}/profit-loss.pdf")
def report_profit_loss_pdf(
    date_from: Optional[str] = None, date_to: Optional[str] = None, compare: bool = Query(True),
    include_header: Optional[bool] = Query(None),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    _auth(current_user)
    d_from, d_to = _dates(date_from, date_to)
    data = svc.profit_and_loss(db, current_user.hospital_id, d_from, d_to, compare=compare)
    return _pdf(db, current_user, "PROFIT & LOSS SUMMARY", d_from, d_to, _pnl_sheets(data),
                "profit_loss", "billing_profit_loss", include_header,
                meta={"Net profit": f"{data['net_profit']:,.2f}"})


# ---------------------------------------------------------------------------
# 6. Tally export
# ---------------------------------------------------------------------------

_LEDGER_PARAMS = tuple(svc.DEFAULT_LEDGERS.keys())


def _tally(request: Request, db: Session, current_user: User):
    q = request.query_params
    d_from, d_to = _dates(q.get("date_from"), q.get("date_to"))
    include = [x.strip() for x in (q.get("include") or "sales,receipts,purchases").split(",") if x.strip()]
    bad = [x for x in include if x not in ("sales", "receipts", "purchases")]
    if bad:
        raise HTTPException(status_code=400, detail=f"Unknown include value(s): {', '.join(bad)}")
    granularity = q.get("granularity") or "daily"
    if granularity not in ("daily", "invoice"):
        raise HTTPException(status_code=400, detail="granularity must be daily or invoice")
    ledgers = {k: (q.get(f"{k}_ledger") or "").strip() for k in _LEDGER_PARAMS}
    income = {m: (q.get(f"income_{m}") or "").strip() for m in ALL_MODULES}

    def _flag(name, default):
        v = q.get(name)
        if v is None:
            return default
        return v.strip().lower() in ("1", "true", "yes", "on")

    return d_from, d_to, svc.tally_export(
        db, current_user.hospital_id, d_from, d_to,
        include=include, granularity=granularity, ledgers=ledgers, income_ledgers=income,
        company=(q.get("company") or "").strip() or None,
        use_supplier_ledgers=_flag("use_supplier_ledgers", True),
        include_masters=_flag("include_masters", False),
    )


@router.get(f"{BASE}/tally-export")
def report_tally_export_summary(
    request: Request,
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    include: str = Query("sales,receipts,purchases"),
    granularity: str = Query("daily"),
    company: Optional[str] = None,
    use_supplier_ledgers: bool = Query(True),
    include_masters: bool = Query(False),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    """Preview of the Tally export: voucher counts, ledgers used, defaults.

    Ledger overrides: ``<key>_ledger`` for debtor, cash, bank, output_cgst,
    output_sgst, input_cgst, input_sgst, input_igst, purchase, creditor,
    round_off; income ledgers via ``income_<module>`` (opd, lab, inpatient,
    pharmacy, pharmacy_ip, day_care, physiotherapy, art, canteen, catch_up).
    """
    _auth(current_user)
    _, _, out = _tally(request, db, current_user)
    summary = out["summary"]
    summary["default_ledgers"] = dict(svc.DEFAULT_LEDGERS)
    summary["default_income_ledgers"] = {m: svc.default_income_ledger(m) for m in ALL_MODULES}
    return summary


@router.get(f"{BASE}/tally-export.xml")
def report_tally_export_xml(
    request: Request,
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    include: str = Query("sales,receipts,purchases"),
    granularity: str = Query("daily"),
    company: Optional[str] = None,
    use_supplier_ledgers: bool = Query(True),
    include_masters: bool = Query(False),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    """Tally Prime importable XML (same ledger params as /tally-export)."""
    _auth(current_user)
    d_from, d_to, out = _tally(request, db, current_user)
    fname = f"tally_vouchers_{d_from.isoformat()}_to_{d_to.isoformat()}.xml"
    return Response(
        content=out["xml"], media_type="application/xml",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )
