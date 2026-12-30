"""Ask Sazed whether a phone message may buzz, and tell it what has stopped being true."""

import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import settings
from app.http_client import get_client
from app.notices import REF_ID, checked_refs

logger = logging.getLogger(__name__)

_TIMEOUT = 3.0
_STATES = ("buzzed", "waiting", "held")
_untaken: set[str] = set()


@dataclass(frozen=True)
class Answer:
    """What Sazed said about one message; `state` is None when it could not say."""

    state: str | None = None
    id: str | None = None
    warn: bool = False


NO_ANSWER = Answer()


async def _post(path: str, body: dict | None = None) -> Any:
    async with asyncio.timeout(_TIMEOUT):
        response = await get_client().post(
            settings.sazed_url.rstrip("/") + path,
            json=body,
            headers={"X-API-Key": settings.sazed_api_key},
            timeout=_TIMEOUT,
        )
    response.raise_for_status()
    return response.json()


def _read(reply: Any) -> Answer:
    state, buzz_id = reply["state"], reply["id"]
    if state not in _STATES or not REF_ID.match(buzz_id):
        raise ValueError(f"unusable answer: state {state!r}, id {buzz_id!r}")
    return Answer(state, buzz_id, reply.get("warn") is True)


async def ask(
    kind: str,
    subjects: list[str],
    level: int | None,
    title: str,
    message: str,
    refs: dict[str, Any],
    url: str | None,
) -> Answer:
    """Have Sazed record the message and say whether it buzzes now, waits or is held."""
    if not settings.sazed_url:
        logger.info("Sent without asking, SAZED_URL is not set: %s", title)
        return NO_ANSWER
    buzz_id = str(uuid.uuid4())
    question = {
        "id": buzz_id,
        "kind": kind,
        "subjects": subjects,
        "level": level,
        "title": title,
        "message": message,
        "refs": checked_refs(refs),
        "url": url,
    }
    try:
        return _read(await _post("/buzzes/decide", question))
    except asyncio.CancelledError:
        await unsent(buzz_id)
        raise
    except Exception:
        logger.warning("Sazed could not answer, sending anyway: %s", title, exc_info=True)
        return Answer(id=buzz_id)


async def clear(kinds: list[str], subject: str) -> bool:
    """Tell Sazed a subject is no longer true; False when it should be told again."""
    if not settings.sazed_url:
        return True
    try:
        await _post("/buzzes/clear", {"kinds": kinds, "subject": subject})
    except Exception as e:
        logger.warning("Sazed did not take the clear of %s: %r", subject, e)
        return False
    return True


async def unsent(buzz_id: str) -> bool:
    """Hand back a buzz that did not go out; True when Sazed will now send it itself."""
    if not settings.sazed_url:
        return False
    _untaken.add(buzz_id)
    waiting = False
    try:
        waiting = (await _post(f"/buzzes/{buzz_id}/unsent"))["waiting"] is True
    except Exception as e:
        if not (isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404):
            logger.warning("Sazed did not take back buzz %s: %r", buzz_id, e)
            return False
    _untaken.discard(buzz_id)
    return waiting


async def retry_unsent() -> None:
    """Try again every take-back Sazed has not taken, all at once."""
    await asyncio.gather(*(unsent(buzz_id) for buzz_id in list(_untaken)))
