#!/usr/bin/env python3
"""Resolve the newest *published* image tag, so advice cannot name a stale one.

The comparative Trivy scan needs a baseline to compare a candidate against, and
the honest baseline is the newest stable image that was actually published. That
used to be a literal in ``ci.yml``, which nobody updates at release time: CI kept
scanning ``1.2.0`` two releases after ``1.4.0`` shipped, and the README kept
telling operators that ``latest`` and ``1.2.0`` were the same digest.

Nothing here builds, pushes or tags. It reads the public GHCR tag list with an
anonymous pull token (no credentials, no write access) and sorts it:

* only ``MAJOR.MINOR.PATCH`` counts, so ``-rc.N`` candidates and ``latest`` are
  never chosen as evidence,
* the highest version wins, not the alphabetically last,
* an unreachable registry exits 2, so a caller can fall back instead of guessing.

Usage:

    python3 tools/published_baseline.py                    # ghcr.io/owner/repo:1.4.0
    python3 tools/published_baseline.py --tag-only         # 1.4.0
    python3 tools/published_baseline.py --all              # every sorted tag
    python3 tools/published_baseline.py --check 1.2.0      # exit 1 if behind
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request

REGISTRY = "ghcr.io"
DEFAULT_IMAGE = "ghcr.io/porkmagus/conan-exiles-legacy-server-docker"
SEMVER_RE = re.compile(r"^(\d{1,4})\.(\d{1,4})\.(\d{1,4})$")
TIMEOUT = 15.0


def _request(url: str, *, token: str | None = None) -> bytes:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return response.read()


def pull_token(image: str) -> str | None:
    """Anonymous pull token for ``ghcr.io/owner/repo``, or ``None``."""
    _, _, path = image.partition(REGISTRY + "/")
    if not path:
        return None
    url = f"https://{REGISTRY}/token?scope=repository:{path}:pull&service={REGISTRY}"
    try:
        return str(json.loads(_request(url))["token"])
    except (OSError, ValueError, KeyError):
        return None


def published_tags(image: str = DEFAULT_IMAGE) -> list[str]:
    """Every tag the registry lists, unsorted. Raises ``OSError`` when offline."""
    _, _, path = image.partition(REGISTRY + "/")
    if not path:
        raise OSError(f"not a {REGISTRY} image reference: {image}")
    token = pull_token(image)
    if token is None:
        raise OSError(f"cannot obtain an anonymous pull token for {image}")
    payload = json.loads(_request(f"https://{REGISTRY}/v2/{path}/tags/list", token=token))
    tags = payload.get("tags")
    if not isinstance(tags, list):
        raise OSError(f"registry returned no tag list for {image}")
    return [str(tag) for tag in tags]


def stable_tags(tags: list[str]) -> list[str]:
    """Stable releases only, newest last. A candidate is never a baseline."""
    parsed = [(tuple(int(part) for part in match.groups()), tag) for tag in tags if (match := SEMVER_RE.match(tag))]
    return [tag for _version, tag in sorted(parsed)]


def newest(tags: list[str]) -> str | None:
    stable = stable_tags(tags)
    return stable[-1] if stable else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    parser.add_argument("--tag-only", action="store_true")
    parser.add_argument("--all", action="store_true", help="list every stable tag, oldest first")
    parser.add_argument(
        "--check",
        metavar="TAG",
        default=None,
        help="exit 1 when TAG is older than the newest published release",
    )
    options = parser.parse_args(argv)

    try:
        tags = published_tags(options.image)
    except (OSError, ValueError) as error:
        print(f"cannot read the {REGISTRY} tag list: {error}", file=sys.stderr)
        return 2

    if options.all:
        for tag in stable_tags(tags):
            print(tag)
        return 0

    latest = newest(tags)
    if latest is None:
        print(f"{options.image} has no stable published tag", file=sys.stderr)
        return 2

    if options.check is not None:
        stable = stable_tags(tags)
        if options.check not in stable:
            print(f"{options.check} is not a published stable tag (have: {', '.join(stable)})", file=sys.stderr)
            return 1
        if stable.index(options.check) != len(stable) - 1:
            print(
                f"pinned baseline {options.check} is behind the newest published release {latest}",
                file=sys.stderr,
            )
            return 1
        print(f"pinned baseline {options.check} is the newest published release")
        return 0

    print(latest if options.tag_only else f"{options.image}:{latest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
