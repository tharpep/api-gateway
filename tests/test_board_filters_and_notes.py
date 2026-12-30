"""Board filters, filing a loose idea, and saying which project note was read."""

import asyncio

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from app import mcp_server
from app.mcp_server import mcp

STEP_TRAIL = "0b6c5a0e-1f0e-4f6e-9a39-7d8d9a3c1d11"
STEP_BOATS = "7048f9ca-33ac-4055-aa8c-8c1f7b5541a7"
STEP_WEB = "3c9d1f2a-33ac-4055-aa8c-8c1f7b5541a7"


def _card(cid: str, title: str, stage: str, step: str | None, **fields) -> dict:
    """A card with the fields Sazed's GET /board sends, which hold no summary, why or note."""
    kind = cid.partition(":")[0]
    return {
        "id": cid,
        "kind": kind,
        "source": "backlog" if kind == "item" else "jobs",
        "title": title,
        "short": None,
        "stage": stage,
        "next": "Ready to start",
        "updated_at": "2026-12-20T10:00:00Z",
        "done_at": None,
        "repo": None,
        "item_type": "planned" if kind == "item" else None,
        "effort": None,
        "impact": None,
        "rank": None,
        "about": None,
        "workstream_id": step,
        "plan_id": None,
        "plan_section": None,
        "plan_version": None,
        "part": None,
        "session_link": None,
        "plan_approval": None,
        "started": None,
        "actions": [],
        "job_id": None,
        "job_status": None,
        "ci_state": None,
        "fix_count": 0,
        "pr_number": None,
        "pr_url": None,
        "pr_draft": False,
        "pr": None,
        "moved_at": None,
        "tier": None,
        "ready": False,
        **fields,
    }


CARDS = [
    _card("item:c1", "Paint the gate", "next", STEP_TRAIL, repo="trail"),
    _card("item:c2", "Hang the Gate", "doing", STEP_TRAIL, repo="trail"),
    _card(
        "item:c3",
        "Mend the sail",
        "next",
        STEP_BOATS,
        repo="boats",
        next="Waiting on the varnish",
        about="Stitch the torn canvas",
    ),
    _card("item:c4", "Gate for the jetty", "next", STEP_BOATS, short="Feet stay dry at landing"),
    _card("job:c5", "Look into gates", "next", None),
]
PROJECTS = [
    {
        "slug": slug,
        "title": slug.title(),
        "state": "active",
        "rank": rank,
        "repos": repos,
        "latest_update_at": f"2026-12-0{rank}T10:00:00Z",
        "workstreams": [{"id": step, "title": "Step", "position": 1, "status": "next"}],
    }
    for rank, (slug, step, repos) in enumerate(
        [
            ("trail", STEP_TRAIL, ["owner/trail", "owner/shared"]),
            ("boats", STEP_BOATS, ["owner/boats", "owner/shared"]),
            ("trail-web", STEP_WEB, ["owner/Trail-Web"]),
        ],
        start=1,
    )
]


def _row(rid: str, title: str, step: str | None, **fields) -> dict:
    """A card as Sazed's GET /backlog sends it."""
    return {
        "id": rid,
        "type": "planned",
        "title": title,
        "summary": "",
        "why": "",
        "note": None,
        "status": "parked",
        "workstream_id": step,
        "repos": [],
        "short": None,
        "rank": None,
        **fields,
    }


PARKED = [
    _row("p1", "Oil the gate", STEP_TRAIL),
    _row(
        "p2",
        "Tar the hull",
        STEP_BOATS,
        summary="Stops the leak",
        why="Rain gets in",
        note="Waits for a warm day",
    ),
    _row("p3", "A gate someday", None),
]
BOARD = {
    "stages": ["inbox", "next", "doing", "needs_me", "done"],
    "counts": {"next": 4, "doing": 1},
    "cards": CARDS,
    "next_ready": 0,
}


@pytest.fixture
def board(routes):
    routes.on("GET", "/board", BOARD)
    routes.on("GET", "/board/projects", {"projects": PROJECTS})
    for project in PROJECTS:
        step = project["workstreams"][0]
        cards = [c for c in CARDS if c["workstream_id"] == step["id"]]
        full = project | {"workstreams": [step | {"cards": cards}]}
        routes.on("GET", f"/board/projects/{project['slug']}", full)
    routes.on("GET", "/backlog", {"items": PARKED})
    return routes


