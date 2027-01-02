"""Vault routes — notes and their images, through the vault service."""

import base64
import binascii
import json
import logging
from typing import Annotated, Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field, StrictBool

from app.config import settings
from app.http_client import get_client
from app.routers.vault_lists import (
    AnswerBody,
    ChangeBody,
    Day,
    KeepsBody,
    LinkFactsBody,
    ListBody,
    MaybeLists,
    NewListBody,
    NotePath,
    OffBody,
    PutBody,
    StartBody,
)

router = APIRouter()
logger = logging.getLogger(__name__)

_TIMEOUT = 20.0
_MEANING_TIMEOUT = 8.0
ATTACHMENT_PATH = (
    r"^(attachments/\d{4}-\d{2}/[A-Za-z0-9-]{8,64}-(10|[1-9])\.(webp|jpg|png)"
    r"|links/[0-9a-f]{20}\.webp)$"
)
# The notes service's THUMB_WIDTHS: the cover and the small thumbnail on a note card.
CARD_WIDTHS = (180, 1080)


class CaptureBody(BaseModel):
    content: str = Field(min_length=1, max_length=100000)
    source: str = Field(default="console", pattern=r"^[a-z][a-z0-9-]{0,49}$")
    capture_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{8,64}$")
    back_on: Day | None = None


class AttachBody(BaseModel):
    capture_id: str = Field(pattern=r"^[A-Za-z0-9-]{8,64}$")
    n: int = Field(ge=1, le=10)
    data: str = Field(min_length=1, max_length=7_000_000)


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
    image_text: str = Field(default="", max_length=4000)
    maybe_lists: MaybeLists | None = None


