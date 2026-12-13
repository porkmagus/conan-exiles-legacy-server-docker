#!/usr/bin/env bash
# Exercise the release registry checks and byte-preserving copy on loopback.
set -euo pipefail

root="$(cd "$(dirname "$0")" && pwd)"
work="$(mktemp -d)"
container="conan-release-dry-run-${work##*.}"
image=""
cleanup() {
    docker rm -f "$container" >/dev/null 2>&1 || true
    if [[ -n "$image" ]]; then
        docker image rm "${image}:1.0.0-rc.1" "${image}:1.0.0-rc.2" >/dev/null 2>&1 || true
    fi
    rm -rf "$work"
}
trap cleanup EXIT

# Use a random loopback port. Never replace an existing test or registry.
docker run -d --rm --name "$container" -p '127.0.0.1::5000' registry:2 >/dev/null
registry="$(docker port "$container" 5000/tcp)"
image="${registry}/conan-exiles-legacy-server-docker-dryrun"
for _ in $(seq 1 30); do
    if curl -fsS "http://${registry}/v2/" >/dev/null 2>&1; then
        break
    fi
    sleep 0.5
done
curl -fsS "http://${registry}/v2/" >/dev/null

# Use the same skopeo command and arguments as publication. The test wrapper
# puts the isolated client on Linux loopback and disables registry TLS locally.
cat > "$work/skopeo" <<'EOF'
#!/usr/bin/env bash
exec docker run --rm --network host quay.io/skopeo/stable:latest "$@"
EOF
chmod +x "$work/skopeo"
export PATH="$work:$PATH"
export REGISTRY_TLS_VERIFY=false

guard() { "$root/release-registry.sh" "$@"; }
build_image() {
    local tag="$1" content="$2"
    printf 'FROM scratch\nCOPY payload /payload\n' >"$work/Dockerfile"
    printf '%s\n' "$content" >"$work/payload"
    docker build -q -t "$tag" -f "$work/Dockerfile" "$work" >/dev/null
    docker push -q "$tag" >/dev/null
}
digest_of() {
    local sum
    sum="$(skopeo inspect --raw --tls-verify=false "docker://$1" | sha256sum)"
    printf 'sha256:%s\n' "${sum%% *}"
}
expect_refusal() {
    if guard "$@"; then
        printf 'Guard incorrectly accepted %s\n' "$*" >&2
        exit 1
    fi
}

rc="${image}:1.0.0-rc.1"
other="${image}:1.0.0-rc.2"
stable="${image}:1.0.0"
latest="${image}:latest"

[[ "$(guard vacant "$rc")" == vacant ]]
echo 'ok candidate tag explicitly absent'
build_image "$rc" 'release candidate one'
digest="$(digest_of "$rc")"
guard verify "$rc" "$digest"
echo 'ok exact candidate digest'
expect_refusal vacant "$rc"
echo 'ok existing candidate tag is immutable'
build_image "$other" 'a different build'
other_digest="$(digest_of "$other")"
expect_refusal verify "$rc" "$other_digest"
echo 'ok candidate with wrong digest refused'
[[ "$(guard stable "$stable" "$digest")" == vacant ]]
guard copy "$stable" "${image}@${digest}"
[[ "$(guard stable "$stable" "$digest")" == unchanged ]]
echo 'ok stable copy keeps the exact digest and retry is idempotent'
expect_refusal stable "$stable" "$other_digest"
guard verify "$stable" "$digest"
echo 'ok conflicting stable digest refused and old target retained'
guard copy "$latest" "${image}@${digest}"
guard verify "$latest" "$digest"
echo 'ok latest points to the same digest'
docker stop "$container" >/dev/null
expect_refusal vacant "$other"
echo 'ok registry outage was not treated as tag absence'
