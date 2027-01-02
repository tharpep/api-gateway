import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import http_client
from app.config import settings
from app.main import app

URL = "http://vault.test"

LIST = "0123456789ab"
OTHER = "ba9876543210"
ITEM = "0123456789abcdef0123"
NOTE = "inbox/a.md"
PAGE = "https://homes.example/maple"


class FakeClient:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        return self.response


@pytest.fixture
def http(monkeypatch):
    monkeypatch.setattr(settings, "vault_url", URL)
    monkeypatch.setattr(settings, "vault_api_key", "read-key")
    monkeypatch.setattr(settings, "vault_capture_key", "capture-key")
    monkeypatch.setattr(settings, "vault_sazed_key", "sazed-key")
    monkeypatch.setattr(settings, "api_key", "")
    client = TestClient(app)

    def use(response=None, error=None):
        fake = FakeClient(response, error)
        monkeypatch.setattr(http_client, "_client", fake)
        return fake

    client.use = use
    return client


def ok(result):
    return httpx.Response(200, json={"result": json.dumps(result)})


def exact(body):
    """JSON text, so that true is not 1 and 1500 is not 1500.0."""
    return json.dumps(body, sort_keys=True)


def only_call(fake):
    assert len(fake.calls) == 1
    url, kwargs = fake.calls[0]
    return url.removeprefix(f"{URL}/v1/"), kwargs


def change(*changes):
    return {"list": LIST, "changes": list(changes)}


NEW = {"name": "Places to rent"}
ANSWER = {"note": NOTE, "list": LIST}
PUT = {"path": NOTE, "list": LIST, "reason": "Because it is a place to rent"}
OFF = {"list": LIST, "item": ITEM}
START = {
    "path": NOTE,
    "others": ["notes/Home/a.md", "notes/Home/b.md"],
    "name": "Places to rent",
    "reason": "Because all three are places to rent",
}
WHOLE = {"list": LIST}
KEEPS = {
    "list": LIST,
    "one": "place",
    "many": "places",
    "facts": [
        {
            "key": "rent",
            "label": "Rent",
            "kind": "money",
            "unit": "a month",
            "better": "low",
        },
        {"key": "pets", "label": "Pets", "kind": "yes", "one": "pets", "no": "no pets"},
    ],
    "steps": [{"name": "To see"}, {"name": "Gone", "out": True}],
}
FACTS = {
    "url": PAGE,
    "facts": {
        "rent": {"kind": "money", "value": 1500},
        "size": {"kind": "number", "value": 52.5},
        "floor": {"kind": "number", "value": 1},
        "none": {"kind": "number", "value": 0},
        "pets": {"kind": "yes", "value": True},
        "lift": {"kind": "yes", "value": False},
        "area": {"kind": "words", "value": "1500"},
        "visit": {"kind": "date", "value": "2027-01-09"},
        "deposit": {"kind": "money", "value": None},
    },
}

ROUTES = [
    ("get", "/vault/lists", None, "lists", "vault_api_key"),
    ("post", "/vault/lists", NEW, "list_new", "vault_capture_key"),
    (
        "post",
        "/vault/lists/change",
        change({"do": "clear"}),
        "list_change",
        "vault_capture_key",
    ),
    ("post", "/vault/lists/answer", ANSWER, "list_answer", "vault_capture_key"),
    ("post", "/vault/lists/put", PUT, "list_put", "vault_sazed_key"),
    ("post", "/vault/lists/off", OFF, "list_off", "vault_sazed_key"),
    ("post", "/vault/lists/keeps", KEEPS, "list_keeps", "vault_sazed_key"),
    ("post", "/vault/lists/start", START, "list_start", "vault_sazed_key"),
    ("post", "/vault/lists/stop", WHOLE, "list_stop", "vault_sazed_key"),
    ("post", "/vault/lists/undo", WHOLE, "list_undo", "vault_capture_key"),
    ("post", "/vault/links/facts", FACTS, "put_facts", "vault_sazed_key"),
]
SAZED_ONLY = [
    "/vault/lists/put",
    "/vault/lists/off",
    "/vault/lists/keeps",
    "/vault/lists/start",
    "/vault/lists/stop",
]


def send(http, method, path, body):
    return http.request(method.upper(), path, **({} if body is None else {"json": body}))


