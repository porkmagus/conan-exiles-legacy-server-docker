"""The bounded Workshop reuse index.

These tests are about *identity*: the index is a promise that a given mod id's
bytes can be found in a named generation, and every promise must be re-proved
against the bytes before anything is reused. A cache that can be lied to is
worse than no cache, because it would activate tampered content silently.
"""

from __future__ import annotations

import json
import os

from conftest import FakeSteam

from cond.envcfg import ModSelection, Settings
from cond.log import Logger
from cond.modcache import CACHE_SCHEMA, ModCache
from cond.mods import ModManager
from cond.paths import Paths


def _settings(**overrides) -> Settings:
    base = {
        "admin_password": "admin-secret-1",
        "backup_enabled": False,
        "mods": ModSelection(managed=True, ids=(111, 222)),
        "keep_generations": 2,
    }
    base.update(overrides)
    return Settings(**base)


def _manager(paths: Paths, steam: FakeSteam, log: Logger, settings: Settings | None = None) -> ModManager:
    return ModManager(settings or _settings(), paths, steam, log)


def test_index_is_written_after_activation_and_round_trips(
    paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    fake_steam.workshop_files = {111: ["a.pak"], 222: ["b.pak", "Sub/c.pak"]}
    manager = _manager(paths, fake_steam, log)
    generation = manager.sync(ModSelection(managed=True, ids=(111, 222)))
    assert generation is not None

    index = ModCache(paths, log).load(bootstrap=False)
    assert index.items[111].generation == generation.generation_id
    assert index.items[222].generation == generation.generation_id
    assert sorted(entry.relative_path for entry in index.items[222].files) == ["Sub/c.pak", "b.pak"]
    assert index.items[111].verified_at > 0
    # The on-disk schema is declared and ignored keys are tolerated (additive).
    payload = json.loads(paths.mod_cache_index.read_text(encoding="utf-8"))
    assert payload["schema"] == CACHE_SCHEMA
    payload["future_key"] = {"anything": 1}
    paths.mod_cache_index.write_text(json.dumps(payload), encoding="utf-8")
    assert ModCache(paths, log).load(bootstrap=False).items[111].generation == generation.generation_id


def test_a_corrupt_index_is_empty_not_fatal(paths: Paths, log: Logger) -> None:
    paths.mod_cache_index.parent.mkdir(parents=True, exist_ok=True)
    paths.mod_cache_index.write_text("{not json", encoding="utf-8")
    index = ModCache(paths, log).load(bootstrap=False)
    assert index.items == {}


def test_bootstrap_indexes_retained_generations_without_reading_paks(
    paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    """An upgraded volume has generations but no index; that is enough."""
    fake_steam.workshop_files = {111: ["a.pak"]}
    manager = _manager(paths, fake_steam, log)
    generation = manager.sync(ModSelection(managed=True, ids=(111,)))
    assert generation is not None
    paths.mod_cache_index.unlink()

    index = ModCache(paths, log).load()
    assert index.items[111].generation == generation.generation_id
    assert index.items[111].provenance == "generation"
    # Nothing is written by a read: the index is only rebuilt in memory.
    assert not paths.mod_cache_index.exists()


def test_a_generation_whose_name_is_not_its_hash_is_never_indexed(
    paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    fake_steam.workshop_files = {111: ["a.pak"]}
    manager = _manager(paths, fake_steam, log)
    generation = manager.sync(ModSelection(managed=True, ids=(111,)))
    assert generation is not None
    impostor = paths.gens_dir / "deadbeefcafe"
    impostor.mkdir()
    (impostor / "manifest.json").write_text(
        (generation.directory / "manifest.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    index = ModCache(paths, log).index_retained_generations()
    assert "deadbeefcafe" not in index.generations
    assert index.items[111].generation == generation.generation_id


def test_a_manifest_path_that_escapes_the_volume_is_refused(
    paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    fake_steam.workshop_files = {111: ["a.pak"]}
    manager = _manager(paths, fake_steam, log)
    generation = manager.sync(ModSelection(managed=True, ids=(111,)))
    assert generation is not None
    manifest = json.loads((generation.directory / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"][0]["path"] = "../../etc/passwd"
    (generation.directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    index = ModCache(paths, log).index_retained_generations()
    assert index.items == {}, "a traversal path must never become a reuse source"


def test_pinned_generations_stay_within_the_retention_budget(
    paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    """The index may pin reuse sources, but never more than the operator allows."""
    manager = _manager(paths, fake_steam, log, _settings(keep_generations=2))
    for index in range(5):
        fake_steam.workshop_files = {111: [f"v{index}.pak"]}
        manager.sync_with_plan(ModSelection(managed=True, ids=(111,)), force=True)
    cache = ModCache(paths, log)
    assert len(cache.protected_generations(limit=2)) <= 2
    assert len([path for path in paths.gens_dir.iterdir() if path.is_dir()]) <= 3


def test_no_hardlink_or_symlink_ever_appears_in_a_generation(
    paths: Paths, fake_steam: FakeSteam, log: Logger
) -> None:
    """Reuse copies and proves bytes; it never shares an inode."""
    fake_steam.workshop_files = {111: ["a.pak"]}
    manager = _manager(paths, fake_steam, log)
    first = manager.sync(ModSelection(managed=True, ids=(111,)))
    assert first is not None
    fake_steam.workshop_files = {111: ["a.pak"], 222: ["b.pak"]}
    second = manager.sync(ModSelection(managed=True, ids=(111, 222)))
    assert second is not None
    assert second.generation_id != first.generation_id
    inodes = {
        os.stat(path).st_ino
        for path in paths.gens_dir.rglob("*.pak")
        if path.is_file() and not path.is_symlink()
    }
    assert len(inodes) == len(list(paths.gens_dir.rglob("*.pak"))), "each pak is its own file"
    assert not [path for path in paths.gens_dir.rglob("*") if path.is_symlink()]


def test_cache_survives_selection_churn_and_manager_recreation(paths, fake_steam, log):
    ids = tuple(range(100, 145))
    fake_steam.workshop_files = {mod_id: ["root.pak", "nested/second.pak"] for mod_id in ids}
    selection = ModSelection(managed=True, ids=ids, source="manual")
    initial = _manager(paths, fake_steam, log).sync(selection)
    assert initial is not None
    for order in [(), (100,), (101,), (102,), *[(mod_id, 100) for mod_id in ids[3:17]]]:
        result = _manager(paths, fake_steam, log).sync(ModSelection(managed=True, ids=order, source="manual"))
        assert result is not None and result.ids == order
        assert paths.modlist.read_text().splitlines() == result.modlist_lines()
    assert not initial.directory.exists()
    restored = _manager(paths, fake_steam, log).sync(selection)
    assert restored is not None and restored.files == initial.files
    assert fake_steam.workshop_calls == [ids]


def test_migration_retries_before_pruning_any_legacy_source(paths, fake_steam, log, monkeypatch):
    import pytest

    from cond import modcache
    from cond.errors import ModsError

    fake_steam.workshop_files = {111: ["a.pak"], 222: ["b.pak"]}
    manager = _manager(paths, fake_steam, log)
    full = ModSelection(managed=True, ids=(111, 222))
    legacy = manager.sync(full)
    assert legacy is not None
    store = modcache.WorkshopStore(paths, log)
    # Emulate a pre-upgrade volume. The retained generation remains intact.
    import shutil

    shutil.rmtree(store.root)
    original_write = modcache.write_text_atomic

    def fail_second_record(path, *args, **kwargs):
        if path == store._record(222):
            raise OSError("simulated full disk writing second item record")
        return original_write(path, *args, **kwargs)

    monkeypatch.setattr(modcache, "write_text_atomic", fail_second_record)
    empty = ModSelection(managed=True, ids=())
    with pytest.raises(ModsError, match="cannot retain legacy Workshop content"):
        manager.sync(empty)
    assert paths.modlist.read_text().splitlines() == legacy.modlist_lines()
    assert legacy.directory.is_dir()
    assert store.lookup(111) is not None and not store.migrated
    monkeypatch.setattr(modcache, "write_text_atomic", original_write)
    manager.sync(empty)
    assert store.migrated and store.lookup(222) is not None
    assert paths.modlist.read_text() == ""
    assert manager.sync(full).files == legacy.files
    assert fake_steam.workshop_calls == [(111, 222)]


def test_durable_item_corruption_fetches_only_that_item(paths, fake_steam, log):
    from cond.modcache import WorkshopStore

    fake_steam.workshop_files = {111: ["a.pak"], 222: ["b.pak"]}
    manager = _manager(paths, fake_steam, log, _settings(keep_generations=1))
    selection = ModSelection(managed=True, ids=(111, 222))
    older = manager.sync(selection)
    manager.sync(ModSelection(managed=True, ids=(111,)))
    assert not older.directory.exists()
    store = WorkshopStore(paths, log)
    directory, cached = store.lookup(222)
    pak = directory.directory / "222" / "b.pak"
    initial = pak.read_bytes()
    pak.write_bytes(b"x" * len(initial))
    paths.mod_cache_index.write_text("{broken json", encoding="utf-8")
    restored = manager.sync(selection)
    assert restored.files == older.files == (*restored.items()[111].files, *cached.files)
    assert fake_steam.workshop_calls == [(111, 222), (222,)]
    assert pak.read_bytes() == initial


def test_prune_reports_superseded_versions_and_preserves_current(paths, fake_steam, log):
    from cond.modcache import WorkshopStore

    manager = _manager(paths, fake_steam, log)
    selection = ModSelection(managed=True, ids=(111,))
    fake_steam.workshop_files = {111: ["v1.pak"]}
    first = manager.sync(selection)
    fake_steam.workshop_files = {111: ["v2.pak"]}
    second = manager.sync_with_plan(selection, force=True).generation
    store = WorkshopStore(paths, log)
    report = store.report()
    assert report["items"] == report["cleanup_candidates"] == 1
    assert report["removed"] == 0
    assert store.report(prune=True)["removed"] == 1
    assert store.report()["cleanup_candidates"] == 0
    assert store.lookup(111)[1] == second.items()[111]
    assert first.directory.is_dir() and second.directory.is_dir()
