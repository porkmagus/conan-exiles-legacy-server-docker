# shellcheck shell=bash disable=SC2015,SC2034
# Validates the Compose settings and writes them into the game's INI files.

is_true() { # NAME
  case ${!1:-false} in
    1 | [Tt]rue | TRUE | [Yy]es | YES | [Oo]n | ON) return 0 ;;
    0 | [Ff]alse | FALSE | [Nn]o | NO | [Oo]ff | OFF) return 1 ;;
    *) die "$1 must be true or false, got '${!1}'" ;;
  esac
}

integer() { # NAME DEFAULT MIN MAX
  local value=${!1:-$2}
  if [[ ! $value =~ ^[0-9]{1,9}$ ]] || ((10#$value < $3 || 10#$value > $4)); then
    die "$1 must be a whole number from $3 to $4, got '$value'"
  fi
  printf -v "$1" %d "$((10#$value))"
}

check_settings() {
  local name value
  for name in "${!SERVER_@}" "${!RCON_@}" ADMIN_PASSWORD; do
    [[ ${!name:-} != *[$'\r\n']* ]] || die "$name must not contain a line break"
  done
  integer GAME_PORT 7777 1 65534
  integer QUERY_PORT 27015 1 65535
  integer RCON_PORT 25575 1 65535
  integer MAX_PLAYERS 20 1 200
  integer BACKUP_INTERVAL 21600 300 2592000
  integer BACKUP_RETENTION 7 1 365
  [[ -z ${SERVER_REGION:-} ]] || integer SERVER_REGION 0 0 5
  if ((QUERY_PORT == GAME_PORT || QUERY_PORT == GAME_PORT + 1)); then
    die "QUERY_PORT must differ from GAME_PORT and from GAME_PORT + 1, which the game also uses"
  fi
  if is_true RCON_ENABLED; then
    [[ ${RCON_PASSWORD:-} ]] || die "RCON_ENABLED needs a RCON_PASSWORD"
    if ((RCON_PORT == GAME_PORT || RCON_PORT == GAME_PORT + 1 || RCON_PORT == QUERY_PORT)); then
      die "RCON_PORT must differ from the game and query ports"
    fi
  fi
  for name in XP_MULTIPLIER HARVEST_MULTIPLIER CRAFTING_MULTIPLIER; do
    value=${!name:-}
    [[ -z $value || $value =~ ^[0-9]{1,3}(\.[0-9]{1,6})?$ ]] || die "$name must be a number such as 1.5, got '$value'"
  done
  for name in AUTO_UPDATE BACKUP_ENABLED PVP_ENABLED DROP_ON_DEATH; do is_true "$name" || :; done
  AUTO_UPDATE=${AUTO_UPDATE:-true} BACKUP_ENABLED=${BACKUP_ENABLED:-true}
  [[ -e /usr/share/zoneinfo/${TZ:-UTC} ]] || warn "TZ '$TZ' is unknown; using UTC"
  select_mods
}

# Settings of the pre-2.0 image. Anything that would silently lose protection,
# change the mod list or open a different world stops the start.
check_retired_settings() {
  local name ignored=()
  if is_true BACKUP_REMOTE_ENABLED || is_true BACKUP_ENCRYPTION_ENABLED; then
    die "This image makes local backups only: BACKUP_REMOTE_ENABLED and BACKUP_ENCRYPTION_ENABLED no longer do" \
      "anything. Arrange another offsite copy of ./backups and remove them, or keep the previous image. See docs/upgrading.md."
  fi
  if [[ ! $MODS_MANAGED ]]; then
    for name in MOD_COLLECTION_ID MOD_LOCK_FILE CONANEXILES_MODS; do
      [[ -z ${!name:-} ]] || die "$name is no longer supported. List the same mods in load order in MODS. See docs/upgrading.md."
    done
  fi
  [[ -z ${CONANEXILES_INSTANCENAME:-} ]] ||
    die "CONANEXILES_INSTANCENAME is no longer supported. Its world is in ConanSandbox/$CONANEXILES_INSTANCENAME/Saved;" \
      "move that folder to ConanSandbox/Saved and remove the setting. See docs/upgrading.md."
  for name in "${!CONANEXILES_@}" "${!MAINTENANCE_@}" "${!DISCORD_@}" "${!METRICS_@}" "${!RESOURCE_@}" "${!CRASH_BRAKE_@}" \
    "${!MOD_@}" "${!BACKUP_REMOTE_@}" "${!BACKUP_ENCRYPTION_@}" RESTART_SCHEDULE RESTART_DAYS RCON_PASSWORD_FILE \
    SERVER_PROFILE PINGER_PORT UPDATE_INTERVAL BACKUP_COMPRESSION_LEVEL BACKUP_LOW_PRIORITY SKIP_OWNERSHIP_FIX LOG_FILE \
    LOG_LEVEL SHUTDOWN_TIMEOUT STOP_GRACE_SECONDS STOP_ESCALATION_TIMEOUT STARTUP_TIMEOUT HEALTH_INTERVAL UPDATE_TIMEOUT \
    STEAM_TIMEOUT STEAM_RETRIES DISK_MIN_FREE_GB XVFB_ENABLED; do
    [[ $name == MOD_IDS || -z ${!name:-} ]] || ignored+=("$name")
  done
  ((${#ignored[@]} == 0)) || warn "These settings no longer do anything and can be removed: ${ignored[*]} (docs/upgrading.md)"
}

apply_config() {
  local -A edits=()
  local file
  ini() { edits[$1]+="$2"$'\t'"$3"$'\t'"$4"$'\n'; } # FILE SECTION KEY VALUE
  flag() { is_true "$1" && echo True || echo False; }

  # Always written: the same values are passed on the command line.
  ini Engine URL Port "$GAME_PORT"
  ini Engine OnlineSubsystemSteam ServerQueryPort "$QUERY_PORT"
  ini Engine /Script/Engine.GameSession MaxPlayers "$MAX_PLAYERS"
  # Written when set in Compose; otherwise the INI file keeps what it has.
  [[ -z ${SERVER_NAME:-} ]] || ini Engine OnlineSubsystemSteam ServerName "$SERVER_NAME"
  [[ -z ${SERVER_PASSWORD+set} ]] || ini Engine OnlineSubsystemSteam ServerPassword "$SERVER_PASSWORD" # "" removes it
  [[ -z ${ADMIN_PASSWORD:-} ]] || ini ServerSettings ServerSettings AdminPassword "$ADMIN_PASSWORD"
  [[ -z ${SERVER_REGION:-} ]] || ini ServerSettings ServerSettings serverRegion "$SERVER_REGION"
  [[ -z ${PVP_ENABLED:-} ]] || ini ServerSettings ServerSettings PVPEnabled "$(flag PVP_ENABLED)"
  [[ -z ${DROP_ON_DEATH:-} ]] || ini ServerSettings ServerSettings DropEquipmentOnDeath "$(flag DROP_ON_DEATH)"
  [[ -z ${XP_MULTIPLIER:-} ]] || ini ServerSettings ServerSettings PlayerXPRateMultiplier "$XP_MULTIPLIER"
  [[ -z ${HARVEST_MULTIPLIER:-} ]] || ini ServerSettings ServerSettings HarvestAmountMultiplier "$HARVEST_MULTIPLIER"
  [[ -z ${CRAFTING_MULTIPLIER:-} ]] || ini ServerSettings ServerSettings CraftingCostMultiplier "$CRAFTING_MULTIPLIER"
  if [[ ${RCON_ENABLED:-} ]]; then
    if is_true RCON_ENABLED; then
      ini Game RconPlugin RconEnabled 1
      ini Game RconPlugin RconPassword "$RCON_PASSWORD"
      ini Game RconPlugin RconPort "$RCON_PORT"
    else
      ini Game RconPlugin RconEnabled 0
    fi
  fi

  mkdir -p "$CONFIG" || die "Cannot create $CONFIG as uid $(id -u):$(id -g)"
  for file in "${!edits[@]}"; do
    helper ini-set "$CONFIG/$file.ini" <<<"${edits[$file]%$'\n'}" || die "Cannot update $CONFIG/$file.ini as uid $(id -u):$(id -g)"
  done
  log "Configuration: Compose settings written to ${!edits[*]}; every other INI line was left alone."
  [[ ${ADMIN_PASSWORD:-} ]] || grep -qsE '^\s*AdminPassword\s*=\s*\S' "$CONFIG/ServerSettings.ini" ||
    warn "No admin password is set; nobody can use the in-game admin panel. Set ADMIN_PASSWORD."
}