@pytest.mark.parametrize(("method", "path", "body", "verb", "key"), ROUTES)
def test_each_route_sends_its_verb_key_and_exact_body(http, method, path, body, verb, key):
    """One call, to the verb, with that route's key and the body as sent."""
    result = {"answered": verb}
    fake = http.use(ok(result))
    r = send(http, method, path, body)
    assert r.status_code == (201 if verb == "list_new" else 200)
    assert r.json() == result
    called, kwargs = only_call(fake)
    assert called == verb
    assert exact(kwargs["json"]) == exact(body or {})
    assert kwargs["headers"] == {"X-Vault-Key": getattr(settings, key)}
    assert kwargs["timeout"] == 20.0


@pytest.mark.parametrize(("method", "path", "body", "verb", "key"), ROUTES)
def test_unset_url_is_503(http, monkeypatch, method, path, body, verb, key):
    """Without VAULT_URL no request goes out."""
    fake = http.use(ok({}))
    monkeypatch.setattr(settings, "vault_url", "")
    assert send(http, method, path, body).status_code == 503
    assert fake.calls == []


@pytest.mark.parametrize(
    ("method", "path", "body", "verb", "key"),
    [route for route in ROUTES if route[3] != "put_facts"],
)
def test_a_route_without_its_key_is_503(http, monkeypatch, method, path, body, verb, key):
    """No other key stands in, so the agent and capture keys never reach a Sazed verb."""
    fake = http.use(ok({}))
    monkeypatch.setattr(settings, key, "")
    assert send(http, method, path, body).status_code == 503
    assert fake.calls == []


@pytest.mark.parametrize("path", SAZED_ONLY)
def test_a_sazed_route_says_which_key_is_missing(http, monkeypatch, path):
    """The 503 reads as unfile's does."""
    http.use(ok({}))
    monkeypatch.setattr(settings, "vault_sazed_key", "")
    body = next(route[2] for route in ROUTES if route[1] == path)
    r = http.post(path, json=body)
    assert r.status_code == 503
    assert r.json()["detail"] == "Sazed's vault key not configured"


def test_link_facts_use_the_agent_key_without_the_sazed_key(http, monkeypatch):
    """put_facts picks its key as put_link does."""
    monkeypatch.setattr(settings, "vault_sazed_key", "")
    fake = http.use(ok({"facts": 9}))
    assert http.post("/vault/links/facts", json=FACTS).status_code == 200
    assert only_call(fake)[1]["headers"] == {"X-Vault-Key": "read-key"}


@pytest.mark.parametrize(("status", "field"), [(409, "conflict"), (403, "refused"), (400, "error")])
@pytest.mark.parametrize(("method", "path", "body", "verb", "key"), ROUTES)
def test_the_notes_service_refusal_is_passed_on(http, method, path, body, verb, key, status, field):
    """A 409, 403 or 400 keeps its status and its text."""
    http.use(httpx.Response(status, json={field: f"no list {LIST}"}))
    r = send(http, method, path, body)
    assert r.status_code == status
    assert r.json()["detail"] == f"no list {LIST}"


CHANGES = [
    {"do": "add", "text": "Oat milk"},
    {"do": "set", "item": ITEM, "step": 0},
    {"do": "set", "item": ITEM, "on": None},
    {"do": "set", "item": ITEM, "on": "2027-01-09"},
    {"do": "set", "item": ITEM, "step": 2, "on": "2027-01-09", "note": "At 11."},
    {"do": "set", "item": ITEM, "note": None},
    {"do": "set", "item": ITEM, "facts": {"rent": None}},
    {"do": "set", "item": ITEM, "facts": {"pets": True, "lift": False}},
    {"do": "set", "item": ITEM, "facts": {"rent": 1500, "size": 52.5, "floor": 1, "n": 0}},
    {"do": "set", "item": ITEM, "facts": {"area": "1500", "visit": "2027-01-09"}},
    {"do": "set", "item": f"{ITEM}-2", "step": 1},
    {"do": "remove", "item": ITEM},
    {"do": "remove", "item": f"{ITEM}-999"},
    {"do": "move", "item": ITEM, "to": OTHER},
    {"do": "clear"},
    {"do": "rename", "name": "Flats"},
    {"do": "setup", "one": "flat"},
    {"do": "setup", "view": None},
    {"do": "setup", "away": False},
    {
        "do": "setup",
        "one": "place",
        "many": "places",
        "facts": [{"key": "rent", "label": "Rent", "kind": "money"}],
        "steps": [{"name": "To see"}, {"name": "Gone", "out": True}],
        "view": "cards",
        "away": True,
    },
    {"do": "back"},
    {"do": "back", "item": ITEM},
    {"do": "seen"},
]


