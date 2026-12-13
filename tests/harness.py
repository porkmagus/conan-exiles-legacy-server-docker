"""Runs the real image with a fake Steam, Workshop API and game (tests/fakes)."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path

IMAGE = os.environ.get("IMAGE", "conan-exiles-legacy-server-docker:ci")
FAKES = Path(__file__).resolve().parent / "fakes"
GAME = "/home/steam/server-files"
TARGETS = {
    "steamcmd.sh": "/opt/steamcmd/steamcmd.sh",
    "curl": "/usr/local/bin/curl",
    "wine": "/usr/local/bin/wine",
    "wineserver": "/usr/local/bin/wineserver",
}


def docker(*arguments, check=True, **options):
    result = subprocess.run(["docker", *map(str, arguments)], capture_output=True, text=True, timeout=240, **options)
    if check and result.returncode:
        raise AssertionError(f"docker {' '.join(map(str, arguments))}\n{result.stdout}{result.stderr}")
    return result


class ServerTest(unittest.TestCase):
    """One disposable project directory per test, owned by the user running the tests."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="celtest-"))
        self.name = f"celtest-{uuid.uuid4().hex[:10]}"
        for folder in ("server-files", "wine", "backups", "fixture/workshop"):
            (self.root / folder).mkdir(parents=True)
        (self.root / "fixture").chmod(0o777)  # the fakes run as PUID and log there
        self.game = self.root / "server-files"
        self.mods = self.game / "ConanSandbox/Mods"
        self.config = self.game / "ConanSandbox/Saved/Config/WindowsServer"
        self.backups = self.root / "backups"
        self.fixture = self.root / "fixture"
        self.details = {}
        self.write_details()
        self.addCleanup(self.clean)

    def clean(self):
        docker("rm", "-f", "-v", self.name, check=False)
        # Files may belong to another uid: remove them from inside a container.
        docker("run", "--rm", "--entrypoint", "bash", "-v", f"{self.root}:/t", IMAGE, "-c", "rm -rf /t/*", check=False)
        shutil.rmtree(self.root, ignore_errors=True)

    # ---- scenario ----
    def scene(self, name, value=None):
        path = self.fixture / name
        if value is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(str(value))

    def write_details(self):
        (self.fixture / "details.json").write_text(json.dumps(self.details))

    def publish_mod(self, item, stamp, files=None, **extra):
        """Put a version of a mod on the fake Workshop."""
        item = str(item)
        folder = self.fixture / "workshop" / item
        shutil.rmtree(folder, ignore_errors=True)
        files = files or {f"Mod{item}.pak": f"{item} version {stamp}".encode()}
        for name, content in files.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(content)
        self.details[item] = {
            "publishedfileid": item, "result": 1, "time_updated": stamp, "consumer_app_id": 440900,
            "file_size": str(sum(map(len, files.values()))), "title": f"Mod {item}", **extra,
        }
        self.write_details()

    # ---- container ----
    def options(self, env, extra=()):
        settings = {"PUID": os.getuid(), "PGID": os.getgid(), "SERVER_NAME": "Test Server", "BACKUP_ENABLED": "false", **env}
        result = ["--init", "--network", "none"]
        for key, value in settings.items():
            if value is not None:
                result += ["-e", f"{key}={value}"]
        for folder, target in (("server-files", GAME), ("wine", "/wine"), ("backups", "/backups"), ("fixture", "/fixture")):
            result += ["-v", f"{self.root / folder}:{target}"]
        for fake, target in TARGETS.items():
            result += ["-v", f"{FAKES / fake}:{target}:ro"]
        return [*result, *extra]

    def create(self, extra=(), **env):
        docker("rm", "-f", "-v", self.name, check=False)
        docker("run", "-d", "--name", self.name, *self.options(env, extra), IMAGE)

    def up(self, extra=(), **env):
        """Start a new container and wait until the server is ready."""
        self.create(extra, **env)
        self.ready()

    def ready(self, count=1):
        self.wait_log(r"READY after", count)

    def logs(self):
        result = docker("logs", self.name)
        return result.stdout + result.stderr

    def wait_log(self, pattern, count=1, timeout=90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(re.findall(pattern, self.logs())) >= count:
                return
            time.sleep(0.3)
        raise AssertionError(f"no log line {pattern!r} (x{count}) in:\n{self.logs()}")

    def stop(self, seconds=180):
        docker("stop", "-t", seconds, self.name)
        return self.state()["ExitCode"]

    def state(self):
        return json.loads(docker("inspect", self.name).stdout)[0]["State"]

    def refused(self, message, **env):
        """The container must explain itself and never launch the game."""
        launches = self.launches()
        self.create(**env)
        self.wait_log("ERROR: ")
        self.assertRegex(self.logs(), message)
        docker("rm", "-f", "-v", self.name)
        self.assertEqual(self.launches(), launches)

    def command(self, *arguments, check=True, **env):
        """`docker compose run --rm conan ...` on the stopped server."""
        return docker("run", "--rm", *self.options(env), IMAGE, *arguments, check=check)

    def exec(self, *arguments, check=True, user="root"):
        return docker("exec", "-u", user, self.name, *arguments, check=check)

    # ---- observations ----
    def requests(self):
        """Everything asked from Steam since the last call."""
        path = self.fixture / "requests.log"
        lines = path.read_text().splitlines() if path.exists() else []
        path.unlink(missing_ok=True)
        return lines

    def launches(self):
        path = self.fixture / "launches.log"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def modlist(self):
        return (self.mods / "modlist.txt").read_text()

    def stamp(self, item):
        return (self.mods / str(item) / ".updated").read_text().strip()
