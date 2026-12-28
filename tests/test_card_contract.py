"""Every tool that draws a card returns what that card's schema accepts.

tests/card_schemas.json is a copy of sazed-frontend's src/cards/card-schemas.json, which a frontend
test regenerates from the Zod widget catalog. Copy it here whenever it changes.
"""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator
from mcp.server.fastmcp.exceptions import ToolError

from app import mcp_server, notices
from app.mcp_server import mcp
from app.routers import calendar, homelab, services, tasks

REAL_SAZED = mcp_server._sazed
SCHEMAS = json.loads((Path(__file__).parent / "card_schemas.json").read_text(encoding="utf-8"))

PROGRESS = {"done": 1, "in_flight": 1, "needs_me": 0, "next": 2, "total": 4}
BAR = {"done": 0.25, "in_flight": 0.25, "needs_me": 0.0, "next": 0.5}

CARD = {
    "id": "item:1",
    "kind": "item",
    "source": "backlog",
    "title": "Write the parser",
    "stage": "doing",
    "next": "Waiting on CI",
    "updated_at": "2026-11-20T10:00:00Z",
    "done_at": None,
    "session_link": None,
    "pr": {
        "repo": "owner/repo",
        "number": 7,
        "url": "https://github.com/owner/repo/pull/7",
        "state": "open",
        "checks": {
            "state": "passing",
            "passed": 2,
            "total": 2,
            "runs": [{"name": "ci", "conclusion": "success"}],
        },
        "review": None,
        "additions": 10,
        "deletions": 2,
        "merged_at": None,
        "fetched_at": "2026-11-20T10:00:00Z",
    },
    "repo": "owner/repo",
    "item_type": "feature",
    "effort": "M",
    "impact": "high",
    "rank": 1,
    "workstream_id": "w1",
    "actions": [],
    "job_id": None,
    "job_status": None,
    "ci_state": "passing",
    "fix_count": None,
    "pr_number": 7,
    "pr_url": "https://github.com/owner/repo/pull/7",
    "pr_draft": False,
    "plan_id": None,
    "plan_section": None,
    "plan_version": None,
    "plan_approval": {
        "at": "2026-11-25T18:40:02.118000+00:00",
        "by": "agent:orchestrator",
        "plan": "parser",
        "version": 3,
        "section": "build",
        "changed_since": False,
    },
    "started": {"at": "2026-11-25T18:52:10.004000+00:00", "by": "pryce"},
}


def _workstream(cards: bool) -> dict:
    step = {
        "id": "w1",
        "title": "Parser",
        "summary": "Parse the input",
        "position": 1,
        "state": "open",
        "status": "in_flight",
        "depends_on": [],
        "progress": PROGRESS,
        "bar": BAR,
    }
    return {**step, "cards": [CARD]} if cards else step


def _project(cards: bool) -> dict:
    return {
        "id": "p1",
        "slug": "parser",
        "title": "Parser",
        "summary": "A parser",
        "state": "active",
        "rank": 1,
        "repos": ["owner/repo"],
        "plan": None,
        "latest_update": "Parser half done.",
        "latest_update_at": "2026-11-20T10:00:00Z",
        "updated_at": "2026-11-20T10:00:00Z",
        "headline": "Step 1 of 1",
        "progress": PROGRESS,
        "bar": BAR,
        "steps_done": 0,
        "steps_total": 1,
        "current": {"id": "w1", "title": "Parser", "status": "in_flight"},
        "workstreams": [_workstream(cards)],
    }


RUNNING_JOB_UUID = "5d2c1f0e-0000-4000-8000-000000000003"

JOB = {
    "id": "j1",
    "status": "succeeded",
    "kind": "code_task",
    "model": "claude-opus-5-5",
    "title": "Fix the parser",
    "result": "Done.",
    "error": None,
    "meta": {"pr_url": "https://github.com/owner/repo/pull/7", "ci_state": "passing"},
    "recent_steps": ["read files"],
}

JOBS = {
    "jobs": [
        {
            "id": "j1",
            "kind": "research",
            "status": "running",
            "title": "Look into parsers",
            "created_at": "2026-11-20T10:00:00Z",
            "result_preview": None,
            "error": None,
        },
        {
            "id": RUNNING_JOB_UUID,
            "kind": "code_task",
            "status": "needs_input",
            "title": "Fix the parser",
            "created_at": "2026-11-20T10:00:00Z",
            "result_preview": None,
            "error": None,
        },
    ]
}

RUNNING_JOB = {
    **JOB,
    "id": RUNNING_JOB_UUID,
    "status": "running",
    "result": None,
    "started_at": "2026-11-20T10:00:00+00:00",
    "meta": {"tool_calls": 12},
}

CARD_UUID = "4b1e0c2a-33ac-4055-aa8c-8c1f7b5541a7"
JOB_UUID = "5d2c1f0e-0000-4000-8000-000000000002"

# A card with no PR: what 228 of 267 live cards look like.
NO_PR_CARD = {
    **CARD,
    "id": f"job:{JOB_UUID}",
    "kind": "job",
    "stage": "needs_me",
    "next": "Answer its question",
    "pr": None,
    "pr_url": None,
    "pr_number": None,
    "repo": None,
    "job_id": JOB_UUID,
    "job_status": "needs_input",
    "question": "Which schema wins?",
}

EMPTY_COMMAND = {
    "needs": [],
    "working": [],
    "done": {"succeeded": 2, "failed": 0, "latest": [], "window_hours": 24},
    "sessions": [],
    "session_health": {"silent_after_s": 900, "last_heard_at": None, "stale_card_ids": []},
    "plans_to_approve": [],
    "ready_to_start": 0,
}


def _merge_call(i: int) -> dict:
    pr = {**CARD["pr"], "number": i, "url": f"https://github.com/owner/repo/pull/{i}"}
    return {
        **CARD,
        "id": f"item:{i}",
        "stage": "needs_me",
        "next": "Ready to merge",
        "summary": "s" * 600,
        "why": "w" * 150,
        "note": "n" * 450,
        "pr": pr,
    }


DISPATCH_QUESTION = {
    "id": "dispatch:notes-v1:sheet",
    "kind": "dispatch",
    "title": "sheet: show where a note is filed",
    "repo": "owner/repo",
    "next": "Answer its question",
    "question": "q" * 5000,
    "updated_at": "2026-11-26T12:00:00Z",
}

WORKING = [
    {
        "kind": "job",
        "title": "Fix the parser",
        "status": "running",
        "steps": ["a", "b"],
        "tools": 3,
        "elapsed_s": 120,
        "timeout_s": 1800,
    },
    {
        "kind": "dispatch",
        "plan": "notes-v1",
        "task": "sheet",
        "title": "sheet: x",
        "tools": 6,
        "elapsed_s": 76,
        "line": "sonnet / high",
        "heartbeat_at": "2026-11-26T12:00:00Z",
    },
]

COMMANDS = {
    "empty": EMPTY_COMMAND,
    "merge_calls": {
        **EMPTY_COMMAND,
        "needs": [_merge_call(i) for i in range(1, 15)],
        "working": WORKING,
        "sessions": [{"session_id": "s1"}],
    },
    "question": {**EMPTY_COMMAND, "needs": [_merge_call(1), DISPATCH_QUESTION, NO_PR_CARD]},
    "oversized": {
        **EMPTY_COMMAND,
        "needs": [
            {**_merge_call(i), "title": "t" * 300 + "x" * 700, "question": "q" * 9000}
            for i in range(1, 121)
        ],
        "working": WORKING * 40,
    },
}

DISPATCH_NOW = "2026-12-01T12:00:00+00:00"
QUESTION = "Should the parser accept tabs as indentation, or only spaces? " * 10


def _row(task: str, state: str, phase: str, line: str, minute: int) -> dict:
    return {
        "plan": "run",
        "task": task,
        "ts": 1796000000.0 + minute * 60,
        "state": state,
        "line": line,
        "ref": None,
        "cost_usd": None,
        "session": None,
        "meta": {},
        "received_at": f"2026-12-01T11:{minute:02d}:00+00:00",
        "phase": phase,
    }


