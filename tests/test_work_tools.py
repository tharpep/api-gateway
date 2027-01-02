"""work_start, work_finish and work_comment: start work, end it, and answer a comment."""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta

import pydantic_core
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from app import mcp_server
from app.mcp_server import mcp
from app.project_lines import as_text

SAZED = "http://sazed.test"
CARD = "1a2b3c4d-33ac-4055-aa8c-8c1f7b5541a7"
JOB = "9f8e7d6c-0000-4000-8000-000000000002"
COMMENT = "7048f9ca-33ac-4055-aa8c-8c1f7b5541a7"
STEP = "0b6c5a0e-1f0e-4f6e-9a39-7d8d9a3c1d11"
ANSWER = f"/board/comments/{COMMENT}/answer"
SESSION = "gate-hanger"
CONSOLE = "https://console.example.test"
SEEN = "2026-11-20T10:00:00Z"
NEWER_AT = "2026-11-21T16:30:00Z"
BRANCH = "feature/1a2b3c4d-hang-the-gate"
LIMIT = 20_000
BASE_INSTRUCTIONS_CHARS = 2355
TWINS = [
    {"id": "item:deadbeef-0000-4000-8000-000000000001", "title": "Paint the gate"},
    {"id": "job:deadbeef-0000-4000-8000-000000000002", "title": "Mend the fence"},
]
LINES = {
    "group": "you",
    "landed": {
        "text": "Posts stand",
        "card_id": "item:1",
        "count": 2,
        "from": "2026-11-02",
        "to": "2026-11-09",
    },
    "half": None,
    "next": {
        "text": "Hang the gate",
        "act": "start",
        "card_id": f"item:{CARD}",
        "workstream_id": None,
        "since": None,
    },
}
PROJECT = {
    "slug": "trail",
    "title": "Trail",
    "state": "active",
    "tier": "main",
    "summary": "A walking trail.",
    "repos": ["owner/trail"],
    "lines": LINES,
    "latest_update": "The posts are in.",
    "latest_update_at": SEEN,
}
CARD_VIEW = {
    "id": f"item:{CARD}",
    "title": "Hang the gate",
    "summary": "The gate still leans on the post.",
    "why": "Sheep get out.",
    "note": "Hinges are in the shed.",
    "stage": "next",
    "next": "Ready to start",
    "branch": BRANCH,
    "pr": None,
    "part": None,
    "suggested_branch": BRANCH,
    "plan_approval": None,
}
STARTED = {
    "project": PROJECT,
    "waits": [],
    "step": {"id": STEP, "title": "Gates", "summary": "Hang them.", "done": 0, "total": 3},
    "plan": {
        "slug": "gates",
        "title": "Gates",
        "state": "active",
        "version": 4,
        "section": {"id": "hinges", "title": "Hinges", "text": "Fit two hinges."},
        "sections": [{"id": "hinges", "title": "Hinges"}, {"id": "latch", "title": "Latch"}],
    },
    "card": CARD_VIEW,
    "taken": True,
    "not_taken": None,
    "held_by": None,
    "ready": [{"id": f"item:{CARD}", "title": "Hang the gate", "short": None, "step": "Gates"}],
    "needs_yes": [],
    "comments": [],
}
PROJECT_ONLY = STARTED | {"card": None, "plan": None, "step": None, "taken": False, "ready": []}
CARD_AFTER = {"id": f"item:{CARD}", "title": "Hang the gate", "stage": "done", "next": "Closed"}
FINISHED = {
    "card": CARD_AFTER,
    "project": {
        "slug": "trail",
        "latest_update": "The gate is hung.",
        "latest_update_at": NEWER_AT,
    },
    "replaced": None,
}


def _comment(**fields) -> dict:
    """A comment as Sazed's view sends it."""
    return {
        "id": COMMENT,
        "project": "trail",
        "on": {"kind": "step", "id": STEP, "name": "Gates"},
        "text": "Should the latch be brass?",
        "reader": "claude",
        "state": "reading",
        "answer": None,
        "choices": None,
        "picked": None,
        "changes": [],
        "press": None,
        "by": SESSION,
        "undone": False,
        "closed": False,
        "at": SEEN,
        "updated_at": SEEN,
    } | fields


