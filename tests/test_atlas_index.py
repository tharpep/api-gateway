"""Atlas index search: the matching rules, the 300 s cache and the atlas_search MCP tool."""

import asyncio
import itertools
from types import SimpleNamespace

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from app import atlas_index, mcp_server

URL = "https://raw.githubusercontent.com/tharpep/atlas/main/index.json"
BLOB = "https://github.com/tharpep/atlas/blob/main/"
TTL = 300
KINDS = ["catalog", "reference", "learning"]

ENTRIES = [
    {
        "id": "api-gateway",
        "kind": "catalog",
        "title": "API gateway",
        "summary": "One front for Google APIs and the MCP endpoint.",
        "path": "catalog/api-gateway.yml",
        "tags": ["python", "fastapi"],
    },
    {
        "id": "langfuse",
        "kind": "reference",
        "title": "Langfuse",
        "summary": "Open source tracing for LLM apps.",
        "path": "references/agents/langfuse.yml",
        "tags": ["agents", "tracing"],
    },
    {
        "id": "app-starter",
        "kind": "catalog",
        "title": "App starter",
        "summary": "Copier template for a React app.",
        "path": "catalog/app-starter.yml",
        "tags": ["react", "UI"],
    },
    {
        "id": "measure-first",
        "kind": "learning",
        "title": "Measure first",
        "summary": "Measure before you tune.",
        "path": "learnings/measure-first.md",
        "tags": [],
    },
    {
        "id": "agentops",
        "kind": "reference",
        "title": "AgentOps",
        "summary": "Session capture for agents.",
        "path": "references/agents/agentops.yml",
        "tags": ["agents", "tracing", "replay"],
    },
]


def ids(hits: list[dict]) -> list[str]:
    return [hit["id"] for hit in hits]


def many(count: int) -> list[dict]:
    """Count entries that all match the word 'bulk', ids numbered in index order."""
    return [
        {
            "id": f"bulk-{i:03d}",
            "kind": "catalog",
            "title": f"Bulk {i}",
            "summary": "A bulk entry.",
            "path": f"catalog/bulk-{i:03d}.yml",
            "tags": ["bulk"],
        }
        for i in range(count)
    ]


class Clock:
    def __init__(self, start: float):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


_epochs = itertools.count(1_000_000, 100_000)


@pytest.fixture(autouse=True)
def clock(monkeypatch) -> Clock:
    """A fake monotonic clock, an empty cache and a fresh lock, all restored after the test."""
    fake = Clock(next(_epochs))
    monkeypatch.setattr(atlas_index, "time", SimpleNamespace(monotonic=fake))
    monkeypatch.setattr(atlas_index, "_cache", None)
    monkeypatch.setattr(atlas_index, "_fetch_lock", asyncio.Lock())
    return fake


class Upstream:
    """Stands in for raw.githubusercontent.com: plays queued replies, then repeats the last.

    A dict is a 200 JSON body, a str a 200 raw body, an int a status, an Exception is raised.
    """

    def __init__(self, *replies: object, delay: float = 0.0):
        self.replies = list(replies) or [{"entries": ENTRIES}]
        self.urls: list[str] = []
        self.delay = delay

    @property
    def fetches(self) -> int:
        return len(self.urls)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if self.delay:
            await asyncio.sleep(self.delay)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, int):
            return httpx.Response(reply, text="nope")
        if isinstance(reply, str):
            return httpx.Response(200, text=reply)
        return httpx.Response(200, json=reply)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))


def load(upstream: Upstream) -> list[dict]:
    async def go() -> list[dict]:
        async with upstream.client() as client:
            return await atlas_index.load_index(client)

    return asyncio.run(go())


@pytest.fixture
def tool(monkeypatch):
    """Run atlas_search with the shared client faked; returns a builder of (run, upstream)."""
    clients: list[httpx.AsyncClient] = []

    def build(*replies: object):
        upstream = Upstream(*replies)
        client = upstream.client()
        clients.append(client)
        monkeypatch.setattr(mcp_server, "get_client", lambda: client)
        return (lambda **kwargs: asyncio.run(mcp_server.atlas_search(**kwargs))), upstream

    yield build
    for client in clients:
        asyncio.run(client.aclose())


def test_the_index_urls_are_the_public_atlas_ones():
    assert atlas_index.ATLAS_INDEX_URL == URL
    assert atlas_index.ATLAS_BLOB == BLOB


