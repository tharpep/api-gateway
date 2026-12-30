"""Every phone message asks Sazed whether it may buzz, and goes out anyway when Sazed can't say."""

import asyncio
import logging
import time
import uuid

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import http_client, mcp_server
from app.config import settings
from app.notices import Kind, Priority
from app.routers import notify

WARNING = "Leave this one alone too and these go quiet."
LINK = "https://x.test/page"


def send(kind: Kind = Kind.QUESTION, refs: dict | None = None, **asking) -> dict:
    return asyncio.run(notify.send_notice(kind, "Title", "Body", refs or {"job": "j1"}, **asking))


def deliver(message: str = "Body", **fields) -> dict:
    return asyncio.run(notify.deliver("Title", message, **fields))


@pytest.fixture
def rest() -> TestClient:
    """The notify routes, so the response model is part of what is tested."""
    app = FastAPI()
    app.include_router(notify.router, prefix="/notify")
    return TestClient(app)


def test_the_question_says_what_the_message_would_be(wire):
    send(Kind.QUESTION, {"job": "j1"}, subjects=["job:j1"])

    assert wire.questions == [
        {
            "kind": "question",
            "subjects": ["job:j1"],
            "level": None,
            "title": "Title",
            "message": "Body",
            "refs": {"job": "j1"},
            "url": f"{wire.console}/?open=job:j1",
        }
    ]
    (request,) = wire.sazed_requests
    assert (request.method, str(request.url)) == ("POST", "http://sazed.test/buzzes/decide")
    assert request.headers["X-API-Key"] == "sazed-key"
    assert wire.log == ["ask", "push"]


def test_sazed_has_three_seconds_to_answer(wire):
    send()

    (request,) = wire.sazed_requests
    limits = request.extensions["timeout"]
    assert limits["read"] == 3.0
    assert max(limits.values()) <= 3.0


def test_the_rest_route_passes_subjects_and_level_on(wire, rest):
    answer = rest.post(
        "/notify",
        json={
            "title": "Title",
            "message": "Body",
            "kind": "storage_warning",
            "subjects": ["storage:tank"],
            "level": 90,
        },
    )

    assert answer.status_code == 200
    (question,) = wire.questions
    assert (question["kind"], question["subjects"], question["level"]) == (
        "storage_warning",
        ["storage:tank"],
        90,
    )
    assert question["url"] == f"{wire.console}/?page=system.homelab.storage"


def test_a_message_with_no_kind_is_asked_as_asked(wire):
    deliver(url=LINK, url_title="See it", ttl=600)

    assert wire.questions == [
        {
            "kind": "asked",
            "subjects": [],
            "level": None,
            "title": "Title",
            "message": "Body",
            "refs": {},
            "url": LINK,
        }
    ]
    (payload,) = wire.pushed
    assert payload["url"] == wire.go()
    assert (payload["url_title"], payload["ttl"]) == ("See it", 600)


def test_the_phone_tool_asks_as_asked(wire):
    asyncio.run(mcp_server.send_to_phone("Title", "Body", url=LINK))

    (question,) = wire.questions
    assert (question["kind"], question["url"]) == ("asked", LINK)
    assert [p["url"] for p in wire.pushed] == [wire.go()]


def test_an_unknown_kind_is_still_asked_about_and_keeps_the_callers_fields(wire):
    deliver(kind="pr_reviewed", url=LINK, url_title="Open it")

    (question,) = wire.questions
    assert question["kind"] in ("pr_reviewed", "asked")
    assert question["url"] == LINK
    (payload,) = wire.pushed
    assert (payload["url"], payload["url_title"]) == (wire.go(), "Open it")
    assert payload["priority"] == 0 and "ttl" not in payload


def test_ask_posts_the_decide_body(wire):
    from app import buzzes

    asyncio.run(buzzes.ask("storage_warning", ["storage:tank"], 90, "T", "M", {}, None))

    assert wire.questions == [
        {
            "kind": "storage_warning",
            "subjects": ["storage:tank"],
            "level": 90,
            "title": "T",
            "message": "M",
            "refs": {},
            "url": None,
        }
    ]