@pytest.fixture
def sazed(routes):
    routes.on("GET", "/work/ids/1a2b3c4d", {"id": f"item:{CARD}"})
    routes.on("GET", "/work/ids/9f8e7d6c", {"id": f"job:{JOB}"})
    routes.on("GET", "/work/ids/00000000", {"detail": "No card id starts with 00000000"}, 404)
    routes.on(
        "GET",
        "/work/ids/deadbeef",
        {"detail": "Several card ids start with deadbeef", "candidates": TWINS},
        409,
    )
    routes.on("POST", "/work/start", STARTED)
    routes.on("POST", "/work/finish", FINISHED)
    routes.on("POST", ANSWER, _comment(state="done", answer="Brass."))
    return routes


def _start(**kwargs) -> dict:
    return asyncio.run(mcp_server.work_start(**{"session": SESSION} | kwargs))


def _finish(**kwargs) -> dict:
    given = {"card": f"item:{CARD}", "outcome": "shipped", "session": SESSION} | kwargs
    return asyncio.run(mcp_server.work_finish(**given))


def _answer(**kwargs) -> dict:
    given = {"comment": COMMENT, "answer": "Brass.", "session": SESSION} | kwargs
    return asyncio.run(mcp_server.work_comment(**given))


def _refused(call, **kwargs) -> str:
    with pytest.raises(ToolError) as caught:
        call(**kwargs)
    return str(caught.value)


def _sent(routes) -> dict:
    """The one body written, without its nulls."""
    [(_, _, body)] = routes.writes
    return {k: v for k, v in body.items() if v is not None}


def _full(value: dict) -> dict:
    return {k: v for k, v in value.items() if v not in (None, "", [], {})}


def _chars(out: dict) -> int:
    return len(pydantic_core.to_json(out, fallback=str).decode())


def _tool(name: str):
    return {t.name: t for t in asyncio.run(mcp.list_tools())}[name]


@pytest.mark.parametrize("given", [f"item:{CARD}", "1a2b3c4d", "item:1a2b3c4d"])
def test_start_sends_the_full_card_and_looks_a_short_id_up_first(sazed, given):
    _start(card=given)
    looked_up = [] if given == f"item:{CARD}" else [("GET", "/work/ids/1a2b3c4d")]
    assert sazed.calls == [*looked_up, ("POST", "/work/start")]
    body = _sent(sazed)
    assert body.pop("card").removeprefix("item:") == CARD
    assert body.pop("take", True) is True
    assert body.pop("take_over", False) is False
    assert body == {"session": SESSION}


@pytest.mark.parametrize("key", [("project", "trail"), ("repo", "owner/trail")], ids=str)
def test_start_needs_only_one_of_project_or_repo(sazed, key):
    _start(**dict([key]))
    assert sazed.calls == [("POST", "/work/start")]
    body = _sent(sazed)
    body.pop("take", None)
    body.pop("take_over", None)
    assert body == {"session": SESSION} | dict([key])


def test_start_sends_the_branch_and_take_over(sazed):
    _start(card=f"item:{CARD}", branch=BRANCH, take_over=True)
    body = _sent(sazed)
    assert body["branch"] == BRANCH
    assert body["take_over"] is True
    assert body.get("take", True) is True


def test_look_reads_without_taking(sazed):
    _start(card=f"item:{CARD}", look=True)
    assert _sent(sazed)["take"] is False


def test_a_taken_card_comes_back_with_the_same_keys_minus_the_empty_ones(sazed):
    out = _start(card=f"item:{CARD}")
    assert set(out) == {"project", "step", "plan", "card", "taken", "ready"}
    assert out["taken"] is True
    assert _full(out["project"]) == PROJECT | {"lines": as_text(PROJECT)}
    assert out["step"] == STARTED["step"]
    assert out["plan"] == STARTED["plan"]
    assert _full(out["card"]) == _full(CARD_VIEW)
    assert [_full(row) for row in out["ready"]] == [_full(row) for row in STARTED["ready"]]


def test_a_project_with_no_lines_and_no_card_leaves_the_empty_keys_out(sazed):
    sazed.on("POST", "/work/start", PROJECT_ONLY | {"project": PROJECT | {"lines": None}})
    out = _start(project="trail")
    assert set(out) == {"project", "taken"}
    assert out["taken"] is False
    assert not out["project"].get("lines")


def test_waits_and_cards_that_need_a_yes_come_through(sazed):
    waits = [{"title": "Choose the paint"}]
    rows = [{"id": f"item:{CARD}", "title": "Paint it", "short": "Green gate", "step": "Gates"}]
    sazed.on("POST", "/work/start", STARTED | {"waits": waits, "needs_yes": rows})
    out = _start(project="trail")
    assert out["waits"] == waits
    assert out["needs_yes"] == rows