def _rows(task: str, kind: str) -> list[dict]:
    """A task's rows as Sazed sends them under X-Sazed-Shape 2: run state plus dispatch's phase."""
    start = _row(task, "running", "running", "sonnet / high", 10)
    return {
        "planned": [],
        "running": [start],
        "waiting": [start, _row(task, "needs_input", "waiting", QUESTION, 20)],
        "landed": [
            start,
            _row(task, "succeeded", "done", "Added the parser.", 20),
            _row(task, "succeeded", "landed", "merged into main", 21),
        ],
        "cleaned": [
            start,
            _row(task, "failed", "failed", "claude was not on PATH", 11),
            _row(task, "failed", "cleaned", "worktree and branch removed", 12),
        ],
    }[kind]


def _dispatch_task(i: int, kind: str) -> dict:
    rows = _rows(f"t{i}", kind)
    steps = [
        {
            "ts": 1796000000.0 + 600 + n,
            "seq": n,
            "kind": "tool" if n % 2 == 0 else "result",
            "tool": "Bash" if n % 2 == 0 else None,
            "text": f"poetry run pytest -q tests/test_{n}.py " + "x" * 260,
            "error": False,
            "received_at": "2026-12-01T11:15:00+00:00",
        }
        for n in range(80 if rows else 0)
    ]
    return {
        "id": f"t{i}",
        "goal": "Add the parser for plan files. " + "It reads every section and its rules. " * 50,
        "owns": ["app/parser.py", "tests/test_parser.py"],
        "model": "sonnet",
        "profile": "implement",
        "depends_on": [f"t{i - 1}"] if i > 1 else [],
        "latest": rows[-1] if rows else None,
        "rows": rows,
        "steps": steps,
        "tools": len(steps) // 2,
    }


DISPATCH_KINDS = ("landed", "running", "waiting", "planned", "cleaned")


def _dispatch_plan(name: str, n: int) -> dict:
    return {
        "plan": name,
        "repo": "tharpep/api-gateway",
        "base": "main",
        "host": "PryceSurface",
        "project": "parser",
        "board_plan": None,
        "updated_at": "2026-12-01T11:21:00+00:00",
        "tasks_total": n,
        "states": {},
        "phases": {},
        "pr_url": None,
        "pr_number": None,
        "pr_head_sha": None,
        "exported_at": None,
        "now": DISPATCH_NOW,
        "tasks": [_dispatch_task(i, DISPATCH_KINDS[i % 5]) for i in range(1, n + 1)],
    }


DISPATCH_PLANS = [
    {"plan": "run-2", "updated_at": "2026-12-01T09:00:00+00:00", "tasks_total": 2},
    {"plan": "run-12", "updated_at": "2026-12-01T11:00:00+00:00", "tasks_total": 12},
    {"plan": "run-40", "updated_at": "2026-12-01T10:00:00+00:00", "tasks_total": 40},
]

PLAN_MAP = {
    "slug": "parser",
    "version": 3,
    "map": {
        "lanes": [{"id": "build", "name": "Build", "sub": "one PR each"}],
        "stops": [
            {
                "id": "s1",
                "lane": "build",
                "title": "1. Write it",
                "links": ["section:s1"],
                "resolved": {
                    "status": "in_flight",
                    "progress": {"done": 0, "total": 1},
                    "by_hand": False,
                    "cards": [{"id": "item:1", "title": "Write the parser", "stage": "doing"}],
                },
            },
            {
                "id": "s2",
                "lane": "build",
                "title": "2. Ship it",
                "status": "next",
                "links": ["section:gone"],
                "owner": "an extra field, stored as written",
                "resolved": {
                    "status": "next",
                    "progress": {"done": 0, "total": 0},
                    "by_hand": True,
                    "cards": [],
                    "note": "no cards yet",
                },
            },
        ],
        "edges": [{"from": "s1", "to": "s2"}],
        "problems": [{"stop": "s2", "link": "section:gone"}],
    },
}

SAZED = {
    "/board/plans/parser/map": PLAN_MAP,
    "/board/plans/unmapped/map": {"slug": "unmapped", "version": 1, "map": None},
    "/dispatch/plans": DISPATCH_PLANS,
    **{f"/dispatch/plans/run-{n}": _dispatch_plan(f"run-{n}", n) for n in (2, 12, 40)},
    "/board/command": EMPTY_COMMAND,
    f"/board/item:{CARD_UUID}": {**CARD, "id": f"item:{CARD_UUID}"},
    f"/board/job:{JOB_UUID}": NO_PR_CARD,
    "/board/projects": {"projects": [_project(cards=False)]},
    "/board/projects/parser": _project(cards=True),
    "/jobs/code-task": {**JOB, "status": "needs_approval", "result": None},
    "/jobs/5d2c1f0e-0000-4000-8000-000000000001?events=false": JOB,
    "/jobs?limit=10": JOBS,
    f"/jobs/{RUNNING_JOB_UUID}?events=false": RUNNING_JOB,
}

STORAGE = {
    "pools": [
        {"name": "local-lvm", "type": "lvmthin", "used_bytes": 1, "total_bytes": 4, "free_bytes": 3}
    ],
    "media": {
        "vmid": 100,
        "free_bytes": 3,
        "series": {"count": 1, "bytes": 1},
        "movies": {"count": 0, "bytes": 0},
        "downloads": {"torrents": 2, "bytes": 2, "not_imported": {"count": 1, "bytes": 1}},
    },
    "containers": [],
    "errors": [],
}

CONTAINER = {
    "vmid": 104,
    "name": "api-gateway",
    "status": "running",
    "cpu_percent": 0.5,
    "mem_used_bytes": 1,
    "mem_total_bytes": 2,
    "disk_used_bytes": 1,
    "disk_total_bytes": 2,
    "recent_lifecycle": [],
}

SERVICES = {
    "summary": {"up": 1, "down": 1, "unknown": 0},
    "last_cycle_at": "2026-11-20T10:00:00Z",
    "services": [
        {"id": "a", "name": "A", "group": "apps", "up": True, "in_maintenance": False},
        {"id": "b", "name": "B", "group": "apps", "up": False, "in_maintenance": False},
    ],
}

TASK_LISTS = [
    tasks.TaskList(id="l1", title="Errands"),
    tasks.TaskList(id="l2", title="Empty"),
    tasks.TaskList(id="l3", title="Backlog"),
]


def _task(i: int, list_name: str, status: str = "needsAction", **fields) -> tasks.Task:
    return tasks.Task(id=f"t{i}", title=f"Task {i}", status=status, list_name=list_name, **fields)


TASKS_BY_LIST = {
    "@default": [
        _task(1, "Errands", due="2026-12-01T00:00:00.000Z", notes="Bring the form"),
        _task(2, "Errands", due="2026-12-03T00:00:00.000Z"),
        _task(3, "Errands"),
        _task(4, "Errands", status="completed"),
    ],
    "l1": [_task(1, "Errands")],
    "l2": [],
    "l3": [
        _task(i, "Backlog", due=None if i % 5 == 4 else f"2026-12-{i % 28 + 1:02d}T00:00:00.000Z")
        for i in range(40)
    ],
}

# One or more calls per card tool. A new card tool fails test_every_card_tool_has_a_sample.
SAMPLES = {
    "homelab_storage": [{}],
    "homelab_services": [{}],
    "homelab_container": [{"vmid": 104}],
    "calendar_today": [{}],
    "tasks_list": [{}, {"list": "Empty"}, {"list": "Backlog"}, {"include_completed": True}],
    "show_card": [
        {
            "title": "Week",
            "stats": [{"label": "PRs", "value": "4"}] * 4,
            "rows": [{"label": "Same label", "value": "x", "tone": "attention"}] * 6,
            "note": "A note",
        },
        {
            "title": "Disk",
            "stats": [
                {"label": "Used", "value": "42 GB", "value_num": 42, "max": 100},
                {"label": "Backups", "value": "fresh", "tone": "ok"},
            ],
            "rows": [{"label": "CI", "value": "green", "tone": "ok"}],
        },
    ],
    "delegate_code_task": [{"repo": "owner/repo", "instruction": "Fix it"}],
    "job_status": [
        {"job_id": "5d2c1f0e-0000-4000-8000-000000000001"},
        {"job_id": RUNNING_JOB_UUID},
    ],
    "list_jobs": [{}],
    "board_projects": [{}, {"detail": "full"}],
    "board_project": [{"slug": "parser"}, {"slug": "parser", "detail": "full"}],
    "board_command": [{}],
    "dispatch_status": [{"plan": "run-2"}, {"plan": "run-12"}, {"plan": "run-40"}, {}],
    "plan_map": [{"slug": "parser"}, {"slug": "unmapped"}],
    "board_card": [{"card_id": f"item:{CARD_UUID}"}, {"card_id": f"job:{JOB_UUID}"}],
}


