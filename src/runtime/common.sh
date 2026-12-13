# shellcheck shell=bash disable=SC2034
# Paths, logging and interruptible child processes. Sourced by `conan`.

GAME=/home/steam/server-files # same layout as the Enhanced (Broccoli) image
SAVED=$GAME/ConanSandbox/Saved
CONFIG=$SAVED/Config/WindowsServer
MODS_DIR=$GAME/ConanSandbox/Mods
EXE=$GAME/ConanSandbox/Binaries/Win64/ConanSandboxServer-Win64-Shipping.exe
MANIFEST=$GAME/steamapps/appmanifest_443030.acf
VERIFIED=$GAME/.legacy-build # build id of the last verified install; delete it to force a full validation
STAGING=$GAME/.staging       # downloads and half-finished mod changes, never read by the game
STEAMCMD=/opt/steamcmd/steamcmd.sh

RETRY_DELAY='' # set by `start`: a failed start waits before exiting, so Docker does not hammer Steam
STOPPING=''    # set once Docker asked us to stop
SIGNALED=''
CHILD=''

log() { printf '%(%Y-%m-%d %H:%M:%S)T %s\n' -1 "$*" >&2; }
warn() { log "WARNING: $*"; }
die() {
  log "ERROR: $*"
  if [[ $RETRY_DELAY && ! $STOPPING ]]; then
    log "Not starting the server. Exiting in ${RETRY_DELAY}s; Docker's restart policy decides what happens next."
    sleep "$RETRY_DELAY" &
    wait $!
  fi
  exit 1
}

helper() { python3 -I /opt/conan/helper.py "$@"; }

# Free space on the filesystem of $1, in MiB.
free_mib() { df -Pk -- "$1" | awk 'NR == 2 { print int($4 / 1024) }'; }

# Signal a process group and wait up to $3 seconds for its leader to go.
end_group() { # PID SIGNAL SECONDS
  local deadline=$((SECONDS + $3))
  kill "-$2" -- "-$1" 2>/dev/null
  while kill -0 "$1" 2>/dev/null; do
    ((SECONDS < deadline)) || return 1
    sleep 0.2
  done
}

# Run a long command so that a stop request interrupts it immediately. `set -m`
# gives it its own process group and the default signal handlers.
run() {
  local status=0
  [[ ! $STOPPING ]] || stop_early
  set -m
  "$@" </dev/null 9>&- &
  CHILD=$!
  set +m
  while :; do
    SIGNALED=''
    wait "$CHILD"
    status=$?
    [[ $SIGNALED ]] || break
    end_group "$CHILD" TERM 10 || end_group "$CHILD" KILL 5
  done
  kill -KILL -- "-$CHILD" 2>/dev/null # helpers the command left behind
  CHILD=''
  [[ ! $STOPPING ]] || stop_early
  return "$status"
}

stop_early() {
  log "Stopped before the game was launched."
  exit 0
}