def test_a_held_card_says_why_and_who_holds_it(sazed):
    holder = {"session": "painter", "status": "running", "last_heard_at": SEEN, "branch": "b"}
    reason = "another session is on it: painter"
    held = STARTED | {"taken": False, "not_taken": reason, "held_by": holder}
    sazed.on("POST", "/work/start", held)
    out = _start(card=f"item:{CARD}")
    assert out["taken"] is False
    assert out["not_taken"] == reason
    assert out["held_by"] == holder
    assert sazed.calls == [("POST", "/work/start")]


def _rows(count: int, lines: dict = LINES) -> list[dict]:
    return [{"slug": f"p{n}", "title": f"Project {n}", "lines": lines} for n in range(count)]


def test_several_projects_for_a_repo_are_listed_and_ask_for_one(sazed):
    sazed.on("POST", "/work/start", {"projects": _rows(2)})
    out = _start(repo="owner/shared")
    lines = as_text({"lines": LINES})
    assert out["projects"] == [row | {"lines": lines} for row in _rows(2)]
    said = " ".join(v for k, v in out.items() if k != "projects" and isinstance(v, str))
    assert "project" in said and "again" in said.lower()


def test_several_projects_with_a_card_keep_why_it_was_not_taken(sazed):
    reason = "several projects hold this repo; call again naming the project"
    answer = {"projects": _rows(2), "taken": False, "not_taken": reason}
    sazed.on("POST", "/work/start", answer)
    out = _start(card=f"item:{CARD}", repo="owner/shared")
    assert [p["slug"] for p in out["projects"]] == ["p0", "p1"]
    assert out["taken"] is False
    assert out["not_taken"] == reason


def test_comments_carry_only_what_the_agent_acts_on(sazed):
    asked = _comment(picked="Brass", answer="Brass or iron?")
    plain = _comment(id=JOB, text="The map misses the latch.", state="kept", by=None)
    sazed.on("POST", "/work/start", STARTED | {"comments": [asked, plain]})
    out = _start(project="trail")
    wanted = ("id", "on", "text", "picked", "answer", "state")
    assert [_full(c) for c in out["comments"]] == [
        _full({k: c[k] for k in wanted}) for c in (asked, plain)
    ]
    assert all(set(c) <= set(wanted) for c in out["comments"])


@pytest.mark.parametrize(
    ("by", "state", "minutes", "shown"),
    [
        ("painter", "reading", 5, True),
        ("painter", "reading", 61, False),
        ("painter", "kept", 5, False),
        (SESSION, "reading", 5, False),
        (None, "kept", 5, False),
    ],
    ids=["being read", "left for an hour", "sent back", "own", "unread"],
)
def test_a_comment_names_the_other_session_that_is_on_it(sazed, by, state, minutes, shown):
    read_at = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
    comment = _comment(by=by, state=state, updated_at=read_at)
    sazed.on("POST", "/work/start", STARTED | {"comments": [comment]})
    [found] = _start(project="trail")["comments"]
    assert found.get("by") == (by if shown else None)


def test_a_finish_without_a_project_note_gives_no_date_to_replace_one_by(sazed):
    assert "latest_update_at" not in _finish()["project"]
    assert "latest_update_at" in _finish(project_note="Painted.")["project"]


