"""A project's landed, half done and next from Sazed, as the short lines an agent reads."""

from datetime import date
from typing import Any

_DO = {
    "merge": "waits for Pryce to merge",
    "answer": "waits for Pryce to answer",
    "fix": "fix",
    "resume": "pick up",
    "start": "start",
    "plan": "a plan waits for Pryce's yes",
    "ask": "needs a plan",
    "close": "check it shipped, then close",
    "close_step": "every card is done, close the step",
    "split": "split into cards",
}
_PRYCES_WAIT = ("merge", "answer")
_PRYCES_CALL = (*_PRYCES_WAIT, "finish", "unpark")
_HAND_STEPS_ON_THE_PAGE = "Things only you can do"
_HAND_STEPS = "hand steps only Pryce can do"


def _text(line: dict[str, Any]) -> str:
    return _HAND_STEPS if line["text"] == _HAND_STEPS_ON_THE_PAGE else line["text"]


def _day(iso: str, month: bool = True) -> str:
    day = date.fromisoformat(iso[:10])
    return f"{day.day} {day:%b}" if month else str(day.day)


def _span(first: str, last: str) -> str:
    if first[:10] == last[:10]:
        return _day(last)
    return f"{_day(first, month=first[:7] != last[:7])} to {_day(last)}"


def _more(count: int) -> str:
    return f", and {count - 1} more" if count > 1 else ""


def _landed(line: dict[str, Any] | None) -> str:
    if not line:
        return "nothing yet"
    if not line.get("to"):
        return f"{_text(line)}, a step with no date"
    return f"{_text(line)}{_more(line['count'])}, {_span(line['from'], line['to'])}"


def _half(line: dict[str, Any] | None) -> str:
    if not line:
        return "nothing"
    if line["state"] == "moving":
        state = f"{line['moving']} moving"
    elif line["state"] == "yours":
        state = "also waiting for Pryce"
    else:
        state = f"stopped since {_day(line['since'])}" if line.get("since") else "stopped"
    return f"{_text(line)}{_more(line['count'])}, {state}"


def _next(line: dict[str, Any]) -> str:
    act, text = line["act"], _text(line)
    if act == "wait":
        return "nothing, it is moving"
    if act == "finish":
        return "nothing left; finishing the project is Pryce's call"
    if act == "unpark":
        out = f"{text}; bringing them back or dropping them is Pryce's call"
    elif act == "hand":
        out = _HAND_STEPS
    elif act == "split" and not line.get("workstream_id"):
        out = "add its first steps"
    else:
        out = f"{_DO.get(act, act)}: {text}"
    if since := line.get("since"):
        out += f", {'' if act in _PRYCES_WAIT else 'stopped '}since {_day(since)}"
    if line.get("card_id"):
        return f"{out} ({line['card_id']})"
    return f"{out} (step {line['workstream_id']})" if line.get("workstream_id") else out


def as_text(project: dict[str, Any]) -> dict[str, str] | None:
    """None when Sazed sent no lines; a finished or dropped project has nothing next."""
    lines = project.get("lines")
    if not lines:
        return None
    out = {"landed": _landed(lines.get("landed")), "half": _half(lines.get("half"))}
    state = project.get("state", "active")
    if state in ("active", "paused") and lines.get("next"):
        out["next"] = _next(lines["next"])
        if lines.get("group") == "rest":
            resting = "paused" if state == "paused" else "parked"
            first = "" if lines["next"]["act"] in _PRYCES_CALL else "first when it resumes: "
            out["next"] = f"{resting}; {first}{out['next']}"
    return out
