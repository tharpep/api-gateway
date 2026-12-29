"""Opens a public web page and says what it is: title, a line about it, words and picture."""

import asyncio
import ipaddress
import logging
import re
import socket
import time
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import unquote, urljoin, urlsplit

import httpx

logger = logging.getLogger(__name__)

State = Literal["ok", "missing", "blocked", "not_allowed"]

OPEN_SECONDS = 15.0
PICTURE_SECONDS = 8.0
READ_SECONDS = 5.0
PAGE_BYTES = 2_000_000
PICTURE_BYTES = 5_000_000
REDIRECTS = 5
CHECKS_AT_ONCE = 12
CHECKS_PER_SITE = 3
CHECK_SECONDS = 8.0
CHECK_ALL_SECONDS = 20.0
TITLE_CHARS = 200
LINE_CHARS = 300
WORDS_CHARS = 20_000
THIN_WORDS = 200
WALL_WORDS = 1_500

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; LinkPreview/1.0)",
    "Accept": "text/html,application/xhtml+xml,image/*;q=0.8,*/*;q=0.5",
    "Accept-Language": "en-US,en;q=0.8",
    "Accept-Encoding": "gzip",
}
# Never decode with a codec outside this list: the page names it, and some run for minutes.
_CHARSETS = re.compile(
    r"utf-?(8|16)(le|be)?|us-ascii|iso-8859-\d+|latin-?1|windows-\d+|cp\d+"
    r"|shift[_-]?jis|x-sjis|euc-(jp|kr)|gb(k|2312|18030)|big5(-hkscs)?|koi8-[ru]"
    r"|iso-2022-jp",
    re.IGNORECASE,
)
_PLAIN = re.compile(r"text/|application/([\w.-]+\+)?json\b")
_PORTS = {None, 80, 443}
_PRIVATE_NAMES = (".ts.net", ".local", ".localhost", ".internal", ".lan", ".home.arpa")
_NUMBER = re.compile(r"\d+|0x[0-9a-f]*")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_WALL = re.compile(
    r"just a moment|security checkpoint|attention required|access (to this page )?(is |has been )?"
    r"denied|robot check|are you (a )?(robot|human)|too many requests|verify(ing)? (that )?you"
    r"|pardon our interruption|checking your browser|request (rejected|blocked)|captcha"
    r"|^(403|429|503)\b|^forbidden\b",
    re.IGNORECASE,
)
_SIGN_IN = re.compile(r"(^|[|:\-–—·•]\s*)(log|sign)[ -]?in\b", re.IGNORECASE)
_SIGN_IN_PLACE = re.compile(
    r"^//(login|signin|accounts?|auth|sso|id)\.|/(login|log-in|signin|sign-in|sso|oauth2?|auth)(/|$)",
    re.IGNORECASE,
)
_SETTLED = (401, 404, 407, 410)
_NOT_THERE = (404, 410)
_GOOGLE_REDIRECT = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/"
_IMAGE_STARTS = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"RIFF", b"GIF8")


class NotAllowed(Exception):
    """The address, or one it redirects to, is not a public web address."""


class NoSuchSite(Exception):
    """The address names a site that does not exist."""


class NotLookedUp(Exception):
    """The site's name could not be looked up, so nothing shows its address is public."""


_TROUBLE = (
    httpx.HTTPError,
    httpx.InvalidURL,
    zlib.error,
    NotAllowed,
    NoSuchSite,
    NotLookedUp,
    TimeoutError,
    ValueError,
)


@dataclass
class Page:
    state: State
    title: str = ""
    line: str = ""
    words: str = ""
    picture: bytes | None = None
    whole: bool = True
    # Never True for a page that asked for a sign-in: its address may be private.
    may_ask_reader: bool = True


@dataclass
class Check:
    """Whether an address leads anywhere, and the page a Google redirect address stands for."""

    state: State = "blocked"
    leads_to: str = ""


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.partition("%")[0])
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip in _NAT64 or ip.sixtofour or ip.teredo:
            return False
        elif ip.is_site_local:
            return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def public_name(host: str) -> str:
    """A host as a resolver reads it; raises when its name alone shows it is not public."""
    try:
        name = host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise NotAllowed(host) from exc
    if name.endswith(_PRIVATE_NAMES) or not ("." in name or ":" in name):
        raise NotAllowed(host)
    if ":" in name or _NUMBER.fullmatch(name.rpartition(".")[2]):
        try:
            public = is_public(name)
        except ValueError as exc:
            raise NotAllowed(host) from exc
        if not public:
            raise NotAllowed(host)
    return name