@pytest.fixture(autouse=True)
def upstreams(monkeypatch):
    async def sazed(method, path, body=None):
        return SAZED[path]

    async def value(v):
        return v

    monkeypatch.setattr(mcp_server, "_sazed", sazed)
    monkeypatch.setattr(homelab, "storage", lambda: value(STORAGE))
    monkeypatch.setattr(homelab, "get_container", lambda vmid, task_limit: value(CONTAINER))
    monkeypatch.setattr(services, "list_services", lambda group, compact: value(SERVICES))
    today = calendar.CalendarResponse(
        events=[
            calendar.CalendarEvent(
                id="e1",
                title="Standup",
                start="2026-11-20T09:00:00-05:00",
                end="2026-11-20T09:15:00-05:00",
            )
        ],
        count=1,
    )
    monkeypatch.setattr(calendar, "get_today", lambda: value(today))

    def task_lists():
        return value({"lists": TASK_LISTS, "count": len(TASK_LISTS)})

    def list_tasks(list_id, include_completed=False):
        rows = [t for t in TASKS_BY_LIST[list_id] if include_completed or t.status != "completed"]
        return value({"tasks": rows, "count": len(rows)})

    monkeypatch.setattr(tasks, "get_task_lists", task_lists)
    monkeypatch.setattr(tasks, "get_tasks", list_tasks)


def _card_tools() -> dict[str, str]:
    tools = asyncio.run(mcp.list_tools())
    return {
        t.name: t.meta["ui"]["resourceUri"].removeprefix("ui://sazed/").removesuffix(".html")
        for t in tools
        if t.meta and "ui" in t.meta
    }


def test_every_card_tool_has_a_sample_and_a_schema():
    """A tool pointed at a card needs a sample call here and a schema in card_schemas.json."""
    cards = _card_tools()
    assert set(cards) == set(SAMPLES)
    assert set(cards.values()) <= set(SCHEMAS)


@pytest.mark.parametrize(
    ("tool", "args"), [(tool, args) for tool, calls in SAMPLES.items() for args in calls]
)
def test_tool_output_matches_its_card_schema(tool, args):
    """The structured result of a card tool validates against that card's JSON Schema."""
    structured = asyncio.run(mcp.call_tool(tool, args)).structuredContent
    assert _schema_errors(_card_tools()[tool], structured) == []


def _schema_errors(widget: str, structured: dict) -> list[str]:
    return [
        f"{'.'.join(map(str, e.absolute_path)) or 'props'}: {e.message}"
        for e in Draft202012Validator(SCHEMAS[widget]).iter_errors(structured)
    ]


def test_full_project_list_is_bounded(monkeypatch):
    """Past 100,000 characters, the top-ranked active projects stay full and the rest become
    briefs, with a note; the mixed list still validates against the card schema."""
    board = [
        {**_project(cards=False), "slug": f"p{i}", "rank": i, "summary": "x" * 4000}
        for i in range(1, 41)
    ]
    board[0]["state"] = "paused"

    async def sazed(method, path, body=None):
        return {"projects": board}

    monkeypatch.setattr(mcp_server, "_sazed", sazed)
    result = asyncio.run(mcp.call_tool("board_projects", {"detail": "full"}))
    out = result.structuredContent
    assert len(result.content[0].text) * 2 <= 100_000
    full = [p["slug"] for p in out["projects"] if "workstreams" in p]
    shortened = [p["slug"] for p in out["projects"] if "steps" in p]
    assert full == [f"p{i}" for i in range(2, 2 + len(full))]
    assert "p1" in shortened
    assert len(full) + len(shortened) == 40
    assert out["truncated"].startswith(f"{len(shortened)} of 40 projects")
    assert "board_project" in out["truncated"]
    assert _schema_errors("ProjectsWidget", out) == []


def _stub_tasks(monkeypatch, rows: list[tasks.Task]) -> None:
    async def get_tasks(list_id, include_completed=False):
        shown = [t for t in rows if include_completed or t.status != "completed"]
        return {"tasks": shown, "count": len(shown)}

    monkeypatch.setattr(tasks, "get_tasks", get_tasks)


def _heavy_tasks(n: int, completed: int = 0) -> list[tasks.Task]:
    """n tasks with Google's longest notes, some 1,024-character titles, and dates spread from
    January; the last `completed` of them are done."""
    return [
        tasks.Task(
            id=f"t{i}",
            title=f"T{i} " + "x" * 1000 if i % 3 == 0 else f"Task {i}",
            status="completed" if i >= n - completed else "needsAction",
            list_name="Errands",
            due=None
            if i % 7 == 0
            else f"{date(2026, 1, 1) + timedelta(days=i * 37 % 300)}T00:00:00.000Z",
            notes="n" * 8000,
        )
        for i in range(n)
    ]


def test_a_long_task_list_is_bounded(monkeypatch):
    """500 tasks with 8,000-character notes come back under 100,000 characters across both
    copies: most overdue first, notes cut, count the true total, a note saying what was left out,
    and still valid for TaskWidget."""
    rows = _heavy_tasks(500)
    _stub_tasks(monkeypatch, rows)
    result = asyncio.run(mcp.call_tool("tasks_list", {}))
    out = result.structuredContent
    assert mcp_server._result_chars(out) <= 100_000
    assert len(result.content[0].text) * 2 <= 100_000
    assert out["count"] == 500
    assert out["tasks"][0]["id"] == min((t for t in rows if t.due), key=lambda t: t.due[:10]).id
    dues = [t["due"][:10] for t in out["tasks"] if t["due"]]
    assert dues == sorted(dues)
    assert all(len(t["notes"]) <= 1000 for t in out["tasks"])
    assert out["tasks"][0]["notes"].endswith("…")
    assert out["truncated"].startswith(f"Showing {len(out['tasks'])} of 500 tasks")
    assert _schema_errors("TaskWidget", out) == []


@pytest.mark.parametrize("n_open", [10, 200])
def test_dropped_completed_tasks_are_not_counted_open(monkeypatch, n_open):
    """The card adds every task not shown to its "+N more" as open, so count is what is shown
    plus the open tasks left out, never the completed ones."""
    _stub_tasks(monkeypatch, _heavy_tasks(500, completed=500 - n_open))
    out = asyncio.run(mcp.call_tool("tasks_list", {"include_completed": True})).structuredContent
    shown_open = sum(t["status"] != "completed" for t in out["tasks"])
    assert len(out["tasks"]) < 500
    assert out["count"] == len(out["tasks"]) + n_open - shown_open
    assert "of 500 tasks" in out["truncated"]
    assert _schema_errors("TaskWidget", out) == []


def test_a_short_task_list_is_whole_and_ordered():
    """Under the bound nothing is cut, completed tasks go last, and there is no note."""
    out = asyncio.run(mcp.call_tool("tasks_list", {"include_completed": True})).structuredContent
    assert [t["id"] for t in out["tasks"]] == ["t1", "t2", "t3", "t4"]
    assert out["count"] == 4
    assert "truncated" not in out


def test_every_card_resource_is_registered():
    """A card tool's ui:// page must be a registered resource, or hosts get a dead link."""
    uris = {t.meta["ui"]["resourceUri"] for t in asyncio.run(mcp.list_tools()) if t.meta}
    registered = {str(r.uri) for r in asyncio.run(mcp.list_resources())}
    assert uris and uris <= registered


def test_small_full_project_list_is_untouched():
    """Under the bound, detail=full returns Sazed's list as it is, with no note."""
    out = asyncio.run(mcp.call_tool("board_projects", {"detail": "full"})).structuredContent
    assert out == SAZED["/board/projects"]


@pytest.mark.parametrize(
    ("tool", "args"), [(tool, args) for tool, calls in SAMPLES.items() for args in calls]
)
def test_card_text_is_compact_json_of_the_structured_result(tool, args):
    """The text copy carries the same fields as structuredContent, without indentation."""
    result = asyncio.run(mcp.call_tool(tool, args))
    text = result.content[0].text
    assert json.loads(text) == result.structuredContent
    assert text == json.dumps(result.structuredContent, separators=(",", ":"), ensure_ascii=False)


