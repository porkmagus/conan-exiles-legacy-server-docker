"""The bounded Workshop reuse index.

These tests are about *identity*: the index is a promise that a given mod id's
bytes can be found in a named generation, and every promise must be re-proved
against the bytes before anything is reused. A cache that can be lied to is
worse than no cache, because it would activate tampered content silently.
"""

from __future__ import annotations

import json
import os
import shutil

import pytest
from conftest import FakeSteam

from cond import mods as mods_module
from cond.envcfg import ModSelection, Settings
from cond.errors import ModsError
from cond.log import Logger
from cond.modcache import CACHE_SCHEMA, ModCache, WorkshopStore
from cond.modlock import lock_from_generation, rollback, write_lock
from cond.mods import ModManager, sha256_file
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


@pytest.mark.parametrize("mutate_before_cleanup", [False, True])
def test_generation_prune_rechecks_the_identity_of_already_verified_cache_bytes(
    paths, fake_steam, log, monkeypatch, mutate_before_cleanup,
):
    fake_steam.workshop_files = {111: ["a.pak"], 222: ["b.pak"]}
    manager = _manager(paths, fake_steam, log, _settings(keep_generations=1))
    previous = manager.sync(ModSelection(managed=True, ids=(111, 222)))
    damaged = previous.directory / "111" / "a.pak"
    damaged.write_bytes(b"?" * damaged.stat().st_size)
    store = WorkshopStore(paths, log)
    cache, item = store.lookup(111)
    pak = cache.directory / "111" / "a.pak"
    hashes = []
    hash_stable = mods_module._hash_stable

    def observe_hash(path):
        if path == pak:
            hashes.append(path)
        return hash_stable(path)

    activate = manager._activate

    def activate_then_edit(lines):
        activate(lines)
        if mutate_before_cleanup:
            info = pak.stat()
            pak.write_bytes(b"!" * info.st_size)
            os.utime(pak, ns=(info.st_atime_ns, info.st_mtime_ns))

    monkeypatch.setattr(mods_module, "_hash_stable", observe_hash)
    monkeypatch.setattr(manager, "_activate", activate_then_edit)
    result = manager.sync(ModSelection(managed=True, ids=(111,)))

    assert result.ids == (111,)
    assert sha256_file(result.directory / "111" / "a.pak") == item.files[0].sha256
    assert fake_steam.workshop_calls == [(111, 222)]
    assert len(hashes) == (2 if mutate_before_cleanup else 1)
    assert previous.directory.is_dir() == mutate_before_cleanup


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


