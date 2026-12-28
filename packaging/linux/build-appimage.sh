#!/usr/bin/env bash
# Wrap PyInstaller's dist/bFlipper folder into an AppImage.
#
#   packaging/linux/build-appimage.sh <version> [x86_64|aarch64]
#
# Writes dist/bFlipper-<version>-<architecture>.AppImage, by default for the processor
# of this machine: PyInstaller builds for no other one. Needs appimagetool on PATH and
# binutils, which PyInstaller needs as well. Set APPIMAGE_RUNTIME to a runtime file for
# that architecture to embed that one; without it appimagetool downloads the newest
# runtime.
set -euo pipefail

VERSION="${1:?usage: build-appimage.sh <version> [x86_64|aarch64]}"
# The name of the architecture in the file name, the number of its processor in an ELF
# file, and its program loader, which only a system with the GNU C library has.
case "${2:-$(uname -m)}" in
    x86_64 | amd64) ARCH=x86_64 MACHINE=62 LOADER=/lib64/ld-linux-x86-64.so.2 ;;
    aarch64 | arm64) ARCH=aarch64 MACHINE=183 LOADER=/lib/ld-linux-aarch64.so.1 ;;
    *) echo "no AppImage is made for ${2:-$(uname -m)}" >&2; exit 1 ;;
esac
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
DIST="$ROOT/dist"
BUNDLE="$DIST/bFlipper"
APPDIR="$DIST/bFlipper.AppDir"
ICONS="$ROOT/packaging/icons"

[ -x "$BUNDLE/bFlipper" ] || { echo "dist/bFlipper is missing; run pyinstaller first" >&2; exit 1; }
[ "$(od -An -tu2 -j18 -N2 "$BUNDLE/bFlipper" | tr -d ' ')" = "$MACHINE" ] ||
    { echo "dist/bFlipper was not built for $ARCH" >&2; exit 1; }

# Qt's xcb plugin needs these and many desktops do not install them. PyInstaller
# copies them only when the build host has them, and skips them with a warning.
for lib in libxcb-cursor.so.0 libxcb-icccm.so.4 libxcb-image.so.0 libxcb-keysyms.so.1 \
           libxcb-render-util.so.0 libxcb-util.so.1 libxkbcommon-x11.so.0; do
    [ -n "$(find "$BUNDLE" -name "$lib*" -print -quit)" ] ||
        { echo "dist/bFlipper lacks $lib; install it on the build host" >&2; exit 1; }
done

# The other way round: libraries every desktop has in its own version. Inside the
# AppImage they would be loaded before the desktop's, and the desktop's OpenGL
# drivers and GTK do not work with older ones. bflipper.spec takes them out
# (packaging/host_libraries.py). GTK is among them: Qt's GTK theme plugin is in
# the AppImage, and a build host that has GTK would add its copy for the plugin.
for lib in libstdc++.so.6 libgcc_s.so.1 libglib-2.0.so.0 libgobject-2.0.so.0 \
           libgio-2.0.so.0 libfontconfig.so.1 libfreetype.so.6 libharfbuzz.so.0 \
           libz.so.1 libexpat.so.1 libX11.so.6 libdbus-1.so.3 libsystemd.so.0 \
           libdrm.so.2 libgbm.so.1 \
           libgtk-3.so.0 libgdk-3.so.0 libgdk_pixbuf-2.0.so.0 libatk-1.0.so.0 \
           libpango-1.0.so.0 libcairo.so.2; do
    [ -z "$(find "$BUNDLE/_internal" -maxdepth 1 -name "$lib*" -print -quit)" ] ||
        { echo "dist/bFlipper carries $lib, which belongs to the desktop" >&2; exit 1; }
done

# The licence texts of what the AppImage contains (packaging/third_party.py).
for text in LICENSE NOTICE licenses/LGPL-3.0.txt licenses/GPL-3.0.txt licenses/Python/LICENSE.txt; do
    [ -s "$BUNDLE/_internal/$text" ] ||
        { echo "dist/bFlipper lacks _internal/$text" >&2; exit 1; }
done

# The Qt plugins bFlipper cannot start or draw without: X11 and Wayland windows,
# and the SVG reader behind every icon and picture.
for plugin in platforms/libqxcb.so "platforms/libqwayland*.so" \
              imageformats/libqsvg.so iconengines/libqsvgicon.so; do
    [ -n "$(find "$BUNDLE" -path "*/plugins/$plugin" -print -quit)" ] ||
        { echo "dist/bFlipper lacks the Qt plugin $plugin" >&2; exit 1; }
done

# The Qt plugins that fit bFlipper into the desktop it runs on, and the OpenSSL
# plugin of Qt's network code. Qt loads each one only where it is asked for, and
# goes on without a theme plugin that does not load: the GTK theme (the file
# dialogs of GNOME, Xfce and the other GTK desktops; it uses the desktop's
# GTK 3), the theme that shows file dialogs through the desktop portal, windows
# and window frames on Wayland, OpenGL on X11, the compose key and IBus input
# methods.
for plugin in platformthemes/libqgtk3.so platformthemes/libqxdgdesktopportal.so \
              wayland-shell-integration/libxdg-shell.so \
              wayland-decoration-client/libadwaita.so \
              wayland-decoration-client/libbradient.so \
              wayland-graphics-integration-client/libqt-plugin-wayland-egl.so \
              xcbglintegrations/libqxcb-glx-integration.so \
              xcbglintegrations/libqxcb-egl-integration.so \
              platforminputcontexts/libcomposeplatforminputcontextplugin.so \
              platforminputcontexts/libibusplatforminputcontextplugin.so \
              tls/libqopensslbackend.so; do
    [ -n "$(find "$BUNDLE" -path "*/plugins/$plugin" -print -quit)" ] ||
        { echo "dist/bFlipper lacks the Qt plugin $plugin" >&2; exit 1; }
