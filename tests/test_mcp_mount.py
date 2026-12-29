from collections.abc import Iterator

import httpx
import pytest
from mcp.server.fastmcp import FastMCP
from starlette.routing import Mount
from starlette.testclient import TestClient

from app import http_client, main, mcp_server, page_opener
from app.config import settings
from app.main import app

KEY = "test-gateway-key"
CONSOLE = "console.example"
LAN = "192.0.2.10:8000"
LIST_TOOLS = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(settings, "api_key", KEY)
    server = FastMCP(
        "mount-test",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
        transport_security=mcp_server.transport_security([CONSOLE, LAN]),
    )
    guarded = mcp_server._RequireApiKey(server.streamable_http_app())
    with TestClient(guarded, base_url="http://localhost:8000") as test_client:
        yield test_client


def _list_tools(client: TestClient, **headers: str) -> int:
    return client.post("/", json=LIST_TOOLS, headers=ACCEPT | headers).status_code


@pytest.mark.parametrize(
    "auth", [{"X-API-Key": KEY}, {"Authorization": f"Bearer {KEY}"}], ids=["header", "bearer"]
)
def test_the_right_key_reaches_the_server(client: TestClient, auth: dict[str, str]):
    response = client.post("/", json=LIST_TOOLS, headers=ACCEPT | auth)
    assert response.status_code == 200
    assert response.json()["result"] == {"tools": []}


@pytest.mark.parametrize(
    "auth",
    [{}, {"X-API-Key": "wrong"}, {"X-API-Key": KEY + "x"}, {"Authorization": "Bearer wrong"}],
    ids=["no key", "wrong key", "longer key", "wrong bearer"],
)
def test_a_missing_or_wrong_key_is_refused(client: TestClient, auth: dict[str, str]):
    assert _list_tools(client, **auth) == 401


@pytest.mark.parametrize("auth", [{}, {"X-API-Key": ""}, {"X-API-Key": KEY}])
def test_an_unset_gateway_key_turns_the_mount_off(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, auth: dict[str, str]
):
    """With API_KEY empty the mount answers 503 whatever key the request carries."""
    monkeypatch.setattr(settings, "api_key", "")
    assert _list_tools(client, **auth) == 503


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8000", CONSOLE, LAN])
def test_a_listed_host_is_served(client: TestClient, host: str):
    assert _list_tools(client, **{"X-API-Key": KEY, "Host": host}) == 200


@pytest.mark.parametrize(
    "host",
    ["evil.example", f"{CONSOLE}:8443", f"{CONSOLE}.evil.example", "192.0.2.10:9000", "192.0.2.11"],
)
def test_an_unlisted_host_is_refused(client: TestClient, host: str):
    assert _list_tools(client, **{"X-API-Key": KEY, "Host": host}) == 421


@pytest.mark.parametrize("origin", ["https://evil.example", "http://localhost:8000", "null"])
def test_any_origin_header_is_refused(client: TestClient, origin: str):
    """Every named Origin gets 403, the mount's own address and `null` included."""
    assert _list_tools(client, **{"X-API-Key": KEY, "Origin": origin}) == 403


def test_the_key_is_checked_before_the_host(client: TestClient):
    assert _list_tools(client, Host="evil.example") == 401


SERVERS = {"/mcp": mcp_server.mcp, "/mcp-read": mcp_server.mcp_read}


@pytest.mark.parametrize("server", SERVERS.values(), ids=SERVERS)
def test_the_gateways_own_server_checks_host_and_origin(server: FastMCP):
    """The served instance carries the settings the cases above exercise on a fresh one."""
    security = server.session_manager.security_settings
    assert security == mcp_server.transport_security(settings.mcp_allowed_hosts)
    assert security.enable_dns_rebinding_protection
    assert security.allowed_origins == []


@pytest.mark.parametrize("path", SERVERS)
def test_the_app_mounts_the_gateways_own_server_behind_the_key_check(path: str):
    """Each mount is the key check wrapped around the served instance's session manager."""
    mounts = [route for route in app.routes if isinstance(route, Mount) and route.path == path]
    assert [type(mount.app) for mount in mounts] == [mcp_server._RequireApiKey]
    served = mounts[0].app.app.routes[0].endpoint.session_manager
    assert served is SERVERS[path].session_manager


