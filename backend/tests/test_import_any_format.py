"""Mapped imports read any spreadsheet / text layout and map by column heading."""
import io

import openpyxl
import pytest
from fastapi import HTTPException

from app.services.pharmacy_import import (
    OPENING_STOCK_IMPORT_ALIASES as ALIASES,
    _VALID_OPENING_STOCK_TARGETS as TARGETS,
    _cell_float,
    _read_grid_matrix,
    inspect_opening_stock_import,
    resolve_mapped_rows,
)

ROWS = [
    ["ABC Pharma Pvt Ltd"],
    ["Stock statement as on 01-11-2026"],
    [],
    ["S.No", "Item Code", "Med Name", "Batch", "Expiry", "Qty", "MRP"],
    ["1", "10001", "Paracétamol 500", "B1", "May-31", "24", "Rs. 1,234.50"],
    ["2", "10002", "Cetirizine", "B2", "09/2030", "10", "56"],
]
BY_HEADING = {
    "medicine_code": "Item Code", "medicine_name": "Med Name", "batch_number": "Batch",
    "expiry_date": "Expiry", "quantity": "Qty", "mrp": "MRP",
}


def _xlsx(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _html(rows):
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<html><body><table>{body}</table></body></html>".encode()


FORMATS = {
    "comma utf8 csv": ("\r\n".join(",".join(r) for r in ROWS).encode(), "s.csv"),
    "semicolon cp1252 csv": ("\n".join(";".join(r) for r in ROWS).encode("cp1252"), "s.csv"),
    "tab utf16 txt": ("\n".join("\t".join(r) for r in ROWS).encode("utf-16"), "s.txt"),
    "pipe text named xls": ("\n".join("|".join(r) for r in ROWS).encode(), "s.xls"),
    "html table named xls": (_html(ROWS), "s.xls"),
    "xlsx": (_xlsx(ROWS), "s.xlsx"),
    "xlsx named csv": (_xlsx(ROWS), "s.csv"),
}


def _rows(content, fn, mapping=BY_HEADING, row_start=5, **kw):
    return resolve_mapped_rows(
        content, fn, column_mapping=mapping, valid_targets=TARGETS,
        required_fields=["batch_number", "expiry_date", "quantity"],
        named_sheet_names=["x"], row_start=row_start, aliases=ALIASES, **kw,
    )


@pytest.mark.parametrize("label", list(FORMATS))
def test_every_format_detects_heading_and_maps_by_name(label):
    content, fn = FORMATS[label]
    info = inspect_opening_stock_import(content, fn)
    assert info["heading_row"] == 4 and info["suggested_row_start"] == 5
    assert info["suggested_header_mapping"]["expiry_date"] == "Expiry"
    cols = {c["letter"]: c for c in info["columns"]}
    assert cols["A"]["header"] == "S.No" and cols["C"]["samples"][:2] == ["Paracétamol 500", "Cetirizine"]
    rows = _rows(content, fn, row_start=info["suggested_row_start"])
    assert [(r["medicine_code"], r["medicine_name"], r["batch_number"]) for r in rows] == [
        ("10001", "Paracétamol 500", "B1"), ("10002", "Cetirizine", "B2")]


def test_heading_mapping_follows_moved_columns():
    """A mapping saved for one layout still works when columns are added / reordered."""
    saved = {f: {"header": h, "column": c} for (f, h), c in zip(BY_HEADING.items(), "BCDEFG")}
    moved = [r[:] for r in ROWS]
    for r in moved[3:]:
        r.insert(0, "Category" if r[0] == "S.No" else "TAB")   # new first column
        r[-2], r[-1] = r[-1], r[-2]                              # MRP before Qty
    rows = _rows(_xlsx(moved), "s.xlsx", mapping=saved)
    assert rows[0]["medicine_code"] == "10001" and rows[0]["quantity"] == "24" and rows[0]["expiry_date"] == "May-31"


def test_missing_heading_is_reported_not_guessed():
    renamed = [r[:] for r in ROWS]
    renamed[3][4] = "Exp Dt"
    saved = {**{f: {"header": h, "column": "BCDEFG"[i]} for i, (f, h) in enumerate(BY_HEADING.items())}}
    with pytest.raises(HTTPException) as exc:
        _rows(_xlsx(renamed), "s.xlsx", mapping=saved)
    assert "expiry_date (column 'Expiry' is not in this file)" in exc.value.detail


def test_letters_still_work_and_explicit_heading_row():
    rows = _rows(_xlsx(ROWS), "s.xlsx", mapping={"batch_number": "D", "expiry_date": "E", "quantity": "F"},
                 header_row=4)
    assert [r["batch_number"] for r in rows] == ["B1", "B2"]


def test_leading_blank_and_trailing_empty_rows():
    m = _read_grid_matrix(_xlsx([["", "", "Name"], ["", "", "X"], [None], [None]]), "s.xlsx")
    assert m == [[None, None, "Name"], [None, None, "X"]]


def test_old_xls_without_reader_gives_clear_message():
    pytest.importorskip("pytest")
    try:
        import xlrd  # noqa: F401
        pytest.skip("xlrd installed")
    except ImportError:
        pass
    with pytest.raises(HTTPException) as exc:
        _read_grid_matrix(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 100, "old.xls")
    assert "Save As" in exc.value.detail


@pytest.mark.parametrize("raw,val", [
    ("₹ 1,234.50", 1234.5), ("Rs.56", 56), ("5%", 5), ("(12.00)", -12), ("12,5", 12.5),
    ("24 TAB", 24), ("100/-", 100), ("1,23,456", 123456), ('="3338.06"', 3338.06),
])
def test_number_formats(raw, val):
    assert _cell_float(raw) == val


def test_heading_row_zero_means_no_headings():
    data = [r for r in ROWS[4:]]                      # data only, no title / heading
    info = inspect_opening_stock_import(_xlsx(data), "s.xlsx", header_row=0)
    assert info["heading_row"] is None and info["suggested_row_start"] == 1
    rows = _rows(_xlsx(data), "s.xlsx", mapping={"batch_number": "D", "expiry_date": "E", "quantity": "F"},
                 row_start=1, header_row=0)
    assert [r["batch_number"] for r in rows] == ["B1", "B2"]


def test_opening_stock_endpoint_with_heading_mapping(client, auth_headers):
    content = _xlsx(ROWS)
    import json
    mapping = {f: {"header": h, "column": "X"} for f, h in BY_HEADING.items()}
    r = client.post(
        "/api/pharmacy/opening-stock/import", headers=auth_headers,
        data={"dry_run": "true", "column_mapping": json.dumps(mapping), "row_start": "5", "header_row": "4"},
        files={"file": ("vendor.xls", content, "application/octet-stream")},
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["error_count"] + out["created"] + out["skipped"] + out.get("merged", 0) + out["updated"] >= 2
    assert not any("Map required columns" in (e.get("message") or "") for e in out["errors"])
