import os
from pathlib import Path
import subprocess
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError
import io
import json

import pytest
import yaml
from sqlalchemy.exc import DBAPIError

from scripts import check_search_readiness as readiness, search_smoke as smoke
from tests.test_search_regressions import db_session  # noqa: F401


def _index_rows():
    return [
        dict(relname=name, amname=method, columns=cols, opclasses=opclass,
             indisvalid=True, indisready=True, indislive=True, unfiltered=True,
             simple=True, indisunique=False, indnkeyatts=len(cols), indnatts=len(cols))
        for name, (method, cols, opclass) in readiness.REQUIRED_INDEXES.items()
    ]


def test_index_contract():
    rows = _index_rows()
    assert readiness.index_issues(rows) == []
    assert readiness.index_issues(rows[:-1]) == ["ix_entity_type_created_at: missing"]
    rows[0]["indisvalid"] = False
    rows[1]["opclasses"] = ["text_ops"]
    rows[2]["columns"] = ["summary"]
    rows[3]["unfiltered"] = False
    assert len(readiness.index_issues(rows)) == 4


def test_preflight_missing_database_fails_closed(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert readiness.main() == 2


def test_preflight_unavailable_database_fails_closed(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://fixture@127.0.0.1:1/fixture")
    assert readiness.main() == 2


@pytest.mark.parametrize("event,tag,expected_rc", [
    ("workflow_dispatch", "latest", 1),
    ("workflow_dispatch", "", 1),
    ("workflow_dispatch", "sha-0000000", 1),
    ("workflow_dispatch", "sha-abcdef0", 0),
    ("workflow_run", "", 0),
])
def test_tag_gate(tmp_path, event, tag, expected_rc):
    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/deploy.yml").read_text()
    )
    step = next(s for s in workflow["jobs"]["deploy"]["steps"] if s.get("id") == "tag")
    out = tmp_path / "out"
    result = subprocess.run(["bash", "-c", step["run"]], env={
        "PATH": os.environ["PATH"], "EXPECTED_REVISION": "abcdef0" + "1" * 33,
        "GITHUB_EVENT_NAME": event, "REQUESTED_TAG": tag, "GITHUB_OUTPUT": str(out),
        "DOCKER_IMAGE": "fixture",
    }, capture_output=True, text=True)
    assert result.returncode == expected_rc
    if not expected_rc:
        assert "TAG=sha-abcdef0" in out.read_text()
    else:
        assert not out.exists()


class Response(io.BytesIO):
    def __init__(self, body, status=200, cors="*"):
        super().__init__(json.dumps(body).encode())
        self.status = status
        self.headers = {"Access-Control-Allow-Origin": cors}


@pytest.mark.parametrize("fault", [None, "old_version", "http500", "false_zero",
                                    "wrong_type", "missing_cors", "invalid_json"])
def test_search_canaries(fault, monkeypatch):
    revision = "a" * 40
    class Opener:
        def open(self, request, timeout):
            url = urlsplit(request.full_url)
            if url.path == "/version":
                return Response({"build_commit": "b" * 40 if fault == "old_version" else revision})
            q = parse_qs(url.query)["q"][0]
            if q == "watsonx" and fault == "http500":
                raise HTTPError(request.full_url, 500, "fixture", {}, None)
            if q == "watsonx" and fault == "invalid_json":
                r = Response({})
                r.seek(0)
                r.write(b"not-json")
                r.seek(0)
                return r
            if q == "github" and fault != "false_zero":
                return Response({"total": 1, "items": [{"id": "test",
                    "type": "agent" if fault == "wrong_type" else "mcp_server"}]},
                    cors=None if fault == "missing_cors" else "*")
            return Response({"total": 0, "items": []})
    monkeypatch.setattr(smoke, "build_opener", lambda *a: Opener())
    assert smoke.run("https://api.example.test", expected_revision=revision) == int(fault is not None)


def test_no_public_tls_bypass():
    with pytest.raises(ValueError):
        smoke.run("https://example.test", insecure_loopback=True)


def test_version_and_sqlstate_errors(client, db_session, monkeypatch):
    from src.services.search import engine

    monkeypatch.setenv("MATRIX_BUILD_COMMIT", "a" * 40)
    r = client.get("/version")
    assert r.json() == {"build_commit": "a" * 40}
    assert r.headers["cache-control"] == "no-store"
    monkeypatch.setenv("MATRIX_BUILD_COMMIT", "not-a-commit")
    assert client.get("/version").json() == {"build_commit": "unknown"}

    for state, reason in [("57014", "QueryTimeout"), ("42703", "SchemaNotReady")]:
        def boom(*args, **kwargs):
            err = RuntimeError("sensitive query placeholder")
            err.sqlstate = state
            raise DBAPIError("PRIVATE_SQL", {}, err)
        monkeypatch.setattr(engine, "run_keyword", boom)
        r = client.get("/catalog/search", params={"q": "watsonx", "mode": "keyword"},
                       headers={"Origin": "https://www.matrixhub.io"})
        assert r.status_code == 503
        assert r.json()["error"] == {"error": "SearchFailed", "reason": reason}
        assert r.json()["request_id"]
        assert r.headers["access-control-allow-origin"] == "*"
        assert "PRIVATE_SQL" not in r.text
