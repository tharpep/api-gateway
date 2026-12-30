"""Finance routes: accounts, balance snapshots, recurring charges, dues, income, money in."""

from collections.abc import Awaitable, Iterable
from datetime import date, timedelta
from typing import Annotated, Any, TypeVar
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.db import row
from app.finance import store
from app.finance.figures import (
    age_days,
    current_figure,
    is_stale,
    net_worth,
    net_worth_series,
)
from app.finance.schedule import month_bounds, month_flow, to_monthly
from app.finance.types import (
    ACCOUNT_GROUPS,
    AccountGroup,
    AccountRef,
    Cadence,
    ChargeKind,
    DueKind,
    Snapshot,
    SourceKind,
)

router = APIRouter()

T = TypeVar("T")

Day = Annotated[int, Field(ge=1, le=31)]
Days = Annotated[int, Query(ge=1, le=365)]

_ACCOUNT_VIEW_COLUMNS = (
    "id",
    "name",
    "ending",
    "institution",
    "owed",
    "credit_limit",
    "statement_close_day",
    "statement_due_day",
    "feed_cadence_days",
    "feed_note",
    "active",
)
_DUE_VIEW_COLUMNS = (
    "id",
    "charge_id",
    "account_id",
    "name",
    "kind",
    "due_date",
    "amount",
    "approx",
    "statement_balance",
    "minimum_due",
    "scheduled_amount",
    "scheduled_on",
    "autopay",
    "source_kind",
)


def _today() -> date:
    return date.today()


async def _guard(call: Awaitable[T]) -> T:
    try:
        return await call
    except store.Duplicate:
        raise HTTPException(status_code=409, detail="already recorded") from None
    except store.BadReference:
        raise HTTPException(status_code=422, detail="unknown account_id") from None


# ── Models ─────────────────────────────────────────────────────────────────


class AccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    group: AccountGroup
    ending: str | None = Field(default=None, max_length=8)
    institution: str | None = Field(default=None, max_length=100)
    owed: bool | None = None
    credit_limit: float | None = Field(default=None, ge=0)
    statement_close_day: Day | None = None
    statement_due_day: Day | None = None
    feed_cadence_days: int | None = Field(default=None, ge=1)
    feed_note: str | None = Field(default=None, max_length=500)


class AccountUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    group: AccountGroup | None = None
    ending: str | None = Field(default=None, max_length=8)
    institution: str | None = Field(default=None, max_length=100)
    owed: bool | None = None
    credit_limit: float | None = Field(default=None, ge=0)
    statement_close_day: Day | None = None
    statement_due_day: Day | None = None
    feed_cadence_days: int | None = Field(default=None, ge=1)
    feed_note: str | None = Field(default=None, max_length=500)
    active: bool | None = None


class SnapshotIn(BaseModel):
    value: float
    as_of: date | None = None
    source_kind: SourceKind = "entry"
    source_ref: str | None = Field(default=None, max_length=200)
    note: str | None = Field(default=None, max_length=500)
    confidence: str | None = Field(default=None, max_length=50)
    entered_by: str = Field(default="pryce", min_length=1, max_length=50)


class CorrectionIn(BaseModel):
    value: float
    as_of: date | None = None
    note: str | None = Field(default=None, max_length=500)


class ChargeIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    amount: float | None = Field(default=None, ge=0)
    approx: bool = False
    cadence: Cadence = "monthly"
    billing_day: Day | None = None
    next_date: date | None = None
    category: str = Field(default="other", min_length=1, max_length=50)
    kind: ChargeKind = "subscription"
    account_id: UUID | None = None
    autopay: bool = False
    notes: str | None = None


class ChargeUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    amount: float | None = Field(default=None, ge=0)
    approx: bool | None = None
    cadence: Cadence | None = None
    billing_day: Day | None = None
    next_date: date | None = None
    category: str | None = Field(default=None, min_length=1, max_length=50)
    kind: ChargeKind | None = None
    account_id: UUID | None = None
    autopay: bool | None = None
    notes: str | None = None
    active: bool | None = None


class DueIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    due_date: date
    kind: DueKind = "statement"
    amount: float | None = None
    approx: bool = False
    account_id: UUID | None = None
    statement_balance: float | None = None
    minimum_due: float | None = None
    scheduled_amount: float | None = None
    scheduled_on: date | None = None
    autopay: bool = False
    source_kind: str = Field(default="entry", min_length=1, max_length=50)
    source_ref: str | None = Field(default=None, max_length=200)


class DueUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    due_date: date | None = None
    kind: DueKind | None = None
    amount: float | None = None
    approx: bool | None = None
    account_id: UUID | None = None
    statement_balance: float | None = None
    minimum_due: float | None = None
    scheduled_amount: float | None = None
    scheduled_on: date | None = None
    autopay: bool | None = None
    source_kind: str | None = Field(default=None, min_length=1, max_length=50)
    source_ref: str | None = Field(default=None, max_length=200)


