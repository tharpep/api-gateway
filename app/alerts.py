"""Deterministic Pushover alerts from the health poller's facts; Sazed decides which buzz."""

import asyncio
import logging
from collections import deque
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import HTTPException

from app import activity, buzzes
from app.config import settings
from app.http_client import get_client
from app.notices import Kind, Priority
from app.registry import ServiceDef, load_registry
from app.routers import homelab
from app.routers.github import GITHUB_API
from app.routers.github import _headers as _github_headers
from app.routers.notify import ask_notice, send_notice

logger = logging.getLogger(__name__)

_DEPLOY_WORKFLOW = "Deploy to Homelab"
_FAILED_CONCLUSIONS = {"failure", "timed_out", "startup_failure"}
_DISK_REARM_POINTS = 5
_DOWN_KINDS = (Kind.SERVICE_DOWN, Kind.APP_DOWN)


@dataclass(frozen=True)
class _DiskUsage:
    label: str
    used_fraction: float
    threshold_percent: int
    free_bytes: int


@dataclass(eq=False)
class _Alert:
    kind: Kind
    title: str
    message: str
    refs: dict[str, str] | None
    answer: buzzes.Answer
    subjects: set[str]
    still_down: set[str]
    names: str
    priority: Priority | None = None


_started_at = datetime.now(UTC)
_disk_alerted_at: dict[str, tuple[datetime, int]] = {}
_deploys_seen: set[tuple[int, int | None, str]] = set()
_deploys_failing: set[str] = set()
_last_deploy_check: datetime | None = None
_unsent: deque[_Alert] = deque(maxlen=50)
_cleared_since_start: set[str] = set()
_to_clear: dict[str, tuple[Kind, ...]] = {}


async def _send_clears() -> None:
    """Send every clear Sazed has not taken yet, all at once so a slow Sazed costs one wait."""
    waiting = list(_to_clear.items())
    taken = await asyncio.gather(*(buzzes.clear(list(kinds), s) for s, kinds in waiting))
    for (subject, _), ok in zip(waiting, taken):
        if ok:
            _to_clear.pop(subject, None)


async def _clear(subjects: list[str], *kinds: Kind) -> None:
    if subjects:
        _to_clear.update(dict.fromkeys(subjects, kinds))
        await _send_clears()


async def _take_back(alert: _Alert) -> None:
    if alert.answer.id:
        await buzzes.unsent(alert.answer.id)


async def _answer_for(
    kind: Kind,
    title: str,
    message: str,
    refs: dict[str, str] | None,
    subjects: list[str],
    level: int | None,
) -> buzzes.Answer:
    """Ask Sazed, unless a clear it has not taken would later close what was asked."""

    def clear_waiting() -> bool:
        return any(kind in _to_clear.get(s, ()) for s in subjects)

    if clear_waiting():
        await _send_clears()
    if clear_waiting():
        return buzzes.NO_ANSWER
    return await ask_notice(kind, title, message, refs, subjects=subjects, level=level)


async def _queue(
    kind: Kind,
    title: str,
    message: str,
    refs: dict[str, str] | None = None,
    subjects: list[str] | None = None,
    level: int | None = None,
    names: str = "",
) -> None:
    """Ask about an alert and keep it to be sent, unless Sazed says not now."""
    if not settings.alerts_enabled:
        return
    subjects = subjects or []
    answer = await _answer_for(kind, title, message, refs, subjects, level)
    if answer.state in ("waiting", "held"):
        return
    if len(_unsent) == _unsent.maxlen:
        logger.error("Too many alerts waiting; dropped the oldest: %s", _unsent[0].title)
        await _take_back(_unsent.popleft())
    alert = _Alert(kind, title, message, refs, answer, set(subjects), set(subjects), names)
    _unsent.append(alert)


async def _push(
    kind: Kind,
    title: str,
    message: str,
    refs: dict[str, str] | None = None,
    subjects: list[str] | None = None,
    names: str = "",
) -> None:
    await _queue(kind, title, message, refs, subjects, names=names)
    await _send_waiting()


async def _send_waiting() -> None:
    """Send waiting alerts oldest first, stopping at one that should be tried again later."""
    while _unsent:
        alert = _unsent[0]
        try:
            await send_notice(
                alert.kind,
                alert.title,
                alert.message,
                alert.refs,
                answer=alert.answer,
                at_priority=alert.priority,
            )
        except HTTPException as e:
            if e.status_code == 429 or e.status_code >= 500:
                logger.warning("Alert waits for the next cycle (%s): %s", e.detail, alert.title)
                return
            logger.warning("Alert not delivered (%s): %s", e.detail, alert.title)
            await _take_back(alert)
        except httpx.HTTPError:
            logger.warning("Alert waits for the next cycle: %s", alert.title, exc_info=True)
            return
        except Exception:
            logger.warning("Alert not delivered: %s", alert.title, exc_info=True)
            await _take_back(alert)
        _unsent.popleft()


