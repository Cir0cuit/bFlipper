#!/usr/bin/env bash
# Wrap PyInstaller's dist/bFlipper folder into an AppImage.
#
#   packaging/linux/build-appimage.sh <version>
#
# Writes dist/bFlipper-<version>-x86_64.AppImage. Needs appimagetool on PATH. Set
# APPIMAGE_RUNTIME to a runtime file to embed that one; without it appimagetool
# downloads the newest runtime.
set -euo pipefail

VERSION="${1:?usage: build-appimage.sh <version>}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
DIST="$ROOT/dist"
BUNDLE="$DIST/bFlipper"
APPDIR="$DIST/bFlipper.AppDir"
ICONS="$ROOT/packaging/icons"

[ -x "$BUNDLE/bFlipper" ] || { echo "dist/bFlipper is missing; run pyinstaller first" >&2; exit 1; }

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

cat >"$APPDIR/AppRun" <<'APPRUN'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/bin/bFlipper" "$@"
APPRUN
chmod +x "$APPDIR/AppRun"

OUT="$DIST/bFlipper-$VERSION-x86_64.AppImage"
rm -f "$OUT"
runtime=()
if [ -n "${APPIMAGE_RUNTIME:-}" ]; then
    runtime=(--runtime-file "$APPIMAGE_RUNTIME")
fi
ARCH=x86_64 VERSION="$VERSION" appimagetool --appimage-extract-and-run \
    ${runtime[@]+"${runtime[@]}"} "$APPDIR" "$OUT"
echo "$OUT"
