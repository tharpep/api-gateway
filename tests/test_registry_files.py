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


def test_only_the_line_to_the_media_apps_is_a_watch_line():
    watched = [(e["from"], e["to"]) for e in _built()["edges"] if e["watch"]]
    assert watched == [("gateway", "media")]


def test_the_media_apps_and_their_line_stay_off_the_public_map():
    public = arch_map.build_public(_built(), None)
    assert "media" not in {n["id"] for n in public["nodes"]}
    assert "media" not in {e["to"] for e in public["edges"]}
    assert all("watch" not in e for e in public["edges"])
