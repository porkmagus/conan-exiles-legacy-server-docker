#!/usr/bin/env python3
"""Check tracked paths and common inline password assignments without printing secrets."""

from __future__ import annotations

import os
import subprocess
import sys

BANNED = {b".env", b".venv", b"__pycache__", b"node_modules"}


def check() -> bool:
    tracked = subprocess.check_output(["git", "ls-files", "-z"]).split(b"\0")
    disallowed = [path for path in tracked if BANNED & set(path.split(b"/")) or path.endswith(b".pyc")]
    if disallowed:
        print("Tracked output or local environment files:", file=sys.stderr)
        for path in disallowed:
            print(f"  {os.fsdecode(path)!r}", file=sys.stderr)

    # This heuristic covers repository runtime inputs. Keep sample secrets in
    # tests and examples; this is not a history or image-layer secret scan.
    result = subprocess.run(
        ["git", "grep", "--cached", "-z", "-lIE", r"(ADMIN_PASSWORD|RCON_PASSWORD|SERVER_PASSWORD)=[\"']?[^$\"'[:space:]]{8,}",
         "--", "src", "*.yml", "*.yaml", ":!tests", ":!docs", ":!.github", ":!*.example"],
        check=False, capture_output=True,
    )
    if result.returncode == 0:
        print("Possible inline password in tracked runtime inputs:", file=sys.stderr)
        for path in result.stdout.rstrip(b"\0").split(b"\0"):
            print(f"  {os.fsdecode(path)!r}", file=sys.stderr)
    if result.returncode not in (0, 1):
        print("Could not inspect Git's index for inline passwords", file=sys.stderr)
        return False
    return not disallowed and result.returncode == 1


if __name__ == "__main__":
    raise SystemExit(0 if check() else 1)
