"""Exercise the API against a local stand-in for the approved LM-016 view."""

from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.config import LexicalBackend, VectorBackend, settings
from src.db import get_db
from src.models import Base, Entity
from src.routes import catalog, catalog_list
from src.services.search import engine

DIGEST = "sha256:f3fb9b8bc03837b5d3344f326c163faf4e51cc6e1c7eaebfe157f7013238733f"
SEARCH = "/catalog/search?mode=keyword&q=weather"


@pytest.fixture
def hub():
    storage = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(storage)
    api = FastAPI()
    api.include_router(catalog.router)
    api.include_router(catalog_list.router)
    with Session(storage) as db:
        api.dependency_overrides[get_db] = lambda: db
        db.execute(text("ATTACH DATABASE ':memory:' AS lm_catalog"))
        db.execute(
            text("""CREATE TABLE lm_catalog.visible_release
            (revision, publisher, product_id, version, transport, artifact_digest,
             status, checked_at, expires_at, runtime, proof_ref)""")
        )
        db.execute(
            text("""CREATE TABLE lm_catalog.entity_binding
            (uid, content_hash, revision, publisher, product_id, version, transport, artifact_digest)""")
        )
        for uid, version, digest in [
            ("old", "1.0.0", DIGEST),
            ("alias", "1.0.0", DIGEST),
            (
                "new",
                "2.0.0",
                "sha256:85e5cc0d1984b3b51669344476d674dd357852b000c6a0a6aaeec75a8d78f04d",
            ),
        ]:
            db.add(
                Entity(
                    uid=uid,
                    type="mcp_server",
                    name="Weather",
                    version=version,
                    origin="catalog",
                    content_hash="b" * 64,
                    quality_score=1,
                    gateway_registered_at=datetime.now(timezone.utc),
                )
            )
            args = dict(uid=uid, version=version, digest=digest, rev="a" * 40, hash="b" * 64)
            db.execute(
                text("""INSERT INTO lm_catalog.entity_binding VALUES
                (:uid,:hash,:rev,'io.github.example','weather',:version,'stdio',:digest)"""),
                args,
            )
            if uid != "alias":
                db.execute(
                    text("""INSERT INTO lm_catalog.visible_release VALUES
                    (:rev,'io.github.example','weather',:version,'stdio',:digest,
                     'untested',NULL,NULL,NULL,NULL)"""),
                    args,
                )
        db.execute(
            text("""UPDATE lm_catalog.visible_release SET status='verified',
            checked_at='2025-01-01T00:00:00Z', expires_at='2100-01-01T00:00:00Z',
            runtime='python-3.12', proof_ref='proof:1.0.0' WHERE version='1.0.0'""")
        )
        db.commit()
        yield TestClient(api), db
    storage.dispose()


def test_timeout_is_not_empty(hub, monkeypatch):
    client, _ = hub
    assert client.get(SEARCH.replace("weather", "nowhere")).json() == {"items": [], "total": 0}
    monkeypatch.setattr(settings, "SEARCH_BACKEND__LEXICAL", LexicalBackend.pgtrgm)
    monkeypatch.setattr(
        engine.pgtrgm_backend,
        "search",
        lambda **kw: [dict(entity_id="old", score=1, source="lexical")],
    )
    assert client.get(SEARCH + "&include_pending=false").json()["items"][0]["id"] == "old"

    def fail(**kw):
        raise TimeoutError("private query")

    monkeypatch.setattr(engine.pgtrgm_backend, "search", fail)
    response = client.get(SEARCH)
    assert response.status_code == 503
    assert response.json()["detail"] == {"error": "SearchFailed", "reason": "QueryTimeout"}


def test_only_one_version_and_rollback(hub, monkeypatch):
    client, db = hub
    plain = client.get(SEARCH)
    assert len(plain.json()["items"]) == 3
    assert "evidence" not in plain.json()["items"][0]
    assert "evidence" not in client.get("/catalog/entities/old").json()
    monkeypatch.setattr(settings, "CATALOG_EVIDENCE_ENABLED", True)
    enriched = client.get(SEARCH, headers={"If-None-Match": plain.headers["etag"]})
    assert enriched.status_code == 200 and enriched.headers["cache-control"] == "no-store"
    by_version = {r["version"]: r["evidence"] for r in enriched.json()["items"]}
    assert len(enriched.json()["items"]) == enriched.json()["total"] == 2
    assert by_version["1.0.0"]["status"] == "verified"
    assert by_version["1.0.0"]["release"]["artifact_digest"] == DIGEST
    assert by_version["2.0.0"]["status"] == "untested"
    assert client.get("/catalog/entities/old").json()["evidence"] == by_version["1.0.0"]
    assert len(client.get("/catalog").json()["items"]) == 3
    db.execute(text("UPDATE lm_catalog.visible_release SET status='untested'"))
    changed = client.get("/catalog/entities/old").json()["evidence"]
    assert changed["status"] == "untested" and changed["proof_ref"] is None
    monkeypatch.setattr(settings, "CATALOG_EVIDENCE_ENABLED", False)
    assert client.get(SEARCH).headers["etag"] == plain.headers["etag"]


@pytest.mark.parametrize(
    "statement,expected",
    [
        ("UPDATE lm_catalog.visible_release SET status='failed'", "failed"),
        ("UPDATE lm_catalog.visible_release SET expires_at='2025-02-01T00:00:00Z'", "stale"),
        (
            "UPDATE lm_catalog.visible_release SET proof_ref='https://private.invalid'",
            "unavailable",
        ),
        ("UPDATE lm_catalog.entity_binding SET publisher='copy'", "untested"),
        ("UPDATE lm_catalog.entity_binding SET revision='other'", "untested"),
        ("UPDATE lm_catalog.entity_binding SET transport='sse'", "untested"),
        ("UPDATE lm_catalog.entity_binding SET artifact_digest='different'", "untested"),
        ("UPDATE entity SET content_hash='different'", "untested"),
        (
            "INSERT INTO lm_catalog.entity_binding SELECT * FROM lm_catalog.entity_binding",
            "unavailable",
        ),
        ("DROP TABLE lm_catalog.visible_release", "unavailable"),
    ],
)
def test_no_inherited_badge(hub, monkeypatch, statement, expected):
    client, db = hub
    monkeypatch.setattr(settings, "CATALOG_EVIDENCE_ENABLED", True)
    db.execute(text(statement))
    db.expire_all()
    detail = client.get("/catalog/entities/old")
    assert detail.status_code == 200 and detail.headers["cache-control"] == "no-store"
    assert detail.json()["evidence"]["status"] == expected
    items = client.get("/catalog").json()["items"]
    assert next(row for row in items if row["id"] == "old")["evidence"]["status"] == expected
    assert client.get(SEARCH).status_code == 200


def test_configured_semantic_backend_unavailable(hub, monkeypatch):
    monkeypatch.setattr(settings, "SEARCH_BACKEND__VECTOR", VectorBackend.pgvector)
    client, _ = hub
    response = client.get(SEARCH.replace("keyword", "semantic"))
    assert response.status_code == 503
    assert response.json()["detail"]["reason"] == "BackendUnavailable"
