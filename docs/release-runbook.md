# Release runbook

The owner manually dispatches publication and changes to `latest`.
Use the [release evidence policy](development/release-evidence-policy.md) for
automatic checks and repository settings.

## 0. Once, before the first release

| Task | Where | Why |
| --- | --- | --- |
| Confirm Issues is enabled | Settings → Features → Issues | The support templates and README link to the issue tracker. |
| Configure the `release` environment | Settings → Environments → `release` | Restrict dispatches to `main` and require reviewer approval. Review the self-review setting and reviewer availability before dispatch. An exception to independent approval is an owner policy decision. |
| Decide on Discussions | Settings → Features | Optional. Code of conduct/support questions can live there instead of issues. |
| Protect `main` | Settings → Branches | Require review and CI checks. Disable force pushes. |
| Confirm GHCR namespace | Packages | The first publish creates the package as **private**; making it public is a separate manual step. |
| Repository About | Settings → General | Paste the description and topics below. |
| Social preview | Settings → General → Social preview | The repository includes a [1280×640 social preview](../assets/social-preview.png). |

Suggested description:

> Conan Exiles Legacy (UE4) Server for Docker. Updates the server and Workshop mods on every restart, with local backups.

Suggested topics:

> `docker` `docker-compose` `conan-exiles` `conan-exiles-legacy` `dedicated-server` `self-hosted` `steamcmd` `wine` `portainer` `game-server`

## 1. Prepare the version

Merge the desired changes to main and wait for successful push CI on that exact
commit. Update the changelog and source version when preparing release notes.
The image uses the requested version as its build metadata.

## 2. Publish a stable release

Actions → **Publish release** → Run workflow on `main`.

| Input | Example |
| --- | --- |
| version | `2.0.0` |
| publish_latest | `true` |
| confirm | `publish` |

Approve the existing release environment if GitHub requests it. No candidate
run ID, separate acceptance workflow, gameplay attestation or evidence link
is required.

The workflow validates the stable version, requires exact-commit CI, refuses
existing tags, builds once with provenance and SBOM, pushes a staging image,
and tests exactly that digest with [`tools/smoke.sh`](../tools/smoke.sh): image
contents, SteamCMD, 64-bit and 32-bit Wine, and the whole server lifecycle with a fake
Steam and game. It scans that digest (findings advisory), then
copies the verified digest to the immutable stable tag and optionally to
`latest`. The run summary and release.json record the digest.

A failed build or smoke test does not create the stable tag or move latest.
Staging tags are retained for troubleshooting; they are not stable releases.
If latest fails after a stable tag was created, use Retag latest rather than
rebuilding or overwriting the stable version.

## 3. Optional candidate builds

Actions → **Release candidate** → Run workflow on main. Enter
`2.0.0-rc.1` and confirmation `build`. Candidates are optional and do not
modify stable or latest. They are useful for owner-managed game testing.
Publish release independently builds and tests the requested stable version;
it does not claim that the stable build is byte-identical to a prior candidate.

## 4. Make it pullable

The first push creates a private GHCR package.

1. Open the [package page](https://github.com/porkmagus/conan-exiles-legacy-server-docker/pkgs/container/conan-exiles-legacy-server-docker)
   after the first owner-approved publish.
2. Confirm the package is linked to `porkmagus/conan-exiles-legacy-server-docker`.
   In **Package settings → Manage Actions access**, confirm that repository has
   write access for publication and retagging. Add it if access was not inherited.
3. With owner approval, use **Package settings → Danger Zone → Change visibility → Public**
   for anonymous installs.

Then prove it from a machine that has never logged in:

```bash
DOCKER_CONFIG="$(mktemp -d)" docker pull ghcr.io/porkmagus/conan-exiles-legacy-server-docker:X.Y.Z
```

An authenticated `docker pull` proves nothing about public access. This one must
work with an empty config directory on a native AMD64 host.

## 5. Retag latest

If a stable version is already published, dispatch **Retag latest** on main
with source_version (X.Y.Z), expected_digest (from the release summary) and
confirm (`retag`). It verifies the source digest before copying it, and
does not alter the stable tag. No acceptance record is required.

## 6. Publish release notes

Use [release-notes-template.md](release-notes-template.md). Record the image
digest, CI run, automated checks, upgrade notes and the actual state of
native client testing. The release workflow does not claim gameplay acceptance.
Owner-managed short functional checks can be useful; endurance tests are optional.

## 7. After publication

Verify anonymous pulls of the stable tag and latest if requested. Keep the
digest in the release notes. Never overwrite a stable version.

## If something is wrong

Fix the problem and publish a new patch version. If a stable tag already
exists, it is immutable. Pin a previously known-good digest for a deployment
rollback; do not silently move stable tags.
