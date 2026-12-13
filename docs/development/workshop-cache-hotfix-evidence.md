# P0 hotfix evidence: incremental Workshop sync, startup ordering, crash diagnostics

Every number in this file was produced by a command on the workstation that ran
the test, and every gate states where it ran. Nothing here is a projection.

Host: macOS (arm64), Python 3.12 (repo `.venv`) and 3.14 (`/tmp/venv314`),
`commandcode` build. CI: AMD64 container job, green.
Date: 2026-12-12. Commit series on `fix/workshop-cache-incremental`, PR #18.

Two things this hotfix does **not** claim:

* it is **not** a reproduction of the 43 GB transfer — the integration harness
  generates synthetic paks (`--item-bytes`), so its byte counts are real writes
  by a real SteamCMD stand-in, not the owner's pack;
* the native 49–50 mod game test (G12) **was not run**: it needs the authorized
  isolated AMD64 host with Wine and the game depot. The runbook is below.

## 1. The defect

`ModManager.sync_with_plan` created a fresh staging tree, called
`SteamClient.workshop_download` for **every** selected id, scanned and hashed the
result, and only then discovered — in `_materialise` — that each target file was
already present and identical to the active generation. A warm start therefore
transferred the whole pack and wrote ~43 GB of staging bytes to reach a no-op.
`steam.py` compounded it by appending `validate` to every requested item, which
makes SteamCMD re-checksum and re-fetch whatever does not match instead of
reusing its own depot.

`_workshop_stage` reported the situation from the wrong source
(`paths.root/steamapps/workshop/content/440900`, which the runtime empties after
every sync), so the log line said `49 requested | 0 with local content | 49
require transfer` even when a verified 49-item generation was active.

## 2. What changed

| Area | Change |
| --- | --- |
| `mods.py` | `stage()` resolves the selection against verified local generations (`no network`), `finish_plan()` downloads only the remainder. A no-op selection is a true no-op: one hash pass over the retained generation, zero copies, zero SteamCMD calls. |
| `modcache.py` (new) | Bounded reuse index at `conand/mods/cache/index.json`: per-item path/size/sha256 plus the generation that holds them. Holds no pak bytes. Bootstraps from retained generations, so an upgraded volume pays nothing. Bounded by `MOD_KEEP_GENERATIONS`. |
| `steam.py` | `workshop_download(..., verify=False)`: `validate` is sent only on an explicit refresh, never as a side effect of a start. |
| `progress.py` / `daemon.py` | The startup line is rendered from the same `StagedPlan` the sync executes: `requested`, `local_verified`, `transfer_needed`, then `verified / newly fetched / reused / failed` counted from the post-staging scan, not from SteamCMD's log format. |
| `daemon.py` | The change check no longer downloads the pack: verify locally, compare Steam's `time_updated` hint per item, fetch only the items whose hint moved. Metadata unavailable ⇒ `freshness unknown`, local bytes preserved. |
| `logscan.py` | Fatal blocks are parsed as blocks: the message (`Could not find SuperStruct UseSRGB to create UseSRGB`) and the dependency chain are recorded, not just the source line. `/Game/ModsShared/<ns>/` is labelled a shared namespace. |
| `_cgroup_memory` | Adds `memory.max`, the anon/file split from `memory.stat`, `oom_kill` and an explicit "a high peak is not an OOM" note. |
| `layout.py` (new) | `conand` replaces `.conand` automatically, preserving every file. |

## 3. Gates