async def send_unsent() -> None:
    """Start a cycle with what Sazed has not taken, then the alerts still waiting."""
    await asyncio.gather(_send_clears(), buzzes.retry_unsent())
    await _send_waiting()


async def take_back_waiting() -> None:
    """At a stop: hand Sazed whatever has not gone out, and the clears it has not taken."""
    waiting = list(_unsent)
    _unsent.clear()
    await asyncio.gather(_send_clears(), buzzes.retry_unsent(), *(_take_back(a) for a in waiting))


def note_recovered(transitions: list[tuple[ServiceDef, bool, str]]) -> set[str]:
    """Reword each waiting down alert whose services are all back; the subjects that covers."""
    back = {f"service:{s.id}" for s, up, _ in transitions if up}
    covered: set[str] = set()
    for alert in _unsent:
        if alert.kind in _DOWN_KINDS and alert.still_down:
            alert.still_down -= back
            if not alert.still_down:
                alert.title = alert.message = f"Was down, now back: {alert.names}"
                alert.priority = Priority.NORMAL
                covered |= alert.subjects
    said = [a for a in _unsent if a.kind == Kind.RECOVERED and a.subjects]
    for alert in [a for a in said if a.subjects <= covered]:
        _unsent.remove(alert)
    return covered


def _quiet(service_id: str, states: dict[str, dict[str, Any]] | None, now: datetime) -> bool:
    """Muted, or inside a maintenance window. Unknown state (Postgres down) alerts anyway."""
    row = (states or {}).get(service_id)
    if not row:
        return False
    until = row.get("maintenance_until")
    return bool(row.get("muted")) or bool(until and until > now)


async def outages(
    transitions: list[tuple[ServiceDef, bool, str]],
    states: dict[str, dict[str, Any]] | None,
    covered: Collection[str] = (),
) -> None:
    """Tell each confirmed (service, now_up, detail), but not a recovery already `covered`."""
    await _clear([f"service:{s.id}" for s, up, _ in transitions if up], *_DOWN_KINDS)
    now = datetime.now(UTC)
    loud = [(s, up, d) for s, up, d in transitions if not _quiet(s.id, states, now)]
    down = [(s, d) for s, up, d in loud if not up]
    back = [s for s, up, _ in loud if up and f"service:{s.id}" not in covered]

    if down:
        lines = [f"{s.name}: {d}" for s, d in down]
        urgent = any(s.group != "apps" for s, _ in down)
        title = f"Down: {down[0][0].name}" if len(down) == 1 else f"{len(down)} services down"
        await _push(
            Kind.SERVICE_DOWN if urgent else Kind.APP_DOWN,
            title,
            "\n".join(lines),
            _one_service([s for s, _ in down]),
            [f"service:{s.id}" for s, _ in down],
            names=", ".join(s.name for s, _ in down),
        )
    if back:
        names = ", ".join(s.name for s in back)
        await _push(
            Kind.RECOVERED,
            f"Recovered: {names}"[:250],
            f"Back up: {names}",
            _one_service(back),
            [f"service:{s.id}" for s in back],
        )


def _one_service(services: list[ServiceDef]) -> dict[str, str]:
    """Open the service itself when only one changed; several open the Homelab page."""
    return {"service": services[0].id} if len(services) == 1 else {}


def _disk_usage(storages: list[dict], containers: list[dict]) -> dict[str, _DiskUsage]:
    """Active storage pools, then running containers' root disks, by subject."""
    usage: dict[str, _DiskUsage] = {}
    for s in storages:
        if s.get("active") and s.get("total"):
            usage[f"storage:{s['storage']}"] = _DiskUsage(
                label=f"Storage {s['storage']}",
                used_fraction=s["used"] / s["total"],
                threshold_percent=settings.alert_pool_percent,
                free_bytes=s.get("avail", s["total"] - s["used"]),
            )
    for c in containers:
        if c.get("status") == "running" and c.get("disk_total_bytes"):
            used = c.get("disk_used_bytes") or 0
            usage[f"ct:{c['vmid']}"] = _DiskUsage(
                label=f"CT {c['vmid']} {c.get('name') or ''} disk".strip(),
                used_fraction=used / c["disk_total_bytes"],
                threshold_percent=settings.alert_disk_percent,
                free_bytes=c["disk_total_bytes"] - used,
            )
    return usage


