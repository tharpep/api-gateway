import base64
import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import settings
from app.routers import vault

URL = "http://vault.test"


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
    monkeypatch.setattr(settings, "vault_sazed_key", "")
    app = FastAPI()
    app.include_router(vault.router, prefix="/vault")
    client = TestClient(app)

    def use(response=None, error=None):
        fake = FakeClient(response, error)
        monkeypatch.setattr(vault, "get_client", lambda: fake)
        return fake

    client.use = use
    return client


def ok(result):
    return httpx.Response(200, json={"result": json.dumps(result)})


def test_capture_posts_capture_verb_with_capture_key(http):
    """Capture answers 201 with the parsed result and sends only the capture key."""
    fake = http.use(ok({"path": "inbox/a.md", "captured": True}))
    r = http.post("/vault/capture", json={"content": "hello", "source": "phone-1"})
    assert r.status_code == 201
    assert r.json() == {"path": "inbox/a.md", "captured": True}
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/capture"
    assert kwargs["json"] == {"content": "hello", "source": "phone-1"}
    assert kwargs["headers"] == {"X-Vault-Key": "capture-key"}
    assert kwargs["timeout"] == 20.0


def test_capture_source_defaults_to_console(http):
    """A body without a source is captured from the console."""
    fake = http.use(ok({"path": "inbox/a.md", "captured": True}))
    assert http.post("/vault/capture", json={"content": "x"}).status_code == 201
    assert fake.calls[0][1]["json"]["source"] == "console"


def test_capture_sends_capture_id_only_when_given(http):
    """A capture_id goes to the service; without one the args stay as an older service expects."""
    fake = http.use(ok({"path": "inbox/a.md", "captured": True}))
    body = {"content": "x", "capture_id": "a1b2c3d4-e5f6"}
    assert http.post("/vault/capture", json=body).status_code == 201
    assert fake.calls[0][1]["json"] == {
        "content": "x",
        "source": "console",
        "capture_id": "a1b2c3d4-e5f6",
    }
    assert http.post("/vault/capture", json={"content": "x"}).status_code == 201
    assert fake.calls[1][1]["json"] == {"content": "x", "source": "console"}


def test_capture_sends_a_return_date_only_when_given(http):
    """A return date goes to the service as text; without one an older service still answers."""
    fake = http.use(ok({"path": "inbox/a.md", "captured": True}))
    body = {"content": "x", "back_on": "2027-01-02"}
    assert http.post("/vault/capture", json=body).status_code == 201
    assert fake.calls[0][1]["json"]["back_on"] == "2027-01-02"
    assert http.post("/vault/capture", json={"content": "x", "back_on": None}).status_code == 201
    assert "back_on" not in fake.calls[1][1]["json"]
    assert http.post("/vault/capture", json=body | {"back_on": "soon"}).status_code == 422
    assert len(fake.calls) == 2


def test_notes_posts_notes_verb_with_read_key(http):
    """Notes passes folders, query, limit and offset, and sends only the read key."""
    fake = http.use(ok({"notes": [{"path": "notes/a.md"}], "total": 1}))
    r = http.get(
        "/vault/notes",
        params={"folder": ["inbox", "claude"], "q": "milk", "limit": 5, "offset": 10},
    )
    assert r.status_code == 200
    assert r.json() == {"notes": [{"path": "notes/a.md"}], "total": 1}
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/notes"
    assert kwargs["json"] == {
        "folders": ["inbox", "claude"],
        "query": "milk",
        "limit": 5,
        "offset": 10,
    }
    assert kwargs["headers"] == {"X-Vault-Key": "read-key"}
    assert kwargs["timeout"] == 20.0


KB = "http://kb.test"
NEAR = {"path": "notes/a.md", "line": "a backpack", "from_page": True}


class TwoServices:
    """Answers the KB service's calls with one response and the notes service's with another."""

    def __init__(self, near):
        self.near = near
        self.asked = []
        self.listed = []

    async def post(self, url, **kwargs):
        if not url.startswith(KB):
            self.listed.append(kwargs["json"])
            return ok({"notes": [], "total": 0})
        self.asked.append((url, kwargs))
        if isinstance(self.near, Exception):
            raise self.near
        self.near.request = httpx.Request("POST", url)
        return self.near


@pytest.fixture
def two(http, monkeypatch):
    monkeypatch.setattr(settings, "kb_service_url", KB)
    monkeypatch.setattr(settings, "kb_service_key", "kb-key")

    def use(near):
        fake = TwoServices(near)
        monkeypatch.setattr(vault, "get_client", lambda: fake)
        return fake

    return use


def test_notes_close_in_meaning_are_passed_to_the_notes_service(http, two):
    """The KB service is asked with its own key, and its score stays out of the listing."""
    fake = two(httpx.Response(200, json={"notes": [NEAR | {"score": 0.5}]}))
    params = {"q": " luggage ", "meaning": "true", "topic": "Trips", "folder": ["inbox", "notes"]}
    assert http.get("/vault/notes", params=params).status_code == 200
    url, kwargs = fake.asked[0]
    assert url == f"{KB}/v1/kb/notes/search"
    assert kwargs["json"] == {"query": "luggage", "topic": "Trips"}
    assert kwargs["headers"] == {"X-API-Key": "kb-key"}
    assert fake.listed[0]["near"] == [NEAR]


