"""Durable upload queue and the bounded worker that drains it.

A backup is useful offsite only if the upload survives a crash, a network
outage and a container restart. The queue is therefore a small JSON journal on
the persistent data volume, written under ``flock`` with an atomic rename, and
the worker is one ordinary thread that never touches the lifecycle lock.

States::

    pending ──► running ──► uploaded
                    │
                    └──► failed ──(manual sync)──► pending

An operation is identified by the archive's ``backup_id``. Re-enqueueing the
same completed archive is a no-op, and a retry of the same bytes under the same
key is idempotent in the object store (see :mod:`cond.remote`).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import random
import re
import stat
import tarfile
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .backup import ARCHIVE_RE, ArchiveInfo, BackupManager
from .encryption import AgeCipher, recipient_fingerprint
from .envcfg import RemoteSettings
from .errors import ConanError, EncryptionError, RemoteError
from .fsutil import file_lock, free_gb
from .log import Logger
from .paths import Paths
from .remote import MANIFEST_NAME, RemoteManifest, S3Store, archive_check, sha256_file

SCHEMA = 1
STATE_PENDING = "pending"
STATE_RUNNING = "running"
STATE_UPLOADED = "uploaded"
STATE_FAILED = "failed"
ACTIVE_STATES = (STATE_PENDING, STATE_RUNNING, STATE_FAILED)
TRANSFER_TIMEOUT = 0.5
_OP_ID = re.compile(r"[0-9a-f]{32}")


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class _PermanentFailure(Exception):
    """A local input problem that retrying cannot fix."""


MAX_ATTEMPTS = 8
RETRY_BASE = 5.0
RETRY_MAX = 900.0
HISTORY_LIMIT = 200
LOCK_TIMEOUT = 30.0


@dataclass
class RemoteOp:
    op_id: str
    backup_id: str
    archive: str
    reason: str
    sha256: str
    size: int
    created_at: float
    archive_created_at: str = ""
    state: str = STATE_PENDING
    attempts: int = 0
    next_attempt_at: float = 0.0
    last_error: str = ""
    stored_key: str = ""
    stored_sha256: str = ""
    stored_size: int = 0
    encryption: str | None = None
    completed_at: float | None = None
    # Recorded at enqueue time so the upload can write its manifest without
    # reopening (and re-inflating) the finished archive. Absent on journals
    # written by older versions, which fall back to reading the archive.
    build: str | None = None
    mod_ids: tuple[int, ...] = ()
    # Frozen before the first remote write. An encrypted operation owns the
    # exact ciphertext in remote_work until the uploaded state is durable.
    prepared: RemoteManifest | None = None
    destination: str = ""

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["mod_ids"] = list(self.mod_ids)
        return data

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> RemoteOp:
        plan = payload.get("prepared")
        op_id = str(payload["op_id"])
        if not _OP_ID.fullmatch(op_id):
            raise ValueError("invalid remote operation identity")
        state = payload.get("state") or STATE_PENDING
        if state not in (*ACTIVE_STATES, STATE_UPLOADED):
            raise ValueError("invalid remote operation state")
        return cls(
            op_id=op_id,
            backup_id=str(payload["backup_id"]),
            archive=str(payload["archive"]),
            reason=str(payload.get("reason") or "manual"),
            sha256=str(payload["sha256"]),
            size=int(payload["size"]),
            created_at=float(payload.get("created_at") or 0.0),
            archive_created_at=str(payload.get("archive_created_at") or ""),
            state=state,
            attempts=int(payload.get("attempts") or 0),
            next_attempt_at=float(payload.get("next_attempt_at") or 0.0),
            last_error=str(payload.get("last_error") or "")[:400],
            stored_key=str(payload.get("stored_key") or ""),
            stored_sha256=str(payload.get("stored_sha256") or ""),
            stored_size=int(payload.get("stored_size") or 0),
            encryption=str(payload["encryption"]) if payload.get("encryption") else None,
            completed_at=float(payload["completed_at"]) if payload.get("completed_at") else None,
            build=str(payload["build"]) if payload.get("build") else None,
            mod_ids=tuple(int(item) for item in payload.get("mod_ids") or ()),
            prepared=RemoteManifest.from_json(json.dumps(plan).encode()) if plan is not None else None,
            destination=str(payload.get("destination") or ""),
        )

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_STATES


class RemoteQueue:
    """A journal of upload operations, safe for one process and many threads."""

    def __init__(
        self,
        path: Path,
        log: Logger,
        *,
        max_backlog: int = 20,
        clock: Callable[[], float] = time.time,
        history_limit: int = HISTORY_LIMIT,
    ) -> None:
        self.path = path
        self.log = log
        self.max_backlog = max(1, max_backlog)
        self.clock = clock
        self.history_limit = history_limit
        self._thread_lock = threading.RLock()

    # ---- persistence ----------------------------------------------------
    @property
    def lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    @property
    def transfer_lock(self) -> Path:
        return self.path.parent / "locks" / "remote.lock"

    @contextlib.contextmanager
    def _locked(self):
        with self._thread_lock, file_lock(self.lock_path, timeout=LOCK_TIMEOUT):
            yield

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"schema": SCHEMA, "ops": []}
        except (OSError, ValueError) as error:
            raise RemoteError(f"the remote queue journal is unreadable: {error}") from None
        if not isinstance(data, dict) or data.get("schema") != SCHEMA:
            raise RemoteError("the remote queue journal has an unsupported schema")
        ops = data.get("ops")
        if not isinstance(ops, list):
            raise RemoteError("the remote queue journal is malformed")
        return data

    def _read_ops(self) -> list[RemoteOp]:
        try:
            return [RemoteOp.from_dict(item) for item in self._read()["ops"]]
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
            raise RemoteError("the remote queue journal contains an invalid operation") from None

    def _write(self, ops: list[RemoteOp]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        payload = json.dumps({"schema": SCHEMA, "ops": [op.as_dict() for op in ops]}, indent=2, sort_keys=True)
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp",
                delete=False, encoding="utf-8",
            ) as handle:
                temporary = Path(handle.name)
                handle.write(payload + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            _sync_directory(self.path.parent)
        finally:
            if temporary is not None:
                with contextlib.suppress(OSError):
                    temporary.unlink(missing_ok=True)

    def load(self, *, quarantine: bool = False) -> list[RemoteOp]:
        """Load the queue for reporting. Safety decisions use a strict read."""
        try:
            return self._read_ops()
        except RemoteError as error:
            if not quarantine:
                self.log.error("remote queue journal is unreadable", reason=error.message)
                return []
        with self._locked():
            try:
                return self._read_ops()
            except RemoteError as error:
                self.log.error(
                    "remote queue journal is corrupt; preserving it separately",
                    reason=error.message,
                    hint="preserve the old journal and staging when recovering interrupted encrypted uploads",
                )
                corrupt = self.path.with_name(f"{self.path.name}.corrupt-{uuid.uuid4().hex}")
                with contextlib.suppress(OSError):
                    os.replace(self.path, corrupt)
                    _sync_directory(self.path.parent)
                return []

    def protected_ids(self) -> set[str]:
        """Strict, read-only snapshot for remote deletion planning."""
        return {op.backup_id for op in self._read_ops() if op.active}

    @contextlib.contextmanager
    def protect_active(self):
        """Hold enqueue exclusion across a single backup's remote deletion."""
        with self._locked():
            yield self.protected_ids()

    # ---- mutations ------------------------------------------------------
    def _mutate(self, change: Callable[[list[RemoteOp]], Any]) -> Any:
        with self._locked():
            ops = self._read_ops()
            result = change(ops)
            self._write(self._trim(ops))
            return result

    def _trim(self, ops: list[RemoteOp]) -> list[RemoteOp]:
        completed = [op for op in ops if op.state == STATE_UPLOADED]
        if len(completed) <= self.history_limit:
            return ops
        keep = {op.op_id for op in sorted(completed, key=lambda op: op.completed_at or 0, reverse=True)[: self.history_limit]}
        # Keep receipts for archives still on disk so sync does not recreate
        # intentionally pruned remote backups when history ages out.
        return [op for op in ops if op.state != STATE_UPLOADED or op.op_id in keep or Path(op.archive).is_file()]

    def enqueue(self, info: ArchiveInfo) -> RemoteOp | None:
        """Queue one finalized archive. Returns None when the backlog is full."""
        backup_id = info.backup_id
        if not backup_id:
            self.log.warn("backup has no id; it cannot be uploaded", archive=info.path.name)
            return None

        def change(ops: list[RemoteOp]) -> RemoteOp | None:
            for op in ops:
                same_content = op.sha256 == info.sha256 and op.size == info.size
                if op.backup_id == backup_id and not same_content:
                    raise RemoteError(f"backup {backup_id} already belongs to different local bytes")
                if op.backup_id == backup_id or same_content:
                    return op
            backlog = [op for op in ops if op.active]
            if len(backlog) >= self.max_backlog:
                return None
            op = RemoteOp(
                op_id=uuid.uuid4().hex,
                backup_id=backup_id,
                archive=str(info.path),
                reason=info.reason,
                sha256=info.sha256,
                size=info.size,
                created_at=self.clock(),
                archive_created_at=info.created_at,
                next_attempt_at=self.clock(),
                build=info.build,
                mod_ids=tuple(info.mod_ids),
            )
            ops.append(op)
            return op

        try:
            op = self._mutate(change)
        except (ConanError, OSError) as error:
            self.log.error("cannot queue the remote upload", reason=str(error))
            return None
        if op is None:
            self.log.error(
                "remote upload backlog is full; the backup stays local",
                backlog=self.max_backlog,
                archive=info.path.name,
                hint="run `conand backups remote sync` or raise BACKUP_REMOTE_MAX_BACKLOG",
            )
            return None
        self.log.info("remote upload queued", backup=backup_id, archive=info.path.name, reason=info.reason)
        return op

    def claim_due(self, now: float, *, prepared_only: bool = False) -> RemoteOp | None:
        """Claim a due job while the caller owns the transfer lock.

        A running job seen under that lock has lost its previous owner.
        """
        with self._locked():
            ops = self._read_ops()
            due = [
                op for op in ops
                if (op.state == STATE_RUNNING or (op.state == STATE_PENDING and op.next_attempt_at <= now))
                and (not prepared_only or op.prepared is not None)
            ]
            if not due:
                return None
            op = min(due, key=lambda item: (item.created_at, item.op_id))
            if op.state == STATE_RUNNING:
                self.log.warn("recovering an interrupted remote upload", backup=op.backup_id)
            op.state = STATE_RUNNING
            op.attempts += 1
            self._write(ops)
            return op

    def mark_prepared(self, op_id: str, manifest: RemoteManifest, destination: str) -> None:
        def change(ops: list[RemoteOp]) -> None:
            for op in ops:
                if op.op_id == op_id and op.state == STATE_RUNNING and op.prepared is None:
                    op.prepared = manifest
                    op.destination = destination
                    return
            raise RemoteError("could not freeze the upload record before writing to remote storage")

        self._mutate(change)

    def mark_uploaded(self, op_id: str, *, key: str, sha256: str, size: int, encryption: str | None) -> None:
        def change(ops: list[RemoteOp]) -> None:
            for op in ops:
                if op.op_id == op_id and op.state == STATE_RUNNING:
                    op.state = STATE_UPLOADED
                    op.stored_key = key
                    op.stored_sha256 = sha256
                    op.stored_size = size
                    op.encryption = encryption
                    op.completed_at = self.clock()
                    op.last_error = ""
                    op.prepared = None
                    op.destination = ""
                    return
            raise RemoteError("could not mark the active upload complete")

        self._mutate(change)

    def mark_failed(self, op_id: str, message: str, *, retry_in: float | None = None) -> RemoteOp | None:
        def change(ops: list[RemoteOp]) -> RemoteOp | None:
            for op in ops:
                if op.op_id == op_id and op.state == STATE_RUNNING:
                    op.last_error = message[:400]
                    if retry_in is None:
                        op.state = STATE_FAILED
                    else:
                        op.state = STATE_PENDING
                        op.next_attempt_at = self.clock() + retry_in
                    return op
            return None

        return self._mutate(change)

    def retry_failed(self) -> int:
        """Make every failed operation due again (operator `remote sync`)."""

        def change(ops: list[RemoteOp]) -> int:
            count = 0
            for op in ops:
                if op.state == STATE_FAILED:
                    op.state = STATE_PENDING
                    op.attempts = 0
                    op.next_attempt_at = self.clock()
                    count += 1
            return count

        return self._mutate(change)

    # ---- reporting ------------------------------------------------------
    def stats(self, now: float | None = None) -> dict[str, Any]:
        now = self.clock() if now is None else now
        failure = ""
        try:
            ops = self._read_ops()
        except RemoteError as error:
            ops = []
            failure = error.message
        pending = [op for op in ops if op.state == STATE_PENDING]
        running = [op for op in ops if op.state == STATE_RUNNING]
        failed = [op for op in ops if op.state == STATE_FAILED]
        uploaded = [op for op in ops if op.state == STATE_UPLOADED]
        oldest = min((op.created_at for op in pending + running), default=None)
        last = max((op.completed_at or 0 for op in uploaded), default=None)
        return {
            "pending": len(pending),
            "running": len(running),
            "failed": len(failed),
            "uploaded": len(uploaded),
            "depth": len(pending) + len(running),
            "oldest_pending_age": round(now - oldest, 1) if oldest is not None else None,
            "last_success_at": last,
            "journal_ok": not failure,
            "last_error": failed[-1].last_error if failed else failure,
        }

    def protected_paths(self, *, strict: bool = False) -> set[Path]:
        ops = self._read_ops() if strict else self.load(quarantine=False)
        return {Path(op.archive) for op in ops if op.active}