class IncomeIn(BaseModel):
    source: str
    amount: float
    frequency: str = "monthly"


class IncomeUpdate(BaseModel):
    source: str | None = None
    amount: float | None = None
    frequency: str | None = None
    active: bool | None = None


class MoneyInIn(BaseModel):
    amount: float = Field(gt=0)
    label: str = Field(min_length=1, max_length=100)
    received_on: date | None = None
    account_id: UUID | None = None
    note: str | None = None
    source_kind: str = Field(default="entry", min_length=1, max_length=50)
    source_ref: str | None = Field(default=None, max_length=200)


# ── Views ──────────────────────────────────────────────────────────────────


HISTORY_POINTS = 12


def _snapshot(rec: dict) -> Snapshot:
    return Snapshot(
        id=str(rec["id"]),
        account_id=str(rec["account_id"]),
        value=float(rec["value"]),
        as_of=rec["as_of"],
        source_kind=rec["source_kind"],
        created_at=rec["created_at"],
        rejected=rec["rejected_at"] is not None,
    )


def _ref(account: dict) -> AccountRef:
    return AccountRef(
        id=str(account["id"]),
        name=account["name"],
        owed=account["owed"],
        feed_cadence_days=account["feed_cadence_days"],
    )


def _history(snapshots: list[Snapshot]) -> list[dict]:
    days = sorted({s.as_of for s in snapshots if not s.rejected})[-HISTORY_POINTS:]
    points = []
    for day in days:
        figure = current_figure(snapshots, day)
        if figure is not None:
            points.append({"date": day.isoformat(), "value": figure.value})
    return points


def _account_view(account: dict, snapshot_rows: list[dict], today: date) -> dict:
    snapshots = [_snapshot(r) for r in snapshot_rows]
    figure = current_figure(snapshots, today)
    shown = None
    if figure is not None:
        entered_by = next(r["entered_by"] for r in snapshot_rows if str(r["id"]) == figure.id)
        shown = {
            "snapshot_id": figure.id,
            "value": figure.value,
            "as_of": figure.as_of,
            "source_kind": figure.source_kind,
            "entered_by": entered_by,
            "age_days": age_days(figure, today),
        }
    return row(
        {
            **{k: account[k] for k in _ACCOUNT_VIEW_COLUMNS},
            "group": account["account_group"],
            "figure": row(shown) if shown else None,
            "stale": is_stale(_ref(account), figure, today),
            "history": _history(snapshots),
        }
    )


def _account_views(accounts: Iterable[dict], snapshot_rows: list[dict], today: date) -> list[dict]:
    by_account: dict[str, list[dict]] = {}
    for rec in snapshot_rows:
        by_account.setdefault(str(rec["account_id"]), []).append(rec)
    ordered = sorted(accounts, key=lambda a: (ACCOUNT_GROUPS.index(a["account_group"]), a["name"]))
    return [_account_view(a, by_account.get(str(a["id"]), []), today) for a in ordered]


async def _account_view_of(account: dict, today: date) -> dict:
    return _account_view(account, await store.snapshots_for([account["id"]]), today)


def _due_category(rec: dict) -> str:
    if rec["charge_id"] is not None:
        return rec["charge_category"]
    return "statement" if rec["kind"] == "statement" else "other"


def _due_view(rec: dict) -> dict:
    return row(
        {
            **{k: rec[k] for k in _DUE_VIEW_COLUMNS},
            "cadence": rec["cadence"],
            "category": _due_category(rec),
        }
    )


def _due_views(recs: Iterable[dict]) -> list[dict]:
    return [_due_view(r) for r in sorted(recs, key=lambda r: (r["due_date"], r["name"]))]


def _fields(body: BaseModel) -> dict[str, Any]:
    fields = body.model_dump(exclude_none=True)
    if not fields:
        raise HTTPException(status_code=400, detail="No fields to update")
    return fields


# ── Overview ───────────────────────────────────────────────────────────────


