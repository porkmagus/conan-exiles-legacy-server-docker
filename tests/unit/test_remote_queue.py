"""The durable upload queue and the bounded worker that drains it."""

from __future__ import annotations

import hashlib
import time
from pathlib import Path

import pytest
from fake_s3 import FakeS3Client

from cond.backup import ArchiveInfo
from cond.encryption import AgeCipher
from cond.envcfg import EncryptionSettings, RemoteSettings
from cond.remote import MANIFEST_NAME, S3Store
from cond.remotequeue import (
    MAX_ATTEMPTS,
    STATE_FAILED,
    STATE_PENDING,
    STATE_UPLOADED,
    RemoteOp,
    RemoteQueue,
    RemoteUploader,
    retry_delay,
)


def remote_settings(**overrides) -> RemoteSettings:
    base: dict[str, object] = {
        "enabled": True,
        "endpoint": "https://s3.example.test",
        "bucket": "backup-bucket",
        "prefix": "servers/alpha",
        "max_backlog": 3,
        "min_free_gb": 0.0,
    }
    base.update(overrides)
    return RemoteSettings(**base)  # type: ignore[arg-type]


def op_for(path: Path, *, reason: str = "scheduled", serial: int = 1, build: str | None = "100", mod_ids: tuple[int, ...] = ()) -> ArchiveInfo:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return ArchiveInfo(
        path=path,
        reason=reason,
        created_at="2026-01-01T12:00:00Z",
        size=path.stat().st_size,
        sha256=digest,
        build=build,
        files=1,
        mod_ids=mod_ids,
        backup_id=f"20260101T1200{serial:02d}Z-{digest[:8]}",
    )


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    path = tmp_path / "conanexiles-20260101T120000Z-scheduled.tar.gz"
    path.write_bytes(b"archive-bytes" * 10)
    return path


@pytest.fixture
def queue(paths, log) -> RemoteQueue:
    return RemoteQueue(paths.remote_queue, log, max_backlog=3)


def test_enqueue_is_durable_and_deduplicated(paths, queue, archive, log):
    info = op_for(archive)
    first = queue.enqueue(info)
    assert first is not None and first.state == STATE_PENDING
    assert queue.enqueue(info).op_id == first.op_id

    reloaded = RemoteQueue(paths.remote_queue, log, max_backlog=3)
    ops = reloaded.load()
    assert len(ops) == 1
    assert ops[0].backup_id == info.backup_id
    assert reloaded.protected_paths() == {archive}


def test_backlog_limit_is_visible_and_refuses_new_work(paths, queue, tmp_path):
    for index in range(3):
        path = tmp_path / f"a{index}.tar.gz"
        path.write_bytes(f"payload-{index}".encode())
        assert queue.enqueue(op_for(path, serial=index + 1)) is not None
    overflow = tmp_path / "overflow.tar.gz"
    overflow.write_bytes(b"overflow")
    assert queue.enqueue(op_for(overflow, serial=9)) is None
    assert queue.stats()["depth"] == 3


def test_running_operations_are_recovered_not_lost(queue, archive):
    op = queue.enqueue(op_for(archive))
    with remotequeue_module.file_lock(queue.transfer_lock):
        assert queue.claim_due(time.time()).op_id == op.op_id
    assert queue.stats()["running"] == 1
    with remotequeue_module.file_lock(queue.transfer_lock):
        recovered = queue.claim_due(time.time())
    assert recovered.op_id == op.op_id
    assert recovered.state == STATE_RUNNING
    assert recovered.attempts == 2


def test_failed_operations_need_an_explicit_retry(queue, archive):
    op = queue.enqueue(op_for(archive))
    with remotequeue_module.file_lock(queue.transfer_lock):
        assert queue.claim_due(time.time()).op_id == op.op_id
        queue.mark_failed(op.op_id, "network down")
    stats = queue.stats()
    assert stats["failed"] == 1 and stats["last_error"] == "network down"

    assert queue.retry_failed() == 1
    retried = queue.load()[0]
    assert retried.state == STATE_PENDING
    assert retried.attempts == 0


