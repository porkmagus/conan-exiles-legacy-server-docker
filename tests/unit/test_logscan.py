"""Classification of the game's own noisy log stream.

The fixture lines are the shapes the owner's real log produced: a repeated
``LogStreaming:Error`` for mod assets inside one namespace, an interleaved
second namespace, and — separately — a genuine fatal marker. Warnings must be
summarised without being hidden, and a fatal line must never be folded into the
warning summary.
"""

from __future__ import annotations

import io
from pathlib import Path

from cond.log import Logger
from cond.logscan import GameLogClassifier, summarise

GCAM_LINES = [
    "LogStreaming:Error: Couldn't find file for package /Game/Mods/GCam/Assets/T_metal_bare_01_N "
    "requested by async loading code. NameToLoad: /Game/Mods/GCam/Assets/T_metal_bare_01_N",
    "LogStreaming:Error: Found 1 dependent packages...",
    "LogStreaming:Error:    /Game/Mods/GCam/Assets/ML_wood_01",
    "LogStreaming:Error: Couldn't find file for package /Game/Mods/GCam/Assets/ML_wood_01 "
    "requested by async loading code.",
    "LogStreaming:Error: Couldn't find file for package "
    "/Game/Mods/GCam/Assets/SM_mixer_epic_DM requested by async loading code.",
    "LogStreaming:Error: Couldn't find file for package "
    "/Game/Mods/GCam/Assets/MI_door_iron_glass requested by async loading code.",
    "LogStreaming:Error: Couldn't find file for package "
    "/Game/Mods/OtherMod/Assets/SM_wall requested by async loading code.",
]
FATAL_LINE = "LogWindows: Fatal error: Assertion failed: IsValid()"


class Clock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def build(interval: float = 300.0):
    stream = io.StringIO()
    clock = Clock()
    classifier = GameLogClassifier(
        Logger("info", stream=stream), report_interval=interval, clock=clock, wall=lambda: 0.0
    )
    return classifier, stream, clock


def test_missing_packages_are_grouped_by_mod_namespace():
    classifier, _stream, _clock = build()
    for line in GCAM_LINES:
        classifier.feed(line)
    summary = classifier.summary()
    assert summary["missing_package_events"] == 5
    groups = {item["namespace"]: item["count"] for item in summary["namespaces"]}
    assert groups == {"GCam": 4, "OtherMod": 1}
    # Samples stay bounded and keep the path that identifies the asset.
    gcam = next(item for item in summary["namespaces"] if item["namespace"] == "GCam")
    assert 0 < len(gcam["samples"]) <= 3
    assert "T_metal_bare_01_N" in gcam["samples"][0]


def test_the_mod_id_stays_unknown_because_the_log_does_not_name_one():
    classifier, _stream, _clock = build()
    for line in GCAM_LINES:
        classifier.feed(line)
    assert classifier.summary()["mod_mapping"] == "unknown"


def test_a_fatal_marker_is_counted_separately_from_asset_warnings():
    classifier, _stream, _clock = build()
    for line in GCAM_LINES:
        classifier.feed(line)
    classifier.feed(FATAL_LINE)
    summary = classifier.summary()
    assert summary["fatal_events"] == 1
    # The message is kept, and the source position is reported separately -
    # ``last_fatal`` must never be only "the last line that matched".
    assert "Assertion failed: IsValid()" in summary["last_fatal"]
    assert summary["missing_package_events"] == 5


def test_the_summary_says_warnings_are_not_fatal_on_their_own():
    classifier, stream, _clock = build()
    for line in GCAM_LINES:
        classifier.feed(line)
    assert classifier.report(force=True) is True
    output = stream.getvalue()
    assert "not fatal on their own" in output
    assert "cooked asset" in output


def test_a_fatal_marker_is_reported_at_error_level():
    classifier, stream, _clock = build()
    classifier.feed(FATAL_LINE)
    classifier.report(force=True)
    output = stream.getvalue()
    assert " ERROR " in output
    assert "fatal marker observed" in output


def test_reports_are_rate_limited_until_the_counts_change():
    classifier, stream, clock = build(interval=300.0)
    classifier.feed(GCAM_LINES[0])
    assert classifier.report() is True
    emitted = stream.getvalue()
    clock.now += 1.0
    classifier.feed(GCAM_LINES[1])
    assert classifier.report() is False, "inside the interval, an unchanged signature stays quiet"
    clock.now += 400.0
    classifier.feed(GCAM_LINES[3])
    assert classifier.report() is True
    assert len(stream.getvalue()) > len(emitted)


