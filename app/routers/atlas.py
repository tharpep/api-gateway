"""Atlas router: the public Atlas index as text for prompts, and search over it."""

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse
from mcp.server.fastmcp.exceptions import ToolError

from app import atlas_index
from app.http_client import get_client

router = APIRouter()


@router.get("/index", response_class=PlainTextResponse)
async def index() -> str:
    """Atlas's llms.txt: one line per tool, starter and reference."""
    try:
        return await atlas_index.load_text(get_client())
    except ToolError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


@router.get("/search")
async def search(
    query: str = "",
    tag: str | None = None,
    kind: atlas_index.Kind | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """The same page of entries the MCP atlas_search tool returns."""
    try:
        return await atlas_index.search(get_client(), query, tag, kind, limit, offset)
    except ToolError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
