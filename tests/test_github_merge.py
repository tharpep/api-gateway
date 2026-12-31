"""Merge, revert and deploys through the HTTP routes, with GitHub faked at the shared client."""

import itertools
import json
import re
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import http_client
from app.config import settings
from app.routers import github

A, B, C, MERGE = "a" * 40, "b" * 40, "c" * 40, "d" * 40
COMMITS = {A: 0, B: 10, C: 20}
MOVED = "Head branch was modified. Review and try the merge again."
_numbers = itertools.count(1)


def when(minute: float) -> str:
    return (datetime(2026, 12, 1, 10) + timedelta(minutes=minute)).isoformat() + "Z"


def instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class GitHub:
    """One repository's REST and GraphQL answers, filtered as GitHub filters them."""

    def __init__(self):
        self.repo = f"acme/site{next(_numbers)}"
        self.default_branch = "main"
        self.runs: list[dict] = []
        self.deployments: list[dict] = []
        self.statuses: dict[int, list[dict]] = {}
        self.sent: list[tuple[str, str, object]] = []
        self.stray: list[str] = []
        self.delete: object = httpx.Response(204)
        self.graphql: httpx.Response | None = None
        self.ids = itertools.count(100)
        repo = {"full_name": self.repo}
        self.pr = {
            "number": 7,
            "node_id": "PR_node7",
            "title": "feat: add a thing",
            "state": "open",
            "body": "## Summary\n- Adds a thing",
            "user": {"login": "someone"},
            "head": {"ref": "feature/x", "sha": B, "repo": repo},
            "base": {"ref": "main", "repo": repo},
            "draft": False,
            "mergeable": True,
            "merge_commit_sha": None,
            "additions": 12,
            "deletions": 3,
            "changed_files": 2,
            "merged": False,
            "merged_at": None,
            "created_at": when(0),
            "html_url": f"https://github.com/{self.repo}/pull/7",
        }

    def run(
        self,
        sha,
        outcome="success",
        *,
        start=None,
        seconds=150,
        name="Deploy to Homelab",
        event="push",
        branch="main",
    ) -> dict:
        start = COMMITS[sha] + 1 if start is None else start
        number = next(self.ids)
        done = outcome not in ("queued", "in_progress", "waiting", "pending", "requested")
        run = {
            "id": number,
            "workflow_id": name,
            "name": name,
            "event": event,
            "status": "completed" if done else outcome,
            "conclusion": outcome if done else None,
            "head_branch": branch,
            "head_sha": sha,
            "created_at": when(start),
            "run_started_at": when(start),
            "updated_at": when(start + seconds / 60),
            "html_url": f"https://github.com/{self.repo}/actions/runs/{number}",
        }
        self.runs.append(run)
        return {"at": run["updated_at"], "url": run["html_url"]}

    def deployment(
        self, sha, *states, start=None, environment="Production", link="log_url"
    ) -> dict:
        start = COMMITS[sha] + 1 if start is None else start
        number = next(self.ids)
        url = f"https://logs.example.test/{number}"
        self.deployments.append(
            {
                "id": number,
                "sha": sha,
                "ref": sha,
                "environment": environment,
                "created_at": when(start),
                "updated_at": when(start + len(states)),
            }
        )
        statuses = [
            {"state": state, "created_at": when(start + 2.5 * (i + 1)), link: url}
            for i, state in enumerate(states)
        ]
        self.statuses[number] = statuses[::-1]
        done = [s["created_at"] for s in statuses if s["state"] == "success"]
        return {"at": done[-1] if done else None, "url": url}

    def commit(self, sha: str) -> dict:
        author = {"date": when(COMMITS[sha])}
        older = [s for s, m in COMMITS.items() if m < COMMITS[sha]]
        return {
            "sha": sha,
            "commit": {"author": author, "committer": author, "message": "work"},
            "author": author,
            "committer": author,
            "parents": [{"sha": s} for s in older[-1:]],
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        method, path = request.method, request.url.path
        query = dict(request.url.params)
        self.sent.append((method, path, body))
        if method == "POST" and path == "/graphql":
            return self.graphql or self.reverted(body)
        root = f"/repos/{self.repo}"
        sub = path[len(root) :] if path.startswith(root) else None
        if method == "PUT" and sub == "/pulls/7/merge":
            if body.get("sha") != self.pr["head"]["sha"]:
                return httpx.Response(409, json={"message": MOVED})
            return httpx.Response(200, json={"merged": True, "sha": MERGE})
        if method == "DELETE" and sub == f"/git/refs/heads/{self.pr['head']['ref']}":
            if isinstance(self.delete, Exception):
                raise self.delete
            return self.delete
        if method == "GET" and sub is not None:
            found = self.read(sub, query)
            if found is not None:
                return httpx.Response(200, json=found)
        self.stray.append(f"{method} {path}")
        return httpx.Response(404, json={"message": "Not Found"})

    def read(self, sub: str, query: dict):
        if sub == "":
            return {"full_name": self.repo, "default_branch": self.default_branch}
        if sub == "/pulls/7":
            return self.pr
        if sub == "/pulls/8":
            return {**self.pr, "number": 8, "head": {**self.pr["head"], "sha": C}}
        if sub == "/actions/runs":
            return self.page_of_runs(query, self.runs)
        if sub == "/actions/workflows":
            names = sorted({r["name"] for r in self.runs})
            return {"workflows": [{"id": n, "name": n} for n in names]}
        if match := re.fullmatch(r"/actions/workflows/(.+)/runs", sub):
            own = [r for r in self.runs if r["workflow_id"] == match[1]]
            return self.page_of_runs(query, own)
        if sub == "/deployments":
            found = [
                d
                for d in self.deployments
                if all(d[k] == query[k] for k in ("sha", "ref", "environment") if k in query)
            ]
            return self.page(query, found)
        if match := re.fullmatch(r"/deployments/(\d+)/statuses", sub):
            return self.statuses[int(match[1])]
        if sub == "/commits":
            return [self.commit(s) for s in reversed(list(COMMITS))]
        if match := re.fullmatch(r"(?:/git)?/commits/([0-9a-f]{40})", sub):
            return self.commit(match[1])
        if match := re.fullmatch(r"/compare/([0-9a-f]{40})\.\.\.([0-9a-f]{40})", sub):
            gap = COMMITS[match[2]] - COMMITS[match[1]]
            status = "ahead" if gap > 0 else "behind" if gap < 0 else "identical"
            return {"status": status, "ahead_by": max(gap, 0), "behind_by": max(-gap, 0)}
        return None

    @staticmethod
    def page(query: dict, items: list[dict]) -> list[dict]:
        size, number = int(query.get("per_page", 30)), int(query.get("page", 1))
        newest = sorted(items, key=lambda i: i["created_at"], reverse=True)
        return newest[(number - 1) * size : number * size]

    def page_of_runs(self, query: dict, runs: list[dict]) -> dict:
        found = [
            r
            for r in runs
            if query.get("branch", r["head_branch"]) == r["head_branch"]
            and query.get("head_sha", r["head_sha"]) == r["head_sha"]
            and query.get("event", r["event"]) == r["event"]
            and query.get("status", r["status"]) in (r["status"], r["conclusion"])
        ]
        return {"total_count": len(found), "workflow_runs": self.page(query, found)}

    def reverted(self, body: dict) -> httpx.Response:
        new = {
            "number": 8,
            "url": f"https://github.com/{self.repo}/pull/8",
            "title": "revert: add a thing",
            "headRefOid": C,
            "isDraft": False,
        }
        return httpx.Response(200, json={"data": {"revertPullRequest": {"revertPullRequest": new}}})

    def calls(self, method: str) -> list[tuple[str, object]]:
        return [(path, body) for m, path, body in self.sent if m == method]


@pytest.fixture
def gh(monkeypatch):
    fake = GitHub()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    monkeypatch.setattr(http_client, "_client", client)
    monkeypatch.setattr(settings, "github_token", "tok")
    yield fake
    assert fake.stray == []


@pytest.fixture
def api(gh):
    app = FastAPI()
    app.include_router(github.router, prefix="/github")
    client = TestClient(app, raise_server_exceptions=False)
    base = f"/github/repos/{gh.repo}"

    def call(method: str, path: str, **kwargs) -> httpx.Response:
        return client.request(method, base + path, **kwargs)

    return call


def merge_bodies(gh) -> list[object]:
    return [body for _, body in gh.calls("PUT")]


def test_a_head_that_moved_past_the_given_sha_is_not_merged(gh, api):
    """The body's sha is what GitHub gets, and its refusal is a 409 with its reason."""
    resp = api("PUT", "/pulls/7/merge", json={"sha": A})

    assert merge_bodies(gh) == [{"merge_method": "squash", "sha": A}]
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == MOVED
    assert gh.calls("DELETE") == []


@pytest.mark.parametrize("kwargs", [{}, {"json": {"sha": B}}], ids=["no body", "head sha"])
def test_a_merge_squashes_that_head_and_deletes_the_branch(gh, api, kwargs):
    """Without a body the route merges the current head as before; with the head's sha, too."""
    resp = api("PUT", "/pulls/7/merge", **kwargs)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"merged": True, "sha": MERGE, "url": gh.pr["html_url"]}
    assert merge_bodies(gh) == [{"merge_method": "squash", "sha": B}]
    assert [path for path, _ in gh.calls("DELETE")] == [
        f"/repos/{gh.repo}/git/refs/heads/feature/x"
    ]


