"""Sources found by kind, one page read, and what never leaves the gateway."""

import asyncio
import ipaddress
import json
import logging
from collections import deque
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp.server.fastmcp.exceptions import ToolError

from app import activity, http_client, main, mcp_server, page_opener
from app.config import settings
from app.main import app
from app.routers import search

KEY = "test-gateway-key"
TAVILY_KEY = "tavily-test-secret"
GNEWS_KEY = "gnews-test-secret"
PUBLIC = "93.184.215.14"
PAGE = "https://pages.example.org/handheld"

SOURCES = {
    "api.openalex.org": "openalex",
    "api.tavily.com": "tavily",
    "hn.algolia.com": "hn",
    "news.google.com": "google_news_rss",
    "gnews.io": "gnews",
    "factchecktools.googleapis.com": "factcheck",
}
NEWS = ["hn", "google_news_rss", "gnews", "rss"]


def says(status=200, **body):
    return lambda request: httpx.Response(status, **body)


def times_out(request):
    raise httpx.ReadTimeout("timed out", request=request)


def unreachable(request):
    """A transport error whose text quotes the address, query keys included."""
    raise httpx.ConnectError(f"no route to {request.url}", request=request)


def echoes(request):
    """A refusal that repeats the request it was sent, address and body."""
    return httpx.Response(422, text=f"{request.url} {request.content.decode()}")


def feed(*items):
    def item(title, date):
        when = f"<pubDate>{date}</pubDate>" if date else ""
        link = f"<link>https://news.example.org/{title.replace(' ', '-')}</link>"
        return f"<item><title>{title}</title>{link}{when}</item>"

    body = "".join(item(*each) for each in items)
    return says(content=f"<rss><channel>{body}</channel></rss>".encode())


EMPTY = {
    "openalex": says(json={"results": []}),
    "tavily": says(json={"results": []}),
    "hn": says(json={"hits": []}),
    "google_news_rss": feed(),
    "gnews": says(json={"articles": []}),
    "factcheck": says(json={}),
    "rss": feed(),
}


class Upstreams:
    """Every service behind the gateway, answering nothing until told otherwise."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.answers = dict(EMPTY)

    def handle(self, request):
        self.requests.append(request)
        return self.answers[SOURCES.get(request.url.host, "rss")](request)

    def sent_to(self, source):
        return [r for r in self.requests if SOURCES.get(r.url.host, "rss") == source]

    def tavily_body(self):
        return json.loads(self.sent_to("tavily")[-1].content)


@pytest.fixture
def upstreams(monkeypatch):
    fake = Upstreams()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
    monkeypatch.setattr(http_client, "_client", client)
    monkeypatch.setattr(activity, "_events", deque())
    monkeypatch.setattr(settings, "api_key", KEY)
    monkeypatch.setattr(settings, "tavily_api_key", TAVILY_KEY)
    monkeypatch.setattr(settings, "gnews_api_key", GNEWS_KEY)
    return fake


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    """What each name looks up to: a public address unless a test says otherwise."""
    table: dict = {}

    async def resolve(host):
        try:
            return [str(ipaddress.ip_address(host))]
        except ValueError:
            pass
        found = table.get(host, [PUBLIC])
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(page_opener, "_resolve", resolve)
    return table


class Site:
    """The page's own site, which refuses robots until told otherwise."""

    def __init__(self):
        self.asked: list[str] = []
        self.answer = says(403, text="Forbidden")

    def handle(self, request):
        self.asked.append(request.headers["host"])
        answer = self.answer(request)
        return httpx.Response(
            answer.status_code, headers=answer.headers, stream=httpx.ByteStream(answer.content)
        )


@pytest.fixture(autouse=True)
def site(monkeypatch):
    fake = Site()
    guarded = page_opener.PublicOnly(httpx.MockTransport(fake.handle))
    monkeypatch.setattr(page_opener, "PublicOnly", lambda: guarded)
    return fake


