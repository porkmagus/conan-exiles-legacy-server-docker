from __future__ import annotations

import json

import pytest
from tools import release_policy as policy

DIGEST = "sha256:" + "a" * 64
REVISION = "b" * 40
REPOSITORY = "porkmagus/conan-exiles-legacy-server-docker"
OLD_REPOSITORY = "porkmagus/conanexileslegacy"


def run(run_id: int, workflow: str, *, event: str = "workflow_dispatch", attempt: int = 1) -> dict:
    return {
        "id": run_id,
        "path": f".github/workflows/{workflow}",
        "event": event,
        "head_branch": "main",
        "head_sha": REVISION,
        "head_repository": {"full_name": REPOSITORY},
        "repository": {"full_name": REPOSITORY},
        "status": "completed",
        "conclusion": "success",
        "run_attempt": attempt,
    }


@pytest.mark.parametrize("ref", ["refs/heads/feature", "refs/tags/v1.6.0-rc.1", "refs/pull/24/merge"])
def test_reject_release_ref(ref):
    with pytest.raises(policy.PolicyError, match="on main"):
        policy.main_ref(REPOSITORY, "workflow_dispatch", ref)


def test_accepts_canonical_release_dispatch():
    policy.main_ref(REPOSITORY, "workflow_dispatch", "refs/heads/main")


@pytest.mark.parametrize("repository", [OLD_REPOSITORY, "someone/conan-exiles-legacy-server-docker"])
def test_rejects_noncanonical_release_repository(repository):
    with pytest.raises(policy.PolicyError, match="upstream repository"):
        policy.main_ref(repository, "workflow_dispatch", "refs/heads/main")


@pytest.mark.parametrize("version", ["1.6.0", "1.6.0-beta.1", "v1.6.0-rc.1", "1.6.0-rc.0", "1.6.0-rc.1\nTARGET=other"])
def test_candidate_entry_point_rejects_version(monkeypatch, version):
    monkeypatch.setattr("sys.argv", ["release_policy.py", "candidate-source"])
    for key, value in {
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_SHA": REVISION,
        "VERSION": version,
    }.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(policy.PolicyError, match=r"form X\.Y\.Z-rc\.N"):
        policy.main()


@pytest.fixture
def dispatch(monkeypatch, tmp_path):
    output = tmp_path / "output"
    for key, value in {
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_SHA": REVISION,
        "GITHUB_OUTPUT": str(output),
    }.items():
        monkeypatch.setenv(key, value)
    return output


@pytest.mark.parametrize(("step", "version"), [
    ("stable-source", "1.6.0"), ("candidate-source", "1.6.0-rc.1"),
])
def test_dispatch_requires_exact_source_ci(dispatch, monkeypatch, step, version):
    monkeypatch.setattr("sys.argv", ["release_policy.py", step])
    monkeypatch.setenv("VERSION", version)
    monkeypatch.setattr(policy, "api", lambda path: json.dumps({
        "workflow_runs": [run(30, "ci.yml", event="push")],
    }).encode())
    assert policy.main() == 0
    assert dispatch.read_text() == f"version={version}\nci_run_id=30\n"


@pytest.mark.parametrize("version", ["latest", "v1.6.0", "1.6.0-rc.1", "01.6.0", "1.6.0\nTARGET=other"])
def test_stable_dispatch_rejects_nonstable_versions(dispatch, monkeypatch, version):
    monkeypatch.setattr("sys.argv", ["release_policy.py", "stable-source"])
    monkeypatch.setenv("VERSION", version)
    with pytest.raises(policy.PolicyError, match="form X"):
        policy.main()


@pytest.mark.parametrize(("field", "value"), [
    ("head_sha", "c" * 40), ("conclusion", "failure"), ("event", "pull_request"),
    ("head_branch", "feature"), ("path", ".github/workflows/freshness.yml"),
    ("repository", {"full_name": OLD_REPOSITORY}),
])
def test_source_ci_rejects_wrong_run(monkeypatch, field, value):
    ci = run(30, "ci.yml", event="push")
    ci[field] = value
    monkeypatch.setattr(policy, "api", lambda path: json.dumps({"workflow_runs": [ci]}).encode())
    with pytest.raises(policy.PolicyError):
        policy.source_ci(REVISION)


def test_source_ci_rejects_missing_run(monkeypatch):
    monkeypatch.setattr(policy, "api", lambda path: b'{"workflow_runs":[]}')
    with pytest.raises(policy.PolicyError, match="post-merge CI"):
        policy.source_ci(REVISION)


@pytest.mark.parametrize(("source", "digest", "valid"), [
    ("1.6.0", DIGEST, True), ("1.6.0-rc.1", DIGEST, False),
    ("latest", DIGEST, False), ("1.6.0", "sha256:bad", False),
])
def test_retag_source(dispatch, monkeypatch, source, digest, valid):
    monkeypatch.setattr("sys.argv", ["release_policy.py", "retag-source"])
    monkeypatch.setenv("SOURCE", source)
    monkeypatch.setenv("DIGEST", digest)
    if valid:
        assert policy.main() == 0
    else:
        with pytest.raises(policy.PolicyError):
            policy.main()


@pytest.mark.parametrize(("source", "revision", "packages", "error"), [
    (f"https://github.com/{REPOSITORY}", REVISION, ["dependency"], ""),
    (f"https://github.com/{OLD_REPOSITORY}", REVISION, ["dependency"], "reviewed upstream commit"),
    ("https://github.com/someone/fork", REVISION, ["dependency"], "reviewed upstream commit"),
    (f"https://github.com/{REPOSITORY}", "c" * 40, ["dependency"], "reviewed upstream commit"),
    (f"https://github.com/{REPOSITORY}", REVISION, [], "missing SPDX SBOM"),
])
def test_exact_image_build_metadata(source, revision, packages, error):
    data = {
        "provenance": {"runDetails": {"metadata": {"buildkit_metadata": {
            "vcs": {"source": source, "revision": revision},
        }}}},
        "sbom": {"spdxVersion": "SPDX-2.3", "packages": packages},
    }
    if error:
        with pytest.raises(policy.PolicyError, match=error):
            policy.verify_build_metadata(data, REVISION)
    else:
        policy.verify_build_metadata(data, REVISION)
