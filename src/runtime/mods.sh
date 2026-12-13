# shellcheck shell=bash
# Workshop mods. Every start asks Steam about every selected mod and downloads
# only what is new, changed or damaged. Layout, shared with the Enhanced image:
#
#   ConanSandbox/Mods/modlist.txt       *880454836\Pippi.pak   (one line per PAK)
#   ConanSandbox/Mods/880454836/Pippi.pak
#   ConanSandbox/Mods/880454836/.updated    Workshop time_updated of these files
#   ConanSandbox/Mods/880454836/.sizes      file sizes, to notice damage cheaply
#
# Delete a mod's .updated file to force a fresh download at the next start.

MODS_MANAGED='' # set when Compose selects the mods, including an empty selection
SELECTED=()
DETAILS_URL=https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/

select_mods() {
  local value id seen=,
  if [[ ${MODS+set} && ${MOD_IDS+set} && ${MODS// /} != "${MOD_IDS// /}" ]]; then
    die "MODS and the old name MOD_IDS are both set and differ. Keep only MODS."
  fi
  [[ ${MODS+set} || ${MOD_IDS+set} ]] || return 0
  MODS_MANAGED=1
  [[ ${MODS+set} ]] || warn "MOD_IDS is the old name of MODS. Rename it: the HamCult profile publisher reads MODS."
  value=${MODS-$MOD_IDS}
  value=${value//[[:space:]]/}
  [[ $value ]] || return 0
  [[ $value != *, ]] || die "MODS ends with a comma: '$value'"
  IFS=, read -ra SELECTED <<<"$value"
  for id in "${SELECTED[@]}"; do
    [[ $id =~ ^[1-9][0-9]{4,19}$ ]] || die "MODS contains '$id', which is not a Workshop id"
    [[ $seen != *",$id,"* ]] || die "MODS lists $id twice"
    seen+=$id,
  done
}

sizes() { (cd "$1" && find . -type f ! -name '.*' -printf '%s %P\n' | LC_ALL=C sort); }

# True when every recorded file is a real file of the recorded size. This does
# not detect damage that keeps the size; see docs/mods.md.
intact() { # DIRECTORY
  [[ -d $1 && ! -L $1 && -s $1/.sizes ]] &&
    grep -qi '\.pak$' "$1/.sizes" && ! grep -q '^0 ' "$1/.sizes" &&
    [[ -z $(LC_ALL=C comm -23 "$1/.sizes" <(sizes "$1")) ]]
}

# Move finished changes into place. Everything in ready/ is complete before the
# commit marker exists, so this can simply be repeated after a crash.
commit_staged() {
  local path id
  mkdir -p "$MODS_DIR" "$STAGING/old" || die "Cannot write $MODS_DIR"
  for path in "$STAGING"/ready/*/; do
    [[ -d $path ]] || continue
    id=$(basename "$path")
    if [[ -e $MODS_DIR/$id || -L $MODS_DIR/$id ]]; then
      mv -T "$MODS_DIR/$id" "$STAGING/old/$id" || die "Mods: cannot replace $MODS_DIR/$id"
    fi
    mv -T "$path" "$MODS_DIR/$id" || die "Mods: cannot install $MODS_DIR/$id"
  done
  if [[ -f $STAGING/modlist.txt ]]; then
    mv -f "$STAGING/modlist.txt" "$MODS_DIR/modlist.txt" || die "Mods: cannot write $MODS_DIR/modlist.txt"
  fi
  rm -f "$STAGING/commit"
  rm -rf "$STAGING"
}

sync_mods() {
  if [[ -e $STAGING/commit ]]; then
    log "Mods: finishing a change that was interrupted."
    commit_staged
  elif [[ -d $STAGING/ready ]]; then
    rm -rf "$STAGING" # interrupted before the commit; the active mods were not touched
  fi
  if [[ ! $MODS_MANAGED ]]; then
    check_manual_list
    return
  fi
  if ((${#SELECTED[@]} == 0)); then
    log "Mods: none selected; starting vanilla. Downloaded mods are kept."
    publish_list
    return
  fi

  local -A latest=() bytes=() title=()
  local id stamp directory reason wanted=0 unconfirmed=() broken=() download=()
  log "Mods: asking Steam about ${#SELECTED[@]} selected mod(s)."
  query_details || warn "Mods: the update check did NOT complete."
  for id in "${SELECTED[@]}"; do
    directory=$MODS_DIR/$id
    [[ -e $directory ]] || import_old_cache "$id"
    stamp=$(cat "$directory/.updated" 2>/dev/null)
    if [[ -z ${latest[$id]:-} ]]; then
      if intact "$directory"; then unconfirmed+=("$id"); else broken+=("$id"); fi
      continue
    fi
    if ! intact "$directory"; then
      reason='not installed'
      [[ ! -e $directory ]] || reason='files missing or damaged'
    elif [[ $stamp != "${latest[$id]}" ]]; then
      reason='updated on the Workshop'
    else
      continue
    fi
    log "Mods: $id (${title[$id]}): $reason."
    download+=("$id")
    wanted=$((wanted + bytes[$id]))
  done
  ((${#unconfirmed[@]} == 0)) ||
    warn "Mods: NOT confirmed current, using the intact local copy: ${unconfirmed[*]}"
  ((${#broken[@]} == 0)) ||
    die "Mods: Steam gave no usable details for ${broken[*]} and there is no intact local copy. The active mods were not changed."
  ((${#download[@]} == 0)) || download_mods
  publish_list
  log "Mods: ${#SELECTED[@]} selected, $((${#SELECTED[@]} - ${#unconfirmed[@]})) checked," \
    "$((${#SELECTED[@]} - ${#unconfirmed[@]} - ${#download[@]})) already current, ${#download[@]} downloaded, 0 failed."
}

# Fills latest/bytes/title for every mod Steam knows.
query_details() {
  local index reply fields id result updated app size name
  fields=(-d "itemcount=${#SELECTED[@]}")
  for index in "${!SELECTED[@]}"; do fields+=(-d "publishedfileids[$index]=${SELECTED[index]}"); done
  reply=$(mktemp) || die "Cannot write to /tmp"
  run curl -fsS --max-time 60 --retry 3 --retry-all-errors -o "$reply" "${fields[@]}" "$DETAILS_URL" || return 1
  while IFS=$'\t' read -r id result updated app size name; do
    if [[ $result != 1 || ! $updated =~ ^[1-9][0-9]*$ ]]; then
      warn "Mods: $id is not available on the Workshop (removed, private or wrong id; Steam result $result)."
    elif [[ $app != 440900 ]]; then
      warn "Mods: $id is not a Conan Exiles mod."
    else
      latest[$id]=$updated bytes[$id]=$size title[$id]=$name
    fi
  done < <(jq -r '.response.publishedfiledetails[] | [.publishedfileid, .result // 0, .time_updated // 0,
    .consumer_app_id // 0, (.file_size // 0 | tonumber), .title // "untitled"] | @tsv' "$reply")
  rm -f "$reply"
  ((${#latest[@]} > 0))
}

# Uses download, wanted and latest of sync_mods.
download_mods() {
  local id attempt free commands pending=("${download[@]}") missing
  local content=$STAGING/steam/steamapps/workshop/content/440900
  mkdir -p "$STAGING/steam" || die "Cannot write $STAGING"
  free=$(free_mib "$STAGING")
  ((free > wanted / 1048576 + 512)) || die "Mods: only $free MiB free; $((wanted / 1048576 + 512)) MiB needed."
  for attempt in 1 2 3; do
    commands=()
    for id in "${pending[@]}"; do commands+=(+workshop_download_item 440900 "$id"); done
    steamcmd 21600 +force_install_dir "$STAGING/steam" +login anonymous "${commands[@]}"
    missing=()
    for id in "${pending[@]}"; do complete_download "$content/$id" "$id" || missing+=("$id"); done
    pending=("${missing[@]}")
    ((${#pending[@]})) || break
    warn "Mods: attempt $attempt of 3 did not download ${pending[*]}."
    ((attempt == 3)) || run sleep 5
  done
  ((${#pending[@]} == 0)) ||
    die "Mods: download FAILED for ${pending[*]}. The previous mods and modlist.txt were not changed."

  mkdir -p "$STAGING/ready" || die "Cannot write $STAGING"
  for id in "${download[@]}"; do
    flatten "$content/$id" "$id"
    sizes "$content/$id" >"$content/$id/.sizes"
    echo "${latest[$id]}" >"$content/$id/.updated"
    mv -T "$content/$id" "$STAGING/ready/$id" || die "Mods: cannot stage $id"
    log "Mods: $id (${title[$id]}) downloaded."
  done
}

complete_download() { # DIRECTORY ID
  local recorded
  [[ -d $1 && ! -L $1 && -n $(find "$1" -type f -iname '*.pak' -size +0 -print -quit) ]] || return 1
  recorded=$(helper workshop-size "$STAGING/steam/steamapps/workshop/appworkshop_440900.acf" "$2") || return 1
  [[ $(sizes "$1" | awk '{ total += $1 } END { print total + 0 }') == "$recorded" ]]
}

# PAKs belong directly in the mod's folder. Nested ones are moved up unless two
# files share a name.
flatten() { # DIRECTORY ID
  [[ $(find "$1" -mindepth 2 -type f -print -quit) ]] || return 0
  if [[ $(find "$1" -type f -printf '%f\n' | sort -f | uniq -di) ]]; then
    warn "Mods: $2 has files with the same name in different folders. The game loads it, but the HamCult profile publisher cannot."
  else
    find "$1" -mindepth 2 -type f -exec mv -t "$1" {} + && find "$1" -mindepth 1 -type d -empty -delete
  fi
}

publish_list() {
  local id directory pak paks
  mkdir -p "$STAGING" || die "Cannot write $STAGING"
  for id in "${SELECTED[@]}"; do
    directory=$MODS_DIR/$id
    [[ ! -d $STAGING/ready/$id ]] || directory=$STAGING/ready/$id
    mapfile -t paks < <(cut -d' ' -f2- "$directory/.sizes" | grep -i '\.pak$' | LC_ALL=C sort)
    ((${#paks[@]} == 1)) ||
      warn "Mods: $id has ${#paks[@]} PAKs. The game loads all of them, but the HamCult profile publisher accepts one per mod."
    for pak in "${paks[@]}"; do printf '*%s\\%s\n' "$id" "${pak//\//\\}"; done
  done >"$STAGING/modlist.txt" || die "Cannot write $STAGING"
  if [[ ! -d $STAGING/ready ]] && cmp -s "$STAGING/modlist.txt" "$MODS_DIR/modlist.txt"; then
    rm -rf "$STAGING"
    return
  fi
  sync -f "$GAME"
  : >"$STAGING/commit" || die "Cannot write $STAGING"
  commit_staged
}

# MODS is not set: the administrator owns modlist.txt.
check_manual_list() {
  local list=$MODS_DIR/modlist.txt ids
  if [[ ! -s $list ]]; then
    log "Mods: MODS is not set and modlist.txt is empty; starting vanilla."
  elif grep -q '/conanexiles/' "$list"; then
    ids=$(sed -nE 's|.*/mods/gens/[^/]+/([0-9]+)/.*|\1|p' "$list" | awk '!seen[$0]++' | paste -sd,)
    die "modlist.txt still points into the previous image's /conanexiles folder." \
      "Set MODS: \"${ids:-ids in load order}\" in Compose (docs/upgrading.md)."
  else
    log "Mods: MODS is not set; keeping your modlist.txt ($(grep -c . "$list") entries)."
  fi
}

import_old_cache() { # ID
  local old stamp
  for old in "$GAME/conand/mods" "$GAME/.conand/mods"; do
    [[ -d $old ]] || continue
    rm -rf "$STAGING/import"
    mkdir -p "$STAGING" "$MODS_DIR"
    stamp=$(helper import-cache "$old" "$1" "$STAGING/import" 2>/dev/null) || continue
    sizes "$STAGING/import" >"$STAGING/import/.sizes"
    [[ -z $stamp ]] || echo "$stamp" >"$STAGING/import/.updated"
    mv -T "$STAGING/import" "$MODS_DIR/$1" || die "Mods: cannot write $MODS_DIR/$1"
    log "Mods: $1 taken from the previous image's cache, without a download."
    return
  done
}
