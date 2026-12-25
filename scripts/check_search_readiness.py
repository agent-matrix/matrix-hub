#!/usr/bin/env python3
"""Read-only, fail-closed PostgreSQL search readiness gate for OCI deploys."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

# Names and shapes created by the Hub's canonical migrations.
REQUIRED_INDEXES = {
    "ix_entity_name_trgm": ("gin", ["name"], ["gin_trgm_ops"]),
    "ix_entity_summary_trgm": ("gin", ["summary"], ["gin_trgm_ops"]),
    "ix_entity_description_trgm": ("gin", ["description"], ["gin_trgm_ops"]),
    "ix_entity_entity_key": ("btree", ["entity_key"], None),
    "ix_entity_type_created_at": ("btree", ["type", "created_at"], None),
}

INDEX_SQL = """
SELECT ci.relname, am.amname, i.indisvalid, i.indisready, i.indislive,
       i.indpred IS NULL AS unfiltered, i.indexprs IS NULL AS simple,
       i.indisunique, i.indnkeyatts, i.indnatts,
       ARRAY(SELECT a.attname::text
             FROM unnest(i.indkey::smallint[]) WITH ORDINALITY AS k(attnum, ord)
             JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.attnum
             WHERE k.ord <= i.indnkeyatts ORDER BY k.ord) AS columns,
       ARRAY(SELECT oc.opcname::text
             FROM unnest(i.indclass::oid[]) WITH ORDINALITY AS k(opclass, ord)
             JOIN pg_opclass oc ON oc.oid=k.opclass ORDER BY k.ord) AS opclasses
FROM pg_index i
JOIN pg_class ci ON ci.oid=i.indexrelid
JOIN pg_am am ON am.oid=ci.relam
WHERE i.indrelid=to_regclass('entity')
"""


def index_issues(rows) -> list[str]:
    by_name = {r["relname"]: r for r in rows}
    issues = []
    for name, (method, columns, opclasses) in REQUIRED_INDEXES.items():
        row = by_name.get(name)
        if not row:
            issues.append(f"{name}: missing")
        elif not all(row[k] for k in ("indisvalid", "indisready", "indislive")):
            issues.append(f"{name}: invalid/not ready")
        elif (
            row["amname"] != method
            or row["columns"] != columns
            or (opclasses is not None and row["opclasses"] != opclasses)
            or not row["unfiltered"] or not row["simple"] or row["indisunique"]
            or row["indnkeyatts"] != len(columns) or row["indnatts"] != len(columns)
        ):
            issues.append(f"{name}: unexpected definition")
    return issues


def main() -> int:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        print(json.dumps({"ok": False, "reason": "DATABASE_URL missing"}))
        return 2
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+psycopg://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)

    engine = None
    try:
        # A missing DB, unsupported dialect, or failed introspection is not ready.
        engine = create_engine(url, connect_args={"connect_timeout": 5})
        if engine.dialect.name != "postgresql":
            print(json.dumps({"ok": False, "reason": "expected PostgreSQL"}))
            return 2
        head = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic")).get_current_head()
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            conn.execute(text("SET LOCAL statement_timeout = '5000ms'"))
            ext = conn.execute(text(
                "SELECT 1 FROM pg_extension WHERE extname='pg_trgm'"
            )).scalar()
            versions = conn.execute(text("SELECT version_num FROM alembic_version_hub")).scalars().all()
            rows = conn.execute(text(INDEX_SQL)).mappings().all()
        issues = index_issues(rows)
        if not ext:
            issues.append("pg_trgm: missing")
        if not head or versions != [head]:
            issues.append("alembic_version_hub: not at canonical head")
        print(json.dumps({"ok": not issues, "issues": issues, "checked": list(REQUIRED_INDEXES)}))
        return 2 if issues else 0
    except Exception as exc:
        # SQLAlchemy connection exceptions can include a credential-bearing URL.
        print(json.dumps({"ok": False, "reason": exc.__class__.__name__}))
        return 2
    finally:
        if engine:
            engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
