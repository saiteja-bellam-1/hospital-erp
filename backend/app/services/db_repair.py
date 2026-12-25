"""
Automatic recovery from a corrupt SQLite file ("database disk image is malformed").

Runs at startup, before anything else has the database open:

  1. Rebuild: copy every table into a new file and recreate the indexes. This
     succeeds when only indexes / free pages are damaged, and keeps all rows
     that are still in the tables. Any unreadable table aborts the attempt.
  2. Otherwise restore the newest backup that passes a full integrity check,
     provided it is at most MAX_BACKUP_GAP older than the last live write.
     An older one is left for a human to decide on.

The damaged files are always kept in ``<data>/damaged_db/<timestamp>/`` and
the live file is only replaced by one that passed its checks. The outcome is
written to ``db_repair.json``, which the admin health banner reads.
"""
from __future__ import annotations

import datetime
import gc
import json
import os
import shutil
import sqlite3
from typing import Optional

MAX_BACKUP_GAP = datetime.timedelta(hours=24)
NOTICE_DAYS = 3
_SIDECARS = ("-wal", "-shm", "-journal")
# integrity_check also reports rows that merely violate a constraint. That is
# a data problem, not file damage, and must never trigger a restore.
_NOT_DAMAGE = ("NULL value in ", "CHECK constraint failed in ")


class DatabaseRepairError(RuntimeError):
    pass


def _state_file(name: str) -> str:
    from app.utils.paths import get_state_dir
    return os.path.join(get_state_dir(), name)


def _log(message: str) -> None:
    from app.utils.backup_log import log_backup_error
    log_backup_error("db-repair", message)


def is_corruption_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "disk image is malformed" in msg or "file is not a database" in msg


def find_damage(path: str) -> Optional[str]:
    """First sign of file damage, or None when the file is sound.

    Lock / permission / disk errors are raised, not reported as damage.
    """
    conn = sqlite3.connect(path, timeout=15)
    try:
        for (msg,) in conn.execute("PRAGMA integrity_check"):
            if msg != "ok" and not str(msg).startswith(_NOT_DAMAGE):
                return str(msg)
        return None
    except sqlite3.DatabaseError as e:
        if is_corruption_error(e):
            return str(e)
        raise
    finally:
        conn.close()


# --- Flag: a backup noticed a problem while the app was running -------------

def flag_for_check() -> None:
    """Ask the next startup to check the live file. Never raises."""
    try:
        with open(_state_file(".db_check_needed"), "w", encoding="utf-8") as f:
            f.write(datetime.datetime.now().isoformat())
    except Exception:
        pass


def _clear_flag() -> None:
    try:
        os.remove(_state_file(".db_check_needed"))
    except OSError:
        pass


# --- Building a replacement -------------------------------------------------

def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _rebuild(damaged: str, dest: str) -> None:
    """Copy all tables from `damaged` into a new file, then its indexes."""
    conn = sqlite3.connect(dest, isolation_level=None)
    try:
        conn.execute("ATTACH DATABASE ? AS damaged", (damaged,))
        conn.execute("PRAGMA cell_size_check=ON")
        conn.execute("BEGIN")
        schema = conn.execute(
            "SELECT type, name, sql FROM damaged.sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY rowid"
        ).fetchall()
        tables = [(name, sql) for kind, name, sql in schema if kind == "table"]
        if not tables:
            raise DatabaseRepairError("no readable tables")
        for name, sql in tables:
            conn.execute(sql)
            table = _quote(name)
            cols = ", ".join(_quote(r[1]) for r in conn.execute(f"PRAGMA main.table_info({table})"))
            # NOT INDEXED: read the table itself, never a damaged index.
            conn.execute(
                f"INSERT INTO main.{table} ({cols}) SELECT {cols} FROM damaged.{table} NOT INDEXED"
            )
        has_seq = "SELECT 1 FROM {}.sqlite_master WHERE name='sqlite_sequence'"
        if conn.execute(has_seq.format("damaged")).fetchone() and conn.execute(has_seq.format("main")).fetchone():
            conn.execute("DELETE FROM main.sqlite_sequence")
            conn.execute("INSERT INTO main.sqlite_sequence SELECT * FROM damaged.sqlite_sequence")
        for kind, _name, sql in schema:
            if kind != "table":
                conn.execute(sql)
        version = conn.execute("PRAGMA damaged.user_version").fetchone()[0]
        conn.execute(f"PRAGMA main.user_version={int(version)}")
        conn.execute("COMMIT")
    finally:
        conn.close()