def test_clear_posts_the_kinds_and_the_subject(wire):
    from app import buzzes

    asyncio.run(buzzes.clear(["service_down", "app_down"], "service:sazed"))

    assert wire.clears == [{"kinds": ["service_down", "app_down"], "subject": "service:sazed"}]
    (request,) = wire.sazed_requests
    assert (request.method, str(request.url)) == ("POST", "http://sazed.test/buzzes/clear")
    assert request.headers["X-API-Key"] == "sazed-key"


def test_clear_without_sazed_calls_nothing(wire, monkeypatch):
    from app import buzzes

    monkeypatch.setattr(settings, "sazed_url", "")
    asyncio.run(buzzes.clear(["service_down"], "service:sazed"))

    assert wire.sazed_requests == []


@pytest.mark.parametrize(
    ("kind", "refs", "url_title", "priority"),
    [
        (Kind.QUESTION, {"job": "j1"}, "Answer it", 0),
        (Kind.SERVICE_DOWN, {"service": "sazed"}, "Open", 1),
        (
            Kind.DEPLOY_FAILED,
            {"url": "https://github.com/o/r/actions/runs/1"},
            "Open run on GitHub",
            0,
        ),
    ],
)
def test_a_buzz_opens_through_the_console_and_keeps_its_rule(wire, kind, refs, url_title, priority):
    send(kind, refs)

    (payload,) = wire.pushed
    assert payload["url"] == wire.go()
    assert payload["url_title"] == url_title
    assert payload["priority"] == priority
    assert payload["message"] == "Body"


def test_a_buzz_with_nothing_to_open_has_no_button(wire):
    deliver()

    (question,) = wire.questions
    assert question["url"] is None
    (payload,) = wire.pushed
    assert "url" not in payload


@pytest.mark.parametrize("kind", ["job_done", "routine", "recovered", "session_quiet"])
def test_a_quiet_kind_that_was_turned_on_goes_out_at_normal_priority(wire, kind):
    deliver(kind=kind)

    assert [q["kind"] for q in wire.questions] == [kind]
    assert [p["priority"] for p in wire.pushed] == [0]


@pytest.mark.parametrize("warn", [True, False])
def test_the_warning_line_is_added_only_when_sazed_says_so(wire, warn):
    wire.says("buzzed", warn=warn)
    send()

    assert wire.questions
    (payload,) = wire.pushed
    assert payload["message"].splitlines()[0] == "Body"
    assert (WARNING in payload["message"].splitlines()) is warn


def test_a_long_message_does_not_push_the_warning_line_off(wire):
    wire.says("buzzed", warn=True)
    deliver("word " * 200)

    (payload,) = wire.pushed
    assert WARNING in payload["message"].splitlines()
    assert payload["message"].startswith("word word")
    assert len(payload["message"]) <= 1024


@pytest.mark.parametrize("state", ["waiting", "held"])
@pytest.mark.parametrize("sender", [send, deliver])
def test_a_waiting_or_held_message_is_not_sent_and_says_so(wire, state, sender):
    wire.says(state)

    result = sender()

    assert len(wire.questions) == 1
    assert wire.pushed == []
    assert result["state"] == state


@pytest.mark.parametrize("state", ["waiting", "held"])
def test_the_rest_response_says_the_state(wire, rest, state):
    wire.says(state)

    answer = rest.post("/notify", json={"title": "Title", "message": "Body"})

    assert answer.status_code == 200
    assert answer.json()["state"] == state
    assert wire.pushed == []


def test_the_phone_tool_says_a_message_was_held(wire):
    wire.says("held")

    result = asyncio.run(mcp_server.send_to_phone("Title", "Body"))

    assert result["state"] == "held"
    assert wire.pushed == []


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ReadTimeout("timed out"),
        httpx.ConnectTimeout("timed out"),
        httpx.ConnectError("refused"),
        httpx.RemoteProtocolError("bad frame"),
        httpx.Response(500, json={"detail": "boom"}),
        httpx.Response(500, json={"state": "held"}),
        httpx.Response(404, json={"detail": "Not Found"}),
        httpx.Response(200, text="<html>not json</html>"),
        httpx.Response(200, content=b"null"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"id": "b1", "state": "maybe", "warn": True}),
        httpx.Response(200, json={"state": "buzzed", "warn": False}),
    ],
    ids=[
        "read timeout",
        "connect timeout",
        "connection error",
        "broken reply",
        "500",
        "500 naming a state",
        "404",
        "not json",
        "null",
        "a list",
        "empty object",
        "unknown state",
        "buzzed with no id",
    ],
)
def test_when_sazed_cannot_answer_the_message_goes_out_as_before(wire, caplog, answer):
    caplog.set_level(logging.INFO)
    wire.answer = answer

    send(Kind.JOB_DONE, {"job": "j1"})

    assert wire.questions
    (payload,) = wire.pushed
    assert payload["url"] == f"{wire.console}/?open=job:j1"
    assert (payload["priority"], payload["ttl"], payload["message"]) == (-1, 86400, "Body")
    assert any(r.name.startswith("app.") and r.levelno >= logging.INFO for r in caplog.records)