@pytest.fixture
def api(upstreams):
    return TestClient(app, headers={"X-API-Key": KEY})


def find(api, kind, query="handheld", **more):
    return api.post("/search/find", json={"query": query, "kind": kind, **more})


def find_tool(kind, query="handheld", **more):
    return asyncio.run(mcp_server.find_sources(query, kind, **more))


def read(url=PAGE):
    return asyncio.run(mcp_server.read_page(url))


OPENALEX_FIELDS = {
    "id",
    "doi",
    "display_name",
    "publication_date",
    "primary_location",
    "abstract_inverted_index",
}
WORK = {
    "id": "https://openalex.org/W1",
    "doi": "https://doi.org/10.1000/one",
    "display_name": "A study of handhelds",
    "publication_date": "2025-03-02",
    "primary_location": {"landing_page_url": "https://journal.example.org/one"},
    "abstract_inverted_index": {"the": [0, 3], "cat": [1], "saw": [2], "dog": [4]},
}


def openalex(*works):
    """Answers as OpenAlex does with `select`: only the fields asked for."""

    def answer(request):
        asked = request.url.params["select"].split(",")
        results = [{key: work[key] for key in asked if key in work} for work in works]
        return httpx.Response(200, json={"results": results})

    return answer


def test_papers_asks_openalex_for_the_fields_used_and_names_nobody(api, upstreams):
    assert find(api, "papers", query="sparse attention", max_results=3).status_code == 200
    [request] = upstreams.requests
    assert request.method == "GET"
    assert str(request.url.copy_with(query=None)) == "https://api.openalex.org/works"
    params = dict(request.url.params)
    assert set(params) == {"search", "select", "per_page"}
    assert (params["search"], params["per_page"]) == ("sparse attention", "3")
    assert set(params["select"].split(",")) == OPENALEX_FIELDS
    assert request.headers["user-agent"] == "api-gateway"
    assert not {"authorization", "x-api-key"} & set(request.headers)
    sent = f"{request.url} {dict(request.headers)}"
    for private in (KEY, TAVILY_KEY, GNEWS_KEY, "@", "mailto"):
        assert private not in sent


def test_a_paper_keeps_its_page_date_and_rebuilt_abstract(api, upstreams):
    upstreams.answers["openalex"] = openalex(WORK)
    assert find(api, "papers").json()["results"] == [
        {
            "title": "A study of handhelds",
            "url": "https://journal.example.org/one",
            "snippet": "the cat saw the dog",
            "published": "2025-03-02",
            "source": "openalex",
        }
    ]


@pytest.mark.parametrize(
    ("missing", "url"),
    [({}, WORK["doi"]), ({"doi": None}, WORK["id"])],
    ids=["its doi", "its OpenAlex id"],
)
def test_a_paper_without_a_page_date_or_abstract(api, upstreams, missing, url):
    bare = {"primary_location": None, "publication_date": None, "abstract_inverted_index": None}
    upstreams.answers["openalex"] = openalex(WORK | bare | missing)
    [result] = find(api, "papers").json()["results"]
    assert (result["url"], result["published"], result["snippet"]) == (url, None, "")


def test_a_long_abstract_is_cut_to_snippet_length(api, upstreams):
    words = [f"word{n}" for n in range(200)]
    index = {word: [at] for at, word in enumerate(words)}
    upstreams.answers["openalex"] = openalex(WORK | {"abstract_inverted_index": index})
    [result] = find(api, "papers").json()["results"]
    assert len(result["snippet"]) == search.SNIPPET_CHARS
    assert " ".join(words).startswith(result["snippet"])


