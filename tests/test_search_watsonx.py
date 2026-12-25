"""Regression: homepage's exact query shape, no remote calls."""
import time
import pytest
from tests.test_search_regressions import _seed_entity, db_session
from src.models import Entity
ORIGIN={"Origin":"https://www.matrixhub.io"}
def get(client,q="watsonx",type="mcp_server",include_pending="true"):
    pk={"q":q,"type":type,"limit":10,"page":1,"with_rag":"false","include_pending":include_pending,"mode":"keyword"}
    start=time.monotonic()
    r=client.get("/catalog/search",params=pk,headers=ORIGIN)
    print(f"q={q!r} type={type} pending={include_pending}: {r.status_code} {time.monotonic()-start:.3f}s ACAO={r.headers.get('access-control-allow-origin')} body={r.text[:250]}")
    assert r.status_code==200,r.text
    assert r.headers.get("access-control-allow-origin") in ("*","https://www.matrixhub.io")
    return r.json()
def ids(body): return {x["id"] for x in body["items"]}
def clear(s):
    s.query(Entity).delete()
    s.commit()
def test_exact_watsonx_no_hit(client,db_session):
    clear(db_session)
    _seed_entity(db_session,uid="mcp_server:slack@1",name="Slack")
    assert get(client)=={"items":[],"total":0}
def test_watsonx_match_filter_and_pending(client,db_session):
    clear(db_session)
    _seed_entity(db_session,uid="mcp_server:wx-ready@1",name="Watsonx MCP",summary="IBM connector")
    _seed_entity(db_session,uid="mcp_server:wx-pending@1",name="watsonx orchestrate",gateway_registered_at=None)
    _seed_entity(db_session,uid="agent:wx-agent@1",type="agent",name="Watsonx assistant")
    assert ids(get(client))=={"mcp_server:wx-ready@1","mcp_server:wx-pending@1"}
    assert ids(get(client,include_pending="false"))=={"mcp_server:wx-ready@1"}
    assert ids(get(client,type="any"))=={"mcp_server:wx-ready@1","mcp_server:wx-pending@1","agent:wx-agent@1"}
def test_watsonx_filtered_no_match_and_uid_fallback(client,db_session):
    clear(db_session)
    _seed_entity(db_session,uid="agent:wx@1",type="agent",name="Watsonx assistant")
    assert get(client)=={"items":[],"total":0}
    _seed_entity(db_session,uid="mcp_server:watsonx@1",name="IBM connector",entity_key="mcp_server:watsonx")
    assert ids(get(client))=={"mcp_server:watsonx@1"}
def test_github_docling_and_nonexistent(client,db_session):
    clear(db_session)
    _seed_entity(db_session,uid="mcp_server:github@1",name="GitHub",description="MCP server")
    _seed_entity(db_session,uid="mcp_server:docling@1",name="Docling",description="MCP server")
    assert ids(get(client,q="github mcp"))=={"mcp_server:github@1"}
    assert ids(get(client,q="docling mcp"))=={"mcp_server:docling@1"}
    assert get(client,q="zzqx-no-such-entry-7731")=={"items":[],"total":0}
