from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.finance import store
from app.routers import finance

TODAY = date(2026, 11, 30)
NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)


def account(name, group="cash", **over):
    base = {
        "id": uuid4(),
        "name": name,
        "ending": None,
        "institution": "Test Bank",
        "account_group": group,
        "owed": group in ("card", "loan"),
        "credit_limit": None,
        "statement_close_day": None,
        "statement_due_day": None,
        "feed_cadence_days": None,
        "feed_note": None,
        "active": True,
    }
    return {**base, **over}


def snapshot(acct, value, as_of, source_kind="entry", rejected=False):
    return {
        "id": uuid4(),
        "account_id": acct["id"],
        "value": Decimal(str(value)),
        "as_of": as_of,
        "source_kind": source_kind,
        "source_ref": None,
        "entered_by": "pryce",
        "confidence": None,
        "note": None,
        "superseded_by": None,
        "rejected_at": NOW if rejected else None,
        "created_at": NOW,
    }


def due(name, due_date, amount, **over):
    base = {
        "id": uuid4(),
        "charge_id": None,
        "account_id": None,
        "name": name,
        "kind": "charge",
        "due_date": due_date,
        "amount": amount,
        "approx": False,
        "statement_balance": None,
        "minimum_due": None,
        "scheduled_amount": None,
        "scheduled_on": None,
        "autopay": False,
        "source_kind": "schedule",
        "cadence": None,
        "charge_category": None,
        "charge_kind": None,
    }
    return {**base, **over}


@pytest.fixture
def api(monkeypatch):
    async def noop(*args, **kwargs):
        return None

    def no_pool():
        raise AssertionError("the routes never open a pool")

    monkeypatch.setattr(store, "get_pool", no_pool)
    monkeypatch.setattr(store, "ensure_dues", noop)
    monkeypatch.setattr(finance, "_today", lambda: TODAY)
    app = FastAPI()
    app.include_router(finance.router, prefix="/finance")
    client = TestClient(app)

    def stub(name, result=None, error=None):
        async def fake(*args, **kwargs):
            if error:
                raise error
            return result

        monkeypatch.setattr(store, name, fake)

    client.stub = stub
    return client


def test_upcoming_keeps_the_widget_shape_skips_null_amounts_and_sorts(api):
    """The compatibility shape holds, a null amount drops out, and dues sort by date."""
    rent = due(
        "Rent",
        date(2026, 12, 5),
        Decimal("900"),
        charge_id=uuid4(),
        cadence="monthly",
        charge_category="housing",
        charge_kind="bill",
        approx=True,
    )
    tax = due("Tax", date(2026, 12, 2), Decimal("40"), kind="statement")
    unknown = due(
        "Phone",
        date(2026, 12, 3),
        None,
        charge_id=uuid4(),
        cadence="monthly",
        charge_category="phone",
        charge_kind="bill",
    )
    api.stub("list_dues", [rent, unknown, tax])

    body = api.get("/finance/upcoming?days=30").json()

    assert [d["name"] for d in body] == ["Tax", "Rent"]
    assert body[0] == {
        "id": str(tax["id"]),
        "name": "Tax",
        "amount": 40.0,
        "frequency": "once",
        "due_date": "2026-12-02",
        "category": "statement",
        "type": "statement",
        "variable_amount": False,
    }
    assert body[1]["frequency"] == "monthly"
    assert body[1]["category"] == "housing"
    assert body[1]["type"] == "bill"

    everything = api.get("/finance/upcoming?days=30&unpriced=true").json()
    assert [(d["name"], d["amount"]) for d in everything] == [
        ("Tax", 40.0),
        ("Phone", None),
        ("Rent", 900.0),
    ]
    assert body[1]["variable_amount"] is True


def test_overview_assembles_accounts_figure_series_and_month(api):
    checking = account("Test Checking", feed_cadence_days=7)
    card = account("Test Card", "card")
    old = snapshot(checking, 100, date(2026, 11, 10))
    new = snapshot(checking, 250.5, date(2026, 11, 20))
    owed = snapshot(card, 50, date(2026, 11, 29))
    api.stub("list_accounts", [card, checking])
    api.stub("snapshots_for", [old, new, owed])
    api.stub("list_money_in", [{"received_on": date(2026, 11, 3), "amount": Decimal("300")}])
    api.stub("list_income", [{"amount": Decimal("1000"), "frequency": "biweekly"}])
    api.stub(
        "list_dues",
        [due("Gym", date(2026, 11, 28), Decimal("20")), due("Water", date(2026, 11, 29), None)],
    )

    body = api.get("/finance/overview").json()

    assert body["today"] == "2026-11-30"
    assert [a["name"] for a in body["accounts"]] == ["Test Checking", "Test Card"]
    first = body["accounts"][0]
    assert first["group"] == "cash"
    assert first["figure"] == {
        "snapshot_id": str(new["id"]),
        "value": 250.5,
        "as_of": "2026-11-20",
        "source_kind": "entry",
        "entered_by": "pryce",
        "age_days": 10,
    }
    assert first["stale"] is True
    assert body["accounts"][1]["stale"] is False
    assert body["net_worth"]["value"] == 200.5
    assert body["net_worth"]["accounts"] == 2
    assert body["net_worth"]["series"][-1] == {
        "date": "2026-11-30",
        "value": 200.5,
        "accounts": 2,
        "joined": ["Test Card"],
    }
    assert body["month"] == {
        "month": "2026-11",
        "money_in": 300.0,
        "expected_in": 2166.67,
        "money_out": 20.0,
        "unknown_out": 1,
    }
    assert len(body["dues"]) == 2


