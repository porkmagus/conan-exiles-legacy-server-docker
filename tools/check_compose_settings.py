#!/usr/bin/env python3
"""Check that docker-compose.yml is the complete, accurate configuration reference.

The root Compose file is the operator-facing reference: every supported setting
is listed in it once, active or commented, with its own adjacent annotation.
This check keeps that promise honest against the code instead of a second list:

1. Inventory. The supported names are read from the runtime itself
   (``src/cond/envcfg.py`` readers and ``src/entrypoint.sh``) plus the standard
   AWS credential inputs the S3 client honours. Each must appear exactly once in
   the ``environment`` map. Retired, internal, alias and unknown names must not.
   At least one ``CONANEXILES_<File>_<Section>_<Key>`` example must be present.
2. Annotation. Every entry has a comment block directly above it that states a
   ``Default:``.
3. Defaults. When the annotation's default equals the entry's value (a literal,
   or a ``${NAME:-fallback}``), loading the settings with and without the entry
   must produce identical settings. Other examples must validate (file paths
   are only required to be absolute).
4. Ranges. ``Range: a-b`` is checked at the boundaries: both ends are accepted,
   one step outside is rejected.
5. Interpolation. Only ``ADMIN_PASSWORD`` is required (``${NAME:?...}``); every
   other ``${NAME...}`` has a ``:-`` fallback, so nothing else can stop a render.
6. Activity. Exactly the essential settings are active; everything else is
   commented. ``env_file`` is optional (``required: false``).
7. Ports. RCON and metrics are never published; commented examples bind the
   host loopback.
8. The Portainer stacks, examples and ``.env.example`` use no retired, internal
   or unknown names.

Run from anywhere: ``python3 tools/check_compose_settings.py``.
"""

from __future__ import annotations

import dataclasses
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cond.envcfg import RETIRED_SETTINGS, load_settings  # noqa: E402
from cond.errors import ConfigError  # noqa: E402

COMPOSE = ROOT / "docker-compose.yml"
ENVCFG = ROOT / "src" / "cond" / "envcfg.py"
ENTRYPOINT = ROOT / "src" / "entrypoint.sh"
SECONDARY = (
    ROOT / "deploy" / "portainer" / "stack.yml",
    ROOT / "deploy" / "portainer" / "stack.build.yml",
    *sorted((ROOT / "examples").glob("*/docker-compose.yml")),
    *sorted((ROOT / "examples" / "resource-profiles").glob("*.yml")),
    ROOT / "docs" / "development" / "acceptance" / "compose.yml",
)
ENV_EXAMPLE = ROOT / ".env.example"

# Read by the runtime but not operator settings: test hooks, path overrides
# used by the suite, and helper binaries the image provides.
INTERNAL = {
    "CONAND_ROOT",
    "CONAND_WINE",
    "CONAND_BACKUPS",
    "CONAND_RUN",
    "CONAND_STEAMCMD_BIN",
    "CONAND_XVFB_BIN",
    "CONAND_WINE_BIN",
    "CONAND_AGE_BIN",
    "CONAND_JOBS",
}
# Compatibility aliases still accepted for old deployments, deliberately not
# offered as settings: the canonical names are MOD_IDS and CRAFTING_MULTIPLIER.
ALIASES = {"CONANEXILES_MODS", "CRAFTING_COST_MULTIPLIER"}
# Standard AWS SDK credential inputs the S3 client honours (not enumerated in
# envcfg, which only checks they do not conflict with the *_FILE inputs).
AWS_INPUTS = {
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_PROFILE",
}
# What a fresh vanilla server needs, plus the stop budget that must stay equal
# to the Docker stop_grace_period it shares an interpolation with.
ESSENTIAL = {
    "ADMIN_PASSWORD",
    "SERVER_NAME",
    "SERVER_PASSWORD",
    "MAX_PLAYERS",
    "TZ",
    "GAME_PORT",
    "PINGER_PORT",
    "QUERY_PORT",
    "PUID",
    "PGID",
    "STOP_GRACE_SECONDS",
}
# Settings the runtime does not read through envcfg; their values cannot be
# loaded for comparison (the entrypoint and the AWS SDK read them).
NOT_IN_ENVCFG = {"SKIP_OWNERSHIP_FIX"} | AWS_INPUTS
BASE_ENV = {"ADMIN_PASSWORD": "compose-check-password"}

