#!/usr/bin/env python3
"""Stands in for SteamCMD. Scenario and request log live in /fixture.

Log lines: `metadata app`, `content app BUILD`, `content mod ID`, `offline`.
"""
import json
import os
import shutil
import sys
import time
from pathlib import Path

FIXTURE = Path("/fixture")
BRANCH = "conan-exiles-legacy"
UMASK = os.umask(0)
os.umask(UMASK)


def scenario(name, default=""):
    path = FIXTURE / name
    return path.read_text().strip() if path.exists() else default


def record(line):
    with open(FIXTURE / "requests.log", "a") as log:
        log.write(line + "\n")


def app_info():
    record("metadata app")
    print("Redirecting stderr to '/home/steam/Steam/logs/stderr.txt'\nConnecting anonymously to Steam Public...OK")
    if scenario("app_info") == "truncated":
        print('"443030"\n{\n\t"depots"\n\t{')
        return
    print(
        'AppID : 443030, change number : 1/0\n"443030"\n{\n\t"common"\n\t{\n\t\t"name"\t\t"A \\"quoted\\" {name}"\n\t}\n'
        '\t"depots"\n\t{\n\t\t"branches"\n\t\t{\n\t\t\t"public"\n\t\t\t{\n\t\t\t\t"buildid"\t\t"99999999"\n\t\t\t}\n'
        f'\t\t\t"{BRANCH}"\n\t\t\t{{\n\t\t\t\t"buildid"\t\t"{scenario("latest_build", "100")}"\n\t\t\t}}\n\t\t}}\n\t}}\n}}'
    )


def app_update(root, arguments):
    assert arguments == ["443030", "-beta", BRANCH, "validate"], arguments
    build = scenario("latest_build", "100")
    record(f"content app {build}")
    broken = scenario("app_update") == "fail"
    (root / "steamapps").mkdir(exist_ok=True)
    (root / "steamapps/appmanifest_443030.acf").write_text(
        '"AppState"\n{\n\t"appid"\t\t"443030"\n'
        f'\t"StateFlags"\t\t"{1026 if broken else 4}"\n\t"buildid"\t\t"{build}"\n'
        f'\t"UserConfig"\n\t{{\n\t\t"BetaKey"\t\t"{BRANCH}"\n\t}}\n'
        f'\t"MountedConfig"\n\t{{\n\t\t"BetaKey"\t\t"{BRANCH}"\n\t}}\n}}\n'
    )
    executable = root / "ConanSandbox/Binaries/Win64/ConanSandboxServer-Win64-Shipping.exe"
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.write_text(f"build {build}")
    if broken:
        print("Error! App '443030' state is 0x402 after update job.")
        return 8
    print("Success! App '443030' fully installed.")
    return 0


def workshop_items(root, items):
    """SteamCMD keeps its own record, so a retry does not fetch finished items again."""
    workshop = root / "steamapps/workshop"
    workshop.mkdir(parents=True, exist_ok=True)
    known_path = workshop / "known.json"
    known = json.loads(known_path.read_text()) if known_path.exists() else {}
    for item in items:
        target = workshop / "content/440900" / item
        time.sleep(float(scenario("slow_items", "0")))
        if item in known and target.exists():
            print(f"Success. Downloaded item {item}")
            continue
        record(f"content mod {item}")
        source = FIXTURE / "workshop" / item
        if item in scenario("fail_items").split() or not source.exists():
            print(f"ERROR! Download item {item} failed (Failure).")
            continue
        shutil.copytree(source, target, dirs_exist_ok=True)
        for path in (target, *target.rglob("*")):  # like SteamCMD, obey the umask instead of copying modes
            path.chmod(0o777 & ~UMASK)
        size = sum(path.stat().st_size for path in target.rglob("*") if path.is_file())
        if item in scenario("truncate_items").split():
            next(target.rglob("*.pak")).write_bytes(b"x")
        known[item] = size
        print(f"Success. Downloaded item {item}")
    known_path.write_text(json.dumps(known))
    rows = "".join(f'\t\t"{item}"\n\t\t{{\n\t\t\t"size"\t\t"{size}"\n\t\t}}\n' for item, size in known.items())
    (workshop / "appworkshop_440900.acf").write_text(
        f'"AppWorkshop"\n{{\n\t"appid"\t\t"440900"\n\t"WorkshopItemsInstalled"\n\t{{\n{rows}\t}}\n}}\n'
    )


def main():
    commands = []
    for argument in sys.argv[1:]:
        if argument.startswith("+"):
            commands.append([argument[1:]])
        else:
            commands[-1].append(argument)
    options = {command[0]: command[1:] for command in commands}
    assert options["@sSteamCmdForcePlatformType"] == ["windows"] and options["login"] == ["anonymous"], sys.argv
    root = Path(options.get("force_install_dir", ["/tmp"])[0])
    items = [command[2] for command in commands if command[0] == "workshop_download_item"]
    time.sleep(float(scenario("slow_steam", "0")))
    if scenario("steam") == "down":
        record("offline")
        print("FAILED (No Connection)")
        return 5
    if "app_info_print" in options:
        app_info()
    if "app_update" in options:
        return app_update(root, options["app_update"])
    if items:
        workshop_items(root, items)
    return 0


sys.exit(main())