@pytest.mark.parametrize(("field", "limit"), [("stats", 4), ("rows", 6)])
def test_show_card_refuses_more_than_the_card_draws(field, limit):
    """Past the card's limit the call fails with a reason, instead of the card dropping rows."""
    entry = {"label": "x", "value": "1"}
    with pytest.raises(ToolError, match=field):
        asyncio.run(mcp.call_tool("show_card", {"title": "t", field: [entry] * (limit + 1)}))


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("max", 0),
        ("max", -5),
        ("max", float("inf")),
        ("max", float("nan")),
        ("value_num", float("nan")),
        ("value_num", float("inf")),
        ("value_num", "Infinity"),
    ],
)
def test_show_card_refuses_a_meter_the_card_cannot_draw(field, bad):
    """max must be a finite number above 0 and value_num finite; NaN and infinity are not JSON."""
    stat = {"label": "x", "value": "1", "value_num": 1, "max": 10, field: bad}
    with pytest.raises(ToolError, match=field):
        asyncio.run(mcp.call_tool("show_card", {"title": "t", "stats": [stat]}))


def test_show_card_returns_the_meter_numbers():
    """value_num and max come back on the stat, so the card can draw the bar."""
    out = asyncio.run(mcp.call_tool("show_card", SAMPLES["show_card"][1])).structuredContent
    assert out["stats"][0]["value_num"] == 42
    assert out["stats"][0]["max"] == 100


def _command(monkeypatch, payload: dict) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    async def sazed(method, path, body=None):
        calls.append((method, path))
        return payload

    monkeypatch.setattr(mcp_server, "_sazed", sazed)
    return calls


@pytest.mark.parametrize("sample", list(COMMANDS))
def test_board_command_validates_and_only_reads(monkeypatch, sample):
    """Every board_command sample validates as a Needs you card, from one GET of /board/command."""
    calls = _command(monkeypatch, COMMANDS[sample])
    result = asyncio.run(mcp.call_tool("board_command", {}))
    assert calls == [("GET", "/board/command")]
    assert _schema_errors("NeedsYouWidget", result.structuredContent) == []


def test_board_command_is_bounded(monkeypatch):
    """120 needs with long text stay under 100,000 characters across both copies, questions
    are cut to 5,000 characters, and needs_total still counts every need."""
    _command(monkeypatch, COMMANDS["oversized"])
    result = asyncio.run(mcp.call_tool("board_command", {}))
    out = result.structuredContent
    assert len(result.content[0].text) * 2 <= 100_000
    assert 0 < len(out["needs"]) < 50
    assert out["needs_total"] == 120
    assert all(len(n["title"]) == 300 and len(n["question"]) == 5000 for n in out["needs"])
    assert all(n["title"].endswith("…") for n in out["needs"])
    assert len(out["working"]) == 50


def test_board_command_trims_needs_to_card_fields(monkeypatch):
    """A need keeps only what the card draws, questions come first, and PR checks carry no runs."""
    _command(monkeypatch, COMMANDS["question"])
    out = asyncio.run(mcp.call_tool("board_command", {})).structuredContent
    assert [n["id"] for n in out["needs"]] == [DISPATCH_QUESTION["id"], NO_PR_CARD["id"], "item:1"]
    merge = out["needs"][2]
    assert "summary" not in merge and "note" not in merge
    assert merge["pr"]["checks"] == {"state": "passing", "passed": 2, "total": 2}
    assert merge["pr"]["review"] is None
    assert out["session_count"] == 0
    assert out["open_url"] == "https://sazed.tail77c590.ts.net/?page=home"


def test_board_card_links_into_the_console():
    """An item card opens as ?open=backlog:<uuid>, a job card as ?open=job:<uuid>."""
    item = asyncio.run(mcp.call_tool("board_card", {"card_id": f"item:{CARD_UUID}"}))
    job = asyncio.run(mcp.call_tool("board_card", {"card_id": f"job:{JOB_UUID}"}))
    base = "https://sazed.tail77c590.ts.net/?open="
    assert item.structuredContent["open_url"] == f"{base}backlog:{CARD_UUID}"
    assert job.structuredContent["open_url"] == f"{base}job:{JOB_UUID}"
    assert job.structuredContent["pr"] is None


def test_board_card_caps_check_runs(monkeypatch):
    """A PR with 45 check runs draws the first 20; passed and total still count all 45."""
    checks = {"state": "passing", "passed": 45, "total": 45}
    runs = [{"name": f"r{i}", "conclusion": "success"} for i in range(45)]
    card = {**CARD, "pr": {**CARD["pr"], "checks": {**checks, "runs": runs}}}
    _command(monkeypatch, card)
    out = asyncio.run(mcp.call_tool("board_card", {"card_id": f"item:{CARD_UUID}"}))
    pr = out.structuredContent["pr"]
    assert [r["name"] for r in pr["checks"]["runs"]] == [f"r{i}" for i in range(20)]
    assert pr["checks"]["total"] == 45
    assert pr["checks"]["runs_omitted"] == 25
    assert _schema_errors("PullRequestWidget", out.structuredContent) == []


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/html,x",
        "http://github.com/owner/repo/pull/7",
        "https://evil.example/owner/repo/pull/7",
        "https://github.com.evil.example/x",
        "https://user@github.com/x",
        "https://github.com:8443/x",
        None,
    ],
)
def test_pr_links_off_github_are_dropped(monkeypatch, url):
    """A PR or review link that is not https on github.com reaches neither card as a link."""
    pr = {**CARD["pr"], "url": url, "review": {"verdict": "approve", "source": "x", "url": url}}
    card = {**CARD, "pr": pr, "pr_url": url}
    _command(monkeypatch, card)
    out = asyncio.run(mcp.call_tool("board_card", {"card_id": f"item:{CARD_UUID}"}))
    assert out.structuredContent["pr"]["url"] == ""
    assert out.structuredContent["pr"]["review"]["url"] == ""
    assert out.structuredContent["pr_url"] is None
    _command(monkeypatch, {**EMPTY_COMMAND, "needs": [card]})
    need = asyncio.run(mcp.call_tool("board_command", {})).structuredContent["needs"][0]
    assert need["pr"]["url"] == ""


@pytest.mark.parametrize(
    "console_url",
    [
        "http://192.168.50.155:3000",
        "https://sazed.example/?x=1",
        "https://sazed.example/#frag",
        "https://user:pw@sazed.example",
        "https://sazed.example:8443",
        " https://sazed.example",
        "",
    ],
)
def test_no_console_link_from_a_console_url_the_card_would_refuse(monkeypatch, console_url):
    """A console_url that is not a bare https origin gives the cards no console button."""
    monkeypatch.setattr(mcp_server.settings, "console_url", console_url)
    out = asyncio.run(mcp.call_tool("board_command", {})).structuredContent
    assert out["open_url"] is None
    card = asyncio.run(mcp.call_tool("board_card", {"card_id": f"item:{CARD_UUID}"}))
    assert card.structuredContent["open_url"] is None


def test_board_command_lists_at_most_50_needs(monkeypatch):
    """60 short merge calls list 50, and needs_total still counts 60."""
    short = [{**_merge_call(i), "summary": "", "why": "", "note": ""} for i in range(1, 61)]
    _command(monkeypatch, {**EMPTY_COMMAND, "needs": short})
    out = asyncio.run(mcp.call_tool("board_command", {})).structuredContent
    assert len(out["needs"]) == 50
    assert out["needs_total"] == 60


def test_a_long_question_is_cut_at_a_word(monkeypatch):
    """A question past 5,000 characters ends at a whole word followed by an ellipsis."""
    need = {**DISPATCH_QUESTION, "question": "word " * 1500}
    _command(monkeypatch, {**EMPTY_COMMAND, "needs": [need]})
    question = asyncio.run(mcp.call_tool("board_command", {})).structuredContent["needs"][0][
        "question"
    ]
    assert len(question) <= 5000
    assert question.endswith("word…")


HUGE = "x" * 1000


