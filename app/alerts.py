"""Deterministic Pushover alerts, driven by the health poller (app/service_health.py).

No LLM involved: these fire on facts the poller already has. Sazed decides which of them buzz.

- Outages: a registry service is confirmed down (two failed checks) or recovers. One message per
  poll cycle lists everything that changed, so a stopped container with ten apps on it sends one
  alert, not ten. Muted services and services in a maintenance window are skipped.
- Disk: one notice for each Proxmox storage pool at alert_pool_percent and running container's
  root disk at alert_disk_percent, pools first. Raised again at a higher 5% step or every
  alert_pool_repeat_hours, and re-armed once usage drops 5 points below the line.
- Deploys: a "Deploy to Homelab" workflow run fails for any active registry repo.

A recovery, a disk with room again and a newer successful deploy are cleared in Sazed, and a clear
it doesn't take is tried again. The whole homelab being down can't be reported from inside it.

An alert Pushover can't take right now (unreachable, 429 or 5xx) waits in memory, with Sazed's
answer, and goes out on a later cycle, in order. One Pushover rejects outright is dropped.

Dedupe state is in memory. Outage state survives restarts via service_state; disk and deploy state
don't, so after one, what is fine is cleared once, a full disk is raised again, and only deploy
runs that finish after the process started are reported.
"""

import asyncio
import logging
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import HTTPException

from app import activity, buzzes
from app.config import settings
from app.http_client import get_client
from app.notices import Kind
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


@dataclass(frozen=True)
class _Alert:
    kind: Kind
    title: str
    message: str
    refs: dict[str, str] | None
    answer: buzzes.Answer


_started_at = datetime.now(UTC)
_disk_alerted_at: dict[str, tuple[datetime, int]] = {}
_deploys_alerted: set[int] = set()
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
    if alert.answer.state == "buzzed":
        await buzzes.unsent(alert.answer.id)


async def _push(
    kind: Kind,
    title: str,
    message: str,
    refs: dict[str, str] | None = None,
    subjects: list[str] | None = None,
    level: int | None = None,
) -> None:
    if not settings.alerts_enabled:
        return

    def clear_waiting() -> bool:
        return any(kind in _to_clear.get(s, ()) for s in subjects or [])

    if clear_waiting():
        await _send_clears()
    if clear_waiting():
        answer = buzzes.NO_ANSWER
    else:
        answer = await ask_notice(kind, title, message, refs, subjects=subjects, level=level)
    if answer.state in ("waiting", "held"):
        return
    if len(_unsent) == _unsent.maxlen:
        logger.error("Too many alerts waiting; dropped the oldest: %s", _unsent[0].title)
        await _take_back(_unsent.popleft())
    _unsent.append(_Alert(kind, title, message, refs, answer))
    await _send_waiting()


async def _send_waiting() -> None:
    """Send waiting alerts oldest first, stopping at one that should be tried again later."""
    while _unsent:
        alert = _unsent[0]
        try:
            await send_notice(
                alert.kind, alert.title, alert.message, alert.refs, answer=alert.answer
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
    """Start a cycle with the clears Sazed has not taken, then the alerts still waiting."""
    await _send_clears()
    await _send_waiting()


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
) -> None:
    """transitions: (service, now_up, detail) for every confirmed change this cycle."""
    await _clear([f"service:{s.id}" for s, up, _ in transitions if up], *_DOWN_KINDS)
    now = datetime.now(UTC)
    loud = [(s, up, d) for s, up, d in transitions if not _quiet(s.id, states, now)]
    down = [(s, d) for s, up, d in loud if not up]
    back = [s for s, up, _ in loud if up]

    if down:
        lines = [f"{s.name}: {d}" for s, d in down]
        # Sazed and infrastructure break other things; media apps can wait for the morning.
        urgent = any(s.group != "apps" for s, _ in down)
        title = f"Down: {down[0][0].name}" if len(down) == 1 else f"{len(down)} services down"
        await _push(
            Kind.SERVICE_DOWN if urgent else Kind.APP_DOWN,
            title,
            "\n".join(lines),
            _one_service([s for s, _ in down]),
            [f"service:{s.id}" for s, _ in down],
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


async def disks(containers: list[dict] | None) -> None:
    """Check storage pools and running containers' root disks against their thresholds."""
    usage: dict[str, _DiskUsage] = {}
    try:
        storages = await homelab._pve("GET", homelab._node("/storage"), settings.proxmox_read_token)
    except HTTPException:
        storages = None
    for s in storages or []:
        if s.get("active") and s.get("total"):
            usage[f"storage:{s['storage']}"] = _DiskUsage(
                label=f"Storage {s['storage']}",
                used_fraction=s["used"] / s["total"],
                threshold_percent=settings.alert_pool_percent,
                free_bytes=s.get("avail", s["total"] - s["used"]),
            )
    for c in containers or []:
        if c.get("status") == "running" and c.get("disk_total_bytes"):
            used = c.get("disk_used_bytes") or 0
            usage[f"ct:{c['vmid']}"] = _DiskUsage(
                label=f"CT {c['vmid']} {c.get('name') or ''} disk".strip(),
                used_fraction=used / c["disk_total_bytes"],
                threshold_percent=settings.alert_disk_percent,
                free_bytes=c["disk_total_bytes"] - used,
            )

    now = datetime.now(UTC)
    repeat_after = timedelta(hours=settings.alert_pool_repeat_hours)
    title = "Disk space low"
    due = []
    fine = []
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
    _cleared_since_start.update(fine)
    await _clear(fine, Kind.STORAGE_WARNING)
    if due:
        activity.record("disk", title, "error", {"lines": [line for _, _, line in due]})
    for key, level, line in due:
        await _push(Kind.STORAGE_WARNING, title, line, subjects=[key], level=level)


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
    failed = []
    fixed = []
    for repo in repos:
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
            continue
        name = repo.split("/")[-1]
        subject = f"deploy:{name}"
        results: list[tuple[datetime, str]] = []
        for run in r.json().get("workflow_runs", []):
            finished = datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00"))
            conclusion = run.get("conclusion")
            if run.get("name") != _DEPLOY_WORKFLOW:
                continue
            if conclusion == "success" or conclusion in _FAILED_CONCLUSIONS:
                results.append((finished, conclusion))
            if (
                conclusion in _FAILED_CONCLUSIONS
                and finished > _started_at - timedelta(minutes=2)
                and run["id"] not in _deploys_alerted
            ):
                _deploys_alerted.add(run["id"])
                _deploys_failing.add(subject)
                commit = (run.get("head_commit") or {}).get("message", "").splitlines()
                failed.append((name, run["head_sha"][:7], commit, run["html_url"]))
        if results and max(results)[1] == "success":
            if subject in _deploys_failing or subject not in _cleared_since_start:
                fixed.append(subject)

    for name, sha, commit, url in failed:
        message = f"{name} {sha}: {commit[0] if commit else ''}".strip()
        activity.record(
            "deploy", f"Deploy failed: {name}", "error", {"commit": message, "url": url}
        )
        await _push(
            Kind.DEPLOY_FAILED,
            f"Deploy failed: {name}",
            message,
            {"url": url},
            [f"deploy:{name}"],
        )
    _deploys_failing.difference_update(fixed)
    _cleared_since_start.update(fixed)
    await _clear(fixed, Kind.DEPLOY_FAILED)
