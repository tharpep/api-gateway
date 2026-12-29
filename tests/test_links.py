import asyncio
import base64
import gzip
import socket
import time
from itertools import pairwise

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import page_opener
from app.config import settings
from app.main import app as whole_app
from app.page_opener import (
    Check,
    NoSuchSite,
    NotAllowed,
    NotLookedUp,
    Page,
    PublicOnly,
    check_addresses,
    is_public,
    open_page,
    tidy_title,
)
from app.routers import links

JPEG = b"\xff\xd8\xff\xe0" + b"j" * 20
WORDS = "The page says a good deal about handheld computers. " * 8
PUBLIC = "93.184.215.14"

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def html(head="", body=WORDS, status=200, **headers):
    page = f"<html><head>{head}</head><body><p>{body}</p></body></html>"
    return httpx.Response(status, html=page, headers=headers)


class Counted(httpx.AsyncByteStream):
    """A body that counts what is read of it."""

    def __init__(self, chunk, times):
        self.chunk, self.times, self.read = chunk, times, 0

    async def __aiter__(self):
        for _ in range(self.times):
            self.read += 1
            yield self.chunk


def unread(response):
    """The response as it comes off the wire, its body not read yet."""
    if not response.is_closed:
        return response
    body = Counted(response.content, 1)
    return httpx.Response(response.status_code, headers=response.headers, stream=body)


def site(pages):
    """A transport answering from {url: response or exception}; anything else is a 404."""

    def answer(request):
        found = pages.get(str(request.url), httpx.Response(404))
        if isinstance(found, Exception):
            raise found
        return unread(found)

    return httpx.MockTransport(answer)


async def opened(response, url="https://shop.example/a/b", want_picture=True, **pages):
    return await open_page(url, want_picture, site({url: response, **pages.pop("more", {})}))


async def test_a_page_says_what_it_is():
    head = """<title>Comet | Shop</title><meta property="og:site_name" content="Shop">
    <meta property="og:description" content=" A handheld  computer. ">
    <meta property="og:image" content="/pic.jpg">"""
    page = await opened(
        html(head, "<nav>Menu</nav><main>" + WORDS + "</main><script>var x</script>"),
        more={"https://shop.example/pic.jpg": httpx.Response(200, content=JPEG)},
    )
    assert (page.state, page.title, page.line) == ("ok", "Comet", "A handheld computer.")
    assert page.words == WORDS.strip()
    assert page.picture == JPEG


@pytest.mark.parametrize(
    "picture",
    [
        httpx.Response(404),
        httpx.Response(200, content=b"<svg onload='x'/>"),
        httpx.Response(200, content=JPEG + b"x" * page_opener.PICTURE_BYTES),
        NotAllowed("10.0.0.1"),
        httpx.ReadTimeout("slow"),
    ],
)
async def test_a_picture_that_cannot_be_used_never_costs_the_page(picture):
    head = '<title>Comet</title><meta property="og:image" content="https://cdn.example/p">'
    page = await opened(html(head), more={"https://cdn.example/p": picture})
    assert (page.state, page.title, page.picture) == ("ok", "Comet", None)


@pytest.mark.parametrize(
    ("response", "state", "may_ask"),
    [
        (httpx.Response(404), "missing", True),
        (httpx.Response(410), "missing", True),
        (page_opener.NoSuchSite("x"), "missing", True),
        (httpx.Response(401), "blocked", False),
        (httpx.Response(403), "blocked", True),
        (httpx.Response(429), "blocked", True),
        (httpx.Response(503), "blocked", True),
        (httpx.ConnectTimeout("slow"), "blocked", True),
        (httpx.ConnectError("tls"), "blocked", True),
        (httpx.RemoteProtocolError("cut"), "blocked", True),
        (html("<title>Just a moment...</title>", "Checking"), "blocked", True),
        (html("<title>Vercel Security Checkpoint</title>", "Wait"), "blocked", True),
        (html("<title>Shop</title>", "Enable JavaScript"), "blocked", True),
        (html("", ""), "blocked", True),
        (html("<title>Log in • Shop</title>", "Password"), "blocked", False),
        (html("<title>Acme Docs: Sign-in</title>"), "blocked", False),
        (html("<title>Sign in</title>", status=403), "blocked", False),
        (html("<title>Just a moment...</title>", status=403), "blocked", True),
        (page_opener.NotLookedUp("x"), "blocked", False),
        (NotAllowed("x"), "not_allowed", False),
    ],
)
async def test_only_a_missing_page_is_called_missing(response, state, may_ask):
    page = await opened(response)
    assert (page.state, page.may_ask_reader) == (state, may_ask)
    assert (page.title, page.line, page.words, page.picture) == ("", "", "", None)