class TestQuery:
    def test_every_word_must_match(self):
        assert ids(atlas_index.matching(ENTRIES, "agents tracing")) == ["langfuse", "agentops"]
        assert ids(atlas_index.matching(ENTRIES, "agents replay")) == ["agentops"]

    def test_one_missing_word_rejects_the_entry(self):
        assert atlas_index.matching(ENTRIES, "tracing react") == []

    def test_words_may_match_in_different_fields(self):
        hits = atlas_index.matching(ENTRIES, "langfuse open tracing")
        assert ids(hits) == ["langfuse"]

    def test_word_order_and_extra_whitespace_do_not_matter(self):
        hits = atlas_index.matching(ENTRIES, "  tracing   agents ")
        assert ids(hits) == ["langfuse", "agentops"]

    @pytest.mark.parametrize(
        ("query", "want"),
        [
            ("measure-first", "measure-first"),
            ("langfuse", "langfuse"),
            ("copier", "app-starter"),
            ("fastapi", "api-gateway"),
        ],
        ids=["id", "title", "summary", "tags"],
    )
    def test_each_searched_field_matches(self, query, want):
        assert want in ids(atlas_index.matching(ENTRIES, query))

    def test_a_word_found_only_in_tags_matches(self):
        hits = atlas_index.matching(ENTRIES, "replay")
        assert ids(hits) == ["agentops"]
        assert "replay" not in hits[0]["summary"].lower()
        assert "replay" not in hits[0]["title"].lower()
        assert "replay" not in hits[0]["id"]

    def test_the_path_is_not_searched(self):
        assert atlas_index.matching(ENTRIES, "yml") == []

    def test_matching_ignores_case_in_the_query(self):
        assert ids(atlas_index.matching(ENTRIES, "LANGFUSE TRACING")) == ["langfuse"]

    def test_matching_ignores_case_in_the_entry(self):
        assert ids(atlas_index.matching(ENTRIES, "ui")) == ["app-starter"]
        assert ids(atlas_index.matching(ENTRIES, "agentops")) == ["agentops"]

    def test_an_empty_query_matches_everything(self):
        assert ids(atlas_index.matching(ENTRIES)) == ids(ENTRIES)

    def test_a_query_nothing_matches_gives_an_empty_list(self):
        assert atlas_index.matching(ENTRIES, "zzzz") == []


class TestFilters:
    def test_tag_matches_one_of_the_tags(self):
        assert ids(atlas_index.matching(ENTRIES, tag="tracing")) == ["langfuse", "agentops"]

    def test_tag_is_case_insensitive_in_both_directions(self):
        assert ids(atlas_index.matching(ENTRIES, tag="ui")) == ["app-starter"]
        assert ids(atlas_index.matching(ENTRIES, tag="REACT")) == ["app-starter"]

    def test_tag_must_match_exactly_not_as_a_part(self):
        assert atlas_index.matching(ENTRIES, tag="trac") == []
        assert atlas_index.matching(ENTRIES, tag="tracing-extra") == []

    def test_tag_does_not_match_words_that_are_only_in_the_text(self):
        assert atlas_index.matching(ENTRIES, tag="copier") == []

    def test_kind_matches_exactly(self):
        hits = atlas_index.matching(ENTRIES, kind="catalog")
        assert ids(hits) == ["api-gateway", "app-starter"]
        assert ids(atlas_index.matching(ENTRIES, kind="learning")) == ["measure-first"]

    def test_kind_is_not_matched_as_a_part(self):
        assert atlas_index.matching(ENTRIES, kind="refer") == []
        assert atlas_index.matching(ENTRIES, kind="REFERENCE") == []

    def test_query_tag_and_kind_all_apply_together(self):
        hits = atlas_index.matching(ENTRIES, "agents", tag="tracing", kind="reference")
        assert ids(hits) == ["langfuse", "agentops"]
        hits = atlas_index.matching(ENTRIES, "session", tag="tracing", kind="reference")
        assert ids(hits) == ["agentops"]

    def test_each_filter_can_exclude_what_the_others_allow(self):
        assert atlas_index.matching(ENTRIES, "agents", tag="tracing", kind="catalog") == []
        assert atlas_index.matching(ENTRIES, "react", tag="tracing", kind="catalog") == []
        assert atlas_index.matching(ENTRIES, "zzzz", tag="tracing", kind="reference") == []