@pytest.mark.parametrize(
    "near",
    [
        httpx.Response(200, json={"unexpected": 1}),
        httpx.Response(200, text="not json"),
        httpx.Response(502, json={"detail": "Search by meaning failed"}),
        httpx.Response(503, json={"detail": "Search by meaning is off"}),
        httpx.Response(404),
        httpx.ConnectError("down"),
        httpx.ReadTimeout("slow"),
    ],
)
def test_a_search_answers_by_words_when_meaning_fails(http, two, near):
    """Whatever the KB service does, the notes service still gets the plain search."""
    fake = two(near)
    assert http.get("/vault/notes", params={"q": "bag", "meaning": "true"}).status_code == 200
    assert len(fake.asked) == 1
    assert "near" not in fake.listed[0]


def test_a_notes_service_that_refuses_near_is_asked_again_by_words(http, two, monkeypatch):
    """A notes service from before `near` answers 400, and the search still works."""
    fake = two(httpx.Response(200, json={"notes": [NEAR]}))
    real = fake.post

    async def post(url, **kwargs):
        answer = await real(url, **kwargs)
        return httpx.Response(400, json={"error": "near"}) if "near" in kwargs["json"] else answer

    monkeypatch.setattr(fake, "post", post)
    r = http.get("/vault/notes", params={"q": "bag", "meaning": "true"})
    assert r.json() == {"notes": [], "total": 0}
    assert ["near" in body for body in fake.listed] == [True, False]


def test_the_notes_service_is_told_when_nothing_is_close(http, two):
    """An empty answer is passed on, so the notes service can leave out its near misses."""
    fake = two(httpx.Response(200, json={"notes": []}))
    assert http.get("/vault/notes", params={"q": "bag", "meaning": "true"}).status_code == 200
    assert fake.listed[0]["near"] == []


@pytest.mark.parametrize(
    "params",
    [{"q": "bag"}, {"meaning": "true"}, {"q": " ", "meaning": "true"}]
    + [{"q": "bag", "meaning": "true", "folder": "claude"}],
)
def test_the_kb_service_is_asked_only_for_a_search_of_the_users_notes(http, two, params):
    """A plain search, a listing and a search of the agents' notes send no words out."""
    fake = two(httpx.Response(200, json={"notes": [NEAR]}))
    assert http.get("/vault/notes", params=params).status_code == 200
    assert fake.asked == []


def test_meaning_is_skipped_without_a_kb_service(http, two, monkeypatch):
    """With no KB service configured the search is by words."""
    fake = two(httpx.Response(200, json={"notes": [NEAR]}))
    monkeypatch.setattr(settings, "kb_service_url", "")
    assert http.get("/vault/notes", params={"q": "bag", "meaning": "true"}).status_code == 200
    assert fake.asked == [] and "near" not in fake.listed[0]


def test_notes_defaults(http):
    """Without a query string the service gets no folders, an empty query, limit 50, offset 0."""
    fake = http.use(ok({"notes": [], "total": 0}))
    assert http.get("/vault/notes").status_code == 200
    assert fake.calls[0][1]["json"] == {"folders": [], "query": "", "limit": 50, "offset": 0}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"content": ""},
        {"content": "x" * 100001},
        {"content": "x", "source": "Console"},
        {"content": "x", "source": "1console"},
        {"content": "x", "source": "a" * 51},
        {"content": "x", "source": ""},
        {"content": "x", "capture_id": "short"},
        {"content": "x", "capture_id": "a" * 65},
        {"content": "x", "capture_id": "has space1"},
    ],
)
def test_capture_refuses_invalid_body(http, body):
    """A body outside the contract is a 422 and never reaches the service."""
    fake = http.use(ok({}))
    assert http.post("/vault/capture", json=body).status_code == 422
    assert fake.calls == []


def test_capture_accepts_the_limits(http):
    """100000 characters and a 50-character source are inside the contract."""
    http.use(ok({"path": "p", "captured": True}))
    body = {"content": "x" * 100000, "source": "a" * 50}
    assert http.post("/vault/capture", json=body).status_code == 201


@pytest.mark.parametrize(
    "params",
    [
        {"folder": "elsewhere"},
        {"folder": ["inbox", "elsewhere"]},
        {"q": "x" * 201},
        {"limit": 0},
        {"limit": 201},
        {"offset": -1},
    ],
)
def test_notes_refuses_invalid_query(http, params):
    """A query outside the contract is a 422 and never reaches the service."""
    fake = http.use(ok({}))
    assert http.get("/vault/notes", params=params).status_code == 422
    assert fake.calls == []


def test_notes_accepts_the_limits(http):
    """Limit 200, offset 0 and a 200-character query are inside the contract."""
    http.use(ok({"notes": [], "total": 0}))
    params = {"limit": 200, "offset": 0, "q": "x" * 200, "folder": "notes"}
    assert http.get("/vault/notes", params=params).status_code == 200