async def test_an_article_about_a_robot_check_is_not_one():
    page = await opened(html("<title>Just a moment: a novel</title>", WORDS * 5))
    assert page.state == "ok"


async def test_a_page_that_never_ends_is_given_up(monkeypatch):
    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                yield b"<title>Long</title>" + b"<p>more</p>" * 500

    monkeypatch.setattr(page_opener, "PAGE_BYTES", 90_000)
    kind = {"content-type": "text/html"}
    page = await opened(httpx.Response(200, headers=kind, stream=Endless()))
    assert (page.state, page.title) == ("ok", "Long")
    assert len(page.words) in range(page_opener.WORDS_CHARS - 5, page_opener.WORDS_CHARS + 1)


async def test_a_redirects_body_is_never_read():
    body = Counted(b"x" * 1000, 10_000)
    moved = httpx.Response(302, headers={"location": "/new"}, stream=body)
    page = await opened(moved, more={"https://shop.example/new": html("<title>Comet</title>")})
    assert (page.title, body.read) == ("Comet", 0)


async def test_a_page_that_redirects_to_a_sign_in_is_not_for_the_reader():
    moved = httpx.Response(302, headers={"location": "https://login.example/x"})
    page = await opened(moved, more={"https://login.example/x": html("", "", status=403)})
    assert (page.state, page.may_ask_reader) == ("blocked", False)


async def test_a_page_about_signing_in_is_read():
    page = await opened(html("<title>Sign in with Apple: a guide</title>", "How it works. " * 200))
    assert (page.state, page.title) == ("ok", "Sign in with Apple: a guide")


@pytest.mark.parametrize(
    "path", ["https://id.example/wiki/Komputer", "https://docs.example/guides/auth/tokens"]
)
async def test_a_redirect_within_such_a_site_is_not_a_sign_in(names, path):
    names["id.example"] = names["docs.example"] = [PUBLIC]
    moved = httpx.Response(301, headers={"location": path})
    page = await through(
        lambda r: moved if r.url.scheme == "http" else html("<title>Komputer</title>", "Mesin"),
        path.replace("https", "http"),
    )
    assert (page.state, page.title) == ("ok", "Komputer")


@pytest.mark.parametrize(("status", "state"), [(401, "blocked"), (404, "missing")])
async def test_a_settled_answer_needs_no_body(status, state):
    head = {"content-type": "text/html", "content-encoding": "br"}
    page = await opened(httpx.Response(status, headers=head, stream=Counted(b"x", 1)))
    assert (page.state, page.may_ask_reader and state == "blocked") == (state, False)


async def test_a_sign_in_that_never_answers_is_not_for_the_reader():
    moved = httpx.Response(302, headers={"location": "https://login.example/x"})
    page = await opened(moved, more={"https://login.example/x": httpx.ReadTimeout("slow")})
    assert (page.state, page.may_ask_reader) == ("blocked", False)


@pytest.mark.parametrize(
    ("title", "status"), [("No", 403), ("Just a moment...", 200)], ids=["refused", "robot check"]
)
@pytest.mark.parametrize(
    "hops",
    [
        ["https://docs.example/private", "https://login.example/x", "https://check.example/y"],
        ["https://docs.example/auth/private", "https://login.example/x"],
    ],
)
async def test_a_failed_page_behind_a_sign_in_is_not_for_the_reader(hops, title, status):
    pages = {
        here: httpx.Response(302, headers={"location": there}) for here, there in pairwise(hops)
    }
    pages[hops[-1]] = html(f"<title>{title}</title>", status=status)
    page = await open_page(hops[0], transport=site(pages))
    assert (page.state, page.may_ask_reader) == ("blocked", False)