class TestOrder:
    def test_results_keep_index_order(self):
        shuffled = [ENTRIES[4], ENTRIES[1], ENTRIES[0], ENTRIES[3], ENTRIES[2]]
        assert ids(atlas_index.matching(shuffled)) == ids(shuffled)
        assert ids(atlas_index.matching(shuffled, tag="agents")) == ["agentops", "langfuse"]


class TestMatchingHits:
    def test_a_hit_keeps_the_entry_fields(self):
        (hit,) = atlas_index.matching(ENTRIES, "measure")
        for key in ("id", "kind", "title", "summary", "path"):
            assert hit[key] == ENTRIES[3][key]

    def test_matching_does_not_change_the_entries_it_was_given(self):
        entries = [dict(e) for e in ENTRIES]
        atlas_index.matching(entries)
        assert entries == ENTRIES

    def test_an_entry_without_a_tags_key_counts_as_having_none(self):
        bare = {k: v for k, v in ENTRIES[3].items() if k != "tags"}
        entries = [bare, ENTRIES[1]]
        assert ids(atlas_index.matching(entries, "measure")) == ["measure-first"]
        assert ids(atlas_index.matching(entries)) == ["measure-first", "langfuse"]
        assert ids(atlas_index.matching(entries, tag="tracing")) == ["langfuse"]
        assert atlas_index.matching([bare], tag="anything") == []

    def test_none_fields_count_as_empty_text_not_the_word_none(self):
        blank = {"id": "blank", "title": None, "summary": None, "path": "x/blank.yml", "tags": None}
        assert ids(atlas_index.matching([blank], "blank")) == ["blank"]
        assert ids(atlas_index.matching([blank])) == ["blank"]
        assert atlas_index.matching([blank], "none") == []
        assert atlas_index.matching([blank], tag="none") == []

    def test_a_none_field_does_not_hide_a_match_in_the_other_fields(self):
        half = {"id": "half", "title": None, "summary": "Has words.", "path": "x/half.yml"}
        assert ids(atlas_index.matching([half], "words half")) == ["half"]

    def test_non_string_tags_are_skipped_not_matched_or_fatal(self):
        odd = {
            "id": "odd",
            "title": "Odd",
            "summary": "Odd tags.",
            "path": "x/odd.yml",
            "tags": ["fine", 5, None, {"a": 1}, ["nested"]],
        }
        assert ids(atlas_index.matching([odd], "fine")) == ["odd"]
        assert ids(atlas_index.matching([odd], tag="fine")) == ["odd"]
        assert atlas_index.matching([odd], tag="5") == []
        assert atlas_index.matching([odd], tag="none") == []
        assert atlas_index.matching([odd], "nested") == []


class TestClampLimit:
    @pytest.mark.parametrize(("limit", "want"), [(0, 1), (-5, 1), (-1, 1)])
    def test_a_limit_below_one_becomes_one(self, limit, want):
        assert atlas_index.clamp_limit(limit) == want

    @pytest.mark.parametrize(("limit", "want"), [(51, 50), (500, 50), (10**9, 50)])
    def test_a_limit_above_fifty_becomes_fifty(self, limit, want):
        assert atlas_index.clamp_limit(limit) == want

    @pytest.mark.parametrize("limit", [1, 2, 20, 49, 50])
    def test_a_limit_from_one_to_fifty_is_kept(self, limit):
        assert atlas_index.clamp_limit(limit) == limit


