"""GET /atlas/index and /atlas/search: the API key, the cache, and parity with the MCP tool."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app import atlas_index, mcp_server
from app.config import settings
from app.main import app
from app.routers import atlas
from tests.test_atlas_index import ENTRIES, TTL, Clock, Upstream, many

TEXT = "# Atlas\n## catalog\napi-gateway: One front for Google APIs\n"
KEY = {"X-API-Key": "test-key"}


@pytest.fixture
def gateway(monkeypatch):
    """The real app with the key set and Atlas faked; the lifespan never starts."""
    monkeypatch.setattr(settings, "api_key", "test-key")
    clock = Clock(1000.0)
    monkeypatch.setattr(atlas_index, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(atlas_index, "_cache", None)
    monkeypatch.setattr(atlas_index, "_text_cache", None)
    monkeypatch.setattr(atlas_index, "_fetch_lock", asyncio.Lock())
    monkeypatch.setattr(atlas_index, "_text_lock", asyncio.Lock())
    http = TestClient(app)
    http.clock = clock

    def use(*replies):
        upstream = Upstream(*replies)
        monkeypatch.setattr(atlas, "get_client", upstream.client)
        monkeypatch.setattr(mcp_server, "get_client", upstream.client)
        return upstream

    http.use = use
    return http


@pytest.mark.parametrize("path", ["/atlas/index", "/atlas/search"])
def test_both_routes_need_the_api_key(gateway, path):
    upstream = gateway.use(TEXT)
    assert gateway.get(path).status_code == 401
    assert gateway.get(path, headers={"X-API-Key": "wrong"}).status_code == 401
    assert upstream.fetches == 0


def test_the_index_is_llms_txt_as_plain_text(gateway):
    upstream = gateway.use(TEXT)
    r = gateway.get("/atlas/index", headers=KEY)
    assert (r.status_code, r.text) == (200, TEXT)
    assert r.headers["content-type"].startswith("text/plain")
    assert upstream.urls == ["https://raw.githubusercontent.com/tharpep/atlas/main/llms.txt"]


def test_the_index_is_cached_for_the_ttl(gateway):
    upstream = gateway.use(TEXT, "# Atlas\nnewer\n")
    gateway.get("/atlas/index", headers=KEY)
    gateway.clock.advance(TTL - 1)
    assert gateway.get("/atlas/index", headers=KEY).text == TEXT
    gateway.clock.advance(2)
    assert gateway.get("/atlas/index", headers=KEY).text == "# Atlas\nnewer\n"
    assert upstream.fetches == 2


@pytest.mark.parametrize("bad", [503, httpx.ConnectError("no route"), "", "<html>nope</html>"])
def test_a_bad_index_is_a_502_and_is_not_cached(gateway, bad):
    gateway.use(bad, TEXT)
    r = gateway.get("/atlas/index", headers=KEY)
    assert r.status_code == 502
    assert "Atlas index" in r.json()["detail"]
    assert gateway.get("/atlas/index", headers=KEY).text == TEXT


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"query": "agents tracing"},
        {"tag": "react"},
        {"kind": "catalog"},
        {"tag": "tracing", "kind": "reference", "limit": 1},
        {"limit": 2, "offset": 1},
        {"limit": 0, "offset": -3},
        {"query": "zzzz"},
    ],
)
def test_search_answers_what_the_mcp_tool_answers(gateway, args):
    gateway.use({"entries": ENTRIES})
    r = gateway.get("/atlas/search", params=args, headers=KEY)
    assert r.status_code == 200
    assert r.json() == asyncio.run(mcp_server.atlas_search(**args))


def test_search_and_the_mcp_tool_share_one_default_page_size(gateway):
    gateway.use({"entries": many(60)})
    got = gateway.get("/atlas/search", headers=KEY).json()
    assert (len(got["entries"]), got["total"]) == (20, 60)
    assert got == asyncio.run(mcp_server.atlas_search())


def test_callers_waiting_on_a_cold_index_share_one_fetch(gateway):
    upstream = Upstream(TEXT, delay=0.01)

    async def go():
        async with upstream.client() as client:
            return await asyncio.gather(*(atlas_index.load_text(client) for _ in range(3)))

    assert asyncio.run(go()) == [TEXT] * 3
    assert upstream.fetches == 1


def test_search_refuses_an_unknown_kind(gateway):
    gateway.use({"entries": ENTRIES})
    assert gateway.get("/atlas/search?kind=starter", headers=KEY).status_code == 422


def test_search_is_a_502_when_atlas_is_unreachable(gateway):
    gateway.use(httpx.ReadTimeout("slow"))
    r = gateway.get("/atlas/search", headers=KEY)
    assert r.status_code == 502
    assert "Atlas index unreachable" in r.json()["detail"]