@pytest.fixture(scope="module")
def running() -> Iterator[TestClient]:
    """The real app with its lifespan, whose session managers run once per process."""

    async def nothing() -> None:
        pass

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(settings, "sentry_dsn", "")
        patch.setattr(settings, "database_url", "")
        patch.setattr(main.service_health, "start", lambda: None)
        patch.setattr(main.service_health, "stop", nothing)
        with TestClient(app, base_url="http://localhost:8000") as test_client:
            yield test_client


@pytest.fixture
def gateway(running: TestClient, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "api_key", KEY)
    return running


def _rpc(gateway: TestClient, path: str, method: str, **params) -> dict:
    message = LIST_TOOLS | {"method": method, "params": params}
    response = gateway.post(f"{path}/", json=message, headers=ACCEPT | {"X-API-Key": KEY})
    assert response.status_code == 200
    return response.json()["result"]


def _names(gateway: TestClient, path: str) -> list[str]:
    return [tool["name"] for tool in _rpc(gateway, path, "tools/list")["tools"]]


def test_the_read_endpoint_lists_exactly_the_two_tools(gateway: TestClient):
    tools = _rpc(gateway, "/mcp-read", "tools/list")["tools"]
    assert sorted(tool["name"] for tool in tools) == ["find_sources", "read_page"]
    for tool in tools:
        assert tool["annotations"] == {"readOnlyHint": True, "openWorldHint": True}


def test_the_full_endpoint_still_serves_every_tool(gateway: TestClient):
    names = _names(gateway, "/mcp")
    assert {"find_sources", "read_page", "board_list", "vault_read"} <= set(names)
    assert "multi_search" not in names


@pytest.mark.parametrize("tool", ["vault_read", "board_list", "homelab_restart_container"])
def test_no_other_tool_can_be_called_on_the_read_endpoint(gateway: TestClient, tool: str):
    result = _rpc(gateway, "/mcp-read", "tools/call", name=tool, arguments={})
    assert result["isError"]
    assert "Unknown tool" in result["content"][0]["text"]


def test_the_read_endpoint_reads_a_public_page_and_refuses_an_internal_one(
    gateway: TestClient, monkeypatch: pytest.MonkeyPatch
):
    sent: list[httpx.Request] = []

    def extract(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"results": [{"raw_content": "words"}]})

    async def resolve(host: str) -> list[str]:
        return ["127.0.0.1"] if host == "127.0.0.1" else ["93.184.215.14"]

    client = httpx.AsyncClient(transport=httpx.MockTransport(extract))
    monkeypatch.setattr(http_client, "_client", client)
    monkeypatch.setattr(settings, "tavily_api_key", "tavily-test-secret")
    monkeypatch.setattr(page_opener, "_resolve", resolve)
    blocked = httpx.MockTransport(lambda _: httpx.Response(403, stream=httpx.ByteStream(b"")))
    monkeypatch.setattr(page_opener, "PublicOnly", lambda: blocked)

    def read(url: str) -> dict:
        return _rpc(gateway, "/mcp-read", "tools/call", name="read_page", arguments={"url": url})

    assert read("http://127.0.0.1/")["isError"]
    assert sent == []
    result = read("https://pages.example.org/a")
    assert not result.get("isError")
    assert "words" in result["content"][0]["text"]
    assert len(sent) == 1


@pytest.mark.parametrize("path", SERVERS)
@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 401),
        ({"X-API-Key": "wrong"}, 401),
        ({"Authorization": "Bearer wrong"}, 401),
        ({"X-API-Key": KEY, "Host": "evil.example"}, 421),
        ({"X-API-Key": KEY, "Origin": "https://evil.example"}, 403),
        ({"X-API-Key": KEY}, 200),
        ({"Authorization": f"Bearer {KEY}"}, 200),
    ],
    ids=["no key", "wrong key", "wrong bearer", "host", "origin", "header", "bearer"],
)
def test_both_served_endpoints_check_the_key_and_the_host(
    gateway: TestClient, path: str, headers: dict[str, str], status: int
):
    response = gateway.post(f"{path}/", json=LIST_TOOLS, headers=ACCEPT | headers)
    assert response.status_code == status


@pytest.mark.parametrize("path", SERVERS)
def test_an_unset_gateway_key_turns_both_served_endpoints_off(
    gateway: TestClient, monkeypatch: pytest.MonkeyPatch, path: str
):
    monkeypatch.setattr(settings, "api_key", "")
    response = gateway.post(f"{path}/", json=LIST_TOOLS, headers=ACCEPT | {"X-API-Key": KEY})
    assert response.status_code == 503