@pytest.mark.parametrize("one", CHANGES, ids=exact)
def test_a_change_reaches_the_service_exactly_as_sent(http, one):
    """A sent null stays, a left-out field stays out, and no value changes its type."""
    fake = http.use(ok({"id": LIST}))
    assert http.post("/vault/lists/change", json=change(one)).status_code == 200
    assert exact(only_call(fake)[1]["json"]) == exact(change(one))


def test_fifty_changes_go_in_one_call_in_order(http):
    """The most changes one call takes arrive together and in order."""
    body = change(*({"do": "add", "text": f"line {n}"} for n in range(50)))
    fake = http.use(ok({"id": LIST}))
    assert http.post("/vault/lists/change", json=body).status_code == 200
    assert only_call(fake)[1]["json"] == body


def test_an_ask_answered_with_none_sends_a_null_list(http):
    """None of these reaches the service as a null, not as a missing list."""
    fake = http.use(ok({"list": None}))
    r = http.post("/vault/lists/answer", json={"note": NOTE, "list": None})
    assert r.status_code == 200
    assert r.json() == {"list": None}
    assert only_call(fake)[1]["json"] == {"note": NOTE, "list": None}


@pytest.mark.parametrize(
    "body",
    [
        {"list": LIST},
        {"list": LIST, "one": "place"},
        {"list": LIST, "facts": [{"key": "rent", "label": "Rent", "kind": "money"}]},
        {"list": LIST, "steps": [{"name": "To see"}, {"name": "Seen"}]},
    ],
    ids=exact,
)
def test_keeps_sends_only_what_was_sent(http, body):
    """No default is added for a field or for a part of a fact or a step."""
    fake = http.use(ok({"id": LIST}))
    assert http.post("/vault/lists/keeps", json=body).status_code == 200
    assert exact(only_call(fake)[1]["json"]) == exact(body)


def refused(http, path, body):
    fake = http.use(ok({}))
    r = http.post(path, json=body)
    assert r.status_code == 422, r.text
    assert fake.calls == []


@pytest.mark.parametrize("count", [0, 51])
def test_too_few_or_too_many_changes_are_422(http, count):
    """A call takes 1 to 50 changes."""
    refused(http, "/vault/lists/change", change(*[{"do": "clear"}] * count))


@pytest.mark.parametrize(
    "one",
    [
        {"do": "drop"},
        {"do": "SET", "item": ITEM},
        {"item": ITEM},
        {"do": "add"},
        {"do": "set", "step": 1},
        {"do": "remove"},
        {"do": "move", "item": ITEM},
        {"do": "move", "to": OTHER},
        {"do": "rename"},
        {"do": "set", "item": ITEM, "on": "soon"},
    ],
    ids=exact,
)
def test_an_unknown_or_incomplete_change_is_422(http, one):
    """`do` picks the model, and each model has its required fields."""
    refused(http, "/vault/lists/change", change(one))


@pytest.mark.parametrize(
    "one",
    [
        {"do": "add", "text": "Oat milk", "item": ITEM},
        {"do": "set", "item": ITEM, "stage": 1},
        {"do": "remove", "item": ITEM, "to": OTHER},
        {"do": "move", "item": ITEM, "to": OTHER, "step": 1},
        {"do": "clear", "item": ITEM},
        {"do": "rename", "name": "Flats", "one": "flat"},
        {"do": "setup", "name": "Flats"},
        {"do": "back", "to": OTHER},
        {"do": "seen", "item": ITEM},
    ],
    ids=exact,
)
def test_a_change_with_an_extra_field_is_422(http, one):
    """A field that belongs to another change is refused, not dropped."""
    refused(http, "/vault/lists/change", change(one))


def test_one_bad_change_refuses_the_whole_call(http):
    """A good change beside a bad one does not go on alone."""
    refused(http, "/vault/lists/change", change({"do": "clear"}, {"do": "drop"}))


BAD_LISTS = ["", "0123456789a", "0123456789abc", "0123456789AB", "0123456789ag", "../inbox/a.md"]


@pytest.mark.parametrize("bad", BAD_LISTS)
@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/vault/lists/change", change({"do": "clear"})),
        ("/vault/lists/answer", ANSWER),
        ("/vault/lists/put", PUT),
        ("/vault/lists/off", OFF),
        ("/vault/lists/keeps", KEEPS),
        ("/vault/lists/stop", WHOLE),
        ("/vault/lists/undo", WHOLE),
    ],
)
def test_a_malformed_list_id_is_422(http, path, body, bad):
    """A list id is 12 lowercase hex characters."""
    refused(http, path, {**body, "list": bad})


