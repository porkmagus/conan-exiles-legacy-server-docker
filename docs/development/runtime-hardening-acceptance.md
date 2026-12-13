# Runtime hardening acceptance

> Historical native test checklist. Native gameplay remains owner-managed;
> these checks are not mandatory attestations for the current
> [publication workflow](../release-runbook.md).

Candidate version suggestion is **v1.6.0**, for the intentional fail-closed
selection change, offline CLI mutation rule, and durable storage semantics.
Use the [PR #24 remediation report](pr24-remediation.md) for the current
merge, candidate and promotion recommendation.

## Reproduce the automated evidence

From the repository root with Python 3.14, age, ShellCheck and Compose available.

```bash
python3.14 -m venv /tmp/conand-audit-314
source /tmp/conand-audit-314/bin/activate
python -m pip install pytest pytest-xdist ruff pyyaml
python -m pip install --require-hashes -r src/requirements.txt
python -m pytest -q -n auto --dist worksteal
ruff check src tests tools
python -m compileall -q src/cond
python tools/check_compose_settings.py
./tools/check_compose.sh
python tools/check_docs.py
python tools/check_workflows.py
python tools/check_base_labels.py src/Dockerfile
while IFS= read -r script; do
  bash -n "$script"
  shellcheck --severity=warning "$script"
done < <(find src tests tools -name '*.sh' -type f | sort)
python tests/integration/workshop_cache_delta.py --item-bytes 1048576 --json /tmp/conand-workshop.json
```

The mock Workshop ledger records real subprocess calls and synthetic PAK writes.
The fatal fixture is sanitized and deterministic. Tests execute actual
supervisor startup, child stdout reading, JSON report serialization, progress
heartbeats and restart paths. No Conan executable or production data enters
those tests. Existing tests also exercise local SQLite WAL backup/restore,
checksum and path rejection, archive retention, mock remote retry, malformed
network input, process escalation, online collection policies and brake reset.
See the remediation report for expanded interruption, storage and concurrency evidence.

On a Linux/AMD64 Docker runner, use the same Docker and S3 integration commands
defined in [CI](../../.github/workflows/ci.yml) and
[CONTRIBUTING](../../CONTRIBUTING.md). Review each candidate job individually.
Hosted integration runs use disposable mock stores and a throwaway registry.
They do not provide native Wine/UE4 acceptance.

## Historical audit results

Local Python 3.14.11 passed 763 unit tests in 22.77 seconds. Ruff, compileall,
shell syntax and ShellCheck, documentation, workflow structure, Compose settings
and OCI label checks passed. Compose passed 25 checks. The standalone
Workshop harness passed all six gates.

The hosted run at runtime commit `ac49c59e579e9be14dc577ee45a8c9cf45e3ba53`
passed static checks, Python 3.14 unit tests, S3 service integration,
AMD64 build and container smoke, Trivy, and the release promotion dry run.
Trivy reported zero high or critical findings within the configured
ignore-unfixed filter on both the audit image and published 1.5.0.
The filter and advisory mode limit that result. Separately, the corrected
`python -m pip_audit -r src/requirements.txt` reported no known
vulnerabilities in the local run. [Hosted run and artifacts](https://github.com/porkmagus/conan-exiles-legacy-server-docker/actions/runs/49090674668).

## Manual gates on a disposable Linux/AMD64 stack

- [ ] Use a distinct Compose project name, bind paths or named volumes, UDP
  game/pinger/query ports, and any optional RCON/metrics listeners. Confirm that
  the candidate digest is exact and record free space and filesystem.
- [ ] Verify fresh Legacy installation, app 443030 and branch
  `conan-exiles-legacy`. Check the build and recorded digest. Repeat on a copy
  of an old `.conand` volume, a named volume, and the root project-relative
  binds with the intended nonroot UID/GID.
- [ ] Verify modlist and generation across full, empty manual, individual and
  reordered selections, more than ten changes, daemon restart and container
  recreation. Check transfer requests, PAK hashes, cache footprint, and
  permissions. Force a single unavailable selection and inspect the retained
  modlist. Test recovery from a failed migration without deleting the sources.
- [ ] Verify A2S from the expected endpoint and process. Use a real Legacy
  client for login/character creation, save, restart and rejoin. Test vanilla
  and the incident's known-good 44-item pack only if its exact versions are
  available. Identify any substituted pack separately.
- [ ] Test disposable world backup/restore, including DB integrity and expected
  in-world content. During these checks record game child exits, Docker
  restarts, anonymous memory, file cache and OOM events separately.
- [ ] Repeat upgrade and rollback against copies of the intended storage. Stop
  the candidate, resolve any pending transaction with that same image, and
  restore the previous pinned digest and ordered selection. Preserve the cache volume. Inspect the modlist and hash
  lock. Older runtimes can re-fetch items beyond retained rollback history.
- [ ] Remove the isolated stack and its disposable storage. Retain sanitized
  evidence of results and unresolved limits. Use the owner-controlled
  [release runbook](../release-runbook.md) only after approval.

The historical audit ran no native login, character creation, production mod
compatibility, production backup restore or production deployment.
