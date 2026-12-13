# How a start works

The container runs one program, [`conan start`](../../src/runtime/conan), which goes
through the same steps on every start. It keeps no state about "when did I last check":
a start always asks Steam, and nothing is checked between starts.

| Step | What happens | If it fails |
| --- | --- | --- |
| 1. User | Root maps the user to `PUID:PGID`, takes over folders that user cannot write to, and drops root. | Stop; the log names the path and ids. |
| 2. Settings | All values are checked. A lock keeps a second server out of the folder. | Stop; the log names the setting. |
| 3. Server | SteamCMD reports the current build of the `conan-exiles-legacy` branch. If it equals the verified installed build, nothing is downloaded. Otherwise the world is backed up and the branch is installed with `validate`. | No answer: start the verified build and say it may be out of date. Incomplete download: never start it. |
| 4. Mods | One Workshop request covers all of `MODS`. New, changed and damaged mods are downloaded to a staging folder and moved into place together with `modlist.txt`. | No answer: use complete local copies and name them. Failed download: stop, with the previous mods and list in place. |
| 5. INI files | Only the keys set in Compose are written. | Stop. |
| 6. Launch | Xvfb, then the game, once. | The container exits and Docker's restart policy decides. A start that failed waits 30 seconds first. |
| 7. Ready | The log says `READY` and Docker reports healthy when the server answers a Steam query with the configured name. | Docker reports unhealthy. It does not restart the container for that. |
| 8. Running | A backup every `BACKUP_INTERVAL` seconds. | Logged; the server continues. |
| 9. Stop | SIGINT to the game, up to 110 seconds to save, then a backup. Harsher signals only if the game hangs. | The log says that a save could not be confirmed. |

"Verified" means that SteamCMD reported the build fully installed, on the Legacy
branch, and that a marker (`server-files/.legacy-build`) was written afterwards. The
marker is deleted before an update begins, so an interrupted update is always finished
before a launch.

Mods are committed in two steps. Finished downloads wait in
`server-files/.staging/ready`, and the marker `.staging/commit` is written once
everything, including the new list, is there. Without the marker the next start throws
the staging folder away. With it, the next start finishes the moves. Either way the
list never names a missing file.

## The code

| File | Contents |
| --- | --- |
| [`conan`](../../src/runtime/conan) | entrypoint, ownership, launch, supervision, stop, commands |
| [`common.sh`](../../src/runtime/common.sh) | paths, logging, interruptible child processes |
| [`config.sh`](../../src/runtime/config.sh) | settings, INI values |
| [`server.sh`](../../src/runtime/server.sh) | SteamCMD, Legacy build check and install |
| [`mods.sh`](../../src/runtime/mods.sh) | Workshop check, staging, `modlist.txt` |
| [`backup.sh`](../../src/runtime/backup.sh) | backup, verify, restore |
| [`helper.py`](../../src/runtime/helper.py) | what shell does badly: Valve's file format, INI edits, Steam queries |

## Reference: Indifferent Broccoli's Enhanced image

The steps above follow
[indifferentbroccoli/conan-exiles-enhanced-server-docker](https://github.com/indifferentbroccoli/conan-exiles-enhanced-server-docker)
at commit `04302317959b859f91a906e0514a4c7c299ba103`. Its source was read, not run.
It is GPL-3.0 licensed; no code was copied from it into this MIT project.

| Their step | Source | Here |
| --- | --- | --- |
| Map the user, `chown -R /home/steam`, twice per start | `scripts/init.sh` | Ownership changes only when needed |
| Validate the server on every start unless `UPDATE_ON_START=false` | `scripts/init.sh`, DepotDownloader, app 443030, public branch | Compare the build first; `validate` only for a new or unverified build. Legacy branch only. `AUTO_UPDATE=false` is the opt-out. |
| Rewrite `Game.ini`, edit the others | `scripts/start.sh` | Edit single keys in all files |
| For every id in `MODS`: ask for `time_updated`, compare with `<id>/.updated`, download if different | `scripts/start.sh` | The same marker. One request for all ids, and the files are checked too. |
| Write `*<id>\<name>.pak` lines to `modlist.txt` while downloading | `scripts/start.sh` | The same lines, written only when everything is complete |
| Empty `MODS` leaves the old list active | `scripts/start.sh` | `MODS: ""` writes an empty list |
| A failed mod download is left out of the list | `scripts/start.sh` | The start fails and names the mod |
| Passwords on the command line | `scripts/start.sh` | In the INI files |
| Poll for mod updates every ten minutes and restart over RCON | `scripts/watchdog.sh` | Left out on purpose: the owner restarts |
| Health is a running process | `Dockerfile` | Health is an answered query |
| SIGTERM, 30 seconds | `scripts/init.sh` | SIGINT, 110 seconds, confirmed save, backup |

The game folder `/home/steam/server-files`, the mod folder layout, `modlist.txt`,
`.updated`, `MODS` and `QUERY_PORT` are the same on purpose: HamCult Sync reads them.
