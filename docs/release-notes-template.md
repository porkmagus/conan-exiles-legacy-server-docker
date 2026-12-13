# Release notes template

Copy this into the GitHub release. If something was not tested, say so.

````markdown
## vX.Y.Z

`ghcr.io/porkmagus/conan-exiles-legacy-server-docker:X.Y.Z`
`@sha256:<digest from the Publish release summary>`

`latest` points to this version: yes / no

### Changes

- …

### Upgrade

```bash
docker compose pull
docker compose up -d
```

Coming from a version before 2.0? Follow
[upgrading](https://github.com/porkmagus/conan-exiles-legacy-server-docker/blob/main/docs/upgrading.md)
first: the game folder's path inside the container changed.

### Tested

- CI and release tests with a fake Steam and game: <link to the run>
- Real Legacy server, build <id>: installed / started / saved / not tested
- Legacy client joined: yes / no / not tested

Unofficial community project, not affiliated with Funcom.
````