async def test_what_follows_a_zipped_page_is_not_read():
    class Endless(Counted):
        async def __aiter__(self):
            yield gzip.compress(b"<title>Comet</title>")
            async for chunk in super().__aiter__():
                yield chunk

    body = Endless(b"x" * 1000, 100_000)
    packed = {"content-type": "text/html", "content-encoding": "gzip"}
    page = await opened(httpx.Response(200, headers=packed, stream=body))
    assert (page.title, body.read) == ("Comet", 0)


async def test_a_zipped_page_is_read_and_a_zip_bomb_is_cut():
    packed = {"content-type": "text/html", "content-encoding": "gzip"}
    small = gzip.compress(b"<title>Comet</title>")
    page = await opened(httpx.Response(200, headers=packed, stream=Counted(small, 1)))
    assert page.title == "Comet"
    bomb = Counted(gzip.compress(b"<title>Big</title>" + b" " * 300_000_000), 1)
    started = time.monotonic()
    body, whole = await page_opener._body(
        httpx.Response(200, headers=packed, stream=bomb), page_opener.PAGE_BYTES
    )
    assert (len(body), whole) == (page_opener.PAGE_BYTES, False)
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("encoding", ["gzip, gzip", "br", "deflate"])
async def test_an_encoding_nobody_asked_for_is_refused(encoding):
    head = {"content-type": "text/html", "content-encoding": encoding}
    page = await opened(httpx.Response(200, headers=head, stream=Counted(b"x", 1)))
    assert page.state == "blocked"


@pytest.mark.parametrize(
    ("kind", "body"),
    [
        ("text/html; charset=punycode", b"x" * 900_000 + b"-" + b"a" * 900_000),
        ("text/html", b"<nav>" * 200_000 + b"</p>" * 200_000),
        ("text/html", b"<!--" * 400_000),
        ("text/html", b"<a " * 600_000),
        ("text/html", b"</a" * 600_000),
        ("text/html", b"<![foo[" * 1000),
    ],
    ids=["codec", "nested", "comments", "tags", "ends", "markup"],
)
async def test_a_hostile_page_costs_a_few_seconds_at_most(kind, body):
    started = time.monotonic()
    await opened(httpx.Response(200, content=body, headers={"content-type": kind}))
    assert time.monotonic() - started < page_opener.READ_SECONDS + 5


async def test_a_page_in_another_charset_is_read():
    body = "<title>コメット</title>".encode("shift_jis")
    kind = {"content-type": "text/html; charset=Shift_JIS"}
    assert (await opened(httpx.Response(200, content=body, headers=kind))).title == "コメット"


async def test_a_picture_address_that_cannot_be_read_never_costs_the_page():
    page = await opened(html('<title>Comet</title><meta property="og:image" content="//[bad">'))
    assert (page.state, page.title, page.picture) == ("ok", "Comet", None)


async def test_a_file_is_named_from_its_address():
    pdf = httpx.Response(200, content=b"%PDF-1.7", headers={"content-type": "application/pdf"})
    page = await opened(pdf, url="https://a.example/My%20Paper.pdf")
    assert (page.state, page.title, page.words) == ("ok", "My Paper.pdf", "")


@pytest.mark.parametrize(
    ("title", "url", "name", "tidy"),
    [
        ("A story | VentureBeat", "https://venturebeat.com/a", "", "A story"),
        ("A story - The Daily", "https://x.example/a", "The Daily", "A story"),
        (
            "Comet - Modular Linux",
            "https://mecha.so/comet",
            "",
            "Comet - Modular Linux",
        ),
        ("One | Two | Shop", "https://shop.example/", "", "One | Two"),
        ("Shop", "https://shop.example/", "", "Shop"),
    ],
)
def test_a_title_loses_only_its_sites_name(title, url, name, tidy):
    assert tidy_title(title, url, name) == tidy


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1",
     "100.100.100.100", "0.0.0.0", "224.0.0.1", "255.255.255.255", "::1", "::", "fe80::1",
     "fe80::1%eth0", "fd7a:115c:a1e0::1", "::ffff:10.0.0.1", "::ffff:127.0.0.1",
     "64:ff9b::a00:1", "2002:a00:1::1", "ff02::1", "fec0::1"],
)  # fmt: skip
def test_private_addresses_are_not_public(address):
    assert not is_public(address)


