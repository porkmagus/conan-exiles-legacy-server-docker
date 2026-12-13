# Exact-artifact release authorization

Stable releases use a single owner-dispatched Publish release workflow from
main. Optional candidate builds remain available. Native testing is
owner-managed and is not a workflow attestation.

## Owner settings before first use

Restrict the release environment to main; retain owner-controlled approval as
appropriate for the maintainer setup. Protect main and require CI. Restrict
GHCR package writers. All package-writing workflows share image-publish
concurrency and use pinned action SHAs. No repository settings are modified
by these workflows.

## Publication policy

- Validate the canonical repository, manual dispatch, main ref and version.
- Require a successful push-triggered CI run for the exact source commit.
- Refuse existing version tags or ambiguous registry lookup failures.
- Build AMD64 once with SBOM and provenance. Stage and pull the exact digest,
  verify OCI identity and metadata, and run the container smoke suite before
  creating a stable tag. Trivy findings remain advisory.
- Copy that exact manifest with skopeo --all --preserve-digests, verify the
  destination, and optionally update latest. No rebuild after testing.
- Record the version, digest, CI run, revision and workflow attempt. No
  acceptance IDs, external evidence links or manual test attestations.
- Retag latest accepts an existing stable version and its exact digest; it
  cannot change a stable version tag.

The optional Release candidate workflow publishes a distinct prerelease tag
for testing. A subsequent stable publication builds independently, so its
digest may differ. Retained staging tags are not releases.

## Validation

See [release runbook](../release-runbook.md). CI runs release policy tests,
workflow structure validation, and a disposable registry dry run covering
digest-preserving copies and immutable tags. Hosted smoke checks do not
establish real Legacy client gameplay. Report that distinction in release
notes.
