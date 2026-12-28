import asyncio
from datetime import timedelta

import httpx
import pytest
from fastapi import HTTPException

from app import alerts, service_health
from app.config import settings
from app.notices import Kind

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


@pytest.fixture
def pushover(monkeypatch):
    """What reached the phone, and the errors the next sends raise."""
    sent: list[str] = []
    errors: list[Exception] = []

    async def fake_send(_kind, title, _message, _refs=None):
        if errors:
            raise errors.pop(0)
        sent.append(title)

    monkeypatch.setattr(alerts, "send_notice", fake_send)
    monkeypatch.setattr(alerts, "_unsent", type(alerts._unsent)(maxlen=alerts._unsent.maxlen))
    monkeypatch.setattr(alerts, "_disk_alerted_at", {})
    return sent, errors


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("down"), HTTPException(500, "down"), HTTPException(429, "slow down")],
)
def test_a_disk_alert_that_fails_goes_out_once_on_the_next_cycle(pushover, monkeypatch, error):
    async def no_deploys():
        return None

    async def proxmox_storages(*_args):
        return pool(OVER_BOTH_LINES)

    monkeypatch.setattr(alerts, "deploys", no_deploys)
    monkeypatch.setattr(alerts.homelab, "_pve", proxmox_storages)
    sent, errors = pushover
    errors.append(error)
    asyncio.run(service_health._run_alerts([], None))
    assert sent == []

    asyncio.run(service_health._run_alerts([], None))
    asyncio.run(service_health._run_alerts([], None))
    assert sent == ["Disk space low"]


def test_waiting_alerts_go_out_in_order(pushover):
    sent, errors = pushover
    errors += [httpx.ConnectError("down"), httpx.ConnectError("down")]
    asyncio.run(alerts._push(Kind.SERVICE_DOWN, "Down: Sazed", "timeout"))
    asyncio.run(alerts._push(Kind.RECOVERED, "Recovered: Sazed", "back"))
    assert sent == []

    asyncio.run(alerts.send_unsent())
    assert sent == ["Down: Sazed", "Recovered: Sazed"]


def test_a_rejected_alert_does_not_hold_up_the_next_one(pushover):
    sent, errors = pushover
    errors.append(HTTPException(400, "bad title"))
    asyncio.run(alerts._push(Kind.SERVICE_DOWN, "Rejected", "x"))
    asyncio.run(alerts._push(Kind.SERVICE_DOWN, "Down: Sazed", "timeout"))
    assert sent == ["Down: Sazed"]
