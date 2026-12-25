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


@pytest.mark.parametrize(("event", "ref", "hub", "expected_rc", "published"), [
    ("workflow_dispatch", "master", 200, 0, "true"),
    ("workflow_dispatch", "master", 404, 0, "false"),   # is built first
    ("workflow_dispatch", "master", 503, 1, None),
    ("workflow_dispatch", "ultimate", 200, 1, None),     # only master is deployed
    ("workflow_run", "master", 200, 0, "true"),
    ("workflow_run", "master", 404, 1, None),            # a release must have published it
])
def test_image_is_always_the_deployed_commit(tmp_path, event, ref, hub, expected_rc, published):
    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/deploy.yml").read_text()
    )
    step = next(s for s in workflow["jobs"]["image"]["steps"] if s.get("id") == "tag")
    out = tmp_path / "out"
    curl = tmp_path / "curl"
    curl.write_text(f'#!/bin/bash\necho "$*" > {tmp_path}/url\nprintf {hub}\n')
    curl.chmod(0o755)
    result = subprocess.run(["bash", "-c", step["run"]], env={
        "PATH": f"{tmp_path}:{os.environ['PATH']}", "EXPECTED_REVISION": "abcdef0" + "1" * 33,
        "GITHUB_EVENT_NAME": event, "GITHUB_REF": f"refs/heads/{ref}", "DEFAULT_REF": "refs/heads/master",
        "GITHUB_OUTPUT": str(out), "DOCKER_IMAGE": "fixture/hub",
    }, capture_output=True, text=True)
    assert result.returncode == expected_rc, result.stdout
    if expected_rc:
        assert not out.exists()
    else:
        assert out.read_text().splitlines() == [
            "TAG=sha-abcdef0", "REVISION=abcdef0" + "1" * 33, f"PUBLISHED={published}"]
        assert "/fixture/hub/tags/sha-abcdef0" in (tmp_path / "url").read_text()


def test_deploy_form_asks_for_nothing_required():
    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/deploy.yml").read_text()
    )
    inputs = workflow[True]["workflow_dispatch"]["inputs"]  # YAML reads "on" as True
    assert list(inputs) == ["allow_gateway_migration"]
    assert not inputs["allow_gateway_migration"]["required"]
    assert workflow["jobs"]["build"]["uses"] == "./.github/workflows/dockerhub.yml"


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


def test_canary_names_itself_and_retries_server_errors_only(monkeypatch):
    """Cloudflare rejects urllib's default agent; a cold first search may time out."""
    monkeypatch.setattr(smoke, "RETRY_PAUSE", 0)

    def serve(failures, status):
        calls = {}

        class Opener:
            def open(self, request, timeout):
                assert request.get_header("User-agent") == smoke.USER_AGENT
                q = parse_qs(urlsplit(request.full_url).query)["q"][0]
                calls[q] = calls.get(q, 0) + 1
                if q == "watsonx" and calls[q] <= failures:
                    raise HTTPError(request.full_url, status, "fixture", {}, None)
                hit = [{"id": "x", "type": "mcp_server"}] if q == "github" else []
                return Response({"total": len(hit), "items": hit})
        monkeypatch.setattr(smoke, "build_opener", lambda *a: Opener())
        return smoke.run("https://api.example.test"), calls["watsonx"]

    probes = 3  # watsonx is searched for one type, for "any" and without a type
    assert serve(1, 503) == (0, probes + 1)
    assert serve(99, 503) == (1, probes * smoke.ATTEMPTS)
    assert serve(1, 403) == (1, probes)


@pytest.mark.parametrize("html,expected", [("<h1>IBM watsonx</h1>", 0), ("<b>Search unavailable</b>", 1)])
def test_website_page_is_checked_not_only_its_status(monkeypatch, html, expected):
    class Opener:
        def open(self, request, timeout):
            url = urlsplit(request.full_url)
            if url.path == "/":
                r = Response({})
                r.seek(0)
                r.truncate()
                r.write(html.encode())
                r.seek(0)
                return r
            hit = [{"id": "x", "type": "mcp_server"}] if parse_qs(url.query)["q"][0] == "github" else []
            return Response({"total": len(hit), "items": hit})
    monkeypatch.setattr(smoke, "build_opener", lambda *a: Opener())
    assert smoke.run("https://www.example.test", proxy=True) == expected


def test_gateway_must_not_change_the_shared_database():
    from scripts.check_gateway_compat import verdict

    known = {"a", "b", "c"}
    assert verdict([], {"c"}, known, False) is None              # new database
    assert verdict(["c"], {"c"}, known, False) is None
    assert "migrate" in verdict(["b"], {"c"}, known, False)
    assert verdict(["b"], {"c"}, known, True) is None
    assert "unknown" in verdict(["z"], {"c"}, known, True)       # after a rollback