PRODUCT_DOCS_HOSTS = {
    "FastAPI": {"fastapi.tiangolo.com"},
    "Python": {"docs.python.org"},
    "Node.js": {"nodejs.org"},
    "SQLAlchemy": {"docs.sqlalchemy.org"},
    "React": {"react.dev"},
    "TypeScript": {"typescriptlang.org"},
    "MDN": {"developer.mozilla.org"},
    "PostgreSQL": {"postgresql.org"},
    "Tailwind": {"tailwindcss.com"},
    "Vite": {"vite.dev"},
    "Claude": {"platform.claude.com", "code.claude.com"},
    "GitHub": {"docs.github.com"},
    "Docker": {"docs.docker.com"},
    "Proxmox": {"pve.proxmox.com"},
    "Tailscale": {"tailscale.com"},
    "Obsidian": {"obsidian.md", "help.obsidian.md", "docs.obsidian.md"},
}


@pytest.mark.parametrize("kind", ["docs", "web"])
def test_docs_and_web_post_a_tavily_search(api, upstreams, kind):
    find(api, kind, query="lifespan events", max_results=7)
    [request] = upstreams.requests
    assert (request.method, str(request.url)) == ("POST", "https://api.tavily.com/search")
    body = upstreams.tavily_body()
    assert (body["query"], body["max_results"]) == ("lifespan events", 7)
    assert body["api_key"] == TAVILY_KEY


def test_docs_search_only_the_official_sites_by_default(api, upstreams):
    find(api, "docs")
    sites = upstreams.tavily_body()["include_domains"]
    assert sites == list(search.DOCS_SITES)
    assert len(sites) <= 300
    assert [name for name, hosts in PRODUCT_DOCS_HOSTS.items() if not hosts & set(sites)] == []
    assert set(sites) - set().union(*PRODUCT_DOCS_HOSTS.values()) == set()


def test_web_names_no_sites_unless_given(api, upstreams):
    find(api, "web")
    assert "include_domains" not in upstreams.tavily_body()
    find(api, "web", sites=["one.example.org", "two.example.org"])
    assert upstreams.tavily_body()["include_domains"] == ["one.example.org", "two.example.org"]


def test_sites_replaces_the_docs_list_for_that_call_only(api, upstreams):
    find(api, "docs", sites=["docs.example.org"])
    assert upstreams.tavily_body()["include_domains"] == ["docs.example.org"]
    find(api, "docs")
    assert upstreams.tavily_body()["include_domains"] == list(search.DOCS_SITES)


@pytest.mark.parametrize("sites", [[], ["", "  "]], ids=["empty", "blank"])
def test_an_empty_sites_list_does_not_open_docs_to_the_whole_web(api, upstreams, sites):
    find(api, "docs", sites=sites)
    assert upstreams.tavily_body()["include_domains"] == list(search.DOCS_SITES)


@pytest.mark.parametrize(
    "site",
    [
        "nas.lan",
        "NAS.LAN.",
        "https://nas.lan/admin",
        "nas.lan:8000/admin",
        "*.lan",
        "box.example-tailnet.ts.net",
        "box.example-tailnet.ts\u3002net",
        "192.168.1.1",
        "010.0.0.5",
        "[fd00::1]",
        "localhost",
        "shortname",
        "one.example.org,nas.lan",
        "nas.lan,one.example.org",
        "nas.lan;one.example.org",
        "nas.lan@one.example.org",
        "box.example-tailnet%2ets%2enet",
        "http://[",
    ],
)
@pytest.mark.parametrize("kind", ["docs", "web"])
def test_a_private_site_is_refused_and_never_sent(api, upstreams, kind, site):
    assert find(api, kind, sites=["one.example.org", site]).status_code == 422
    assert upstreams.requests == []


@pytest.mark.parametrize(
    "site", ["one.example.org", "https://one.example.org/docs", "one.example.org/docs", "*.edu.au"]
)
def test_a_public_site_is_sent_as_given(api, upstreams, site):
    find(api, "web", sites=[site])
    assert upstreams.tavily_body()["include_domains"] == [site]


def test_more_sites_than_tavily_takes_are_refused(api, upstreams):
    sites = [f"s{n}.example.org" for n in range(301)]
    assert find(api, "web", sites=sites).status_code == 422
    assert upstreams.requests == []