_READER = re.compile(r'reader\.\w+\(\s*"([A-Z][A-Z0-9_]*)"')
_ENV_ACCESS = re.compile(r'env(?:\.get\(|\[)"([A-Z][A-Z0-9_]*)"')
_IN_ENV = re.compile(r'"([A-Z][A-Z0-9_]*)" in env\b')
_ENTRYPOINT_VAR = re.compile(r"\$\{([A-Z][A-Z0-9_]*)(?::?-|:?\?|\})")
_OVERRIDE = r"CONANEXILES_[A-Za-z]+_[^_\s:]+_[^\s:]+"
_ENTRY = re.compile(rf"^ {{6}}(# )?((?:{_OVERRIDE})|[A-Z][A-Z0-9_]*): (.+)$")
_COMMENT = re.compile(r"^ {6}#")
_INTERP = re.compile(r"\$\{([^}]*)\}")
_DEFAULT = re.compile(r"Default: (.+?)(?:\.(?:\s|$)|$)")
_RANGE = re.compile(r"Range: (-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)")


@dataclasses.dataclass
class Entry:
    name: str
    active: bool
    raw: str
    line: int
    note: str

    @property
    def value(self) -> str:
        """The literal, or the fallback of a ``${NAME:-fallback}`` value."""
        text = self.raw.strip()
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
            text = text[1:-1]
        match = re.fullmatch(r"\$\{[A-Z][A-Z0-9_]*:-(.*)\}", text)
        return match.group(1) if match else text


def supported() -> set[str]:
    source = ENVCFG.read_text(encoding="utf-8")
    names = set(_READER.findall(source)) | set(_ENV_ACCESS.findall(source)) | set(_IN_ENV.findall(source))
    names |= set(_ENTRYPOINT_VAR.findall(ENTRYPOINT.read_text(encoding="utf-8")))
    return (names | AWS_INPUTS) - INTERNAL - ALIASES - set(RETIRED_SETTINGS)


def parse(lines: list[str]) -> list[Entry]:
    start = next(i for i, line in enumerate(lines) if line == "    environment:")
    end = next(i for i in range(start + 1, len(lines)) if re.match(r"^ {4}\S", lines[i]))
    entries: list[Entry] = []
    for index in range(start + 1, end):
        match = _ENTRY.match(lines[index])
        if not match:
            continue
        note: list[str] = []
        cursor = index - 1
        while cursor > start and _COMMENT.match(lines[cursor]) and not _ENTRY.match(lines[cursor]):
            text = lines[cursor].strip().lstrip("#").strip()
            if text.startswith("==="):
                break
            note.insert(0, text)
            cursor -= 1
        entries.append(Entry(match.group(2), match.group(1) is None, match.group(3), index + 1, " ".join(note)))
    return entries


def snapshot(env: dict[str, str]) -> dict:
    data = dataclasses.asdict(load_settings(env))
    data.pop("present", None)
    data.pop("warnings", None)
    return data


def rejects(name: str, value: str) -> bool:
    try:
        load_settings({**BASE_ENV, name: value})
    except ConfigError as error:
        return name in error.message
    return False


def check_entry(entry: Entry, errors: list[str]) -> None:
    where = f"docker-compose.yml:{entry.line}: {entry.name}"
    if not entry.note:
        errors.append(f"{where} has no annotation directly above it")
        return
    stated = _DEFAULT.search(entry.note)
    if not stated:
        errors.append(f"{where}: the annotation does not state a Default")
        return
    claim = re.sub(r"\s*\(.*\)\s*$", "", stated.group(1)).strip()
    value = entry.value
    if entry.name.startswith("CONANEXILES_") and entry.name != "CONANEXILES_INSTANCENAME":
        return
    if entry.name in NOT_IN_ENVCFG:
        return
    if claim.lower().startswith(("unset", "none")):
        if value.startswith("/"):
            return
        if value.startswith("$") or entry.name == "ADMIN_PASSWORD":
            return
        try:
            load_settings({**BASE_ENV, entry.name: value})
        except ConfigError as error:
            errors.append(f"{where}: example {value!r} is rejected by the runtime: {error.message}")
        return
    if claim.lower() == "empty":
        claim = ""
    if claim != value:
        errors.append(f"{where}: shows {value!r} but its annotation says Default: {claim!r}")
        return
    try:
        if snapshot({**BASE_ENV, entry.name: value}) != snapshot(dict(BASE_ENV)):
            errors.append(f"{where}: {value!r} is not the runtime default the annotation claims")
    except ConfigError as error:
        errors.append(f"{where}: default {value!r} is rejected by the runtime: {error.message}")

    span = _RANGE.search(entry.note)
    if span:
        low_text, high_text = span.groups()
        decimal = "." in low_text or "." in high_text
        low = float(low_text) if decimal else int(low_text)
        high = float(high_text) if decimal else int(high_text)
        below = (low - (0.005 if low < 1 else 0.5)) if decimal else low - 1
        for probe, accepted in ((low, True), (high, True), (below, False), (high + 1, False)):
            if rejects(entry.name, str(probe)) == accepted:
                verdict = "rejects" if accepted else "accepts"
                errors.append(f"{where}: Range {low_text}-{high_text} is misleading; the runtime {verdict} {probe}")


