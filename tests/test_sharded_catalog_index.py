"""Both catalog readers follow the sharded index format.

agent-matrix/catalog splits index.json into a header plus
index/<type>-<hex>.json shards ("matrixhub-catalog-index/2") because the
single file outgrew GitHub's 100 MB limit. The DB populator and the Hub's
own ingest must read both that format and the old single-file one.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _populator():
    spec = importlib.util.spec_from_file_location("populator", ROOT / "scripts" / "populate_aiven_from_catalog.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _rows(t, n):
    folder = {"mcp_server": "servers", "tool": "tools", "agent": "agents"}[t]
    return [{"id": f"{t}.e{i}", "type": t, "name": f"e{i}", "version": "1.0.0", "status": "active",
             "manifest_path": f"{folder}/g/e{i}/manifest.json"} for i in range(n)]


def write_sharded(root: Path, rows: list[dict]) -> None:
    (root / "index").mkdir(parents=True, exist_ok=True)
    shards = []
    by_type: dict[str, list] = {}
    for r in rows:
        by_type.setdefault(r["type"], []).append(r)
    for t, rs in sorted(by_type.items()):
        body = json.dumps({"format": "matrixhub-catalog-index/2", "type": t, "shard": "0", "items": rs,
                           "manifests": [r["manifest_path"] for r in rs]}).encode()
        rel = f"index/{t}-0.json"
        (root / rel).write_bytes(body)
        shards.append({"path": rel, "type": t, "items": len(rs), "manifests": len(rs),
                       "sha256": hashlib.sha256(body).hexdigest()})
    header = {"format": "matrixhub-catalog-index/2", "generated_at": "2026-12-18T00:00:00+00:00",
              "counts": {"active_manifests": len(rows), "total_items": len(rows)}, "shards": shards}
    (root / "index.json").write_text(json.dumps(header))


@pytest.fixture
def served(tmp_path):
    handler = partial(SimpleHTTPRequestHandler, directory=str(tmp_path))
    handler.log_message = lambda *a, **k: None
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield tmp_path, f"http://127.0.0.1:{srv.server_address[1]}/catalog/main/index.json"
    srv.shutdown()


def _site(tmp_path):
    root = tmp_path / "catalog" / "main"
    root.mkdir(parents=True)
    return root


ROWS = _rows("mcp_server", 3) + _rows("tool", 2) + _rows("agent", 1)


def test_populator_reads_sharded_index(served):
    tmp, url = served
    write_sharded(_site(tmp), ROWS)
    idx = _populator().load_catalog_index(url, timeout=5)
    assert len(idx["items"]) == 6 and len(idx["manifests"]) == 6
    assert idx["counts"]["active_manifests"] == 6
    assert "shards" not in idx


def test_populator_still_reads_single_file_index(served):
    tmp, url = served
    root = _site(tmp)
    (root / "index.json").write_text(json.dumps({"items": ROWS, "manifests": [], "counts": {}}))
    assert len(_populator().load_catalog_index(url, timeout=5)["items"]) == 6


def test_populator_refuses_mixed_commit_shards(served, monkeypatch):
    tmp, url = served
    root = _site(tmp)
    write_sharded(root, ROWS)
    (root / "index" / "tool-0.json").write_text('{"items": [], "manifests": []}')   # stale CDN copy
    pop = _populator()
    monkeypatch.setattr(pop.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="inconsistent"):
        pop.load_catalog_index(url, timeout=5, retries=2)


def test_hub_ingest_expands_shards_to_manifest_urls(served):
    from src.services import ingest
    tmp, url = served
    write_sharded(_site(tmp), ROWS)
    index = ingest._expand_shards(ingest._fetch_json(url), url)
    urls = ingest._extract_manifest_urls(index, base=url)
    assert len(urls) == 6
    assert urls[0].startswith(url.rsplit("/", 1)[0] + "/")
    assert ingest._expand_shards({"manifests": ["a.json"]}, url) == {"manifests": ["a.json"]}
