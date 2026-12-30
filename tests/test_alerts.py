import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import HTTPException

from app import alerts, service_health
from app.config import settings
from app.notices import Kind
from app.registry import ServiceDef

GB = 1024**3
POOL_KEY = "storage:local-lvm"
CONTAINER_KEY = "ct:106"
OVER_BOTH_LINES = 0.86
BETWEEN_REARM_AND_POOL_LINE = 0.78
BELOW_REARM = 0.70


def pool(used_fraction: float) -> list[dict]:
    total = 100 * GB
    used = int(total * used_fraction)
    return [{"storage": "local-lvm", "active": 1, "total": total, "used": used}]


def container(used_fraction: float) -> list[dict]:
    total = 10 * GB
    return [
        {
            "vmid": 106,
            "name": "sazed",
            "status": "running",
            "disk_total_bytes": total,
            "disk_used_bytes": int(total * used_fraction),
        }
    ]


@pytest.fixture
def pushed(wire, monkeypatch) -> list[str]:
    """The text of each message that reached the phone, with no Sazed to ask."""
    monkeypatch.setattr(settings, "sazed_url", "")
    return wire.messages


def check(storages: list[dict], containers: list[dict] | None = None) -> None:
    async def proxmox_storages(*_args):
        return storages

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(alerts.homelab, "_pve", proxmox_storages)
        asyncio.run(alerts.disks(containers))


def test_a_pool_over_its_line_alerts_once_inside_the_repeat_window(pushed, wire):
    check(pool(OVER_BOTH_LINES))
    wire.later(hours=settings.alert_pool_repeat_hours - 1)
    check(pool(OVER_BOTH_LINES))

    assert pushed == ["Storage local-lvm: 86% used, 14.0 GB free"]


def test_a_pool_still_over_its_line_alerts_again_after_the_repeat_window(pushed, wire):
    check(pool(OVER_BOTH_LINES))
    wire.later(hours=settings.alert_pool_repeat_hours)
    check(pool(OVER_BOTH_LINES))

    assert len(pushed) == 2


def test_a_container_disk_over_its_line_is_raised_again_only_after_a_day(pushed, wire):
    check([], container(OVER_BOTH_LINES))
    wire.later(hours=23)
    check([], container(OVER_BOTH_LINES))
    assert pushed == ["CT 106 sazed disk: 86% used, 1.4 GB free"]

    wire.later(hours=1)
    check([], container(OVER_BOTH_LINES))
    assert len(pushed) == 2


def test_a_pool_that_dropped_below_the_rearm_line_alerts_at_once_when_it_fills_again(pushed):
    check(pool(OVER_BOTH_LINES))
    check(pool(BELOW_REARM))
    check(pool(OVER_BOTH_LINES))

    assert len(pushed) == 2


def test_a_pool_that_dipped_between_the_rearm_line_and_its_line_does_not_alert_early(pushed):
    check(pool(OVER_BOTH_LINES))
    check(pool(BETWEEN_REARM_AND_POOL_LINE))
    check(pool(OVER_BOTH_LINES))

    assert len(pushed) == 1


@pytest.fixture
def pushover(monkeypatch):
    """What reached the phone, and the errors the next sends raise."""
    sent: list[str] = []
    errors: list[Exception] = []

    async def fake_send(_kind, title, _message, _refs=None, **_asking):
        if errors:
            raise errors.pop(0)
        sent.append(title)

    monkeypatch.setattr(alerts, "send_notice", fake_send)
    monkeypatch.setattr(alerts, "_unsent", type(alerts._unsent)(maxlen=alerts._unsent.maxlen))
    monkeypatch.setattr(alerts, "_disk_alerted_at", {})
    return sent, errors


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("down"), HTTPException(500, "down"), HTTPException(429, "slow down")],
)
def test_a_disk_alert_that_fails_goes_out_once_on_the_next_cycle(pushover, monkeypatch, error):
    async def no_deploys():
        return None

    async def proxmox_storages(*_args):
        return pool(OVER_BOTH_LINES)

    monkeypatch.setattr(alerts, "deploys", no_deploys)
    monkeypatch.setattr(alerts.homelab, "_pve", proxmox_storages)
    sent, errors = pushover
    errors.append(error)
    asyncio.run(service_health._run_alerts([], None))
    assert sent == []

    asyncio.run(service_health._run_alerts([], None))
    asyncio.run(service_health._run_alerts([], None))
    assert sent == ["Disk space low"]


