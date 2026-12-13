<p align="center">
  <img src="assets/hero.svg" alt="Conan Exiles Legacy — a bronze wordmark in front of a dark desert fortress" width="100%">
</p>

<h1 align="center">Conan Exiles Legacy Server</h1>

<p align="center">
  <a href="https://github.com/porkmagus/conan-exiles-legacy-server-docker/actions/workflows/ci.yml"><img src="https://github.com/porkmagus/conan-exiles-legacy-server-docker/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status"></a>
  <a href="https://github.com/porkmagus/conan-exiles-legacy-server-docker/pkgs/container/conan-exiles-legacy-server-docker"><img src="https://img.shields.io/badge/image-ghcr.io-C98A3C?logo=docker&amp;logoColor=white" alt="Container image on ghcr.io"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-E7DCC7" alt="License: MIT"></a>
</p>

A Docker image for the **Legacy (UE4)** Conan Exiles dedicated server. Legacy
clients can join it; Enhanced clients cannot.

Every start and restart asks Steam for the current Legacy server build and the
current version of every mod you selected, downloads only what changed, and then
launches the server. To update, restart.

## Start

You need a Linux AMD64 host with Docker Engine 24 or newer and Compose v2, about
15 GB of free disk and 6 GB of free memory.

1. Save [docker-compose.yml](docker-compose.yml) in an empty folder and set
   `SERVER_NAME` and `ADMIN_PASSWORD`. Every supported setting is in this file,
   with an explanation.
2. Run `docker compose up -d`, then `docker compose logs -f`. The first start
   downloads several gigabytes. The log says `READY` once the server answers
   Steam queries.
3. In a Legacy client, choose **Direct Connect** and enter `<host-ip>:7777`.
   For players outside your network, forward UDP 7777, 7778 and 27015.

**Arcane:** paste the same file as a new project and deploy it. Arcane must be
allowed to read the project's files: see [permissions](docs/permissions.md).

**Portainer:** paste [the Portainer stack](deploy/portainer/stack.yml), which uses
named volumes, and set `ADMIN_PASSWORD`.

**Upgrading from an image before 2.0?** Read [upgrading](docs/upgrading.md) first.

## Files

| Folder | Contents |
| --- | --- |
| `server-files/` | The game. World, settings and mods are in `ConanSandbox/Saved` and `ConanSandbox/Mods`. |
| `wine/` | Wine's Windows environment. |
| `backups/` | World backups. |

## Settings

Settings in `docker-compose.yml` are written to the game's INI files on every
start. Everything else in those files is yours. To change one of the game's other
settings:

1. `docker compose stop` (the running server overwrites the files).
2. Edit `server-files/ConanSandbox/Saved/Config/WindowsServer/ServerSettings.ini`.
3. `docker compose up -d`

If a setting exists in both places, Compose wins. `docker compose up -d` also
applies changes to `docker-compose.yml`; `docker compose restart` does not read
that file again.

## Mods

List Workshop ids in load order and start again:

```yaml
MODS: "880454836,1823412793"
```

Removing a mod from the list keeps its files, so adding it again needs no
download. `MODS: ""` runs without mods. More: [mods and HamCult Sync](docs/mods.md).

## Everyday commands

Run these in the project folder.

| Task | Command |
| --- | --- |
| Follow the log | `docker compose logs -f` |
| Update server and mods | `docker compose restart` |
| Stop (saves and backs up) | `docker compose stop` |
| Ask the server for its name and players | `docker compose exec conan conan status` |
| Back up now | `docker compose exec conan conan backup` |
| List backups | `docker compose run --rm conan backups` |
| Restore a backup | `docker compose stop`, then `docker compose run --rm conan restore NAME` |
| Give all files back to PUID:PGID | `docker compose stop`, then `docker compose run --rm conan fix-permissions` |
| Update the image | `docker compose pull`, then `docker compose up -d` |

The world is backed up every six hours, on every stop and before a server update.
Copies on another machine are up to you. More: [backups](docs/backups.md).

## Two servers on one host

Copy the whole folder, change `name:` in `docker-compose.yml`, and give the second
server its own `GAME_PORT` (for example 7787), `QUERY_PORT` (27025) and matching
`ports:`. Never let two servers share `server-files/`; the second one refuses to
start.

## More

[Upgrading](docs/upgrading.md) ·
[Mods and HamCult Sync](docs/mods.md) ·
[Backups](docs/backups.md) ·
[Permissions and Arcane](docs/permissions.md) ·
[Troubleshooting](docs/troubleshooting.md) ·
[How a start works](docs/development/startup.md) ·
[Changelog](CHANGELOG.md) ·
[Contributing](CONTRIBUTING.md) ·
[Security](SECURITY.md)

MIT license. The original image was made by Paul Steinlechner
([alinmear/docker-conanexiles](https://github.com/alinmear/docker-conanexiles)); see
[LICENSE](LICENSE) and [UPSTREAM.md](UPSTREAM.md). The artwork is
[original](assets/README.md).

Conan Exiles is a trademark of Funcom. This is an unofficial community project. It
contains no game files; the server is downloaded from Steam under Steam's terms.