@router.get("/overview")
async def overview(days: Days = 30) -> dict:
    today = _today()
    first, last = month_bounds(today)
    await store.ensure_dues(today, max(days, (last - today).days))
    accounts = await store.list_accounts(False)
    snapshot_rows = await store.snapshots_for([a["id"] for a in accounts])
    refs = [_ref(a) for a in accounts]
    snapshots = [_snapshot(r) for r in snapshot_rows]
    value, counted = net_worth(refs, snapshots, today)
    series = net_worth_series(refs, snapshots, today)
    money_in = await store.list_money_in(first, last)
    expected_in = sum(
        to_monthly(float(i["amount"]), i["frequency"]) for i in await store.list_income()
    )
    month_dues = await store.list_dues(first, last)
    return {
        "today": today.isoformat(),
        "accounts": _account_views(accounts, snapshot_rows, today),
        "net_worth": {
            "value": value,
            "accounts": counted,
            "series": [
                {
                    "date": p.date.isoformat(),
                    "value": p.value,
                    "accounts": p.accounts,
                    "joined": list(p.joined),
                }
                for p in series
            ],
        },
        "dues": _due_views(await store.list_dues(today, today + timedelta(days=days))),
        "month": month_flow(
            [(m["received_on"], float(m["amount"])) for m in money_in],
            expected_in,
            [
                (d["due_date"], None if d["amount"] is None else float(d["amount"]))
                for d in month_dues
            ],
            today,
        ),
    }


# ── Accounts ───────────────────────────────────────────────────────────────


@router.get("/accounts")
async def list_accounts(include_inactive: bool = Query(default=False, alias="all")) -> list[dict]:
    accounts = await store.list_accounts(include_inactive)
    snapshot_rows = await store.snapshots_for([a["id"] for a in accounts])
    return _account_views(accounts, snapshot_rows, _today())


@router.post("/accounts", status_code=201)
async def create_account(body: AccountIn) -> dict:
    fields = body.model_dump(exclude_none=True)
    fields.setdefault("owed", body.group in ("card", "loan"))
    return await _account_view_of(await store.create_account(fields), _today())


@router.get("/accounts/{account_id}")
async def get_account(account_id: UUID) -> dict:
    today = _today()
    account = await store.get_account(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="Not found")
    await store.ensure_dues(today, 60)
    trail = await store.snapshots_for([account_id])
    snapshots = [_snapshot(r) for r in trail]
    live_dates = sorted({s.as_of for s in snapshots if not s.rejected})
    history = []
    for day in live_dates:
        figure = current_figure(snapshots, day)
        assert figure is not None
        history.append({"date": day.isoformat(), "value": figure.value})
    dues = await store.list_dues(today, today + timedelta(days=60), account_id)
    return {
        "account": _account_view(account, trail, today),
        "trail": [row(r) for r in trail],
        "history": history,
        "dues": _due_views(dues),
        "charges": [row(c) for c in await store.list_charges(False, account_id)],
    }


@router.patch("/accounts/{account_id}")
async def update_account(account_id: UUID, body: AccountUpdate) -> dict:
    account = await store.update_account(account_id, _fields(body))
    if account is None:
        raise HTTPException(status_code=404, detail="Not found")
    return await _account_view_of(account, _today())


@router.delete("/accounts/{account_id}", status_code=204)
async def delete_account(account_id: UUID) -> None:
    if await store.update_account(account_id, {"active": False}) is None:
        raise HTTPException(status_code=404, detail="Not found")


# ── Snapshots ──────────────────────────────────────────────────────────────


@router.post("/accounts/{account_id}/snapshots", status_code=201)
async def add_snapshot(account_id: UUID, body: SnapshotIn) -> dict:
    today = _today()
    fields = body.model_dump()
    fields["as_of"] = body.as_of or today
    snapshot = await _guard(store.add_snapshot(account_id, fields))
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Account not found")
    account = await store.get_account(account_id)
    assert account is not None
    return {"snapshot": row(snapshot), "account": await _account_view_of(account, today)}


@router.post("/snapshots/{snapshot_id}/correct")
async def correct_snapshot(snapshot_id: UUID, body: CorrectionIn) -> dict:
    try:
        corrected = await store.correct_snapshot(snapshot_id, body.value, body.as_of, body.note)
    except store.AlreadyCorrected:
        raise HTTPException(status_code=409, detail="already corrected") from None
    if corrected is None:
        raise HTTPException(status_code=404, detail="Not found")
    rejected, snapshot = corrected
    account = await store.get_account(snapshot["account_id"])
    assert account is not None
    return {
        "rejected": row(rejected),
        "snapshot": row(snapshot),
        "account": await _account_view_of(account, _today()),
    }


# ── Charges ────────────────────────────────────────────────────────────────


@router.get("/charges")
async def list_charges(include_inactive: bool = Query(default=False, alias="all")) -> list[dict]:
    return [row(c) for c in await store.list_charges(include_inactive)]


@router.post("/charges", status_code=201)
async def create_charge(body: ChargeIn) -> dict:
    return row(await _guard(store.create_charge(body.model_dump())))


@router.patch("/charges/{charge_id}")
async def update_charge(charge_id: UUID, body: ChargeUpdate) -> dict:
    charge = await _guard(store.update_charge(charge_id, _fields(body), _today()))
    if charge is None:
        raise HTTPException(status_code=404, detail="Not found")
    return row(charge)


