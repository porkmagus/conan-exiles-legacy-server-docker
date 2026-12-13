# shellcheck shell=bash
# Installs the Legacy server and checks for a new Legacy build on every start.

LATEST='' # build id Steam currently publishes for the Legacy branch

steamcmd() { # SECONDS COMMAND...
  local limit=$1
  shift
  run timeout -k 30 "$limit" "$STEAMCMD" +@NoPromptForPassword 1 +@sSteamCmdForcePlatformType windows "$@" +quit
}

query_latest_build() {
  local attempt output
  output=$(mktemp) || die "Cannot write to /tmp"
  for attempt in 1 2 3; do
    rm -f "$HOME/Steam/appcache/appinfo.vdf" # always ask Steam, never SteamCMD's own cache
    steamcmd 180 +login anonymous +app_info_update 1 +app_info_print 443030 >"$output" 2>&1
    if LATEST=$(helper branch-build <"$output"); then
      rm -f "$output"
      return 0
    fi
    ((attempt == 3)) || run sleep 5
  done
  rm -f "$output"
  return 1
}

# Prints the installed build id if this is a complete, verified Legacy install.
verified_build() {
  local build
  build=$(helper installed-build "$MANIFEST" 2>/dev/null) || return 1
  [[ -s $EXE && $(cat "$VERIFIED" 2>/dev/null) == "$build" ]] && echo "$build"
}

check_server() {
  local build
  build=$(verified_build) || build=''
  if [[ $build ]] && ! is_true AUTO_UPDATE; then
    log "Server: starting build $build without an update check (AUTO_UPDATE=false)."
    return
  fi
  log "Server: asking Steam for the current Legacy build."
  if ! query_latest_build; then
    [[ $build ]] || die "Server: Steam could not be asked for the Legacy build, and there is no verified installation to start."
    warn "Server: the update check did NOT complete. Starting the verified build $build, which may be out of date."
  elif [[ $build == "$LATEST" ]]; then
    log "Server: build $build is current."
  else
    install_server "${build:-none}"
  fi
}

install_server() { # CURRENT_BUILD
  local attempt free minimum=6144
  [[ $1 == none ]] || minimum=5120
  free=$(free_mib "$GAME")
  ((free >= minimum)) || die "Server: only $free MiB free for $GAME; the download needs at least $minimum MiB."
  if [[ $1 != none ]] && is_true BACKUP_ENABLED; then
    make_backup update || die "Server: the backup before the update failed; the server was not changed."
  fi
  log "Server: installing Legacy build $LATEST (installed: $1). The first download is several gigabytes."
  rm -f "$VERIFIED" # from here on the files are unverified until Steam has finished
  for attempt in 1 2 3; do
    steamcmd 21600 +@ShutdownOnFailedCommand 1 +force_install_dir "$GAME" +login anonymous \
      +app_update 443030 -beta conan-exiles-legacy validate
    if [[ $(helper installed-build "$MANIFEST") == "$LATEST" && -s $EXE ]]; then
      echo "$LATEST" >"$VERIFIED" || die "Cannot write $VERIFIED"
      log "Server: Legacy build $LATEST is installed and verified."
      return
    fi
    warn "Server: attempt $attempt of 3 did not complete build $LATEST."
    ((attempt == 3)) || run sleep 10
  done
  die "Server: Legacy build $LATEST could not be installed. The next start resumes the download."
}
