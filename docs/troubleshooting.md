# Troubleshooting

Start with `docker compose logs --tail 200`. Lines with `ERROR` and `WARNING` say what
is wrong and what to do.

## The server does not start

| Log says | Cause and fix |
| --- | --- |
| `Steam could not be asked for the Legacy build, and there is no verified installation` | No connection to Steam on a first start. Check the host's internet access and DNS. Docker tries again every 30 seconds. |
| `Legacy build … could not be installed` | The download was interrupted or the disk is full. The next start resumes it. |
| `only … MiB free` | Free disk space. Nothing was deleted or half-installed. |
| `Mods: download FAILED for …` | Open the mod's Workshop page. If it was removed or is for Enhanced only, take it out of `MODS`. |
| `is not writable for 1000:1000` | Set `PUID` and `PGID` to the folder's owner, or change the owner. See [permissions](permissions.md). |
| `The game folder moved inside the container` | Change the mount. See [upgrading](upgrading.md). |
| `Another container is already running this server` | Two containers use the same `server-files/`. Remove one. |
| `A restore was interrupted` | Run the same `restore` command again. |
| `/wine is a 32-bit Wine prefix` | Move the `wine/` folder away. A new one is created; it holds no world data. |
| `the game server ended by itself` | See the game's lines above it. If it began after adding a mod, remove that mod. |

## It runs, but nobody can join

1. Does the log say `READY`? Loading takes a minute or more, longer with many mods.
   `docker compose ps` shows `healthy` from then on.
2. Use a **Legacy** client. Enhanced clients cannot join and do not see the server.
3. Try **Direct Connect** to `<host-ip>:7777` from the same network. If that works, the
   rest is the router or firewall: forward UDP 7777, 7778 and 27015.
4. If you changed `GAME_PORT` or `QUERY_PORT`, `ports:` must have the same numbers on
   both sides, plus `GAME_PORT` + 1. Use `docker compose up -d`, not `restart`.
5. Players get a mod mismatch: restart the server, so that both sides have the newest
   versions.

## A setting does not change

- The server was running while you edited the INI file. It writes the file again when it
  stops. Stop it first.
- The same setting is in `docker-compose.yml`, which wins.
- You changed `docker-compose.yml` but used `restart`. Use `docker compose up -d`.

## Repairs

Stop the server first with `docker compose stop`, and start it with
`docker compose up -d` afterwards.

| Problem | Repair |
| --- | --- |
| Damaged game files | Delete `server-files/.legacy-build`. The next start lets Steam check every file. |
| One damaged mod | Delete `server-files/ConanSandbox/Mods/<id>/.updated`. |
| Damaged Wine folder | Rename `wine/`. A new one is created. |
| Damaged world | [Restore a backup](backups.md#restore). |

## The stop was not clean

`a final world save could NOT be confirmed` means the server did not exit in time or
reported an error. The database survives this, but the last minutes may be missing. Keep
`stop_grace_period: 180s`; a shorter time lets Docker kill the server while it saves.

## Reporting a problem

Open an [issue](https://github.com/porkmagus/conan-exiles-legacy-server-docker/issues)
with the log and your Compose file. Remove passwords and IP addresses first: the image
does not log your passwords, but `docker compose config` prints them.