@pytest.mark.parametrize("bad_path", ["../../outside.pak", "D:/outside.pak", "\ud800.pak"])
def test_unsafe_manifest_paths_are_refused(
    paths: Paths, fake_steam: FakeSteam, log: Logger, bad_path: str,
) -> None:
    fake_steam.workshop_files = {111: ["a.pak"]}
    manager = _manager(paths, fake_steam, log)
    generation = manager.sync(ModSelection(managed=True, ids=(111,)))
    assert generation is not None
    manifest = json.loads((generation.directory / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"][0]["path"] = bad_path
    (generation.directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    index = ModCache(paths, log).index_retained_generations()
    assert index.items == {}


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


@pytest.mark.parametrize("damage", ["absent", "same-size"])
def test_migration_retries_before_pruning_any_legacy_source(paths, fake_steam, log, monkeypatch, damage):
    from cond import modcache

    fake_steam.workshop_files = {111: ["a.pak"], 222: ["b.pak"]}
    manager = _manager(paths, fake_steam, log)
    full = ModSelection(managed=True, ids=(111, 222))
    legacy = manager.sync(full)
    assert legacy is not None
    store = modcache.WorkshopStore(paths, log)
    # Emulate a pre-upgrade volume. The retained generation remains intact.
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
    source, item = store.lookup(111)
    retained = source.directory / "111" / item.files[0].relative_path
    if damage == "absent":
        retained.unlink()
    else:
        retained.write_bytes(b"x" * item.files[0].size)
    monkeypatch.setattr(modcache, "write_text_atomic", original_write)
    manager.sync(empty)
    assert store.migrated and store.lookup(222) is not None
    assert retained.is_file() and sha256_file(retained) == item.files[0].sha256
    assert paths.modlist.read_text() == ""
    assert manager.sync(full).files == legacy.files
    assert fake_steam.workshop_calls == [(111, 222)]


def test_durable_item_corruption_fetches_only_that_item(paths, fake_steam, log):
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


@pytest.mark.parametrize("damage", ["missing", "same-size"])
def test_inactive_item_repairs_durable_copy_from_equivalent_generation(paths, fake_steam, log, damage):
    manager = _manager(paths, fake_steam, log)
    full = ModSelection(managed=True, ids=(111, 222))
    fake_steam.workshop_files = {111: ["main.pak", "nested/bonus.pak"], 222: ["other.pak"]}
    original = manager.sync(full)
    store = WorkshopStore(paths, log)
    cache, item = store.lookup(111)
    # Keep both generations, with 111 deselected from the active one.
    manager.sync(ModSelection(managed=True, ids=(222,)))
    target = cache.directory / "111" / item.files[0].relative_path
    if damage == "missing":
        target.unlink()
    else:
        target.write_bytes(b"x" * item.files[0].size)
    record_before = store._record(111).read_bytes()

    restored = _manager(paths, fake_steam, log).sync(full)
    assert restored.files == original.files
    assert paths.modlist.read_text().splitlines() == original.modlist_lines()
    assert fake_steam.workshop_calls == [(111, 222)]
    assert all(sha256_file(cache.directory / "111" / entry.relative_path) == entry.sha256 for entry in item.files)
    assert store._record(111).read_bytes() == record_before  # no new freshness/build provenance


@pytest.mark.parametrize("pointer_present", [True, False])
def test_damaged_new_current_is_not_replaced_with_a_different_rollback_version(
    paths, fake_steam, log, pointer_present,
):
    manager = _manager(paths, fake_steam, log, _settings(keep_generations=1))
    selected = ModSelection(managed=True, ids=(111,))
    fake_steam.workshop_files = {111: ["old.pak"]}
    older = manager.sync(selected)
    # Retain a pinned rollback as an independent source of the old bytes.
    write_lock(paths.modlocks_dir / "old.json", lock_from_generation(older))
    fake_steam.workshop_files = {111: ["new.pak"]}
    newer = manager.sync_with_plan(selected, force=True).generation
    manager.sync(ModSelection(managed=True, ids=()))
    store = WorkshopStore(paths, log)
    cache, item = store.lookup(111)
    (cache.directory / "111" / "new.pak").unlink()
    if not pointer_present:
        store._record(111).unlink()
    shutil.rmtree(newer.directory)
    assert older.directory.is_dir()
    assert item == newer.items()[111]
    store.migration_marker.unlink()
    manager.sync(ModSelection(managed=True, ids=()))
    if pointer_present:
        assert store.lookup(111)[1] == item
    else:
        assert store.lookup(111) is None

    restored = _manager(paths, fake_steam, log).sync(selected)
    assert restored.files == newer.files
    assert fake_steam.workshop_calls == [(111,), (111,), (111,)]
    assert store.lookup(111)[1] == item


def test_prune_preserves_cache_versions_for_active_and_pinned_generations(paths, fake_steam, log):
    manager = _manager(paths, fake_steam, log)
    selected = ModSelection(managed=True, ids=(111,))
    fake_steam.workshop_files = {111: ["active.pak"]}
    active = manager.sync(selected)
    fake_steam.workshop_files = {111: ["pinned.pak"]}
    pinned = manager.sync_with_plan(selected, force=True).generation
    write_lock(paths.modlocks_dir / "pinned.json", lock_from_generation(pinned))
    fake_steam.workshop_files = {111: ["current.pak"]}
    # Keep the original generation on disk for the rollback.
    keep_three = _manager(paths, fake_steam, log, _settings(keep_generations=3))
    current = keep_three.sync_with_plan(selected, force=True).generation
    rollback(paths, log, active.generation_id)
    store = WorkshopStore(paths, log)
    assert store.report()["cleanup_candidates"] == 0
    assert store.report(prune=True)["removed"] == 0
    assert store.lookup(111)[1] == current.items()[111]
    for generation in (active, pinned, current):
        item = generation.items()[111]
        assert sha256_file(store._directory(item) / "111" / item.names[0]) == item.files[0].sha256


def test_generation_prune_preserves_last_verified_source_when_cache_is_damaged(paths, fake_steam, log):
    manager = _manager(paths, fake_steam, log, _settings(keep_generations=1))
    fake_steam.workshop_files = {111: ["first.pak"], 222: ["second.pak"]}
    first = manager.sync(ModSelection(managed=True, ids=(111,)))
    store = WorkshopStore(paths, log)
    cache, item = store.lookup(111)
    (cache.directory / "111" / item.names[0]).unlink()

    manager.sync(ModSelection(managed=True, ids=(222,)))
    durable = cache.directory / "111" / item.names[0]
    retained = first.directory / "111" / item.names[0]
    assert any(pak.is_file() and sha256_file(pak) == item.files[0].sha256 for pak in (durable, retained))
    restored = _manager(paths, fake_steam, log).sync(ModSelection(managed=True, ids=(111,)))
    assert restored.files == first.files
    assert fake_steam.workshop_calls == [(111,), (222,)]


@pytest.mark.parametrize("damage", ["missing-pointer", "corrupt-pointer", "wrong-app", "symlink-pointer"])
@pytest.mark.parametrize("keep_index", [False, True])
def test_damaged_pointer_recovers_from_existing_object_and_generation(
    paths, fake_steam, log, damage, keep_index,
):
    selected = ModSelection(managed=True, ids=(111,))
    manager = _manager(paths, fake_steam, log)
    first = manager.sync(selected)
    manager.sync(ModSelection(managed=True, ids=()))
    if not keep_index:
        paths.mod_cache_index.unlink()
    store = WorkshopStore(paths, log)
    pointer = store._record(111)
    old_record = pointer.read_text()
    sentinel = paths.root / "keep.json"
    sentinel.write_text(old_record)
    if damage == "missing-pointer":
        pointer.unlink()
    elif damage == "corrupt-pointer":
        pointer.write_text("{broken}")
    elif damage == "wrong-app":
        pointer.write_text(json.dumps({**json.loads(old_record), "app": 443030}))
    else:
        pointer.unlink()
        pointer.symlink_to(sentinel)

    restored = _manager(paths, fake_steam, log).sync(selected)
    assert restored.files == first.files
    assert fake_steam.workshop_calls == [(111,)]
    assert store.lookup(111)[1] == first.items()[111]
    assert not pointer.is_symlink()
    assert sentinel.read_text() == old_record


@pytest.mark.parametrize("failed_commit", ["pak", "record-fsync", "marker", "marker-fsync"])
def test_first_unchanged_migration_is_retryable_at_commit_boundaries(
    paths, fake_steam, log, monkeypatch, failed_commit,
):
    from cond import modcache

    selected = ModSelection(managed=True, ids=(111,))
    manager = _manager(paths, fake_steam, log)
    fresh = manager.sync(selected)
    store = WorkshopStore(paths, log)
    shutil.rmtree(store.root)
    # An old completion marker cannot hide a v1 migration gap.
    store.root.mkdir(parents=True)
    (store.root / ".migration-v1").write_text("complete\n")
    original_list = paths.modlist.read_bytes()
    write = modcache.write_text_atomic
    sync = modcache._sync_directory
    place = modcache._place_verified

    def fail_marker(path, *args, **kwargs):
        if path == store.migration_marker:
            raise OSError("interrupted before migration marker")
        return write(path, *args, **kwargs)

    def fail_directory_sync(path):
        if failed_commit == "record-fsync" and path == store._record(111).parent and store._record(111).exists():
            raise OSError("interrupted after pointer rename")
        if failed_commit == "marker-fsync" and path == store.root and store.migration_marker.exists():
            raise OSError("interrupted after marker rename")
        return sync(path)

    def interrupt_after_copy(*args, **kwargs):
        place(*args, **kwargs)
        raise OSError("interrupted after PAK rename")

    with monkeypatch.context() as patch:
        if failed_commit == "marker":
            patch.setattr(modcache, "write_text_atomic", fail_marker)
        elif failed_commit.endswith("-fsync"):
            patch.setattr(modcache, "_sync_directory", fail_directory_sync)
        else:
            patch.setattr(modcache, "_place_verified", interrupt_after_copy)
        with pytest.raises(ModsError, match="cannot retain legacy Workshop content"):
            manager.sync(selected)
        assert paths.modlist.read_bytes() == original_list
        assert fresh.directory.is_dir()
        assert store.migrated == (failed_commit == "marker-fsync")

    restored = _manager(paths, fake_steam, log).sync(selected)
    assert restored.files == fresh.files
    assert fake_steam.workshop_calls == [(111,)]
    assert store.migrated and store.lookup(111)[1] == fresh.items()[111]


def test_interrupted_cache_prune_cannot_remove_current_content(paths, fake_steam, log, monkeypatch):
    selection = ModSelection(managed=True, ids=(111,))
    manager = _manager(paths, fake_steam, log)
    fake_steam.workshop_files = {111: ["old.pak", "nested/other.pak"]}
    old = manager.sync(selection)
    fake_steam.workshop_files = {111: ["current.pak"]}
    current = manager.sync_with_plan(selection, force=True).generation
    store = WorkshopStore(paths, log)
    superseded = store.object_for(old.items()[111]).directory
    current_object, item = store.lookup(111)
    current_pak = current_object.directory / "111" / item.names[0]

    def interrupt_prune(directory):
        assert directory == superseded
        (directory / "111" / "old.pak").unlink()
        raise OSError("simulated interruption during prune")

    assert store.report()["cleanup_candidates"] == 1
    assert (superseded / "111" / "old.pak").is_file()
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", interrupt_prune)
        with pytest.raises(OSError, match="simulated interruption"):
            store.report(prune=True)
    assert store.report()["cleanup_candidates"] == 1
    assert sha256_file(current_pak) == item.files[0].sha256
    assert store.report(prune=True)["removed"] == 1
    assert not superseded.exists()
    assert manager.sync(selection).files == current.files
    assert sha256_file(current_pak) == item.files[0].sha256
