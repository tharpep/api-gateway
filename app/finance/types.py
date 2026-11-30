"""Plain records the pure finance functions take, so they test without a database."""

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal

AccountGroup = Literal["cash", "investment", "card", "loan"]
SourceKind = Literal[
    "entry", "edit", "screenshot", "statement_email", "due_email", "balance_email", "plaid"
]
Cadence = Literal["monthly", "annual", "weekly", "biweekly"]
ChargeKind = Literal["subscription", "bill", "loan"]
DueKind = Literal["charge", "statement", "loan"]

ACCOUNT_GROUPS: tuple[str, ...] = ("cash", "investment", "card", "loan")
SOURCE_KINDS: tuple[str, ...] = (
    "entry",
    "edit",
    "screenshot",
    "statement_email",
    "due_email",
    "balance_email",
    "plaid",
)
CADENCES: tuple[str, ...] = ("monthly", "annual", "weekly", "biweekly")

# Pryce's own figures: on the same as_of date they win over any feed.
HIS_SOURCES: frozenset[str] = frozenset({"entry", "edit"})


@dataclass(frozen=True)
class Snapshot:
    id: str
    account_id: str
    value: float
    as_of: date
    source_kind: str
    created_at: datetime
    rejected: bool = False


@dataclass(frozen=True)
class AccountRef:
    id: str
    name: str
    owed: bool
    feed_cadence_days: int | None = None


@dataclass(frozen=True)
class Charge:
    id: str
    cadence: str
    billing_day: int | None = None
    next_date: date | None = None


@dataclass(frozen=True)
class NetWorthPoint:
    date: date
    value: float
    accounts: int
    joined: tuple[str, ...] = field(default_factory=tuple)
