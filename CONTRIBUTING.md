# Contributing

## Rules

- This image runs the Legacy branch. A change must never install or accept another
  branch, or need a Steam account.
- Every start asks Steam about the server and every selected mod. No timers, caches of
  "last checked", or background checks.
- A change in behavior comes with a test that fails without it.
- New settings need a strong reason. Most of them belong in the game's INI files.
- No game files, passwords or player data in the repository.

Read [how a start works](docs/development/startup.md) first. The runtime is a few shell
scripts and one Python file without dependencies; please keep it that way.

## Tests

You need Linux AMD64 with Docker and Python 3.12 or newer. The tests run the real image
with a fake Steam, Workshop and game from `tests/fakes/`, in temporary folders.

```bash
docker build -t conan-exiles-legacy-server-docker:ci src
tools/smoke.sh conan-exiles-legacy-server-docker:ci       # everything a release must pass, about 10 minutes
cd tests && python3 -m unittest -v test_startup.Startup   # only some tests
```

The HamCult Sync tests run when `HAMCULT_PUBLISHER` points to a checkout of
[hamcult-profile-publisher](https://github.com/porkmagus/hamcult-profile-publisher).

Static checks (`pip install ruff pyyaml`, plus ShellCheck):

```bash
ruff check src tests tools
shellcheck --severity=warning src/runtime/conan src/runtime/*.sh tools/*.sh
python3 tools/check_compose.py       # Compose files are valid and list the settings the runtime reads
python3 tools/check_docs.py
python3 tools/check_workflows.py
python3 -m unittest discover -s tools -p 'test_*.py'
tools/release-dry-run.sh             # release steps against a temporary local registry
```

Fakes cannot show that the game works. Changes to the install, launch, mods or stop need
one real start of the Legacy server; say in the pull request what you ran.

## Pull requests

Target `main`, keep commits small, and list the commands you ran with their results.
A pull request never publishes an image. The maintainer does that with the
[release runbook](docs/release-runbook.md).
