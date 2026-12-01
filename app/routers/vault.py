"""Vault routes — capture, list, read, rewrite and discard notes through the vault service."""

import json
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, StrictBool

from app.config import settings
from app.http_client import get_client

router = APIRouter()

_TIMEOUT = 20.0


class CaptureBody(BaseModel):
    content: str = Field(min_length=1, max_length=100000)
    source: str = Field(default="console", pattern=r"^[a-z][a-z0-9-]{0,49}$")
    capture_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{8,64}$")


class RewriteBody(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    content: str = Field(min_length=1, max_length=100000)
    version: str = Field(min_length=1, max_length=64)


class FileBody(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    topic: str = Field(min_length=1, max_length=40)
    reason: str = Field(min_length=1, max_length=300)
    kind: str = Field(default="", max_length=20)
    filer: str = Field(default="", max_length=20)


class MoveBody(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    topic: str = Field(min_length=1, max_length=40)


class MarkBody(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    pinned: StrictBool | None = None
    list: StrictBool | None = None


def _detail(response: httpx.Response, field: str) -> str:
    try:
        text = response.json()[field]
    except (ValueError, KeyError, TypeError):
        return f"vault service answered {response.status_code}"
    return text if isinstance(text, str) else json.dumps(text)


async def _call(verb: str, key: str, body: dict[str, Any]) -> Any:
    if not settings.vault_url:
        raise HTTPException(503, "Notes service not configured (VAULT_URL not set)")
    if not key:
        raise HTTPException(503, "Notes key not configured")
    try:
        r = await get_client().post(
            f"{settings.vault_url.rstrip('/')}/v1/{verb}",
            json=body,
            headers={"X-Vault-Key": key},
            timeout=_TIMEOUT,
        )
    except httpx.ConnectError:
        raise HTTPException(503, "Notes service unreachable")
    except httpx.TimeoutException:
        raise HTTPException(504, "Notes service timed out")
    if r.status_code == 403:
        raise HTTPException(403, _detail(r, "refused"))
    if r.status_code == 409:
        raise HTTPException(409, _detail(r, "conflict"))
    if r.status_code == 400:
        raise HTTPException(400, _detail(r, "error"))
    if r.status_code != 200:
        raise HTTPException(502, f"Notes service answered {r.status_code}")
    try:
        return json.loads(r.json()["result"])
    except (ValueError, KeyError, TypeError):
        raise HTTPException(502, "Notes service returned an unreadable result")


@router.post("/capture", status_code=201)
async def capture(body: CaptureBody):
    """Capture a note into the vault inbox; a repeated capture_id returns the first note."""
    args: dict[str, Any] = {"content": body.content, "source": body.source}
    if body.capture_id:
        args["capture_id"] = body.capture_id
    return await _call("capture", settings.vault_capture_key, args)


@router.get("/notes")
async def notes(
    folder: list[Literal["inbox", "notes", "claude"]] = Query(default=[]),
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    topic: str = Query(default="", max_length=40),
    pinned: bool = Query(default=False),
):
    """List notes, filtered by folder, text, topic and pin."""
    body: dict[str, Any] = {"folders": folder, "query": q, "limit": limit, "offset": offset}
    if topic:
        body["topic"] = topic
    if pinned:
        body["pinned"] = True
    return await _call("notes", settings.vault_api_key, body)


@router.get("/topics")
async def topics():
    """List the topics notes are filed under."""
    return await _call("topics", settings.vault_api_key, {})


@router.post("/file")
async def file_under(body: FileBody):
    """File a note under a topic, with the reason (Sazed's route)."""
    return await _call("file_under", settings.vault_api_key, body.model_dump())


@router.post("/move")
async def move_to(body: MoveBody):
    """Move a note to a topic (the console's route, for the human)."""
    return await _call("move_to", settings.vault_capture_key, body.model_dump())


@router.post("/mark")
async def mark(body: MarkBody):
    """Pin a note or mark it for a list (the console's route, for the human)."""
    return await _call(
        "mark",
        settings.vault_capture_key,
        body.model_dump(exclude_none=True),
    )


@router.get("/note")
async def note(path: str = Query(min_length=1, max_length=300)):
    """Read one note with its version."""
    return await _call("note", settings.vault_api_key, {"path": path})


@router.put("/note")
async def rewrite(body: RewriteBody):
    """Replace a note's content if its version still matches."""
    return await _call(
        "rewrite",
        settings.vault_capture_key,
        {"path": body.path, "content": body.content, "version": body.version},
    )


@router.delete("/note")
async def discard(path: str = Query(min_length=1, max_length=300)):
    """Discard a note."""
    return await _call("discard", settings.vault_capture_key, {"path": path})