@pytest.mark.parametrize("bad", BAD_LISTS)
def test_a_malformed_list_to_move_to_is_422(http, bad):
    """The target of a move is a list id too."""
    refused(http, "/vault/lists/change", change({"do": "move", "item": ITEM, "to": bad}))


@pytest.mark.parametrize(
    "bad",
    [
        "",
        ITEM[:-1],
        f"{ITEM}0",
        ITEM.upper(),
        f"{ITEM[:-1]}g",
        f"{ITEM}-",
        f"{ITEM}-a",
        f"{ITEM}-1000",
    ],
)
@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/vault/lists/off", lambda item: {**OFF, "item": item}),
        ("/vault/lists/change", lambda item: change({"do": "set", "item": item, "step": 1})),
        ("/vault/lists/change", lambda item: change({"do": "remove", "item": item})),
        ("/vault/lists/change", lambda item: change({"do": "move", "item": item, "to": OTHER})),
    ],
    ids=["off", "set", "remove", "move"],
)
def test_a_malformed_item_id_is_422(http, path, body, bad):
    """An item id is 20 lowercase hex characters, with at most a three-digit repeat number."""
    refused(http, path, body(bad))


@pytest.mark.parametrize("reason", ["", "r" * 301])
def test_a_reason_outside_1_to_300_is_422(http, reason):
    """The reason a link landed is bounded."""
    refused(http, "/vault/lists/put", {**PUT, "reason": reason})


@pytest.mark.parametrize(
    "bad",
    [
        {"others": ["notes/a.md"]},
        {"others": [f"notes/{n}.md" for n in range(12)]},
        {"others": ["notes/a.md", ""]},
        {"others": ["notes/a.md", "x" * 301]},
        {"path": ""},
        {"name": ""},
        {"name": "n" * 121},
        {"reason": ""},
        {"reason": "r" * 301},
    ],
)
def test_a_start_outside_its_bounds_is_422(http, bad):
    """A list starts from 3 to 12 notes, with a short name and reason."""
    refused(http, "/vault/lists/start", {**START, **bad})


@pytest.mark.parametrize("reason", ["r", "r" * 300])
def test_a_reason_at_its_limits_is_sent(http, reason):
    """1 and 300 characters are inside the contract."""
    fake = http.use(ok({}))
    assert http.post("/vault/lists/put", json={**PUT, "reason": reason}).status_code == 200
    assert only_call(fake)[1]["json"]["reason"] == reason


@pytest.mark.parametrize("bad", ["", "x" * 301])
@pytest.mark.parametrize(
    ("path", "body", "field"),
    [("/vault/lists/answer", ANSWER, "note"), ("/vault/lists/put", PUT, "path")],
)
def test_an_empty_or_long_note_path_is_422(http, path, body, field, bad):
    """A note path is bounded as on the other vault routes."""
    refused(http, path, {**body, field: bad})


FILE = {"path": NOTE, "topic": "homes", "reason": "a place", "kind": "link", "filer": "sazed"}


def test_file_sends_maybe_lists_only_when_given(http):
    """Without maybe_lists, or with null, an older notes service still answers."""
    fake = http.use(ok({"filed": True}))
    given = {**FILE, "maybe_lists": [LIST, OTHER]}
    for body in (given, FILE, {**FILE, "maybe_lists": None}):
        assert http.post("/vault/file", json=body).status_code == 200
    assert [kwargs["json"] for _, kwargs in fake.calls] == [given, FILE, FILE]


def test_file_sends_four_maybe_lists(http):
    """Four ids are inside the contract, and image_text stays left out."""
    fake = http.use(ok({"filed": True}))
    body = {**FILE, "maybe_lists": [LIST, OTHER, "a" * 12, "b" * 12]}
    assert http.post("/vault/file", json=body).status_code == 200
    assert only_call(fake)[1]["json"] == body


@pytest.mark.parametrize(
    "ids",
    [[LIST] * 5, ["0123456789AB"], [LIST, "short"], [""], LIST],
    ids=["five", "uppercase", "one-bad", "empty-id", "not-a-list"],
)
def test_file_refuses_bad_maybe_lists(http, ids):
    """At most 4 well-formed list ids."""
    refused(http, "/vault/file", {**FILE, "maybe_lists": ids})
