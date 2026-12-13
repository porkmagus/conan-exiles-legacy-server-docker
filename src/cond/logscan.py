"""Bounded classification of the game's own log stream.

Missing packages are counted by the namespace of the missing asset or its
requester. The engine can emit these warnings during a successful start.
Structured evidence records the missing package and its observed dependents.
A fatal block records the crash message, source, dependency chain and explicit
thread evidence separately. Namespace paths cannot establish Workshop IDs.
"""

from __future__ import annotations

import io
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from threading import Lock
from typing import Any

from .log import Logger

_LOG_PREFIX_RE = re.compile(
    r"^(?:\[\d{4}\.\d{2}\.\d{2}-[^\]]+\]\s*)?(?:\[\s*\d+\]\s*)?"
    r"(?:(?P<category>Log[A-Za-z0-9_]+):\s*)?"
    r"(?:(?P<level>Error|Warning|Display|Verbose|VeryVerbose):\s*)?"
)
_MISSING_PACKAGE_RE = re.compile(r"^(?:Couldn't|Could not|Failed to) find file for package\b\s*")
_MOD_PATH_RE = re.compile(r"/Game/(ModsShared|Mods)/([A-Za-z0-9_.-]{1,64})/")
_DEPENDENCY_RE = re.compile(r"^(Missing dependency|Dependent package|Dependent linker)\b[:\s]*", re.IGNORECASE)
_DUMP_RE = re.compile(r"^\*+DumpDependencies\b", re.IGNORECASE)
_DUMP_ENTRY_RE = re.compile(r"^(?:(?:Export\s+\d+|Dep\s+\S+\s+(?:Import|Export)\s+\d+)\b|Missing Dependency,)", re.IGNORECASE)
_DEPENDENT_LIST_RE = re.compile(r"^Found (\d{1,7}) dependent packages?\b", re.IGNORECASE)
_DEPENDENCY_CATEGORIES = frozenset(("LogStreaming", "LogLinker", "LogAsyncLoading", None))
_REQUESTED_BY_RE = re.compile(r"\srequested by\b:?\s*", re.IGNORECASE)
_DEPENDENT_FIELD_RE = re.compile(r"^(?:Dependent packages?|Dependent linkers?|requested by)\b[:\s]*", re.IGNORECASE)
_PACKAGE_REFERENCE_RE = re.compile(
    r"(?:(?:[A-Za-z_][A-Za-z0-9_]*)?['\"])?"
    r"(?:(?P<path>/[\w.+-]+(?:/[\w.+-]+)+(?::[\w.+-]+)?)|<unknown>|\b(?:unknown|none)\b)"
    r"['\"]?",
    re.IGNORECASE,
)
_PACKAGE_SEPARATOR_RE = re.compile(r"\s*(?:[,;]\s*(?:and\b)?|\band\b)\s*", re.IGNORECASE)
_CRITICAL_RE = re.compile(r"^(?:===\s*)?Critical error\b", re.IGNORECASE)
_FATAL_HEADER_RE = re.compile(r"^(?:Fatal error|LowLevelFatalError)\b:?\s*|^Fatal:\s*", re.IGNORECASE)
_FATAL_DETAIL_RE = re.compile(r"^(?:Assertion failed|Unhandled Exception|SIGSEGV)\b", re.IGNORECASE)
_SOURCE_RE = re.compile(
    r"\[File:\s*(?:[^\]\r\n]*[/\\])?(?P<file>[A-Za-z0-9_.+-]{1,128}\.(?:cpp|h|inl)|Unknown)\]"
    r"\s*\[Line:\s*(?P<line>\d{1,7})\]"
)
_THREAD_NAME = r"[A-Za-z_][A-Za-z0-9_-]{0,63}(?:[ \t]+[0-9]{1,8})?"
_CRASH_THREAD_RE = re.compile(
    rf"^Crash in runnable thread\s+(?P<after>{_THREAD_NAME})[.!]?\s*$"
    rf"|^(?:Runnable thread\s+(?P<before>{_THREAD_NAME})|(?P<bare>[A-Za-z_][A-Za-z0-9_]{{0,57}}Thread))\s+crashed\b",
    re.IGNORECASE,
)
_THREAD_FIELD_RE = re.compile(rf"^Thread:\s*(?P<name>{_THREAD_NAME})[.!]?\s*$", re.IGNORECASE)
_CRASH_CATEGORIES = frozenset(("LogWindows", "LogLinux", "LogMac", "LogOutputDevice"))
_SUPERSTRUCT_RE = re.compile(
    r"^Could not find SuperStruct\s+[\w./-]{1,120}\s+to create\s+[\w./-]{1,200}"
)

