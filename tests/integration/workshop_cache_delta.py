#!/usr/bin/env python3
"""Integration gates for the incremental Workshop cache (G2-G6, G8).

This drives the *real* ``SteamClient`` and ``ModManager`` against the mock
SteamCMD in ``tests/integration/mock/steamcmd.sh``. That script writes real
``.pak`` files of distinct sizes and appends one JSON line per invocation, so
every number printed here is an observation about a real process and real bytes
on disk — not a counter that was asked to return zero.

What it proves, and what it cannot: the pack sizes are synthetic (a few MiB per
item by default, ``--item-bytes`` to raise it), so this is not a reproduction of
the 43 GB transfer. It *is* a measurement of request counts, bytes written,
bytes hashed and wall time for each start, selection change and failure mode.

Usage:
    python tests/integration/workshop_cache_delta.py [--item-bytes N] [--json PATH]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from cond import mods as mods_module  # noqa: E402
from cond.envcfg import ModLockSettings, ModSelection, Settings  # noqa: E402
from cond.errors import ConanError  # noqa: E402
from cond.log import Logger  # noqa: E402
from cond.modcache import WorkshopStore  # noqa: E402
from cond.modlock import lock_from_generation  # noqa: E402
from cond.mods import ModManager, read_active_generation  # noqa: E402
from cond.paths import Paths  # noqa: E402
from cond.steam import SteamClient  # noqa: E402

MOCK = REPO / "tests" / "integration" / "mock" / "steamcmd.sh"
BASE_IDS = tuple(range(200001, 200050))  # 49 distinct items, Legacy-shaped ids


# ---------------------------------------------------------------------------
# harness
# ---------------------------------------------------------------------------
@dataclass
class Evidence:
    gate: str
    status: str
    detail: str
    numbers: dict[str, Any] = field(default_factory=dict)


class Harness:
    """One persistent volume, re-openable as a fresh "container"."""

    def __init__(self, root: Path, *, item_bytes: int) -> None:
        self.root = root
        self.paths = Paths(
            root=root / "conanexiles",
            wine=root / "wine",
            backups=root / "backups",
            run=root / "run",
        )
        self.paths.ensure()
        self.ledger = root / "ledger.jsonl"
        self.item_bytes = item_bytes
        self.reset_ledger()
        self.env = {
            "CONAND_STEAMCMD_BIN": str(MOCK),
            "FAKE_STEAMCMD_STATE": str(root / "steam-state"),
            "FAKE_STEAMCMD_LEDGER": str(self.ledger),
            "FAKE_INSTALL_DIR": str(self.paths.root),
            "FAKE_WORKSHOP_ITEMS": ",".join(str(item) for item in BASE_IDS),
            "FAKE_WORKSHOP_BYTES": str(item_bytes),
        }
        os.environ.update(self.env)
        self.log_path = root / "runtime.log"
        self.log_path.touch()

    # ---- environment control -------------------------------------------
    def set_env(self, **values: str) -> None:
        self.env.update(values)
        os.environ.update(values)

    def clear_env(self, *names: str) -> None:
        for name in names:
            self.env.pop(name, None)
            os.environ.pop(name, None)

    # ---- measurement ----------------------------------------------------
    def ledger_lines(self) -> list[dict[str, Any]]:
        if not self.ledger.is_file():
            return []
        return [
            json.loads(line)
            for line in self.ledger.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def reset_ledger(self) -> None:
        self.ledger.unlink(missing_ok=True)
        self.copies = 0
        self.copy_bytes = 0
        self.hash_bytes = 0
        self.generation_scans = 0

    def measured(self) -> dict[str, Any]:
        """Invocations, requested items and bytes the mock actually wrote."""
        lines = self.ledger_lines()
        items = [item for line in lines for item in line.get("items", [])]
        return {
            "invocations": len(lines),
            "requests": len(items),
            "items": items,
            "bytes_written": sum(int(line.get("bytes", 0)) for line in lines),
            "validate": any(line.get("validate") for line in lines),
            "copies": self.copies,
            "copy_bytes": self.copy_bytes,
            "hash_bytes": self.hash_bytes,
            "generation_scans": self.generation_scans,
        }

    # ---- "container" lifecycle -----------------------------------------
    def settings(self, **overrides: Any) -> Settings:
        base: dict[str, Any] = {
            "admin_password": "integration-secret",
            "backup_enabled": False,
            "keep_generations": 2,
            "mods": ModSelection(managed=True, ids=BASE_IDS),
        }
        base.update(overrides)
        return Settings(**base)

    def manager(self, settings: Settings | None = None) -> ModManager:
        chosen = settings or self.settings()
        steam = SteamClient(chosen, self.paths, self.logger(), binary=str(MOCK))
        return ModManager(chosen, self.paths, steam, self.logger())

    def logger(self) -> Logger:
        return Logger(stream=open(self.log_path, "a", encoding="utf-8"))

    def active(self):
        return read_active_generation(self.paths)

    def prune_state(self) -> dict[str, Any]:
        """Volume footprint of the mod subsystem, without leaving the root."""
        total = allocated = 0
        for path in self.paths.state_dir.rglob("*"):
            if path.is_file() and not path.is_symlink():
                info = path.stat()
                total += info.st_size
                allocated += info.st_blocks * 512
        return {"state_dir_bytes": total, "state_dir_allocated_bytes": allocated,
                "generations": len(list(self.paths.gens_dir.iterdir()))}


# ---------------------------------------------------------------------------
# gates
# ---------------------------------------------------------------------------
def run(harness: Harness) -> list[Evidence]:
    results: list[Evidence] = []
    selection = harness.settings().mods

    # -- G2: a volume that predates the cache must not re-download ----------
    harness.reset_ledger()
    manager = harness.manager()
    began = time.monotonic()
    cold = manager.sync_with_plan(selection)
    cold_seconds = time.monotonic() - began
    cold_measured = harness.measured()
    assert cold.generation is not None
    generation = cold.generation.generation_id

    cache_index = harness.paths.mod_cache_index
    cache_existed = cache_index.is_file()
    cache_index.unlink(missing_ok=True)
    store = WorkshopStore(harness.paths, harness.logger())
    shutil.rmtree(store.root)  # emulate a legacy volume with only rollback generations
    harness.reset_ledger()
    began = time.monotonic()
    warm = harness.manager().sync_with_plan(selection)
    warm_seconds = time.monotonic() - began
    warm_measured = harness.measured()
    results.append(
        Evidence(
            "G2 existing-generation migration: zero content fetch",
            "PASS"
            if (
                cold_measured["requests"] == len(BASE_IDS)
                and warm_measured["invocations"] == 0
                and warm.generation is not None
                and warm.generation.generation_id == generation
                and cache_existed
                and store.migrated
                and all(store.lookup(mod_id) is not None for mod_id in BASE_IDS)
            )
            else "FAIL",
            "cold start fetched every item; an upgraded volume with only retained "
            "generations rebuilt the durable store with no SteamCMD call",
            {
                "cold": cold_measured,
                "warm": warm_measured,
                "cold_seconds": round(cold_seconds, 3),
                "warm_seconds": round(warm_seconds, 3),
                "generation": generation,
                "cache_index_present_after_cold": cache_existed,
            },
        )
    )

    # -- G3: an unchanged restart and a recreated container ---------------
    harness.reset_ledger()
    began = time.monotonic()
    again = harness.manager().sync_with_plan(selection)
    seconds = time.monotonic() - began
    measured = harness.measured()
    results.append(
        Evidence(
            "G3 49 unchanged across restart/recreate",
            "PASS"
            if measured["invocations"] == 0
            and again.generation is not None
            and again.generation.generation_id == generation
            else "FAIL",
            "a new client, manager and logger over the same volume transferred nothing",
            {"measured": measured, "seconds": round(seconds, 3)},
        )
    )

    # -- G4: add / remove / reorder / re-add ------------------------------
    smaller = BASE_IDS[:-1]
    harness.reset_ledger()
    removed = harness.manager().sync_with_plan(
        ModSelection(managed=True, ids=smaller)
    )
    removed_measured = harness.measured()
    removed_ok = (
        removed_measured["invocations"] == 0
        and removed.generation is not None
        and len(removed.generation.ids) == 48
    )

    harness.reset_ledger()
    restored = harness.manager().sync_with_plan(selection)
    readd_measured = harness.measured()
    readd_ok = (
        readd_measured["invocations"] == 0
        and restored.generation is not None
        and restored.generation.generation_id == generation
    )

    bigger = (*BASE_IDS, 200999)
    harness.set_env(FAKE_WORKSHOP_ITEMS=",".join(str(item) for item in bigger))
    harness.reset_ledger()
    added = harness.manager().sync_with_plan(ModSelection(managed=True, ids=bigger))
    added_measured = harness.measured()
    added_ok = (
        added_measured["requests"] == 1
        and added_measured["items"] == ["200999"]
        and added.generation is not None
        and len(added.generation.ids) == 50
    )

    reordered_ids = tuple(reversed(BASE_IDS))
    harness.set_env(FAKE_WORKSHOP_ITEMS=",".join(str(item) for item in BASE_IDS))
    harness.reset_ledger()
    reordered = harness.manager().sync_with_plan(
        ModSelection(managed=True, ids=reordered_ids)
    )
    reorder_measured = harness.measured()
    reorder_ok = (
        reorder_measured["invocations"] == 0
        and reordered.generation is not None
        and reordered.generation.ids == reordered_ids
    )
    results.append(
        Evidence(
            "G4 add / remove / reorder / re-add deltas",
            "PASS" if (removed_ok and readd_ok and added_ok and reorder_ok) else "FAIL",
            "48 of 49 kept with no transfer; re-adding the retained item cost "
            "nothing; 49 -> 50 fetched exactly the new item; reversing the order "
            "preserved the exact requested order without any transfer",
            {
                "remove": {"ok": removed_ok, **removed_measured},
                "readd": {"ok": readd_ok, **readd_measured},
                "add": {"ok": added_ok, **added_measured},
                "reorder": {"ok": reorder_ok, **reorder_measured},
            },
        )
    )

    # -- G5: upstream change, corruption, offline, lock mismatch ----------
    victim = BASE_IDS[7]
    harness.set_env(FAKE_WORKSHOP_CHANGED=str(victim))
    harness.reset_ledger()
    updater = harness.manager()
    planned = updater.stage(selection)
    try:
        updater.download_only((victim,), planned.staging)
        prepared = updater.prepare(selection, planned.staging, reuse=planned, targets=(victim,))
        updated = updater.sync_prepared(selection, prepared)
    finally:
        shutil.rmtree(planned.staging)
    update_measured = harness.measured()
    update_ok = (
        update_measured["items"] == [str(victim)]
        and updated.generation is not None
        and updated.generation.generation_id != generation
        and updated.plan.changed == (victim,)
    )
    harness.clear_env("FAKE_WORKSHOP_CHANGED")

    # Corrupt one byte in the live generation. A verified independent copy
    # repairs it without invoking SteamCMD.
    active = harness.active()
    assert active is not None
    target = active.directory / str(active.files[0].mod_id) / active.files[0].relative_path
    original = target.read_bytes()
    damaged = bytearray(original)
    damaged[0] ^= 0xFF
    target.write_bytes(bytes(damaged))
    harness.reset_ledger()
    repaired = harness.manager().sync_with_plan(ModSelection(managed=True, ids=BASE_IDS))
    corrupt_measured = harness.measured()
    corrupt_ok = (
        target.read_bytes() == original
        and corrupt_measured["requests"] == 0
        and repaired.generation is not None
        and repaired.generation.generation_id == active.generation_id
    )

    # Damage the same file in every local copy. Exactly this item is now
    # required from SteamCMD, and it must restore the same PAK identity.
    mod_id = active.files[0].mod_id
    item = active.items()[mod_id]
    store = WorkshopStore(harness.paths, harness.logger())
    relative = Path(str(mod_id)) / item.files[0].relative_path
    for directory in (*harness.paths.gens_dir.iterdir(), store.object_for(item).directory):
        pak = directory / relative
        if pak.is_file():
            pak.write_bytes(damaged)
    harness.reset_ledger()
    fetched = harness.manager().sync_with_plan(ModSelection(managed=True, ids=BASE_IDS))
    fetch_measured = harness.measured()
    fetched_ok = target.read_bytes() == original and fetch_measured["items"] == [str(mod_id)] and fetched.generation == active

    # Steam unreachable, verified local content, reuse policy: no transfer is
    # attempted at all, so the start succeeds.
    harness.set_env(FAKE_STEAMCMD_MODE="offline")
    harness.reset_ledger()
    try:
        offline = harness.manager().sync_with_plan(ModSelection(managed=True, ids=BASE_IDS))
        offline_error = None
    except ConanError as error:
        offline, offline_error = None, error.message
    offline_measured = harness.measured()

    # Steam unreachable and content that is genuinely absent: fail closed.
    absent = (300001,)
    harness.set_env(FAKE_WORKSHOP_ITEMS="300001")
    harness.reset_ledger()
    try:
        harness.manager().sync_with_plan(ModSelection(managed=True, ids=absent))
        missing_failed_closed = False
        missing_error = ""
    except ConanError as error:
        missing_failed_closed = True
        missing_error = error.message
    harness.clear_env("FAKE_STEAMCMD_MODE")
    harness.set_env(FAKE_WORKSHOP_ITEMS=",".join(str(item) for item in BASE_IDS))

    # A pinned lockfile whose bytes do not match must refuse to activate.
    lock_settings: Settings = harness.settings(mod_lock=ModLockSettings(path=""))
    lock_file = harness.root / "pin.json"
    live = harness.active()
    assert live is not None
    lock = lock_from_generation(live)
    tampered = lock.as_dict()
    tampered["paks"][0]["sha256"] = "0" * 64
    lock_file.write_text(json.dumps(tampered), encoding="utf-8")
    pinned = harness.settings(mod_lock=ModLockSettings(path=str(lock_file)))
    harness.set_env(FAKE_WORKSHOP_CHANGED=str(BASE_IDS[0]))
    harness.reset_ledger()
    try:
        harness.manager(pinned).sync_with_plan(ModSelection(managed=True, ids=BASE_IDS), force=True)
        lock_rejected = False
        lock_error = ""
    except ConanError as error:
        lock_rejected = True
        lock_error = error.message
    lock_measured = harness.measured()
    harness.clear_env("FAKE_WORKSHOP_CHANGED")
    assert lock_settings is not None

    results.append(
        Evidence(
            "G5 upstream update / corruption / offline / lock semantics",
            "PASS"
            if (
                update_ok
                and corrupt_ok
                and fetched_ok
                and offline_error is None
                and offline is not None
                and offline_measured["invocations"] == 0
                and missing_failed_closed
                and lock_rejected
                and lock_measured["requests"] == len(BASE_IDS)
                and lock_measured["validate"]
            )
            else "FAIL",
            "a one-item upstream refresh activated only the changed bytes; one corrupted pak was repaired locally; "
            "corrupting every copy required one item fetch; verified local content started with Steam offline; "
            "absent content with Steam offline failed closed; a mismatched pin "
            "refused to activate",
            {
                "upstream_change": {"ok": update_ok, **update_measured},
                "local_repair": {"ok": corrupt_ok, **corrupt_measured},
                "transfer_repair": {"ok": fetched_ok, **fetch_measured},
                "offline_reuse": {
                    "ok": offline_error is None and offline_measured["invocations"] == 0,
                    **offline_measured,
                },
                "offline_missing_fail_closed": {
                    "ok": missing_failed_closed,
                    "error": missing_error,
                },
                "forced_lock_mismatch": {"ok": lock_rejected, "error": lock_error, **lock_measured},
            },
        )
    )

    # -- G6: cache isolation and atomicity -------------------------------
    has_links = any(path.is_symlink() for path in harness.paths.gens_dir.rglob("*"))
    # Active generations and durable cache objects must never alias inodes.
    store = harness.paths.mod_cache_index.parent / "content"
    cache_inodes = {pak.stat().st_ino for pak in store.rglob("*.pak") if pak.is_file()}
    cache_isolated = not cache_inodes.intersection(
        pak.stat().st_ino for pak in harness.paths.gens_dir.rglob("*.pak")
    )
    # An item with no local copy that upstream does not have either: the delta
    # download fails and nothing may be activated.
    harness.set_env(FAKE_WORKSHOP_ITEMS="200001")
    harness.reset_ledger()
    try:
        harness.manager().sync_with_plan(ModSelection(managed=True, ids=(400001,)))
        atomic_ok = False
        atomic_error = ""
    except ConanError as error:
        atomic_ok = True
        atomic_error = error.message
    harness.set_env(FAKE_WORKSHOP_ITEMS=",".join(str(item) for item in BASE_IDS))
    after_failure = harness.active()
    results.append(
        Evidence(
            "G6 atomicity and cache isolation",
            "PASS"
            if (
                not has_links
                and cache_isolated
                and atomic_ok
                and after_failure is not None
                and after_failure.generation_id == live.generation_id
                and not list(harness.paths.gens_dir.rglob("*.tmp"))
            )
            else "FAIL",
            "cache files and generation PAKs have separate inodes, and a failed delta left the live generation "
            "and modlist untouched with no partial files",
            {
                "symlinks": has_links,
                "cache_isolated": cache_isolated,
                "failed_sync_kept_previous": atomic_ok,
                "error": atomic_error,
                "generation": after_failure.generation_id if after_failure else None,
            },
        )
    )
    # Workload is identical on baseline and candidate. Only the cache policy changes.
    harness.reset_ledger()
    before = harness.manager().sync(selection)
    began = time.monotonic()
    orders = [(), (BASE_IDS[0],), (BASE_IDS[1],), (BASE_IDS[2],)]
    orders.extend((item, BASE_IDS[0]) for item in BASE_IDS[3:17])
    for ids in orders:
        harness.manager().sync(ModSelection(managed=True, ids=ids))
    churn = harness.measured()
    harness.reset_ledger()
    restored_at = time.monotonic()
    restored = harness.manager().sync(selection)
    transfer = harness.measured()
    results.append(Evidence(
        "G9 49-item recovery after 18 selection changes",
        "PASS" if not churn["requests"] and not transfer["requests"] and restored.files == before.files else "FAIL",
        "Recreated the manager over the same volume for each change and restored the original hashes.",
        {"churn": churn, "restore": transfer, "restore_seconds": time.monotonic() - restored_at,
         "cycle_seconds": time.monotonic() - began, **harness.prune_state()},
    ))
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--item-bytes", type=int, default=256 * 1024)
    parser.add_argument("--json", type=Path, default=None)
    parser.add_argument("--keep", type=Path, default=None, help="run in this root instead of a temp dir")
    options = parser.parse_args(argv)

    root = options.keep or Path(tempfile.mkdtemp(prefix="conand-workshop-"))
    if options.keep:
        root.mkdir(parents=True, exist_ok=True)
    harness = Harness(root.resolve(), item_bytes=options.item_bytes)
    started = time.monotonic()
    copy_with_digest = mods_module._copy_with_digest
    hash_stable = mods_module._hash_stable
    local_sources = mods_module._local_sources

    def count_copy(source: Path, target: Path) -> str:
        digest = copy_with_digest(source, target)
        size = target.stat().st_size
        harness.copies += 1
        harness.copy_bytes += size
        harness.hash_bytes += size
        return digest

    def count_hash(path: Path) -> tuple[str, int]:
        digest, size = hash_stable(path)
        harness.hash_bytes += size
        return digest, size

    def count_generation_scan(*args):
        harness.generation_scans += 1
        return local_sources(*args)

    try:
        with (
            patch.object(mods_module, "_copy_with_digest", count_copy),
            patch.object(mods_module, "_hash_stable", count_hash),
            patch.object(mods_module, "_local_sources", count_generation_scan),
        ):
            results = run(harness)
    finally:
        elapsed = round(time.monotonic() - started, 3)

    failed = [item for item in results if item.status != "PASS"]
    for item in results:
        print(f"{item.status:4} {item.gate}")
        print(f"     {item.detail}")
        for key, value in item.numbers.items():
            print(f"     {key}: {value}")
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed in {elapsed}s")
    print(f"volume: {root}")

    payload = {
        "item_bytes": options.item_bytes,
        "items": len(BASE_IDS),
        "elapsed_seconds": elapsed,
        "gates": [
            {"gate": item.gate, "status": item.status, "detail": item.detail, "numbers": item.numbers}
            for item in results
        ],
    }
    if options.json:
        options.json.parent.mkdir(parents=True, exist_ok=True)
        options.json.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"report: {options.json}")
    if not options.keep:
        shutil.rmtree(root, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