def _ids(**kwargs) -> list[str]:
    return [c["id"] for c in asyncio.run(mcp_server.board_list(**kwargs))["cards"]]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"project": "trail"}, ["item:c1", "item:c2"]),
        ({"text": "gate"}, ["item:c1", "item:c2", "item:c4", "job:c5"]),
        ({"text": "GATE"}, ["item:c1", "item:c2", "item:c4", "job:c5"]),
        ({"project": "trail", "text": "paint"}, ["item:c1"]),
        ({"project": "boats", "stage": "next"}, ["item:c3", "item:c4"]),
        ({"project": "boats", "stage": "doing", "text": "gate"}, []),
        ({"text": "no such words"}, []),
    ],
)
def test_board_list_narrows_by_project_and_text(board, args, expected):
    assert _ids(**args) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("feet", ["item:c4"]),
        ("LANDING", ["item:c4"]),
        ("varnish", []),
        ("canvas", []),
        ("boats", []),
    ],
)
def test_on_the_default_view_text_matches_the_title_and_the_short_name(board, text, expected):
    assert _ids(text=text) == expected


@pytest.mark.parametrize("view", ["done", "dismissed", "parked"])
@pytest.mark.parametrize("text", ["hull", "leak", "RAIN", "warm"])
def test_in_a_closed_view_text_matches_the_title_summary_why_and_note(board, view, text):
    assert _ids(view=view, text=text) == ["item:p2"]


def test_board_list_is_described_by_what_text_matches():
    tools = asyncio.run(mcp.list_tools())
    description = next(t for t in tools if t.name == "board_list").description
    assert all(word in description for word in ("short", "summary", "why", "note"))


def _closed(routes, view: str, rows: int, **kwargs) -> dict:
    items = [_row(f"r{i}", "Coil the rope", None) for i in range(rows - 1)]
    routes.on("GET", "/backlog", {"items": [*items, _row("last", "Oil the gate", None)]})
    return asyncio.run(mcp_server.board_list(view=view, **kwargs))


@pytest.mark.parametrize("args", [{}, {"text": "gate"}], ids=["all", "filtered"])
@pytest.mark.parametrize("view", ["done", "dismissed", "parked"])
def test_a_closed_view_that_filled_its_500_rows_says_older_ones_were_left(routes, view, args):
    out = _closed(routes, view, 500, **args)
    assert "older" in out["truncated"].lower()
    assert len(out["cards"]) == (1 if args else 500)


@pytest.mark.parametrize("args", [{}, {"text": "gate"}], ids=["all", "filtered"])
def test_a_closed_view_under_500_rows_is_not_marked(routes, args):
    assert "truncated" not in _closed(routes, "done", 499, **args)


def test_a_filtered_card_carries_the_same_fields_as_an_unfiltered_one(board):
    whole = asyncio.run(mcp_server.board_list())["cards"]
    narrowed = asyncio.run(mcp_server.board_list(project="trail"))["cards"]
    assert narrowed == whole[:2]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"project": "trail"}, ["item:p1"]),
        ({"text": "gate"}, ["item:p1", "item:p3"]),
        ({"project": "boats", "text": "gate"}, []),
    ],
)
def test_the_filters_apply_to_parked_cards_too(board, args, expected):
    assert _ids(view="parked", **args) == expected


@pytest.mark.parametrize(
    "args",
    [{"project": "../jobs"}, {"project": "trail?all=1"}, {"text": "../jobs#x&view=all"}],
)
def test_a_filter_value_reaches_no_url(board, args):
    try:
        asyncio.run(mcp_server.board_list(**args))
    except ToolError:
        pass
    for request in board.requests:
        assert request.url.path in ("/board", "/board/projects")
        assert request.url.query in (b"", b"all=true")


def _projects(**kwargs) -> list[dict]:
    return asyncio.run(mcp_server.board_projects(**kwargs))["projects"]


@pytest.mark.parametrize(
    ("repo", "expected"),
    [
        ("owner/trail", ["trail"]),
        ("trail", ["trail"]),
        ("someone-else/TRAIL", ["trail"]),
        ("owner/trail-web", ["trail-web"]),
        ("owner/shared", ["trail", "boats"]),
        ("owner/trai", []),
        ("owner/none", []),
    ],
)
def test_board_projects_matches_a_repo_on_its_bare_name_in_any_case(board, repo, expected):
    assert [p["slug"] for p in _projects(repo=repo)] == expected


@pytest.mark.parametrize("key", ["repos", "latest_update_at"])
def test_the_project_summaries_carry_repos_and_the_notes_date(board, key):
    assert [p[key] for p in _projects()] == [p[key] for p in PROJECTS]
    one = asyncio.run(mcp_server.board_project("trail"))
    assert one[key] == PROJECTS[0][key]


