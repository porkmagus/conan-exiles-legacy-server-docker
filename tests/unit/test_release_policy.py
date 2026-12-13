from __future__ import annotations

import hashlib
import io
import json
import zipfile

import pytest
from tools import release_policy as policy

DIGEST = "sha256:" + "a" * 64
REVISION = "b" * 40
REPOSITORY = "porkmagus/conan-exiles-legacy-server-docker"
IMAGE = f"ghcr.io/{REPOSITORY}"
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


@pytest.fixture
def evidence(monkeypatch):
    github = {}
    artifact_identity = {"image": IMAGE, "digest": DIGEST, "revision": REVISION, "version": "1.6.0-rc.2"}
    runs = {
        10: run(10, policy.CANDIDATE, attempt=2),
        20: run(20, policy.ACCEPTANCE),
        30: run(30, "ci.yml", event="push"),
    }
    records = {
        10: dict(schema=1, run_id=10, run_attempt=2, ci_run_id=30, **artifact_identity),
        20: dict(schema=1, run_id=20, run_attempt=1, candidate_run_id=10, candidate_run_attempt=2,
                 exact_image_smoke=True, functional_checks=dict.fromkeys(policy.FUNCTIONAL_CHECKS, True),
                 functional_evidence="https://example.com/candidate-acceptance#short-tests", **artifact_identity),
    }
    modifications = {}

    def mock_api(path):
        for run_id, name in ((10, "candidate"), (20, "acceptance")):
            attempt = records[run_id]["run_attempt"]
            label = f"{name}-{attempt}"
            artifact_id = run_id * 100
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as archive:
                archive.writestr(f"{name}.json", json.dumps(records[run_id]))
            raw = stream.getvalue()
            metadata = {
                "id": artifact_id, "name": label, "expired": False,
                "size_in_bytes": len(raw), "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
                "workflow_run": {"id": run_id, "head_sha": runs[run_id]["head_sha"]},
            }
            metadata.update(modifications.get(run_id, {}))
            github[f"actions/artifacts/{artifact_id}/zip"] = raw
            github[f"actions/runs/{run_id}/artifacts?name={label}"] = json.dumps({"artifacts": [metadata]}).encode()
        for run_id, data in runs.items():
            github[f"actions/runs/{run_id}"] = json.dumps(data).encode()
        if path.startswith("actions/workflows/ci.yml/runs?"):
            return json.dumps({"workflow_runs": [runs[30]]}).encode()
        if path.endswith(("-1", "-2", "-3")) and path not in github:
            return b'{"artifacts":[]}'
        return github[path]

    monkeypatch.setattr(policy, "api", mock_api)
    return runs, records, modifications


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


def test_authorizes_successful_exact_candidate_and_matching_stable_retag(evidence):
    assert policy.source_ci(REVISION) == "30"
    assert policy.authorization("20", "1.6.0-rc.2", DIGEST, "1.6.0")["digest"] == DIGEST
    assert policy.authorization("20", "1.6.0", DIGEST, None)["digest"] == DIGEST


@pytest.mark.parametrize(("run_id", "field", "value", "error"), [
    (10, "conclusion", "failure", "successful upstream main"),
    (20, "run_attempt", 2, "evidence artifact"),
    (20, "event", "pull_request", "successful upstream main"),
    (20, "path", ".github/workflows/ci.yml", "successful upstream main"),
    (20, "head_repository", {"full_name": "someone/fork"}, "successful upstream main"),
    (10, "repository", {"full_name": OLD_REPOSITORY}, "successful upstream main"),
    (10, "head_branch", "feature", "successful upstream main"),
    (30, "head_sha", "c" * 40, "different commit"),
])
def test_refuses_wrong_or_stale_actions_runs(evidence, run_id, field, value, error):
    runs, _, _ = evidence
    runs[run_id][field] = value
    with pytest.raises(policy.PolicyError, match=error):
        policy.authorization("20", "1.6.0-rc.2", DIGEST, "1.6.0")


@pytest.mark.parametrize(("field", "value", "error"), [
    ("image", f"ghcr.io/{OLD_REPOSITORY}", "different candidate"),
    ("digest", "sha256:" + "c" * 64, "different candidate"),
    ("candidate_run_attempt", 1, "different candidate"),
    ("exact_image_smoke", False, "exact-image smoke"),
    ("functional_checks", {"gameplay": True}, "functional acceptance"),
    ("functional_evidence", "https://user:password@example.com/results", "sanitized HTTPS"),
])
def test_refuses_mismatched_or_incomplete_acceptance(evidence, field, value, error):
    _, records, _ = evidence
    records[20][field] = value
    with pytest.raises(policy.PolicyError, match=error):
        policy.authorization("20", "1.6.0-rc.2", DIGEST, "1.6.0")


def test_refuses_candidate_from_previous_package(evidence):
    _, records, _ = evidence
    records[10]["image"] = f"ghcr.io/{OLD_REPOSITORY}"
    with pytest.raises(policy.PolicyError, match="candidate repository"):
        policy.authorization("20", "1.6.0-rc.2", DIGEST, "1.6.0")


@pytest.mark.parametrize(("field", "value", "error"), [
    ("expired", True, "expired"),
    ("digest", DIGEST, "checksum mismatch"),
    ("workflow_run", {"id": 234, "head_sha": REVISION}, "associated with another run"),
])
def test_refuses_unusable_artifact(evidence, field, value, error):
    _, _, metadata = evidence
    metadata[20] = {field: value}
    with pytest.raises(policy.PolicyError, match=error):
        policy.authorization("20", "1.6.0-rc.2", DIGEST, "1.6.0")


@pytest.mark.parametrize(("source", "digest", "target", "error"), [
    ("1.6.0", DIGEST, "1.6.0", "map the accepted candidate"),
    ("1.6.0-rc.2", DIGEST, "9.9.9", "map the accepted candidate"),
    ("1.5.0", DIGEST, None, "retag source"),
    ("1.6.0-rc.2", "sha256:" + "d" * 64, "1.6.0", "digest or revision"),
])
def test_refuses_different_tags_or_digest(evidence, source, digest, target, error):
    with pytest.raises(policy.PolicyError, match=error):
        policy.authorization("20", source, digest, target)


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