def test_backoff_is_bounded_and_jittered():
    assert retry_delay(1, rng=lambda: 0.5) == 5.0
    assert retry_delay(2, rng=lambda: 0.5) == 10.0
    assert retry_delay(50, rng=lambda: 0.5) == 900.0
    assert retry_delay(3, rng=lambda: 0.0) != retry_delay(3, rng=lambda: 0.9)


def test_history_is_trimmed(paths, log, tmp_path):
    queue = RemoteQueue(paths.remote_queue, log, history_limit=2)
    for index in range(4):
        path = tmp_path / f"a{index}.tar.gz"
        path.write_bytes(f"payload-{index}".encode())
        op = queue.enqueue(op_for(path, serial=index + 1))
        with remotequeue_module.file_lock(queue.transfer_lock):
            assert queue.claim_due(time.time()).op_id == op.op_id
            queue.mark_uploaded(op.op_id, key="k", sha256="0" * 64, size=1, encryption=None)
        path.unlink()
    assert len([op for op in queue.load() if op.state == STATE_UPLOADED]) == 2


def test_corrupt_journal_is_quarantined_not_trusted(paths, log):
    paths.remote_queue.parent.mkdir(parents=True, exist_ok=True)
    paths.remote_queue.write_text("{not json", encoding="utf-8")
    queue = RemoteQueue(paths.remote_queue, log)
    assert queue.load(quarantine=True) == []
    assert list(paths.state_dir.glob("remote-queue.json.corrupt-*"))


def test_stats_report_the_oldest_pending_age(queue, archive):
    queue.enqueue(op_for(archive))
    stats = queue.stats(time.time() + 120)
    assert stats["pending"] == 1
    assert stats["oldest_pending_age"] >= 120


# --------------------------------------------------------------------------
# worker
# --------------------------------------------------------------------------
def build_uploader(paths, log, queue, client, **overrides):
    settings = remote_settings(**overrides)
    store = S3Store(settings, log, client=client)
    events: list[tuple[str, str, str]] = []
    statuses: list[dict] = []
    uploader = RemoteUploader(
        settings,
        paths,
        log,
        queue,
        store,
        on_status=statuses.append,
        on_event=lambda kind, title, message: events.append((kind, title, message)),
        poll=0.01,
    )
    return uploader, events, statuses


def test_worker_uploads_archive_then_manifest(paths, log, queue, archive):
    client = FakeS3Client()
    uploader, events, _statuses = build_uploader(paths, log, queue, client)
    op = queue.enqueue(op_for(archive))
    assert uploader.tick() is True

    stored = queue.load()[0]
    assert stored.state == STATE_UPLOADED
    assert stored.stored_key == f"servers/alpha/{op.backup_id}/{archive.name}"
    keys = client.keys()
    assert keys[-1].endswith(MANIFEST_NAME)
    assert client.data(keys[-2]) == archive.read_bytes()
    assert events[-1][:2] == ("remote", "Offsite backup uploaded")


def test_worker_retries_transient_failures_with_backoff(paths, log, queue, archive):
    client = FakeS3Client()
    client.failures = [("put_object", "SlowDown")]
    uploader, events, _ = build_uploader(paths, log, queue, client)
    queue.enqueue(op_for(archive))
    assert uploader.tick(time.time()) is True
    op = queue.load()[0]
    assert op.state == STATE_PENDING
    assert op.attempts == 1
    assert op.next_attempt_at > time.time()
    assert "Retrying" in events[-1][2]


def test_worker_stops_retrying_after_max_attempts(paths, log, queue, archive):
    client = FakeS3Client()
    client.failures = [("put_object", "SlowDown")] * (MAX_ATTEMPTS + 1)
    uploader, _events, _ = build_uploader(paths, log, queue, client)
    queue.enqueue(op_for(archive))
    for _ in range(MAX_ATTEMPTS):
        uploader.tick(time.time() + 10_000)
    final = queue.load()[0]
    assert final.state == STATE_FAILED
    assert "permanently" in log.stream.getvalue()