def test_nothing_is_printed_for_a_clean_log():
    classifier, stream, _clock = build()
    classifier.feed("LogInit: Display: Engine is initialized")
    assert classifier.report() is False
    assert classifier.report(force=True) is False
    assert "game log clean" in stream.getvalue()


def test_group_table_is_bounded():
    classifier, _stream, _clock = build()
    for index in range(200):
        classifier.feed(
            f"LogStreaming:Error: Couldn't find file for package /Game/Mods/Mod{index}/Assets/A "
            "requested by async loading code."
        )
    summary = classifier.summary()
    assert len(summary["namespaces"]) <= 40
    assert summary["missing_package_unmapped"] == 200 - len(summary["namespaces"])
    assert summary["missing_package_events"] == 200


def test_unmapped_missing_packages_are_counted_without_a_namespace():
    classifier, _stream, _clock = build()
    classifier.feed("LogStreaming:Error: Couldn't find file for package /Game/Maps/ConanSandbox/Level")
    summary = classifier.summary()
    assert summary["namespaces"] == []
    assert summary["missing_package_unmapped"] == 1


def test_reset_starts_a_clean_slate_for_a_new_process():
    classifier, _stream, _clock = build()
    classifier.feed(GCAM_LINES[0])
    classifier.reset()
    summary = classifier.summary()
    assert summary["missing_package_events"] == 0
    assert summary["fatal_events"] is None


FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE = FIXTURES / "ue4-asyncloading-usesrgb.log"


def fixture_summary() -> dict:
    return summarise(FIXTURE.read_text(encoding="utf-8").splitlines())


def test_the_incident_fixture_counts_every_missing_package_event():
    summary = fixture_summary()
    assert summary["missing_package_events"] == 117
    groups = {item["namespace"]: item for item in summary["namespaces"]}
    assert groups["GCam"]["count"] == 108
    # Engine-owned paths requested by a mod asset belong to the requester.
    assert groups["SudoExile"]["count"] == 7
    assert groups["SudoExile"]["kind"] == "shared"
    assert summary["shared_namespaces"] == ["SudoExile"]
    # Two engine-only references name no mod at all and stay unmapped.
    assert summary["missing_package_unmapped"] == 2
    assert summary["mod_mapping"] == "unknown"


def test_the_fatal_block_becomes_one_meaningful_signature():
    summary = fixture_summary()
    assert summary["fatal_events"] == 1
    signature = summary["fatal_signatures"][0]
    assert signature["message"] == "Could not find SuperStruct UseSRGB to create UseSRGB"
    assert signature["source"] == "AsyncLoading.cpp:3485"
    assert signature["thread"] == "FAsyncLoadingThread"
    # The dependency chain is what an operator can act on, not the callstack.
    assert any("Missing Dependency" in entry for entry in signature["dependency_chain"])
    assert any("EA_W_ColorPicker_Abstract" in entry for entry in signature["dependency_chain"])
    assert summary["thread_crashes"] == {"FAsyncLoadingThread": 1}


def test_the_fatal_block_is_not_reported_as_asset_noise():
    summary = fixture_summary()
    assert summary["missing_package_events"] == 117
    assert summary["fatal_events"] == 1, "one block is one event, not one per marker line"
    assert summary["warning_signatures"] is None


def test_a_repeated_fatal_block_is_counted_as_one_signature_per_attempt():
    lines = FIXTURE.read_text(encoding="utf-8").splitlines()
    summary = summarise([*lines, *lines])
    assert summary["fatal_events"] == 2
    signature = summary["fatal_signatures"][0]
    assert signature["count"] == 2
    assert signature["message"] == "Could not find SuperStruct UseSRGB to create UseSRGB"


def test_fixture_attributes_missing_packages_by_path_and_adjacent_dependents():
    summary = summarise((FIXTURES / "ue4-fatal-dependency.log").read_text(encoding="utf-8").splitlines())
    groups = {group["namespace"]: group for group in summary["namespaces"]}
    assert summary["missing_package_events"] == 3
    assert summary["missing_package_unmapped"] == 1
    assert summary["shared_namespaces"] == ["SudoExile"]
    assert set(groups) == {"GCam", "SudoExile"}
    assert groups["GCam"]["attribution"] == "owner"
    assert groups["SudoExile"]["attribution"] == "dependent"
    assert groups["SudoExile"]["count"] == 1
    assert summary["mod_mapping"] == "unknown"


