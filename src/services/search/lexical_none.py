# src/services/search/lexical_none.py
from __future__ import annotations

from typing import List, Optional
from sqlalchemy.orm import Session, load_only
from sqlalchemy import and_, or_, select

from src.models import Entity


def _escape_like(s: str) -> str:
    """
    Escape SQL LIKE wildcards so they are treated literally.
    Order matters: escape backslash first, then % and _.
    """
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


MAX_TERMS = 6
# pg_trgm indexes need at least 3 characters. Shorter words match only the start
# of a word in the name: "start of a word" is itself a character of the trigram,
# so the index still applies ("%qx%" scanned the whole table).
MIN_INDEXED_TERM = 3
MAX_MATCHES = 2000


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
      Words shorter than 3 characters match the start of a word in the name.
    - Uses ILIKE on the plain columns so Postgres can use the pg_trgm GIN
      indexes on name/summary/description. lower(col) LIKE could not, and
      walked the whole table when matches were rare (HTTP 500 after the
      API's 3 s statement timeout).
    - Optionally restricts to READY-only (default) unless include_pending=True.
    - Returns a list of Entity rows ordered by recency.
    - Optimized to load only necessary columns.
    """
    terms = query_terms(q)

    rows = (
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

    base = rows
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
                per_term.append(or_(*(
                    Entity.name.ilike(f"{before}{_escape_like(t)}%", escape="\\")
                    for before in ("", "% ", "%-", "%/", "%.", "%\\_")
                )))
                continue
            per_term.append(
                or_(
                    Entity.name.ilike(pat, escape="\\"),
                    Entity.summary.ilike(pat, escape="\\"),
                    Entity.description.ilike(pat, escape="\\"),
                )
            )
        base = base.filter(and_(*per_term))

    if not terms:
        return base.order_by(Entity.created_at.desc(), Entity.uid.asc()).limit(int(limit)).offset(int(offset)).all()

    # Collect at most MAX_MATCHES matches first, then sort those. Sorting every
    # match took 250-600 ms for a word like "mcp" that is in most entries, and
    # with a plain ORDER BY created_at the planner walks the whole table when a
    # word is rare. For very common words "newest" is therefore only among the
    # matches collected.
    matches = (
        base.with_entities(Entity.uid).limit(max(MAX_MATCHES, int(limit) + int(offset))).subquery()
    )
    return (
        rows.filter(Entity.uid.in_(select(matches.c.uid)))
        .order_by(Entity.created_at.desc(), Entity.uid.asc())
        .limit(int(limit))
        .offset(int(offset))
        .all()
    )