def check_compose(errors: list[str]) -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    lines = text.splitlines()
    entries = parse(lines)
    names = [entry.name for entry in entries]

    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        errors.append("listed more than once: " + ", ".join(duplicates))

    listed = {name for name in names if not re.fullmatch(_OVERRIDE, name)} | (
        {"CONANEXILES_INSTANCENAME"} & set(names)
    )
    expected = supported()
    missing = sorted(expected - listed)
    if missing:
        errors.append("supported settings missing from docker-compose.yml: " + ", ".join(missing))
    stale = sorted(listed - expected)
    if stale:
        errors.append("docker-compose.yml lists unsupported, retired or internal names: " + ", ".join(stale))
    if not any(re.fullmatch(_OVERRIDE, name) and name != "CONANEXILES_INSTANCENAME" for name in names):
        errors.append("docker-compose.yml needs a commented CONANEXILES_<File>_<Section>_<Key> example")

    active = {entry.name for entry in entries if entry.active}
    if active != ESSENTIAL:
        extra, absent = sorted(active - ESSENTIAL), sorted(ESSENTIAL - active)
        errors.append(f"active settings must be exactly the essentials (extra: {extra}, missing: {absent})")

    for entry in entries:
        check_entry(entry, errors)

    for match in _INTERP.finditer(text):
        body = match.group(1)
        if body.startswith("ADMIN_PASSWORD:?"):
            continue
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*:-.*", body):
            errors.append(f"${{{body}}} must use a :- fallback so rendering never needs it")
    if not re.search(r'^ {6}ADMIN_PASSWORD: "\$\{ADMIN_PASSWORD:\?', text, re.MULTILINE):
        errors.append("ADMIN_PASSWORD must be a required interpolation")
    if not re.search(r"^ {4}env_file:\n {6}- path: \.env\n {8}required: false$", text, re.MULTILINE):
        errors.append("env_file must stay optional: `- path: .env` with `required: false`")

    in_ports = False
    for number, line in enumerate(lines, start=1):
        if re.match(r"^ {4}\S", line):
            in_ports = line.strip() == "ports:"
            continue
        if not in_ports:
            continue
        stripped = line.strip()
        mapping = re.match(r"^#?\s*- \"([^\"]+)\"", stripped)
        if not mapping:
            continue
        spec = mapping.group(1)
        if spec.endswith("/tcp") and not stripped.startswith("#"):
            errors.append(f"docker-compose.yml:{number}: a TCP control port is published by default")
        if stripped.startswith("#") and not spec.startswith("127.0.0.1:"):
            errors.append(f"docker-compose.yml:{number}: optional port examples must bind 127.0.0.1")


def check_secondary(errors: list[str]) -> None:
    allowed = supported() | ALIASES
    for path in SECONDARY:
        if not path.is_file():
            continue
        in_env = False
        indent = 0
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if stripped == "environment:":
                in_env, indent = True, len(line) - len(line.lstrip())
                continue
            if in_env and stripped and not stripped.startswith("#") and len(line) - len(line.lstrip()) <= indent:
                in_env = False
            if not in_env:
                continue
            match = re.match(rf"^#?\s*((?:{_OVERRIDE})|[A-Z][A-Z0-9_]*):", stripped)
            if not match or re.fullmatch(_OVERRIDE, match.group(1)):
                continue
            name = match.group(1)
            relative = path.relative_to(ROOT)
            if name in RETIRED_SETTINGS:
                errors.append(f"{relative}:{number}: {name} is retired")
            elif name not in allowed:
                errors.append(f"{relative}:{number}: {name} is not a supported setting")
    for number, line in enumerate(ENV_EXAMPLE.read_text(encoding="utf-8").splitlines(), start=1):
        match = re.match(r"^#?\s*([A-Z][A-Z0-9_]*)=", line.strip())
        if match and match.group(1) in RETIRED_SETTINGS:
            errors.append(f".env.example:{number}: {match.group(1)} is retired")


def main() -> int:
    errors: list[str] = []
    check_compose(errors)
    check_secondary(errors)
    if errors:
        for error in errors:
            print(f"FAIL {error}")
        return 1
    print(f"compose settings check passed ({len(supported())} supported settings)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
