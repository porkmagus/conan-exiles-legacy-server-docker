#!/usr/bin/env python3
"""The few jobs the shell scripts cannot do reliably. Standard library only.

  branch-build               print the Legacy build id from SteamCMD app_info (stdin)
  installed-build MANIFEST   print the installed build id, only for a complete Legacy install
  ini-set FILE               apply SECTION<TAB>KEY<TAB>VALUE lines (stdin) to an INI file
  a2s PORT [NAME]            query the server; fail unless it answers (as NAME, if given)
  workshop-size ACF ID       print the size and file count SteamCMD recorded for an item
  import-cache OLD ID DEST   link one verified mod out of a pre-2.0 `conand` cache
  own-links DIR              list hard-linked files whose links are all inside DIR
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import struct
import sys
import tempfile
from pathlib import Path

APP, WORKSHOP_APP, BRANCH = "443030", "440900", "conan-exiles-legacy"


# ---- Valve KeyValues (app_info_print output, *.acf) ---------------------------
def parse_kv(text):
    """Nested dicts with lower-case keys."""
    stack = [{}]
    key = None
    for quoted, bare in re.findall(r'"((?:[^"\\]|\\.)*)"|([{}])', text):
        if bare == "{":
            child = {}
            stack[-1][key] = child
            stack.append(child)
            key = None
        elif bare == "}":
            if len(stack) == 1:
                raise ValueError("unbalanced KeyValues")
            stack.pop()
        elif key is None:
            key = quoted.lower()
        else:
            stack[-1][key] = quoted
            key = None
    if len(stack) != 1:
        raise ValueError("truncated KeyValues")
    return stack[0]


def branch_build(output):
    # SteamCMD prints banners around the block: start at the line `"443030"`.
    start = re.search(rf'^"{APP}"\s*$', output, re.M)
    if not start:
        raise ValueError("Steam returned no information for the dedicated server")
    depth = end = 0
    for brace in re.finditer(r'"(?:[^"\\]|\\.)*"|[{}]', output[start.end():]):
        depth += {"{": 1, "}": -1}.get(brace.group(), 0)
        if brace.group() == "}" and depth == 0:
            end = start.end() + brace.end()
            break
    if not end:
        raise ValueError("Steam returned truncated server information")
    branches = parse_kv(output[start.start():end])[APP]["depots"]["branches"]
    build = branches.get(BRANCH, {}).get("buildid", "")  # never any other branch
    if not build.isdigit():
        raise ValueError(f"Steam lists no build for branch {BRANCH}")
    return build


def installed_build(manifest):
    state = parse_kv(Path(manifest).read_text("utf-8", "replace"))["appstate"]
    # Steam writes BetaKey in UserConfig (requested) and MountedConfig (installed).
    installed = state.get("mountedconfig", {}).get("betakey")
    beta = installed or state.get("userconfig", {}).get("betakey") or state.get("betakey")
    if state.get("appid") != APP or beta != BRANCH:
        raise ValueError(f"installed files are from branch {beta or 'public'!r}, not {BRANCH}")
    if state.get("stateflags") != "4":  # 4 = fully installed, nothing pending
        raise ValueError(f"the installation is incomplete (StateFlags {state.get('stateflags')})")
    return state["buildid"]


def workshop_size(acf, item):
    entry = parse_kv(Path(acf).read_text("utf-8", "replace"))["appworkshop"]["workshopitemsinstalled"][item]
    return entry["size"]


# ---- Unreal INI ----------------------------------------------------------------
def read_ini(path):
    """Text plus the encoding Unreal used; every byte survives a round trip."""
    raw = path.read_bytes() if path.exists() else b""
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", "surrogatepass"), "utf-16-le", b"\xff\xfe"
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", "surrogateescape"), "utf-8", b"\xef\xbb\xbf"
    return raw.decode("utf-8", "surrogateescape"), "utf-8", b""


def set_key(lines, section, key, value):
    """Set one plain key. `+Key=`, `-Key=` and every other line are left alone."""
    wanted, inside, insert_at, found = section.casefold(), False, None, False
    for index, line in enumerate(lines):
        header = re.match(r"\s*\[(.+)\]\s*$", line)
        if header:
            inside = header.group(1).strip().casefold() == wanted
            if inside:
                insert_at = index + 1
        elif inside:
            name, equals, _ = line.partition("=")
            if equals and name.strip().casefold() == key.casefold():
                lines[index] = f"{name}={value}"
                found = True
            if line.strip():
                insert_at = index + 1
    if not found:
        if insert_at is None:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(f"[{section}]")
            insert_at = len(lines)
        lines.insert(insert_at, f"{key}={value}")


def ini_set(target, edits):
    path = Path(os.path.realpath(target))
    text, encoding, bom = read_ini(path)
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(newline)
    if lines[-1] == "":
        lines.pop()
    for edit in edits:
        section, key, value = edit.rstrip("\n").split("\t", 2)
        set_key(lines, section, key, value)
    updated = newline.join(lines) + newline
    if updated == text:
        return
    if not bom and any(ord(char) > 127 for edit in edits for char in edit):
        encoding, bom = "utf-16-le", b"\xff\xfe"  # what Unreal itself writes for non-ASCII text
    descriptor, temporary = tempfile.mkstemp(prefix=".ini-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            errors = "surrogateescape" if encoding == "utf-8" else "surrogatepass"
            handle.write(bom + updated.encode(encoding, errors))
            handle.flush()
            os.fsync(handle.fileno())
        umask = os.umask(0)
        os.umask(umask)
        os.chmod(temporary, path.stat().st_mode & 0o7777 if path.exists() else 0o666 & ~umask)
        if path.exists():
            with contextlib.suppress(OSError):  # the administrator's group may not be one of ours
                os.chown(temporary, -1, path.stat().st_gid)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


# ---- Steam server query ---------------------------------------------------------
def a2s(port, expected=None):
    request = b"\xff\xff\xff\xffTSource Engine Query\0"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(4)
        sock.connect(("127.0.0.1", int(port)))
        sock.send(request)
        reply = sock.recv(65535)
        if reply[:5] == b"\xff\xff\xff\xffA":  # challenge: repeat with the token
            sock.send(request + reply[5:9])
            reply = sock.recv(65535)
    if reply[:5] != b"\xff\xff\xff\xffI":
        raise ValueError("the reply is not A2S_INFO")
    name, level, _folder, _game, rest = reply[6:].split(b"\0", 4)
    name = name.decode("utf-8", "replace")
    _app, players, maximum = struct.unpack_from("<HBB", rest)
    if expected and name.strip() != expected.strip():
        raise ValueError(f"another server answered: {name!r}")
    return f"name={name!r} map={level.decode('utf-8', 'replace')!r} players={players}/{maximum}"


# ---- one-time import from the pre-2.0 cache ------------------------------------
def import_cache(old, item, destination):
    """Hard-link a verified item; print its Workshop timestamp when one is on record."""
    old, destination = Path(old), Path(destination)
    candidates = []
    record = old / "cache/content" / WORKSHOP_APP / item / "current.json"
    if record.is_file():
        data = json.loads(record.read_text("utf-8"))
        candidates.append((record.parent / data["object"] / item, data["files"]))
    generations = sorted(old.glob("gens/*/manifest.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    for manifest in generations:
        files = [entry for entry in json.loads(manifest.read_text("utf-8"))["files"] if str(entry["id"]) == item]
        if files:
            candidates.append((manifest.parent / item, files))
    stamp = ""
    for source, files in candidates:
        paths = [source / entry["path"] for entry in files]
        names = [path.name for path in paths]
        if len(set(names)) != len(names) or any(path.is_symlink() or not path.is_file() for path in paths):
            continue
        if any(digest(path) != entry["sha256"] for path, entry in zip(paths, files, strict=True)):
            continue
        destination.mkdir(parents=True)
        for path in paths:
            try:
                os.link(path, destination / path.name)
            except OSError:
                shutil.copy2(path, destination / path.name)
            (destination / path.name).chmod(0o660)  # the old image kept them private
        index = old / "cache/index.json"
        if index.is_file():
            hashes = {entry["sha256"] for entry in files}
            for known in json.loads(index.read_text("utf-8")).get("items", []):
                if str(known["id"]) == item and {entry["sha256"] for entry in known["files"]} == hashes:
                    stamp = known.get("time_updated") or ""
        return stamp
    raise ValueError("no intact copy in the old cache")


def digest(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def own_links(root):
    """Print (NUL-separated) the hard-linked files that have no link outside this folder."""
    device, found = os.lstat(root).st_dev, {}
    for folder, folders, files in os.walk(root):
        folders[:] = [name for name in folders if os.lstat(os.path.join(folder, name)).st_dev == device]
        for path in (os.path.join(folder, name) for name in files):
            info = os.lstat(path)
            if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                found.setdefault((info.st_ino, info.st_nlink), []).append(path)
    for (_, links), paths in found.items():
        if len(paths) == links:
            sys.stdout.write(paths[0] + "\0")


def main(arguments):
    command, rest = arguments[0], arguments[1:]
    if command == "branch-build":
        print(branch_build(sys.stdin.read()))
    elif command == "installed-build":
        print(installed_build(*rest))
    elif command == "ini-set":
        ini_set(rest[0], sys.stdin.readlines())
    elif command == "a2s":
        print(a2s(*rest))
    elif command == "workshop-size":
        print(workshop_size(*rest))
    elif command == "import-cache":
        print(import_cache(*rest))
    elif command == "own-links":
        own_links(*rest)
    else:
        raise ValueError(f"unknown command {command}")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
        print(f"{type(error).__name__}: {error}" if isinstance(error, (KeyError, IndexError, TypeError)) else error,
              file=sys.stderr)
        sys.exit(1)
