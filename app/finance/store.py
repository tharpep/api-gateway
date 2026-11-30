"""Every SQL query the finance routes run."""

from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any
from uuid import UUID

import asyncpg

from app.finance.db import get_pool
from app.finance.schedule import occurrences
from app.finance.types import Charge


class Duplicate(Exception):
    """A (source_kind, source_ref) pair or a (charge, date) pair already exists."""


class BadReference(Exception):
    """A row names an account or charge that does not exist."""


class AlreadyCorrected(Exception):
    """The snapshot was rejected by an earlier correction."""


_ACCOUNT_COLUMNS = {
    "name": "name",
    "group": "account_group",
    "ending": "ending",
    "institution": "institution",
    "owed": "owed",
    "credit_limit": "credit_limit",
    "statement_close_day": "statement_close_day",
    "statement_due_day": "statement_due_day",
    "feed_cadence_days": "feed_cadence_days",
    "feed_note": "feed_note",
    "active": "active",
}
_CHARGE_COLUMNS = {
    k: k
    for k in (
        "name",
        "amount",
        "approx",
        "cadence",
        "billing_day",
        "next_date",
        "category",
        "kind",
        "account_id",
        "autopay",
        "notes",
        "active",
    )
}
_DUE_COLUMNS = {
    k: k
    for k in (
        "name",
        "kind",
        "due_date",
        "amount",
        "approx",
        "account_id",
        "statement_balance",
        "minimum_due",
        "scheduled_amount",
        "scheduled_on",
        "autopay",
        "source_kind",
        "source_ref",
    )
}
_INCOME_COLUMNS = {k: k for k in ("source", "amount", "frequency", "active")}
_MONEY_IN_COLUMNS = {
    k: k
    for k in ("amount", "label", "received_on", "account_id", "note", "source_kind", "source_ref")
}

_DUE_SELECT = """
SELECT d.*, c.cadence, c.category AS charge_category, c.kind AS charge_kind
FROM due_instances d LEFT JOIN recurring_charges c ON c.id = d.charge_id
"""


def _insert_sql(table: str, columns: Mapping[str, str], fields: Mapping[str, Any]) -> tuple:
    names = [columns[k] for k in fields]
    marks = ", ".join(f"${i + 1}" for i in range(len(names)))
    return f"INSERT INTO {table} ({', '.join(names)}) VALUES ({marks}) RETURNING *", [
        *fields.values()
    ]


def _set_clause(columns: Mapping[str, str], fields: Mapping[str, Any], first: int) -> str:
    sets = [f"{columns[k]} = ${first + i}" for i, k in enumerate(fields)]
    return ", ".join(["updated_at = NOW()", *sets])


async def _fetch(sql: str, *args: Any) -> list[dict]:
    pool = await get_pool()
    return [dict(r) for r in await pool.fetch(sql, *args)]


async def _fetchrow(sql: str, *args: Any) -> dict | None:
    pool = await get_pool()
    rec = await pool.fetchrow(sql, *args)
    return dict(rec) if rec else None


async def _write(sql: str, *args: Any) -> dict | None:
    try:
        return await _fetchrow(sql, *args)
    except asyncpg.UniqueViolationError as exc:
        raise Duplicate from exc
    except asyncpg.ForeignKeyViolationError as exc:
        raise BadReference from exc


async def _insert(table: str, columns: Mapping[str, str], fields: Mapping[str, Any]) -> dict:
    sql, args = _insert_sql(table, columns, fields)
    rec = await _write(sql, *args)
    assert rec is not None
    return rec


async def _update(
    table: str, columns: Mapping[str, str], id: UUID, fields: Mapping[str, Any]
) -> dict | None:
    sql = f"UPDATE {table} SET {_set_clause(columns, fields, 2)} WHERE id = $1 RETURNING *"
    return await _write(sql, id, *fields.values())


# ── Accounts ───────────────────────────────────────────────────────────────


async def list_accounts(include_inactive: bool) -> list[dict]:
    where = "" if include_inactive else "WHERE active"
    return await _fetch(f"SELECT * FROM accounts {where} ORDER BY name")


async def get_account(id: UUID) -> dict | None:
    return await _fetchrow("SELECT * FROM accounts WHERE id = $1", id)


