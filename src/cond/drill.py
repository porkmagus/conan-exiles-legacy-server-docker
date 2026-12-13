"""An opt-in recovery drill that never touches the active world.

The drill downloads a completed remote backup into a private working directory,
verifies the ciphertext and plaintext checksums, extracts it with the same
member validation the restore path uses, checks the manifest hashes and runs
``PRAGMA quick_check`` on every database. It then deletes the copy.

What it proves: the bytes exist, decrypt, extract and contain a structurally
sound world. What it does **not** prove: that the game boots with that world or
that a client can join. Those remain native acceptance gates.
"""

from __future__ import annotations

import hashlib
import shutil
import time
import uuid
from pathlib import Path

from .backup import BackupManager, _sqlite_quick_check
from .encryption import AgeCipher
from .envcfg import Settings
from .errors import ConanError, EncryptionError, RemoteError
from .fsutil import free_bytes, human_bytes
from .log import Logger
from .paths import Paths
from .remote import S3Store
from .retention import list_manifests

DRILL_SCHEMA = 1


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run(
    settings: Settings,
    paths: Paths,
    log: Logger,
    *,
    backup_id: str | None = None,
    keep: bool = False,
    store: S3Store | None = None,
) -> dict[str, object]:
    """Run one drill. Read-only with respect to the world and the remote store."""
    if not settings.remote.enabled:
        raise ConanError(
            "offsite backups are not configured",
            hint="a drill needs BACKUP_REMOTE_*; the local archive path is already covered by `conand backups verify`",
        )
    store = store or S3Store(settings.remote, log)
    store.require()
    manifests = list_manifests(store, log)
    if not manifests:
        raise RemoteError("there is no completed remote backup to drill")
    manifest = None
    if backup_id:
        manifest = next((item for item in manifests if item.backup_id == backup_id), None)
        if manifest is None:
            raise RemoteError(f"remote backup {backup_id} was not found")
    else:
        manifest = manifests[0]
    assert manifest is not None

    work = paths.remote_work / f"drill-{uuid.uuid4().hex}"
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    started = time.monotonic()
    steps: list[str] = []
    try:
        needed = manifest.stored_size * 3 + 64 * 1024 * 1024
        available = free_bytes(paths.remote_work if paths.remote_work.exists() else paths.backups)
        if available < needed:
            raise ConanError(
                f"not enough free space for the drill: need {human_bytes(needed)}, have {human_bytes(available)}"
            )
        suffix = ".tar.gz.age" if manifest.encrypted else ".tar.gz"
        stored = work / f"stored{suffix}"
        log.info("drill: downloading", backup=manifest.backup_id, bytes=manifest.stored_size)
        store.get_file(
            store.key(manifest.backup_id, manifest.archive_name),
            stored,
            max_bytes=manifest.stored_size,
            expected_sha256=manifest.stored_sha256,
        )
        steps.append("downloaded the archive and matched its stored checksum")

        plain = stored
        if manifest.encrypted:
            if not settings.encryption.enabled or not settings.encryption.identity_file:
                raise EncryptionError(
                    "the backup is encrypted but this host has no identity",
                    hint="set BACKUP_ENCRYPTION_IDENTITY_FILE to the private key that can decrypt it",
                )
            cipher = AgeCipher(settings.encryption, log)
            cipher.require()
            plain = work / "archive.tar.gz"
            cipher.decrypt(stored, plain)
            steps.append("decrypted the archive with the configured identity")
        if _sha256(plain) != manifest.archive_sha256:
            raise RemoteError("the plaintext checksum does not match the manifest")
        steps.append("matched the plaintext checksum from the manifest")

        extraction = work / "extract"
        extraction.mkdir(parents=True, exist_ok=True)
        payload = BackupManager(settings, paths, log)._scan_archive(plain, extraction)
        steps.append("validated every archive member and extracted it privately")
        steps.append(f"verified {len(payload['files'])} manifest entr(ies)")

        databases: list[dict[str, str]] = []
        for database in sorted((extraction / "Saved").glob("*.db")):
            _sqlite_quick_check(database, RemoteError, immutable=True)
            databases.append({"name": database.name, "quick_check": "ok"})
        if not databases:
            raise RemoteError("the archive contains no world database")
        steps.append(f"ran PRAGMA quick_check on {len(databases)} database(s)")

        elapsed = round(time.monotonic() - started, 2)
        log.info("drill: complete", backup=manifest.backup_id, seconds=elapsed)
        return {
            "schema": DRILL_SCHEMA,
            "ok": True,
            "backup_id": manifest.backup_id,
            "created_at": manifest.created_at,
            "reason": manifest.reason,
            "encrypted": manifest.encrypted,
            "build": manifest.build,
            "mod_ids": list(manifest.mod_ids),
            "bytes": manifest.archive_size,
            "files": len(payload.get("files", [])),
            "databases": databases,
            "steps": steps,
            "elapsed_seconds": elapsed,
            "game_booted": False,
            "active_volumes_touched": False,
            "workdir_kept": keep,
            "note": (
                "file-level recovery only: it does not boot the game or join a client. "
                "Native acceptance remains a separate gate."
            ),
        }
    finally:
        if keep:
            log.warn("drill: keeping the working directory", path=str(work))
        else:
            shutil.rmtree(work, ignore_errors=True)


def verify_local_archive_seed(paths: Paths, settings: Settings, log: Logger) -> None:
    """Small helper used by tests: prove the local verify path still applies."""
    manager = BackupManager(settings, paths, log)
    archives = manager.archives()
    if archives:
        manager.verify(archives[0])