REWRITE = {"path": "inbox/a.md", "content": "new text", "version": "v1"}
FILE = {
    "path": "inbox/a.md",
    "topic": "cooking",
    "reason": "a recipe",
    "kind": "recipe",
    "filer": "sazed",
}
MOVE = {"path": "inbox/a.md", "topic": "cooking"}
MARK = {"path": "inbox/a.md", "pinned": True}

ROUTES = [
    ("post", "/vault/capture", {"json": {"content": "x"}}),
    ("get", "/vault/notes", {}),
    ("get", "/vault/note", {"params": {"path": "inbox/a.md"}}),
    ("put", "/vault/note", {"json": REWRITE}),
    ("delete", "/vault/note", {"params": {"path": "inbox/a.md"}}),
    ("get", "/vault/topics", {}),
    ("post", "/vault/file", {"json": FILE}),
    ("post", "/vault/move", {"json": MOVE}),
    ("post", "/vault/mark", {"json": MARK}),
]


@pytest.mark.parametrize(("method", "path", "kwargs"), ROUTES)
def test_unset_url_is_503(http, monkeypatch, method, path, kwargs):
    """Without VAULT_URL no request goes out."""
    fake = http.use(ok({}))
    monkeypatch.setattr(settings, "vault_url", "")
    assert getattr(http, method)(path, **kwargs).status_code == 503
    assert fake.calls == []


@pytest.mark.parametrize(
    ("method", "path", "kwargs", "key"),
    [
        ("post", "/vault/capture", {"json": {"content": "x"}}, "vault_capture_key"),
        ("get", "/vault/notes", {}, "vault_api_key"),
        ("get", "/vault/note", {"params": {"path": "inbox/a.md"}}, "vault_api_key"),
        ("put", "/vault/note", {"json": REWRITE}, "vault_capture_key"),
        ("delete", "/vault/note", {"params": {"path": "inbox/a.md"}}, "vault_capture_key"),
        ("get", "/vault/topics", {}, "vault_api_key"),
        ("post", "/vault/file", {"json": FILE}, "vault_api_key"),
        ("post", "/vault/move", {"json": MOVE}, "vault_capture_key"),
        ("post", "/vault/mark", {"json": MARK}, "vault_capture_key"),
    ],
)
def test_unset_key_is_503(http, monkeypatch, method, path, kwargs, key):
    """Each route needs its own key; the other route's key does not stand in."""
    fake = http.use(ok({}))
    monkeypatch.setattr(settings, key, "")
    assert getattr(http, method)(path, **kwargs).status_code == 503
    assert fake.calls == []


@pytest.mark.parametrize(("method", "path", "kwargs"), ROUTES)
def test_connect_error_is_503(http, method, path, kwargs):
    """A refused connection is a 503."""
    http.use(error=httpx.ConnectError("down"))
    assert getattr(http, method)(path, **kwargs).status_code == 503


@pytest.mark.parametrize(("method", "path", "kwargs"), ROUTES)
def test_timeout_is_504(http, method, path, kwargs):
    """A timeout is a 504."""
    http.use(error=httpx.ReadTimeout("slow"))
    assert getattr(http, method)(path, **kwargs).status_code == 504


@pytest.mark.parametrize(("method", "path", "kwargs"), ROUTES)
def test_service_403_carries_refused_text(http, method, path, kwargs):
    """The service's refusal becomes a 403 whose detail is the refused text."""
    http.use(httpx.Response(403, json={"refused": "write gate: not under claude/"}))
    r = getattr(http, method)(path, **kwargs)
    assert r.status_code == 403
    assert r.json()["detail"] == "write gate: not under claude/"


@pytest.mark.parametrize(("method", "path", "kwargs"), ROUTES)
def test_service_400_carries_error_text(http, method, path, kwargs):
    """The service's 400 keeps its error text as detail."""
    http.use(httpx.Response(400, json={"error": "bad folder"}))
    r = getattr(http, method)(path, **kwargs)
    assert r.status_code == 400
    assert r.json()["detail"] == "bad folder"


@pytest.mark.parametrize("status", [401, 404, 500, 503])
@pytest.mark.parametrize(("method", "path", "kwargs"), ROUTES)
def test_other_errors_are_502(http, method, path, kwargs, status):
    """Any other status at or above 400, including the service's 401, is a 502."""
    http.use(httpx.Response(status, json={"error": "x"}))
    assert getattr(http, method)(path, **kwargs).status_code == 502


def test_note_posts_note_verb_with_read_key(http):
    """Reading a note passes the path and sends only the read key."""
    fake = http.use(ok({"path": "inbox/a.md", "content": "hi", "version": "v1"}))
    r = http.get("/vault/note", params={"path": "inbox/a.md"})
    assert r.status_code == 200
    assert r.json() == {"path": "inbox/a.md", "content": "hi", "version": "v1"}
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/note"
    assert kwargs["json"] == {"path": "inbox/a.md"}
    assert kwargs["headers"] == {"X-Vault-Key": "read-key"}


