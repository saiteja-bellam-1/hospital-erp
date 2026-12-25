"""Automatic recovery of a corrupt live database at startup."""
import asyncio
import os
import sqlite3
import sys

import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.services import db_repair as dr  # noqa: E402

ROWS = 2000


@pytest.fixture
def install(tmp_path, monkeypatch):
    from app.utils import config as cfg, paths
    import config.database as database

    live = tmp_path / "data" / "kthealth_erp.db"
    loc = tmp_path / "bk"
    live.parent.mkdir()
    loc.mkdir()
    conn = sqlite3.connect(live)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, note TEXT)")
    conn.execute("CREATE INDEX ix_name ON users (name)")
    conn.executemany("INSERT INTO users (name, note) VALUES (?, ?)",
                     [(f"user{i:06d}", "x" * 200) for i in range(ROWS)])
    conn.commit()
    conn.close()
    monkeypatch.setattr(paths, "get_db_path", lambda: str(live))
    monkeypatch.setattr(paths, "get_state_dir", lambda: str(live.parent))
    monkeypatch.setattr(paths, "get_uploads_dir", lambda: str(tmp_path / "none"))
    monkeypatch.setattr(cfg, "load_config", lambda: {"backup_locations": [str(loc)]})
    monkeypatch.setattr(cfg, "_per_location_mirror_status", {})
    monkeypatch.setattr("app.services.backup_audit.record_location_transition", lambda *a, **k: None)
    database.reinitialize_engine()
    yield str(live), str(loc)
    database.reinitialize_engine()


def _damage(path, btree):
    """Overwrite one leaf page of the given table or index."""
    conn = sqlite3.connect(path)
    size = conn.execute("PRAGMA page_size").fetchone()[0]
    root = conn.execute("SELECT rootpage FROM sqlite_master WHERE name=?", (btree,)).fetchone()[0]
    conn.close()
    with open(path, "r+b") as f:
        f.seek((root - 1) * size + 8)
        leaf = int.from_bytes(f.read(4), "big")  # right-most child
        f.seek((leaf - 1) * size)
        f.write(b"\xff" * size)


def _count(path):
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return conn.execute("SELECT count(*) FROM users NOT INDEXED").fetchone()[0]
    finally:
        conn.close()


def _age(path, hours):
    t = os.path.getmtime(path) - hours * 3600
    os.utime(path, (t, t))


def test_damaged_index_is_rebuilt_without_losing_rows(install):
    live, _ = install
    _damage(live, "ix_name")
    damaged = open(live, "rb").read()
    report = dr.repair_database()
    assert report["method"] == "rebuild"
    assert _count(live) == ROWS
    conn = sqlite3.connect(live)
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='ix_name'").fetchone()
    assert conn.execute("SELECT seq FROM sqlite_sequence").fetchone()[0] == ROWS
    conn.close()
    with open(os.path.join(report["damaged_copy"], "kthealth_erp.db"), "rb") as f:
        assert f.read() == damaged
    assert dr.get_notice()["status"] == "stale"


def test_damaged_table_restores_newest_good_backup(install):
    from app.utils import config as cfg
    live, loc = install
    cfg.run_snapshot()
    cfg.run_mirror_sync()
    _damage(os.path.join(loc, "kthealth_erp_mirror", "kthealth_erp.db"), "users")
    _damage(live, "users")
    open(live + "-wal", "wb").close()
    report = dr.repair_database()
    assert report["method"] == "backup"
    assert "snapshot_" in report["backup"]
    assert _count(live) == ROWS
    assert not os.path.exists(live + "-wal")
    assert "must be re-entered" in dr.get_notice()["message"]


def test_old_backup_is_not_restored_and_live_file_is_untouched(install):
    from app.utils import config as cfg
    live, loc = install
    cfg.run_mirror_sync()
    _age(os.path.join(loc, "kthealth_erp_mirror", "kthealth_erp.db"), 48)
    _damage(live, "users")
    before = open(live, "rb").read()
    with pytest.raises(dr.DatabaseRepairError, match="24 hours"):
        dr.repair_database()
    assert open(live, "rb").read() == before


def test_failed_backup_flags_next_startup(install):
    from app.utils import config as cfg
    live, _ = install
    cfg.run_mirror_sync()
    _damage(live, "users")
    cfg.run_mirror_sync()
    assert "Restart" in dr.get_notice()["message"]
    dr.repair_if_flagged()
    assert _count(live) == ROWS


def test_flag_with_healthy_database_changes_nothing(install):
    live, _ = install
    before = open(live, "rb").read()
    dr.flag_for_check()
    dr.repair_if_flagged()
    assert open(live, "rb").read() == before
    assert dr.get_notice() is None


def test_startup_repairs_and_retries(install, monkeypatch):
    import main
    live, _ = install
    _damage(live, "ix_name")
    calls = []

    class Done(Exception):
        pass

    def bootstrap():
        calls.append(1)
        from config.database import engine
        from sqlalchemy import text
        with engine.connect() as conn:
            conn.execute(text("SELECT count(name) FROM users INDEXED BY ix_name")).scalar()
        raise Done

    monkeypatch.setattr(main, "_run_schema_bootstrap", bootstrap)
    with pytest.raises(Done):
        asyncio.run(main.startup_event())
    assert len(calls) == 2
    assert _count(live) == ROWS


def test_in_app_restore_works_when_live_db_is_corrupt(install, monkeypatch):
    from app.routes import backup
    from app.utils import config as cfg
    live, loc = install
    cfg.run_snapshot()
    snap_root = os.path.join(loc, cfg.SNAPSHOT_FOLDER)
    snap = os.path.join(snap_root, os.listdir(snap_root)[0], "kthealth_erp.db")
    _damage(live, "users")
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr("migrate_patient_fields.migrate", lambda: None)
    backup._run_restore_from_path(snap, "snapshot", None)
    assert _count(live) == ROWS
    assert os.listdir(os.path.join(os.path.dirname(live), "damaged_db"))
