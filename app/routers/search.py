"""Search endpoints: sources found by kind, Tavily web search, and page reading."""

import logging
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator

from app import page_opener
from app.config import settings
from app.http_client import get_client
from app.routers.multi_search.models import AggregateSearchRequest
from app.routers.multi_search.router import aggregate_search

router = APIRouter()
logger = logging.getLogger(__name__)

TAVILY_API = "https://api.tavily.com"
OPENALEX_API = "https://api.openalex.org/works"
OPENALEX_FIELDS = "id,doi,display_name,publication_date,primary_location,abstract_inverted_index"
USER_AGENT = "api-gateway"
SNIPPET_CHARS = 300
MAX_RESULTS = 20
MAX_SITES = 300
NEWS_READ = 25

DOCS_SITES = (
    "fastapi.tiangolo.com",
    "docs.python.org",
    "nodejs.org",
    "docs.sqlalchemy.org",
    "react.dev",
    "typescriptlang.org",
    "developer.mozilla.org",
    "postgresql.org",
    "tailwindcss.com",
    "vite.dev",
    "platform.claude.com",
    "code.claude.com",
    "docs.github.com",
    "docs.docker.com",
    "pve.proxmox.com",
    "tailscale.com",
    "obsidian.md",
    "docs.obsidian.md",
)

Kind = Literal["papers", "docs", "news", "web"]


def _require_key() -> str:
    if not settings.tavily_api_key:
        raise HTTPException(503, "Tavily API key not configured")
    return settings.tavily_api_key


class WebSearchRequest(BaseModel):
    query: str
    max_results: int = 5
    search_depth: str = "basic"


class FetchUrlRequest(BaseModel):
    url: str


class FindRequest(BaseModel):
    query: str = Field(pattern=r"\S")
    kind: Kind
    max_results: int = Field(5, ge=1, le=MAX_RESULTS)
    since: str | None = None
    sites: list[str] | None = Field(None, max_length=MAX_SITES)

    @field_validator("since")
    @classmethod
    def _with_timezone(cls, value: str | None) -> str | None:
        """An ISO 8601 date or time, as a time with a zone: UTC when it names none."""
        if not value:
            return None
        when = datetime.fromisoformat(value)
        return (when if when.tzinfo else when.replace(tzinfo=UTC)).isoformat()

    @field_validator("sites")
    @classmethod
    def _public_sites(cls, value: list[str] | None) -> list[str] | None:
        """No sites at all when every entry is blank; an error when one is not public."""
        sites = [site.strip() for site in value or [] if site.strip()]
        for site in sites:
            try:
                host = urlsplit(site if "://" in site else f"//{site}").hostname or ""
                page_opener.public_name(host)
            except (ValueError, page_opener.NotAllowed):
                raise ValueError(f"not a public site: {site}") from None
            if any(char in site for char in " ,;@%\\"):
                raise ValueError(f"not one site: {site}")
        return sites or None


def _said(response: httpx.Response) -> str:
    """The start of an upstream's error, without our key when it repeats the request."""
    text = response.text
    if settings.tavily_api_key:
        text = text.replace(settings.tavily_api_key, "[key]")
    return text[:300]


async def _upstream(source: str, method: str, url: str, **kwargs) -> dict:
    """An upstream's answer with its list of results, or a 502 or 504 that names it."""
    try:
        response = await get_client().request(method, url, timeout=30.0, **kwargs)
    except httpx.TimeoutException:
        raise HTTPException(504, f"{source} timed out") from None
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"{source} could not be reached: {type(exc).__name__}") from None
    if response.status_code != 200:
        said = _said(response)
        raise HTTPException(502, f"{source} API error {response.status_code}: {said}")
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("results"), list):
        raise HTTPException(502, f"{source} sent an answer that could not be read")
    return body


def _result(title: str | None, url: str, snippet: str, published: str | None, source: str) -> dict:
    return {
        "title": title or "(untitled)",
        "url": url,
        "snippet": " ".join(snippet.split())[:SNIPPET_CHARS],
        "published": published or None,
        "source": source,
    }


def _abstract(index: dict[str, list[int]] | None) -> str:
    """OpenAlex's abstract, which it sends as each word's positions."""
    placed = sorted((at, word) for word, places in (index or {}).items() for at in places)
    return " ".join(word for _, word in placed)


async def _papers(body: FindRequest) -> list[dict]:
    data = await _upstream(
        "OpenAlex",
        "GET",
        OPENALEX_API,
        params={"search": body.query, "per_page": body.max_results, "select": OPENALEX_FIELDS},
        headers={"User-Agent": USER_AGENT},
    )
    return [
        _result(
            work.get("display_name"),
            (work.get("primary_location") or {}).get("landing_page_url")
            or work.get("doi")
            or work.get("id"),
            _abstract(work.get("abstract_inverted_index")),
            work.get("publication_date"),
            "openalex",
        )
        for work in data["results"]
    ]


async def _tavily(body: FindRequest, sites: list[str] | None) -> list[dict]:
    payload = {
        "api_key": _require_key(),
        "query": body.query,
        "max_results": body.max_results,
        "search_depth": "basic",
        "include_published_date": True,
    }
    if sites:
        payload["include_domains"] = sites
    data = await _upstream("Tavily", "POST", f"{TAVILY_API}/search", json=payload)
    return [
        _result(
            found.get("title"),
            found.get("url"),
            found.get("content") or "",
            found.get("published_date"),
            "tavily",
        )
        for found in data["results"]
    ]