def test_hostile_board_command_is_bounded(monkeypatch):
    """Lists and text in every field Sazed could inflate still fit 100,000 characters across
    both copies, and the result still validates."""
    need = {
        **_merge_call(1),
        "stage": [HUGE] * 50,
        "job_status": {"x": HUGE},
        "updated_at": [HUGE],
        "id": HUGE * 5,
        "pr": {**CARD["pr"], "repo": HUGE * 5, "state": [HUGE] * 50, "number": [HUGE]},
    }
    hostile = {
        "needs": [need] * 200,
        "working": [{**WORKING[0], "tools": [HUGE] * 50, "kind": HUGE * 50}] * 60,
        "done": {"succeeded": [HUGE] * 50, "failed": HUGE, "window_hours": {"x": HUGE}},
        "sessions": [HUGE] * 500,
    }
    _command(monkeypatch, hostile)
    result = asyncio.run(mcp.call_tool("board_command", {}))
    assert len(result.content[0].text) * 2 <= 100_000
    assert result.structuredContent["needs_total"] == 200
    assert _schema_errors("NeedsYouWidget", result.structuredContent) == []


def test_hostile_board_card_is_bounded(monkeypatch):
    """A 200 KB note, a 50 KB summary and 500 history rows fit 100,000 characters across both
    copies: text ends with an ellipsis and the cut list says how many rows it left out."""
    card = {
        **CARD,
        "note": "n " * 100_000,
        "summary": "s" * 50_000,
        "history": [{"at": "2026-11-26", "what": HUGE}] * 500,
    }
    _command(monkeypatch, card)
    result = asyncio.run(mcp.call_tool("board_card", {"card_id": f"item:{CARD_UUID}"}))
    out = result.structuredContent
    assert len(result.content[0].text) * 2 <= 100_000
    assert out["note"].endswith("…") and out["summary"].endswith("…")
    assert out["history_omitted"] == len(card["history"]) - len(out["history"])
    assert out["pr"]["checks"]["runs"] == CARD["pr"]["checks"]["runs"]
    assert _schema_errors("PullRequestWidget", out) == []


def test_a_card_too_big_for_any_cut_keeps_only_what_the_card_draws(monkeypatch):
    """Nesting that no cut can shrink enough leaves the card's own fields and a note."""
    nested = [[[[HUGE] * 20] * 20] * 20] * 20
    _command(monkeypatch, {**CARD, "title": HUGE, "extra": nested})
    result = asyncio.run(mcp.call_tool("board_card", {"card_id": f"item:{CARD_UUID}"}))
    out = result.structuredContent
    assert len(result.content[0].text) * 2 <= 100_000
    assert "extra" not in out and out["truncated"]
    assert len(out["title"]) == 300 and out["pr"]["number"] == 7
    assert _schema_errors("PullRequestWidget", out) == []


def test_a_card_that_fits_comes_back_whole(monkeypatch):
    """A 4,266-character summary on a card well under the bound is sent uncut."""
    card = {**CARD, "summary": "word " * 853 + "a", "history": [{"at": "x"}] * 30}
    _command(monkeypatch, card)
    out = asyncio.run(mcp.call_tool("board_card", {"card_id": f"item:{CARD_UUID}"}))
    assert out.structuredContent["summary"] == card["summary"]
    assert len(out.structuredContent["history"]) == 30
    assert "history_omitted" not in out.structuredContent


def test_hostile_working_rows_are_bounded(monkeypatch):
    """Control characters grow sixfold when encoded; the guard measures the encoded JSON and
    drops running rows too, while working_total still counts them all."""
    row = {**WORKING[0], "title": "\u0001" * 300, "kind": "\u0001" * 50}
    _command(monkeypatch, {**EMPTY_COMMAND, "working": [row] * 60})
    result = asyncio.run(mcp.call_tool("board_command", {}))
    out = result.structuredContent
    assert len(result.content[0].text.encode()) * 2 <= 100_000
    assert 0 < len(out["working"]) < 50
    assert out["working_total"] == 60
    assert _schema_errors("NeedsYouWidget", out) == []


def _deep_dict(depth: int) -> dict:
    value: dict = {}
    for _ in range(depth):
        value = {"x": value}
    return value


def _deep_list(depth: int) -> list:
    value: list = []
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.parametrize("nested", [_deep_dict(400), _deep_list(2000)])
def test_nesting_too_deep_to_walk_falls_back_to_the_card(monkeypatch, nested):
    """Data nested past what the serialiser or recursion can walk gives the card's own fields,
    not a tool error."""
    _command(monkeypatch, {**CARD, "extra": nested})
    result = asyncio.run(mcp.call_tool("board_card", {"card_id": f"item:{CARD_UUID}"}))
    out = result.structuredContent
    assert out["truncated"] and "extra" not in out
    assert out["title"] == CARD["title"] and out["pr"]["number"] == 7
    assert _schema_errors("PullRequestWidget", out) == []


def _dispatch(monkeypatch, plan: dict, plans: list | None = None) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    async def sazed(method, path, body=None):
        calls.append((method, path))
        return plans if path == "/dispatch/plans" else plan

    monkeypatch.setattr(mcp_server, "_sazed", sazed)
    return calls


def _status(args: dict | None = None) -> dict:
    return asyncio.run(
        mcp.call_tool("dispatch_status", {"plan": "run"} if args is None else args)
    ).structuredContent


def test_dispatch_status_takes_the_newest_plan(monkeypatch):
    """With no plan, the plan with the latest updated_at is read, wherever Sazed lists it."""
    calls = _dispatch(monkeypatch, _dispatch_plan("run-12", 12), DISPATCH_PLANS)
    out = _status({})
    assert calls == [("GET", "/dispatch/plans"), ("GET", "/dispatch/plans/run-12")]
    assert out["plan"] == "run-12"
    assert out["open_url"] == "https://sazed.tail77c590.ts.net/?open=dispatch:run-12"


def test_dispatch_status_with_no_plans_says_so(monkeypatch):
    calls = _dispatch(monkeypatch, {}, [])
    with pytest.raises(ToolError, match="No dispatch plans yet$"):
        _status({})
    assert calls == [("GET", "/dispatch/plans")]


TRAVERSALS = [
    "../board/command",
    "..",
    ".",
    "...",
    "....",
    "%2e%2e",
    "run/../../board/command",
    "run\\..\\..",
    "run?x=1",
    "run#x",
    "run\n",
    "run plan",
    "",
    "a" * 201,
]


@pytest.mark.parametrize("plan", TRAVERSALS)
def test_a_bad_plan_is_refused_before_any_request(monkeypatch, plan):
    calls = _dispatch(monkeypatch, _dispatch_plan("run", 2))
    with pytest.raises(ToolError, match="plan must be a plan name"):
        _status({"plan": plan})
    assert calls == []


@pytest.mark.parametrize("plan", ["Old_Plan.v2", "a" * 200, ".hidden", "run.", "run-12"])
def test_any_plan_name_sazed_accepts_safely_reaches_its_own_route(monkeypatch, plan):
    """A real httpx client sends each allowed name to /dispatch/plans/<name> and nowhere else,
    named directly or picked as the newest from Sazed's list."""
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/dispatch/plans":
            return httpx.Response(200, json=[{"plan": plan, "updated_at": DISPATCH_NOW}])
        return httpx.Response(200, json=_dispatch_plan(plan, 2))

    monkeypatch.setattr(mcp_server.settings, "sazed_url", "http://sazed.test")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(mcp_server, "get_client", lambda: client)
    monkeypatch.setattr(mcp_server, "_sazed", REAL_SAZED)
    assert _status({"plan": plan})["plan"] == plan
    assert _status({})["plan"] == plan
    assert [r.url.path for r in seen] == [
        f"/dispatch/plans/{plan}",
        "/dispatch/plans",
        f"/dispatch/plans/{plan}",
    ]


@pytest.mark.parametrize("bad", TRAVERSALS)
def test_the_newest_pick_skips_names_that_would_leave_the_route(monkeypatch, bad):
    listed = [
        {"plan": bad, "updated_at": "2026-12-01T11:59:00+00:00"},
        {"plan": "run-2", "updated_at": "2026-12-01T09:00:00+00:00"},
    ]
    calls = _dispatch(monkeypatch, _dispatch_plan("run-2", 2), listed)
    assert _status({})["plan"] == "run-2"
    assert calls == [("GET", "/dispatch/plans"), ("GET", "/dispatch/plans/run-2")]


