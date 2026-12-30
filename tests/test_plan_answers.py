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


def _plan(texts: dict[str, str] | None = None, version: int = 7, shown: int | None = None):
    """A plan as Sazed's GET /board/plans/{slug} sends it."""
    texts = {sid: text for sid, (_, text) in SECTIONS.items()} | (texts or {})
    body = "\n\n".join(f"## {SECTIONS[s][0]} {{#{s}}}\n\n{texts[s]}" for s in SECTIONS)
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
                "level": 2,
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


@pytest.mark.parametrize("how", [{"outline": True}, {"section": "build"}])
def test_an_older_version_is_the_one_read_for_an_outline_or_a_section(routes, how):
    routes.on("GET", PLAN, _plan(shown=3))
    out = _read(version=3, **how)
    assert [r.url.query.decode() for r in routes.requests] == ["version=3"]
    assert 3 in (out.get("version"), out.get("shown_version"))


def test_a_plan_under_the_limit_comes_back_whole(routes):
    spare = 60_000 - len(json.dumps(_plan({"build": ""})))
    plan = _plan({"build": "x" * (spare // 2)})
    assert 59_000 < len(json.dumps(plan)) <= 60_000
    routes.on("GET", PLAN, plan)
    assert _read() == plan


def test_a_plan_past_the_limit_comes_back_as_its_outline_and_says_to_ask_for_a_section(routes):
    others = sum(len(text) for sid, (_, text) in SECTIONS.items() if sid != "build")
    plan = _plan({"build": "y" * (60_001 - others)})
    routes.on("GET", PLAN, plan)
    out = _read()
    _assert_outline(out, plan)
    assert out["version"] == 7
    assert any(isinstance(v, str) and "section" in v.lower() for v in out.values())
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


def _patch(routes, problems: list) -> dict:
    """plan_map_patch against a plan at version 7 that the patch moves to 8."""
    new_map = {
        "lanes": [*WHOLE_MAP["lanes"], {"id": "later", "name": "Later"}],
        "stops": [*WHOLE_MAP["stops"], {"id": "triage", "lane": "later", "title": "Triage"}],
        "edges": [],
        "problems": problems,
    }

    def read():
        return SAVED if routes.writes else _plan({"build": SECRET}, version=7)

    routes.on("GET", PLAN, read)
    routes.on("POST", f"{PLAN}/map", {"slug": "trail", "version": 8, "map": new_map})
    return asyncio.run(mcp_server.plan_map_patch("trail", PATCH_OPS, "add triage", 7))


def _leaves(value) -> set[str]:
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return set().union(*(_leaves(v) for v in value)) if value else set()
    return {value} if isinstance(value, str) else set()


def test_a_map_patch_answers_with_the_plan_the_ids_changed_and_its_problems(routes):
    out = _patch(routes, PROBLEMS)
    assert {k: out[k] for k in BRIEF} == BRIEF
    assert out["problems"] == PROBLEMS
    changed = _leaves({k: v for k, v in out.items() if k not in (*BRIEF, "problems")})
    assert {"later", "triage", "old-stop"} <= changed
    assert "intake" not in changed
    sent = json.dumps(out)
    assert "Untouched stop" not in sent and SECRET not in sent
    assert "map" not in out and "body" not in out
    assert [(m, p) for m, p, _ in routes.writes] == [("POST", f"{PLAN}/map")]


def test_a_map_patch_with_nothing_wrong_reports_no_problems(routes):
    assert _patch(routes, [])["problems"] == []


@pytest.mark.parametrize(("chars", "kept"), [(0, None), (4, 4), (5000, 2000)])
def test_an_outline_carries_the_text_before_the_first_heading_cut(routes, chars, kept):
    routes.on("GET", PLAN, _plan() | {"preamble": "w" * chars})
    intro = _read(outline=True).get("intro")
    assert intro is None if kept is None else len(intro) <= kept and intro.startswith("www")


@pytest.mark.parametrize(("chars", "cut"), [(40_000, False), (70_000, True)])
def test_a_long_plan_with_no_headings_comes_back_as_its_body(routes, chars, cut):
    body = "word " * (chars // 5)
    plan = _plan() | {"body": body, "preamble": body, "sections": []}
    routes.on("GET", PLAN, plan)
    out = _read()
    assert out["version"] == 7
    assert (len(out["body"]) < len(body.rstrip())) is cut
    assert len(out["body"]) <= 60_000
    assert out["truncated"]
