"""Durable undo journal for offline restore and import."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import uuid
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

from .errors import ConanError, RestoreError
from .fsutil import file_lock, fsync_directory
from .ini import write_text_atomic
from .paths import Paths

JOURNAL = "world-apply.json"
LEGACY_JOURNAL = "portable-import.json"
RECOVERY_HINT = "stop the server and run `conand restore --recover --yes`; keep the safety archive"


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def require_resolved(paths: Paths) -> None:
    if _present(paths.state_dir / JOURNAL):
        raise RestoreError("an offline world transaction needs recovery", hint=RECOVERY_HINT)
    if _present(paths.state_dir / LEGACY_JOURNAL):
        raise RestoreError(
            "an older interrupted import needs manual recovery",
            hint="inspect portable-import.json and its safety archive before moving the journal aside",
        )


@contextlib.contextmanager
def offline(
    paths: Paths,
    action: str,
    *,
    error_type: type[ConanError] = RestoreError,
    recovery: bool = False,
) -> Iterator[None]:
    """Hold the lifecycle lock before taking backup, mod or Steam locks."""
    from .layout import migration_lock

    with contextlib.ExitStack() as owner:
        try:
            with file_lock(migration_lock(paths.root), timeout=1.0):
                owner.enter_context(file_lock(paths.locks_dir / "lifecycle.lock", timeout=1.0))
        except TimeoutError:
            raise error_type(
                f"the server is running or another offline operation owns the volume; cannot {action}",
                hint="stop the server and wait for other offline operations to finish",
            ) from None
        if not recovery:
            require_resolved(paths)
        yield


def _write_json(path: Path, data: dict) -> None:
    write_text_atomic(path, json.dumps(data, separators=(",", ":")) + "\n", mode=0o600)
    fsync_directory(path.parent)


def _digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _confined(root: Path, relative: str) -> Path:
    path = root / relative
    if path == root or not path.is_relative_to(root) or path.resolve() != path:
        raise RestoreError("world transaction path is outside the server root or contains a symbolic link")
    return path


def _mode(path: Path) -> int | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise RestoreError(f"world transaction path is not a regular file: {path.name}")
    return stat.S_IMODE(mode)


def _flush_file(path: Path, mode: int) -> None:
    with path.open("rb") as handle:
        os.fchmod(handle.fileno(), mode)
        os.fsync(handle.fileno())


def _make_parents(directory: Path) -> None:
    if not directory.exists():
        _make_parents(directory.parent)
        directory.mkdir()
        fsync_directory(directory.parent)


def _staged(destination: Path, token: str, index: int) -> Path:
    return destination.parent / f".world-apply-{token}-{index}"


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
    fsync_directory(path.parent)


def _replace(source: Path, destination: Path) -> None:
    os.replace(source, destination)
    fsync_directory(destination.parent)


def copy_to(source: Path, destination: Path) -> None:
    """Write private bytes before a staged file receives its final mode."""
    with (
        source.open("rb") as reader,
        os.fdopen(os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as writer,
    ):
        shutil.copyfileobj(reader, writer, length=1024 * 1024)


def apply(
    paths: Paths,
    jobs: Mapping[Path, Callable[[Path], None] | None],
    *,
    safety: Path | None,
    verify: Callable[[], None],
) -> None:
    """Apply staged files or deletions, holding lifecycle and backup locks."""
    require_resolved(paths)
    root = paths.root.resolve()
    journal = paths.state_dir / JOURNAL
    token = uuid.uuid4().hex
    work = paths.state_dir / f"world-undo-{token}"
    entries = []
    for destination, stage in jobs.items():
        relative = str(destination.absolute().relative_to(paths.root.absolute()))
        mode = _mode(_confined(root, relative))
        entries.append({"path": relative, "mode": mode, "replace": stage is not None})

    data: dict[str, Any] = {"schema": 1, "token": token, "entries": entries, "safety": str(safety) if safety else None}
    data["phase"] = "staging"
    _write_json(journal, data)
    try:
        work.mkdir(mode=0o700)
        fsync_directory(work.parent)
        for index, (entry, stage) in enumerate(zip(entries, jobs.values(), strict=True)):
            destination = _confined(root, entry["path"])
            if entry["mode"] is not None:
                original = work / str(index)
                copy_to(destination, original)
                _flush_file(original, 0o600)
                entry["before"] = _digest(original)
            if stage is not None:
                _make_parents(destination.parent)
                temporary = _staged(destination, token, index)
                # Reserve a private file before allowing the writer to open it.
                temporary.touch(mode=0o600, exist_ok=False)
                stage(temporary)
                _flush_file(temporary, 0o640)
                entry["after"] = _digest(temporary)
                fsync_directory(destination.parent)
        fsync_directory(work)
        data["phase"] = "applying"
        _write_json(journal, data)
        for index, entry in enumerate(entries):
            destination = _confined(root, entry["path"])
            if entry["replace"]:
                _replace(_staged(destination, token, index), destination)
            else:
                _remove(destination)
            _write_json(work / "progress.json", {"applied": index + 1})
        verify()
        for entry in entries:
            destination = _confined(root, entry["path"])
            if entry["replace"]:
                if _digest(destination) != entry["after"]:
                    raise RestoreError(f"installed file failed verification: {destination.name}")
            elif _present(destination):
                raise RestoreError(f"obsolete file still exists: {destination.name}")
        data["phase"] = "committed"
        _write_json(journal, data)
    except BaseException:
        if data["phase"] == "committed":
            raise RestoreError("world commit was not durably acknowledged", hint=RECOVERY_HINT) from None
        # Do not guess whether an atomic journal write that raised was visible.
        # An applying journal always has a complete, synced undo set.
        try:
            recover_locked(paths)
        except (OSError, RestoreError) as error:
            raise RestoreError("world transaction needs recovery", hint=RECOVERY_HINT) from error
        raise
    _remove(journal)
    shutil.rmtree(work, ignore_errors=True)


def _read_journal(journal: Path) -> dict[str, Any]:
    _mode(journal)
    try:
        with journal.open("rb") as handle:
            raw = handle.read(16 * 1024 * 1024 + 1)
        if len(raw) > 16 * 1024 * 1024:
            raise ValueError
        data = json.loads(raw)
        if (
            data["schema"] != 1 or not re.fullmatch(r"[0-9a-f]{32}", data["token"])
            or data["phase"] not in {"staging", "applying", "committed"}
            or not isinstance(data["entries"], list)
        ):
            raise ValueError
        for entry in data["entries"]:
            mode = entry["mode"]
            if (
                not isinstance(entry["path"], str) or not isinstance(entry["replace"], bool)
                or (mode is not None and (type(mode) is not int or not 0 <= mode <= 0o7777))
                or (mode is not None and data["phase"] != "staging"
                    and not re.fullmatch(r"[0-9a-f]{64}", entry["before"]))
                or (entry["replace"] and data["phase"] == "committed"
                    and not re.fullmatch(r"[0-9a-f]{64}", entry["after"]))
            ):
                raise ValueError
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise RestoreError("cannot validate the world transaction journal", hint="preserve the journal and safety archive") from None
    return data


def recover_locked(paths: Paths) -> str:
    """Roll back an incomplete apply, or finalize a verified committed apply."""
    journal = paths.state_dir / JOURNAL
    if not _present(journal):
        if _present(paths.state_dir / LEGACY_JOURNAL):
            require_resolved(paths)
        return "no pending world transaction"
    data = _read_journal(journal)
    root = paths.root.resolve()
    token = data["token"]
    work = paths.state_dir / f"world-undo-{token}"
    entries = data["entries"]
    if work.is_symlink():
        raise RestoreError("world undo directory is a symbolic link", hint=RECOVERY_HINT)
    destinations = [_confined(root, entry["path"]) for entry in entries]
    if len(set(destinations)) != len(destinations):
        raise RestoreError("world transaction contains duplicate destinations", hint=RECOVERY_HINT)
    phase = data["phase"]
    if phase == "committed":
        for entry, destination in zip(entries, destinations, strict=True):
            if entry["replace"]:
                if _mode(destination) is None or _digest(destination) != entry["after"]:
                    raise RestoreError("committed file changed before recovery could finalize", hint=RECOVERY_HINT)
            elif _present(destination):
                raise RestoreError("a removed file reappeared before recovery could finalize", hint=RECOVERY_HINT)
    if phase == "applying":
        # Verify every undo copy before touching any destination, and preserve
        # all copies until rollback itself is durable.
        for index, entry in enumerate(entries):
            if entry["mode"] is None:
                continue
            original = work / str(index)
            if _mode(original) is None or _digest(original) != entry["before"]:
                raise RestoreError(f"world undo copy {index} failed verification", hint=RECOVERY_HINT)
    for index, destination in enumerate(destinations):
        _remove(_staged(destination, token, index))
    if phase == "applying":
        for index, (entry, destination) in enumerate(zip(entries, destinations, strict=True)):
            mode = entry["mode"]
            if mode is None:
                _remove(destination)
                continue
            if _mode(destination) == mode and _digest(destination) == entry["before"]:
                continue
            temporary = _staged(destination, token, index)
            copy_to(work / str(index), temporary)
            _flush_file(temporary, mode)
            _replace(temporary, destination)
    _remove(journal)
    shutil.rmtree(work, ignore_errors=True)
    return "committed world transaction finalized" if phase == "committed" else "previous world restored"
