# src/services/search/lexical_none.py
from __future__ import annotations

from typing import List, Optional
from sqlalchemy.orm import Session, load_only
from sqlalchemy import and_, func, or_

from src.models import Entity


def _escape_like(s: str) -> str:
    """
    Escape SQL LIKE wildcards so they are treated literally.
    Order matters: escape backslash first, then % and _.
    """
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


MAX_TERMS = 6
# pg_trgm indexes need at least 3 characters; shorter words match names only,
# so they never force a scan of every summary and description.
MIN_INDEXED_TERM = 3


def query_terms(q: str) -> List[str]:
    """Lower-cased words of the query, de-duplicated, at most MAX_TERMS."""
    out: List[str] = []
    for w in (q or "").lower().split():
        if w not in out:
            out.append(w)
    return out[:MAX_TERMS]


def search_like(
    db: Session,
    q: str,
    types: Optional[List[str]] = None,
    include_pending: bool = False,
    limit: int = 50,
    offset: int = 0,
):
    """Naive LIKE-based keyword search for dev/SQLite.

    - Every word of the query must appear (case-insensitively) in the name,
      summary or description; "github mcp" no longer needs that exact phrase.
      Words shorter than 3 characters match the name only.
    - Uses ILIKE on the plain columns so Postgres can use the pg_trgm GIN
      indexes on name/summary/description. lower(col) LIKE could not, and
      walked the whole table when matches were rare (HTTP 500 after the
      API's 3 s statement timeout).
    - Optionally restricts to READY-only (default) unless include_pending=True.
    - Returns a list of Entity rows ordered by recency.
    - Optimized to load only necessary columns.
    """
    terms = query_terms(q)

    base = (
        db.query(Entity)
        .options(
            load_only(
                Entity.uid,
                Entity.type,
                Entity.name,
                Entity.summary,
                Entity.description,
                Entity.created_at,
                Entity.release_ts,
                Entity.quality_score,
            )
        )
    )

    if types:
        base = base.filter(Entity.type.in_(types))

    if not include_pending:
        base = base.filter(
            Entity.gateway_registered_at.isnot(None),
            Entity.gateway_error.is_(None),
        )

    if terms:
        per_term = []
        for t in terms:
            pat = f"%{_escape_like(t)}%"
            if len(t) < MIN_INDEXED_TERM:
                per_term.append(Entity.name.ilike(pat, escape="\\"))
                continue
            per_term.append(
                or_(
                    Entity.name.ilike(pat, escape="\\"),
                    Entity.summary.ilike(pat, escape="\\"),
                    Entity.description.ilike(pat, escape="\\"),
                )
            )
        base = base.filter(and_(*per_term))

    # Order by an expression, not the bare column: with a bare created_at the
    # planner walks ix_entity_created_at backwards and filters every row when
    # matches are rare (seconds on 414k rows). The expression makes it use the
    # trigram indexes first and sort only the matches.
    newest = func.coalesce(Entity.created_at, Entity.created_at) if terms else Entity.created_at
    return (
        base.order_by(newest.desc(), Entity.uid.asc())
        .limit(int(limit))
        .offset(int(offset))
        .all()
    )