| Gate | Status | Evidence |
| --- | --- | --- |
| G1 baseline repro | PASS | On the pre-fix tree, `tests/unit/test_bench_tools.py` pinned `len(fake_steam.workshop_calls) == 2`: a verified no-op start made a second full download. That assertion is now `== 1` with `reused == 2, fetched == 0`. |
| G2 existing-generation migration, zero content fetch | PASS (host harness) | `workshop_cache_delta.py` gate G2: cold start `1 invocation / 49 requests / 89,915,392 bytes`; reuse index deleted (an upgraded volume); warm start `0 invocations / 0 bytes` with the identical generation id. |
| G3 49 unchanged across restart/recreate | PASS (host harness) | New `SteamClient`, `ModManager` and logger over the same volume: `0 invocations, 0 requests, 0 bytes`, 0.034 s. |
| G4 add / remove / reorder / re-add deltas | PASS (host harness) | remove 49→48: `0 invocations`; re-add the retained item: `0 invocations`; 49→50: `1 invocation, requests ['200999'], 1,310,720 bytes`; reversed order: `0 invocations` and the exact requested order preserved. |
| G5 upstream / corruption / offline / lock | PASS (host harness) | Forced refresh moved upstream (`validate: true`, 49 requests); one byte flipped in a live pak ⇒ `1 invocation, 1 item ['200001']`, bytes restored; Steam offline with verified local content ⇒ `0 invocations`, start succeeded; Steam offline with absent content ⇒ failed closed (`ERROR! Failed to get application info (No connection)`); a tampered pin ⇒ `the staged Workshop items do not match MOD_LOCK_FILE (…)`. |
| G6 atomicity and cache isolation | PASS (host harness) | No symlink or hardlink anywhere in `gens/`, the index only points at retained generations, and a failed delta for an unowned id left the live generation, the modlist and the tree untouched (no `*.tmp`). |
| G7 subprocess completion, cancellation, no stale callbacks | PASS (unit) | `tests/unit/test_streaming.py`, `test_steam_stream.py`, `test_daemon_jobs.py`, plus the new `test_mod_check_freshness.py` (a check job that runs twice transfers nothing). |
| G8 accurate counters and phase ordering | PASS (unit) | `test_progress.py::test_workshop_resolution_line_states_verified_and_needed`, `…_never_renders_unknown_transfer_as_zero`, `test_workshop_summary_separates_local_content_from_transfer`, and the daemon summary built from `ModSyncResult.reused/fetched`. |
| G9 GCam + SudoExile fatal fixture | PASS (unit) | `tests/unit/fixtures/ue4-asyncloading-usesrgb.log` (sanitized incident excerpt): `117` missing-package events, `GCam x108` (owner), `SudoExile x7` (**shared**, attributed from the dependent path), `2` unmapped, `fatal_events == 1` with message `Could not find SuperStruct UseSRGB to create UseSRGB`, source `AsyncLoading.cpp:3485`, thread `FAsyncLoadingThread`, and the three-line dependency chain. |
| G10 crash-brake regression | PASS (unit) | `test_crashbrake.py`, `test_cli_brake.py`, `test_crash_recovery.py` unchanged and green; `_cgroup_memory` now records the anon/file split and refuses to imply OOM. |
| G11 backward compatibility / security / CI | PASS (local + CI) | `ruff`, `compileall`, `check_docs.py`, `check_compose.sh`, `check_workflows.py`, `check_base_labels.py`, `bash -n` + `shellcheck` over every shell script, the committed-junk and secret scans, and the full unit suite: **724 passed** on Python **3.12 and 3.14**. In CI: Static checks, Unit tests 3.12, Unit tests 3.14, Remote S3 drill, Release promotion dry run, Build linux/amd64 image + container tests, Entrypoint and compose smoke test — all green. Volumes, Compose file, `.env` (still optional), non-root runtime, generation manifests, lockfiles, backup archives and the single lifecycle owner are unchanged. No new environment variable. |
| G11b `conand` state directory, in a real container | PASS (CI, AMD64 image) | `tests/integration/run.sh` builds a legacy volume (hidden `.conand`, a generation pak, a crash report, a modlist pointing into it), asserts a **read-only** command does not move it, then runs a write path and asserts: `conand/` exists, `.conand` is gone, the pak and crash report survived, and the modlist entries were rewritten to a path that resolves. |

| G12 native 49–50 mod benchmark and client acceptance | **NOT RUN** | Needs the authorized isolated AMD64 host with Wine + the Legacy depot. Runbook below. |

### Measured start cost (host harness, 49 items, 1 MiB base pak size)

| Step | SteamCMD invocations | Items requested | Bytes written | Wall time |
| --- | --- | --- | --- | --- |
| Cold start (empty volume) | 1 | 49 | 89,915,392 | 2.138 s |
| Warm start (unchanged) | 0 | 0 | 0 | 0.036 s |
| Warm start after deleting the reuse index | 0 | 0 | 0 | (same gate) |
| 49 → 50 (one item added) | 1 | 1 | 1,310,720 | — |
| 49 → 48 (one removed) | 0 | 0 | 0 | — |
| Reordered | 0 | 0 | 0 | — |

