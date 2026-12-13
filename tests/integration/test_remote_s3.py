"""End-to-end remote backups against a real S3-compatible HTTP service.

Skipped unless ``CONAND_TEST_S3_ENDPOINT`` is set. ``tests/integration/remote/
run.sh`` starts a pinned ``adobe/s3mock`` container and creates the bucket, so
this uses real signed HTTP requests, real multipart behaviour and real listing
pagination - no cloud account and no fake client.

Run locally:

    tests/integration/remote/run.sh
"""

from __future__ import annotations

import os
import sqlite3
import uuid
from pathlib import Path

import pytest

from cond.backup import ArchiveInfo, BackupManager
from cond.envcfg import RemoteSettings, Settings
from cond.errors import RemoteError, RestoreError
from cond.paths import Paths
from cond.recovery import restore
from cond.remote import RemoteManifest, S3Store, sha256_file
from cond.retention import list_manifests, prune

pytestmark = pytest.mark.s3

# The mock accepts any signature; the ambient chain is what S3Store uses, so
# give it dummy credentials exactly like a real deployment would.
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test-access-key")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test-secret-key")
os.environ.setdefault("AWS_DEFAULT_REGION", os.environ.get("CONAND_TEST_S3_REGION", "us-east-1"))

ENDPOINT = os.environ.get("CONAND_TEST_S3_ENDPOINT", "")
BUCKET = os.environ.get("CONAND_TEST_S3_BUCKET", "conan-backup-test")
REGION = os.environ.get("CONAND_TEST_S3_REGION", "us-east-1")

if not ENDPOINT:
    pytest.skip("CONAND_TEST_S3_ENDPOINT is not set", allow_module_level=True)

def remote_settings(**overrides) -> RemoteSettings:
    base: dict[str, object] = {
        "enabled": True,
        "endpoint": ENDPOINT,
        "bucket": BUCKET,
        # Unique per store so tests cannot see each other's manifests.
        "prefix": f"tests/{uuid.uuid4().hex}",
        "region": REGION,
        "allow_http": True,
        "path_style": True,
        "timeout": 30,
        "retries": 2,
        "min_free_gb": 0.0,
    }
    base.update(overrides)
    return RemoteSettings(**base)  # type: ignore[arg-type]


def _log():
    import io

    from cond.log import Logger

    return Logger("debug", stream=io.StringIO())


@pytest.fixture(scope="module", autouse=True)
def bucket() -> None:
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError

    client = boto3.session.Session(
        aws_access_key_id="test-access-key",
        aws_secret_access_key="test-secret-key",
        region_name=REGION,
    ).client(
        "s3",
        endpoint_url=ENDPOINT,
        config=Config(s3={"addressing_style": "path"}, signature_version="s3v4", retries={"max_attempts": 2}),
    )
    try:
        client.create_bucket(Bucket=BUCKET)
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code")
        if code not in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
            raise


@pytest.fixture
def store() -> S3Store:
    return S3Store(remote_settings(), _log())


def build_backup(tmp_path: Path) -> tuple[Paths, ArchiveInfo, Settings, object]:
    log = _log()
    paths = Paths(
        root=tmp_path / "data",
        wine=tmp_path / "wine",
        backups=tmp_path / "backups",
        run=tmp_path / "run",
    )
    paths.ensure()
    paths.saved_dir.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(paths.saved_dir / "game.db")
    connection.execute("CREATE TABLE world (id INTEGER PRIMARY KEY, value TEXT)")
    connection.execute("INSERT INTO world (value) VALUES ('drill')")
    connection.commit()
    connection.close()
    settings_obj = Settings(admin_password="integration-secret", backup_enabled=False)
    info = BackupManager(settings_obj, paths, log).create(reason="manual")
    assert info is not None
    return paths, info, settings_obj, log


def upload(store: S3Store, info: ArchiveInfo) -> RemoteManifest:
    store.put_file(
        store.key(info.backup_id, info.path.name),
        info.path,
        sha256=info.sha256,
        backup_id=info.backup_id,
    )
    manifest = RemoteManifest(
        backup_id=info.backup_id,
        created_at=info.created_at,
        reason=info.reason,
        archive_name=info.path.name,
        archive_sha256=info.sha256,
        archive_size=info.size,
        stored_sha256=info.sha256,
        stored_size=info.size,
        build=info.build,
        mod_ids=info.mod_ids,
    )
    store.put_manifest(manifest)
    return manifest


def test_round_trip_against_a_real_service(tmp_path, store):
    _paths, info, _settings_obj, log = build_backup(tmp_path)
    manifest = upload(store, info)

    assert store.read_manifest(info.backup_id) == manifest
    assert [item.backup_id for item in list_manifests(store, log)] == [info.backup_id]
    assert store.verify_manifest(manifest, deep=True, work=tmp_path)["checksum"] == "downloaded"

    # An identical retry is a no-op.
    store.put_file(
        store.key(info.backup_id, info.path.name),
        info.path,
        sha256=info.sha256,
        backup_id=info.backup_id,
    )
    # Different bytes under the same key are refused, and the original survives.
    other = tmp_path / "other.tar.gz"
    other.write_bytes(b"different")
    with pytest.raises(RemoteError):
        store.put_file(
            store.key(info.backup_id, info.path.name),
            other,
            sha256=sha256_file(other),
            backup_id=info.backup_id,
        )
    assert store.read_manifest(info.backup_id) == manifest


