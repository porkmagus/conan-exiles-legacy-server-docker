# Legacy runtime hardening audit

## Baseline and scope

The clean starting tree was `7ac5d53200a7a207b97a7ee1a501b843cf0d8105`.
PR #23 was open at `76b420bd39ad66996774d14f5d406d46d0d57586`. Its CI passed.
The owner authorized merging it during the audit. The draft audit branch is
based on the resulting `a336c7539b21dfc2cb34a06beca519ea0b9c2fa3`; its CI also
passed. [Original main CI](https://github.com/porkmagus/conanexileslegacy/actions/runs/49062850447),
[PR #23 CI](https://github.com/porkmagus/conanexileslegacy/actions/runs/49074744565),
[post-merge CI](https://github.com/porkmagus/conanexileslegacy/actions/runs/49088400744).

GHCR was inspected using its unprefixed SemVer tags. The incident deployment
reported v1.4.0. The `1.4.0` tag resolved to the OCI index
`sha256:59364e3fafd23e8a2c5febb68eef548cf7f64672b1005be6cb282fa20c80b29c`
and Linux/amd64 manifest
`sha256:6f671a73a0a297605108f38a0b75b9eeb73df3bf09b252c61cba5b819d7f97f0`.
The already published `1.5.0` and `latest` both resolved to
`sha256:b6ba50ae7fe1c54b028aad3c45689e145aefc4cb8408920fa29edef2443afafc`,
with Linux/amd64 manifest
`sha256:257abdac85bdd2958a17e72635a3ff4db3ea59de1909c067ca007ba1d2c30840`.
The recorded promotion moved `1.5.0-rc.1` to `1.5.0` and `latest` at the
same digest before the audit. [Candidate run](https://github.com/porkmagus/conanexileslegacy/actions/runs/49064693012),
[promotion run](https://github.com/porkmagus/conanexileslegacy/actions/runs/49065678125).

Local host was Apple M4, Darwin 27.2.0 ARM64, APFS SSD. Python 3.14.11 with the
hash-pinned runtime requirements, pytest 9.2.0, xdist 3.9.0, age and ShellCheck
were available. Docker client 29.10.2 and Compose 5.8.1 were present. The Colima
daemon was stopped and no native Linux/AMD64 game host or Legacy client was
used. The initial test setup lacked pytest, then lacked the locked runtime
dependencies. After installing both in an isolated environment, the original
CI test command passed **728 tests in 19.11 s**. Local baseline Compose
reported 24 passed and one default-field assertion failure.

## Runtime ownership map

| Area | Source and contract checked |
| --- | --- |
| Container and configuration | `src/Dockerfile`, `src/entrypoint.sh`, root and build Compose, Portainer stacks and supported examples. The entrypoint prepares the bind mounts, drops privileges, and passes control to `conand`. `paths` and `layout` adopt legacy state. `envcfg`, `config`, `ini`, `profiles` and `kv` own parsing, precedence and the effective install configuration. |
| Startup, jobs and recovery | `daemon`, `jobs`, `fsutil`, `maintenance`, `schedule` and `crashbrake` own lifecycle lock, synchronous startup, background jobs, supervised game/Wine process and persisted lockout. Ready is an A2S observation. Backoff and operator resume are separate lifecycle transitions. |
| Installation and mods | `steam` owns SteamCMD and app verification. `workshop` resolves ordered collection policy. `mods` turns an exact selection into a generation and atomic modlist, and `modlock` compares pinned manifests and retained rollback targets. `modcache` owns local cache records and Steam freshness hints. |
| Persistent world and offsite | `backup`, `portable`, `encryption`, `remote`, `remotequeue`, `retention`, `recovery`, `repair`, `drill` and `storage` own SQLite snapshots, restore or migration staging, archive lifecycle and the S3 commit queue. The [independent ledger](audit-runtime-review.md) identifies trust and transaction gaps. |
| Control and evidence | `cli`, `admin`, `doctor`, `diagnostics`, `log`, `logscan`, `progress`, `a2s`, `rcon`, `events` and `metrics` own commands, query/admin I/O, notifications, progress, and evidence output. Local status, raw child logs and exported artifacts have different trust and retention needs. |
| Build and delivery | All workflows and build/release helpers were reviewed. The existing main/PR split, one scan per image and exact-digest release mechanics are retained. The [independent ledger](audit-runtime-review.md) records gaps in release authorization and evidence binding. |

## Incident and remediation ledger

Line references in the independent ledger are against the audited SHA.
References here name the current functions to make changes easy to locate.

| ID and severity | Trigger and observed result | Expected, decision and risk | Evidence and status |
| --- | --- | --- | --- |
| WS-01 P0 | `modcache.ModCache` and `mods.ModManager._prune` reused bytes from rollback generations. With retention 2, selection churn deleted the last sources. | Retain verified content independently. Commit each item record only after its PAKs are placed. Copy/reflink isolation costs additional local space. | Fixed. The 45-item churn regression failed on the original baseline and passes with 18 changes and recreated managers. The 49-item mock integration measures 46 requests restoring the baseline versus zero after the change. |
| WS-02 P0 | `mods.finish_plan` treated explicit empty manual selection as a failed download and could launch old mods. | Commit an empty modlist; keep verified content. Unset selection preserves the on-disk modlist. Pin checking applies to the empty selection. | Fixed by merged PR #23 and integrated coverage. `test_explicit_empty_selection_clears_active_modlist_on_startup`, plus empty migration and re-add tests. |
| WS-03 P0 | `daemon._sync_selection` and `_prepare_collection` treated any old modlist as an acceptable startup fallback. Persisted brake resume bypassed mod preparation. | Block launch on a failed configured change, retain disk state and report requested vs retained IDs. Only documented partial policy may activate a subset. A failed automatic refresh can reuse the exact verified manual selection. | Fixed. Explicit change and brake-resume regressions use supervisor entry points. Native recovery remains pending. |
| WS-04 P1 | `daemon._mods_check_job` prepared only downloaded items in staging, and `_stale_items` wrote changed hints before activation. A one-item check could fail to build the candidate and then miss the update at the next check. | Keep verified unchanged inputs in prepared candidates and commit changed metadata hints after verified same-byte confirmation or activation. Metadata and byte proof remain separate. | Fixed. `test_delta_prepares_complete_candidate_and_commits_hint_at_activation`. |
| WS-05 P1 | `mods.stage` and active manifest readers trusted inconsistent modlist/manifest combinations; staging names could collide within one process and second. | Match the entire ordered managed modlist, validate manifest identities, refuse linked PAK paths, use unique staging dirs and protect cache mutation with lifecycle exclusion. | Fixed for normal managed paths. Read-only legacy repair still recognizes managed portions of mixed lists. The live workspace is writable by the service user; arbitrary concurrent replacement by that account is outside the trusted-input contract. |
| CR-01 P1 | `daemon._launch` counted retry as another phase and printed 7/6. | Keep phase bounded, preserve startup elapsed and attempt number across pre-ready retries, and terminate progress on lockout, stop or failure. | Fixed. `test_native_incident_report_keeps_the_failed_attempt_when_the_retry_succeeds` checks three launches, two exit-3 reports and backoff. Existing brake tests exercise persistence/reset. |
| CR-02 P1 | `logscan.GameLogClassifier` lost `DumpDependencies` immediately before the banner. | Retain bounded, ordered export/import evidence and source location in the crash record. | Fixed. Baseline replay had no dependency chain. The daemon replay checks both shared paths and `AsyncLoading.cpp:3485`. |
| CR-03 P1 | Runnable-thread forms before and after the banner were lost or separated by formatting. The daemon could snapshot before stdout reached EOF. | Attribute the thread once, preserve the last available lines, and bound any drain wait. | Fixed for the replay and classifier fixtures. Incomplete drain is flagged. Independent watchdog or decoupled logging remains open for a persistently blocked output sink. |
| CR-04 P1 | `steam.workshop_download` replaced selection totals with the five-item transfer batch and left it displayed as running at launch. | Track immutable selection counts, transfer activity, activated PAK count and operation revisions separately. Reject obsolete and background callbacks for the foreground operation. | Fixed. Report replay checks 49 requested and resolved, 44 reused, five transfers complete and 54 PAKs. A real SteamClient stream test covers duplicate and stale callbacks plus retry. |
| CR-05 P1 | Missing-package attribution could lose nearby dependent paths or imply implicit ownership. | Attribute paths and bounded namespace evidence. Verified Workshop IDs require evidence beyond a UE4 namespace. | Fixed for the tested UE4 record formats. Bounded structured evidence keeps distinct missing and dependent paths, multiple namespaces, and unknowns. Any incomplete or ambiguous attribution remains unassigned. |
| HL-01 P1 | Any A2S reply could satisfy ready, and challenge and response used separate UDP sockets. | Accept the effective server name when known, expose query reachability separately, and keep challenge exchange on the same socket and attempt budget. | Fixed in `daemon._health_check`, `config.Configurator._effective`, `a2s.query`. Loopback tests cover mismatch and source-port continuity. Real query and gameplay acceptance remain pending. |
| LC-01 P2 | Broken output stream could stop the child log pump. Wildcard wait could steal another subprocess's result in Init-enabled Compose. | Bound retained/read log chunks, keep the alternate file sink and child drain on broken pipe, leave reparented children to the container init. | Fixed in `log.Logger._write`, `daemon.Child._pump`, and `_reap_orphans` when non-PID1. PID1 without init and indefinitely slow output need separate coverage. |
| LC-02 P1 | Resume after brake reset could publish the request ID before its final outcome. The Linux unit job observed the race during game launch. | Record the request acknowledgement after launch preparation, and let the CLI finish only when the matching outcome is available. | Fixed with a regression inspecting an intermediate status publication. [First draft CI](https://github.com/porkmagus/conanexileslegacy/actions/runs/49090444753). |
| DATA-03 P1 | Raw SQLite import omitted committed WAL contents. | Snapshot committed state using the SQLite backup API. | Fixed. The regression imports a committed row still held in the source WAL. See [independent ledger](audit-runtime-review.md). |
| DATA-04 P1 | Same-second retention with keep=1 could prune the archive just published. | Protect the successful archive and resolve same-second ordering. | Fixed. The regression verifies both the returned archive and checksum sidecar. See [independent ledger](audit-runtime-review.md). |
| CI-02 P2 | The Python dependency advisory invoked `python -m pip-audit`, an invalid module name, so the advisory silently failed under `continue-on-error`. | Invoke the actual `pip_audit` module and keep the advisory policy. | Fixed. `python -m pip_audit -r src/requirements.txt` completed locally and reported no known vulnerabilities. [Hosted log exposing the misconfiguration](https://github.com/porkmagus/conanexileslegacy/actions/runs/49090674668). |
| DEP-04 P3 | Compose 5.8.1 omits the default `create_host_path` value from rendered bind mounts. | Check effective host-directory creation, mount type and path, including rejection of explicit false. | Fixed. `tools/check_compose.sh` 25/25. [Compose specification](https://compose-spec.github.io/compose-spec/spec.html#long-syntax-5). |

The remaining data safety, remote, control, entrypoint and release findings are
tracked in the [independent ledger](audit-runtime-review.md). In particular,
DATA-01/02 (lifecycle exclusion and recoverable restore), DATA-05/06 (remote
commit retry and retention), DATA-07 (portable redaction), DEP-01 and CI-01
remain release-review items. Source-level risks there have separate test and
reproduction notes. No exploit reproduction was needed for the defensive
audit. Test evidence does not establish a cause for the incompatible cooked
asset, earlier character-creation failures, or removed controller references.

The baseline probe fed the first sanitized HamCult sequence into the original
classifier and got `AsyncLoading.cpp:3485` with `thread=null`,
`thread_crashes=null` and `dependency_chain=[]`. Repeating the Wine stage
through its original stage method reached 7/6. Feeding the planned 49/44/5
selection followed by the original batch initialization replaced `requested`
with 5. These are focused baseline reproductions. The candidate regression
exercises the daemon and serialized crash report end to end.

## Supporting evidence

- [Performance commands and samples](runtime-hardening-performance.md)
- [Acceptance and rollback checklist](runtime-hardening-acceptance.md)

## Storage decision and compatibility

The durable object is an item-version directory. Its identifier covers the
ordered relative PAK names and hashes, and its item record binds the ID to app
440900 and the verified source generation/build when known. A record is
published after verification, file fsync and directory sync. An interrupted
migration can leave unreferenced objects and remains retryable. Rollback cleanup
runs only after migration and cache writes succeed. Missing global hints do not
discard per-item cache records. Invalid records never authorize a byte.

Hardlinks would share mutable state between the cache and the workspace and
would defeat corruption isolation. Activation continues to use ordinary
generation files with the historical path shape for Wine, Steam tooling, legacy
workspaces and downgrade. Linux reflinks can share file extents without
sharing inodes. Where cloning is unsupported, a verified byte copy and a
free-space check are used. Same-filesystem reflink and byte-copy behavior on
production storage still needs native qualification. Reports count per-file
allocated blocks, which can include shared extents more than once.

No quota or age default silently evicts current items. Prune is offline and
limited to superseded versions with a verified replacement; it retains
unparseable or damaged slots. Reporting is read-only, though verifying cleanup
candidates may read PAK bytes. Startup status shows cache verification and
transfer counts. Disk exhaustion fails activation, with previous modlist still
present. During downgrade v1.4.0 can still use ordinary generation files and
can re-fetch content already pruned from those generations. Leave the
independent store in place for a later upgrade.

The work does not add a new Compose mount, port, or environment setting.
Standalone managed apply and cache prune require the lifecycle lock. Make
selection changes through Compose while the server is stopped or being
recreated. Configure and verify the chosen generation before rejoining a world.
