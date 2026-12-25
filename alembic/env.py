from __future__ import annotations

# --- Ensure project root is importable so `src.*` works when alembic runs -----
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]  # repo root (parent of alembic/)
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# -----------------------------------------------------------------------------


from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, inspect, pool, text
from sqlalchemy.engine import Connection

# Import application settings and metadata
try:
    from src.config import settings
    from src.models import Base
except Exception as e:  # pragma: no cover
    # Give a clear error if imports fail (usually PYTHONPATH / venv issue)
    raise RuntimeError(
        "Alembic could not import 'src.config' / 'src.models'. "
        "Make sure you run alembic inside your virtualenv and that the project "
        "root is on PYTHONPATH. (env.py adds the repo root to sys.path automatically.)"
    ) from e

# This is the Alembic Config object, which provides access to the values
# within the .ini file in use, if any.
config = context.config

# Interpret the config file for Python logging.
# If you have an alembic.ini with a [loggers] section this will configure it.
if config.config_file_name is not None:
    # Keep the application's own loggers: the default disables every logger that
    # already exists, and the Hub then logged no request error after start-up.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# Set the target metadata for 'autogenerate' support.
target_metadata = Base.metadata

# Always prefer the runtime DATABASE_URL over whatever alembic.ini ships.
# The shipped alembic.ini has a SQLite default for local development
# (`sqlite:///./data/catalog.sqlite`); production deployments must migrate
# the database the application actually connects to (e.g. Aiven Postgres).
# Without this override, Alembic ran against the local SQLite file while
# the live app was talking to Postgres, which manifested as
# `Context impl SQLiteImpl` log lines and missing migrations on the real DB.
config.set_main_option("sqlalchemy.url", settings.DATABASE_URL)


# The MCP gateway shares this database and keeps its own revision in
# `alembic_version`. With one table for both, neither could start after the
# other had migrated, so the Hub uses a table of its own.
VERSION_TABLE = "alembic_version_hub"
FIRST_REVISION = "3df1dc689abe"


def _adopt_existing_schema(connection: Connection) -> None:
    """Start the Hub's version table for a database created before it existed.

    Every migration after the first one is idempotent, so an existing schema is
    marked with the first revision and the later ones then add what is missing.
    What `alembic_version` says is ignored: it may belong to the gateway, and it
    has claimed `head` for a schema that lacked columns before.
    """
    tables = set(inspect(connection).get_table_names())
    if VERSION_TABLE in tables or "entity" not in tables:
        return
    connection.execute(text(
        f"CREATE TABLE {VERSION_TABLE} (version_num VARCHAR(32) NOT NULL, "
        f"CONSTRAINT {VERSION_TABLE}_pkc PRIMARY KEY (version_num))"
    ))
    connection.execute(text(f"INSERT INTO {VERSION_TABLE} (version_num) VALUES (:v)"),
                       {"v": FIRST_REVISION})
    connection.commit()


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        version_table=VERSION_TABLE,
        literal_binds=True,
        compare_type=True,
        compare_server_default=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    configuration = config.get_section(config.config_ini_section) or {}
    configuration["sqlalchemy.url"] = config.get_main_option("sqlalchemy.url")

    connectable = engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        future=True,
    )

    with connectable.connect() as connection:  # type: Connection
        _adopt_existing_schema(connection)
        connection.rollback()  # end the read transaction the inspection opened
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            version_table=VERSION_TABLE,
            compare_type=True,
            compare_server_default=True,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
