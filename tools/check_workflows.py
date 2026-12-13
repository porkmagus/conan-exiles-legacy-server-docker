#!/usr/bin/env python3
"""Structural checks for the GitHub Actions workflows.

These catch the mistakes that don't show up until a release run:

* untrusted workflow inputs interpolated into shell source,
* elevated permissions on the wrong workflow,
* a publish path that never asks for a reviewer,
* ``pull_request_target`` anywhere.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

PACKAGE_WRITERS = {"release-candidate.yml", "promote.yml", "retag-latest.yml"}
RELEASE_WORKFLOWS = PACKAGE_WRITERS | {"release-acceptance.yml"}


def steps_of(workflow: dict) -> list[tuple[str, dict]]:
    found: list[tuple[str, dict]] = []
    for job_name, job in (workflow.get("jobs") or {}).items():
        for step in job.get("steps") or []:
            found.append((f"{job_name}/{step.get('name', step.get('uses', '?'))}", step))
    return found


def main() -> int:
    errors: list[str] = []
    files = sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))
    if not files:
        print("no workflows found", file=sys.stderr)
        return 1

    for path in files:
        name = path.name
        try:
            workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as error:
            errors.append(f"{name}: invalid YAML: {error}")
            continue

        triggers = workflow.get("on") or workflow.get(True) or {}
        if name in RELEASE_WORKFLOWS and set(triggers) != {"workflow_dispatch"}:
            errors.append(f"{name}: release workflows must be manual")
        if name in PACKAGE_WRITERS and workflow.get("concurrency") != {
            "group": "image-publish", "cancel-in-progress": False,
        }:
            errors.append(f"{name}: package writes must use shared noncanceling concurrency")
        if isinstance(triggers, dict) and "pull_request_target" in triggers:
            errors.append(f"{name}: uses pull_request_target, which runs untrusted code with secrets")

        permissions = workflow.get("permissions")
        if permissions == "write-all":
            errors.append(f"{name}: top-level permissions is write-all")
        elif isinstance(permissions, dict) and any(value == "write" for value in permissions.values()):
            errors.append(f"{name}: top-level write permissions")

        for job_name, job in (workflow.get("jobs") or {}).items():
            job_permissions = job.get("permissions") or {}
            if not isinstance(job_permissions, dict):
                if job_permissions != "read-all":
                    errors.append(f"{name}/{job_name}: unexpected job permission {job_permissions!r}")
                continue
            # security-events: write is required by code scanning uploads and
            # grants no registry or repository write access; anything else is
            # treated as a release-only capability.
            writes = sorted(
                key
                for key, value in job_permissions.items()
                if value == "write" and key != "security-events"
            )
            if writes and (name not in PACKAGE_WRITERS or writes != ["packages"]):
                errors.append(f"{name}/{job_name}: write permissions in a non-release workflow: {writes}")
            if job.get("uses") and name in RELEASE_WORKFLOWS:
                errors.append(f"{name}/{job_name}: external reusable workflow in a release path")
            if name == "release-acceptance.yml" or job_permissions.get("packages") == "write":
                environment = job.get("environment")
                environment_name = environment.get("name") if isinstance(environment, dict) else environment
                if environment_name != "release":
                    errors.append(f"{name}/{job_name}: missing the release environment gate")
            if (
                name in RELEASE_WORKFLOWS and not job.get("needs")
                and "github.ref == 'refs/heads/main'" not in job.get("if", "")
            ):
                errors.append(f"{name}/{job_name}: release job must be restricted to main")

        for step_name, step in steps_of(workflow):
            action = step.get("uses")
            if name in RELEASE_WORKFLOWS and action and not re.fullmatch(r"[^@]+@[0-9a-f]{40}", action):
                errors.append(f"{name}/{step_name}: release action must use a full commit SHA")
            script = step.get("run")
            if not isinstance(script, str):
                continue
            for marker in ("${{ inputs.", "${{ github.event.inputs."):
                if marker in script:
                    errors.append(
                        f"{name}/{step_name}: interpolates untrusted input into shell ({marker}…); "
                        "pass it through env: instead"
                    )

    if errors:
        print("workflow checks failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print(f"workflow checks passed ({len(files)} files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
