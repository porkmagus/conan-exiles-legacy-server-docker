"""The runtime state directory moved from ``.conand`` to ``conand``.

The migration has to be boring: an existing volume starts once and finds its
mods, generations, crash reports, journals and locks where it expects them, with
no variable to set, no command to run and no download to pay. These tests build
a *real* legacy volume (a generation written by the current code into the old
directory name, a modlist pointing at it, a crash report, a lock, the reuse
index, the recovery journal) and prove the move keeps every one of them.
"""

from __future__ import annotations

from pathlib import Path

from conftest import FakeSteam

from cond import layout
from cond.envcfg import ModSelection, Settings
from cond.fsutil import file_lock
from cond.log import Logger
from cond.mods import ModManager, read_active_generation
from cond.paths import Paths


def _settings(**overrides) -> Settings:
    base = {
        "admin_password": "admin-secret-1",
        "backup_enabled": False,
        "mods": ModSelection(managed=True, ids=(111, 222)),
        "keep_generations": 3,
    }
    base.update(overrides)
    return Settings(**base)


def _legacy_volume(tmp_path: Path, fake_steam: FakeSteam, log: Logger) -> tuple[Paths, str]:
    """A volume exactly as the previous build left it: state under ``.conand``."""
    paths = Paths(
        root=tmp_path / "conanexiles",
        wine=tmp_path / "wine",
        backups=tmp_path / "backups",
        run=tmp_path / "run",
    )
    # Build the generation with the current code, then move it into the legacy
    # name: that is byte-for-byte what an existing operator has on disk.
    paths.ensure()
    fake_steam.workshop_files = {111: ["a.pak"], 222: ["b.pak"]}
    generation = ModManager(_settings(), paths, fake_steam, log).sync(ModSelection(managed=True, ids=(111, 222)))
    assert generation is not None
    current = paths.state_dir
    legacy = paths.legacy_state_dir
    current.rename(legacy)

    # Everything else the runtime keeps under the state directory.
    (legacy / "crash-reports").mkdir(parents=True, exist_ok=True)
    (legacy / "crash-reports" / "crash-1-3.json").write_text('{"exit_code": 3}\n', encoding="utf-8")
    (legacy / "maintenance.json").write_text('{"slot": "2026-12-12"}\n', encoding="utf-8")
    (legacy / "recovery.json").write_text('{"attempts": 2}\n', encoding="utf-8")
    (legacy / "locks").mkdir(exist_ok=True)
    (legacy / "mod-locks").mkdir(exist_ok=True)
    (legacy / "mod-locks" / f"{generation.generation_id}.json").write_text("{}\n", encoding="utf-8")
    (legacy / "mods" / "cache").mkdir(parents=True, exist_ok=True)

    # The old build wrote absolute ``Z:`` entries under the hidden name; that is
    # exactly the file the migration has to fix.
    modlist = paths.modlist
    body = modlist.read_text(encoding="utf-8")
    legacy_prefix = str(legacy)
    modlist.write_text(
        body.replace(str(paths.root / "conand"), legacy_prefix), encoding="utf-8"
    )
    assert legacy_prefix in modlist.read_text(encoding="utf-8")
    return paths, generation.generation_id


def test_a_legacy_volume_is_moved_on_the_next_start(tmp_path: Path, fake_steam: FakeSteam, log: Logger) -> None:
    paths, generation_id = _legacy_volume(tmp_path, fake_steam, log)
    legacy = paths.legacy_state_dir
    assert legacy.is_dir() and not (paths.root / "conand").exists()

    report = layout.migrate(paths.root, modlist=paths.modlist, log=log)
    assert report.migrated is True
    assert report.reason
    assert not legacy.exists()
    visible = paths.root / "conand"
    assert visible.is_dir()
    for entry in ("mods", "crash-reports", "locks", "mod-locks", "maintenance.json", "recovery.json"):
        assert (visible / entry).exists(), entry
    assert (visible / "crash-reports" / "crash-1-3.json").is_file()
    assert (visible / "mods" / "gens" / generation_id / "manifest.json").is_file()


def test_the_modlist_is_rewritten_and_still_resolves(tmp_path: Path, fake_steam: FakeSteam, log: Logger) -> None:
    paths, generation_id = _legacy_volume(tmp_path, fake_steam, log)
    layout.migrate(paths.root, modlist=paths.modlist, log=log)
    body = paths.modlist.read_text(encoding="utf-8")
    assert legacy_marker() not in body
    assert str(paths.root / "conand" / "mods" / "gens" / generation_id) in body

    # A fresh process over the migrated volume reads the same generation back.
    fresh = Paths(root=paths.root, wine=paths.wine, backups=paths.backups, run=paths.run)
    fresh.ensure(log=log)
    generation = read_active_generation(fresh)
    assert generation is not None
    assert generation.generation_id == generation_id
    assert generation.directory.is_dir()


def test_the_migration_costs_no_workshop_transfer(tmp_path: Path, fake_steam: FakeSteam, log: Logger) -> None:
    """The whole point: the bytes are already there, only the name changed."""
    paths, generation_id = _legacy_volume(tmp_path, fake_steam, log)
    fake_steam.workshop_calls.clear()
    layout.migrate(paths.root, modlist=paths.modlist, log=log)

    fresh = Paths(root=paths.root, wine=paths.wine, backups=paths.backups, run=paths.run)
    fresh.ensure(log=log)
    manager = ModManager(_settings(), fresh, fake_steam, log)
    result = manager.sync_with_plan(ModSelection(managed=True, ids=(111, 222)))
    assert result.generation is not None
    assert result.generation.generation_id == generation_id
    assert fake_steam.workshop_calls == [], "a rename must never look like an update"


