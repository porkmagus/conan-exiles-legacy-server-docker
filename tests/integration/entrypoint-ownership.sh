#!/bin/bash
# Run the production entrypoint in disposable mounts without Steam or Wine.
set -euo pipefail
image="${1:?pass a local runtime image}"
fixture="$(mktemp -d)"
uid=37121
gid=37122
volume="conand-entrypoint-${fixture##*/}"
volume_created=0

cleanup() {
    if [ "$volume_created" = 1 ]; then
        docker volume rm "$volume" >/dev/null
    fi
    docker run --rm --network none --entrypoint /bin/bash         --mount "type=bind,src=$fixture,dst=/fixture" "$image"         -c 'find /fixture -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +' >/dev/null
    rmdir "$fixture"
}
trap cleanup EXIT

docker run --rm --network none --entrypoint /bin/bash     --mount "type=bind,src=$fixture,dst=/fixture" "$image" -euc '
    mkdir -p /fixture/{server/.conand,wine,backups}
    printf "outside sentinel\n" > /fixture/sentinel
    ln -s /outside/sentinel /fixture/server/.conand/ownership.txt
    ln -s /outside/sentinel /fixture/server/.conand/ownership.txt.tmp
    ln /fixture/sentinel /fixture/server/hardlink
'
mounts=(
    --mount "type=bind,src=$fixture/server,dst=/conanexiles"
    --mount "type=bind,src=$fixture/wine,dst=/wine"
    --mount "type=bind,src=$fixture/backups,dst=/backups"
    --mount "type=bind,src=$fixture,dst=/outside"
)
env_args=(-e "PUID=$uid" -e "PGID=$gid" -e ADMIN_PASSWORD=disposable-fixture-24)

# Opt-out must refuse the inaccessible volumes without changing an owner.
set +e
docker run --rm --network none "${mounts[@]}" "${env_args[@]}" -e SKIP_OWNERSHIP_FIX=TRUE     "$image" config > "$fixture/opt-out.txt" 2>&1
status=$?
set -e
test "$status" = 78
grep -F "SKIP_OWNERSHIP_FIX" "$fixture/opt-out.txt"
test "$(stat -c %u "$fixture/server")" = 0

docker run --rm --network none "${mounts[@]}" "${env_args[@]}" "$image" config > "$fixture/config.json"
test "$(stat -c '%u:%g' "$fixture/server/ConanSandbox/Saved/Config/WindowsServer/ServerSettings.ini")" = "$uid:$gid"
test "$(stat -c '%u:%g' "$fixture/sentinel")" = 0:0
test "$(cat "$fixture/sentinel")" = "outside sentinel"
test -L "$fixture/server/conand/ownership.txt"
test -L "$fixture/server/conand/ownership.txt.tmp"
test -f "$fixture/server/hardlink"
docker run --rm --network none "${mounts[@]}" "${env_args[@]}" -e SKIP_OWNERSHIP_FIX=true     "$image" config > /dev/null
# A new named volume must keep its durable content through a new container.
docker volume create "$volume" >/dev/null
volume_created=1
named_mount=(--mount "type=volume,src=$volume,dst=/conanexiles")
docker run --rm --network none "${named_mount[@]}" "${env_args[@]}" "$image" config > /dev/null
docker run --rm --network none "${named_mount[@]}" --user "$uid:$gid" \
    --entrypoint /bin/bash "$image" -ec '
    test -r /conanexiles/ConanSandbox/Saved/Config/WindowsServer/ServerSettings.ini
    test -O /conanexiles/ConanSandbox/Saved/Config/WindowsServer/ServerSettings.ini
    test -d /conanexiles/conand
'
printf 'Entry point ownership, opt-out, legacy adoption and nonroot config passed\n'
