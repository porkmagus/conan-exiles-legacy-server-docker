# syntax=docker/dockerfile:1
#
# Conan Exiles Legacy (UE4) server: Windows depot under WineHQ stable on Ubuntu.
# The base digest, the WineHQ suite (resolute = 26.04) and WINE_VERSION move
# together, in a reviewed change. See docs/development/winehq-runtime.md.
ARG UBUNTU_IMAGE=ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd
# Labels cannot be derived from a reference; tools/check_base_labels.py keeps
# these two equal to UBUNTU_IMAGE.
ARG BASE_NAME=ubuntu:26.04
ARG BASE_DIGEST=sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd

# ---- WineHQ signing key, checked against its fingerprint in a throwaway stage ----
FROM ${UBUNTU_IMAGE} AS winehq-keyring
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
ARG DEBIAN_FRONTEND=noninteractive
ARG APT_OPTS="-o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 -o Acquire::ForceIPv4=true"
ARG WINEHQ_KEY_URL=https://dl.winehq.org/wine-builds/winehq.key
ARG WINEHQ_KEY_FINGERPRINT=D43F640145369C51D786DDEA76F1A20FF987672F
# hadolint ignore=DL3008
RUN set -eux; \
    apt-get $APT_OPTS update; \
    apt-get $APT_OPTS install -y --no-install-recommends ca-certificates curl gnupg; \
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --tlsv1.2 \
        --retry 3 --retry-all-errors --max-time 60 --output /tmp/winehq.key "$WINEHQ_KEY_URL"; \
    primaries="$(gpg --batch --show-keys --with-colons /tmp/winehq.key \
        | awk -F: '$1 == "pub" { want = 1; next } $1 == "fpr" && want { print $10; want = 0 }')"; \
    if [ "$primaries" != "$WINEHQ_KEY_FINGERPRINT" ]; then \
        echo "WineHQ key fingerprint mismatch: expected $WINEHQ_KEY_FINGERPRINT, got: $primaries" >&2; exit 1; \
    fi; \
    gpg --batch --dearmor --output /winehq-archive.key /tmp/winehq.key

# ---- runtime ----
FROM ${UBUNTU_IMAGE} AS runtime
ARG VERSION=2.0.0-dev
ARG REVISION=unknown
ARG CREATED=unknown
ARG BASE_NAME
ARG BASE_DIGEST
LABEL org.opencontainers.image.title="Conan Exiles Legacy Server" \
      org.opencontainers.image.description="Legacy (UE4) Conan Exiles dedicated server under Wine. Checks the server and every Workshop mod for updates on each start." \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.source="https://github.com/porkmagus/conan-exiles-legacy-server-docker" \
      org.opencontainers.image.url="https://github.com/porkmagus/conan-exiles-legacy-server-docker" \
      org.opencontainers.image.documentation="https://github.com/porkmagus/conan-exiles-legacy-server-docker#readme" \
      org.opencontainers.image.base.name="docker.io/library/${BASE_NAME}" \
      org.opencontainers.image.base.digest="${BASE_DIGEST}" \
      org.opencontainers.image.vendor="Porkmagus" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}"

SHELL ["/bin/bash", "-o", "pipefail", "-c"]
ARG DEBIAN_FRONTEND=noninteractive
ARG APT_OPTS="-o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 -o Acquire::ForceIPv4=true"
# Stable releases only, pinned: a rebuild never moves Wine.
ARG WINE_VERSION=11.0.0.0~resolute-1

# WineHQ's 26.04 packages are amd64-only WoW64 builds that run 32- and 64-bit
# Windows code, so there is no i386 architecture here. SteamCMD itself is a
# native 32-bit Linux program: lib32gcc-s1 and lib32stdc++6 are for it.
COPY --from=winehq-keyring --chmod=0644 /winehq-archive.key /etc/apt/keyrings/winehq-archive.key
# hadolint ignore=DL3008,DL3015
RUN set -eux; \
    case "$WINE_VERSION" in \
        *~rc*|*-rc*|*staging*|*devel*) echo "WINE_VERSION must be a stable release, got $WINE_VERSION" >&2; exit 1 ;; \
    esac; \
    apt-get $APT_OPTS update; \
    # Security updates for packages the base image already has.
    apt-get $APT_OPTS -y -o "Dpkg::Options::=--force-confold" upgrade; \
    apt-get $APT_OPTS install -y --no-install-recommends \
        ca-certificates curl gzip jq procps python3 sqlite3 tar tzdata util-linux xauth xvfb \
        lib32gcc-s1 lib32stdc++6; \
    printf '%s\n' 'Types: deb' 'URIs: https://dl.winehq.org/wine-builds/ubuntu' 'Suites: resolute' \
        'Components: main' 'Architectures: amd64' 'Signed-By: /etc/apt/keyrings/winehq-archive.key' \
        > /etc/apt/sources.list.d/winehq.sources; \
    apt-get $APT_OPTS update --error-on=any; \
    apt-get $APT_OPTS install -y --no-install-recommends \
        "wine-stable=$WINE_VERSION" "winehq-stable=$WINE_VERSION"; \
    # Fail the build rather than ship a distribution Wine or an i386 one.
    test "$(dpkg-query -W -f='${Version}' winehq-stable)" = "$WINE_VERSION"; \
    test "$(readlink -f /usr/bin/wine)" = /opt/wine-stable/bin/wine; \
    test -z "$(dpkg --print-foreign-architectures)"; \
    rm -rf /var/lib/apt/lists/* /usr/bin/pebble /var/lib/pebble

ARG STEAMCMD_URL=https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz
ARG STEAMCMD_SHA256=cebf0046bfd08cf45da6bc094ae47aa39ebf4155e5ede41373b579b8f1071e7c
# `ubuntu` already holds uid 1000 in the base image. /tmp/.X11-unix must exist
# for an unprivileged Xvfb.
RUN set -eux; \
    userdel --remove ubuntu; \
    useradd --uid 1000 --user-group --create-home --shell /usr/sbin/nologin steam; \
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --tlsv1.2 \
        --retry 3 --retry-all-errors --max-time 120 --output /tmp/steamcmd.tar.gz "$STEAMCMD_URL"; \
    echo "$STEAMCMD_SHA256  /tmp/steamcmd.tar.gz" | sha256sum --check --strict; \
    mkdir -p /opt/steamcmd /home/steam/server-files /wine /backups /tmp/.X11-unix; \
    tar --extract --gzip --no-same-owner --directory /opt/steamcmd --file /tmp/steamcmd.tar.gz; \
    rm /tmp/steamcmd.tar.gz; \
    chmod 1777 /tmp/.X11-unix; \
    chown -R steam:steam /opt/steamcmd /home/steam /wine /backups

COPY --chmod=0644 runtime /opt/conan
RUN chmod 0755 /opt/conan /opt/conan/conan && ln -s /opt/conan/conan /usr/local/bin/conan

ENV HOME=/home/steam LANG=C.UTF-8 LC_ALL=C.UTF-8
WORKDIR /home/steam/server-files
VOLUME ["/home/steam/server-files", "/wine", "/backups"]
EXPOSE 7777/udp 7778/udp 27015/udp

# Healthy means the game answered a Steam query. The long start period covers
# the first download; Docker reports unhealthy containers but does not restart them.
HEALTHCHECK --interval=30s --timeout=10s --retries=3 --start-period=2h --start-interval=10s \
    CMD ["/opt/conan/conan", "health"]
ENTRYPOINT ["/opt/conan/conan"]
CMD ["start"]
