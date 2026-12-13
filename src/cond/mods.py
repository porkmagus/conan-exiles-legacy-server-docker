"""Workshop mod management with atomic generations and change plans.

Why generations: Conan reads ``ConanSandbox/Mods/modlist.txt`` at startup and
loads exactly the ``.pak`` files listed there. Writing that file in place while
files are still being downloaded produces a half-prepared server, and a failed
download must not destroy the previous working mod set.

The manager verifies local Workshop content, downloads the missing items into a
staging directory, materialises the complete generation, and only then
replaces ``modlist.txt`` in a single atomic rename. The previous generation is
kept, so a bad update can be reverted by pointing the modlist back at it.

Selection semantics live in :mod:`cond.envcfg`; this module receives an already
validated :class:`~cond.envcfg.ModSelection`. A collection-backed selection
carries ``source="collection"`` and has its ids resolved by the caller before it
gets here, so this module never performs network metadata calls of its own.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .envcfg import ModSelection, Settings
from .errors import ModsError, SteamError
from .ini import write_text_atomic
from .log import Logger
from .paths import Paths
from .progress import StartupProgress
from .steam import SteamClient

if TYPE_CHECKING:
    from .modcache import WorkshopStore

MANIFEST_SCHEMA = 1
STATE_SCHEMA = 1

ACTION_ADDED = "added"
ACTION_REMOVED = "removed"
ACTION_REORDERED = "reordered"
ACTION_CHANGED = "changed"
ACTION_UNCHANGED = "unchanged"
ACTION_UNAVAILABLE = "unavailable"
ACTION_SKIPPED = "skipped"

FileIdentity = tuple[int, int, int, int, int]
VerifiedFiles = dict[tuple[int, str], FileIdentity]


@dataclass(frozen=True)
class ModFile:
    mod_id: int
    relative_path: str
    sha256: str
    size: int


@dataclass(frozen=True)
class StagedItem:
    """One Workshop item staged on disk, with a content digest of its paks."""

    mod_id: int
    files: tuple[ModFile, ...]

    @property
    def digest(self) -> str:
        digest = hashlib.sha256()
        for item in self.files:
            digest.update(f"{item.relative_path}:{item.sha256}\n".encode())
        return digest.hexdigest()

    @property
    def total_bytes(self) -> int:
        return sum(item.size for item in self.files)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(item.relative_path for item in self.files)


@dataclass(frozen=True)
class Generation:
    generation_id: str
    directory: Path
    files: tuple[ModFile, ...]
    ids: tuple[int, ...]

    def modlist_lines(self) -> list[str]:
        return [f"Z:{self.directory / str(item.mod_id) / item.relative_path}" for item in self.files]

    def items(self) -> dict[int, StagedItem]:
        grouped: dict[int, list[ModFile]] = {}
        order: list[int] = []
        for item in self.files:
            if item.mod_id not in grouped:
                grouped[item.mod_id] = []
                order.append(item.mod_id)
            grouped[item.mod_id].append(item)
        return {mod_id: StagedItem(mod_id, tuple(grouped[mod_id])) for mod_id in order}

    def items_in_order(self) -> tuple[StagedItem, ...]:
        """Items in this generation's declared load order."""
        by_id = self.items()
        declared = [mod_id for mod_id in self.ids if mod_id in by_id]
        for mod_id in by_id:
            if mod_id not in declared:
                declared.append(mod_id)
        return tuple(by_id[mod_id] for mod_id in declared)

    def as_dict(self) -> dict[str, object]:
        return {
            "schema": MANIFEST_SCHEMA,
            "generation": self.generation_id,
            "ids": list(self.ids),
            "files": [
                {
                    "id": item.mod_id,
                    "path": item.relative_path,
                    "sha256": item.sha256,
                    "size": item.size,
                }
                for item in self.files
            ],
        }


@dataclass(frozen=True)
class PlannedChange:
    mod_id: int
    action: str
    detail: str = ""
    name: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.mod_id,
            "action": self.action,
            "detail": self.detail,
            "name": self.name,
        }


@dataclass
class ModPlan:
    """Deterministic comparison of the active generation with a staged set."""

    changes: tuple[PlannedChange, ...]
    source: str = "manual"
    collection_id: int | None = None
    verification: str = "content-hash"
    fingerprint_before: str | None = None
    fingerprint_after: str | None = None

    def _ids(self, *actions: str) -> tuple[int, ...]:
        return tuple(change.mod_id for change in self.changes if change.action in actions)

    @property
    def added(self) -> tuple[int, ...]:
        return self._ids(ACTION_ADDED)

    @property
    def removed(self) -> tuple[int, ...]:
        return self._ids(ACTION_REMOVED)

    @property
    def reordered(self) -> tuple[int, ...]:
        return self._ids(ACTION_REORDERED)

    @property
    def changed(self) -> tuple[int, ...]:
        return self._ids(ACTION_CHANGED)

    @property
    def unchanged(self) -> tuple[int, ...]:
        return self._ids(ACTION_UNCHANGED)

    @property
    def unavailable(self) -> tuple[int, ...]:
        return self._ids(ACTION_UNAVAILABLE, ACTION_SKIPPED)

    @property
    def has_changes(self) -> bool:
        return any(change.action != ACTION_UNCHANGED for change in self.changes)

    def as_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "collection_id": self.collection_id,
            "verification": self.verification,
            "fingerprint_before": self.fingerprint_before,
            "fingerprint_after": self.fingerprint_after,
            "has_changes": self.has_changes,
            "added": list(self.added),
            "removed": list(self.removed),
            "reordered": list(self.reordered),
            "changed": list(self.changed),
            "unchanged": list(self.unchanged),
            "unavailable": list(self.unavailable),
            "items": [change.as_dict() for change in self.changes],
        }


@dataclass
class ModSyncResult:
    generation: Generation | None
    plan: ModPlan | None = None
    selection: ModSelection | None = None
    skipped: tuple[int, ...] = ()
    state: str = "preserved"
    warnings: tuple[str, ...] = ()
    # Observed work counts: items whose bytes came from a verified local source,
    # and items that were fetched and verified this run. Both are counted from
    # the post-staging scan, not from SteamCMD's log format.
    reused: int = 0
    fetched: int = 0