def test_fixture_preserves_the_fatal_dependency_evidence():
    summary = summarise((FIXTURES / "ue4-fatal-dependency.log").read_text(encoding="utf-8").splitlines())
    assert summary["warning_signatures"] == 1
    assert summary["fatal_events"] == 1
    assert summary["thread_crashes"] == {"TaskGraphThreadNP 0": 1}
    assert summary["fatal_signatures"] == [{
        "message": "Failed to load required import ColorPickerParent.",
        "source": "AsyncLoading.cpp:3485",
        "thread": "TaskGraphThreadNP 0",
        "dependency_chain": [
            "Missing Dependency: /Game/ModsShared/SudoExile/UI/ColorPickerParent",
            "Dependent linker: /Game/ModsShared/SudoExile/UI/WBP_ColorPicker",
        ],
        "count": 1,
    }]


def test_reading_a_live_summary_does_not_consume_a_partial_fatal_block():
    classifier, stream, _clock = build()
    classifier.feed("LogWindows: Error: === Critical error: ===")
    assert classifier.summary()["fatal_events"] == 1
    assert classifier.report() is False
    assert classifier.report(force=True) is True
    classifier.feed("LogWindows: Error: Fatal error: [File:AsyncLoading.cpp] [Line: 3485]")
    classifier.feed("LogWindows: Error: Could not find SuperStruct UseSRGB to create UseSRGB")
    classifier.feed("LogAsyncLoading: Error: FAsyncLoadingThread crashed while creating an object")
    classifier.feed("LogInit: Display: Finished writing crash diagnostics")
    summary = classifier.summary()
    assert summary["fatal_events"] == 1
    assert summary["fatal_signatures"][0]["message"] == "Could not find SuperStruct UseSRGB to create UseSRGB"
    assert summary["thread_crashes"] == {"FAsyncLoadingThread": 1}
    assert classifier.report() is True
    assert "FAsyncLoadingThread" in stream.getvalue()


def test_long_callstack_keeps_late_thread_and_bounded_dependency_chain():
    lines = [
        FATAL_LINE,
        *[f"LogWindows: Error: [Callstack] FOtherThread::Frame{index}()" for index in range(50)],
        *[f"LogWindows: Error: Missing Dependency: /Game/Mods/Example/A{index}" for index in range(10)],
        "LogWindows: Error: Runnable thread FAsyncLoadingThread crashed.",
    ]
    summary = summarise(lines)
    assert summary["thread_crashes"] == {"FAsyncLoadingThread": 1}
    assert summary["fatal_signatures"][0]["dependency_chain"] == [
        f"Missing Dependency: /Game/Mods/Example/A{index}" for index in range(4)
    ]


def test_consecutive_fatal_headers_start_separate_events():
    summary = summarise([FATAL_LINE, FATAL_LINE])
    assert summary["fatal_events"] == 2
    assert summary["fatal_signatures"][0]["count"] == 2


def test_explicit_thread_crash_is_fatal_without_a_banner():
    summary = summarise([
        "LogInit: Display: Log file from last fatal error was archived",
        "LogInit: Display: Worker crashed during the previous run",
        "LogWindows: Error: Runnable thread RenderThread 1 crashed.",
        "LogWindows: Error: Crash in runnable thread RenderThread 1",
    ])
    assert summary["fatal_events"] == 1
    assert summary["thread_crashes"] == {"RenderThread 1": 1}


def test_thread_notice_before_the_critical_banner_is_part_of_the_same_fatal_block():
    classifier, stream, _clock = build()
    classifier.feed("LogThreadingWindows: Error: Runnable thread RenderThread 1 crashed.")
    classifier.feed("LogWindows: Error: === Critical error: ===")
    classifier.feed(FATAL_LINE)
    assert classifier.report() is False
    classifier.flush()
    classifier.flush()
    assert classifier.report() is True
    summary = classifier.summary()
    assert summary["fatal_events"] == 1
    assert summary["thread_crashes"] == {"RenderThread 1": 1}
    assert "Assertion failed: IsValid()" in stream.getvalue()


def test_fatal_totals_remain_exact_when_signature_and_thread_tables_fill():
    summary = summarise(
        line
        for index in range(100)
        for line in (f"LogWindows: Fatal error: Assertion failed: Check{index}", f"Thread: Worker{index}")
    )
    assert summary["fatal_events"] == 100
    assert len(summary["fatal_signatures"]) == 20
    assert len(summary["thread_crashes"]) == 20
    assert "Check99" in summary["last_fatal"]


def test_a_fatal_message_about_a_missing_package_is_fatal_evidence():
    summary = summarise([
        "LogWindows: Error: Fatal error: [File:AsyncLoading.cpp] [Line: 3485]",
        "LogWindows: Error: Couldn't find file for package /Game/Mods/Example/UI/WBP_Panel",
    ])
    assert summary["missing_package_events"] == 0
    assert summary["fatal_events"] == 1
    assert summary["fatal_signatures"][0]["message"] == (
        "Couldn't find file for package /Game/Mods/Example/UI/WBP_Panel"
    )
