# WineHQ stable runtime: decision and evidence

The runtime image runs the Legacy dedicated server under **WineHQ stable 11.0**
(`wine-stable` / `winehq-stable` `11.0.0.0~resolute-1`, amd64, WoW64) on the
pinned Ubuntu 26.04 (`resolute`) base. This replaced the distribution's Wine 10
(`wine` / `wine64` / `wine32:i386` `10.0~repack-12ubuntu1`) and the i386 dpkg
architecture. There is one production build path; the previous published image
digest is the rollback.

These trials ran with the management program used before version 2.0 (`conand`). Its commands,
variables and tests no longer exist; the image's Wine and SteamCMD packages are unchanged.
For version 2.0 see [the evidence](simplified-runtime-evidence.md).

Everything below was observed on one host, `server2`. The **Native trials**
section describes it. Nothing here comes from a Mac, an emulator or a mock.

## Sources

| What | Where | Observed |
| --- | --- | --- |
| Repository | `https://dl.winehq.org/wine-builds/ubuntu`, suite `resolute`, component `main` | `InRelease` lists `Architectures: amd64` only; there is no `binary-i386` index |
| Packaging model | WineHQ wiki, *Ubuntu* page (gitlab.winehq.org wiki) | "The WineHQ packages for Ubuntu 25.10 and later … are WoW64. Therefore, the 32-bit packages are no longer necessary … cannot use 32-bit wineprefixes." The resolute instructions have no `dpkg --add-architecture i386` step, and the documented `winehq-resolute.sources` matches the one the Dockerfile writes. |
| Branch choice | repository package index | `winehq-stable` 11.0.0.0~resolute-1 is the newest **stable** package. `winehq-devel` is at 12.0~rc2 and `winehq-staging` also exists; neither is accepted (the build rejects any `rc`, `staging` or `devel` version string). |
| Package | `wine-stable_11.0.0.0~resolute-1_amd64.deb` | 237,892,976 bytes, SHA-256 `3ea2463584eb0891f3e1230c3d1d71d09c9f3a03f696d46d98d79bce17808194`, Installed-Size 1,496,086 KB |
| Corresponding source | `main/source/wine_11.0.0.0~resolute-1.dsc` | published beside the binaries (LGPL source availability) |

## Trust chain

* The archive key is fetched over HTTPS only (`--proto =https`) in a separate
  build stage, `winehq-keyring`. That stage checks that the key holds exactly
  one primary key, `D43F640145369C51D786DDEA76F1A20FF987672F`, and dearmors it.
  Only the resulting keyring file is copied into the runtime stage, at
  `/etc/apt/keyrings/winehq-archive.key`, and it is referenced by `Signed-By` in
  a deb822 `winehq.sources` restricted to `Architectures: amd64`.
* Independent check of the fingerprint: the copy served at
  `https://dl.winehq.org/wine-builds/winehq.key` (SHA-256
  `d965d646defe94b3dfba6d5b4406900ac6c81065428bf9d9303ad7a72ee8d1b8`) and the
  copy returned by `keyserver.ubuntu.com` for that fingerprint carry the same
  primary key. `gpgv`, using the keyserver copy, reports **Good signature from
  "WineHQ packages"** on the current resolute `InRelease` (dated 12 Dec 2026).
* There is no `apt-key`, no `trusted=yes`, no `[allow-insecure]`, and no
  download that apt does not verify. `apt-get update --error-on=any` makes a
  repository failure fatal.
* There is no fallback. If the pinned version is unavailable, the build fails.
  This was demonstrated by accident on the first candidate build: before
  `ca-certificates` was installed ahead of the WineHQ source, the HTTPS fetch
  failed, apt reported `Version '11.0.0.0~resolute-1' for 'wine-stable' was not
  found`, and the build stopped. It did not quietly install distro Wine.
