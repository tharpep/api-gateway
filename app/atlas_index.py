"""Fetch and search Atlas's public index.json."""

import time
from typing import Any

import httpx
from mcp.server.fastmcp.exceptions import ToolError

ATLAS_INDEX_URL = "https://raw.githubusercontent.com/tharpep/atlas/main/index.json"
ATLAS_BLOB = "https://github.com/tharpep/atlas/blob/main/"
CACHE_SECONDS = 300
MAX_LIMIT = 50

_cache: tuple[float, list[dict]] | None = None


async def load_index(client: httpx.AsyncClient) -> list[dict]:
    """Return the index entries, cached in-process for 300 seconds."""
    global _cache
    now = time.monotonic()
    if _cache is not None and now - _cache[0] < CACHE_SECONDS:
        return _cache[1]
    try:
        resp = await client.get(ATLAS_INDEX_URL, timeout=10.0)
        resp.raise_for_status()
        entries = resp.json()["entries"]
    except httpx.HTTPError as e:
        raise ToolError(f"Atlas index unreachable: {e}") from e
    except (ValueError, KeyError, TypeError) as e:
        raise ToolError(f"Atlas index is not valid: {e}") from e
    _cache = (now, entries)
    return entries


def _haystack(entry: dict) -> str:
    parts = [entry.get("id", ""), entry.get("title", ""), entry.get("summary", ""), *_tags(entry)]
    return " ".join(parts).lower()


def _tags(entry: dict) -> list[str]:
    return entry.get("tags") or []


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


def search(
    entries: list[dict],
    query: str = "",
    tag: str | None = None,
    kind: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """The first `limit` matching entries, clamped to 1..50."""
    return matching(entries, query, tag, kind)[: clamp_limit(limit)]