@pytest.mark.parametrize("sites", [None, ["docs.example.org"]], ids=["default", "given"])
def test_docs_with_no_result_says_so_and_searches_nothing_else(api, upstreams, sites):
    answer = find(api, "docs", sites=sites).json()
    assert answer["results"] == []
    assert "no result" in answer["note"].lower()
    assert len(upstreams.requests) == 1
    assert upstreams.tavily_body()["include_domains"]
    assert find_tool("docs", sites=sites) == answer
    assert len(upstreams.requests) == 2


def test_news_applies_since_to_its_sources(api, upstreams):
    upstreams.answers["google_news_rss"] = feed(
        ("handheld new", "Sun, 20 Dec 2026 10:00:00 GMT"),
        ("handheld old", "Thu, 01 Jan 2026 10:00:00 GMT"),
    )
    answer = find(api, "news", since="2026-12-01").json()
    assert [r["title"] for r in answer["results"]] == ["handheld new"]
    start = int(datetime(2026, 12, 1, tzinfo=UTC).timestamp())
    [hn] = upstreams.sent_to("hn")
    assert hn.url.params["numericFilters"] == f"created_at_i>{start}"
    [gnews] = upstreams.sent_to("gnews")
    assert gnews.url.params["from"] == "2026-12-01T00:00:00Z"
    assert upstreams.sent_to("tavily") == []


def test_a_news_item_with_no_date_has_none(api, upstreams):
    upstreams.answers["google_news_rss"] = feed(("handheld undated", None))
    [result] = find(api, "news").json()["results"]
    assert result["published"] is None


def test_an_atom_feed_is_read(api, upstreams):
    entry = (
        "<entry><title>handheld review</title><link href='https://news.example.org/a'/>"
        "<updated>2026-12-20T10:00:00Z</updated><summary>small</summary></entry>"
    )
    atom = f"<feed xmlns='http://www.w3.org/2005/Atom'>{entry}</feed>"
    upstreams.answers["rss"] = says(content=atom.encode())
    [result] = find(api, "news", max_results=1).json()["results"]
    assert (result["title"], result["url"]) == ("handheld review", "https://news.example.org/a")
    assert result["published"].startswith("2026-12-20")


def test_error_tracking_never_sends_local_variables(monkeypatch):
    sent = {}
    monkeypatch.setattr(main.settings, "sentry_dsn", "https://key@errors.example.org/1")
    monkeypatch.setattr(main.sentry_sdk, "init", lambda **options: sent.update(options))
    main._configure_sentry()
    assert sent["include_local_variables"] is False


def test_news_keeps_what_answered_and_names_what_did_not(api, upstreams):
    upstreams.answers["hn"] = says(500)
    upstreams.answers["google_news_rss"] = feed(("handheld new", "Sun, 20 Dec 2026 10:00:00 GMT"))
    response = find(api, "news")
    assert response.status_code == 200
    assert [r["title"] for r in response.json()["results"]] == ["handheld new"]
    assert "hn" in response.json()["note"]


ONE_EACH = {
    "papers": (
        "openalex",
        openalex(WORK | {"publication_date": None}),
        ("A study of handhelds", "https://journal.example.org/one", "the cat saw the dog", None),
    ),
    "docs": (
        "tavily",
        says(
            json={
                "results": [
                    {"title": "Guide", "url": "https://docs.example.org/g", "content": "a\n  b"}
                ]
            }
        ),
        ("Guide", "https://docs.example.org/g", "a b", None),
    ),
    "web": (
        "tavily",
        says(
            json={
                "results": [
                    {
                        "title": "Post",
                        "url": "https://web.example.org/p",
                        "content": "words",
                        "published_date": "2026-12-20",
                    }
                ]
            }
        ),
        ("Post", "https://web.example.org/p", "words", "2026-12-20"),
    ),
    "news": (
        "hn",
        says(
            json={
                "hits": [
                    {
                        "title": "handheld launch",
                        "url": "https://news.example.org/l",
                        "story_text": "words",
                        "created_at": "2026-12-20T10:00:00Z",
                    }
                ]
            }
        ),
        ("handheld launch", "https://news.example.org/l", "words", "2026-12-20T10:00:00+00:00"),
    ),
}


