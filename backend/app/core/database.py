"""
SQLAlchemy engine/session setup, targeting Supabase Postgres directly via
DATABASE_URL. Synchronous engine on purpose: this phase has no concurrent
WebSocket load yet (that's deferred), and a sync engine keeps Alembic and the
rest of the stack simpler for now — it can move to asyncpg later without
touching the schema.
"""

import logging
from contextlib import contextmanager
from typing import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import settings

logger = logging.getLogger("rally.database")


class Base(DeclarativeBase):
    pass


def _normalize_driver(database_url: str) -> str:
    """requirements.txt installs psycopg (v3), not psycopg2. Normalize
    `postgres://`, `postgresql://`, and `postgresql+psycopg2://` to
    `postgresql+psycopg://`."""
    url = database_url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    if url.startswith("postgresql+psycopg2://"):
        return "postgresql+psycopg://" + url[len("postgresql+psycopg2://") :]
    return url


def _build_connect_args(database_url: str) -> dict:
    """Builds psycopg v3 / PgBouncer-safe connection arguments:
    - prepare_threshold=None disables client-side prepared statements so
      Supabase Transaction Pooler (port 6543 / PgBouncer) never fails with
      DuplicatePreparedStatement errors.
    - TCP keepalives detect and recover from silent firewall/idle SSL drops.
    """
    if not database_url.startswith("postgresql+psycopg://"):
        return {}
    args: dict = {
        "prepare_threshold": None,
        "connect_timeout": 10,
        "application_name": "rally_api",
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 5,
    }
    if ("supabase.co" in database_url or "pooler.supabase.com" in database_url) and "sslmode=" not in database_url:
        args["sslmode"] = "require"
    return args


def _build_engine():
    if not settings.DATABASE_URL:
        # Defer the failure until something actually tries to use the DB —
        # this lets `import app.main` / model imports succeed even before
        # a .env is configured, which the test suite relies on.
        logger.warning("DATABASE_URL is not set - database calls will fail until it is configured.")
        return None
    normalized_url = _normalize_driver(settings.DATABASE_URL)
    return create_engine(
        normalized_url,
        # Part 6 — Database resilience: a bounded, reused connection pool
        # instead of one connection per request. pool_pre_ping issues a
        # cheap liveness check before handing out a pooled connection, so
        # a connection Supabase silently dropped server-side is replaced
        # rather than surfacing as a confusing mid-query failure;
        # pool_recycle backs that up by proactively retiring connections
        # older than DATABASE_POOL_RECYCLE_SECONDS regardless.
        pool_pre_ping=True,
        pool_size=settings.DATABASE_POOL_SIZE,
        max_overflow=settings.DATABASE_MAX_OVERFLOW,
        pool_timeout=settings.DATABASE_POOL_TIMEOUT_SECONDS,
        pool_recycle=settings.DATABASE_POOL_RECYCLE_SECONDS,
        connect_args=_build_connect_args(normalized_url),
        future=True,
    )


engine = _build_engine()

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True) if engine else None


def get_db() -> Generator[Session, None, None]:
    from app.core.errors import AppHTTPException
    from sqlalchemy.exc import SQLAlchemyError

    if SessionLocal is None:
        raise AppHTTPException(
            status_code=503,
            code="SERVICE_UNAVAILABLE",
            detail="Database is not configured. Set DATABASE_URL in backend/.env.",
        )
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except SQLAlchemyError as exc:
        logger.error("Database error during request: %s", exc)
        try:
            db.rollback()
        except Exception:
            pass
        raise AppHTTPException(
            status_code=503,
            code="SERVICE_UNAVAILABLE",
            detail="Database connection failed. Please check your DATABASE_URL in backend/.env.",
        ) from exc
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            db.close()
        except Exception:
            pass


@contextmanager
def session_scope() -> Generator[Session, None, None]:
    """Context-manager variant of get_db, for use outside FastAPI's Depends()."""
    if SessionLocal is None:
        raise RuntimeError("Database is not configured. Set DATABASE_URL in your environment.")
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def close_database() -> None:
    """Call once during app shutdown (Part 12 — graceful shutdown): disposes
    the connection pool so every pooled connection is closed cleanly
    rather than left for the OS to clean up when the process exits."""
    if engine is not None:
        engine.dispose()


def check_database_connection(timeout_seconds: float = 2.0) -> bool:
    """Used by /health and /health/db — never raises, just reports reachability
    within a bounded statement timeout."""
    if engine is None:
        return False
    try:
        with engine.connect() as conn:
            timeout_ms = max(500, int(timeout_seconds * 1000))
            try:
                conn.execute(text(f"SET LOCAL statement_timeout = {timeout_ms}"))
            except Exception:
                pass
            conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        logger.error("Database health check failed: %s", exc)
        return False
