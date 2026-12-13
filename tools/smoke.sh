#!/usr/bin/env bash
# Everything an image must pass before it may be published: contents, SteamCMD,
# Wine, and the whole server lifecycle with a fake Steam and game (tests/).
#
#   tools/smoke.sh IMAGE
set -euo pipefail
image=$1
cd "$(dirname "$0")/.."

docker run --rm --entrypoint bash "$image" -euc '
  . /etc/os-release
  echo "$PRETTY_NAME, $(wine --version), $(dpkg-query -W winehq-stable | tr "\t" " "), $(python3 -V), SQLite $(sqlite3 -version | cut -d" " -f1)"
  [[ $VERSION_ID == 26.04 ]]
  [[ -z $(dpkg --print-foreign-architectures) ]]
  [[ $(dpkg-query -W -f="\${Architecture}\n" | sort -u) == $'"'"'all\namd64'"'"' ]]
  [[ ! -e /usr/bin/pebble ]]
'
test "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.source"}}' "$image")" = \
  https://github.com/porkmagus/conan-exiles-legacy-server-docker

# SteamCMD updates itself on its first run; the download can fail transiently.
steamcmd() { timeout 300 docker run --rm --user steam --entrypoint /opt/steamcmd/steamcmd.sh "$image" +quit; }
steamcmd || { sleep 10 && steamcmd; }

docker run --rm --user steam --entrypoint bash -v "$PWD/tools:/tools:ro" "$image" /tools/wine_prefix_smoke.sh

chmod +x tests/fakes/*
cd tests && IMAGE=$image python3 -B -m unittest -v
