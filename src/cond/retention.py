"""Remote retention: opt-in, manifest-driven and non-destructive by default.

Rules
-----
* Retention is disabled unless ``BACKUP_REMOTE_RETENTION`` is set.
* Only objects named by a completion manifest under *this server's prefix* are
  candidates. Unknown objects are never listed for deletion.
* The newest N verified backups and every in-flight upload id are protected.
* A manifest whose archive is missing is cleaned up (it is not restorable);
  a manifest whose archive does not match is left alone and reported.
* The archive is deleted before its manifest, so an interrupted prune can never
  leave a manifest pointing at a deleted object without being detected.
* ``--dry-run`` is the default; ``--yes`` is required to delete.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .envcfg import RemoteSettings
from .errors import RemoteError
from .fsutil import file_lock
from .log import Logger
from .remote import MANIFEST_NAME, RemoteManifest, S3Store, archive_check
from .remotequeue import RemoteQueue

MAX_MANIFESTS = 1000


@dataclass
class PruneEntry:
    backup_id: str
    archive_key: str
    manifest_key: str
    size: int
    created_at: str
    status: str
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "backup_id": self.backup_id,
            "archive_key": self.archive_key,
            "manifest_key": self.manifest_key,
            "size": self.size,
            "created_at": self.created_at,
            "status": self.status,
            "note": self.note,
        }


@dataclass
class PruneResult:
    enabled: bool
    retention: int | None
    dry_run: bool
    total: int = 0
    protected: list[str] = field(default_factory=list)
    candidates: list[PruneEntry] = field(default_factory=list)
    deleted: list[PruneEntry] = field(default_factory=list)
    skipped: list[PruneEntry] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": 1,
            "enabled": self.enabled,
            "retention": self.retention,
            "dry_run": self.dry_run,
            "total_manifests": self.total,
            "protected": list(self.protected),
            "candidates": [entry.as_dict() for entry in self.candidates],
            "deleted": [entry.as_dict() for entry in self.deleted],
            "skipped": [entry.as_dict() for entry in self.skipped],
            "warnings": list(self.warnings),
        }


def list_manifests(store: S3Store, log: Logger) -> list[RemoteManifest]:
    """Every complete backup under this server's prefix, newest first."""
    prefix = store.settings.prefix.rstrip("/") + "/"
    objects = store.list_prefix(prefix)
    manifests: list[RemoteManifest] = []
    for obj in objects:
        if not obj.key.endswith("/" + MANIFEST_NAME):
            continue
        parts = obj.key[len(prefix) :].split("/")
        if len(parts) != 2:
            log.warn("ignoring a manifest outside the expected layout", key=obj.key)
            continue
        try:
            manifest = store.read_manifest(parts[0], required=False)
        except RemoteError as error:
            log.warn("ignoring an unreadable remote manifest", key=obj.key, reason=error.message)
            continue
        if manifest is not None:
            manifests.append(manifest)
        if len(manifests) >= MAX_MANIFESTS:
            raise RemoteError(
                f"more than {MAX_MANIFESTS} manifests under {prefix}",
                hint="check BACKUP_REMOTE_PREFIX; it must be unique to this server",
            )
    manifests.sort(key=lambda item: (_sort_key(item), item.backup_id), reverse=True)
    return manifests


def _sort_key(manifest: RemoteManifest) -> float:
    try:
        return datetime.fromisoformat(manifest.created_at.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        try:
            return datetime.strptime(manifest.backup_id.split("-")[0], "%Y%m%dT%H%M%SZ").timestamp()
        except (TypeError, ValueError):
            return 0.0


def prune(
    store: S3Store,
    settings: RemoteSettings,
    log: Logger,
    *,
    in_flight: set[str] | None = None,
    queue: RemoteQueue | None = None,
    apply: bool = False,
) -> PruneResult:
    if not settings.enabled or settings.retention is None:
        return PruneResult(enabled=False, retention=settings.retention, dry_run=not apply)
    if queue is not None and apply:
        try:
            with file_lock(queue.transfer_lock, timeout=0.5):
                return _prune(store, settings, log, in_flight, queue, apply)
        except TimeoutError:
            raise RemoteError("another operation owns the offsite transfer lock; retry prune") from None
    return _prune(store, settings, log, in_flight, queue, apply)


def _prune(
    store: S3Store,
    settings: RemoteSettings,
    log: Logger,
    in_flight: set[str] | None,
    queue: RemoteQueue | None,
    apply: bool,
) -> PruneResult:
    retention = settings.retention
    assert retention is not None
    if retention < 1:
        raise RemoteError("BACKUP_REMOTE_RETENTION must be at least 1")
    in_flight = set(in_flight or ())
    if queue is not None:
        in_flight |= queue.protected_ids()
    manifests = list_manifests(store, log)
    result = PruneResult(enabled=True, retention=retention, dry_run=not apply, total=len(manifests))

    # Verify every recovery point before permitting any deletion. An
    # unreachable HEAD aborts this planning pass, before any DELETE.
    classified = []
    for manifest in manifests:
        archive_key = store.key(manifest.backup_id, manifest.archive_name)
        check, detail = archive_check(manifest, store.head(archive_key))
        classified.append((manifest, check, detail))

    verified = [manifest.backup_id for manifest, check, _ in classified if check == "metadata"]
    keep = set(verified[:retention])
    result.protected = sorted(keep | in_flight)

    if len(keep) < retention:
        result.warnings.append(f"only {len(keep)} backup(s) have matching size and checksum metadata")

    for manifest, state, detail in classified:
        if manifest.backup_id in keep or manifest.backup_id in in_flight:
            continue
        archive_key = store.key(manifest.backup_id, manifest.archive_name)
        manifest_key = store.manifest_key(manifest.backup_id)
        entry = PruneEntry(
            backup_id=manifest.backup_id,
            archive_key=archive_key,
            manifest_key=manifest_key,
            size=manifest.stored_size,
            created_at=manifest.created_at,
            status="candidate",
        )
        if state == "missing":
            entry.status = "orphan-manifest"
            entry.note = "the archive is already gone; the manifest is removed"
        elif state != "metadata":
            entry.status = "skipped"
            entry.note = detail
            result.skipped.append(entry)
            continue
        result.candidates.append(entry)
        if not apply:
            continue
        # Enqueues do not need the transfer lock. Recheck in a short queue
        # critical section spanning this pair of deletes.
        with queue.protect_active() if queue is not None else nullcontext(set()) as current:
            if manifest.backup_id in current:
                result.candidates.remove(entry)
                result.protected = sorted(set(result.protected) | {manifest.backup_id})
                continue
            _delete_entry(store, log, result, entry, delete_archive=state != "missing")
    return result


def _delete_entry(
    store: S3Store, log: Logger, result: PruneResult, entry: PruneEntry, *, delete_archive: bool,
) -> None:
    try:
        if delete_archive:
            store.delete(entry.archive_key)
        store.delete(entry.manifest_key)
    except RemoteError as error:
        entry.status = "failed"
        entry.note = error.message
        result.skipped.append(entry)
        log.warn("remote prune failed for one backup", backup=entry.backup_id, reason=error.message)
        return
    entry.status = "deleted"
    result.deleted.append(entry)
    log.info("remote backup pruned", backup=entry.backup_id, bytes=entry.size)
