"""Bounded classification of the game's own log stream.

The engine is extremely noisy. A Legacy server with a third-party mod routinely
prints dozens of

    LogStreaming:Error: Couldn't find file for package /Game/Mods/GCam/… requested by …

lines that are *not* fatal: the mod ships a cook that does not match the server
build, or omits a server-only asset. Treating those as errors, or hiding them,
both make an incident harder to read. This module keeps the originals untouched
(the pump still writes every line) and adds a bounded, grouped summary.

What it distinguishes, because the incident that produced this module showed the
difference matters:

* **Noisy warnings** — missing asset references. They are grouped by the mod
  namespace that owns or depends on the missing path, they are counted exactly,
  and they are never presented as the cause of a crash.
* **Fatal events** — the ``Fatal error: [File:…AsyncLoading.cpp] [Line: 3485]``
  block. The *meaningful* part of that block is the message on the next line
  (``Could not find SuperStruct UseSRGB to create UseSRGB``), not the source
  position that a naive "last error line" summary keeps. The signature records
  the message, the source position and the thread that crashed, and repeats are
  counted per signature.
* **Attribution** — a missing path may be base-game (``/Engine/…``) while the
  asset that asked for it is a mod. ``/Game/Mods/<ns>/`` names the owner,
  ``/Game/ModsShared/<ns>/`` names a shared namespace and is labelled as such,
  and neither is ever converted into a Workshop id: the log does not contain
  one, so the mapping stays ``unknown``.

Everything here is bounded: one dict entry per namespace (capped), one entry per
distinct fatal signature (capped), a few sample strings each, one summary line
per report interval, and no unbounded per-line allocations on the hot path.
"""

from __future__ import annotations

import io
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from .log import Logger

MISSING_PACKAGE_MARKERS = (
    "Couldn't find file for package",
    "Could not find file for package",
    "Failed to find file for package",
)
FATAL_MARKERS = (
    "Fatal error",
    "fatal error",
    "Critical error",
    "=== Critical error ===",
    "Assertion failed",
    "Unhandled Exception",
    "SIGSEGV",
)
# Lines that continue the multi-line block a fatal or missing-package line began.
CONTINUATION_MARKERS = (
    "Dependent package",
    "Dependent linker",
    "Missing Dependency",
    "Missing dependency",
    "requested by",
    "Could not find SuperStruct",
    "Could not find Object",
    "Could not find Class",
    "[Callstack]",
)
# Only these lines form the dependency chain an operator can act on; a callstack
# frame is noise next to them.
_CHAIN_MARKERS = (
    "Missing Dependency",
    "Missing dependency",
    "Dependent package",
    "Dependent linker",
)
# ``/Game/Mods/<namespace>/…`` is how a mod's cooked assets appear in the log,
# ``/Game/ModsShared/<namespace>/…`` how a shared namespace (several mods, or a
# mod plus the base game) appears. The two are never treated as the same thing.
_OWNER_PATH_RE = re.compile(r"/Game/Mods/([A-Za-z0-9_.-]{1,64})/")
_SHARED_PATH_RE = re.compile(r"/Game/ModsShared/([A-Za-z0-9_.-]{1,64})/")
_ANY_MOD_PATH_RE = re.compile(r"/Game/(ModsShared|Mods)/([A-Za-z0-9_.-]{1,64})/")
_ENGINE_PATH_RE = re.compile(r"/Engine/|/Script/|/Game/[A-Za-z0-9_.-]{1,64}/")
# ``Fatal error: [File:…/AsyncLoading.cpp] [Line: 3485]`` - the position that
# must never be the whole story.
_SOURCE_RE = re.compile(
    r"\[File:(?:.*[/\\])?(?P<file>[A-Za-z0-9_.+-]+\.(?:cpp|h|inl))\]\s*\[Line:\s*(?P<line>\d{1,7})\]"
)
# UE4 names its threads ``FAsyncLoadingThread``; ``LogWindows: Error`` is a
# category, not a thread, and must never be reported as one.
_THREAD_RE = re.compile(
    r"\b(?P<bare>F[A-Z][A-Za-z0-9_]{1,48}Thread)\b|Thread:\s*(?P<thread>[A-Za-z0-9_]{1,64})"
)
_SUPERSTRUCT_RE = re.compile(r"Could not find SuperStruct\s+(?P<missing>[\w./-]{1,120})\s+to create\s+(?P<wanted>[\w./-]{1,200})")
_STATIC = re.compile(r"\bstatic\b", re.IGNORECASE)