def test_the_phone_tool_still_sends_when_sazed_is_unreachable(wire):
    wire.answer = httpx.ConnectError("refused")

    asyncio.run(mcp_server.send_to_phone("Title", "Body", url=LINK, priority="high"))

    assert wire.questions
    assert [(p["url"], p["priority"]) for p in wire.pushed] == [(LINK, 1)]


def test_with_no_sazed_url_the_message_goes_out_and_it_is_logged(wire, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(settings, "sazed_url", "")

    send()

    assert wire.sazed_requests == []
    assert [p["url"] for p in wire.pushed] == [f"{wire.console}/?open=job:j1"]
    assert any(r.name.startswith("app.") and r.levelno >= logging.INFO for r in caplog.records)


@pytest.mark.parametrize("sender", [send, deliver])
def test_a_message_with_a_buzz_id_is_sent_without_asking(wire, sender):
    wire.says("held")

    sender(buzz_id=wire.buzz_id)

    assert wire.questions == []
    assert len(wire.pushed) == 1


def test_the_rest_route_takes_a_buzz_id_in_place_of_asking(wire, rest):
    wire.says("held")
    message = {"title": "Title", "message": "Body", "url": LINK}

    held = rest.post("/notify", json=message)
    sent = rest.post("/notify", json=message | {"buzz_id": wire.buzz_id})

    assert (held.status_code, sent.status_code) == (200, 200)
    assert len(wire.questions) == 1
    (payload,) = wire.pushed
    assert payload["url"] == LINK


def _send_decided(wire, rest, **fields) -> dict:
    """What reaches the phone for a REST message Sazed has already decided on."""
    message = {"title": "Title", "message": "Body", "buzz_id": wire.buzz_id}
    answer = rest.post("/notify", json=message | fields)

    assert answer.status_code == 200
    assert wire.questions == []
    (payload,) = wire.pushed
    return payload


@pytest.mark.parametrize("path", ["/api/buzzes/b1/go", "/api/buzzes/b1/go?all=1"])
@pytest.mark.parametrize("kind", [None, "question", "asked"])
def test_with_a_buzz_id_a_url_from_the_root_is_joined_to_the_console(wire, rest, kind, path):
    payload = _send_decided(wire, rest, kind=kind, refs={"job": "j1"}, url=path)

    assert payload["url"] == wire.console + path


@pytest.mark.parametrize(("kind", "url"), [("question", LINK), ("question", None), ("asked", None)])
def test_with_a_buzz_id_the_url_goes_as_given_whatever_the_kind(wire, rest, kind, url):
    payload = _send_decided(wire, rest, kind=kind, refs={"job": "j1"}, url=url)

    assert payload.get("url") == url


@pytest.mark.parametrize("kind", ["job_done", "routine", "recovered", "session_quiet"])
def test_a_waiting_quiet_kind_sent_with_a_buzz_id_is_at_normal_priority(wire, rest, kind):
    payload = _send_decided(wire, rest, kind=kind, url="/api/buzzes/b1/go")

    assert payload["priority"] == 0
    assert payload["url"] == f"{wire.console}/api/buzzes/b1/go"


class FakePool:
    """Records the items stored, in the wire's log so their order against the question shows."""

    def __init__(self, log: list[str]) -> None:
        self.log = log
        self.items: list[tuple] = []

    def acquire(self):
        pool = self

        class Connection:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def execute(self, sql, *args):
                if sql.startswith("INSERT INTO phone_items"):
                    pool.log.append("store")
                    pool.items.append(args)

        return Connection()


@pytest.fixture
def pool(wire, monkeypatch) -> FakePool:
    fake = FakePool(wire.log)
    monkeypatch.setattr(notify, "get_pool", lambda: fake)
    return fake


STORED = {
    "document": {"document": "# Notes"},
    "image": {"file": ("pic.png", b"PNGDATA", "image/png")},
    "file": {"file": ("notes.pdf", b"PDFDATA", "application/pdf")},
}


def _item_url(wire, pool: FakePool) -> str:
    (item,) = pool.items
    return f"{wire.console}/gw/notify/items/{item[0]}"


@pytest.mark.parametrize("what", STORED)
def test_a_held_document_or_file_is_stored_first_and_can_still_be_opened(wire, pool, what):
    wire.says("held")

    result = deliver(**STORED[what])

    assert wire.log == ["store", "ask"]
    assert result["state"] == "held"
    assert wire.questions[0]["url"] == _item_url(wire, pool)


@pytest.mark.parametrize("what", STORED)
def test_a_buzzed_document_or_file_opens_through_the_console(wire, pool, what):
    deliver(**STORED[what])

    assert wire.log == ["store", "ask", "push"]
    assert wire.questions[0]["url"] == _item_url(wire, pool)
    (payload,) = wire.pushed
    assert payload["url"] == wire.go()
    assert payload.get("attachment") == (b"PNGDATA" if what == "image" else None)


def test_a_held_upload_says_so_and_is_kept(wire, pool, rest):
    wire.says("held")

    answer = rest.post(
        "/notify/file",
        data={"title": "Title"},
        files={"file": ("pic.png", b"PNGDATA", "image/png")},
    )

    assert answer.status_code == 200
    assert answer.json()["state"] == "held"
    assert wire.log == ["store", "ask"]
    assert wire.questions[0]["url"] == _item_url(wire, pool)


@pytest.mark.parametrize("what", STORED)
def test_a_document_or_file_still_goes_out_when_sazed_cannot_answer(wire, pool, what):
    wire.answer = httpx.ConnectError("refused")

    deliver(**STORED[what])

    assert wire.questions
    (payload,) = wire.pushed
    assert payload.get("url") != wire.go()
    if what != "image":
        assert payload["url"] == _item_url(wire, pool)


PUSH_FAILURES = [httpx.Response(500, text="boom"), httpx.ConnectError("refused")]


@pytest.mark.parametrize("failure", PUSH_FAILURES, ids=["500", "connection error"])
def test_a_buzz_that_could_not_be_sent_is_taken_back(wire, failure):
    wire.push_failure = failure

    with pytest.raises((HTTPException, httpx.HTTPError)):
        deliver(kind="run_failed", refs={"job": "j1"}, subjects=["job:j1"])

    assert wire.unsent == [f"/buzzes/{wire.buzz_id}/unsent"]


def test_a_message_given_a_buzz_id_is_not_taken_back(wire):
    wire.push_failure = httpx.Response(500, text="boom")

    with pytest.raises(HTTPException):
        deliver(buzz_id="given")

    assert wire.unsent == []


def test_a_failed_send_is_taken_back_even_when_the_answer_never_came(wire):
    wire.answer = httpx.ReadTimeout("timed out")
    wire.push_failure = httpx.Response(500, text="boom")

    with pytest.raises(HTTPException):
        deliver()

    (asked,) = wire.asked_ids
    assert str(uuid.UUID(asked)) == asked
    assert wire.unsent == [f"/buzzes/{asked}/unsent"]


def test_each_question_has_its_own_id(wire):
    deliver()
    deliver()

    assert len(set(wire.asked_ids)) == 2


def test_a_send_cut_off_part_way_is_taken_back(wire, monkeypatch):
    async def cut_off(*_args, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(notify, "send_pushover", cut_off)
    with pytest.raises(asyncio.CancelledError):
        deliver()

    assert wire.unsent == [f"/buzzes/{wire.buzz_id}/unsent"]


def test_a_slow_sazed_is_given_up_on_as_a_whole(wire, monkeypatch):
    from app import buzzes

    async def trickle(*_args, **_kwargs):
        await asyncio.sleep(5)

    monkeypatch.setattr(buzzes, "_TIMEOUT", 0.05)
    monkeypatch.setattr(http_client.get_client(), "post", trickle)

    answer = asyncio.run(buzzes.ask("question", [], None, "T", "M", {}, None))

    assert answer.state is None


def test_only_refs_that_check_out_are_asked_about(wire):
    deliver(kind="question", refs={"job": "j1", "card": 7, "nonsense": "x", "service": "a b"})

    assert wire.questions[0]["refs"] == {"job": "j1"}


def test_an_address_with_no_host_is_not_swapped(wire):
    deliver(url="https:///x")

    assert wire.pushed[0]["url"] == "https:///x"


@pytest.mark.parametrize("trouble", ["error", "hang"])
def test_an_image_goes_out_when_it_cannot_be_stored(wire, monkeypatch, trouble):
    async def store(*_args, **_kwargs):
        if trouble == "hang":
            await asyncio.sleep(5)
        raise OSError("no database")

    monkeypatch.setattr(notify, "IMAGE_STORE_SECONDS", 0.05)
    monkeypatch.setattr(notify, "_store_item", store)
    deliver(file=STORED["image"]["file"])

    assert len(wire.questions) == len(wire.pushed) == 1


@pytest.mark.parametrize("kind", [None, "asked"])
def test_what_was_asked_for_keeps_the_callers_priority_and_label(wire, kind):
    deliver(kind=kind, priority=Priority.LOW, url=LINK, url_title="Read it")

    (sent,) = wire.pushed
    assert (sent["priority"], sent["url"], sent["url_title"]) == (-1, wire.go(), "Read it")


def test_a_link_with_no_label_never_shows_the_go_address(wire):
    deliver(url=LINK)

    assert (wire.pushed[0]["url"], wire.pushed[0]["url_title"]) == (wire.go(), "Open")


def test_an_address_sazed_would_not_store_is_sent_as_it_is(wire):
    deliver(url="shortcuts://run")

    assert wire.pushed[0]["url"] == "shortcuts://run"


def test_a_failed_send_sazed_takes_over_waits_and_nobody_retries(wire, rest):
    wire.push_failure = httpx.Response(500, text="boom")
    wire.takes_over = True

    assert deliver()["state"] == "waiting"
    response = rest.post("/notify", json={"title": "T", "message": "M"})
    assert (response.status_code, response.json()["state"]) == (200, "waiting")
    assert wire.pushed == []


def test_a_failed_send_sazed_did_not_hear_of_still_fails(wire):
    wire.push_failure = httpx.Response(500, text="boom")
    wire.unsent_failure = httpx.ConnectError("refused")

    with pytest.raises(HTTPException):
        deliver()


def test_the_same_buzz_id_reaches_the_phone_once(wire):
    first = deliver(buzz_id="b1")
    again = deliver(buzz_id="b1")
    deliver(buzz_id="b2")

    assert (first["state"], again["state"]) == ("buzzed", "buzzed")
    assert len(wire.pushed) == 2


def test_a_buzz_id_that_failed_can_be_sent_again(wire):
    wire.push_failure = httpx.Response(500, text="boom")
    with pytest.raises(HTTPException):
        deliver(buzz_id="b1")
    wire.push_failure = None

    deliver(buzz_id="b1")

    assert len(wire.pushed) == 1


def test_a_link_sent_with_a_buzz_id_is_labelled(wire):
    deliver(kind="asked", buzz_id="b1", url="/api/buzzes/b1/go?all=1")

    assert wire.pushed[0]["url_title"] == "Open"


def test_a_batch_that_grew_goes_out_under_the_same_buzz_id(wire):
    deliver("Brief failed", buzz_id="b1")
    deliver("Brief failed\nA service is down", buzz_id="b1")

    assert len(wire.pushed) == 2


def test_an_image_whose_store_ignores_being_stopped_still_goes_out(wire, monkeypatch):
    async def stuck(*_args):
        for _ in range(2):
            try:
                await asyncio.sleep(0.6)
            except asyncio.CancelledError:
                pass

    async def timed():
        started = time.monotonic()
        await notify.deliver("Title", "Body", file=STORED["image"]["file"])
        return time.monotonic() - started

    monkeypatch.setattr(notify, "IMAGE_STORE_SECONDS", 0.05)
    monkeypatch.setattr(notify, "_store_item", stuck)

    assert asyncio.run(timed()) < 0.5
    assert len(wire.pushed) == 1
