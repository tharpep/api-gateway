"""Whether a commit is live, read from a repository's deploy runs and production deployments."""

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from statistics import median

import httpx
from fastapi import HTTPException

DEPLOY_EVENTS = ("push", "workflow_run", "workflow_dispatch")
AUTOMATIC_EVENTS = ("push", "workflow_run")
NOT_A_DEPLOY = ("skipped", "neutral")
MAX_STATUS_READS = 5
TIMED_RUNS = 5
LONGEST_RUN = 6 * 3600
HEX = set("0123456789abcdef")

Outcome = tuple[str, str | None, str | None]


class Needs(Exception):
    """One more read decides: a deployment's statuses, a compare of two commits, or the commit."""

    def __init__(self, deployment: int | None = None, compare: tuple[str, str] | None = None):
        self.deployment = deployment
        self.compare = compare


@dataclass
class _Deploy:
    source: object
    sha: str
    created: datetime
    run: dict | None = None
    deployment: int | None = None
    names_branch: bool = True


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _seconds(run: dict) -> float:
    started = run.get("run_started_at") or run["created_at"]
    return (_time(run["updated_at"]) - _time(started)).total_seconds()


def _on_branch(deployment: dict, branch: str) -> bool:
    ref = deployment.get("ref") or ""
    return ref == branch or not ref or (len(ref) == 40 and set(ref) <= HEX)


def _run_outcome(run: dict) -> Outcome:
    if run["status"] != "completed" or not run.get("conclusion"):
        return "running", None, None
    if run["conclusion"] == "success":
        return "live", run["updated_at"], None
    return "failed", None, run.get("html_url")


def _deployment_outcome(history: list[dict]) -> Outcome:
    newest = history[0] if history else {"state": "pending"}
    if newest["state"] in ("success", "inactive"):
        won = next((s for s in history if s["state"] == "success"), None)
        if won:
            return "live", won["created_at"], None
    if newest["state"] in ("failure", "error"):
        return "failed", None, newest.get("log_url") or newest.get("target_url") or None
    return "running", None, None


def _decide(
    deploys: list[_Deploy],
    sha: str,
    since: datetime,
    dated: dict[str, datetime],
    outcome: Callable[[_Deploy], Outcome | None],
    contains: Callable[[_Deploy], bool],
) -> Outcome | None:
    own = next((d for d in deploys if d.sha == sha), None)
    result = outcome(own) if own else None
    if result and result[0] != "failed":
        return result
    running = failed = None
    for deploy in deploys:
        if deploy.sha == sha or dated[deploy.sha] <= since or not contains(deploy):
            continue
        newer = outcome(deploy)
        if not newer:
            continue
        if newer[0] == "live":
            return newer
        if newer[0] == "running":
            running = running or newer
        else:
            failed = failed or newer
    return running or result or failed


def _combine(outcomes: list[Outcome | None]) -> Outcome:
    found = [o for o in outcomes if o]
    for state in ("running", "failed"):
        for outcome in found:
            if outcome[0] == state:
                return outcome
    return max(found, key=lambda o: _time(o[1]), default=("none", None, None))