def test_waiting_alerts_go_out_in_order(pushover):
    sent, errors = pushover
    errors += [httpx.ConnectError("down"), httpx.ConnectError("down")]
    asyncio.run(alerts._push(Kind.SERVICE_DOWN, "Down: Sazed", "timeout"))
    asyncio.run(alerts._push(Kind.RECOVERED, "Recovered: Sazed", "back"))
    assert sent == []

    asyncio.run(alerts.send_unsent())
    assert sent == ["Down: Sazed", "Recovered: Sazed"]


def test_a_rejected_alert_does_not_hold_up_the_next_one(pushover):
    sent, errors = pushover
    errors.append(HTTPException(400, "bad title"))
    asyncio.run(alerts._push(Kind.SERVICE_DOWN, "Rejected", "x"))
    asyncio.run(alerts._push(Kind.SERVICE_DOWN, "Down: Sazed", "timeout"))
    assert sent == ["Down: Sazed"]


DISKS = {
    "pool": lambda used: (pool(used), []),
    "container": lambda used: ([], container(used)),
}


def test_each_disk_is_its_own_notice_with_its_subject_and_level(wire):
    check(pool(0.86), container(0.91))

    asked = [(q["kind"], q["subjects"], q["level"], q["message"]) for q in wire.questions]
    assert asked == [
        ("storage_warning", [POOL_KEY], 85, "Storage local-lvm: 86% used, 14.0 GB free"),
        ("storage_warning", [CONTAINER_KEY], 90, "CT 106 sazed disk: 91% used, 0.9 GB free"),
    ]
    assert [p["message"] for p in wire.pushed] == [q["message"] for q in wire.questions]
    assert [p["url"] for p in wire.pushed] == [wire.go(), wire.go()]


@pytest.mark.parametrize(
    ("used", "level"), [(0.80, 80), (0.849, 80), (0.85, 85), (0.95, 95), (1.0, 100)]
)
def test_a_disks_level_is_its_used_percent_rounded_down_to_five(wire, used, level):
    check(pool(used))

    (question,) = wire.questions
    assert question["level"] == level and isinstance(question["level"], int)


@pytest.mark.parametrize("disk", DISKS)
def test_a_disk_is_asked_about_again_at_once_when_it_reaches_a_higher_level(wire, disk):
    for used in (0.86, 0.89, 0.91):
        check(*DISKS[disk](used))

    assert [q["level"] for q in wire.questions] == [85, 90]


@pytest.mark.parametrize("disk", DISKS)
def test_a_disk_that_falls_and_climbs_back_to_the_same_level_is_not_asked_again(wire, disk):
    for used in (0.91, 0.86, 0.91):
        check(*DISKS[disk](used))

    assert [q["level"] for q in wire.questions] == [90]


@pytest.mark.parametrize("disk", DISKS)
def test_a_held_disk_is_left_alone_until_a_day_has_passed(wire, disk):
    wire.says("held")
    check(*DISKS[disk](OVER_BOTH_LINES))
    wire.later(hours=23)
    check(*DISKS[disk](OVER_BOTH_LINES))
    assert len(wire.questions) == 1

    wire.later(hours=1)
    check(*DISKS[disk](OVER_BOTH_LINES))
    assert len(wire.questions) == 2
    assert wire.pushed == []


@pytest.mark.parametrize(
    ("disk", "subject", "between", "below"),
    [("pool", POOL_KEY, 0.78, 0.70), ("container", CONTAINER_KEY, 0.82, 0.79)],
)
def test_a_disk_below_its_rearm_line_is_cleared(wire, disk, subject, between, below):
    check(*DISKS[disk](OVER_BOTH_LINES))
    check(*DISKS[disk](between))
    assert len(wire.questions) == 1 and wire.clears == []

    check(*DISKS[disk](below))
    assert wire.clears == [{"kinds": ["storage_warning"], "subject": subject}]

    check(*DISKS[disk](OVER_BOTH_LINES))
    assert len(wire.questions) == 2


def service(sid: str, group: str = "apps", repo: str | None = None) -> ServiceDef:
    return ServiceDef.model_construct(
        id=sid, name=sid.title(), group=group, repo=repo, lifecycle="active"
    )


SAZED = service("sazed", "sazed")
MEDIA = service("media")
BOTH_DOWN_KINDS = {"service_down", "app_down"}


def outage(*changes: tuple[ServiceDef, bool]) -> None:
    asyncio.run(alerts.outages([(s, up, "timeout") for s, up in changes], None))


