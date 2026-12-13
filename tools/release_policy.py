#!/usr/bin/env python3
"""Bind release authorization to completed GitHub runs and the candidate digest."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from urllib.parse import urlencode, urlsplit

REPOSITORY = "porkmagus/conan-exiles-legacy-server-docker"
IMAGE = f"ghcr.io/{REPOSITORY}"
CANDIDATE = "release-candidate.yml"
ACCEPTANCE = "release-acceptance.yml"
VERSION = r"(?:0|[1-9][0-9]*)"
STABLE = rf"{VERSION}\.{VERSION}\.{VERSION}"
RC = rf"({STABLE})-rc\.[1-9][0-9]*"
SHA = r"[0-9a-f]{40}"
DIGEST = r"sha256:[0-9a-f]{64}"
RUN_ID = r"[1-9][0-9]{0,19}"
MAX_RECORD_BYTES = 64 * 1024
FUNCTIONAL_CHECKS = ("legacy_install", "workshop", "world_recovery", "gameplay")


class PolicyError(ValueError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise PolicyError(message)


def match(pattern: str, value: object, message: str) -> str:
    if not isinstance(value, str) or len(value) > 128 or not re.fullmatch(pattern, value):
        raise PolicyError(message)
    return value


def main_ref(repository: str, event: str, ref: str) -> None:
    require(
        (repository, event, ref) == (REPOSITORY, "workflow_dispatch", "refs/heads/main"),
        "dispatch the release workflow on main in the upstream repository",
    )


def api(path: str) -> bytes:
    return subprocess.run(
        ["gh", "api", "--hostname", "github.com", f"repos/{REPOSITORY}/{path}"],
        check=True,
        capture_output=True,
        timeout=45,
    ).stdout


def successful_run(run: dict, workflow: str, event: str) -> None:
    require(
        run.get("path") == f".github/workflows/{workflow}"
        and run.get("event") == event
        and run.get("head_branch") == "main"
        and run.get("head_repository", {}).get("full_name") == REPOSITORY
        and run.get("repository", {}).get("full_name") == REPOSITORY
        and run.get("status") == "completed"
        and run.get("conclusion") == "success",
        f"require a successful upstream main {workflow} run ({event})",
    )
    match(SHA, run.get("head_sha"), "workflow run has no valid revision")


def get_run(run_id: str, workflow: str, event: str = "workflow_dispatch") -> dict:
    match(RUN_ID, run_id, "enter a numeric GitHub Actions run ID")
    run = json.loads(api(f"actions/runs/{run_id}"))
    successful_run(run, workflow, event)
    require(str(run.get("id")) == run_id, "GitHub returned a different run ID")
    return run


def source_ci(revision: str) -> str:
    query = urlencode({
        "branch": "main", "event": "push", "head_sha": revision, "status": "success", "per_page": 1,
    })
    runs = json.loads(api(f"actions/workflows/ci.yml/runs?{query}"))["workflow_runs"]
    require(bool(runs), "wait for successful post-merge CI on this exact main commit")
    run = runs[0]
    successful_run(run, "ci.yml", "push")
    require(run["head_sha"] == revision, "the successful CI run used a different commit")
    return match(RUN_ID, str(run.get("id")), "CI run has no valid ID")


def record(run: dict, label: str) -> dict:
    run_id = run["id"]
    attempt = run.get("run_attempt")
    require(type(attempt) is int and attempt > 0, "GitHub returned an invalid run attempt")
    name = f"{label}-{attempt}"
    items = json.loads(api(f"actions/runs/{run_id}/artifacts?name={name}"))["artifacts"]
    require(len(items) == 1, f"this run must have one {name} evidence artifact")
    artifact = items[0]
    association = artifact.get("workflow_run") or {}
    require(
        artifact["name"] == name
        and artifact.get("expired") is False
        and association.get("id") == run_id
        and association.get("head_sha") == run["head_sha"]
        and 0 < artifact.get("size_in_bytes", 0) <= MAX_RECORD_BYTES,
        f"{name} is expired, oversized or associated with another run",
    )
    artifact_id = match(RUN_ID, str(artifact.get("id")), "invalid GitHub artifact ID")
    blob = api(f"actions/artifacts/{artifact_id}/zip")
    require(
        len(blob) <= MAX_RECORD_BYTES
        and artifact.get("digest") == "sha256:" + hashlib.sha256(blob).hexdigest(),
        f"{name} artifact checksum mismatch",
    )
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        members = archive.infolist()
        require(
            len(members) == 1
            and members[0].filename == f"{label}.json"
            and 0 < members[0].file_size <= MAX_RECORD_BYTES,
            f"{name} artifact does not contain the expected bounded record",
        )
        data = json.loads(archive.read(members[0]))
    require(
        isinstance(data, dict) and data.get("schema") == 1
        and data.get("run_id") == run_id and data.get("run_attempt") == attempt,
        f"{name} record does not match the successful run attempt",
    )
    return data


def candidate(run_id: str, digest: str) -> dict:
    match(DIGEST, digest, "expected_digest must be a SHA-256 image digest")
    run = get_run(run_id, CANDIDATE)
    data = record(run, "candidate")
    match(RC, data.get("version"), "the candidate record requires X.Y.Z-rc.N")
    require(
        (data.get("image"), data.get("digest"), data.get("revision")) == (IMAGE, digest, run["head_sha"]),
        "candidate repository, digest or revision disagrees with the evidence",
    )
    ci = get_run(str(data.get("ci_run_id")), "ci.yml", "push")
    require(ci["head_sha"] == data["revision"], "the successful CI run used a different commit")
    return data


def verify_build_metadata(data: dict, revision: str) -> None:
    # The exact image index includes the attestations. Its digest, candidate
    # workflow record and OCI source labels establish the trust boundary.
    build = data["provenance"]["runDetails"]["metadata"]["buildkit_metadata"]["vcs"]
    source = f"https://github.com/{REPOSITORY}"
    require(
        build.get("source") in (source, source + ".git") and build.get("revision") == revision,
        "BuildKit provenance does not match the reviewed upstream commit",
    )
    sbom = data["sbom"]
    require(isinstance(sbom.get("spdxVersion"), str) and bool(sbom.get("packages")), "missing SPDX SBOM")


def evidence_url(value: str) -> str:
    url = urlsplit(value)
    require(
        len(value) <= 512 and not any(c.isspace() or ord(c) < 32 for c in value)
        and url.scheme == "https" and bool(url.hostname) and bool(url.path.strip("/"))
        and url.username is None and url.password is None and not url.query,
        "provide a sanitized HTTPS link to the short functional evidence without query credentials",
    )
    return value


def authorization(acceptance_id: str, source: str, digest: str, target: str | None) -> dict:
    run = get_run(acceptance_id, ACCEPTANCE)
    accepted = record(run, "acceptance")
    match(RUN_ID, str(accepted.get("candidate_run_id")), "acceptance has no candidate run ID")
    data = candidate(str(accepted["candidate_run_id"]), digest)
    require(
        all(accepted.get(key) == data[key] for key in ("image", "version", "digest", "revision"))
        and accepted.get("candidate_run_attempt") == data["run_attempt"],
        "acceptance record refers to a different candidate, digest, revision or run attempt",
    )
    checks = accepted.get("functional_checks")
    require(
        isinstance(checks, dict) and all(checks.get(key) is True for key in FUNCTIONAL_CHECKS)
        and accepted.get("exact_image_smoke") is True,
        "require successful exact-image smoke and short functional acceptance",
    )
    evidence_url(accepted["functional_evidence"])
    version = data["version"]
    stable = version.rsplit("-rc.", 1)[0]
    if target is None:
        require(source in (version, stable), "retag source must be the accepted candidate or its stable version")
    else:
        require(source == version and target == stable, "promotion must map the accepted candidate to its stable version")
    return data


def outputs(**values: str) -> None:
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for key, value in values.items():
            output.write(f"{key}={value}\n")


def write_record(label: str, **values: object) -> None:
    data = {
        "schema": 1,
        "run_id": int(os.environ["GITHUB_RUN_ID"]),
        "run_attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
        **values,
    }
    Path("release").mkdir(exist_ok=True)
    Path(f"release/{label}.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("candidate-source", "record-candidate", "verify-candidate",
                                         "verify-build-metadata", "record-acceptance", "authorize"))
    step = parser.parse_args().step
    env = os.environ
    if step == "verify-build-metadata":
        verify_build_metadata(json.load(sys.stdin), match(SHA, env["REVISION"], "invalid image revision"))
        return 0
    main_ref(env["GITHUB_REPOSITORY"], env["GITHUB_EVENT_NAME"], env["GITHUB_REF"])
    revision = match(SHA, env["GITHUB_SHA"], "invalid workflow revision")
    if step in ("candidate-source", "record-candidate"):
        version = match(RC, env["VERSION"], "candidate_version must have the form X.Y.Z-rc.N with N >= 1")
        if step == "candidate-source":
            outputs(version=version, ci_run_id=source_ci(revision))
        else:
            write_record("candidate", image=IMAGE, version=version, revision=revision,
                         digest=match(DIGEST, env["DIGEST"], "invalid build digest"),
                         ci_run_id=int(match(RUN_ID, env["CI_RUN_ID"], "invalid CI run ID")))
    elif step in ("verify-candidate", "record-acceptance"):
        fields = {name: env[name.upper()] == "true" for name in FUNCTIONAL_CHECKS}
        require(all(fields.values()), "complete the four short functional acceptance checks")
        evidence = evidence_url(env["FUNCTIONAL_EVIDENCE"])
        data = candidate(env["CANDIDATE_RUN_ID"], env["DIGEST"])
        if step == "verify-candidate":
            outputs(version=data["version"], revision=data["revision"], candidate_attempt=str(data["run_attempt"]))
        else:
            require(str(data["run_attempt"]) == env["CANDIDATE_ATTEMPT"], "candidate run was retried during acceptance")
            write_record("acceptance", **{key: data[key] for key in ("image", "version", "digest", "revision")},
                         candidate_run_id=data["run_id"], candidate_run_attempt=data["run_attempt"],
                         exact_image_smoke=True, functional_checks=fields, functional_evidence=evidence)
    else:
        authorization(env["ACCEPTANCE_RUN_ID"], env["SOURCE"], env["DIGEST"], env.get("TARGET"))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, KeyError, TypeError, zipfile.BadZipFile) as error:
        raise SystemExit(f"release authorization refused: {error}") from None
    except (subprocess.SubprocessError, OSError):
        raise SystemExit("release authorization refused: could not read GitHub evidence") from None