class TestLoadIndex:
    def test_it_fetches_the_atlas_url_and_returns_the_entries(self):
        upstream = Upstream({"entries": ENTRIES})
        assert load(upstream) == ENTRIES
        assert upstream.urls == [URL]

    def test_a_second_call_inside_the_ttl_makes_no_second_fetch(self, clock):
        upstream = Upstream({"entries": ENTRIES})
        first = load(upstream)
        clock.advance(TTL - 1)
        second = load(upstream)
        assert upstream.fetches == 1
        assert second == first

    def test_a_cached_call_ignores_what_upstream_has_since_changed(self, clock):
        upstream = Upstream({"entries": ENTRIES}, {"entries": ENTRIES[:1]})
        load(upstream)
        clock.advance(10)
        assert load(upstream) == ENTRIES

    def test_a_call_after_the_ttl_fetches_again(self, clock):
        upstream = Upstream({"entries": ENTRIES}, {"entries": ENTRIES[:1]})
        assert load(upstream) == ENTRIES
        clock.advance(TTL + 1)
        assert load(upstream) == ENTRIES[:1]
        assert upstream.fetches == 2

    def test_the_ttl_restarts_from_the_refetch(self, clock):
        upstream = Upstream({"entries": ENTRIES}, {"entries": ENTRIES[:1]})
        load(upstream)
        clock.advance(TTL + 1)
        load(upstream)
        clock.advance(TTL - 1)
        assert load(upstream) == ENTRIES[:1]
        assert upstream.fetches == 2

    @pytest.mark.parametrize("status", [404, 500, 503])
    def test_a_non_2xx_answer_raises_the_upstream_error(self, status):
        with pytest.raises(ToolError):
            load(Upstream(status))

    def test_a_connection_error_raises_the_upstream_error(self):
        with pytest.raises(ToolError):
            load(Upstream(httpx.ConnectError("no route")))

    def test_a_timeout_raises_the_upstream_error(self):
        with pytest.raises(ToolError):
            load(Upstream(httpx.ReadTimeout("slow")))

    @pytest.mark.parametrize("first", [500, httpx.ConnectError("no route")], ids=["http", "conn"])
    def test_a_failed_fetch_leaves_the_cache_unpoisoned(self, first):
        upstream = Upstream(first, {"entries": ENTRIES})
        with pytest.raises(ToolError):
            load(upstream)
        assert load(upstream) == ENTRIES
        assert upstream.fetches == 2

    def test_a_failure_is_not_cached_so_each_call_tries_again(self):
        upstream = Upstream(500, 500, {"entries": ENTRIES})
        for _ in range(2):
            with pytest.raises(ToolError):
                load(upstream)
        assert load(upstream) == ENTRIES
        assert upstream.fetches == 3

    def test_after_a_good_fetch_the_next_good_call_is_cached(self):
        upstream = Upstream(500, {"entries": ENTRIES})
        with pytest.raises(ToolError):
            load(upstream)
        load(upstream)
        load(upstream)
        assert upstream.fetches == 2

    def test_a_failed_refetch_after_the_ttl_raises_and_does_not_serve_stale_entries(self, clock):
        upstream = Upstream({"entries": ENTRIES}, 500, {"entries": ENTRIES[:2]})
        load(upstream)
        clock.advance(TTL + 1)
        with pytest.raises(ToolError):
            load(upstream)
        assert load(upstream) == ENTRIES[:2]


BAD_BODIES = {
    "not-json": "<html>rate limited</html>",
    "empty-object": {},
    "entries-a-string": {"entries": "x"},
    "entries-an-object": {"entries": {"a": 1}},
    "row-without-path": {"entries": [ENTRIES[0], {"id": "no-path", "kind": "catalog"}]},
    "row-with-non-string-path": {"entries": [ENTRIES[0], {"id": "bad", "path": 7}]},
    "row-with-null-path": {"entries": [{"id": "bad", "path": None}]},
}


class TestIndexValidation:
    @pytest.mark.parametrize("body", BAD_BODIES.values(), ids=BAD_BODIES.keys())
    def test_a_malformed_body_raises_the_upstream_error(self, body):
        with pytest.raises(ToolError):
            load(Upstream(body))

    @pytest.mark.parametrize("body", BAD_BODIES.values(), ids=BAD_BODIES.keys())
    def test_a_malformed_body_is_not_cached(self, body):
        upstream = Upstream(body, {"entries": ENTRIES})
        with pytest.raises(ToolError):
            load(upstream)
        assert load(upstream) == ENTRIES
        assert upstream.fetches == 2

    def test_an_empty_entries_list_is_valid(self):
        assert load(Upstream({"entries": []})) == []

    def test_a_valid_index_still_loads_when_rows_have_extra_fields(self):
        rows = [{**ENTRIES[0], "future_field": {"anything": True}}]
        assert load(Upstream({"entries": rows})) == rows