@router.delete("/charges/{charge_id}", status_code=204)
async def delete_charge(charge_id: UUID) -> None:
    if await store.update_charge(charge_id, {"active": False}, _today()) is None:
        raise HTTPException(status_code=404, detail="Not found")


# ── Dues ───────────────────────────────────────────────────────────────────


@router.get("/dues")
async def list_dues(days: Days = 30) -> list[dict]:
    today = _today()
    await store.ensure_dues(today, days)
    return _due_views(await store.list_dues(today, today + timedelta(days=days)))


@router.get("/dues/{due_id}")
async def get_due(due_id: UUID) -> dict:
    due = await store.get_due(due_id)
    if due is None:
        raise HTTPException(status_code=404, detail="Not found")
    history = []
    if due["charge_id"] is not None:
        history = await store.due_history(due["charge_id"], due["due_date"])
    return {"due": _due_view(due), "history": [_due_view(h) for h in history]}


@router.post("/dues", status_code=201)
async def create_due(body: DueIn) -> dict:
    return _due_view(await _guard(store.create_due(body.model_dump())))


@router.patch("/dues/{due_id}")
async def update_due(due_id: UUID, body: DueUpdate) -> dict:
    due = await _guard(store.update_due(due_id, _fields(body)))
    if due is None:
        raise HTTPException(status_code=404, detail="Not found")
    return _due_view(due)


@router.delete("/dues/{due_id}", status_code=204)
async def delete_due(due_id: UUID) -> None:
    due = await store.get_due(due_id)
    if due is None:
        raise HTTPException(status_code=404, detail="Not found")
    if due["charge_id"] is not None:
        raise HTTPException(status_code=409, detail="a scheduled due follows its charge")
    await store.delete_due(due_id)


# ── Income ─────────────────────────────────────────────────────────────────


@router.get("/income")
async def list_income() -> list[dict]:
    return [row(i) for i in await store.list_income()]


@router.post("/income", status_code=201)
async def create_income(body: IncomeIn) -> dict:
    return row(await store.create_income(body.model_dump()))


@router.patch("/income/{income_id}")
async def update_income(income_id: UUID, body: IncomeUpdate) -> dict:
    income = await store.update_income(income_id, _fields(body))
    if income is None:
        raise HTTPException(status_code=404, detail="Not found")
    return row(income)


@router.delete("/income/{income_id}", status_code=204)
async def delete_income(income_id: UUID) -> None:
    await store.deactivate_income(income_id)


# ── Money in ───────────────────────────────────────────────────────────────


@router.get("/money-in")
async def list_money_in(
    month: str | None = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
) -> list[dict]:
    day = date(int(month[:4]), int(month[5:]), 1) if month else _today()
    first, last = month_bounds(day)
    return [row(m) for m in await store.list_money_in(first, last)]


@router.post("/money-in", status_code=201)
async def create_money_in(body: MoneyInIn) -> dict:
    fields = body.model_dump()
    fields["received_on"] = body.received_on or _today()
    return row(await _guard(store.create_money_in(fields)))


@router.delete("/money-in/{money_in_id}", status_code=204)
async def delete_money_in(money_in_id: UUID) -> None:
    if not await store.delete_money_in(money_in_id):
        raise HTTPException(status_code=404, detail="Not found")


# ── Upcoming bills ─────────────────────────────────────────────────────────


@router.get("/upcoming")
async def upcoming_bills(days: Days = 30, unpriced: bool = False) -> list[dict]:
    """The chat FinanceWidget and the get_upcoming_bills tool read this shape."""
    today = _today()
    await store.ensure_dues(today, days)
    dues = await store.list_dues(today, today + timedelta(days=days))
    return [
        {
            "id": str(d["id"]),
            "name": d["name"],
            "amount": None if d["amount"] is None else float(d["amount"]),
            "frequency": d["cadence"] or "once",
            "due_date": d["due_date"].isoformat(),
            "category": _due_category(d),
            "type": d["charge_kind"] or d["kind"],
            "variable_amount": d["approx"],
        }
        for d in sorted(dues, key=lambda d: (d["due_date"], d["name"]))
        if unpriced or d["amount"] is not None
    ]


# ── Summary ────────────────────────────────────────────────────────────────


@router.get("/summary")
async def monthly_summary() -> dict:
    charges = await store.list_charges(False)
    income = await store.list_income()
    monthly_charges = sum(
        to_monthly(None if c["amount"] is None else float(c["amount"]), c["cadence"])
        for c in charges
    )
    monthly_income = sum(to_monthly(float(i["amount"]), i["frequency"]) for i in income)
    return {
        "monthly_income": round(monthly_income, 2),
        "monthly_subscriptions": round(monthly_charges, 2),
        "net_estimated": round(monthly_income - monthly_charges, 2),
        "income_sources": [row(i) for i in income],
        "subscriptions": [row(c) for c in charges],
    }
