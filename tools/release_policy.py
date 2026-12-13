#!/usr/bin/env python3
"""Authorize manual releases from tested main and validate exact image metadata."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode

REPOSITORY = "porkmagus/conan-exiles-legacy-server-docker"
IMAGE = f"ghcr.io/{REPOSITORY}"
VERSION = r"(?:0|[1-9][0-9]*)"
STABLE = rf"{VERSION}\.{VERSION}\.{VERSION}"
RC = rf"({STABLE})-rc\.[1-9][0-9]*"
SHA = r"[0-9a-f]{40}"
DIGEST = r"sha256:[0-9a-f]{64}"
RUN_ID = r"[1-9][0-9]{0,19}"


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


def verify_build_metadata(data: dict, revision: str) -> None:
    # The exact image index includes the attestations. Verify source identity
    # and SBOM before creating a stable tag.
    build = data["provenance"]["runDetails"]["metadata"]["buildkit_metadata"]["vcs"]
    source = f"https://github.com/{REPOSITORY}"
    require(
        build.get("source") in (source, source + ".git") and build.get("revision") == revision,
        "BuildKit provenance does not match the reviewed upstream commit",
    )
    sbom = data["sbom"]
    require(isinstance(sbom.get("spdxVersion"), str) and bool(sbom.get("packages")), "missing SPDX SBOM")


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
    parser.add_argument("step", choices=(
        "stable-source", "candidate-source", "record-release",
        "record-candidate", "verify-build-metadata", "retag-source",
    ))
    step = parser.parse_args().step
    env = os.environ
    if step == "verify-build-metadata":
        verify_build_metadata(json.load(sys.stdin), match(SHA, env["REVISION"], "invalid image revision"))
        return 0
    main_ref(env["GITHUB_REPOSITORY"], env["GITHUB_EVENT_NAME"], env["GITHUB_REF"])
    revision = match(SHA, env["GITHUB_SHA"], "invalid workflow revision")
    if step == "retag-source":
        match(STABLE, env["SOURCE"], "source_version must have the form X.Y.Z")
        match(DIGEST, env["DIGEST"], "expected_digest must be a SHA-256 image digest")
        return 0
    is_candidate = step in ("candidate-source", "record-candidate")
    pattern = RC if is_candidate else STABLE
    message = ("candidate_version must have the form X.Y.Z-rc.N with N >= 1"
               if is_candidate else "version must have the form X.Y.Z")
    version = match(pattern, env["VERSION"], message)
    if step in ("stable-source", "candidate-source"):
        outputs(version=version, ci_run_id=source_ci(revision))
    else:
        label = "candidate" if is_candidate else "release"
        fields = {
            "image": IMAGE, "version": version, "revision": revision,
            "digest": match(DIGEST, env["DIGEST"], "invalid build digest"),
            "ci_run_id": int(match(RUN_ID, env["CI_RUN_ID"], "invalid CI run ID")),
        }
        if not is_candidate:
            fields.update(exact_image_smoke=True, latest=env["PUBLISH_LATEST"] == "true")
        write_record(label, **fields)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, KeyError, TypeError) as error:
        raise SystemExit(f"release authorization refused: {error}") from None
    except (subprocess.SubprocessError, OSError):
        raise SystemExit("release authorization refused: could not read GitHub CI evidence") from None