The 59x difference is the whole point: the warm start hashes what is on disk and
touches no network. Reproduce with:

```bash
python tests/integration/workshop_cache_delta.py --item-bytes 1048576 \
    --json /tmp/workshop-gates.json
```

### G12 runbook (owner, isolated AMD64 host)

```bash
# On the isolated AMD64 host, with a copy of the volumes — never the live stack.
docker build --platform linux/amd64 -t conanexileslegacy:hotfix ./src
docker run --rm --platform linux/amd64 \
    -v /srv/cel-accept/conanexiles:/conanexiles \
    -v /srv/cel-accept/wine:/wine \
    -v /srv/cel-accept/backups:/backups \
    -e ADMIN_PASSWORD=... -e MOD_IDS=<the 49 ids> \
    conanexileslegacy:hotfix conand mods apply      # cold: expect 49 transfers
docker run --rm ... conanexileslegacy:hotfix conand mods apply   # warm: expect 0
```

Record `conand status --json` (`startup.local_verified`, `transfer_needed`,
`fetched`) and the two wall times before claiming it.

## 4. Upgrade and rollback

Upgrade needs no operator action: start the new image on the existing volumes.
The state directory is renamed from `.conand` to `conand` on that first start
(one atomic `mv` on the same filesystem, plus an atomic rewrite of the absolute
`Z:` entries in `modlist.txt`), the reuse index is bootstrapped from the
generations already on disk, and no Workshop item is downloaded again.

Before upgrading, take a backup as usual (`conand backup --reason pre-hotfix`).
Rollback is: stop the container, restore the archive, start the previous image
tag. An archive written by either build restores into either layout — the
runtime repairs `modlist.txt` paths on start and on restore.

Operator commands added or clarified:

```bash
conand mods apply --force     # re-fetch + SteamCMD validate every selected item
conand mods status --verify   # re-hash every active pak, no network
conand mods plan              # what a sync would change, with the same reuse rules
conand crash-brake reset      # unchanged, no longer fails on stale PIDs
```

## 5. The state directory rename, measured

`/conanexiles/.conand` → `/conanexiles/conand`, through the real CLI, on a
scratch volume with three Mods:

```
cold sync (creates the volume)                     conand mods apply
volume renamed to the legacy name by hand          mv conand .conand
modlist rewritten to the legacy absolute paths     (test harness)
first run on the legacy volume                     conand mods apply
```

Result of that run:

| Observation | Value |
| --- | --- |
| `[STARTUP 1] Workshop` | `49 requested | 49 locally verified | 0 needs download` |
| SteamCMD invocations during migration + sync | **0** |
| `Workshop` directory | `.conand` gone, `conand/` present |
| `modlist.txt` | rewritten to `/conanexiles/conand/mods/gens/…` |
| Files before / after | 11 / 11 |
| Files missing after the move | none |
| File contents changed | `mods-state.json` only (the sync's own result record) |

A read-only command still reads a legacy volume correctly and does **not** move
anything (`conand mods status --json` answered with the same generation and the
49-entry load order from a `.conand` volume), which is the read-only contract:
a status check must never rewrite a volume. The move happens on the first write
path — the daemon start, or the entrypoint, before anything else runs.

## 6. Risks and unverified claims

* **Real Steam username/password flows** are untouched and were not exercised;
  this runtime is anonymous-only by contract.
* **A very large pack** (43 GB) was not measured end to end. The logic is O(bytes
  on disk) for the verification pass; the transfer side is O(delta). The one
  number that must be measured on the owner's host is the warm-start hash pass
  (~1 disk read of the pack), which is why G12 exists.
* **Team/Friends-only items** still fail as before (`MOD_SKIP_UNAVAILABLE`
  behaviour unchanged); the delta path does not change that contract.
* **Container integration** was originally unavailable on the workstation (no
  Docker daemon). CI now runs it on the real AMD64 image, including the
  `conand/` migration assertion; it is green on this PR.
* **The metadata hint** could in principle miss a change if Steam does not move
  `time_updated`; `conand mods apply --force` is the deliberate escape hatch and
  the log says `freshness unknown` rather than claiming currency.
