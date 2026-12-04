import asyncio
from datetime import timedelta

import pytest

from app import alerts
from app.config import settings

GB = 1024**3
POOL_KEY = "storage:local-lvm"
CONTAINER_KEY = "ct:106"
OVER_BOTH_LINES = 0.86
BETWEEN_REARM_AND_POOL_LINE = 0.78
BELOW_REARM = 0.70
TEN_DAYS_IN_HOURS = 240


def pool(used_fraction: float) -> list[dict]:
    total = 100 * GB
    used = int(total * used_fraction)
    return [{"storage": "local-lvm", "active": 1, "total": total, "used": used}]


def container(used_fraction: float) -> list[dict]:
    total = 10 * GB
    return [
        {
            "vmid": 106,
            "name": "sazed",
            "status": "running",
            "disk_total_bytes": total,
            "disk_used_bytes": int(total * used_fraction),
        }
    ]


@pytest.fixture
def pushed(monkeypatch) -> list[str]:
    messages: list[str] = []

    async def fake_push(_kind, _title, message, _refs=None):
        messages.append(message)

    monkeypatch.setattr(alerts, "_push", fake_push)
    monkeypatch.setattr(alerts, "_disk_alerted_at", {})
    return messages


def check(storages: list[dict], containers: list[dict] | None = None) -> None:
    async def proxmox_storages(*_args):
        return storages

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(alerts.homelab, "_pve", proxmox_storages)
        asyncio.run(alerts.disks(containers))


def age_last_alert(key: str, hours: int) -> None:
    alerts._disk_alerted_at[key] -= timedelta(hours=hours)


def test_a_pool_over_its_line_alerts_once_inside_the_repeat_window(pushed):
    check(pool(OVER_BOTH_LINES))
    age_last_alert(POOL_KEY, settings.alert_pool_repeat_hours - 1)
    check(pool(OVER_BOTH_LINES))

    assert pushed == ["Storage local-lvm: 86% used, 14.0 GB free"]


def test_a_pool_still_over_its_line_alerts_again_after_the_repeat_window(pushed):
    check(pool(OVER_BOTH_LINES))
    age_last_alert(POOL_KEY, settings.alert_pool_repeat_hours)
    check(pool(OVER_BOTH_LINES))

    assert len(pushed) == 2


def test_a_container_disk_over_its_line_never_repeats(pushed):
    check([], container(OVER_BOTH_LINES))
    age_last_alert(CONTAINER_KEY, TEN_DAYS_IN_HOURS)
    check([], container(OVER_BOTH_LINES))

    assert pushed == ["CT 106 sazed disk: 86% used, 1.4 GB free"]


def test_a_pool_that_dropped_below_the_rearm_line_alerts_at_once_when_it_fills_again(pushed):
    check(pool(OVER_BOTH_LINES))
    check(pool(BELOW_REARM))
    check(pool(OVER_BOTH_LINES))

    assert len(pushed) == 2


def test_a_pool_that_dipped_between_the_rearm_line_and_its_line_does_not_alert_early(pushed):
    check(pool(OVER_BOTH_LINES))
    check(pool(BETWEEN_REARM_AND_POOL_LINE))
    check(pool(OVER_BOTH_LINES))

    assert len(pushed) == 1
