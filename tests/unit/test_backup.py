"""Backups, retention, verification and offline restore."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import sqlite3
import tarfile
from pathlib import Path

import pytest

from cond import backup as backup_module
from cond.backup import BackupManager
from cond.errors import BackupError, RestoreError
from cond.fsutil import file_lock
from cond.paths import Paths


def make_db(path: Path, value: str = "one") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS t (value TEXT)")
        connection.execute("INSERT INTO t VALUES (?)", (value,))
        connection.commit()
    finally:
        connection.close()


def rows(path: Path) -> list[str]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [row[0] for row in connection.execute("SELECT value FROM t ORDER BY value")]
    finally:
        connection.close()


def manager(paths: Paths, settings, log) -> BackupManager:
    return BackupManager(settings, paths, log)


def test_compression_level_is_honored_and_restores(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db")
    # Compressible rows make the level difference measurable without a big file.
    connection = sqlite3.connect(paths.saved_dir / "game.db")
    connection.execute("CREATE TABLE IF NOT EXISTS filler (value TEXT)")
    connection.executemany("INSERT INTO filler VALUES (?)", [("x" * 4000,) for _ in range(200)])
    connection.commit()
    connection.close()

    low = manager(paths, make_settings(backup_compression_level=1), log).create("manual")
    high = manager(paths, make_settings(backup_compression_level=9), log).create("manual")
    assert low is not None and high is not None
    assert high.size <= low.size, "level 9 must not be larger than level 1"

    verify = manager(paths, make_settings(), log)
    verify.verify(low.path)
    verify.verify(high.path)


def test_no_world_database_means_no_backup(paths: Paths, make_settings, log):
    assert manager(paths, make_settings(), log).create() is None
    assert list(paths.backups.iterdir()) == []


def test_backup_contains_database_config_modlist_and_manifest(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db")
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    (paths.config_dir / "ServerSettings.ini").write_text("[ServerSettings]\nAdminPassword=x\n", encoding="utf-8")
    paths.mods_dir.mkdir(parents=True, exist_ok=True)
    paths.modlist.write_text("Z:/mods/a.pak\n", encoding="utf-8")

    info = manager(paths, make_settings(), log).create(reason="manual")
    assert info is not None
    assert info.path.is_file()
    assert info.path.with_suffix(info.path.suffix + ".sha256").is_file()
    assert os.stat(info.path).st_mode & 0o777 == 0o600

    with tarfile.open(info.path, "r:gz") as archive:
        names = set(archive.getnames())
        assert "manifest.json" in names
        assert "Saved/game.db" in names
        assert "Saved/Config/WindowsServer/ServerSettings.ini" in names
        assert "Mods/modlist.txt" in names
        manifest = json.loads(archive.extractfile("manifest.json").read())  # type: ignore[union-attr]
    assert manifest["schema"] == 1
    assert manifest["reason"] == "manual"
    assert any(entry["path"] == "Saved/game.db" for entry in manifest["files"])


def test_wal_database_is_snapshotted_consistently(paths: Paths, make_settings, log):
    database = paths.saved_dir / "game.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE t (value TEXT)")
    connection.execute("INSERT INTO t VALUES ('wal-row')")
    connection.commit()
    try:
        info = manager(paths, make_settings(), log).create()
        assert info is not None
        with tarfile.open(info.path, "r:gz") as archive:
            payload = archive.extractfile("Saved/game.db").read()  # type: ignore[union-attr]
        extracted = paths.backups / "extracted.db"
        extracted.write_bytes(payload)
        assert rows(extracted) == ["wal-row"]
        extracted.unlink()
    finally:
        connection.close()


def test_verify_detects_tampering(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db")
    info = manager(paths, make_settings(), log).create()
    assert info is not None
    with open(info.path, "ab") as handle:
        handle.write(b"tamper")
    with pytest.raises(BackupError, match="checksum mismatch"):
        manager(paths, make_settings(), log).verify(info.path)


def test_verify_requires_a_sidecar(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db")
    info = manager(paths, make_settings(), log).create()
    assert info is not None
    info.path.with_suffix(info.path.suffix + ".sha256").unlink()
    with pytest.raises(BackupError, match="sidecar"):
        manager(paths, make_settings(), log).verify(info.path)


def test_retention_keeps_newest_and_never_touches_foreign_files(paths: Paths, make_settings, log):
    for index in range(5):
        stamp = f"2026010{index + 1}T000000Z"
        (paths.backups / f"conanexiles-{stamp}-scheduled.tar.gz").write_bytes(b"x")
    foreign = paths.backups / "notes.txt"
    foreign.write_text("mine", encoding="utf-8")

    make_db(paths.saved_dir / "game.db")
    manager(paths, make_settings(backup_retention=2), log).prune()
    names = sorted(path.name for path in paths.backups.iterdir())
    assert len([name for name in names if name.startswith("conanexiles-")]) == 2
    assert "notes.txt" in names


def test_restore_round_trip_restores_the_older_world(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db", "one")
    mgr = manager(paths, make_settings(), log)
    info = mgr.create(reason="before")
    assert info is not None

    make_db(paths.saved_dir / "game.db", "two")
    assert rows(paths.saved_dir / "game.db") == ["one", "two"]

    mgr.restore(info.path)
    assert rows(paths.saved_dir / "game.db") == ["one"]


def test_restore_removes_stale_wal_files(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db", "one")
    mgr = manager(paths, make_settings(), log)
    info = mgr.create()
    assert info is not None
    wal = paths.saved_dir / "game.db-wal"
    wal.write_bytes(b"stale")
    mgr.restore(info.path)
    assert not wal.exists()


def test_restore_refuses_while_the_runtime_holds_the_lifecycle_lock(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db")
    mgr = manager(paths, make_settings(), log)
    info = mgr.create()
    assert info is not None
    with file_lock(paths.locks_dir / "lifecycle.lock", timeout=1), pytest.raises(RestoreError, match="running"):
        mgr.restore(info.path)


def test_restore_refuses_path_traversal(paths: Paths, make_settings, log):
    archive = paths.backups / "conanexiles-20260101T000000Z-evil.tar.gz"
    manifest = {"schema": 1, "created_at": "2026-01-01T00:00:00Z", "reason": "evil", "files": [
        {"path": "Saved/game.db", "sha256": "x", "size": 4}
    ]}
    with tarfile.open(archive, "w:gz") as tar:
        data = json.dumps(manifest).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
        member = tarfile.TarInfo("Saved/game.db")
        member.size = 4
        tar.addfile(member, io.BytesIO(b"data"))
        evil = tarfile.TarInfo("../evil")
        evil.size = 4
        tar.addfile(evil, io.BytesIO(b"evil"))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(archive.suffix + ".sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")

    with pytest.raises(RestoreError, match="escapes"):
        manager(paths, make_settings(), log).restore(archive)


def test_failed_integrity_check_leaves_the_world_untouched(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db", "keep")
    before = (paths.saved_dir / "game.db").read_bytes()
    archive = paths.backups / "conanexiles-20260101T000001Z-bad.tar.gz"
    manifest = {"schema": 1, "created_at": "2026-01-01T00:00:01Z", "reason": "bad", "files": [
        {"path": "Saved/game.db", "sha256": hashlib.sha256(b"garbage").hexdigest(), "size": 7}
    ]}
    with tarfile.open(archive, "w:gz") as tar:
        data = json.dumps(manifest).encode()
        entry = tarfile.TarInfo("manifest.json")
        entry.size = len(data)
        tar.addfile(entry, io.BytesIO(data))
        member = tarfile.TarInfo("Saved/game.db")
        member.size = 7
        tar.addfile(member, io.BytesIO(b"garbage"))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(archive.suffix + ".sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")

    with pytest.raises(RestoreError):
        manager(paths, make_settings(), log).restore(archive)
    assert (paths.saved_dir / "game.db").read_bytes() == before


def test_disk_space_is_checked_before_writing(paths: Paths, make_settings, log, monkeypatch):
    make_db(paths.saved_dir / "game.db")
    monkeypatch.setattr(backup_module, "free_bytes", lambda _path: 1024)
    with pytest.raises(BackupError, match="free space"):
        manager(paths, make_settings(), log).create()


def test_concurrent_backups_are_serialised_and_both_complete(paths: Paths, make_settings, log):
    import threading

    make_db(paths.saved_dir / "game.db")
    mgr = manager(paths, make_settings(backup_retention=10), log)
    errors: list[BaseException] = []
    results: list[object] = []

    def worker() -> None:
        try:
            results.append(mgr.create(reason="concurrent"))
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not errors
    assert len([item for item in results if item is not None]) == 2
    assert len([path for path in paths.backups.iterdir() if path.name.endswith(".tar.gz")]) == 2


def test_restore_creates_a_pre_restore_safety_copy(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db", "one")
    mgr = manager(paths, make_settings(), log)
    info = mgr.create(reason="first")
    assert info is not None
    make_db(paths.saved_dir / "game.db", "two")
    mgr.restore(info.path)
    reasons = [path.name for path in paths.backups.iterdir() if "pre-restore" in path.name]
    assert reasons, "a pre-restore archive must be written"


def test_two_backups_in_the_same_second_get_distinct_ids(paths, make_settings, log, monkeypatch):
    """Identical content in one second must not share a remote prefix."""
    import datetime as datetime_module

    from cond import backup as backup_module

    class FrozenDatetime(datetime_module.datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime_module.datetime(2026, 1, 1, 12, 0, 0, tzinfo=tz)

    monkeypatch.setattr(backup_module, "datetime", FrozenDatetime)
    saved = paths.saved_dir
    saved.mkdir(parents=True, exist_ok=True)
    import sqlite3

    connection = sqlite3.connect(saved / "game.db")
    connection.execute("CREATE TABLE world (id INTEGER PRIMARY KEY)")
    connection.commit()
    connection.close()

    manager = backup_module.BackupManager(make_settings(backup_enabled=True), paths, log)
    first = manager.create(reason="manual")
    second = manager.create(reason="manual")
    assert first is not None and second is not None
    assert first.path.name != second.path.name
    assert first.backup_id != second.backup_id
    assert first.backup_id.startswith("20260101T120000Z-")


def test_same_second_backup_survives_retention_at_publication(paths, make_settings, log, monkeypatch):
    from datetime import datetime

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, 12, tzinfo=tz)

    monkeypatch.setattr(backup_module, "datetime", FrozenDatetime)
    make_db(paths.saved_dir / "game.db")
    mgr = manager(paths, make_settings(backup_retention=1), log)
    write_archive = mgr._write_archive

    def write_with_tied_mtime(payload: Path, target: Path) -> None:
        write_archive(payload, target)
        os.utime(target, (1, 1))

    monkeypatch.setattr(mgr, "_write_archive", write_with_tied_mtime)
    ids = set()
    previous = None
    for _ in range(3):
        info = mgr.create(reason="manual")
        assert info is not None
        assert mgr.archives() == [info.path]
        assert mgr.verify(info.path).backup_id == info.backup_id
        if previous is not None:
            assert not previous.exists()
            assert not previous.with_suffix(previous.suffix + ".sha256").exists()
        ids.add(info.backup_id)
        previous = info.path
    assert len(ids) == 3


def test_prune_orders_same_second_backups_by_write_time(paths, make_settings, log):
    older = paths.backups / "conanexiles-20260101T120000Z-shutdown.tar.gz"
    newer = paths.backups / "conanexiles-20260101T120000Z-manual-1.tar.gz"
    older.write_bytes(b"older")
    newer.write_bytes(b"newer")
    os.utime(older, (1, 1))
    os.utime(newer, (3, 3))

    mgr = manager(paths, make_settings(backup_retention=1), log)
    assert mgr.archives() == [newer, older]
    mgr.prune()
    assert mgr.archives() == [newer]


# --------------------------------------------------------------------------
# Agent D: fault injection at the atomic transitions
# --------------------------------------------------------------------------
def backups_left(paths: Paths) -> list[str]:
    return sorted(path.name for path in paths.backups.iterdir() if path.name.startswith("conanexiles-"))

def work_left(paths: Paths) -> list[str]:
    return sorted(path.name for path in paths.backups.iterdir() if path.name.startswith((".work-", ".tmp-", ".restore-")))

def build_archive(paths: Paths, world: Path | None, members: dict[str, bytes], manifest: object | None = None) -> Path:
    """Write a well-checksummed archive with explicit members and a sidecar."""
    entries = [{"path": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)} for name, data in members.items()]
    payload = manifest if manifest is not None else {
        "schema": 1, "created_at": "2026-01-01T00:00:00Z", "reason": "manual", "files": entries,
    }
    archive = paths.backups / "conanexiles-20260101T000000Z-manual.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        blob = json.dumps(payload).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(blob)
        tar.addfile(info, io.BytesIO(blob))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(archive.suffix + ".sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")
    return archive

def test_enospc_while_staging_is_clean(paths: Paths, make_settings, log, monkeypatch):
    make_db(paths.saved_dir / "game.db")
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    (paths.config_dir / "ServerSettings.ini").write_text("x", encoding="utf-8")

    def full(_source, _destination, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("cond.backup.shutil.copyfile", full)
    with pytest.raises(BackupError, match="space"):
        manager(paths, make_settings(), log).create()
    assert backups_left(paths) == []
    assert work_left(paths) == []

def test_fsync_failure_while_writing_the_archive_is_clean(paths: Paths, make_settings, log, monkeypatch):
    make_db(paths.saved_dir / "game.db")

    def broken(_fd):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "fsync", broken)
    with pytest.raises(BackupError):
        manager(paths, make_settings(), log).create()
    assert backups_left(paths) == []
    assert work_left(paths) == []

def test_sidecar_write_failure_leaves_no_half_finalized_backup(paths: Paths, make_settings, log, monkeypatch):
    make_db(paths.saved_dir / "game.db")
    real = backup_module.write_text_atomic

    def flaky(self, data, **kwargs):
        if self.name.endswith(".sha256"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, data, **kwargs)

    monkeypatch.setattr(backup_module, "write_text_atomic", flaky)
    with pytest.raises(BackupError, match="space"):
        manager(paths, make_settings(), log).create()
    assert backups_left(paths) == []
    assert work_left(paths) == []

def test_cross_device_finalize_falls_back_to_a_local_copy(paths: Paths, make_settings, log, monkeypatch):
    make_db(paths.saved_dir / "game.db")
    real = os.replace
    state = {"raised": False}

    def flaky(source, destination, **kwargs):
        source_path = Path(source)
        if not state["raised"] and source_path.name.startswith(".tmp-") and source_path.suffix == ".gz":
            state["raised"] = True
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real(source, destination, **kwargs)

    monkeypatch.setattr("cond.backup.os.replace", flaky)
    info = manager(paths, make_settings(), log).create()
    assert info is not None
    assert state["raised"] is True
    manager(paths, make_settings(), log).verify(info.path)
    assert work_left(paths) == []

def test_space_is_rechecked_after_staging(paths: Paths, make_settings, log, monkeypatch):
    make_db(paths.saved_dir / "game.db")
    calls: list[int] = []

    def fake_free(_path):
        calls.append(1)
        return 10 * 1024**3 if len(calls) == 1 else 0

    monkeypatch.setattr(backup_module, "free_bytes", fake_free)
    with pytest.raises(BackupError, match="space"):
        manager(paths, make_settings(), log).create()
    assert len(calls) >= 2, "the free-space estimate must be re-checked after staging"
    assert backups_left(paths) == []

def test_read_only_target_reports_a_backup_error(paths: Paths, make_settings, log):
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    make_db(paths.saved_dir / "game.db")
    paths.backups.chmod(0o500)
    try:
        with pytest.raises(BackupError):
            manager(paths, make_settings(), log).create()
    finally:
        paths.backups.chmod(0o755)

def test_verify_reports_a_missing_member_without_a_keyerror(paths: Paths, make_settings, log):
    archive = build_archive(paths, None, {}, manifest={
        "schema": 1, "created_at": "2026-01-01T00:00:00Z", "reason": "manual",
        "files": [{"path": "Saved/game.db", "sha256": "x", "size": 4}],
    })
    with pytest.raises(BackupError, match="missing"):
        manager(paths, make_settings(), log).verify(archive)

def test_partial_manifest_is_rejected_and_the_world_is_untouched(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db", "keep")
    before = (paths.saved_dir / "game.db").read_bytes()
    archive = paths.backups / "conanexiles-20260101T000001Z-broken.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        blob = b'{"schema": 1, "files": ["'
        info = tarfile.TarInfo("manifest.json")
        info.size = len(blob)
        tar.addfile(info, io.BytesIO(blob))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(archive.suffix + ".sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")
    with pytest.raises(BackupError, match="manifest"):
        manager(paths, make_settings(), log).restore(archive)
    assert (paths.saved_dir / "game.db").read_bytes() == before

def test_a_manifest_first_archive_still_restores(paths: Paths, make_settings, log):
    """Old archives may not list the manifest last; member order must not matter."""
    make_db(paths.saved_dir / "game.db", "old")
    payload = paths.backups / "restored.db"
    make_db(payload, "restored")
    blob = payload.read_bytes()
    manifest = {"schema": 1, "created_at": "2026-01-01T00:00:00Z", "reason": "manual",
                "files": [{"path": "Saved/game.db", "sha256": hashlib.sha256(blob).hexdigest(), "size": len(blob)}]}
    archive = paths.backups / "conanexiles-20260101T000002Z-manual.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        raw = json.dumps(manifest).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))
        info = tarfile.TarInfo("Saved/game.db")
        info.size = len(blob)
        tar.addfile(info, io.BytesIO(blob))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(archive.suffix + ".sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")
    payload.unlink()
    manager(paths, make_settings(), log).restore(archive)
    assert rows(paths.saved_dir / "game.db") == ["restored"]

def test_a_bad_member_late_in_the_archive_never_touches_the_world(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db", "keep")
    before = (paths.saved_dir / "game.db").read_bytes()
    payload = paths.backups / "incoming.db"
    make_db(payload, "new")
    blob = payload.read_bytes()
    payload.unlink()
    manifest = {"schema": 1, "created_at": "2026-01-01T00:00:00Z", "reason": "manual",
                "files": [{"path": "Saved/game.db", "sha256": hashlib.sha256(blob).hexdigest(), "size": len(blob)}]}
    archive = paths.backups / "conanexiles-20260101T000003Z-manual.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        raw = json.dumps(manifest).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))
        info = tarfile.TarInfo("Saved/game.db")
        info.size = len(blob)
        tar.addfile(info, io.BytesIO(blob))
        evil = tarfile.TarInfo("../evil")
        evil.size = 4
        tar.addfile(evil, io.BytesIO(b"evil"))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(archive.suffix + ".sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")

    with pytest.raises(RestoreError):
        manager(paths, make_settings(), log).restore(archive)
    assert (paths.saved_dir / "game.db").read_bytes() == before

def test_interrupted_restore_leaves_the_world_unchanged(paths: Paths, make_settings, log, monkeypatch):
    """A failure while installing must not leave a mix of old and new world files."""
    make_db(paths.saved_dir / "game.db", "old")
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    (paths.config_dir / "ServerSettings.ini").write_text("old", encoding="utf-8")
    info = manager(paths, make_settings(), log).create(reason="before")
    assert info is not None
    make_db(paths.saved_dir / "game.db", "new")
    (paths.config_dir / "ServerSettings.ini").write_text("new", encoding="utf-8")
    before_db = (paths.saved_dir / "game.db").read_bytes()

    real = backup_module.shutil.copyfile

    def dying(source, destination, **kwargs):
        if Path(source).name == "game.db" and ".restore-" in str(source):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(source, destination, **kwargs)

    monkeypatch.setattr("cond.backup.shutil.copyfile", dying)
    with pytest.raises((BackupError, RestoreError)):
        manager(paths, make_settings(), log).restore(info.path)
    assert (paths.saved_dir / "game.db").read_bytes() == before_db
    assert (paths.config_dir / "ServerSettings.ini").read_text(encoding="utf-8") == "new"
    assert not [name for name in (paths.saved_dir).iterdir() if name.name.startswith(".restore-")]

def test_extraction_stops_when_the_disk_fills(paths: Paths, make_settings, log, monkeypatch):
    make_db(paths.saved_dir / "game.db", "keep")
    before = (paths.saved_dir / "game.db").read_bytes()
    info = manager(paths, make_settings(), log).create()
    assert info is not None
    calls: list[int] = []

    def fake_free(_path):
        calls.append(1)
        return 10 * 1024**3 if len(calls) == 1 else 0

    monkeypatch.setattr(backup_module, "free_bytes", fake_free)
    with pytest.raises(RestoreError, match="space"):
        manager(paths, make_settings(), log).restore(info.path)
    assert (paths.saved_dir / "game.db").read_bytes() == before

def test_prune_never_deletes_a_pending_upload(paths: Paths, make_settings, log):
    for index in range(5):
        stamp = f"2026010{index + 1}T000000Z"
        (paths.backups / f"conanexiles-{stamp}-scheduled.tar.gz").write_bytes(b"x")
    oldest = paths.backups / "conanexiles-20260101T000000Z-scheduled.tar.gz"
    newest = paths.backups / "conanexiles-20260105T000000Z-scheduled.tar.gz"
    mgr = manager(paths, make_settings(backup_retention=1), log)
    mgr.protect_provider = lambda: {oldest}
    mgr.prune()
    names = backups_left(paths)
    assert newest.name in names, "the last-known-good archive must survive"
    assert oldest.name in names, "an archive with a pending upload must survive"


@pytest.mark.parametrize("boundary", ["staging", "apply-ready", "first-db", "committed"])
def test_sigkill_during_restore_has_deterministic_recovery(
    paths: Paths, make_settings, log, boundary: str, monkeypatch,
):
    """A killed process skips every in-process cleanup and releases its flock."""
    import signal
    import subprocess
    import sys

    from cond import cli
    from cond.daemon import Daemon
    from cond.worldapply import JOURNAL

    config = paths.config_dir / "ServerSettings.ini"
    world = paths.saved_dir / "game.db"
    for tag in ("incoming", "previous"):
        world.unlink(missing_ok=True)
        make_db(world, tag)
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(f"[ServerSettings]\nWelcome={tag}\n", encoding="utf-8")
        if tag == "incoming":
            archive = manager(paths, make_settings(), log).create()
            assert archive is not None

    for name, value in (
        ("CONAND_ROOT", paths.root), ("CONAND_WINE", paths.wine),
        ("CONAND_BACKUPS", paths.backups), ("CONAND_RUN", paths.run),
    ):
        monkeypatch.setenv(name, str(value))
    monkeypatch.setenv("ADMIN_PASSWORD", "fixture-admin-24")
    monkeypatch.setenv("PYTHONPATH", str(Path(backup_module.__file__).parents[1]))
    child = subprocess.run(
        [
            sys.executable, "-c", """
