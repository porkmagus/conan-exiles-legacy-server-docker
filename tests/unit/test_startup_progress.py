"""Startup attempt and Workshop reporting through the daemon's JSON files."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from conftest import create_install, install_fake_game, read_log

from cond import WORKSHOP_APP_ID
from cond.daemon import Child, Daemon, State, Timing
from cond.envcfg import ModSelection
from cond.errors import A2SError
from cond.fsutil import StreamResult

INCIDENT_LOG = Path(__file__).parent / "fixtures" / "ue4-hamcult-replay.log"


def test_native_incident_report_keeps_the_failed_attempt_when_the_retry_succeeds(
    paths, make_settings, log, fake_steam, tmp_path, monkeypatch
):
    create_install(paths)
    wine = install_fake_game(tmp_path, monkeypatch, paths.saved_dir / "game.db")
    replays = []
    for index, section in enumerate(INCIDENT_LOG.read_text().split("--- attempt 2 ---\n"), start=1):
        excerpt = tmp_path / f"incident-{index}.log"
        excerpt.write_text(section, encoding="utf-8")
        replay = tmp_path / f"incident-wine-{index}"
        replay.write_text(f'#!/bin/sh\ncat "{excerpt}"\nexit 3\n', encoding="utf-8")
        replay.chmod(0o755)
        replays.append(replay)
    monkeypatch.setenv("CONAND_WINE_BIN", str(replays[0]))

    mono = 100.0
    launches = 0
    waiting = {}
    ready = {}
    fatal_banner = threading.Event()
    drain_requested = threading.Event()
    log_child = log.child
    drain_output = Child.drain_output

    def hold_final_lines(source, line):
        if "=== Critical error: ===" in line:
            fatal_banner.set()
            drain_requested.wait(timeout=5)
        log_child(source, line)

    def release_for_report(child):
        if child.poll() != 3:
            return drain_output(child)
        assert child.poll() == 3
        assert fatal_banner.wait(timeout=5)
        drain_requested.set()
        return drain_output(child)

    monkeypatch.setattr(log, "child", hold_final_lines)
    monkeypatch.setattr(Child, "drain_output", release_for_report)

    def sleep(seconds):
        nonlocal mono
        if daemon.progress.retry_at is not None and not waiting:
            waiting.update(json.loads(paths.state_file.read_text(encoding="utf-8")))
        if daemon.state.state == State.READY:
            ready.update(json.loads(paths.state_file.read_text(encoding="utf-8")))
            daemon.stop_requested = True
        if daemon.stop_requested or (launches <= 2 and daemon.progress.retry_at is None):
            time.sleep(0.01)
        mono += seconds

    def query(*_args, **_kwargs):
        if launches < 3:
            raise A2SError("no reply")
        return SimpleNamespace(players=0, max_players=20, map_name="ConanSandbox", name="Legacy Test")

    settings = make_settings(mods=ModSelection(managed=True, ids=tuple(range(1001, 1050)), source="manual"))
    daemon = Daemon(
        settings,
        paths,
        log,
        steam=fake_steam,
        timing=Timing(now_delay=lambda: mono, sleep=sleep, wall=lambda: 1_700_000_000 + mono),
        querier=query,
    )
    daemon.mod_manager.sync(ModSelection(managed=True, ids=settings.mods.ids[:44], source="manual"))
    for item_id in settings.mods.ids[-5:]:
        fake_steam.workshop_files[item_id] = ["First.pak", "Second.pak"]
    launch = daemon._launch

    def launch_replay_then_game():
        nonlocal launches, mono
        launch()
        launches += 1
        if launches <= 2:
            mono += 74
            monkeypatch.setenv("CONAND_WINE_BIN", str(replays[1] if launches == 1 else wine))

    monkeypatch.setattr(daemon, "_launch", launch_replay_then_game)
    monkeypatch.setattr(daemon, "_install_signal_handlers", lambda: None)

    try:
        assert daemon.serve() == 0
    finally:
        drain_requested.set()
    reports = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((paths.state_dir / "crash-reports").glob("*.json"))
    ]
    assert launches == 3 and len(reports) == 2
    assert [report["startup"]["launch_attempt"] for report in reports] == [1, 2]
    report = reports[0]
    assert report["exit_code"] == 3
    assert report["game_pid_state"] == "exited"
    assert report["stdout_complete"] is True
    assert report["health"]["ok"] is False
    failed = report["startup"]
    assert failed["stage"] == "Wine / UE4"
    assert (failed["stage_index"], failed["stage_total"]) == (5, 6)
    assert failed["ready"] is False and failed["finished"] is True
    assert failed["retry_at"] is None and failed["error"] == "process exited with 3"
    assert failed["phase_elapsed"] >= 74
    assert failed["phase_started_at"] == report["at"] - failed["phase_elapsed"]
    assert {key: failed[key] for key in ("requested", "items_total", "items_done", "resolved", "failed")} == {
        "requested": 49, "items_total": 49, "items_done": 49, "resolved": 49, "failed": 0,
    }
    for index, report in enumerate(reports):
        startup = report["startup"]
        assert (startup["stage_index"], startup["stage_total"]) == (5, 6)
        assert {key: startup[key] for key in (
            "requested", "resolved", "cached", "downloaded", "failed", "transfer_total",
            "transfer_done", "transfer_state", "activated_paks",
        )} == {
            "requested": 49, "resolved": 49, "cached": 44, "downloaded": 5, "failed": 0,
            "transfer_total": 5, "transfer_done": 5, "transfer_state": "complete", "activated_paks": 54,
        }
        assert startup["batch"] is None
        game_log = report["game_log"]
        assert game_log["missing_package_events"] == (1 if index == 0 else 0)
        assert game_log["fatal_events"] == 1
        (fatal,) = game_log["fatal_signatures"]
        assert fatal["message"] == "Could not find SuperStruct UseSRGB to create UseSRGB"
        assert fatal["source"] == "AsyncLoading.cpp:3485"
        assert fatal["thread"] == "FAsyncLoadingThread"
        assert any("EA_W_ColorPicker_Abstract" in entry for entry in fatal["dependency_chain"])
        assert any("Tot_W_PlaceableEditorV2ColorPicker_Window" in entry for entry in fatal["dependency_chain"])
        assert any("Could not find SuperStruct UseSRGB" in line for line in report["last_lines"])
    assert reports[0]["last_lines"][-1].endswith("Log file closed, 3456 bytes written")
    assert reports[1]["last_lines"][-1].endswith("Crash in runnable thread FAsyncLoadingThread")
    assert fake_steam.workshop_calls == [settings.mods.ids[:44], settings.mods.ids[-5:]]

    retry = waiting["startup"]
    assert retry["ready"] is False and retry["error"] == failed["error"]
    assert retry["retry_at"] == waiting["brake"]["next_attempt_after"]
    assert retry["retry_at"] > reports[0]["at"]
    output = read_log(log)
    assert "next_retry_in=" in output
    assert output.count("[STARTUP 5/6] Wine / UE4 | launch attempt") == 3
    assert "thread=FAsyncLoadingThread" in output
    assert "Tot_W_PlaceableEditorV2ColorPicker_Window" in output
    recovered = ready["startup"]
    assert recovered["ready"] is True and recovered["finished"] is True
    assert (recovered["stage_index"], recovered["stage_total"]) == (6, 6)
    assert recovered["launch_attempt"] == 3
    assert recovered["started_at"] == failed["started_at"]
    assert recovered["elapsed"] > recovered["attempt_elapsed"]
    assert recovered["error"] is None and recovered["retry_at"] is None
    assert recovered["items_total"] == 49 and recovered["batch"] is None
    assert ready["brake"]["next_attempt_after"] is None
    assert ready["game_log"]["fatal_events"] is None
    stopped = json.loads(paths.state_file.read_text(encoding="utf-8"))
    assert stopped["startup"]["ready"] is False and stopped["startup"]["finished"] is True


def test_workshop_delta_preserves_selection_totals_across_steam_retries(
    paths, make_settings, log, monkeypatch
):
    monkeypatch.setenv("CONAND_STEAMCMD_BIN", __file__)
    daemon = Daemon(make_settings(steam_retries=1), paths, log)
    progress = daemon.progress
    progress.begin(6)
    progress.workshop_resolution(
        requested=3, local_verified=2, transfer_needed=1, order=[1001, 1002, 1003]
    )
    destination = paths.root / "steamapps" / "workshop" / "content" / str(WORKSHOP_APP_ID) / "1002"
    attempts = 0

    def stream(argv, *, on_line, **_kwargs):
        nonlocal attempts
        attempts += 1
        on_line("Downloading item 1002 ...")
        if attempts == 1:
            on_line("ERROR! Download item 1002 failed (Timeout).")
            assert progress.snapshot()["failed"] == 1
            return StreamResult(argv=argv, returncode=1)
        on_line("Success. Downloaded item 1002 to \"/x\" (8 bytes)")
        on_line("Success. Downloaded item 1002 to \"/x\" (8 bytes)")
        on_line("Success. Downloaded item 1001 to \"/older\" (8 bytes)")
        destination.mkdir(parents=True)
        (destination / "new.pak").write_bytes(b"new data")
        return StreamResult(argv=argv, returncode=0)

    monkeypatch.setattr("cond.steam.run_command_stream", stream)
    daemon.steam.workshop_download((1002,), paths.root)

    daemon._write_state(force=True)
    live = json.loads(paths.state_file.read_text(encoding="utf-8"))["startup"]
    assert live["items_total"] == live["requested"] == live["items_done"] == 3
    assert live["local_verified"] == live["cached"] == 2
    assert live["transfer_needed"] == live["downloaded"] == 1
    assert live["failed"] == 0
    assert live["transfer_total"] == live["transfer_done"] == 1
    assert live["batch"] is None and live["transfer_state"] == "complete"
    output = read_log(log)
    assert "[STEAM] batch running | 1 item(s) requested" in output
    assert output.count("[WORKSHOP 2/3] Mod 1002 | downloaded") == 1
    assert "Mod 1001" not in output


def test_background_steam_and_expired_stream_callbacks_cannot_alter_progress(
    paths, make_settings, log, monkeypatch
):
    monkeypatch.setenv("CONAND_STEAMCMD_BIN", __file__)
    daemon = Daemon(make_settings(), paths, log)
    progress = daemon.progress
    progress.begin(6)
    progress.stage("Game files")
    progress.heartbeat_seconds = 0
    callbacks = []

    def stream(argv, *, on_line, on_idle, **_kwargs):
        callbacks.append((on_line, on_idle))
        if len(callbacks) == 2:
            on_line("progress: 10.0 (10 / 100)")
            assert progress.snapshot()["bytes_done"] == 10
            progress.stage("Wine / UE4")
            on_line("progress: 20.0 (20 / 100)")
            on_idle()
        return StreamResult(argv=argv, returncode=0)

    monkeypatch.setattr("cond.steam.run_command_stream", stream)

    def stream_install():
        daemon.steam._invoke([], timeout=1, purpose="app_update")

    def download_in_worker():
        daemon.steam.workshop_download((1002,), paths.root)

    pak = paths.root / "steamapps" / "workshop" / "content" / str(WORKSHOP_APP_ID) / "1002" / "mod.pak"
    pak.parent.mkdir(parents=True)
    pak.write_bytes(b"pak")
    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(download_in_worker).result(timeout=5)
    assert progress.snapshot()["requested"] is None

    stream_install()
    for on_line, on_idle in callbacks:
        on_line("progress: 30.0 (30 / 100)")
        on_idle()
    daemon._write_state(force=True)
    startup = json.loads(paths.state_file.read_text(encoding="utf-8"))["startup"]
    assert startup["stage"] == "Wine / UE4"
    assert startup["bytes_done"] is None
    assert startup["last_activity"] is None
    assert startup["heartbeats"] is None


def test_child_drains_after_log_sink_breaks(tmp_path):
    import sys

    from cond.log import Logger
    from cond.logscan import GameLogClassifier

    class ClosedPipe:
        def write(self, value):
            raise BrokenPipeError

    sink = Logger(stream=ClosedPipe(), file_path=str(tmp_path / "fallback.log"))
    classifier = GameLogClassifier(sink)
    child = Child(
        [sys.executable, "-c", "print('x' * 131072); print('Crash in runnable thread FAsyncLoadingThread')"],
        {}, tmp_path, sink, classifier=classifier,
    )
    child.start()
    try:
        assert child.process.wait(timeout=5) == 0
        assert child.drain_output()
        assert classifier.summary()["thread_crashes"] == {"FAsyncLoadingThread": 1}
        assert max(map(len, child.recent)) <= 1024
        assert "FAsyncLoadingThread" in (tmp_path / "fallback.log").read_text()
    finally:
        if child.alive():
            child.process.kill()
            child.process.wait(timeout=5)
