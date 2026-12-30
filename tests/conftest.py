"""A fake Sazed, Pushover and GitHub behind the shared HTTP client, for the tests of notices."""

import json
import sys
from collections import deque
from copy import copy
from datetime import datetime, timedelta
from email.parser import BytesParser
from email.policy import default
from urllib.parse import parse_qsl

import httpx
import pytest

from app import alerts, http_client, mcp_server
from app.config import settings

SAZED = "http://sazed.test"
CONSOLE = "https://console.example.test"
BUZZ_ID = "6f1c2a4e-0b7d-4c55-9a43-2d9f8e1b7c10"


def _form(request: httpx.Request) -> dict:
    """The fields Pushover was sent, whether or not a file rode along."""
    content_type = request.headers["content-type"]
    if content_type.startswith("multipart/"):
        head = b"Content-Type: " + content_type.encode() + b"\r\n\r\n"
        fields = {}
        for part in BytesParser(policy=default).parsebytes(head + request.content).iter_parts():
            name = part.get_param("name", header="content-disposition")
            data = part.get_payload(decode=True)
            fields[name] = data if part.get_filename() else data.decode()
    else:
        fields = dict(parse_qsl(request.content.decode()))
    for key in ("priority", "ttl"):
        if key in fields:
            fields[key] = int(fields[key])
    return fields


class Wire:
    console = CONSOLE
    buzz_id = BUZZ_ID

    def __init__(self) -> None:
        self.answer: object = {"id": BUZZ_ID, "state": "buzzed", "warn": False}
        self.clear_failure: object = None
        self.push_failure: object = None
        self.unsent: list[str] = []
        self.unsent_failure: object = None
        self.takes_over = False
        self.asked_ids: list[str] = []
        self.questions: list[dict] = []
        self.clears: list[dict] = []
        self.pushed: list[dict] = []
        self.messages: list[str] = []
        self.sazed_requests: list[httpx.Request] = []
        self.log: list[str] = []
        self.runs: dict[str, list[dict]] = {}
        self.stray: list[str] = []
        self.offset = timedelta()

    def says(self, state: str, warn: bool = False) -> None:
        self.answer = {"id": BUZZ_ID, "state": state, "warn": warn}

    def go(self, buzz_id: str = BUZZ_ID) -> str:
        return f"{CONSOLE}/api/buzzes/{buzz_id}/go"

    def later(self, **delta) -> None:
        self.offset += timedelta(**delta)

    def handle(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "sazed.test" and path in ("/buzzes/decide", "/buzzes/clear"):
            self.sazed_requests.append(request)
            body = json.loads(request.content)
            if path == "/buzzes/decide":
                self.log.append("ask")
                self.asked_ids.append(body.pop("id"))
                self.questions.append(body)
                return self._reply(self.answer)
            self.log.append("clear")
            self.clears.append(body)
            return self._reply(self.clear_failure or {"cleared": 1})
        if host == "sazed.test" and path.endswith("/unsent"):
            self.unsent.append(path)
            return self._reply(self.unsent_failure or {"waiting": self.takes_over})
        if host == "api.pushover.net":
            if self.push_failure:
                self.log.append("push failed")
                return self._reply(self.push_failure)
            fields = _form(request)
            self.log.append("push")
            self.pushed.append(fields)
            self.messages.append(fields["message"])
            return httpx.Response(200, json={"status": 1, "request": "r"})
        if host == "api.github.com" and path.endswith("/actions/runs"):
            repo = path.removeprefix("/repos/").removesuffix("/actions/runs")
            return httpx.Response(200, json={"workflow_runs": self.runs.get(repo, [])})
        self.stray.append(f"{request.method} {request.url}")
        return httpx.Response(599)

    @staticmethod
    def _reply(answer: object) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)


class SazedRoutes:
    """Sazed by route, behind a real httpx client; a route's answer may be a list, used in turn."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], object] = {}
        self.requests: list[httpx.Request] = []

    def on(self, method: str, path: str, payload: object, status: int = 200) -> None:
        self.routes[method, path] = (status, payload)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, request.url.path)
        status, payload = self.routes.get(key, (404, {"detail": "no such route"}))
        if callable(payload):
            payload = payload()
        return httpx.Response(status, json=payload)

    @property
    def calls(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.path) for r in self.requests]

    @property
    def writes(self) -> list[tuple[str, str, object]]:
        return [
            (r.method, r.url.path, json.loads(r.content))
            for r in self.requests
            if r.method != "GET"
        ]


@pytest.fixture
def routes(monkeypatch):
    """The real _sazed against SazedRoutes, so URL normalisation is httpx's own."""
    fake = SazedRoutes()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
    monkeypatch.setattr(mcp_server, "get_client", lambda: client)
    monkeypatch.setattr(settings, "sazed_url", SAZED)
    return fake


@pytest.fixture
def wire(monkeypatch):
    """Sazed, Pushover and GitHub as one fake, with the gateway's alert memory empty."""
    fake = Wire()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
    monkeypatch.setattr(http_client, "_client", client)
    for name, value in {
        "sazed_url": SAZED + "/",
        "sazed_api_key": "sazed-key",
        "console_url": CONSOLE + "/",
        "pushover_user_key": "u",
        "pushover_api_token": "t",
        "alerts_enabled": True,
        "github_token": "",
    }.items():
        monkeypatch.setattr(settings, name, value)

    for module_name in ("app.alerts", "app.buzzes", "app.routers.notify"):
        module = sys.modules.get(module_name)
        for attr, value in list(vars(module).items()) if module else []:
            state = attr.startswith("_") and not attr.startswith("__") and attr != attr.upper()
            if state and isinstance(value, dict | set | list | deque):
                empty = copy(value)
                empty.clear()
                monkeypatch.setattr(module, attr, empty)
    monkeypatch.setattr(alerts, "_last_deploy_check", None)

    class Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + fake.offset

    monkeypatch.setattr(alerts, "datetime", Now)
    yield fake
    assert fake.stray == []