def read_deploys(
    runs: list[dict],
    deployments: list[dict],
    statuses: dict[int, list[dict] | None],
    branch: str,
    sha: str | None = None,
    committed: str | None = None,
    holds: dict[str, bool] | None = None,
) -> dict:
    """The deploy answer from GitHub's JSON; raises Needs for a read it lacks."""
    deploy_runs = sorted(
        (
            r
            for r in runs
            if "deploy" in (r.get("name") or "").lower() and r.get("event") in DEPLOY_EVENTS
        ),
        key=lambda r: _time(r["created_at"]),
        reverse=True,
    )
    production = [
        d
        for d in deployments
        if (d.get("environment") or "").lower() == "production" and _on_branch(d, branch)
    ]

    ran = {r["head_sha"] for r in deploy_runs}
    by_itself = any(r["event"] in AUTOMATIC_EVENTS for r in deploy_runs) or any(
        (d.get("creator") or {}).get("login") != "github-actions[bot]" or d["sha"] not in ran
        for d in production
    )
    took = [
        seconds
        for r in deploy_runs
        if r.get("conclusion") == "success" and (seconds := _seconds(r)) <= LONGEST_RUN
    ][:TIMED_RUNS]
    minutes = max(1, math.ceil(median(took) / 60)) if took else None

    deploys = [
        _Deploy(r.get("workflow_id") or r["name"], r["head_sha"], _time(r["created_at"]), run=r)
        for r in deploy_runs
        if r.get("conclusion") not in NOT_A_DEPLOY
    ] + [
        _Deploy(
            "deployment",
            d["sha"],
            _time(d["created_at"]),
            deployment=d["id"],
            names_branch=d.get("ref") == branch,
        )
        for d in production
    ]
    deploys.sort(key=lambda d: d.created, reverse=True)

    dated = {
        d["sha"]: _time(d["created_at"])
        for d in sorted(production, key=lambda d: _time(d["created_at"]), reverse=True)
    }
    for run in runs:
        stamp = (run.get("head_commit") or {}).get("timestamp") or run["created_at"]
        dated[run["head_sha"]] = _time(stamp)

    def outcome(deploy: _Deploy) -> Outcome | None:
        if deploy.run:
            return _run_outcome(deploy.run)
        if deploy.deployment not in statuses:
            raise Needs(deploy.deployment)
        history = statuses[deploy.deployment]
        return None if history is None else _deployment_outcome(history)

    def contains(deploy: _Deploy) -> bool:
        if deploy.names_branch:
            return True
        if deploy.sha not in (holds or {}):
            raise Needs(compare=(sha, deploy.sha))
        return holds[deploy.sha]

    state, at, url = "none", None, None
    if deploys:
        sha = sha or deploys[0].sha
        if sha in dated:
            since = dated[sha]
        elif committed:
            since = _time(committed)
        else:
            raise Needs()
        own = {d.source for d in deploys if d.sha == sha}
        sources = dict.fromkeys(d.source for d in deploys if not own or d.source in own)
        grouped = ([d for d in deploys if d.source == s] for s in sources)
        state, at, url = _combine(
            [_decide(group, sha, since, dated, outcome, contains) for group in grouped]
        )
    return {"by_itself": by_itself, "minutes": minutes, "state": state, "at": at, "url": url}


async def _descends(gh: Callable[..., Awaitable[httpx.Response]], path: str) -> bool:
    try:
        status = (await gh("GET", path, params={"per_page": 1})).json()["status"]
    except HTTPException as error:
        if error.status_code != 404:
            raise
        return False
    return status in ("ahead", "identical")


async def fetch_deploys(
    gh: Callable[..., Awaitable[httpx.Response]],
    owner: str,
    repo: str,
    branch: str | None,
    sha: str | None,
) -> dict:
    """Read the runs and deployments, then only what the answer turns on."""
    base = f"/repos/{owner}/{repo}"
    if not branch:
        branch = (await gh("GET", base)).json()["default_branch"]
    runs_resp, deployments_resp = await asyncio.gather(
        gh("GET", f"{base}/actions/runs", params={"branch": branch, "per_page": 100}),
        gh("GET", f"{base}/deployments", params={"environment": "Production", "per_page": 30}),
    )
    runs = runs_resp.json().get("workflow_runs", [])
    deployments = deployments_resp.json()
    statuses: dict[int, list[dict] | None] = {}
    committed = None
    holds: dict[str, bool] = {}
    while True:
        try:
            return read_deploys(runs, deployments, statuses, branch, sha, committed, holds)
        except Needs as need:
            if need.compare:
                older, newer = need.compare
                path = f"{base}/compare/{older}...{newer}"
                holds[newer] = len(holds) < MAX_STATUS_READS and await _descends(gh, path)
            elif need.deployment is None:
                commit = (await gh("GET", f"{base}/commits/{sha}")).json()
                committed = commit["commit"]["committer"]["date"]
            elif len(statuses) < MAX_STATUS_READS:
                path = f"{base}/deployments/{need.deployment}/statuses"
                statuses[need.deployment] = (await gh("GET", path)).json()
            else:
                statuses[need.deployment] = None
