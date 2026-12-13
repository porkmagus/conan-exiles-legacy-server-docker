# File permissions

The server, SteamCMD and the backups run as `PUID:PGID` (default `1000:1000`) and
own everything they write. The container starts as root only to take over new
folders, then gives up root for good.

- World, settings and backups are readable and writable for `PUID` and for the
  group `PGID`, and closed to everyone else: they contain passwords.
- A normal start changes no ownership. Only if `PUID` cannot write to a folder, for
  example because Docker just created it or you changed `PUID`, are its files handed
  over. Links are never followed, and files that are also linked from elsewhere are
  left alone.
- Changes you make to modes or groups stay.

To edit files on the host without `sudo`, use your own ids: run `id -u` and `id -g`,
and set `PUID` and `PGID` to them.

## Arcane

Arcane runs as its own user, by default `65532:65532`. It cannot read this server's
settings and backups then, so editing an INI file fails, and so can saving the
project, with `failed to prepare project update preview: … permission denied`. Let
both run as the same user or share a group.

**Same user (recommended).** Set the agent's `PUID` and `PGID` to the values in
`docker-compose.yml`, or the other way round.

**Shared group.** If the agent must keep its own user, for example `65532:65532`,
set this server's group to the agent's group and hand over the existing files once:

```yaml
PUID: "1000"
PGID: "65532"
```

```bash
docker compose stop
docker compose run --rm conan fix-permissions
docker compose up -d
```

`fix-permissions` gives every file in the three folders to `PUID:PGID` and makes
it readable and writable for both. You also need it once after upgrading from an
image before 2.0, whose backups only their owner could read.

Do not use `chmod 777`: it also opens your admin password and backups to every user
of the host.

Two more things to know:

- **Project name.** Name the Arcane project exactly like `name:` in the Compose file
  (`conanexileslegacy`). If they differ, Arcane treats a save as a rename: the
  server must be stopped, and Arcane copies the whole project folder, game included.
- **First deploy.** Arcane waits until the server is healthy, 600 seconds by default.
  The first download can take longer. The deploy is then reported as failed although
  the installation continues; follow the container's log, or raise *Deploy Wait
  Timeout* in Arcane's settings.

If the project manager is slow because it walks through tens of thousands of game
files, put the folders outside the project with absolute paths:

```yaml
volumes:
  - /srv/conan/server-files:/home/steam/server-files
  - /srv/conan/wine:/wine
  - /srv/conan/backups:/backups
```

## Without root

`user: "1000:1000"` in Compose also works, but no other user does. The three folders
must then exist and belong to that user before the first start, and `fix-permissions`
is not available.