@pytest.mark.parametrize("kind", ONE_EACH)
def test_every_kind_answers_in_the_same_shape(api, upstreams, kind):
    source, answer, (title, url, snippet, published) = ONE_EACH[kind]
    upstreams.answers[source] = answer
    expected = {
        "kind": kind,
        "results": [
            {
                "title": title,
                "url": url,
                "snippet": snippet,
                "published": published,
                "source": source,
            }
        ],
    }
    assert find(api, kind).json() == expected
    assert find_tool(kind) == expected


FAILURES = {
    "error": (says(500, text="broken"), 502),
    "rate limit": (says(429, text="slow down"), 502),
    "timeout": (times_out, 504),
    "unreachable": (unreachable, 502),
    "not json": (says(text="<html>"), 502),
    "no results field": (says(json={}), 502),
}
SINGLE = {
    "papers": ("openalex", "OpenAlex"),
    "docs": ("tavily", "Tavily"),
    "web": ("tavily", "Tavily"),
}


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("kind", SINGLE)
def test_a_failed_source_is_named_never_an_empty_list(api, upstreams, kind, failure):
    source, name = SINGLE[kind]
    upstreams.answers[source], status = FAILURES[failure]
    response = find(api, kind)
    assert response.status_code == status
    assert name in response.json()["detail"]
    assert "results" not in response.json()
    with pytest.raises(ToolError, match=name):
        find_tool(kind)


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("source", NEWS)
def test_a_failed_news_source_with_nothing_else_found_is_named(api, upstreams, source, failure):
    upstreams.answers[source], status = FAILURES[failure]
    response = find(api, "news")
    assert response.status_code == status
    assert source in response.json()["detail"]
    assert "results" not in response.json()
    with pytest.raises(ToolError, match=source):
        find_tool("news")


@pytest.mark.parametrize("failure", ["error", "timeout"])
def test_every_news_source_failing_names_them_all(api, upstreams, failure):
    answer, status = FAILURES[failure]
    upstreams.answers.update(dict.fromkeys(NEWS, answer))
    response = find(api, "news")
    assert response.status_code == status
    assert all(source in response.json()["detail"] for source in NEWS)


def logged(caplog):
    """Every log line and activity record the call left."""
    return caplog.text + json.dumps(list(activity._events))


@pytest.mark.parametrize(
    "failure", [says(500), times_out, unreachable], ids=["500", "slow", "down"]
)
@pytest.mark.parametrize("kind", ["docs", "web", "news"])
def test_no_key_reaches_an_error_or_a_log_line(api, upstreams, caplog, kind, failure):
    caplog.set_level(logging.DEBUG)
    upstreams.answers.update(dict.fromkeys(["tavily", *NEWS], failure))
    response = find(api, kind)
    assert response.status_code in (502, 504)
    with pytest.raises(ToolError) as caught:
        find_tool(kind)
    for key in (TAVILY_KEY, GNEWS_KEY):
        assert key not in response.text + str(caught.value) + logged(caplog)


@pytest.mark.parametrize("kind", ["docs", "web", "news"])
def test_a_key_an_upstream_echoes_back_is_not_repeated(api, upstreams, caplog, kind):
    caplog.set_level(logging.DEBUG)
    upstreams.answers.update(dict.fromkeys(["tavily", *NEWS], echoes))
    response = find(api, kind)
    assert response.status_code == 502
    with pytest.raises(ToolError) as caught:
        find_tool(kind)
    for key in (TAVILY_KEY, GNEWS_KEY):
        assert key not in response.text + str(caught.value) + logged(caplog)


