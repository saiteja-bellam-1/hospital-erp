"""Sales margin amount and % on bills, the Sales report and the pharmacy dashboard."""
from datetime import date

import pytest

from tests.test_pharmacy_permissions import perm_headers, pharmacy_perm_setup  # noqa: F401
from tests.test_pharmacy_reports import _confirm_purchase, reports_setup  # noqa: F401
from tests.test_pharmacy_reports_ext import _med_name, _return, _sale


def _listed(client, headers, sale):
    r = client.get("/api/pharmacy/sales", headers=headers, params={"search": sale["sale_number"]})
    assert r.status_code == 200, r.text
    return next(s for s in r.json() if s["id"] == sale["id"])


def _unit_cost(db, sale):
    from app.models.pharmacy import PharmacyInventory
    db.expire_all()
    return float(db.get(PharmacyInventory, sale["items"][0]["batch_id"]).cost_price)


def _report_row(client, headers, bucket, group_by="medicine"):
    rows = client.get("/api/pharmacy/reports/sales", headers=headers, params={"group_by": group_by}).json()
    return next(r for r in rows if r["bucket"] == bucket)


def _tax_line(db, sale, pct):
    """Make the line GST-inclusive without depending on hospital tax settings."""
    from app.models.pharmacy import PharmacySaleItem
    db.get(PharmacySaleItem, sale["items"][0]["id"]).tax_pct = pct
    db.commit()


def test_bill_margin_excludes_gst_and_discounts(client, auth_headers, reports_setup, db_session):
    from app.models.pharmacy import PharmacySale
    _confirm_purchase(client, auth_headers, reports_setup, qty=10, rate=10.0)
    sale = _sale(client, auth_headers, reports_setup, qty=5, rate=22.4)  # 112 billed
    _tax_line(db_session, sale, 12)
    cost = 5 * _unit_cost(db_session, sale)
    assert cost > 0

    out = _listed(client, auth_headers, sale)
    assert out["margin_amount"] == pytest.approx(100 - cost, abs=0.01)
    assert out["margin_pct"] == pytest.approx(100 - cost, abs=0.01)  # revenue is 100
    assert out["margin_cost_missing"] is False
    single = client.get(f"/api/pharmacy/sales/{sale['id']}", headers=auth_headers).json()
    assert single["margin_amount"] == out["margin_amount"]

    db_session.get(PharmacySale, sale["id"]).bill_discount_amount = 11.2  # 10% off the bill
    db_session.commit()
    assert _listed(client, auth_headers, sale)["margin_amount"] == pytest.approx(90 - cost, abs=0.01)


def test_report_margin_matches_insights_after_return(client, auth_headers, reports_setup, db_session):
    _confirm_purchase(client, auth_headers, reports_setup, qty=10, rate=10.0)
    sale = _sale(client, auth_headers, reports_setup, qty=5, rate=22.4)
    _tax_line(db_session, sale, 12)
    _return(client, auth_headers, reports_setup, sale, qty=2)
    row = _report_row(client, auth_headers, _med_name(db_session, reports_setup))
    assert row["margin"] == pytest.approx(row["net_revenue"] - row["net_cost"], abs=0.02)
    assert row["net_cost"] == pytest.approx(3 * _unit_cost(db_session, sale), abs=0.02)

    kpis = client.get(f"/api/pharmacy/medicines/{reports_setup['medicine_id']}/insights",
                      headers=auth_headers).json()["kpis"]
    assert (row["margin"], row["margin_pct"]) == pytest.approx((kpis["margin"], kpis["margin_pct"]), abs=0.02)

    params = {"group_by": "medicine"}
    pdf = client.get("/api/pharmacy/reports/sales/pdf", headers=auth_headers, params=params)
    assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"


@pytest.mark.parametrize("group_by", ["medicine", "day"])
def test_profit_margin_report_matches_sales_report(client, auth_headers, reports_setup, db_session, group_by):
    from app.models.pharmacy import PharmacySale, PharmacySaleItem
    _confirm_purchase(client, auth_headers, reports_setup, qty=10, rate=10.0)
    sale = _sale(client, auth_headers, reports_setup, qty=5, rate=22.4)
    _tax_line(db_session, sale, 12)
    db_session.get(PharmacySale, sale["id"]).bill_discount_amount = 11.2
    db_session.get(PharmacySaleItem, sale["items"][0]["id"]).free_quantity = 1
    db_session.commit()
    _return(client, auth_headers, reports_setup, sale, qty=2)

    params = {"group_by": group_by}
    bucket = _med_name(db_session, reports_setup) if group_by == "medicine" else date.today().isoformat()
    rows = client.get("/api/pharmacy/reports/margin", headers=auth_headers, params=params).json()
    row = next(r for r in rows if r["bucket"] == bucket)
    expected = _report_row(client, auth_headers, bucket, group_by)
    for key in ("net_revenue", "net_cost", "margin", "margin_pct", "cost_missing_items"):
        assert row[key] == pytest.approx(expected[key], abs=0.01), key
    if group_by == "medicine":
        unit = _unit_cost(db_session, sale)
        assert row["revenue"] == pytest.approx(90, abs=0.01)   # 112 less 10%, less 12% GST
        assert row["cost"] == pytest.approx(6 * unit, abs=0.01)  # 5 sold + 1 free
        assert row["units_sold"] == 5
    pdf = client.get("/api/pharmacy/reports/margin/pdf", headers=auth_headers, params=params)
    assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"


def test_missing_cost_is_flagged_and_void_has_no_margin(client, auth_headers, reports_setup, db_session):
    from app.models.pharmacy import PharmacyInventory
    _confirm_purchase(client, auth_headers, reports_setup, qty=10, rate=10.0)
    sale = _sale(client, auth_headers, reports_setup, qty=1)
    db_session.get(PharmacyInventory, sale["items"][0]["batch_id"]).cost_price = 0
    db_session.commit()
    assert _listed(client, auth_headers, sale)["margin_cost_missing"] is True
    assert _report_row(client, auth_headers, _med_name(db_session, reports_setup))["cost_missing_items"] == 1

    r = client.post(f"/api/pharmacy/sales/{sale['id']}/void", headers=auth_headers, json={"reason": "wrong item"})
    assert r.status_code == 200, r.text
    assert _listed(client, auth_headers, sale)["margin_amount"] is None


def test_dashboard_margin_is_todays_report_row(client, auth_headers, reports_setup):
    _confirm_purchase(client, auth_headers, reports_setup, qty=10, rate=10.0)
    _sale(client, auth_headers, reports_setup, qty=2)
    dash = client.get("/api/pharmacy/dashboard", headers=auth_headers).json()
    row = _report_row(client, auth_headers, date.today().isoformat(), "day")
    assert (dash["today_margin_amount"], dash["today_margin_pct"]) == (row["margin"], row["margin_pct"])


def test_margin_hidden_from_counter_staff(client, auth_headers, reports_setup, db_session, perm_headers):  # noqa: F811
    _confirm_purchase(client, auth_headers, reports_setup, qty=10, rate=10.0)
    sale = _sale(client, auth_headers, reports_setup, qty=1)
    r = client.get(f"/api/pharmacy/sales/{sale['id']}", headers=perm_headers["pos_satellite_headers"])
    assert r.status_code == 200, r.text
    assert r.json()["margin_amount"] is None and r.json()["margin_pct"] is None
