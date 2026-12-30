"""Ask Sazed whether a phone message may buzz, and tell it what has stopped being true."""

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from app.config import settings
from app.http_client import get_client
from app.notices import REF_ID

logger = logging.getLogger(__name__)

_TIMEOUT = 3.0
_STATES = ("buzzed", "waiting", "held")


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
    question = {
        "kind": kind,
        "subjects": subjects,
        "level": level,
        "title": title,
        "message": message,
        "refs": refs,
        "url": url,
    }
    try:
        reply = await _post("/buzzes/decide", question)
        state, buzz_id = reply["state"], reply["id"]
        if state not in _STATES or not REF_ID.match(buzz_id):
            raise ValueError(f"unusable answer: state {state!r}, id {buzz_id!r}")
    except Exception:
        logger.warning("Sazed could not answer, sending anyway: %s", title, exc_info=True)
        return NO_ANSWER
    return Answer(state, buzz_id, reply.get("warn") is True)


async def clear(kinds: list[str], subject: str) -> bool:
    """Tell Sazed a subject is no longer true; False when it should be told again."""
    if not settings.sazed_url:
        return True
    try:
        await _post("/buzzes/clear", {"kinds": kinds, "subject": subject})
    except Exception:
        logger.warning("Sazed did not take the clear of %s", subject, exc_info=True)
        return False
    return True


async def unsent(buzz_id: str) -> None:
    """Take back a buzz that could not be sent, so asking again answers afresh."""
    try:
        await _post(f"/buzzes/{buzz_id}/unsent")
    except Exception:
        logger.warning("Sazed kept a buzz that never went out: %s", buzz_id, exc_info=True)