def cleared(clears: list[dict]) -> dict[str, set[str]]:
    """The kinds cleared for each subject, however many calls carried them."""
    out: dict[str, set[str]] = {}
    for clear in clears:
        out.setdefault(clear["subject"], set()).update(clear["kinds"])
    return out


class Proxmox:
    pools: list[dict] = []


@pytest.fixture
def proxmox(monkeypatch) -> Proxmox:
    fake = Proxmox()

    async def storages(*_args):
        return fake.pools

    monkeypatch.setattr(alerts.homelab, "_pve", storages)
    return fake


def cycle(*changes: tuple[ServiceDef, bool]) -> None:
    transitions = [(s, up, "timeout") for s, up in changes]
    asyncio.run(service_health._run_alerts(transitions, []))


@pytest.mark.parametrize(
    ("down", "kind", "subjects"),
    [
        ([MEDIA], "app_down", ["service:media"]),
        ([SAZED], "service_down", ["service:sazed"]),
        ([SAZED, MEDIA], "service_down", ["service:sazed", "service:media"]),
    ],
)
def test_an_outage_is_asked_about_with_each_service_that_is_down(wire, down, kind, subjects):
    outage(*[(s, False) for s in down])

    (question,) = wire.questions
    assert (question["kind"], question["level"]) == (kind, None)
    assert sorted(question["subjects"]) == sorted(subjects)


def test_a_recovery_clears_both_down_kinds_for_each_service(wire):
    wire.says("held")

    outage((SAZED, True), (MEDIA, True))

    assert cleared(wire.clears) == {
        "service:sazed": BOTH_DOWN_KINDS,
        "service:media": BOTH_DOWN_KINDS,
    }
    assert wire.pushed == []


def test_a_held_alert_is_not_kept_for_the_next_cycle(wire, proxmox):
    wire.says("held")

    cycle((SAZED, False))
    cycle()

    assert len(wire.questions) == 1
    assert wire.pushed == []


REPO = "example/widget"
DEPLOY_SUBJECTS = ("deploy:example/widget", "deploy:widget")
FAILED_RUN_URL = f"https://github.com/{REPO}/actions/runs/1"


@pytest.fixture
def github(wire, monkeypatch):
    """The wire, with one active repo whose workflow runs the deploy check reads."""
    monkeypatch.setattr(settings, "github_token", "gh")
    monkeypatch.setattr(alerts, "load_registry", lambda: [service("widget", repo=REPO)])
    return wire