def test_a_branch_named_with_a_hash_deletes_that_branch_only(gh, api):
    """Unescaped, `feature/x#1` would be cut at the hash and delete `feature/x`."""
    gh.pr["head"]["ref"] = "feature/x#1"

    assert api("PUT", "/pulls/7/merge", json={"sha": B}).status_code == 200
    assert [path for path, _ in gh.calls("DELETE")] == [
        f"/repos/{gh.repo}/git/refs/heads/feature/x#1"
    ]


@pytest.mark.parametrize("sha", ["", "abc1234"])
def test_a_sha_that_is_not_40_hex_merges_nothing(gh, api, sha):
    """A broken sha never falls back to merging whatever the head is now."""
    resp = api("PUT", "/pulls/7/merge", json={"sha": sha})

    assert 400 <= resp.status_code < 500, resp.text
    assert merge_bodies(gh) in ([], [{"merge_method": "squash", "sha": sha}])


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(422, json={"message": "Reference does not exist"}),
        httpx.Response(403, json={"message": "Protected branch"}),
        httpx.ConnectError("unreachable"),
        httpx.ReadTimeout("slow"),
    ],
    ids=["422", "403", "unreachable", "timeout"],
)
def test_a_branch_that_cannot_be_deleted_leaves_the_merge_a_success(gh, api, failure):
    """Once GitHub merged, the branch delete never turns the answer into an error."""
    gh.delete = failure

    resp = api("PUT", "/pulls/7/merge", json={"sha": B})

    assert resp.status_code == 200, resp.text
    assert resp.json()["merged"] is True
    assert resp.json()["sha"] == MERGE


