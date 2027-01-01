"""What GET /homelab/services says about a service's last check."""

import pytest

from app import service_health
from app.registry import load_registry
from app.routers.services import _live

SVC = next(s for s in load_registry() if s.health)


@pytest.fixture(autouse=True)
def _no_earlier_checks(monkeypatch):
    monkeypatch.setattr(service_health, "_latest", {})


def _after(*checks):
    for ok in checks:
        service_health._record(SVC, ok, "detail", 5)
    return _live(service_health._latest[SVC.id])


def test_one_failed_check_still_counts_as_up_and_says_the_check_failed():
    live = _after(True, False)
    assert (live["up"], live["checked_ok"]) == (True, False)


def test_a_passed_check_after_a_failed_one_says_so():
    live = _after(True, False, True)
    assert (live["up"], live["checked_ok"]) == (True, True)


def test_a_check_that_could_not_be_made_is_neither():
    assert _after(None)["checked_ok"] is None
    live = _after(True, None)
    assert (live["up"], live["checked_ok"]) == (True, None)
