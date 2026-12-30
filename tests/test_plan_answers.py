"""plan_read gives an outline or one section, and a plan write answers without the plan."""

import asyncio
import json

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from app import mcp_server
from app.mcp_server import mcp

PLAN = "/board/plans/trail"
SECTIONS = {
    "intro": ("Why walk", "Alpha words about the trail."),
    "build": ("Build the gate", "Bravo words about the gate."),
    "ship": ("Open it", "Charlie words about opening."),
}
CARDS = {"intro": 0, "build": 2, "ship": 1}
LEVELS = {"intro": 2, "build": 2, "ship": 3}


def _plan(texts: dict[str, str] | None = None, version: int = 7, shown: int | None = None):
    """A plan as Sazed's GET /board/plans/{slug} sends it."""
    texts = {sid: text for sid, (_, text) in SECTIONS.items()} | (texts or {})
    body = "\n\n".join(
        f"{'#' * LEVELS[s]} {SECTIONS[s][0]} {{#{s}}}\n\n{texts[s]}" for s in SECTIONS
    )
    return {
        "id": "p1",
        "slug": "trail",
        "title": "Trail plan",
        "state": "active",
        "project": "trail",
        "version": version,
        "shown_version": shown or version,
        "body": body,
        "preamble": "",
        "sections": [
            {
                "id": s,
                "title": SECTIONS[s][0],
                "level": LEVELS[s],
                "text": texts[s],
                "cards": [{"id": f"item:{s}-{n}", "title": "A card"} for n in range(CARDS[s])],
            }
            for s in SECTIONS
        ],
        "unlinked_cards": [],
    }


BIG = {"intro": "word " * 6000, "build": "Bravo " * 5000, "ship": "last " * 6000}


def _read(**kwargs):
    return asyncio.run(mcp_server.plan_read("trail", **kwargs))


def _assert_outline(out: dict, plan: dict) -> None:
    assert (out["title"], out["state"]) == ("Trail plan", "active")
    assert "body" not in out and "preamble" not in out
    assert [s["id"] for s in out["sections"]] == list(SECTIONS)
    for row, section in zip(out["sections"], plan["sections"], strict=True):
        assert row["title"] == section["title"]
        assert row["level"] == section["level"]
        assert row["characters"] == len(section["text"])
        assert row.get("cards", row.get("card_count")) == len(section["cards"])
        assert "text" not in row
    sent = json.dumps(out)
    for section in plan["sections"]:
        assert section["text"][:30] not in sent


def test_plan_read_takes_an_optional_section_and_outline():
    schema = next(t for t in asyncio.run(mcp.list_tools()) if t.name == "plan_read").inputSchema
    assert set(schema["properties"]) == {"slug", "version", "section", "outline"}
    assert schema["required"] == ["slug"]


@pytest.mark.parametrize("version", [None, 3])
def test_a_small_plan_comes_back_whole(routes, version):
    plan = _plan(shown=version)
    routes.on("GET", PLAN, plan)
    assert _read(version=version) == plan
    assert [r.url.query.decode() for r in routes.requests] == [
        f"version={version}" if version else ""
    ]


def test_outline_gives_each_sections_size_and_cards_and_no_text(routes):
    routes.on("GET", PLAN, _plan())
    out = _read(outline=True)
    _assert_outline(out, _plan())
    assert out["version"] == 7
    assert routes.calls == [("GET", PLAN)]


def test_a_section_comes_back_alone_with_the_version(routes):
    routes.on("GET", PLAN, _plan())
    out = _read(section="build")
    sent = json.dumps(out)
    assert "Bravo words about the gate." in sent and "Build the gate" in sent
    assert "Alpha words" not in sent and "Charlie words" not in sent
    assert "body" not in out
    assert out["version"] == 7
    assert routes.calls == [("GET", PLAN)]


def _holding(value, text: str) -> dict | None:
    """The dict in an answer whose text is this one."""
    if isinstance(value, dict) and value.get("text") == text:
        return value
    children = value.values() if isinstance(value, dict) else value
    if not isinstance(value, dict | list):
        return None
    return next((found for v in children if (found := _holding(v, text))), None)


@pytest.mark.parametrize("sid", ["build", "ship"])
def test_a_section_read_alone_carries_its_heading_level(routes, sid):
    routes.on("GET", PLAN, _plan())
    out = _read(section=sid)
    found = _holding(out, SECTIONS[sid][1])
    assert found is not None
    assert found.get("level", out.get("level")) == LEVELS[sid]


@pytest.mark.parametrize("how", [{"outline": True}, {"section": "build"}])
def test_an_older_version_says_which_was_read_and_which_is_newest(routes, how):
    routes.on("GET", PLAN, _plan(shown=3))
    out = _read(version=3, **how)
    assert [r.url.query.decode() for r in routes.requests] == ["version=3"]
    assert (out["shown_version"], out["version"]) == (3, 7)


def test_plan_read_is_described_as_saving_on_the_newest_version_only_once_it_is_read():
    tools = asyncio.run(mcp.list_tools())
    text = " ".join(next(t for t in tools if t.name == "plan_read").description.split())
    assert "shown_version" in text and "newest" in text


