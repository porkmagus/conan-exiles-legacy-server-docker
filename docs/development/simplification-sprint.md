# Simplification sprint

The comparison starts at [PR #24](https://github.com/porkmagus/conan-exiles-legacy-server-docker/pull/24)
head `edb81e220f9119fd26886faa83ececa3dae5c977`, with `main` at
`a336c7539b21dfc2cb34a06beca519ea0b9c2fa3`. Its [hosted CI run](https://github.com/porkmagus/conan-exiles-legacy-server-docker/actions/runs/49099186514)
passed. The sprint's tested source and local image context are at
`b894472ab2366d8e232d449c48b80330d57a129b`. The published tag `1.5.0` and `latest`
both resolved to `sha256:b6ba50ae7fe1c54b028aad3c45689e145aefc4cb8408920fa29edef2443afafc`.
The source reports `1.4.0` and the default Docker build argument still says
`1.3.0`. The README now identifies the source version and links to the registry
for published versions. The owner can align versioned build metadata when
preparing a release.

## Review map and decisions

| Priority | Baseline evidence and change | Cost and boundary |
| --- | --- | --- |
| 1. Workshop reads | `ModManager.stage` verified local PAKs that migration and generation cleanup hashed again. Reuse that digest proof within the sync for the same directory, manifest entry, device, inode, size, mtime and ctime. Consolidate delta resolution for plan and apply. | Changed files trigger another hash. Copies are verified as written, and cleanup still rereads the current record and checks the replacement before removing a rollback directory. No cache schema or freshness change. |
| 2. Status work | `_supervise` decoded the mods report and rebuilt worker and game-log snapshots every tick. `_write_state` now samples them when publishing on the existing deadline. The classifier still consumes stdout before the display sink and the crash path still drains and captures the fatal record immediately. | Periodic JSON cadence, `updated_at`, transition writes, and health intervals retain their contracts. Sampling leaves more diagnostics work together on a publication tick. |
| 3. Deployment and CLI | The canonical template mixed everyday settings with a second configuration reference. Preserve the active Compose map and its shell and `.env` interpolation, group the common settings first and document every public key in one reference. Link the maintained Portainer stack from the README. Move offline `conand config` directly to `Configurator` under the lifecycle lock. | The CLI keeps its existing commands, flags, exit codes and JSON fields. The help and human-readable status change. Offline configuration leaves the previous supervisor status on disk. |
| 4. Shared filesystem operations | Local archives, portable bundles, recovery drills, Workshop diagnostics and remote transfers had separate whole-file SHA-256 functions. They share `fsutil.sha256_file`. Remote queue sync reuses the identical directory helper. | The PAK identity-checked reader and streaming copy verifier keep their stronger contracts. The cache's no-follow directory sync and world transaction sync points stay in place. |
| 5. Build work | A build from a previously tested worktree included host bytecode. Exclude it from the context and retain image-native bytecode. Run one Compose contract invocation and defer the two userspace comparison pulls to the manual control-build run. | Five hosted jobs still run. The image and security scan, real S3, release dry-run, release provenance and exact-digest checks retain coverage. |

The runtime still has 43 Python modules, an entrypoint and the CLI shim. Total
physical production Python and shell lines moved from **23,720 to 23,678**.
The largest modules are `daemon.py` (3,224 → 3,219), `cli.py` (2,455 → 2,489),
`mods.py` (1,588 → 1,551) and `portable.py` (1,238 → 1,229). The added CLI lines
explain the common commands and split the human status counters. The planner,
installation journals, world transactions, remote manifest-last queue and
release evidence checks each retain their own recovery rules. No further
consolidation was justified in those paths.

| Contract | Authority and behavior |
| --- | --- |
| Everyday deployment | One Compose file, one required password, one deploy command and three visible binds. The template went from **351 to 108 lines** and the README from **477 to 119**. The Portainer named-volume templates still work. |
| Supported settings | `envcfg.Settings` and `load_settings` validate environment and defaults; `Configurator` applies effective overrides. The [configuration reference](../configuration.md) describes precedence, presence-sensitive settings, older aliases, file-backed secrets and optional services. |
| Operator commands | `cli.build_parser` remains the invocation contract. Top-level help highlights status, doctor, mods, backups and recovery. The [CLI reference](../operations-cli.md) documents advanced flags, status fields and metrics. |
| Internal and historical storage | `Paths` and `layout` own state locations. Existing `.conand` adoption, generation/cache records, mod lockfiles, backup and portable manifests, world journals and remote receipts keep their existing formats. |

Rollback uses the usual pinned image, ordered selection and the same mounts.
If a world transaction is unresolved, first use the image that created it to
run `conand restore --recover --yes` against the stopped service. Keep the
safety archive and follow the [PR #24 downgrade notes](pr24-remediation.md#transaction-and-downgrade-notes).

## Reproduce

Run on Linux AMD64 with Python 3.14, hash-locked runtime requirements, Docker
Compose, age and ShellCheck. The measurements use the same Intel i5-4570T
host, 15 GiB RAM, ext4 on SSD, Python 3.14.4, Docker 29.10.1 and Compose 5.8.1.
Use disposable directories on the same filesystem. Leave ordinary page caching
enabled. Copy the two candidate measurement scripts to the baseline checkout
so the instrumentation matches. Interleave three trials per tree. The synthetic
cold Workshop start has an empty fixture store, while the unchanged start and
restore have verified content already on disk.

```bash
python -m pytest -o addopts=--strict-markers -q -n auto --dist worksteal
ruff check src tests tools
python -m compileall -q src/cond
./tools/check_compose.sh
python tools/check_docs.py
python tools/check_workflows.py
python tools/check_base_labels.py src/Dockerfile
while IFS= read -r script; do
  bash -n "$script"
  shellcheck --severity=warning "$script"
done < <(find src tests tools -name '*.sh' -type f | sort)
tests/integration/remote/run.sh
./tools/release-dry-run.sh

python tests/integration/workshop_cache_delta.py --item-bytes 262144 --json "$TMPDIR/workshop.json"
PYTHONPATH=src python tests/integration/supervisor_sample.py --seconds 18
python tools/bench.py --trials 1 --size-mb 16 --phase backup --phase restore \
  --compression-level 9 --entropy mixed --cache-state warm --json-out "$TMPDIR/backup.json"

docker build --platform linux/amd64 -t conanexileslegacy:simplification-test ./src
docker image inspect conanexileslegacy:simplification-test --format '{{.Id}} {{.Size}}'
docker run --rm --platform linux/amd64 -e DISK_MIN_FREE_GB=1 --entrypoint bash \
  -v "$PWD/tests:/tests:ro" conanexileslegacy:simplification-test /tests/integration/run.sh
tests/integration/entrypoint-ownership.sh conanexileslegacy:simplification-test
```

The 1 GiB override is only for the synthetic container fixture on a small test
disk. The native fresh install used the default 10 GiB guard. Unit tests also
exercise refusal at 9 GiB and success at 11 GiB with the default. The status
sample measures CPU time and RSS of a Python supervisor with a mock game and a
stand-in A2S reply. It leaves normal poll and publication intervals in effect.
It makes no claim about Wine or the cost of gameplay.

## Paired measurements

Times show the median and full observed range from three trials per revision.
The Workshop test used a synthetic 49-item pack with 98 PAKs totaling
22,480,269 bytes. The fixture counts real SteamCMD mock invocations and hashes
from stable reads and digest-verified placements. Directory scans are calls to
retained-source discovery. They exclude unrelated filesystem probes. The ext4
`cp --reflink=always` probe returned `EOPNOTSUPP`, so PAK placements here used
independent byte copies.

| Measurement | Baseline | Sprint | Evidence |
| --- | ---: | ---: | --- |
| Fresh Workshop sync, s | 3.505 (2.471–4.811) | 5.724 (3.277–16.022) | 49 requests, 196 placements and 67,440,807 bytes hashed in both. Wall time varied with host I/O load. The work counts show no added transfer or copy. |
| Existing-generation migration, s | 3.944 (3.829–4.671) | 2.743 (1.041–2.893) | 67,440,807 → 44,960,538 bytes hashed. Zero requests and 98 cache placements on both. One generation-source scan on both. |
| Warm unchanged sync, s | 0.114 (0.097–0.162) | 0.139 (0.111–0.163) | Zero SteamCMD calls, copies and generation-source scans. Both hash 22,480,269 bytes. |
| 18 selection transitions plus final restore, s | 3.440 (1.185–5.125) | 3.466 (1.871–3.982) | Zero requests through churn and restore with retention 2. Churn hashes 111,745,724 → 110,631,554 bytes. |
| Final restore, s | 0.578 (0.432–0.649) | 0.519 (0.466–0.530) | 46,074,708 → 45,484,855 bytes hashed. 98 copies, zero transfer bytes and zero generation-source scans. All starting hashes recovered. |
| Final mod state, logical / allocated | 47.075 / 48.112 MB | 47.075 / 48.112 MB | 48,111,616 allocated bytes on all runs. Block accounting can double-count shared extents on other filesystems. |
| Idle supervisor CPU, ms per ~18 s | 23.2 (22.5–32.6) | 27.3 (25.9–28.1) | Approx. 0.13–0.14% of one CPU at the medians. Four Python process threads. |
| Idle supervisor RSS, KiB | 37,840 (37,740–37,864) | 37,772 (37,744–42,148) | Median of the final `/proc/self/status` samples. |
| Loop work, ms | median 0.5–1.0, max 2–5 | median below 0.5, max 1–2 | Short mock sample, excluding sleep. Three status writes per trial on each revision, about ten per minute. |
| Mods-state reads, worker snapshots and log snapshots | 9 each | 3 each | Per idle sample. The status writer kept its existing cadence. |
| 16 MiB mixed-entropy backup, s | 0.834 (0.781–2.778) | 1.382 (0.760–1.419) | Level 9 and about 8.43 MB output in each trial. Nominal median fixture throughput 19.2 → 11.6 MiB/s, with overlapping ranges. |
| 16 MiB restore, s | 1.374 (1.242–1.546) | 1.276 (0.491–1.542) | Nominal fixture throughput 11.6 → 12.5 MiB/s. Same verification and undo steps. |
| Local image `docker image inspect .Size`, bytes | 3,750,035,609 | 3,750,039,517 | Clean comparison, +3,908 bytes. The tested dirty worktree build was 3,752,269,213 bytes before excluding host bytecode. |
| Local build wall time, s | 505.7, cold build | 7.4, warm dependency layers | One of each, different cache states. The dirty context rebuild took 11.5 s with warm layers. These runs do not establish a build-time speedup. |
| Hosted CI | 5 jobs, 6m14s elapsed, 7m7s summed job time | 5 jobs, 5m9s elapsed, 6m5s summed job time | One baseline and one sprint run. The eliminated work is one repeated settings check and two dispatch-only base pulls. Runner/network variation limits the timing comparison. [Sprint CI](https://github.com/porkmagus/conan-exiles-legacy-server-docker/actions/runs/49105441170). |

Warm unchanged, remove, reorder and re-add issued zero requests. The add-one
and changed-one cases issued one request each. Local corruption with an intact
equivalent copy issued zero requests. Corrupting every copy issued a single
request and restored the expected digest. The focused regression reproduced
two hashes of the same durable PAK before the fix. With the fix, it reads once
when stable and rehashes after a same-size edit with the original mtime restored.
If the replacement no longer verifies, cleanup keeps the prior directory.

The raw time series for fresh sync were `[4.811, 3.505, 2.471]` and
`[5.724, 16.022, 3.277]` seconds. Cold-path hashes, directory discovery and
placements were identical. The trials were interleaved on a shared host,
including background Docker and filesystem activity during early samples.
The durable migration benefit is clearest in the byte counts. The data does
not establish a cold-install, idle CPU, ordinary backup or gameplay speedup.

The concurrent fixture used the same 16 MiB SQLite dataset. A thread committed
one row in a WAL transaction about every 10 ms while `BackupManager.create`
ran. Each restored snapshot passed `PRAGMA integrity_check` and contained
committed rows. Median backup time was 2.04 → 1.47 s (ranges 0.86–2.35 and
0.88–9.08). Median of the per-trial writer medians was 1.51 → 1.49 ms (ranges
1.30–74.88 and 1.45–71.09). Process peak RSS medians were 38,600 → 38,620 KiB.
The broad ranges favor keeping the compression and queue defaults.

## Validation and handoff

- The Linux baseline passed 860 unit tests. The sprint passed 865 before the
  final heartbeat wording change, plus 26 Compose checks, five tests against
  a pinned local S3 service and 33 AMD64 container checks. The ownership,
  Wine prefix, CLI JSON, documentation, Ruff, ShellCheck, workflow and isolated
  release dry-run checks passed. The canonical rendered service matched the
  baseline in default and advanced interpolation tests. CLI parser commands,
  options and defaults matched as well.
- The baseline and intermediate container smoke initially hit the real disk
  guard after staging the disposable native depot. The synthetic-only 1 GiB
  fixture setting allowed both 33-check suites to run. An earlier hosted run
  also caught the published-badge and legacy status text contracts. The source
  badge now matches the code, older status files retain their item display, and
  a new test checks separate 49 selected, five transfers and 54 PAKs.
- The regression suite includes the two UseSRGB exits and bounded third launch,
  verified cache recovery and last-copy protection, WAL restore and SIGKILL
  recovery, archive validation and redaction, offsite retry and retention,
  private listeners and the lifecycle and release evidence boundaries.
- The native image IDs and exact-head hosted results are recorded in the
  [draft PR](https://github.com/porkmagus/conan-exiles-legacy-server-docker/pull/25) alongside
  the isolated functional checks. Query readiness does not establish client
  acceptance. A Legacy client was unavailable for this sprint.
- After PR #24 merges, retarget this draft to `main`, incorporate any new base
  changes and verify CI on the resulting tree. The owner controls merging,
  release environment policy and exact-artifact publication and promotion.