def test_dispatch_status_asks_sazed_for_shape_2(monkeypatch):
    """Without the header latest has no phase, and the card's schema refuses it."""
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_dispatch_plan("run-2", 2))

    monkeypatch.setattr(mcp_server.settings, "sazed_url", "http://sazed.test")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(mcp_server, "get_client", lambda: client)
    monkeypatch.setattr(mcp_server, "_sazed", REAL_SAZED)
    _status({"plan": "run-2"})
    assert [(r.method, r.url.path, r.headers["X-Sazed-Shape"]) for r in seen] == [
        ("GET", "/dispatch/plans/run-2", "2")
    ]


def test_a_cleaned_task_has_no_latest(monkeypatch):
    """Rows up to the last cleaned one are a finished run, so the card reads not started."""
    _dispatch(monkeypatch, {**_dispatch_plan("run", 1), "tasks": [_dispatch_task(1, "cleaned")]})
    out = _status()["tasks"][0]
    assert out["latest"] is None
    assert "question" not in out and "elapsed_s" not in out


@pytest.mark.parametrize("before", ["running", "waiting"])
def test_a_task_cleaned_mid_run_reads_cancelled(monkeypatch, before):
    """Sazed stores a clean of a running or waiting task as state cancelled; that row is sent as
    latest, so the card draws the task cancelled, as Plan Live's stateOf does."""
    state = "running" if before == "running" else "needs_input"
    rows = [
        _row("t1", "running", "running", "sonnet / high", 10),
        _row("t1", state, before, "working", 11),
        _row("t1", "cancelled", "cleaned", "worktree and branch removed", 12),
    ]
    task = {**_dispatch_task(1, "planned"), "rows": rows}
    _dispatch(monkeypatch, {**_dispatch_plan("run", 1), "tasks": [task]})
    out = _status()
    assert out["tasks"][0]["latest"] == {
        "state": "cancelled",
        "phase": "cleaned",
        "line": "worktree and branch removed",
        "received_at": "2026-12-01T11:12:00+00:00",
    }
    assert "question" not in out["tasks"][0] and "elapsed_s" not in out["tasks"][0]
    assert _schema_errors("DispatchRunWidget", out) == []


def test_a_run_after_a_clean_is_the_current_run(monkeypatch):
    """notes4-gateway-v1's shape: failed, cleaned, then a new run; latest and elapsed come from
    the new run alone."""
    rows = _rows("t1", "cleaned") + [_row("t1", "running", "running", "sonnet / high", 30)]
    task = {**_dispatch_task(1, "running"), "rows": rows}
    _dispatch(monkeypatch, {**_dispatch_plan("run", 1), "tasks": [task]})
    out = _status()["tasks"][0]
    assert out["latest"] == {
        "state": "running",
        "phase": "running",
        "line": "sonnet / high",
        "received_at": "2026-12-01T11:30:00+00:00",
    }
    assert out["elapsed_s"] == 30 * 60


def test_a_waiting_task_carries_its_question(monkeypatch):
    """The whole line is the question; latest.line is cut to 160 characters."""
    _dispatch(monkeypatch, {**_dispatch_plan("run", 1), "tasks": [_dispatch_task(1, "waiting")]})
    out = _status()["tasks"][0]
    assert out["question"] == QUESTION
    assert out["latest"]["phase"] == "waiting" and out["latest"]["state"] == "needs_input"
    assert len(out["latest"]["line"]) <= 160 and out["latest"]["line"].endswith("…")
    assert out["elapsed_s"] == 50 * 60


def test_dispatch_status_derives_before_dropping_rows_and_steps(monkeypatch):
    """last_heard_at is the newest received_at over rows and steps; step is the last tool step;
    a finished task has no elapsed time; rows, owns and steps are not sent."""
    plan = {**_dispatch_plan("run", 2), "tasks": [_dispatch_task(1, "running")]}
    plan["tasks"].append(_dispatch_task(2, "landed"))
    plan["tasks"][0]["steps"][-2]["received_at"] = "2026-12-01T11:59:00+00:00"
    _dispatch(monkeypatch, plan)
    out = _status()
    assert out["last_heard_at"] == "2026-12-01T11:59:00+00:00"
    assert out["now"] == DISPATCH_NOW and out["tasks_total"] == 2
    running, landed = out["tasks"]
    assert running["step"].startswith("Bash: poetry run pytest -q tests/test_78.py")
    assert len(running["step"]) <= 160
    assert running["goal"] == "Add the parser for plan files."
    assert running["tools"] == 40 and running["elapsed_s"] == 50 * 60
    assert landed["latest"]["phase"] == "landed" and "elapsed_s" not in landed
    assert not {"rows", "owns", "steps", "model"} & set(running)


def test_a_plan_with_no_tasks_validates(monkeypatch):
    _dispatch(monkeypatch, {**_dispatch_plan("run", 0), "repo": None, "now": None})
    out = _status()
    assert out["tasks"] == [] and out["last_heard_at"] is None and out["repo"] == ""
    assert _schema_errors("DispatchRunWidget", out) == []