@dataclass(frozen=True)
class PreparedMods:
    """A downloaded and hashed candidate that has not been activated.

    It exists so a check phase can do the expensive work once: the supervisor
    activates it later from the same staged bytes instead of downloading and
    hashing the pack a second time. It is only valid for the exact ordered ids
    it was prepared from and the build it was prepared on.
    """

    staging: Path
    ids: tuple[int, ...]
    fingerprint: str
    items: tuple[StagedItem, ...]
    skipped: tuple[int, ...]
    build: str | None = None
    created_at: float = 0.0
    source_dirs: dict[int, Path] = field(default_factory=dict)
    freshness_stamps: dict[int, int] = field(default_factory=dict)
    fetched: int = 0
    cache_repairs: frozenset[int] = frozenset()

    def matches(self, selection: ModSelection, build: str | None) -> bool:
        return tuple(selection.ids) == self.ids and build == self.build


@dataclass(frozen=True)
class StagedPlan:
    """What a sync can already prove from local bytes, and what it still needs.

    This is the object the operator-facing counters are rendered from: it is
    produced by one hashing pass over the local sources and consumed by the
    download of the *delta* only, so a printed count cannot disagree with the
    work that actually runs. ``needs_download`` is an observed fact (no verified
    local source), not a policy guess.

    Reuse requires content hashes. Local verification establishes the PAK
    identity and cannot establish whether Steam currently serves that version.
    """

    selection: ModSelection
    staging: Path
    items: tuple[StagedItem, ...]
    needs_download: tuple[int, ...]
    sources: dict[int, str]
    rejected: dict[int, str]
    source_dirs: dict[int, Path] = field(default_factory=dict)
    force: bool = False
    build: str | None = None
    created_at: float = 0.0
    verification: str = "content-hash"
    no_work: bool = False
    # Hash proofs survive a long download only if the verified inode has
    # stayed unchanged. This avoids a second read of unchanged large PAKs.
    proven: VerifiedFiles = field(default_factory=dict)
    cache_repairs: frozenset[int] = frozenset()

    @property
    def requested(self) -> int:
        return len(self.selection.ids)

    @property
    def local_verified(self) -> int:
        return len(self.items)

    @property
    def reused_bytes(self) -> int:
        return sum(item.total_bytes for item in self.items)


def _local_sources(paths: Paths, active: Generation | None) -> list[Generation]:
    """Order manifest identities, active first, then most recent."""
    generations = [active] if active is not None and active.files else []
    directory = paths.gens_dir
    if not _plain_path(directory) or not directory.is_dir():
        return generations
    candidates: list[tuple[int, Path]] = []
    for entry in directory.iterdir():
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(info.st_mode):
            candidates.append((info.st_mtime_ns, entry))
    for _, entry in sorted(candidates, reverse=True):
        if active is not None and entry == active.directory:
            continue
        generation = read_generation(entry)
        if generation is not None:
            generations.append(generation)
    return generations


