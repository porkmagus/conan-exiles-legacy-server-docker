# syntax=docker/dockerfile:1
#
# Conan Exiles Legacy Server (UE4), Windows depot through WineHQ
# stable (AMD64, WoW64).
#
# Base: Ubuntu 26.04 LTS "Resolute Raccoon", pinned by digest. The digest is the
# identity; Dependabot bumps it and CI rebuilds the candidate before anything is
# promoted. The WineHQ suite below is resolute, so the base and the Wine
# packages move together: a different Ubuntu release needs a reviewed change to
# both, not just a build argument. The rollback for a Wine change is the
# previous published image digest, not a second build path.
ARG UBUNTU_IMAGE=ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd
# The labels are separate arguments because Docker cannot split a reference
# into name and digest. tools/check_base_labels.py fails the build if they drift
# from UBUNTU_IMAGE, so a Dependabot digest bump cannot leave a lying label.
ARG BASE_NAME=ubuntu:26.04
ARG BASE_DIGEST=sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd

# --------------------------------------------------------------------------
# Python dependencies: built once, installed into a root-owned venv, then
# copied into the runtime image without pip, setuptools or a build toolchain.
# --------------------------------------------------------------------------
FROM ${UBUNTU_IMAGE} AS python-deps

SHELL ["/bin/bash", "-o", "pipefail", "-c"]
ARG DEBIAN_FRONTEND=noninteractive
# Ubuntu's archive occasionally stalls on IPv6 from CI runners; bound every
# fetch and retry instead of hanging a build for ten minutes.
ARG APT_OPTS="-o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 -o Acquire::ForceIPv4=true"

RUN apt-get $APT_OPTS update \
    && apt-get $APT_OPTS install -y --no-install-recommends \
        ca-certificates \
        python3 \
        python3-venv \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m venv /opt/conand/venv \
    && /opt/conand/venv/bin/python -m pip install \
        --disable-pip-version-check \
        --no-cache-dir \
        --require-hashes \
        --only-binary=:all: \
        -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt \
    # The runtime never installs anything: drop pip, setuptools and their
    # console scripts so they cannot be used to mutate the venv at runtime.
    && rm -rf /opt/conand/venv/lib/python*/site-packages/pip \
              /opt/conand/venv/lib/python*/site-packages/pip-* \
              /opt/conand/venv/lib/python*/site-packages/setuptools \
              /opt/conand/venv/lib/python*/site-packages/setuptools-* \
              /opt/conand/venv/lib/python*/site-packages/_distutils_hack \
              /opt/conand/venv/lib/python*/site-packages/pkg_resources \
              /opt/conand/venv/bin/pip \
              /opt/conand/venv/bin/pip3 \
              /opt/conand/venv/bin/pip3.*