def _with_body(chars: int) -> dict:
    """A plan whose body is exactly this many characters."""
    build = "y" * (chars - len(_plan({"build": ""})["body"]))
    plan = _plan({"build": build})
    assert len(plan["body"]) == chars
    return plan


@pytest.mark.parametrize("chars", [40_000, 60_000])
def test_a_long_plan_whose_body_fits_comes_back_with_it_and_its_sections_listed(routes, chars):
    plan = _with_body(chars)
    assert len(json.dumps(plan)) > 60_000
    routes.on("GET", PLAN, plan)
    out = _read()
    assert out["body"] == plan["body"]
    assert (out["slug"], out["title"], out["state"]) == ("trail", "Trail plan", "active")
    assert (out["version"], out["shown_version"]) == (7, 7)
    assert [
        (s["id"], s["title"], s["level"], s["characters"], s.get("cards", s.get("card_count")))
        for s in out["sections"]
    ] == [
        (s["id"], s["title"], s["level"], len(s["text"]), len(s["cards"])) for s in plan["sections"]
    ]
    assert not any("text" in s for s in out["sections"])
    assert "truncated" not in out


def test_a_plan_under_the_limit_comes_back_whole(routes):
    spare = 60_000 - len(json.dumps(_plan({"build": ""})))
    plan = _plan({"build": "x" * (spare // 2)})
    assert 59_000 < len(json.dumps(plan)) <= 60_000
    routes.on("GET", PLAN, plan)
    assert _read() == plan


def test_a_plan_whose_body_is_past_the_limit_comes_back_as_its_outline(routes):
    plan = _with_body(60_001)
    routes.on("GET", PLAN, plan)
    out = _read()
    _assert_outline(out, plan)
    assert out["version"] == 7
    assert "section" in out["truncated"].lower()
    assert len(json.dumps(out)) < 2000


def test_a_section_of_a_long_plan_comes_back_whole(routes):
    routes.on("GET", PLAN, _plan(BIG))
    sent = json.dumps(_read(section="build"))
    assert BIG["build"] in sent
    assert BIG["intro"][:30] not in sent and BIG["ship"][:30] not in sent


@pytest.mark.parametrize("texts", [None, BIG], ids=["short", "long"])
def test_an_unknown_section_names_the_ones_there_are(routes, texts):
    routes.on("GET", PLAN, _plan(texts))
    with pytest.raises(ToolError) as caught:
        _read(section="paint")
    assert all(sid in str(caught.value) for sid in (*SECTIONS, "paint"))
    assert routes.calls == [("GET", PLAN)]


@pytest.mark.parametrize("section", ["../../jobs", "build?x=1", "build#x", "%2e%2e", "a/b"])
def test_a_hostile_section_reaches_no_url(routes, section):
    routes.on("GET", PLAN, _plan())
    with pytest.raises(ToolError):
        _read(section=section)
    assert all(str(r.url) == f"http://sazed.test{PLAN}" for r in routes.requests)


@pytest.mark.parametrize("how", [{"outline": True}, {"section": "build"}])
def test_a_bad_slug_is_still_refused_before_any_request(routes, how):
    with pytest.raises(ToolError):
        asyncio.run(mcp_server.plan_read("../jobs", **how))
    assert routes.calls == []


SECRET = "Delta words that must not be sent back."
WHOLE_MAP = {
    "lanes": [{"id": "here", "name": "Here"}],
    "stops": [{"id": "intake", "lane": "here", "title": "Untouched stop"}],
    "edges": [],
}
SAVED = _plan({"build": SECRET}, version=8) | {"map": WHOLE_MAP}
NAMED = ["later", "old-stop", "triage"]
BRIEF = {"slug": "trail", "title": "Trail plan", "state": "active", "version": 8}

PLAN_WRITES = {
    "plan_save": (
        lambda: mcp_server.plan_save("trail", "new body", "say why", 7),
        ("POST", f"{PLAN}/versions"),
        {"body": "new body", "reason": "say why", "expected_version": 7, "author": "agent:claude"},
    ),
    "plan_create": (
        lambda: mcp_server.plan_create("trail", "Trail plan", "new body", "say why", "trail"),
        ("POST", "/board/plans"),
        {
            "slug": "trail",
            "title": "Trail plan",
            "body": "new body",
            "reason": "say why",
            "author": "agent:claude",
            "project": "trail",
        },
    ),
    "plan_update": (
        lambda: mcp_server.plan_update("trail", state="active"),
        ("PATCH", PLAN),
        {"state": "active"},
    ),
}


@pytest.mark.parametrize("tool", PLAN_WRITES)
def test_a_plan_write_answers_with_slug_title_state_and_version_only(routes, tool):
    call, (method, path), body = PLAN_WRITES[tool]
    routes.on(method, path, SAVED)
    out = asyncio.run(call())
    assert out == BRIEF
    assert routes.writes == [(method, path, body)]


PATCH_OPS = [
    {"op": "put_lane", "lane": {"id": "later", "name": "Later"}},
    {"op": "put_stop", "stop": {"id": "triage", "lane": "later", "title": "Triage"}},
    {"op": "remove", "id": "old-stop"},
]
PROBLEMS = [{"stop": "triage", "link": "section:gone"}]


def _patch(routes, ops: list, problems: list | None = None) -> dict:
    """plan_map_patch where Sazed saves version 8."""
    new_map = {**WHOLE_MAP, "problems": problems or []}
    routes.on("POST", f"{PLAN}/map", {"slug": "trail", "version": 8, "map": new_map})
    return asyncio.run(mcp_server.plan_map_patch("trail", ops, "add triage", 7))


def test_a_map_patch_answers_with_the_ids_its_ops_named_and_the_problems(routes):
    out = _patch(routes, PATCH_OPS, PROBLEMS)
    assert set(out) == {"slug", "version", "changed", "problems"}
    assert (out["slug"], out["version"], out["problems"]) == ("trail", 8, PROBLEMS)
    assert sorted(set(out["changed"])) == NAMED
    assert routes.calls == [("POST", f"{PLAN}/map")]


def test_a_map_patch_with_nothing_wrong_reports_no_problems(routes):
    assert _patch(routes, PATCH_OPS)["problems"] == []


ODD_OPS = [
    {},
    {"op": ["put_stop"]},
    {"op": "unknown"},
    {"op": "put_stop"},
    {"op": "put_stop", "stop": None},
    {"op": "put_stop", "stop": "triage"},
    {"op": "put_stop", "stop": {}},
    {"op": "put_stop", "stop": {"id": ["a"]}},
    {"op": "put_stop", "stop": {"id": {"a": 1}}},
    {"op": "put_lane", "lane": None},
    {"op": "put_lane", "lane": [1]},
    {"op": "put_edge"},
    {"op": "put_edge", "edge": [1]},
    {"op": "put_edge", "edge": {"from": ["a"], "to": None}},
    {"op": "put_map", "map": None},
    {"op": "put_map", "map": {"stops": "x", "lanes": [None, 1], "edges": {}}},
    {"op": "remove"},
    {"op": "remove", "id": {"a": 1}},
]


@pytest.mark.parametrize("op", ODD_OPS)
def test_an_odd_op_sazed_saves_never_fails_the_call(routes, op):
    out = _patch(routes, [op, *PATCH_OPS])
    assert out["version"] == 8
    assert all(name in out["changed"] for name in NAMED)


@pytest.mark.parametrize("op", ODD_OPS)
def test_an_odd_op_sazed_refuses_reaches_the_agent_as_sazeds_reason(routes, op):
    routes.on("POST", f"{PLAN}/map", {"detail": "that op makes no sense"}, 422)
    with pytest.raises(ToolError, match="^that op makes no sense$"):
        asyncio.run(mcp_server.plan_map_patch("trail", [op], "add triage", 7))
    assert routes.writes == [
        (
            "POST",
            f"{PLAN}/map",
            {"ops": [op], "author": "agent:claude", "reason": "add triage", "expected_version": 7},
        )
    ]


def test_plan_map_patch_is_described_as_answering_with_the_ids_the_ops_named():
    tools = asyncio.run(mcp.list_tools())
    text = next(t for t in tools if t.name == "plan_map_patch").description
    assert "changed" in text and "named" in text


@pytest.mark.parametrize("chars", [4, 5000, 20_000])
def test_an_outline_carries_the_text_before_the_first_heading(routes, chars):
    routes.on("GET", PLAN, _plan() | {"preamble": "w" * chars})
    assert _read(outline=True)["intro"] == "w" * chars


def test_an_intro_past_its_limit_is_cut(routes):
    routes.on("GET", PLAN, _plan() | {"preamble": "w" * 30_000})
    intro = _read(outline=True)["intro"]
    assert 19_000 < len(intro) <= 20_000 and intro.startswith("www")


def test_an_outline_of_a_plan_that_starts_on_a_heading_has_no_intro(routes):
    routes.on("GET", PLAN, _plan())
    assert _read(outline=True).get("intro") is None


def _headless(chars: int) -> dict:
    body = "word " * (chars // 5)
    return _plan() | {"body": body, "preamble": body, "sections": []}


def test_a_short_plan_with_no_headings_comes_back_whole(routes):
    routes.on("GET", PLAN, _headless(10_000))
    assert _read() == _headless(10_000)


def test_a_long_plan_with_no_headings_that_fits_comes_back_with_its_whole_body(routes):
    plan = _headless(40_000)
    routes.on("GET", PLAN, plan)
    out = _read()
    assert (out["version"], out["body"]) == (7, plan["body"])
    assert "truncated" not in out


def test_a_plan_with_no_headings_past_the_limit_is_cut_and_says_so(routes):
    plan = _headless(70_000)
    routes.on("GET", PLAN, plan)
    out = _read()
    assert out["version"] == 7
    assert len(out["body"]) <= 60_000 < len(plan["body"])
    assert out["truncated"]