def test_rewrite_posts_rewrite_verb_with_capture_key(http):
    """Rewriting a note passes path, content and version and sends only the capture key."""
    fake = http.use(ok({"path": "inbox/a.md", "version": "v2"}))
    r = http.put("/vault/note", json=REWRITE)
    assert r.status_code == 200
    assert r.json() == {"path": "inbox/a.md", "version": "v2"}
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/rewrite"
    assert kwargs["json"] == REWRITE
    assert kwargs["headers"] == {"X-Vault-Key": "capture-key"}


def test_discard_posts_discard_verb_with_capture_key(http):
    """Discarding a note passes the path, sends only the capture key and answers 200."""
    fake = http.use(ok({"path": "inbox/a.md", "discarded": True}))
    r = http.delete("/vault/note", params={"path": "inbox/a.md"})
    assert r.status_code == 200
    assert r.json() == {"path": "inbox/a.md", "discarded": True}
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/discard"
    assert kwargs["json"] == {"path": "inbox/a.md"}
    assert kwargs["headers"] == {"X-Vault-Key": "capture-key"}


@pytest.mark.parametrize(("method", "path", "kwargs"), ROUTES[2:])
def test_service_409_carries_conflict_text(http, method, path, kwargs):
    """The service's conflict becomes a 409 whose detail is the conflict text."""
    http.use(httpx.Response(409, json={"conflict": "version changed"}))
    r = getattr(http, method)(path, **kwargs)
    assert r.status_code == 409
    assert r.json()["detail"] == "version changed"


@pytest.mark.parametrize(
    ("method", "kwargs"),
    [
        ("get", {}),
        ("get", {"params": {"path": ""}}),
        ("get", {"params": {"path": "x" * 301}}),
        ("delete", {}),
        ("delete", {"params": {"path": ""}}),
        ("delete", {"params": {"path": "x" * 301}}),
        ("put", {"json": {}}),
        ("put", {"json": {**REWRITE, "path": ""}}),
        ("put", {"json": {**REWRITE, "path": "x" * 301}}),
        ("put", {"json": {**REWRITE, "content": ""}}),
        ("put", {"json": {**REWRITE, "content": "x" * 100001}}),
        ("put", {"json": {"path": "a.md", "content": "x"}}),
        ("put", {"json": {**REWRITE, "version": ""}}),
        ("put", {"json": {**REWRITE, "version": "v" * 65}}),
    ],
)
def test_note_refuses_invalid_input(http, method, kwargs):
    """A path, body or version outside the contract is a 422 and never reaches the service."""
    fake = http.use(ok({}))
    assert getattr(http, method)("/vault/note", **kwargs).status_code == 422
    assert fake.calls == []


def test_note_accepts_the_limits(http):
    """A 300-character path, 100000 characters of content and a 64-character version pass."""
    http.use(ok({"path": "p"}))
    body = {"path": "p" * 300, "content": "x" * 100000, "version": "v" * 64}
    assert http.put("/vault/note", json=body).status_code == 200
    assert http.get("/vault/note", params={"path": "p" * 300}).status_code == 200
    assert http.delete("/vault/note", params={"path": "p" * 300}).status_code == 200


@pytest.mark.parametrize("payload", [{"result": "not json"}, {"nothing": 1}])
def test_unreadable_success_is_502(http, payload):
    """A 200 whose body is not the documented envelope is a 502."""
    http.use(httpx.Response(200, json=payload))
    assert http.get("/vault/notes").status_code == 502


def test_notes_sends_no_topic_without_the_query(http):
    """Without a topic query the body has no topic key."""
    fake = http.use(ok({"notes": [], "total": 0}))
    assert http.get("/vault/notes").status_code == 200
    assert "topic" not in fake.calls[0][1]["json"]


def test_notes_sends_the_topic_query(http):
    """A topic query is passed to the service as topic."""
    fake = http.use(ok({"notes": [], "total": 0}))
    assert http.get("/vault/notes", params={"topic": "cooking"}).status_code == 200
    assert fake.calls[0][1]["json"]["topic"] == "cooking"


def test_notes_refuses_a_long_topic(http):
    """A 41-character topic is a 422 and never reaches the service."""
    fake = http.use(ok({}))
    assert http.get("/vault/notes", params={"topic": "t" * 41}).status_code == 422
    assert fake.calls == []


def test_topics_posts_topics_verb_with_read_key(http):
    """Topics sends an empty body and only the read key."""
    fake = http.use(ok({"topics": [{"topic": "cooking", "count": 2}]}))
    r = http.get("/vault/topics")
    assert r.status_code == 200
    assert r.json() == {"topics": [{"topic": "cooking", "count": 2}]}
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/topics"
    assert kwargs["json"] == {}
    assert kwargs["headers"] == {"X-Vault-Key": "read-key"}


def test_file_posts_file_under_verb_with_read_key(http):
    """Filing passes the five fields, sends only the read key and answers 200."""
    fake = http.use(ok({"path": "notes/cooking/a.md", "filed": True}))
    r = http.post("/vault/file", json=FILE)
    assert r.status_code == 200
    assert r.json() == {"path": "notes/cooking/a.md", "filed": True}
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/file_under"
    assert kwargs["json"] == FILE
    assert kwargs["headers"] == {"X-Vault-Key": "read-key"}