import os
import signal
import sys
from cond import cli, worldapply

boundary = sys.argv[1]
write_json, replace = worldapply._write_json, worldapply._replace

def kill():
    os.kill(os.getpid(), signal.SIGKILL)

def write(path, data):
    write_json(path, data)
    if path.name == worldapply.JOURNAL and (
        (boundary == "staging" and data["phase"] == "staging")
        or (boundary == "apply-ready" and data["phase"] == "applying")
        or (boundary == "committed" and data["phase"] == "committed")
    ):
        kill()

def swap(source, destination):
    replace(source, destination)
    if boundary == "first-db" and destination.name == "game.db":
        kill()

worldapply._write_json = write
worldapply._replace = swap
sys.exit(cli.main(["restore", sys.argv[2], "--yes"]))
""",
            boundary, str(archive.path),
        ],
        capture_output=True, timeout=45,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr
    journal = paths.state_dir / JOURNAL
    assert journal.is_file()
    if boundary == "first-db":
        assert rows(world) == ["incoming"]
        assert "Welcome=previous" in config.read_text()
    daemon = Daemon(make_settings(), paths, log, run_forever=False)
    monkeypatch.setattr(daemon, "_install_signal_handlers", lambda: None)
    assert daemon.serve() != 0
    assert daemon.child is None
    with pytest.raises(RestoreError, match="needs recovery"):
        manager(paths, make_settings(), log).create()
    assert cli.main(["restore", "--recover", "--yes"]) == 0
    assert cli.main(["restore", "--recover", "--yes"]) == 0
    assert not journal.exists()
    expected = "incoming" if boundary == "committed" else "previous"
    assert rows(world) == [expected]
    assert f"Welcome={expected}" in config.read_text()
    with sqlite3.connect(world) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert not list(paths.state_dir.glob("world-undo-*"))


def test_valid_outer_checksum_cannot_mask_changed_member(paths: Paths, make_settings, log):
    make_db(paths.saved_dir / "game.db", "previous")
    artifact = paths.backups / "incoming.db"
    make_db(artifact, "different")
    body = artifact.read_bytes()
    archive = build_archive(paths, None, {"Saved/game.db": body}, manifest={
        "schema": 1, "files": [{"path": "Saved/game.db", "size": len(body), "sha256": "0" * 64}],
    })
    mgr = manager(paths, make_settings(), log)
    with pytest.raises(BackupError, match="content checksum mismatch"):
        mgr.verify(archive)
    with pytest.raises(RestoreError, match="content checksum mismatch"):
        mgr.restore(archive, allow_unverified=True)
    assert rows(paths.saved_dir / "game.db") == ["previous"]


def test_restore_cli_only_allows_missing_sidecar_with_confirmation(paths, make_settings, log, monkeypatch, capsys):
    from cond import cli

    for name, value in (
        ("CONAND_ROOT", paths.root), ("CONAND_WINE", paths.wine),
        ("CONAND_BACKUPS", paths.backups), ("CONAND_RUN", paths.run),
    ):
        monkeypatch.setenv(name, str(value))
    monkeypatch.setenv("ADMIN_PASSWORD", "fixture-admin-24")
    world = paths.saved_dir / "game.db"
    make_db(world, "archive")
    info = manager(paths, make_settings(), log).create()
    assert info is not None
    sidecar = info.path.with_suffix(info.path.suffix + ".sha256")
    sidecar.unlink()
    make_db(world, "new")
    assert cli.main(["restore", str(info.path), "--yes"]) != 0
    assert cli.main(["restore", str(info.path), "--allow-unverified"]) == 0
    assert '"checksum_verified": false' in capsys.readouterr().out
    assert rows(world) == ["archive", "new"]
    sidecar.write_text("0" * 64, encoding="utf-8")
    assert cli.main(["restore", str(info.path), "--allow-unverified", "--yes"]) != 0
    sidecar.unlink()
    assert cli.main(["restore", str(info.path), "--allow-unverified", "--yes"]) == 0
    assert rows(world) == ["archive"]


def test_restore_keeps_lifecycle_lock_through_apply(paths, make_settings, log, monkeypatch):
    from cond.daemon import Daemon
    from cond.worldapply import offline

    world = paths.saved_dir / "game.db"
    make_db(world, "archive")
    mgr = manager(paths, make_settings(), log)
    info = mgr.create()
    assert info is not None
    make_db(world, "current")
    apply = mgr._apply
    daemon = Daemon(make_settings(), paths, log, run_forever=False)
    monkeypatch.setattr(daemon, "_install_signal_handlers", lambda: None)

    def overlap(*args):
        assert daemon.serve() != 0
        assert daemon.child is None
        with (
            pytest.raises(RestoreError, match="another offline operation"),
            offline(paths, "perform another mutation"),
        ):
            pytest.fail("a second operation acquired the volume")
        apply(*args)

    monkeypatch.setattr(mgr, "_apply", overlap)
    mgr.restore(info.path)
    assert rows(world) == ["archive"]
    with offline(paths, "run another operation", recovery=True):
        pass


def test_journal_fsync_failure_never_replaces_the_world(paths, make_settings, log, monkeypatch):
    from cond import worldapply

    db = paths.saved_dir / "game.db"
    make_db(db, "incoming")
    mgr = manager(paths, make_settings(), log)
    archive = mgr.create()
    assert archive is not None
    make_db(db, "previous")
    sync = worldapply.fsync_directory
    calls = 0

    def fail_before_replace(directory):
        nonlocal calls
        if directory == paths.state_dir:
            calls += 1
            if calls == 3:
                raise OSError(errno.ENOSPC, "simulated journal fsync failure")
        sync(directory)

    monkeypatch.setattr(worldapply, "fsync_directory", fail_before_replace)
    with pytest.raises(RestoreError, match="simulated journal fsync failure"):
        mgr.restore(archive.path)
    assert calls >= 3
    assert rows(db) == ["incoming", "previous"]
    assert not (paths.state_dir / worldapply.JOURNAL).exists()