* The runtime stage asserts the result before the image can exist:
  * both packages are at exactly `$WINE_VERSION`;
  * `dpkg --print-foreign-architectures` is empty;
  * none of the distro `wine`, `wine64`, `wine32` or `libwine` packages is installed;
  * `/usr/bin/wine` resolves to `/opt/wine-stable/bin/wine`, and there is no `/usr/bin/wine64`;
  * `wine --version` reports the pinned major version.
* Wine never changes at container start: the entrypoint and runtime install
  nothing.
* `gnupg` is present in the runtime image even though the key was handled in
  the discarded stage. `wine-stable` hard-depends on `libsane1`, and the chain
  `libsane1` → `libpoppler-glib8t64` → `libpoppler156` → `libgpgmepp7` →
  `libgpgme45` pulls in `gnupg`, `gpgsm` and `dirmngr`. These are `Depends`,
  not `Recommends`, so removing them would break dpkg's dependency state. The
  build already uses `--no-install-recommends`.

## Updating Wine

`WINE_VERSION` in `src/Dockerfile` is an exact pin. The weekly freshness
workflow uses the image's own keyring and sources to ask apt for the newest
`winehq-stable`. When that is newer than the pin, it emits a warning. A person
then changes `WINE_VERSION` in a reviewed pull request and repeats the native
trials below. A rebuild never moves Wine by itself.

## Packages and architectures

Both images were built from the same tree on the same host
(`dpkg-query` inside each image).

| | Distro Wine baseline (`origin/main` b5f6675) | WineHQ candidate |
| --- | --- | --- |
| Wine | `wine`, `wine64`, `wine32:i386`, `libwine` (amd64 + i386) `10.0~repack-12ubuntu1` | `wine-stable`, `winehq-stable` `11.0.0.0~resolute-1` (amd64) |
| `wine --version` | `wine-10.0 (Ubuntu 10.0~repack-12ubuntu1)` | `wine-11.0` |
| dpkg foreign architectures | `i386` | none |
| Installed packages by architecture | 291 amd64 + 171 i386 + 35 all | **310 amd64 + 0 i386 + 37 all** |
| Sum of `Installed-Size` | 2,587,662 KB | 2,243,532 KB (−344 MB) |
| Wine tree | `/usr/lib/{x86_64,i386}-linux-gnu/wine` | `/opt/wine-stable` (1.5 GB): `lib/wine/{x86_64-unix,x86_64-windows,i386-windows}`; no `i386-unix` (the new WoW64 layout) |
| Launchers | `/usr/bin/wine`, `/usr/bin/wine64` | `/usr/bin/{wine,wineboot,wineserver,…}` → `/opt/wine-stable/bin/*`; **no `wine64`** |
| SteamCMD 32-bit loader | `libc6:i386` (`/usr/lib/i386-linux-gnu`) | `libc6-i386` 2.43-2ubuntu2.8 **amd64** (`/usr/lib32`, `/lib/ld-linux.so.2` → `../lib32/ld-linux.so.2`) |
| `lib32gcc-s1`, `lib32stdc++6` | present | present, 16-20260322-1ubuntu1.1, amd64 |

The game command is now `wine …ConanSandboxServer-Win64-Shipping.exe`
(`CONAND_WINE_BIN` still overrides it). WineHQ ships no `wine64` command. The
build does not alias one: in the WoW64 build, `wine` is the launcher for 64-bit
and 32-bit Windows binaries alike. `WINEARCH=win64`, `WINEPREFIX=/wine`, the
nonroot ownership model, Xvfb, signal handling and the service command are
unchanged.

### SteamCMD without i386 dpkg

SteamCMD is a native Linux program and does not run under Wine.
`linux32/steamcmd`, `linux32/steamclient.so` and `linux32/crashhandler.so` are
ELF32 i386 binaries; `linux64/steamclient.so` is ELF64. In the candidate image,
`ldd` resolves every ELF32 dependency through `/usr/lib32`, with nothing
missing. The loader comes from the amd64 multilib package `libc6-i386`, which
`lib32gcc-s1` and `lib32stdc++6` pull in. `steamcmd.sh +quit` exits 0 as the
service user on both images. The live depot install below exercises the real
path.

