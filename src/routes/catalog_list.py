# src/routes/catalog_list.py
"""
GET /catalog              paged listing (stable order, optional `sort`;
                          `count=false` skips the exact total)
GET /catalog/recent       newest logical entities by first-seen time
GET /catalog/sync-status  last successful catalog import

All three answer with `Cache-Control: no-store` so browsers and proxies
never serve an older listing after an import.
"""
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from src.db import get_db
from src.models import Entity
from src.config import settings
from src.services import catalog_evidence, sync_state

router = APIRouter(prefix="/catalog", tags=["catalog"])

_TYPES = ("mcp_server", "tool", "agent")
_NO_STORE = "no-store"

# `updated_at` and `quality` are what the dashboard already sends. Both use the
# indexed newest-first order: every imported entry has quality 0, and sorting
# 400k rows without an index exceeds the 3 s statement timeout.
_SORTS = {
    "created_at": lambda: [Entity.created_at.desc()],
    "first_seen": lambda: [Entity.first_seen_at.desc().nulls_last(), Entity.created_at.desc()],
    "updated_at": lambda: [Entity.created_at.desc()],
    "quality": lambda: [Entity.created_at.desc()],
    "name": lambda: [func.lower(Entity.name).asc()],
}


def _iso(value):
    return value.isoformat() if value is not None else None


@router.get("", summary="List catalog entities")
def list_catalog(
    response: Response,
    db: Session = Depends(get_db),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    type: Optional[str] = Query(None, description="agent|tool|mcp_server|any"),
    q: Optional[str] = Query(None, description="name contains (ILIKE/LIKE)"),
    sort: str = Query("created_at", description="|".join(_SORTS)),
    count: bool = Query(
        True,
        description="Exact `total` (default). count=false skips the COUNT and "
        "answers with total=null and has_more, from one extra row.",
    ),
):
    base = db.query(
        Entity.uid,
        Entity.type,
        Entity.name,
        Entity.version,
        Entity.summary,
        Entity.description,
        Entity.homepage,
        Entity.source_url,
        Entity.license,
        Entity.capabilities,
        Entity.frameworks,
        Entity.providers,
        Entity.quality_score,
        Entity.created_at,
        Entity.updated_at,
        Entity.first_seen_at,
        Entity.content_updated_at,
        Entity.entity_key,
    )

    if settings.CATALOG_EVIDENCE_ENABLED:
        base = base.add_columns(Entity.content_hash, Entity.origin, Entity.tenant_id)

    if type and type.lower() != "any":
        base = base.filter(Entity.type == type)

    if q:
        # Use case-insensitive contains on name
        ql = f"%{q.lower().strip()}%"
        base = base.filter(func.lower(Entity.name).like(ql))

    # Rows imported in one batch share created_at, so the uid tie-breaker is
    # what keeps offset pages from repeating or skipping rows.
    order = _SORTS.get(sort, _SORTS["created_at"])() + [Entity.uid.asc()]
    if count:
        total: Optional[int] = base.order_by(None).count()
        rows = base.order_by(*order).limit(limit).offset(offset).all()
        has_more = offset + len(rows) < total
    else:
        # An exact COUNT over a few hundred thousand rows can take seconds
        # right after a large import; a page that only needs "is there a
        # next page" fetches one extra row instead.
        total = None
        rows = base.order_by(*order).limit(limit + 1).offset(offset).all()
        has_more = len(rows) > limit
        rows = rows[:limit]

    items = [
        {
            "id": r.uid,
            "type": r.type,
            "name": r.name,
            "version": r.version,
            "summary": r.summary,
            "description": r.description,
            "homepage": r.homepage,
            "source_url": r.source_url,
            "license": r.license,
            "capabilities": r.capabilities or [],
            "frameworks": r.frameworks or [],
            "providers": r.providers or [],
            "quality_score": r.quality_score or 0.0,
            "created_at": r.created_at,
            "updated_at": r.updated_at,
            "first_seen_at": r.first_seen_at,
            "content_updated_at": r.content_updated_at,
            "entity_key": r.entity_key,
        }
        for r in rows
    ]

    if settings.CATALOG_EVIDENCE_ENABLED:
        evidence = catalog_evidence.lookup(db, rows)
        for item in items:
            item["evidence"] = evidence[item["id"]].model_dump(mode="json")

    response.headers["Cache-Control"] = _NO_STORE
    return {
        "items": items,
        "total": total,
        "has_more": has_more,
        "limit": limit,
        "offset": offset,
        "sort": sort if sort in _SORTS else "created_at",
        "last_synced_at": _iso(sync_state.summary(db)["last_synced_at"]),
    }


@router.get("/recent", summary="Recently added entities (one per logical entity)")
def recent_additions(
    response: Response,
    db: Session = Depends(get_db),
    types: str = Query(",".join(_TYPES), description="CSV of mcp_server,tool,agent"),
    limit: int = Query(10, ge=1, le=50),
    origin: str = Query("catalog", pattern="^(catalog|any)$",
                        description="catalog = imported from a catalog index only"),
):
    """Newest first by the first time any version of the entity was imported.

    Versions and transports of one server share an entity_key and appear
    once, represented by the most recently imported version. Re-imports
    and content updates do not move an entity up the list.
    """
    wanted = [t for t in (x.strip() for x in types.split(",")) if t in _TYPES] or list(_TYPES)
    query = db.query(Entity).filter(
        Entity.type.in_(wanted),
        Entity.first_seen_at.isnot(None),
        Entity.entity_key.isnot(None),
    )
    if origin == "catalog":
        query = query.filter(Entity.origin == "catalog")
    query = query.order_by(
        Entity.first_seen_at.desc(), Entity.entity_key.asc(), Entity.created_at.desc(), Entity.uid.asc()
    )

    items: List[Dict[str, Any]] = []
    seen = set()
    page, offset = 200, 0
    # Bounded scan: every version of one key shares first_seen_at, so they
    # are adjacent; 25 pages covers far more versions than any entity has.
    while len(items) < limit and offset < page * 25:
        batch = query.limit(page).offset(offset).all()
        for e in batch:
            if e.entity_key in seen:
                continue
            seen.add(e.entity_key)
            items.append({
                "id": e.uid,
                "entity_key": e.entity_key,
                "type": e.type,
                "name": e.name,
                "version": e.version,
                "summary": e.summary,
                "first_seen_at": _iso(e.first_seen_at),
                "content_updated_at": _iso(e.content_updated_at),
            })
            if len(items) == limit:
                break
        if len(batch) < page:
            break
        offset += page

    status = sync_state.summary(db)
    response.headers["Cache-Control"] = _NO_STORE
    return {
        "items": items,
        "types": wanted,
        "limit": limit,
        "last_synced_at": _iso(status["last_synced_at"]),
    }


@router.get("/sync-status", summary="Last successful catalog import")
def sync_status(response: Response, db: Session = Depends(get_db)):
    """`last_synced_at` only advances when an import finishes without errors."""
    status = sync_state.summary(db)
    response.headers["Cache-Control"] = _NO_STORE
    return {
        "last_synced_at": _iso(status["last_synced_at"]),
        "last_attempt_at": _iso(status["last_attempt_at"]),
        "sources": [
            {k: (_iso(v) if k.endswith("_at") and k != "index_generated_at" else v) for k, v in s.items()}
            for s in status["sources"]
        ],
    }
