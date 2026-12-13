"""The Workshop update check must not download the pack to find out nothing changed.

Every server start (and every maintenance restart) checks the managed items
against Steam; there is no background polling. A check once meant "download all
49 items", which is the same incident as a start that re-downloads everything.
The metadata path is: verify what is on disk, ask Steam whether each item's
``time_updated`` moved, download only the items whose hint moved.

These tests pin that contract, including the two cases that must never cost a
transfer: an index with no recorded hint yet (an upgraded volume) and a Steam
metadata endpoint that is unavailable.
"""

from __future__ import annotations

from dataclasses import dataclass

from conftest import FakeSteam

from cond.envcfg import ModSelection, Settings
from cond.log import Logger
from cond.modcache import ModCache
from cond.mods import ModManager
from cond.paths import Paths
from cond.workshop import ModMetadata


def _settings(**overrides) -> Settings:
    base = {
        "admin_password": "admin-secret-1",
        "backup_enabled": False,
        "mods": ModSelection(managed=True, ids=(111, 222)),
        "keep_generations": 3,
    }
    base.update(overrides)
    return Settings(**base)


@dataclass
class StubWorkshop:
    """Steam's public metadata, with whatever answer the test wants."""

    stamps: dict[int, int]
    error: Exception | None = None
    calls: int = 0

    def published_file_details(self, ids):
        self.calls += 1
        if self.error is not None:
            raise self.error
        wanted = set(ids)
        return {
            item_id: ModMetadata(
                publishedfileid=item_id,
                result=1,
                title=f"Mod {item_id}",
                consumer_app_id=440900,
                creator_app_id=440900,
                file_size=1024,
                time_updated=self.stamps.get(item_id),
                visibility=0,
                banned=False,
            )
            for item_id in wanted
        }


class _Clock:
    def wall(self) -> float:
        return 1_800_000_000.0


class _Bare:
    """The collaborators the check job needs, without a supervision loop."""

    def __init__(self, manager: ModManager, workshop: StubWorkshop, log: Logger) -> None:
        self.mod_manager = manager
        self.workshop = workshop
        self.log = log
        self.timing = _Clock()
        self.settings = manager.settings
        self.paths = manager.paths
        self.steam = manager.steam

    def _stale_items(self, ids, index, cache, **kwargs):
        from cond.daemon import Daemon

        return Daemon._stale_items(self, ids, index, cache, **kwargs)  # type: ignore[arg-type]


def _prepare(paths: Paths, fake_steam: FakeSteam, log: Logger) -> ModManager:
    fake_steam.workshop_files = {111: ["a.pak"], 222: ["b.pak"]}
    manager = ModManager(_settings(), paths, fake_steam, log)
    generation = manager.sync(ModSelection(managed=True, ids=(111, 222)))
    assert generation is not None
    return manager


def _stale(paths: Paths, manager: ModManager, workshop: StubWorkshop, log: Logger):
    cache = ModCache(paths, log)
    index = cache.load()
    return _Bare(manager, workshop, log)._stale_items((111, 222), index, cache)


