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
    """A fake monotonic clock; each test starts far later than the last, so no cache survives."""
    fake = Clock(next(_epochs))
    monkeypatch.setattr(atlas_index, "time", SimpleNamespace(monotonic=fake))
    return fake


class Upstream:
    """Stands in for raw.githubusercontent.com: plays queued replies, then repeats the last."""

    def __init__(self, *replies: object):
        self.replies = list(replies) or [{"entries": ENTRIES}]
        self.urls: list[str] = []

    @property
    def fetches(self) -> int:
        return len(self.urls)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, int):
            return httpx.Response(reply, text="nope")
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
    """Run atlas_search with the shared client faked; returns (run, upstream)."""

    def build(*replies: object):
        upstream = Upstream(*replies)
        monkeypatch.setattr(mcp_server, "get_client", upstream.client)
        return (lambda **kwargs: asyncio.run(mcp_server.atlas_search(**kwargs))), upstream

    return build


def test_the_index_urls_are_the_public_atlas_ones():
    assert atlas_index.ATLAS_INDEX_URL == URL
    assert atlas_index.ATLAS_BLOB == BLOB


class TestQuery:
    def test_every_word_must_match(self):
        assert ids(atlas_index.search(ENTRIES, "agents tracing")) == ["langfuse", "agentops"]
        assert ids(atlas_index.search(ENTRIES, "agents replay")) == ["agentops"]

    def test_one_missing_word_rejects_the_entry(self):
        assert atlas_index.search(ENTRIES, "tracing react") == []

    def test_words_may_match_in_different_fields(self):
        hits = atlas_index.search(ENTRIES, "langfuse open tracing")
        assert ids(hits) == ["langfuse"]

    def test_word_order_and_extra_whitespace_do_not_matter(self):
        assert ids(atlas_index.search(ENTRIES, "  tracing   agents ")) == ["langfuse", "agentops"]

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
        assert want in ids(atlas_index.search(ENTRIES, query))

    def test_a_word_found_only_in_tags_matches(self):
        hits = atlas_index.search(ENTRIES, "replay")
        assert ids(hits) == ["agentops"]
        assert "replay" not in hits[0]["summary"].lower()
        assert "replay" not in hits[0]["title"].lower()
        assert "replay" not in hits[0]["id"]

    def test_the_path_is_not_searched(self):
        assert atlas_index.search(ENTRIES, "yml") == []

    def test_matching_ignores_case_in_the_query(self):
        assert ids(atlas_index.search(ENTRIES, "LANGFUSE TRACING")) == ["langfuse"]

    def test_matching_ignores_case_in_the_entry(self):
        assert ids(atlas_index.search(ENTRIES, "ui")) == ["app-starter"]
        assert ids(atlas_index.search(ENTRIES, "agentops")) == ["agentops"]

    def test_an_empty_query_matches_everything(self):
        assert ids(atlas_index.search(ENTRIES)) == ids(ENTRIES)

    def test_a_query_nothing_matches_gives_an_empty_list(self):
        assert atlas_index.search(ENTRIES, "zzzz") == []


class TestFilters:
    def test_tag_matches_one_of_the_tags(self):
        assert ids(atlas_index.search(ENTRIES, tag="tracing")) == ["langfuse", "agentops"]

    def test_tag_is_case_insensitive_in_both_directions(self):
        assert ids(atlas_index.search(ENTRIES, tag="ui")) == ["app-starter"]
        assert ids(atlas_index.search(ENTRIES, tag="REACT")) == ["app-starter"]

    def test_tag_must_match_exactly_not_as_a_part(self):
        assert atlas_index.search(ENTRIES, tag="trac") == []
        assert atlas_index.search(ENTRIES, tag="tracing-extra") == []

    def test_tag_does_not_match_words_that_are_only_in_the_text(self):
        assert atlas_index.search(ENTRIES, tag="copier") == []

    def test_kind_matches_exactly(self):
        assert ids(atlas_index.search(ENTRIES, kind="catalog")) == ["api-gateway", "app-starter"]
        assert ids(atlas_index.search(ENTRIES, kind="learning")) == ["measure-first"]

    def test_kind_is_not_matched_as_a_part(self):
        assert atlas_index.search(ENTRIES, kind="refer") == []
        assert atlas_index.search(ENTRIES, kind="REFERENCE") == []

    def test_query_tag_and_kind_all_apply_together(self):
        assert ids(atlas_index.search(ENTRIES, "agents", tag="tracing", kind="reference")) == [
            "langfuse",
            "agentops",
        ]
        assert ids(atlas_index.search(ENTRIES, "session", tag="tracing", kind="reference")) == [
            "agentops"
        ]

    def test_each_filter_can_exclude_what_the_others_allow(self):
        assert atlas_index.search(ENTRIES, "agents", tag="tracing", kind="catalog") == []
        assert atlas_index.search(ENTRIES, "react", tag="tracing", kind="catalog") == []
        assert atlas_index.search(ENTRIES, "zzzz", tag="tracing", kind="reference") == []


