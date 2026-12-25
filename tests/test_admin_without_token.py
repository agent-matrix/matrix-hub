"""A server started without API_TOKEN must not offer its admin routes to everyone.

/catalog/install installs packages and clones repositories on the server; in
2026-12 production ran without a token and answered every caller.
"""
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from src.config import settings
from src.utils.security import require_api_token


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "API_TOKEN", None)
    monkeypatch.setattr(settings, "ALLOW_ANONYMOUS_ADMIN", False)
    app = FastAPI()

    @app.post("/admin", dependencies=[Depends(require_api_token)])
    def admin():
        return {"ok": True}

    return lambda ip: TestClient(app, client=(ip, 50000))


def test_remote_callers_are_refused(client):
    for ip in ("203.0.113.7", "172.17.0.1", "10.0.0.5"):
        assert client(ip).post("/admin").status_code == 503
    assert client("203.0.113.7").post("/admin", headers={"Authorization": "Bearer guess"}).status_code == 503


def test_local_calls_work_but_not_through_a_local_proxy(client):
    assert client("127.0.0.1").post("/admin").status_code == 200
    for header in ("X-Forwarded-For", "CF-Connecting-IP", "Forwarded"):
        assert client("127.0.0.1").post("/admin", headers={header: "203.0.113.7"}).status_code == 503


def test_open_access_is_an_explicit_choice(client, monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_ANONYMOUS_ADMIN", True)
    assert client("203.0.113.7").post("/admin").status_code == 200


def test_token_still_required_when_configured(client, monkeypatch):
    monkeypatch.setattr(settings, "API_TOKEN", "s" * 32)
    monkeypatch.setattr(settings, "ALLOW_ANONYMOUS_ADMIN", True)
    c = client("127.0.0.1")
    assert c.post("/admin").status_code == 401
    assert c.post("/admin", headers={"Authorization": "Bearer nope\u00e9".encode()}).status_code == 401
    assert c.post("/admin", headers={"Authorization": "Bearer " + "s" * 32}).status_code == 200


def test_every_dangerous_route_is_protected():
    from src.app import create_app

    protected = {("POST", "/catalog/install"), ("POST", "/remotes/sync"), ("GET", "/remotes"), ("POST", "/remotes"),
                 ("DELETE", "/remotes"), ("POST", "/ingest"), ("GET", "/gateways/pending"),
                 ("POST", "/gateways/pending/delete")}
    seen = set()
    for route in create_app().routes:
        for method in getattr(route, "methods", None) or ():
            if (method, route.path) in protected:
                seen.add((method, route.path))
                calls = [d.call for d in route.dependant.dependencies]
                assert require_api_token in calls, (method, route.path)
    assert seen == protected