class TestConcurrentFetch:
    def test_five_cold_calls_at_once_make_one_fetch(self):
        upstream = Upstream({"entries": ENTRIES}, delay=0.02)

        async def go() -> list[list[dict]]:
            async with upstream.client() as client:
                return await asyncio.gather(*(atlas_index.load_index(client) for _ in range(5)))

        results = asyncio.run(go())
        assert upstream.fetches == 1
        assert all(result == ENTRIES for result in results)

    def test_a_call_after_the_burst_is_served_from_the_cache(self):
        upstream = Upstream({"entries": ENTRIES}, delay=0.02)

        async def go() -> None:
            async with upstream.client() as client:
                await asyncio.gather(*(atlas_index.load_index(client) for _ in range(3)))
                await atlas_index.load_index(client)

        asyncio.run(go())
        assert upstream.fetches == 1


class TestAtlasSearchTool:
    def test_it_returns_entries_and_the_total(self, tool):
        run, upstream = tool()
        out = run(query="agents", kind="reference")
        assert set(out) == {"entries", "total"}
        assert ids(out["entries"]) == ["langfuse", "agentops"]
        assert out["total"] == 2
        assert upstream.urls == [URL]

    def test_with_no_arguments_it_lists_the_index_in_order(self, tool):
        run, _ = tool()
        out = run()
        assert ids(out["entries"]) == ids(ENTRIES)
        assert out["total"] == len(ENTRIES)

    def test_each_entry_gets_a_url_built_from_its_path(self, tool):
        run, _ = tool()
        entries = run()["entries"]
        assert [e["url"] for e in entries] == [BLOB + e["path"] for e in ENTRIES]
        by_id = {e["id"]: e for e in entries}
        assert by_id["langfuse"]["url"] == (
            "https://github.com/tharpep/atlas/blob/main/references/agents/langfuse.yml"
        )

    def test_a_hit_keeps_the_entry_fields(self, tool):
        run, _ = tool()
        (hit,) = run(query="measure")["entries"]
        for key in ("id", "kind", "title", "summary", "path"):
            assert hit[key] == ENTRIES[3][key]

    def test_adding_urls_does_not_change_the_cached_index(self, tool):
        run, upstream = tool()
        run()
        cached = load(upstream)
        assert cached == ENTRIES
        assert all("url" not in entry for entry in cached)
        assert upstream.fetches == 1

    def test_tag_and_kind_narrow_the_result(self, tool):
        run, _ = tool()
        assert ids(run(tag="tracing")["entries"]) == ["langfuse", "agentops"]
        assert ids(run(kind="learning")["entries"]) == ["measure-first"]
        assert ids(run(tag="agents", kind="reference", query="replay")["entries"]) == ["agentops"]

    def test_no_match_gives_an_empty_list_and_a_zero_total(self, tool):
        run, _ = tool()
        assert run(query="zzzz") == {"entries": [], "total": 0}

    def test_two_calls_inside_the_ttl_fetch_once(self, tool, clock):
        run, upstream = tool()
        run(query="agents")
        clock.advance(TTL - 1)
        run(query="react")
        assert upstream.fetches == 1

    def test_an_upstream_failure_raises_a_tool_error(self, tool):
        run, _ = tool(503)
        with pytest.raises(ToolError):
            run(query="agents")

    def test_a_malformed_index_raises_a_tool_error(self, tool):
        run, _ = tool({"entries": "x"})
        with pytest.raises(ToolError):
            run(query="agents")


class TestToolLimit:
    def test_total_counts_every_match_before_the_limit(self, tool):
        run, _ = tool({"entries": many(60)})
        out = run(query="bulk", limit=5)
        assert ids(out["entries"]) == [f"bulk-{i:03d}" for i in range(5)]
        assert out["total"] == 60

    def test_the_default_limit_is_20_and_total_still_counts_all(self, tool):
        run, _ = tool({"entries": many(60)})
        out = run()
        assert len(out["entries"]) == 20
        assert out["total"] == 60

    @pytest.mark.parametrize("limit", [0, -5])
    def test_a_limit_below_one_gives_one_entry_with_the_full_total(self, tool, limit):
        run, _ = tool({"entries": many(60)})
        out = run(limit=limit)
        assert ids(out["entries"]) == ["bulk-000"]
        assert out["total"] == 60

    @pytest.mark.parametrize("limit", [51, 500])
    def test_a_limit_above_fifty_gives_fifty_entries_with_the_full_total(self, tool, limit):
        run, _ = tool({"entries": many(60)})
        out = run(limit=limit)
        assert ids(out["entries"]) == [f"bulk-{i:03d}" for i in range(50)]
        assert out["total"] == 60

    def test_a_limit_cuts_after_filtering_in_index_order(self, tool):
        run, _ = tool()
        out = run(kind="reference", limit=1)
        assert ids(out["entries"]) == ["langfuse"]
        assert out["total"] == 2


