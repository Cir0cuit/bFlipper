#!/usr/bin/env bash
# Wrap PyInstaller's dist/bFlipper.app into a drag-to-Applications disk image.
#
#   packaging/macos/build-dmg.sh <version> [arch]
#
# Writes dist/bFlipper-<version>-macos-<arch>.dmg.
set -euo pipefail

VERSION="${1:?usage: build-dmg.sh <version> [arch]}"
ARCH="${2:-$(uname -m)}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
DIST="$ROOT/dist"
APP="$DIST/bFlipper.app"
STAGE="$DIST/dmg"
PLIST="$APP/Contents/Info.plist"

[ -d "$APP" ] || { echo "dist/bFlipper.app is missing; run pyinstaller first" >&2; exit 1; }

# Bluetooth needs the usage text in Info.plist: without it macOS ends the app
# the moment it scans for a Flipper.
/usr/libexec/PlistBuddy -c "Print :NSBluetoothAlwaysUsageDescription" "$PLIST" >/dev/null ||
    { echo "Info.plist lacks NSBluetoothAlwaysUsageDescription" >&2; exit 1; }

# Info.plist promises a minimum macOS version (LSMinimumSystemVersion). The
# launcher and the Python library are built elsewhere and carry a minimum of
# their own; a higher one means the app fails on a system that Info.plist says
# it supports.
MINIMUM="$(/usr/libexec/PlistBuddy -c "Print :LSMinimumSystemVersion" "$PLIST")"

# The minimum macOS versions a Mach-O file names, one per line (a universal
# file names one for each architecture).
minimum_versions() {
    xcrun vtool -show-build "$1" | awk '
        $1 == "cmd" { load = $2 }
        $1 == "minos" { print $2 }
        $1 == "version" && load == "LC_VERSION_MIN_MACOSX" { print $2 }'
}

# newer_than <version> <limit>: true when <version> is above <limit> (major.minor).
newer_than() {
    local major="${1%%.*}" rest="${1#*.}" limit_major="${2%%.*}" limit_rest="${2#*.}"
    local minor="${rest%%.*}" limit_minor="${limit_rest%%.*}"
    [ "$rest" != "$1" ] || minor=0
    [ "$limit_rest" != "$2" ] || limit_minor=0
    [ "$major" -gt "$limit_major" ] || { [ "$major" -eq "$limit_major" ] && [ "$minor" -gt "$limit_minor" ]; }
}

checked=0
while IFS= read -r binary; do
    found="$(minimum_versions "$binary")"
    [ -n "$found" ] || { echo "cannot read the minimum macOS version of $binary" >&2; exit 1; }
    for needed in $found; do
        if newer_than "$needed" "$MINIMUM"; then
            echo "$binary needs macOS $needed, but Info.plist promises $MINIMUM" >&2
            exit 1
        fi
    done
    checked=$((checked + 1))
done < <(
    echo "$APP/Contents/MacOS/bFlipper"
    find "$APP/Contents/Frameworks" -type f \( -name Python -o -name "libpython*.dylib" \)
)
[ "$checked" -ge 2 ] || { echo "found no Python library in $APP/Contents/Frameworks" >&2; exit 1; }

# The bundle is not notarized. It still needs a signature of some kind: Apple
# Silicon refuses to start unsigned code and calls the app damaged.
codesign --force --deep --sign - "$APP"
codesign --verify --deep --strict "$APP"

rm -rf "$STAGE"
mkdir -p "$STAGE"
cp -R "$APP" "$STAGE/bFlipper.app"
ln -s /Applications "$STAGE/Applications"

OUT="$DIST/bFlipper-$VERSION-macos-$ARCH.dmg"
# hdiutil create now and then fails with "Resource busy" on GitHub's macOS runners.
for attempt in 1 2 3 4 5; do
    rm -f "$OUT"
    hdiutil create -volname "bFlipper $VERSION" -srcfolder "$STAGE" \
        -ov -format UDZO "$OUT" >/dev/null && break
    [ "$attempt" -lt 5 ] || { echo "hdiutil create failed $attempt times" >&2; exit 1; }
    sleep $((attempt * 10))
done
hdiutil verify "$OUT" >/dev/null
echo "$OUT"
