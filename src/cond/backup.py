"""World backups, retention and offline restore.

The world lives in SQLite databases under ``ConanSandbox/Saved``. Copying a
live ``game.db`` with ``cp`` can capture a torn write; this module uses
SQLite's own backup API, which takes a consistent snapshot of a database that
another process has open. Every produced file is hashed into a manifest, the
archive gets a sidecar SHA-256, and a restore refuses to run unless the archive
verifies, the server is stopped, and a fresh safety copy has been written.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tarfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from .archive import BoundedTarInfo
from .envcfg import Settings
from .errors import BackupError, ConanError, RestoreError
from .fsutil import file_lock, free_bytes, fsync_directory, human_bytes
from .ini import write_text_atomic
from .layout import STATE_DIR_NAME, modlist_text_rewritten
from .log import Logger
from .mods import sha256_file
from .paths import Paths
from .remote import backup_id_for
from .worldapply import JOURNAL, LEGACY_JOURNAL, copy_to, offline, require_resolved
from .worldapply import apply as apply_world

SCHEMA = 1
ARCHIVE_RE = re.compile(r"^conanexiles-(?P<stamp>\d{8}T\d{6}Z)-(?P<reason>[a-z][a-z0-9-]*)\.tar\.gz$")
AUTOSAVE_RE = re.compile(r"^game_backup[_-]?\d*\.db$")
MANIFEST_NAME = "manifest.json"
MAX_ARCHIVE_MEMBERS = 20_000
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_BACKUP_BYTES = 64 * 1024**3


class InvalidBackup(BackupError, RestoreError):
    """A backup cannot be verified or installed."""


class BackupIOError(BackupError, OSError):
    """An I/O failure while writing a backup.

    It is both a :class:`BackupError` (so the CLI reports it like every other
    operational failure, with a stable exit code) and an :class:`OSError`
    (so callers matching the underlying errno semantics keep working).
    """


@dataclass
class ArchiveInfo:
    path: Path
    reason: str
    created_at: str
    size: int
    sha256: str
    build: str | None
    files: int
    mod_ids: tuple[int, ...] = ()
    backup_id: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "reason": self.reason,
            "created_at": self.created_at,
            "size": self.size,
            "sha256": self.sha256,
            "build": self.build,
            "files": self.files,
            "mod_ids": list(self.mod_ids),
            "backup_id": self.backup_id,
        }


class BackupManager:
    def __init__(self, settings: Settings, paths: Paths, log: Logger) -> None:
        self.settings = settings
        self.paths = paths
        self.log = log
        # Set by the daemon/CLI when remote backups are configured: pending
        # uploads must survive local retention until they are verified.
        self.protect_provider: Callable[[], set[Path]] | None = None

    # ---- discovery -------------------------------------------------------
    def _world_databases(self) -> list[Path]:
        saved = self.paths.saved_dir
        if not saved.is_dir():
            return []
        databases = []
        for path in sorted(saved.iterdir()):
            if not path.is_file() or path.suffix.lower() != ".db":
                continue
            if AUTOSAVE_RE.match(path.name):
                continue
            databases.append(path)
        return databases

    def has_world(self) -> bool:
        return bool(self._world_databases())

    # ---- create ----------------------------------------------------------
    def create(self, reason: str = "scheduled", *, protected: set[Path] | None = None) -> ArchiveInfo | None:
        """Write one archive. Serialised with a lock so CLI and schedule never overlap."""
        with file_lock(self.paths.locks_dir / "backup.lock", timeout=1800):
            return self._create_locked(reason, protected)

    def _create_locked(self, reason: str, protected: set[Path] | None) -> ArchiveInfo | None:
        require_resolved(self.paths)
        try:
            return self._create_final(reason, protected)
        except (BackupError, RestoreError):
            raise
        except OSError as error:
            # ENOSPC, EACCES, EROFS and friends must arrive as an operational
            # error with a hint, never as a raw traceback at the CLI.
            raise BackupIOError(
                f"backup failed: {error.strerror or error}",
                hint="check the free space and permissions of the /backups volume",
            ) from None

    def _create_final(self, reason: str, protected: set[Path] | None) -> ArchiveInfo | None:
        databases = self._world_databases()
        if not databases:
            self.log.info("backup skipped: no world database yet", reason=reason)
            return None

        estimate = sum(path.stat().st_size for path in databases)
        needed = int(estimate * 1.2) + 64 * 1024 * 1024
        available = free_bytes(self.paths.backups)
        if available < needed:
            raise BackupError(
                f"not enough free space for a backup: need {human_bytes(needed)}, have {human_bytes(available)}",
                hint="prune old archives or grow the /backups volume",
            )

        nonce = uuid.uuid4().hex
        work = self.paths.backups / f".work-{nonce}"
        payload = work / "payload"
        work.mkdir(parents=True, mode=0o700)
        payload.mkdir()
        try:
            entries = self._stage_payload(payload)
            # Re-check now that the staged size is known: the archive grows to
            # at most ~1% beyond the payload even for incompressible data, so
            # refusing here stops an ENOSPC halfway through the gzip stream.
            staged = sum(int(str(entry["size"])) for entry in entries)
            reserve = max(16 * 1024 * 1024, staged // 100)
            if free_bytes(self.paths.backups) < reserve:
                raise BackupError(
                    f"not enough free space to write the backup archive: need {human_bytes(reserve)} free after staging",
                    hint="prune old archives or grow the /backups volume",
                )
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            final = self.paths.backups / f"conanexiles-{stamp}-{reason}.tar.gz"
            counter = 1
            while final.exists():
                final = self.paths.backups / f"conanexiles-{stamp}-{reason}-{counter}.tar.gz"
                counter += 1
            # Retention can free a filename in the same second. Include the
            # work nonce so reusing that name does not reuse its remote ID.
            identity = hashlib.sha256(
                (json.dumps(entries, sort_keys=True, separators=(",", ":")) + final.name + nonce).encode("utf-8")
            ).hexdigest()
            backup_id = backup_id_for(stamp, identity)
            manifest = {
                "schema": SCHEMA,
                "backup_id": backup_id,
                "created_at": _utc_stamp(),
                "reason": reason,
                "build": _read_build(self.paths),
                "mod_ids": _read_mod_ids(self.paths),
                "files": entries,
            }
            manifest_path = payload / MANIFEST_NAME
            manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            temporary = self.paths.backups / f".tmp-{uuid.uuid4().hex}.tar.gz"
            sidecar = final.with_suffix(final.suffix + ".sha256")
            sidecar_temporary = self.paths.backups / f".tmp-{uuid.uuid4().hex}.sha256"
            try:
                self._write_archive(payload, temporary)
                digest = sha256_file(temporary)
                write_text_atomic(sidecar_temporary, f"{digest}  {final.name}\n", mode=0o600)
                # Publication order: the archive first (a crash here leaves a
                # restorable archive without a sidecar), then the sidecar. Any
                # error during publication removes everything again, so a
                # failed backup is never half-finalized.
                try:
                    _replace_or_copy(temporary, final)
                    os.chmod(final, 0o600)
                    os.replace(sidecar_temporary, sidecar)
                    fsync_directory(final.parent)
                except OSError as error:
                    for path in (final, sidecar, sidecar_temporary, temporary):
                        with _suppress_errors():
                            path.unlink()
                    raise BackupError(
                        f"backup finalization failed: {error.strerror or error}",
                        hint="nothing was left half-written; fix the /backups volume and run the backup again",
                    ) from None
            except BaseException:
                # A failed write must not leave a half-written archive behind.
                for path in (temporary, sidecar_temporary):
                    with _suppress_errors():
                        path.unlink()
                raise
            info = ArchiveInfo(
                path=final,
                reason=reason,
                created_at=manifest["created_at"],
                size=final.stat().st_size,
                sha256=digest,
                build=manifest["build"],
                files=len(entries),
                mod_ids=tuple(manifest["mod_ids"]),
                backup_id=backup_id,
            )
            self.log.info(
                "backup created",
                archive=final.name,
                size=human_bytes(info.size),
                files=info.files,
                reason=reason,
            )
            self.prune(protected=protected, newest=final)
            return info
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _stage_payload(self, payload: Path) -> list[dict[str, object]]:
        entries: list[dict[str, object]] = []
        saved_target = payload / "Saved"
        saved_target.mkdir(parents=True, exist_ok=True)

        for database in self._world_databases():
            destination = saved_target / database.name
            method = _snapshot_sqlite(database, destination)
            entries.append(_entry(destination, payload, note=method))

        config_root = self.paths.saved_dir / "Config"
        if config_root.is_dir():
            for source in sorted(config_root.rglob("*.ini")):
                relative = source.relative_to(self.paths.saved_dir)
                destination = saved_target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
                entries.append(_entry(destination, payload))

        if self.paths.modlist.is_file():
            destination = payload / "Mods" / "modlist.txt"
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.paths.modlist, destination)
            entries.append(_entry(destination, payload))

        if self.paths.gens_dir.is_dir():
            for generation in sorted(self.paths.gens_dir.iterdir()):
                manifest = generation / MANIFEST_NAME
                if manifest.is_file():
                    # The visible state directory name: these manifest copies are
                    # evidence for a human reading the archive, and a bundle from
                    # an older build (".conand/…") still verifies and restores.
                    destination = (
                        payload / STATE_DIR_NAME / "mods" / "gens" / generation.name / MANIFEST_NAME
                    )
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(manifest, destination)
                    entries.append(_entry(destination, payload))
        return entries

    def _write_archive(self, payload: Path, target: Path) -> None:
        import gzip

        # Level is configurable because compression is the backup's CPU hotspot.
        # The default stays 9: the format, checksums and restore path are
        # unchanged, and a lower level is an explicit operator tradeoff.
        level = getattr(self.settings, "backup_compression_level", 9)
        raw = os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")
        try:
            with (
                gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, compresslevel=level) as compressed,
                tarfile.open(fileobj=compressed, mode="w") as archive,
            ):
                for path in sorted(payload.rglob("*")):
                    if path.name == MANIFEST_NAME and path.parent == payload:
                        continue
                    archive.add(path, arcname=str(path.relative_to(payload)), recursive=False)
                archive.add(payload / MANIFEST_NAME, arcname=MANIFEST_NAME, recursive=False)
            raw.flush()
            os.fsync(raw.fileno())
        finally:
            raw.close()

    # ---- retention -------------------------------------------------------
    def archives(self) -> list[Path]:
        if not self.paths.backups.is_dir():
            return []
        found: list[tuple[str, int, Path]] = []
        for path in self.paths.backups.iterdir():
            match = ARCHIVE_RE.match(path.name)
            if match is None:
                continue
            try:
                metadata = path.stat()
            except OSError:
                continue
            if stat.S_ISREG(metadata.st_mode):
                found.append((match["stamp"], metadata.st_mtime_ns, path))
        return [path for _, _, path in sorted(found, reverse=True)]

    def prune(self, *, protected: set[Path] | None = None, newest: Path | None = None) -> None:
        journals = (self.paths.state_dir / name for name in (JOURNAL, LEGACY_JOURNAL))
        if any(journal.exists() or journal.is_symlink() for journal in journals):
            return  # Preserve all recovery evidence until the pending transaction is resolved.
        keep = max(1, self.settings.backup_retention)
        keep_paths = {path.resolve() for path in (protected or set())}
        try:
            if self.protect_provider is not None:
                protected_uploads = self.protect_provider()
            elif self.paths.remote_queue.exists():
                from .remotequeue import RemoteQueue

                protected_uploads = RemoteQueue(self.paths.remote_queue, self.log).protected_paths(strict=True)
            else:
                protected_uploads = set()
            keep_paths |= {path.resolve() for path in protected_uploads}
        except (ConanError, OSError):
            self.log.warn("cannot read the pending-upload set; retaining local backups")
            return
        archives = self.archives()
        if newest is not None:
            # The archive just published takes the first retention slot even
            # when filesystem timestamps tie or the wall clock moved back.
            archives.sort(key=lambda path: path == newest, reverse=True)
        for path in archives[keep:]:
            if path.resolve() in keep_paths:
                continue
            self.log.info("backup pruned", archive=path.name)
            with _suppress_errors():
                path.unlink()
            sidecar = path.with_suffix(path.suffix + ".sha256")
            with _suppress_errors():
                sidecar.unlink()
        # Remove abandoned work directories and temp files from interrupted runs.
        cutoff = time.time() - 86400
        for entry in self.paths.backups.iterdir() if self.paths.backups.is_dir() else []:
            if entry.name.startswith((".work-", ".restore-", ".tmp-")) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    with _suppress_errors():
                        entry.unlink()

    # ---- verification ----------------------------------------------------
    def verify(self, archive: Path) -> ArchiveInfo:
        return self.preview_restore(archive)

    def preview_restore(self, archive: Path, allow_unverified: bool = False) -> ArchiveInfo:
        archive = archive.expanduser()
        digest = self._archive_digest(archive, allow_unverified)
        manifest = self._scan_archive(archive)
        return self._archive_info(archive, digest, manifest)

    def _archive_digest(self, archive: Path, allow_unverified: bool) -> str:
        if not archive.is_file():
            raise BackupError(f"archive not found: {archive}")
        sidecar = archive.with_suffix(archive.suffix + ".sha256")
        try:
            with sidecar.open("r", encoding="utf-8") as handle:
                fields = handle.read(4096).split()
        except FileNotFoundError:
            if allow_unverified and not sidecar.is_symlink():
                self.log.warn("restore continuing without a checksum sidecar", archive=archive.name)
                return "unverified"
            raise BackupError(
                f"missing checksum sidecar for {archive.name}",
                hint="pass --allow-unverified only for a trusted archive without a sidecar",
            ) from None
        except (OSError, UnicodeError):
            raise BackupError(f"cannot read checksum sidecar for {archive.name}") from None
        if not fields or not re.fullmatch(r"[0-9a-fA-F]{64}", fields[0]):
            raise BackupError(f"invalid checksum sidecar for {archive.name}")
        try:
            actual = sha256_file(archive)
        except OSError as error:
            raise BackupError(f"cannot read {archive.name}: {error.strerror}") from None
        if fields[0].lower() != actual:
            raise BackupError(
                f"checksum mismatch for {archive.name}",
                hint="the archive is corrupt or was modified",
            )
        return actual

    def _archive_info(self, archive: Path, actual: str, manifest: dict) -> ArchiveInfo:
        match = ARCHIVE_RE.match(archive.name)
        backup_id = str(manifest.get("backup_id") or "")
        if not backup_id:
            stamp = match.group("stamp") if match else "unknown"
            backup_id = backup_id_for(stamp, actual) if match and actual != "unverified" else ""
        return ArchiveInfo(
            path=archive,
            reason=match.group("reason") if match else "unknown",
            created_at=str(manifest.get("created_at", "unknown")),
            size=archive.stat().st_size,
            sha256=actual,
            build=manifest.get("build"),
            files=len(manifest.get("files", [])),
            mod_ids=tuple(int(item) for item in manifest.get("mod_ids", [])),
            backup_id=backup_id,
        )

    # ---- restore ---------------------------------------------------------
    def restore(self, archive: Path, *, allow_unverified: bool = False, safety_copy: bool = True) -> ArchiveInfo:
        """Restore an archive under exclusive lifecycle ownership."""
        with offline(self.paths, "restore"):
            return self._restore_offline(archive, allow_unverified=allow_unverified, safety_copy=safety_copy)

    def _restore_offline(self, archive: Path, *, allow_unverified: bool = False, safety_copy: bool = True) -> ArchiveInfo:
        with file_lock(self.paths.locks_dir / "backup.lock", timeout=1800):
            return self._restore_locked(archive.expanduser(), allow_unverified, safety_copy=safety_copy)

    def _restore_locked(self, archive: Path, allow_unverified: bool, *, safety_copy: bool) -> ArchiveInfo:
        digest = self._archive_digest(archive, allow_unverified)
        needed = archive.stat().st_size * 3
        if free_bytes(self.paths.backups) < needed:
            raise RestoreError("not enough free space to extract and verify the archive")

        extraction = self.paths.backups / f".restore-{uuid.uuid4().hex}"
        extraction.mkdir(parents=True, mode=0o700)
        try:
            manifest = self._scan_archive(archive, extraction)
            info = self._archive_info(archive, digest, manifest)
            self._integrity_check_tree(extraction)

            safety = None
            if self.has_world() and safety_copy:
                self.log.info("restore: writing pre-restore safety copy")
                safety = self._create_locked("pre-restore", {info.path})
                if safety is None:
                    raise RestoreError("could not create a pre-restore safety copy; aborting")
            self._apply(extraction, safety.path if safety else None)
            self.log.info("restore complete", archive=info.path.name)
            return info
        finally:
            shutil.rmtree(extraction, ignore_errors=True)

    def _integrity_check_tree(self, root: Path) -> None:
        for database in sorted((root / "Saved").glob("*.db")):
            _sqlite_quick_check(database, RestoreError, immutable=True)

    def _scan_archive(self, archive: Path, extraction: Path | None = None) -> dict:
        """Verify a manifest-first or manifest-last backup in one bounded tar pass."""
        manifest = None
        observed: dict[str, tuple[int, str]] = {}
        seen: set[str] = set()
        total = 0
        try:
            with tarfile.open(archive, "r|gz", stream=True, tarinfo=BoundedTarInfo) as tar:
                for index, member in enumerate(tar, 1):
                    _check_member(member)
                    name = str(PurePosixPath(member.name))
                    key = name.casefold()
                    total += member.size
                    if index > MAX_ARCHIVE_MEMBERS or member.size < 0 or total > MAX_BACKUP_BYTES:
                        raise InvalidBackup("backup exceeds archive member or size limits")
                    if key in seen:
                        raise InvalidBackup(f"duplicate archive member: {name}")
                    seen.add(key)
                    if member.isdir():
                        continue
                    source = tar.extractfile(member)
                    assert source is not None
                    if name == MANIFEST_NAME:
                        if member.size > MAX_MANIFEST_BYTES:
                            raise InvalidBackup("backup manifest is too large")
                        raw_manifest = source.read(MAX_MANIFEST_BYTES + 1)
                        manifest = _decode_manifest(raw_manifest)
                        if extraction is not None:
                            (extraction / MANIFEST_NAME).write_bytes(raw_manifest)
                        continue
                    _check_payload_name(name)
                    if extraction is not None:
                        if free_bytes(extraction) < member.size + 64 * 1024 * 1024:
                            raise RestoreError(
                                "not enough free space while extracting the archive",
                                hint="free space on /backups and retry",
                            )
                        target = extraction / name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        sink = target.open("xb")
                    else:
                        sink = contextlib.nullcontext()
                    digest = hashlib.sha256()
                    with sink as handle:
                        while chunk := source.read(1024 * 1024):
                            digest.update(chunk)
                            if handle is not None:
                                handle.write(chunk)
                    observed[name] = (member.size, digest.hexdigest())
        except (tarfile.TarError, EOFError) as error:
            raise InvalidBackup(f"cannot read backup archive: {error}") from None
        if manifest is None:
            raise InvalidBackup("archive is not a conand backup (no manifest.json)")
        _verify_payload(manifest["files"], observed)
        return manifest

    def _apply(self, extraction: Path, safety: Path | None) -> None:
        saved_source = extraction / "Saved"
        jobs: dict[Path, Callable[[Path], None] | None] = {}
        databases: list[Path] = []
        for source in sorted(saved_source.rglob("*"), key=lambda path: (path.suffix.lower() != ".db", path)):
            if not source.is_file():
                continue
            destination = self.paths.saved_dir / source.relative_to(saved_source)
            if destination.suffix.lower() == ".db":
                databases.append(destination)
                for suffix in ("-wal", "-shm", "-journal"):
                    jobs[destination.with_name(destination.name + suffix)] = None
            jobs[destination] = _stage_copy(source)
        modlist_source = extraction / "Mods" / "modlist.txt"
        if modlist_source.is_file():
            rewritten, _ = modlist_text_rewritten(modlist_source.read_text(encoding="utf-8"))
            jobs[self.paths.modlist] = lambda target: target.write_text(rewritten, encoding="utf-8")

        def verify() -> None:
            for database in databases:
                _sqlite_quick_check(database, RestoreError, immutable=True)

        try:
            apply_world(self.paths, jobs, safety=safety, verify=verify)
        except OSError as error:
            raise RestoreError(
                f"restore failed: {error.strerror or error}",
                hint="check free space and write permissions on the server volume",
            ) from None


def _stage_copy(source: Path) -> Callable[[Path], None]:
    def stage(target: Path) -> None:
        shutil.copyfile(source, target)
    return stage


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _replace_or_copy(source: Path, target: Path) -> None:
    """Move ``source`` onto ``target`` with a rename, tolerating a real EXDEV.

    Both paths normally live in the same directory, where the rename is
    atomic. When the kernel reports a cross-device link (for example when a
    work directory was redirected onto another filesystem), the bytes are
    copied into the target directory first and the copy is renamed instead.
    """
    try:
        os.replace(source, target)
        return
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
    temporary = target.with_name(f".{target.name}.xcopy")
    with _suppress_errors():
        temporary.unlink()
    copy_to(source, temporary)
    with open(temporary, "rb") as handle:
        os.fsync(handle.fileno())
    os.replace(temporary, target)
    with _suppress_errors():
        source.unlink()

def _snapshot_sqlite(source: Path, destination: Path) -> str:
    """Copy a database with SQLite's backup API. Returns the method used."""
    attempts = (
        ("sqlite-backup-ro", True),
        ("sqlite-backup", False),
    )
    for method, read_only in attempts:
        try:
            uri = f"{source.absolute().as_uri()}?mode=ro" if read_only else str(source)
            connection = sqlite3.connect(uri, uri=read_only, timeout=30)
        except sqlite3.Error:
            continue
        try:
            target = sqlite3.connect(str(destination))
            try:
                connection.backup(target, pages=1024, sleep=0.05)
                target.execute("PRAGMA journal_mode=DELETE")
            finally:
                target.close()
            _sqlite_quick_check(destination, BackupError)
            return method
        except sqlite3.Error:
            with _suppress_errors():
                destination.unlink()
            continue
        finally:
            connection.close()

    # Non-SQLite file, or a database that could not be opened: a plain copy is
    # only safe when no write-ahead log is present.
    wal = source.with_name(source.name + "-wal")
    if wal.exists() and wal.stat().st_size > 0:
        raise BackupError(
            f"cannot take a consistent snapshot of {source.name}: it is live and locked",
            hint="stop the server for this backup, or check the volume's permissions",
        )
    shutil.copyfile(source, destination)
    return "file-copy"


