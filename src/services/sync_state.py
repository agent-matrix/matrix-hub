"""Record and read the outcome of catalog imports (table catalog_sync_state).

`last_success_at` advances only when an import of a source finishes with no
errors. A failed or partial import updates `last_attempt_at` and
`last_status` and keeps the previous success time, so the API never reports
a fresher catalog than the database holds.

Writes use their own session so a failure is recorded even after the
caller's ingest transaction was rolled back. Recording never raises.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from ..models import CatalogSyncState

log = logging.getLogger("sync_state")

_CREDENTIALS = re.compile(r"(://[^:/@\s]+:)[^@\s]+@")


def _clean(error: Any) -> str:
    text = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
    return _CREDENTIALS.sub(r"\1***@", text)[:2000]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def record(
    source: str,
    *,
    status: str,
    error: Any = None,
    stats: Optional[Dict[str, Any]] = None,
    index_generated_at: Optional[str] = None,
    now: Optional[datetime] = None,
) -> None:
    """Upsert the state row for `source`. status is ok, partial or failed."""
    from ..db import session_scope  # local import: db imports models at load

    now = now or _now()
    try:
        with session_scope() as db:
            row = db.get(CatalogSyncState, source) or CatalogSyncState(source=source)
            row.last_attempt_at = now
            row.last_status = status
            row.stats = stats
            row.last_error = _clean(error) if error is not None else None
            if status == "ok":
                row.last_success_at = now
                row.index_generated_at = index_generated_at
            db.add(row)
    except Exception:
        log.exception("sync_state.record.failed", extra={"source": source, "status": status})


def record_result(source: str, result: Any) -> None:
    """Record a RemoteIngestResult: ok only when it has no errors."""
    errors = int(getattr(result, "errors", 0) or 0)
    stats = {
        k: getattr(result, k, None)
        for k in ("manifests_seen", "entities_upserted", "embeddings_upserted", "errors")
    }
    record(
        source,
        status="ok" if errors == 0 else "partial",
        error=None if errors == 0 else f"{errors} manifest(s) failed",
        stats=stats,
        index_generated_at=getattr(result, "index_generated_at", None),
    )


def record_failure(source: str, error: BaseException) -> None:
    record(source, status="failed", error=error)


def summary(db: Session) -> Dict[str, Any]:
    """Public view: latest success across sources and each source's state.

    Error text is not exposed publicly; it stays in the table for operators.
    """
    rows = db.query(CatalogSyncState).all()
    successes = [r.last_success_at for r in rows if r.last_success_at]
    attempts = [r.last_attempt_at for r in rows if r.last_attempt_at]
    return {
        "last_synced_at": max(successes) if successes else None,
        "last_attempt_at": max(attempts) if attempts else None,
        "sources": [
            {
                "source": _CREDENTIALS.sub(r"\1***@", r.source),
                "last_success_at": r.last_success_at,
                "last_attempt_at": r.last_attempt_at,
                "last_status": r.last_status,
                "index_generated_at": r.index_generated_at,
            }
            for r in sorted(rows, key=lambda r: r.source)
        ],
    }