def test_no_recorded_hint_is_adopted_instead_of_downloaded(
    paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    """An upgraded volume has no ``time_updated`` yet; it must not pay for one."""
    manager = _prepare(paths, fake_steam, log)
    workshop = StubWorkshop(stamps={111: 1000, 222: 2000})
    stale, freshness = _stale(paths, manager, workshop, log)
    assert stale == [], "an unknown baseline is adopted, not treated as a change"
    assert freshness == "metadata"
    # The stamps are recorded, so the *next* check can tell a change from a no-op.
    index = ModCache(paths, log).load(bootstrap=False)
    assert index.items[111].time_updated == 1000
    assert index.items[222].time_updated == 2000


def test_one_moved_item_is_the_only_one_selected(
    paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    manager = _prepare(paths, fake_steam, log)
    _stale(paths, manager, StubWorkshop(stamps={111: 1000, 222: 2000}), log)
    stale, freshness = _stale(paths, manager, StubWorkshop(stamps={111: 1000, 222: 2999}), log)
    assert stale == [222]
    assert freshness == "metadata"


def test_unavailable_metadata_preserves_local_bytes_and_says_unknown(
    paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    manager = _prepare(paths, fake_steam, log)
    from cond.errors import WorkshopError

    workshop = StubWorkshop(stamps={}, error=WorkshopError("steam api is down"))
    stale, freshness = _stale(paths, manager, workshop, log)
    assert stale == [], "an unreachable endpoint is not evidence of a change"
    assert freshness == "unknown"
    assert workshop.calls == 1


def _daemon(paths: Paths, fake_steam: FakeSteam, log: Logger, make_settings, workshop: StubWorkshop, **overrides):
    from cond.daemon import Daemon

    fake_steam.workshop_files = {111: ["a.pak"], 222: ["b.pak"]}
    overrides.setdefault("mods", ModSelection(managed=True, ids=(111, 222)))
    overrides.setdefault("auto_update", True)
    daemon = Daemon(make_settings(**overrides), paths, log, steam=fake_steam, run_forever=False)
    daemon.workshop = workshop
    return daemon


def test_a_start_transfers_nothing_when_steam_agrees(paths, fake_steam, log, make_settings) -> None:
    daemon = _daemon(paths, fake_steam, log, make_settings, StubWorkshop(stamps={111: 1000, 222: 2000}))
    selection = daemon.settings.mods
    daemon.mod_manager.sync(selection)
    fake_steam.workshop_calls.clear()
    for _ in range(2):  # the first start adopts the baseline, the second compares against it
        assert daemon._apply_upstream_changes(selection) is None
    assert fake_steam.workshop_calls == [], "no SteamCMD download for an unchanged set"
    assert daemon.mod_freshness_label() == "metadata"


def test_a_start_fetches_only_the_items_steam_updated(paths, fake_steam, log, make_settings) -> None:
    daemon = _daemon(paths, fake_steam, log, make_settings, StubWorkshop(stamps={111: 1000, 222: 2000}))
    selection = daemon.settings.mods
    daemon.mod_manager.sync(selection)
    assert daemon._apply_upstream_changes(selection) is None  # baseline recorded
    daemon.workshop = StubWorkshop(stamps={111: 1000, 222: 2999})
    fake_steam.workshop_files[222] = ["b-new.pak"]
    fake_steam.workshop_calls.clear()

    generation = daemon._apply_upstream_changes(selection)

    assert fake_steam.workshop_calls == [(222,)], "only the item Steam updated is transferred"
    assert generation is not None and generation.items()[222].names == ("b-new.pak",)
    assert generation.items()[111].names == ("a.pak",)
    assert daemon.mod_manager.active_generation().generation_id == generation.generation_id
    assert ModCache(paths, log).load().items[222].time_updated == 2999


def test_a_failed_update_starts_the_verified_installed_version(paths, fake_steam, log, make_settings) -> None:
    daemon = _daemon(paths, fake_steam, log, make_settings, StubWorkshop(stamps={111: 1000, 222: 2000}))
    selection = daemon.settings.mods
    before = daemon.mod_manager.sync(selection)
    assert daemon._apply_upstream_changes(selection) is None
    daemon.workshop = StubWorkshop(stamps={111: 1000, 222: 2999})
    fake_steam.workshop_files[222] = []  # the update download produces no PAK

    assert daemon._apply_upstream_changes(selection) is None, "the caller starts the verified local bytes"
    assert daemon.mod_manager.active_generation().generation_id == before.generation_id
    # The new hint is not recorded, so the next start tries the update again.
    assert ModCache(paths, log).load().items[222].time_updated == 2000
    assert daemon.mod_freshness_label() == "unknown"


def test_a_lockfile_is_never_checked_against_steam(paths, fake_steam, log, make_settings) -> None:
    workshop = StubWorkshop(stamps={111: 1000, 222: 2999})
    lock = ModSelection(managed=True, ids=(111, 222), source="lock")
    daemon = _daemon(paths, fake_steam, log, make_settings, workshop, mods=lock)
    assert daemon._apply_upstream_changes(lock) is None
    assert workshop.calls == 0
    assert daemon._mods_check_upstream() is False
    assert _daemon(paths, fake_steam, log, make_settings, workshop)._mods_check_upstream() is True
    assert _daemon(paths, fake_steam, log, make_settings, workshop, mods=ModSelection(managed=True))._mods_check_upstream() is False


def test_auto_update_false_freezes_the_mods_too(paths, fake_steam, log, make_settings) -> None:
    workshop = StubWorkshop(stamps={111: 1000, 222: 2999})
    daemon = _daemon(paths, fake_steam, log, make_settings, workshop, auto_update=False)
    daemon.mod_manager.sync(daemon.settings.mods)
    assert daemon._apply_upstream_changes(daemon.settings.mods) is None
    assert workshop.calls == 0
    assert daemon._mods_check_upstream() is False
