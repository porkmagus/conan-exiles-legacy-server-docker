# Independent runtime audit

The [PR #24 remediation report](pr24-remediation.md) records the current
status and regression evidence for these historical findings.

Reviewed on 2026-12-13 at [7ac5d53200a7a207b97a7ee1a501b843cf0d8105](https://github.com/porkmagus/conan-exiles-legacy-server-docker/tree/7ac5d53200a7a207b97a7ee1a501b843cf0d8105) in the Conan Exiles Legacy fork, `porkmagus/conanexileslegacy`. All repository paths and line numbers below refer to that revision.

The first fixes should protect world data during restore and migration, keep the offsite copy recoverable after retries or pruning, and tighten the release and root-startup trust boundaries. The ledger is ordered by priority. **P1** covers credible data loss, credential disclosure, or a privileged trust boundary. **P2** covers reliability, verification, and defense-in-depth gaps. **P3** covers tooling and operator-facing discrepancies. Every item is open at the audited revision.

## Scope and verification

Reviewed local backup, restore, migration, portable bundles, remote queue and S3 recovery, retention, storage cleanup and layout migration. Traced A2S readiness, RCON, maintenance and crash controls, notifications, metrics, diagnostics, Steam depot verification, configuration precedence and secret handling. Reviewed the Dockerfile, entrypoint, Compose and Portainer deployments, supported examples, the acceptance template, and all seven workflows and their relevant validation scripts. Workshop and progress internals were outside scope. The review followed their callers only where they meet these boundaries, such as world restore metadata and shutdown.

| Evidence | Result |
| --- | --- |
| Local unit suite on a clean export of the audited SHA | Python 3.14.11, four workers, existing fixtures and configured pytest settings. 728 passed. Runtime dependencies came from `src/requirements.txt`. |
| Local static checks | Ruff, the repository workflow and Compose settings checks, base-label consistency, documentation links, Bash syntax, and warning-level ShellCheck for tracked shell scripts passed. Actionlint 1.7.12 passed with its optional shell and Python linters disabled. Its default invocation reported inline shell warnings, including `SC2337` in the CI tracked-file check at `.github/workflows/ci.yml:92–99`. |
| Local Compose contract | Docker Compose 5.8.1 ran the existing script in a temporary export. 24 passed and one assertion failed. The bind paths and mount types were correct, and Compose rendered `bind: {}` where the check expected explicit `create_host_path: true`. The failure is recorded in DEP-04. |
| Hosted checks on the audited SHA | GitHub reported success for static, unit, remote S3 integration, Linux/amd64 image and container integration, and local-registry promotion mechanics. The recorded candidate and promotion dispatches also concluded successfully. [CI run](https://github.com/porkmagus/conan-exiles-legacy-server-docker/actions/runs/49062850447), [candidate run](https://github.com/porkmagus/conan-exiles-legacy-server-docker/actions/runs/49064693012), [promotion run](https://github.com/porkmagus/conan-exiles-legacy-server-docker/actions/runs/49065678125). |
| GitHub release settings | The read-only API reported a required-reviewers rule for `release`, self-review prevention disabled, and `deployment_branch_policy: null`. The effective rules endpoint for `main` returned an empty list and the classic protection endpoint reported the branch unprotected. This is the repository state observed on the review date. [GitHub deployment protection rules](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments). |

## Prioritized ledger

### P1

#### DATA-01 · Hold lifecycle exclusion throughout offline mutations

The daemon owns `lifecycle.lock` while serving. Local restore, portable import, repair and cleanup use a point-in-time lock check and then mutate under another lock or without a held lifecycle lock. A concurrent startup can therefore overlap with world replacement, depot repair or cleanup. Standalone install and update also bypass this lock, and remote restore with `--install` can install and mark the depot verified before local restore reaches its running-server check. Remote restore also shares predictable staging filenames between concurrent invocations. Acquire the lifecycle lock before mutation or shared staging, hold it through completion, and define a consistent order with the backup and portable locks. Use per-invocation remote staging. Keep the live snapshot path independent.

- Evidence. `src/cond/daemon.py:649–675`, `src/cond/fsutil.py:24–76`, `src/cond/backup.py:396–436`, `src/cond/portable.py:965–1007`, `src/cond/recovery.py:187–246,262–267`, `src/cond/repair.py:261–294`, `src/cond/storage.py:91–123`, `src/cond/cli.py:455–489,2284–2297`, `src/cond/steam.py:171–192`.
- Coverage. Restore and repair reject an already-held lock, the daemon rejects a second launch, and cleanup rejects an active backup. Coverage begins with an existing lock holder. Add ordering tests in both directions, including remote install preflight. `tests/unit/test_backup.py:173–181`, `tests/unit/test_admin_repair.py:165`, `tests/unit/test_daemon.py:248`, `tests/unit/test_storage.py:114`.

#### DATA-02 · Preserve a recoverable world after an interrupted apply

Local restore stages and fsyncs files before committing them, but commits one file at a time. It removes old database sidecars before each replacement. A failure in the commit loop can leave a mixed world, with a safety copy requiring manual recovery. Portable import has in-process rollback, but its on-disk journal initially records empty file lists and suppresses write errors. Its interruption helper only reports and clears the record, and the daemon startup path has no caller for it. Make an unresolved apply visible at startup and persist enough information to recover from a failure after the first replacement. Keep the safety archive until resolution.

- Evidence. `src/cond/backup.py:423–440,504–559`, `src/cond/portable.py:989–1018,1234–1303`, `src/cond/daemon.py:681–768`.
- Coverage. The local interruption test injects failure during staging. Portable tests cover ordinary exception rollback and call the interruption-reporting helper directly. Add post-replacement failure and restart coverage. `tests/unit/test_backup.py:259–269,488–511`, `tests/unit/test_portable.py:286`, `tests/unit/test_faults.py:158–165`.

#### DATA-03 · Preserve committed WAL data when importing raw worlds

Raw import copies the source database file and drops destination WAL/SHM sidecars before checking database integrity. A source with committed transactions still in its WAL can pass the integrity check on an older snapshot. Use the SQLite snapshot path for raw imports, or require a clean checkpoint and reject sources whose database and journal state cannot be reconciled. [SQLite WAL persistence](https://www.sqlite.org/wal.html#the_wal_file).

- Evidence. `src/cond/portable.py:878–895,997–1005,1030–1039,1210–1231`. Bundle export uses the SQLite backup API through `src/cond/portable.py:666–670` and `src/cond/backup.py:592–634`.
- Coverage. The local backup test covers a live WAL and the migration test covers a raw world copy. Add a raw-import fixture whose newest committed row exists in the WAL. `tests/unit/test_backup.py:95–114`, `tests/unit/test_portable.py:232–250`.
- **Resolved.** Raw directory and archive imports stage a self-contained SQLite snapshot before replacing the target database. The regression `test_raw_import_preserves_committed_wal_rows` verifies that both import forms preserve a row committed only to the WAL, publish no source sidecars, and leave the source database and WAL contents unchanged.

#### DATA-04 · Keep the backup just reported as successful

Creation appends a counter to a same-second filename collision, then retention sorts full filenames in reverse lexical order. For the same timestamp and reason, the original name sorts ahead of the new counter-suffixed name. With retention set to one, the second archive and its sidecar can be pruned before `create()` returns success, so the subsequent offsite enqueue can point at a deleted archive. A pre-restore or pre-import safety copy can also be affected. Keep each newly published archive through its transaction and order candidates chronologically with a deterministic tie-break.

- Evidence. `src/cond/backup.py:163–177,219–238,306–329,431–436`, `src/cond/portable.py:977–987`, `src/cond/daemon.py:523–547`, `src/cond/cli.py:1463–1486`.
- Coverage. Retention uses distinguishable timestamps, the same-second test checks distinct IDs, and pending-upload protection covers paths already known to the queue. Add a same-second retention-one case that checks the returned archive and sidecar. `tests/unit/test_backup.py:135–147,270–302,529`.
- **Resolved.** Publication reserves the first retention slot for the new archive. Other same-second archives are ordered by file modification time with a deterministic filename tie-break. New backup IDs include a per-creation nonce so a pruned filename can be reused safely. The regressions `test_same_second_backup_survives_retention_at_publication` and `test_prune_orders_same_second_backups_by_write_time` cover timestamp ties, checksum sidecars, ID uniqueness after filename reuse, and ordering across reasons.

#### DATA-05 · Resume encrypted uploads after a partial remote commit

The uploader encrypts on every attempt, uses the same remote key, publishes the archive before the completion manifest, and removes the work ciphertext in cleanup. Age generates fresh ciphertext on re-encryption. If the object was accepted and the manifest write or acknowledgement failed, replay produces a different checksum under the same key, which the store refuses. The backup can remain unlisted or the queue can report failure for an already complete backup. Preserve the exact ciphertext and its metadata until completion, or reconcile a verified existing object and manifest before re-encrypting. [Age file format](https://age-encryption.org/v1).

- Evidence. `src/cond/remotequeue.py:341–357,532–618`, `src/cond/encryption.py:147–178`, `src/cond/remote.py:319–353,443–497,654–700`.
- Coverage. Queue tests cover transient errors and operation ordering. Recovery tests cover encrypted success and wrong keys. Add interruption after object acceptance and ambiguous completion after manifest publication. `tests/unit/test_remote_queue.py:168–207,229–243`, `tests/unit/test_recovery.py:291–337,361`.

#### DATA-06 · Retain a verified remote recovery point before deletion

Remote retention fills its keep budget using existence and byte length. It omits the checksum-metadata comparison already used by shallow verification. A newer object with matching length and conflicting checksum metadata can therefore displace an older usable backup when prune is applied. Make the retention classifier use the same verification rules as remote verification, and define when missing metadata requires a deep check before deleting the last verified recovery point.

- Evidence. `src/cond/retention.py:130–181`, `src/cond/remote.py:702–734`, `src/cond/cli.py:1640–1661`, `docs/remote-backup.md:184–196`.
- Coverage. Existing tests protect known-good backups against missing and size-mismatched objects, and deep verification downloads and hashes. Add a same-size checksum mismatch and verify that a usable older backup survives. `tests/unit/test_retention.py:127–145,162–184`, `tests/unit/test_remote_store.py:283–293`.

#### DATA-07 · Redact every occurrence of bundle credentials

Portable export reports secrets omitted by default. Its redactor recognizes three exact key spellings, and its INI setter updates only the first matching assignment in the first matching section. Case variants or repeated password assignments can survive in an otherwise redacted export. Apply redaction to each matching line using the same normalization as INI lookup, including repeated sections, and check the resulting archive contents and metadata.

- Evidence. `src/cond/portable.py:80–81,607–629,671–680,715–728`, `src/cond/ini.py:49–80,92–116`.
- Coverage. Bundle export and the encryption requirement are tested with canonical key fixtures. INI tests confirm case-insensitive lookup. Add mixed-case and duplicate credential fixtures to the bundle test. `tests/unit/test_portable.py:369–401`, `tests/unit/test_ini.py:57–64`.

#### DEP-01 · Keep privileged ownership bookkeeping out of writable runtime state

The root entrypoint migrates and creates state inside the game data mount, then reads and writes an ownership marker and a fixed temporary path there before dropping privileges. These filesystem operations lack a check that their parent and files stay within a trusted directory and are regular, non-link entries. This crosses the root/service-user boundary when the mounted tree is writable by the service account or restored from another source. Move privileged bookkeeping into root-controlled state, or use link-safe filesystem operations within a verified directory. Preserve supported legacy-layout adoption.

- Evidence. `src/entrypoint.sh:24–28,59–89,100–124,143–159`, `docker-compose.yml:68–78,330–333`, `src/cond/paths.py:96–127,214–257`.
- Coverage. CI checks fresh bind creation and final INI ownership. Runtime layout tests cover legacy migration. Root marker handling on an existing, service-owned tree needs Linux-container coverage. This is a source-level trust-boundary finding. `.github/workflows/ci.yml:532–553`, `tests/unit/test_layout_migration.py:124`.

#### CI-01 · Bind package publication to reviewed refs and tested artifacts

All three package writers declare a shared release environment and concurrency group. The observed environment gates on a reviewer and has no deployment-ref policy. Candidate dispatch also accepts a stable-looking version, and the tag trigger has no reviewed-commit check. Promotion and retag verify the digest against the supplied source tag but require no successful test or acceptance record for that exact digest. The normal CI image is built separately with different cache and publish settings. This leaves the runbook's reviewed-ref and digest-acceptance steps procedural. Enforce allowed release refs and candidate suffixes and make promotion and retag require acceptance evidence bound to the digest. Keep the existing digest equality and no-overwrite checks. [GitHub deployment protection rules](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments).

- Evidence. `.github/workflows/release-candidate.yml:9–64,97–126`, `.github/workflows/promote.yml:44–78,95–147`, `.github/workflows/retag-latest.yml:35–95`, `.github/workflows/ci.yml:181–212`, `docs/release-runbook.md:27–57,76–107`, and the release-settings API observation above.
- Coverage. Hosted dispatches show the normal candidate/promotion paths succeeded for this SHA. The workflow structure check validates the environment name, and the dry run checks registry copy mechanics. Neither checks artifact acceptance policy. `tools/check_workflows.py:59–86`, `tools/release-dry-run.sh:45–132`.

### P2

#### DATA-08 · Verify the archive contents that will actually be installed

Local verify checks the outer SHA-256 and sizes of listed entries. Restore installs all files under `Saved` and checks SQLite, without matching the extracted set or contents against the manifest hashes. Portable inspect similarly checks listed lengths, and portable apply discovers files from the extracted tree without calling inspect or validating its file list. Validate normalized entries, duplicates, expected files and hashes before apply, with explicit compatibility for old archives. Bound parsing and extraction work. Local streaming extraction only checks free space between regular members, and portable tar indexes the full archive before applying member budgets.

- Evidence. `src/cond/backup.py:341–392,462–522,652–692`, `src/cond/portable.py:362–438,783–789,815–895,928–951`.
- Coverage. Existing tests cover outer checksum changes, a missing listed entry, late invalid paths, low space, portable links and duplicates, and a member-count budget. Add same-length corruption, a manifest/member-set mismatch, and an early bounded exit. These checks concern integrity and resource use. Archive provenance remains a separate operator trust decision. `tests/unit/test_backup.py:116–134,414–459,460–488,513–527`, `tests/unit/test_portable.py:343–368,438`.

#### DATA-09 · Make the documented missing-sidecar restore path reachable

The local restore CLI runs strict verification for its preview before forwarding `--allow-unverified` to the manager. An absent checksum fails during that initial verify even with explicit confirmation. The manager already contains the unverified fallback with extraction and SQLite checks. Route preview and apply through a coherent verification policy, retain an explicit confirmation, and keep the checksum status visible. `src/cond/cli.py:1489–1515`, `src/cond/backup.py:411–460`, `docs/backups-and-restore.md:108–122`.

- Coverage. The suite requires a sidecar for normal verification and exercises manager-level restore. Add a CLI test for the documented opt-in with a missing sidecar. `tests/unit/test_backup.py:126–161`, `tests/unit/test_cli.py:44–115`.

#### DATA-10 · Keep local plaintext staging private from creation

Local backup work directories and temporary tar files are created under the process umask; the final archive receives mode 0600 after publication. Raw INIs are copied into staging. On a shared, traversable bind mount, default umask permissions can expose in-progress content even though finalized files are private. Apply private directory and file modes before writing. Use the same rule for restore work and plaintext portable output, which currently copies directly to the destination before chmod.

- Evidence. `src/cond/backup.py:148–150,189–205,242–259,282–303,423–425,489–501`, `src/cond/portable.py:738–758`, `docker-compose.yml:330–333`.
- Coverage. Existing write and fsync failure tests check cleanup, and age tests check finalized ciphertext permissions. Add assertions on work tree and output modes during writing under a permissive umask. Host filesystem and mount permissions determine who can reach the work tree. `tests/unit/test_backup.py:329–369`, `tests/unit/test_encryption.py:40–54`.

#### DATA-11 · Serialize remote queue claims and represent uncertainty accurately

The uploader chooses a due job before taking the cross-process transfer lock. Claiming by ID then unconditionally changes its state; a second worker with a stale selection can re-run a completed transfer. `sync` retries journaled failures only, and an archive whose enqueue failed is not rediscovered there. Prune's dry-run obtains protection through the quarantining loader, which can rename a broken journal. On providers without conditional writes, a HEAD then unconditional PUT cannot protect against independent concurrent writers. Recheck eligibility under the transfer lock, preserve read-only previews, make missed enqueue auditable and recoverable, and state the remote single-writer constraint. [Amazon S3 conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html).

- Evidence. `src/cond/remotequeue.py:177–217,227–295,326–357,470–522`, `src/cond/cli.py:1627–1649`, `src/cond/remote.py:443–524`.
- Coverage. Existing tests cover deduplication, journal recovery, retries and collision behavior with a fake store. Add daemon/manual overlap, enqueue recovery and dry-run filesystem invariance. Actual conditional-write guarantees vary by provider. `tests/unit/test_remote_queue.py:68–139,183–207`, `tests/unit/test_remote_store.py:136–240,254–282`.

#### NET-01 · Align health freshness and shutdown budgets with configuration

The daemon supports a health interval up to 600 seconds. The container health command expires a successful query after a fixed 90 seconds, so a healthy server can alternate between healthy and unhealthy at supported settings. Conversely, persisted planned-maintenance states pass without any freshness test. Shutdown also runs a synchronous backup after game stop and may wait for a prior job. The shipped 180-second stop grace period gives no bound for that total or for enlarged shutdown and escalation values. Derive health freshness from the actual probe schedule, require fresh maintenance state, and budget post-save work within the external stop window.

- Evidence. `src/cond/envcfg.py:825–830`, `src/cond/daemon.py:604–636,2073–2118,2157–2221,2908–2959`, `src/cond/cli.py:2187–2209`, `docker-compose.yml:72–75`, `src/Dockerfile:198–201`.
- Coverage. Tests cover normal freshness, maintenance success, query failure, escalation and shutdown backup. Add configured long intervals, stale maintenance state and near-budget shutdown with a pending backup. `tests/unit/test_cli.py:44–80`, `tests/unit/test_daemon.py:102–159`, `tests/unit/test_daemon_v12.py:75–100`.

#### NET-02 · Bound the RCON and metrics transports end to end

RCON caps individual packets, but exact reads use the socket's per-read timeout and can overrun the outer operation deadline. An authentication exception also skips normal context-manager cleanup. The metrics listener uses one thread per connection with a socket timeout and no active-worker cap. Its configured backlog is assigned after construction, and IPv6 literals are accepted by settings while the listener uses the default IPv4 server class. Use deadline-aware RCON reads and deterministic cleanup, validate supported metrics address families, and bound active scrape workers. Keep the current private defaults.

- Evidence. `src/cond/rcon.py:40–45,56–139`, `src/cond/envcfg.py:614–627`, `src/cond/metrics.py:651–713`, `docker-compose.yml:229–243,320–328`, `examples/metrics/docker-compose.yml:20–39,59–70`.
- Coverage. Tests cover successful RCON, rejected credentials, refusal, and metrics routing and label filtering. They do not exercise an aggregate RCON deadline or concurrent metrics capacity. Public reachability depends on operator networking. `tests/unit/test_rcon.py:88–119`, `tests/unit/test_metrics.py:168–201,389`. [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/).

#### NET-03 · Associate readiness and maintenance with the expected A2S peer

The runtime probes loopback and accepts the parsed response as readiness and player-count evidence. The UDP helper discards the sender address, and the parser result is used without checking the expected server identity. Prefer peer-bound datagrams, and verify any identity fields that are stable on the supported Legacy builds before relying on the result. Loopback A2S remains separate from public listing and connectivity acceptance.

- Evidence. `src/cond/a2s.py:80–117,120–169`, `src/cond/daemon.py:1234–1251,2489–2526`.
- Coverage. Tests cover parsing, challenge, no reply, malformed response and deadlines, and the daemon treats failed queries as unknown player counts. Add a local peer-association test and qualify any identity check on the real game. `tests/unit/test_a2s.py:70–142`, `tests/unit/test_daemon.py:491,679`.

#### NET-04 · Claim and validate maintenance requests before processing

The CLI atomically replaces a single request file. The supervisor reads and then unlinks that pathname in separate operations, so a new operator request delivered between those operations can be lost. The consumer also treats any successfully decoded JSON as a mapping after unlinking it. A malformed record of the wrong JSON type can raise in the supervision loop. Claim a request atomically before decoding, validate the schema and action, and surface any deliberate coalescing to the operator.

- Evidence. `src/cond/cli.py:1381–1405`, `src/cond/daemon.py:946–955,1394–1421,2203–2212`.
- Coverage. Existing tests cover sequential request, cancellation, reset and idempotency. Add overlapping publication and a malformed journal case. `tests/unit/test_cli.py:187–202`, `tests/unit/test_daemon.py:548–572`, `tests/unit/test_crash_recovery.py:314`.

#### CFG-01 · Validate one effective configuration and honor the advertised RCON secret contract

`RCON_PASSWORD_FILE` is advertised by Compose and listed by its contract checker, but settings and the CLI consume only environment values. In addition, advanced password conflict matching is case-sensitive while the INI editor is case-insensitive. The RCON client uses raw password text while the editor trims it. Legacy INI port fallback accepts numeric strings outside the environment validator's ranges and does not revalidate effective collisions. `config validate` scans existing syntax and never runs the override or effective-value pass. Either implement the advertised file input or remove it from the contract. Normalize guarded identifiers and make validation, startup and the clients agree on effective values.

- Evidence. `docker-compose.yml:30–32,230–235`, `tools/check_compose_settings.py:65–70,144–150`, `src/cond/envcfg.py:254–255,662–664,821–823,900–932`, `src/cond/config.py:116–120,263–328`, `src/cond/ini.py:49–80,151–155`, `src/cond/cli.py:568–610,1982–2020`.
- Coverage. Tests cover canonical guard spelling, INI fallback on a valid port, structural config checks, and a missing RCON password. Add file-input parity, normalized guards and invalid effective ports. `tests/unit/test_config.py:100–110,124–131`, `tests/unit/test_profiles.py:181–209`, `tests/unit/test_cli.py:112–119`.

#### DEP-02 · Honor ownership opt-out in every mounted-volume path

`SKIP_OWNERSHIP_FIX` skips the initial adoption loop, but the subsequent writability check can still recursively chown the same mount. This can change host ownership despite an explicit opt-out or make root-squashed mounts fail in the recovery branch. When the option is set, treat a failed permission check as an actionable error and leave mount ownership to the operator. Keep container-local setup explicit.

- Evidence. `src/entrypoint.sh:119–154`, `docker-compose.yml:291–293`, `docs/configuration.md:134–143`.
- Coverage. Image CI verifies ordinary ownership adoption. Add pre-owned, insufficient-access and root-squashed fixture cases where possible. `.github/workflows/ci.yml:532–553`.

#### DEP-03 · Verify supply-chain inputs that run during image build and publication

The Ubuntu base and Python wheel requirements are pinned. SteamCMD is streamed from HTTPS into tar during a root build without an expected content digest or signature. Release workflows also execute tag-referenced actions with package-write permission. Use a verifiable SteamCMD bootstrap artifact and lock release action dependencies to reviewed commits. Keep the weekly cold build for package freshness.

- Evidence. `src/Dockerfile:10–15,35–42,85,165–172`, `.github/workflows/release-candidate.yml:40–46,67–75,97–126`, `.github/workflows/promote.yml:50–54,85–93`, `.github/workflows/freshness.yml:19–58`. [GitHub secure workflow dependencies](https://docs.github.com/en/actions/reference/security/secure-use).
- Coverage. Base-label consistency, dependency installation, SteamCMD bootstrap and vulnerability scanning are exercised. These checks establish build and runtime function. They do not independently verify the SteamCMD download identity or lock action dependencies. `.github/workflows/ci.yml:79–90,330–353,369–410`.

#### CI-02 · Make scanning and smoke evidence match what the gates claim

The secret check is a narrow file-name and password-assignment heuristic. Its tracked-file conditional uses `grep -q` under `pipefail`, so an early match can be lost if the producer exits on a closed pipe. Image scan configuration explicitly runs vulnerability scanning only and the critical/high scan findings are advisory. The container CLI smoke parses output after ignoring the command exit status, which can pass for an error JSON document. Keep the advisory vulnerability policy explicit, use a deterministic tracked-file check, and assert expected exit status and required JSON fields per command. Decide what build-phase secret coverage the project wants before claiming it.

- Evidence. `.github/workflows/ci.yml:85–107,300–328,369–410,436–447`, `.github/workflows/release-candidate.yml:116–126`, `tools/check_workflows.py:77–86`.
- Coverage. Static checks and image smoke passed at this SHA. ShellCheck's default Actionlint integration flags the `grep -q` pattern. Existing checks do not assert those CLI business outcomes or image-layer secret coverage.

### P3

#### DEP-04 · Make Compose checks compare deployment semantics

Compose 5.8.1 omits default `create_host_path: true` from the rendered bind object. The check requires it to be explicit, even though the shipped stack uses short bind syntax. Also, the private-port checks match particular variable spellings rather than resolved ports, and the broader script only checks RCON. Compare the normalized mount paths and default-aware bind options, verify directory creation in the existing container smoke, and assert resolved protocol, target and host bindings for both private services. [Docker Compose bind-mount defaults](https://docs.docker.com/reference/compose-file/container-spec/#volumes).

- Evidence and coverage. `docker-compose.yml:320–333`, `tools/check_compose.sh:67–91,169–190`, `tools/check_compose_settings.py:173–182`, `.github/workflows/ci.yml:532–553`. The scratch run observed 24 passes and the one render assertion failure above. Live bind creation was covered by hosted CI.

## Controls with existing coverage

| Surface | Verified behavior and evidence |
| --- | --- |
| Local data and operations | SQLite snapshots and integrity checks, failed archive publication cleanup, safe-member filtering, retention protections, and isolated remote drill. Existing tests check storage cleanup preservation and idempotent legacy layout migration. `src/cond/backup.py:109–118,193–218,592–649`, `src/cond/drill.py:54–179`, `tests/unit/test_backup.py:95–114,329–388`, `tests/unit/test_drill.py:63`, `tests/unit/test_storage.py:82`, `tests/unit/test_layout_migration.py:124`. |
| Offsite and encryption | S3 enforces an explicit endpoint and TLS verification by default, with an opt-in HTTP path. Downloads enforce byte caps and hash checks. Encryption errors keep the transfer from sending plaintext, and recovery checks the decrypted archive. The real S3 CI job has its own pinned local service. `src/cond/envcfg.py:449–481`, `src/cond/remote.py:249–278,526–605`, `src/cond/remotequeue.py:501–505`, `src/cond/recovery.py:205–229`, `.github/workflows/ci.yml:161–179`, `tests/unit/test_remote_store.py:316–363`. |
| Runtime supervision and controls | The update journal and verified-install checks prevent a half-installed depot from launching. Crash and maintenance tests cover restart limits, stop escalation, coalesced requests and unknown player counts. Admin validates IDs and messages and requires confirmation for changes. Raw RCON is a local operator interface. `src/cond/daemon.py:1394–1450,1503–1532,1593–1662`, `src/cond/admin.py:79–105,108–141`, `src/cond/cli.py:1995–2032,2212–2220`, `tests/unit/test_daemon.py:124–225,401–572`, `tests/unit/test_admin_repair.py:55–105`. |
| Observability and config | Discord uses HTTPS host/path validation, rejects redirects, suppresses mentions and bounds queue and retries. Diagnostics export uses an allowlist, opt-in log collection and shape-based redaction. Profile seeding, idempotent INI writes and diff masking have tests. `src/cond/events.py:126–153,180–275,387–459`, `src/cond/diagnostics.py:60–85,299–406`, `src/cond/config.py:209–237,330–343`, `tests/unit/test_events.py:76–237`, `tests/unit/test_diagnostics.py:34–142`, `tests/unit/test_profiles.py:68–127`. |
| Deployment | Canonical stack uses three project-relative persistent binds, explicit ownership configuration, an init process and `no-new-privileges`. Portainer uses named volumes. The acceptance template and supported examples rendered with fixture settings. RCON and metrics are both disabled and unpublished by default in the canonical stack. `docker-compose.yml:37–50,66–92,229–243,311–335`, `deploy/portainer/stack.yml:15–50`, `deploy/portainer/stack.build.yml:15–42`, `tools/check_compose.sh:115–156`. |
| CI and release | Push and PR paths build and test with explicit permissions. Weekly freshness, manual scan comparison and Wine variants supply advisory evidence. Candidate build records provenance and SBOM. Stable promotion and latest retag use a selected digest and verify the target digest. `.github/workflows/ci.yml:3–20,109–202`, `.github/workflows/freshness.yml:8–84`, `.github/workflows/scan-compare.yml:14–140`, `.github/workflows/wine-variants.yml:8–97`, `.github/workflows/release-candidate.yml:97–114`, `.github/workflows/promote.yml:108–161`, `.github/workflows/retag-latest.yml:76–96`. |

## Open limits

- The findings are based on source, existing tests, rendered configuration and read-only GitHub metadata. Existing network fixtures used local fake services. The audit involved no live service probes, deployment changes, destructive restore or prune runs, exploit development, or release actions.
- The local Docker daemon socket was unavailable. Container and S3 results above come from the exact-SHA hosted run. This review did not exercise live Arcane or Portainer, rootless or SELinux mounts, NFS/SMB ownership behavior, a third-party S3 provider, or network policy and IAM on an operator deployment.
- Source and CI evidence do not establish real Legacy game save behavior under abrupt power loss, externals such as Steam listing or public player reachability, or a restore from an operator's live backup. The test matrix needs those environments to answer those questions.
- GitHub settings are a point-in-time observation. Registry package membership, credential scope, attestation consumers, historical review decisions and the current vulnerability inventory were outside the evidence collected here.
