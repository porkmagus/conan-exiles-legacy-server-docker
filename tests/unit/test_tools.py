"""The measurement harnesses: statistics and summaries only, no real runs."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"tools_{name}", ROOT / "tools" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_bench_stats_report_median_and_range() -> None:
    bench = _load("bench")
    assert bench.stats([]) == {"samples": 0, "median": None, "min": None, "max": None}
    result = bench.stats([1.0, 3.0, 2.0])
    assert result["samples"] == 3
    assert result["median"] == 2.0
    assert result["min"] == 1.0 and result["max"] == 3.0


def test_bench_environment_is_labelled_synthetic() -> None:
    bench = _load("bench")
    env = bench.environment()
    assert env["machine"] and env["python"]
    assert bench.SCHEMA == 1


def test_soak_summary_counts_readiness_and_players() -> None:
    soak = _load("soak")
    records = [
        {"status": {"state": "ready", "players": 3}},
        {"status": {"state": "ready", "players": 5}},
        {"status": {"state": "starting"}},
        {"error": "boom"},
    ]
    summary = soak.summarize(records)
    assert summary["samples"] == 4
    assert summary["errors"] == 1
    assert summary["states"] == {"ready": 2, "starting": 1}
    assert summary["ready_fraction"] == 0.5
    assert summary["players"] == {"median": 4, "max": 5, "min": 3}


# ---------------------------------------------------------------------------
# published image baseline: CI must never compare against a stale release
# ---------------------------------------------------------------------------
def test_published_baseline_picks_the_highest_stable_tag() -> None:
    baseline = _load("published_baseline")
    tags = ["1.0.0", "1.4.0-rc.1", "1.2.0", "latest", "1.10.0", "1.9.0"]
    assert baseline.newest(tags) == "1.10.0", "versions compare as numbers, not strings"
    assert baseline.stable_tags(tags) == ["1.0.0", "1.2.0", "1.9.0", "1.10.0"]


def test_published_baseline_ignores_candidates_and_latest() -> None:
    baseline = _load("published_baseline")
    assert baseline.newest(["1.4.0-rc.1", "latest"]) is None
    assert baseline.newest(["latest", "1.4.0-rc.2", "1.3.0"]) == "1.3.0"


def test_ci_resolves_the_baseline_instead_of_pinning_a_tag() -> None:
    """A literal here is what made CI scan 1.2.0 after 1.4.0 shipped."""
    baseline = _load("published_baseline")
    assert baseline.DEFAULT_IMAGE == "ghcr.io/porkmagus/conan-exiles-legacy-server-docker"
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "tools/published_baseline.py" in text
    pinned = re.findall(rf"{re.escape(baseline.DEFAULT_IMAGE)}:\d+\.\d+\.\d+", text)
    assert not pinned, f"ci.yml pins a published tag: {pinned}"


def test_the_readme_links_to_published_images_and_labels_the_source_version() -> None:
    """A draft branch identifies its source runtime independently of the registry."""
    version = (ROOT / "src" / "cond" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__ = "(\d+\.\d+\.\d+)"', version)
    assert match is not None
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"source_runtime-{match.group(1)}-" in readme, "README badge and code version drifted"
    package = "conan-exiles-legacy-server-docker"
    assert f"https://github.com/porkmagus/{package}/pkgs/container/{package}" in readme
    assert not re.search(r"/badge/published-\d", readme), "published tags are listed by the registry"