async def _resolve(host: str) -> list[str]:
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        if exc.errno == socket.EAI_NONAME:
            raise NoSuchSite(host) from exc
        raise NotLookedUp(host) from exc
    except UnicodeError as exc:
        raise NotAllowed(host) from exc
    return sorted({entry[4][0] for entry in found}, key=lambda ip: (":" in ip, ip))


async def require_public(url: str) -> None:
    """Raise unless an address is http or https to a host that is public at every address."""
    # Never let these through: parsers disagree on them, so another service could read another host.
    if any(char <= " " or char in "\\\x7f" for char in url):
        raise NotAllowed(url)
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise NotAllowed(url) from exc
    if parts.scheme not in ("http", "https") or "@" in parts.netloc:
        raise NotAllowed(url)
    host = public_name(parts.hostname or "")
    addresses = await _resolve(host)
    if not addresses or not all(map(is_public, addresses)):
        raise NotAllowed(host)


class PublicOnly(httpx.AsyncBaseTransport):
    """Looks each hop's name up once, and connects only to that address, only if it is public."""

    def __init__(self, inner: httpx.AsyncBaseTransport | None = None) -> None:
        # Never keep connections: the pool keys on the address, so a second site behind it
        # would reuse a connection whose certificate was checked for the first.
        self._inner = inner or httpx.AsyncHTTPTransport(
            limits=httpx.Limits(max_keepalive_connections=0), trust_env=False
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme not in ("http", "https") or url.port not in _PORTS or url.userinfo:
            raise NotAllowed(str(url))
        host = url.raw_host.decode("ascii")
        addresses = await _resolve(host.strip("[]"))
        if not addresses or not all(map(is_public, addresses)):
            raise NotAllowed(host)
        failed: httpx.ConnectError | httpx.ConnectTimeout | None = None
        for address in addresses[:2]:
            pinned = httpx.Request(
                request.method,
                url.copy_with(host=address),
                headers=request.headers,
                extensions={**request.extensions, "sni_hostname": host},
            )
            try:
                return await self._inner.handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                failed = exc
        assert failed is not None
        raise failed

    async def aclose(self) -> None:
        await self._inner.aclose()


class _Reader(HTMLParser):
    """Collects a page's title, its meta tags, and the words outside its menus and scripts."""

    _SKIP = frozenset(
        "script style noscript svg nav header footer aside button select template iframe".split()
    )
    _BLOCK = frozenset(
        "p div section article main li ul ol h1 h2 h3 h4 h5 h6 tr td th br blockquote pre dd dt "
        "figcaption table".split()
    )
    _BODY = frozenset({"article", "main"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title = ""
        self._in_title = False
        self._skipping: list[str] = []
        self._open: Counter[str] = Counter()
        self._inside = 0
        self._all: list[str] = []
        self._main: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "meta":
            found = {k: v or "" for k, v in attrs}
            name = (found.get("property") or found.get("name") or "").lower()
            if name and found.get("content"):
                self.meta.setdefault(name, found["content"])
        elif tag == "title" and not self.title and not self._skipping:
            self._in_title = True
        elif tag in self._SKIP:
            self._skipping.append(tag)
            self._open[tag] += 1
        elif tag in self._BLOCK:
            self._inside += tag in self._BODY
            self._add("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif self._open[tag]:
            closed = ""
            while closed != tag:
                closed = self._skipping.pop()
                self._open[closed] -= 1
        elif tag in self._BLOCK:
            self._add("\n")
            if tag in self._BODY and self._inside:
                self._inside -= 1

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._skipping:
            self._add(data)

    def _add(self, text: str) -> None:
        self._all.append(text)
        if self._inside:
            self._main.append(text)

    def words(self, most: int) -> str:
        body = tidy_words("".join(self._main), most)
        return body if len(body) >= THIN_WORDS else tidy_words("".join(self._all), most)


def _one_line(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def tidy_words(text: str, most: int = WORDS_CHARS) -> str:
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)[:most].rstrip()


def _plain(name: str) -> str:
    return re.sub(r"[\W_]+", "", name).casefold()


def _site_names(url: str, site: str) -> set[str]:
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    parts = host.split(".")
    core = parts[-2] if len(parts) > 1 else host
    return {_plain(name) for name in (site, host, core) if name}


def tidy_title(title: str, url: str, site: str = "") -> str:
    """The title on one line, without the site's own name at its end."""
    title = _one_line(title, TITLE_CHARS)
    head, _, tail = re.sub(r"\s+[|\-–—·•]\s+(?=[^|\-–—·•]*$)", "\0", title).partition("\0")
    return head if tail and _plain(tail) in _site_names(url, site) else title


def looks_blocked(title: str, line: str, words: str, url: str, site: str = "") -> bool:
    """A robot check, or a page that says only its site's name."""
    if len(words) < WALL_WORDS and _WALL.search(title):
        return True
    bare = not title or _plain(title) in _site_names(url, site)
    deep = urlsplit(url).path.strip("/") != ""
    return bare and deep and not line and len(words) < THIN_WORDS


def _decoded(body: bytes, content_type: str) -> str:
    named = re.search(r"charset=[\"']?([\w-]+)", content_type, re.IGNORECASE)
    found = named[1] if named else None
    if not found:
        inside = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", body[:4096], re.IGNORECASE)
        found = inside[1].decode("ascii") if inside else "utf-8"
    try:
        return body.decode(found if _CHARSETS.fullmatch(found) else "utf-8", errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _parsed(body: bytes, content_type: str, most: int) -> tuple[_Reader, str, bool]:
    """What a page holds, its words, and whether READ_SECONDS was enough for all of it."""
    page = _decoded(body, content_type)
    reader = _Reader()
    until = time.monotonic() + READ_SECONDS
    done = False
    try:
        for at in range(0, len(page), 50_000):
            if time.monotonic() > until:
                break
            reader.feed(page[at : at + 50_000])
        # Never call reader.close(): it rescans every unclosed tag, which takes minutes.
        else:
            done = True
        reader.feed("<p>")
    except AssertionError:
        logger.info("A page's markup could not be read to its end")
    return reader, reader.words(most), done


def _file_name(url: str) -> str:
    return _one_line(unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]), TITLE_CHARS)


async def _body(response: httpx.Response, most: int) -> tuple[bytes, bool]:
    """The first `most` bytes of a body, and whether that was all of it."""
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in ("identity", "", "gzip"):
        raise httpx.DecodingError(f"unexpected encoding {encoding[:40]}")
    unzip = zlib.decompressobj(47) if encoding == "gzip" else None
    body = bytearray()
    async for chunk in response.aiter_raw():
        # Never decompress without a limit: a small chunk can hold gigabytes.
        body += unzip.decompress(chunk, most + 1 - len(body)) if unzip else chunk
        if len(body) > most:
            return bytes(body[:most]), False
        if unzip and unzip.eof:
            break
    return bytes(body), True


async def _get(
    client: httpx.AsyncClient, url: str, most: int, hops: list[str]
) -> tuple[httpx.Response, bytes, bool]:
    """Follow redirects without reading their bodies; the last response and its body's start."""
    request = client.build_request("GET", url)
    for _ in range(REDIRECTS + 1):
        hops.append(str(request.url))
        response = await client.send(request, stream=True)
        try:
            if response.status_code in _SETTLED:
                return response, b"", True
            if response.next_request is None:
                body, whole = await _body(response, most)
                return response, body, whole
        finally:
            await response.aclose()
        request = response.next_request
    raise httpx.TooManyRedirects("too many redirects", request=request)


async def _picture(client: httpx.AsyncClient, page: str, image: str) -> bytes | None:
    try:
        async with asyncio.timeout(PICTURE_SECONDS):
            response, body, whole = await _get(client, urljoin(page, image), PICTURE_BYTES, [])
    except _TROUBLE:
        return None
    good = response.status_code == 200 and whole and body.startswith(_IMAGE_STARTS)
    return body if good else None


def names_sign_in(title: str, words: str) -> bool:
    return len(words) < WALL_WORDS and bool(_SIGN_IN.search(title))


def _sent_to_sign_in(hops: list[str]) -> bool:
    """Whether redirects led from an ordinary address to a sign-in one."""
    places = [urlsplit(hop) for hop in (hops[0], hops[-1])] if hops else []
    found = [bool(_SIGN_IN_PLACE.search(f"//{at.netloc}{at.path}")) for at in places]
    return found == [False, True]


def _passed_sign_in(hops: list[str]) -> bool:
    """Whether any redirect went to a sign-in address, for a page that never opened."""
    first = urlsplit(hops[0]).netloc if hops else ""
    later = [urlsplit(hop) for hop in hops[1:]]
    return _sent_to_sign_in(hops) or any(
        at.netloc != first and _SIGN_IN_PLACE.search(f"//{at.netloc}{at.path}") for at in later
    )


async def _read(
    client: httpx.AsyncClient, url: str, want_picture: bool, hops: list[str], most: int
) -> Page:
    async with asyncio.timeout(OPEN_SECONDS):
        response, body, whole = await _get(client, url, PAGE_BYTES, hops)
    if response.status_code in _NOT_THERE:
        return Page("missing")
    if response.status_code in (401, 407):
        return Page("blocked", may_ask_reader=False)
    final = str(response.url)
    kind = response.headers.get("content-type", "").lower()
    may_ask = not _passed_sign_in(hops)
    failed = response.status_code >= 400
    if kind.startswith("image/") and not failed:
        shown = whole and want_picture and body.startswith(_IMAGE_STARTS)
        picture = body if shown else None
        return Page("ok", _file_name(final), picture=picture, may_ask_reader=may_ask)
    looks_html = body.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html"))
    if "html" not in kind and not looks_html and not failed:
        words = _decoded(body, kind).replace("\0", "")[:most] if _PLAIN.match(kind) else ""
        return Page("ok", _file_name(final), words=words, whole=whole, may_ask_reader=may_ask)

    reader, words, done = await asyncio.to_thread(_parsed, body, kind, most)
    meta = reader.meta
    site = meta.get("og:site_name", "")
    title = tidy_title(meta.get("og:title") or reader.title, final, site)
    sent = _passed_sign_in(hops) if failed else _sent_to_sign_in(hops) and len(words) < WALL_WORDS
    if sent or names_sign_in(title, words):
        return Page("blocked", may_ask_reader=False)
    described = ("og:description", "description", "twitter:description")
    line = _one_line(next((meta[k] for k in described if k in meta), ""), LINE_CHARS)
    if failed or looks_blocked(title, line, words, final, site):
        return Page("blocked", may_ask_reader=may_ask)
    image = next((meta[k] for k in ("og:image", "twitter:image") if k in meta), "")
    picture = await _picture(client, final, image) if image and want_picture else None
    return Page("ok", title, line, words, picture, whole and done, may_ask)


async def open_page(
    url: str,
    want_picture: bool = True,
    transport: httpx.AsyncBaseTransport | None = None,
    most: int = WORDS_CHARS,
) -> Page:
    """Open one address. `missing` means not there; any other trouble is `blocked`."""
    async with httpx.AsyncClient(
        transport=transport or PublicOnly(),
        headers=_HEADERS,
        timeout=10.0,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        hops: list[str] = []
        try:
            return await _read(client, url, want_picture, hops, most)
        except NotLookedUp:
            return Page("blocked", may_ask_reader=False)
        except (NotAllowed, httpx.InvalidURL, httpx.UnsupportedProtocol):
            return Page("not_allowed", may_ask_reader=False)
        except NoSuchSite:
            return Page("missing")
        except _TROUBLE:
            return Page("blocked", may_ask_reader=not _passed_sign_in(hops))


async def _check(client: httpx.AsyncClient, url: str, check: Check) -> None:
    hops: list[str] = []
    try:
        async with asyncio.timeout(CHECK_SECONDS):
            response, _, _ = await _get(client, url, 0, hops)
        if response.status_code in _NOT_THERE:
            check.state = "missing"
        elif response.status_code < 400:
            check.state = "ok"
    except NotLookedUp:
        pass
    except (NotAllowed, httpx.InvalidURL, httpx.UnsupportedProtocol):
        check.state = "not_allowed"
        return
    except NoSuchSite:
        check.state = "missing"
    except _TROUBLE:
        pass
    finally:
        if url.startswith(_GOOGLE_REDIRECT) and len(hops) > 1 and check.state != "not_allowed":
            check.leads_to = hops[1]


async def check_addresses(
    urls: list[str],
    seconds: float = CHECK_ALL_SECONDS,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Check]:
    """Say which addresses lead nowhere; one not settled within `seconds` is `blocked`."""
    checks = {url: Check() for url in urls}
    turn = asyncio.Semaphore(CHECKS_AT_ONCE)
    site_turns = defaultdict(lambda: asyncio.Semaphore(CHECKS_PER_SITE))

    async def check(client: httpx.AsyncClient, url: str) -> None:
        site = url if url.startswith(_GOOGLE_REDIRECT) else url.split("/")[2].lower()
        async with site_turns[site], turn:
            await _check(client, url, checks[url])

    async with httpx.AsyncClient(
        transport=transport or PublicOnly(),
        headers=_HEADERS,
        timeout=10.0,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        tasks = [asyncio.create_task(check(client, url)) for url in checks]
        try:
            if tasks:
                await asyncio.wait(tasks, timeout=seconds)
        finally:
            for task in tasks:
                task.cancel()
            for failure in await asyncio.gather(*tasks, return_exceptions=True):
                if isinstance(failure, Exception):
                    logger.error("An address could not be checked", exc_info=failure)
    return checks
