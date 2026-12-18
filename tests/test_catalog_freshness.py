"""End-to-end freshness tests on SQLite: ingest -> DB -> /catalog endpoints.

Scenario (in order): first import, unchanged re-import, a new version of an
existing server on a second transport plus one genuinely new server and one
content change, then a failed and a partial import. Only the new server may
move "recently added"; failed or partial imports keep last_synced_at.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from src import db as dbmod
from src.services import ingest, sync_state

REMOTE = "https://raw.githubusercontent.com/agent-matrix/catalog/main/index.json"
BASE = REMOTE.rsplit("/", 1)[0] + "/"
T = {n: datetime(2026, 12, n, 12, 0, tzinfo=timezone.utc) for n in range(1, 6)}


def manifest(mid, mtype, version, name, **extra):
    m = {"id": mid, "type": mtype, "version": version, "name": name,
         "summary": f"{name} summary", "harvest": {"last_seen_at": "changes every run"}}
    m.update(extra)
    return m


NOTES = "io.github.acme/notes"
V1 = {
    "servers/notes-1/manifest.json": manifest("mcp.io-github-acme-notes.stdio.aaaaaaaaaa", "mcp_server", "1.0.0", NOTES),
    "tools/notes-1/manifest.json": manifest("tool.io-github-acme-notes.bbbbbbbbbb", "tool", "1.0.0", NOTES),
    "agents/notes-1/manifest.json": manifest("agent.io-github-acme-notes.cccccccccc", "agent", "1.0.0", NOTES),
    "servers/wiki-1/manifest.json": manifest("mcp.io-github-acme-wiki.stdio.dddddddddd", "mcp_server", "1.0.0", "io.github.acme/wiki"),
}
V2 = dict(V1)
V2.update({
    # new version, and the same version over a second transport
    "servers/notes-2/manifest.json": manifest("mcp.io-github-acme-notes.stdio.eeeeeeeeee", "mcp_server", "1.1.0", NOTES),
    "servers/notes-2-sse/manifest.json": manifest("mcp.io-github-acme-notes.sse.ffffffffff", "mcp_server", "1.1.0", NOTES),
    # genuinely new
    "servers/cal-1/manifest.json": manifest("mcp.io-github-acme-cal.stdio.1111111111", "mcp_server", "0.1.0", "io.github.acme/cal"),
    # content change of an existing row (same id and version)
    "servers/wiki-1/manifest.json": dict(V1["servers/wiki-1/manifest.json"], description="now with search"),
})


class Catalog:
    def __init__(self):
        self.files, self.generated, self.broken, self.down = {}, None, set(), False

    def publish(self, files, generated):
        self.files, self.generated, self.broken, self.down = dict(files), generated, set(), False

    def fetch_json(self, url):
        if self.down:
            raise RuntimeError("index unreachable")
        assert url == REMOTE
        return {"generated_at": self.generated, "manifests": sorted(self.files)}

    def fetch_text(self, url):
        path = url[len(BASE):]
        if path in self.broken:
            raise RuntimeError("404")
        return json.dumps(self.files[path])


@pytest.fixture
def env(monkeypatch):
    dbmod.init_db()
    with dbmod.session_scope() as s:
        for table in ("embedding_chunk", "mcp_endpoint", "entity", "catalog_sync_state"):
            s.execute(dbmod.text(f"DELETE FROM {table}"))
    cat = Catalog()
    clock = {"now": T[1]}
    monkeypatch.setattr(ingest, "_fetch_json", cat.fetch_json)
    monkeypatch.setattr(ingest, "_fetch_text", cat.fetch_text)
    monkeypatch.setattr(ingest, "_maybe_validate", lambda m, source: m)
    monkeypatch.setattr(ingest, "_chunk_and_embed", lambda **kw: 0)
    monkeypatch.setattr(dbmod, "_now", lambda: clock["now"])
    monkeypatch.setattr(sync_state, "_now", lambda: clock["now"])
    from src.app import app

    return cat, clock, TestClient(app)


def run_import(clock, when):
    clock["now"] = when
    s = dbmod.SessionLocal()
    try:
        return ingest.ingest_index(s, REMOTE)
    finally:
        s.close()


def recent(client, **params):
    r = client.get("/catalog/recent", params=params)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    return r.json()


def day(value):
    return int(value[8:10]) if value else None


def test_recently_added_follows_first_seen_not_reimports(env):
    cat, clock, client = env
    cat.publish(V1, "2026-12-01T00:00:00+00:00")
    assert run_import(clock, T[1]).errors == 0
    first = recent(client)
    assert {i["type"] for i in first["items"]} == {"mcp_server", "tool", "agent"}
    assert day(first["last_synced_at"]) == 1

    # Unchanged re-import: same list, same first_seen, sync time advances.
    run_import(clock, T[2])
    again = recent(client)
    assert [(i["entity_key"], i["first_seen_at"]) for i in again["items"]] == \
        [(i["entity_key"], i["first_seen_at"]) for i in first["items"]]
    assert day(again["last_synced_at"]) == 2

    # New version + second transport + new server + content change.
    cat.publish(V2, "2026-12-03T00:00:00+00:00")
    run_import(clock, T[3])
    items = recent(client, types="mcp_server")["items"]
    keys = [i["entity_key"] for i in items]
    assert keys[0] == "mcp_server:mcp.io-github-acme-cal"          # only the new entity moved up
    assert day(items[0]["first_seen_at"]) == 3
    assert keys.count("mcp_server:mcp.io-github-acme-notes") == 1   # versions/transports collapse
    notes = items[keys.index("mcp_server:mcp.io-github-acme-notes")]
    assert day(notes["first_seen_at"]) == 1
    assert notes["version"] == "1.1.0"
    wiki = items[keys.index("mcp_server:mcp.io-github-acme-wiki")]
    assert (day(wiki["first_seen_at"]), day(wiki["content_updated_at"])) == (1, 3)

    # All types, one row per logical entity, stable tie-break, limit honoured.
    allk = [i["entity_key"] for i in recent(client, limit=3)["items"]]
    assert allk == ["mcp_server:mcp.io-github-acme-cal", "agent:agent.io-github-acme-notes",
                    "mcp_server:mcp.io-github-acme-notes"]


def test_failed_or_partial_import_keeps_last_success(env):
    cat, clock, client = env
    cat.publish(V1, "2026-12-01T00:00:00+00:00")
    run_import(clock, T[1])

    cat.down = True
    with pytest.raises(RuntimeError):
        run_import(clock, T[2])
    status = client.get("/catalog/sync-status").json()
    assert day(status["last_synced_at"]) == 1
    assert day(status["last_attempt_at"]) == 2
    assert status["sources"][0]["last_status"] == "failed"
    assert "last_error" not in status["sources"][0]

    cat.publish(V2, "2026-12-03T00:00:00+00:00")
    cat.broken = {"servers/cal-1/manifest.json"}
    assert run_import(clock, T[3]).errors == 1
    status = client.get("/catalog/sync-status").json()
    assert (day(status["last_synced_at"]), status["sources"][0]["last_status"]) == (1, "partial")
    assert status["sources"][0]["index_generated_at"] == "2026-12-01T00:00:00+00:00"
    assert day(client.get("/catalog", params={"limit": 1}).json()["last_synced_at"]) == 1

    cat.broken = set()
    run_import(clock, T[4])
    status = client.get("/catalog/sync-status").json()
    assert (day(status["last_synced_at"]), status["sources"][0]["last_status"]) == (4, "ok")


def test_rows_from_write_apis_stay_out_of_recent_by_default(env):
    cat, clock, client = env
    cat.publish(V1, "2026-12-01T00:00:00+00:00")
    run_import(clock, T[1])
    clock["now"] = T[5]
    with dbmod.session_scope() as s:
        dbmod.save_entity(manifest("tool.probe", "tool", "0.0.1", "probe"), s, derive_tools=False)
    assert "tool:tool.probe" not in [i["entity_key"] for i in recent(client)["items"]]
    assert recent(client, origin="any")["items"][0]["entity_key"] == "tool:tool.probe"


def test_catalog_pages_are_stable_when_timestamps_tie(env):
    cat, clock, client = env
    files = {f"servers/s{i}/manifest.json": manifest(f"mcp.io-x-s{i}.stdio.{i:010x}", "mcp_server", "1.0.0", f"s{i}")
             for i in range(7)}
    cat.publish(files, "g")
    run_import(clock, T[1])
    with dbmod.session_scope() as s:  # one import batch => identical created_at
        s.execute(dbmod.text("UPDATE entity SET created_at = '2026-12-01 12:00:00'"))
    for sort in ("created_at", "first_seen", "updated_at", "quality", "name"):
        seen = []
        for offset in range(0, 7, 2):
            r = client.get("/catalog", params={"limit": 2, "offset": offset, "sort": sort})
            assert r.headers["cache-control"] == "no-store"
            seen += [i["id"] for i in r.json()["items"]]
        assert len(seen) == len(set(seen)) == 7, sort
    body = client.get("/catalog", params={"sort": "updated_at", "limit": 1}).json()
    assert body["sort"] == "updated_at" and "first_seen_at" in body["items"][0]