@pytest.mark.parametrize("address", [PUBLIC, "2606:4700::6810:1", "::ffff:93.184.215.14"])
def test_public_addresses_are_public(address):
    assert is_public(address)


@pytest.fixture
def names(monkeypatch):
    """What each host name looks up to; the calls made, in order."""
    table, asked = {}, []

    async def resolve(host):
        asked.append(host)
        found = table[host]
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(page_opener, "_resolve", resolve)
    table["asked"] = asked
    return table


async def through(answer, url):
    return await open_page(
        url, transport=PublicOnly(httpx.MockTransport(lambda r: unread(answer(r))))
    )


async def test_the_checked_address_is_the_one_connected_to(names):
    names["shop.example"] = [PUBLIC]
    sent = []

    def answer(request):
        sent.append(request)
        return html("<title>Comet</title>")

    page = await through(answer, "https://shop.example/a")
    assert page.title == "Comet"
    assert sent[0].url.host == PUBLIC
    assert sent[0].headers["host"] == "shop.example"
    assert sent[0].extensions["sni_hostname"] == "shop.example"
    assert names["asked"] == ["shop.example"]


@pytest.mark.parametrize(
    ("url", "found"),
    [
        ("https://shop.example/", ["10.0.0.1"]),
        ("https://shop.example/", [PUBLIC, "10.0.0.1"]),
        ("https://shop.example/", []),
        ("https://shop.example:8443/", [PUBLIC]),
        ("https://user:pw@shop.example/", [PUBLIC]),
    ],
)
async def test_a_private_address_is_never_connected_to(names, url, found):
    names["shop.example"] = found
    sent = []
    inner = httpx.MockTransport(lambda request: sent.append(request) or httpx.Response(200))
    page = await open_page(url, transport=PublicOnly(inner))
    assert (page.state, sent) == ("not_allowed", [])


@pytest.mark.parametrize("target", ["http://inside.example/", "ftp://shop.example/", "file:///etc"])
async def test_a_redirect_is_checked_like_the_first_address(names, target):
    names["shop.example"], names["inside.example"] = [PUBLIC], ["192.168.1.1"]
    sent = []

    def answer(request):
        sent.append(request.url.host)
        return httpx.Response(302, headers={"location": target})

    page = await through(answer, "https://shop.example/")
    assert (page.state, sent) == ("not_allowed", [PUBLIC])


async def test_a_picture_at_a_private_address_is_never_fetched(names):
    names["shop.example"], names["inside.example"] = [PUBLIC], ["10.0.0.1"]
    sent = []

    def answer(request):
        sent.append(request.url.host)
        head = (
            '<title>Comet</title><meta property="og:image" content="http://inside.example/p.jpg">'
        )
        return html(head)

    page = await through(answer, "https://shop.example/")
    assert (page.title, page.picture, sent) == ("Comet", None, [PUBLIC])


async def test_a_redirect_loop_ends(names):
    names["shop.example"] = [PUBLIC]
    loop = httpx.MockTransport(lambda r: httpx.Response(302, headers={"location": "/"}))
    assert (await open_page("https://shop.example/", transport=PublicOnly(loop))).state == "blocked"


@pytest.mark.parametrize(
    ("errno", "raised"),
    [(socket.EAI_NONAME, page_opener.NoSuchSite), (socket.EAI_AGAIN, page_opener.NotLookedUp)],
)
async def test_only_an_unknown_name_is_a_missing_site(monkeypatch, errno, raised):
    async def fail(*args, **kwargs):
        raise socket.gaierror(errno, "no")

    monkeypatch.setattr(page_opener.asyncio.get_running_loop(), "getaddrinfo", fail)
    with pytest.raises(raised):
        await page_opener._resolve("shop.example")