def _check_replacement(path: str) -> None:
    damage = find_damage(path)
    if damage:
        raise DatabaseRepairError(damage)
    conn = sqlite3.connect(path)
    try:
        if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None:
            raise DatabaseRepairError("no users in the database")
    finally:
        conn.close()


def _backup_candidates(live: str) -> list[tuple[float, str]]:
    """(mtime, path) of every local backup, newest first."""
    from app.utils.config import SNAPSHOT_FOLDER, get_backup_locations
    found = []
    for loc in get_backup_locations():
        folders = [os.path.join(loc, "kthealth_erp_mirror")]
        for root, prefix in ((loc, "kthealth_erp_backup_"),
                             (os.path.join(loc, SNAPSHOT_FOLDER), "snapshot_")):
            try:
                folders += [os.path.join(root, n) for n in os.listdir(root) if n.startswith(prefix)]
            except OSError:
                continue
        for folder in folders:
            path = os.path.join(folder, "kthealth_erp.db")
            try:
                if os.path.getsize(path) and os.path.realpath(path) != os.path.realpath(live):
                    found.append((os.path.getmtime(path), path))
            except OSError:
                continue
    return sorted(found, reverse=True)


def _from_backup(live: str, dest: str, last_write: float) -> tuple[str, float]:
    candidates = _backup_candidates(live)
    for mtime, path in candidates:
        if last_write - mtime > MAX_BACKUP_GAP.total_seconds():
            raise DatabaseRepairError(
                f"the newest remaining backup ({path}, "
                f"{datetime.datetime.fromtimestamp(mtime):%Y-%m-%d %H:%M}) is more than 24 hours "
                "older than the last entry, so it was not restored automatically"
            )
        try:
            _remove_db(dest)
            shutil.copyfile(path, dest)
            _check_replacement(dest)
            return path, mtime
        except Exception as e:
            _log(f"Backup {path} is not usable: {e}")
    raise DatabaseRepairError("no usable backup was found in the configured backup locations")


# --- Swapping it in ---------------------------------------------------------

def _remove_db(path: str) -> None:
    for suffix in ("",) + _SIDECARS:
        if os.path.exists(path + suffix):
            os.remove(path + suffix)


def _new_keep_dir(live: str) -> str:
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    folder = os.path.join(os.path.dirname(live), "damaged_db", stamp)
    os.makedirs(folder)
    return folder


def preserve_damaged_copy(live: str) -> str:
    """Raw copy of the database and its sidecars, for files the backup API
    cannot copy cleanly. Returns the folder."""
    folder = _new_keep_dir(live)
    for suffix in ("",) + _SIDECARS:
        if os.path.isfile(live + suffix):
            shutil.copyfile(live + suffix, os.path.join(folder, os.path.basename(live) + suffix))
    return folder


def _swap_in(replacement: str, live: str) -> str:
    """Keep the damaged files, then put `replacement` in their place.

    The live path always holds a file: a missing one would make the app
    create an empty database. Sidecars go first, because an old WAL replayed
    into the new file would corrupt it.
    """
    folder = _new_keep_dir(live)
    kept = os.path.join(folder, os.path.basename(live))
    try:
        os.link(live, kept)
    except OSError:
        shutil.copyfile(live, kept)
    moved = []
    try:
        for suffix in _SIDECARS:
            if os.path.isfile(live + suffix):
                os.replace(live + suffix, kept + suffix)
                moved.append(suffix)
        os.replace(replacement, live)
    except OSError:
        for suffix in moved:
            os.replace(kept + suffix, live + suffix)
        raise
    return folder


