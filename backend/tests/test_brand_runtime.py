"""Brand pack runtime: names, db file, license brand lock, updates."""
from app.brand import (
    brand_id,
    db_filename,
    display_name,
    license_matches_brand,
    reload_brand,
    updates_enabled,
)
from app.services.update_service import check_for_update
from app.utils.paths import get_db_path


def test_active_brand_matches_runtime_files():
    reload_brand()
    assert display_name()
    assert db_filename().endswith(".db")
    assert get_db_path().endswith(db_filename())
    if brand_id() == "kt":
        assert display_name() == "KT HEALTH ERP"
        assert db_filename() == "kthealth_erp.db"
        assert updates_enabled() is True
    if brand_id() == "demo":
        assert display_name() == "DEMO HOSPITAL ERP"
        assert db_filename() == "demo_erp.db"
        assert updates_enabled() is False


def test_legacy_license_without_brand_matches_kt_only():
    reload_brand()
    assert license_matches_brand({}) is (brand_id() == "kt")
    assert license_matches_brand({"brand_id": brand_id()}) is True
    other = "demo" if brand_id() != "demo" else "kt"
    assert license_matches_brand({"brand_id": other}) is False


def test_demo_brand_file_overrides_defaults(tmp_path, monkeypatch):
    brand_file = tmp_path / "brand.json"
    brand_file.write_text(
        '{"id":"demo","display_name":"DEMO HOSPITAL ERP","db_filename":"demo_erp.db","updates_enabled":false,"update_repo":""}',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOSPITAL_BRAND_FILE", str(brand_file))
    reload_brand()
    try:
        assert brand_id() == "demo"
        assert display_name() == "DEMO HOSPITAL ERP"
        assert db_filename() == "demo_erp.db"
        assert license_matches_brand({"brand_id": "demo"}) is True
        assert license_matches_brand({}) is False
        status = check_for_update()
        assert status["update_available"] is False
        assert "not configured" in (status.get("error") or "").lower()
    finally:
        monkeypatch.delenv("HOSPITAL_BRAND_FILE", raising=False)
        reload_brand()