_MAX_GROUPS = 40
_MAX_MISSING_EVIDENCE = 40
_MAX_DEPENDENTS = 12
_MAX_PACKAGE_PATH = 200
_MAX_SIGNATURES = 20
_MAX_THREADS = 20
_SAMPLE_LIMIT = 3
MAX_LINE = 400
MAX_CHAIN = 4
_MAX_FATAL_LOOKBEHIND = 24
_MAX_DEPENDENCY_LINE = 1024


def _sample(text: str, limit: int = MAX_LINE) -> str:
    return " ".join(text[:MAX_LINE].split())[:limit]


def namespace_of(path: str) -> tuple[str, str] | None:
    """Return the first mod namespace and its kind, owner or shared."""
    match = _MOD_PATH_RE.search(path)
    return _namespace(match) if match else None


def _namespace(match: re.Match[str]) -> tuple[str, str]:
    return match[2], "shared" if match[1] == "ModsShared" else "owner"


@dataclass
class MissingGroup:
    namespace: str
    kind: str
    attribution: str
    count: int = 0
    samples: list[str] = field(default_factory=list)

    def add_sample(self, sample: str) -> None:
        if len(self.samples) < _SAMPLE_LIMIT and sample not in self.samples:
            self.samples.append(sample)

    def as_dict(self) -> dict[str, Any]:
        return {
            "namespace": self.namespace,
            "kind": self.kind,
            "attribution": self.attribution,
            "count": self.count,
            "samples": list(self.samples),
        }


def _package_path(match: re.Match[str] | None) -> str | None:
    if match:
        start, end = match.span("path")
        if start >= 0 and end - start <= _MAX_PACKAGE_PATH:
            return match["path"].rstrip(".")
    return None


def _package_reference(path: str | None) -> dict[str, str | None]:
    match = _MOD_PATH_RE.match(path or "")
    namespace, kind = _namespace(match) if match else (None, "unknown")
    return {"path": path, "namespace": namespace, "kind": "mod" if kind == "owner" else kind}


@dataclass
class _MissingEvidence:
    package: str | None
    count: int = 0
    dependents: list[str | None] = field(default_factory=list)
    dependents_truncated: bool = False

    def observe_dependents(self, text: str, start: int) -> None:
        while not self.dependents_truncated:
            match = _PACKAGE_REFERENCE_RE.match(text, start)
            path = _package_path(match)
            if path not in self.dependents:
                if len(self.dependents) == _MAX_DEPENDENTS:
                    self.dependents_truncated = True
                    return
                self.dependents.append(path)
            separator = _PACKAGE_SEPARATOR_RE.match(text, match.end()) if match else None
            if not separator:
                return
            start = separator.end()

    def as_dict(self) -> dict[str, Any]:
        return {
            "missing_package": _package_reference(self.package),
            "dependents": [_package_reference(path) for path in self.dependents],
            "count": self.count,
            "dependents_truncated": self.dependents_truncated,
        }


@dataclass
class FatalSignature:
    message: str
    source: str
    thread: str
    chain: list[str]
    count: int = 1

    @property
    def key(self) -> tuple[str, str, str]:
        return self.message, self.source, self.thread

    def as_dict(self) -> dict[str, Any]:
        return {
            "message": self.message,
            "source": self.source or None,
            "thread": self.thread or None,
            "dependency_chain": list(self.chain),
            "count": self.count,
        }


