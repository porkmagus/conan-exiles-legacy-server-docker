# Version 2.0 runtime: what was measured and tested

Compares the runtime in `src/runtime/` with the one it replaces: `conand` on `main`
at `82e362051d46ec96f7fd4f71cd5ef1d96a7891c2`. Everything ran on 13 December 2026 on
one test host (4 CPUs, 15 GiB RAM, local disk, Docker, other small containers running),
with disposable worlds and no players. Steam served Legacy build `24269196`.

## Size

| | Before | Now |
| --- | --- | --- |
| Runtime | 23,374 lines of Python in 43 files, 229 lines of wrappers | 1,094 lines in 7 files (937 without comments and blank lines) |
| Python packages beyond the standard library | 8 (`boto3`, `prometheus-client` and what they need) | none |
| Tests | 16,531 lines | 1,156 lines |
| Documentation | 9,221 lines in 52 files | 1,123 lines in 11 files |
| `docker-compose.yml` | 503 lines, plus `.env` | 127 lines |
| Image, unpacked | 2.32 GB | 2.26 GB |
| Image, compressed | 769 MB | 741 MB |

The target was 500 to 800 lines. The rest is import of the old mod cache, protection
against silently ignored old settings, and recovery from interrupted mod updates and
restores. The image is mostly Wine, which did not change, so it is hardly smaller.

## Speed and memory

One world, one mod (Pippi, 26,668,482 bytes), 13 slots, the same Wine prefix and
host folders. Time is from `docker start` to the first answered Steam query.

| | Before | Now |
| --- | --- | --- |
| Warm start (files in memory, 3 runs / 2 runs) | 70.6, 69.0, 69.2 s | 69.1, 70.5 s |
| Cold start (files not in memory, 2 runs) | 73.8, 73.6 s | 75.1, 75.2 s |
| First start of a new container | 84.3 s | 92.1, 87.6 s |
| Fresh install: server, mod, Wine and world (1 run) | 5 min 2 s | 5 min 31 s |
| CPU time until ready, warm | 100 to 102 s | 97 s |
| Idle CPU, share of one core | 79 to 82 % | 80 % |
| Memory a minute later, without file cache | 3,469 to 3,475 MiB | 3,448 to 3,453 MiB |
| File cache after a warm / cold start | 11 to 561 / 1,540 MiB | 12 to 16 / 1,540 MiB |
| Processes and threads | 73 | 71 |
| Stop | 8.8 to 9.5 s | 7.3 to 7.5 s |
| Mod requests and downloads, unchanged mod | checked, 0 bytes | checked, 0 bytes |

For a cold start, the cached pages of the game, Wine prefix and image files were
dropped first. The fresh installs downloaded 4.4 GiB each and depend on the network;
one run each does not show a difference.

- **Starting is not faster;** a cold start took 1.5 seconds longer. The game itself needs about 65 seconds. Both
  versions ask Steam for the server build and the mods, and that is the rest.
- **The first start of a new container takes about 20 seconds longer**, in both
  versions: SteamCMD updates itself (about 250 MB written). `docker compose restart`
  keeps the container and avoids it; `docker compose up -d` after a changed setting
  creates a new one.
- Memory and idle CPU belong to the game. The old manager's own memory is the
  difference of about 20 MiB.
- With unchanged mods neither version downloads or copies a PAK. The old one kept
  mods in a content-addressed store and hashed new files; the new one compares
  Steam's time stamp and the file sizes.
- A normal start does not walk the folders to fix ownership. `fix-permissions`, run by
  hand, took 6 seconds for 2,815 files.

## Tests with a fake Steam

`tools/smoke.sh` passed on this image: Ubuntu 26.04, WineHQ stable 11.0 for AMD64
only, SteamCMD start, 64-bit and 32-bit Windows programs under Wine, and 56 tests of
the whole container with a fake SteamCMD, Workshop and game.
The fakes count every request. With two mods:

| Start | Asked | Downloaded |
| --- | --- | --- |
| First | server build, both mods | server, both mods |
| Unchanged restart | server build, both mods | nothing |
| One mod updated | server build, both mods | that mod |
| New server build | server build, both mods | server |

The same holds for `docker restart`, `docker compose restart`, stop and start, and a
recreated container, and with a selection of 48 mods.

The log of the third line:

```text
Server: asking Steam for the current Legacy build.
Server: build 100 is current.
Mods: asking Steam about 2 selected mod(s).
Mods: 1369743238 (Mod 1369743238): updated on the Workshop.
Mods: 1369743238 (Mod 1369743238) downloaded.
Mods: 2 selected, 2 checked, 1 already current, 1 downloaded, 0 failed.
Configuration: Compose settings written to Engine; every other INI line was left alone.
Launching the Legacy server on UDP 7777 (query 27015, 20 players).
READY after 1s: name='Test Server' map='ConanSandbox' players=2/20
```

`tools/release-dry-run.sh` passed against a local registry. Nothing was published.

## Tests with the real server

| Test | Result |
| --- | --- |
| Fresh install from Steam, anonymous | Ready after 5 min 31 s: build 24269196, Pippi, a new Wine prefix and world |
| Upgrade in place from `82e3620` | The old `/conanexiles` mount and a missing `MODS` each stopped the start with the needed change. Then ready after 92 s. World kept, Pippi reused without a download, only `ServerName` changed in the INI files. |
| Mod | The game log says `Mounting mod pak file: Z:/home/steam/server-files/ConanSandbox/Mods/880454836/Pippi.pak` |
| `MODS: ""`, then Pippi again | No mod mounted; afterwards mounted again with 0 downloads |
| Server name with accents, 13 players | Answered exactly over a Steam query |
| Stop | 6 to 9 s, save confirmed, SQLite integrity `ok`, no process left |
| Backup while running, restore while stopped | A table added after the backup was gone after the restore; the safety copy was made; the world loaded. Restoring into a running server is refused. |
| Back to the old image | Ready after 86 s on the same world, integrity `ok`, its own mod cache reused; forward again the same. With an accented name the old image cannot read `Engine.ini`: see [going back](../upgrading.md#going-back). |

## HamCult profile publisher

Its `capture()` at commit `3c01494dd9adc035ab43514191ca4d6f38ba9086` ran unmodified as
uid 1000 with the mod folder mounted read-only at `/game-mods` and the real
`docker inspect` output of the live server.

```text
modlist.txt   *880454836\Pippi.pak
captured      880454836, Pippi.pak, 26668482 bytes
SHA-256       97be7084c354fb613aba91f9c77da1f69e2e5773146ab42e88bf44b2ca10a114, as on disk
```

With the fakes it also followed an update, a reorder and a removal across restarts.
It rejects an empty list and mods with several PAKs. No profile was uploaded and no
player client used one.

## Arcane

A disposable Arcane 3.3.1 managed the real server through its API, with its default
user `65532:65532`. The server ran as `1000:…`.

| Action | Server group `1000` | Server group `65532`, after `fix-permissions` |
| --- | --- | --- |
| Deploy, change a variable, redeploy | works | works; the new value was live |
| Edit `ServerSettings.ini` in Arcane | **fails** | works; the value survived the restart |
| Save with a different project name (Arcane copies the project first) | **fails**: `failed to prepare project update preview: openat .lock: permission denied` | works, and the renamed project deployed |
| Files Arcane cannot read | 68 | 0, also after new containers and backups |

For the copy, the game's `Content` folder was moved aside because the disk was nearly
full. An Arcane agent with the server's own user was not tested separately.

## Not tested

- A player joining with the Legacy client. An answered query and a mounted PAK do not
  prove that.
- A live server update: Steam had no newer Legacy build. Only the fakes cover it.
- Large live mod lists, long uptimes, and load with players.
- Publishing to a registry other than the local one.
