import base64
import socket

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import page_opener
from app.config import settings
from app.main import app as whole_app
from app.page_opener import NotAllowed, Page, PublicOnly, is_public, open_page, tidy_title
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


def site(pages):
    """A transport answering from {url: response or exception}; anything else is a 404."""

    def answer(request):
        found = pages.get(str(request.url), httpx.Response(404))
        if isinstance(found, Exception):
            raise found
        return found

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
     "64:ff9b::a00:1", "2002:a00:1::1", "ff02::1"],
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
    return await open_page(url, transport=PublicOnly(httpx.MockTransport(answer)))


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


async def test_a_redirect_loop_ends(names):
    names["shop.example"] = [PUBLIC]
    loop = httpx.MockTransport(lambda r: httpx.Response(302, headers={"location": "/"}))
    assert (await open_page("https://shop.example/", transport=PublicOnly(loop))).state == "blocked"


@pytest.mark.parametrize(
    ("errno", "raised"),
    [(socket.EAI_NONAME, page_opener.NoSuchSite), (socket.EAI_AGAIN, httpx.ConnectError)],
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


def test_the_route_needs_the_api_key(monkeypatch):
    monkeypatch.setattr("app.dependencies.settings.api_key", "k")
    resp = TestClient(whole_app).post("/links/open", json={"url": "https://a.example/"})
    assert resp.status_code == 401
