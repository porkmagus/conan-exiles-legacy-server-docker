# Mods

`MODS` in `docker-compose.yml` lists Workshop ids in load order.

| `MODS` | Result |
| --- | --- |
| `"880454836,1823412793"` | Exactly these mods, in this order. |
| `""` | No mods, and no request to the Workshop. Downloaded mods stay on disk. |
| commented out | `modlist.txt` is yours. The image does not change it, download or update mods. |

Duplicate or malformed ids stop the start, because every player needs the same
list. There is no support for Workshop collections: list the ids of their mods.

## What happens on a start

1. One request asks Steam for the current version of every mod in `MODS`.
2. A mod is downloaded if it is new, if Steam has a newer version, or if one of
   its files is missing or has the wrong size. Other mods are not touched.
3. Downloads go to `server-files/.staging`. When all of them are complete, they
   replace the old versions together with `modlist.txt`. A failure or a power cut
   before that point leaves the previous mods as they were.
4. The server starts.

| Problem | Result |
| --- | --- |
| Steam does not answer, all mods are complete on disk | The server starts. The log says `NOT confirmed current` and names the mods. |
| A mod was removed from the Workshop, it is complete on disk | The same. |
| A mod cannot be downloaded | The server does not start, the previous mods and list stay, and the log names the mod. Docker tries again. |

Mods are never updated while the server runs. Players with a newer version of a
mod cannot join until you restart.

## Files

```text
server-files/ConanSandbox/Mods/
  modlist.txt                *1823412793\ModControlPanel.pak
                             *880454836\Pippi.pak
  1823412793/ModControlPanel.pak
  880454836/Pippi.pak
  880454836/.updated         Steam's time stamp of this version
  880454836/.sizes           file sizes, checked on every start
```

The size check finds missing, cut off and empty files. It does not find damage
that keeps a file's size. To download one mod again, delete its `.updated` file and
restart:

```bash
rm server-files/ConanSandbox/Mods/880454836/.updated
docker compose restart
```

To free space, stop the server and delete the folders of mods you no longer use.

## HamCult Sync

The folder has the layout of the Enhanced image from Indifferent Broccoli, so the
[HamCult profile publisher](https://github.com/porkmagus/hamcult-profile-publisher)
works on it without changes. Run a separate publisher for the Legacy server and
set only these values of its existing configuration:

| Publisher setting | Value for the Legacy server |
| --- | --- |
| Game container | The name of this container: `docker compose ps --format '{{.Name}}'` |
| Bind for `/game-mods` (read-only) | `<project folder>/server-files/ConanSandbox/Mods`. The project folder is what `docker inspect` shows as the source of `/home/steam/server-files`. |
| Query address | This host and `QUERY_PORT` |
| Profile file and URL | A name of its own. Never reuse the Enhanced profile's destination: one would overwrite the other. |

Limits of the current publisher:

- It reads the selection from the variable `MODS`. The old name `MOD_IDS` works for
  the server, but the publisher then needs `GAME_MODS_ENV=MOD_IDS`.
- It rejects an empty list, so a server without mods publishes no profile.
- It accepts one PAK per mod. The server loads mods with several PAKs, and its log
  warns that the publisher cannot.
- It runs as uid 1000. If `PUID` is another user, the publisher needs the group
  `PGID`.