def test_worker_never_uploads_a_changed_local_archive(paths, log, queue, archive):
    client = FakeS3Client()
    uploader, _events, _ = build_uploader(paths, log, queue, client)
    queue.enqueue(op_for(archive))
    archive.write_bytes(b"tampered")
    assert uploader.tick() is True
    op = queue.load()[0]
    assert op.state == STATE_FAILED
    assert client.keys() == []


def test_worker_pauses_under_disk_pressure_without_dropping_the_op(paths, log, queue, archive):
    client = FakeS3Client()
    uploader, events, _ = build_uploader(paths, log, queue, client, min_free_gb=10**9)
    queue.enqueue(op_for(archive))
    assert uploader.tick() is False
    assert queue.load()[0].state == STATE_PENDING
    assert "paused" in log.stream.getvalue()
    assert events and events[-1][0] == "resource"


def test_encryption_fails_closed_when_age_is_missing(paths, log, queue, archive):
    client = FakeS3Client()
    settings = remote_settings()
    store = S3Store(settings, log, client=client)
    cipher = AgeCipher(EncryptionSettings(enabled=True, recipient="age1" + "q" * 58), log, binary="/nonexistent/age")
    uploader = RemoteUploader(settings, paths, log, queue, store, cipher=cipher, poll=0.01)
    queue.enqueue(op_for(archive))
    uploader.tick()
    op = queue.load()[0]
    assert op.state == STATE_PENDING  # retried, not uploaded in plaintext
    assert client.keys() == []
    assert "age binary" in log.stream.getvalue()
    assert not paths.remote_work.exists() or not any(paths.remote_work.iterdir())


def test_worker_only_queues_configured_reasons(paths, log, archive):
    queue = RemoteQueue(paths.remote_queue, log)
    client = FakeS3Client()
    uploader, _events, _ = build_uploader(paths, log, queue, client)
    assert uploader.enqueue(op_for(archive, reason="pre-restore")) is None
    assert uploader.enqueue(op_for(archive, reason="scheduled")) is not None


def test_start_stop_drains_the_queue(paths, log, queue, archive):
    client = FakeS3Client()
    uploader, _events, _ = build_uploader(paths, log, queue, client)
    queue.enqueue(op_for(archive))
    uploader.start()
    deadline = time.time() + 5
    while time.time() < deadline and queue.load()[0].state != STATE_UPLOADED:
        time.sleep(0.01)
    uploader.stop(drain=2)
    assert queue.load()[0].state == STATE_UPLOADED
    assert log.stream.getvalue().count("remote uploader stopped") == 1


def test_status_reports_queue_and_configuration(paths, log, queue, archive):
    client = FakeS3Client()
    uploader, _events, _ = build_uploader(paths, log, queue, client)
    queue.enqueue(op_for(archive))
    status = uploader.status()
    assert status["pending"] == 1
    assert status["bucket"] == "backup-bucket"
    assert status["prefix"] == "servers/alpha"
    assert status["queue_reasons"] == ["scheduled", "manual", "pre-update"]


def test_remote_op_round_trip():
    op = RemoteOp(
        op_id="a" * 32,
        backup_id="20260101T120000Z-0123abcd",
        archive="/backups/a.tar.gz",
        reason="manual",
        sha256="b" * 64,
        size=10,
        created_at=1.0,
    )
    assert RemoteOp.from_dict(op.as_dict()) == op


def test_queue_journal_is_private(paths, queue, archive):
    queue.enqueue(op_for(archive))
    assert paths.remote_queue.stat().st_mode & 0o077 == 0


def test_queue_reports_an_unreadable_journal_instead_of_crashing(paths, log, archive):
    queue = RemoteQueue(paths.remote_queue, log)
    paths.remote_queue.write_text("{broken", encoding="utf-8")
    assert queue.enqueue(op_for(archive)) is None
    assert "cannot queue" in log.stream.getvalue()
    assert not any(op.state == STATE_UPLOADED for op in queue.load())