class TestToolOffset:
    def test_offset_defaults_to_the_start(self, tool):
        run, _ = tool({"entries": many(60)})
        assert ids(run(limit=3)["entries"]) == ids(run(limit=3, offset=0)["entries"])

    def test_offset_skips_that_many_matches(self, tool):
        run, _ = tool({"entries": many(60)})
        out = run(limit=5, offset=20)
        assert ids(out["entries"]) == [f"bulk-{i:03d}" for i in range(20, 25)]
        assert out["total"] == 60

    def test_the_second_default_page_follows_the_first(self, tool):
        run, _ = tool({"entries": many(60)})
        out = run(offset=20)
        assert ids(out["entries"]) == [f"bulk-{i:03d}" for i in range(20, 40)]
        assert out["total"] == 60

    def test_pages_together_cover_every_match_once_in_order(self, tool):
        run, _ = tool({"entries": many(60)})
        seen: list[str] = []
        for offset in (0, 25, 50):
            seen += ids(run(limit=25, offset=offset)["entries"])
        assert seen == [f"bulk-{i:03d}" for i in range(60)]

    def test_a_short_last_page_returns_what_is_left(self, tool):
        run, _ = tool({"entries": many(60)})
        out = run(limit=50, offset=50)
        assert ids(out["entries"]) == [f"bulk-{i:03d}" for i in range(50, 60)]
        assert out["total"] == 60

    def test_offset_applies_after_the_limit_is_clamped(self, tool):
        run, _ = tool({"entries": many(60)})
        out = run(limit=500, offset=10)
        assert ids(out["entries"]) == [f"bulk-{i:03d}" for i in range(10, 60)]
        assert out["total"] == 60

    def test_offset_applies_after_filtering(self, tool):
        run, _ = tool()
        out = run(kind="reference", offset=1)
        assert ids(out["entries"]) == ["agentops"]
        assert out["total"] == 2

    @pytest.mark.parametrize("offset", [60, 61, 500])
    def test_an_offset_at_or_past_the_end_gives_no_entries_and_the_full_total(self, tool, offset):
        run, _ = tool({"entries": many(60)})
        assert run(offset=offset) == {"entries": [], "total": 60}

    @pytest.mark.parametrize("offset", [-1, -5, -500])
    def test_a_negative_offset_counts_as_zero(self, tool, offset):
        run, _ = tool({"entries": many(60)})
        out = run(limit=3, offset=offset)
        assert ids(out["entries"]) == ["bulk-000", "bulk-001", "bulk-002"]
        assert out["total"] == 60


def kind_schema_values() -> set[str]:
    """Every enum or const value the atlas_search input schema allows for kind."""
    tools = asyncio.run(mcp_server.mcp.list_tools())
    (found,) = [t for t in tools if t.name == "atlas_search"]
    found_values: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            found_values.update(node.get("enum", []))
            if "const" in node:
                found_values.add(node["const"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(found.inputSchema["properties"]["kind"])
    return found_values


class TestToolKind:
    def test_the_input_schema_lists_the_three_kinds(self):
        assert kind_schema_values() == set(KINDS)

    def test_the_schema_has_offset_and_limit_as_integers(self):
        tools = asyncio.run(mcp_server.mcp.list_tools())
        (found,) = [t for t in tools if t.name == "atlas_search"]
        props = found.inputSchema["properties"]
        assert props["offset"]["type"] == "integer"
        assert props["limit"]["type"] == "integer"
        assert not found.inputSchema.get("required")

    @pytest.mark.parametrize("kind", KINDS)
    def test_a_listed_kind_is_accepted_through_the_server(self, tool, kind):
        tool()
        asyncio.run(mcp_server.mcp.call_tool("atlas_search", {"kind": kind}))

    @pytest.mark.parametrize("kind", ["service", "Catalog", "", "ref"])
    def test_an_unlisted_kind_is_rejected_through_the_server(self, tool, kind):
        _, upstream = tool()
        with pytest.raises(ToolError):
            asyncio.run(mcp_server.mcp.call_tool("atlas_search", {"kind": kind}))
        assert upstream.fetches == 0
