#!/usr/bin/env python3
"""Exercise expected CLI outcomes on a fresh AMD64 container."""

from __future__ import annotations

import argparse
import json
import subprocess
from collections.abc import Callable


def run_cli(image: str, command: list[str], expected_exit: int) -> str:
    result = subprocess.run(
        ["docker", "run", "--rm", "--platform", "linux/amd64",
         "-e", "ADMIN_PASSWORD=ci-password-1", image, *command],
        check=False, stdout=subprocess.PIPE, text=True, timeout=90,
    )
    if result.returncode != expected_exit:
        raise SystemExit(f"{' '.join(command)} returned {result.returncode}; expected {expected_exit}")
    return result.stdout


def check_cli(image: str, run: Callable[[str, list[str], int], str] = run_cli) -> None:
    def read(command: str):
        return json.loads(run(image, [*command.split(), "--json"], 0))

    profiles = read("profile list")
    if not isinstance(profiles, list) or not any(
        isinstance(entry, dict) and entry.get("name") == "vanilla" and entry.get("settings") == 0
        for entry in profiles
    ):
        raise SystemExit("profile list omitted the vanilla profile")
    config = read("config validate")
    if config.get("ok") is not True or config.get("issues") != []:
        raise SystemExit("config validate did not report a valid configuration")
    mods = read("mods status")
    if mods.get("mode") != "preserved" or mods.get("generation", True) is not None or mods.get("load_order") != []:
        raise SystemExit("fresh mods status did not report an unmanaged selection")
    storage = read("storage status")
    if (set(storage.get("volumes", {})) != {"data", "wine", "backups"}
            or storage.get("backups", {}).get("archives") != 0):
        raise SystemExit("fresh storage status did not report all volumes and zero archives")
    doctor = read("doctor")
    checks = {entry["id"]: entry["status"] for entry in doctor.get("checks", [])}
    if (doctor.get("exit_code") != 0 or doctor.get("summary", {}).get("fail") != 0
            or checks.get("architecture") != "pass" or checks.get("install") != "n/a"):
        raise SystemExit("doctor did not report a healthy AMD64 container awaiting installation")
    status = run(image, ["status", "--json"], 1)
    if status.strip() != "no runtime state yet (has the container started?)":
        raise SystemExit("fresh status did not report the documented absent-state result")
    print("Verified profile, config, mods, storage, doctor and absent-state status contracts")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    check_cli(parser.parse_args().image)