@pytest.mark.parametrize("failure", FAILURES)
def test_a_failed_page_read_names_tavily(api, upstreams, failure):
    upstreams.answers["tavily"], status = FAILURES[failure]
    response = api.post("/search/web/fetch", json={"url": PAGE})
    assert response.status_code == status
    assert "Tavily" in response.json()["detail"]
    with pytest.raises(ToolError, match="Tavily"):
        read()


@pytest.mark.parametrize(
    "failure", [says(500), times_out, unreachable, echoes], ids=["500", "slow", "down", "echo"]
)
def test_no_key_reaches_a_page_read_error_or_log_line(api, upstreams, caplog, failure):
    caplog.set_level(logging.DEBUG)
    upstreams.answers["tavily"] = failure
    response = api.post("/search/web/fetch", json={"url": PAGE})
    with pytest.raises(ToolError) as caught:
        read()
    assert TAVILY_KEY not in response.text + str(caught.value) + logged(caplog)


def extracted(text):
    return says(json={"results": [{"url": PAGE, "raw_content": text}], "failed_results": []})


def test_find_sources_takes_five_results_unless_told(upstreams):
    find_tool("web")
    assert upstreams.tavily_body()["max_results"] == 5


def test_the_tools_take_the_named_arguments():
    tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
    found = tools["find_sources"].inputSchema
    assert set(found["properties"]) == {"query", "kind", "max_results", "since", "sites"}
    assert set(found["required"]) == {"query", "kind"}
    assert found["properties"]["max_results"]["default"] == 5
    assert found["properties"]["kind"]["enum"] == ["papers", "docs", "news", "web"]
    assert tools["read_page"].inputSchema["required"] == ["url"]


def test_the_server_instructions_name_the_new_tools():
    assert "find_sources" in mcp_server.mcp.instructions
    assert "read_page" in mcp_server.mcp.instructions
    assert "multi_search" not in mcp_server.mcp.instructions


WORDS = "Version 26.15.1 came out on 17 December. " * 8


def page(words=WORDS, status=200, **headers):
    body = f"<html><head><title>Releases</title></head><body><p>{words}</p></body></html>"
    return says(status, html=body, headers=headers)


def test_a_page_that_opens_is_read_as_it_is_now(upstreams, site):
    site.answer = page()
    upstreams.answers["tavily"] = extracted("Version 26.14.0 is the newest.")
    assert read() == {
        "url": PAGE,
        "copy": "live",
        "text": WORDS.strip(),
        "truncated": False,
    }
    assert upstreams.requests == []


@pytest.mark.parametrize("kind", ["text/plain; charset=utf-8", "text/markdown", "application/json"])
def test_a_plain_text_file_is_read_as_it_is_now(upstreams, site, kind):
    site.answer = says(content=f"# 2.0.41\n\n  {WORDS}".encode(), headers={"content-type": kind})
    out = read()
    assert (out["copy"], out["text"]) == ("live", f"# 2.0.41\n\n  {WORDS}")
    assert upstreams.requests == []


def test_a_short_page_is_kept_unless_the_stored_copy_says_more(upstreams, site):
    site.answer = page("Version 26.15.1.")
    upstreams.answers["tavily"] = says(500)
    assert (read()["copy"], read()["text"]) == ("live", "Version 26.15.1.")
    upstreams.answers["tavily"] = extracted("26.14.0")
    assert read()["copy"] == "live"
    upstreams.answers["tavily"] = extracted(WORDS)
    assert read()["copy"] == "stored"


def test_a_page_cut_while_loading_says_so(monkeypatch, site):
    monkeypatch.setattr(page_opener, "PAGE_BYTES", 5_000)
    site.answer = page(WORDS * 40)
    out = read()
    assert (out["copy"], out["truncated"]) == ("live", True)


def test_a_page_too_slow_to_parse_says_so(monkeypatch, site):
    clock = iter([0.0, 0.0])
    slow = SimpleNamespace(monotonic=lambda: next(clock, 60.0))
    monkeypatch.setattr(page_opener, "time", slow)
    site.answer = page(WORDS + "<i></i>" * 10_000 + "The end.")
    out = read()
    assert (out["copy"], out["text"], out["truncated"]) == ("live", WORDS.strip(), True)


