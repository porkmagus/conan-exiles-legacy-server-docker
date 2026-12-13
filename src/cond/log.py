"""Timestamped, secret-aware logging.

The container is its own log sink: everything goes to stderr so ``docker logs``
and Portainer show one ordered stream. Lines produced by the game are passed
through unchanged (the engine already timestamps them); runtime lines carry an
ISO-8601 local timestamp, a level, and the message.

Secrets never reach the log: values are only printed for keys the caller marks
as safe, and :func:`redact` is used for anything that might carry a password.

An optional bounded file sink exists for one reason: ``conand diagnostics
export --include-logs`` needs something to read. It rotates at a fixed size,
never blocks the caller on a failed write and is disabled unless ``LOG_FILE`` is
set.
"""

from __future__ import annotations

import contextlib
import os
import queue
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

LEVELS = {"debug": 10, "info": 20, "warn": 30, "warning": 30, "error": 40}
MAX_LOG_BYTES = 5 * 1024 * 1024
MAX_PENDING_LINES = 512
MAX_SINK_LINE = 8192

_SECRET_HINTS = ("password", "secret", "token")


def looks_secret(name: str) -> bool:
    lowered = name.lower()
    if "public" in lowered:
        return False
    return any(hint in lowered for hint in _SECRET_HINTS)


def redact(value: Any) -> str:
    text = "" if value is None else str(value)
    if not text:
        return "<empty>"
    return "***" if len(text) <= 8 else f"***{text[-2:]}"


class _RotatingFile:
    """Append-only, size-bounded sink. One previous file is kept."""

    def __init__(self, path: Path, max_bytes: int) -> None:
        self.path = path
        self.max_bytes = max(1024, max_bytes)
        self._broken = False
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > self.max_bytes:
            self._rotate()

    def _rotate(self) -> None:
        backup = self.path.with_name(self.path.name + ".1")
        with contextlib.suppress(OSError):
            os.replace(self.path, backup)

    def write(self, line: str) -> None:
        if self._broken:
            return
        payload = line if line.endswith("\n") else line + "\n"
        try:
            created = not self.path.exists()
            size = self.path.stat().st_size if not created else 0
            if size + len(payload.encode("utf-8")) > self.max_bytes:
                self._rotate()
                created = True
            descriptor = os.open(
                self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                handle.write(payload)
        except OSError:
            self._broken = True


class Logger:
    """Minimal thread-safe logger with an injectable stream and optional file."""

    def __init__(
        self,
        level: str = "info",
        stream: TextIO | None = None,
        name: str = "conand",
        *,
        file_path: str | Path | None = None,
        max_file_bytes: int = MAX_LOG_BYTES,
        background: bool = False,
    ) -> None:
        self.level = LEVELS.get(level.lower(), 20)
        self.stream = stream if stream is not None else sys.stderr
        self.name = name
        self._lock = threading.Lock()
        self._stream_failed = False
        self._stream_fd: int | None = None
        if background and stream is None:
            with contextlib.suppress(OSError, ValueError):
                self._stream_fd = self.stream.fileno()
        self._file: _RotatingFile | None = None
        self._pending: queue.Queue[str | None] | None = None
        self._writer: threading.Thread | None = None
        self._dropped = 0
        self._truncated = 0
        if background:
            self._pending = queue.Queue(MAX_PENDING_LINES)
            self._writer = threading.Thread(
                target=self._run_sink, args=(file_path, max_file_bytes), name="log-sink", daemon=True,
            )
            self._writer.start()
        else:
            self._open_file(file_path, max_file_bytes)

    def _open_file(self, file_path: str | Path | None, max_file_bytes: int) -> None:
        if file_path:
            try:
                self._file = _RotatingFile(Path(file_path).expanduser(), max_file_bytes)
            except OSError as error:  # pragma: no cover - unwritable path
                self._write_sink(f"conand: cannot open LOG_FILE ({error.strerror}); continuing without it")

    # ---- helpers -------------------------------------------------------
    @staticmethod
    def _stamp() -> str:
        return datetime.now().astimezone().isoformat(timespec="seconds")

    def _emit(self, level: str, message: str, **fields: Any) -> None:
        if LEVELS[level] < self.level:
            return
        suffix = ""
        if fields:
            parts = []
            for key, value in fields.items():
                if looks_secret(key):
                    value = redact(value)
                parts.append(f"{key}={value}")
            suffix = " " + " ".join(parts)
        line = f"{self._stamp()} {level.upper():<5} {message}{suffix}"
        self._write(line)

    def _write(self, line: str, *, child: bool = False) -> None:
        if self._pending is None:
            self._write_sink(line)
            return
        if len(line) > MAX_SINK_LINE:
            line = line[:MAX_SINK_LINE] + " [log line truncated]"
            self._truncated += 1
        # Leave room for lifecycle summaries while a noisy game fills the queue.
        if child and self._pending.qsize() >= MAX_PENDING_LINES - 64:
            self._dropped += 1
            return
        try:
            self._pending.put_nowait(line)
        except queue.Full:
            self._dropped += 1

    def _run_sink(self, file_path: str | Path | None, max_file_bytes: int) -> None:
        self._open_file(file_path, max_file_bytes)
        assert self._pending is not None
        reported = 0
        while (line := self._pending.get()) is not None:
            self._write_sink(line)
            dropped = self._dropped
            if dropped > reported:
                self._write_sink(f"conand: log sink backlog dropped {dropped - reported} line(s)")
                reported = dropped

    def sink_status(self) -> dict[str, int | bool]:
        return {
            "dropped_lines": self._dropped,
            "truncated_lines": self._truncated,
            "stream_failed": self._stream_failed,
            "file_failed": bool(self._file is not None and self._file._broken),
        }

    def close(self) -> None:
        if self._writer is None or self._pending is None:
            return
        try:
            self._pending.put(None, timeout=0.1)
        except queue.Full:
            return
        self._writer.join(timeout=0.4)

    def _write_sink(self, line: str) -> None:
        with self._lock:
            if not self._stream_failed:
                try:
                    payload = line if line.endswith("\n") else line + "\n"
                    if self._stream_fd is None:
                        self.stream.write(payload)
                        self.stream.flush()
                    else:
                        # A blocked Docker pipe must not hold Python's stdio
                        # buffer lock when the interpreter shuts down.
                        remaining = memoryview(payload.encode("utf-8", errors="replace"))
                        while remaining:
                            remaining = remaining[os.write(self._stream_fd, remaining):]
                except (OSError, ValueError):
                    self._stream_failed = True
            if self._file is not None:
                self._file.write(line)

    # ---- public API ----------------------------------------------------
    def debug(self, message: str, **fields: Any) -> None:
        self._emit("debug", message, **fields)

    def info(self, message: str, **fields: Any) -> None:
        self._emit("info", message, **fields)

    def warn(self, message: str, **fields: Any) -> None:
        self._emit("warn", message, **fields)

    warning = warn

    def error(self, message: str, **fields: Any) -> None:
        self._emit("error", message, **fields)

    def child(self, source: str, line: str) -> None:
        """Queue child output after it has been recorded by the classifier."""
        self._write(line, child=True)
