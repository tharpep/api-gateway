"""The three lines an agent reads for a project (app/project_lines.py)."""

import pytest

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


def read(**change):
    return as_text({"group": "you", "landed": LANDED, "half": HALF, "next": NEXT} | change)


def test_the_three_lines_read_as_text():
    assert read() == {
        "landed": "Boats float, and 6 more, 23 to 30 Dec",
        "half": "Oars fit, and 2 more, 2 moving",
        "next": "merge: Sails up, waiting since 22 Dec (item:3)",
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
    ],
)
def test_half_done_says_how_it_stands(change, expected):
    assert read(half=HALF | change)["half"] == expected


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"act": "resume"}, "pick up: Sails up, stopped since 22 Dec (item:3)"),
        ({"act": "plan", "since": None}, "read the plan for: Sails up (item:3)"),
        (
            {"act": "split", "since": None, "card_id": None, "workstream_id": "s1"},
            "split into cards: Sails up",
        ),
        (
            {"act": "split", "since": None, "card_id": None, "text": "No steps yet"},
            "add its first steps: No steps yet",
        ),
        (
            {"act": "unpark", "since": None, "card_id": None, "text": "3 parked cards"},
            "bring back or drop: 3 parked cards",
        ),
        (
            {"act": "wait", "since": None, "card_id": None, "text": "It is moving"},
            "nothing: It is moving",
        ),
        ({"act": "brand_new", "since": None}, "brand_new: Sails up (item:3)"),
    ],
)
def test_next_says_what_to_do(change, expected):
    assert read(next=NEXT | change)["next"] == expected


def test_empty_lines_say_so():
    lines = read(landed=None, half=None)
    assert (lines["landed"], lines["half"]) == ("nothing yet", "nothing")


def test_an_older_sazed_sends_no_lines():
    assert as_text(None) is None
