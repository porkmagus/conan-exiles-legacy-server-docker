"""Bounded, mutable reuse index for Workshop content that is already on disk.

Why this exists: every ``ModManager.sync`` used to download the whole selected
pack into a fresh staging tree and only *then* notice that the resulting bytes
were identical to the generation already active. A 49-50 mod server therefore
re-downloaded tens of gigabytes on every container start, and a scheduled change
check did it again on the update cadence.

The index is deliberately *not* a second copy of the paks. It records the exact
identity of every ``.pak`` a Workshop item produced — path, size, SHA-256 — and
which immutable generation holds those bytes. Reuse then means "copy these
already-verified bytes back into staging", never "trust a directory name". That
keeps the disk cost at zero, keeps the persistent volume layout unchanged
(``/conanexiles`` only) and makes the bootstrap path honest: the first start
after an upgrade indexes the generations that are *already retained* on the
volume, so an operator pays no extra full-pack download to populate it.

Two different facts are kept apart on purpose:

``verified_at``
    When these exact bytes were hashed locally. Reuse needs only this.
``checked_at`` / ``time_updated``
    When Steam's public metadata last reported the item, and what it reported.
    That is a change *hint* for the next download decision — it is never proof
    that the bytes are current, and a missing value means "freshness unknown".

The index is mutable state, so it has its own lock and never shares a lock with
``steam.lock`` (which serialises SteamCMD). It is written atomically and is
disposable: a corrupt or unreadable index is treated as empty, which costs a
download but never activates anything unverified.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ModsError
from .fsutil import file_lock
from .ini import write_text_atomic
from .log import Logger
from .mods import (
    Generation,
    ModFile,
    StagedItem,
    _confined,
    _place_verified,
    _plain_path,
    _regular_paks,
    _verified_target,
    _verify_item,
    generation_id_for,
)
from .paths import Paths

CACHE_SCHEMA = 1
CACHE_KIND = "conand-workshop-cache"

# Bounded on purpose: the index is small (a few hundred bytes per item) but it
# must not grow without limit if an operator cycles through many selections.
MAX_ITEMS = 1024
MAX_GENERATIONS = 16

PROVENANCE_DOWNLOAD = "download"
PROVENANCE_GENERATION = "generation"


def _confine(relative: str) -> str | None:
    """Return ``relative`` when it is a plain confined path, else ``None``.

    A manifest is data on disk: it may have been edited, or written by an older
    runtime. Anything absolute, a ``..`` segment or a drive prefix is refused,
    so the index can never point the staging copy outside the volume.
    """
    if not relative or relative.startswith(("/", "\\")):
        return None
    if len(relative) > 1 and relative[1] == ":":
        return None
    parts = relative.replace("\\", "/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return relative


@dataclass(frozen=True)
class CacheItem:
    """Identity of one Workshop item's paks plus where the verified bytes live."""

    mod_id: int
    files: tuple[ModFile, ...]
    generation: str
    verified_at: float = 0.0
    provenance: str = PROVENANCE_DOWNLOAD
    checked_at: float = 0.0
    time_updated: int | None = None
    build: str | None = None

    @property
    def size(self) -> int:
        return sum(entry.size for entry in self.files)

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.mod_id,
            "generation": self.generation,
            "provenance": self.provenance,
            "verified_at": round(self.verified_at, 3),
            "checked_at": round(self.checked_at, 3),
            "time_updated": self.time_updated,
            "build": self.build,
            "files": [
                {"path": entry.relative_path, "sha256": entry.sha256, "size": entry.size}
                for entry in self.files
            ],
        }

    @classmethod
    def from_dict(cls, raw: object) -> CacheItem | None:
        if not isinstance(raw, dict):
            return None
        try:
            mod_id = int(raw["id"])
            generation = str(raw["generation"])
        except (KeyError, TypeError, ValueError):
            return None
        if mod_id <= 0 or not generation:
            return None
        files_raw = raw.get("files")
        if not isinstance(files_raw, list) or not files_raw:
            return None
        files: list[ModFile] = []
        for entry in files_raw:
            if not isinstance(entry, dict):
                return None
            try:
                relative = _confine(str(entry["path"]))
                digest = str(entry["sha256"])
                size = int(entry["size"])
            except (KeyError, TypeError, ValueError):
                return None
            if relative is None or size < 0:
                return None
            if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
                return None
            files.append(ModFile(mod_id=mod_id, relative_path=relative, sha256=digest, size=size))
        time_updated = raw.get("time_updated")
        return cls(
            mod_id=mod_id,
            files=tuple(files),
            generation=generation,
            verified_at=float(raw.get("verified_at") or 0.0),
            provenance=str(raw.get("provenance") or PROVENANCE_DOWNLOAD),
            checked_at=float(raw.get("checked_at") or 0.0),
            time_updated=int(time_updated) if isinstance(time_updated, int) else None,
            build=str(raw["build"]) if raw.get("build") else None,
        )