# --------------------------------------------------------------------------
# Agent D: failure paths must never strand an operation in "running"
# --------------------------------------------------------------------------
import errno  # noqa: E402
import io as io_module  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import tarfile  # noqa: E402
import threading  # noqa: E402

from cond import remotequeue as remotequeue_module  # noqa: E402
from cond.remotequeue import STATE_RUNNING  # noqa: E402


def real_archive(tmp_path: Path, build: str = "42", mod_ids: tuple[int, ...] = (7,)) -> Path:
    """A tiny but genuine conand archive whose manifest carries build/mod ids."""
    path = tmp_path / "conanexiles-20260101T120000Z-scheduled.tar.gz"
    manifest = {"schema": 1, "build": build, "mod_ids": list(mod_ids),
                "files": [{"path": "Saved/game.db", "sha256": hashlib.sha256(b"db").hexdigest(), "size": 2}]}
    with tarfile.open(path, "w:gz") as tar:
        entry = tarfile.TarInfo("Saved/game.db")
        entry.size = 2
        tar.addfile(entry, io_module.BytesIO(b"db"))
        blob = json.dumps(manifest).encode()
        entry = tarfile.TarInfo("manifest.json")
        entry.size = len(blob)
        tar.addfile(entry, io_module.BytesIO(blob))
    return path

def test_completion_journal_timeout_never_leaves_an_operation_running(paths, log, queue, archive, monkeypatch):
    client = FakeS3Client()
    uploader, _events, _statuses = build_uploader(paths, log, queue, client)
    queue.enqueue(op_for(archive))

    def boom(self, op_id, **kwargs):
        raise TimeoutError("the queue journal lock timed out")

    monkeypatch.setattr(RemoteQueue, "mark_uploaded", boom)
    uploader.tick()  # must not raise
    state = queue.load()[0].state
    assert state == STATE_PENDING, "a transient journal timeout must queue the op again, not fail it permanently"

