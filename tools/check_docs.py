#!/usr/bin/env python3
"""Deterministic documentation checks.

No network, no external packages. Fails loudly instead of printing warnings, so
CI catches drift between the landing page, the deployment files and the code.

Checks
------
1. Every relative Markdown link and image in README.md, CONTRIBUTING.md, SECURITY.md, docs/** and assets/**
   resolves.
2. Every ``#fragment`` link resolves to a heading in its target document.
3. The README links to the shipped Compose and Portainer stacks.
4. Old repository and package references are limited to historical documents.
5. SVG artwork parses, has a viewBox and accessible text, references no external
   resource and contains no script; the social preview is exactly 1280x640.
"""

from __future__ import annotations

import re
import struct
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
ASSETS = ROOT / "assets"
PORTAINER = ROOT / "deploy" / "portainer" / "stack.yml"

# Files that name the repository as it was called then.
HISTORICAL = {"CHANGELOG.md", "UPSTREAM.md", "docs/development/winehq-runtime.md"}

LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
EXTERNAL = ("http://", "https://", "mailto:", "#")


def markdown_files() -> list[Path]:
    files = [README, ROOT / "CONTRIBUTING.md", ROOT / "SECURITY.md", ASSETS / "README.md"]
    files.extend(sorted((ROOT / "docs").rglob("*.md")))
    return [path for path in files if path.is_file()]


def slugify(heading: str) -> str:
    """Approximate GitHub's heading anchor rules."""
    text = re.sub(r"<[^>]+>", "", heading)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = text.strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return re.sub(r"\s+", "-", text).strip("-")


def headings(path: Path) -> set[str]:
    found: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^#{1,6}\s+(.*?)\s*#*\s*$", line)
        if match:
            found.add(slugify(match.group(1)))
    return found


def check_links(errors: list[str]) -> None:
    for path in markdown_files():
        text = path.read_text(encoding="utf-8")
        for match in LINK_RE.finditer(text):
            target = match.group(1).strip("<>")
            if target.startswith(EXTERNAL):
                continue
            target = target.split("#", 1)[0]
            if not target:
                continue
            candidates = [
                (path.parent / target).resolve(),
                (ROOT / target.lstrip("/")).resolve(),
            ]
            if not any(candidate.exists() for candidate in candidates):
                errors.append(f"{path.relative_to(ROOT)}: broken relative link {target!r}")


def check_anchors(errors: list[str]) -> None:
    cache: dict[Path, set[str]] = {}
    for path in markdown_files():
        text = path.read_text(encoding="utf-8")
        for match in LINK_RE.finditer(text):
            target = match.group(1).strip("<>")
            if "#" not in target or target.startswith(("http://", "https://", "mailto:")):
                continue
            location, fragment = target.split("#", 1)
            fragment = unquote(fragment)
            if not fragment:
                continue
            if location:
                candidates = [
                    (path.parent / location).resolve(),
                    (ROOT / location.lstrip("/")).resolve(),
                ]
                destination = next((candidate for candidate in candidates if candidate.is_file()), None)
                if destination is None:
                    continue  # check_links reports it
            else:
                destination = path
            if destination not in cache:
                cache[destination] = headings(destination)
            if fragment not in cache[destination]:
                errors.append(
                    f"{path.relative_to(ROOT)}: anchor #{fragment} does not exist in "
                    f"{destination.relative_to(ROOT)}"
                )


def check_assets(errors: list[str]) -> None:
    namespace = "{http://www.w3.org/2000/svg}"
    svgs = sorted(ASSETS.glob("*.svg"))
    if not svgs:
        errors.append("assets/: no SVG artwork found")
    for path in svgs:
        relative = path.relative_to(ROOT)
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError as error:
            errors.append(f"{relative}: invalid SVG ({error})")
            continue
        if not root.tag.endswith("svg"):
            errors.append(f"{relative}: root element is not <svg>")
        if not root.get("viewBox"):
            errors.append(f"{relative}: missing viewBox")
        if root.find(f".//{namespace}script") is not None:
            errors.append(f"{relative}: contains a script element")
        for element in root.iter():
            for attribute, value in element.attrib.items():
                if attribute.endswith("href") and str(value).startswith(("http://", "https://")):
                    errors.append(f"{relative}: references an external resource")
        accessible = (
            root.find(f".//{namespace}title") is not None
            or root.get("aria-label")
            or root.get("aria-labelledby")
        )
        if not accessible:
            errors.append(f"{relative}: no title or aria label")

    png = ASSETS / "social-preview.png"
    if not png.is_file():
        errors.append("assets/social-preview.png is missing (GitHub social preview)")
        return
    header = png.read_bytes()[:24]
    if header[:8] != b"\x89PNG\r\n\x1a\n":
        errors.append("assets/social-preview.png is not a PNG")
        return
    width, height = struct.unpack(">II", header[16:24])
    if (width, height) != (1280, 640):
        errors.append(f"assets/social-preview.png is {width}x{height}, expected 1280x640")


def check_deployment_links(errors: list[str]) -> None:
    links = set(LINK_RE.findall(README.read_text(encoding="utf-8")))
    for path in (ROOT / "docker-compose.yml", PORTAINER):
        target = path.relative_to(ROOT).as_posix()
        if target not in links:
            errors.append(f"README.md must link to {target}")


def check_identity(errors: list[str]) -> None:
    patterns = [
        (
            re.compile(r"(?:porkmagus(?:/|%2f)|/pkgs/container/)(?:docker-)?conanexileslegacy\b", re.I),
            "old repository or package reference",
        ),
        (re.compile(r"refs/heads/master\b"), "old default branch"),
        (re.compile(r"branches:\s*\[[^\]]*\bmaster\b"), "CI branch filter on master"),
    ]
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file() or ".git" in path.parts:
            continue
        if path.name != "Dockerfile" and path.suffix not in {
            ".md", ".yml", ".yaml", ".py", ".sh", ".toml", ".example", ".txt", ".json", ".svg",
        }:
            continue
        relative = path.relative_to(ROOT).as_posix()
        if relative in HISTORICAL or relative == "tools/check_docs.py":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for pattern, label in patterns:
            if pattern.search(text):
                errors.append(f"{relative}: stale {label}")


def main() -> int:
    errors: list[str] = []
    check_links(errors)
    check_anchors(errors)
    check_deployment_links(errors)
    check_identity(errors)
    check_assets(errors)
    if errors:
        print("documentation checks failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("documentation checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
