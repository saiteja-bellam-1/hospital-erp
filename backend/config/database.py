from sqlalchemy import create_engine, event
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
import os

Base = declarative_base()

# Lazy engine — initialized on first use or after setup changes the DB path
_engine = None
_SessionLocal = None


def _get_engine():
    global _engine, _SessionLocal
    if _engine is None:
        from app.utils.paths import get_db_path
        db_path = get_db_path()
        url = f"sqlite:///{db_path}"
        _engine = create_engine(
            url,
            # timeout: wait up to 15s for a competing writer instead of
            # failing fast with "database is locked" under concurrent load.
            connect_args={"check_same_thread": False, "timeout": 15},
        )
        use_wal = _wal_enabled()
        event.listen(
            _engine, "connect",
            lambda conn, rec: _apply_sqlite_pragmas(conn, rec, use_wal),
        )
        _SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_engine)
    return _engine


def _wal_enabled() -> bool:
    """WAL is on by default. Opt out with KTHEALTH_SQLITE_WAL=0 or
    ``"sqlite_wal": false`` in config.json — needed only when the data folder
    sits on a network share, where WAL's shared-memory file is unreliable."""
    env = os.environ.get("KTHEALTH_SQLITE_WAL")
    if env is not None:
        return env.strip().lower() not in ("0", "false", "no", "off")
    try:
        from app.utils.config import load_config
        return bool(load_config().get("sqlite_wal", True))
    except Exception:
        return True


def _apply_sqlite_pragmas(dbapi_conn, _record, use_wal: bool = True):
    """Per-connection tuning. WAL lets page loads (readers) run while a bill
    or dispense (writer) commits, and lets the 60s mirror backup read without
    blocking writers. synchronous=NORMAL is the recommended, crash-safe
    pairing for WAL (a power cut can lose only the last commit, never
    corrupt the file)."""
    cur = dbapi_conn.cursor()
    try:
        if use_wal:
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
        else:
            # journal_mode is persistent in the file — switch back explicitly.
            cur.execute("PRAGMA journal_mode=DELETE")
        cur.execute("PRAGMA busy_timeout=15000")
        cur.execute("PRAGMA cache_size=-32000")   # ~32 MB page cache per connection
        cur.execute("PRAGMA temp_store=MEMORY")   # sorts / GROUP BY temp tables in RAM
    except Exception:
        # Never block startup on tuning — e.g. a read-only data folder.
        pass
    finally:
        cur.close()


def _get_session_local():
    _get_engine()
    return _SessionLocal


def reinitialize_engine():
    """Drop the current engine so the next session opens get_db_path().

    Disposes pooled connections first, so a data-folder move can delete the
    old database file instead of leaving it locked.
    """
    global _engine, _SessionLocal
    old = _engine
    _engine = None
    _SessionLocal = None
    if old is not None:
        try:
            old.dispose()
        except Exception:
            pass


# Public API — backward compatible
@property
def engine_prop():
    return _get_engine()


# Module-level 'engine' for backward compat (used by imports like `from config.database import engine`)
class _EngineProxy:
    """Proxy that lazily resolves to the real engine."""
    def __getattr__(self, name):
        return getattr(_get_engine(), name)
    def __repr__(self):
        return repr(_get_engine())


engine = _EngineProxy()


class _SessionLocalProxy:
    """Proxy that lazily resolves to the real SessionLocal."""
    def __call__(self, *args, **kwargs):
        return _get_session_local()(*args, **kwargs)
    def __getattr__(self, name):
        return getattr(_get_session_local(), name)


SessionLocal = _SessionLocalProxy()


def get_db():
    Session = _get_session_local()
    db = Session()
    try:
        yield db
    finally:
        db.close()


def create_tables():
    real_engine = _get_engine()
    Base.metadata.create_all(bind=real_engine)