### Wine-level smoke

`tools/wine_prefix_smoke.sh` (in CI) now checks four things:

* it creates a fresh `win64` prefix;
* it runs the 64-bit `cmd.exe`;
* it runs the **32-bit** `syswow64\cmd.exe` from the same prefix, which proves
  WoW64 works without i386 libraries;
* it stops the prefix's `wineserver`.

The candidate passes all four.

## Native trials

**Host.** `server2`: Ubuntu 26.04.1, kernel 7.0.0-48, x86_64, 4 CPUs, 15 GiB
RAM, Docker 29.10.1, Compose v5.8.1, cgroup v2 (systemd driver). Production
services on the host were not touched. Each trial used its own Compose project
(`celwine`), disposable bind paths, and isolated ports: game 17777, pinger 17778,
query 27115.

**Images.**

| | Image | Notes |
| --- | --- | --- |
| Baseline (B) | `origin/main` b5f6675 built locally | distro Wine 10, i386 multiarch |
| Candidate (C) | this branch | WineHQ 11 |
| Rollback | published `1.5.0-rc.1`, `ghcr.io/porkmagus/conanexileslegacy@sha256:b6ba50ae7fe1c54b028aad3c45689e145aefc4cb8408920fa29edef2443afafc` | distro Wine 10 |

**Fixtures.** Both images ran against the same Legacy build (`443030` branch
`conan-exiles-legacy`, build 24269196), the same settings and the same world
fixture. The world fixture is a `ConanSandbox/Saved` tarball, restored before
every trial.

**Method.** The canonical `docker-compose.yml` was used, with a test overlay
for the image, paths and trial settings (`AUTO_UPDATE=false`). The harness
checked that the trial settings had actually reached the container. It recorded:

* "ready": a host-side A2S reply that carries the configured server name;
* cgroup v2 counters at readiness and after 45 s idle;
* `compose stop` time;
* the exit code;
* whether the runtime logged `world saved on shutdown`.

Trials were interleaved (B-warm, C-warm, C-fresh, B-fresh, C-upgrade) for three
rounds. The page cache was not dropped in this matrix, so these are
warm-host numbers; cold numbers are in the next section. Values are the median
and the [min–max] range over 3 trials (B-fresh: 2).

Labels:

* **warm**: the image's own previously created prefix;
* **fresh**: an empty `./wine`;
* **C-upgrade**: the candidate on a **copy** of a prefix that distro Wine 10
  created. The original prefix was never mounted.

| | B-warm | C-warm | C-fresh | B-fresh | C-upgrade |
| --- | --- | --- | --- | --- | --- |
| `compose up` → A2S ready (s) | 90.1 [88.8–99.9] | 95.9 [92.4–98.1] | 78.0 [76.3–79.5] | 79.8 [73.3–86.4] | 142.9 [142.9–147.1] |
| game launch → A2S, runtime's own log (s) | 64.2 [64.2–64.2] | 64.2 [64.2–64.2] | 81.5 [80.7–82.0] | 88.8 [81.0–96.6] | 129.4 [128.7–130.3] |
| graceful stop (s) | 9.6 [8.9–9.8] | 9.5 [9.4–9.7] | 8.7 [8.5–9.7] | 8.7 [8.6–8.8] | 10.3 [9.3–11.5] |
| CPU time to ready (s) | 91.7 [90.1–92.0] | 90.4 [90.1–92.0] | 99.2 [97.1–99.8] | 99.4 [98.5–100.3] | 106.2 [105.3–106.6] |
| CPU during 45 s idle (% of one core) | 79.6 [79.2–79.8] | 80.7 [80.5–81.2] | 80.3 [79.7–80.8] | 80.7 [80.2–81.1] | 81.6 [80.7–81.8] |
| anonymous memory after idle (MiB) | 3362 [3357–3369] | **3289** [3287–3300] | 3296 [3295–3300] | 3352 [3351–3352] | 3299 [3292–3301] |
| file-backed memory after idle (MiB) | 12 [12–22] | 14 [14–17] | 1525 [1437–1684] | 1668 [1559–1777] | 1430 [1358–1523] |
| memory peak (MiB) | 3403 [3398–3420] | 3336 [3329–3342] | 4895 [4802–5051] | 5090 [4985–5195] | 4793 [4732–4897] |
| PIDs peak | 80 | 79 [79–80] | 70 | 71 | 79 [79–80] |
| block write to ready (MiB) | 10.9 | 11.2 | 1434.7 (prefix creation) | 1222.6 (prefix creation) | 28.5 |
| world save confirmed / exit 0 / OOM | 3/3, 3/3, 0 | 3/3, 3/3, 0 | 3/3, 3/3, 0 | 2/2, 2/2, 0 | 3/3, 3/3, 0 |