def _long(chars: int, word: str = "lorem") -> str:
    return (f"{word} " * (chars // len(word) + 1))[:chars].strip()


def _started_with(section: str, **card) -> dict:
    plan = STARTED["plan"] | {"section": STARTED["plan"]["section"] | {"text": section}}
    return STARTED | {"plan": plan, "card": CARD_VIEW | card}


def _is_cut(shown: str, whole: str) -> bool:
    return len(shown) < len(whole) and shown.endswith("…") and whole.startswith(shown[:-1])


def test_a_long_plan_section_is_cut_and_the_cut_is_named(sazed):
    section = _long(60_000, "hinge")
    sazed.on("POST", "/work/start", _started_with(section))
    out = _start(card=f"item:{CARD}")
    assert _chars(out) < LIMIT
    assert out["truncated"]
    assert _is_cut(out["plan"]["section"]["text"], section)
    assert _full(out["card"]) == _full(CARD_VIEW)


def test_the_plan_section_is_cut_after_the_other_long_text(sazed):
    section, long = _long(8_000, "hinge"), _long(30_000)
    sazed.on("POST", "/work/start", _started_with(section, summary=long, why=long, note=long))
    out = _start(card=f"item:{CARD}")
    assert _chars(out) < LIMIT
    assert out["truncated"]
    assert out["plan"]["section"]["text"] == section
    for key in ("summary", "why", "note"):
        assert _is_cut(out["card"][key], long), key


def test_an_answer_too_big_everywhere_still_fits_and_says_what_was_taken(sazed):
    long, many = _long(5_000), range(200)
    huge = _started_with(long, title=long, summary=long, why=long, note=long, next=long)
    line = {"id": "s", "title": long}
    huge |= {
        "project": PROJECT | {"summary": long, "latest_update": long, "repos": [long] * 200},
        "waits": [{"title": long} for _ in many],
        "step": STARTED["step"] | {"summary": long},
        "plan": huge["plan"] | {"sections": [line for _ in many]},
        "ready": [{"id": "item:x", "title": long, "short": long, "step": long} for _ in many],
        "needs_yes": [{"id": "item:x", "title": long, "short": long, "step": long} for _ in many],
        "comments": [_comment(text=long, answer=long) for _ in many],
    }
    sazed.on("POST", "/work/start", huge)
    out = _start(card=f"item:{CARD}")
    assert _chars(out) < LIMIT
    assert out["truncated"]
    assert out["taken"] is True
    assert out["card"]["id"] == f"item:{CARD}"
    assert out["project"]["slug"] == "trail"


def test_many_long_comments_alone_stay_under_the_limit(sazed):
    comments = [_comment(text=_long(2_000)) for _ in range(30)]
    sazed.on("POST", "/work/start", STARTED | {"comments": comments})
    out = _start(card=f"item:{CARD}")
    assert _chars(out) < LIMIT
    assert out["truncated"]
    assert out["card"]["id"] == f"item:{CARD}"


LONG_ROWS = [
    {"id": f"item:{CARD}", "title": _long(5_000), "short": None, "step": "Gates"} for _ in range(5)
]
WHOLE_BY = ("board_card", "plan_read", "board_list", "board_project", "work_start")


@pytest.mark.parametrize(
    ("answer", "calls"),
    [
        (STARTED | {"card": CARD_VIEW | {"note": _long(30_000)}}, {"board_card"}),
        (_started_with(_long(60_000)), {"plan_read"}),
        (STARTED | {"ready": LONG_ROWS, "needs_yes": LONG_ROWS}, {"board_list"}),
        (
            STARTED
            | {"project": PROJECT | {"summary": _long(30_000), "latest_update": _long(30_000)}},
            {"board_project"},
        ),
        (STARTED | {"comments": [_comment(text=_long(2_000))] * 30}, {"work_start"}),
        (_started_with(_long(60_000), note=_long(60_000)), {"board_card", "plan_read"}),
    ],
    ids=["card", "section", "ready", "project", "comments", "card-and-section"],
)
def test_truncated_names_the_call_that_gives_each_cut_thing_whole(sazed, answer, calls):
    sazed.on("POST", "/work/start", answer)
    said = json.dumps(_start(card=f"item:{CARD}")["truncated"])
    assert {c for c in WHOLE_BY if re.search(rf"\b{c}\b", said)} == calls
    assert "plan_read" not in calls or "section" in said


@pytest.mark.parametrize(("sent", "shown"), [(None, BRANCH), ("feature/own", "feature/own")])
def test_the_card_always_carries_the_branch_to_work_on(sazed, sent, shown):
    answer = STARTED | {"taken": False, "card": CARD_VIEW | {"branch": sent}}
    sazed.on("POST", "/work/start", answer)
    assert _start(card=f"item:{CARD}", look=True)["card"]["branch"] == shown


def test_a_long_list_of_projects_stays_under_the_limit(sazed):
    lines = LINES | {"next": LINES["next"] | {"text": _long(600)}}
    sazed.on("POST", "/work/start", {"projects": _rows(100, lines)})
    out = _start(repo="owner/shared")
    assert _chars(out) < LIMIT
    assert out["truncated"]
    assert out["projects"][0]["slug"] == "p0"


@pytest.mark.parametrize(
    "given",
    [
        {"outcome": "shipped"},
        {"outcome": "shipped", "project_note": "The gate is hung.", "note_seen": SEEN},
        {"outcome": "in_review", "pr": "owner/trail#7"},
        {"outcome": "shipped", "changed": "The gate latches.", "checks": ["Pull the gate shut."]},
        {"outcome": "paused", "note": "Stopped at the latch."},
        {"outcome": "dropped", "note": "A stile does the job."},
    ],
    ids=lambda g: f"{g['outcome']}-{len(g)}",
)
def test_finish_posts_what_it_was_given(sazed, given):
    _finish(**given)
    assert sazed.calls == [("POST", "/work/finish")]
    body = _sent(sazed)
    assert body.pop("card").removeprefix("item:") == CARD
    assert body == {"session": SESSION} | given


@pytest.mark.parametrize("given", ["1a2b3c4d", "item:1a2b3c4d"])
def test_finish_looks_a_short_id_up_first(sazed, given):
    _finish(card=given)
    assert sazed.calls == [("GET", "/work/ids/1a2b3c4d"), ("POST", "/work/finish")]
    assert _sent(sazed)["card"].removeprefix("item:") == CARD


def test_finish_answers_the_card_the_project_and_the_notes_date(sazed):
    out = _finish(project_note="The gate is hung.")
    assert out["card"] == CARD_AFTER
    text = json.dumps(out)
    assert "trail" in text and NEWER_AT in text
    assert "The gate is hung." not in text
    assert not out.get("replaced")


def test_finish_says_which_note_was_replaced(sazed):
    replaced = {"text": "The posts are in.", "at": SEEN}
    sazed.on("POST", "/work/finish", FINISHED | {"replaced": replaced})
    assert _finish(project_note="The gate is hung.")["replaced"] == replaced


def test_finish_of_a_card_under_no_project_answers_the_card(sazed):
    sazed.on("POST", "/work/finish", {"card": CARD_AFTER, "project": None, "replaced": None})
    out = _finish()
    assert out["card"] == CARD_AFTER
    assert not out.get("project") and not out.get("replaced")


@pytest.mark.parametrize(
    ("has", "asked"),
    [({}, ["before", "after"]), ({"before": "/work/x/pictures/before"}, ["after"])],
    ids=["neither", "one-sent"],
)
def test_a_finish_that_says_what_changed_gives_the_commands_for_its_pictures(
    sazed, monkeypatch, has, asked
):
    monkeypatch.setattr(mcp_server.settings, "console_url", CONSOLE)
    result = {"changed": "The gate latches.", "checks": [], "before": None, "after": None} | has
    sazed.on("POST", "/work/finish", FINISHED | {"result": result})
    pictures = _finish(changed="The gate latches.")["pictures"]
    assert list(pictures) == asked
    for when, command in pictures.items():
        assert command.startswith("curl ") and ' -T "' in command
        assert command.endswith(f" {CONSOLE}/api/work/{CARD}/pictures/{when}")


@pytest.mark.parametrize("outcome", ["paused", "dropped"])
def test_work_that_stopped_asks_for_no_pictures(sazed, monkeypatch, outcome):
    monkeypatch.setattr(mcp_server.settings, "console_url", CONSOLE)
    result = {"changed": "The gate latches.", "checks": [], "before": None, "after": None}
    sazed.on("POST", "/work/finish", FINISHED | {"result": result})
    assert not _finish(outcome=outcome, note="Stopped.").get("pictures")


def test_no_picture_command_without_a_usable_console_url(sazed, monkeypatch):
    monkeypatch.setattr(mcp_server.settings, "console_url", "")
    result = {"changed": "The gate latches.", "checks": [], "before": None, "after": None}
    sazed.on("POST", "/work/finish", FINISHED | {"result": result})
    assert not _finish(changed="The gate latches.").get("pictures")


@pytest.mark.parametrize("result", [None, {"changed": None, "before": "/x", "after": None}])
def test_a_finish_that_says_nothing_changed_asks_for_no_pictures(sazed, result):
    sazed.on("POST", "/work/finish", FINISHED | {"result": result})
    assert not _finish().get("pictures")


def test_a_comment_is_answered_as_done_by_the_session(sazed):
    out = _answer()
    assert sazed.calls == [("POST", ANSWER)]
    assert _sent(sazed) == {"by": SESSION, "answer": "Brass.", "state": "done"}
    assert out == {"id": COMMENT, "state": "done"}


def test_a_comment_can_ask_with_choices(sazed):
    sazed.on("POST", ANSWER, _comment(state="asks"))
    out = _answer(answer="Which metal?", state="asks", choices=["Brass", "Iron"])
    assert _sent(sazed) == {
        "by": SESSION,
        "answer": "Which metal?",
        "state": "asks",
        "choices": ["Brass", "Iron"],
    }
    assert out == {"id": COMMENT, "state": "asks"}


def test_a_comment_can_say_it_failed(sazed):
    sazed.on("POST", ANSWER, _comment(state="failed"))
    assert _answer(state="failed") == {"id": COMMENT, "state": "failed"}
    assert _sent(sazed)["state"] == "failed"


@pytest.mark.parametrize(
    ("given", "short", "press"),
    [
        (f"item:{CARD}", None, f"item:{CARD}"),
        ("1a2b3c4d", "1a2b3c4d", f"item:{CARD}"),
        ("item:1a2b3c4d", "1a2b3c4d", f"item:{CARD}"),
        ("9f8e7d6c", "9f8e7d6c", f"job:{JOB}"),
    ],
)
def test_open_card_is_sent_as_press_with_its_full_id(sazed, given, short, press):
    _answer(open_card=given)
    looked_up = [("GET", f"/work/ids/{short}")] if short else []
    assert sazed.calls == [*looked_up, ("POST", ANSWER)]
    assert _sent(sazed)["press"] == press


@pytest.mark.parametrize(
    ("tool", "required", "optional"),
    [
        ("work_start", {"session"}, {"card", "project", "repo", "branch", "look", "take_over"}),
        (
            "work_finish",
            {"card", "outcome", "session"},
            {"pr", "note", "project_note", "note_seen", "changed", "checks"},
        ),
        ("work_comment", {"comment", "answer", "session"}, {"state", "choices", "open_card"}),
    ],
)
def test_each_tool_takes_the_arguments_of_the_contract(tool, required, optional):
    schema = _tool(tool).inputSchema
    assert set(schema["required"]) == required
    assert set(schema["properties"]) == required | optional


def test_outcome_and_state_are_closed_lists():
    outcome = _tool("work_finish").inputSchema["properties"]["outcome"]
    assert outcome["enum"] == ["shipped", "in_review", "paused", "dropped"]
    state = _tool("work_comment").inputSchema["properties"]["state"]
    assert set(state["enum"]) == {"done", "asks", "failed"}
    assert state["default"] == "done"


WHOLE = {
    "work_start": {"session": SESSION, "project": "trail"},
    "work_finish": {"card": "1a2b3c4d", "outcome": "shipped", "session": SESSION},
    "work_comment": {"comment": COMMENT, "answer": "Brass.", "session": SESSION},
}


@pytest.mark.parametrize(
    ("tool", "missing"),
    [
        ("work_start", "session"),
        ("work_finish", "card"),
        ("work_finish", "outcome"),
        ("work_finish", "session"),
        ("work_comment", "comment"),
        ("work_comment", "answer"),
        ("work_comment", "session"),
    ],
)
def test_a_missing_argument_is_refused_before_any_request(sazed, tool, missing):
    args = {k: v for k, v in WHOLE[tool].items() if k != missing}
    with pytest.raises(ToolError) as caught:
        asyncio.run(mcp.call_tool(tool, args))
    reason = str(caught.value)
    assert "Unknown tool" not in reason
    assert missing in reason and "required" in reason.lower()
    assert sazed.calls == []


@pytest.mark.parametrize(
    "extra",
    [{}, {"branch": BRANCH, "look": True, "take_over": True}],
    ids=["bare", "with-flags"],
)
def test_start_without_a_card_project_or_repo_is_refused(sazed, extra):
    reason = _refused(_start, **extra)
    assert all(word in reason for word in ("card", "project", "repo"))
    assert sazed.calls == []


@pytest.mark.parametrize("empty", [None, ""], ids=["absent", "empty"])
@pytest.mark.parametrize(
    ("outcome", "needs"), [("in_review", "pr"), ("paused", "note"), ("dropped", "note")]
)
def test_an_outcome_without_what_it_needs_is_refused(sazed, outcome, needs, empty):
    given = {"card": "1a2b3c4d", "outcome": outcome, needs: empty}
    reason = _refused(_finish, **given, project_note="The gate waits.")
    assert outcome in reason and needs in reason.split()
    assert sazed.calls == []


@pytest.mark.parametrize("call", [_start, _finish, _answer], ids=["start", "finish", "comment"])
def test_an_empty_session_is_refused_before_any_request(sazed, call):
    extra = {"project": "trail"} if call is _start else {}
    assert "session" in _refused(call, session="", **extra)
    assert sazed.calls == []


def _fails(sazed, path: str, call, status: int, detail, **kwargs) -> str:
    sazed.on("POST", path, {"detail": detail}, status)
    reason = _refused(call, **kwargs)
    assert sazed.calls == [("POST", path)]
    return reason


@pytest.mark.parametrize(
    ("status", "detail", "given"),
    [
        (404, f"no card item:{CARD}", {"repo": "owner/trail"}),
        (404, "no project 'nope'", {"project": "nope"}),
        (422, "start needs a project, a repo or a card", {"repo": "owner/trail"}),
    ],
)
def test_why_work_did_not_start_reaches_the_agent_whole(sazed, status, detail, given):
    assert _fails(sazed, "/work/start", _start, status, detail, **given) == detail


@pytest.mark.parametrize("repo", ["owner/none", "none"])
def test_a_repo_with_no_project_points_at_board_projects(sazed, repo):
    detail = f"no active project holds the repo '{repo}'; name one with project"
    reason = _fails(sazed, "/work/start", _start, 404, detail, repo=repo)
    assert reason.startswith(detail)
    assert reason.rstrip(". ").endswith("board_projects lists the slugs")


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (404, f"no card item:{CARD}"),
        (409, "the card is now another session's: painter"),
        (409, "the card is already done, so it can't be finished as paused"),
        (422, "the card is under no project, so project_note has nowhere to go"),
    ],
)
def test_why_work_did_not_finish_reaches_the_agent_whole(sazed, status, detail):
    assert _fails(sazed, "/work/finish", _finish, status, detail) == detail


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (404, f"no comment {COMMENT}"),
        (409, "the comment is closed"),
        (409, "Pryce answered 'Brass' since; read the comment again"),
        (422, "choices go with state asks"),
    ],
)
def test_why_a_comment_was_not_answered_reaches_the_agent_whole(sazed, status, detail):
    assert _fails(sazed, ANSWER, _answer, status, detail) == detail


