# shellcheck shell=bash disable=SC2015,SC2034
# Local world backups: consistent SQLite snapshots plus the INI files and modlist.

BACKUPS=/backups

# Runs in a subshell so that its cleanup never touches the caller.
make_backup() ( # REASON
  shopt -s nullglob
  RETRY_DELAY=''
  # game_backup_N.db are the game's own rotating copies.
  mapfile -t databases < <(find "$SAVED" -maxdepth 1 -type f -name "*.db" ! -name "game_backup*" 2>/dev/null)
  if ((${#databases[@]} == 0)); then
    log "Backup: there is no world yet."
    exit 0
  fi
  exec 8>"$BACKUPS/.lock" || die "Cannot write $BACKUPS as uid $(id -u):$(id -g)"
  flock -w 60 8 || die "Backup: another backup is still running."
  trap 'rm -rf "$BACKUPS"/.work-* "$BACKUPS"/.part-*' EXIT
  trap 'exit 1' TERM INT
  rm -rf "$BACKUPS"/.work-* "$BACKUPS"/.part-* # left by a killed backup

  needed=$(($(du -cm -- "${databases[@]}" | tail -1 | cut -f1) * 2 + 64))
  free=$(free_mib "$BACKUPS")
  ((free > needed)) || die "Backup: only $free MiB free in $BACKUPS, $needed MiB needed."
  work=$(mktemp -d "$BACKUPS/.work-XXXXXX") && mkdir "$work/Saved" "$work/Mods" || die "Cannot write $BACKUPS"

  for database in "${databases[@]}"; do
    copy=$work/Saved/$(basename "$database")
    # SQLite's backup API is safe while the game keeps writing.
    sqlite3 -cmd '.timeout 30000' "file:$database?mode=ro" ".backup '$copy'" &&
      [[ $(sqlite3 "$copy" 'PRAGMA journal_mode=DELETE; PRAGMA quick_check;') == $'delete\nok' ]] ||
      die "Backup: no consistent snapshot of $(basename "$database"); nothing was saved."
  done
  (cd "$SAVED" && [[ ! -d Config ]] || find Config -name '*.ini' -type f -exec cp --parents -t "$work/Saved" {} +) ||
    die "Backup: cannot copy the configuration."
  [[ ! -f $MODS_DIR/modlist.txt ]] || cp "$MODS_DIR/modlist.txt" "$work/Mods/" || die "Backup: cannot copy modlist.txt."

  name=conan-legacy-$(date -u +%Y%m%dT%H%M%SZ)-$1.tar.gz
  tar -C "$work" -I 'gzip -5' -cf "$BACKUPS/.part-$name" Saved Mods || die "Backup: cannot write $BACKUPS/$name"
  sum=$(sha256sum "$BACKUPS/.part-$name") || die "Backup: cannot read $BACKUPS/$name"
  echo "${sum%% *}  $name" >"$BACKUPS/$name.sha256" && sync "$BACKUPS/.part-$name" &&
    mv "$BACKUPS/.part-$name" "$BACKUPS/$name" || die "Backup: cannot publish $BACKUPS/$name"
  log "Backup: $name ($(du -h "$BACKUPS/$name" | cut -f1))"

  # Retention covers automatic backups only; manual, pre-restore and older
  # images' archives stay until you delete them.
  if [[ $1 != manual && $1 != pre-restore ]]; then
    find "$BACKUPS" -maxdepth 1 -type f -name 'conan-legacy-*.tar.gz' -printf '%f\n' |
      grep -E -- '-(periodic|shutdown|update)\.tar\.gz$' | sort -r | tail -n "+$((${BACKUP_RETENTION:-7} + 1))" |
      while IFS= read -r name; do
        rm -f "$BACKUPS/$name" "$BACKUPS/$name.sha256"
        log "Backup: removed $name (BACKUP_RETENTION)."
      done
  fi
)

list_backups() {
  find "$BACKUPS" -maxdepth 1 -type f -name '*.tar.gz' -printf '%TY-%Tm-%Td %TH:%TM  %9kK  %f\n' | sort
}

# Accepts this image's archives and the unencrypted ones of older images.
verify_backup() { # ARCHIVE
  local expected actual entries
  [[ -f $1 && ! -L $1 ]] || die "No such backup: $1"
  expected=$(cut -d' ' -f1 "$1.sha256" 2>/dev/null)
  [[ $expected =~ ^[0-9a-fA-F]{64}$ ]] || die "$1 has no usable .sha256 file next to it"
  actual=$(sha256sum "$1") && [[ ${actual%% *} == "${expected,,}" ]] || die "$1 is damaged: its checksum does not match"
  entries=$(tar -tvzf "$1") || die "$1 is damaged: it cannot be read to the end"
  ! grep -qv '^[-d]' <<<"$entries" || die "$1 contains links or special files; refusing it"
  entries=$(tar -tzf "$1")
  ! grep -qE '(^|/)\.\.(/|$)' <<<"$entries" &&
    ! grep -qvE '^((Saved|Mods|\.?conand)/(.*/)?|Saved/[^/]+\.db|Saved/Config/.+\.ini|Mods/modlist\.txt|\.?conand/mods/gens/[^/]+/manifest\.json|manifest\.json)$' <<<"$entries" ||
    die "$1 contains unexpected files; refusing it"
  grep -qE '^Saved/[^/]+\.db$' <<<"$entries" || die "$1 contains no world database"
}

restore_backup() ( # ARCHIVE
  shopt -s nullglob
  [[ ${1:-} ]] || die "Usage: conan restore ARCHIVE   (see: conan backups)"
  [[ $1 == /* ]] && archive=$1 || archive=$BACKUPS/$1
  exec 9>"$GAME/.lock" || die "Cannot write $GAME as uid $(id -u):$(id -g)"
  flock -n 9 || die "The server is running. Stop it first: docker compose stop"
  verify_backup "$archive"
  needed=$(($(tar -tvzf "$archive" | awk '{ total += $3 } END { print int(total / 1048576) }') + 64))
  for path in "$BACKUPS" "$GAME"; do
    free=$(free_mib "$path")
    ((free > needed * 2)) || die "Only $free MiB free in $path, $((needed * 2)) MiB needed."
  done
  work=$(mktemp -d "$BACKUPS/.restore-XXXXXX") || die "Cannot write $BACKUPS"
  trap 'rm -rf "$work"' EXIT
  tar -xzf "$archive" -C "$work" --no-same-owner --no-same-permissions &&
    chmod -R ug+rwX "$work" || die "Cannot unpack $archive"
  for database in "$work"/Saved/*.db; do
    [[ $(sqlite3 "$database" 'PRAGMA quick_check;') == ok ]] || die "$(basename "$database") in $archive fails SQLite's integrity check"
  done
  make_backup pre-restore || die "The safety copy of the current world failed; nothing was changed."

  : >"$GAME/.restore-incomplete" || die "Cannot write $GAME" # `start` refuses to run while this exists
  mkdir -p "$SAVED" || die "Cannot write $SAVED"
  for database in "$work"/Saved/*.db; do
    name=$(basename "$database")
    cp "$database" "$SAVED/.restoring" && sync "$SAVED/.restoring" &&
      rm -f "$SAVED/$name"-{wal,shm,journal} && mv -f "$SAVED/.restoring" "$SAVED/$name" || die "Cannot write $SAVED/$name; run the restore again"
  done
  [[ ! -d $work/Saved/Config ]] || cp -R "$work/Saved/Config" "$SAVED/" || die "Cannot write $SAVED/Config; run the restore again"
  if [[ -f $work/Mods/modlist.txt ]]; then
    if grep -q '/conanexiles/' "$work/Mods/modlist.txt"; then
      log "Restore: the archived modlist.txt belongs to the previous image; the current one was kept. Set MODS."
    else
      mkdir -p "$MODS_DIR" && cp "$work/Mods/modlist.txt" "$MODS_DIR/modlist.txt" || die "Cannot write $MODS_DIR; run the restore again"
    fi
  fi
  sync -f "$SAVED"
  rm -f "$GAME/.restore-incomplete"
  log "Restore: $(basename "$archive") is in place. Start the server with: docker compose up -d"
  log "Restore: settings written in Compose and MODS are applied again at the next start."
)
