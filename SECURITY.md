# Security

Only the newest release gets fixes.

## Report a vulnerability

Use [GitHub's private report form](https://github.com/porkmagus/conan-exiles-legacy-server-docker/security/advisories/new),
not a public issue. Include the image tag, your Compose file without passwords, and the
steps to reproduce.

In scope: the scripts in `src/`, the Dockerfile, the Compose files, and the release
workflows. Report problems in Conan Exiles, Wine, SteamCMD or Ubuntu to their makers.

## What to know when you run a server

- The container starts as root to set up file ownership. The game, SteamCMD, Wine and
  backups run as `PUID:PGID`.
- The game's INI files and the backups contain your passwords. Only `PUID` and `PGID`
  can read them. The Compose file contains them too, and `docker inspect` shows them to
  everyone who may use Docker on the host.
- RCON is off. It sends its password unencrypted; never publish its port to the internet.
- Mods are code from strangers that runs inside the server. Choose them with care.
- BattlEye does not work under Wine, so the server has no anti-cheat.
- The image pins its base image, its Wine version, and the checksums of Wine's signing key
  and SteamCMD. SteamCMD then updates itself from Valve.
