"""Build Postgres indexes without blocking writers, from an Alembic migration."""
from __future__ import annotations

import sqlalchemy as sa


def create_index_concurrently(op, name: str, definition: str) -> None:
    """CREATE INDEX CONCURRENTLY IF NOT EXISTS `name` `definition`.

    A concurrent build that was interrupted leaves an INVALID index behind.
    IF NOT EXISTS would then skip the build and no query would ever use the
    index, so such a leftover is dropped first. Call it inside
    `op.get_context().autocommit_block()`.
    """
    broken = op.get_bind().execute(
        sa.text(
            "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.oid = to_regclass(:n) AND NOT i.indisvalid"
        ),
        {"n": name},
    ).scalar()
    if broken:
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
    op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} {definition}")
