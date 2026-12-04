from collections.abc import Iterator

import pytest
from mcp.server.fastmcp import FastMCP
from starlette.routing import Mount
from starlette.testclient import TestClient

from app import mcp_server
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


def test_the_gateways_own_server_checks_host_and_origin():
    """The served instance carries the settings the cases above exercise on a fresh one."""
    security = mcp_server.mcp.session_manager.security_settings
    assert security == mcp_server.transport_security(settings.mcp_allowed_hosts)
    assert security.enable_dns_rebinding_protection
    assert security.allowed_origins == []


def test_the_app_mounts_the_gateways_own_server_behind_the_key_check():
    """The /mcp mount is the key check wrapped around the served instance's session manager."""
    mounts = [route for route in app.routes if isinstance(route, Mount) and route.path == "/mcp"]
    assert [type(mount.app) for mount in mounts] == [mcp_server._RequireApiKey]
    served = mounts[0].app.app.routes[0].endpoint.session_manager
    assert served is mcp_server.mcp.session_manager