def test_overview_history_is_the_figure_on_each_snapshot_date(api):
    checking = account("Test Checking")
    api.stub("list_accounts", [checking])
    api.stub(
        "snapshots_for",
        [
            snapshot(checking, 100, date(2026, 11, 10)),
            snapshot(checking, 120, date(2026, 11, 20)),
            snapshot(checking, 999, date(2026, 11, 20), rejected=True),
        ],
    )
    api.stub("list_money_in", [])
    api.stub("list_income", [])
    api.stub("list_dues", [])

    history = api.get("/finance/overview").json()["accounts"][0]["history"]

    assert history == [
        {"date": "2026-11-10", "value": 100.0},
        {"date": "2026-11-20", "value": 120.0},
    ]


def test_history_keeps_the_latest_12_of_14_dates(api):
    checking = account("Test Checking")
    api.stub("list_accounts", [checking])
    api.stub(
        "snapshots_for",
        [snapshot(checking, 10 * n, date(2026, 11, n)) for n in range(1, 15)],
    )
    api.stub("list_money_in", [])
    api.stub("list_income", [])
    api.stub("list_dues", [])

    history = api.get("/finance/overview").json()["accounts"][0]["history"]

    assert [p["date"] for p in history] == [f"2026-11-{n:02d}" for n in range(3, 15)]
    assert history[0]["value"] == 30.0
    assert history[-1]["value"] == 140.0


def test_an_account_without_a_figure_has_empty_history(api):
    api.stub("list_accounts", [account("Test Checking")])
    api.stub("snapshots_for", [])

    assert api.get("/finance/accounts").json()[0]["history"] == []


def test_snapshot_for_a_missing_account_is_404(api):
    api.stub("add_snapshot", None)

    res = api.post(f"/finance/accounts/{uuid4()}/snapshots", json={"value": 10})

    assert res.status_code == 404


def test_snapshot_with_a_duplicate_source_is_409(api):
    api.stub("add_snapshot", error=store.Duplicate())

    res = api.post(
        f"/finance/accounts/{uuid4()}/snapshots",
        json={"value": 10, "source_kind": "screenshot", "source_ref": "shot-1"},
    )

    assert res.status_code == 409
    assert res.json()["detail"] == "already recorded"


def test_snapshot_defaults_as_of_to_today_and_returns_the_account(api, monkeypatch):
    acct = account("Test Checking")
    seen = {}

    async def add(account_id, fields):
        seen.update(fields)
        return snapshot(acct, 10, fields["as_of"])

    monkeypatch.setattr(store, "add_snapshot", add)
    api.stub("get_account", acct)
    api.stub("snapshots_for", [])

    res = api.post(f"/finance/accounts/{acct['id']}/snapshots", json={"value": 10})

    assert res.status_code == 201
    assert seen["as_of"] == TODAY
    assert seen["source_kind"] == "entry"
    assert res.json()["account"]["name"] == "Test Checking"


def test_correcting_a_missing_snapshot_is_404(api):
    api.stub("correct_snapshot", None)

    assert api.post(f"/finance/snapshots/{uuid4()}/correct", json={"value": 5}).status_code == 404


def test_correcting_a_rejected_snapshot_is_409(api):
    api.stub("correct_snapshot", error=store.AlreadyCorrected())

    res = api.post(f"/finance/snapshots/{uuid4()}/correct", json={"value": 5})

    assert res.status_code == 409
    assert res.json()["detail"] == "already corrected"


@pytest.mark.parametrize(
    "path, body",
    [
        ("/finance/accounts", {"name": "Test", "group": "crypto"}),
        ("/finance/charges", {"name": "Test", "billing_day": 32}),
        ("/finance/money-in", {"amount": 0, "label": "Test"}),
    ],
)
def test_bad_bodies_are_422(api, path, body):
    assert api.post(path, json=body).status_code == 422


def test_deleting_a_scheduled_due_is_409(api):
    api.stub("get_due", due("Gym", date(2026, 12, 1), Decimal("20"), charge_id=uuid4()))

    res = api.delete(f"/finance/dues/{uuid4()}")

    assert res.status_code == 409
    assert res.json()["detail"] == "a scheduled due follows its charge"


@pytest.mark.parametrize("path", ["/finance/budget", "/finance/subscriptions"])
def test_retired_routes_are_404(api, path):
    assert api.get(path).status_code == 404
