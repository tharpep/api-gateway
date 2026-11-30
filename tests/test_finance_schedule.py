from datetime import date

import pytest

from app.finance.schedule import month_bounds, month_flow, occurrences, to_monthly
from app.finance.types import Charge


def monthly(day=None, nxt=None):
    return Charge(id="c", cadence="monthly", billing_day=day, next_date=nxt)


def test_billing_day_31_clamps_in_april():
    got = occurrences(monthly(31), date(2025, 3, 1), date(2025, 5, 31))
    assert got == [date(2025, 3, 31), date(2025, 4, 30), date(2025, 5, 31)]


@pytest.mark.parametrize(("year", "last"), [(2024, 29), (2025, 28), (2100, 28), (2000, 29)])
def test_billing_day_31_clamps_in_february(year, last):
    assert occurrences(monthly(31), date(year, 2, 1), date(year, 3, 1)) == [date(year, 2, last)]


def test_monthly_spans_year_end_and_bounds_are_inclusive():
    got = occurrences(monthly(15), date(2025, 11, 15), date(2026, 1, 15))
    assert got == [date(2025, 11, 15), date(2025, 12, 15), date(2026, 1, 15)]


def test_monthly_excludes_due_outside_range():
    assert occurrences(monthly(15), date(2025, 11, 16), date(2025, 12, 14)) == []


def test_monthly_uses_next_date_day_when_no_billing_day():
    got = occurrences(monthly(nxt=date(2025, 1, 31)), date(2025, 2, 1), date(2025, 4, 30))
    assert got == [date(2025, 2, 28), date(2025, 3, 31), date(2025, 4, 30)]


def test_billing_day_wins_over_next_date():
    got = occurrences(monthly(5, date(2025, 1, 20)), date(2025, 2, 1), date(2025, 2, 28))
    assert got == [date(2025, 2, 5)]


def test_annual_on_29_february():
    charge = Charge(id="c", cadence="annual", next_date=date(2024, 2, 29))
    got = occurrences(charge, date(2024, 1, 1), date(2026, 12, 31))
    assert got == [date(2024, 2, 29), date(2025, 2, 28), date(2026, 2, 28)]
    assert occurrences(charge, date(2028, 1, 1), date(2028, 12, 31)) == [date(2028, 2, 29)]


def test_annual_counts_years_before_the_anchor():
    charge = Charge(id="c", cadence="annual", next_date=date(2026, 6, 10))
    assert occurrences(charge, date(2024, 1, 1), date(2025, 12, 31)) == [
        date(2024, 6, 10),
        date(2025, 6, 10),
    ]


def test_biweekly_before_and_after_anchor():
    charge = Charge(id="c", cadence="biweekly", next_date=date(2025, 1, 15))
    got = occurrences(charge, date(2024, 12, 1), date(2025, 2, 15))
    assert got == [
        date(2024, 12, 4),
        date(2024, 12, 18),
        date(2025, 1, 1),
        date(2025, 1, 15),
        date(2025, 1, 29),
        date(2025, 2, 12),
    ]


def test_weekly_includes_both_ends():
    charge = Charge(id="c", cadence="weekly", next_date=date(2025, 1, 1))
    got = occurrences(charge, date(2025, 1, 1), date(2025, 1, 15))
    assert got == [date(2025, 1, 1), date(2025, 1, 8), date(2025, 1, 15)]


def test_weekly_range_before_anchor():
    charge = Charge(id="c", cadence="weekly", next_date=date(2025, 3, 10))
    assert occurrences(charge, date(2025, 1, 1), date(2025, 1, 14)) == [
        date(2025, 1, 6),
        date(2025, 1, 13),
    ]


@pytest.mark.parametrize(
    "charge",
    [
        Charge(id="c", cadence="monthly"),
        Charge(id="c", cadence="annual"),
        Charge(id="c", cadence="weekly"),
        Charge(id="c", cadence="biweekly"),
        Charge(id="c", cadence="annual", billing_day=5),
        Charge(id="c", cadence="weekly", billing_day=5),
        Charge(id="c", cadence="fortnightly", billing_day=5, next_date=date(2025, 1, 1)),
    ],
)
def test_unsupported_combinations_are_empty(charge):
    assert occurrences(charge, date(2025, 1, 1), date(2026, 12, 31)) == []


def test_end_before_start_is_empty():
    assert occurrences(monthly(10), date(2025, 2, 1), date(2025, 1, 1)) == []


@pytest.mark.parametrize(
    ("amount", "cadence", "expected"),
    [
        (120.0, "monthly", 120.0),
        (120.0, "annual", 10.0),
        (10.0, "weekly", 10 * 52 / 12),
        (10.0, "biweekly", 10 * 26 / 12),
        (50.0, "mystery", 50.0),
        (None, "monthly", 0.0),
        (None, "annual", 0.0),
    ],
)
def test_to_monthly(amount, cadence, expected):
    assert to_monthly(amount, cadence) == pytest.approx(expected)


def test_month_bounds():
    assert month_bounds(date(2024, 2, 10)) == (date(2024, 2, 1), date(2024, 2, 29))
    assert month_bounds(date(2025, 12, 31)) == (date(2025, 12, 1), date(2025, 12, 31))


def test_month_flow_ignores_other_months_and_counts_unknowns():
    today = date(2025, 4, 10)
    flow = month_flow(
        [
            (date(2025, 3, 31), 999.0),
            (date(2025, 4, 1), 100.105),
            (date(2025, 4, 30), 50.0),
            (date(2025, 5, 1), 999.0),
        ],
        2500.456,
        [
            (date(2025, 3, 31), 5.0),
            (date(2025, 4, 2), 20.1),
            (date(2025, 4, 15), None),
            (date(2025, 4, 30), 10.0),
            (date(2025, 4, 20), None),
            (date(2025, 5, 1), None),
        ],
        today,
    )
    assert flow == {
        "month": "2025-04",
        "money_in": 150.11,
        "expected_in": 2500.46,
        "money_out": 30.1,
        "unknown_out": 2,
    }


def test_month_flow_accepts_generators_and_empty_input():
    flow = month_flow(iter([]), 0.0, iter([]), date(2025, 1, 5))
    assert flow == {
        "month": "2025-01",
        "money_in": 0.0,
        "expected_in": 0.0,
        "money_out": 0.0,
        "unknown_out": 0,
    }
