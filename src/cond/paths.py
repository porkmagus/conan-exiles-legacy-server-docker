"""Filesystem layout for the Legacy container.

Every path the runtime touches is derived here so tests can point the whole
tree at a temporary directory (``CONAND_ROOT``) without monkeypatching module
globals. The default layout matches the published image:

    /conanexiles      game install + Saved (persistent volume)
    /wine             WINEPREFIX (persistent volume)
    /backups          world archives (persistent volume)
    /run/conand       runtime state for HEALTHCHECK / status (tmpfs)
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import EXE_REL, MANIFEST_REL

# Which directory name this process resolved for a given volume root. A process
# that could not migrate (a server started from an older image is still using
# the legacy tree) must keep reading that one instead of inventing an empty one.
_LAYOUT: dict[str, str] = {}


def _path_from_env(name: str, default: str) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser() if value else Path(default)


@dataclass(frozen=True)
class Paths:
    """Resolved filesystem paths, optionally scoped to a legacy userdir instance."""

    root: Path
    wine: Path
    backups: Path
    run: Path
    instance: str | None = None

    # ---- constructors -------------------------------------------------
    @classmethod
    def from_env(cls, instance: str | None = None) -> Paths:
        return cls(
            root=_path_from_env("CONAND_ROOT", "/conanexiles"),
            wine=_path_from_env("CONAND_WINE", "/wine"),
            backups=_path_from_env("CONAND_BACKUPS", "/backups"),
            run=_path_from_env("CONAND_RUN", "/run/conand"),
            instance=instance or os.environ.get("CONANEXILES_INSTANCENAME") or None,
        )

    # ---- game install -------------------------------------------------
    @property
    def game_dir(self) -> Path:
        return self.root / "ConanSandbox"

    @property
    def exe(self) -> Path:
        return self.root / EXE_REL

    @property
    def steamapps(self) -> Path:
        return self.root / "steamapps"

    @property
    def manifest(self) -> Path:
        return self.root / MANIFEST_REL

    @property
    def workshop(self) -> Path:
        from . import WORKSHOP_APP_ID

        return self.steamapps / "workshop" / "content" / str(WORKSHOP_APP_ID)

    # ---- saves and configuration --------------------------------------
    @property
    def sandbox(self) -> Path:
        """Directory holding Saved/ for the active instance."""
        if self.instance:
            return self.game_dir / self.instance
        return self.game_dir

    @property
    def saved_dir(self) -> Path:
        return self.sandbox / "Saved"

    @property
    def config_dir(self) -> Path:
        return self.saved_dir / "Config" / "WindowsServer"

    @property
    def mods_dir(self) -> Path:
        return self.game_dir / "Mods"

    @property
    def modlist(self) -> Path:
        return self.mods_dir / "modlist.txt"

    # ---- runtime state -------------------------------------------------
    @property
    def state_dir(self) -> Path:
        """Container-managed runtime state, in plain sight next to the game.

        ``/conanexiles/conand``. A volume created before this name existed is
        migrated by :meth:`ensure`; until that has run for this process the
        property falls back to whichever directory actually exists, so a reader
        never invents an empty tree beside a real one.
        """
        from .layout import pick_state_dir

        chosen = _LAYOUT.get(str(self.root))
        if chosen:
            return self.root / chosen
        return pick_state_dir(self.root)

    @property
    def legacy_state_dir(self) -> Path:
        """The pre-rename ``.conand`` directory, for migration and repair."""
        from .layout import legacy_state_dir

        return legacy_state_dir(self.root)


    @property
    def locks_dir(self) -> Path:
        return self.state_dir / "locks"

    @property
    def gens_dir(self) -> Path:
        return self.state_dir / "mods" / "gens"

    @property
    def staging_dir(self) -> Path:
        return self.state_dir / "mods" / "staging"

    @property
    def mod_cache_index(self) -> Path:
        """Bounded reuse index: which verified paks already exist on this volume.

        It holds no pak bytes of its own — only the identity of retained
        generations — so it costs no extra volume and cannot become a second
        copy of the Workshop content. See :mod:`cond.modcache`.
        """
        return self.state_dir / "mods" / "cache" / "index.json"

    @property
    def install_script(self) -> Path:
        return self.state_dir / "install.txt"

    @property
    def update_journal(self) -> Path:
        return self.state_dir / "update.json"

    @property
    def marker(self) -> Path:
        """Records the build id that was verified as installed and launchable."""
        return self.root / ".legacy-build"

    @property
    def state_file(self) -> Path:
        return self.run / "state.json"

    @property
    def health_file(self) -> Path:
        return self.run / "health.json"

    @property
    def install_state(self) -> Path:
        """Marks that a first install completed, so restarts skip staging work."""
        return self.state_dir / "install-state.json"

    @property
    def collection_cache(self) -> Path:
        """Last validated Workshop collection resolution (preview/diagnostics only)."""
        return self.state_dir / "collection-cache.json"

    @property
    def mods_state(self) -> Path:
        """Outcome of the last managed-mod operation, for read-only diagnostics."""
        return self.state_dir / "mods-state.json"

    @property
    def modlocks_dir(self) -> Path:
        """Retained hash locks: they pin generations against cleanup."""
        return self.state_dir / "mod-locks"

    @property
    def maintenance_state(self) -> Path:
        """Last handled restart slot, so a reboot cannot replay an overdue restart."""
        return self.state_dir / "maintenance.json"

    @property
    def maintenance_request(self) -> Path:
        """Operator request file consumed by the running daemon (service-user owned)."""
        return self.state_dir / "maintenance-request.json"

    # ---- v1.2 subsystems ----------------------------------------------
    @property
    def remote_queue(self) -> Path:
        """Durable journal for pending/completed remote uploads."""
        return self.state_dir / "remote-queue.json"

    @property
    def remote_work(self) -> Path:
        """Bounded working directory for encryption and downloads (on /backups)."""
        return self.backups / ".remote"

    @property
    def crash_state(self) -> Path:
        """Persisted crash-loop brake, so an external restart cannot reset it."""
        return self.state_dir / "crash-state.json"

    def ensure(self, *, log=None) -> Paths:
        """Create the layout, migrating a legacy ``.conand`` tree first.

        The migration runs before anything is created or read, so a volume from
        an older build is moved exactly once and no directory is ever written
        in two places. It is idempotent and never raises: a volume that cannot
        be migrated (a running server from an older image) keeps its old
        layout for this process and the next start moves it.
        """
        from .layout import STATE_DIR_NAME, STATE_DIR_NAMES, migrate

        try:
            report = migrate(self.root, modlist=self.modlist, log=log)
        except OSError:  # pragma: no cover - a read-only or unusual volume
            report = None
        if report is not None:
            if report.migrated:
                _LAYOUT[str(self.root)] = STATE_DIR_NAME
            elif report.legacy_present and not report.current_present:
                _LAYOUT[str(self.root)] = STATE_DIR_NAMES[1]
            else:
                _LAYOUT[str(self.root)] = STATE_DIR_NAME
        for path in (
            self.root,
            self.game_dir,
            self.state_dir,
            self.locks_dir,
            self.staging_dir,
            self.gens_dir,
            self.run,
        ):
            path.mkdir(parents=True, exist_ok=True)
        # A modlist can still name the legacy directory: after a restore from an
        # archive written by an older build, after an interrupted migration, or
        # when an operator moved the tree by hand. One cheap read fixes it, and
        # the game must never be launched with paths that do not resolve.
        try:
            from .layout import repair_modlist

            if self.modlist.is_file():
                repair_modlist(self.modlist, log)
        except OSError:  # pragma: no cover - best effort
            pass
        return self