@pytest.fixture
def route(monkeypatch):
    app = FastAPI()
    app.include_router(links.router, prefix="/links")
    client = TestClient(app)
    asked = []

    def use(page, reader=None):
        async def open_it(url, picture):
            return page

        async def extract(url):
            asked.append(url)
            if isinstance(reader, Exception):
                raise reader
            return {"results": [reader] if reader else []}

        monkeypatch.setattr(links.page_opener, "open_page", open_it)
        monkeypatch.setattr(links.search, "extract", extract)
        monkeypatch.setattr(settings, "tavily_api_key", "k")
        return client.post("/links/open", json={"url": "https://a.example/x#part"})

    client.use, client.asked = use, asked
    return client


def test_a_found_page_is_not_sent_to_the_reader(route):
    resp = route.use(Page("ok", "T", "L", "W", JPEG))
    assert resp.json() == {
        "state": "ok",
        "title": "T",
        "line": "L",
        "words": "W",
        "picture": base64.b64encode(JPEG).decode(),
    }
    assert route.asked == []


def test_a_blocked_page_is_read_by_the_reader(route):
    read = {
        "title": "A story | A.example",
        "raw_content": "# Big\n\n![x](https://i) See [the site](https://b) **now**",
    }
    body = route.use(Page("blocked"), read).json()
    assert (body["state"], body["title"]) == ("ok", "A story")
    assert body["words"] == "Big\nSee the site now"
    assert route.asked == ["https://a.example/x"]


@pytest.mark.parametrize("text", ["![" * 1_000_000, "\n" * 1_000_000, "[" * 1_000_000])
def test_hostile_reader_text_is_read_quickly(route, text):
    started = time.monotonic()
    route.use(Page("blocked"), {"title": "T", "raw_content": text})
    route.post("/links/open", json={"url": "https://a.example/b"})
    assert time.monotonic() - started < 5


def test_a_sign_in_page_from_the_reader_is_not_kept(route):
    route.use(Page("blocked"), {"title": "Sign in to Acme", "raw_content": "Password"})
    got = route.post("/links/open", json={"url": "https://a.example/b"}).json()
    assert (got["state"], got["title"]) == ("blocked", "")


@pytest.mark.parametrize(
    "page",
    [Page("missing"), Page("not_allowed"), Page("blocked", may_ask_reader=False)],
)
def test_the_reader_only_hears_of_blocked_public_pages(route, page):
    assert route.use(page, {"title": "T", "raw_content": WORDS}).json()["state"] == page.state
    assert route.asked == []


@pytest.mark.parametrize(
    "reader",
    [None, RuntimeError("down"), {"title": "", "raw_content": WORDS}, {"title": "Access denied"}],
)
def test_a_reader_that_fails_leaves_the_page_blocked(route, reader):
    assert route.use(Page("blocked"), reader).json()["state"] == "blocked"


@pytest.mark.parametrize("url", ["", "ftp://a.example/", "javascript:alert(1)", "https://a b"])
def test_only_web_addresses_are_accepted(route, url):
    assert route.post("/links/open", json={"url": url}).status_code == 422


def test_an_address_typed_with_a_capital_is_opened(route):
    route.use(Page("ok", "T"))
    assert route.post("/links/open", json={"url": "Https://a.example/"}).status_code == 200


def test_the_route_needs_the_api_key(monkeypatch):
    monkeypatch.setattr("app.dependencies.settings.api_key", "k")
    resp = TestClient(whole_app).post("/links/open", json={"url": "https://a.example/"})
    assert resp.status_code == 401


GOOGLE = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"


def moved(to):
    return httpx.Response(302, headers={"location": to})


@pytest.mark.parametrize(
    "answer, state",
    [
        (httpx.Response(404), "missing"),
        (httpx.Response(410), "missing"),
        (NoSuchSite("a"), "missing"),
        (html(), "ok"),
        (httpx.Response(401), "blocked"),
        (httpx.Response(403), "blocked"),
        (httpx.Response(429), "blocked"),
        (httpx.Response(500), "blocked"),
        (httpx.ConnectTimeout("slow"), "blocked"),
        (NotLookedUp("a"), "blocked"),
        (NotAllowed("a"), "not_allowed"),
    ],
)
async def test_only_an_address_that_leads_nowhere_is_missing(answer, state):
    url = "https://a.example/x"
    assert await check_addresses([url], transport=site({url: answer})) == {url: Check(state)}


