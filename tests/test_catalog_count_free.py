"""GET /catalog?count=false: no exact COUNT, has_more from one extra row.

Exact totals stay the default, and both modes return the same rows in the
same stable order.
"""
from __future__ import annotations

from sqlalchemy import event
from sqlalchemy.engine import Engine

from src import db as dbmod
from tests.test_catalog_freshness import T, env, manifest, run_import  # noqa: F401

N = 7


def _publish(env):
    cat, clock, client = env
    files = {f"servers/s{i}/manifest.json": manifest(f"mcp.io-x-s{i}.stdio.{i:010x}", "mcp_server", "1.0.0", f"s{i}")
             for i in range(N)}
    files["tools/t0/manifest.json"] = manifest("tool.io-x-t0.0000000000", "tool", "1.0.0", "t0")
    cat.publish(files, "g")
    run_import(clock, T[1])
    with dbmod.session_scope() as s:  # one batch => identical created_at, uid breaks ties
        s.execute(dbmod.text("UPDATE entity SET created_at = '2026-12-01 12:00:00'"))
    return client


class CountSpy:
    def __init__(self):
        self.statements = []

    def __enter__(self):
        event.listen(Engine, "before_cursor_execute", self._hook)
        return self

    def __exit__(self, *exc):
        event.remove(Engine, "before_cursor_execute", self._hook)

    def _hook(self, conn, cursor, statement, *args):
        self.statements.append(statement)

    @property
    def counts(self):
        return [s for s in self.statements if "count(" in s.lower() and "FROM entity" in s]


def test_default_keeps_exact_total_and_adds_has_more(env):
    client = _publish(env)
    body = client.get("/catalog", params={"type": "mcp_server", "limit": 3}).json()
    assert body["total"] == N
    assert body["has_more"] is True
    last = client.get("/catalog", params={"type": "mcp_server", "limit": 3, "offset": 6}).json()
    assert last["total"] == N and len(last["items"]) == 1 and last["has_more"] is False


def test_count_false_runs_no_count_query(env):
    client = _publish(env)
    with CountSpy() as spy:
        body = client.get("/catalog", params={"type": "mcp_server", "limit": 1, "count": "false"}).json()
    assert spy.counts == [], spy.counts
    assert body["total"] is None
    assert body["has_more"] is True
    assert len(body["items"]) == 1
    with CountSpy() as spy:
        client.get("/catalog", params={"type": "mcp_server", "limit": 1})
    assert len(spy.counts) == 1  # the default still counts


def test_count_false_has_more_at_the_exact_boundary(env):
    client = _publish(env)
    q = {"type": "mcp_server", "count": "false"}
    assert client.get("/catalog", params={**q, "limit": N}).json()["has_more"] is False
    assert client.get("/catalog", params={**q, "limit": N - 1}).json()["has_more"] is True
    tail = client.get("/catalog", params={**q, "limit": 3, "offset": N - 1}).json()
    assert len(tail["items"]) == 1 and tail["has_more"] is False
    empty = client.get("/catalog", params={"type": "agent", "count": "false"}).json()
    assert empty["items"] == [] and empty["has_more"] is False and empty["total"] is None


def test_both_modes_page_through_the_same_rows_in_the_same_order(env):
    client = _publish(env)
    for sort in ("created_at", "first_seen", "updated_at", "quality", "name"):
        pages = {}
        for mode in ("true", "false"):
            seen, offset = [], 0
            while True:
                b = client.get("/catalog", params={"type": "mcp_server", "limit": 2, "offset": offset,
                                                    "sort": sort, "count": mode}).json()
                seen += [i["id"] for i in b["items"]]
                if not b["has_more"]:
                    break
                offset += 2
            pages[mode] = seen
        assert pages["true"] == pages["false"], sort
        assert len(pages["true"]) == len(set(pages["true"])) == N, sort
