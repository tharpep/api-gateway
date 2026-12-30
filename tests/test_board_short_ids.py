"""Every tool that takes a card id takes its first 8 hex characters too."""

import asyncio
import re

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from app import mcp_server

CARD = "1a2b3c4d-33ac-4055-aa8c-8c1f7b5541a7"
OTHER = "5e6f7a8b-33ac-4055-aa8c-8c1f7b5541a7"
JOB = "9f8e7d6c-0000-4000-8000-000000000002"
TWINS = [
    {"id": "item:deadbeef-0000-4000-8000-000000000001", "title": "Paint the gate"},
    {"id": "job:deadbeef-0000-4000-8000-000000000002", "title": "Mend the fence"},
]

ITEM_TOOLS = {
    "board_move_card": (
        lambda c: mcp_server.board_move_card(c, None),
        ("PATCH", f"/backlog/{CARD}"),
    ),
    "board_update_card": (
        lambda c: mcp_server.board_update_card(c, note="n"),
        ("PATCH", f"/backlog/{CARD}"),
    ),
    "board_approve_plan": (
        lambda c: mcp_server.board_approve_plan(c, "orch"),
        ("POST", f"/backlog/{CARD}/approve-plan"),
    ),
    "board_start_card": (
        lambda c: mcp_server.board_start_card(c, "orch"),
        ("POST", f"/backlog/{CARD}/start"),
    ),
}
ALL_TOOLS = ["board_card", "board_update_cards", *ITEM_TOOLS]

HOSTILE = [
    "1a2b3c4",
    "1a2b3c4d5",
    "1a2b3c4g",
    "1a2b3c4d/..",
    "../1a2b3c4d",
    "1a2b3c4d/../../jobs",
    "1a2b3c4d/approve",
    "1a2b3c4d?x=1",
    "1a2b3c4d#x",
    "1a2b3c4d\n",
    "1a2b3c4\n",
    "1a2b3c4d%2f..",
    "%2e%2e",
    "1a2b3c4d\\..",
    " 1a2b3c4d",
    "1a2b 3c4d",
    "1a2b3c4d\x00",
    "\uff11a2b3c4d",
    "\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18",
    "item:item:1a2b3c4d",
    "dispatch:1a2b3c4d",
    "item:../1a2b",
    "http://evil.test/1a2b3c4d",
]


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def sazed(routes):
    routes.on("GET", "/work/ids/1a2b3c4d", {"id": f"item:{CARD}"})
    routes.on("GET", "/work/ids/9f8e7d6c", {"id": f"job:{JOB}"})
    routes.on("GET", "/work/ids/00000000", {"detail": "No card starts with 00000000"}, 404)
    routes.on(
        "GET",
        "/work/ids/deadbeef",
        {"detail": "2 cards start with deadbeef", "candidates": TWINS},
        409,
    )
    routes.on("GET", f"/board/item:{CARD}", {"id": f"item:{CARD}", "title": "Hang the gate"})
    routes.on("GET", f"/board/job:{JOB}", {"id": f"job:{JOB}", "title": "Count the posts"})
    for uuid in (CARD, OTHER):
        routes.on("PATCH", f"/backlog/{uuid}", {"id": uuid, "title": "t", "status": "new"})
    for step in ("approve-plan", "start"):
        routes.on("POST", f"/backlog/{CARD}/{step}", {"changed": True, "card": {}})
    return routes


def _refused(tool: str, card_id: str) -> str:
    """The reason the tool gives for not doing its work on this card id."""
    if tool == "board_update_cards":
        out = _run(mcp_server.board_update_cards([{"card_id": card_id, "note": "n"}]))
        [result] = out["results"]
        assert result["ok"] is False, result
        return result["error"]
    call = mcp_server.board_card if tool == "board_card" else ITEM_TOOLS[tool][0]
    with pytest.raises(ToolError) as caught:
        _run(call(card_id))
    return str(caught.value)


@pytest.mark.parametrize("given", ["1a2b3c4d", "item:1a2b3c4d"])
@pytest.mark.parametrize("tool", ITEM_TOOLS)
def test_a_short_id_is_looked_up_once_and_writes_to_the_full_card(sazed, tool, given):
    call, write = ITEM_TOOLS[tool]
    _run(call(given))
    assert sazed.calls == [("GET", "/work/ids/1a2b3c4d"), write]


@pytest.mark.parametrize(
    ("given", "short", "full"),
    [
        ("1a2b3c4d", "1a2b3c4d", f"item:{CARD}"),
        ("item:1a2b3c4d", "1a2b3c4d", f"item:{CARD}"),
        ("9f8e7d6c", "9f8e7d6c", f"job:{JOB}"),
        ("job:9f8e7d6c", "9f8e7d6c", f"job:{JOB}"),
    ],
)
def test_board_card_takes_a_short_id_of_an_item_or_a_job(sazed, given, short, full):
    out = _run(mcp_server.board_card(given))
    assert out["id"] == full
    assert sazed.calls == [("GET", f"/work/ids/{short}"), ("GET", f"/board/{full}")]
    kind, _, uuid = full.partition(":")
    assert out["open_url"].endswith(f"?open={'backlog' if kind == 'item' else 'job'}:{uuid}")