def test_file_kind_and_filer_default_empty(http):
    """A body without kind and filer sends both as empty strings."""
    fake = http.use(ok({"filed": True}))
    body = {"path": "inbox/a.md", "topic": "cooking", "reason": "a recipe"}
    assert http.post("/vault/file", json=body).status_code == 200
    assert fake.calls[0][1]["json"] == {**body, "kind": "", "filer": ""}


def test_file_forwards_image_text_when_set(http):
    """The text read in a note's images reaches file_under; empty, it is left out."""
    fake = http.use(ok({"filed": True}))
    assert http.post("/vault/file", json={**FILE, "image_text": "MILK 2.49"}).status_code == 200
    assert fake.calls[0][1]["json"] == {**FILE, "image_text": "MILK 2.49"}
    assert http.post("/vault/file", json={**FILE, "image_text": ""}).status_code == 200
    assert "image_text" not in fake.calls[1][1]["json"]


def test_move_posts_move_to_verb_with_capture_key(http):
    """Moving passes path and topic, sends only the capture key and answers 200."""
    fake = http.use(ok({"path": "notes/cooking/a.md", "moved": True}))
    r = http.post("/vault/move", json=MOVE)
    assert r.status_code == 200
    assert r.json() == {"path": "notes/cooking/a.md", "moved": True}
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/move_to"
    assert kwargs["json"] == MOVE
    assert kwargs["headers"] == {"X-Vault-Key": "capture-key"}


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/vault/file", {k: v for k, v in FILE.items() if k != "path"}),
        ("/vault/file", {**FILE, "path": ""}),
        ("/vault/file", {**FILE, "path": "x" * 301}),
        ("/vault/file", {**FILE, "topic": ""}),
        ("/vault/file", {**FILE, "topic": "t" * 41}),
        ("/vault/file", {**FILE, "reason": ""}),
        ("/vault/file", {**FILE, "reason": "r" * 301}),
        ("/vault/file", {**FILE, "kind": "k" * 21}),
        ("/vault/file", {**FILE, "filer": "f" * 21}),
        ("/vault/file", {**FILE, "image_text": "i" * 4001}),
        ("/vault/move", {"topic": "cooking"}),
        ("/vault/move", {**MOVE, "path": ""}),
        ("/vault/move", {**MOVE, "path": "x" * 301}),
        ("/vault/move", {**MOVE, "topic": ""}),
        ("/vault/move", {**MOVE, "topic": "t" * 41}),
    ],
)
def test_file_and_move_refuse_invalid_body(http, path, body):
    """A body outside the contract is a 422 and never reaches the service."""
    fake = http.use(ok({}))
    assert http.post(path, json=body).status_code == 422
    assert fake.calls == []


def test_file_and_move_accept_the_limits(http):
    """The longest path, topic, reason, kind and filer are inside the contract."""
    http.use(ok({"filed": True}))
    body = {
        "path": "p" * 300,
        "topic": "t" * 40,
        "reason": "r" * 300,
        "kind": "k" * 20,
        "filer": "f" * 20,
    }
    assert http.post("/vault/file", json=body).status_code == 200
    assert http.post("/vault/move", json={"path": "p" * 300, "topic": "t" * 40}).status_code == 200


def test_notes_sends_no_pinned_without_the_query(http):
    """Without a pinned query the body has no pinned key."""
    fake = http.use(ok({"notes": [], "total": 0}))
    assert http.get("/vault/notes").status_code == 200
    assert "pinned" not in fake.calls[0][1]["json"]


def test_notes_sends_pinned_true_with_the_query(http):
    """A pinned=true query is passed to the service as true."""
    fake = http.use(ok({"notes": [], "total": 0}))
    assert http.get("/vault/notes", params={"pinned": "true"}).status_code == 200
    assert fake.calls[0][1]["json"]["pinned"] is True


def test_notes_sends_the_back_filter_only_with_the_query(http):
    """A back=true query is passed to the service; without it the body has no back key."""
    fake = http.use(ok({"notes": [], "total": 0}))
    assert http.get("/vault/notes", params={"back": "true"}).status_code == 200
    assert http.get("/vault/notes").status_code == 200
    assert fake.calls[0][1]["json"]["back"] is True
    assert "back" not in fake.calls[1][1]["json"]


@pytest.mark.parametrize(
    "marks",
    [
        {"pinned": True},
        {"list": False},
        {"pinned": False, "list": True},
        {"back_on": "2027-01-02"},
        {"back_on": ""},
    ],
)
def test_mark_posts_mark_verb_with_capture_key(http, marks):
    """Mark sends path and exactly the given marks, with only the capture key."""
    fake = http.use(ok({"path": "inbox/a.md", **marks}))
    r = http.post("/vault/mark", json={"path": "inbox/a.md", **marks})
    assert r.status_code == 200
    assert r.json() == {"path": "inbox/a.md", **marks}
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/mark"
    assert kwargs["json"] == {"path": "inbox/a.md", **marks}
    assert kwargs["headers"] == {"X-Vault-Key": "capture-key"}


