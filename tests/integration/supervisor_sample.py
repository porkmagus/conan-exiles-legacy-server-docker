#!/usr/bin/env python3
"""Sample the real supervisor of a disposable mock game on Linux."""

from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
import time
from collections import Counter
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from unittest.mock import patch

from workshop_cache_delta import BASE_IDS, MOCK, Harness

from cond import daemon as runtime
from cond.log import Logger


def sample(seconds: int) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="conand-supervisor-") as work:
        fixture = Harness(Path(work), item_bytes=4096)
        settings = fixture.settings(auto_update=False, xvfb_enabled=False, disk_min_free_gb=1)
        os.environ["CONAND_WINE_BIN"] = str(MOCK.with_name("fake-game.sh"))
        os.environ["FAKE_GAME_DB"] = str(fixture.paths.saved_dir / "game.db")
        counts: Counter[str] = Counter()
        lags: list[float] = []
        first_ready = cpu_start = elapsed = cpu = 0.0
        mem: dict[str, str] = {}

        def sleep(delay):
            nonlocal first_ready, cpu_start, elapsed, cpu, mem
            if daemon.state.state == runtime.State.READY:
                lags.append(daemon.state.loop_lag or 0)
                if not first_ready:
                    first_ready, cpu_start = time.monotonic(), time.process_time()
                elapsed = time.monotonic() - first_ready
                if elapsed >= seconds:
                    cpu = time.process_time() - cpu_start
                    mem = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
                    daemon.stop_requested = True
                    return
            elif time.monotonic() - started >= 30 and not first_ready:
                raise RuntimeError("mock game did not become ready")
            time.sleep(delay)

        def observe(name, original):
            def call(*args, **kwargs):
                if first_ready and not daemon.stop_requested:
                    counts[name] += 1
                return original(*args, **kwargs)

            return call

        output = io.StringIO()
        log = Logger(stream=output, background=True)
        daemon = runtime.Daemon(
            settings, fixture.paths, log, timing=runtime.Timing(sleep=sleep),
            querier=lambda *_args, **_kwargs: SimpleNamespace(
                name=settings.server_name, map_name="ConanSandbox", players=0, max_players=settings.max_players,
            ),
        )
        started = time.monotonic()
        try:
            with (
                patch.object(runtime, "read_mods_state", observe("mods_state_reads", runtime.read_mods_state)),
                patch.object(runtime.GameLogClassifier, "summary", observe("log_snapshots", runtime.GameLogClassifier.summary)),
                patch.object(daemon.worker, "stats", observe("worker_snapshots", daemon.worker.stats)),
                patch.object(runtime.RuntimeState, "as_dict", observe("status_writes", runtime.RuntimeState.as_dict)),
            ):
                exit_code = daemon.serve()
        finally:
            log.close()
        if exit_code or not first_ready or elapsed < seconds:
            raise RuntimeError(output.getvalue()[-4000:])
        return {
            "selected_items": len(BASE_IDS), "sample_seconds": elapsed,
            "ready_after_seconds": first_ready - started, "cpu_ms": cpu * 1000,
            "rss_kib": int(mem["VmRSS"].strip().split()[0]), "threads": int(mem["Threads"]),
            "loop_ms_median": median(lags) * 1000, "loop_ms_max": max(lags) * 1000,
            **counts,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=18)
    print(json.dumps(sample(parser.parse_args().seconds)))
