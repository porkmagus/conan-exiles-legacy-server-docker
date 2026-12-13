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