@pytest.mark.parametrize(
    "body",
    [
        {"pinned": True},
        {"path": "", "pinned": True},
        {"path": "x" * 301, "pinned": True},
        {"path": "inbox/a.md", "pinned": "true"},
        {"path": "inbox/a.md", "pinned": 1},
        {"path": "inbox/a.md", "list": "true"},
        {"path": "inbox/a.md", "list": 1},
        {"path": "inbox/a.md", "back_on": "soon"},
        {"path": "inbox/a.md", "back_on": "2027-02-30"},
        {"path": "inbox/a.md", "back_on": True},
        {"path": "inbox/a.md", "back_on": 0},
        {"path": "inbox/a.md", "back_on": "2027-01-02T00:00:00"},
    ],
)
def test_mark_refuses_invalid_body(http, body):
    """A missing path, a string or a number for a mark is a 422 and never reaches the service."""
    fake = http.use(ok({}))
    assert http.post("/vault/mark", json=body).status_code == 422
    assert fake.calls == []


IMAGE = "attachments/2026-12/abc12345-1.webp"
ATTACH = {"capture_id": "abc12345", "n": 1, "data": "UklGRg=="}


def test_attach_posts_attach_verb_with_capture_key(http):
    """Attach answers 201 with the service's JSON and sends only the capture key."""
    reply = {"path": IMAGE, "type": "image/webp", "bytes": 4}
    fake = http.use(ok(reply))
    r = http.post("/vault/attachments", json=ATTACH)
    assert r.status_code == 201
    assert r.json() == reply
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/attach"
    assert kwargs["json"] == ATTACH
    assert kwargs["headers"] == {"X-Vault-Key": "capture-key"}


@pytest.mark.parametrize(
    "body",
    [
        {k: v for k, v in ATTACH.items() if k != "data"},
        {**ATTACH, "capture_id": "short"},
        {**ATTACH, "capture_id": "has space1"},
        {**ATTACH, "n": 0},
        {**ATTACH, "n": 11},
        {**ATTACH, "data": ""},
        {**ATTACH, "data": "x" * 7_000_001},
    ],
)
def test_attach_refuses_invalid_body(http, body):
    """A body outside the contract is a 422 and never reaches the service."""
    fake = http.use(ok({}))
    assert http.post("/vault/attachments", json=body).status_code == 422
    assert fake.calls == []


def test_attach_accepts_seven_million_characters(http):
    """7,000,000 characters of data and n of 10 are inside the contract."""
    http.use(ok({"path": IMAGE}))
    body = {**ATTACH, "n": 10, "data": "x" * 7_000_000}
    assert http.post("/vault/attachments", json=body).status_code == 201


def test_attachment_returns_the_bytes_with_type_and_cache_headers(http):
    """The image comes back decoded, typed by the service, nosniff and cached as immutable."""
    fake = http.use(ok({"type": "image/webp", "data": base64.b64encode(b"RIFFimg").decode()}))
    r = http.get("/vault/attachment", params={"path": IMAGE})
    assert r.status_code == 200
    assert r.content == b"RIFFimg"
    assert r.headers["content-type"] == "image/webp"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "private, max-age=31536000, immutable"
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/attachment"
    assert kwargs["json"] == {"path": IMAGE}
    assert kwargs["headers"] == {"X-Vault-Key": "read-key"}


def test_a_missing_attachment_is_an_uncached_404(http):
    """The service's "no image at" refusal is a 404 that is never cached."""
    http.use(httpx.Response(403, json={"refused": f"no image at {IMAGE}"}))
    r = http.get("/vault/attachment", params={"path": IMAGE})
    assert r.status_code == 404
    assert r.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("w", [180, 1080])
def test_a_card_width_is_passed_through(http, w):
    """w reaches the service as width."""
    fake = http.use(ok({"type": "image/webp", "data": base64.b64encode(b"RIFFimg").decode()}))
    r = http.get("/vault/attachment", params={"path": IMAGE, "w": w})
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/webp"
    assert fake.calls[0][1]["json"] == {"path": IMAGE, "width": w}


@pytest.mark.parametrize("w", ["0", "160", "640", "2048", "abc"])
def test_any_other_width_is_a_422_that_never_reaches_the_service(http, w):
    """Only the two card widths are offered."""
    fake = http.use(ok({}))
    assert http.get("/vault/attachment", params={"path": IMAGE, "w": w}).status_code == 422
    assert fake.calls == []


def test_another_attachment_refusal_stays_403(http):
    """A refusal that is not a missing image keeps its 403."""
    http.use(httpx.Response(403, json={"refused": "not an attachment path"}))
    assert http.get("/vault/attachment", params={"path": IMAGE}).status_code == 403


@pytest.mark.parametrize(
    "path",
    [
        "inbox/a.md",
        "/attachments/2026-12/abc12345-1.webp",
        "attachments/2026-12/../../inbox/a.md",
        "attachments/2026-12/abc12345-11.webp",
        "attachments/2026-12/abc12345-1.svg",
        "attachments/2026-12/short-1.jpg",
    ],
)
def test_attachment_refuses_any_other_path(http, path):
    """A path outside the attachment pattern is a 422 and never reaches the service."""
    fake = http.use(ok({}))
    assert http.get("/vault/attachment", params={"path": path}).status_code == 422
    assert fake.calls == []


