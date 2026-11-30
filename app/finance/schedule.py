"""Due dates of recurring charges and the month's money line, as pure functions."""

from calendar import monthrange
from collections.abc import Iterable
from datetime import date, timedelta

from app.finance.types import Charge

_STEP_DAYS = {"weekly": 7, "biweekly": 14}


def _clamped(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, monthrange(year, month)[1]))


def _monthly(day: int, start: date, end: date) -> list[date]:
    out: list[date] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        due = _clamped(year, month, day)
        if start <= due <= end:
            out.append(due)
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return out


def _annual(anchor: date, start: date, end: date) -> list[date]:
    dues = (_clamped(y, anchor.month, anchor.day) for y in range(start.year, end.year + 1))
    return [due for due in dues if start <= due <= end]


def _stepped(anchor: date, step: int, start: date, end: date) -> list[date]:
    first = start + timedelta(days=(anchor - start).days % step)
    return [first + timedelta(days=n) for n in range(0, (end - first).days + 1, step)]


def occurrences(charge: Charge, start: date, end: date) -> list[date]:
    if end < start:
        return []
    anchor = charge.next_date
    if charge.cadence == "monthly":
        day = charge.billing_day or (anchor.day if anchor else None)
        return _monthly(day, start, end) if day else []
    if anchor is None:
        return []
    if charge.cadence == "annual":
        return _annual(anchor, start, end)
    if charge.cadence in _STEP_DAYS:
        return _stepped(anchor, _STEP_DAYS[charge.cadence], start, end)
    return []


def to_monthly(amount: float | None, cadence: str) -> float:
    if amount is None:
        return 0.0
    if cadence == "annual":
        return amount / 12
    if cadence == "weekly":
        return amount * 52 / 12
    if cadence == "biweekly":
        return amount * 26 / 12
    return amount


def month_bounds(today: date) -> tuple[date, date]:
    return today.replace(day=1), today.replace(day=monthrange(today.year, today.month)[1])


def month_flow(
    money_in: Iterable[tuple[date, float]],
    expected_monthly_in: float,
    dues: Iterable[tuple[date, float | None]],
    today: date,
) -> dict:
    first, last = month_bounds(today)
    received = sum(amount for when, amount in money_in if first <= when <= last)
    amounts = [amount for when, amount in dues if first <= when <= last]
    known = [amount for amount in amounts if amount is not None]
    return {
        "month": f"{today.year:04d}-{today.month:02d}",
        "money_in": round(received, 2),
        "expected_in": round(expected_monthly_in, 2),
        "money_out": round(sum(known), 2),
        "unknown_out": len(amounts) - len(known),
    }