def retry_delay(attempts: int, *, rng: Callable[[], float] = random.random) -> float:
    """Exponential backoff with jitter, bounded by RETRY_MAX."""
    base = min(RETRY_MAX, RETRY_BASE * (2 ** min(MAX_ATTEMPTS, max(0, attempts - 1))))
    return round(min(RETRY_MAX, base * (0.5 + rng())), 2)


class RemoteUploader:
    """One worker thread that drains the queue. Failures never stop the game."""

    def __init__(
        self,
        settings: RemoteSettings,
        paths: Paths,
        log: Logger,
        queue: RemoteQueue,
        store: S3Store,
        cipher: AgeCipher | None = None,
        *,
        poll: float = 5.0,
        clock: Callable[[], float] = time.time,
        rng: Callable[[], float] = random.random,
        on_status: Callable[[dict[str, Any]], None] | None = None,
        on_event: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.settings = settings
        self.paths = paths
        self.log = log
        self.queue = queue
        self.store = store
        self.cipher = cipher
        self.poll = poll
        self.clock = clock
        self.rng = rng
        self.on_status = on_status
        self.on_event = on_event or (lambda kind, title, message: None)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_disk_warning = 0.0
        self._last_status = 0.0
        self._checked_staging = False

    # ---- lifecycle ------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._checked_staging = False
        self._thread = threading.Thread(target=self._run, name="remote-uploader", daemon=True)
        self._thread.start()
        self.log.info(
            "remote uploader started",
            endpoint=self.settings.endpoint_host,
            bucket=self.settings.bucket,
            prefix=self.settings.prefix,
            encryption="age" if self.cipher and self.cipher.enabled else "none",
        )
        self._publish_status()

    def stop(self, drain: float = 20.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is None:
            return
        thread.join(drain)
        if thread.is_alive():
            self.log.warn(
                "remote uploader is still busy at shutdown; the operation stays queued",
                drain_seconds=int(drain),
            )
        else:
            self.log.info("remote uploader stopped")
            self._thread = None
        self._publish_status()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                worked = self.tick()
            except Exception as error:  # pragma: no cover - the worker must never die
                self.log.error("remote uploader tick failed", reason=repr(error))
                worked = False
            self._publish_status()
            if worked:
                continue
            self._stop.wait(self.poll)

    # ---- one unit of work ----------------------------------------------
    def tick(self, now: float | None = None) -> bool:
        now = self.clock() if now is None else now
        if not self.settings.configured:
            return False
        low_space = False
        if self.settings.min_free_gb:
            available = free_gb(self.paths.backups)
            low_space = available < self.settings.min_free_gb
            if low_space and now - self._last_disk_warning > 900:
                self._last_disk_warning = now
                self.log.error(
                    "new remote uploads paused: the backups volume is below BACKUP_REMOTE_MIN_FREE_GB",
                    free_gib=round(available, 2),
                    required=self.settings.min_free_gb,
                    hint="free space or move /backups; prepared uploads can still finish",
                )
                self.on_event(
                    "resource",
                    "New remote uploads paused",
                    "The backups volume is below BACKUP_REMOTE_MIN_FREE_GB; new uploads stay queued.",
                )
        # Once the transfer lock is held, only this worker can claim a
        # due job or recover one left running by an exited process.
        try:
            with file_lock(self.queue.transfer_lock, timeout=TRANSFER_TIMEOUT):
                try:
                    if not self._checked_staging:
                        self._cleanup_completed()
                        self._checked_staging = True
                    op = self.queue.claim_due(now, prepared_only=low_space)
                except (ConanError, OSError) as error:
                    self.log.error("could not claim an upload", reason=str(error))
                    return False
                if op is None:
                    return False
                try:
                    self._upload(op)
                except (EncryptionError, TimeoutError, RemoteError) as error:
                    self._fail(op, error, retry=True)
                except Exception as error:
                    self._fail(op, error, retry=False)
        except TimeoutError:
            self.log.debug("another process owns the remote transfer lock")
            return False
        return True

    def drain(self, *, limit: int = 100) -> int:
        """Process due work immediately (used by `conand backups remote sync`)."""
        processed = 0
        for _ in range(max(1, limit)):
            if not self.tick():
                break
            processed += 1
        return processed

    def recover_local(self, backups: BackupManager) -> int:
        """Requeue verified, eligible local archives missed by the enqueue path."""
        count = 0
        with file_lock(self.paths.locks_dir / "backup.lock", timeout=LOCK_TIMEOUT):
            known = {(Path(op.archive), op.sha256) for op in self.queue._read_ops()}
            for archive in backups.archives():
                match = ARCHIVE_RE.fullmatch(archive.name)
                if match is None or archive.is_symlink():
                    continue
                reason = match["reason"]
                if not self.settings.queues(reason):
                    original, _, suffix = reason.rpartition("-")
                    if not suffix.isdecimal() or not self.settings.queues(original):
                        continue
                    reason = original
                sidecar = archive.with_suffix(archive.suffix + ".sha256")
                if not sidecar.is_file() or sidecar.is_symlink():
                    continue
                try:
                    with sidecar.open("rb") as handle:
                        digest, *_ = handle.read(128).decode("ascii").split()
                    if (archive, digest) in known:
                        continue
                    info = backups.verify(archive)
                except (ConanError, OSError, ValueError, TypeError, tarfile.TarError) as error:
                    self.log.warn("cannot recover a missed offsite upload", archive=archive.name, reason=str(error))
                    continue
                info.reason = reason
                if self.queue.enqueue(info) is None:
                    break
                known.add((archive, digest))
                count += 1
        return count

    def _work_file(self, op: RemoteOp) -> Path:
        return self.paths.remote_work / f"upload-{op.op_id}.age"

    def _local_source(self, op: RemoteOp) -> Path:
        archive = Path(op.archive)
        if not archive.is_file():
            raise _PermanentFailure(f"the local archive for {op.backup_id} is missing")
        if archive.stat().st_size != op.size or sha256_file(archive) != op.sha256:
            raise _PermanentFailure(f"{archive.name} changed after it was queued")
        return archive

    def _prepare(self, op: RemoteOp, destination: str) -> tuple[RemoteManifest, Path]:
        archive = self._local_source(op)
        upload_path = archive
        stored_sha = op.sha256
        encryption = None
        archive_name = archive.name
        if self.cipher is not None and self.cipher.enabled:
            upload_path = self._work_file(op)
            work = upload_path.parent
            work.mkdir(mode=0o700, exist_ok=True)
            if not stat.S_ISDIR(work.lstat().st_mode):
                raise _PermanentFailure("offsite staging must be a directory on the backup volume")
            work.chmod(0o700)
            # Without a prepared journal entry no remote write could have
            # started. Discard any incomplete or unjournaled encryption.
            upload_path.unlink(missing_ok=True)
            self.cipher.encrypt(archive, upload_path)
            with upload_path.open("rb") as handle:
                os.fsync(handle.fileno())
            _sync_directory(work)
            _sync_directory(work.parent)
            stored_sha = sha256_file(upload_path)
            recipient = self.cipher.info().recipient
            encryption = {
                "scheme": "age-x25519",
                "recipient": recipient,
                "fingerprint": recipient_fingerprint(recipient),
            }
            archive_name = f"{op.backup_id}-{archive.name}.age"
        if op.build is not None or op.mod_ids:
            build, mod_ids = op.build, op.mod_ids
        else:
            build, mod_ids = _archive_facts(archive)
        manifest = RemoteManifest(
            backup_id=op.backup_id,
            created_at=op.archive_created_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(op.created_at)),
            reason=op.reason,
            archive_name=archive_name,
            archive_sha256=op.sha256,
            archive_size=op.size,
            stored_sha256=stored_sha,
            stored_size=upload_path.stat().st_size,
            encryption=encryption,
            build=build,
            mod_ids=mod_ids,
        )
        self.queue.mark_prepared(op.op_id, manifest, destination)
        return manifest, upload_path

    def _confirm_commit(self, op: RemoteOp, manifest: RemoteManifest) -> None:
        archive = Path(op.archive)
        expected_name = f"{op.backup_id}-{archive.name}.age" if manifest.encrypted else archive.name
        if (
            manifest.backup_id != op.backup_id
            or manifest.archive_name != expected_name
            or manifest.archive_sha256 != op.sha256
            or manifest.archive_size != op.size
            or (op.prepared is not None and manifest != op.prepared)
        ):
            raise _PermanentFailure("the remote completion manifest conflicts with the queued backup")
        if self.cipher and self.cipher.enabled and not manifest.encrypted:
            raise _PermanentFailure("an existing plaintext completion manifest conflicts with encryption policy")

    def _upload(self, op: RemoteOp) -> None:
        config = self.store.settings
        destination = hashlib.sha256(json.dumps([config.endpoint, config.bucket, config.prefix]).encode()).hexdigest()
        manifest = op.prepared
        if manifest is not None:
            if op.destination != destination:
                raise _PermanentFailure("remote destination changed; restore the upload's original configuration to retry")
            self._confirm_commit(op, manifest)
        committed = self.store.read_manifest(op.backup_id, required=False)
        if committed is not None:
            self._confirm_commit(op, committed)
            manifest = committed
            if self.store.verify_manifest(manifest)["checksum"] != "metadata":
                raise RemoteError("the completed archive has no remote checksum; refusing to acknowledge the upload")
        else:
            upload_path = None
            if manifest is None:
                manifest, upload_path = self._prepare(op, destination)
            key = self.store.key(manifest.backup_id, manifest.archive_name)
            if upload_path is None:
                remote = self.store.head(key)
                check, detail = archive_check(manifest, remote)
                if remote is not None and check != "metadata":
                    raise _PermanentFailure(f"{detail}; refusing to overwrite it")
                if remote is None:
                    if manifest.encrypted:
                        upload_path = self._work_file(op)
                        if (
                            not stat.S_ISDIR(upload_path.parent.lstat().st_mode)
                            or not upload_path.is_file()
                            or upload_path.is_symlink()
                            or upload_path.stat().st_size != manifest.stored_size
                            or sha256_file(upload_path) != manifest.stored_sha256
                        ):
                            raise _PermanentFailure("prepared ciphertext is missing or damaged; preserve the journal and stage")
                    else:
                        upload_path = self._local_source(op)
            if upload_path is not None:
                self.store.put_file(key, upload_path, sha256=manifest.stored_sha256, backup_id=op.backup_id)
            self.store.put_manifest(manifest)

        key = self.store.key(manifest.backup_id, manifest.archive_name)
        self.queue.mark_uploaded(
            op.op_id, key=key, sha256=manifest.stored_sha256, size=manifest.stored_size,
            encryption="age-x25519" if manifest.encrypted else None,
        )
        if manifest.encrypted:
            self._remove_ciphertext(op)
        self.log.info(
            "remote backup complete", backup=op.backup_id, key=key, bytes=manifest.stored_size,
            encrypted=manifest.encrypted,
        )
        self.on_event("remote", "Offsite backup uploaded", f"Backup {op.backup_id} is verified in remote storage.")

    def _remove_ciphertext(self, op: RemoteOp) -> None:
        with contextlib.suppress(OSError):
            target = self._work_file(op)
            if stat.S_ISDIR(target.parent.lstat().st_mode):
                target.unlink(missing_ok=True)

    def _cleanup_completed(self) -> None:
        if not self.paths.remote_work.is_dir():
            return
        for op in self.queue._read_ops():
            if op.state == STATE_UPLOADED and op.encryption is not None:
                self._remove_ciphertext(op)

    def _fail(self, op: RemoteOp, error: Exception, *, retry: bool) -> None:
        message = getattr(error, "message", None) or str(error)
        hint = getattr(error, "hint", None) or ""
        retrying = bool(retry and op.attempts < MAX_ATTEMPTS)
        delay = retry_delay(op.attempts, rng=self.rng) if retrying else 0.0
        try:
            if self.queue.mark_failed(op.op_id, message, retry_in=delay if retrying else None) is None:
                return
        except (ConanError, OSError) as record_error:
            # A later transfer owner recovers the durable running operation.
            self.log.error(
                "could not record the upload failure in the journal",
                backup=op.backup_id,
                reason=str(record_error),
                hint="the operation is reconciled at the next start",
            )
            return
        if retrying:
            self.log.warn(
                "remote upload failed; retrying",
                backup=op.backup_id,
                attempt=op.attempts,
                retry_seconds=delay,
                reason=message,
                hint=hint,
            )
            self.on_event("remote", "Offsite upload failed", f"{message} Retrying automatically.")
            return
        self.log.error(
            "remote upload failed permanently",
            backup=op.backup_id,
            attempts=op.attempts,
            reason=message,
            hint=hint or "run `conand backups remote sync` after fixing the cause",
        )
        self.on_event(
            "remote",
            "Offsite upload failed",
            f"Backup {op.backup_id}: {message} It stays queued until `conand backups remote sync`.",
        )

    def enqueue(self, info: ArchiveInfo) -> RemoteOp | None:
        if not self.settings.queues(info.reason):
            return None
        return self.queue.enqueue(info)

    # ---- reporting ------------------------------------------------------
    def _publish_status(self) -> None:
        if self.on_status is None:
            return
        now = self.clock()
        if now - self._last_status < 2.0:
            return
        self._last_status = now
        stats = self.queue.stats(now)
        stats.update(
            {
                "enabled": self.settings.enabled,
                "bucket": self.settings.bucket,
                "prefix": self.settings.prefix,
                "endpoint": self.settings.endpoint_host,
                "encryption": bool(self.cipher and self.cipher.enabled),
                "retention": self.settings.retention,
            }
        )
        self.on_status(stats)

    def status(self) -> dict[str, Any]:
        stats = self.queue.stats(self.clock())
        stats.update(
            {
                "enabled": self.settings.enabled,
                "configured": self.settings.configured,
                "endpoint": self.settings.endpoint_host,
                "bucket": self.settings.bucket,
                "prefix": self.settings.prefix,
                "encryption": bool(self.cipher and self.cipher.enabled),
                "retention": self.settings.retention,
                "queue_reasons": list(self.settings.queue_reasons),
                "max_backlog": self.settings.max_backlog,
            }
        )
        return stats


def _archive_facts(archive: Path) -> tuple[str | None, tuple[int, ...]]:
    """Read build and mod ids from the archive manifest without extracting it."""
    try:
        with tarfile.open(archive, "r:gz") as tar:
            handle = tar.extractfile(MANIFEST_NAME)
            if handle is None:
                return None, ()
            payload = json.loads(handle.read(64 * 1024).decode("utf-8"))
            build = payload.get("build")
            mods = tuple(int(item) for item in payload.get("mod_ids") or [])
            return (str(build) if build else None), mods
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError):
        return None, ()