def test_a_text_file_loses_its_null_characters(site):
    site.answer = says(content=f"a\0b {WORDS}".encode(), headers={"content-type": "text/plain"})
    assert read()["text"] == f"ab {WORDS}"


def test_an_image_past_a_sign_in_never_goes_to_tavily(upstreams, site):
    hops = iter(["https://login.example.org/", "https://pages.example.org/me.png"])

    def answer(request):
        if place := next(hops, None):
            return says(302, headers={"location": place})(request)
        return says(content=b"\x89PNG", headers={"content-type": "image/png"})(request)

    site.answer = answer
    with pytest.raises(ToolError, match="no readable text"):
        read()
    assert upstreams.requests == []


def test_a_fault_while_opening_is_a_tool_error(monkeypatch, upstreams):
    async def broken(*args, **kwargs):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(page_opener, "open_page", broken)
    with pytest.raises(ToolError, match="could not be read") as failed:
        read()
    assert "secret" not in str(failed.value)
    assert upstreams.requests == []


@pytest.mark.parametrize(
    "answer", [says(403), says(503), page("Loading…"), says(content=b"%PDF-1.7")]
)
def test_a_page_that_does_not_open_comes_from_the_stored_copy(upstreams, site, answer):
    site.answer = answer
    upstreams.answers["tavily"] = extracted("The stored words.")
    out = read()
    assert (out["copy"], out["text"]) == ("stored", "The stored words.")


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (says(404), "no such page"),
        (says(401), "sign-in"),
        (says(302, headers={"location": "http://10.0.0.7/"}), "not opened from here"),
        (says(302, headers={"location": "https://login.example.org/"}), "sign-in"),
    ],
    ids=["missing", "refused", "private", "sign-in"],
)
def test_tavily_is_never_asked_for_a_missing_or_private_page(upstreams, site, answer, reason):
    first = []

    def once(request):
        if first:
            return page("Sign in to go on.")(request)
        first.append(request)
        return answer(request)

    site.answer = once
    with pytest.raises(ToolError, match=reason):
        read()
    assert upstreams.requests == []


def test_a_page_past_a_sign_in_never_goes_to_tavily(upstreams, site):
    hops = iter(["https://login.example.org/", "https://pages.example.org/mine"])

    def answer(request):
        place = next(hops, None)
        return (says(302, headers={"location": place}) if place else page("Hi."))(request)

    site.answer = answer
    assert (read()["text"], upstreams.requests) == ("Hi.", [])


def test_a_page_cut_at_a_line_break_still_says_so(site):
    limit = mcp_server._PAGE_CHARS
    site.answer = page("a" * limit + "<br>" + "b" * 50)
    out = read()
    assert (out["text"], out["truncated"]) == ("a" * limit, True)


def test_a_long_live_page_is_cut_and_says_so(site):
    site.answer = page("0123456789 " * 5_000)
    out = read()
    assert (len(out["text"]), out["truncated"]) == (mcp_server._PAGE_CHARS, True)


def test_read_page_returns_the_text_tavily_extracts(upstreams):
    upstreams.answers["tavily"] = extracted("The page's words.")
    out = read()
    assert (out["text"], out["truncated"]) == ("The page's words.", False)
    [request] = upstreams.requests
    assert (request.method, str(request.url)) == ("POST", "https://api.tavily.com/extract")
    assert upstreams.tavily_body() == {"api_key": TAVILY_KEY, "urls": [PAGE]}


