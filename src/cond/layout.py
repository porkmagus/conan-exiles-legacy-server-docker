"""Where container-managed runtime state lives, and how to move it there safely.

The runtime's state used to live in ``/conanexiles/.conand``. A leading dot made
it invisible in a file manager, which is exactly wrong for a directory an
operator has to inspect during an incident — crash reports, recovery journals,
mod generations and the quarantine ledger are all in there.

It now lives in ``/conanexiles/conand``, next to the game files, in plain sight.
The rename is a *migration*, not a new requirement:

* it runs automatically on the first start of a build that knows the new name,
* it preserves everything: mod generations, manifests, ``modlist.txt``,
  crash reports, recovery journals, locks, the reuse index, quarantine state,
* it never asks for a variable, a flag or an extra step, and it never makes the
  runtime re-download a Workshop item (the bytes are the same bytes, only the
  directory that holds them is named differently),
* it refuses to move a tree that a *running* server is using, so an old
  container is never pulled out from under itself,
* it never deletes an operator's data: if both directories exist the new one
  wins and the legacy one is left untouched with a warning.

``modlist.txt`` contains absolute paths (``Z:/conanexiles/conand/mods/gens/…``),
so the rename also rewrites that file — atomically, and only if it is unchanged
in meaning. Old backup archives, portable bundles and lockfiles keep working
because every reader accepts both directory names; only writers use the new one.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .fsutil import file_lock, lock_is_held

STATE_DIR_NAME = "conand"
LEGACY_STATE_DIR_NAME = ".conand"
# Both names, for readers that must accept a tree written by either build.
STATE_DIR_NAMES = (STATE_DIR_NAME, LEGACY_STATE_DIR_NAME)
MODLIST_MARKERS = tuple(f"/{name}/mods/gens/" for name in STATE_DIR_NAMES)

STATE_SCHEMA = 2


@dataclass
class MigrationReport:
    """What one layout check found and did. Never raises for a non-problem."""

    state_dir: Path
    migrated: bool = False
    legacy_present: bool = False
    current_present: bool = False
    modlist_rewritten: bool = False
    moved_entries: list[str] = field(default_factory=list)
    reason: str = ""
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "schema": STATE_SCHEMA,
            "state_dir": str(self.state_dir),
            "migrated": self.migrated,
            "legacy_present": self.legacy_present,
            "current_present": self.current_present,
            "modlist_rewritten": self.modlist_rewritten,
            "entries": list(self.moved_entries),
            "reason": self.reason,
            "warnings": list(self.warnings),
        }


def legacy_state_dir(root: Path) -> Path:
    return root / LEGACY_STATE_DIR_NAME


def state_dir_for(root: Path) -> Path:
    return root / STATE_DIR_NAME


def migration_lock(root: Path) -> Path:
    """One lock at the volume root, valid before and after the rename."""
    return root / f"{STATE_DIR_NAME}.lock"


def modlist_text_rewritten(body: str) -> tuple[str, int]:
    """Rewrite legacy state paths inside a modlist. Returns ``(text, changes)``.

    Only the exact directory segment is replaced, so a mod whose own path
    contains ``.conand`` is untouched (a pak path is not a runtime path).
    """
    changes = 0
    out_lines: list[str] = []
    for line in body.splitlines(keepends=True):
        replaced = line
        for name in STATE_DIR_NAMES[1:]:
            if f"/{name}/mods/gens/" in replaced:
                replaced = replaced.replace(f"/{name}/mods/gens/", f"/{STATE_DIR_NAME}/mods/gens/")
        if replaced != line:
            changes += 1
        out_lines.append(replaced)
    return "".join(out_lines), changes


def _busy(root: Path) -> bool:
    """True when a lifecycle owner on this volume is running.

    An old-image container has already migrated nothing and holds its lock
    inside the legacy tree; moving the tree underneath it would corrupt a live
    server, so this process keeps reading the legacy layout instead.
    """
    return any(lock_is_held(root / name / "locks" / "lifecycle.lock") for name in STATE_DIR_NAMES)


def _rewrite_modlist(paths_modlist: Path) -> tuple[bool, str]:
    """Point every ``Z:`` entry at the current state directory."""
    try:
        body = paths_modlist.read_text(encoding="utf-8")
    except OSError as error:  # pragma: no cover - best effort
        return False, f"cannot read {paths_modlist.name}: {error}"
    rewritten, changes = modlist_text_rewritten(body)
    if not changes:
        return False, ""
    from .ini import write_text_atomic

    try:
        write_text_atomic(paths_modlist, rewritten, mode=0o640)
    except OSError as error:
        return False, f"cannot rewrite {paths_modlist.name}: {error}"
    return True, ""


def migrate(
    root: Path,
    *,
    modlist: Path | None = None,
    log=None,
    busy_probe: Callable[[Path], bool] | None = None,
) -> MigrationReport:
    """Move ``<root>/.conand`` to ``<root>/conand`` when that is safe.

    Idempotent: calling it on an already migrated volume does one ``stat`` and
    rewrites nothing. Safe to call from the daemon, the CLI and a test.
    """
    current = state_dir_for(root)
    legacy = legacy_state_dir(root)
    report = MigrationReport(state_dir=current)
    report.current_present = current.exists()
    report.legacy_present = legacy.exists()

    if not report.legacy_present:
        if report.current_present:
            report.reason = "already on the visible layout"
        else:
            report.reason = "fresh volume"
        return report

    if report.current_present:
        # Both exist: never merge or delete. The visible one is authoritative;
        # the legacy tree is left exactly as the operator left it.
        report.reason = "both layouts present; using the visible one"
        report.warnings.append(
            f"{legacy} still exists and was left untouched; move anything still needed "
            f"out of it and remove it yourself once you are sure"
        )
        return report

    probe = busy_probe or _busy
    try:
        with file_lock(migration_lock(root), timeout=120.0):
            if probe(root):
                report.reason = "a running server is using the legacy layout"
                report.warnings.append(
                    "state directory was not migrated because a server started from an "
                    "older image is still running; restart the container and it will move "
                    "on the next start"
                )
                return report
            if not legacy.exists() or current.exists():
                report.current_present = current.exists()
                report.legacy_present = legacy.exists()
                report.reason = "layout already changed by another process"
                return report
            # Hold the legacy inode across the rename so an older process
            # already using that lock cannot overlap state adoption.
            with file_lock(legacy / "locks" / "lifecycle.lock", timeout=0):
                try:
                    legacy.rename(current)
                except OSError as error:
                    report.reason = f"cannot rename {legacy.name}: {error.strerror or error}"
                    report.warnings.append(report.reason)
                    return report
                report.migrated = True
                report.reason = "moved the legacy state directory to the visible name"
                report.moved_entries = sorted(
                    entry.name for entry in current.iterdir() if not entry.is_symlink()
                )
                if modlist is not None and not any(
                    (current / journal).exists() for journal in ("world-apply.json", "portable-import.json")
                ):
                    rewritten, warning = _rewrite_modlist(modlist)
                    report.modlist_rewritten = rewritten
                    if warning:
                        report.warnings.append(warning)
    except TimeoutError:
        report.reason = "layout migration lock or lifecycle lock is busy"
        return report

    if log is not None:
        log.info(
            "runtime state directory migrated",
            **{"from": str(legacy), "to": str(current)},
            entries=len(report.moved_entries),
            modlist_rewritten=report.modlist_rewritten,
        )
    return report


def repair_modlist(modlist: Path, log=None) -> bool:
    """Self-heal modlist paths after a restore or a half-applied migration."""
    rewritten, warning = _rewrite_modlist(modlist)
    if rewritten and log is not None:
        log.info("modlist paths updated to the current state directory", path=str(modlist))
    if warning and log is not None:  # pragma: no cover - best effort
        log.warn("cannot rewrite modlist paths", reason=warning)
    return rewritten


def pick_state_dir(root: Path) -> Path:
    """The directory a reader should use, preferring the visible one.

    Read-only and non-mutating: it never creates or moves anything, so a status
    command can never change a volume.
    """
    for name in STATE_DIR_NAMES:
        candidate = root / name
        if candidate.exists():
            return candidate
    return state_dir_for(root)