@pytest.mark.parametrize(
    ("field", "limit"),
    [("id", 200), ("depends_on", 200), ("line", 160), ("question", 5000), ("repo", 200)],
)
def test_each_dispatch_bound_cuts_only_over_long_text(monkeypatch, field, limit):
    """Text at its bound comes back whole; past it, the text is cut to the bound."""

    def read(text: str) -> str:
        task = _dispatch_task(1, "waiting")
        task["rows"][-1]["line"] = text
        task = {**task, "id": text, "depends_on": [text]}
        _dispatch(monkeypatch, {**_dispatch_plan("run", 1), "repo": text, "tasks": [task]})
        out = _status()
        first = out["tasks"][0]
        return {
            "id": first["id"],
            "depends_on": first["depends_on"][0],
            "line": first["latest"]["line"],
            "question": first["question"],
            "repo": out["repo"],
        }[field]

    whole = "word " * (limit // 5 - 1) + "last"
    assert len(whole) == limit - 1
    assert read(whole + "s") == whole + "s"
    over = read(whole + " more")
    assert len(over) <= limit and over.endswith("…")


def test_dispatch_lists_cap_only_past_their_bound(monkeypatch):
    """10 dependencies and 100 tasks come whole; past that the extra is counted, not sent."""
    deps = [f"t{i}" for i in range(12)]
    tasks = [{**_dispatch_task(i, "planned"), "goal": "g", "depends_on": deps} for i in range(130)]
    _dispatch(monkeypatch, {**_dispatch_plan("run", 0), "tasks_total": 130, "tasks": tasks})
    out = _status()
    assert len(out["tasks"]) == 100 and out["tasks_total"] == 130
    assert out["tasks"][0]["depends_on"] == deps[:10]
    assert out["tasks"][0]["depends_on_omitted"] == 2
    whole = [{**t, "depends_on": deps[:10]} for t in tasks[:100]]
    _dispatch(monkeypatch, {**_dispatch_plan("run", 0), "tasks": whole})
    out = _status()
    assert len(out["tasks"]) == 100 and out["tasks_total"] == 100
    assert out["tasks"][0]["depends_on"] == deps[:10]
    assert "depends_on_omitted" not in out["tasks"][0]


def test_dispatch_status_is_bounded(monkeypatch):
    """150 asking tasks with long ids, dependencies and questions fit 100,000 characters across
    both copies; the first question stays at 5,000 and tasks_total counts every task."""
    tasks = []
    for i in range(150):
        task = _dispatch_task(i, "waiting")
        task["rows"][-1]["line"] = "q" * 9000
        tasks.append({**task, "id": f"t{i}" + "i" * 400, "depends_on": ["d" * 400] * 20})
    _dispatch(monkeypatch, {**_dispatch_plan("run", 0), "tasks_total": 150, "tasks": tasks})
    result = asyncio.run(mcp.call_tool("dispatch_status", {"plan": "run"}))
    out = result.structuredContent
    assert len(result.content[0].text) * 2 <= 100_000
    assert out["tasks_total"] == 150 and 0 < len(out["tasks"]) <= 100
    assert len(out["tasks"][0]["question"]) == 5000
    assert _schema_errors("DispatchRunWidget", out) == []


def test_the_asking_task_outlives_landed_ones(monkeypatch):
    """The review's repro: 98 landed tasks, then one running and one asking with a 5,600-char
    question. Past the bound, landed tasks go; the running and asking tasks and the question
    stay."""
    tasks = []
    for i in range(98):
        task = _dispatch_task(i, "landed")
        task["steps"][-2]["text"] = "s" * 300
        tasks.append({**task, "goal": "g" * 120})
    tasks.append(_dispatch_task(98, "running"))
    asking = _dispatch_task(99, "waiting")
    asking["rows"][-1]["line"] = "q " * 2800
    tasks.append(asking)
    _dispatch(monkeypatch, {**_dispatch_plan("run", 0), "tasks": tasks})
    result = asyncio.run(mcp.call_tool("dispatch_status", {"plan": "run"}))
    out = result.structuredContent
    assert len(result.content[0].text) * 2 <= 100_000
    ids = [t["id"] for t in out["tasks"]]
    assert 0 < len(ids) < 100 and ids[-2:] == ["t98", "t99"]
    assert len(out["tasks"][-1]["question"]) <= 5000
    assert out["tasks"][-1]["question"].startswith("q q q")
    assert all(t["latest"]["phase"] == "landed" for t in out["tasks"][:-2])
    assert out["tasks_total"] == 100
    assert _schema_errors("DispatchRunWidget", out) == []


def test_later_questions_go_before_any_task(monkeypatch):
    """12 asking tasks fit once the last few questions are dropped, so all 12 stay; questions go
    from the end and the first stays whole."""
    tasks = []
    for i in range(12):
        task = _dispatch_task(i, "waiting")
        task["rows"][-1]["line"] = "q" * 9000
        tasks.append(task)
    _dispatch(monkeypatch, {**_dispatch_plan("run", 0), "tasks": tasks})
    out = _status()
    questions = [t["question"] for t in out["tasks"]]
    assert len(questions) == 12
    assert len(questions[0]) == 5000
    kept = questions.index(None)
    assert 0 < kept < 12 and questions[kept:] == [None] * (12 - kept)


def test_a_cut_keeps_pending_dependencies(monkeypatch):
    """With 12 dependencies of which 11 landed, the pending one is among the 10 sent, so the
    card never reads the task as ready."""
    tasks = [_dispatch_task(i, "landed") for i in range(11)] + [_dispatch_task(11, "planned")]
    deps = [f"t{i}" for i in range(12)]
    tasks.append({**_dispatch_task(12, "planned"), "depends_on": deps})
    _dispatch(monkeypatch, {**_dispatch_plan("run", 0), "tasks": tasks})
    last = _status()["tasks"][-1]
    assert last["depends_on"] == deps[:9] + ["t11"]
    assert last["depends_on_omitted"] == 2


@pytest.mark.parametrize("reply", [[], None, "plan", 3])
def test_a_plan_reply_that_is_not_an_object_is_refused(monkeypatch, reply):
    _dispatch(monkeypatch, reply)
    with pytest.raises(ToolError, match="is not an object"):
        _status()


@pytest.mark.parametrize("tasks", [["t1"], [None], {"id": "t1"}, "t1"])
def test_tasks_that_are_not_objects_are_refused(monkeypatch, tasks):
    _dispatch(monkeypatch, {**_dispatch_plan("run", 0), "tasks": tasks})
    with pytest.raises(ToolError, match="not a list of objects"):
        _status()


def test_a_plan_list_that_is_not_a_list_is_refused(monkeypatch):
    _dispatch(monkeypatch, {}, {"plans": []})
    with pytest.raises(ToolError, match="not a list"):
        _status({})


@pytest.mark.parametrize("total", [float("inf"), float("nan"), 2**53, -1, "12", True, 3.0])
def test_a_broken_tasks_total_falls_back_to_the_task_count(monkeypatch, total):
    _dispatch(monkeypatch, {**_dispatch_plan("run", 2), "tasks_total": total})
    out = _status()
    assert out["tasks_total"] == 2
    assert _schema_errors("DispatchRunWidget", out) == []


def test_a_step_with_no_tool_name_reads_as_its_text(monkeypatch):
    task = _dispatch_task(1, "running")
    task["steps"] = [{**task["steps"][0], "tool": None, "text": "thinking it over"}]
    _dispatch(monkeypatch, {**_dispatch_plan("run", 1), "tasks": [task]})
    assert _status()["tasks"][0]["step"] == "thinking it over"


def test_open_url_for_a_plan_passes_the_consoles_open_id_rule(monkeypatch):
    """open_url carries the name as the console's OPEN_ID (notices.REF_ID) accepts it."""
    _dispatch(monkeypatch, _dispatch_plan("Old_Plan.v2", 1))
    url = _status({"plan": "Old_Plan.v2"})["open_url"]
    assert url == "https://sazed.tail77c590.ts.net/?open=dispatch:Old_Plan.v2"
    assert notices.REF_ID.fullmatch(url.rpartition(":")[2])


@pytest.mark.parametrize("bad_id", [["x"], {"a": 1}, None, 7])
def test_a_task_id_that_is_not_text_does_not_break_the_call(monkeypatch, bad_id):
    tasks = [{**_dispatch_task(1, "landed"), "id": bad_id}, _dispatch_task(2, "running")]
    _dispatch(monkeypatch, {**_dispatch_plan("run", 0), "tasks": tasks})
    out = _status()
    assert [t["id"] for t in out["tasks"]] == ["", "t2"]
    assert _schema_errors("DispatchRunWidget", out) == []


def _fat(task: dict) -> dict:
    """A task near every bound, so a few dozen of them pass 100,000 characters."""
    return {**task, "id": f"{task['id']}-" + "i" * 190, "depends_on": ["d" * 200] * 10}


def _trimmed(monkeypatch, tasks: list[dict]) -> list[str]:
    _dispatch(monkeypatch, {**_dispatch_plan("run", 0), "tasks": tasks})
    result = asyncio.run(mcp.call_tool("dispatch_status", {"plan": "run"}))
    assert len(result.content[0].text) * 2 <= 100_000
    assert _schema_errors("DispatchRunWidget", result.structuredContent) == []
    kept = [t["id"].partition("-")[0] for t in result.structuredContent["tasks"]]
    assert len(kept) < len(tasks)
    return kept


def test_trim_keeps_the_next_task_over_landed_ones(monkeypatch):
    """The review's repro: 97 landed, one asking, then the planned task the Next line names."""
    tasks = [_fat(_dispatch_task(i, "landed")) for i in range(97)]
    tasks += [_fat(_dispatch_task(97, "waiting")), _fat(_dispatch_task(98, "planned"))]
    assert _trimmed(monkeypatch, tasks)[-2:] == ["t97", "t98"]


def test_trim_keeps_the_first_asking_task_over_running_ones(monkeypatch):
    tasks = [_fat(_dispatch_task(i, "running")) for i in range(60)]
    tasks.append(_fat(_dispatch_task(60, "waiting")))
    assert _trimmed(monkeypatch, tasks)[-1] == "t60"


def test_trim_keeps_running_tasks_over_failed_ones(monkeypatch):
    tasks = [_fat(_dispatch_task(i, "cleaned")) for i in range(60)]
    for task in tasks:
        task["rows"] = task["rows"][:2]
    tasks.append(_fat(_dispatch_task(60, "running")))
    kept = _trimmed(monkeypatch, tasks)
    assert kept[-1] == "t60"


def test_trim_keeps_failed_tasks_over_landed_ones(monkeypatch):
    tasks = [_fat(_dispatch_task(i, "landed")) for i in range(60)]
    failed = _fat(_dispatch_task(60, "cleaned"))
    failed["rows"] = failed["rows"][:2]
    tasks.append(failed)
    assert _trimmed(monkeypatch, tasks)[-1] == "t60"


CONSOLE = "https://sazed.tail77c590.ts.net/?open="


def _services(monkeypatch, rows: list[dict]) -> list[dict]:
    async def value(v):
        return v

    payload = {**SERVICES, "services": rows}
    monkeypatch.setattr(services, "list_services", lambda group, compact: value(payload))
    return asyncio.run(mcp.call_tool("homelab_services", {})).structuredContent["services"]


def _service(sid: str, **state) -> dict:
    return {"id": sid, "name": sid, "group": "apps", "up": False, "in_maintenance": False, **state}


def test_homelab_services_links_only_down_services():
    """The down service opens as ?open=service:<its own id>; the up one gets no open_url."""
    up, down = asyncio.run(mcp.call_tool("homelab_services", {})).structuredContent["services"]
    assert "open_url" not in up
    assert down["open_url"] == f"{CONSOLE}service:b"


@pytest.mark.parametrize(
    "state",
    [{"up": True}, {"up": None}, {"in_maintenance": True}, {"lifecycle": "planned"}],
)
def test_services_the_card_does_not_draw_as_down_get_no_link(monkeypatch, state):
    """Up, unknown, in-maintenance and planned services are not down on the Homelab card."""
    [row] = _services(monkeypatch, [_service("jellyseerr", **state)])
    assert "open_url" not in row


@pytest.mark.parametrize("sid", ["a b", "..", "x/y", "a" * 201, "", None, 7])
def test_a_service_id_off_the_open_id_rule_gets_no_link(monkeypatch, sid):
    [row] = _services(monkeypatch, [_service(sid)])
    assert "open_url" not in row


def test_a_down_service_link_adds_only_open_url(monkeypatch):
    """open_url is the one field a down row gains, so private rows look like the rest."""
    row = {
        "id": "jellyseerr",
        "name": "Jellyseerr",
        "group": "apps",
        "container": 100,
        "lifecycle": "active",
        "up": False,
        "detail": "HTTP 502",
        "since": "2026-11-20T10:00:00+00:00",
        "in_maintenance": False,
        "muted": False,
        "notes": None,
    }
    [out] = _services(monkeypatch, [row])
    assert out == {**row, "open_url": f"{CONSOLE}service:jellyseerr"}


def test_many_down_services_stay_bounded(monkeypatch):
    rows = [_service(f"service-{i:03d}", detail="HTTP 502" * 10) for i in range(150)]
    out = _services(monkeypatch, rows)
    assert all(r["open_url"] == f"{CONSOLE}service:{r['id']}" for r in out)
    result = asyncio.run(mcp.call_tool("homelab_services", {}))
    assert len(result.content[0].text) * 2 <= 100_000
    assert _schema_errors("HomelabWidget", result.structuredContent) == []


def test_homelab_container_has_no_open_url():
    """The console opens no container kind, so the Container card gets no console link."""
    out = asyncio.run(mcp.call_tool("homelab_container", {"vmid": 104})).structuredContent
    assert "open_url" not in out


def _job_status(job_id: str) -> dict:
    return asyncio.run(mcp.call_tool("job_status", {"job_id": job_id})).structuredContent


def test_job_status_links_the_job_into_the_console():
    out = _job_status(RUNNING_JOB_UUID)
    assert out["open_url"] == f"{CONSOLE}job:{RUNNING_JOB_UUID}"


def test_delegate_code_task_links_the_new_job_under_the_same_id(monkeypatch):
    """An uppercase id comes back lowercased in job_id and the link alike, so they agree."""
    _command(monkeypatch, {**JOB, "id": RUNNING_JOB_UUID.upper(), "status": "needs_approval"})
    args = {"repo": "owner/repo", "instruction": "Fix it"}
    out = asyncio.run(mcp.call_tool("delegate_code_task", args)).structuredContent
    assert out["open_url"] == f"{CONSOLE}job:{RUNNING_JOB_UUID}"
    assert out["job_id"] == RUNNING_JOB_UUID


def test_list_jobs_job_id_matches_its_link(monkeypatch):
    _command(monkeypatch, {"jobs": [{**JOBS["jobs"][1], "id": RUNNING_JOB_UUID.upper()}]})
    [row] = asyncio.run(mcp.call_tool("list_jobs", {})).structuredContent["jobs"]
    assert row["job_id"] == RUNNING_JOB_UUID
    assert row["open_url"] == f"{CONSOLE}job:{RUNNING_JOB_UUID}"


def test_list_jobs_links_each_job_with_a_uuid():
    """A row whose id is not a uuid gets no open_url; the others open as ?open=job:<uuid>."""
    plain, linked = asyncio.run(mcp.call_tool("list_jobs", {})).structuredContent["jobs"]
    assert "open_url" not in plain
    assert linked["open_url"] == f"{CONSOLE}job:{RUNNING_JOB_UUID}"


@pytest.mark.parametrize("bad", ["j1", "../jobs", "", None, 7])
def test_a_job_id_that_is_not_a_uuid_gets_no_link(monkeypatch, bad):
    _command(monkeypatch, {**JOB, "id": bad})
    assert "open_url" not in _job_status(RUNNING_JOB_UUID)
    _command(monkeypatch, {"jobs": [{**JOBS["jobs"][0], "id": bad}]})
    [row] = asyncio.run(mcp.call_tool("list_jobs", {})).structuredContent["jobs"]
    assert "open_url" not in row


def _started(seconds_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds_ago)).isoformat()