Reading the table:

* **Steady state is equivalent.** From game launch, the warm server answers
  A2S at the same point under both Wines. The runtime probes A2S on a fixed
  cadence, so its figure is quantized; the host-side poll has 1 s resolution.
  CPU to ready and idle CPU are within 1–2 %. WineHQ uses about 73 MiB less
  anonymous memory.
* **Warm `compose up` → ready is 5.8 s slower** on the candidate, but this
  comes from the harness, not from Wine. Inside the container, both images take
  about 1 s from the entrypoint's first log line to game launch. The time is
  spent before the entrypoint logs anything. The harness extracts the prefix
  tarball just before `up`, so container start waits on writeback of 1.2 GB
  (B) or 1.4 GB (C) of dirty pages. In the cold trials below, the host is
  synced before `up`, and the pre-launch phase shrinks to about 5 s for both
  images.
* **A fresh prefix** costs both Wines about 15–25 s of launch time and writes
  1.2–1.4 GiB, mostly the copied Windows DLLs. WineHQ's prefix is about 200 MiB
  larger: 1.4 GB on disk against 1.2 GB.
* **The first start on an old prefix** (C-upgrade) adds about 65 s while WineHQ
  updates the prefix. It writes only 28.5 MiB and needs nothing from the
  operator. Later starts are warm starts.
* Graceful stop is 9–10 s in every configuration, well inside the 180 s budget.
* One earlier baseline trial in a discarded run (`AUTO_UPDATE` not yet reaching
  the container) did not confirm its save. Its log was not kept, so it could not
  be diagnosed. It did not recur in the 5 later baseline trials, and never
  occurred on the candidate. It is recorded here rather than dropped.

### Functional checks on the candidate

The trials ran in this order on one data directory, so each started from the
state the previous one left. All used `AUTO_UPDATE=false`, and every save,
integrity check and exit code is from the runtime's log or the host.