def read_generation(directory: Path) -> Generation | None:
    """Load a generation directory from its manifest, confined and bounded."""
    manifest = directory / "manifest.json"
    if not _plain_path(manifest) or not manifest.is_file():
        return None
    try:
        with manifest.open(encoding="utf-8") as handle:
            content = handle.read(4 * 1024 * 1024 + 1)
        if len(content) > 4 * 1024 * 1024:
            return None
        data = json.loads(content)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    files: list[ModFile] = []
    raw_files = data.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        return None
    for entry in raw_files:
        if not isinstance(entry, dict):
            return None
        try:
            mod_id = int(entry["id"])
            relative = str(entry["path"])
            digest = str(entry["sha256"])
            size = int(entry["size"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        if (mod_id <= 0 or size < 0 or not _confined(relative) or
                len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest)):
            return None
        files.append(ModFile(mod_id=mod_id, relative_path=relative, sha256=digest, size=size))
    generation_id = generation_id_for(tuple(files))
    if generation_id != directory.name:
        return None
    ids = tuple(dict.fromkeys(entry.mod_id for entry in files))
    if len({(entry.mod_id, entry.relative_path.casefold()) for entry in files}) != len(files):
        return None
    return Generation(
        generation_id=generation_id,
        directory=directory,
        files=tuple(files),
        ids=ids,
    )


def _confined(relative: str) -> bool:
    """True when a manifest path stays inside the item directory."""
    if any(char in relative for char in "\\:\x00\n\r"):
        return False
    if not relative.lower().endswith(".pak") or any(0xD800 <= ord(char) <= 0xDFFF for char in relative):
        return False
    return all(part not in ("", ".", "..") for part in relative.split("/"))


def _plain_path(path: Path) -> bool:
    """Refuse linked path components, including when the leaf does not exist."""
    try:
        return path.resolve() == Path(os.path.abspath(path))
    except (OSError, RuntimeError):
        return False


def _verify_item(
    generation: Generation, item: StagedItem, *, identities: VerifiedFiles | None = None
) -> str | None:
    """Prove one item's bytes are still what its manifest recorded.

    ``None`` means verified. Otherwise the reason is returned and the caller
    downloads the item instead of reusing a directory that no longer matches.
    Symlinks are refused, sizes are compared first (cheap) and every file is
    hashed under an identity check, so a same-size edit cannot pass.
    """
    root = generation.directory / str(item.mod_id)
    for entry in item.files:
        try:
            source = root / entry.relative_path
            if not _plain_path(source):
                return f"{entry.relative_path} has a symlinked path"
            info = source.lstat()
        except OSError:
            return f"generation {generation.generation_id} is missing {entry.relative_path}"
        if not stat.S_ISREG(info.st_mode):
            return f"{entry.relative_path} is not a regular file"
        if info.st_size != entry.size:
            return f"{entry.relative_path} has a different size"
        try:
            digest, _size = _hash_stable(source)
        except ModsError:
            return f"{entry.relative_path} is not a stable regular file"
        if digest != entry.sha256:
            return f"{entry.relative_path} does not match its recorded hash"
        if identities is not None:
            try:
                identity = _file_identity(info)
                if _file_identity(source.lstat()) != identity:
                    return f"{entry.relative_path} changed during verification"
            except OSError:
                return f"{entry.relative_path} disappeared during verification"
            identities[(item.mod_id, entry.relative_path)] = identity
    return None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

def _file_identity(info: os.stat_result) -> FileIdentity:
    """Race-safe identity of one file's bytes: device, inode, size and both clocks.

    Size and mtime alone are not identity (they can be restored); ctime moves
    on every metadata change and cannot be set by an unprivileged process, so
    a matching tuple is sound evidence that the bytes are the ones hashed.
    """
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

def _proof_still_applies(directory: Path, entry: ModFile, identities: VerifiedFiles) -> bool:
    identity = identities.get((entry.mod_id, entry.relative_path))
    path = directory / str(entry.mod_id) / entry.relative_path
    try:
        return identity is not None and _plain_path(path) and _file_identity(path.lstat()) == identity
    except OSError:
        return False


def _hash_stable(path: Path) -> tuple[str, int]:
    """Hash a regular file, capturing its identity around the read.

    The digest is only returned when the file's identity did not change while
    it was read; a moving file is retried once and then refused, so every
    digest describes stable bytes. Symlinks are never hashed: a link is not
    bytes this runtime produced and must not reach a generation.
    """
    for _attempt in range(2):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ModsError(f"{path.name} is not a regular file")
        digest = hashlib.sha256()
        try:
            with open(path, "rb", opener=_open_regular_source) as handle:
                opened = os.fstat(handle.fileno())
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            after = path.lstat()
        except OSError as error:
            raise ModsError(f"cannot hash {path.name}: {error.strerror or error}") from error
        if not stat.S_ISREG(after.st_mode):
            raise ModsError(f"{path.name} is not a regular file")
        if _file_identity(info) == _file_identity(opened) == _file_identity(after):
            return digest.hexdigest(), after.st_size
    raise ModsError(
        f"{path.name} keeps changing while it is hashed",
        hint="the active modlist is untouched; retry the sync",
    )

def _regular_paks(item_dir: Path) -> list[Path]:
    """Deterministically enumerate real ``.pak`` files under ``item_dir``.

    One traversal, one lstat per entry. Symlinked files and symlinked
    directories are never followed, so linked entries cannot smuggle outside
    bytes into a generation.
    """
    found: list[Path] = []
    if not _plain_path(item_dir) or not item_dir.is_dir():
        return found
    pending = [item_dir]
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                elif entry.name.lower().endswith(".pak") and entry.is_file(follow_symlinks=False):
                    found.append(Path(entry.path))
    found.sort(key=lambda path: str(path.relative_to(item_dir)))
    return found

def _open_regular_source(path: str, flags: int) -> int:
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(errno.EINVAL, "expected a regular PAK")
    return fd


def _copy_with_digest(source: Path, tmp: Path) -> str:
    """One read pass over ``source``: write the copy and its digest together."""
    digest = hashlib.sha256()
    with open(source, "rb", opener=_open_regular_source) as src, open(tmp, "wb") as dst:
        if sys.platform == "linux":
            try:
                fcntl.ioctl(dst.fileno(), 0x40049409, src.fileno())  # FICLONE
            except OSError as error:
                if error.errno not in (errno.EOPNOTSUPP, errno.ENOTTY, errno.EXDEV, errno.EINVAL, errno.ENOSYS):
                    raise
            else:
                with tmp.open("rb") as clone:
                    return hashlib.file_digest(clone, "sha256").hexdigest()
        if shutil.disk_usage(tmp.parent).free < os.fstat(src.fileno()).st_size:
            raise OSError(errno.ENOSPC, "insufficient space for a verified PAK copy")
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            digest.update(chunk)
            dst.write(chunk)
    return digest.hexdigest()

def _verified_target(target: Path, entry: ModFile) -> bool:
    """True when an existing target is provably the recorded bytes.

    Metadata is never authorisation: only a content hash matching the digest
    taken from freshly staged bytes may reuse a file in place. Anything else —
    missing, wrong size, a symlink, or a same-size modification — is rewritten.
    """
    try:
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != entry.size:
            return False
        digest, _size = _hash_stable(target)
    except FileNotFoundError:
        return False
    except ModsError:
        return False
    return digest == entry.sha256

def _place_verified(source: Path, target: Path, entry: ModFile, *, durable: bool = False) -> None:
    """Copy ``source`` over ``target``, proving the copied bytes by digest.

    The digest is computed during the copy, so it covers exactly the bytes that
    land; a mismatch means the staged file changed after it was verified and
    fails the sync with the previous generation untouched. Staging trees are
    mutable, so their files are copied, never hardlinked into a generation.
    """
    tmp: Path | None = None
    try:
        if not _plain_path(source) or not _plain_path(target.parent):
            raise ModsError(f"unsafe PAK path for Workshop item {entry.mod_id}")
        fd, name = tempfile.mkstemp(prefix=".pak-", dir=target.parent)
        tmp = Path(name)
        os.close(fd)
        digest = _copy_with_digest(source, tmp)
        if digest != entry.sha256 or tmp.stat().st_size != entry.size:
            raise ModsError(
                f"staged bytes for {entry.mod_id}/{entry.relative_path} changed after they were verified",
                hint="the active modlist is untouched; retry the sync",
            )
        if durable:
            with tmp.open("rb") as written:
                os.fsync(written.fileno())
        os.replace(tmp, target)
    except OSError as error:
        raise ModsError(
            f"cannot write {entry.mod_id}/{entry.relative_path} into the generation: {error.strerror or error}",
            hint="check free disk space on the mods volume; the active modlist is untouched",
        ) from error
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)

def _write_text_if_changed(path: Path, body: str, *, mode: int) -> bool:
    """Atomically write ``body`` unless the file already holds exactly it."""
    try:
        if not path.is_symlink() and path.is_file() and path.read_text(encoding="utf-8") == body:
            return False
    except OSError:
        pass
    write_text_atomic(path, body, mode=mode)
    return True


def _item_digest(files: tuple[ModFile, ...]) -> str:
    return StagedItem(0, files).digest


def build_plan(
    active: Generation | None,
    items: tuple[StagedItem, ...],
    *,
    source: str = "manual",
    collection_id: int | None = None,
    names: dict[int, str] | None = None,
    skipped: tuple[int, ...] = (),
    verification: str = "content-hash",
) -> ModPlan:
    """Compare the active generation with staged items, in load order."""
    names = names or {}
    old_items = active.items() if active is not None else {}
    old_order = list(active.ids) if active is not None else list(old_items)
    # A manifest whose ids list is incomplete still has a deterministic order:
    # first appearance in the file list.
    for mod_id in old_items:
        if mod_id not in old_order:
            old_order.append(mod_id)
    new_order = [item.mod_id for item in items]
    new_items = {item.mod_id: item for item in items}

    common_old = [mod_id for mod_id in old_order if mod_id in new_items]
    common_new = [mod_id for mod_id in new_order if mod_id in old_items]
    moved = {
        mod_id
        for index, mod_id in enumerate(common_new)
        if index >= len(common_old) or common_old[index] != mod_id
    }

    changes: list[PlannedChange] = []
    for item in items:
        name = names.get(item.mod_id, "")
        if item.mod_id not in old_items:
            changes.append(PlannedChange(item.mod_id, ACTION_ADDED, "new Workshop item", name))
        elif old_items[item.mod_id].digest != item.digest:
            changes.append(
                PlannedChange(item.mod_id, ACTION_CHANGED, "pak content hash changed", name)
            )
        elif item.mod_id in moved:
            changes.append(PlannedChange(item.mod_id, ACTION_REORDERED, "load order changed", name))
        else:
            changes.append(PlannedChange(item.mod_id, ACTION_UNCHANGED, "", name))
    for mod_id in old_order:
        if mod_id not in new_items:
            name = names.get(mod_id, "")
            detail = "no longer selected"
            if mod_id in skipped:
                changes.append(PlannedChange(mod_id, ACTION_UNAVAILABLE, detail, name))
            else:
                changes.append(PlannedChange(mod_id, ACTION_REMOVED, detail, name))

    return ModPlan(
        changes=tuple(changes),
        source=source,
        collection_id=collection_id,
        verification=verification,
        fingerprint_before=active.generation_id if active is not None else None,
        fingerprint_after=_generation_id(items),
    )