def repair_database() -> dict:
    """Replace the corrupt live database. Raises DatabaseRepairError, with the
    live file untouched, when there is no safe way to do it."""
    from app.utils.paths import get_db_path
    from config.database import reinitialize_engine

    live = get_db_path()
    reinitialize_engine()
    gc.collect()  # drop connections held by dead frames; Windows locks open files

    last_write = max(os.path.getmtime(live + s) for s in ("", "-wal") if os.path.isfile(live + s))
    _log(f"Database file is corrupt, attempting automatic repair: {live}")

    work = os.path.join(os.path.dirname(live), ".db_repair")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    try:
        replacement = os.path.join(work, "replacement.db")
        report = {"method": "rebuild", "backup": None, "data_until": None}
        try:
            # Work on a copy: opening the original would write to it.
            copy = os.path.join(work, "damaged.db")
            for suffix in ("", "-wal", "-journal"):
                if os.path.isfile(live + suffix):
                    shutil.copyfile(live + suffix, copy + suffix)
            _rebuild(copy, replacement)
            _check_replacement(replacement)
        except Exception as e:
            _log(f"Tables could not be rebuilt ({e}); trying backups")
            path, mtime = _from_backup(live, replacement, last_write)
            report = {
                "method": "backup",
                "backup": path,
                "data_until": datetime.datetime.fromtimestamp(mtime).isoformat(timespec="seconds"),
            }
        report["damaged_copy"] = _swap_in(replacement, live)
    except DatabaseRepairError:
        raise
    except Exception as e:
        raise DatabaseRepairError(str(e)) from e
    finally:
        shutil.rmtree(work, ignore_errors=True)

    report["at"] = datetime.datetime.now().isoformat(timespec="seconds")
    _clear_flag()
    try:
        with open(_state_file("db_repair.json"), "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
    except Exception:
        pass
    _log(f"Database repaired: {json.dumps(report)}")
    return report


def repair_if_flagged() -> None:
    """Startup hook: act on a problem a backup noticed in the last session."""
    from app.utils.paths import get_db_path
    if not os.path.isfile(_state_file(".db_check_needed")) or not os.path.isfile(get_db_path()):
        return
    try:
        if find_damage(get_db_path()) is None:
            _clear_flag()  # the backup drive was the problem, not the database
            return
        repair_database()
    except Exception as e:
        # The app was running on this file before; let it start if it can.
        _log(f"Automatic repair was not possible: {e}")


def get_notice() -> Optional[dict]:
    """Banner text for admins: a pending check, or a recent repair."""
    try:
        if os.path.isfile(_state_file(".db_check_needed")):
            return {"status": "broken", "message": (
                "A backup failed its integrity check, so the database may be damaged. "
                "Restart KT HEALTH ERP on the server to check and repair it automatically.")}
        with open(_state_file("db_repair.json"), encoding="utf-8") as f:
            report = json.load(f)
        at = datetime.datetime.fromisoformat(report["at"])
        if datetime.datetime.now() - at > datetime.timedelta(days=NOTICE_DAYS):
            return None
        if report["method"] == "backup":
            until = datetime.datetime.fromisoformat(report["data_until"])
            return {"status": "broken", "message": (
                f"The database was damaged and was restored from a backup on {at:%d %b %H:%M}. "
                f"Entries made after {until:%d %b %H:%M} are missing and must be re-entered. "
                "Check the server's disk and power supply.")}
        return {"status": "stale", "message": (
            f"The database was damaged and was repaired automatically on {at:%d %b %H:%M}. "
            "Check the most recent entries, and the server's disk and power supply.")}
    except Exception:
        return None
