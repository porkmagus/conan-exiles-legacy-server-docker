from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from tools import check_image_cli, check_tracked_files


def test_tracked_file_check_reads_past_pipe_buffer(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    # Git's result is larger than a pipe buffer, and the banned name sorts first.
    blob = subprocess.check_output(["git", "hash-object", "-w", "--stdin"], input=b"fixture").strip()
    index = b"".join(
        b"100644 " + blob + b"\t" + name + b"\0"
        for name in (b".env", *(f"long-filename-{number:06d}.txt".encode() for number in range(12_000)))
    )
    subprocess.run(["git", "update-index", "--add", "-z", "--index-info"], input=index, check=True)
    assert not check_tracked_files.check()
    assert "'.env'" in capsys.readouterr().err


def test_tracked_secret_check_reports_paths_without_values(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "src").mkdir()
    assignment = tmp_path / "src/config.sh"
    assignment.write_text('ADMIN_PASSWORD="synthetic-canary"\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "src/config.sh"], check=True)
    result = subprocess.run(
        [sys.executable, str(Path(check_tracked_files.__file__).resolve())],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1
    assert "src/config.sh" in result.stderr
    assert "synthetic-canary" not in result.stderr + result.stdout


@pytest.mark.parametrize("returncode", [1, 125])
def test_image_cli_rejects_nonzero_exit_even_with_valid_json(monkeypatch, returncode):
    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, returncode, stdout='{"ok": true, "issues": []}')

    monkeypatch.setattr(check_image_cli.subprocess, "run", run)
    with pytest.raises(SystemExit, match=f"returned {returncode}; expected 0"):
        check_image_cli.run_cli("image", ["config", "validate", "--json"], 0)


def test_image_cli_rejects_successful_config_error_json():
    payloads = iter([[{"name": "vanilla", "settings": 0}], {"ok": False, "issues": ["config error"]}])

    with pytest.raises(SystemExit, match="valid configuration"):
        check_image_cli.check_cli("image", run=lambda *_: json.dumps(next(payloads)))