@pytest.mark.parametrize(
    ("path", "call", "kwargs"),
    [
        ("/work/start", _start, {"project": "trail"}),
        ("/work/finish", _finish, {}),
        (ANSWER, _answer, {}),
    ],
    ids=["start", "finish", "comment"],
)
def test_a_422_field_list_reads_as_a_clause(sazed, path, call, kwargs):
    detail = [{"loc": ["body", "session"], "msg": "String should have at most 80 characters"}]
    reason = _fails(sazed, path, call, 422, detail, **kwargs)
    assert reason == "session: String should have at most 80 characters"


def test_a_note_that_moved_on_comes_back_whole_and_is_not_sent_again(sazed):
    newer = _long(1_200)
    conflict = {
        "detail": "The project note changed since you read it",
        "latest_update": newer,
        "latest_update_at": NEWER_AT,
    }
    sazed.on("POST", "/work/finish", conflict, 409)
    reason = _refused(_finish, project_note="Painted.", note_seen=SEEN)
    assert "changed since you read it" in reason
    assert newer in reason and NEWER_AT in reason
    assert sazed.calls == [("POST", "/work/finish")]


@pytest.mark.parametrize(
    "given",
    [
        {"outcome": "shipped"},
        {"outcome": "in_review", "pr": "owner/trail#7"},
        {"outcome": "paused", "note": "Stopped at the latch."},
        {"outcome": "dropped", "note": "A stile does the job."},
    ],
    ids=lambda g: g["outcome"],
)
def test_note_seen_is_not_sent_without_a_project_note(sazed, given):
    _finish(**given, note_seen=SEEN)
    assert "note_seen" not in _sent(sazed)


