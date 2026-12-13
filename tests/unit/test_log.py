"""The optional bounded log file used by diagnostics exports."""

from __future__ import annotations

import io
import os

from cond.log import Logger


def test_no_file_is_created_without_configuration(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Logger("debug", stream=io.StringIO()).info("hello")
    assert list(tmp_path.glob("*.log")) == []


def test_lines_go_to_both_stream_and_file(tmp_path):
    stream = io.StringIO()
    target = tmp_path / "conand.log"
    log = Logger("debug", stream=stream, file_path=target)
    log.info("state: ready", players=3)
    log.child("game", "SaveWorld")
    text = target.read_text(encoding="utf-8")
    assert "state: ready" in text and "SaveWorld" in text
    assert "state: ready" in stream.getvalue()


def test_secret_fields_are_redacted_in_the_file(tmp_path):
    target = tmp_path / "conand.log"
    log = Logger("debug", stream=io.StringIO(), file_path=target)
    log.info("configured", password="hunter2-sentinel")
    assert "hunter2-sentinel" not in target.read_text(encoding="utf-8")


def test_the_file_rotates_at_the_limit(tmp_path):
    target = tmp_path / "conand.log"
    log = Logger("debug", stream=io.StringIO(), file_path=target, max_file_bytes=1024)
    for index in range(200):
        log.info("line", index=index)
    assert target.is_file()
    assert (tmp_path / "conand.log.1").is_file()
    assert target.stat().st_size <= 1024
    assert (tmp_path / "conand.log.1").stat().st_size <= 1024


def test_an_unwritable_path_does_not_stop_the_runtime(tmp_path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x")
    stream = io.StringIO()
    log = Logger("debug", stream=stream, file_path=blocker / "conand.log")
    log.info("still works")
    assert "still works" in stream.getvalue()
    assert "LOG_FILE" in stream.getvalue()


def test_file_mode_is_private(tmp_path):
    target = tmp_path / "conand.log"
    Logger("debug", stream=io.StringIO(), file_path=target).info("x")
    assert os.stat(target).st_mode & 0o077 == 0


def test_slow_log_sink_does_not_block_child_or_fatal_evidence(tmp_path):
    import os
    import sys
    import threading

    from cond.daemon import Child
    from cond.logscan import GameLogClassifier

    stalled = threading.Event()
    release = threading.Event()

    class SlowStream:
        def write(self, _line):
            stalled.set()
            release.wait(timeout=15)

        def flush(self):
            pass

    log = Logger("info", stream=SlowStream(), background=True)
    program = (
        "import os, sys\n"
        "for i in range(1600): print('noise ' + 'x' * 512)\n"
        "print('LogWindows:Error: === Critical error: ===')\n"
        "print('LogWindows:Error: Fatal error: [File:/Engine/AsyncLoading.cpp] [Line: 3485]')\n"
        "print('LogWindows:Error: Could not find SuperStruct UseSRGB to create UseSRGB')\n"
        "sys.exit(3)\n"
    )
    classifier = GameLogClassifier(log)
    child = Child([sys.executable, "-c", program], dict(os.environ), tmp_path, log, classifier=classifier)
    try:
        child.start()
        assert stalled.wait(2)
        assert child.process.wait(timeout=5) == 3
        assert child.drain_output()
        assert log.sink_status()["dropped_lines"] > 0
        assert any("UseSRGB" in line for line in child.recent)
        assert classifier.summary()["fatal_events"] == 1
    finally:
        release.set()
        log.close()


def test_descendant_holding_stdout_does_not_keep_reader_alive(tmp_path):
    import os
    import signal
    import sys

    from cond.daemon import Child

    child = Child(
        [sys.executable, "-c", "import os, time\nif os.fork() == 0: time.sleep(10)\n"],
        dict(os.environ), tmp_path, Logger("error"),
    )
    child.start()
    try:
        assert child.process.wait(timeout=3) == 0
        assert not child.drain_output()
        assert not child._output_thread.is_alive()
    finally:
        child.signal_group(signal.SIGKILL)
