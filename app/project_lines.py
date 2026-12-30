"""A project's landed, half done and next from Sazed, as the short lines an agent reads."""

from datetime import date
from typing import Any

_DO = {
    "merge": "merge",
    "answer": "answer",
    "fix": "fix",
    "resume": "pick up",
    "hand": "by hand, only Pryce can",
    "start": "start",
    "plan": "read the plan for",
    "ask": "ask for a plan for",
    "close": "close",
    "close_step": "close the step",
    "split": "split into cards",
    "unpark": "bring back or drop",
    "wait": "nothing",
    "finish": "mark as finished",
}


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
        return f"{line['text']}, a step with no date"
    return f"{line['text']}{_more(line['count'])}, {_span(line['from'], line['to'])}"


def _half(line: dict[str, Any] | None) -> str:
    if not line:
        return "nothing"
    if line["state"] == "moving":
        state = f"{line['moving']} moving"
    elif line["state"] == "yours":
        state = "also waiting for Pryce"
    else:
        state = f"stopped since {_day(line['since'])}" if line.get("since") else "stopped"
    return f"{line['text']}{_more(line['count'])}, {state}"


def _next(line: dict[str, Any]) -> str:
    act = line["act"]
    since = line.get("since")
    if act in ("wait", "finish"):
        return f"{_DO[act]}: {line['text']}"
    if act == "split" and not line.get("workstream_id"):
        return f"add its first steps: {line['text']}"
    out = f"{_DO.get(act, act)}: {line['text']}"
    if since:
        out += f", {'waiting' if act in ('merge', 'answer') else 'stopped'} since {_day(since)}"
    return f"{out} ({line['card_id']})" if line.get("card_id") else out


def as_text(lines: dict[str, Any] | None) -> dict[str, str] | None:
    """None when Sazed sent no lines."""
    if not lines:
        return None
    return {
        "landed": _landed(lines.get("landed")),
        "half": _half(lines.get("half")),
        "next": _next(lines["next"]),
    }
