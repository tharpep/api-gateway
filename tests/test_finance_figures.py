from datetime import date, datetime, timedelta

from app.finance.figures import (
    age_days,
    current_figure,
    is_stale,
    net_worth,
    net_worth_series,
    signed,
)
from app.finance.types import AccountRef, Snapshot

TODAY = date(2026, 6, 30)
CHECKING = AccountRef("a1", "Test Checking", owed=False, feed_cadence_days=30)
CARD = AccountRef("a2", "Test Card", owed=True)
SAVINGS = AccountRef("a3", "Test Savings", owed=False)


def snap(sid, account_id="a1", value=100.0, as_of=TODAY, kind="entry", hour=0, rejected=False):
    return Snapshot(sid, account_id, value, as_of, kind, datetime(2026, 6, 30, hour), rejected)


def test_current_figure_none_when_empty_or_all_rejected():
    assert current_figure([]) is None
    assert current_figure([snap("s1", rejected=True)]) is None


def test_rejected_latest_falls_back_to_the_one_before():
    older = snap("old", as_of=TODAY - timedelta(days=5))
    newer = snap("new", as_of=TODAY, rejected=True)
    assert current_figure(iter([older, newer])) is older


def test_on_hides_later_snapshots():
    older = snap("old", as_of=date(2026, 6, 1))
    newer = snap("new", as_of=date(2026, 6, 20))
    assert current_figure([older, newer], on=date(2026, 6, 10)) is older
    assert current_figure([newer], on=date(2026, 6, 10)) is None
    assert current_figure([older, newer], on=date(2026, 6, 20)) is newer


def test_latest_as_of_wins():
    older = snap("old", as_of=date(2026, 6, 1), kind="entry", hour=23)
    newer = snap("new", as_of=date(2026, 6, 2), kind="statement_email", hour=1)
    assert current_figure([older, newer]) is newer


def test_his_entry_or_edit_beats_statement_email_on_same_as_of():
    feed = snap("feed", kind="statement_email", hour=20)
    assert current_figure([feed, snap("e", kind="entry", hour=1)]).id == "e"
    assert current_figure([snap("d", kind="edit", hour=1), feed]).id == "d"


def test_later_created_at_breaks_tie_between_feeds():
    first = snap("first", kind="statement_email", hour=1)
    second = snap("second", kind="balance_email", hour=2)
    assert current_figure([second, first]) is second


def test_later_created_at_breaks_tie_between_his_own():
    first = snap("first", kind="entry", hour=1)
    second = snap("second", kind="edit", hour=2)
    assert current_figure([second, first]) is second


def test_age_days_counts_whole_days_and_never_below_zero():
    assert age_days(snap("s", as_of=TODAY - timedelta(days=9)), TODAY) == 9
    assert age_days(snap("s", as_of=TODAY), TODAY) == 0
    assert age_days(snap("s", as_of=TODAY + timedelta(days=3)), TODAY) == 0


def test_stale_needs_a_figure_and_a_cadence():
    assert not is_stale(CHECKING, None, TODAY)
    old = snap("s", as_of=TODAY - timedelta(days=400))
    assert not is_stale(SAVINGS, old, TODAY)


def test_stale_only_past_the_cadence():
    assert not is_stale(CHECKING, snap("s", as_of=TODAY - timedelta(days=30)), TODAY)
    assert is_stale(CHECKING, snap("s", as_of=TODAY - timedelta(days=31)), TODAY)


def test_signed_subtracts_owed_accounts():
    assert signed(CARD, 250.0) == -250.0
    assert signed(CHECKING, 250.0) == 250.0


def test_net_worth_sums_signed_figures_and_counts_accounts():
    snaps = [
        snap("s1", "a1", 1000.10),
        snap("s2", "a2", 250.05),
        snap("s3", "a9", 99999.0),
    ]
    assert net_worth([CHECKING, CARD, SAVINGS], snaps, TODAY) == (750.05, 2)


def test_net_worth_as_of_ignores_later_figures():
    snaps = [snap("s1", "a1", 500.0, as_of=date(2026, 6, 1)), snap("s2", "a1", 900.0)]
    assert net_worth([CHECKING], snaps, date(2026, 6, 15)) == (500.0, 1)


def test_net_worth_with_no_figures():
    assert net_worth([CHECKING], [], TODAY) == (0.0, 0)


def test_series_one_point_a_week_oldest_first():
    snaps = [snap("s1", "a1", 100.0, as_of=date(2026, 1, 1))]
    series = net_worth_series([CHECKING], snaps, TODAY, weeks=4)
    assert [p.date for p in series] == [
        date(2026, 6, 9),
        date(2026, 6, 16),
        date(2026, 6, 23),
        TODAY,
    ]
    assert all(p.value == 100.0 and p.accounts == 1 for p in series)


def test_series_drops_leading_empty_points():
    snaps = [snap("s1", "a1", 100.0, as_of=TODAY - timedelta(days=14))]
    series = net_worth_series([CHECKING], snaps, TODAY, weeks=5)
    assert [p.date for p in series] == [
        TODAY - timedelta(days=14),
        TODAY - timedelta(days=7),
        TODAY,
    ]


def test_series_empty_when_no_account_has_a_figure():
    assert net_worth_series([CHECKING], [], TODAY) == []
    assert net_worth_series([CHECKING], [snap("s1", rejected=True)], TODAY) == []
    assert net_worth_series([CHECKING], [snap("s1", "a9")], TODAY) == []


def test_series_marks_joins_between_points_and_not_on_the_first():
    snaps = [
        snap("s1", "a1", 100.0, as_of=TODAY - timedelta(days=14)),
        snap("s2", "a2", 40.0, as_of=TODAY - timedelta(days=10)),
        snap("s3", "a3", 5.0, as_of=TODAY - timedelta(days=7)),
    ]
    series = net_worth_series([CHECKING, CARD, SAVINGS], snaps, TODAY, weeks=3)
    assert [p.joined for p in series] == [(), ("Test Card", "Test Savings"), ()]
    assert [(p.value, p.accounts) for p in series] == [(100.0, 1), (65.0, 3), (65.0, 3)]


def test_series_first_point_joined_is_empty_even_when_accounts_start_there():
    snaps = [snap("s1", "a1", 1.0, as_of=TODAY), snap("s2", "a2", 1.0, as_of=TODAY)]
    series = net_worth_series([CARD, CHECKING], snaps, TODAY, weeks=3)
    assert len(series) == 1 and series[0].joined == ()


def test_series_excludes_rejected_snapshot_from_every_point():
    snaps = [
        snap("s1", "a1", 100.0, as_of=TODAY - timedelta(days=14)),
        snap("bad", "a2", 40.0, as_of=TODAY - timedelta(days=7), rejected=True),
    ]
    series = net_worth_series([CHECKING, CARD], snaps, TODAY, weeks=3)
    assert [(p.value, p.accounts, p.joined) for p in series] == [(100.0, 1, ())] * 3


def test_series_rejected_earliest_does_not_set_join_date():
    snaps = [
        snap("s1", "a1", 100.0, as_of=TODAY - timedelta(days=14)),
        snap("bad", "a2", 40.0, as_of=TODAY - timedelta(days=14), rejected=True),
        snap("s2", "a2", 40.0, as_of=TODAY),
    ]
    series = net_worth_series([CHECKING, CARD], snaps, TODAY, weeks=3)
    assert [p.joined for p in series] == [(), (), ("Test Card",)]