def test_migration_is_idempotent_and_never_deletes_anything(tmp_path: Path, fake_steam: FakeSteam, log: Logger) -> None:
    paths, generation_id = _legacy_volume(tmp_path, fake_steam, log)
    first = layout.migrate(paths.root, modlist=paths.modlist, log=log)
    assert first.migrated is True
    second = layout.migrate(paths.root, modlist=paths.modlist, log=log)
    assert second.migrated is False
    assert second.reason == "already on the visible layout"
    assert (paths.root / "conand" / "mods" / "gens" / generation_id).is_dir()


def test_a_fresh_volume_is_created_under_the_visible_name(tmp_path: Path, log: Logger) -> None:
    paths = Paths(
        root=tmp_path / "conanexiles",
        wine=tmp_path / "wine",
        backups=tmp_path / "backups",
        run=tmp_path / "run",
    )
    paths.ensure(log=log)
    assert (paths.root / "conand").is_dir()
    assert not (paths.root / ".conand").exists()
    assert paths.state_dir.name == "conand"


def test_a_running_legacy_server_is_not_pulled_out_from_under_itself(
    tmp_path: Path, fake_steam: FakeSteam, log: Logger
) -> None:
    paths, generation_id = _legacy_volume(tmp_path, fake_steam, log)
    legacy = paths.legacy_state_dir
    with file_lock(legacy / "locks" / "lifecycle.lock"):
        report = layout.migrate(paths.root, modlist=paths.modlist, log=log)
    assert report.migrated is False
    assert "still running" in " ".join(report.warnings)
    assert legacy.is_dir()
    # The next start (no holder) moves it, with no operator involvement.
    assert layout.migrate(paths.root, modlist=paths.modlist, log=log).migrated is True
    assert (paths.root / "conand" / "mods" / "gens" / generation_id).is_dir()


def test_both_directories_present_keeps_the_visible_one_and_warns(
    tmp_path: Path, fake_steam: FakeSteam, log: Logger
) -> None:
    paths, generation_id = _legacy_volume(tmp_path, fake_steam, log)
    layout.migrate(paths.root, modlist=paths.modlist, log=log)
    legacy = paths.legacy_state_dir
    legacy.mkdir()
    (legacy / "operator-note.txt").write_text("keep me\n", encoding="utf-8")
    report = layout.migrate(paths.root, modlist=paths.modlist, log=log)
    assert report.migrated is False
    assert report.warnings
    assert (legacy / "operator-note.txt").read_text(encoding="utf-8") == "keep me\n"
    assert (paths.root / "conand" / "mods" / "gens" / generation_id).is_dir()


def test_a_restored_modlist_from_an_old_archive_is_repaired(tmp_path: Path, fake_steam: FakeSteam, log: Logger) -> None:
    """Restoring a pre-rename backup must not leave the game chasing paths."""
    paths, generation_id = _legacy_volume(tmp_path, fake_steam, log)
    layout.migrate(paths.root, modlist=paths.modlist, log=log)
    stale = f"Z:{paths.legacy_state_dir}/mods/gens/{generation_id}/111/a.pak\nZ:\\\\oldhost\\\\manual.pak\n"
    paths.modlist.write_text(stale, encoding="utf-8")

    fresh = Paths(root=paths.root, wine=paths.wine, backups=paths.backups, run=paths.run)
    fresh.ensure(log=log)
    body = paths.modlist.read_text(encoding="utf-8")
    assert legacy_marker() not in body
    assert "oldhost" in body, "a foreign path is reported, never rewritten"
    generation = read_active_generation(fresh)
    assert generation is not None and generation.generation_id == generation_id


def test_the_rewrite_touches_only_the_runtime_directory(tmp_path: Path) -> None:
    body = (
        "Z:/conanexiles/.conand/mods/gens/abc/111/mod.pak\n"
        "Z:/conanexiles/ConanSandbox/Mods/.conand-notes.txt\n"
        "Z:/conanexiles/conand/mods/gens/abc/111/mod.pak\n"
    )
    rewritten, changes = layout.modlist_text_rewritten(body)
    assert changes == 1
    assert "Z:/conanexiles/conand/mods/gens/abc/111/mod.pak" in rewritten
    assert "conand-notes.txt" in rewritten


def test_bundle_and_archive_payloads_use_the_visible_name(tmp_path: Path, fake_steam: FakeSteam, log: Logger) -> None:
    """What a new backup or bundle writes, and what it must still read."""
    paths = Paths(
        root=tmp_path / "conanexiles",
        wine=tmp_path / "wine",
        backups=tmp_path / "backups",
        run=tmp_path / "run",
    )
    paths.ensure(log=log)
    fake_steam.workshop_files = {111: ["a.pak"]}
    manager = ModManager(_settings(), paths, fake_steam, log)
    generation = manager.sync(ModSelection(managed=True, ids=(111,)))
    assert generation is not None

    # A backup needs a world database to snapshot.
    import sqlite3

    from cond.backup import BackupManager

    paths.saved_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(paths.saved_dir / "game.db") as connection:
        connection.execute("CREATE TABLE t (value TEXT)")
    archive = BackupManager(_settings(), paths, log).create(reason="layout-test")
    assert archive is not None
    import tarfile

    with tarfile.open(archive.path, "r:gz") as tar:
        names = tar.getnames()
    assert any(name.startswith("conand/mods/gens/") for name in names)
    assert not any(name.startswith(".conand/") for name in names)


def legacy_marker() -> str:
    return f"/{layout.LEGACY_STATE_DIR_NAME}/"
