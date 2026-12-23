import asyncio
import re
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import HTTPException

from app import db, service_health
from app.routers import journal, notify

APP = Path(db.__file__).parent


class FakePool:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


@pytest.fixture
def startup(monkeypatch):
    calls = []
    pool = FakePool()

    async def run_migrations(dsn):
        calls.append(("migrate", dsn))

    async def create_pool(dsn, **_):
        calls.append(("open", dsn))
        return pool

    monkeypatch.setattr(db, "_pool", None)
    monkeypatch.setattr(db, "run_migrations", run_migrations)
    monkeypatch.setattr(db.asyncpg, "create_pool", create_pool)
    return calls, pool


def test_startup_migrates_before_it_opens_the_pool_and_shutdown_closes_it(monkeypatch, startup):
    calls, pool = startup
    monkeypatch.setattr(db.settings, "database_url", "postgresql+asyncpg://u:p@h/d")

    asyncio.run(db.init_pool())
    assert calls == [("migrate", "postgresql://u:p@h/d"), ("open", "postgresql://u:p@h/d")]
    assert db.get_pool() is pool and db.find_pool() is pool

    asyncio.run(db.close_pool())
    assert pool.closed and db.find_pool() is None


def test_without_a_database_the_routes_answer_503_and_the_poller_carries_on(monkeypatch, startup):
    calls, _ = startup
    monkeypatch.setattr(db.settings, "database_url", "")
    asyncio.run(db.init_pool())
    assert calls == []

    for call in (
        lambda: journal.get_entry(uuid.uuid4()),
        lambda: notify._get_item(uuid.uuid4(), with_file=False),
        lambda: service_health.set_state("x", None, True, None),
    ):
        with pytest.raises(HTTPException) as error:
            asyncio.run(call())
        assert error.value.status_code == 503

    assert asyncio.run(service_health.get_states()) is None
    assert asyncio.run(service_health.get_events("x")) is None
    assert asyncio.run(service_health.uptime_percent(["x"])) is None
    assert asyncio.run(service_health._persist([])) is None


def test_a_record_becomes_json_ready_values():
    id = uuid.uuid4()
    assert db.row(
        {
            "id": id,
            "amount": Decimal("12.50"),
            "day": date(2026, 12, 23),
            "at": datetime(2026, 12, 23, 9, 30, tzinfo=UTC),
            "tags": ["a"],
            "note": None,
        }
    ) == {
        "id": str(id),
        "amount": 12.5,
        "day": "2026-12-23",
        "at": "2026-12-23T09:30:00+00:00",
        "tags": ["a"],
        "note": None,
    }


def test_only_the_shared_module_opens_a_pool():
    openers = [
        path.relative_to(APP).as_posix()
        for path in APP.rglob("*.py")
        if re.search(r"\bcreate_pool\(", path.read_text(encoding="utf-8"))
    ]
    assert openers == ["db.py"]
