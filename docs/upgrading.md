# Upgrading to 2.0 from an older image

Version 2.0 replaces the management program `conand` with a few short scripts. Your
world, settings, downloaded mods and backups are kept. Plan ten minutes.

If you need offsite S3 backups, encrypted backups, Discord messages, metrics,
scheduled restarts or mod collections from this image, stay on the version you run:
pin its tag or digest in `image:`. See [what was removed](#removed).

## Steps

1. **Note the image you run now**, for a way back:

   ```bash
   docker image inspect --format '{{index .RepoDigests 0}}' $(docker compose images -q)
   ```

2. **Stop the server:** `docker compose stop`.

3. **Copy what cannot be downloaded again**, with the server stopped:

   ```bash
   sudo tar -czf ../conan-before-2.0.tar.gz docker-compose.yml wine backups server-files/ConanSandbox/Saved server-files/ConanSandbox/Mods
   ```

4. **Change the Compose file.** The simplest way is the new
   [docker-compose.yml](../docker-compose.yml) with your values copied into it. These
   changes are required:

   | Old | New |
   | --- | --- |
   | `./server-files:/conanexiles` | `./server-files:/home/steam/server-files` |
   | `MOD_IDS: "…"` | `MODS: "…"` |
   | values in `.env` | write them in `docker-compose.yml`; `.env` is not passed on any more |

   Keep `name:`, the host folders and the other two mounts. With named volumes, keep
   the volume's name and change only the path behind the colon.

5. **Hand over old private files:** `docker compose pull`, then
   `docker compose run --rm conan fix-permissions`.

6. **Start:** `docker compose up -d`, then `docker compose logs -f`.

Mods that the old image downloaded are checked against its records and reused; only
mods that changed on the Workshop are downloaded. If Compose still has the old path, or
a mod source that no longer exists, the server does not start and the log says what to
change.

When you are content with 2.0, you can delete `server-files/conand/` (the old image's
mod cache and state). Its PAK files are shared with the new folders, so this frees
little space until those mods change.

## Going back

Stop the server, put the old Compose file and image digest back, and start it. The
old image finds its own cache in `server-files/conand/`.

- If the old image has Wine 10 (releases up to 1.5), also put back the `wine/` folder
  from step 3. Wine does not support using a folder that a newer Wine has converted.
- If your server name has accents or other non-English letters, also put back
  `Engine.ini` from step 3 (`server-files/ConanSandbox/Saved/Config/WindowsServer/`).
  The game stores such a file as UTF-16, which the old image cannot read.
- The world keeps what was played on 2.0. To return to the world from before, restore
  `server-files/ConanSandbox/Saved` from step 3.
- The old image cannot restore backups made by 2.0. Copy their databases by hand:
  [restore by hand](backups.md#restore-by-hand).

## What behaves differently

- `AUTO_UPDATE: "false"` now only skips the check for a new **server** build. Mods in
  `MODS` are checked on every start regardless. To freeze mods, leave `MODS` commented
  out and write `modlist.txt` yourself.
- `ADMIN_PASSWORD` is no longer required and has no minimum length.
- A new world starts with the game's own defaults. Older images switched a new server
  to PvE; set `PVP_ENABLED: "false"` for that. Existing servers keep their setting.
- After repeated crashes, Docker keeps restarting the server. There is no crash brake
  to reset.

## Commands

| Old | New |
| --- | --- |
| `conand status` | `conan status` |
| `conand doctor`, `conand logs`, `conand events` | `docker compose logs` |
| `conand backup` | `conan backup` |
| `conand backups list` | `conan backups` |
| `conand backups verify` | `conan verify NAME` |
| `conand restore NAME --yes` | `conan restore NAME`, server stopped |
| `conand mods check`, `conand mods update` | `docker compose restart` |
| `conand mods status` | `server-files/ConanSandbox/Mods/modlist.txt` |
| `conand update`, `conand validate` | `docker compose restart`. To check every game file, delete `server-files/.legacy-build` first. |
| `conand repair`, `conand recovery` | see [troubleshooting](troubleshooting.md) |
| `conand config` | edit `docker-compose.yml` and the INI files |
| `conand crash-brake reset` | not needed |
| `conand migrate`, `conand server export/import`, `conand profile` | none; copy the project folder |

All of them run as `docker compose exec conan …` while the server runs, or
`docker compose run --rm conan …` while it is stopped.

## Settings

**Unchanged:** `SERVER_NAME`, `ADMIN_PASSWORD`, `SERVER_PASSWORD`, `MAX_PLAYERS`, `TZ`,
`PUID`, `PGID`, `GAME_PORT`, `QUERY_PORT`, `AUTO_UPDATE`, `BACKUP_ENABLED`,
`BACKUP_INTERVAL`, `BACKUP_RETENTION`, `SERVER_REGION`, `PVP_ENABLED`,
`DROP_ON_DEATH`, `XP_MULTIPLIER`, `HARVEST_MULTIPLIER`, `CRAFTING_MULTIPLIER`,
`RCON_ENABLED`, `RCON_PASSWORD`, `RCON_PORT`.

**Renamed:** `MOD_IDS` is now `MODS`. The old name still works, with a warning. Setting
both to different values stops the start.

### Removed

These stop the start, because ignoring them would lose protection or change the world:

| Setting | What to do |
| --- | --- |
| `BACKUP_REMOTE_ENABLED`, `BACKUP_ENCRYPTION_ENABLED` (when true) | Arrange another offsite copy of `backups/`, then remove them. Existing remote and encrypted archives are not touched; keep the old image and your keys to read them. |
| `MOD_COLLECTION_ID`, `MOD_LOCK_FILE`, `CONANEXILES_MODS` (without `MODS`) | List the same mods in load order in `MODS`. Their ids are the numbers in the old `modlist.txt`. |
| `CONANEXILES_INSTANCENAME` | Its world is in `ConanSandbox/<name>/Saved`. Move that folder to `ConanSandbox/Saved`. |

These are ignored, and the log names those you still set:

| Setting | Instead |
| --- | --- |
| `CONANEXILES_<File>_<Section>_<Key>` | The value is already in the INI file; edit it there. |
| `RESTART_*`, `MAINTENANCE_*`, `UPDATE_INTERVAL` | `docker compose restart` from the host's scheduler |
| `DISCORD_*`, `METRICS_*`, `RESOURCE_*` | your usual monitoring; Docker reports the container's health |
| `CRASH_BRAKE_*` | none |
| `SERVER_PROFILE`, `PINGER_PORT` (always `GAME_PORT` + 1), `RCON_PASSWORD_FILE` | none |
| `BACKUP_COMPRESSION_LEVEL`, `BACKUP_LOW_PRIORITY`, `SKIP_OWNERSHIP_FIX`, `LOG_*`, `DISK_MIN_FREE_GB`, `XVFB_ENABLED` and all timeouts | fixed |
