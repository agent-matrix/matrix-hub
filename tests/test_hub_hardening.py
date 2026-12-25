"""Behaviour that failed, or was open, in production in December 2026."""
import logging

import pytest
from fastapi.testclient import TestClient

from src.app import app
from src.config import settings
from src.services import ingest


@pytest.fixture()
def client():
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def test_registering_a_server_needs_the_token(client, monkeypatch):
    monkeypatch.setattr(settings, "API_TOKEN", "t" * 32)
    assert client.post("/registry/mcp", json={"url": "https://x.example/mcp"}).status_code == 401


def test_application_logs_survive_the_migrations(client):
    for name in ("app", "route.catalog", "db"):
        assert not logging.getLogger(name).disabled


def test_search_errors_do_not_show_the_exception_text(client, monkeypatch):
    from src.routes import catalog

    def fail(*a, **k):
        raise ValueError("secret host=1.2.3.4")

    monkeypatch.setattr(catalog, "_search_catalog_impl", fail)
    r = client.get("/catalog/search", params={"q": "x"})
    assert r.status_code == 500 and "1.2.3.4" not in r.text and "ValueError" in r.text


def test_health_is_503_when_the_database_fails(client):
    from src.db import get_db

    class Broken:
        def execute(self, *a, **k):
            raise RuntimeError("down")

    app.dependency_overrides[get_db] = lambda: Broken()
    try:
        assert client.get("/health").status_code == 200
        r = client.get("/health", params={"check_db": "true"})
        assert r.status_code == 503 and r.json()["db"] == "error"
    finally:
        app.dependency_overrides.pop(get_db)


def test_ingest_refuses_a_remote_too_large_for_the_web_process(monkeypatch):
    urls = [f"https://x.example/{i}.json" for i in range(6)]
    monkeypatch.setattr(ingest, "_fetch_json", lambda url: {"manifests": urls})
    monkeypatch.setattr(ingest, "_prefetch_manifests", lambda *a: pytest.fail("downloaded"))
    monkeypatch.setattr(settings, "INGEST_MAX_MANIFESTS", 5)
    with pytest.raises(ValueError, match="INGEST_MAX_MANIFESTS"):
        ingest._ingest_remote("https://x.example/index.json", db=None, do_embed=False)