@pytest.mark.parametrize(
    "page, check",
    [
        (html(), Check("ok", "https://a.example/x")),
        (httpx.Response(403), Check("blocked", "https://a.example/x")),
        (httpx.Response(404), Check("missing", "https://a.example/x")),
        (NotAllowed("a"), Check("not_allowed")),
        (moved("https://a.example/later"), Check("missing", "https://a.example/x")),
    ],
)
async def test_a_google_redirect_says_which_page_it_stands_for(page, check):
    answers = {GOOGLE: moved("https://a.example/x"), "https://a.example/x": page}
    assert await check_addresses([GOOGLE], transport=site(answers)) == {GOOGLE: check}


async def test_another_redirect_keeps_its_own_address():
    answers = {"https://a.example/": moved("https://b.example/"), "https://b.example/": html()}
    found = await check_addresses(["https://a.example/"], transport=site(answers))
    assert found == {"https://a.example/": Check("ok")}


async def test_a_check_ends_on_time_and_keeps_what_it_found():
    async def answer(request):
        if request.url.host == "slow.example":
            await asyncio.sleep(30)
        if str(request.url) == GOOGLE:
            return moved("https://slow.example/x")
        return httpx.Response(404)

    urls = ["https://a.example/", "https://slow.example/", GOOGLE]
    started = time.monotonic()
    found = await check_addresses(urls, 0.3, httpx.MockTransport(answer))
    assert time.monotonic() - started < 5
    assert list(found.values()) == [
        Check("missing"),
        Check("blocked"),
        Check("blocked", "https://slow.example/x"),
    ]


async def test_one_site_is_asked_a_few_pages_at_a_time():
    now, most = 0, 0

    async def answer(request):
        nonlocal now, most
        now += 1
        most = max(most, now)
        await asyncio.sleep(0.01)
        now -= 1
        return unread(httpx.Response(200))

    urls = [f"https://a.example/{n}" for n in range(10)]
    found = await check_addresses(urls, transport=httpx.MockTransport(answer))
    assert {check.state for check in found.values()} == {"ok"}
    assert most == page_opener.CHECKS_PER_SITE


def test_many_addresses_are_checked_in_one_call(route, monkeypatch):
    async def check(urls):
        return {url: Check("missing", "https://b.example/") for url in urls}

    monkeypatch.setattr(links.page_opener, "check_addresses", check)
    resp = route.post("/links/check", json={"urls": ["https://a.example/"]})
    assert resp.json() == {
        "links": [
            {"url": "https://a.example/", "state": "missing", "leads_to": "https://b.example/"}
        ]
    }
    assert route.asked == []


def test_no_addresses_is_no_trouble(route):
    assert route.post("/links/check", json={"urls": []}).json() == {"links": []}


def test_a_check_takes_at_most_200_web_addresses(route):
    urls = [f"https://a.example/{n}" for n in range(201)]
    assert route.post("/links/check", json={"urls": urls}).status_code == 422
    assert route.post("/links/check", json={"urls": ["ftp://a.example/"]}).status_code == 422


async def test_google_redirects_do_not_wait_for_each_other():
    async def answer(request):
        if request.url.host == "slow.example":
            await asyncio.sleep(30)
        return moved("https://slow.example/x")

    urls = [f"{GOOGLE}{n}" for n in range(page_opener.CHECKS_AT_ONCE)]
    found = await check_addresses(urls, 0.5, httpx.MockTransport(answer))
    assert {check.leads_to for check in found.values()} == {"https://slow.example/x"}


def test_a_check_reaches_only_public_addresses_and_asks_no_reader(route, monkeypatch):
    async def resolve(host):
        if host == "unknown.example":
            raise NotLookedUp(host)
        return ["127.0.0.1"]

    monkeypatch.setattr(page_opener, "_resolve", resolve)
    urls = ["http://inside.example/", "http://unknown.example/"]
    found = route.post("/links/check", json={"urls": urls}).json()["links"]
    assert [link["state"] for link in found] == ["not_allowed", "blocked"]
    assert route.asked == []
