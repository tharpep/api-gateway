"""The tasks route tells an empty list apart from Google refusing."""

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import tasks


@pytest.fixture
def ask(monkeypatch):
    def _ask(status: int, body: dict) -> httpx.Response:
        async def google_request(_client, method, url, **_kwargs):
            request = httpx.Request(method, url)
            if url.endswith("/tasks"):
                return httpx.Response(status, json=body, request=request)
            return httpx.Response(200, json={"title": "Home"}, request=request)

        monkeypatch.setattr(tasks.token_manager, "google_request", google_request)
        monkeypatch.setattr(tasks, "get_client", lambda: None)
        app = FastAPI()
        app.include_router(tasks.router, prefix="/tasks")
        return TestClient(app).get("/tasks/lists/l1/tasks")

    return _ask


@pytest.mark.parametrize("status", [403, 500, 503])
def test_a_refusal_from_google_is_an_error_not_an_empty_list(ask, status):
    assert ask(status, {"error": {"message": "no"}}).status_code == 502


def test_an_empty_list_is_still_an_empty_list(ask):
    response = ask(200, {})
    assert (response.status_code, response.json()) == (200, {"tasks": [], "count": 0})
