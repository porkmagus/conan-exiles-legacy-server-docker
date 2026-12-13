<p align="center">
  <img src="assets/hero.svg" alt="Conan Exiles Legacy — a bronze wordmark in front of a dark desert fortress" width="100%">
</p>

<h1 align="center">Conan Exiles Legacy Server</h1>

<p align="center">
  <strong>A Legacy (UE4) Conan Exiles server that behaves like infrastructure.</strong><br>
  One container. Verified installs. Safe mods. Real backups. Restarts that respect your players.
</p>

<p align="center">
  <a href="https://github.com/porkmagus/conan-exiles-legacy-server-docker/actions/workflows/ci.yml"><img src="https://github.com/porkmagus/conan-exiles-legacy-server-docker/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status"></a>
  <a href="https://github.com/porkmagus/conan-exiles-legacy-server-docker/pkgs/container/conan-exiles-legacy-server-docker"><img src="https://img.shields.io/static/v1?label=image&amp;message=ghcr.io%2Fporkmagus%2Fconan-exiles-legacy-server-docker%3Alatest&amp;color=C98A3C&amp;logo=docker&amp;logoColor=white" alt="Container image: ghcr.io/porkmagus/conan-exiles-legacy-server-docker:latest"></a>
  <a href="CHANGELOG.md"><img src="https://img.shields.io/badge/source_runtime-1.4.0-C98A3C" alt="Source runtime version 1.4.0"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-E7DCC7" alt="License: MIT"></a>
  <a href="#requirements"><img src="https://img.shields.io/badge/platform-linux%2Famd64-2A3038" alt="Platform: linux/amd64"></a>
  <a href="https://github.com/porkmagus/conan-exiles-legacy-server-docker/issues"><img src="https://img.shields.io/badge/support-issues-E7DCC7" alt="Support: GitHub issues"></a>
</p>

**Legacy (UE4) only.** The container verifies Steam app `443030` on the
`conan-exiles-legacy` branch and runs the Windows server under WineHQ stable
(64-bit WoW64) on Linux AMD64. Connect with a Legacy client.

## Start here

The prebuilt stacks use `ghcr.io/porkmagus/conan-exiles-legacy-server-docker:latest`.
It becomes available after the first approved stable release in this package.
For a source build, use [the build overlay](docker-compose.build.yml) with the
main Compose file.

Use Docker Engine 24+ with Compose v2 and at least 15 GiB free for a fresh
install. Allow additional space for mods, backups and updates.

### Docker Compose

1. Save [docker-compose.yml](docker-compose.yml) in a project directory and set
   `ADMIN_PASSWORD` to a unique password of at least eight characters. You can
   replace the value in the file or supply it from the shell.
2. Run `docker compose up -d` and follow `docker compose logs -f conan`.
   The first start downloads the Legacy depot. `ready` means the game answered
   A2S with the configured identity.
3. In a Legacy client, use **Direct Connect** to `<host-ip>:7777`. The stack
   publishes UDP 7777, 7778 and 27015. For internet access, forward those ports
   at your router or firewall.

Keep `server-files/`, `wine/` and `backups/` beside the Compose file. When
upgrading, keep your existing mounts and review the release notes before
changing the image tag. [Published images](https://github.com/porkmagus/conan-exiles-legacy-server-docker/pkgs/container/conan-exiles-legacy-server-docker).

### Arcane

Paste the [canonical Compose file](docker-compose.yml) into the project editor
and set the password in the YAML or project variables. Deploy, then use
**Project Workspace** to browse the three bind directories.

### Portainer

For the Docker Standalone web editor, paste [the Portainer stack](deploy/portainer/stack.yml)
and set `ADMIN_PASSWORD` in the editor or its environment variables panel.
This template uses named volumes. Keep those mounts on upgrades and avoid
`docker compose down -v` when they contain server data.

### Requirements

Use a Linux AMD64 Docker host. The image supports a nonroot service UID/GID
and keeps Docker init enabled in the shipped Compose files. For existing
Windows or Docker worlds, see [migration](docs/migration.md).

## Configuration

[docker-compose.yml](docker-compose.yml) is the configuration reference. It
lists every supported setting with its default, accepted values and effect.
Only the password, server identity, ports and file ownership are active; to use
anything else, uncomment its line and edit the value. An existing project
`.env` keeps working. [How settings are applied](docs/configuration.md).

## Mods

Uncomment `MOD_IDS` and list Workshop IDs in load order. Leaving it commented
preserves the existing list. `MOD_IDS: ""` launches vanilla and keeps the
Workshop cache. Use only one source when choosing a collection or lockfile.
`conand mods status` shows the active generation and last change. [Workshop guide](docs/mods.md).

## Backups

The server takes local backups by default. Run
`docker compose exec conan conand backup` for an immediate snapshot, or
`docker compose exec conan conand backups list` to find an archive.
Stop the service before applying a restore. [Restore and recovery](docs/backups-and-restore.md).

## Help

Run these from the project directory.

| Check | Command |
| --- | --- |
| Startup state and game query | `docker compose exec conan conand status` |
| Configuration, paths and recovery hints | `docker compose exec conan conand doctor` |
| Recent logs | `docker compose logs --tail 100 conan` |
| Resume after correcting a crash-loop cause | `docker compose exec conan conand crash-brake reset` |

If a world transaction was interrupted, see [offline recovery](docs/backups-and-restore.md).
For other problems, see [troubleshooting](docs/troubleshooting.md) and the
[CLI reference](docs/operations-cli.md) for flags and JSON output.

## Documentation

[Documentation map](docs/index.md) · [Automation](docs/automation.md) ·
[Offsite backups](docs/remote-backup.md) · [Monitoring](docs/monitoring.md) ·
[Portable bundles](docs/portable-bundles.md) · [Changelog](CHANGELOG.md)

## Project

- **Support:** [GitHub issues](https://github.com/porkmagus/conan-exiles-legacy-server-docker/issues).
- **Contributing:** [CONTRIBUTING.md](CONTRIBUTING.md) — tests first.
- **Security:** [SECURITY.md](SECURITY.md) — private advisory.
- **License:** MIT. Original image and configuration mechanism by Paul Steinlechner
  ([alinmear/docker-conanexiles](https://github.com/alinmear/docker-conanexiles));
  see [LICENSE](LICENSE) and [UPSTREAM.md](UPSTREAM.md). Artwork is original
  ([assets/](assets/README.md)), MIT, no game art.

Conan Exiles is a trademark of Funcom. Unofficial community project, not
affiliated with or endorsed by Funcom. No game files are distributed: the server
is downloaded from Steam at runtime under Steam's terms.