@pytest.mark.parametrize("result", [{"type": "image/png"}, {"type": "image/png", "data": "!!"}])
def test_an_unreadable_image_is_502(http, result):
    """A reply without base64 data is a 502."""
    http.use(ok(result))
    assert http.get("/vault/attachment", params={"path": IMAGE}).status_code == 502


@pytest.mark.parametrize(
    ("method", "path", "kwargs", "key"),
    [
        ("post", "/vault/attachments", {"json": ATTACH}, "vault_capture_key"),
        ("get", "/vault/attachment", {"params": {"path": IMAGE}}, "vault_api_key"),
    ],
)
def test_attachment_routes_need_their_key(http, monkeypatch, method, path, kwargs, key):
    """Attach needs the capture key and attachment the read key."""
    fake = http.use(ok({}))
    monkeypatch.setattr(settings, key, "")
    assert getattr(http, method)(path, **kwargs).status_code == 503
    assert fake.calls == []


def test_notes_and_note_pass_images_through(http):
    """The listing and one note keep the service's images list unchanged."""
    http.use(ok({"notes": [{"path": "inbox/a.md", "images": [IMAGE]}], "total": 1}))
    assert http.get("/vault/notes").json()["notes"][0]["images"] == [IMAGE]
    http.use(ok({"path": "inbox/a.md", "images": [IMAGE]}))
    assert http.get("/vault/note", params={"path": "inbox/a.md"}).json()["images"] == [IMAGE]


MERGE = {"paths": ["inbox/a.md", "notes/b/c.md"], "versions": ["v1", "v2"], "title": "Both"}
UNMERGE = {"path": "notes/b/both.md", "version": "v3"}
MERGE_ROUTES = [
    ("/vault/merge", MERGE, "merge", {**MERGE, "keep_originals": False}),
    ("/vault/unmerge", UNMERGE, "unmerge", UNMERGE),
]


@pytest.mark.parametrize(("path", "body", "verb", "sent"), MERGE_ROUTES)
def test_merge_and_unmerge_post_their_verb_with_capture_key(http, path, body, verb, sent):
    """Merge and unmerge pass their body through with only the capture key."""
    fake = http.use(ok({"path": "notes/b/both.md"}))
    r = http.post(path, json=body)
    assert r.status_code == 200
    assert r.json() == {"path": "notes/b/both.md"}
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/{verb}"
    assert kwargs["json"] == sent
    assert kwargs["headers"] == {"X-Vault-Key": "capture-key"}


@pytest.mark.parametrize(("path", "body", "verb", "sent"), MERGE_ROUTES)
def test_merge_routes_need_the_capture_key(http, monkeypatch, path, body, verb, sent):
    """Without the capture key the merge routes are a 503 and never reach the service."""
    fake = http.use(ok({}))
    monkeypatch.setattr(settings, "vault_capture_key", "")
    assert http.post(path, json=body).status_code == 503
    assert fake.calls == []


@pytest.mark.parametrize(("path", "body", "verb", "sent"), MERGE_ROUTES)
def test_merge_routes_carry_the_conflict_text(http, path, body, verb, sent):
    """A 409 from the service stays a 409 with its text, for the console's reload."""
    http.use(httpx.Response(409, json={"conflict": "inbox/a.md changed since it was opened"}))
    r = http.post(path, json=body)
    assert r.status_code == 409
    assert r.json()["detail"] == "inbox/a.md changed since it was opened"


@pytest.mark.parametrize(
    "body",
    [
        {**MERGE, "paths": ["inbox/a.md"]},
        {**MERGE, "title": ""},
        {**MERGE, "title": "t" * 121},
        {**MERGE, "keep_originals": "true"},
        {**MERGE, "paths": [f"inbox/{n}.md" for n in range(201)]},
        {**MERGE, "paths": ["inbox/a.md", "p" * 301]},
        {**MERGE, "versions": ["v1", "v" * 65]},
        {**MERGE, "paths": ["inbox/a.md", ""]},
    ],
)
def test_merge_refuses_invalid_body(http, body):
    """One note, a bad title, a string switch, over 200 notes or a long path or version is a 422."""
    fake = http.use(ok({}))
    assert http.post("/vault/merge", json=body).status_code == 422
    assert fake.calls == []


def test_notes_sends_full_only_with_the_query(http):
    """full=true asks the service for every body; without it the body has no full key."""
    fake = http.use(ok({"notes": [], "total": 0}))
    assert http.get("/vault/notes").status_code == 200
    assert "full" not in fake.calls[0][1]["json"]
    assert http.get("/vault/notes", params={"full": "true"}).status_code == 200
    assert fake.calls[1][1]["json"]["full"] is True


UNFILE = {"path": "notes/cooking/a.md", "version": "v7"}


@pytest.fixture
def sazed_key(monkeypatch):
    monkeypatch.setattr(settings, "vault_sazed_key", "sazed-key")


