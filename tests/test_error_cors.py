"""Unhandled errors must still carry CORS headers.

Without them a browser reports "TypeError: Failed to fetch" instead of the
HTTP 500, which hid a database timeout on matrixhub.io (2026-12-21).
"""
from fastapi.testclient import TestClient

from src.app import create_app


def _client():
    app = create_app()

    @app.get("/__boom")
    def boom():
        raise RuntimeError("simulated database timeout")

    return TestClient(app, raise_server_exceptions=False)


def test_unhandled_error_is_json_500_with_cors():
    c = _client()
    r = c.get("/__boom", headers={"Origin": "https://www.matrixhub.io"})
    assert r.status_code == 500
    body = r.json()
    assert body["error"] == "Internal Server Error"
    assert body["request_id"]
    assert r.headers.get("access-control-allow-origin") in ("*", "https://www.matrixhub.io")


def test_normal_responses_unchanged():
    c = _client()
    r = c.get("/", headers={"Origin": "https://www.matrixhub.io"})
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") in ("*", "https://www.matrixhub.io")
