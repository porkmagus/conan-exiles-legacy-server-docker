# Exact-artifact release authorization

The package writers share the `image-publish` concurrency group and the
`release` deployment environment. The release workflow files and their
privileged action dependencies are reviewed with the source on `main`.
Candidate, acceptance, promotion and retag workflows run by manual dispatch
from `main` in `porkmagus/conan-exiles-legacy-server-docker` and use
`ghcr.io/porkmagus/conan-exiles-legacy-server-docker`. Candidate tags with
`vX.Y.Z-rc.N` no longer trigger builds.

## Owner settings before first use

- Protect `main` with reviewed pull requests, required source CI checks and no
  force pushes. Apply the rule to administrators as appropriate.
- In the `release` environment, retain required reviewers and restrict
  deployment branches to the branch `main` only. Restrict bypass as appropriate.
  The repository had a reviewer rule and no deployment branch restriction at
  the audit snapshot. Workflow checks protect the new files. The environment
  branch policy also covers historically dispatchable workflow versions.
- Restrict GHCR package write access to the owner-approved release workflow
  path. The registry preflights serialize this repository's workflow writers.
  Independent registry writers can race the check, so keep write access narrow.
- Review exact-digest Trivy findings. The workflow requires a completed scan.
  Findings are advisory and limited to fixed HIGH and CRITICAL vulnerabilities.
  The CI security suite adds a Python dependency advisory and checks tracked
  runtime input for common inline password assignments. Image layers, Git
  history, examples and workflow files are outside that password heuristic.

## Candidate and promotion inputs

1. Dispatch **Release candidate** on `main` with `X.Y.Z-rc.N` and `build`. The
   source gate requires a successful push-triggered CI run on the exact commit.
   The build reserves the immutable candidate name by checking for an explicit
   registry manifest-unknown response, publishes the AMD64 image with its
   SBOM and provenance, and confirms the tag digest after publication. A
   separate job scans the digest with read-only package access.
2. Complete the short functional checks against the generated digest on
   disposable data. Record the SHA-256 digest, Legacy build and branch,
   query identity and restart, the exact tested Workshop selection and cache
   behavior, existing-state migration and verified world restore, and Legacy
   client character creation, save and rejoin. Keep private infrastructure
   and credentials out of the evidence link.
3. Dispatch **Accept release artifact** on `main` with the successful candidate
   run ID, expected digest, evidence link, all four check attestations and
   `accept`. The environment reviewer verifies the short functional evidence
   for that digest. The workflow resolves the candidate and source CI run
   from the GitHub API, pulls the exact AMD64 digest, checks its OCI labels,
   BuildKit source provenance and SPDX SBOM, then runs the CLI, entrypoint
   ownership, runtime integration and Wine prefix smoke tests. The
   associated GitHub artifact records acceptance after those checks succeed.
4. Dispatch **Promote release** on `main` with the successful acceptance run ID,
   exact candidate digest, candidate source version, matching stable version
   and `promote`. Select `publish_latest` only if intended. The workflow checks
   the candidate and acceptance evidence before checking live registry state.
   Its copy preserves the digest and verifies the destination. A stable tag
   that already matches is idempotent. A conflicting stable tag is refused.
5. **Retag latest** has the same evidence requirements. Its source may be the
   accepted candidate tag or its matching stable version, and must still
   resolve to the accepted digest. Confirm with `retag`.

The policy checks the upstream repository, workflow file, event, main branch,
successful conclusion, run ID, current run attempt, artifact association and
artifact SHA-256. It also matches the candidate revision to source CI and
requires the acceptance record to match the candidate identity and attempt.
The evidence link is an owner attestation reviewed in the protected
environment. The workflow validates its format and leaves link contents to
the reviewer.

Candidate and acceptance artifacts last up to 90 days, subject to repository
retention. Expired or superseded attempts are refused. Keep durable release
notes with the tested digest and evidence. Each release in the canonical
package requires candidate and acceptance records for that image identity.
Publish a fresh candidate version if a candidate lacks usable build evidence. Repeat
acceptance if only its acceptance record has expired and candidate evidence
remains available.

## Validation

- `python -m pytest tests/unit/test_release_policy.py tests/unit/test_ci_validation.py`
  exercises invalid refs and versions, failed or mismatched runs, stale
  attempts, artifact checksum and identity, content digest, required
  acceptance outcomes, CLI exit and business checks, and tracked file indexing.
- `python tools/check_workflows.py` gates pinned release actions, manual main
  entry points, release environment use and shared package-write concurrency.
- `tools/release-dry-run.sh` exercises the same digest and immutability
  commands against an isolated loopback registry and two tiny test images.
- No production image is published during PR CI. Candidate publication,
  protected acceptance and stable promotion remain owner actions.
- `src/Dockerfile` verifies the SteamCMD bootstrap before extraction over
  HTTPS. The default SHA-256 matches the upstream CDN bytes and the
  independently reviewed Flathub recipe. Review a digest change before
  updating both `STEAMCMD_URL` and `STEAMCMD_SHA256` for a replacement source.
  This verifies the bootstrap input. SteamCMD still manages its own refreshes.
  [Flathub Steam recipe](https://github.com/flathub/com.valvesoftware.Steam/blob/beta/com.valvesoftware.Steam.yml).
