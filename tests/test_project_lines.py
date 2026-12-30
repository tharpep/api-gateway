"""The three lines an agent reads for a project (app/project_lines.py), and the tools with them."""

import asyncio

import pytest

from app import mcp_server
from app.mcp_server import mcp
from app.project_lines import as_text

LANDED = {
    "text": "Boats float",
    "card_id": "item:1",
    "count": 7,
    "from": "2026-12-23",
    "to": "2026-12-30",
}
HALF = {
    "text": "Oars fit",
    "card_id": "item:2",
    "count": 3,
    "moving": 2,
    "state": "moving",
    "since": "2026-12-27",
}
NEXT = {
    "text": "Sails up",
    "act": "merge",
    "card_id": "item:3",
    "workstream_id": None,
    "since": "2026-12-22",
}
NO_CARD = {"since": None, "card_id": None}


def lines(**change):
    return {"group": "you", "landed": LANDED, "half": HALF, "next": NEXT} | change


def read(state="active", **change):
    return as_text({"state": state, "lines": lines(**change)})


def test_the_three_lines_read_as_text():
    assert read() == {
        "landed": "Boats float, and 6 more, 23 to 30 Dec",
        "half": "Oars fit, and 2 more, 2 moving",
        "next": "waits for Pryce to merge: Sails up, since 22 Dec (item:3)",
    }


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"from": "2026-11-28", "to": "2026-12-01"}, "Boats float, and 6 more, 28 Nov to 1 Dec"),
        ({"from": "2026-12-30", "count": 1}, "Boats float, 30 Dec"),
        ({"count": 0, "from": None, "to": None}, "Boats float, a step with no date"),
    ],
)
def test_landed_says_when(change, expected):
    assert read(landed=LANDED | change)["landed"] == expected


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"state": "stopped", "moving": 0}, "Oars fit, and 2 more, stopped since 27 Dec"),
        ({"state": "stopped", "count": 1, "since": None}, "Oars fit, stopped"),
        ({"state": "yours", "count": 1}, "Oars fit, also waiting for Pryce"),
        (
            {"state": "stopped", "count": 1, "text": "Things only you can do"},
            "hand steps only Pryce can do, stopped since 27 Dec",
        ),
    ],
)
def test_half_done_says_how_it_stands(change, expected):
    assert read(half=HALF | change)["half"] == expected


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"act": "answer"}, "waits for Pryce to answer: Sails up, since 22 Dec (item:3)"),
        ({"act": "resume"}, "pick up: Sails up, stopped since 22 Dec (item:3)"),
        ({"act": "start", "since": None}, "start: Sails up (item:3)"),
        ({"act": "plan", "since": None}, "a plan waits for Pryce's yes: Sails up (item:3)"),
        ({"act": "ask", "since": None}, "needs a plan: Sails up (item:3)"),
        ({"act": "close", "since": None}, "check it shipped, then close: Sails up (item:3)"),
        (
            {"act": "hand", "since": None, "text": "Whatever the page calls it"},
            "hand steps only Pryce can do (item:3)",
        ),
        (
            {"act": "close_step", "workstream_id": "s1"} | NO_CARD,
            "every card is done, close the step: Sails up (step s1)",
        ),
        (
            {"act": "split", "workstream_id": "s1"} | NO_CARD,
            "split into cards: Sails up (step s1)",
        ),
        ({"act": "split", "text": "No steps yet"} | NO_CARD, "add its first steps"),
        (
            {"act": "unpark", "text": "3 parked cards", "workstream_id": "s1"} | NO_CARD,
            "3 parked cards; bringing them back or dropping them is Pryce's call (step s1)",
        ),
        ({"act": "wait", "text": "It is moving"} | NO_CARD, "nothing, it is moving"),
        (
            {"act": "finish", "text": "Nothing left"} | NO_CARD,
            "nothing left; finishing the project is Pryce's call",
        ),
        ({"act": "brand_new", "since": None}, "brand_new: Sails up (item:3)"),
    ],
)
def test_next_says_what_to_do_and_what_is_pryces(change, expected):
    assert read(next=NEXT | change)["next"] == expected


@pytest.mark.parametrize(("state", "word"), [("active", "parked"), ("paused", "paused")])
def test_a_resting_project_does_not_read_as_work_to_pick_up(state, word):
    start = NEXT | {"act": "start", "since": None}
    out = read(state=state, group="rest", next=start)
    assert out["next"] == f"{word}; first when it resumes: start: Sails up (item:3)"


def test_a_merge_on_a_resting_project_does_not_wait_for_it_to_resume():
    out = read(state="paused", group="rest")
    assert out["next"] == "paused; waits for Pryce to merge: Sails up, since 22 Dec (item:3)"


@pytest.mark.parametrize("state", ["done", "dropped"])
def test_a_finished_or_dropped_project_has_nothing_next(state):
    assert set(read(state=state, group="rest")) == {"landed", "half"}


def test_empty_lines_say_so():
    out = read(landed=None, half=None)
    assert (out["landed"], out["half"]) == ("nothing yet", "nothing")


def test_a_project_without_a_next_still_reads():
    assert "next" not in read(next=None)


def test_an_older_sazed_sends_no_lines():
    assert as_text({"state": "active"}) is None


@pytest.mark.parametrize(
    ("tool", "args"), [("board_projects", {}), ("board_project", {"slug": "boats"})]
)
def test_both_project_tools_give_the_lines(monkeypatch, tool, args):
    project = {"slug": "boats", "state": "active", "workstreams": [], "lines": lines()}

    async def sazed(method, path, body=None):
        return {"projects": [project]} if path == "/board/projects" else project

    monkeypatch.setattr(mcp_server, "_sazed", sazed)
    out = asyncio.run(mcp.call_tool(tool, args)).structuredContent
    found = out["projects"][0] if "projects" in out else out
    assert found["lines"] == read()