@dataclass
class CacheIndex:
    """The whole index: newest item identity per mod id, plus pinned generations."""

    items: dict[int, CacheItem] = field(default_factory=dict)
    generations: tuple[str, ...] = ()
    schema: int = CACHE_SCHEMA

    def get(self, mod_id: int) -> CacheItem | None:
        return self.items.get(mod_id)

    def as_dict(self) -> dict[str, object]:
        return {
            "schema": self.schema,
            "kind": CACHE_KIND,
            "updated_at": round(time.time(), 3),
            "generations": list(self.generations),
            "items": [self.items[mod_id].as_dict() for mod_id in sorted(self.items)],
        }


class ModCache:
    """Read/write access to the reuse index, always under its own file lock."""

    def __init__(self, paths: Paths, log: Logger) -> None:
        self.paths = paths
        self.log = log

    # ---- locations -------------------------------------------------------
    @property
    def path(self) -> Path:
        return self.paths.mod_cache_index

    @property
    def lock_path(self) -> Path:
        return self.paths.locks_dir / "modcache.lock"

    # ---- read ------------------------------------------------------------
    def load(self, *, bootstrap: bool = True) -> CacheIndex:
        """Read the index; fall back to indexing retained generations.

        The fallback is the upgrade path: an operator who already has verified
        generations on the volume gets a populated index without downloading
        anything, and without having to delete or rebuild a single pak.
        """
        index = self._read()
        if index is not None and index.items:
            return index
        if not bootstrap:
            return index or CacheIndex()
        indexed = self.index_retained_generations()
        if indexed.items:
            self.log.info(
                "mods: reuse index bootstrapped from retained generations",
                items=len(indexed.items),
                generations=len(indexed.generations),
            )
        return indexed

    def _read(self) -> CacheIndex | None:
        if not self.path.is_file():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("schema") != CACHE_SCHEMA:
            return None
        items: dict[int, CacheItem] = {}
        raw_items = data.get("items")
        if isinstance(raw_items, list):
            for raw in raw_items:
                try:
                    item = CacheItem.from_dict(raw)
                except (ValueError, TypeError, OverflowError):
                    continue
                if item is not None:
                    items[item.mod_id] = item
        generations = data.get("generations")
        return CacheIndex(
            items=items,
            generations=tuple(
                name for name in generations
                if isinstance(name, str) and re.fullmatch(r"[0-9a-f]{12}", name)
            ) if isinstance(generations, list) else (),
        )

    def index_retained_generations(self) -> CacheIndex:
        """Index every generation on the volume that proofs its own identity.

        Only the manifest is read (a few KiB). Nothing is hashed here: the
        manifest's ``files`` list is what the copy verifies against later, so a
        lying manifest cannot smuggle bytes into a generation — it can only
        produce a rejected reuse.
        """
        index = CacheIndex()
        directory = self.paths.gens_dir
        if not directory.is_dir():
            return index
        candidates: list[tuple[float, Path]] = []
        for entry in directory.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            if not (entry / "manifest.json").is_file():
                continue
            try:
                candidates.append((entry.stat().st_mtime, entry))
            except OSError:  # pragma: no cover - a vanished entry is not indexed
                continue
        # Newest first: the most recently activated generation wins a mod id.
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        seen: set[int] = set()
        generations: list[str] = []
        for _mtime, entry in candidates:
            if len(generations) >= MAX_GENERATIONS:
                break
            parsed = _read_generation_manifest(entry)
            if parsed is None:
                continue
            generation_id, files = parsed
            if generation_id != entry.name:
                # A directory whose name is not its content hash is not an
                # immutable generation; never index it.
                continue
            generations.append(generation_id)
            for mod_id, item_files in _group(files).items():
                if mod_id in seen:
                    continue
                seen.add(mod_id)
                index.items[mod_id] = CacheItem(
                    mod_id=mod_id,
                    files=item_files,
                    generation=generation_id,
                    verified_at=0.0,
                    provenance=PROVENANCE_GENERATION,
                )
        index.generations = tuple(generations)
        return index

    # ---- write -----------------------------------------------------------
    def record_generation(
        self,
        *,
        generation: str,
        items: tuple[Any, ...],
        build: str | None = None,
        checked_at: float | None = None,
        time_updated: dict[int, int] | None = None,
        provenance: str = PROVENANCE_DOWNLOAD,
        limit: int = MAX_GENERATIONS,
    ) -> None:
        """Remember the verified identity of a freshly activated generation.

        Written after activation, so the index never describes bytes that were
        not committed. Failures are logged and swallowed: a broken cache costs a
        download, it must never fail a start.
        """
        try:
            with file_lock(self.lock_path, timeout=30.0):
                index = self._read() or CacheIndex()
                now = time.time()
                for item in items:
                    files = tuple(getattr(item, "files", ()) or ())
                    mod_id = int(getattr(item, "mod_id", 0))
                    if mod_id <= 0 or not files:
                        continue
                    prior = index.get(mod_id)
                    stamp = (time_updated or {}).get(mod_id)
                    if stamp is None and prior is not None and prior.files == files:
                        stamp = prior.time_updated
                    index.items[mod_id] = CacheItem(
                        mod_id=mod_id,
                        files=files,
                        generation=generation,
                        verified_at=now,
                        provenance=provenance,
                        checked_at=checked_at or now,
                        time_updated=stamp,
                        build=build,
                    )
                index.generations = _bounded_generations(index, generation, limit)
                self._write(index)
        except (OSError, TimeoutError) as error:  # pragma: no cover - best effort
            self.log.warn("mods: cannot update the reuse index", reason=str(error))

    def record_freshness(self, stamps: dict[int, int], *, checked_at: float) -> None:
        """Store the upstream ``time_updated`` hints a check just observed."""
        if not stamps:
            return
        try:
            with file_lock(self.lock_path, timeout=30.0):
                index = self._read()
                if index is None:
                    return
                changed = False
                for mod_id, stamp in stamps.items():
                    item = index.items.get(mod_id)
                    if item is None or item.time_updated == stamp:
                        continue
                    index.items[mod_id] = CacheItem(
                        mod_id=item.mod_id,
                        files=item.files,
                        generation=item.generation,
                        verified_at=item.verified_at,
                        provenance=item.provenance,
                        checked_at=checked_at,
                        time_updated=stamp,
                        build=item.build,
                    )
                    changed = True
                if changed:
                    self._write(index)
        except (OSError, TimeoutError) as error:  # pragma: no cover - best effort
            self.log.debug("mods: cannot store freshness hints", reason=str(error))

    def _write(self, index: CacheIndex) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(
            self.path,
            json.dumps(index.as_dict(), indent=2, sort_keys=True) + "\n",
            mode=0o640,
        )

    # ---- retention -------------------------------------------------------
    def protected_generations(self, *, limit: int = MAX_GENERATIONS) -> set[str]:
        """Generations the cleanup path must keep: they are a reuse source.

        Bounded by ``limit`` so the cache can never keep more generations alive
        than the operator's retention budget already allows.
        """
        index = self._read()
        if index is None:
            return set()
        pinned = list(index.generations)
        protected = {name for name in pinned[:_limit(limit)] if name}
        # Every item's generation is a candidate only while it is pinned.
        protected |= {
            item.generation
            for item in index.items.values()
            if item.generation and item.generation in protected
        }
        return protected