def test_elapsed_s_counts_while_a_job_runs(monkeypatch):
    _command(monkeypatch, {**RUNNING_JOB, "started_at": _started(90)})
    assert 90 <= _job_status(RUNNING_JOB_UUID)["elapsed_s"] < 100


def test_a_waiting_job_reports_how_long_it_ran_not_how_long_it_waited(monkeypatch):
    """A needs_input run ended when it asked: elapsed_s is finished_at - started_at."""
    asked = datetime.now(UTC) - timedelta(days=2)
    job = {
        **RUNNING_JOB,
        "status": "needs_input",
        "started_at": (asked - timedelta(minutes=4)).isoformat(),
        "finished_at": asked.isoformat(),
    }
    _command(monkeypatch, job)
    assert _job_status(RUNNING_JOB_UUID)["elapsed_s"] == 240


def test_a_waiting_job_with_no_finish_time_has_no_elapsed_s(monkeypatch):
    _command(monkeypatch, {**RUNNING_JOB, "status": "needs_input", "started_at": _started(90)})
    assert "elapsed_s" not in _job_status(RUNNING_JOB_UUID)


def test_a_start_time_in_the_future_reads_as_zero(monkeypatch):
    _command(monkeypatch, {**RUNNING_JOB, "started_at": _started(-3600)})
    assert _job_status(RUNNING_JOB_UUID)["elapsed_s"] == 0


@pytest.mark.parametrize(
    "status", ["succeeded", "failed", "cancelled", "timed_out", "paused", "queued"]
)
def test_no_elapsed_s_once_a_job_stops(monkeypatch, status):
    _command(monkeypatch, {**RUNNING_JOB, "status": status, "started_at": _started(90)})
    assert "elapsed_s" not in _job_status(RUNNING_JOB_UUID)


def test_no_elapsed_s_without_a_start_time(monkeypatch):
    _command(monkeypatch, {**RUNNING_JOB, "started_at": None})
    assert "elapsed_s" not in _job_status(RUNNING_JOB_UUID)


@pytest.mark.parametrize("status", ["succeeded", "failed", "needs_input", "paused"])
def test_tools_is_the_payloads_tool_call_count(monkeypatch, status):
    _command(monkeypatch, {**RUNNING_JOB, "status": status, "meta": {"tool_calls": 12}})
    assert _job_status(RUNNING_JOB_UUID)["tools"] == 12


@pytest.mark.parametrize(
    ("status", "meta"),
    [
        ("running", {"tool_calls": 12}),
        ("needs_approval", {"tool_calls": 12}),
        ("succeeded", {}),
        ("succeeded", {"tool_calls": "12"}),
        ("succeeded", {"tool_calls": True}),
        ("succeeded", {"tool_calls": -1}),
    ],
)
def test_no_tools_until_the_job_stops_or_when_the_count_is_not_a_count(monkeypatch, status, meta):
    _command(monkeypatch, {**RUNNING_JOB, "status": status, "meta": meta})
    assert "tools" not in _job_status(RUNNING_JOB_UUID)


def test_the_running_sample_validates_with_its_new_fields(monkeypatch):
    job = {**RUNNING_JOB, "status": "needs_input", "started_at": _started(5)}
    _command(monkeypatch, {**job, "finished_at": _started(1)})
    out = _job_status(RUNNING_JOB_UUID)
    assert {"open_url", "elapsed_s", "tools"} <= set(out)
    assert _schema_errors("JobWidget", out) == []