@pytest.mark.parametrize(("over", "truncated"), [(-1, False), (0, False), (1, True)])
def test_read_page_cuts_a_long_page_and_says_so(upstreams, over, truncated):
    limit = mcp_server._PAGE_CHARS
    text = ("0123456789" * (limit // 10 + 1))[: limit + over]
    upstreams.answers["tavily"] = extracted(text)
    out = read()
    assert out["text"] == text[:limit]
    assert out["truncated"] is truncated


def test_a_page_tavily_could_not_read_is_a_tool_error_with_the_reason(upstreams):
    failed = {"url": PAGE, "error": "403 Forbidden by the site"}
    upstreams.answers["tavily"] = says(json={"results": [], "failed_results": [failed]})
    with pytest.raises(ToolError, match="403 Forbidden by the site"):
        read()


def test_a_page_with_no_text_is_a_tool_error(upstreams):
    with pytest.raises(ToolError):
        read()


LOOKUPS = {
    "localhost": ["127.0.0.1", "::1"],
    "shortname": ["100.101.102.103"],
    "rebound.example.org": ["10.0.0.7"],
    "split.example.org": [PUBLIC, "192.168.0.9"],
}
REFUSED = [
    "",
    "example.org/no-scheme",
    "//example.org/no-scheme",
    "ftp://files.example.org/a",
    "file:///etc/passwd",
    "javascript:alert(1)",
    "data:text/html,hello",
    "gopher://example.org/",
    "http://127.0.0.1/",
    "http://[::1]/",
    "http://0.0.0.0/",
    "http://10.0.0.5/",
    "http://172.16.0.1/",
    "http://192.168.1.1/admin",
    "http://169.254.169.254/latest/meta-data/",
    "http://100.64.0.1/",
    "http://[fd00::1]/",
    "http://[fd7a:115c:a1e0::1]/",
    "http://[fe80::1]/",
    "http://[::ffff:10.0.0.1]/",
    "http://localhost:8000/",
    "http://app.localhost/",
    "http://printer.local/",
    "http://nas.lan/",
    "http://api.internal/",
    "http://router.home.arpa/",
    "https://box.example-tailnet.ts.net/",
    "https://BOX.Example-Tailnet.TS.NET./x",
    "http://shortname/",
    "http://rebound.example.org/",
    "http://split.example.org/",
    "http://example.org\\@10.0.0.1/",
    "https://example.org\\@pages.example.org/",
    "https://user:pw@example.org/",
    "https://box.example-tailnet.ts\u3002net/",
    "https://box.example-tailnet.\uff54\uff53.net/",
    "http://nas\uff0elan/",
    "http://010.0.0.5/",
    "http://127.1/",
    "http://2130706433/",
    "http://0x7f.0.0.1/",
    "http://example.0x7f/",
]


@pytest.mark.parametrize("url", REFUSED)
def test_the_route_refuses_an_address_and_asks_nobody(api, upstreams, site, dns, url):
    dns.update(LOOKUPS)
    assert api.post("/search/web/fetch", json={"url": url}).status_code == 400
    assert (upstreams.requests, site.asked) == ([], [])


@pytest.mark.parametrize("url", REFUSED)
def test_read_page_refuses_an_address_and_asks_nobody(upstreams, site, dns, url):
    dns.update(LOOKUPS)
    with pytest.raises(ToolError):
        read(url)
    assert (upstreams.requests, site.asked) == ([], [])


@pytest.mark.parametrize(
    "why", [page_opener.NotLookedUp("x"), page_opener.NoSuchSite("x")], ids=["no answer", "none"]
)
def test_a_name_that_cannot_be_looked_up_is_not_sent_to_tavily(api, upstreams, dns, why):
    dns["pages.example.org"] = why
    assert api.post("/search/web/fetch", json={"url": PAGE}).status_code in (400, 502)
    with pytest.raises(ToolError):
        read()
    assert upstreams.requests == []


@pytest.mark.parametrize("url", [PAGE, "http://example.org/", "HTTPS://Example.org/a?b=1"])
def test_a_public_address_that_does_not_open_is_sent_to_tavily(api, upstreams, url):
    upstreams.answers["tavily"] = extracted("words")
    assert api.post("/search/web/fetch", json={"url": url}).status_code == 200
    assert read(url)["text"] == "words"
    assert [json.loads(r.content)["urls"] for r in upstreams.requests] == [[url], [url]]
