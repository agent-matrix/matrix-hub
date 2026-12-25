#!/usr/bin/env python3
"""Before a deploy: can this image's MCP gateway run on this server as it is?

Runs with the gateway's own Python, from its directory. Fails when
* its configuration is refused (for example a secret that is too short), or
* it would migrate its tables in the shared database, or does not know their
  current revision. The previous image's gateway cannot start after such a
  migration, so it needs ALLOW_GATEWAY_MIGRATION=true and a backup.
Exit codes: 0 it can run, 3 the revision is unknown (it cannot start on this
database at all), 2 anything else. Only reads. Prints no settings, because errors can quote them.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path


UNKNOWN = "database revision unknown to this gateway"


def verdict(current: list[str], heads: set[str], known: set[str], allow: bool) -> str | None:
    """Why the deploy must stop, or None. `current` is empty for a new database."""
    if not current or set(current) == heads:
        return None
    if not set(current) <= known:
        return UNKNOWN
    return None if allow else "gateway would migrate the shared database"


def main() -> int:
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect, text

    # The gateway logs the length of weak secrets, and deploy logs are public.
    logging.disable(logging.CRITICAL)
    try:
        import mcpgateway
        from mcpgateway.config import get_settings

        get_settings()  # refuses settings the gateway would refuse at start-up
    except Exception as exc:
        print(json.dumps({"ok": False, "reason": "gateway configuration refused", "error": type(exc).__name__}))
        return 2

    url = os.environ.get("DATABASE_URL", "").strip()
    for old in ("postgres://", "postgresql://"):
        if url.startswith(old):
            url = "postgresql+psycopg://" + url[len(old):]
    try:
        scripts = ScriptDirectory(str(Path(mcpgateway.__file__).parent / "alembic"))
        heads = set(scripts.get_heads())
        known = {r.revision for r in scripts.walk_revisions()}
        engine = create_engine(url)
        with engine.connect() as conn:
            has_table = "alembic_version" in inspect(conn).get_table_names()
            current = list(conn.execute(text("SELECT version_num FROM alembic_version")).scalars()) if has_table else []
        engine.dispose()
    except Exception as exc:
        print(json.dumps({"ok": False, "reason": "cannot compare revisions", "error": type(exc).__name__}))
        return 2

    reason = verdict(current, heads, known, os.environ.get("ALLOW_GATEWAY_MIGRATION") == "true")
    print(json.dumps({"ok": reason is None, "reason": reason, "database": current, "image": sorted(heads)}))
    if reason == UNKNOWN:
        return 3
    return 2 if reason else 0


if __name__ == "__main__":
    sys.exit(main())