def _generation_id(items: tuple[StagedItem, ...]) -> str:
    digest = hashlib.sha256()
    for item in items:
        for entry in item.files:
            digest.update(f"{item.mod_id}/{entry.relative_path}:{entry.sha256}\n".encode())
    return digest.hexdigest()[:12]


def generation_id_for(files: tuple[ModFile, ...]) -> str:
    """Identity of a generation from its flattened file list, in load order.

    The lockfile and a portable bundle both carry the file list, so both can
    recompute the id the staging path would have produced without staging.
    """
    digest = hashlib.sha256()
    for entry in files:
        digest.update(f"{entry.mod_id}/{entry.relative_path}:{entry.sha256}\n".encode())
    return digest.hexdigest()[:12]


class ModManager:
    def __init__(
        self,
        settings: Settings,
        paths: Paths,
        steam: SteamClient,
        log: Logger,
        *,
        download_lock: threading.Lock | None = None,
        progress: StartupProgress | None = None,
    ) -> None:
        self.settings = settings
        self.paths = paths
        self.steam = steam
        self.log = log
        # Shared with the daemon's update path: SteamCMD invocations share state
        # and must never run concurrently, even from the background worker.
        self._download_lock = download_lock
        # Optional live progress. The Steam client reports per-item events
        # through its own reporter; this is only used for phase-level lines.
        self.progress = progress

    def download_only(
        self, ids: tuple[int, ...], staging: Path, *, verify: bool = False
    ) -> None:
        """Run one Workshop download under the shared SteamCMD lock."""
        self._download(ids, staging, verify=verify)

    def _download(self, ids: tuple[int, ...], staging: Path, *, verify: bool = False) -> None:
        if self._download_lock is None:
            self.steam.workshop_download(ids, staging, verify=verify)
            return
        with self._download_lock:
            self.steam.workshop_download(ids, staging, verify=verify)

    # ---- public API ------------------------------------------------------
    def sync(self, selection: ModSelection) -> Generation | None:
        """Apply ``selection``. Returns the active generation, or None when preserving."""
        return self.sync_with_plan(selection).generation

    def stage(self, selection: ModSelection, *, force: bool = False) -> StagedPlan:
        """Hash local candidates and plan the transfer delta without copying."""
        from .modcache import ModCache, WorkshopStore

        store = WorkshopStore(self.paths, self.log)
        active = self.active_generation()
        wanted = tuple(selection.ids)
        proven: VerifiedFiles = {}

        active_items = active.items() if active is not None else {}
        legacy: dict[int, list[tuple[Generation, StagedItem]]] | None = None
        hints = None

        def candidates(mod_id: int) -> Iterator[tuple[Generation, StagedItem, bool]]:
            nonlocal hints, legacy
            active_item = active_items.get(mod_id)
            if active is not None and active_item is not None:
                yield active, active_item, False
            current = store.lookup(mod_id)
            if current is not None:
                yield current[0], current[1], False
            if active_item is not None and (current is None or current[1] != active_item):
                yield store.object_for(active_item), active_item, False
            if legacy is None:
                legacy = {}
                for generation in _local_sources(self.paths, active):
                    if generation == active:
                        continue
                    for item in generation.items_in_order():
                        legacy.setdefault(item.mod_id, []).append((generation, item))
            retained = legacy.get(mod_id, ())
            if active_item is None and current is None:
                # The last selected version, or the newest surviving manifest
                # if its index was lost, can identify an orphaned object.
                if hints is None:
                    hints = ModCache(self.paths, self.log).load(bootstrap=False)
                known = hints.get(mod_id)
                if known is not None:
                    item = StagedItem(mod_id, known.files)
                    yield store.object_for(item), item, True
                elif retained:
                    _, item = retained[0]
                    yield store.object_for(item), item, True
            for generation, item in retained:
                yield generation, item, True

        items: list[StagedItem] = []
        needs: list[int] = []
        seeder: dict[int, str] = {}
        source_dirs: dict[int, Path] = {}
        rejected: dict[int, str] = {}
        repairs: set[int] = set()
        for mod_id in wanted:
            if force:
                needs.append(mod_id)
                continue
            expected: StagedItem | None = None
            reason = None
            for generation, item, repair in candidates(mod_id):
                if expected is None:
                    expected = item
                # Recovery fills in the requested identity from an equivalent
                # source. A different rollback version cannot repair it.
                if item != expected:
                    continue
                failure = _verify_item(generation, item, identities=proven)
                if failure is not None:
                    reason = reason or failure
                    continue
                items.append(item)
                seeder[mod_id] = generation.generation_id
                source_dirs[mod_id] = generation.directory
                if repair:
                    repairs.add(mod_id)
                break
            else:
                if reason is not None:
                    rejected[mod_id] = reason
                needs.append(mod_id)
        return StagedPlan(
            selection=selection,
            staging=self._staging("stage"),
            items=tuple(items),
            needs_download=tuple(needs),
            sources=seeder,
            rejected=rejected,
            source_dirs=source_dirs,
            force=force,
            build=self.steam.installed_build(),
            created_at=time.time(),
            no_work=(active is not None and bool(wanted) and active.ids == wanted and not needs
                     and all(directory == active.directory for directory in source_dirs.values())),
            proven=proven,
            cache_repairs=frozenset(repairs),
        )

    def finish_plan(self, plan: StagedPlan) -> ModSyncResult:
        """Download the delta, verify everything, then activate atomically."""
        selection = plan.selection
        staging = plan.staging
        started = time.time()
        try:
            # An explicitly empty manual selection is an operator request to
            # unload every mod, not a failed attempt to resolve Workshop items.
            # Keep the existing empty-list semantics and retained cache; the
            # finally block still removes the unused staging directory.
            if selection.empty and (selection.source == "manual" or self.settings.mod_allow_empty):
                return self.sync_with_plan(selection)
            if plan.no_work:
                self._verify_pin(plan.items)
                store = self._migrate_cache()
                generation = self.active_generation()
                if (generation is None or generation.items_in_order() != plan.items
                        or not all(_proof_still_applies(generation.directory, entry, plan.proven)
                                   for entry in generation.files)):
                    raise ModsError("the active generation changed during the sync")
                self._retain_items(store, generation, plan.items, source_dirs=plan.source_dirs)
                change_plan = build_plan(
                    generation,
                    plan.items,
                    source=selection.source,
                    collection_id=selection.collection_id,
                    verification=plan.verification,
                )
            else:
                if plan.needs_download:
                    self.log.info(
                        "mods: downloading the delta",
                        items=len(plan.needs_download),
                        reused=len(plan.items),
                        requested=plan.requested,
                    )
                    failure = self._fetch(plan.needs_download, staging, verify=plan.force)
                else:
                    failure = None
                staged, missing = self._scan_final(selection.ids, staging, plan.items)
                # Preserve the original precedence: a real Steam failure wins
                # unless the operator opted into running the usable subset.
                if failure is not None and not (
                    missing and self.settings.mod_skip_unavailable and staged
                ):
                    raise failure
                self._apply_stage_policy(missing, staged)
                generation, change_plan = self._finish(
                    selection,
                    staged,
                    missing,
                    staging,
                    source_dirs=plan.source_dirs,
                    proven_files=plan.proven,
                    cache_repairs=plan.cache_repairs,
                )
        except Exception as error:
            self._write_state(result="failed", generation=self.active_generation(), plan=None,
                              error=str(error), selection=selection)
            raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        self._write_state(result="activated", generation=generation, plan=change_plan, selection=selection)
        elapsed = round(time.time() - started, 1)
        staged_ids = (
            {item.mod_id for item in plan.items}
            if plan.no_work
            else {item.mod_id for item in staged}
        )
        reused = len([item for item in plan.items if item.mod_id in staged_ids])
        fetched = len([mod_id for mod_id in plan.needs_download if mod_id in staged_ids])
        self.log.info(
            "mods: generation activated",
            generation=generation.generation_id,
            paks=len(generation.files),
            seconds=elapsed,
            source=selection.source,
            reused=reused,
            fetched=fetched,
            verification=plan.verification,
        )
        return ModSyncResult(
            generation=generation,
            plan=change_plan,
            selection=selection,
            skipped=() if plan.no_work else missing,
            state="activated",
            reused=reused,
            fetched=fetched,
        )

    def sync_with_plan(self, selection: ModSelection, *, force: bool = False) -> ModSyncResult:
        if not selection.managed:
            self.log.info("mods: MOD_IDS unset, preserving the existing modlist")
            return ModSyncResult(generation=None, selection=selection)
        if selection.empty and (selection.source == "manual" or self.settings.mod_allow_empty):
            self._verify_pin(())
            self._migrate_cache()
            self._activate([])
            self.log.info("mods: managed empty list activated (managed mods removed)")
            generation = Generation("empty", self.paths.gens_dir / "empty", (), ())
            self._write_state(result="activated", generation=generation, plan=None, selection=selection)
            return ModSyncResult(generation=generation, selection=selection, state="empty")

        plan = self.stage(selection, force=force)
        return self.finish_plan(plan)

    def plan(self, selection: ModSelection) -> ModPlan:
        """Stage the requested set and return the change plan without activating it.

        Reuse applies here too: a preview must not trigger a full-pack download
        it is going to throw away.
        """
        if not selection.managed:
            raise ModsError(
                "no managed mod selection to plan",
                hint="set MOD_IDS or MOD_COLLECTION_ID first",
            )
        if selection.empty and (selection.source == "manual" or self.settings.mod_allow_empty):
            self._verify_pin(())
            return build_plan(self.active_generation(), (), source=selection.source,
                              collection_id=selection.collection_id)
        staged_plan = self.stage(selection)
        try:
            failure = (
                self._fetch(staged_plan.needs_download, staged_plan.staging)
                if staged_plan.needs_download
                else None
            )
            staged, skipped = self._scan_final(
                selection.ids, staged_plan.staging, staged_plan.items
            )
            if failure is not None and not (
                skipped and self.settings.mod_skip_unavailable and staged
            ):
                raise failure
            self._apply_stage_policy(skipped, staged)
            active = self.active_generation()
            return build_plan(
                active,
                staged,
                source=selection.source,
                collection_id=selection.collection_id,
                skipped=skipped,
            )
        finally:
            shutil.rmtree(staged_plan.staging, ignore_errors=True)

    def local_resolution(self, selection: ModSelection) -> StagedPlan:
        """What :meth:`stage` would reuse, without leaving anything on disk.

        Used by read-only surfaces (``mods status``, the startup stage line). It
        hashes the same sources the sync will hash, so the numbers an operator
        reads are the ones the sync will act on.
        """
        plan = self.stage(selection)
        shutil.rmtree(plan.staging, ignore_errors=True)
        return plan

    def active_generation(self) -> Generation | None:
        """Read back the generation referenced by the live modlist, if any."""
        return read_active_generation(self.paths, require_exact=True)

    def fingerprint(self, ids: tuple[int, ...], staging: Path) -> str:
        """Identity of the mod set staged on disk, without materialising it."""
        staged, _skipped = self.scan_staging(ids, staging)
        return _generation_id(staged)

    def prepare(
        self,
        selection: ModSelection,
        staging: Path,
        *,
        build: str | None = None,
        reuse: StagedPlan | None = None,
        targets: tuple[int, ...] = (),
        freshness_stamps: dict[int, int] | None = None,
    ) -> PreparedMods:
        """Hash an already-downloaded candidate without activating it.

        The caller downloads into ``staging`` (it owns the Steam command); this
        applies exactly the same policy checks an activation would, so a
        prepared candidate is what ``sync`` would have produced.
        """
        if not selection.managed or not selection.ids:
            raise ModsError("no managed mod selection to prepare")
        retained = tuple(item for item in reuse.items if item.mod_id not in targets) if reuse else ()
        items, missing = self._scan_final(selection.ids, staging, retained)
        self._apply_stage_policy(missing, items)
        source_dirs = {item.mod_id: reuse.source_dirs[item.mod_id] for item in retained} if reuse else {}
        return PreparedMods(
            staging=staging,
            ids=selection.ids,
            fingerprint=_generation_id(items),
            items=items,
            skipped=missing,
            build=build,
            created_at=time.time(),
            source_dirs=source_dirs,
            freshness_stamps=freshness_stamps or {},
            fetched=len(items) - len(source_dirs),
            cache_repairs=frozenset(source_dirs) & reuse.cache_repairs if reuse else frozenset(),
        )

    def sync_prepared(self, selection: ModSelection, prepared: PreparedMods) -> ModSyncResult:
        """Activate a candidate that was prepared earlier, without downloading again."""
        if not selection.managed or tuple(selection.ids) != prepared.ids:
            raise ModsError(
                "the prepared mod set no longer matches the configured selection",
                hint="it will be discarded and downloaded again",
            )
        if not prepared.staging.is_dir():
            raise ModsError("the prepared staging directory is gone")
        generation, plan = self._finish(
            selection, prepared.items, prepared.skipped, prepared.staging,
            source_dirs=prepared.source_dirs, cache_repairs=prepared.cache_repairs,
        )
        if prepared.freshness_stamps:
            from .modcache import ModCache

            ModCache(self.paths, self.log).record_freshness(prepared.freshness_stamps, checked_at=time.time())
        self._write_state(result="activated", generation=generation, plan=plan, selection=selection)
        self.log.info(
            "mods: prepared candidate activated",
            generation=generation.generation_id,
            paks=len(generation.files),
            source=selection.source,
        )
        return ModSyncResult(
            generation=generation,
            plan=plan,
            selection=selection,
            skipped=prepared.skipped,
            state="activated",
            reused=len(prepared.source_dirs),
            fetched=prepared.fetched,
        )

    def scan_staging(self, ids: tuple[int, ...], staging: Path) -> tuple[tuple[StagedItem, ...], tuple[int, ...]]:
        """Scan staged paks, returning ``(items, missing_ids)`` without raising.

        Each pak is walked once, stat-ed once and hashed once; the digest is
        taken under an identity check so it describes stable bytes. Entries
        that are not regular files (symlinks, devices) are not paks and are
        never staged.
        """
        content_root = staging / "steamapps" / "workshop" / "content" / "440900"
        items: list[StagedItem] = []
        missing: list[int] = []
        for mod_id in ids:
            item_dir = content_root / str(mod_id)
            paks = _regular_paks(item_dir)
            if not paks:
                missing.append(mod_id)
                continue
            files = []
            seen: set[str] = set()
            for pak in paks:
                relative = str(pak.relative_to(item_dir))
                if not _confined(relative) or relative.casefold() in seen:
                    raise ModsError(f"invalid or ambiguous PAK name for Workshop item {mod_id}")
                seen.add(relative.casefold())
                digest, size = _hash_stable(pak)
                files.append(
                    ModFile(
                        mod_id=mod_id,
                        relative_path=relative,
                        sha256=digest,
                        size=size,
                    )
                )
            items.append(StagedItem(mod_id=mod_id, files=tuple(files)))
        return tuple(items), tuple(missing)

    # ---- diagnostics -----------------------------------------------------
    def diagnostics(self, *, verify_hashes: bool = False, names: dict[int, str] | None = None) -> dict[str, Any]:
        selection = self.settings.mods
        active = self.active_generation()
        names = names or {}
        entries: list[dict[str, object]] = []
        total_bytes = 0
        ids = list(active.ids) if active is not None and active.ids else list(selection.ids)
        active_items = active.items() if active is not None else {}
        directory = active.directory if active is not None else None
        for order, mod_id in enumerate(ids, start=1):
            item = active_items.get(mod_id)
            files = list(item.files) if item is not None else []
            missing: list[str] = []
            mismatched: list[str] = []
            checked = "not-materialised"
            if item is not None and directory is not None:
                checked = "recorded"
                for entry in files:
                    path = directory / str(mod_id) / entry.relative_path
                    if not path.is_file():
                        missing.append(entry.relative_path)
                        continue
                    if path.stat().st_size != entry.size:
                        mismatched.append(entry.relative_path)
                        continue
                    if verify_hashes and sha256_file(path) != entry.sha256:
                        mismatched.append(entry.relative_path)
                if missing:
                    checked = "missing"
                elif mismatched:
                    checked = "mismatch"
                elif verify_hashes:
                    checked = "verified"
            entries.append(
                {
                    "order": order,
                    "id": mod_id,
                    "name": names.get(mod_id, ""),
                    "files": len(files),
                    "bytes": sum(entry.size for entry in files),
                    "verification": checked,
                    "missing": missing,
                    "mismatched": mismatched,
                    "load_order": order,
                    "known_wrong_app": False,
                    "unavailable": False,
                }
            )
            total_bytes += sum(entry.size for entry in files)
        for mod_id in selection.ids:
            if mod_id not in ids:
                entries.append(
                    {
                        "order": len(entries) + 1,
                        "id": mod_id,
                        "name": names.get(mod_id, ""),
                        "files": 0,
                        "bytes": 0,
                        "verification": "not-materialised",
                        "missing": [],
                        "mismatched": [],
                        "load_order": len(entries) + 1,
                        "known_wrong_app": False,
                        "unavailable": False,
                    }
                )
        return {
            "mode": "managed" if selection.managed else "preserved",
            "source": selection.source,
            "collection_id": selection.collection_id,
            "generation": active.generation_id if active is not None else None,
            "generation_ids": list(active.ids) if active is not None else [],
            "directory": str(active.directory) if active is not None else None,
            "load_order": [entry["id"] for entry in entries],
            "mods": entries,
            "total_bytes": total_bytes,
            "last_check": read_mods_state(self.paths),
        }

    # ---- internals -------------------------------------------------------
    @staticmethod
    def _generation_from_line(line: str) -> str | None:
        """Extract the generation directory from a ``Z:/…`` modlist entry.

        Accepts both state-directory names: a modlist written by an older build
        still points into ``.conand``, and reading it correctly is what lets a
        restored backup or a half-migrated volume keep working.
        """
        from .layout import MODLIST_MARKERS

        text = line[2:] if line.upper().startswith("Z:") else line
        for marker in MODLIST_MARKERS:
            if marker in text:
                prefix, _, remainder = text.partition(marker)
                generation = remainder.split("/", 1)[0]
                if not generation:
                    return None
                return f"{prefix}{marker}{generation}"
        return None

    def _staging(self, prefix: str) -> Path:
        root = self.paths.staging_dir
        if not _plain_path(root):
            raise ModsError("unsafe Workshop staging directory")
        root.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix=f"{prefix}-", dir=root))

    def _fetch(
        self, ids: tuple[int, ...], staging: Path, *, verify: bool = False
    ) -> SteamError | None:
        """Ask SteamCMD for ``ids`` only. Returns the failure, never raises.

        Scanning is the caller's job: doing it here as well would hash the whole
        staging tree twice per sync, which on a 49-item pack is tens of
        gigabytes of pointless I/O.
        """
        if not ids:
            return None
        self.log.info("mods: downloading", count=len(ids))
        try:
            self._download(ids, staging, verify=verify)
        except SteamError as error:
            return error
        return None

    def _scan_final(
        self,
        ids: tuple[int, ...],
        staging: Path,
        reused: tuple[StagedItem, ...],
    ) -> tuple[tuple[StagedItem, ...], tuple[int, ...]]:
        """The complete staged set in requested order: delta, then reuse.

        Downloaded items are hashed from staging (that is fresh upstream
        content). Items that were already verified against a retained generation
        keep the descriptors proven during planning, so this whole sync hashes
        each reused byte at most once and never copies it through staging.

        A downloaded item always wins over a reused one: bytes SteamCMD just
        wrote are newer than a local copy, and a partial download that produced
        paks is still the authority for that item.
        """
        downloaded, _missing = self.scan_staging(ids, staging)
        fresh = {item.mod_id: item for item in downloaded}
        kept = {item.mod_id: item for item in reused}
        items: list[StagedItem] = []
        missing: list[int] = []
        for mod_id in ids:
            item = fresh.get(mod_id) or kept.get(mod_id)
            if item is None:
                missing.append(mod_id)
                continue
            items.append(item)
        return tuple(items), tuple(missing)

    def _apply_stage_policy(self, missing: tuple[int, ...], staged: tuple[StagedItem, ...]) -> None:
        """Shared by the download path and a pre-downloaded candidate."""
        if missing:
            if not (self.settings.mod_skip_unavailable and staged):
                raise ModsError(
                    "Workshop items did not produce any .pak files: " + ", ".join(map(str, missing)),
                    hint=(
                        "private or removed items cannot be downloaded anonymously; remove the "
                        "ids, or set MOD_SKIP_UNAVAILABLE=true to run the remaining items"
                    ),
                )
            self.log.warn(
                "mods: skipping unavailable Workshop items",
                items=", ".join(map(str, missing)),
            )
        if not staged and not self.settings.mod_allow_empty:
            raise ModsError(
                "no usable Workshop items were staged",
                hint="refusing to clear the active set; fix the ids or set MOD_ALLOW_EMPTY=true",
            )

    def _finish(
        self,
        selection: ModSelection,
        staged: tuple[StagedItem, ...],
        skipped: tuple[int, ...],
        staging: Path,
        *,
        source_dirs: dict[int, Path] | None = None,
        proven_files: VerifiedFiles | None = None,
        cache_repairs: frozenset[int] = frozenset(),
    ) -> tuple[Generation, ModPlan]:
        self._verify_pin(staged)
        active = self.active_generation()
        plan = build_plan(
            active,
            staged,
            source=selection.source,
            collection_id=selection.collection_id,
            skipped=skipped,
        )
        store = self._migrate_cache()
        generation = self._materialise(
            staged, staging, source_dirs=source_dirs, proven_files=proven_files
        )
        self._retain_items(store, generation, staged, source_dirs=source_dirs,
                           cache_repairs=cache_repairs)
        self._activate(generation.modlist_lines())
        self._record_cache(generation)
        self._prune(store)
        return generation, plan

    def _retain_items(
        self, store: WorkshopStore, generation: Generation, items: tuple[StagedItem, ...],
        *, source_dirs: dict[int, Path] | None, cache_repairs: frozenset[int] = frozenset(),
    ) -> None:
        # A download can establish a new current version. A local repair can
        # restore equivalent bytes and must leave a different current intact.
        build = self.steam.installed_build()
        try:
            for item in items:
                reused = source_dirs is not None and item.mod_id in source_dirs
                if not reused or item.mod_id in cache_repairs or store.lookup(item.mod_id) is None:
                    store.remember(generation, item, build=None if reused else build,
                                   replace_current=not reused)
        except OSError as error:
            raise ModsError(f"cannot retain Workshop content: {error}",
                            hint="check available disk space and cache permissions") from error

    def _migrate_cache(self) -> WorkshopStore:
        from .modcache import WorkshopStore

        store = WorkshopStore(self.paths, self.log)
        try:
            if not store.migrated:
                store.migrate(_local_sources(self.paths, self.active_generation()))
        except OSError as error:
            raise ModsError(f"cannot retain legacy Workshop content: {error}",
                            hint="check available disk space and cache permissions") from error
        return store

    def _record_cache(self, generation: Generation) -> None:
        """Index the generation that just became active as a reuse source."""
        from .modcache import ModCache

        try:
            ModCache(self.paths, self.log).record_generation(
                generation=generation.generation_id,
                items=tuple(generation.items().values()),
                build=self.steam.installed_build(),
                limit=self.settings.keep_generations,
            )
        except OSError as error:  # pragma: no cover - the index is best effort
            self.log.warn("mods: cannot index the activated generation", reason=str(error))

    def _verify_pin(self, staged: tuple[StagedItem, ...]) -> None:
        """Refuse to activate bytes that do not match ``MOD_LOCK_FILE``.

        The check runs after staging and before the first file is materialised,
        so a mismatch cannot disturb the generation that is currently active.
        """
        if not self.settings.mod_lock.enabled:
            return
        from .modlock import read_lock, verify_staged

        lock = read_lock(Path(self.settings.mod_lock.path))
        comparison = verify_staged(lock, staged)
        if comparison.matches:
            self.log.info("mods: staged set matches the pinned lockfile", generation=lock.generation)
            return
        problems = "; ".join(comparison.problems[:5]) or "unexplained mismatch"
        raise ModsError(
            f"the staged Workshop items do not match MOD_LOCK_FILE ({problems})",
            hint=(
                "the active generation is untouched; if the upstream change is wanted, "
                "take a new lock with `conand mods lock` and pin that file"
            ),
        )

    def _materialise(
        self,
        items: tuple[StagedItem, ...],
        staging: Path,
        *,
        source_dirs: dict[int, Path] | None = None,
        proven_files: VerifiedFiles | None = None,
    ) -> Generation:
        """Copy the staged bytes into the content-addressed generation directory.

        An existing target is reused only after its content hash proves it is
        the recorded bytes; a same-size modification is replaced, never
        accepted. Copies are digest-verified as they are written, and a
        generation that is already complete costs no writes at all.

        ``source_dirs`` names, per item, a retained generation that was already
        hash-verified during planning. Materialisation verifies new copies or
        reflinks directly from those sources without making staging copies.
        """
        files = tuple(entry for item in items for entry in item.files)
        generation_id = _generation_id(items)
        directory = self.paths.gens_dir / generation_id
        if not _plain_path(directory):
            raise ModsError("unsafe generation directory")
        directory.mkdir(parents=True, exist_ok=True)
        parents: set[Path] = set()
        sources = source_dirs or {}
        proven = proven_files or {}
        for item in items:
            retained = sources.get(item.mod_id)
            if retained == directory and all(_proof_still_applies(directory, entry, proven) for entry in item.files):
                # The verified bytes *are* the target: this generation is being
                # rebuilt as itself (a repair, or a no-op), so writing would
                # only rewrite identical bytes.
                continue
            for entry in item.files:
                target = directory / str(item.mod_id) / entry.relative_path
                if not _confined(entry.relative_path) or not _plain_path(target.parent):
                    raise ModsError(f"unsafe generation path for Workshop item {item.mod_id}")
                if target.parent not in parents:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    parents.add(target.parent)
                if _verified_target(target, entry):
                    continue
                source = (
                    staging
                    / "steamapps"
                    / "workshop"
                    / "content"
                    / "440900"
                    / str(item.mod_id)
                    / entry.relative_path
                )
                if not source.is_file() or source.is_symlink():
                    retained = sources.get(item.mod_id)
                    source = (
                        retained / str(item.mod_id) / entry.relative_path
                        if retained is not None
                        else None
                    )
                if source is None or not source.is_file() or source.is_symlink():
                    raise ModsError(f"staged file for {entry.mod_id} disappeared")
                _place_verified(source, target, entry, durable=True)

        generation = Generation(
            generation_id=generation_id,
            directory=directory,
            files=files,
            ids=tuple(item.mod_id for item in items),
        )
        _write_text_if_changed(
            directory / "manifest.json",
            json.dumps(generation.as_dict(), indent=2, sort_keys=True) + "\n",
            mode=0o640,
        )
        return generation

    def _activate(self, lines: list[str]) -> None:
        if not _plain_path(self.paths.mods_dir):
            raise ModsError("unsafe modlist directory")
        self.paths.mods_dir.mkdir(parents=True, exist_ok=True)
        body = "".join(f"{line}\n" for line in lines)
        _write_text_if_changed(self.paths.modlist, body, mode=0o640)

    def _prune(self, store: WorkshopStore) -> None:
        """Delete old generations, keeping the newest ``MOD_KEEP_GENERATIONS``.

        A generation referenced by a retained lockfile is never pruned: it is
        the rollback target. Workshop cache objects have their own lifetime.
        """
        if not self.paths.gens_dir.exists():
            return
        from .modlock import protected_generations

        pinned = protected_generations(self.paths)
        active = self.active_generation()
        entries = sorted(
            (path for path in self.paths.gens_dir.iterdir() if not path.is_symlink() and path.is_dir()),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        keep = max(1, self.settings.keep_generations)
        retained: list[Path] = []
        if active is not None:
            retained.append(active.directory)
        for path in entries:
            if len(retained) >= keep:
                break
            if path not in retained:
                retained.append(path)
        checked: dict[int, tuple[Generation, VerifiedFiles] | None] = {}
        for path in entries:
            if path in retained or path.name in pinned:
                continue
            generation = read_generation(path)
            if generation is not None and not store.can_discard_generation(generation, checked, commit=True):
                self.log.warn("mods: retaining generation without a verified Workshop cache replacement",
                              generation=path.name)
                continue
            self.log.info("mods: pruning generation", generation=path.name)
            shutil.rmtree(path, ignore_errors=True)

    def _write_state(
        self,
        *,
        result: str,
        generation: Generation | None,
        plan: ModPlan | None,
        error: str | None = None,
        selection: ModSelection | None = None,
    ) -> None:
        selection = selection or self.settings.mods
        payload = {
            "schema": STATE_SCHEMA,
            "updated_at": time.time(),
            "source": selection.source,
            "collection_id": selection.collection_id,
            "requested_ids": list(selection.ids),
            "result": result,
            "generation": generation.generation_id if generation is not None else None,
            "ids": list(generation.ids) if generation is not None else [],
            "plan": plan.as_dict() if plan is not None else None,
            "error": error,
        }
        try:
            write_text_atomic(
                self.paths.mods_state,
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                mode=0o640,
            )
        except OSError as write_error:  # pragma: no cover - diagnostics are best effort
            self.log.debug("cannot write mods state", error=str(write_error))


def read_active_generation(paths: Paths, *, require_exact: bool = False) -> Generation | None:
    """Read the generation referenced by the live modlist, if any."""
    if not paths.modlist.exists():
        return None
    try:
        lines = [
            line.strip() for line in paths.modlist.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
    except (OSError, ValueError):
        return None
    if not lines:
        state = read_mods_state(paths) or {}
        if state.get("generation") == "empty" and state.get("result") == "activated":
            return Generation("empty", paths.gens_dir / "empty", (), ())
        return None
    directories = {ModManager._generation_from_line(line) for line in lines}
    if not require_exact:
        directories.discard(None)
    if len(directories) != 1 or None in directories:
        return None
    directory = Path(directories.pop())
    if directory.parent not in (paths.gens_dir, paths.legacy_state_dir / "mods" / "gens"):
        return None
    generation = read_generation(directory)
    if generation is None or (require_exact and generation.modlist_lines() != lines):
        return None
    return generation


def read_mods_state(paths: Paths) -> dict[str, object] | None:
    if not paths.mods_state.is_file():
        return None
    try:
        data = json.loads(paths.mods_state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def record_mods_failure(
    paths: Paths,
    message: str,
    *,
    source: str,
    collection_id: int | None = None,
    requested_ids: tuple[int, ...] | None = None,
) -> None:
    """Persist a failure that happened before :class:`ModManager` could stage."""
    active = read_active_generation(paths, require_exact=True)
    payload = {
        "schema": STATE_SCHEMA,
        "updated_at": time.time(),
        "source": source,
        "collection_id": collection_id,
        "result": "failed",
        "generation": active.generation_id if active else None,
        "ids": list(active.ids) if active else [],
        "requested_ids": list(requested_ids) if requested_ids is not None else None,
        "plan": None,
        "error": message,
    }
    try:
        write_text_atomic(
            paths.mods_state,
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            mode=0o640,
        )
    except OSError:  # pragma: no cover - diagnostics are best effort
        return
