"""Fetch and search Atlas's public index.json."""

import asyncio
import time
from typing import Any

import httpx
from mcp.server.fastmcp.exceptions import ToolError

ATLAS_INDEX_URL = "https://raw.githubusercontent.com/tharpep/atlas/main/index.json"
ATLAS_BLOB = "https://github.com/tharpep/atlas/blob/main/"
CACHE_SECONDS = 300
MAX_LIMIT = 50

_cache: tuple[float, list[dict]] | None = None
_fetch_lock = asyncio.Lock()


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