def test_a_batch_entry_takes_a_short_id(sazed):
    out = _run(mcp_server.board_update_cards([{"card_id": "1a2b3c4d", "note": "n"}]))
    assert out == {"results": [{"id": "1a2b3c4d", "ok": True}]}
    assert sazed.calls == [("GET", "/work/ids/1a2b3c4d"), ("PATCH", f"/backlog/{CARD}")]


def test_the_batch_tool_is_described_as_taking_short_ids():
    tools = asyncio.run(mcp_server.mcp.list_tools())
    description = next(t for t in tools if t.name == "board_update_cards").description
    assert re.search(r"short id|8 (hex|characters)|first 8", description)


@pytest.mark.parametrize("given", [CARD, f"item:{CARD}"])
@pytest.mark.parametrize("tool", ITEM_TOOLS)
def test_a_full_id_costs_no_extra_request(sazed, tool, given):
    call, write = ITEM_TOOLS[tool]
    _run(call(given))
    assert sazed.calls == [write]


@pytest.mark.parametrize("full", [f"item:{CARD}", f"job:{JOB}"])
def test_board_card_with_a_full_id_makes_one_request(sazed, full):
    _run(mcp_server.board_card(full))
    assert sazed.calls == [("GET", f"/board/{full}")]


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_a_short_id_no_card_starts_with_says_so_and_does_nothing(sazed, tool):
    assert "No card starts with 00000000" in _refused(tool, "00000000")
    assert sazed.calls == [("GET", "/work/ids/00000000")]


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_a_short_id_of_two_cards_names_both_and_does_nothing(sazed, tool):
    reason = _refused(tool, "deadbeef")
    for twin in TWINS:
        assert twin["id"].partition(":")[2] in reason
        assert twin["title"] in reason
    assert sazed.calls == [("GET", "/work/ids/deadbeef")]


@pytest.mark.parametrize("given", ["9f8e7d6c", "item:9f8e7d6c", "job:9f8e7d6c"])
@pytest.mark.parametrize("tool", [*ITEM_TOOLS, "board_update_cards"])
def test_a_short_id_of_a_job_card_changes_nothing(sazed, tool, given):
    assert "job" in _refused(tool, given)
    assert sazed.writes == []


@pytest.mark.parametrize("value", HOSTILE)
@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_a_hostile_short_id_reaches_no_url(sazed, tool, value):
    _refused(tool, value)
    assert sazed.calls == []


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_an_uppercase_short_id_never_reaches_a_url_as_given(sazed, tool):
    try:
        if tool == "board_update_cards":
            _run(mcp_server.board_update_cards([{"card_id": "1A2B3C4D", "note": "n"}]))
        elif tool == "board_card":
            _run(mcp_server.board_card("1A2B3C4D"))
        else:
            _run(ITEM_TOOLS[tool][0]("1A2B3C4D"))
    except ToolError:
        pass
    assert not any("1A2B3C4D" in str(r.url) for r in sazed.requests)


@pytest.mark.parametrize(
    "answer",
    [
        f"item:../../jobs/{JOB}/approve",
        f"item:{CARD}/../../jobs/{JOB}/approve",
        f"item:{CARD}?x=1",
        "item:1a2b3c4d",
        "..",
    ],
)
@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_an_id_sazed_answers_with_is_checked_before_it_reaches_a_url(sazed, tool, answer):
    sazed.on("GET", "/work/ids/1a2b3c4d", {"id": answer})
    _refused(tool, "1a2b3c4d")
    assert sazed.calls == [("GET", "/work/ids/1a2b3c4d")]


@pytest.mark.parametrize("tool", ["board_approve_plan", "board_start_card"])
def test_a_bad_agent_is_refused_before_a_short_id_is_looked_up(sazed, tool):
    with pytest.raises(ToolError, match="^agent must be"):
        _run(getattr(mcp_server, tool)("1a2b3c4d", "Orch Bot"))
    assert sazed.calls == []


def test_a_batch_with_short_ids_mixed_in_applies_the_good_ones_in_order(sazed):
    entries = [
        {"card_id": f"item:{CARD}", "note": "first"},
        {"card_id": "item:1a2b3c4d", "rank": 1},
        {"card_id": "00000000", "note": "n"},
        {"card_id": "deadbeef", "note": "n"},
        {"card_id": "9f8e7d6c", "note": "n"},
        {"card_id": "1a2b3c4d/..", "note": "n"},
        {"card_id": OTHER, "note": "last"},
    ]
    results = _run(mcp_server.board_update_cards(entries))["results"]
    assert [r["id"] for r in results] == [e["card_id"] for e in entries]
    assert [r["ok"] for r in results] == [True, True, False, False, False, False, True]
    assert "Paint the gate" in results[3]["error"] and "Mend the fence" in results[3]["error"]
    assert sazed.writes == [
        ("PATCH", f"/backlog/{CARD}", {"note": "first"}),
        ("PATCH", f"/backlog/{CARD}", {"rank": 1}),
        ("PATCH", f"/backlog/{OTHER}", {"note": "last"}),
    ]
    looked_up = [path for _, path in sazed.calls if path.startswith("/work/")]
    assert sorted(looked_up) == [
        f"/work/ids/{short}" for short in ("00000000", "1a2b3c4d", "9f8e7d6c", "deadbeef")
    ]
