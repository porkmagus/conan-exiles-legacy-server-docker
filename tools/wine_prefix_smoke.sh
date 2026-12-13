#!/usr/bin/env bash
# Create a win64 prefix and run a Windows console command under Wine.
#
# This is the strongest Wine check that does not need the game depot: it proves
# the selected Wine packaging can initialise a prefix and execute a Windows
# binary, and that the WoW64 build runs a 32-bit Windows binary from the same
# win64 prefix. It runs inside the image in CI. It is not a substitute for the
# native game test.
set -euo pipefail

# The image sets WINEPREFIX=/wine for the real server; never reuse that here.
export WINEPREFIX="${WINE_SMOKE_PREFIX:-/tmp/wine-smoke}"
export WINEARCH=win64
export WINEDLLOVERRIDES='mscoree,mshtml='  # as in src/runtime/conan: no Mono or Gecko installer
export WINEDEBUG="${WINEDEBUG:--all}"
rm -rf "$WINEPREFIX"
mkdir -p "$WINEPREFIX"  # Wine does not create one in a folder of another user

if command -v Xvfb >/dev/null 2>&1 && [ -z "${DISPLAY:-}" ]; then
    Xvfb :99 -screen 0 1024x768x16 >/tmp/xvfb-smoke.log 2>&1 &
    export DISPLAY=:99
    sleep 1
fi

echo "wine: $(wine --version)"
if ! wineboot -i >/tmp/wineboot.log 2>&1; then
    echo "wineboot failed:" >&2
    tail -50 /tmp/wineboot.log >&2
    exit 1
fi
test -d "$WINEPREFIX/drive_c/windows/system32" || {
    echo "prefix has no drive_c/windows/system32" >&2
    exit 1
}

if ! output="$(wine cmd /c "echo wine-smoke-ok" 2>/tmp/wine-cmd.err)"; then
    echo "wine cmd failed:" >&2
    tail -30 /tmp/wine-cmd.err >&2
    exit 1
fi
grep -qi "wine-smoke-ok" <<< "$output" || {
    echo "unexpected wine cmd output: $output" >&2
    exit 1
}

# WoW64: the 32-bit cmd.exe in syswow64 must run from the same win64 prefix
# without any i386 Wine libraries.
test -f "$WINEPREFIX/drive_c/windows/syswow64/cmd.exe" || {
    echo "win64 prefix has no syswow64/cmd.exe" >&2
    exit 1
}
if ! output32="$(wine 'C:\windows\syswow64\cmd.exe' /c "echo wine-wow64-ok" 2>/tmp/wine-cmd32.err)"; then
    echo "32-bit wine cmd failed:" >&2
    tail -30 /tmp/wine-cmd32.err >&2
    exit 1
fi
grep -qi "wine-wow64-ok" <<< "$output32" || {
    echo "unexpected 32-bit wine cmd output: $output32" >&2
    exit 1
}

# The prefix's wineserver must stop on request, as it does on container stop.
timeout 60 wineserver -k || true
timeout 60 wineserver -w

echo "prefix created; 64-bit and 32-bit (WoW64) wine cmd executed; wineserver stopped"