def snapshot_sqlite(source: Path, destination: Path) -> str:
    """Copy one database consistently. Public entry point for bundles."""
    return _snapshot_sqlite(source, destination)


def _sqlite_quick_check(path: Path, error_type: type[Exception], *, immutable: bool = False) -> None:
    flags = "&immutable=1" if immutable else ""
    try:
        connection = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro{flags}", uri=True, timeout=15)
    except sqlite3.Error as error:
        raise error_type(f"cannot open {path.name}: {error}") from None
    try:
        row = connection.execute("PRAGMA quick_check").fetchone()
    except sqlite3.Error as error:
        raise error_type(f"integrity check failed for {path.name}: {error}") from None
    finally:
        connection.close()
    if not row or row[0] != "ok":
        raise error_type(f"integrity check failed for {path.name}: {row[0] if row else 'no result'}")


def _entry(path: Path, root: Path, note: str | None = None) -> dict[str, object]:
    entry: dict[str, object] = {
        "path": str(path.relative_to(root)),
        "sha256": sha256_file(path),
        "size": path.stat().st_size,
    }
    if note:
        entry["method"] = note
    return entry


def _decode_manifest(raw: bytes) -> dict:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise InvalidBackup("backup manifest is not valid JSON") from None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise InvalidBackup("unsupported backup manifest schema")
    if not isinstance(data.get("files"), list):
        raise InvalidBackup("backup manifest has no file list")
    return data


