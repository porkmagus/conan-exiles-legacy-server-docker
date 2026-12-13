#!/usr/bin/env python3
"""The Compose files are valid, agree with each other and list exactly the settings the runtime reads."""
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "ghcr.io/porkmagus/conan-exiles-legacy-server-docker:latest"
SETTING = re.compile(r"^      (# )?([A-Z][A-Z_]+): (.*)$", re.M)
# Names the runtime reads only to explain their retirement or migration.
RETIRED = {"MOD_IDS", "BACKUP_REMOTE_ENABLED", "BACKUP_ENCRYPTION_ENABLED", "CONANEXILES_INSTANCENAME"}


def render(*files, folder=ROOT):
    command = ["docker", "compose", "--env-file", os.devnull]
    for file in files:
        command += ["-f", str(file)]
    result = subprocess.run([*command, "config", "--format", "json"], cwd=folder, capture_output=True, text=True, check=False)
    if result.returncode:
        raise SystemExit(f"{files}: {result.stderr}")
    return json.loads(result.stdout)["services"]["conan"]


def mounts(service):
    return {mount["target"]: (mount["type"], Path(mount["source"]).name) for mount in service["volumes"]}


def read_by_runtime():
    text = "\n".join(path.read_text() for path in (ROOT / "src/runtime").glob("*.sh")) + (ROOT / "src/runtime/conan").read_text()
    names = set(re.findall(r"\binteger ([A-Z_]+)", text)) | set(re.findall(r"\bis_true ([A-Z_]+)", text))
    names |= set(re.findall(r"\bini \w+ \S+ \w+ \"\$(?:\(flag )?([A-Z_]+)", text))
    names |= {name for name in ("MODS", "TZ", "SERVER_NAME") if f"${{{name}" in text}
    return names - RETIRED


def main():
    reference = (ROOT / "docker-compose.yml").read_text()
    documented = [name for _, name, _ in SETTING.findall(reference)]
    assert len(documented) == len(set(documented)), "a setting is listed twice"
    assert set(documented) == read_by_runtime(), f"Compose and runtime differ: {sorted(set(documented) ^ read_by_runtime())}"

    main_file = render("docker-compose.yml")
    environment = main_file["environment"]
    assert main_file["image"] == IMAGE and "build" not in main_file
    assert "MODS" not in environment, "an upgrade must not clear the mods of an existing world"
    assert mounts(main_file) == {
        "/home/steam/server-files": ("bind", "server-files"), "/wine": ("bind", "wine"), "/backups": ("bind", "backups")}
    ports = sorted((int(port["published"]), port["target"], port["protocol"]) for port in main_file["ports"])
    game, query = int(environment["GAME_PORT"]), int(environment["QUERY_PORT"])
    assert ports == [(number, number, "udp") for number in (game, game + 1, query)], ports

    # Every optional setting works when its "# " is removed.
    with tempfile.TemporaryDirectory() as folder:
        everything = re.sub(r"^      # ([A-Z][A-Z_]+: |- \"127)", r"      \1", reference, flags=re.M)
        (Path(folder) / "docker-compose.yml").write_text(everything)
        full = render("docker-compose.yml", folder=folder)
    assert set(full["environment"]) == set(documented)
    remote, = [port for port in full["ports"] if port["protocol"] == "tcp"]
    assert remote["host_ip"] == "127.0.0.1" and remote["target"] == int(full["environment"]["RCON_PORT"]), remote

    assert "build" in render("docker-compose.yml", "docker-compose.build.yml")
    portainer = render("deploy/portainer/stack.yml")
    built = render("deploy/portainer/stack.build.yml")
    assert portainer["image"] == IMAGE and "build" in built
    for stack in (portainer, built):
        assert set(mounts(stack)) == set(mounts(main_file))
        for key in ("environment", "ports", "init", "restart", "stop_grace_period", "platform"):
            assert stack[key] == main_file[key], f"Portainer stack differs from docker-compose.yml: {key}"
    print(f"Compose files are valid; {len(documented)} settings match the runtime")


if __name__ == "__main__":
    main()
