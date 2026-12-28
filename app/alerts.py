"""Deterministic Pushover alerts, driven by the health poller (app/service_health.py).

No LLM involved: these fire on facts the poller already has.

- Outages: a registry service is confirmed down (two failed checks) or recovers. One message per
  poll cycle lists everything that changed, so a stopped container with ten apps on it sends one
  alert, not ten. Muted services and services in a maintenance window are skipped.
- Disk: a Proxmox storage pool reaches alert_pool_percent, or a running container's root disk
  reaches alert_disk_percent. Pools go first because a full thin pool fails writes in every
  container on it. Each re-arms once usage drops 5 points below. A pool still over its line
  alerts again every alert_pool_repeat_hours; a container disk sitting at 86% alerts once.
- Deploys: a "Deploy to Homelab" workflow run fails for any active registry repo.

The whole homelab being down can't be reported from inside it; that needs an outside dead-man's
switch (e.g. healthchecks.io pinged by the poller), which is not set up.

An alert Pushover can't take right now (unreachable, 429 or 5xx) waits in memory and goes out on
a later cycle, in order. One Pushover rejects outright is logged and dropped.

Dedupe state is in memory. Outage state survives restarts via service_state (the poller seeds
from it); disk and deploy state don't, so a gateway restart can repeat a still-true disk alert
once, and deploy failures are only reported for runs that finish after the process started.
"""

import logging
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import HTTPException

from app import activity
from app.config import settings
from app.http_client import get_client
from app.notices import Kind
from app.registry import ServiceDef, load_registry
from app.routers import homelab
from app.routers.github import GITHUB_API
from app.routers.github import _headers as _github_headers
from app.routers.notify import send_notice

logger = logging.getLogger(__name__)

_DEPLOY_WORKFLOW = "Deploy to Homelab"
_FAILED_CONCLUSIONS = {"failure", "timed_out", "startup_failure"}
_DISK_REARM_POINTS = 5


@dataclass(frozen=True)
class _DiskUsage:
    label: str
    used_fraction: float
    threshold_percent: int
    free_bytes: int
    repeat_after: timedelta | None


_started_at = datetime.now(UTC)
_disk_alerted_at: dict[str, datetime] = {}
_deploys_alerted: set[int] = set()
_last_deploy_check: datetime | None = None
_unsent: deque[tuple[Kind, str, str, dict[str, str] | None]] = deque(maxlen=50)


async def _push(kind: Kind, title: str, message: str, refs: dict[str, str] | None = None) -> None:
    if not settings.alerts_enabled:
        return
    if len(_unsent) == _unsent.maxlen:
        logger.error("Too many alerts waiting; dropped the oldest: %s", _unsent[0][1])
    _unsent.append((kind, title, message, refs))
    await send_unsent()


async def send_unsent() -> None:
    """Send waiting alerts oldest first, stopping at one that should be tried again later."""
    while _unsent:
        kind, title, message, refs = _unsent[0]
        try:
            await send_notice(kind, title, message, refs)
        except HTTPException as e:
            if e.status_code == 429 or e.status_code >= 500:
                logger.warning("Alert waits for the next cycle (%s): %s", e.detail, title)
                return
            logger.warning("Alert not delivered (%s): %s", e.detail, title)
        except httpx.HTTPError:
            logger.warning("Alert waits for the next cycle: %s", title, exc_info=True)
            return
        except Exception:
            logger.warning("Alert not delivered: %s", title, exc_info=True)
        _unsent.popleft()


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
        )
    if back:
        names = ", ".join(s.name for s in back)
        await _push(
            Kind.RECOVERED, f"Recovered: {names}"[:250], f"Back up: {names}", _one_service(back)
        )


def _one_service(services: list[ServiceDef]) -> dict[str, str]:
    """Open the service itself when only one changed; several open the Homelab page."""
    return {"service": services[0].id} if len(services) == 1 else {}


async def disks(containers: list[dict] | None) -> None:
    """Check storage pools (alert_pool_percent) and running containers' root disks
    (alert_disk_percent) against their thresholds."""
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
                repeat_after=timedelta(hours=settings.alert_pool_repeat_hours),
            )
    for c in containers or []:
        if c.get("status") == "running" and c.get("disk_total_bytes"):
            used = c.get("disk_used_bytes") or 0
            usage[f"ct:{c['vmid']}"] = _DiskUsage(
                label=f"CT {c['vmid']} {c.get('name') or ''} disk".strip(),
                used_fraction=used / c["disk_total_bytes"],
                threshold_percent=settings.alert_disk_percent,
                free_bytes=c["disk_total_bytes"] - used,
                repeat_after=None,
            )

    now = datetime.now(UTC)
    due = []
    for key, disk in usage.items():
        if disk.used_fraction >= disk.threshold_percent / 100:
            alerted_at = _disk_alerted_at.get(key)
            repeat_due = (
                alerted_at is not None
                and disk.repeat_after is not None
                and now - alerted_at >= disk.repeat_after
            )
            if alerted_at is None or repeat_due:
                _disk_alerted_at[key] = now
                free_gb = disk.free_bytes / 1024**3
                due.append(f"{disk.label}: {disk.used_fraction:.0%} used, {free_gb:.1f} GB free")
        elif disk.used_fraction < (disk.threshold_percent - _DISK_REARM_POINTS) / 100:
            _disk_alerted_at.pop(key, None)
    if due:
        title = "Disk space low"
        activity.record("disk", title, "error", {"lines": due})
        await _push(Kind.STORAGE_WARNING, title, "\n".join(due))


async def deploys() -> None:
    """Every alert_deploy_poll_seconds: report failed homelab deploy runs not seen before."""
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
        for run in r.json().get("workflow_runs", []):
            finished = datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00"))
            if (
                run.get("name") == _DEPLOY_WORKFLOW
                and run.get("conclusion") in _FAILED_CONCLUSIONS
                and finished > _started_at - timedelta(minutes=2)
                and run["id"] not in _deploys_alerted
            ):
                _deploys_alerted.add(run["id"])
                commit = (run.get("head_commit") or {}).get("message", "").splitlines()
                failed.append((repo.split("/")[-1], run["head_sha"][:7], commit, run["html_url"]))

    for name, sha, commit, url in failed:
        message = f"{name} {sha}: {commit[0] if commit else ''}".strip()
        activity.record(
            "deploy", f"Deploy failed: {name}", "error", {"commit": message, "url": url}
        )
        await _push(Kind.DEPLOY_FAILED, f"Deploy failed: {name}", message, {"url": url})
