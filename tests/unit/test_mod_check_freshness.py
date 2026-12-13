"""The change check must not download the pack to find out nothing changed.

The Workshop update check (now driven by ``AUTO_UPDATE``) once meant "download all 49
items on every poll", which is the same incident as a start that re-downloads
everything. The metadata path is now: verify what is on disk, ask Steam whether
each item's ``time_updated`` moved, download only the items whose hint moved.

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


def test_the_check_job_transfers_nothing_when_steam_agrees(
    paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    manager = _prepare(paths, fake_steam, log)
    fake_steam.workshop_calls.clear()
    from cond.daemon import Daemon, ModCheckResult

    workshop = StubWorkshop(stamps={111: 1000, 222: 2000})
    bare = _Bare(manager, workshop, log)
    # Prime the baseline, then run the real job twice.
    Daemon._stale_items(bare, (111, 222), ModCache(paths, log).load(), ModCache(paths, log))  # type: ignore[arg-type]
    for _ in range(2):
        result = Daemon._mods_check_job(bare)  # type: ignore[arg-type]
        assert isinstance(result, ModCheckResult)
        assert result.changed is False
        assert result.freshness == "metadata"
    assert fake_steam.workshop_calls == [], "no SteamCMD download for an unchanged set"


def test_delta_prepares_complete_candidate_and_commits_hint_at_activation(paths, fake_steam, log):
    from cond.daemon import Daemon

    manager = _prepare(paths, fake_steam, log)
    _stale(paths, manager, StubWorkshop(stamps={111: 1000, 222: 2000}), log)
    bare = _Bare(manager, StubWorkshop(stamps={111: 1000, 222: 2999}), log)
    fake_steam.workshop_files[222] = ["b-new.pak"]
    result = Daemon._mods_check_job(bare)
    assert fake_steam.workshop_calls == [(111, 222), (222,)]
    assert result.changed and result.prepared is not None
    assert ModCache(paths, log).load().items[222].time_updated == 2000
    assert manager.active_generation().items()[222].names == ("b.pak",)
    applied = manager.sync_prepared(manager.settings.mods, result.prepared)
    assert (applied.reused, applied.fetched) == (1, 1)
    assert applied.generation.items()[222].names == ("b-new.pak",)
    assert ModCache(paths, log).load().items[222].time_updated == 2999