@dataclass
class _FatalBlock:
    banner: str
    at: float
    has_critical: bool = False
    has_header: bool = False
    message: str = ""
    source: str = ""
    thread: str = ""
    thread_conflict: bool = False
    chain: list[str] = field(default_factory=list)

    def signature(self) -> FatalSignature:
        return FatalSignature(self.message or self.banner, self.source,
                              "" if self.thread_conflict else self.thread, self.chain)

    def add_message(self, text: str) -> None:
        source = _SOURCE_RE.search(text)
        if source:
            if not self.source and source["file"] != "Unknown":
                self.source = f"{source['file']}:{source['line']}"
            text = (text[:source.start()] + text[source.end():]).strip()
        if text and not self.message:
            self.message = _sample(text, 300)


def _record_signature(
    signatures: dict[tuple[str, str, str], FatalSignature], event: FatalSignature,
) -> None:
    previous = signatures.get(event.key)
    if previous:
        chain = list(dict.fromkeys([*previous.chain, *event.chain]))[:MAX_CHAIN]
        signatures[event.key] = replace(previous, chain=chain, count=previous.count + 1)
    elif len(signatures) < _MAX_SIGNATURES:
        signatures[event.key] = event


def _record_thread(threads: dict[str, int], thread: str) -> None:
    if thread and (thread in threads or len(threads) < _MAX_THREADS):
        threads[thread] = threads.get(thread, 0) + 1