def _bounded_generations(index: CacheIndex, generation: str, limit: int) -> tuple[str, ...]:
    """Order pinned generations newest-first and bound how many are pinned.

    The bound is the operator's existing ``MOD_KEEP_GENERATIONS`` budget, not a
    new setting: pinning more generations than that would silently overrule a
    retention decision the operator already made, and grow the volume instead of
    shrinking it. Items whose generation has been pruned are downloaded again.
    """
    ordered = [generation]
    for existing in index.generations:
        if existing and existing not in ordered:
            ordered.append(existing)
    # Only generations that still back an item are worth pinning.
    live = {item.generation for item in index.items.values()}
    kept = [name for name in ordered if name in live]
    if generation in live and generation not in kept:
        kept.insert(0, generation)
    return tuple(kept[: max(1, min(limit, MAX_GENERATIONS))])


def _read_generation_manifest(directory: Path) -> tuple[str, tuple[ModFile, ...]] | None:
    """Parse one ``manifest.json`` into ``(content hash, files)``."""
    try:
        data = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    raw_files = data.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        return None
    files: list[ModFile] = []
    for entry in raw_files:
        if not isinstance(entry, dict):
            return None
        try:
            mod_id = int(entry["id"])
            relative = _confine(str(entry["path"]))
            digest = str(entry["sha256"])
            size = int(entry["size"])
        except (KeyError, TypeError, ValueError):
            return None
        if mod_id <= 0 or relative is None or size < 0:
            return None
        files.append(ModFile(mod_id=mod_id, relative_path=relative, sha256=digest, size=size))
    return generation_id_for(tuple(files)), tuple(files)


