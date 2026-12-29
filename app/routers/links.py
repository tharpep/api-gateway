"""Says what a web address is, for links saved in notes."""

import base64
import logging
import re
from dataclasses import asdict
from typing import Annotated, Any
from urllib.parse import urldefrag

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app import page_opener
from app.config import settings
from app.page_opener import Page
from app.routers import search

router = APIRouter()
logger = logging.getLogger(__name__)

READER_CHARS = 5 * page_opener.WORDS_CHARS
_MD_IMAGE = re.compile(r"!\[[^\]]{0,300}\]\([^)]{0,2000}\)")
_MD_LINK = re.compile(r"\[([^\]]{0,300})\]\([^)]{0,2000}\)")
_MD_MARKS = re.compile(r"^[ \t]*(#{1,6}[ \t]+|>[ \t]+)|\*\*|__|`", re.MULTILINE)


Address = Annotated[str, Field(min_length=8, max_length=2000, pattern=r"^(?i:https?)://\S+$")]


class OpenBody(BaseModel):
    url: Address
    picture: bool = True


class CheckBody(BaseModel):
    urls: list[Address] = Field(max_length=200)


async def _ask_reader(url: str) -> Page | None:
    """The page as the search service's reader sees it, for one that blocks robots."""
    if not settings.tavily_api_key:
        return None
    try:
        body = await search.extract(urldefrag(url).url)
        found = (body.get("results") or [{}])[0]
    except Exception:
        logger.info("The page reader failed", exc_info=True)
        return None
    title = page_opener.tidy_title(found.get("title") or "", url)
    text = _MD_LINK.sub(r"\1", _MD_IMAGE.sub("", (found.get("raw_content") or "")[:READER_CHARS]))
    words = page_opener.tidy_words(_MD_MARKS.sub("", text))
    if not title or page_opener.names_sign_in(title, words):
        return None
    if page_opener.looks_blocked(title, "", words, url):
        return None
    return Page("ok", title=title, words=words)


@router.post("/open")
async def open_link(body: OpenBody) -> dict[str, Any]:
    """Open an address: `state` is ok, missing, blocked or not_allowed; only ok says more."""
    try:
        page = await page_opener.open_page(body.url, body.picture)
    except Exception as exc:
        logger.exception("A page could not be read")
        raise HTTPException(502, "The page could not be read") from exc
    if page.state == "blocked" and page.may_ask_reader:
        page = await _ask_reader(body.url) or page
    return {
        "state": page.state,
        "title": page.title,
        "line": page.line,
        "words": page.words,
        "picture": base64.b64encode(page.picture).decode() if page.picture else None,
    }


@router.post("/check")
async def check_links(body: CheckBody) -> dict[str, Any]:
    """Say which of these addresses are `missing`, and where a Google redirect address leads."""
    checks = await page_opener.check_addresses(body.urls)
    return {"links": [{"url": url, **asdict(check)} for url, check in checks.items()]}