class GameLogClassifier:
    """Classify game output from the pump and expose snapshots to the daemon."""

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
        self._lock = Lock()
        self.reset()

    def feed(self, line: str) -> None:
        """Classify one line as delivered by the game log pump."""
        with self._lock:
            self._feed(line)

    def _feed(self, line: str) -> None:
        if line:
            self.lines += 1
        prefix = _LOG_PREFIX_RE.match(line)
        assert prefix is not None
        body = line[prefix.end():].strip()
        category = prefix["category"]
        if category in ("LogInit", "LogExit", "LogLoad") and self._block is None:
            self._pending_chain.clear()
        if _DUMP_RE.match(body):
            if self._block and self._block.has_header:
                self._finalise_block()
            self._pending_chain.clear()
            self._pending_chain_at = self.lines
            return
        if _DUMP_ENTRY_RE.match(body):
            if self._block is not None:
                self._add_dependency(self._block.chain, body)
            elif self.lines - self._pending_chain_at <= _MAX_FATAL_LOOKBEHIND:
                self._add_dependency(self._pending_chain, body)
            return
        header = _FATAL_HEADER_RE.match(body)
        detail = _FATAL_DETAIL_RE.match(body)
        if _CRITICAL_RE.match(body):
            block = self._block
            if block is None or block.has_critical or block.has_header:
                block = self._start_fatal(body)
            block.has_critical = True
            return
        if header:
            block = self._block
            if block is None or block.has_header:
                block = self._start_fatal(body[:header.end()])
            block.has_header = True
            block.add_message(body[header.end():])
            return
        if detail:
            block = self._block
            if block is None or block.message:
                block = self._start_fatal(body[:detail.end()])
                block.has_header = True
            block.add_message(body)
            return
        crash_thread = _CRASH_THREAD_RE.match(body)
        if crash_thread:
            block = self._block or self._start_fatal(body)
            name = _sample(crash_thread["before"] or crash_thread["after"] or crash_thread["bare"], 64)
            if block.thread and block.thread != name:
                block.thread_conflict = True
            block.thread = name
            return
        missing = _MISSING_PACKAGE_RE.match(body)
        crash_output = category in _CRASH_CATEGORIES and prefix["level"] == "Error"
        if self._block:
            if not (missing and not crash_output) and self._continue_fatal(body, category, crash_output):
                return
            self._finalise_block()
        if missing:
            self._missing(body[missing.end():], line)
        elif _SUPERSTRUCT_RE.match(body):
            self.warning_signatures += 1
            self._clear_missing()
        elif not self._continue_missing(body, category):
            self._clear_missing()

    def _start_fatal(self, banner: str) -> _FatalBlock:
        self._finalise_block()
        self._clear_missing()
        self._block = _FatalBlock(_sample(banner.rstrip(": "), 300), self.wall())
        if self.lines - self._pending_chain_at <= _MAX_FATAL_LOOKBEHIND:
            self._block.chain.extend(self._pending_chain)
        self._pending_chain.clear()
        return self._block

    @staticmethod
    def _add_dependency(chain: list[str], body: str) -> None:
        sample = " ".join(body[:_MAX_DEPENDENCY_LINE].split())
        if len(chain) < MAX_CHAIN and sample not in chain:
            chain.append(sample)

    def _continue_fatal(self, body: str, category: str | None, crash_output: bool) -> bool:
        block = self._block
        assert block is not None
        if not body or body.startswith("[Callstack]") or category == "LogExit":
            return True
        thread = _THREAD_FIELD_RE.match(body)
        if thread:
            if not block.thread:
                block.thread = _sample(thread["name"], 64)
            return True
        if _DEPENDENCY_RE.match(body):
            self._add_dependency(block.chain, body)
            return True
        if _SUPERSTRUCT_RE.match(body):
            block.message = _sample(body, 300)
            return True
        if crash_output or (category is None and not block.message) or _SOURCE_RE.match(body):
            block.add_message(body)
            return True
        return False

    def _finalise_block(self) -> None:
        block, self._block = self._block, None
        if block:
            signature = block.signature()
            self.fatal_count += 1
            self.last_fatal = _fatal_text(signature)
            self.last_fatal_at = block.at
            _record_thread(self.thread_crashes, signature.thread)
            _record_signature(self.signatures, signature)

    def _missing(self, text: str, line: str) -> None:
        self._clear_missing()
        self._start_missing_evidence(text)
        sample = _sample(line, 200)
        path, _, requester = text.partition(" requested by ")
        owner = _MOD_PATH_RE.match(path.lstrip("\"'"))
        dependent = _MOD_PATH_RE.match(requester.lstrip("\"' "))
        if owner or dependent:
            match = owner or dependent
            assert match is not None
            self._last_missing_group = self._group_missing(match, "owner" if owner else "dependent", sample)
            if self._last_missing_group is not None:
                return
        else:
            self._last_missing_sample = sample
        self.other_missing += 1

    def _group_missing(self, match: re.Match[str], attribution: str, sample: str) -> MissingGroup | None:
        namespace, kind = _namespace(match)
        key = f"{kind}:{namespace}"
        group = self.groups.get(key)
        if group is None:
            if len(self.groups) >= _MAX_GROUPS:
                return None
            group = self.groups[key] = MissingGroup(namespace, kind, attribution)
        group.count += 1
        group.add_sample(sample)
        return group

    def _continue_missing(self, body: str, category: str | None) -> bool:
        grouped = self._continue_missing_group(body, category)
        if self._active_missing_evidence is None:
            return grouped
        if not self._continue_missing_evidence(body, category):
            self._active_missing_evidence = None
            return grouped
        if not grouped:
            self._clear_missing_group()
        return True

    def _continue_missing_group(self, body: str, category: str | None) -> bool:
        if not (self._last_missing_sample or self._last_missing_group):
            return False
        if category not in _DEPENDENCY_CATEGORIES:
            return False
        dependent_list = _DEPENDENT_LIST_RE.match(body)
        if dependent_list:
            self._remaining_dependents = int(dependent_list[1])
            return True
        dependency = _DEPENDENCY_RE.match(body)
        if dependency:
            path = body[dependency.end():] if dependency[1].lower().startswith("dependent") else ""
        elif self._remaining_dependents and body.startswith(("/Game/", "/Engine/", "/Script/")):
            path = body
            self._remaining_dependents -= 1
        else:
            return False
        match = _MOD_PATH_RE.match(path.lstrip("\"'"))
        group = self._last_missing_group
        if self._last_missing_sample and match:
            group = self._group_missing(match, "dependent", self._last_missing_sample)
            if group is not None:
                self.other_missing -= 1
                self._last_missing_group = group
            self._last_missing_sample = ""
        if group is not None:
            group.add_sample(_sample(body, 200))
        return True

    def _start_missing_evidence(self, text: str) -> None:
        match = _PACKAGE_REFERENCE_RE.match(text)
        path = _package_path(match)
        # A headline with no identifiable path is a separate observation.
        key = path if path is not None else len(self._missing_evidence)
        evidence = self._missing_evidence.get(key)
        if evidence is None:
            if len(self._missing_evidence) == _MAX_MISSING_EVIDENCE:
                self._missing_evidence_dropped_events += 1
                return
            evidence = self._missing_evidence[key] = _MissingEvidence(path)
        evidence.count += 1
        self._active_missing_evidence = evidence
        requester = _REQUESTED_BY_RE.search(text, match.end() if match else 0)
        if requester:
            evidence.observe_dependents(text, requester.end())

    def _continue_missing_evidence(self, body: str, category: str | None) -> bool:
        if category not in _DEPENDENCY_CATEGORIES:
            return False
        evidence = self._active_missing_evidence
        assert evidence is not None
        dependent_list = _DEPENDENT_LIST_RE.match(body)
        if dependent_list:
            self._evidence_dependents_left = int(dependent_list[1])
            return True
        dependent = _DEPENDENT_FIELD_RE.match(body)
        if dependent:
            evidence.observe_dependents(body, dependent.end())
            return True
        if self._evidence_dependents_left and _PACKAGE_REFERENCE_RE.match(body):
            self._evidence_dependents_left -= 1
            evidence.observe_dependents(body, 0)
            return True
        return _DEPENDENCY_RE.match(body) is not None

    def _clear_missing_group(self) -> None:
        self._last_missing_group: MissingGroup | None = None
        self._last_missing_sample = ""
        self._remaining_dependents = 0

    def _clear_missing(self) -> None:
        self._clear_missing_group()
        self._active_missing_evidence: _MissingEvidence | None = None
        self._evidence_dependents_left = 0
        # reset() zeros the line count before clearing missing-package state.
        if self.lines == 0:
            self._missing_evidence: dict[str | int, _MissingEvidence] = {}
            self._missing_evidence_dropped_events = 0

    def _missing_evidence_summary(self) -> dict[str, Any]:
        """Snapshot up to 40 records and 12 distinct dependents per record.

        Paths over 200 characters are unknown. The dropped-event count covers
        warnings outside the retained records.
        """
        return {
            "missing_package_evidence": [item.as_dict() for item in self._missing_evidence.values()],
            "missing_package_evidence_dropped_events": self._missing_evidence_dropped_events,
        }

    def flush(self) -> None:
        """Finish classification after the game output stream has been drained."""
        with self._lock:
            self._finalise_block()
            self._clear_missing()

    def summary(self) -> dict[str, Any]:
        """Return a snapshot including any fatal block still being read."""
        with self._lock:
            return {**self._summary(include_pending=True), **self._missing_evidence_summary()}

    def _summary(self, *, include_pending: bool) -> dict[str, Any]:
        mapped = sum(group.count for group in self.groups.values())
        signatures = self.signatures.copy()
        threads = self.thread_crashes.copy()
        fatal_count, last_fatal, last_fatal_at = self.fatal_count, self.last_fatal, self.last_fatal_at
        if include_pending and self._block:
            event = self._block.signature()
            _record_signature(signatures, event)
            _record_thread(threads, event.thread)
            fatal_count += 1
            last_fatal, last_fatal_at = _fatal_text(event), self._block.at

        return {
            "missing_package_events": mapped + self.other_missing,
            "missing_package_mapped": mapped,
            "missing_package_unmapped": self.other_missing or None,
            "namespaces": [group.as_dict() for group in self.groups.values()],
            "shared_namespaces": sorted(group.namespace for group in self.groups.values() if group.kind == "shared"),
            "fatal_events": fatal_count or None,
            "warning_signatures": self.warning_signatures or None,
            "fatal_signatures": [
                item.as_dict() for item in sorted(signatures.values(), key=lambda item: (-item.count, item.message))
            ],
            "thread_crashes": threads or None,
            "last_fatal": last_fatal,
            "last_fatal_at": last_fatal_at,
            "lines": self.lines or None,
            "mod_mapping": "unknown",
            "attribution_note": (
                "a namespace is derived from the asset path in the log; it is not a "
                "Workshop id, and a shared namespace is not owned by one item"
            ),
        }

    def report(self, *, force: bool = False, reason: str = "") -> bool:
        """Log a rate-limited summary. Forced reports include the current block."""
        with self._lock:
            total = sum(group.count for group in self.groups.values()) + self.other_missing
            counts = (total, self.other_missing, self.fatal_count)
            now = self.clock()
            if not force:
                if (total == 0 and self.fatal_count == 0) or counts == self._reported_signature:
                    return False
                if self._reported_signature is not None and now - self._last_report_at < self.report_interval:
                    return False
            summary = self._summary(include_pending=force)
            if not (force and self._block):
                self._reported_signature = counts
                self._last_report_at = now

        fatal_count = summary["fatal_events"]
        if not (total or fatal_count):
            self.log.info(
                "game log clean",
                lines=summary["lines"] or 0,
                detail="no missing-package events and no fatal markers",
            )
            return False
        if total:
            groups = summary["namespaces"]
            details = [
                f"/Game/{'ModsShared' if group['kind'] == 'shared' else 'Mods'}/{group['namespace']}/ x{group['count']}"
                for group in groups
            ]
            if summary["missing_package_unmapped"]:
                details.append(f"unmapped x{summary['missing_package_unmapped']}")
            sample = next((group["samples"][0] for group in groups if group["samples"]), "")
            self.log.warn(
                "game log: missing asset references (not fatal on their own)",
                events=total,
                namespaces=len(groups),
                groups=", ".join(details)[:600],
                sample=sample,
                fatal=fatal_count or 0,
                reason=reason,
                hint=(
                    "a missing cooked asset can come from a mod built for a different "
                    "server build or one that omits server-only assets; presence in the "
                    "modlist does not prove asset compatibility"
                ),
            )
        if fatal_count:
            first = next(iter(summary["fatal_signatures"]), None)
            self.log.error(
                "game log: fatal marker observed",
                count=fatal_count,
                signature=first["message"] if first else summary["last_fatal"],
                source=(first["source"] or "") if first else "",
                thread=(first["thread"] or "") if first else "",
                chain=" <- ".join(first["dependency_chain"]) if first else "",
            )
        return True

    def reset(self) -> None:
        """Start a new game process with a clean slate."""
        with self._lock:
            self.groups: dict[str, MissingGroup] = {}
            self.other_missing = 0
            self.fatal_count = 0
            self.warning_signatures = 0
            self.signatures: dict[tuple[str, str, str], FatalSignature] = {}
            self.last_fatal: str | None = None
            self.last_fatal_at: float | None = None
            self.thread_crashes: dict[str, int] = {}
            self.lines = 0
            self._pending_chain: list[str] = []
            self._pending_chain_at = -_MAX_FATAL_LOOKBEHIND - 1
            self._block: _FatalBlock | None = None
            self._clear_missing()
            self._last_report_at = 0.0
            self._reported_signature: tuple[int, int, int] | None = None


def _fatal_text(signature: FatalSignature) -> str:
    return f"{signature.message} [{signature.source or 'no source'}]"


def summarise(lines: Iterable[str], *, log: Logger | None = None) -> dict[str, Any]:
    """Classify a complete log, such as a fixture or a crash report tail."""
    classifier = GameLogClassifier(log or Logger(stream=io.StringIO(), level="error"))
    for line in lines:
        classifier.feed(line)
    classifier.flush()
    return classifier.summary()