def test_the_repo_filter_applies_to_the_full_list(board):
    assert _projects(repo="owner/boats", detail="full") == [PROJECTS[1]]


def test_the_repo_filter_still_asks_for_closed_projects(board):
    _projects(repo="owner/boats", include_closed=True)
    assert [r.url.query.decode() for r in board.requests] == ["all=true"]


def test_a_repo_value_reaches_no_url(board):
    assert _projects(repo="../jobs?x=1#y") == []
    assert [str(r.url) for r in board.requests] == ["http://sazed.test/board/projects"]


def _schema(tool: str) -> dict:
    return next(t for t in asyncio.run(mcp.list_tools()) if t.name == tool).inputSchema


def test_only_a_title_is_needed_to_file_a_card():
    assert _schema("board_file_card")["required"] == ["title"]


def test_a_loose_idea_is_filed_without_a_step(routes):
    routes.on("POST", "/backlog", {"id": "new", "title": "A loose idea", "status": "new"}, 201)
    out = asyncio.run(mcp_server.board_file_card("A loose idea", type="idea"))
    [(_, _, body)] = routes.writes
    assert body.get("workstream_id") is None
    assert body["title"] == "A loose idea" and body["type"] == "idea"
    assert out == {"id": "new", "title": "A loose idea", "status": "new"}


@pytest.mark.parametrize("step", [None, STEP_TRAIL])
def test_a_plan_section_without_a_plan_is_refused_with_the_reason(routes, step):
    with pytest.raises(ToolError) as caught:
        asyncio.run(mcp_server.board_file_card("A card", step, plan_section="build"))
    assert "plan_section" in str(caught.value)
    assert "plan" in str(caught.value).replace("plan_section", "")
    assert routes.calls == []


def test_suggested_branch_is_described_as_what_the_answer_gives_back():
    tools = asyncio.run(mcp.list_tools())
    text = " ".join(next(t for t in tools if t.name == "board_file_card").description.split())
    about = [s for s in text.split(". ") if "suggested_branch" in s]
    assert about
    assert any(word in " ".join(about).lower() for word in ("answer", "return", "gives back"))


PROJECT = "/board/projects/trail"
SEEN = "2026-11-20T10:00:00Z"
NEWER_AT = "2026-11-21T16:30:00Z"
NEWER = "The gate is hung. The paint waits for a dry day."
REPLACED = {"text": "The posts are in.", "at": SEEN}


def _updated(replaced: dict | None) -> dict:
    return PROJECTS[0] | {"latest_update": "Painted.", "replaced": replaced}


def test_the_note_that_was_read_is_sent_and_the_replaced_one_comes_back(routes):
    routes.on("PATCH", PROJECT, _updated(REPLACED))
    out = asyncio.run(
        mcp_server.board_update_project("trail", latest_update="Painted.", note_seen=SEEN)
    )
    assert routes.writes == [("PATCH", PROJECT, {"latest_update": "Painted.", "note_seen": SEEN})]
    assert out["replaced"] == REPLACED
    assert out["slug"] == "trail"
    assert "workstreams" not in out and "note_seen" not in out


def test_without_note_seen_none_is_sent_and_the_answer_still_says_what_was_replaced(routes):
    routes.on("PATCH", PROJECT, _updated(REPLACED))
    out = asyncio.run(mcp_server.board_update_project("trail", latest_update="Painted."))
    assert routes.writes == [("PATCH", PROJECT, {"latest_update": "Painted."})]
    assert out["replaced"] == REPLACED


def test_a_first_note_replaces_nothing(routes):
    routes.on("PATCH", PROJECT, _updated(None))
    out = asyncio.run(mcp_server.board_update_project("trail", latest_update="Painted."))
    assert out.get("replaced") is None


def test_a_note_that_moved_on_reaches_the_agent_and_is_not_saved_again(routes):
    conflict = {
        "detail": "The project note changed since you read it",
        "latest_update": NEWER,
        "latest_update_at": NEWER_AT,
    }
    routes.on("PATCH", PROJECT, conflict, 409)
    with pytest.raises(ToolError) as caught:
        asyncio.run(
            mcp_server.board_update_project("trail", latest_update="Painted.", note_seen=SEEN)
        )
    reason = str(caught.value)
    assert "changed since you read it" in reason
    assert NEWER in reason and NEWER_AT in reason
    assert routes.calls == [("PATCH", PROJECT)]