CARD_CALLS = {
    "start": lambda card: _start(card=card, project="trail"),
    "finish": lambda card: _finish(card=card),
    "comment": lambda card: _answer(open_card=card),
}


@pytest.mark.parametrize("tool", CARD_CALLS)
def test_a_short_id_no_card_starts_with_says_so_and_writes_nothing(sazed, tool):
    reason = _refused(CARD_CALLS[tool], card="00000000")
    assert reason == "No card id starts with 00000000"
    assert sazed.calls == [("GET", "/work/ids/00000000")]


@pytest.mark.parametrize("tool", CARD_CALLS)
def test_a_short_id_of_two_cards_names_both_and_writes_nothing(sazed, tool):
    reason = _refused(CARD_CALLS[tool], card="deadbeef")
    for twin in TWINS:
        assert twin["id"] in reason and twin["title"] in reason
    assert sazed.calls == [("GET", "/work/ids/deadbeef")]


@pytest.mark.parametrize("given", ["9f8e7d6c", "item:9f8e7d6c", f"job:{JOB}"])
@pytest.mark.parametrize("tool", ["start", "finish"])
def test_a_job_card_is_neither_started_nor_finished(sazed, tool, given):
    assert "job" in _refused(CARD_CALLS[tool], card=given)
    assert sazed.writes == []