class TestOrderAndLimit:
    def test_results_keep_index_order(self):
        shuffled = [ENTRIES[4], ENTRIES[1], ENTRIES[0], ENTRIES[3], ENTRIES[2]]
        assert ids(atlas_index.search(shuffled)) == ids(shuffled)
        assert ids(atlas_index.search(shuffled, tag="agents")) == ["agentops", "langfuse"]

    def test_limit_cuts_the_list_after_filtering_in_order(self):
        assert ids(atlas_index.search(ENTRIES, kind="reference", limit=1)) == ["langfuse"]
        assert ids(atlas_index.search(ENTRIES, limit=3)) == ids(ENTRIES[:3])

    def test_the_default_limit_is_20(self):
        assert len(atlas_index.search(many(60))) == 20

    @pytest.mark.parametrize("limit", [0, -5])
    def test_a_limit_below_one_becomes_one(self, limit):
        assert ids(atlas_index.search(many(60), limit=limit)) == ["bulk-000"]

    @pytest.mark.parametrize("limit", [51, 500])
    def test_a_limit_above_fifty_becomes_fifty(self, limit):
        hits = atlas_index.search(many(60), limit=limit)
        assert ids(hits) == [f"bulk-{i:03d}" for i in range(50)]

    @pytest.mark.parametrize("limit", [1, 50])
    def test_the_limits_one_and_fifty_are_kept(self, limit):
        assert len(atlas_index.search(many(60), limit=limit)) == limit

    def test_fewer_matches_than_the_limit_return_them_all(self):
        assert len(atlas_index.search(many(3), limit=50)) == 3


class TestHits:
    def test_each_hit_gains_a_url_built_from_the_path(self):
        hits = atlas_index.search(ENTRIES)
        assert [hit["url"] for hit in hits] == [BLOB + e["path"] for e in ENTRIES]
        assert hits[1]["url"] == (
            "https://github.com/tharpep/atlas/blob/main/references/agents/langfuse.yml"
        )

    def test_a_hit_keeps_the_entry_fields(self):
        (hit,) = atlas_index.search(ENTRIES, "measure")
        for key in ("id", "kind", "title", "summary", "path"):
            assert hit[key] == ENTRIES[3][key]

    def test_searching_does_not_change_the_entries_it_was_given(self):
        entries = [dict(e) for e in ENTRIES]
        atlas_index.search(entries)
        assert entries == ENTRIES
        assert all("url" not in e for e in entries)

    def test_an_entry_without_a_tags_key_counts_as_having_none(self):
        bare = {k: v for k, v in ENTRIES[3].items() if k != "tags"}
        entries = [bare, ENTRIES[1]]
        assert ids(atlas_index.search(entries, "measure")) == ["measure-first"]
        assert ids(atlas_index.search(entries)) == ["measure-first", "langfuse"]
        assert ids(atlas_index.search(entries, tag="tracing")) == ["langfuse"]
        assert atlas_index.search([bare], tag="anything") == []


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

    def test_entries_carry_a_url(self, tool):
        run, _ = tool()
        (hit,) = run(query="langfuse")["entries"]
        assert hit["url"] == BLOB + "references/agents/langfuse.yml"

    def test_tag_and_kind_narrow_the_result(self, tool):
        run, _ = tool()
        assert ids(run(tag="tracing")["entries"]) == ["langfuse", "agentops"]
        assert ids(run(kind="learning")["entries"]) == ["measure-first"]
        assert ids(run(tag="agents", kind="reference", query="replay")["entries"]) == ["agentops"]

    def test_no_match_gives_an_empty_list_and_a_zero_total(self, tool):
        run, _ = tool()
        assert run(query="zzzz") == {"entries": [], "total": 0}

    def test_total_counts_every_match_before_the_limit(self, tool):
        run, _ = tool({"entries": many(60)})
        out = run(query="bulk", limit=5)
        assert len(out["entries"]) == 5
        assert out["total"] == 60

    def test_the_default_limit_is_20_and_total_still_counts_all(self, tool):
        run, _ = tool({"entries": many(60)})
        out = run()
        assert len(out["entries"]) == 20
        assert out["total"] == 60

    def test_a_limit_of_zero_is_clamped_to_one_with_the_full_total(self, tool):
        run, _ = tool({"entries": many(60)})
        out = run(limit=0)
        assert ids(out["entries"]) == ["bulk-000"]
        assert out["total"] == 60

    def test_a_limit_of_500_is_clamped_to_fifty_with_the_full_total(self, tool):
        run, _ = tool({"entries": many(60)})
        out = run(limit=500)
        assert len(out["entries"]) == 50
        assert out["total"] == 60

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

    def test_it_is_registered_as_a_read_only_tool(self):
        tools = asyncio.run(mcp_server.mcp.list_tools())
        (found,) = [t for t in tools if t.name == "atlas_search"]
        assert found.annotations.readOnlyHint is True