def test_the_pull_request_read_adds_node_id_and_keeps_its_fields(gh, api):
    """Every field the route had is still there, next to node_id."""
    resp = api("GET", "/pulls/7")

    assert resp.status_code == 200, resp.text
    expected = {
        "number": 7,
        "node_id": "PR_node7",
        "title": "feat: add a thing",
        "state": "open",
        "body": "## Summary\n- Adds a thing",
        "author": "someone",
        "head": "feature/x",
        "head_sha": B,
        "base": "main",
        "draft": False,
        "mergeable": True,
        "merge_commit_sha": None,
        "additions": 12,
        "deletions": 3,
        "changed_files": 2,
        "merged": False,
        "merged_at": None,
        "created_at": when(0),
        "url": gh.pr["html_url"],
    }
    assert expected.items() <= resp.json().items()


def merged(gh) -> None:
    gh.pr.update(state="closed", merged=True, merged_at=when(30), merge_commit_sha=MERGE)


def test_revert_opens_a_pull_request_ready_for_review(gh, api):
    """revertPullRequest gets the node_id, title and body, never as a draft, and answers 201."""
    merged(gh)

    resp = api("POST", "/pulls/7/revert", json={"title": "revert: a thing", "body": "Reverts #7"})

    assert resp.status_code == 201, resp.text
    assert resp.json() == {
        "number": 8,
        "url": f"https://github.com/{gh.repo}/pull/8",
        "title": "revert: add a thing",
        "head_sha": C,
    }
    [(path, sent)] = gh.calls("POST")
    assert path == "/graphql"
    assert "revertPullRequest" in sent["query"]
    wire = json.dumps(sent)
    for value in ("PR_node7", "revert: a thing", "Reverts #7"):
        assert value in wire
    assert not re.search(r'draft\\?"?\s*:\s*true', wire, re.IGNORECASE)