async def create_account(fields: Mapping[str, Any]) -> dict:
    return await _insert("accounts", _ACCOUNT_COLUMNS, fields)


async def update_account(id: UUID, fields: Mapping[str, Any]) -> dict | None:
    return await _update("accounts", _ACCOUNT_COLUMNS, id, fields)


# ── Snapshots ──────────────────────────────────────────────────────────────


async def snapshots_for(account_ids: Sequence[UUID]) -> list[dict]:
    """Every snapshot of the accounts, rejected ones included, oldest first."""
    return await _fetch(
        "SELECT * FROM balance_snapshots WHERE account_id = ANY($1::uuid[]) "
        "ORDER BY as_of, created_at",
        list(account_ids),
    )


async def add_snapshot(account_id: UUID, fields: Mapping[str, Any]) -> dict | None:
    """The new snapshot, or None when the account is missing or inactive."""
    return await _write(
        """INSERT INTO balance_snapshots
               (account_id, value, as_of, source_kind, source_ref, entered_by, confidence, note)
           SELECT a.id, $2::numeric, $3::date, $4::text, $5::text, $6::text, $7::text, $8::text
           FROM accounts a WHERE a.id = $1 AND a.active
           RETURNING *""",
        account_id,
        fields["value"],
        fields["as_of"],
        fields["source_kind"],
        fields["source_ref"],
        fields["entered_by"],
        fields["confidence"],
        fields["note"],
    )


async def correct_snapshot(
    id: UUID, value: float, as_of: date | None, note: str | None
) -> tuple[dict, dict] | None:
    """Replace a snapshot with an edit in one transaction; returns (rejected, new)."""
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        old = await conn.fetchrow("SELECT * FROM balance_snapshots WHERE id = $1 FOR UPDATE", id)
        if old is None:
            return None
        if old["rejected_at"] is not None:
            raise AlreadyCorrected
        new = await conn.fetchrow(
            """INSERT INTO balance_snapshots
                   (account_id, value, as_of, source_kind, entered_by, note)
               VALUES ($1, $2, $3, 'edit', 'pryce', $4) RETURNING *""",
            old["account_id"],
            value,
            as_of or old["as_of"],
            note,
        )
        rejected = await conn.fetchrow(
            """UPDATE balance_snapshots SET rejected_at = NOW(), superseded_by = $2
               WHERE id = $1 AND rejected_at IS NULL RETURNING *""",
            id,
            new["id"],
        )
        if rejected is None:
            raise AlreadyCorrected
        return dict(rejected), dict(new)


# ── Charges ────────────────────────────────────────────────────────────────


async def list_charges(include_inactive: bool, account_id: UUID | None = None) -> list[dict]:
    where = [] if include_inactive else ["active"]
    args: list[Any] = []
    if account_id is not None:
        args.append(account_id)
        where.append(f"account_id = ${len(args)}")
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    return await _fetch(f"SELECT * FROM recurring_charges {clause} ORDER BY name", *args)


async def create_charge(fields: Mapping[str, Any]) -> dict:
    return await _insert("recurring_charges", _CHARGE_COLUMNS, fields)


async def update_charge(id: UUID, fields: Mapping[str, Any], today: date) -> dict | None:
    """Update a charge and keep its future scheduled dues in step with the change."""
    reschedule = (
        bool({"cadence", "billing_day", "next_date"} & fields.keys())
        or fields.get("active") is False
    )
    reprice = {"amount", "approx"} & fields.keys()
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        try:
            rec = await conn.fetchrow(
                f"UPDATE recurring_charges SET {_set_clause(_CHARGE_COLUMNS, fields, 2)} "
                "WHERE id = $1 RETURNING *",
                id,
                *fields.values(),
            )
        except asyncpg.ForeignKeyViolationError as exc:
            raise BadReference from exc
        if rec is None:
            return None
        future = "charge_id = $1 AND source_kind = 'schedule' AND due_date >= $2"
        if reschedule:
            await conn.execute(f"DELETE FROM due_instances WHERE {future}", id, today)
        elif reprice:
            priced = {k: fields[k] for k in ("amount", "approx") if k in fields}
            await conn.execute(
                f"UPDATE due_instances SET {_set_clause(_DUE_COLUMNS, priced, 3)} WHERE {future}",
                id,
                today,
                *priced.values(),
            )
        return dict(rec)