def _judge_disks(usage: dict[str, _DiskUsage]) -> tuple[list[tuple[str, int, str]], list[str]]:
    """(subject, level, line) for each disk to raise, and the subjects to clear."""
    now = datetime.now(UTC)
    repeat_after = timedelta(hours=settings.alert_pool_repeat_hours)
    due, fine = [], []
    for key, disk in usage.items():
        if disk.used_fraction >= disk.threshold_percent / 100:
            level = int(round(disk.used_fraction * 100, 6) // 5 * 5)
            last = _disk_alerted_at.get(key)
            if last is None or level > last[1] or now - last[0] >= repeat_after:
                _disk_alerted_at[key] = now, level
                free_gb = disk.free_bytes / 1024**3
                line = f"{disk.label}: {disk.used_fraction:.0%} used, {free_gb:.1f} GB free"
                due.append((key, level, line))
        elif disk.used_fraction < (disk.threshold_percent - _DISK_REARM_POINTS) / 100:
            if _disk_alerted_at.pop(key, None) or key not in _cleared_since_start:
                fine.append(key)
    return due, fine


async def disks(containers: list[dict] | None) -> None:
    """Check storage pools and running containers' root disks against their thresholds."""
    try:
        storages = await homelab._pve("GET", homelab._node("/storage"), settings.proxmox_read_token)
    except HTTPException:
        storages = None
    due, fine = _judge_disks(_disk_usage(storages or [], containers or []))
    _cleared_since_start.update(fine)
    await _clear(fine, Kind.STORAGE_WARNING)
    if not due:
        return
    title = "Disk space low"
    activity.record("disk", title, "error", {"lines": [line for _, _, line in due]})
    for key, level, line in due:
        await _queue(Kind.STORAGE_WARNING, title, line, subjects=[key], level=level)
    await _send_waiting()


async def _deploy_runs(repo: str) -> list[tuple[datetime, dict]]:
    """The repo's deploys that worked or failed, oldest first; none if GitHub won't say."""
    try:
        r = await get_client().get(
            f"{GITHUB_API}/repos/{repo}/actions/runs",
            params={"status": "completed", "per_page": 10},
            headers=_github_headers(),
            timeout=20.0,
        )
        r.raise_for_status()
    except Exception as e:
        logger.warning("Deploy check failed for %s: %s", repo, e)
        return []
    runs = [
        (datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00")), run)
        for run in r.json().get("workflow_runs", [])
        if run.get("name") == _DEPLOY_WORKFLOW
        and run.get("conclusion") in _FAILED_CONCLUSIONS | {"success"}
    ]
    return sorted(runs, key=lambda pair: pair[0])


async def _report_deploy(name: str, run: dict) -> None:
    commit = (run.get("head_commit") or {}).get("message", "").splitlines()
    message = f"{name} {run['head_sha'][:7]}: {commit[0] if commit else ''}".strip()
    url = run["html_url"]
    activity.record("deploy", f"Deploy failed: {name}", "error", {"commit": message, "url": url})
    await _queue(
        Kind.DEPLOY_FAILED, f"Deploy failed: {name}", message, {"url": url}, [f"deploy:{name}"]
    )


async def _walk_deploys(name: str, runs: list[tuple[datetime, dict]]) -> int:
    """Ask about new failures and note what to clear, in the order the runs finished."""
    subject = f"deploy:{name}"
    reported = 0
    for position, (finished, run) in enumerate(runs, 1):
        seen = run["id"], run.get("run_attempt"), run["conclusion"]
        if seen in _deploys_seen:
            continue
        _deploys_seen.add(seen)
        if run["conclusion"] in _FAILED_CONCLUSIONS:
            _deploys_failing.add(subject)
            if finished > _started_at - timedelta(minutes=2):
                await _report_deploy(name, run)
                reported += 1
            continue
        first_look = position == len(runs) and subject not in _cleared_since_start
        if subject in _deploys_failing or first_look:
            _deploys_failing.discard(subject)
            _cleared_since_start.add(subject)
            _to_clear[subject] = (Kind.DEPLOY_FAILED,)
    return reported


async def deploys() -> None:
    """Every alert_deploy_poll_seconds: report new failed deploy runs and clear fixed repos."""
    global _last_deploy_check
    now = datetime.now(UTC)
    if not settings.github_token:
        return
    if _last_deploy_check and now - _last_deploy_check < timedelta(
        seconds=settings.alert_deploy_poll_seconds
    ):
        return
    _last_deploy_check = now

    repos = sorted({s.repo for s in load_registry() if s.repo and s.lifecycle == "active"})
    reported = 0
    for repo in repos:
        reported += await _walk_deploys(repo.split("/")[-1], await _deploy_runs(repo))
    if _to_clear:
        await _send_clears()
    if reported:
        await _send_waiting()
