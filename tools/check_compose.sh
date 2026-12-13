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
assert "MOD_IDS" not in config["services"]["conan"]["environment"]
PY
then
    ok "canonical Compose creates project-relative bind mount directories"
else
    bad "canonical Compose storage is not project-relative"
    cat "$scratch/mounts.err"
fi

# ---- legacy .env deployments keep working --------------------------------
# The documented migration is to uncomment `env_file: - .env`. That path must
# still inject presence-sensitive settings, which the canonical file leaves
# commented out on purpose.
legacy_overlay="$root/.envfile-legacy.test.yml"
cat > "$legacy_overlay" <<'YAML'
services:
  conan:
    env_file:
      - .env
YAML
printf 'MOD_IDS=111111222,333333444\n' >> .env
if docker compose -f docker-compose.yml -f "$legacy_overlay" config 2>"$scratch/legacy.err" \
    | grep -q 'MOD_IDS: 111111222,333333444'; then
    ok "the documented env_file overlay still injects presence-sensitive .env values"
else
    bad "the documented env_file overlay does not inject .env values"
    sed 's/^/     /' "$scratch/legacy.err" | tail -5
fi
rm -f "$legacy_overlay"

# Quoted empty is a deliberate vanilla selection and must survive rendering.
cat > "$legacy_overlay" <<'YAML'
services:
  conan:
    environment:
      MOD_IDS: ""
YAML
if ADMIN_PASSWORD=compose-check-password docker compose --env-file /dev/null \
    -f docker-compose.yml -f "$legacy_overlay" config --format json >"$scratch/empty.json" &&
    python3 -c 'import json, sys; assert json.load(sys.stdin)["services"]["conan"]["environment"]["MOD_IDS"] == ""' \
        <"$scratch/empty.json"; then
    ok "explicit empty MOD_IDS is passed through to the runtime"
else
    bad "explicit empty MOD_IDS did not survive Compose rendering"
fi
rm -f "$legacy_overlay"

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
    env ADMIN_PASSWORD=compose-check-password docker compose -f docs/development/acceptance/compose.yml config --quiet
expect_fail "acceptance compose refuses to render without a password" \
    env -u ADMIN_PASSWORD docker compose -f docs/development/acceptance/compose.yml config --quiet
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

# ---- interpolation: custom ports reach the published mappings -------------
custom="$scratch/custom.yml"
if GAME_PORT=7800 PINGER_PORT=7801 QUERY_PORT=27016 docker compose config >"$custom" 2>"$scratch/err"; then
    if grep -q 'published: "7800"' "$custom" && grep -q 'published: "7801"' "$custom"; then
        ok "custom GAME_PORT/PINGER_PORT interpolate into the port mappings"
    else
        bad "custom ports did not reach the published mappings"
    fi
else
    bad "custom port interpolation failed"
    sed 's/^/     /' "$scratch/err" | tail -5
fi

# ---- inspect the effective control-plane exposure -------------------------
private=1
for file in docker-compose.yml deploy/portainer/stack.yml deploy/portainer/stack.build.yml \
    examples/bind-mount/docker-compose.yml examples/modded/docker-compose.yml \
    examples/multi-instance/docker-compose.yml examples/s3-offsite/docker-compose.yml \
    examples/metrics/docker-compose.yml examples/resource-profiles/constrained.yml \
    examples/resource-profiles/shared.yml examples/resource-profiles/dedicated.yml; do
    environment=/dev/null
    if [[ -f "$(dirname "$file")/.env" && "$(dirname "$file")" != "." ]]; then
        environment="$(dirname "$file")/.env"
    fi
    if ! ADMIN_PASSWORD=compose-check-password docker compose --env-file "$environment" -f "$file" \
        config --format json >"$scratch/services.json" || ! python3 - "$scratch/services.json" <<'PY_CHECK'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    services = json.load(handle)["services"]

for service in services.values():
    if "conanexileslegacy" not in service.get("image", "") and not any(
        mount["target"] == "/conanexiles" for mount in service.get("volumes", [])
    ):
        continue
    env = service.get("environment", {})
    control_ports = {int(env.get("RCON_PORT", 25575)), int(env.get("METRICS_PORT", 9109))}
    assert service.get("network_mode") != "host", "host networking bypasses port privacy"
    for port in service.get("ports", []):
        assert port["protocol"] != "tcp" or port["target"] not in control_ports, port
PY_CHECK
    then
        private=0
        printf '     %s has an invalid resolved RCON or metrics binding\n' "$file"
    fi
done
if [ "$private" = 1 ]; then
    ok "shipped Compose templates keep game RCON and metrics unpublished"
else
    bad "a shipped Compose template exposes a private game listener"
fi

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