def _verify_payload(entries: list, observed: dict[str, tuple[int, str]]) -> None:
    listed: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise InvalidBackup("invalid backup manifest file entry")
        name = entry["path"]
        if name in listed:
            raise InvalidBackup(f"duplicate backup manifest entry: {name}")
        listed.add(name)
        if name not in observed:
            raise InvalidBackup(f"{name} is missing inside the archive")
        size, digest = observed[name]
        if size != entry.get("size"):
            raise InvalidBackup(f"{name} size mismatch inside archive")
        if digest != entry.get("sha256"):
            raise InvalidBackup(f"{name} content checksum mismatch inside archive")
    if listed != observed.keys():
        raise InvalidBackup("backup archive contains files absent from its manifest")


def _check_payload_name(name: str) -> None:
    parts = PurePosixPath(name).parts
    if (
        (len(parts) == 2 and parts[0] == "Saved" and name.lower().endswith(".db"))
        or (len(parts) >= 3 and parts[:2] == ("Saved", "Config") and name.lower().endswith(".ini"))
        or name == "Mods/modlist.txt"
        or (len(parts) == 5 and parts[0] in {"conand", ".conand"}
            and parts[1:3] == ("mods", "gens") and parts[-1] == MANIFEST_NAME)
    ):
        return
    raise InvalidBackup(f"unexpected backup archive member: {name}")


def _check_member(member: tarfile.TarInfo) -> None:
    name = member.name
    if name.startswith("/") or name.startswith("\\"):
        raise RestoreError(f"archive member has an absolute path: {name}")
    parts = PurePosixPath(name).parts
    if ".." in parts or "\\" in name:
        raise RestoreError(f"archive member escapes the target directory: {name}")
    if not (member.isfile() or member.isdir()):
        raise RestoreError(f"archive member is not a regular file or directory: {name}")


def _utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_build(paths: Paths) -> str | None:
    try:
        text = paths.manifest.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r'"buildid"\s+"(\d+)"', text)
    return match.group(1) if match else None


def _read_mod_ids(paths: Paths) -> list[int]:
    if not paths.modlist.is_file():
        return []
    ids: list[int] = []
    try:
        for line in paths.modlist.read_text(encoding="utf-8").splitlines():
            match = re.search(r"/gens/[^/]+/(\d+)/", line)
            if match:
                number = int(match.group(1))
                if number not in ids:
                    ids.append(number)
    except OSError:
        return []
    return ids


class _suppress_errors:
    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type, exc, tb) -> bool:
        return exc_type is not None and issubclass(exc_type, OSError)