def run(run_id: int, conclusion: str, minutes: int = 0, name: str = "Deploy to Homelab") -> dict:
    return {
        "id": run_id,
        "name": name,
        "conclusion": conclusion,
        "updated_at": (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat(),
        "head_sha": "abc1234def",
        "head_commit": {"message": "fix: a thing"},
        "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
    }


def check_deploys(wire) -> None:
    wire.later(hours=1)
    asyncio.run(alerts.deploys())


def test_a_failed_deploy_is_asked_about_with_its_repo_as_subject(github):
    github.runs[REPO] = [run(1, "failure")]

    check_deploys(github)

    (question,) = github.questions
    assert (question["kind"], question["level"]) == ("deploy_failed", None)
    assert question["url"] == FAILED_RUN_URL
    assert len(question["subjects"]) == 1 and question["subjects"][0] in DEPLOY_SUBJECTS
    assert [p["url"] for p in github.pushed] == [github.go()]


def test_a_newer_successful_run_clears_the_failed_deploy(github):
    failed = run(1, "failure")
    github.runs[REPO] = [failed]
    check_deploys(github)
    assert len(github.questions) == 1 and github.clears == []

    github.runs[REPO] = [run(2, "success", minutes=5), failed]
    check_deploys(github)

    (subject,) = github.questions[0]["subjects"]
    assert {"kinds": ["deploy_failed"], "subject": subject} in github.clears


def test_a_failure_already_fixed_when_first_seen_is_not_left_open(github):
    github.runs[REPO] = [run(2, "success", minutes=5), run(1, "failure")]

    check_deploys(github)
    check_deploys(github)

    assert len(github.questions) == 1
    assert "clear" in github.log[github.log.index("ask") :]


@pytest.mark.parametrize(
    "other",
    [
        {"conclusion": "success", "minutes": -1},
        {"conclusion": "success", "minutes": 5, "name": "CI"},
        {"conclusion": "cancelled", "minutes": 5},
        {"conclusion": "skipped", "minutes": 5},
    ],
    ids=["an older success", "another workflow", "a cancelled deploy", "a skipped deploy"],
)
def test_a_run_that_does_not_fix_a_failed_deploy_clears_nothing(github, other):
    failed = run(1, "failure")
    github.runs[REPO] = sorted(
        [failed, run(2, **other)], key=lambda r: r["updated_at"], reverse=True
    )

    check_deploys(github)
    check_deploys(github)

    assert len(github.questions) == 1
    assert github.clears == []


def test_another_repos_success_does_not_clear_a_failed_deploy(github, monkeypatch):
    services = [service("widget", repo=REPO), service("gadget", repo="example/gadget")]
    monkeypatch.setattr(alerts, "load_registry", lambda: services)
    github.runs[REPO] = [run(1, "failure")]
    github.runs["example/gadget"] = [run(2, "success", minutes=5)]

    check_deploys(github)
    check_deploys(github)

    (question,) = github.questions
    assert question["subjects"][0] not in cleared(github.clears)


CLEAR_FAILURES = {
    "500": httpx.Response(500, json={"detail": "boom"}),
    "connection error": httpx.ConnectError("refused"),
    "timeout": httpx.ReadTimeout("timed out"),
}


@pytest.mark.parametrize("failure", CLEAR_FAILURES)
def test_a_clear_that_fails_is_tried_again_each_cycle_until_it_lands(wire, proxmox, failure):
    wire.clear_failure = CLEAR_FAILURES[failure]
    cycle((SAZED, True))
    first = len(wire.clears)
    assert first and len(wire.pushed) == 1

    cycle()
    second = len(wire.clears)
    assert second > first

    wire.clear_failure = None
    cycle()
    assert cleared(wire.clears[second:]) == {"service:sazed": BOTH_DOWN_KINDS}

    landed = len(wire.clears)
    cycle()
    assert len(wire.clears) == landed


def test_a_disk_clear_that_fails_is_tried_again(wire, proxmox):
    proxmox.pools = pool(OVER_BOTH_LINES)
    cycle()
    proxmox.pools = pool(BELOW_REARM)
    wire.clear_failure = httpx.ConnectError("refused")
    cycle()
    tried = len(wire.clears)
    assert tried

    wire.clear_failure = None
    cycle()

    assert cleared(wire.clears[tried:]) == {POOL_KEY: {"storage_warning"}}


def test_a_deploy_clear_that_fails_is_tried_again(github, proxmox):
    failed = run(1, "failure")
    github.runs[REPO] = [failed]
    check_deploys(github)
    github.runs[REPO] = [run(2, "success", minutes=5), failed]
    github.clear_failure = httpx.ConnectError("refused")
    check_deploys(github)
    tried = len(github.clears)
    assert tried

    github.clear_failure = None
    github.later(hours=1)
    cycle()

    (subject,) = github.questions[0]["subjects"]
    assert cleared(github.clears[tried:]) == {subject: {"deploy_failed"}}


def test_an_alert_that_could_not_be_sent_goes_out_later_without_asking_again(wire, proxmox):
    proxmox.pools = pool(OVER_BOTH_LINES)
    wire.push_failure = httpx.Response(500, text="boom")
    cycle()
    assert wire.pushed == []

    wire.push_failure = None
    cycle()
    cycle()

    assert [p["url"] for p in wire.pushed] == [wire.go()]
    assert len(wire.questions) == 1
    assert wire.unsent == []


def test_a_disk_with_room_is_cleared_once_after_a_start(wire, proxmox):
    proxmox.pools = pool(BELOW_REARM)
    cycle()
    cycle()

    assert wire.clears == [{"kinds": ["storage_warning"], "subject": POOL_KEY}]


def test_a_repo_whose_last_deploy_worked_is_cleared_once_after_a_start(github):
    github.runs[REPO] = [run(2, "success", minutes=-60 * 24), run(1, "failure", minutes=-60 * 48)]
    check_deploys(github)
    check_deploys(github)

    assert github.questions == []
    assert github.clears == [{"kinds": ["deploy_failed"], "subject": "deploy:widget"}]


def test_a_waiting_clear_is_sent_before_its_subject_is_asked_about_again(wire, proxmox):
    wire.clear_failure = httpx.ConnectError("refused")
    cycle((SAZED, True))
    wire.clear_failure = None
    wire.log.clear()

    cycle((SAZED, False))

    assert wire.log[0] == "clear"
    assert "ask" in wire.log[1:]
    assert "clear" not in wire.log[wire.log.index("ask") :]


def test_a_muted_services_recovery_is_cleared_too(wire):
    states = {"sazed": {"muted": True}}
    asyncio.run(alerts.outages([(SAZED, True, "ok")], states))

    assert wire.questions == []
    assert cleared(wire.clears) == {"service:sazed": BOTH_DOWN_KINDS}


def test_while_a_clear_will_not_land_its_subject_is_sent_without_asking(wire, proxmox):
    wire.clear_failure = httpx.ConnectError("refused")
    cycle((SAZED, True))
    wire.questions.clear()

    cycle((SAZED, False))

    assert [q for q in wire.questions if q["kind"] == "service_down"] == []
    assert any("Down" in p["title"] for p in wire.pushed)


def test_an_alert_pushover_rejects_is_taken_back(wire, proxmox):
    proxmox.pools = pool(OVER_BOTH_LINES)
    wire.push_failure = httpx.Response(400, text="bad token")
    cycle()

    assert wire.unsent == [f"/buzzes/{wire.buzz_id}/unsent"]


def test_an_unsent_sazed_did_not_take_is_tried_again(wire, proxmox):
    proxmox.pools = pool(OVER_BOTH_LINES)
    wire.push_failure = httpx.Response(400, text="bad token")
    wire.unsent_failure = httpx.ConnectError("refused")
    cycle()
    tried = len(wire.unsent)

    wire.unsent_failure = None
    cycle()
    cycle()

    assert len(wire.unsent) == tried + 1


@pytest.mark.parametrize("answered", [True, False])
def test_what_still_waits_at_a_stop_is_taken_back(wire, proxmox, answered):
    proxmox.pools = pool(OVER_BOTH_LINES)
    if not answered:
        wire.answer = httpx.ReadTimeout("timed out")
    wire.push_failure = httpx.Response(500, text="boom")
    cycle()
    assert wire.unsent == []

    asyncio.run(service_health.stop())

    (asked,) = wire.asked_ids
    assert wire.unsent == [f"/buzzes/{wire.buzz_id if answered else asked}/unsent"]


def test_a_deploy_fixed_and_broken_again_between_checks_is_cleared_first(github):
    github.runs[REPO] = [run(1, "failure")]
    check_deploys(github)
    github.log.clear()
    github.runs[REPO] = [
        run(3, "failure", minutes=10),
        run(2, "success", minutes=5),
        run(1, "failure"),
    ]
    check_deploys(github)

    assert github.log[:2] == ["clear", "ask"]
    assert "clear" not in github.log[1:]


def test_a_down_alert_that_goes_out_after_the_recovery_says_so(wire, proxmox):
    wire.push_failure = httpx.Response(500, text="boom")
    cycle((SAZED, False), (MEDIA, False))
    cycle((SAZED, True))
    wire.push_failure = None
    wire.says("held")
    cycle((MEDIA, True))

    (sent,) = wire.pushed
    assert sent["title"] == "Was down, now back: Sazed, Media"


def test_a_hanging_pushover_is_tried_once_for_all_the_disks(wire, monkeypatch):
    tries = []

    async def hang(*args, **_kwargs):
        tries.append(args)
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(alerts, "send_notice", hang)
    check(pool(OVER_BOTH_LINES), container(0.9))

    assert len(wire.questions) == 2
    assert len(tries) == 1


@pytest.mark.parametrize("answer", ["buzzed", None], ids=["lets it buzz", "does not answer"])
def test_a_recovery_is_told_once_when_the_down_alert_never_went_out(wire, proxmox, answer):
    wire.push_failure = httpx.Response(500, text="boom")
    cycle((SAZED, False))
    wire.push_failure = None
    if answer is None:
        wire.answer = httpx.ReadTimeout("timed out")
    cycle((SAZED, True))

    assert [p["title"] for p in wire.pushed] == ["Was down, now back: Sazed"]


def test_a_new_outage_is_asked_about_before_an_older_alert_is_sent(wire, proxmox):
    proxmox.pools = pool(OVER_BOTH_LINES)
    wire.push_failure = httpx.Response(500, text="boom")
    cycle()
    wire.log.clear()
    cycle((SAZED, False))

    assert wire.log[:2] == ["ask", "push failed"]


def test_a_clear_sazed_did_not_take_is_tried_at_a_stop(wire, proxmox):
    wire.clear_failure = httpx.Response(500, text="boom")
    cycle((SAZED, True))
    wire.clear_failure = None
    wire.clears.clear()

    asyncio.run(service_health.stop())

    assert cleared(wire.clears)["service:sazed"] == {"service_down", "app_down"}
