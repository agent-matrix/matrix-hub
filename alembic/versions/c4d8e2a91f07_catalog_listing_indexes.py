"""indexes for catalog listings by type and name search

Revision ID: c4d8e2a91f07
Revises: b7e3d1f04a6c
Create Date: 2026-12-21

Why this migration
------------------
After the 2026-12-21 catalog import (~414k entity rows), GET /catalog
answered HTTP 500 whenever its query exceeded the Hub's 3 s
statement_timeout:

* listings by type (``WHERE type = ? ORDER BY created_at DESC``) walked
  ix_entity_created_at and read rows from disk to test their type, and
  their exact count() scanned the table;
* the name filter ``lower(name) LIKE '%q%'`` had no usable index (the
  existing trigram index is on ``name``, not ``lower(name)``).

This adds ``ix_entity_type_created_at`` (type, created_at DESC) and a
trigram GIN index on ``lower(name)``. Postgres builds them CONCURRENTLY
(no write lock) and IF NOT EXISTS, so databases already fixed by
matrixhub-db's "Catalog query health" workflow are left unchanged.
"""
from alembic import op

revision = "c4d8e2a91f07"
down_revision = "b7e3d1f04a6c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        trgm = bind.exec_driver_sql(
            "SELECT 1 FROM pg_available_extensions WHERE name = 'pg_trgm'"
        ).scalar() is not None
        # imported here: tools read the revisions without src on the path
        from src.utils.pg_indexes import create_index_concurrently

        with op.get_context().autocommit_block():
            create_index_concurrently(
                op, "ix_entity_type_created_at", "ON entity (type, created_at DESC)")
            if trgm:  # absent on some minimal Postgres builds; the listing index still helps
                op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
                create_index_concurrently(
                    op, "ix_entity_lower_name_trgm",
                    "ON entity USING gin (lower(name) gin_trgm_ops)")
    else:
        op.execute("CREATE INDEX IF NOT EXISTS ix_entity_type_created_at ON entity (type, created_at)")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_entity_lower_name_trgm")
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_entity_type_created_at")
    else:
        op.execute("DROP INDEX IF EXISTS ix_entity_type_created_at")
