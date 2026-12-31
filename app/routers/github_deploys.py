"""Whether a commit is live, read from a repository's deploy runs and production deployments."""

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from statistics import median

import httpx

DEPLOY_EVENTS = ("push", "workflow_run", "workflow_dispatch")
AUTOMATIC_EVENTS = ("push", "workflow_run")
NOT_A_DEPLOY = ("skipped", "neutral")
MAX_STATUS_READS = 10
TIMED_RUNS = 5
LONGEST_RUN = 6 * 3600

Outcome = tuple[str, str | None, str | None]


class Needs(Exception):
    """The answer turns on a deployment whose statuses are not read yet."""

    def __init__(self, deployment: int):
        self.deployment = deployment


@dataclass
class _Deploy:
    source: object
    sha: str
    created: datetime
    run: dict | None = None
    deployment: int | None = None


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _seconds(run: dict) -> float:
    started = run.get("run_started_at") or run["created_at"]
    return (_time(run["updated_at"]) - _time(started)).total_seconds()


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
    newer: set[str],
    outcome: Callable[[_Deploy], Outcome | None],
) -> Outcome | None:
    own = [d for d in deploys if d.sha == sha][:1]
    found: dict[str, Outcome] = {}
    for deploy in own + [d for d in deploys if d.sha in newer]:
        result = outcome(deploy)
        if not result:
            continue
        if result[0] == "live":
            return result
        found.setdefault(result[0], result)
    return found.get("running") or found.get("failed")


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
    commits: list[str],
    statuses: dict[int, list[dict] | None],
    sha: str | None = None,
) -> dict:
    """The deploy answer from GitHub's JSON, `commits` newest first; raises Needs for a status."""
    deploy_runs = sorted(
        (
            r
            for r in runs
            if "deploy" in (r.get("name") or "").lower() and r.get("event") in DEPLOY_EVENTS
        ),
        key=lambda r: _time(r["created_at"]),
        reverse=True,
    )
    production = [d for d in deployments if (d.get("environment") or "").lower() == "production"]

    by_itself = any(r["event"] in AUTOMATIC_EVENTS for r in deploy_runs) or any(
        (d.get("creator") or {}).get("login") != "github-actions[bot]" and d["sha"] in commits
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
        _Deploy("deployment", d["sha"], _time(d["created_at"]), deployment=d["id"])
        for d in production
    ]
    deploys.sort(key=lambda d: d.created, reverse=True)

    def outcome(deploy: _Deploy) -> Outcome | None:
        if deploy.run:
            return _run_outcome(deploy.run)
        if deploy.deployment not in statuses:
            raise Needs(deploy.deployment)
        history = statuses[deploy.deployment]
        return None if history is None else _deployment_outcome(history)

    sha = sha or next((d.sha for d in deploys if d.run or d.sha in commits), None)
    newer = set(commits[: commits.index(sha)]) if sha in commits else set()
    own = {d.source for d in deploys if d.sha == sha}
    sources = dict.fromkeys(d.source for d in deploys if not own or d.source in own)
    grouped = ([d for d in deploys if d.source == s] for s in sources)
    state, at, url = _combine([_decide(group, sha, newer, outcome) for group in grouped])
    return {"by_itself": by_itself, "minutes": minutes, "state": state, "at": at, "url": url}


async def fetch_deploys(
    gh: Callable[..., Awaitable[httpx.Response]],
    owner: str,
    repo: str,
    branch: str | None,
    sha: str | None,
) -> dict:
    """Read the runs, deployments and commits, then only the statuses the answer turns on."""
    base = f"/repos/{owner}/{repo}"
    if not branch:
        branch = (await gh("GET", base)).json()["default_branch"]
    runs_resp, deployments_resp, commits_resp = await asyncio.gather(
        gh("GET", f"{base}/actions/runs", params={"branch": branch, "per_page": 100}),
        gh("GET", f"{base}/deployments", params={"environment": "Production", "per_page": 30}),
        gh("GET", f"{base}/commits", params={"sha": branch, "per_page": 100}),
    )
    runs = runs_resp.json().get("workflow_runs", [])
    deployments = deployments_resp.json()
    commits = [c["sha"] for c in commits_resp.json()]
    statuses: dict[int, list[dict] | None] = {}
    while True:
        try:
            return read_deploys(runs, deployments, commits, statuses, sha)
        except Needs as need:
            if len(statuses) < MAX_STATUS_READS:
                path = f"{base}/deployments/{need.deployment}/statuses"
                statuses[need.deployment] = (await gh("GET", path)).json()
            else:
                statuses[need.deployment] = None