@pytest.mark.parametrize("state", ["open", "closed"])
def test_revert_of_a_pull_request_that_is_not_merged_is_409(gh, api, state):
    """An open or closed-unmerged pull request has nothing to take back."""
    gh.pr["state"] = state

    resp = api("POST", "/pulls/7/revert", json={"title": None, "body": None})

    assert resp.status_code == 409, resp.text
    assert gh.calls("POST") == []


@pytest.mark.parametrize(
    "refusal",
    [
        httpx.Response(
            200,
            json={
                "data": {"revertPullRequest": None},
                "errors": [{"type": "UNPROCESSABLE", "message": "Cannot be reverted cleanly"}],
            },
        ),
        httpx.Response(403, json={"message": "Cannot be reverted cleanly"}),
    ],
    ids=["errors in a 200", "403"],
)
def test_github_refusing_the_revert_is_409_with_its_reason(gh, api, refusal):
    """A GraphQL error or an HTTP refusal is never reported as an opened pull request."""
    merged(gh)
    gh.graphql = refusal

    resp = api("POST", "/pulls/7/revert", json={"title": None, "body": None})

    assert resp.status_code == 409, resp.text
    assert "Cannot be reverted cleanly" in resp.json()["detail"]


def deploys(api, **params) -> dict:
    resp = api("GET", "/deploys", params=params)
    assert resp.status_code == 200, resp.text
    assert set(resp.json()) == {"by_itself", "minutes", "state", "at", "url"}
    return resp.json()


def add(gh, kind: str, sha: str, outcome: str) -> dict:
    if kind == "run":
        conclusion = {"ok": "success", "failed": "failure", "running": "in_progress"}
        return gh.run(sha, conclusion[outcome])
    states = {"ok": ["success"], "failed": ["failure"], "running": ["pending", "in_progress"]}
    return gh.deployment(sha, *states[outcome])


SCENARIOS = {
    "live": ([(B, "ok")], "live", 0),
    "running after an older success": ([(A, "ok"), (B, "running")], "running", None),
    "failed after an older success": ([(A, "ok"), (B, "failed")], "failed", 1),
    "failed then a newer success": ([(B, "failed"), (C, "ok")], "live", 1),
    "failed then a newer one running": ([(B, "failed"), (C, "running")], "running", None),
    "live whatever a newer one did": ([(B, "ok"), (C, "failed")], "live", 0),
    "only an older deploy": ([(A, "ok")], "none", None),
    "none of its own, newer success": ([(A, "failed"), (C, "ok")], "live", 1),
    "none of its own, newer failed": ([(A, "ok"), (C, "failed")], "failed", 1),
    "none of its own, newer running": ([(A, "ok"), (C, "running")], "running", None),
}


@pytest.mark.parametrize("kind", ["run", "deployment"])
@pytest.mark.parametrize(("history", "state", "decides"), SCENARIOS.values(), ids=SCENARIOS)
def test_the_state_of_a_sha(gh, api, kind, history, state, decides):
    """A sha reads its own newest deploy, a newer one only as the contract says, never older."""
    added = [add(gh, kind, sha, outcome) for sha, outcome in history]

    answer = deploys(api, sha=B, branch="main")

    assert answer["state"] == state
    assert answer["by_itself"] is True
    if state == "live":
        assert instant(answer["at"]) == instant(added[decides]["at"])
    if state == "failed":
        assert answer["url"] == added[decides]["url"]
    if state == "none":
        assert (answer["at"], answer["url"]) == (None, None)


@pytest.mark.parametrize("kind", ["run", "deployment"])
def test_without_a_sha_the_newest_deploy_decides(gh, api, kind):
    """An older success does not hide that the newest deploy failed."""
    add(gh, kind, A, "ok")
    newest = add(gh, kind, C, "failed")

    answer = deploys(api, branch="main")

    assert (answer["state"], answer["url"]) == ("failed", newest["url"])


@pytest.mark.parametrize("outcome", ["queued", "waiting", "cancelled", "timed_out", "skipped"])
def test_a_run_that_did_not_succeed_is_never_live(gh, api, outcome):
    """Queued and waiting are running, cancelled and timed out failed, skipped is not live."""
    gh.run(A)
    gh.run(B, outcome)

    state = deploys(api, sha=B)["state"]

    expected = {
        "queued": {"running"},
        "waiting": {"running"},
        "cancelled": {"failed"},
        "timed_out": {"failed"},
        "skipped": {"none", "failed", "running"},
    }
    assert state in expected[outcome]


