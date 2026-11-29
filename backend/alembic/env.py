from logging.config import fileConfig
import os

from alembic import context
from sqlalchemy import engine_from_config, pool, text
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.models import Base  # noqa: F401 — imports every model onto Base.metadata

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def get_url() -> str:
    # Prefer the direct (session-mode) connection: Supabase's pgBouncer
    # transaction pooler (DATABASE_URL) does not support the prepared
    # statements that Alembic emits, causing "prepared statement already
    # exists" errors on the first migration run.
    url = settings.DIRECT_DATABASE_URL or settings.DATABASE_URL
    if not url:
        raise RuntimeError(
            "Neither DIRECT_DATABASE_URL nor DATABASE_URL is set. "
            "Copy backend/.env.example to backend/.env and fill in your "
            "Supabase connection strings before running migrations."
        )
    return url


def run_migrations_offline() -> None:
    context.configure(
        url=get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def _log_migration_context(connection, raw_url: str) -> None:
    """Log non-secret connection details and DB revision state for deployment debugging."""
    try:
        masked = make_url(raw_url).render_as_string(hide_password=True)
    except Exception:
        masked = "<unparseable>"
    source = "DIRECT_DATABASE_URL" if settings.DIRECT_DATABASE_URL else "DATABASE_URL"
    versions_dir = os.path.join(os.path.dirname(__file__), "versions")
    local_files = sorted(f for f in os.listdir(versions_dir) if f.endswith(".py")) if os.path.isdir(versions_dir) else []
    print(f"[alembic-diag] url_source={source} target={masked}", flush=True)
    print(f"[alembic-diag] local_versions={local_files}", flush=True)
    try:
        row = connection.execute(text("SELECT current_database(), current_user, current_schema()")).first()
        print(f"[alembic-diag] db_context={tuple(row) if row else None}", flush=True)
        ver_rows = connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
        print(f"[alembic-diag] db_alembic_version={ver_rows}", flush=True)
    except Exception as exc:
        print(f"[alembic-diag] query_error={exc}", flush=True)
    finally:
        connection.rollback()


def run_migrations_online() -> None:
    configuration = config.get_section(config.config_ini_section) or {}
    raw_url = get_url()
    configuration["sqlalchemy.url"] = raw_url
    connectable = engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        _log_migration_context(connection, raw_url)
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
