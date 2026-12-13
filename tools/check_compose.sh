#!/bin/bash
# Validate every deployment file the project ships.
#
# Run from anywhere: tools/check_compose.sh
# Used by CI. Copy only deployment templates to a throwaway tree so operator
# environment files and bind-mounted worlds cannot be edited by the checks.
set -eu

source_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT
root="$scratch/tree"
mkdir -p "$root"

cd "$source_root"
for file in .env.example docker-compose*.yml deploy/portainer/*.yml \
    examples/*/docker-compose.yml examples/*/.env.example examples/resource-profiles/*.yml \
    docs/development/acceptance/compose.yml; do
    mkdir -p "$root/$(dirname "$file")"
    cp "$file" "$root/$file"
done
cd "$root"
cp .env.example .env
printf 'ADMIN_PASSWORD=%s\n' "compose-check-password" >> .env

pass=0
fail=0
image=ghcr.io/porkmagus/conan-exiles-legacy-server-docker
digest="sha256:$(printf '%064d' 0)"
acceptance_image="CONAND_ACCEPTANCE_IMAGE=$image@$digest"

ok() { printf 'ok   %s\n' "$1"; pass=$((pass + 1)); }
bad() { printf 'FAIL %s\n' "$1"; fail=$((fail + 1)); }

expect_ok() {
    local name="$1"
    shift
    if "$@" >"$scratch/out" 2>&1; then
        ok "$name"
    else
        bad "$name"
        sed 's/^/     /' "$scratch/out" | tail -5
    fi
}

expect_fail() {
    local name="$1"
    shift
    if "$@" >"$scratch/out" 2>&1; then
        bad "$name (expected failure)"
    else
        ok "$name"
    fi
}

# ---- canonical deployment -------------------------------------------------
expect_ok "docker-compose.yml (prebuilt)" docker compose config --quiet
expect_ok "docker-compose.yml + build overlay" \
    docker compose -f docker-compose.yml -f docker-compose.build.yml config --quiet

# ---- Compose and configuration reference contract -------------------------
if python3 "$source_root/tools/check_compose_settings.py" >"$scratch/settings" 2>&1; then
    ok "Compose and the configuration reference cover the public settings"
else
    bad "Compose or the configuration reference is missing a public setting"
    sed 's/^/     /' "$scratch/settings" | tail -10
fi

# ...and it renders with no .env at all, which is the promise.
if (cd "$root" && env -u ADMIN_PASSWORD ADMIN_PASSWORD=no-env-required-password \
    docker compose --env-file /dev/null config --quiet >"$scratch/noenv" 2>&1); then
    ok "docker-compose.yml renders without any .env file"
else
    bad "docker-compose.yml needs an .env file"
    sed 's/^/     /' "$scratch/noenv" | tail -5
fi

# ---- fresh install storage layout ------------------------------------------
# Assert resolved host paths, not just textual YAML. An accidental named volume
# would keep the files out of Arcane's Project Workspace.
if ADMIN_PASSWORD=compose-check-password docker compose --env-file /dev/null \
    config --format json >"$scratch/mounts.json" 2>"$scratch/mounts.err" &&
    python3 - "$scratch/mounts.json" "$root" <<'PY'
import json
import pathlib
import sys

config = json.loads(pathlib.Path(sys.argv[1]).read_text())
root = pathlib.Path(sys.argv[2])
mounts = {m["target"]: m for m in config["services"]["conan"]["volumes"]}
for target, directory in (("/conanexiles", "server-files"), ("/wine", "wine"), ("/backups", "backups")):
    mount = mounts[target]
    assert mount["type"] == "bind", mount
    assert pathlib.Path(mount["source"]) == root / directory, mount
    # The Compose specification defaults this to true. Some Compose versions
    # omit the default from rendered JSON. An explicit false still fails.
    assert mount.get("bind", {}).get("create_host_path", True) is True, mount
assert not config.get("volumes"), config.get("volumes")
assert config["name"] == "conanexileslegacy", config["name"]
assert "MOD_IDS" not in config["services"]["conan"]["environment"]
# The optional env_file must not make .env mandatory.
assert all(not e.get("required", True) for e in config["services"]["conan"].get("env_file", [])), config["services"]["conan"].get("env_file")
PY
then
    ok "canonical Compose creates project-relative bind mount directories"
else
    bad "canonical Compose storage is not project-relative"
    cat "$scratch/mounts.err"
fi

# ---- the reference file, edited the way the comments say -------------------
# Each scenario uncomments lines of the real docker-compose.yml (and edits
# values where the comments ask) and renders it with `docker compose config`,
# so the annotations themselves are what is tested.
variant() {
    # variant OUT NAME=VALUE... : uncomment each NAME and set its value. A name
    # starting with "-" uncomments the list entry containing that text instead.
    local out="$1"
    shift
    python3 - "$source_root/docker-compose.yml" "$out" "$@" <<'PY'
import re
import sys
from pathlib import Path

text = Path(sys.argv[1]).read_text()
for spec in sys.argv[3:]:
    if spec.startswith("-"):
        needle = spec[1:]
        pattern = re.compile(r"^(\s+)# (- .*" + re.escape(needle) + r".*)$", re.M)
        text, count = pattern.subn(r"\1\2", text)
    elif spec.startswith("!"):
        name = spec[1:]
        pattern = re.compile(r"^(\s+)(" + re.escape(name) + r": .*)$", re.M)
        text, count = pattern.subn(r"\1# \2", text)
    else:
        name, _, value = spec.partition("=")
        pattern = re.compile(r"^(\s+)(?:# )?" + re.escape(name) + r": .*$", re.M)
        text, count = pattern.subn(lambda m: f"{m.group(1)}{name}: {value}", text)
    if count != 1:
        raise SystemExit(f"{spec}: expected exactly one line in docker-compose.yml, found {count}")
Path(sys.argv[2]).write_text(text)
PY
}

render() {
    # render FILE JSON_OUT [env...]: the file lives in its own directory with
    # no .env (env_file resolves .env next to the Compose file), and no
    # interpolation file either, so only the file and the given variables decide.
    local file="$1" json="$2"
    shift 2
    (cd "$(dirname "$file")" && env -u ADMIN_PASSWORD "$@" docker compose --env-file /dev/null -p scenario \
        -f "$file" config --format json >"$json" 2>"$scratch/render.err")
}

scenario() {
    # scenario NAME PYTHON_ASSERTIONS FILE [env...]
    local name="$1" check="$2" file="$3"
    shift 3
    if render "$file" "$scratch/scenario.json" "$@" &&
        python3 -c "import json, sys
svc = json.load(open(sys.argv[1]))['services']['conan']
env = svc.get('environment', {})
ports = svc.get('ports', [])
vols = {v['target']: v for v in svc.get('volumes', [])}
$check" "$scratch/scenario.json" 2>"$scratch/assert.err"; then
        ok "$name"
    else
        bad "$name"
        sed 's/^/     /' "$scratch/render.err" "$scratch/assert.err" 2>/dev/null | tail -6
    fi
}

mkdir -p "$scratch/scenario"
ref="$scratch/scenario/docker-compose.yml"
pw=ADMIN_PASSWORD=compose-check-password

cp "$source_root/docker-compose.yml" "$ref"
scenario "vanilla: only the essentials reach the container" \
    "assert set(env) == {'ADMIN_PASSWORD','SERVER_NAME','SERVER_PASSWORD','MAX_PLAYERS','TZ','GAME_PORT','PINGER_PORT','QUERY_PORT','PUID','PGID','STOP_GRACE_SECONDS'}, sorted(env)
assert env['SERVER_PASSWORD'] == '' and env['GAME_PORT'] == '7777' and env['PINGER_PORT'] == '7778' and env['QUERY_PORT'] == '27015'
assert [(p['published'], p['target'], p['protocol']) for p in ports] == [('7777', 7777, 'udp'), ('7778', 7778, 'udp'), ('27015', 27015, 'udp')], ports
assert svc['platform'] == 'linux/amd64' and svc['init'] is True and 'build' not in svc
assert svc['stop_grace_period'] == '3m0s' or svc['stop_grace_period'] in ('180s', '3m'), svc['stop_grace_period']" \
    "$ref" "$pw"
expect_fail "vanilla: refuses to render without ADMIN_PASSWORD" render "$ref" "$scratch/x.json"

variant "$ref" "ADMIN_PASSWORD='S3cret-\$\$value'"
# `config` prints the value re-escaped; a container created from it receives
# 'S3cret-$value' (checked with `docker compose create` + `docker inspect`).
scenario "literal ADMIN_PASSWORD with \$\$ needs no shell variable and keeps one literal \$" \
    "assert env['ADMIN_PASSWORD'] == 'S3cret-\$\$value', env['ADMIN_PASSWORD']" "$ref"

variant "$ref" 'MOD_IDS="880454836,3457964462"'
scenario "modded: MOD_IDS uncommented as documented" \
    "assert env['MOD_IDS'] == '880454836,3457964462'" "$ref" "$pw"
variant "$ref" 'MOD_IDS=""'
scenario "explicit empty MOD_IDS reaches the runtime as empty (vanilla, cache kept)" \
    "assert env['MOD_IDS'] == ''" "$ref" "$pw"
variant "$ref" 'MOD_COLLECTION_ID="3051482503"'
scenario "collection: MOD_COLLECTION_ID alone, no MOD_IDS" \
    "assert env['MOD_COLLECTION_ID'] == '3051482503' and 'MOD_IDS' not in env" "$ref" "$pw"
variant "$ref" 'MOD_IDS="880454836"' 'MOD_LOCK_FILE="/conanexiles/conand/mod-locks/example.json"'
scenario "lock: MOD_LOCK_FILE with the matching MOD_IDS" \
    "assert env['MOD_LOCK_FILE'].startswith('/conanexiles/') and env['MOD_IDS'] == '880454836'" "$ref" "$pw"

variant "$ref" 'RCON_ENABLED="true"' 'RCON_PASSWORD_FILE="/run/secrets/rcon-password"' \
    'DISCORD_WEBHOOK_URL_FILE="/run/secrets/discord-webhook"' -./secrets:/run/secrets:ro -127.0.0.1:25575:25575/tcp
scenario "secrets: read-only secrets mount, *_FILE inputs, loopback-only RCON" \
    "assert vols['/run/secrets']['read_only'] is True, vols['/run/secrets']
assert env['RCON_PASSWORD_FILE'] == '/run/secrets/rcon-password' and 'RCON_PASSWORD' not in env
tcp = [p for p in ports if p['protocol'] == 'tcp']
assert tcp == [dict(tcp[0], host_ip='127.0.0.1', target=25575)], tcp" "$ref" "$pw"

cp "$source_root/docker-compose.yml" "$ref"
scenario "custom ports: game, pinger = game + 1, distinct query port" \
    "assert env['GAME_PORT'] == '7800' and env['PINGER_PORT'] == '7801' and env['QUERY_PORT'] == '27016'
assert sorted((p['published'], p['target']) for p in ports) == [('27016', 27016), ('7800', 7800), ('7801', 7801)], ports" \
    "$ref" "$pw" GAME_PORT=7800 PINGER_PORT=7801 QUERY_PORT=27016

variant "$ref" 'BACKUP_REMOTE_ENABLED="true"' 'BACKUP_REMOTE_ENDPOINT="https://s3.example.com"' \
    'BACKUP_REMOTE_BUCKET="conan-backups"' 'BACKUP_REMOTE_PREFIX="conan/legacy-main"' \
    'BACKUP_REMOTE_ACCESS_KEY_FILE="/run/secrets/s3-access-key"' 'BACKUP_REMOTE_SECRET_KEY_FILE="/run/secrets/s3-secret-key"' \
    'BACKUP_ENCRYPTION_ENABLED="true"' 'BACKUP_ENCRYPTION_RECIPIENT_FILE="/run/secrets/age-recipient.txt"' \
    'METRICS_ENABLED="true"' 'METRICS_BIND="0.0.0.0"' -127.0.0.1:9109:9109/tcp -./secrets:/run/secrets:ro \
    'RESOURCE_DISK_WARN_PERCENT="10"' 'LOG_LEVEL="debug"' 'DISCORD_EVENTS="ready,update,crash"'
scenario "optional subsystems: S3 + encryption + loopback metrics + warnings" \
    "assert env['BACKUP_REMOTE_ENABLED'] == 'true' and env['METRICS_BIND'] == '0.0.0.0'
assert [p['host_ip'] for p in ports if p['protocol'] == 'tcp'] == ['127.0.0.1'], ports" "$ref" "$pw"
rm -f "$ref"

# The runtime itself accepts the uncommented examples: render the subsystem
# scenario's environment and validate it with the real settings loader.
variant "$ref" 'MOD_IDS="880454836"' 'BACKUP_REMOTE_ENABLED="true"' 'BACKUP_REMOTE_ENDPOINT="https://s3.example.com"' \
    'BACKUP_REMOTE_BUCKET="conan-backups"' 'BACKUP_REMOTE_PREFIX="conan/legacy-main"' \
    'METRICS_ENABLED="true"' 'METRICS_BIND="0.0.0.0"' 'RCON_ENABLED="true"' "RCON_PASSWORD='rcon-check-password'" \
    'CONANEXILES_ServerSettings_ServerSettings_ClanMaxSize="10"'
if render "$ref" "$scratch/runtime.json" "$pw" && PYTHONPATH="$source_root/src" python3 - "$scratch/runtime.json" <<'PY'
import json
import sys

from cond.envcfg import load_settings

env = json.load(open(sys.argv[1]))["services"]["conan"]["environment"]
env.update(AWS_ACCESS_KEY_ID="x", AWS_SECRET_ACCESS_KEY="y")  # credentials come from secrets in real use
settings = load_settings(env)
assert settings.metrics.enabled and settings.rcon_enabled and settings.mods.ids == (880454836,), settings
PY
then
    ok "the runtime accepts the uncommented reference examples"
else
    bad "the runtime rejects an uncommented reference example"
fi
rm -f "$ref"

# ---- an existing project .env keeps working --------------------------------
# env_file is optional: present, its variables reach the container (including
# presence-sensitive ones such as MOD_IDS); absent, nothing is required.
printf 'MOD_IDS=111111222,333333444\n' >> .env
if docker compose config --format json 2>"$scratch/legacy.err" | python3 -c '
import json, sys
env = json.load(sys.stdin)["services"]["conan"]["environment"]
assert env["MOD_IDS"] == "111111222,333333444", env.get("MOD_IDS")'; then
    ok "an existing project .env reaches the container through the optional env_file"
else
    bad "a project .env no longer reaches the container"
    sed 's/^/     /' "$scratch/legacy.err" | tail -5
fi

# ---- Portainer files ------------------------------------------------------
expect_ok "deploy/portainer/stack.yml (with password)" \
    env ADMIN_PASSWORD=compose-check-password docker compose -f deploy/portainer/stack.yml config --quiet
expect_fail "deploy/portainer/stack.yml refuses to render without a password" \
    env -u ADMIN_PASSWORD docker compose -f deploy/portainer/stack.yml config --quiet
expect_ok "deploy/portainer/stack.build.yml (with password)" \
    env ADMIN_PASSWORD=compose-check-password docker compose -f deploy/portainer/stack.build.yml config --quiet

# ---- advanced examples ----------------------------------------------------
for profile in dedicated shared constrained; do
    expect_ok "examples/resource-profiles/$profile.yml" \
        env ADMIN_PASSWORD=compose-check-password docker compose -f "examples/resource-profiles/$profile.yml" config --quiet
    expect_fail "examples/resource-profiles/$profile.yml refuses to render without a password" \
        env -u ADMIN_PASSWORD docker compose -f "examples/resource-profiles/$profile.yml" config --quiet
done
expect_ok "docs/development/acceptance/compose.yml" \
    env ADMIN_PASSWORD=compose-check-password "$acceptance_image" docker compose -f docs/development/acceptance/compose.yml config --quiet
expect_fail "acceptance compose refuses to render without a password" \
    env -u ADMIN_PASSWORD "$acceptance_image" docker compose -f docs/development/acceptance/compose.yml config --quiet
expect_fail "acceptance compose requires an explicit image" \
    env -u CONAND_ACCEPTANCE_IMAGE ADMIN_PASSWORD=compose-check-password docker compose -f docs/development/acceptance/compose.yml config --quiet
for dir in examples/bind-mount examples/modded examples/multi-instance \
    examples/s3-offsite examples/metrics; do
    # Deterministic env: base defaults, then the example's own values, then a
    # throwaway password, so a developer's local .env can never mask a broken
    # example.
    cp .env.example "$dir/.env"
    if [ -f "$dir/.env.example" ]; then
        cat "$dir/.env.example" >> "$dir/.env"
    fi
    printf 'ADMIN_PASSWORD=%s\n' "compose-check-password" >> "$dir/.env"
    expect_ok "$dir/docker-compose.yml" \
        docker compose --env-file "$dir/.env" -f "$dir/docker-compose.yml" config --quiet
done

# Overlay examples are not standalone stacks: they refine the canonical file.
expect_ok "examples/resource-limits overlay" \
    docker compose -f docker-compose.yml -f examples/resource-limits/docker-compose.yml config --quiet

# ---- inspect the effective control-plane exposure -------------------------
private=1
for file in docker-compose.yml deploy/portainer/stack.yml deploy/portainer/stack.build.yml \
    docs/development/acceptance/compose.yml \
    examples/bind-mount/docker-compose.yml examples/modded/docker-compose.yml \
    examples/multi-instance/docker-compose.yml examples/s3-offsite/docker-compose.yml \
    examples/metrics/docker-compose.yml examples/resource-profiles/constrained.yml \
    examples/resource-profiles/shared.yml examples/resource-profiles/dedicated.yml; do
    environment=/dev/null
    if [[ -f "$(dirname "$file")/.env" && "$(dirname "$file")" != "." ]]; then
        environment="$(dirname "$file")/.env"
    fi
    if ! env ADMIN_PASSWORD=compose-check-password "$acceptance_image" docker compose --env-file "$environment" -f "$file" \
        config --format json >"$scratch/services.json" || ! python3 - "$scratch/services.json" "$image" "$file" <<'PY_CHECK'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    services = json.load(handle)["services"]

for service in services.values():
    if not any(mount["target"] == "/conanexiles" for mount in service.get("volumes", [])):
        continue
    canonical, template = sys.argv[2:]
    reference = service["image"]
    if "build" in service:
        assert reference == canonical.rsplit("/", 1)[1] + ":local", reference
    elif template == "docs/development/acceptance/compose.yml":
        assert reference == canonical + "@sha256:" + "0" * 64, reference
    else:
        assert reference == canonical + ":latest", reference
    env = service.get("environment", {})
    control_ports = {int(env.get("RCON_PORT", 25575)), int(env.get("METRICS_PORT", 9109))}
    assert service.get("network_mode") != "host", "host networking bypasses port privacy"
    for port in service.get("ports", []):
        assert port["protocol"] != "tcp" or port["target"] not in control_ports, port
PY_CHECK
    then
        private=0
        printf '     %s has an invalid image reference or control-plane binding\n' "$file"
    fi
done
if [ "$private" = 1 ]; then
    ok "shipped Compose templates use canonical image names and keep game RCON and metrics unpublished"
else
    bad "a shipped Compose template uses an unexpected image or exposes a private game listener"
fi

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