HOSTILE = [
    "1a2b3c4",
    "1a2b3c4d5",
    "1a2b3c4d/..",
    "../1a2b3c4d",
    "1a2b3c4d/../../jobs",
    "1a2b3c4d?x=1",
    "1a2b3c4d#x",
    "1a2b3c4d\n",
    "1a2b3c4d%2f..",
    "1a2b3c4d\\..",
    "1a2b3c4d\x00",
    "\uff11a2b3c4d",
    "%2e%2e",
    "dispatch:1a2b3c4d",
    "item:../1a2b",
    "http://evil.test/1a2b3c4d",
    f"item:{CARD}/..",
    f"item:{CARD}?x=1",
    f"item:{CARD}\n",
    f"{CARD}/../../jobs",
]


@pytest.mark.parametrize("value", HOSTILE)
@pytest.mark.parametrize("tool", CARD_CALLS)
def test_a_hostile_card_id_reaches_no_url(sazed, tool, value):
    _refused(CARD_CALLS[tool], card=value)
    assert sazed.calls == []


@pytest.mark.parametrize(
    "value",
    [
        "1a2b3c4d",
        f"item:{CARD}",
        "..",
        "../../work/finish",
        f"{COMMENT}/..",
        f"{COMMENT}/undo",
        f"{COMMENT}?x=1",
        f"{COMMENT}#x",
        f"{COMMENT}\n",
        f"{COMMENT}%2f..",
        "http://evil.test/x",
    ],
)
def test_a_comment_id_that_is_no_full_uuid_reaches_no_url(sazed, value):
    _refused(_answer, comment=value)
    assert sazed.calls == []


