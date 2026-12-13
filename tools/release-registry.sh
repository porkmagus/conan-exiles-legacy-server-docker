#!/usr/bin/env bash
# Shared digest and immutable-tag checks. The dry run uses a loopback registry.
set -euo pipefail

mode="$1"
ref="$2"
digest="${3:-}"
tls="${REGISTRY_TLS_VERIFY:-true}"
output="$(mktemp)"

digest_of() {
    local sum
    sum="$(sha256sum < "$1")"
    printf 'sha256:%s\n' "${sum%% *}"
}

if [[ "$mode" == copy ]]; then
    source="$digest"
    digest="${source##*@}"
    skopeo copy --all --preserve-digests --src-tls-verify="$tls" --dest-tls-verify="$tls" \
        "docker://$source" "docker://$ref"
    mode=verify
fi

# An explicit Registry manifest-unknown response is the only safe absence.
# Generic "not found" also appears in errors that say nothing about this tag.
error="$(mktemp)"
trap 'rm -f "$output" "$error"' EXIT
found=false
if skopeo inspect --raw --tls-verify="$tls" "docker://$ref" >"$output" 2>"$error"; then
    found=true
fi

case "$mode" in
    verify)
        if [[ "$found" != true || "$(digest_of "$output")" != "$digest" ]]; then
            echo "Could not verify $ref at the expected digest $digest" >&2
            exit 1
        fi
        ;;
    vacant|stable)
        if [[ "$found" == true ]]; then
            if [[ "$mode" == stable && "$(digest_of "$output")" == "$digest" ]]; then
                printf 'unchanged\n'
                exit 0
            fi
            echo "$ref already exists at $(digest_of "$output"); version tags are immutable" >&2
            exit 1
        fi
        if ! grep -qi 'manifest unknown' "$error"; then
            echo "Could not establish that $ref is absent; refusing to write the tag" >&2
            exit 1
        fi
        printf 'vacant\n'
        ;;
    *)
        echo "Unknown registry check: $mode" >&2
        exit 2
        ;;
esac
