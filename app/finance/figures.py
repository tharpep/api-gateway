"""Pure functions that pick an account's current figure and build net worth."""

from collections.abc import Iterable, Sequence
from datetime import date, timedelta

from app.finance.types import HIS_SOURCES, AccountRef, NetWorthPoint, Snapshot


def current_figure(snapshots: Iterable[Snapshot], on: date | None = None) -> Snapshot | None:
    """The newest accepted snapshot as of `on`; his own entries beat feeds on the same day."""
    live = [s for s in snapshots if not s.rejected and (on is None or s.as_of <= on)]
    if not live:
        return None
    return max(live, key=lambda s: (s.as_of, s.source_kind in HIS_SOURCES, s.created_at))


def age_days(figure: Snapshot, today: date) -> int:
    """Whole days from the figure's date to today, never below 0."""
    return max((today - figure.as_of).days, 0)


def is_stale(account: AccountRef, figure: Snapshot | None, today: date) -> bool:
    """True when the figure is older than the account's feed cadence."""
    if figure is None or account.feed_cadence_days is None:
        return False
    return age_days(figure, today) > account.feed_cadence_days


def signed(account: AccountRef, value: float) -> float:
    """Owed accounts count against net worth."""
    return -value if account.owed else value


def _by_account(snapshots: Iterable[Snapshot]) -> dict[str, list[Snapshot]]:
    grouped: dict[str, list[Snapshot]] = {}
    for snapshot in snapshots:
        grouped.setdefault(snapshot.account_id, []).append(snapshot)
    return grouped


def _net_worth(
    accounts: Sequence[AccountRef], grouped: dict[str, list[Snapshot]], on: date
) -> tuple[float, int]:
    total = 0.0
    counted = 0
    for account in accounts:
        figure = current_figure(grouped.get(account.id, ()), on)
        if figure is not None:
            total += signed(account, figure.value)
            counted += 1
    return round(total, 2), counted


def net_worth(
    accounts: Sequence[AccountRef], snapshots: Iterable[Snapshot], on: date
) -> tuple[float, int]:
    """Sum of signed current figures as of `on`, and how many accounts had one."""
    return _net_worth(accounts, _by_account(snapshots), on)


def net_worth_series(
    accounts: Sequence[AccountRef],
    snapshots: Iterable[Snapshot],
    today: date,
    weeks: int = 26,
) -> list[NetWorthPoint]:
    """Weekly net worth ending on `today`, from the first date any account has a figure."""
    grouped = _by_account(snapshots)
    first_seen = {
        account.id: min(
            (s.as_of for s in grouped.get(account.id, ()) if not s.rejected), default=None
        )
        for account in accounts
    }
    dates = [today - timedelta(days=7 * n) for n in range(weeks - 1, -1, -1)]
    points: list[NetWorthPoint] = []
    previous: date | None = None
    for day in dates:
        value, counted = _net_worth(accounts, grouped, day)
        if counted == 0:
            continue
        joined: tuple[str, ...] = ()
        if previous is not None:
            joined = tuple(
                sorted(
                    account.name
                    for account in accounts
                    if (first := first_seen[account.id]) is not None and previous < first <= day
                )
            )
        points.append(NetWorthPoint(date=day, value=value, accounts=counted, joined=joined))
        previous = day
    return points