def test_restore_refuses_a_clean_volume_without_an_install(tmp_path, store):
    _paths, info, settings_obj, log = build_backup(tmp_path)
    upload(store, info)
    target = Paths(
        root=tmp_path / "target-data",
        wine=tmp_path / "target-wine",
        backups=tmp_path / "target-backups",
        run=tmp_path / "target-run",
    )
    target.ensure()
    with pytest.raises(RestoreError, match="not installed"):
        restore(settings_obj, target, log, store, None, info.backup_id, apply=True, skip_mods=True)
    assert not target.saved_dir.exists()


def test_retention_is_scoped_and_opt_in(tmp_path, store):
    paths, info, settings_obj, log = build_backup(tmp_path)
    upload(store, info)
    second = BackupManager(settings_obj, paths, log).create(reason="manual")
    assert second is not None
    upload(store, second)

    policy = remote_settings(prefix=store.settings.prefix, retention=1)
    dry = prune(store, policy, log, apply=False)
    assert dry.deleted == []
    result = prune(store, policy, log, apply=True)
    assert len(result.deleted) == 1
    # Both archives can share the same second, in which case "newest" is a tie
    # broken by backup id. Assert the invariant, not which one wins the tie.
    remaining = [item.backup_id for item in list_manifests(store, log)]
    assert len(remaining) == 1
    assert remaining[0] in {info.backup_id, second.backup_id}
    assert result.deleted[0].backup_id != remaining[0]


@pytest.mark.parametrize("manifest_accepted", [False, True], ids=["object-only", "lost-manifest-ack"])
def test_encrypted_upload_survives_a_killed_transfer_owner(tmp_path, store, manifest_accepted):
    import json
    import shutil
    import signal
    import subprocess
    import sys
    import time
    from dataclasses import asdict

    from cond.encryption import AgeCipher
    from cond.envcfg import EncryptionSettings
    from cond.remotequeue import STATE_RUNNING, STATE_UPLOADED, RemoteQueue, RemoteUploader

    if shutil.which("age") is None or shutil.which("age-keygen") is None:
        pytest.skip("the process-death test requires age and age-keygen")
    paths, info, _, log = build_backup(tmp_path)
    identity = tmp_path / "disposable.age-key"
    subprocess.run(["age-keygen", "-o", str(identity)], check=True, capture_output=True)
    recipient = subprocess.check_output(["age-keygen", "-y", str(identity)], text=True).strip()
    plan = tmp_path / "transfer.json"
    plan.write_text(json.dumps({
        "remote": asdict(store.settings),
        "paths": {key: str(getattr(paths, key)) for key in ("root", "wine", "backups", "run")},
        "recipient": recipient,
        "manifest_accepted": manifest_accepted,
    }))
    queue = RemoteQueue(paths.remote_queue, log)
    op = queue.enqueue(info)
    assert op is not None
    child = subprocess.run(
        [sys.executable, "-c", """
import json
import os
import signal
import sys
from pathlib import Path
from cond.encryption import AgeCipher
from cond.envcfg import EncryptionSettings, RemoteSettings
from cond.log import Logger
from cond.paths import Paths
from cond.remote import S3Store
from cond.remotequeue import RemoteQueue, RemoteUploader

class InterruptedStore(S3Store):
    def put_manifest(self, manifest, **kwargs):
        if config["manifest_accepted"]:
            super().put_manifest(manifest, **kwargs)
        os.kill(os.getpid(), signal.SIGKILL)

config = json.loads(Path(sys.argv[1]).read_text())
paths = Paths(**{key: Path(path) for key, path in config["paths"].items()})
remote = RemoteSettings(**config["remote"])
log = Logger("debug")
queue = RemoteQueue(paths.remote_queue, log)
cipher = AgeCipher(EncryptionSettings(enabled=True, recipient=config["recipient"]), log)
RemoteUploader(remote, paths, log, queue, InterruptedStore(remote, log), cipher).tick()
""", str(plan)],
        capture_output=True, text=True, timeout=60,
    )
    assert child.returncode == -signal.SIGKILL, child.stdout + child.stderr
    active = queue.load()[0]
    assert active.state == STATE_RUNNING
    assert active.prepared is not None and active.prepared.encrypted
    staged = paths.remote_work / f"upload-{op.op_id}.age"
    digest = sha256_file(staged)
    assert digest == active.prepared.stored_sha256
    key = store.key(op.backup_id, active.prepared.archive_name)
    before = store.head(key)
    assert before is not None and before.sha256 == digest
    assert (store.read_manifest(op.backup_id, required=False) is not None) == manifest_accepted

    restarted = RemoteQueue(paths.remote_queue, log)
    cipher = AgeCipher(EncryptionSettings(enabled=True, recipient=recipient), log)
    assert RemoteUploader(store.settings, paths, log, restarted, store, cipher).tick(time.time() + 1)
    assert restarted.load()[0].state == STATE_UPLOADED
    assert restarted.load()[0].attempts == 2
    assert not staged.exists()
    assert store.head(key) == before
    assert store.read_manifest(op.backup_id) == active.prepared
    assert store.verify_manifest(active.prepared, deep=True, work=tmp_path)["checksum"] == "downloaded"