def test_gateway_waits_instead_of_restarting_for_ever(tmp_path):
    """The generated start script, with a stand-in for the check and the gateway."""
    import subprocess
    import textwrap
    text = (Path(__file__).resolve().parents[1] / ".github/workflows/deploy.yml").read_text()
    a = text.index("<<'EOF_GW'\n") + len("<<'EOF_GW'\n")
    script = textwrap.dedent(text[a:text.index("EOF_GW", a)].rstrip(" "))
    (tmp_path / "venv").mkdir()
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / ".venv/bin/activate").write_text("")
    check = tmp_path / "check.py"
    check.write_text("")
    script = script.replace("/app/scripts/check_gateway_compat.py", str(check)).replace("/app/mcpgateway", str(tmp_path))
    for code, expected in ((3, "SLEEP infinity"), (0, "GATEWAY"), (2, "GATEWAY")):
        for name, body in {"python": f'case "$1" in *check.py) exit {code};; esac',
                           "sleep": 'echo "SLEEP $*"', "mcpgateway": "echo GATEWAY"}.items():
            f = tmp_path / name
            f.write_text("#!/bin/bash\n" + body + "\n")
            f.chmod(0o755)
        out = subprocess.run(["bash", "-c", script], env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
                             capture_output=True, text=True, timeout=20)
        assert out.returncode == 0 and expected in out.stdout, (code, out)


def test_gateway_comes_from_one_immutable_image():
    import re
    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "Dockerfile").read_text()
    assert re.search(r"^ARG GATEWAY_IMAGE=\S+@sha256:[0-9a-f]{64}$", dockerfile, re.M)
    assert "COPY --from=gateway /app/mcpgateway /app/mcpgateway" in dockerfile
    assert "mcp-context-forge.git" not in dockerfile


def test_an_answer_just_inside_the_time_limit_is_not_a_pass(monkeypatch):
    monkeypatch.setattr(smoke, "RETRY_PAUSE", 0)
    monkeypatch.setattr(smoke, "MAX_SECONDS", -1)

    class Opener:
        def open(self, request, timeout):
            hit = [{"id": "x", "type": "mcp_server"}] if parse_qs(urlsplit(request.full_url).query)["q"][0] == "github" else []
            return Response({"total": len(hit), "items": hit})
    monkeypatch.setattr(smoke, "build_opener", lambda *a: Opener())
    assert smoke.run("https://api.example.test") == 1


def test_deploy_checks_before_it_changes_anything():
    text = (Path(__file__).resolve().parents[1] / ".github/workflows/deploy.yml").read_text()
    order = ["Pulling and verifying", "Checking the bundled gateway", "Migrating the database",
             "Stopping canonical", "Errors in the running Hub's log",
             'docker stop "$ORIGINAL_ID"', "Search canaries (external API)",
             "MCP gateway on :4444", "DEPLOYED=1"]
    at = [text.rindex(o) for o in order]
    assert at == sorted(at)


def test_version_check_retries_an_edge_error_but_not_a_missing_page(monkeypatch):
    monkeypatch.setattr(smoke, "RETRY_PAUSE", 0)

    def serve(status, failures):
        calls = []

        class Opener:
            def open(self, request, timeout):
                url = urlsplit(request.full_url)
                if url.path == "/version":
                    calls.append(1)
                    if len(calls) <= failures:
                        raise HTTPError(request.full_url, status, "fixture", {}, None)
                    return Response({"build_commit": "a" * 40})
                hit = [{"id": "x", "type": "mcp_server"}] if parse_qs(url.query)["q"][0] == "github" else []
                return Response({"total": len(hit), "items": hit})
        monkeypatch.setattr(smoke, "build_opener", lambda *a: Opener())
        return smoke.run("https://api.example.test", expected_revision="a" * 40), len(calls)

    assert serve(502, 1) == (0, 2)
    assert serve(404, 9) == (1, 1)


def test_any_and_missing_type_are_probed():
    assert {t for q, t, *_ in smoke.CASES if q == "watsonx"} == {"mcp_server", "any", None}
    case = ("watsonx", None, False, False)
    assert smoke.validate({"total": 1, "items": [{"id": "x", "type": "tool"}]}, case) is None
    assert smoke.validate({"total": 1, "items": [{"id": "x", "type": "other"}]}, case)


def test_deploy_never_prints_container_log_lines():
    text = (Path(__file__).resolve().parents[1] / ".github/workflows/deploy.yml").read_text()
    assert text.count("docker logs ") == 1  # only in log_kinds, which filters it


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