| # | Check | Result |
| --- | --- | --- |
| S1 | Fresh install: empty volumes, live anonymous SteamCMD install of `443030` branch `conan-exiles-legacy` | build 24269196 downloaded (4.4 GiB) and verified in 3 min 21 s; first launch on a fresh WineHQ prefix; A2S answered with the configured name; graceful stop with `world saved on shutdown` |
| F1 | `MOD_IDS=880454836` (Pippi, `[Legacy]`, 26.7 MB), empty mod cache | live Workshop download: `fetched=1 reused=0`, content-hash verified, generation activated in 24.8 s; the game mounted `Pippi.pak` (its log references `/Game/Mods/Pippi/`); A2S ready; save confirmed |
| F2 | Same selection, warm cache | `fetched=0 reused=1`, 0.0 s; ready; save confirmed |
| F3 | `MOD_IDS: ""` | `managed empty list activated` without contacting Steam; `modlist.txt` empty; the cached PAKs stayed on disk; ready; save confirmed |
| F4 | `MOD_IDS=880454836` again | restored from the verified cache: `fetched=0 reused=1`, 0.1 s; ready; save confirmed |
| F5 | `conand backup` while running, then stop, damage the world, then `conand restore <archive> --yes` offline | manual archive created; 9.5 s graceful stop with save confirmed; before restore, `PRAGMA integrity_check` = `ok`; a probe table added to `game.db` was gone after the checksum-verified restore; integrity `ok` |
| F6 | Recreate the container on the restored world | ready in 67 s; save confirmed; integrity `ok` |
| M1 | Plain `docker restart` with `MOD_IDS=880454836` and nothing changed upstream (rebuilt candidate with start-time mod checks) | one Steam metadata request: `no Workshop update on Steam`; Pippi reused locally, 0 transfers |
| M2 | Pippi's recorded `time_updated` rewound to simulate an upstream update, then a plain `docker restart` | world saved; on start, `Workshop update found items=880454836`; only Pippi re-downloaded (about 6 s); verified and activated; ready **85 s** after `docker restart`; Steam's date recorded, so the next start does not download it again |
| R1 | Candidate on a **copy** of the distro-Wine prefix (still modded from F4) | prefix updated on first start; ready; save confirmed; the updated prefix was archived |
| R2 | **Rollback**: published `1.5.0-rc.1` digest (distro Wine 10) with the saved distro-Wine prefix and the world just written under WineHQ | ready in 154.6 s; save confirmed; `game.db` integrity `ok` |
| R3 | Informational only: the published Wine 10 image on the prefix that WineHQ 11 had updated | it started, answered A2S and saved, in one run. This is **not** a supported path: Wine makes no promise about running a prefix that a newer Wine has updated. The documented rollback is R2. |

The rollback digest took 85.9 s to pull on this host's connection. It shares
its base layer with the candidate.

Every one of the nine trials ended with exit code 0 and no OOM kill, and every
stopped trial confirmed its save.

### Cold start (page cache dropped)

For each trial the harness restored the world and the image's own prefix, ran
`sync`, dropped the page cache, and only then ran `compose up`. This was done
with temporary `sudo`, used for the cache drop only. Trials alternated, 3 per
image. The baseline here is the **published** `1.5.0-rc.1` digest.

| | B-cold (published, distro Wine 10) | C-cold (WineHQ 11) |
| --- | --- | --- |
| `compose up` → A2S ready (s) | 81.3 [80.4–84.0] | 85.6 [83.7–85.6] |
| CPU time to ready (s) | 114.4 [114.0–116.5] | 117.5 [117.4–117.5] |
| block read to ready (MiB) | 1537 [1536–1544] | 1556 [1554–1564] |
| anonymous memory after idle (MiB) | 3427 [3426–3437] | 3365 [3363–3377] |
| file-backed memory after idle (MiB) | 1557 [1556–1558] | 1571 [1567–1577] |
| memory peak (MiB) | 5021 [5017–5042] | 4975 [4969–4993] |
| CPU during idle (% of one core) | 81.5 [81.4–82.4] | 81.7 [80.4–82.2] |
| PIDs peak | 79 [79–80] | 79 |
| graceful stop (s) | 8.8 [8.1–9.3] | 8.3 [7.9–8.5] |
| save confirmed / exit 0 / OOM | 3/3, 3/3, 0 | 3/3, 3/3, 0 |

From a cold cache, WineHQ reaches A2S about 4 s later (median, ranges
overlap) and uses about 3 % more CPU on the way. It reads the same amount from
disk. In steady state it holds about 60 MiB less anonymous memory. The idle
CPU is identical.

The runtime's own "launch → A2S" figure is quantized by its probe cadence and
can lag the host-side poll by several seconds, so it is not quoted for these
trials.

## Image size and build time

The previous image is the published `1.5.0-rc.1` digest; the candidate is this
branch. Both were measured on `server2`. With the containerd image store,
`docker save` writes the layers compressed, so its byte count matches the
registry's compressed layer total for the published image.