def test_enqueue_survives_journal_io_errors(paths, log, queue, archive, monkeypatch):
    def full(_fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    assert queue.enqueue(op_for(archive)) is None
    assert "cannot queue" in log.stream.getvalue()
    assert not [entry for entry in paths.state_dir.iterdir() if entry.name.endswith(".tmp")]

def test_recording_a_failure_is_best_effort(paths, log, queue, archive, monkeypatch):
    client = FakeS3Client()
    client.failures = [("put_object", "SlowDown")]
    uploader, _events, _statuses = build_uploader(paths, log, queue, client)
    queue.enqueue(op_for(archive))

    def boom(self, op_id, message, **kwargs):
        raise OSError("journal unwritable")

    monkeypatch.setattr(RemoteQueue, "mark_failed", boom)
    uploader.tick()  # must not raise; the journal may simply be unwritable

def test_view_methods_do_not_write_on_a_corrupt_journal(paths, log, archive):
    paths.remote_queue.parent.mkdir(parents=True, exist_ok=True)
    paths.remote_queue.write_text("{broken", encoding="utf-8")
    queue = RemoteQueue(paths.remote_queue, log)
    assert queue.stats()["depth"] == 0
    assert queue.stats()["journal_ok"] is False
    assert "unreadable" in queue.stats()["last_error"]
    assert queue.protected_paths() == set()
    assert paths.remote_queue.read_text(encoding="utf-8") == "{broken"

def test_upload_uses_recorded_facts_without_reopening_the_archive(paths, log, queue, tmp_path, monkeypatch):
    archive = real_archive(tmp_path, build="42", mod_ids=(7,))
    client = FakeS3Client()
    uploader, _events, _statuses = build_uploader(paths, log, queue, client)
    queue.enqueue(op_for(archive, build="42", mod_ids=(7,)))

    def boom(_archive):
        raise AssertionError("the archive must not be reopened when the facts are recorded")

    monkeypatch.setattr(remotequeue_module, "_archive_facts", boom)
    assert uploader.tick() is True
    stored = queue.load()[0]
    assert stored.state == STATE_UPLOADED
    manifest = S3Store(remote_settings(), log, client=client).read_manifest(stored.backup_id)
    assert manifest is not None
    assert manifest.build == "42" and manifest.mod_ids == (7,)

def test_legacy_operations_fall_back_to_reading_the_archive(paths, log, queue, tmp_path):
    archive = real_archive(tmp_path, build="42", mod_ids=(7,))
    client = FakeS3Client()
    uploader, _events, _statuses = build_uploader(paths, log, queue, client)
    queue.enqueue(op_for(archive, build=None, mod_ids=()))
    assert uploader.tick() is True
    stored = queue.load()[0]
    assert stored.state == STATE_UPLOADED
    manifest = S3Store(remote_settings(), log, client=client).read_manifest(stored.backup_id)
    assert manifest is not None
    assert manifest.build == "42" and manifest.mod_ids == (7,)

def test_multipart_abort_releases_remote_state_and_the_queue_recovers(paths, log, queue, tmp_path):
    big = tmp_path / "big.tar.gz"
    big.write_bytes(b"a" * 5000)
    client = FakeS3Client()
    settings = remote_settings()
    store = S3Store(settings, log, client=client, part_size=1024)
    uploader = RemoteUploader(settings, paths, log, queue, store, poll=0.01)
    queue.enqueue(op_for(big))
    client.failures = [("upload_part", "SlowDown")]
    assert uploader.tick() is True
    op = queue.load()[0]
    assert op.state == STATE_PENDING
    assert op.next_attempt_at > time.time()
    assert client.aborted and client.uploads == {}
    assert uploader.tick(time.time() + 10_000) is True
    assert queue.load()[0].state == STATE_UPLOADED

def test_shutdown_during_a_transfer_keeps_the_operation_queued(paths, log, queue, archive):
    started = threading.Event()
    release = threading.Event()

    class BlockingS3(FakeS3Client):
        def put_object(self, **kwargs):
            started.set()
            assert release.wait(20)
            return super().put_object(**kwargs)

    uploader, _events, _statuses = build_uploader(paths, log, queue, BlockingS3())
    queue.enqueue(op_for(archive))
    uploader.start()
    assert started.wait(10)
    uploader.stop(drain=0.2)
    assert "still busy" in log.stream.getvalue()
    assert queue.load()[0].state in (STATE_RUNNING, STATE_UPLOADED)
    release.set()
    deadline = time.time() + 20
    while time.time() < deadline and queue.load()[0].state != STATE_UPLOADED:
        time.sleep(0.01)
    assert queue.load()[0].state == STATE_UPLOADED

def test_a_killed_transfer_completes_after_restart(paths, log, queue, archive):
    client = FakeS3Client()
    _uploader, _events, _statuses = build_uploader(paths, log, queue, client)
    op = queue.enqueue(op_for(archive))
    with remotequeue_module.file_lock(queue.transfer_lock):
        assert queue.claim_due(time.time()).op_id == op.op_id
    # Only the durable state survived the previous owner.
    restarted, _events2, _statuses2 = build_uploader(paths, log, queue, client)
    assert restarted.tick() is True
    assert queue.load()[0].state == STATE_UPLOADED


@pytest.fixture
def upload_cipher(tmp_path, log):
    import shutil
    import subprocess

    if shutil.which("age") is None or shutil.which("age-keygen") is None:
        pytest.skip("age and age-keygen are required")
    identity = tmp_path / "test.age-key"
    subprocess.run(["age-keygen", "-o", str(identity)], check=True, capture_output=True)
    recipient = subprocess.check_output(["age-keygen", "-y", str(identity)], text=True).strip()
    return AgeCipher(EncryptionSettings(enabled=True, recipient=recipient), log)


@pytest.mark.parametrize("manifest_accepted", [False, True], ids=["object-only", "lost-manifest-ack"])
def test_encrypted_partial_commit_retries_exactly_after_restart(
    paths, log, queue, archive, upload_cipher, manifest_accepted,
):
    from cond.errors import RemoteError

    class InterruptManifestStore(S3Store):
        def put_manifest(self, manifest, **kwargs):
            if manifest_accepted:
                super().put_manifest(manifest, **kwargs)
            raise RemoteError("simulated connection loss at manifest PUT")

    settings = remote_settings()
    client = FakeS3Client()
    interrupted = InterruptManifestStore(settings, log, client=client)
    op = queue.enqueue(op_for(archive))
    assert RemoteUploader(settings, paths, log, queue, interrupted, upload_cipher).tick()
    first_key = interrupted.key(op.backup_id, f"{op.backup_id}-{archive.name}.age")
    ciphertext = client.data(first_key)
    assert ciphertext != archive.read_bytes()
    assert queue.load()[0].state == STATE_PENDING

    restarted_queue = RemoteQueue(paths.remote_queue, log)
    restarted_store = S3Store(settings, log, client=client)
    restarted = RemoteUploader(settings, paths, log, restarted_queue, restarted_store, upload_cipher)
    assert restarted.tick(time.time() + 10_000)
    assert restarted_queue.load()[0].state == STATE_UPLOADED
    assert client.data(first_key) == ciphertext
    manifest = restarted_store.read_manifest(op.backup_id)
    assert manifest is not None
    assert manifest.stored_sha256 == hashlib.sha256(ciphertext).hexdigest()
    assert sorted(client.keys()) == sorted([first_key, restarted_store.manifest_key(op.backup_id)])


def test_a_worker_cannot_reclaim_a_job_completed_while_it_waited_for_the_transfer_lock(
    paths, log, queue, archive, monkeypatch,
):
    import contextlib

    client = FakeS3Client()
    competitor_queue = RemoteQueue(paths.remote_queue, log)
    competitor, _, _ = build_uploader(paths, log, competitor_queue, client)
    uploader, _, _ = build_uploader(paths, log, queue, client)
    queue.enqueue(op_for(archive))
    real_lock = remotequeue_module.file_lock
    ran = False

    @contextlib.contextmanager
    def overlapped(path, **kwargs):
        nonlocal ran
        if path.name == "remote.lock" and not ran:
            ran = True
            assert competitor.tick()
        with real_lock(path, **kwargs):
            yield

    monkeypatch.setattr(remotequeue_module, "file_lock", overlapped)
    assert uploader.tick() is False
    op = queue.load()[0]
    assert op.state == STATE_UPLOADED
    assert op.attempts == 1
    assert client.calls.count("put_object") == 2


def test_sync_rediscovers_verified_local_archives_and_remembers_surviving_receipts(
    paths, log, make_settings,
):
    import sqlite3

    from cond.backup import BackupManager

    manager = BackupManager(make_settings(), paths, log)
    paths.saved_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(paths.saved_dir / "game.db") as conn:
        conn.execute("CREATE TABLE demo (value INTEGER)")
        conn.execute("INSERT INTO demo VALUES (42)")

    first = manager.create(reason="manual")
    second = manager.create(reason="manual")
    invalid = manager.create(reason="scheduled")
    local_only = manager.create(reason="pre-restore")
    assert first and second and invalid and local_only
    assert first.path != second.path
    invalid.path.with_suffix(".gz.sha256").write_text("0" * 64)
    queue = RemoteQueue(paths.remote_queue, log, history_limit=1)
    client = FakeS3Client()
    uploader, _, _ = build_uploader(paths, log, queue, client)
    assert uploader.recover_local(manager) == 2
    assert uploader.drain() == 2
    assert {op.backup_id for op in queue.load()} == {first.backup_id, second.backup_id}
    assert uploader.recover_local(manager) == 0
    # A deleted remote recovery point must not be recreated by sync while
    # its local archive and a completed upload receipt still exist.
    for key in list(client.objects):
        if f"/{first.backup_id}/" in key:
            client.objects.pop(key)
    assert uploader.recover_local(manager) == 0
    assert uploader.drain() == 0
    assert len(client.keys()) == 2


@pytest.mark.parametrize("remote_intact", [True, False])
def test_replay_uses_matching_remote_archive_or_refuses_damaged_ciphertext(
    paths, log, queue, archive, upload_cipher, remote_intact,
):
    from cond.errors import RemoteError

    class InterruptManifestStore(S3Store):
        def put_manifest(self, manifest, **kwargs):
            raise RemoteError("simulated connection loss")

    settings = remote_settings()
    client = FakeS3Client()
    store = InterruptManifestStore(settings, log, client=client)
    op = queue.enqueue(op_for(archive))
    assert RemoteUploader(settings, paths, log, queue, store, upload_cipher).tick()
    staged = paths.remote_work / f"upload-{op.op_id}.age"
    assert staged.stat().st_mode & 0o077 == 0
    staged.write_bytes(b"x" * staged.stat().st_size)
    if not remote_intact:
        client.objects.clear()
    restarted = RemoteUploader(settings, paths, log, queue, S3Store(settings, log, client=client), upload_cipher)
    assert restarted.tick(time.time() + 10_000)
    assert queue.load()[0].state == (STATE_UPLOADED if remote_intact else STATE_FAILED)
    assert staged.exists() != remote_intact
    assert len(client.keys()) == (2 if remote_intact else 0)


def test_encrypted_retry_exhaustion_keeps_receipt_and_sync_resumes(
    paths, log, queue, archive, upload_cipher,
):
    from cond.errors import RemoteError

    class InterruptManifestStore(S3Store):
        def put_manifest(self, manifest, **kwargs):
            raise RemoteError("simulated connection loss")

    settings = remote_settings()
    client = FakeS3Client()
    store = InterruptManifestStore(settings, log, client=client)
    op = queue.enqueue(op_for(archive))
    uploader = RemoteUploader(settings, paths, log, queue, store, upload_cipher)
    for _ in range(MAX_ATTEMPTS):
        assert uploader.tick(time.time() + 10_000)
    staged = paths.remote_work / f"upload-{op.op_id}.age"
    prior = staged.read_bytes()
    assert queue.load()[0].state == STATE_FAILED
    assert queue.protected_paths(strict=True) == {archive}
    assert queue.retry_failed() == 1
    store = S3Store(settings, log, client=client)
    restarted = RemoteUploader(settings, paths, log, queue, store, upload_cipher)
    assert restarted.tick(time.time() + 10_000)
    assert queue.load()[0].state == STATE_UPLOADED
    key = queue.load()[0].stored_key
    assert client.data(key) == prior
    assert not staged.exists()


def test_prepared_journal_failure_prevents_any_remote_writes(
    paths, log, queue, archive, upload_cipher, monkeypatch,
):
    settings = remote_settings()
    client = FakeS3Client()
    store = S3Store(settings, log, client=client)
    op = queue.enqueue(op_for(archive))

    def fail(*args, **kwargs):
        raise OSError(errno.ENOSPC, "could not commit prepared record")

    monkeypatch.setattr(queue, "mark_prepared", fail)
    assert RemoteUploader(settings, paths, log, queue, store, upload_cipher).tick()
    assert queue.load()[0].state == STATE_FAILED
    assert client.keys() == []
    assert (paths.remote_work / f"upload-{op.op_id}.age").is_file()


def test_low_disk_space_allows_a_prepared_archive_to_finish_and_release_staging(
    paths, log, queue, archive, upload_cipher,
):
    from cond.errors import RemoteError

    class InterruptManifestStore(S3Store):
        def put_manifest(self, manifest, **kwargs):
            raise RemoteError("simulated connection loss")

    settings = remote_settings()
    client = FakeS3Client()
    assert queue.enqueue(op_for(archive))
    interrupted = RemoteUploader(
        settings, paths, log, queue, InterruptManifestStore(settings, log, client=client), upload_cipher,
    )
    assert interrupted.tick()
    assert queue.load()[0].prepared is not None
    constrained = remote_settings(min_free_gb=10**9)
    resumed = RemoteUploader(constrained, paths, log, queue, S3Store(constrained, log, client=client), upload_cipher)
    assert resumed.tick(time.time() + 10_000)
    assert queue.load()[0].state == STATE_UPLOADED
    assert not list(paths.remote_work.glob("upload-*.age"))