def test_a_later_failed_run_of_the_same_sha_replaces_its_success(gh, api):
    """A sha's newest deploy decides, also when an earlier one of the same sha succeeded."""
    gh.run(B)
    again = gh.run(B, "failure", start=15, event="workflow_dispatch")

    answer = deploys(api, sha=B)

    assert (answer["state"], answer["url"]) == ("failed", again["url"])


@pytest.mark.parametrize(
    ("states", "state", "link"),
    [
        (["success", "inactive"], "live", "log_url"),
        (["in_progress", "error"], "failed", "log_url"),
        (["failure"], "failed", "target_url"),
        (["queued"], "running", "log_url"),
        (["inactive"], "running", "log_url"),
    ],
    ids=["superseded", "error", "target_url", "queued", "inactive only"],
)
def test_a_deployment_reads_its_newest_status(gh, api, states, state, link):
    """The newest status decides, inactive is live only after a success, the link has a fallback."""
    own = gh.deployment(B, *states, link=link)

    answer = deploys(api, sha=B)

    assert answer["state"] == state
    if state == "live":
        assert instant(answer["at"]) == instant(own["at"])
    if state == "failed":
        assert answer["url"] == own["url"]


def test_what_is_not_a_production_deploy_of_this_branch_counts_for_nothing(gh, api):
    """CI, pull request runs, other branches and preview environments never make a sha live."""
    gh.run(B, name="CI")
    gh.run(B, name="Deploy preview", event="pull_request")
    gh.run(C, branch="dev")
    gh.deployment(B, "success", environment="Preview")

    assert deploys(api, sha=B, branch="main") == {
        "by_itself": False,
        "minutes": None,
        "state": "none",
        "at": None,
        "url": None,
    }


def test_a_newer_success_elsewhere_does_not_lift_a_failure(gh, api):
    """Only a newer deploy on the same branch turns a failed sha live."""
    own = gh.run(B, "failure")
    gh.run(C, branch="dev")
    gh.run(C, name="CI")
    gh.deployment(C, "success", environment="Preview")

    answer = deploys(api, sha=B, branch="main")

    assert (answer["state"], answer["url"]) == ("failed", own["url"])


def test_a_repository_with_neither_kind_of_deploy(gh, api):
    """No runs and no deployments: it does not go live by itself, and nothing is known."""
    assert deploys(api, sha=B) == {
        "by_itself": False,
        "minutes": None,
        "state": "none",
        "at": None,
        "url": None,
    }


@pytest.mark.parametrize(
    ("event", "by_itself"), [("workflow_dispatch", False), ("workflow_run", True)]
)
def test_a_hand_started_deploy_counts_for_state_but_not_by_itself(gh, api, event, by_itself):
    """Only push and workflow_run say the repository goes live by itself; names match any case."""
    own = gh.run(B, event=event, name="Production DEPLOY")

    answer = deploys(api, sha=B)

    assert (answer["by_itself"], answer["state"]) == (by_itself, "live")
    assert instant(answer["at"]) == instant(own["at"])


def test_without_a_branch_the_default_branch_is_read(gh, api):
    """A repository that releases from another branch is not answered from main."""
    gh.default_branch = "release"
    own = gh.run(B, "failure", branch="release")
    gh.run(C, branch="main")

    answer = deploys(api, sha=B)

    assert (answer["state"], answer["url"]) == ("failed", own["url"])
    assert deploys(api, sha=B, branch="main")["state"] == "live"


@pytest.mark.parametrize(("seconds", "minutes"), [(150, 3), (20, 1)])
def test_minutes_is_the_successful_runs_time_rounded_up(gh, api, seconds, minutes):
    """Failed and unfinished runs do not stretch the estimate, and it is at least 1."""
    gh.run(A, seconds=seconds)
    gh.run(B, seconds=seconds)
    gh.run(C, "failure", seconds=3600)
    gh.run(C, "in_progress", start=25, seconds=1800)

    assert deploys(api, sha=C)["minutes"] == minutes


def test_minutes_is_unknown_before_any_run_succeeded(gh, api):
    """With only a running deploy there is no time to go by."""
    gh.run(B, "in_progress")

    answer = deploys(api, sha=B)

    assert (answer["by_itself"], answer["minutes"]) == (True, None)
