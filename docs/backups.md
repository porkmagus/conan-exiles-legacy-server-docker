# Backups

While the server runs, a backup is made every `BACKUP_INTERVAL` seconds (six
hours), on every normal stop, and before a server update. A crash or a power cut
makes none. `BACKUP_ENABLED: "false"` turns them off.

Each backup is one file in `backups/`, for example
`conan-legacy-20261213T200000Z-shutdown.tar.gz`, with a checksum file next to it.
It contains a consistent copy of the world database, all INI files and
`modlist.txt`. It does not contain the game, the mods or Wine.

**Backups contain your passwords**, because the INI files do. They are readable
only for `PUID` and `PGID`.

**Copy them to another machine.** This image makes local backups only. Any tool
that copies the `backups/` folder works.

The newest `BACKUP_RETENTION` automatic backups are kept. Manual backups, the
safety copies made by a restore, and archives of older images are never deleted.

## Commands

```bash
docker compose exec conan conan backup            # back up the running server now
docker compose run --rm conan backups             # list
docker compose run --rm conan verify NAME         # check a file, change nothing
```

## Restore

```bash
docker compose stop
docker compose run --rm conan restore conan-legacy-20261213T200000Z-shutdown.tar.gz
docker compose up -d
```

A restore refuses to run while the server runs. It checks the archive's checksum,
contents and databases first, then saves the current world as a
`-pre-restore` backup, then replaces the world databases and INI files. If it is
interrupted, the server will not start until you run it again.

Settings from `docker-compose.yml`, including `MODS`, are applied again on the next
start.

Archives made by older images (`conanexiles-*.tar.gz`) can be restored too. Their
mod list is ignored, because its paths no longer exist. **Encrypted** archives
(`.age`) and archives in S3 need the image that made them: decrypt or download them
there first.

## Restore by hand

With the server stopped, unpack the archive and copy `Saved/*.db` to
`server-files/ConanSandbox/Saved/`. Delete `game.db-wal` and `game.db-shm` there
first: they belong to the old database.