@pytest.mark.parametrize("key", ["project", "repo"])
def test_a_project_or_repo_value_reaches_no_url(sazed, key):
    try:
        _start(**{key: "../jobs/x?y=1#z"})
    except ToolError:
        pass
    assert all(str(r.url) == f"{SAZED}/work/start" for r in sazed.requests)


@pytest.mark.parametrize(
    "answered",
    [f"item:../../jobs/{JOB}/approve", f"item:{CARD}?x=1", "item:1a2b3c4d", ".."],
)
@pytest.mark.parametrize("tool", CARD_CALLS)
def test_an_id_sazed_answers_with_is_checked_before_it_is_used(sazed, tool, answered):
    sazed.on("GET", "/work/ids/1a2b3c4d", {"id": answered})
    _refused(CARD_CALLS[tool], card="1a2b3c4d")
    assert sazed.calls == [("GET", "/work/ids/1a2b3c4d")]


def test_the_instructions_put_start_and_finish_ahead_of_the_other_board_rules():
    text = mcp.instructions
    assert "work_start" in text and "work_finish" in text
    assert "first edit" in text
    later = ("plan_read", "plan_save", "board_file_card", "board_approve_plan", "board_start_card")
    for name in (n for n in later if n in text):
        assert text.index("work_start") < text.index(name), name
        assert text.index("work_finish") < text.index(name), name


def test_the_instructions_did_not_grow():
    assert len(mcp.instructions) <= BASE_INSTRUCTIONS_CHARS


@pytest.mark.parametrize(
    "kept", ["CT 108", "confirm", "approval", "Pryce's call", "triage", "withdraw"]
)
def test_the_instructions_keep_what_is_pryces_call(kept):
    assert kept in " ".join(mcp.instructions.split())


def _description(tool: str) -> str:
    return " ".join(_tool(tool).description.split())


@pytest.mark.parametrize(
    ("tool", "name"),
    [
        ("work_start", "work_comment"),
        ("work_start", "take_over"),
        ("work_start", "held_by"),
        ("work_start", "board_approve_plan"),
        ("work_start", "board_list"),
        ("work_start", "board_file_card"),
        ("work_start", "board_project"),
        ("work_start", "card.branch"),
        ("work_finish", "note_seen"),
        ("work_finish", "latest_update_at"),
        ("work_finish", "pictures"),
        ("work_finish", "work_start"),
    ],
)
def test_each_docstring_carries_the_names_the_agent_needs(tool, name):
    assert re.search(rf"(?<!\w){re.escape(name)}(?!\w)", _description(tool))