async def _news(body: FindRequest) -> tuple[list[dict], str | None]:
    """News results, and a note naming any source that did not answer."""
    found = await aggregate_search(
        AggregateSearchRequest(query=body.query, max_results=NEWS_READ, since=body.since)
    )
    failed = found.failed_sources
    missed = ", ".join(f"{name} ({why})" for name, why in sorted(failed.items()))
    if failed and not found.results:
        status = 504 if set(failed.values()) == {"timed out"} else 502
        raise HTTPException(status, f"News search failed: {missed} did not answer")
    results = [
        _result(r.title, r.url, r.content_snippet, r.timestamp, r.source_platform)
        for r in found.results[: body.max_results]
    ]
    return results, f"Did not answer: {missed}." if failed else None


@router.post("/find")
async def find(body: FindRequest) -> dict:
    """Find sources of one kind: papers, docs, news or web."""
    notes = []
    if body.since and body.kind != "news":
        notes.append("since applies to news only and was ignored.")
    if body.sites and body.kind in ("papers", "news"):
        notes.append("sites applies to docs and web only and was ignored.")

    if body.kind == "papers":
        results = await _papers(body)
    elif body.kind == "news":
        results, missed = await _news(body)
        if missed:
            notes.append(missed)
    elif body.kind == "docs":
        results = await _tavily(body, body.sites or list(DOCS_SITES))
        if not results:
            where = "the sites given" if body.sites else "the default official documentation sites"
            notes.append(
                f"No result on {where}. The rest of the web was not searched; kind web does that."
            )
    else:
        results = await _tavily(body, body.sites)

    answer = {"kind": body.kind, "results": results}
    if notes:
        answer["note"] = " ".join(notes)
    return answer


@router.post("/web")
async def web_search(body: WebSearchRequest):
    """Search the web via Tavily. Returns titles, URLs, and pre-extracted content snippets."""
    api_key = _require_key()

    response = await get_client().post(
        f"{TAVILY_API}/search",
        json={
            "api_key": api_key,
            "query": body.query,
            "max_results": body.max_results,
            "search_depth": body.search_depth,
        },
        timeout=30.0,
    )

    if response.status_code != 200:
        raise HTTPException(502, f"Tavily API error: {_said(response)}")

    return response.json()


@router.post("/web/fetch")
async def fetch_url(body: FetchUrlRequest):
    """Fetch and extract the readable text content from a specific URL via Tavily."""
    return await extract(body.url)


async def _require_public(url: str) -> None:
    try:
        await page_opener.require_public(url)
    except page_opener.NotLookedUp:
        raise HTTPException(
            502, "The address could not be looked up, so the page was not read"
        ) from None
    except page_opener.NoSuchSite:
        raise HTTPException(400, "There is no such site") from None
    except page_opener.NotAllowed:
        raise HTTPException(400, "Only public http and https addresses can be read") from None


def _refusal(page: page_opener.Page) -> str | None:
    if page.state == "missing":
        return "the site says there is no such page"
    if page.state == "not_allowed":
        return "it leads to an address that is not opened from here"
    if page.state == "blocked" and not page.may_ask_reader:
        return "it asks for a sign-in, or its address could not be looked up"
    return None


async def read(url: str, most: int) -> dict:
    """One public page as it is now, or Tavily's stored copy when the site does not show it."""
    url = url.strip()
    await _require_public(url)
    try:
        page = await page_opener.open_page(url, want_picture=False, most=most + 1)
    except Exception as exc:
        logger.exception("A page could not be read")
        raise HTTPException(502, "The page could not be read") from exc
    if refusal := _refusal(page):
        raise HTTPException(502, f"Could not read the page: {refusal}")
    live = {
        "copy": "live",
        "text": page.words[:most],
        "truncated": len(page.words) > most or not page.whole,
    }
    if len(page.words) >= page_opener.THIN_WORDS or (page.words and not page.may_ask_reader):
        return live
    if not page.may_ask_reader:
        raise HTTPException(502, "Could not read the page: it has no readable text")
    try:
        text = await _stored(url)
    except HTTPException:
        if page.words:
            return live
        raise
    if len(text) <= len(page.words):
        return live
    return {"copy": "stored", "text": text[:most], "truncated": len(text) > most}


async def _stored(url: str) -> str:
    data = await extract(url)
    text = next((page.get("raw_content") for page in data["results"]), None)
    if text:
        return text
    failed = next(iter(data.get("failed_results") or []), {})
    reason = failed.get("error") or "it has no readable text"
    raise HTTPException(502, f"Could not read the page: {reason}")


async def extract(url: str) -> dict:
    """Tavily's reading of one public page; a page it could not read is in `failed_results`."""
    api_key = _require_key()
    url = url.strip()
    # Never send an address to Tavily before this: an internal one must stay here.
    await _require_public(url)
    return await _upstream(
        "Tavily", "POST", f"{TAVILY_API}/extract", json={"api_key": api_key, "urls": [url]}
    )