# --------------------------------------------------------------------------
# WineHQ archive key: fetched and checked here, so gnupg and its agent never
# reach the runtime image. Only the dearmored keyring is copied forward.
# The fingerprint is the identity. It was checked against the key served at
# https://dl.winehq.org/wine-builds/winehq.key and the signature on the
# resolute InRelease (see docs/development/winehq-runtime.md). A different or
# additional primary key fails the build.
# --------------------------------------------------------------------------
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
    rm -rf /var/lib/apt/lists/*; \
    export GNUPGHOME="$(mktemp -d)"; \
    curl --fail --silent --show-error --location \
        --proto '=https' --proto-redir '=https' --tlsv1.2 \
        --retry 3 --retry-all-errors --max-time 60 \
        --output /tmp/winehq.key "$WINEHQ_KEY_URL"; \
    primaries="$(gpg --batch --show-keys --with-colons /tmp/winehq.key \
        | awk -F: '$1 == "pub" { want = 1; next } $1 == "fpr" && want { print $10; want = 0 }')"; \
    if [ "$primaries" != "$WINEHQ_KEY_FINGERPRINT" ]; then \
        echo "WineHQ key fingerprint mismatch: expected $WINEHQ_KEY_FINGERPRINT, got: $primaries" >&2; \
        exit 1; \
    fi; \
    gpg --batch --dearmor --output /winehq-archive.key /tmp/winehq.key; \
    rm -rf "$GNUPGHOME" /tmp/winehq.key

# --------------------------------------------------------------------------
# Runtime image
# --------------------------------------------------------------------------
FROM ${UBUNTU_IMAGE} AS runtime

ARG VERSION=1.3.0
ARG REVISION=unknown
ARG CREATED=unknown
# Redeclared here so the values are in scope for LABEL: an ARG declared before
# the first FROM is only available to FROM lines until it is redeclared.
ARG BASE_NAME
ARG BASE_DIGEST

LABEL org.opencontainers.image.title="Conan Exiles Legacy Server" \
      org.opencontainers.image.description="Legacy (UE4) Conan Exiles dedicated server under Wine: verified Legacy installs, portable server bundles, reproducible mod locks, configuration profiles, player-aware scheduled restarts, WAL-safe local and encrypted offsite backups, read-only metrics and a real A2S health check." \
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
ARG STEAMCMD_URL=https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz
# Wine is WineHQ stable from the signed resolute repository, AMD64 only. From
# Ubuntu 25.10 WineHQ ships the completed WoW64 build: one amd64 package runs
# 64-bit and 32-bit Windows code from a win64 prefix, with no i386 Wine
# libraries and no i386 dpkg architecture. The version is pinned on purpose:
# a rebuild never moves Wine. The weekly freshness workflow reports a newer
# stable package, and a person updates WINE_VERSION in a reviewed change.
# Only stable is accepted here: never staging, devel or a release candidate.
ARG WINE_VERSION=11.0.0.0~resolute-1

ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    TZ=UTC \
    HOME=/home/conan \
    WINEPREFIX=/wine \
    WINEARCH=win64 \
    WINEDEBUG=-all \
    WINEDLLOVERRIDES="mscoree,mshtml=" \
    PYTHONPATH=/opt/conand \
    PATH=/opt/conand/venv/bin:/opt/steamcmd:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# Only what the runtime needs: Wine, a headless X server, Python and the
# multilib loader SteamCMD's native 32-bit Linux bootstrap needs
# (lib32gcc-s1 and lib32stdc++6 are amd64 packages that pull in libc6-i386).
# SteamCMD does not run under Wine, so dropping i386 Wine does not drop this.
# No VNC, no Redis, no supervisor, no crudini, no pip. (gnupg is present only
# because wine-stable's hard dependency chain, libsane1 -> poppler -> gpgme,
# requires it; the key was verified in the discarded keyring stage.)
COPY --from=winehq-keyring --chmod=0644 /winehq-archive.key /etc/apt/keyrings/winehq-archive.key
# hadolint ignore=DL3008,DL3015
RUN set -eux; \
    case "$WINE_VERSION" in \
        *~rc*|*-rc*|*staging*|*devel*) echo "WINE_VERSION must be a WineHQ stable release, got $WINE_VERSION" >&2; exit 1 ;; \
    esac; \
    apt-get $APT_OPTS update; \
    # The base image pins package versions from its build date. `install` does
    # not upgrade packages that are already present, so a CVE fixed in a newer
    # security pocket (for example glibc 2.43-2ubuntu2.8) would never arrive.
    # Upgrade first, keep conffiles: this is the "cold build fetches current
    # security packages" rule. It shares the install layer below, so the cost is
    # build-time fetch and a larger layer, not an extra layer. Plain `upgrade`
    # never adds or removes packages: a fix that needs a new binary package
    # must be added to the install list by hand.
    apt-get $APT_OPTS -y -o "Dpkg::Options::=--force-confold" upgrade; \
    # ca-certificates must exist before apt can verify the WineHQ HTTPS origin.
    apt-get $APT_OPTS install -y --no-install-recommends \
        age ca-certificates curl tar gzip locales procps python3 sqlite3 tzdata xauth xvfb \
        lib32gcc-s1 lib32stdc++6; \
    printf '%s\n' \
        'Types: deb' \
        'URIs: https://dl.winehq.org/wine-builds/ubuntu' \
        'Suites: resolute' \
        'Components: main' \
        'Architectures: amd64' \
        'Signed-By: /etc/apt/keyrings/winehq-archive.key' \
        > /etc/apt/sources.list.d/winehq.sources; \
    apt-get $APT_OPTS update --error-on=any; \
    # The explicit version is the only Wine request. If the signed repository
    # cannot be reached or verified, this fails: there is no distro fallback.
    apt-get $APT_OPTS install -y --no-install-recommends \
        "wine-stable=$WINE_VERSION" "winehq-stable=$WINE_VERSION"; \
    # Fail closed: never let a resolver fallback or a distro wine stand in.
    test "$(dpkg-query -W -f='${Version}' wine-stable)" = "$WINE_VERSION"; \
    test "$(dpkg-query -W -f='${Version}' winehq-stable)" = "$WINE_VERSION"; \
    test -z "$(dpkg --print-foreign-architectures)"; \
    if dpkg -l wine wine64 wine32 libwine 2>/dev/null | grep -q '^ii'; then \
        echo "a distribution Wine package was installed" >&2; exit 1; \
    fi; \
    test "$(readlink -f /usr/bin/wine)" = /opt/wine-stable/bin/wine; \
    test ! -e /usr/bin/wine64; \
    case "$(/usr/bin/wine --version)" in \
        "wine-${WINE_VERSION%%.*}."*) ;; \
        *) echo "unexpected wine --version: $(/usr/bin/wine --version)" >&2; exit 1 ;; \
    esac; \
    locale-gen C.UTF-8; \
    rm -rf /var/lib/apt/lists/*

# The 26.04 base ships Canonical's pebble service manager as a 10.6 MB Go binary
# (not dpkg-owned). This container runs its own supervisor and never starts it;
# the unused binary only carries a stale Go stdlib with seven open CVEs, so it
# and its empty state directory are removed. `test` keeps that promise honest.
RUN rm -rf /usr/bin/pebble /var/lib/pebble \
    && test ! -e /usr/bin/pebble

ARG STEAMCMD_SHA256=cebf0046bfd08cf45da6bc094ae47aa39ebf4155e5ede41373b579b8f1071e7c
RUN useradd --system --create-home --user-group --shell /usr/sbin/nologin conan \
    && mkdir -p /opt/steamcmd /conanexiles /backups /run/conand /var/lib/conand \
    && curl --fail --silent --show-error --location \
        --proto '=https' --proto-redir '=https' --tlsv1.2 \
        --retry 3 --retry-all-errors --max-time 120 \
        --output /tmp/steamcmd-linux.tar.gz "$STEAMCMD_URL" \
    && printf '%s  %s\n' "$STEAMCMD_SHA256" /tmp/steamcmd-linux.tar.gz | sha256sum --check --strict \
    && tar --extract --gzip --no-same-owner --directory /opt/steamcmd --file /tmp/steamcmd-linux.tar.gz \
    && rm /tmp/steamcmd-linux.tar.gz \
    && chown -R conan:conan /opt/steamcmd /conanexiles /backups /home/conan /var/lib/conand

# Runtime dependencies are hash-locked and pre-installed; nothing is installed
# at runtime and no service user can write to the venv.
COPY --from=python-deps /opt/conand/venv /opt/conand/venv

WORKDIR /
COPY cond /opt/conand/cond
COPY bin/conand /usr/local/bin/conand
COPY usr/bin/rconcli /usr/bin/rconcli
COPY entrypoint.sh /entrypoint.sh
COPY install.txt /install.txt

# `conand doctor` reports the base reference from /etc/conand-image.json, which
# this RUN writes from the build arguments (no registry access at runtime).
RUN chmod 0755 /entrypoint.sh /usr/local/bin/conand /usr/bin/rconcli \
    && python3 -c "import sys; sys.path.insert(0, '/opt/conand'); import cond.cli" \
    && python3 -c "import boto3, prometheus_client" \
    && /usr/local/bin/conand --version \
    && test -w /conanexiles && test -w /backups \
    && printf '{"base_name":"%s","base_digest":"%s","version":"%s","revision":"%s","wine_package":"wine-stable","wine_version":"%s"}\n' \
        "$BASE_NAME" "$BASE_DIGEST" "$VERSION" "$REVISION" "$WINE_VERSION" > /etc/conand-image.json

VOLUME ["/conanexiles", "/wine", "/backups"]
EXPOSE 7777/udp 7778/udp 27015/udp 25575/tcp

# SIGTERM is translated by the runtime into the game's normal Ctrl+C path.
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=15s --start-period=3600s --retries=3 \
    CMD ["/usr/local/bin/conand", "healthcheck"]

ENTRYPOINT ["/entrypoint.sh"]
CMD ["serve"]
