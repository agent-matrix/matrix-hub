"""Postgres tests for migration b7e3d1f04a6c and scripts/populate_aiven_from_catalog.py.

Production writes `entity` with the populator (psycopg, Postgres-only SQL),
so these run against a throwaway local Postgres from the optional
`pgserver` package and are skipped without it:

    pip install pgserver && pytest tests/test_populator_postgres.py
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

pgserver = pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    srv = pgserver.get_server(str(tmp_path_factory.mktemp("pg")), cleanup_mode="stop")
    yield srv.get_uri()


def _migrate(uri, revision, monkeypatch):
    from alembic import command
    from alembic.config import Config

    from src.config import settings

    monkeypatch.setattr(settings, "DATABASE_URL", uri.replace("postgresql://", "postgresql+psycopg://", 1))
    command.upgrade(Config(str(ROOT / "alembic.ini")), revision)


def _legacy_schema(uri, monkeypatch):
    """Schema as of 9c4a1f7b3d2e. pgserver ships without pg_trgm, and that
    revision only adds trigram search indexes, so it is stamped, not run."""
    from alembic import command
    from alembic.config import Config

    _q(uri, "DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    _migrate(uri, "4b8f2c5d9e1a", monkeypatch)
    command.stamp(Config(str(ROOT / "alembic.ini")), "9c4a1f7b3d2e")


def _q(uri, sql, *args):
    with psycopg.connect(uri) as c, c.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall() if cur.description else None


ROWS = [  # uid, type, created_at, source_url
    ("mcp.io-github-a-notes.stdio.aaaaaaaaaa@1.0.0", "mcp_server", "2026-07-01", None),
    ("mcp.io-github-a-notes.sse.bbbbbbbbbb@1.1.0", "mcp_server", "2026-07-27", None),
    ("tool:tool.probe@0.0.1", "tool", "2026-12-02", None),
    ("mcp_server:hello@0.1.0", "mcp_server", "2026-08-01",
     "https://raw.githubusercontent.com/agent-matrix/catalog/main/servers/hello/manifest.json"),
]


def _legacy_rows(uri):
    for uid, typ, created, src in ROWS:
        _q(uri, "INSERT INTO entity (uid, type, name, version, tenant_id, quality_score, created_at, source_url)"
                " VALUES (%s, %s, 'n', '1', 'public', 0, %s, %s)", uid, typ, created, src)


def _freshness(uri):
    return {r[0]: r[1:] for r in _q(uri, "SELECT uid, entity_key, first_seen_at::date::text, origin FROM entity")}


def test_backfill_fills_existing_rows_in_batches(pg, monkeypatch, tmp_path):
    _legacy_schema(pg, monkeypatch)
    _legacy_rows(pg)
    _migrate(pg, "head", monkeypatch)
    _migrate(pg, "head", monkeypatch)  # no-op second time
    assert set(_freshness(pg).values()) == {(None, None, None)}  # the migration rewrites no row
    mod = _populator(monkeypatch, pg, tmp_path)
    db = mod.Database(pg)
    assert mod.backfill_freshness(db, batch=1, vacuum_every=1) == (4, True)
    assert mod.backfill_freshness(db) == (0, True)
    db.close()
    got = _freshness(pg)
    assert got["mcp.io-github-a-notes.sse.bbbbbbbbbb@1.1.0"] == ("mcp_server:mcp.io-github-a-notes", "2026-07-01", "catalog")
    assert got["tool:tool.probe@0.0.1"] == ("tool:tool.probe", "2026-12-02", None)
    assert got["mcp_server:hello@0.1.0"][2] == "catalog"
    for uid, typ, _, _ in ROWS:  # same rules as the Python version
        assert got[uid][0] == mod.entity_key(typ, uid)


def test_backfill_continues_after_the_growth_limit_and_a_lost_connection(pg, monkeypatch, tmp_path):
    _legacy_schema(pg, monkeypatch)
    _legacy_rows(pg)
    _migrate(pg, "head", monkeypatch)
    mod = _populator(monkeypatch, pg, tmp_path)
    monkeypatch.setattr(mod, "BACKFILL_MAX_GROWTH_MB", -1)
    db = mod.Database(pg)
    assert mod.backfill_freshness(db, batch=2, vacuum_every=1) == (2, False)
    monkeypatch.setattr(mod, "BACKFILL_MAX_GROWTH_MB", 250)
    monkeypatch.setattr(mod, "RECONNECT_WAIT_S", 0)
    run, lost = db.run, []

    def run_and_drop_once(work):
        if work.__name__ == "one_batch" and not lost:
            lost.append(1)
            _q(pg, "SELECT pg_terminate_backend(%s)", db.conn.info.backend_pid)
        return run(work)

    monkeypatch.setattr(db, "run", run_and_drop_once)
    assert mod.backfill_freshness(db, batch=1) == (2, True) and lost
    db.close()
    assert _freshness(pg)["mcp.io-github-a-notes.sse.bbbbbbbbbb@1.1.0"][1] == "2026-07-01"


def test_the_gateways_alembic_version_is_neither_read_nor_changed(pg, monkeypatch):
    _legacy_schema(pg, monkeypatch)
    # Shared database: the gateway owns alembic_version, the Hub has no table yet.
    _q(pg, "DROP TABLE alembic_version_hub")
    _q(pg, "CREATE TABLE alembic_version (version_num varchar(32) PRIMARY KEY)")
    _q(pg, "INSERT INTO alembic_version VALUES ('w7x8y9z0a1b2')")
    _migrate(pg, "4b8f2c5d9e1a", monkeypatch)  # adopts the schema; the next one needs pg_trgm
    assert _q(pg, "SELECT version_num FROM alembic_version_hub") == [("4b8f2c5d9e1a",)]
    assert _q(pg, "SELECT version_num FROM alembic_version") == [("w7x8y9z0a1b2",)]


def _write_catalog(root: Path, files: dict, generated: str):
    for path, body in files.items():
        p = root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(body))
    items = [{"id": b["id"], "type": b["type"], "version": b["version"], "name": b["name"],
              "status": "active", "manifest_path": path} for path, b in files.items()]
    (root / "index.json").write_text(json.dumps({"generated_at": generated, "items": items}))


def _populator(monkeypatch, pg, root: Path):
    monkeypatch.setenv("AIVEN_URL", pg)
    monkeypatch.setenv("CATALOG_INDEX_URL", (root / "index.json").as_uri())
    monkeypatch.setenv("CATALOG_RAW_BASE", root.as_uri() + "/")
    monkeypatch.setenv("WORKERS", "2")
    monkeypatch.setenv("QUIET", "1")
    spec = importlib.util.spec_from_file_location("populator", ROOT / "scripts/populate_aiven_from_catalog.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # reads the environment at import
    return mod


def _run_populator(monkeypatch, pg, root: Path) -> int:
    return _populator(monkeypatch, pg, root).main()


def m(mid, version, **extra):
    return dict({"id": mid, "type": "mcp_server", "version": version, "name": "io.github.a/notes",
                 "harvest": {"last_seen_at": version}}, **extra)


def test_populator_first_seen_content_changes_and_sync_state(pg, monkeypatch, tmp_path):
    _legacy_schema(pg, monkeypatch)
    _migrate(pg, "head", monkeypatch)
    v1 = {"servers/n1/manifest.json": m("mcp.io-github-a-notes.stdio.aaaaaaaaaa", "1.0.0"),
          "servers/w1/manifest.json": dict(m("mcp.io-github-a-wiki.stdio.cccccccccc", "1.0.0"), name="wiki")}
    _write_catalog(tmp_path, v1, "g1")
    assert _run_populator(monkeypatch, pg, tmp_path) == 0
    first = dict(_q(pg, "SELECT uid, first_seen_at FROM entity"))
    state1 = _q(pg, "SELECT last_status, last_success_at, index_generated_at FROM catalog_sync_state")[0]
    assert state1[0] == "ok" and state1[2] == "g1"

    v2 = dict(v1)
    v2["servers/n2/manifest.json"] = m("mcp.io-github-a-notes.sse.bbbbbbbbbb", "1.1.0")
    v2["servers/w1/manifest.json"] = dict(v1["servers/w1/manifest.json"], description="changed")
    _write_catalog(tmp_path, v2, "g2")
    assert _run_populator(monkeypatch, pg, tmp_path) == 0
    rows = {r[0]: r[1:] for r in _q(pg, "SELECT uid, first_seen_at, content_updated_at, created_at, origin FROM entity")}
    new_version = rows["mcp.io-github-a-notes.sse.bbbbbbbbbb@1.1.0"]
    assert new_version[0] == first["mcp.io-github-a-notes.stdio.aaaaaaaaaa@1.0.0"]  # inherits first-seen
    # columns: first_seen_at, content_updated_at, created_at, origin
    assert new_version[2] > new_version[0] and new_version[2] == new_version[1]
    wiki, notes = rows["mcp.io-github-a-wiki.stdio.cccccccccc@1.0.0"], rows["mcp.io-github-a-notes.stdio.aaaaaaaaaa@1.0.0"]
    assert wiki[0] == first["mcp.io-github-a-wiki.stdio.cccccccccc@1.0.0"] and wiki[1] > wiki[0]  # content change
    assert notes[1] == notes[0]                                    # harvest-only change: no bump
    assert {r[3] for r in rows.values()} == {"catalog"}

    # One manifest can no longer be fetched: partial, success time kept.
    (tmp_path / "servers/w1/manifest.json").unlink()
    _write_catalog(tmp_path, {k: v for k, v in v2.items() if k != "servers/w1/manifest.json"}, "g3")
    idx = json.loads((tmp_path / "index.json").read_text())
    idx["items"].append({"id": "mcp.io-github-a-wiki.stdio.cccccccccc", "type": "mcp_server", "version": "1.0.0",
                         "name": "wiki", "status": "active", "manifest_path": "servers/w1/manifest.json"})
    (tmp_path / "index.json").write_text(json.dumps(idx))
    before = _q(pg, "SELECT last_success_at, index_generated_at FROM catalog_sync_state")[0]
    _run_populator(monkeypatch, pg, tmp_path)
    status, success, generated = _q(pg, "SELECT last_status, last_success_at, index_generated_at FROM catalog_sync_state")[0]
    assert status == "partial" and (success, generated) == before == (before[0], "g2")


def test_populator_still_works_before_the_migration(pg, monkeypatch, tmp_path):
    # matrixhub-db runs the populator from master, possibly before the Hub
    # deploy that applies b7e3d1f04a6c; it must fall back to the old upsert.
    _legacy_schema(pg, monkeypatch)
    _write_catalog(tmp_path, {"servers/n1/manifest.json": m("mcp.io-github-a-notes.stdio.aaaaaaaaaa", "1.0.0")}, "g1")
    assert _run_populator(monkeypatch, pg, tmp_path) == 0
    assert _q(pg, "SELECT uid FROM entity") == [("mcp.io-github-a-notes.stdio.aaaaaaaaaa@1.0.0",)]


def _many(n):
    return {f"servers/s{i}/manifest.json": m(f"mcp.io-github-a-s{i}.stdio.aaaaaaaaaa", "1.0.0") for i in range(n)}


def test_populator_survives_a_dropped_connection_and_skips_unchanged_rows(pg, monkeypatch, tmp_path):
    _legacy_schema(pg, monkeypatch)
    _migrate(pg, "head", monkeypatch)
    _write_catalog(tmp_path, _many(30), "g1")
    mod = _populator(monkeypatch, pg, tmp_path)
    monkeypatch.setattr(mod, "BATCH", 10)
    monkeypatch.setattr(mod, "RECONNECT_WAIT_S", 0)
    real, calls = mod.Database.run, []

    def run(self, work):
        if work.__name__ == "write":
            calls.append(1)
            if len(calls) == 2:
                _q(pg, "SELECT pg_terminate_backend(%s)", self.conn.info.backend_pid)
        return real(self, work)

    monkeypatch.setattr(mod.Database, "run", run)
    assert mod.main() == 0
    assert _q(pg, "SELECT count(*) FROM entity") == [(30,)]
    before = _q(pg, "SELECT uid, xmin::text FROM entity ORDER BY uid")
    assert _run_populator(monkeypatch, pg, tmp_path) == 0
    assert _q(pg, "SELECT uid, xmin::text FROM entity ORDER BY uid") == before  # not rewritten
    stats = _q(pg, "SELECT stats FROM catalog_sync_state")[0][0]
    assert (stats["inserts"], stats["updates"], stats["unchanged"]) == (0, 0, 30)


def test_populator_fails_when_many_manifests_are_missing_or_writes_are_refused(pg, monkeypatch, tmp_path):
    _legacy_schema(pg, monkeypatch)
    _migrate(pg, "head", monkeypatch)
    files = _many(20)
    _write_catalog(tmp_path, files, "g1")
    (tmp_path / "servers/s3/manifest.json").unlink()
    assert _run_populator(monkeypatch, pg, tmp_path) == 1
    assert _q(pg, "SELECT count(*) FROM entity") == [(19,)]
    _write_catalog(tmp_path, dict(files, **{"servers/n/manifest.json": m("mcp.new.stdio.cccccccccc", "1.0.0")}), "g2")
    assert _run_populator(monkeypatch, pg + ("&" if "?" in pg else "?") + "options=-cdefault_transaction_read_only%3Don",
                          tmp_path) == 1