# ── Dues ───────────────────────────────────────────────────────────────────


async def ensure_dues(today: date, days: int) -> None:
    """Make the missing due instances of every active recurring charge through today + days."""
    end = today + timedelta(days=days)
    made = []
    for c in await _fetch("SELECT * FROM recurring_charges WHERE active"):
        charge = Charge(
            id=str(c["id"]),
            cadence=c["cadence"],
            billing_day=c["billing_day"],
            next_date=c["next_date"],
        )
        kind = "loan" if c["kind"] == "loan" else "charge"
        for due in occurrences(charge, today, end):
            made.append(
                (
                    c["id"],
                    c["account_id"],
                    c["name"],
                    kind,
                    due,
                    c["amount"],
                    c["approx"],
                    c["autopay"],
                )
            )
    if not made:
        return
    pool = await get_pool()
    await pool.executemany(
        """INSERT INTO due_instances
               (charge_id, account_id, name, kind, due_date, amount, approx, autopay,
                source_kind)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'schedule')
           ON CONFLICT (charge_id, due_date) WHERE charge_id IS NOT NULL DO NOTHING""",
        made,
    )


async def list_dues(start: date, end: date, account_id: UUID | None = None) -> list[dict]:
    args: list[Any] = [start, end]
    clause = ""
    if account_id is not None:
        args.append(account_id)
        clause = "AND d.account_id = $3"
    return await _fetch(
        f"{_DUE_SELECT} WHERE d.due_date BETWEEN $1 AND $2 {clause} ORDER BY d.due_date, d.name",
        *args,
    )


async def get_due(id: UUID) -> dict | None:
    return await _fetchrow(f"{_DUE_SELECT} WHERE d.id = $1", id)


async def due_history(charge_id: UUID, before: date) -> list[dict]:
    """Up to 12 instances of the charge dated before `before`, oldest first."""
    return await _fetch(
        f"""SELECT * FROM (
                {_DUE_SELECT} WHERE d.charge_id = $1 AND d.due_date < $2
                ORDER BY d.due_date DESC LIMIT 12
            ) recent ORDER BY due_date""",
        charge_id,
        before,
    )


async def create_due(fields: Mapping[str, Any]) -> dict:
    rec = await _insert("due_instances", _DUE_COLUMNS, fields)
    created = await get_due(rec["id"])
    assert created is not None
    return created


async def update_due(id: UUID, fields: Mapping[str, Any]) -> dict | None:
    if await _update("due_instances", _DUE_COLUMNS, id, fields) is None:
        return None
    return await get_due(id)


async def delete_due(id: UUID) -> None:
    pool = await get_pool()
    await pool.execute("DELETE FROM due_instances WHERE id = $1", id)


# ── Income ─────────────────────────────────────────────────────────────────


async def list_income() -> list[dict]:
    return await _fetch("SELECT * FROM income WHERE active ORDER BY source")


async def create_income(fields: Mapping[str, Any]) -> dict:
    return await _insert("income", _INCOME_COLUMNS, fields)


async def update_income(id: UUID, fields: Mapping[str, Any]) -> dict | None:
    return await _update("income", _INCOME_COLUMNS, id, fields)


async def deactivate_income(id: UUID) -> None:
    pool = await get_pool()
    await pool.execute("UPDATE income SET active = false WHERE id = $1", id)


# ── Money in ───────────────────────────────────────────────────────────────


async def list_money_in(start: date, end: date) -> list[dict]:
    return await _fetch(
        "SELECT * FROM money_in WHERE received_on BETWEEN $1 AND $2 "
        "ORDER BY received_on DESC, created_at DESC",
        start,
        end,
    )


async def create_money_in(fields: Mapping[str, Any]) -> dict:
    return await _insert("money_in", _MONEY_IN_COLUMNS, fields)


async def delete_money_in(id: UUID) -> bool:
    pool = await get_pool()
    return await pool.fetchval("DELETE FROM money_in WHERE id = $1 RETURNING true", id) is True
