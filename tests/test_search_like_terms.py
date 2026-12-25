"""Keyword fallback (SEARCH_LEXICAL_BACKEND=none), which production uses.

"github mcp" used to be matched as one exact substring with
lower(col) LIKE '%github mcp%': on Postgres that cannot use the pg_trgm
GIN indexes, so a query with few matches walked the whole entity table and
hit the API's 3 s statement timeout (HTTP 500 with include_pending=true),
and when it did answer it usually found nothing.
"""
from __future__ import annotations

from sqlalchemy.dialects import postgresql

from src.models import Entity
from src.services.search.lexical_none import query_terms, search_like
from tests.test_search_regressions import _seed_entity, db_session  # noqa: F401


def _clear(s):
    s.query(Entity).delete()
    s.commit()


def _uids(rows):
    return sorted(r.uid for r in rows)


def test_query_terms():
    assert query_terms("  GitHub   MCP github ") == ["github", "mcp"]
    assert query_terms("") == []
    assert len(query_terms("a b c d e f g h")) == 6


def test_every_word_must_match_somewhere_in_any_order(db_session):
    s = db_session
    _clear(s)
    _seed_entity(s, uid="a", name="io.github.github/github-mcp-server", summary="GitHub's official MCP Server")
    _seed_entity(s, uid="b", name="Repo tools", summary="Works with GitHub", description="An MCP server")
    _seed_entity(s, uid="c", name="GitHub stars", summary="a CLI, no protocol")
    _seed_entity(s, uid="d", name="Slack", summary="Slack MCP server")
    got = _uids(search_like(s, "github mcp", include_pending=True, limit=50))
    assert got == ["a", "b"]
    assert _uids(search_like(s, "MCP GitHub", include_pending=True, limit=50)) == got


def test_no_match_and_empty_query(db_session):
    s = db_session
    _clear(s)
    _seed_entity(s, uid="a", name="Weather", summary="forecasts")
    assert search_like(s, "zzqx-no-such-entry", include_pending=True) == []
    assert _uids(search_like(s, "   ", include_pending=True)) == ["a"]


def test_wildcards_are_literal(db_session):
    s = db_session
    _clear(s)
    _seed_entity(s, uid="a", name="100% uptime")
    _seed_entity(s, uid="b", name="1000 uptime")
    assert _uids(search_like(s, "100%", include_pending=True)) == ["a"]
    assert _uids(search_like(s, "1_0", include_pending=True)) == []


def test_postgres_sql_uses_plain_column_ilike(db_session):
    """ILIKE on the plain columns is what lets the trigram indexes apply."""
    s = db_session
    captured = {}

    class Capture:
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            attr = getattr(self.inner, name)
            if name in ("all",):
                def all_():
                    captured["sql"] = str(self.inner.statement.compile(dialect=postgresql.dialect()))
                    return []
                return all_
            if callable(attr):
                return lambda *a, **k: Capture(attr(*a, **k))
            return attr

    class Sess:
        def query(self, *a, **k):
            return Capture(s.query(*a, **k))

    search_like(Sess(), "github mcp", include_pending=True)
    sql = captured["sql"].lower()
    assert sql.count("entity.name ilike") == 2
    assert sql.count("entity.description ilike") == 2
    assert "lower(entity.name)" not in sql
    # collect a bounded set of matches first, then sort those (see search_like)
    inner, outer = sql.split("as anon_1", 1)
    assert "limit" in inner and "order by" not in inner
    assert "order by entity.created_at desc" in outer


def test_short_words_match_names_only(db_session):
    """pg_trgm cannot index words under 3 characters (QA qa-20261223-011)."""
    s = db_session
    _clear(s)
    _seed_entity(s, uid="a", name="AI notes", summary="notes")
    _seed_entity(s, uid="b", name="Notes", summary="an AI helper")
    assert _uids(search_like(s, "ai", include_pending=True)) == ["a"]
    assert _uids(search_like(s, "ai notes", include_pending=True)) == ["a"]
    assert _uids(search_like(s, "helper", include_pending=True)) == ["b"]


def test_search_endpoint_finds_multi_word_query(client, db_session):
    s = db_session
    _clear(s)
    _seed_entity(s, uid="mcp_server:gh@1", name="io.github.github/github-mcp-server",
                 summary="GitHub's official MCP Server")
    r = client.get("/catalog/search", params={"q": "github mcp", "mode": "keyword",
                                              "include_pending": "true", "with_rag": "false"})
    assert r.status_code == 200, r.text
    assert [i["id"] for i in r.json()["items"]] == ["mcp_server:gh@1"]


def test_slug_fallback_is_not_ordered_by_the_database(db_session):
    """ORDER BY created_at LIMIT 1 made Postgres walk the table when nothing matched."""
    from sqlalchemy import event

    from src.services.search.engine import _fallback_uid_or_slug_hit

    seen = []
    engine = db_session.get_bind()
    listener = lambda conn, cur, sql, *a: seen.append(sql)  # noqa: E731
    event.listen(engine, "before_cursor_execute", listener)
    try:
        assert _fallback_uid_or_slug_hit(db_session, "zz-no-such-slug", None, True) == []
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert seen and "ORDER BY" not in seen[-1].upper()


def test_slug_fallback_returns_the_newest_of_many_versions(db_session):
    from datetime import datetime, timedelta

    from src.models import Entity
    from src.services.search.engine import _fallback_uid_or_slug_hit

    start = datetime(2026, 1, 1)
    for i in range(251):
        db_session.add(Entity(uid=f"tool:manyver@{i}", type="tool", name="Many versions", version=str(i),
                              entity_key="tool:manyver", created_at=start + timedelta(minutes=i)))
    db_session.commit()
    try:
        assert [h["entity_id"] if isinstance(h, dict) else h.entity_id for h in _fallback_uid_or_slug_hit(db_session, "manyver", None, True)] == ["tool:manyver@250"]
    finally:
        db_session.query(Entity).filter(Entity.entity_key == "tool:manyver").delete()
        db_session.commit()
