"""Join selected Hub rows to the read-only, consent-filtered release projection."""

from datetime import datetime, timezone
import logging
import re

from pydantic import AwareDatetime, BaseModel, Field, ValidationError
from sqlalchemy import String, bindparam, text
from sqlalchemy.exc import SQLAlchemyError

from ..schemas import CatalogEvidence, ReleaseIdentity

log = logging.getLogger(__name__)

_LOOKUP = text("""
    SELECT b.uid, b.content_hash, v.publisher, v.product_id, v.version,
           v.transport, v.artifact_digest, v.status, v.checked_at,
           v.expires_at, v.runtime, v.proof_ref
    FROM lm_catalog.entity_binding b
    JOIN lm_catalog.visible_release v
      USING (revision, publisher, product_id, version, transport, artifact_digest)
    WHERE b.uid IN :ids
""").bindparams(bindparam("ids", type_=String(), expanding=True))


class _Observation(BaseModel):
    checked_at: AwareDatetime
    expires_at: AwareDatetime
    runtime: str = Field(pattern=r"^[a-zA-Z0-9._+/-]{1,80}$")
    proof_ref: str = Field(pattern=r"^proof:[a-zA-Z0-9._:-]{1,128}$")


def _project(row, now):
    release = ReleaseIdentity.model_validate(dict(row))
    status = row["status"]
    if status == "untested":
        return CatalogEvidence(status=status, release=release)
    observation = _Observation.model_validate(dict(row))
    if status not in {"verified", "failed", "uncertain", "stale"}:
        raise ValueError("unrecognized projection")
    if not observation.checked_at <= now < observation.expires_at:
        status = "stale"
    return CatalogEvidence(status=status, release=release, **observation.model_dump())


def lookup(db, entities):
    """One bounded query. Never derive artifact identity from a name or search rank."""
    result = {e.uid: CatalogEvidence(status="untested") for e in entities}
    eligible = {
        e.uid: e
        for e in entities
        if e.type == "mcp_server"
        and e.origin == "catalog"
        and e.tenant_id == "public"
        and re.fullmatch("[0-9a-f]{64}", e.content_hash or "")
    }
    if not eligible:
        return result
    try:
        # A missing optional relation must not poison the caller's transaction.
        with db.begin_nested():
            rows = db.execute(_LOOKUP, {"ids": list(eligible)}).mappings().all()
    except (SQLAlchemyError, TimeoutError) as exc:
        log.warning("Catalog evidence unavailable (%s)", type(exc).__name__)
        result.update({uid: CatalogEvidence(status="unavailable") for uid in eligible})
        return result

    seen = set()
    now = datetime.now(timezone.utc)
    for row in rows:
        uid = row["uid"]
        entity = eligible[uid]
        if entity.content_hash != row["content_hash"] or entity.version != row["version"]:
            continue
        if uid in seen:
            result[uid] = CatalogEvidence(status="unavailable")
            continue
        seen.add(uid)
        try:
            result[uid] = _project(row, now)
        except (ValidationError, ValueError):
            result[uid] = CatalogEvidence(status="unavailable")
    return result


def unique_hits(ranked, evidence):
    """Keep the highest ranked alias. Unknown identities always stay distinct."""
    seen = set()
    for hit in ranked:
        value = evidence.get(hit["entity_id"])
        if value and value.release:
            if value.release in seen:
                continue
            seen.add(value.release)
        yield hit