_MAX_GROUPS = 40
_MAX_SIGNATURES = 20
_SAMPLE_LIMIT = 3
MAX_LINE = 400
MAX_CHAIN = 4
MAX_BLOCK_LINES = 12


def _sample(text: str) -> str:
    cleaned = " ".join(text.split())
    return cleaned[:MAX_LINE] if len(cleaned) > MAX_LINE else cleaned


def namespace_of(path: str) -> tuple[str, str] | None:
    """``(namespace, kind)`` for a mod path, where kind is owner or shared."""
    match = _SHARED_PATH_RE.search(path)
    if match:
        return match.group(1), "shared"
    match = _OWNER_PATH_RE.search(path)
    if match:
        return match.group(1), "owner"
    return None


@dataclass
class MissingGroup:
    namespace: str
    kind: str = "owner"
    attribution: str = "owner"
    count: int = 0
    samples: list[str] = field(default_factory=list)

    def add(self, path: str) -> None:
        self.count += 1
        if len(self.samples) < _SAMPLE_LIMIT and path not in self.samples:
            self.samples.append(path[:200])

    def as_dict(self) -> dict[str, Any]:
        return {
            "namespace": self.namespace,
            "kind": self.kind,
            "attribution": self.attribution,
            "count": self.count,
            "samples": list(self.samples),
        }


@dataclass
class FatalSignature:
    """One distinct fatal event, identified by its message, not its position."""

    message: str
    source: str = ""
    thread: str = ""
    chain: list[str] = field(default_factory=list)
    count: int = 0

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.message, self.source, self.thread)

    def as_dict(self) -> dict[str, Any]:
        return {
            "message": self.message,
            "source": self.source or None,
            "thread": self.thread or None,
            "dependency_chain": list(self.chain),
            "count": self.count,
        }


