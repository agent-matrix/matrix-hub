"""Scheduler wiring regressions and entity identity rules."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.utils.entity_identity import content_hash, entity_key
from src.workers import scheduler

ROOT = Path(__file__).resolve().parents[1]


def _populator():
    spec = importlib.util.spec_from_file_location("populator", ROOT / "scripts/populate_aiven_from_catalog.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CASES = [
    ("mcp_server", "mcp.io-github-acme-notes.stdio.124b84421f", "mcp_server:mcp.io-github-acme-notes"),
    ("mcp_server", "mcp.io-github-acme-notes.sse.4c1dc3fe8b@1.1.0", "mcp_server:mcp.io-github-acme-notes"),
    ("tool", "tool.io-github-acme-notes.0f2e1558b2", "tool:tool.io-github-acme-notes"),
    ("agent", "agent.io-github-acme-notes.24a31198d5", "agent:agent.io-github-acme-notes"),
    ("mcp_server", "mcp.ibm-cf.github.streamablehttp.0123456789", "mcp_server:mcp.ibm-cf.github"),
    ("mcp_server", "mcp-server-overleaf", "mcp_server:mcp-server-overleaf"),
    ("tool", "tool:tool.probe@0.0.1", "tool:tool.probe"),
]


@pytest.mark.parametrize("etype,eid,key", CASES)
def test_entity_key_and_populator_copy_agree(etype, eid, key):
    assert entity_key(etype, eid) == key
    assert _populator().entity_key(etype, eid) == key


def test_content_hash_ignores_harvest_bookkeeping():
    m = {"id": "x", "description": "a", "harvest": {"last_seen_at": "1"}}
    same = dict(m, harvest={"last_seen_at": "2"})
    assert content_hash(m) == content_hash(same) == _populator().content_hash(same)
    assert content_hash(m) != content_hash(dict(m, description="b"))


def test_populator_orders_new_items_first_and_only_ok_is_complete():
    pop = _populator()
    items = [{"id": "a", "version": "1"}, {"id": "b", "version": "1"}, {"id": "c", "version": "1"}]
    assert [i["id"] for i in pop.new_first(items, {"a@1", "c@1"})] == ["b", "a", "c"]
    assert pop.run_status(errors=0, fetch_failures=0, limited=False) == "ok"
    for kw in ({"errors": 1}, {"fetch_failures": 1}, {"limited": True}):
        args = {"errors": 0, "fetch_failures": 0, "limited": False, **kw}
        assert pop.run_status(**args) == "partial"


def test_scheduled_cycle_ingests_configured_remotes(monkeypatch):
    # Regression: a mis-indented `return` made every cycle a no-op.
    calls = []
    monkeypatch.setattr(scheduler, "_ingest_one", lambda db, url: calls.append(url) or {})
    app = SimpleNamespace(state=SimpleNamespace(remotes=["https://example.test/index.json"]))
    scheduler._run_ingest_cycle(app)
    assert calls == ["https://example.test/index.json"]


def test_lifespan_keeps_the_scheduler_it_started(monkeypatch):
    # Regression: app.py assigned start_scheduler()'s None over app.state.scheduler
    # and passed the scheduler (not the app) to stop_scheduler.
    from fastapi.testclient import TestClient

    from src import app as appmod

    started, stopped = object(), []
    monkeypatch.setattr(appmod.settings, "INGEST_SCHED_ENABLED", True)
    monkeypatch.setattr(appmod.ingest_scheduler, "start_scheduler",
                        lambda app: setattr(app.state, "scheduler", started))
    monkeypatch.setattr(appmod.ingest_scheduler, "stop_scheduler", lambda app: stopped.append(app))
    with TestClient(appmod.app):
        assert appmod.app.state.scheduler is started
    assert stopped == [appmod.app]
    appmod.app.state.scheduler = None
