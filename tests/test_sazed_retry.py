import asyncio

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from app import mcp_server
from app.config import settings

REFUSED = "All connection attempts failed"
UNREACHABLE = f"Sazed unreachable: {REFUSED}"


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.delays: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.delays.append(delay)
        self.now += delay


class FakeClient:
    """Plays queued outcomes in order; an Exception is raised, anything else is returned.
    Each attempt advances the fake clock by `attempt_seconds`."""

    def __init__(self, clock: FakeClock, outcomes: list, attempt_seconds: float = 0.0):
        self.clock = clock
        self.outcomes = list(outcomes)
        self.attempt_seconds = attempt_seconds
        self.attempts = 0

    async def request(self, method, url, **kwargs):
        self.attempts += 1
        self.clock.now += self.attempt_seconds
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def play(monkeypatch):
    """Returns a function that queues outcomes on a fake client and fake clock."""
    monkeypatch.setattr(settings, "sazed_url", "http://sazed.test")
    clock = FakeClock()
    monkeypatch.setattr(mcp_server, "_clock", clock.monotonic, raising=False)
    monkeypatch.setattr(mcp_server, "_sleep", clock.sleep, raising=False)

    def queue(*outcomes, attempt_seconds: float = 0.0) -> tuple[FakeClient, FakeClock]:
        client = FakeClient(clock, list(outcomes), attempt_seconds)
        monkeypatch.setattr(mcp_server, "get_client", lambda: client)
        return client, clock

    return queue


def _call():
    return asyncio.run(mcp_server._sazed("GET", "/board/cards"))


def test_a_refused_connection_is_retried_until_sazed_answers(play):
    client, clock = play(
        httpx.ConnectError(REFUSED),
        httpx.ConnectError(REFUSED),
        httpx.Response(200, json={"cards": []}),
    )
    assert _call() == {"cards": []}
    assert client.attempts == 3
    assert len(clock.delays) == 2


def test_a_refused_connection_gives_up_after_about_fifteen_seconds(play):
    client, clock = play(httpx.ConnectError(REFUSED))
    with pytest.raises(ToolError) as caught:
        _call()
    assert str(caught.value) == UNREACHABLE
    assert client.attempts > 2
    assert 10 <= clock.now <= 15


def test_the_time_the_attempts_take_counts_against_the_budget(play):
    client, clock = play(httpx.ConnectError(REFUSED), attempt_seconds=6.0)
    with pytest.raises(ToolError) as caught:
        _call()
    assert str(caught.value) == UNREACHABLE
    assert 2 <= client.attempts <= 3
    assert clock.now <= 21


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout("timed out"),
        httpx.ConnectTimeout("timed out"),
        httpx.ReadError("reset"),
        httpx.RemoteProtocolError("bad frame"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_no_other_transport_error_is_retried(play, error):
    client, clock = play(error)
    with pytest.raises(ToolError, match=r"^Sazed unreachable"):
        _call()
    assert client.attempts == 1
    assert clock.delays == []


@pytest.mark.parametrize("status", [500, 502, 503])
def test_no_http_status_is_retried(play, status):
    client, clock = play(httpx.Response(status, json={"detail": "boom"}))
    with pytest.raises(ToolError) as caught:
        _call()
    assert str(caught.value) == "boom"
    assert client.attempts == 1
    assert clock.delays == []
