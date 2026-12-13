#!/bin/bash
# Root-only preparation, then drop privileges and hand over to the runtime.
#
# This script is the only part of the container that runs as root. It does four
# things and nothing else:
#   1. applies TZ so the process sees the operator's timezone,
#   2. maps the `conan` user onto PUID/PGID,
#   3. adopts ownership of the mounted volumes *once*, narrowly scoped to the
#      three mount points (never a blind recursive chmod),
#   4. proves the target user can write, then execs the runtime as that user.
set -euo pipefail

log() { printf '%s INFO  entrypoint: %s\n' "$(date -Iseconds)" "$*" >&2; }
fail() {
    local message="$1"
    local code="${2:-78}"
    printf '%s ERROR entrypoint: %s\n' "$(date -Iseconds)" "$message" >&2
    exit "$code"
}

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

# A container that already runs unprivileged cannot do any of the setup below.
if [[ "$(id -u)" -ne 0 ]]; then
    log "running as uid $(id -u); skipping ownership setup"
    exec /usr/local/bin/conand "$@"
fi

[[ "$PUID" =~ ^[0-9]+$ ]] || fail "PUID must be numeric, got '$PUID'"
[[ "$PGID" =~ ^[0-9]+$ ]] || fail "PGID must be numeric, got '$PGID'"
(( PUID > 0 )) || fail "PUID=0 would run the game as root; set PUID to an unprivileged id"
(( PGID > 0 )) || fail "PGID=0 would run the game as root; set PGID to an unprivileged id"
(( PUID < 4294967295 )) || fail "PUID is out of range"
(( PGID < 4294967295 )) || fail "PGID is out of range"

# ---- timezone -------------------------------------------------------------
if [[ -n "${TZ:-}" ]]; then
    zone="$(realpath -e -- "/usr/share/zoneinfo/${TZ}" 2>/dev/null || true)"
    if [[ "$zone" == /usr/share/zoneinfo/* && -f "$zone" ]]; then
        ln -snf "$zone" /etc/localtime
        printf '%s\n' "$TZ" > /etc/timezone
    else
        log "TZ '${TZ}' is not in the image timezone database; keeping UTC"
        export TZ=UTC
    fi
fi

# ---- user mapping ---------------------------------------------------------
if ! id conan >/dev/null 2>&1; then
    fail "the image is missing the 'conan' user; rebuild the image"
fi
if [[ "$(id -g conan)" != "$PGID" ]]; then
    groupmod --non-unique --gid "$PGID" conan
fi
if [[ "$(id -u conan)" != "$PUID" ]]; then
    # usermod otherwise walks the old home as root when changing the UID.
    usermod --home /var/empty/conand conan
    usermod --non-unique --uid "$PUID" --gid "$PGID" conan
    usermod --home /home/conan conan
fi

for path in /conanexiles /wine /backups /opt/steamcmd /run/conand /home/conan; do
    [[ ! -L "$path" ]] || fail "$path must not be a symbolic link"
    mkdir -p -- "$path" || fail "cannot prepare $path"
done

# Keep root control data on the container filesystem. The service account
# owns the game volume and adopts the legacy runtime layout after privilege drop.
owner_dir=/var/lib/conand-ownership
if [[ -L "$owner_dir" || ( -e "$owner_dir" && ! -d "$owner_dir" ) ]]; then
    fail "invalid ownership bookkeeping directory"
fi
if [[ ! -d "$owner_dir" ]]; then
    mkdir -m 0700 -- "$owner_dir" || fail "cannot create ownership bookkeeping"
fi
[[ "$(stat -c '%u:%a' -- "$owner_dir")" == 0:700 ]] || fail "ownership bookkeeping must be root-owned and private"

# Adopt a mount once per container and UID/GID mapping. A recreated container
# scans its mounts again before trusting a marker from its own filesystem.
#
# Note: Docker re-populates an *empty* named volume from the image on every
# container start, which resets the directory's owner to the image uid. An empty
# /backups therefore looks un-adopted at each start; the check below notices and
# re-applies a cheap chown of an empty directory.
adopt_ownership() {
    local path="$1"
    local want="$PUID:$PGID"
    local actual recorded
    actual="$(stat -c '%u:%g' "$path" 2>/dev/null || echo unknown)"
    local marker="$owner_dir/${path##*/}"
    recorded=""
    if [[ -f "$marker" ]]; then
        read -r recorded < "$marker" || true
    fi

    if [[ "$actual" == "$want" ]]; then
        if [[ "$path" == "/opt/steamcmd" ]]; then
            # Container-local directory: ownership never survives a restart, but
            # it is small and freshly correct in every new container.
            return 0
        fi
        if [[ "$recorded" == "$want" ]]; then
            log "ownership of $path already $want"
            return 0
        fi
    fi

    log "adopting ownership of $path -> $want"
    # Do not cross into nested mounts, follow links, or change an inode shared
    # by hard links. execdir anchors each ownership change in its directory.
    if ! find -P "$path" -xdev \( -type d -o \( -type f -links 1 \) \) \
        \( ! -uid "$PUID" -o ! -gid "$PGID" \) -execdir chown -h -- "$want" '{}' +; then
        fail "cannot change ownership of $path; for externally managed network volumes set SKIP_OWNERSHIP_FIX=true"
    fi
    local temporary
    temporary="$(mktemp "$owner_dir/.ownership.XXXXXXXX")"
    printf '%s\n' "$want" > "$temporary"
    mv -fT -- "$temporary" "$marker"
}

ensure_writable() {
    local path="$1"
    if setpriv --reuid="$PUID" --regid="$PGID" --init-groups -- test -w "$path"; then
        return 0
    fi
    fail "$path is not writable by $PUID:$PGID — check mount permissions and SKIP_OWNERSHIP_FIX (see docs/migration.md)"
}

# Validate every top-level path before privileged setup.
for path in /conanexiles /wine /backups /opt/steamcmd /run/conand /home/conan; do
    [[ -d "$path" && ! -L "$path" ]] || fail "$path must be a directory and must not be a symbolic link"
done
chown -h -- "$PUID:$PGID" /run/conand /home/conan || fail "cannot prepare the container-local runtime or home directory"
adopt_ownership /opt/steamcmd

skip_ownership_fix="${SKIP_OWNERSHIP_FIX:-false}"
if [[ "${skip_ownership_fix,,}" =~ ^(1|true|yes|on)$ ]]; then
    log "SKIP_OWNERSHIP_FIX is set; leaving volume ownership untouched"
else
    for path in /conanexiles /wine /backups; do
        adopt_ownership "$path"
    done
fi

for path in /conanexiles /wine /backups /opt/steamcmd /home/conan /run/conand; do
    ensure_writable "$path"
done

export HOME=/home/conan
export TZ="${TZ:-UTC}"
log "starting as uid=$PUID gid=$PGID tz=$TZ"
exec setpriv --reuid="$PUID" --regid="$PGID" --init-groups --inh-caps=-all -- /usr/local/bin/conand "$@"