def _group(files: tuple[ModFile, ...]) -> dict[int, tuple[ModFile, ...]]:
    grouped: dict[int, list[ModFile]] = {}
    for entry in files:
        grouped.setdefault(entry.mod_id, []).append(entry)
    return {mod_id: tuple(entries) for mod_id, entries in grouped.items()}

def _limit(value: int) -> int:
    return max(1, min(int(value), MAX_GENERATIONS))


class WorkshopStore:
    """Durable item content. Generation retention never touches this tree.

    The per-item record is the commit point. A crash can leave unreferenced
    content, which is safe to keep until an offline administrative prune.
    """

    def __init__(self, paths: Paths, log: Logger) -> None:
        self.root = paths.mod_cache_index.parent / "content" / "440900"
        self.log = log

    def _record(self, mod_id: int) -> Path:
        return self.root / str(mod_id) / "current.json"

    def _directory(self, item: StagedItem) -> Path:
        return self._record(item.mod_id).parent / item.digest

    def lookup(self, mod_id: int) -> tuple[Generation, StagedItem] | None:
        record = self._record(mod_id)
        if not _plain_path(record) or not record.is_file():
            return None
        try:
            with record.open(encoding="utf-8") as handle:
                raw = json.loads(handle.read(1024 * 1024 + 1))
            if raw.get("app") != 440900 or raw.get("schema") != 1:
                return None
            parsed = CacheItem.from_dict(raw)
        except (OSError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
            return None
        if parsed is None or parsed.mod_id != mod_id:
            return None
        item = StagedItem(mod_id, parsed.files)
        if raw.get("object") != item.digest or any(not _confined(name) for name in item.names):
            return None
        if len({name.casefold() for name in item.names}) != len(item.names):
            return None
        directory = self._directory(item)
        return Generation(item.digest, directory, item.files, (mod_id,)), item

    def remember(
        self, generation: Generation, item: StagedItem, *, build: str | None,
    ) -> None:
        directory = self._directory(item)
        current = self.lookup(item.mod_id)
        if current is not None and current[1] == item and _verify_item(*current) is None:
            return
        for entry in item.files:
            source = generation.directory / str(item.mod_id) / entry.relative_path
            target = directory / str(item.mod_id) / entry.relative_path
            if not _plain_path(source) or not _plain_path(target.parent):
                raise ModsError(f"unsafe path while retaining Workshop item {item.mod_id}")
            target.parent.mkdir(parents=True, exist_ok=True)
            if not _verified_target(target, entry):
                _place_verified(source, target, entry, durable=True)
        # Persist all directory entries back to the existing state root before
        # committing the pointer. Each PAK was fsynced before its rename.
        for parent in {parent for entry in item.files
                       for parent in (directory / str(item.mod_id) / entry.relative_path).parents
                       if parent == self.root.parent or self.root.parent in parent.parents}:
            _sync_directory(parent)
        write_text_atomic(
            self._record(item.mod_id),
            json.dumps({
                **CacheItem(
                    item.mod_id, item.files, generation.generation_id,
                    verified_at=time.time(), provenance=PROVENANCE_GENERATION, build=build,
                ).as_dict(),
                "schema": 1, "app": 440900, "object": item.digest,
            }) + "\n",
        )
        _sync_directory(self._record(item.mod_id).parent)

    @property
    def migrated(self) -> bool:
        marker = self.root / ".migration-v1"
        return _plain_path(marker) and marker.is_file()

    def migrate(self, generations: list[Generation], *, build: str | None) -> None:
        """Adopt all surviving items before rollback history can be pruned."""
        marker = self.root / ".migration-v1"
        if not _plain_path(marker):
            raise ModsError("unsafe Workshop cache path")
        if marker.is_file():
            return
        seen: set[int] = set()
        for generation in generations:
            for item in generation.items_in_order():
                if item.mod_id in seen:
                    continue
                if self.lookup(item.mod_id) is not None:
                    seen.add(item.mod_id)
                    continue
                reason = _verify_item(generation, item)
                if reason is not None:
                    self.log.warn("mods: skipping damaged legacy cache source", mod_id=item.mod_id, reason=reason)
                    continue
                self.remember(generation, item, build=build)
                seen.add(item.mod_id)
        write_text_atomic(marker, "complete\n")
        _sync_directory(self.root)
        _sync_directory(self.root.parent)
        _sync_directory(self.root.parent.parent)
        _sync_directory(self.root.parent.parent.parent)

    def report(self, *, prune: bool = False) -> dict[str, object]:
        """Inventory the store and optionally remove superseded item versions.

        Caller must hold the volume lifecycle lock for deletion. If a pointer
        is damaged, retain its objects for recovery. No current item is evicted.
        """
        items = references = logical = allocated = candidates = candidate_bytes = removed = 0
        if not _plain_path(self.root):
            raise ModsError("unsafe Workshop cache path")
        for slot in self.root.iterdir() if self.root.is_dir() else ():
            if not slot.name.isascii() or not slot.name.isdecimal() or slot.is_symlink() or not slot.is_dir():
                continue
            current = self.lookup(int(slot.name))
            if current is not None:
                items += 1
                references += len(current[1].files)
            verified: bool | None = None
            for directory in slot.iterdir():
                if len(directory.name) != 64 or any(char not in "0123456789abcdef" for char in directory.name):
                    continue
                if directory.is_symlink() or not directory.is_dir():
                    continue
                size = 0
                for pak in _regular_paks(directory):
                    info = pak.lstat()
                    size += info.st_size
                    allocated += info.st_blocks * 512
                logical += size
                if current is None or current[0].directory == directory:
                    continue
                if verified is None:
                    verified = _verify_item(*current) is None
                if not verified:
                    continue
                candidates += 1
                candidate_bytes += size
                if prune:
                    shutil.rmtree(directory)
                    _sync_directory(slot)
                    removed += 1
        return {
            "items": items, "current_pak_references": references, "logical_bytes": logical,
            "allocated_bytes": allocated, "cleanup_candidates": candidates,
            "cleanup_candidate_bytes": candidate_bytes, "removed": removed,
        }


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
