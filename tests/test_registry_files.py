"""The committed registry and map: every active service is checked and has a box."""

from app import arch_map
from app.registry import load_registry

ACTIVE = [s for s in load_registry() if s.lifecycle == "active"]


def _built(containers=None):
    latest = {s.id: {"up": True} for s in ACTIVE}
    return arch_map.build(latest, None, containers, None)


def test_every_active_service_has_a_health_check():
    assert [s.id for s in ACTIVE if s.health is None] == []


def test_every_active_service_has_its_own_box():
    assert [n["id"] for n in _built()["nodes"] if not n["placed"]] == []


def test_containers_that_run_are_listed():
    listed = {s.container for s in ACTIVE}
    assert {103, 104, 105, 106, 108, 109, 110, 111, 112, 113, 114} <= listed


def test_the_notes_browser_and_orchestrator_stay_off_the_public_map():
    public = {n["id"] for n in arch_map.build_public(_built(), None)["nodes"]}
    assert public.isdisjoint({"vault", "browser", "orchestrator"})
    assert "gateway" in public


def test_only_the_lines_that_just_check_something_are_watch_lines():
    watched = {(e["from"], e["to"]) for e in _built()["edges"] if e["watch"]}
    assert watched == {("gateway", "media"), ("gateway", "proxmox")}


def test_the_public_map_keeps_the_watch_line_to_the_host():
    edges = arch_map.build_public(_built(), None)["edges"]
    assert {"from": "gateway", "to": "proxmox", "quiet": True, "route": None} in edges
