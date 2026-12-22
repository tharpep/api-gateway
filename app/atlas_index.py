"""Fetch and search Atlas's public index: index.json for search, llms.txt for prompts."""

import asyncio
import time
from typing import Any, Literal

import httpx
from mcp.server.fastmcp.exceptions import ToolError

ATLAS_INDEX_URL = "https://raw.githubusercontent.com/tharpep/atlas/main/index.json"
ATLAS_TEXT_URL = "https://raw.githubusercontent.com/tharpep/atlas/main/llms.txt"
ATLAS_BLOB = "https://github.com/tharpep/atlas/blob/main/"
CACHE_SECONDS = 300
MAX_LIMIT = 50
Kind = Literal["catalog", "reference", "learning"]

_cache: tuple[float, list[dict]] | None = None
_text_cache: tuple[float, str] | None = None
_fetch_lock = asyncio.Lock()
_text_lock = asyncio.Lock()


def _fresh() -> list[dict] | None:
    if _cache is not None and time.monotonic() - _cache[0] < CACHE_SECONDS:
        return _cache[1]
    return None


def _validated(payload: Any) -> list[dict]:
    entries = payload["entries"] if isinstance(payload, dict) else None
    if not isinstance(entries, list) or not all(
        isinstance(e, dict) and isinstance(e.get("path"), str) for e in entries
    ):
        raise ValueError("entries must be a list of objects with a string path")
    return entries


async def load_index(client: httpx.AsyncClient) -> list[dict]:
    """Return the index entries, cached in-process for 300 seconds."""
    global _cache
    if (cached := _fresh()) is not None:
        return cached
    async with _fetch_lock:
        if (cached := _fresh()) is not None:
            return cached
        try:
            resp = await client.get(ATLAS_INDEX_URL, timeout=10.0)
            resp.raise_for_status()
            entries = _validated(resp.json())
        except httpx.HTTPError as e:
            raise ToolError(f"Atlas index unreachable: {e}") from e
        except (ValueError, KeyError) as e:
            raise ToolError(f"Atlas index is not valid: {e}") from e
        _cache = (time.monotonic(), entries)
        return entries


async def load_text(client: httpx.AsyncClient) -> str:
    """Return llms.txt, cached in-process for 300 seconds."""
    global _text_cache
    if _text_cache is not None and time.monotonic() - _text_cache[0] < CACHE_SECONDS:
        return _text_cache[1]
    async with _text_lock:
        if _text_cache is not None and time.monotonic() - _text_cache[0] < CACHE_SECONDS:
            return _text_cache[1]
        try:
            resp = await client.get(ATLAS_TEXT_URL, timeout=10.0)
            resp.raise_for_status()
        except httpx.HTTPError as e:
            raise ToolError(f"Atlas index unreachable: {e}") from e
        if not resp.text.startswith("# Atlas"):
            raise ToolError("Atlas index is not valid: llms.txt has no Atlas heading")
        _text_cache = (time.monotonic(), resp.text)
        return resp.text


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _tags(entry: dict) -> list[str]:
    tags = entry.get("tags")
    return [t for t in tags if isinstance(t, str)] if isinstance(tags, list) else []


def _haystack(entry: dict) -> str:
    parts = [_text(entry.get(k)) for k in ("id", "title", "summary")]
    return " ".join([*parts, *_tags(entry)]).lower()


def matching(
    entries: list[dict], query: str = "", tag: str | None = None, kind: str | None = None
) -> list[dict[str, Any]]:
    """Every entry matching all query words, the tag and the kind, in index order, with a url."""
    words = query.lower().split()
    wanted_tag = tag.lower() if tag else None
    hits = []
    for entry in entries:
        if kind and entry.get("kind") != kind:
            continue
        if wanted_tag and wanted_tag not in (t.lower() for t in _tags(entry)):
            continue
        text = _haystack(entry)
        if all(w in text for w in words):
            hits.append({**entry, "tags": _tags(entry), "url": ATLAS_BLOB + entry["path"]})
    return hits


def clamp_limit(limit: int) -> int:
    """Keep a result limit between 1 and 50."""
    return max(1, min(limit, MAX_LIMIT))


async def search(
    client: httpx.AsyncClient,
    query: str = "",
    tag: str | None = None,
    kind: Kind | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """One page of matching entries, with the total number of matches."""
    hits = matching(await load_index(client), query, tag, kind)
    start = max(0, offset)
    return {"entries": hits[start : start + clamp_limit(limit)], "total": len(hits)}