| | Published (distro Wine 10) | Candidate (WineHQ 11) | Change |
| --- | --- | --- | --- |
| Compressed layers (`docker save`; what a pull transfers) | 1,000,845,824 B (registry manifest: 990,431,293 B) | **769,305,088 B** | −231 MB (−23 %) |
| Unpacked root filesystem (`docker export` of a created container) | 2,656,500,736 B | **2,316,891,136 B** | −340 MB (−13 %) |
| `docker image inspect .Size` (containerd: content + snapshot) | 3,749,684,153 B | 3,192,246,279 B | −557 MB |
| Sum of dpkg `Installed-Size` | 2,587,662 KB | 2,243,532 KB | −344 MB |
| Packages | 497 (171 i386) | 347 (0 i386) | −150 |
| Cold `--no-cache` build, n=1, network-bound | 520 s (`origin/main`) | 505.6 s | about the same |
| Pull of the published digest on this host | 85.9 s | not published yet | — |

The candidate cannot be pulled until CI publishes it, so its pull time will be
measured then. Pull time scales with compressed bytes, and the candidate is
23 % smaller.

## Repository gates

All of these were run on `server2` against the final candidate image and tree.
The test runner was a disposable `python:3.14-slim` container.

| Gate | Result |
| --- | --- |
| Unit suite (`pytest -n 4`) | 869 passed (after the mod-check rework) |
| Ruff, `compileall`, `bash -n`, ShellCheck `--severity=warning` | clean |
| `check_workflows`, `check_docs`, `check_base_labels`, `check_tracked_files`, `check_compose_settings` (91 supported settings) | pass |
| `tools/check_compose.sh` | 35 passed, 0 failed, including the reference scenarios below |
| Offsite drill against a pinned local S3 service (`adobe/s3mock:5.2.3`) | 5 passed |
| Container integration (`tests/integration/run.sh`) | 33 passed, 0 failed |
| Entrypoint ownership boundaries | pass |
| Image CLI JSON contracts, runtime dependencies, `pebble` absent | pass |
| SteamCMD 32-bit bootstrap (`steamcmd.sh +quit`) | pass |
| Wine prefix smoke (64-bit, 32-bit WoW64, `wineserver` stop) | pass |
| Release promotion dry run (local registry) | pass |
| Image inventory | no package outside `amd64`/`all` |

### Compose reference scenarios

`tools/check_compose.sh` edits the real `docker-compose.yml` the way its comments
instruct, uncommenting lines and changing values. It renders each variant with
`docker compose config` in a directory that has no `.env`, then asserts the
rendered result:

| Scenario | What is asserted |
| --- | --- |
| Vanilla | only the essential variables reach the container; UDP 7777/7778/27015 are published; `platform: linux/amd64`, `init`, no `build`; rendering fails without `ADMIN_PASSWORD` |
| Literal password | a literal `ADMIN_PASSWORD` with `$$` needs no shell variable. `docker compose create` + `docker inspect` showed that the container receives a single `$`. |
| Modded | uncommented `MOD_IDS` reaches the container |
| Explicit empty | `MOD_IDS: ""` reaches the container as empty |
| Collection | `MOD_COLLECTION_ID` alone, no `MOD_IDS` |
| Lock | `MOD_LOCK_FILE` with its matching `MOD_IDS` |
| Secrets | read-only `/run/secrets` mount, `*_FILE` inputs, RCON published on `127.0.0.1` only |
| Custom ports | game 7800, pinger 7801 (game + 1), query 27016 |
| Optional subsystems | S3, encryption, metrics on loopback, resource warnings, logging, Discord events |
| Runtime acceptance | the uncommented examples pass the real settings loader |
| Existing `.env` | a project `.env` reaches the container through the optional `env_file`, including presence-sensitive `MOD_IDS` |

## Not verified here

* **A Legacy game client joining the server, vanilla or modded.** No client
  was available on this host. The server-side evidence ends at A2S identity,
  a world save and the game's own log of the mod PAK. A native client join is
  still open.
* **Hosted CI.** These results come from `server2`. The GitHub-hosted image
  job (with a layer cache), the Trivy scan and the release workflows run on
  the pull request.
* **Soak.** Every trial was bounded; there was no long-running soak (not
  required).
