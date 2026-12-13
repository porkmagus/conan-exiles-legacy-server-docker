# PR #24 remediation and verification

> Historical audit evidence. The later simplified publication workflow supersedes
> the manual acceptance and promotion requirements below. See the current
> [release runbook](../release-runbook.md).

The starting draft was `78afb199e630f3a32a6d0585a871513f578f8abc` on
`audit/legacy-runtime-hardening`. Its base was
`a336c7539b21dfc2cb34a06beca519ea0b9c2fa3`, the merged explicit-empty-selection
change. [Baseline hosted CI](https://github.com/porkmagus/conan-exiles-legacy-server-docker/actions/runs/49091555572).

The published comparison is 1.5.0 at
`sha256:b6ba50ae7fe1c54b028aad3c45689e145aefc4cb8408920fa29edef2443afafc`.
The proposed next version is 1.6.0. This revision applies to the draft only.
Follow the [pull request checks](https://github.com/porkmagus/conan-exiles-legacy-server-docker/pull/24/checks)
for exact-head hosted results.

## Review map

| Area | Entry points | Evidence and residual limits |
| --- | --- | --- |
| Restore and backup | `worldapply.apply`, `recover_locked`, `backup.BackupManager`, `portable.import_source`, `recovery.restore` | Forensic tests use real SIGKILL after journal staging, before apply, after DB replacement and after the durable commit. Tests check recovered SQLite rows, integrity, WAL and INI state. An older import journal requires manual recovery. A network filesystem that rejects directory fsync refuses the transaction. |
| Offsite storage | `remotequeue.RemoteUploader`, `remote.S3Store`, `retention.prune` | The real S3 fixture tests ambiguous acknowledgement and process death after both commits. Keep one writer per remote prefix on providers without conditional puts. Preserve the original receipt and ciphertext for a pre-manifest upload. |
| Installer and deploy | `entrypoint.sh`, `src/Dockerfile`, Compose checks | Privileged markers live in a root-only container directory. The image test checks legacy adoption, a different UID/GID, protected links, root-owned sentinels and enforced ownership opt-out. Signed Steam client refresh policy remains with upstream. |
| Workshop | `WorkshopStore.migrate`, `remember`, `report`, `ModManager.stage`, `_finish` | Recover only equivalent verified content under a surviving pointer. With no authoritative durable record, consider the last verified selection before older rollback history. Journal and cache tests exercise interrupted migration, partial record publication and restart. |
| Supervision | `Daemon.serve`, `Child._pump`, `Daemon._consume_request`, `Logger`, `RconClient`, `MetricsServer` | The real daemon replay verifies the two UseSRGB reports and the third attempt. Slow-sink and inherited-pipe tests exercise actual subprocesses. Bounded log display can drop lines. Fatal evidence is collected before the output queue. |
| Release | `tools/release_policy.py`, `release-acceptance.yml`, candidate, promotion and retag workflows | Source review, exact candidate OCI build metadata and exact digest acceptance are required. Test policies with the disposable registry. Repository rules remain owner-managed. |

## Finding ledger

The [independent review](audit-runtime-review.md) records the baseline triggers,
affected functions and original reproductions. The status below refers to the
remediation. Native deployment checks are tracked separately.

| ID | Severity | Current disposition and regression |
| --- | --- | --- |
| DATA-01 | P1 | Implemented lifecycle ownership for CLI install/update/config/mod mutations, restore/import, cleanup and repair. Remote `--install` refuses before staging or depot changes. `test_restore_keeps_lifecycle_lock_through_apply` and `test_remote_restore_install_refuses_before_touching_depot` cover both startup directions and post-failure lock availability. Simultaneous use of one volume by an older image remains unsupported. |
| DATA-02 | P1 | Implemented a durable staged/applying/committed undo journal. `test_sigkill_during_restore_has_deterministic_recovery`, `test_interrupted_import_restores_previous_wal_and_ini` and the journal fsync failure test verify process death and ENOSPC handling. Retain the pre-change backup and undo directory until recovery. |
| DATA-03/04 | P1 | Verified prior fixes for WAL-safe raw import and protecting a same-second backup as the newest published archive. |
| DATA-05 | P1 | Implemented exact ciphertext receipts, restart reconciliation and manifest-last completion. Unit and S3 tests verify conflicting writes and ambiguous acknowledgements. Legacy orphaned ciphertext without a receipt remains a manual recovery case. |
| DATA-06 | P1 | Implemented checksum-aware retention with current queue protection and read-only previews. Contradictory or missing checksums cannot fill the keep budget or cause deletion of the last verified recovery point. Metadata is still a shallow check. Use deep verification to establish actual downloaded-byte integrity. |
| DATA-07 | P1 | Implemented per-assignment case-insensitive password redaction, including repeated sections and UE array operator prefixes. The default-export test scans archive members and returned metadata for four synthetic canaries. |
| DEP-01 | P1 | Implemented root-private bookkeeping, link-aware ownership discovery and privilege drop. The Linux entrypoint fixture checks that the external sentinel and its ownership are preserved. Operator-managed nested mounts and unusual network filesystem permissions require their own deployment check. |
| CI-01 | P1 | Implemented main-only candidate dispatch, exact source CI, immutable tags, exact candidate digest evidence, and review-gated acceptance. Policy tests and disposable registry exercises cover rejects and unchanged digest copies. Required owner repository rules are pending. |
| DATA-08 | P2 | Implemented streaming tar member bounds, exact manifest file sets and content digests. Schema-1 manifest-first archives remain accepted. Legacy unmanifested raw source imports require the existing Legacy attestation when origin cannot be determined. Real recovery tests use member bytes and SQLite checks. Tar extension and ZIP central-directory sizes are bounded before parsing. |
| DATA-09 | P2 | Implemented the missing-sidecar opt-in for CLI preview and confirmed apply. Present invalid checksums remain errors. Automated preview verifies status without changing the world. |
| DATA-10 | P2 | Implemented private backup, restore and export staging and atomic private output. Permissive-umask regression verifies portable output and sidecar modes. |
| DATA-11 | P2 | Implemented claim and eligibility checks under the transfer lock, verified local rediscovery in remote sync, and non-mutating prune previews. Scope remains one writer where the remote service lacks conditional writes. |
| NET-01 | P2 | Implemented freshness windows, a bounded shutdown budget and interrupted-save reporting. Explicit custom Docker grace must match `STOP_GRACE_SECONDS`. Mounted filesystem stalls can still consume individual I/O calls. |
| NET-02 | P2 | Implemented aggregate RCON deadlines, error-path socket closure, max response size and a fixed metrics connection ceiling with IPv4 and IPv6 address selection. Real loopback transport test checks the partial auth timeout. |
| NET-03 | P2 | Verified peer-bound challenge exchange. Added wrong-source UDP coverage and used the expected identity for maintenance player counts. Actual gameplay remains a separate check. |
| NET-04 | P2 | Implemented atomic mailbox claim, bounded shape checking and an outcome in status. The single pending slot coalesces by latest write, while a claimed request completes independently. A crash can replay a claimed request. |
| CFG-01 | P2 | Implemented the file-backed RCON password, normalized protected override checks and effective port validation. Configuration preview and runtime share the resolution path. Verify manually edited duplicate INI keys before deployment. |
| DEP-02 | P2 | Implemented mount ownership opt-out with no fallback chown for an inaccessible data mount. Container-local tools still prepare their own ownership. |
| DEP-03 | P2 | Verified and pinned the HTTPS SteamCMD bootstrap SHA-256, with independent digest corroboration from Flathub. Privileged release actions use immutable Git SHAs. SteamCMD's later self-updates remain upstream-controlled. |
| CI-02 | P2 | Verified the Python advisory invocation and implemented deterministic tracked-file checking and exit-code/business-field container smoke assertions. The vulnerability scan is advisory for fixable high/critical findings. |
| DEP-04 | P3 | Verified default-aware bind-path checks and added resolved checks for unpublished RCON and metrics ports across shipped templates. |
| Workshop migration | P1 | Implemented equivalent-source repair and durable seeding before pruning. Tests cover damaged records/objects, active vs older bytes, interrupted publication and cleanup. Previously pruned bytes cannot be recovered locally. |
| Blocked log sink | P2 | Implemented a bounded asynchronous runtime sink, independent fatal capture and a bounded descendant-held stdout drain. Status includes loss counters. The Compose init-enabled default remains supported. |

The [Workshop recovery measurements](workshop-cache-recovery.md) include
three repeated 49-item and 18-transition runs, zero warm PAK placements,
transfer counts and Linux ext4 disk allocation. The extra verification can add
I/O before deleting rollback generations. Historical pre-cache measurements
and current durable-cache measurements represent separate comparisons.
[Backup and restore timing](runtime-hardening-performance.md#pr-24-recovery-transaction-comparison).

## Transaction and downgrade notes

When legacy layout adoption needs to move the lock file, it first owns the
layout gate and the existing legacy lock. Other participants take the layout
gate to select and take the lifecycle lock, then release the layout gate.
Offline remote restore then takes the remote transfer lock and the backup lock.
Local world mutations take lifecycle then backup. Steam work takes its own lock
under lifecycle ownership. Online snapshot backups take only the backup lock.
The remote worker takes the transfer lock before queue mutation, and queue
history reads never hold a queue lock while waiting for a backup lock.

Staging and undo copies reside on private filesystem paths. Replacement files
use same-directory rename, which accommodates the installed layout and separate
backup mount. Rollback preserves the actual pre-state, including SQLite
sidecars. It is repeatable after an interrupted recovery. See
[world recovery instructions](../backups-and-restore.md#recover-an-interrupted-restore-or-import)
and [offsite storage](../remote-backup.md) before downgrading.

## Deployment gates

1. **Merge** after exact-head CI and owner review of the transaction and package
   policy changes. Review residual filesystem and native check scope below.
2. **Release candidate** from protected `main` after successful post-merge CI.
   The owner configures the `release` environment to allow only protected main,
   require an independent reviewer, and block self-review.
3. **Promote** only after the short functional acceptance record and exact-image
   checks are complete. The review snapshot had no effective protection rules
   on main and no `release` deployment ref policy. [Release runbook](../release-runbook.md).

Use the [short functional checklist](runtime-hardening-acceptance.md#manual-gates-on-a-disposable-linuxamd64-stack)
for native install, Workshop and client testing. A2S output alone does not
establish character creation, world saving, rejoin or mod-pack compatibility.

## Validation attained

### Automated and synthetic

- The isolated AMD64 Linux run with Python 3.14.4 passed **860 unit tests**.
  Ruff, compilation, Bash syntax, ShellCheck, tracked-file checks, docs and
  workflow structure checks passed. Compose 5.8.1 passed **25 checks**.
- The disposable S3 integration passed **five tests**. The exact-run policy and
  loopback registry test verified rejection and identical-digest copies
  without writing to a published registry.
- Local container integration passed **33 checks** using the real runtime and
  mock SteamCMD and game. The explicit 1 GiB disk-floor override applied only
  to this mock run after the first attempt hit the ordinary 10 GiB floor.
  The Wine 10.0 prefix smoke and CLI business-field smoke passed. The
  entrypoint fixture exercised disposable bind paths, ownership opt-out,
  legacy adoption and recreation with a named volume.
- The first hosted remediation run exposed a missing recovery-drill caller
  migration and an environment issue in example Compose resolution. The
  drill now shares restore's bounded scanner, and Compose verification uses
  an isolated template tree with explicit example fixtures.
  [First remediation CI](https://github.com/porkmagus/conan-exiles-legacy-server-docker/actions/runs/49097657567).
- The subsequent hosted run passed static checks, unit tests, real S3,
  promotion dry-run, Linux AMD64 build and smoke, and the advisory scan.
  Follow the PR's exact-head run for the archive metadata and named-volume
  follow-ups. [Hosted validation at `6b0e530`](https://github.com/porkmagus/conan-exiles-legacy-server-docker/actions/runs/49098034019).

### Bounded native checks

The native run used isolated project-relative binds on ext4, an AMD64
container, and UDP listeners published only on loopback. At startup, disk
free was 13.66 GiB. The runtime source was
`6b0e53062a91b89b62b1eae6906ea5772ce5801b`, and the local image identifier was
`sha256:f868c3cda5ae00ef34fb4ee3578763b3d0e1ef98357352961f2a50512ba21a2a`.
That image reported 3,750,028,903 bytes through Docker image inspect. It used a
local development label. Registry compressed bytes require a separate
measurement and are outside this comparison.

| Native check | Result |
| --- | --- |
| Fresh anonymous install | The manifest contained app 443030, build 24269196 and beta key `conan-exiles-legacy`. |
| Explicit vanilla | An explicit empty selection produced a zero-byte modlist and zero activated PAKs. The running game answered A2S with the configured identity. Startup reported 312.6 s including Steam and first Wine launch. |
| Warm restart | The new supervisor start and game launch reached query readiness again in 64.2 s. The runtime reported database writes and child exit code 0 on both stops. |
| Resource sample | Near first readiness, Docker reported 3.303 GiB container memory, 78.14% CPU, 65 PIDs and 482 MB read / 6.24 GB written. This is a point-in-time container sample. |
| Backup and restore | A separate synthetic row was deliberately changed after backup in the disposable native Saved tree. Restore returned the expected row, and `PRAGMA integrity_check` passed for both the fixture and actual game DB. |
| Legacy layout adoption | The disposable native state was moved to the old dot-directory layout. The production configuration entry point adopted it and preserved the world and fixture. |
| Unavailable selection | Live SteamCMD returned File Not Found for one deliberately nonexistent item. Preparation reached a failed state before launching Wine and the zero-byte modlist kept its previous hash. |

The first test wrapper stopped after a `su`-based file probe failed after the
second shutdown. A follow-up verified the file directly and ran backup,
restore and legacy adoption through the supported entrypoint. The unavailable
selection wrapper matched an outdated error string. The exit status, actual
log and unchanged modlist established the refusal. No client was
available to verify character creation, client save and rejoin. The original
known-good 44-item pack and exact historic Workshop versions were unavailable
for this test. The 49-item and 18-transition measurements use synthetic content.

The tests exercise interruption by process death and injected fsync failure.
They do not simulate a host power cut or qualify an NFS server with root
squashing. Optional metrics load, real-provider offsite behavior and the
release environment policies retain the constraints recorded above.