def test_file_sends_the_sazed_key_when_it_is_set(http, sazed_key):
    """With the Sazed key set, filing sends it and never the agent key."""
    fake = http.use(ok({"path": "notes/cooking/a.md", "filed": True}))
    assert http.post("/vault/file", json=FILE).status_code == 200
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/file_under"
    assert kwargs["headers"] == {"X-Vault-Key": "sazed-key"}


def test_file_sends_the_agent_key_without_the_sazed_key(http, monkeypatch):
    """With the Sazed key unset, filing falls back to the agent key."""
    monkeypatch.setattr(settings, "vault_sazed_key", "")
    fake = http.use(ok({"filed": True}))
    assert http.post("/vault/file", json=FILE).status_code == 200
    assert fake.calls[0][1]["headers"] == {"X-Vault-Key": "read-key"}


def test_unfile_posts_unfile_verb_with_the_sazed_key(http, sazed_key):
    """Unfile passes path and version, sends only the Sazed key and returns the result."""
    result = {"path": "inbox/a.md", "from": "notes/cooking/a.md", "version": "v8"}
    fake = http.use(ok(result))
    r = http.post("/vault/unfile", json=UNFILE)
    assert r.status_code == 200
    assert r.json() == result
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/unfile"
    assert kwargs["json"] == UNFILE
    assert kwargs["headers"] == {"X-Vault-Key": "sazed-key"}
    assert kwargs["timeout"] == 20.0


def test_unfile_without_the_sazed_key_is_503_and_makes_no_call(http, monkeypatch):
    """The agent key never stands in for the Sazed key on unfile."""
    monkeypatch.setattr(settings, "vault_sazed_key", "")
    fake = http.use(ok({}))
    r = http.post("/vault/unfile", json=UNFILE)
    assert r.status_code == 503
    assert r.json()["detail"] == "Sazed's vault key not configured"
    assert fake.calls == []


def test_unfile_without_the_vault_url_is_503(http, sazed_key, monkeypatch):
    """Without VAULT_URL no unfile request goes out."""
    fake = http.use(ok({}))
    monkeypatch.setattr(settings, "vault_url", "")
    assert http.post("/vault/unfile", json=UNFILE).status_code == 503
    assert fake.calls == []


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (409, {"conflict": "notes/cooking/a.md changed since it was filed"}),
        (409, {"conflict": "inbox/a.md is taken now"}),
        (403, {"refused": "no note at notes/cooking/a.md"}),
    ],
)
def test_unfile_carries_the_vault_reason(http, sazed_key, status, body):
    """A 409 or 403 from the vault keeps its status and its reason text."""
    http.use(httpx.Response(status, json=body))
    r = http.post("/vault/unfile", json=UNFILE)
    assert r.status_code == status
    assert r.json()["detail"] == next(iter(body.values()))


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"path": "notes/a.md"},
        {"version": "v1"},
        {**UNFILE, "path": ""},
        {**UNFILE, "path": "x" * 301},
        {**UNFILE, "version": ""},
        {**UNFILE, "version": "v" * 65},
    ],
)
def test_unfile_refuses_invalid_body(http, sazed_key, body):
    """A missing, empty or over-long path or version is a 422 and never reaches the service."""
    fake = http.use(ok({}))
    assert http.post("/vault/unfile", json=body).status_code == 422
    assert fake.calls == []


def test_unfile_accepts_the_limits(http, sazed_key):
    """The longest path and version are inside the contract."""
    http.use(ok({"path": "inbox/a.md"}))
    body = {"path": "x" * 300, "version": "v" * 64}
    assert http.post("/vault/unfile", json=body).status_code == 200


def test_due_links_are_read_with_the_read_key(http):
    fake = http.use(ok({"links": [{"url": "https://a.example/"}]}))
    assert http.get("/vault/links/due?limit=3").json() == {"links": [{"url": "https://a.example/"}]}
    url, kwargs = fake.calls[0]
    assert (url, kwargs["json"]) == (f"{URL}/v1/links_due", {"limit": 3})
    assert kwargs["headers"] == {"X-Vault-Key": "read-key"}


def test_a_link_is_kept_with_sazeds_key(http, monkeypatch):
    monkeypatch.setattr(settings, "vault_sazed_key", "sazed-key")
    fake = http.use(ok({"state": "ok"}))
    body = {"url": "https://a.example/", "state": "ok", "title": "T"}
    assert http.post("/vault/links", json=body).status_code == 200
    url, kwargs = fake.calls[0]
    assert url == f"{URL}/v1/put_link"
    assert kwargs["json"] == {**body, "line": "", "words": ""}
    assert kwargs["headers"] == {"X-Vault-Key": "sazed-key"}


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("links/0123456789abcdef0123.webp", 200),
        ("links/0123456789abcdef0123.json", 422),
        ("links/../attachments/x.webp", 422),
    ],
)
def test_a_link_picture_is_served_like_an_attachment(http, path, status):
    data = base64.b64encode(b"img").decode()
    http.use(ok({"type": "image/webp", "data": data}))
    assert http.get("/vault/attachment", params={"path": path}).status_code == status
