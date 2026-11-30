import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from app import mcp_server
from app.finance import store

TODAY = date(2026, 11, 30)
NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)


def account(name, group="cash", **over):
    base = {
        "id": uuid4(),
        "name": name,
        "ending": None,
        "institution": None,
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


CHECKING = account("Test checking", institution="Test Bank")
SAVINGS = account("Test savings")
CARD = account("Test card", "card")
RETIRED = account("Test retired", active=False)
ACCOUNTS = [CHECKING, SAVINGS, CARD]
TRAIL = snapshot(CHECKING, 100, date(2026, 11, 28))


@pytest.fixture
def db(monkeypatch):
    seen = {"added": [], "corrected": []}

    async def no_pool():
        raise AssertionError("the tools never open a pool")

    async def list_accounts(include_inactive):
        return [a for a in ACCOUNTS if include_inactive or a["active"]]

    async def snapshots_for(ids):
        return [TRAIL] if CHECKING["id"] in ids else []

    async def get_account(id):
        return next(a for a in [*ACCOUNTS, RETIRED] if a["id"] == id)

    async def add_snapshot(account_id, fields):
        seen["added"].append((account_id, dict(fields)))
        return {**snapshot(CHECKING, fields["value"], fields["as_of"], fields["source_kind"])}

    async def correct_snapshot(id, value, as_of, note):
        seen["corrected"].append((id, value, as_of, note))
        return snapshot(CHECKING, 100, TRAIL["as_of"], rejected=True), snapshot(
            CHECKING, value, as_of or TRAIL["as_of"], "edit"
        )

    monkeypatch.setattr(store, "get_pool", no_pool)
    monkeypatch.setattr(mcp_server.finance, "_today", lambda: TODAY)
    for fn in (list_accounts, snapshots_for, get_account, add_snapshot, correct_snapshot):
        monkeypatch.setattr(store, fn.__name__, fn)
    return seen


def test_account_resolves_by_id(db):
    found = asyncio.run(mcp_server._finance_account(str(SAVINGS["id"])))
    assert found["name"] == "Test savings"


def test_account_resolves_by_exact_name_ignoring_case(db):
    found = asyncio.run(mcp_server._finance_account("TEST CHECKING"))
    assert found["id"] == str(CHECKING["id"])


def test_account_resolves_by_unique_substring(db):
    found = asyncio.run(mcp_server._finance_account("sav"))
    assert found["id"] == str(SAVINGS["id"])


def test_ambiguous_substring_names_the_matches_and_the_accounts(db):
    with pytest.raises(ToolError) as err:
        asyncio.run(mcp_server._finance_account("test c"))
    assert "Test checking, Test card" in str(err.value)
    assert "accounts: Test checking, Test savings, Test card" in str(err.value)


def test_no_match_lists_the_active_accounts(db):
    with pytest.raises(ToolError) as err:
        asyncio.run(mcp_server._finance_account("chk"))
    assert str(err.value) == (
        "no account matches 'chk'; accounts: Test checking, Test savings, Test card"
    )


def test_inactive_account_does_not_match(db):
    with pytest.raises(ToolError):
        asyncio.run(mcp_server._finance_account("retired"))


def test_bad_as_of_is_refused_before_anything_is_written(db):
    with pytest.raises(ToolError, match="as_of must be YYYY-MM-DD"):
        asyncio.run(mcp_server.finance_add_balance("savings", 5, as_of="30/11/2026"))
    assert db["added"] == []


def test_add_balance_passes_plaid_source_and_claude_through(db):
    result = asyncio.run(
        mcp_server.finance_add_balance(
            "checking", 250.5, as_of="2026-11-29", source="plaid", note="from the feed"
        )
    )
    account_id, fields = db["added"][0]
    assert account_id == CHECKING["id"]
    assert fields["source_kind"] == "plaid"
    assert fields["entered_by"] == "claude"
    assert fields["value"] == 250.5
    assert fields["as_of"] == date(2026, 11, 29)
    assert fields["note"] == "from the feed"
    assert result["snapshot"]["source_kind"] == "plaid"


def test_add_balance_defaults_to_entry_and_today(db):
    asyncio.run(mcp_server.finance_add_balance("savings", 10))
    _, fields = db["added"][0]
    assert fields["source_kind"] == "entry"
    assert fields["as_of"] == TODAY


def test_correct_balance_replaces_the_current_figure(db):
    result = asyncio.run(mcp_server.finance_correct_balance("checking", 120, note="typo"))
    assert db["corrected"] == [(TRAIL["id"], 120.0, None, "typo")]
    assert result["snapshot"]["value"] == 120.0


def test_correct_balance_without_a_figure_is_an_error(db):
    with pytest.raises(ToolError, match="Test savings has no figure to correct"):
        asyncio.run(mcp_server.finance_correct_balance("savings", 5))
    assert db["corrected"] == []


def test_plaid_is_a_source_kind():
    from app.finance.types import SOURCE_KINDS

    assert "plaid" in SOURCE_KINDS