class MoveBody(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    topic: str = Field(min_length=1, max_length=40)


class UnfileBody(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    version: str = Field(min_length=1, max_length=64)


class MarkBody(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    pinned: StrictBool | None = None
    list: StrictBool | None = None
    back_on: Day | Literal[""] | None = None


NoteVersion = Annotated[str, Field(min_length=1, max_length=64)]


class MergeBody(BaseModel):
    paths: list[NotePath] = Field(min_length=2, max_length=200)
    versions: list[NoteVersion] = Field(min_length=2, max_length=200)
    title: str = Field(min_length=1, max_length=120)
    keep_originals: StrictBool = False


class LinkBody(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    state: Literal["ok", "missing", "blocked", "not_allowed"]
    title: str = Field(default="", max_length=300)
    line: str = Field(default="", max_length=500)
    words: str = Field(default="", max_length=20_000)
    picture: str | None = Field(default=None, max_length=7_000_000)


class UnmergeBody(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    version: str = Field(min_length=1, max_length=64)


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
    # Sent only when set, so an older notes service still answers.
    if body.back_on:
        args["back_on"] = body.back_on.isoformat()
    return await _call("capture", settings.vault_capture_key, args)


class NearNote(BaseModel):
    path: str
    line: str
    from_page: bool


class NearNotes(BaseModel):
    notes: list[NearNote]


async def _close_in_meaning(query: str, topic: str) -> list[dict[str, Any]] | None:
    """Ask the KB service for notes close in meaning; None when it cannot say."""
    if not settings.kb_service_url:
        return None
    try:
        r = await get_client().post(
            f"{settings.kb_service_url.rstrip('/')}/v1/kb/notes/search",
            json={"query": query, "topic": topic},
            headers={"X-API-Key": settings.kb_service_key} if settings.kb_service_key else {},
            timeout=_MEANING_TIMEOUT,
        )
        r.raise_for_status()
        return NearNotes.model_validate(r.json()).model_dump()["notes"]
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Notes search by meaning was skipped: %s", type(exc).__name__)
        return None


@router.get("/notes")
async def notes(
    folder: list[Literal["inbox", "notes", "claude"]] = Query(default=[]),
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    topic: str = Query(default="", max_length=40),
    pinned: bool = Query(default=False),
    back: bool = Query(default=False),
    full: bool = Query(default=False),
    meaning: bool = Query(default=False),
):
    """List notes, filtered by folder, text and marks; `meaning` also finds other wordings."""
    body: dict[str, Any] = {"folders": folder, "query": q, "limit": limit, "offset": offset}
    if topic:
        body["topic"] = topic
    if pinned:
        body["pinned"] = True
    if back:
        body["back"] = True
    if full:
        body["full"] = True
    if meaning and q.strip() and folder != ["claude"]:
        near = await _close_in_meaning(q.strip(), topic)
        if near is not None:
            try:
                return await _call("notes", settings.vault_api_key, body | {"near": near})
            except HTTPException as exc:
                if exc.status_code != 400:
                    raise
                logger.warning("The notes service refused notes close in meaning")
    return await _call("notes", settings.vault_api_key, body)


@router.get("/topics")
async def topics():
    """List the topics notes are filed under."""
    return await _call("topics", settings.vault_api_key, {})


@router.post("/file")
async def file_under(body: FileBody):
    """File a note under a topic, with the reason (Sazed's route)."""
    # Sent only when set, so an older notes service still answers.
    unset = {name for name in ("image_text", "maybe_lists") if not getattr(body, name)}
    args = body.model_dump(exclude=unset)
    key = settings.vault_sazed_key or settings.vault_api_key
    return await _call("file_under", key, args)


def _sazed_key() -> str:
    if not settings.vault_sazed_key:
        raise HTTPException(503, "Sazed's vault key not configured")
    return settings.vault_sazed_key


@router.post("/unfile")
async def unfile(body: UnfileBody):
    """Undo a note's filing, back to the inbox (Sazed's route)."""
    return await _call("unfile", _sazed_key(), body.model_dump())


@router.get("/lists")
async def lists():
    """Read every list with its items, open questions and links being read."""
    return await _call("lists", settings.vault_api_key, {})


@router.post("/lists", status_code=201)
async def list_new(body: NewListBody):
    """Start a list (the console's route)."""
    return await _call("list_new", settings.vault_capture_key, body.model_dump())


@router.post("/lists/change")
async def list_change(body: ChangeBody):
    """Apply changes to a list, all or none (the console's route)."""
    return await _call(
        "list_change",
        settings.vault_capture_key,
        body.model_dump(mode="json", exclude_unset=True),
    )


@router.post("/lists/answer")
async def list_answer(body: AnswerBody):
    """Answer which list a saved link goes on, or none (the console's route)."""
    return await _call("list_answer", settings.vault_capture_key, body.model_dump())


@router.post("/lists/put")
async def list_put(body: PutBody):
    """Put an inbox link on a list, with the reason (Sazed's route)."""
    return await _call("list_put", _sazed_key(), body.model_dump())


@router.post("/lists/off")
async def list_off(body: OffBody):
    """Take the last landed link off its list, back to the inbox (Sazed's route)."""
    return await _call("list_off", _sazed_key(), body.model_dump())


@router.post("/lists/start")
async def list_start(body: StartBody):
    """Start a list from saved links of one kind, with the reason (Sazed's route)."""
    return await _call("list_start", _sazed_key(), body.model_dump())


@router.post("/lists/stop")
async def list_stop(body: ListBody):
    """Take back a list Sazed started; its links are notes again (Sazed's route)."""
    return await _call("list_stop", _sazed_key(), body.model_dump())


@router.post("/lists/undo")
async def list_undo(body: ListBody):
    """Take back a list Sazed started; its links are notes again (the console's route)."""
    return await _call("list_undo", settings.vault_capture_key, body.model_dump())


@router.post("/lists/keeps")
async def list_keeps(body: KeepsBody):
    """Fill in what a list is missing: its words, facts and steps (Sazed's route)."""
    return await _call("list_keeps", _sazed_key(), body.model_dump(exclude_unset=True))


@router.get("/links/due")
async def links_due(limit: int = Query(default=5, ge=1, le=50)):
    """List the saved links that need opening, never-opened ones first."""
    return await _call("links_due", settings.vault_api_key, {"limit": limit})


@router.post("/links")
async def put_link(body: LinkBody):
    """Keep what opening a saved link found (Sazed's route)."""
    key = settings.vault_sazed_key or settings.vault_api_key
    return await _call("put_link", key, body.model_dump(exclude_none=True))


@router.post("/links/facts")
async def put_facts(body: LinkFactsBody):
    """Keep the facts read on a saved link's page (Sazed's route)."""
    key = settings.vault_sazed_key or settings.vault_api_key
    return await _call("put_facts", key, body.model_dump())


@router.post("/move")
async def move_to(body: MoveBody):
    """Move a note to a topic (the console's route, for the human)."""
    return await _call("move_to", settings.vault_capture_key, body.model_dump())


@router.post("/mark")
async def mark(body: MarkBody):
    """Pin a note, mark it as a list or set when it comes back (the console's route)."""
    return await _call(
        "mark",
        settings.vault_capture_key,
        body.model_dump(mode="json", exclude_none=True),
    )


@router.post("/merge")
async def merge(body: MergeBody):
    """Merge notes into one, archiving the originals unless kept (the console's route)."""
    return await _call("merge", settings.vault_capture_key, body.model_dump())


@router.post("/unmerge")
async def unmerge(body: UnmergeBody):
    """Undo a merge while the merged note is unchanged (the console's route)."""
    return await _call("unmerge", settings.vault_capture_key, body.model_dump())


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


@router.post("/attachments", status_code=201)
async def attach(body: AttachBody):
    """Store one capture image (base64); a repeated capture_id and n returns the first file."""
    return await _call("attach", settings.vault_capture_key, body.model_dump())


@router.get("/attachment")
async def attachment(
    path: str = Query(pattern=ATTACHMENT_PATH),
    w: int | None = None,
):
    """Return one stored image's bytes, or a card-width WebP copy when w is set."""
    if w is not None and w not in CARD_WIDTHS:
        raise HTTPException(422, f"w must be one of {CARD_WIDTHS}")
    args: dict[str, Any] = {"path": path}
    # Sent only when set, so an older notes service still answers full-size reads.
    if w is not None:
        args["width"] = w
    try:
        found = await _call("attachment", settings.vault_api_key, args)
    except HTTPException as exc:
        if exc.status_code == 403 and str(exc.detail).startswith("no image at"):
            return Response(status_code=404, headers={"Cache-Control": "no-store"})
        raise
    try:
        data = base64.b64decode(found["data"], validate=True)
        media_type = found["type"]
    except (KeyError, TypeError, binascii.Error):
        raise HTTPException(502, "Notes service returned an unreadable image")
    # A stored file never changes (its name is its capture id and place), so it caches forever;
    # nosniff keeps a browser from reading it as anything but the type the service checked.
    return Response(
        content=data,
        media_type=media_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=31536000, immutable",
        },
    )
