"""entity first-seen tracking and catalog_sync_state

Adds to `entity`: entity_key, first_seen_at, content_hash,
content_updated_at, origin (all nullable), plus indexes on entity_key and
first_seen_at. Creates `catalog_sync_state`.

Backfill for existing rows:
  * entity_key from type and uid (see src.utils.entity_identity.entity_key);
  * first_seen_at = earliest created_at among rows with the same key, which
    is the earliest import of any version that the database recorded;
  * content_updated_at = created_at (no earlier change is known);
  * origin = 'catalog' for rows written by scripts/populate_aiven_from_catalog.py
    (uid without a type prefix) or ingested from an agent-matrix/catalog
    manifest URL. Other rows (installs, ad-hoc registrations) stay NULL.

Every step is idempotent, like 4b8f2c5d9e1a, because some databases were
created from SQL files rather than by Alembic.

Revision ID: b7e3d1f04a6c
Revises: 9c4a1f7b3d2e
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b7e3d1f04a6c"
down_revision = "9c4a1f7b3d2e"
branch_labels = None
depends_on = None

_COLUMNS = [
    ("entity_key", "VARCHAR", sa.String()),
    ("first_seen_at", "TIMESTAMP WITH TIME ZONE", sa.DateTime(timezone=True)),
    ("content_hash", "VARCHAR(64)", sa.String(64)),
    ("content_updated_at", "TIMESTAMP WITH TIME ZONE", sa.DateTime(timezone=True)),
    ("origin", "VARCHAR", sa.String()),
]
_CATALOG_URL = "%raw.githubusercontent.com/agent-matrix/catalog/%"


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _inspector():
    return sa.inspect(op.get_bind())


def upgrade() -> None:
    bind = op.get_bind()
    have = {c["name"] for c in _inspector().get_columns("entity")}
    for name, pg_type, sa_type in _COLUMNS:
        if _is_postgres():
            op.execute(f"ALTER TABLE entity ADD COLUMN IF NOT EXISTS {name} {pg_type}")
        elif name not in have:
            op.add_column("entity", sa.Column(name, sa_type, nullable=True))

    for name in ("entity_key", "first_seen_at"):
        op.execute(f"CREATE INDEX IF NOT EXISTS ix_entity_{name} ON entity ({name})")

    if "catalog_sync_state" not in _inspector().get_table_names():
        op.create_table(
            "catalog_sync_state",
            sa.Column("source", sa.String(), primary_key=True),
            sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_status", sa.String(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("index_generated_at", sa.String(), nullable=True),
            sa.Column("stats", sa.JSON(), nullable=True),
        )

    # ---- backfill (only rows not yet filled) ----
    if _is_postgres():
        # Same rules as entity_key(): strip "type:" prefix, "@version",
        # then an optional ".<transport>" and the 10-hex-digit suffix.
        op.execute(
            r"""
            UPDATE entity SET entity_key = lower(type) || ':' || regexp_replace(
                split_part(regexp_replace(lower(uid), '^[a-z_]+:', ''), '@', 1),
                '(\.(stdio|sse|http|streamable-?http|websocket))?\.[0-9a-f]{10}$', '')
            WHERE entity_key IS NULL
            """
        )
    else:
        from src.utils.entity_identity import entity_key

        rows = bind.execute(sa.text("SELECT uid, type FROM entity WHERE entity_key IS NULL")).fetchall()
        for uid, etype in rows:
            bind.execute(
                sa.text("UPDATE entity SET entity_key = :k WHERE uid = :u"),
                {"k": entity_key(etype, uid), "u": uid},
            )

    op.execute(
        """
        UPDATE entity SET first_seen_at = (
            SELECT MIN(e2.created_at) FROM entity e2 WHERE e2.entity_key = entity.entity_key
        )
        WHERE first_seen_at IS NULL
        """
    )
    op.execute("UPDATE entity SET content_updated_at = created_at WHERE content_updated_at IS NULL")
    op.execute(
        f"""
        UPDATE entity SET origin = 'catalog'
        WHERE origin IS NULL AND (uid NOT LIKE '%:%' OR source_url LIKE '{_CATALOG_URL}')
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_entity_first_seen_at")
    op.execute("DROP INDEX IF EXISTS ix_entity_entity_key")
    if "catalog_sync_state" in _inspector().get_table_names():
        op.drop_table("catalog_sync_state")
    have = {c["name"] for c in _inspector().get_columns("entity")}
    with op.batch_alter_table("entity") as batch:
        for name, _, _ in reversed(_COLUMNS):
            if name in have:
                batch.drop_column(name)