class GameLogClassifier:
    """Cheap per-line classifier with a bounded, grouped summary.

    Fatal lines are collected as a *block*, because that is what the engine
    prints: the ``Critical error`` banner, the ``Fatal error: [File:…] [Line: …]``
    position, then the sentence that actually names the problem, then the
    dependency and thread information. One block is one event; the position line
    is never mistaken for the message.
    """

    def __init__(
        self,
        log: Logger,
        *,
        report_interval: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.log = log
        self.report_interval = report_interval
        self.clock = clock
        self.wall = wall
        self.groups: dict[str, MissingGroup] = {}
        self.other_missing = 0
        self.fatal_count = 0
        self.warning_signatures = 0
        self.signatures: dict[tuple[str, str, str], FatalSignature] = {}
        self.last_fatal: str | None = None
        self.last_fatal_at: float | None = None
        self.thread_crashes: dict[str, int] = {}
        self.lines = 0
        self._block: list[str] = []
        self._last_missing_group: str | None = None
        self._last_report_at = 0.0
        self._reported_signature: tuple[int, int] | None = None

    # ---- hot path -------------------------------------------------------
    def feed(self, line: str) -> None:
        """Classify one line. Must stay allocation-light and never raise."""
        if not line:
            if self._block:
                self._finalise_block()
            return
        self.lines += 1
        if any(marker in line for marker in MISSING_PACKAGE_MARKERS):
            if self._block:
                self._finalise_block()
            self._missing(line)
            return
        if self._block and self._accepts(line):
            if len(self._block) < MAX_BLOCK_LINES:
                self._block.append(_sample(line))
            return
        if self._block:
            self._finalise_block()
        if any(marker in line for marker in FATAL_MARKERS):
            self._block = [_sample(line)]
            return
        if _SUPERSTRUCT_RE.search(line):
            # A SuperStruct detail with no fatal block around it is a warning
            # about an asset that could not be created. It is the single most
            # useful line in an asset-mismatch report, so it is kept - as a
            # warning, never as a crash.
            self.warning_signatures += 1
            self._store(_superstruct_message(line), *_block_position([line], line))
            return
        if any(marker in line for marker in CONTINUATION_MARKERS):
            self._continuation(line)

    @staticmethod
    def _accepts(line: str) -> bool:
        """True when a line belongs to the fatal block currently being read."""
        if any(marker in line for marker in FATAL_MARKERS):
            return True
        if any(marker in line for marker in CONTINUATION_MARKERS):
            return True
        if any(marker in line for marker in ("[Callstack]", "crashed", "LogExit:", "Ensure condition failed")):
            return True
        # A bare ``LogWindows: Error:`` line is the prefix of the message line.
        return line.rstrip().endswith("Error:")

    def _finalise_block(self) -> None:
        block, self._block = self._block, []
        if not block:
            return
        message = next(
            (_superstruct_message(line) for line in block if _SUPERSTRUCT_RE.search(line)),
            "",
        )
        if not message:
            message = next(
                (
                    _message_of(line)
                    for line in block
                    if _message_of(line) and not _SOURCE_RE.search(line)
                ),
                _message_of(block[0]),
            )
        source, thread = _block_position(block, "")
        chain = []
        for line in block:
            if _SUPERSTRUCT_RE.search(line) or _SOURCE_RE.search(line) or line == block[0]:
                continue
            if any(marker in line for marker in _CHAIN_MARKERS):
                chain.append(_sample(line))
        self.fatal_count += 1
        self.last_fatal = f"{message} [{source or 'no source'}]"
        self.last_fatal_at = self.wall()
        if thread:
            self.thread_crashes[thread] = self.thread_crashes.get(thread, 0) + 1
        self._store(message, source, thread, chain=chain)

    def _missing(self, line: str) -> None:
        found = list(_ANY_MOD_PATH_RE.finditer(line))
        if not found:
            self.other_missing += 1
            self._last_missing_group = None
            return
        # The log puts the *requesting* asset after the missing one, so when a
        # line names two mods the last is the dependent. When it names one, the
        # marker tells us which role it plays.
        requester = any(marker in line for marker in ("requested by", "Dependent package", "Missing Dependency"))
        if requester and len(found) > 1:
            match, attribution = found[-1], "dependent"
        else:
            match, attribution = found[0], "dependent" if requester else "owner"
        kind = "shared" if match.group(1) == "ModsShared" else "owner"
        namespace = match.group(2)
        key = f"{kind}:{namespace}"
        group = self.groups.get(key)
        if group is None:
            if len(self.groups) >= _MAX_GROUPS:
                # Bounded: once the table is full, extra namespaces are counted
                # together rather than growing the dict without limit.
                self.other_missing += 1
                return
            group = MissingGroup(namespace=namespace, kind=kind, attribution=attribution)
            self.groups[key] = group
        group.add(_sample(line))
        self._last_missing_group = key

    def _continuation(self, line: str) -> None:
        """A continuation line outside any fatal block: an asset warning."""
        group = self.groups.get(self._last_missing_group or "")
        if group is not None and len(group.samples) < _SAMPLE_LIMIT:
            group.samples.append(_sample(line)[:200])

    def _store(self, message: str, source: str, thread: str, *, chain: list[str] | None = None) -> None:
        key = (message[:300], source, thread)
        signature = self.signatures.get(key)
        if signature is None:
            if len(self.signatures) >= _MAX_SIGNATURES:
                return
            signature = FatalSignature(message=message[:300], source=source, thread=thread)
            self.signatures[key] = signature
        signature.count += 1
        if chain:
            signature.chain = list(dict.fromkeys([*signature.chain, *chain]))[:MAX_CHAIN]

    # ---- reporting ------------------------------------------------------
    def summary(self) -> dict[str, Any]:
        """Machine-readable view. Counts are exact; samples are bounded.

        A fatal block that is still open is closed first. The engine writes a
        block as consecutive lines, so a caller can only land in the middle of
        one if it asks between two reads; closing there records the banner and
        the later lines are recorded separately, so nothing is hidden either
        way.
        """
        if self._block:
            self._finalise_block()
        total = sum(group.count for group in self.groups.values()) + self.other_missing

        signatures = sorted(self.signatures.values(), key=lambda item: (-item.count, item.message))
        return {
            "missing_package_events": total,
            "missing_package_mapped": total - self.other_missing,
            "missing_package_unmapped": self.other_missing or None,
            "namespaces": [group.as_dict() for group in self.groups.values()],
            "shared_namespaces": sorted(
                group.namespace for group in self.groups.values() if group.kind == "shared"
            ),
            "fatal_events": self.fatal_count or None,
            "warning_signatures": self.warning_signatures or None,
            "fatal_signatures": [item.as_dict() for item in signatures],
            "thread_crashes": dict(self.thread_crashes) or None,
            "last_fatal": self.last_fatal,
            "last_fatal_at": self.last_fatal_at,
            "lines": self.lines or None,
            "mod_mapping": "unknown",
            "attribution_note": (
                "a namespace is derived from the asset path in the log; it is not a "
                "Workshop id, and a shared namespace is not owned by one item"
            ),
        }

    def report(self, *, force: bool = False, reason: str = "") -> bool:
        """Print one bounded summary when it changed. Returns True if printed."""
        if self._block:
            self._finalise_block()
        total = sum(group.count for group in self.groups.values()) + self.other_missing
        signature = (total, self.fatal_count)
        if not force:
            if total == 0 and self.fatal_count == 0:
                return False
            if signature == self._reported_signature:
                return False
            # The first summary is printed as soon as it exists; after that the
            # interval applies, so a storm of new paths cannot flood the log.
            if (
                self._reported_signature is not None
                and self.clock() - self._last_report_at < self.report_interval
            ):
                return False
        self._reported_signature = signature
        self._last_report_at = self.clock()
        if total == 0 and self.fatal_count == 0:
            if force:
                self.log.info(
                    "game log clean",
                    lines=self.lines,
                    detail="no missing-package events and no fatal markers",
                )
            return False
        if total:
            detail = ", ".join(
                f"/Game/{'ModsShared' if group.kind == 'shared' else 'Mods'}/{group.namespace}/ x{group.count}"
                for group in self.groups.values()
            )
            if self.other_missing:
                detail = f"{detail}, unmapped x{self.other_missing}" if detail else f"unmapped x{self.other_missing}"
            sample = next(
                (group.samples[0] for group in self.groups.values() if group.samples),
                None,
            )
            self.log.warn(
                "game log: missing asset references (not fatal on their own)",
                events=total,
                namespaces=len(self.groups),
                groups=detail[:600],
                sample=sample or "",
                fatal=self.fatal_count,
                reason=reason,
                hint=(
                    "a missing cooked asset can come from a mod built for a different "
                    "server build or one that omits server-only assets; presence in the "
                    "modlist does not prove asset compatibility"
                ),
            )
        if self.fatal_count:
            first = max(self.signatures.values(), key=lambda item: item.count) if self.signatures else None
            self.log.error(
                "game log: fatal marker observed",
                count=self.fatal_count,
                signature=first.message if first else (self.last_fatal or ""),
                source=first.source if first else "",
                thread=first.thread if first else "",
                chain=" <- ".join(first.chain) if first and first.chain else "",
            )
        return True

    def reset(self) -> None:
        """Start a new game process with a clean slate (history is in the log)."""
        self.groups.clear()
        self.other_missing = 0
        self.fatal_count = 0
        self.warning_signatures = 0
        self.signatures.clear()
        self.last_fatal = None
        self.last_fatal_at = None
        self.thread_crashes.clear()
        self.lines = 0
        self._block = []
        self._last_missing_group = None
        self._reported_signature = None


def _superstruct_message(line: str) -> str:
    detail = _SUPERSTRUCT_RE.search(line)
    if detail is None:
        return ""
    return f"Could not find SuperStruct {detail.group('missing')} to create {detail.group('wanted')}"


def _message_of(line: str) -> str:
    """The sentence of a log line, with the engine's ``Category: Level:`` gone."""
    text = re.sub(r"^(?:\[[^\]]*\])+\s*", "", line)
    text = re.sub(r"^Log[A-Za-z]+:\s*", "", text)
    text = re.sub(r"^(?:Display|Warning|Error|Verbose):\s*", "", text)
    return _sample(text)


def _block_position(block: list[str], fallback: str) -> tuple[str, str]:
    """``(file:line, thread)`` of a fatal block, preferring real positions."""
    source = ""
    for line in block:
        found = _SOURCE_RE.search(line)
        if found and found.group("file") != "Unknown":
            source = f"{found.group('file')}:{found.group('line')}"
            break
    if not source:
        for line in block:
            found = _SOURCE_RE.search(line)
            if found:
                source = f"{found.group('file')}:{found.group('line')}"
                break
    thread = ""
    for line in block:
        found = _THREAD_RE.search(line)
        if found:
            thread = found.group("thread") or found.group("bare") or ""
            if thread:
                break
    return source or fallback, thread


def summarise(lines: Iterable[str], *, log: Logger | None = None) -> dict[str, Any]:
    """Classify a complete log (a crash fixture, or the tail of a report)."""
    classifier = GameLogClassifier(log or _null_logger())
    for line in lines:
        classifier.feed(line)
    return classifier.summary()


def _null_logger() -> Logger:
    """A logger that discards output, for pure classification of a fixture."""
    return Logger(stream=io.StringIO(), level="error")