done

# What the programs and libraries in the bundle ask of the system. objdump prints
# "align 2**16" for each part of a file that is mapped, and the versions of the C
# library a file needs ("GLIBC_2.35").
headers="$(find "$BUNDLE" -type f \( -name '*.so' -o -name '*.so.*' -o -perm -u+x \) \
    -exec objdump -p {} + 2>/dev/null || true)"
GLIBC="$(grep -oE 'GLIBC_[0-9]+\.[0-9]+' <<<"$headers" | cut -d_ -f2 | sort -uV | tail -n 1 || true)"
[ -n "$GLIBC" ] || { echo "cannot tell which glibc dist/bFlipper needs (objdump)" >&2; exit 1; }
# Raspberry Pi 5 and Apple silicon run kernels with pages of 16 KiB. They cannot load a
# file whose parts are aligned to less.
if [ "$ARCH" = aarch64 ]; then
    align="$(sed -nE 's/^ +LOAD .* align 2\*\*([0-9]+)$/\1/p' <<<"$headers" | sort -nu | head -n 1)"
    [ "${align:-0}" -ge 14 ] ||
        { echo "dist/bFlipper has a file aligned to 2**${align:-0} bytes, less than a page of 16 KiB" >&2; exit 1; }
fi

rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/share/applications"

cp -a "$BUNDLE/." "$APPDIR/usr/bin/"
cp "$ROOT/packaging/linux/bflipper.desktop" "$APPDIR/usr/share/applications/bflipper.desktop"
cp "$ROOT/packaging/linux/bflipper.desktop" "$APPDIR/bflipper.desktop"

# appimagetool wants the icon at the AppDir root under the name the desktop
# entry gives, and in the icon theme for desktops that install the file.
cp "$ICONS/bflipper-256.png" "$APPDIR/bflipper.png"
for size in 16 24 32 48 64 128 256 512; do
    install -Dm644 "$ICONS/bflipper-$size.png" \
        "$APPDIR/usr/share/icons/hicolor/${size}x${size}/apps/bflipper.png"
done

# On a system that cannot run the program the loader would print "version GLIBC_2.38 not
# found" or "not found", or nothing anyone sees after a double click. AppRun says what is
# wrong first. It needs only a POSIX shell and goes on when it cannot tell. It also goes on
# where the processor is another one: an emulator (box64, QEMU) runs the program there and
# brings the loader and the C library. "uname -sm" and not "uname -m", because box64 answers
# that one with the processor it emulates.
cat >"$APPDIR/AppRun" <<APPRUN
#!/bin/sh
need_arch=$ARCH
need_loader=$LOADER
need_glibc=$GLIBC
APPRUN
cat >>"$APPDIR/AppRun" <<'APPRUN'
HERE="$(dirname "$(readlink -f "$0")")"

native=""
case "$need_arch $(uname -sm 2>/dev/null)" in
    # The second name of each is what a 32-bit system on such a processor says.
    "x86_64 Linux x86_64" | "x86_64 Linux i"?86) native=1 ;;
    "aarch64 Linux aarch64" | "aarch64 Linux armv"*) native=1 ;;
esac

problem=""
if [ -z "$native" ]; then
    :
elif [ "$(getconf LONG_BIT 2>/dev/null)" = 32 ]; then
    problem="This bFlipper needs a 64-bit system ($need_arch). The programs of this system are 32-bit, even if its kernel is not."
elif [ ! -e "$need_loader" ]; then
    problem="This bFlipper needs a Linux system for $need_arch with the GNU C library (glibc). This system has no $need_loader."
else
    found="$(getconf GNU_LIBC_VERSION 2>/dev/null)"
    found="${found#glibc }"
    case "$found" in
        [0-9]*.[0-9]*)
            major="${found%%.*}" minor="${found#*.}"
            minor="${minor%%[!0-9]*}"
            if [ "$major" -lt "${need_glibc%%.*}" ] ||
                { [ "$major" -eq "${need_glibc%%.*}" ] && [ "$minor" -lt "${need_glibc#*.}" ]; }; then
                problem="This bFlipper needs glibc $need_glibc or newer. This system has glibc $found: it is too old."
            fi
            ;;
    esac
fi
if [ -n "$problem" ]; then
    echo "bFlipper: $problem" >&2
    # A start by double click has no terminal. No window for an option: nobody waits there.
    case "${1-}" in
        --*) ;;
        *)
            if [ ! -t 2 ] && [ -n "${DISPLAY-}${WAYLAND_DISPLAY-}" ]; then
                if command -v zenity >/dev/null; then
                    zenity --error --title=bFlipper --text="$problem"
                elif command -v kdialog >/dev/null; then
                    kdialog --title bFlipper --error "$problem"
                elif command -v xmessage >/dev/null; then
                    xmessage "bFlipper: $problem"
                fi
            fi
            ;;
    esac
    exit 1
fi
exec "$HERE/usr/bin/bFlipper" "$@"
APPRUN
chmod +x "$APPDIR/AppRun"

OUT="$DIST/bFlipper-$VERSION-$ARCH.AppImage"
rm -f "$OUT"
runtime=()
if [ -n "${APPIMAGE_RUNTIME:-}" ]; then
    runtime=(--runtime-file "$APPIMAGE_RUNTIME")
fi
ARCH="$ARCH" VERSION="$VERSION" appimagetool --appimage-extract-and-run \
    ${runtime[@]+"${runtime[@]}"} "$APPDIR" "$OUT"
echo "$OUT (needs glibc $GLIBC)"
