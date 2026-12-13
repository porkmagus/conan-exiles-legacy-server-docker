"""Live, bounded startup progress for humans watching a container log.

The container log is the only UI most operators have. Before this module the
runtime printed one line when a stage started and nothing until it ended, so a
four-minute SteamCMD transfer, a 49-item Workshop batch or a slow world load was
indistinguishable from a hang. This module owns the formatting and the
throttling so every caller emits the same shapes.

Rules it enforces:

* **Nothing is invented.** Byte counts, percentages and ETAs are only printed
  when SteamCMD printed authoritative counters; otherwise the line says
  ``batch running`` or omits the field. Unknown is ``None``, never zero.
* **Bounded output.** One line per stage, one line per Workshop item, one
  heartbeat per idle window, and progress percentages are rate limited so an
  output flood cannot turn into a log flood.
* **Cheap.** Every method is a handful of comparisons; ``tick()`` is safe to
  call from the SteamCMD read loop and from the supervision loop.
* **Machine readable too.** :meth:`StartupProgress.snapshot` returns the
  additive ``startup`` block that ends up in the runtime state file, so
  ``conand status --json`` can report the same facts without parsing text.

Stage names are declared by the caller in the order it actually runs them; this
module never decides that a stage verified something.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .log import Logger

# A silent SteamCMD or a slow world load is normal. Twelve seconds is short
# enough to look alive in Portainer and long enough not to bury a real line.
HEARTBEAT_SECONDS = 12.0
# Progress percentages are emitted at most once per this interval...
PROGRESS_INTERVAL = 15.0
# ...or immediately when the transfer crosses a new 10% boundary.
PROGRESS_BUCKET = 10
MAX_LABEL = 120
MAX_DETAIL = 160


def format_duration(seconds: float | None) -> str:
    """``01:32`` style elapsed time. Unknown prints as ``--:--``."""
    if seconds is None:
        return "--:--"
    total = max(0, int(seconds))
    if total >= 3600:
        return f"{total // 3600}:{total % 3600 // 60:02d}:{total % 60:02d}"
    return f"{total // 60:02d}:{total % 60:02d}"


def sanitize(text: object, limit: int = MAX_DETAIL) -> str:
    """One line, printable, bounded.

    SteamCMD and the engine emit CR, ANSI escapes, NUL padding and (under Wine)
    stray bytes. A log line must never contain a raw terminal control sequence
    and must never be unbounded.
    """
    if text is None:
        return ""
    raw = text if isinstance(text, str) else str(text)
    cleaned = "".join(
        ch if ch.isprintable() and ch not in "\r\n\t" else " "
        for ch in raw
    )
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        return cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def _human_bytes(value: int | float | None) -> str:
    if value is None:
        return "?"
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(amount) < 1024 or unit == "TiB":
            return f"{amount:.1f}{unit}" if unit != "B" else f"{int(amount)}B"
        amount /= 1024
    return f"{amount:.1f}TiB"  # pragma: no cover - unreachable


@dataclass(frozen=True)
class SteamEvent:
    """One parsed SteamCMD observation.

    ``kind`` is one of ``app-progress`` (transfer counters), ``app-done``
    (installation finished), ``item-start``, ``item-done``, ``item-error``,
    ``batch`` (a batch invocation started) or ``message`` (a sanitized line
    worth repeating verbatim).
    """

    kind: str
    percent: float | None = None
    bytes_done: int | None = None
    bytes_total: int | None = None
    item_id: int | None = None
    detail: str = ""


@dataclass
class StartupProgress:
    """Formatter and rate limiter for the ``[STARTUP …]`` log family."""

    log: Logger
    heartbeat_seconds: float = HEARTBEAT_SECONDS
    progress_interval: float = PROGRESS_INTERVAL
    clock: Callable[[], float] = field(default=time.monotonic)
    wall: Callable[[], float] = field(default=time.time)
    # Called after every printed line so the owner can publish the snapshot to
    # the state file; it must be cheap and must never raise through.
    on_update: Callable[[], None] | None = None

    # ---- lifecycle state ------------------------------------------------
    stage_total: int = 0
    stage_index: int = 0
    stage_name: str = ""
    started_mono: float = 0.0
    started_wall: float = 0.0
    stage_started_mono: float = 0.0
    finished: bool = False
    ready: bool = False
    error: str | None = None
    retry_at: float | None = None
    launch_attempt: int = 0
    _attempt_started: float | None = None
    # ---- last observed activity ----------------------------------------
    last_activity: str = ""
    last_activity_mono: float = 0.0
    last_emit_mono: float = 0.0
    # ---- counters -------------------------------------------------------
    items_total: int | None = None
    items_done: int = 0
    item_order: list[int] = field(default_factory=list)
    requested: int | None = None
    local_verified: int | None = None
    transfer_needed: int | None = None
    transfer_total: int | None = None
    transfer_done: int | None = None
    transfer_state: str | None = None
    activated_paks: int | None = None
    freshness: str | None = None
    active_generation: str | None = None
    resolved: int | None = None
    cached: int | None = None
    downloaded: int = 0
    failed: int = 0
    bytes_done: int | None = None
    bytes_total: int | None = None
    previous_elapsed: float | None = None
    # ---- throttles ------------------------------------------------------
    _progress_bucket: int = -1
    _progress_mono: float = 0.0
    _heartbeats: int = 0
    _batch_note: str = ""
    _finished_mono: float | None = None
    _owner: int | None = None
    _revision: int = 0
    _transfer_ids: set[int] = field(default_factory=set)
    _started_items: set[int] = field(default_factory=set)
    _item_outcomes: dict[int, str] = field(default_factory=dict)

    # ------------------------------------------------------------------
    # construction helpers
    # ------------------------------------------------------------------
    def __post_init__(self) -> None:
        now = self.clock()
        if not self.started_mono:
            self.started_mono = now
            self.started_wall = self.wall()
            self.stage_started_mono = now
            self.last_emit_mono = now

    @property
    def elapsed(self) -> float:
        now = self.clock() if self._finished_mono is None else self._finished_mono
        return max(0.0, now - self.started_mono)

    @property
    def stage_elapsed(self) -> float:
        now = self.clock() if self._finished_mono is None else self._finished_mono
        return max(0.0, now - self.stage_started_mono)

    # ------------------------------------------------------------------
    # stages
    # ------------------------------------------------------------------
    def begin(self, total: int) -> None:
        """Declare how many stages will run. Call before the first stage."""
        self.stage_total = max(0, int(total))
        self.stage_index = 0
        self.stage_name = ""
        self.started_mono = self.clock()
        self.started_wall = self.wall()
        self.stage_started_mono = self.started_mono
        self.last_emit_mono = self.started_mono
        self.last_activity = ""
        self.last_activity_mono = 0.0
        self.previous_elapsed = None
        self.finished = False
        self.ready = False
        self.error = None
        self.retry_at = None
        self._finished_mono = None
        self._owner = threading.get_ident()
        self._heartbeats = 0
        self.launch_attempt = 0
        self._attempt_started = None
        self.expect_items(None)
        self._clear_transfer()

    def launch(self, *, launch_stages: int) -> None:
        """Enter the launch phase, retaining overall time through startup backoff."""
        if self.finished and self.retry_at is not None and self.stage_name == "Wine / UE4":
            self.finished = False
            self._finished_mono = None
            self.error = None
            self.retry_at = None
        elif self.finished or not self.stage_total:
            self.begin(launch_stages)
        self.launch_attempt += 1
        self._attempt_started = self.clock()
        self.stage("Wine / UE4", f"launch attempt {self.launch_attempt} | preparing display",
                   index=self.stage_total - 1)

    def stage(
        self, name: str, detail: str = "", *, index: int | None = None, ready: bool = False
    ) -> None:
        """Enter the next stage and print its line.

        The line carries how long the *previous* stage took, because that is
        the number an operator wants while waiting for the next one.
        """
        self.previous_elapsed = self.stage_elapsed if self.stage_index else None
        name = sanitize(name, MAX_LABEL)
        if index is not None:
            self.stage_index = index
        elif ready or self.stage_name != name or not self.stage_index:
            self.stage_index += 1
        if self.stage_total:
            self.stage_index = max(1, min(self.stage_index, self.stage_total))
        self.stage_name = name
        self.stage_started_mono = self.clock()
        self.last_activity = ""
        self.last_activity_mono = 0.0
        self._clear_transfer()
        if ready:
            self._end(ready=True)
        parts = [self.stage_name]
        if detail:
            parts.append(sanitize(detail))
        if self.previous_elapsed is not None:
            parts.append(f"{self.previous_elapsed:.1f}s")
        counter = (
            f"[STARTUP {self.stage_index}/{self.stage_total}]"
            if self.stage_total
            else f"[STARTUP {self.stage_index}]"
        )
        self._emit(f"{counter} " + " | ".join(parts))

    def note(self, prefix: str, text: str) -> None:
        """A one-off grouped line, e.g. ``[WORKSHOP] 49/49 resolved | …``."""
        self._emit(f"[{sanitize(prefix, 16)}] {sanitize(text, 400)}")

    def expect_items(
        self,
        total: int | None,
        *,
        requested: int | None = None,
        order: list[int] | None = None,
        cached: int | None = None,
    ) -> None:
        """Declare the size and order of a new Workshop selection."""
        self.items_total = total
        self.items_done = 0
        self.resolved = None
        self.cached = cached
        self.downloaded = 0
        self.failed = 0
        self.item_order = list(order or ())
        self.requested = requested
        self.local_verified = None
        self.transfer_needed = None
        self.transfer_total = None
        self.transfer_done = None
        self.transfer_state = None
        self.activated_paks = None
        self.freshness = None
        self.active_generation = None
        self._transfer_ids = set(self.item_order)
        self._started_items.clear()
        self._item_outcomes.clear()

    def workshop_resolution(
        self,
        *,
        requested: int,
        local_verified: int,
        transfer_needed: int | None,
        order: list[int] | None = None,
        rejected: dict[int, str] | None = None,
        freshness: str | None = None,
        source: str = "",
    ) -> None:
        """The Workshop stage line: what is proven locally and what is not.

        ``transfer_needed`` is rendered as ``?`` when the caller could not
        establish it, because "unknown" and "zero" lead an operator to very
        different decisions and must never look the same.
        """
        self.expect_items(requested, requested=requested, order=order, cached=local_verified)
        self.local_verified = local_verified
        self.items_done = local_verified
        self.transfer_needed = transfer_needed
        if transfer_needed is not None:
            self.transfer_total = transfer_needed
            self.transfer_done = 0
            self.transfer_state = "pending" if transfer_needed else "idle"
        self.freshness = freshness
        parts = [f"{requested} requested", f"{local_verified} locally verified"]
        if transfer_needed is None:
            parts.append("transfer need unknown")
        elif transfer_needed:
            parts.append(f"{transfer_needed} needs download")
        else:
            parts.append("0 needs download")
        if rejected:
            parts.append(f"{len(rejected)} local copy rejected")
        if source:
            parts.append(f"source {source}")
        self.stage("Workshop", " | ".join(parts))

    def workshop_item_resolution(self, *, mod_id: int, action: str, detail: str = "") -> None:
        """One per-item decision line, bounded and only for what actually ran."""
        suffix = f" | {sanitize(detail)}" if detail else ""
        self._emit(f"[WORKSHOP] Mod {mod_id} | {sanitize(action)}{suffix}")

    def item(self, index: int, total: int, label: str, detail: str = "") -> None:
        """One per-item line: ``[WORKSHOP 12/49] <label> | downloading``."""
        suffix = f" | {sanitize(detail)}" if detail else ""
        self.activity(f"{label} {detail}".strip())
        self._emit(f"[WORKSHOP {index}/{total}] {sanitize(label, MAX_LABEL)}{suffix}")

    def workshop_summary(
        self,
        *,
        verified: int,
        total: int,
        newly_fetched: int,
        reused: int,
        failed: int,
        generation: str | None = None,
        paks: int | None = None,
        detail: str = "",
    ) -> None:
        """Final grouped line for the Workshop stage.

        Every field is a count this run actually produced: ``verified`` items
        were hashed after staging, ``newly_fetched`` of them came from the
        network, ``reused`` were copied from verified local generations. There
        is no percentage and no ETA — neither is known here.
        """
        parts = [f"{verified}/{total} verified"]
        if newly_fetched:
            parts.append(f"{newly_fetched} newly fetched")
        if reused:
            parts.append(f"{reused} reused locally")
        parts.append(f"{failed} failed")
        if generation:
            parts.append(f"generation {generation} activated")
        if detail:
            parts.append(detail)
        self.requested = total
        self.items_total = total
        self.items_done = verified + failed
        self.resolved = verified
        self.cached = reused
        self.downloaded = newly_fetched
        self.failed = failed
        self.active_generation = generation
        self.activated_paks = paks
        if self.local_verified is None:
            self.local_verified = reused
        if self.transfer_needed is None:
            self.transfer_needed = newly_fetched + failed
        self.transfer_total = self.transfer_needed
        self.transfer_done = newly_fetched
        self.transfer_state = "complete" if self.transfer_total else "idle"
        self.last_activity = ""
        self.last_activity_mono = 0.0
        self._clear_transfer()
        self.note("WORKSHOP", " | ".join(parts))

    def activity(self, text: str) -> None:
        """Record what just happened, for the next heartbeat. Prints nothing."""
        self.last_activity = sanitize(text, MAX_DETAIL)
        self.last_activity_mono = self.clock()

    def fail(self, message: str, *, ended_at: float | None = None) -> None:
        self.error = sanitize(message, 300)
        if ended_at is not None:
            self._finished_mono = ended_at
        self.stop()

    def stop(self) -> None:
        self._end()
        self._publish()

    def retry(self, at: float) -> None:
        self.retry_at = at
        self._publish()

    def finish(self, name: str = "Ready", detail: str = "") -> None:
        if not self.ready:
            self.stage(name, detail, ready=True)

    def _end(self, *, ready: bool = False) -> None:
        if ready:
            self.error = None
        if ready or self._finished_mono is None:
            self._finished_mono = self.clock()
        self.ready = ready
        self.finished = True
        self.retry_at = None
        if self.transfer_state in ("pending", "running"):
            self.transfer_state = "interrupted"
        self.last_activity = ""
        self.last_activity_mono = 0.0
        self._clear_transfer()

    def _clear_transfer(self) -> None:
        self.bytes_done = None
        self.bytes_total = None
        self._progress_bucket = -1
        self._progress_mono = 0.0
        self._batch_note = ""
        self._revision += 1

    # ------------------------------------------------------------------
    # SteamCMD observations
    # ------------------------------------------------------------------
    def steam_scope(self) -> int | None:
        """Identify this foreground phase for a SteamCMD invocation."""
        if self.finished or (self._owner is not None and self._owner != threading.get_ident()):
            return None
        return self._revision

    def workshop_batch(self, ids: tuple[int, ...]) -> None:
        """Start a transfer batch within a selection, or declare a standalone batch."""
        if self.local_verified is None:
            self.expect_items(len(ids), requested=len(ids), order=list(ids))
        self._transfer_ids = set(ids)
        self.transfer_total = len(ids)
        self.transfer_done = 0
        self.transfer_state = "running"
        self.steam(SteamEvent("batch", detail=f"batch running | {len(ids)} item(s) requested"))

    def workshop_transfer_finished(self, *, complete: bool) -> None:
        self.transfer_state = "complete" if complete else "interrupted"
        self.last_activity = ""
        self.last_activity_mono = 0.0
        self._clear_transfer()
        outcome = "complete" if complete else "ended with errors"
        self.note("STEAM", f"transfer batch {outcome} | {self.transfer_done}/{self.transfer_total} confirmed")

    def steam(self, event: SteamEvent) -> None:
        """Apply one parsed SteamCMD event, honouring the output throttles."""
        now = self.clock()
        if event.kind == "app-progress":
            self.bytes_done = event.bytes_done
            self.bytes_total = event.bytes_total
            if event.percent is not None:
                bucket = int(event.percent // PROGRESS_BUCKET)
                advanced = bucket > self._progress_bucket
                stale = now - self._progress_mono >= self.progress_interval
                if not advanced and not stale:
                    self.activity(self._describe_app(event))
                    return
                self._progress_bucket = bucket
                self._progress_mono = now
            detail = self._describe_app(event)
            self.activity(detail)
            self._emit(f"[STEAM] {detail}")
            return
        if event.kind == "app-done":
            self.activity("steam: install complete")
            self._emit(f"[STEAM] {sanitize(event.detail) or 'install complete'}")
            return
        if event.kind == "batch":
            self._batch_note = sanitize(event.detail) or "batch running"
            self.activity(f"steam: {self._batch_note}")
            self._emit(f"[STEAM] {self._batch_note}")
            return
        if event.kind == "message":
            self.activity(f"steam: {sanitize(event.detail, 80)}")
            self._emit(f"[STEAM] {sanitize(event.detail)}")
            return
        if event.kind in ("item-start", "item-done", "item-error"):
            self._steam_item(event)

    def _steam_item(self, event: SteamEvent) -> None:
        mod_id = event.item_id
        if mod_id is None or (self._transfer_ids and mod_id not in self._transfer_ids):
            return
        previous = self._item_outcomes.get(mod_id)
        if event.kind == "item-start":
            if mod_id in self._started_items:
                return
            self._started_items.add(mod_id)
            detail = "downloading"
        else:
            if previous in (event.kind, "item-done"):
                return
            self._item_outcomes[mod_id] = event.kind
            if previous is None:
                self.items_done += 1
            if event.kind == "item-done":
                self.downloaded += 1
                if self.transfer_total is not None:
                    self.transfer_done = self.downloaded
                if previous == "item-error":
                    self.failed -= 1
                detail = "downloaded"
            else:
                self.failed += 1
                detail = sanitize(event.detail) or "failed"
        self.bytes_done = None
        self.bytes_total = None
        self._progress_bucket = -1
        label = f"Mod {mod_id}"
        if self.items_total and mod_id in self.item_order:
            self.item(self.item_order.index(mod_id) + 1, self.items_total, label, detail)
        else:
            self.activity(f"{label} {detail}")
            self._emit(f"[WORKSHOP] {label} | {detail}")

    def _describe_app(self, event: SteamEvent) -> str:
        parts: list[str] = []
        if event.percent is not None:
            parts.append(f"{event.percent:.1f}%")
        if event.bytes_done is not None and event.bytes_total:
            parts.append(f"{_human_bytes(event.bytes_done)} / {_human_bytes(event.bytes_total)}")
        elif event.bytes_done is not None:
            parts.append(_human_bytes(event.bytes_done))
        if not parts:
            return "transfer running"
        return " | ".join(parts)

    # ------------------------------------------------------------------
    # heartbeat
    # ------------------------------------------------------------------
    def tick(self, *, force: bool = False) -> bool:
        """Print a heartbeat when output has been quiet. Returns True if printed."""
        if self.finished and self.retry_at is None:
            return False
        if not self.stage_name and not force:
            return False
        now = self.clock()
        quiet_since = max(self.last_emit_mono, self.last_activity_mono)
        if not force and now - quiet_since < self.heartbeat_seconds:
            return False
        parts = [
            f"stage={self.stage_name or 'starting'}",
            f"elapsed={format_duration(self.elapsed)}",
            f"stage_elapsed={format_duration(self.stage_elapsed)}",
        ]
        if self.launch_attempt:
            parts.append(f"launch_attempt={self.launch_attempt}")
        if self.items_total is not None:
            parts.append(f"items={self.items_done}/{self.items_total}")
        if self.transfer_state == "running":
            parts.append(f"transfers={self.transfer_done}/{self.transfer_total}")
        if self.last_activity:
            parts.append(f"last_activity={sanitize(self.last_activity, 80)!r}")
        else:
            parts.append("last_activity=no output observed")
        if self.retry_at is not None:
            remaining = max(0.0, self.retry_at - self.wall())
            parts.append(f"next_retry_in={format_duration(remaining)}")
        if self.error:
            parts.append(f"error={sanitize(self.error, 60)!r}")
        self._heartbeats += 1
        parts.append(f"heartbeat={self._heartbeats}")
        self._emit("[HEARTBEAT] " + " | ".join(parts))
        return True

    # ------------------------------------------------------------------
    # machine-readable view
    # ------------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        """Additive state block. Every unknown field is ``None``, never zero."""
        now = self.clock() if self._finished_mono is None else self._finished_mono
        return {
            "stage": self.stage_name or None,
            "stage_index": self.stage_index or None,
            "stage_total": self.stage_total or None,
            "started_at": self.started_wall or None,
            "phase_started_at": (
                self.started_wall + self.stage_started_mono - self.started_mono
                if self.stage_name else None
            ),
            "elapsed": round(self.elapsed, 1),
            "launch_attempt": self.launch_attempt or None,
            "attempt_elapsed": round(now - self._attempt_started, 1) if self._attempt_started is not None else None,
            "phase_elapsed": round(self.stage_elapsed, 1) if self.stage_name else None,
            "requested": self.requested,
            "local_verified": self.local_verified,
            "transfer_needed": self.transfer_needed,
            "transfer_total": self.transfer_total,
            "transfer_done": self.transfer_done,
            "transfer_state": self.transfer_state,
            "activated_paks": self.activated_paks,
            "freshness": self.freshness,
            "active_generation": self.active_generation,
            "resolved": self.resolved,
            "cached": self.cached,
            "downloaded": self.downloaded if self.items_total is not None else self.downloaded or None,
            "failed": self.failed if self.items_total is not None else self.failed or None,
            "items_total": self.items_total,
            "items_done": self.items_done if self.items_total is not None else self.items_done or None,
            "bytes_done": self.bytes_done,
            "bytes_total": self.bytes_total,
            "last_activity": self.last_activity or None,
            "last_activity_at": (self.started_wall + self.last_activity_mono - self.started_mono)
            if self.last_activity
            else None,
            "retry_at": self.retry_at,
            "error": self.error,
            "ready": self.ready,
            "finished": self.finished,
            "heartbeats": self._heartbeats or None,
            "batch": self._batch_note or None,
        }

    # ------------------------------------------------------------------
    def _emit(self, line: str) -> None:
        self.last_emit_mono = self.clock()
        self.log.info(line)
        self._publish()

    def _publish(self) -> None:
        if self.on_update is not None:
            # A state write must never break a stage.
            with contextlib.suppress(Exception):
                self.on_update()
