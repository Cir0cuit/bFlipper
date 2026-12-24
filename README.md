# bFlipper

![bFlipper, a desktop companion app for the Flipper Zero](docs/hero.png)

[![Latest release](https://img.shields.io/github/v/release/Cir0cuit/bFlipper)](https://github.com/Cir0cuit/bFlipper/releases)
[![Licence: GPL-3.0](https://img.shields.io/badge/license-GPL--3.0-blue)](LICENSE)
[![Platforms: Windows | Linux](https://img.shields.io/badge/platforms-Windows%20%7C%20Linux-blue)](#install)
[![Build status](https://img.shields.io/github/actions/workflow/status/Cir0cuit/bFlipper/ci.yml?branch=dev&event=push&label=build&logo=github&logoColor=white)](https://github.com/Cir0cuit/bFlipper/actions/workflows/ci.yml)

Project page: https://cir0cuit.dev/bflipper

Desktop companion app for the Flipper Zero on Windows and Linux, over USB and Bluetooth.
It brings the features of the official Flipper Android app to the desktop, written in Python
with PySide6. The macOS builds are untested.

## bFlipper and qFlipper

bFlipper is an unofficial, independent project. It is not made by or affiliated with Flipper
Devices, the maker of the Flipper Zero. Their official desktop app is
[qFlipper](https://github.com/flipperdevices/qFlipper) (on GitHub).

| | qFlipper | bFlipper |
|---|---|---|
| Made by | Flipper Devices (official) | Independent (unofficial) |
| Connection | USB | USB and Bluetooth |
| Systems | Windows, macOS, Linux | Windows, Linux (macOS untested) |
| Repair a Flipper that does not boot | Yes (DFU mode) | No |
| Back up and restore settings and pairing (internal storage) | Yes | No (keys only, as a ZIP) |
| Command-line tool | Yes | No |
| Firmware updates | Official channels; `.tgz` or `.dfu` file | Official channels; `.tgz` file |
| Key archive, sync, share links | No | Yes |
| App catalog | No | Yes |
| Mfkey32, infrared Remotes Library | No | Yes |
| Live screen and control | Yes, PNG screenshots | Yes, PNG and GIF |
| Opens `flipperkey:` links and key files (.nfc, .sub...) | No | Yes (not on macOS) |
| Tray icon, "Find my Flipper" | No | Yes |

Use qFlipper to repair a Flipper that does not boot, to back up or restore its settings, or to
work from the command line; use bFlipper for Bluetooth, the key archive, the app catalog and the tools.

## Features

- **Device**: the Flipper's picture in its colour, connection and battery state, firmware and
  storage details, full device info (save to a file), "Find my Flipper" (beep and blink).
  Official firmware updates (Release, Release candidate, Development) with the changelog and
  Sub-GHz region setup, or an update from a `.tgz` file you choose.
- **Remote control** (on the Device page): the live Flipper screen with buttons and keyboard
  control, screenshots, GIF recording, unlock.
- **Archive**: keys on the Flipper (Sub-GHz, NFC, RFID, Infrared, iButton) mirrored to the
  computer, two-way sync, favourites, edit, share links (flpr.app) and emulation.
- **Apps**: the Flipper app catalog: browse, search, install, update and remove apps.
- **Tools**: Mfkey32 (recover MIFARE Classic keys from collected nonces, with an external helper
  program) and the infrared Remotes Library.
- **Files**: browse, upload, download, rename and delete files on the Flipper.
- **Settings**: theme, start-up and tray behaviour, default firmware channel, setting the
  Flipper's clock on connect, forgetting the Flipper and its Bluetooth pairing, log export,
  bFlipper update check, debug options (unlocked by clicking the version row eleven times)
  with a transfer stress test.
- A tray icon with "Find my Flipper"; bFlipper can keep running in the tray.
- **Links**: `flpr.app` key links, `flipperkey:` links, `lab.flipper.net` app and firmware links
  and key files (`.sub .rfid .nfc .ir .ibtn`) open in the right place, from Archive, Open link...
  or the command line: `bflipper "https://flpr.app/s#path=..."`. Archive > ... > "Open flipperkey:
  links and key files with bFlipper" registers it for the current user (Windows: `flipperkey:`
  protocol and "Open with" for key files; Linux: a `.desktop` handler and MIME type). A second
  start hands its links to the running bFlipper.

## Screenshots

The pictures show a simulated Flipper with invented keys and apps.

Device page in the light theme: connection, battery, firmware update and storage. Remote
control in the dark theme: the live screen and the Flipper's buttons.

<p>
<img src="docs/screenshots/device-light.png" width="49%" alt="Device page in the light theme with the Flipper's picture, battery level, firmware update card and device info">
<img src="docs/screenshots/device-remote.png" width="49%" alt="Remote control showing the Flipper's main menu on its live screen, with direction, OK and Back buttons and Save, Copy, Record GIF and Unlock">
</p>

Archive: the keys of every type with their sync state and favourites, and an infrared key
opened as a remote with one button per signal.

<p>
<img src="docs/screenshots/archive.png" width="49%" alt="Archive page listing Sub-GHz, RFID, NFC, infrared and iButton keys, each marked as synced, with categories on the left">
<img src="docs/screenshots/archive-remote.png" width="49%" alt="Key info of an infrared key with Edit, Share and Delete and a remote with Power, volume, channel and Mute buttons">
</p>

Apps: the catalog with screenshots of each app and Install or Update. Files: the Flipper's SD
card with upload, download and free space.

<p>
<img src="docs/screenshots/apps.png" width="49%" alt="Apps page with the app catalog, categories, sorting and Install, Update and Installed buttons">
<img src="docs/screenshots/files.png" width="49%" alt="Files page showing the folders on the Flipper's SD card with Upload, New folder, Download and Delete">
</p>

## Install

The files of every version are on the
[releases page on GitHub](https://github.com/Cir0cuit/bFlipper/releases); the sections below
say which one is for your system. Each file contains bFlipper together with Python and Qt, so
you do not have to install Python.

### Checking a download

Every release includes `SHA256SUMS.txt`. It shows that a download arrived undamaged. It does
not prove who made the file: it comes from the same place. Save it in the folder with your
download and check before you install or rename the download, because the list has the
published names.

Linux:

```sh
sha256sum -c --ignore-missing SHA256SUMS.txt
```

macOS:

```sh
shasum -a 256 -c --ignore-missing SHA256SUMS.txt
```

Windows (PowerShell); it prints `OK` or `BAD` for each bFlipper file in the folder:

```powershell
Get-FileHash .\bFlipper-*-windows-* | ForEach-Object { if (Select-String -Quiet -SimpleMatch $_.Hash .\SHA256SUMS.txt) { "OK   " + $_.Path } else { "BAD  " + $_.Path } }
```

### Windows 10 and 11 (64-bit)

`bFlipper-<version>-windows-setup.exe` installs bFlipper for your user account only and adds
it to the Start menu.

`bFlipper-<version>-windows-portable.zip` is the same program without an installer: unpack it
into a folder of its own and start `bFlipper.exe`. It uses the same settings and key archive
as an installed copy.

The files are not code-signed, so Windows may warn you before it starts them.

### Linux (x86_64)

`bFlipper-<version>-x86_64.AppImage` is built on Ubuntu 22.04, for distributions with glibc
2.35 or newer (Ubuntu 22.04, Debian 12, Fedora 36, or later). It carries Python, Qt and a
few small X11 libraries (xcb-util, libxkbcommon) that are not installed everywhere. It takes
from your system what every desktop has: the C and C++ runtime, glib, fontconfig, FreeType,
zlib, D-Bus, OpenGL and the X11 or Wayland client libraries. File dialogs are those of your
desktop: on GNOME, Xfce, Cinnamon and MATE the GTK 3 dialogs, and on KDE Plasma and every
other desktop the dialogs that xdg-desktop-portal offers. A desktop that has neither GTK 3
nor such a portal gets Qt's own file dialog. In the folder you downloaded it to:

```sh
mv bFlipper-*-x86_64.AppImage bFlipper.AppImage && chmod +x bFlipper.AppImage && ./bFlipper.AppImage
```

The file keeps that name when bFlipper updates itself. An AppImage mounts itself with FUSE;
on a system without FUSE, `./bFlipper.AppImage --appimage-extract-and-run` unpacks it into a
temporary folder and runs it from there. On a computer that other people use too, give it a
temporary folder of your own for that, because the name of the unpacked folder can be worked
out by anyone. The unpacked copy, about 200 MB, stays in that folder:

```sh
mkdir -p -m 700 ~/.cache/bflipper-tmp && TMPDIR=~/.cache/bflipper-tmp ./bFlipper.AppImage --appimage-extract-and-run
```

There is no build for ARM Linux.

For USB, your user must be allowed to use serial ports. Add it to the group that owns them,
then log out and in again.

Debian / Ubuntu / Fedora:

```sh
sudo usermod -aG dialout "$USER"
```

Arch:

```sh
sudo usermod -aG uucp "$USER"
```

Bluetooth needs BlueZ 5.55 or newer.

### macOS (untested)

`bFlipper-<version>-macos-arm64.dmg` is for Apple silicon, `bFlipper-<version>-macos-x86_64.dmg`
for Intel Macs; both are built for macOS 14 or newer. They are built automatically and nobody
has run bFlipper on a Mac yet: starting it, USB, Bluetooth and updates may all fail. The app
is not notarized, so expect macOS to object to the first start. Opening `flipperkey:` links
and key files with bFlipper is not available on macOS.

## Updates

bFlipper asks GitHub for the newest release when it starts and once a day while it runs. The
request goes to `api.github.com` and carries the bFlipper version. Turn it off in Settings,
About ("Check for updates automatically"). "Check for updates" in the same place asks at once.

For a newer release bFlipper opens a window with the release notes and three choices:
**Download**, **Skip This Version** (that version is not offered again) and **Remind Me in a
Week** (no check for seven days). Closing the window changes nothing: the release is offered
again at the next start. Download fetches the file for your system and checks its SHA-256
checksum against the one published with the release. A file without a published checksum, or
with another checksum, is not used. What the next button does depends on how bFlipper was
installed:

- Windows installer: **Install and Restart** runs the new installer, which closes bFlipper,
  installs the new version and starts it.
- AppImage: **Install and Restart** tries the new file out, puts it in place of the old one
  and starts bFlipper again. If bFlipper cannot write to the folder, or the file was moved
  since bFlipper started, **Show in Folder** saves the new file in your Downloads folder.
- Portable ZIP: **Show in Folder** saves the ZIP in your Downloads folder. Quit bFlipper,
  unpack it into a new folder and delete the old one.
- macOS: **Open Disk Image** saves the disk image in your Downloads folder and opens it.
- A run from source: **Open Release Page** opens the release on GitHub. Update with git.

Your settings and key archive are kept. bFlipper does not install an update while it updates
the Flipper's firmware, and the installer does not close a bFlipper that is busy with that:
it asks you to wait and run it again.

If an installation on Windows does not finish, run the installer again. At its next start
bFlipper says that the update was not installed and shows where the installer is. When
bFlipper does not start any more, the installer is in
`%LOCALAPPDATA%\Cir0cuit\bFlipper\Cache\selfupdate`.

Before you replace an AppImage by hand, quit bFlipper (also from the tray). After an update,
the previous AppImage stays in the hidden folder `.bflipper-update` next to the file until
the new version has started. bFlipper replaces the file only when that folder is its own;
otherwise, and when it cannot write next to the file, it saves the new version in your
Downloads folder.

## Uninstalling

- Windows installer: remove bFlipper in the Windows settings under Apps. This also removes
  the link and key file registration.
- Portable ZIP and AppImage: first turn off "Open flipperkey: links and key files with
  bFlipper" in Archive, or run the program with `--unregister-links`; then delete the folder
  or file.

Your settings, key archive, downloads and logs stay. To remove everything, also delete the
folders listed under "Where bFlipper keeps its files".

## USB

Plug in the Flipper and pick it in the connect dialog (the status panel at the bottom of the
sidebar). On Linux your user needs access to serial ports, see Install. Close qFlipper and
other serial tools first: only one program can use the port.

## Bluetooth pairing

The Flipper accepts a Bluetooth connection only after pairing with the 6-digit code it shows on
its screen. Pair once; the computer then reconnects by itself.

Before you start:

- Turn Bluetooth on, on the Flipper (Settings, Bluetooth) and on the computer.
- The Flipper takes one Bluetooth connection at a time. Close the Flipper app on your phone, or
  turn off the phone's Bluetooth, or the computer will not see the Flipper.
- The Flipper lists under its own name. Official firmware advertises it as "Flipper <name>";
  some other firmware uses the bare name.

### In bFlipper (Windows and Linux)

Open the connect dialog, choose Bluetooth, pick your Flipper and type the code shown on the
Flipper. If pairing fails, pair through the operating system as below and connect again.

### Windows 11 (system settings)

1. Settings, Bluetooth & devices, Add device, Bluetooth.
2. Pick the Flipper and type the code shown on the Flipper.
3. If the Flipper is not listed, set "Bluetooth devices discovery" to Advanced (Settings,
   Bluetooth & devices, Devices) and try again.

### Linux (bluetoothctl)

```text
bluetoothctl
power on
agent KeyboardDisplay
default-agent
scan le                       # wait for the Flipper, note its address, then: scan off
pair 80:E1:26:XX:XX:XX        # type the code shown on the Flipper
trust 80:E1:26:XX:XX:XX
disconnect 80:E1:26:XX:XX:XX  # closes the link that pairing left open
```

Older bluetoothctl versions use `menu scan`, `transport le`, `back`, `scan on` instead of `scan le`.

### Removing a pairing

In bFlipper: Settings, Flipper, Forget Flipper, with "Also remove the Bluetooth pairing" ticked.
Or remove the device in the system's Bluetooth settings (Linux: `bluetoothctl remove <address>`).
After "Unpair All Devices" on the Flipper, or after a rename that changes its Bluetooth address
(some firmware does that), remove the old pairing on the computer and pair again.

## Limitations

- Over Bluetooth the Flipper offers only its RPC protocol, not the text command line. Features
  that need the command line (heap and uptime figures, some app checks) work over USB only.
- Bluetooth is slow: expect a few KB/s. Install firmware updates over USB; over Bluetooth an
  update can take tens of minutes. The live screen also slows other Bluetooth transfers, so it
  runs only while the Remote control screen is open.
- bFlipper updates official firmware only. On a Flipper that runs other firmware it offers no
  update; installing official firmware over it replaces that firmware.
- On Momentum and RogueMaster firmware, sending Sub-GHz keys over Bluetooth is turned off: the
  only remote send path crashes that firmware. Use USB.
- Only one program at a time can use the Flipper over Bluetooth. Another program (qFlipper,
  for example) can use USB while bFlipper uses Bluetooth.
- File names on the Flipper must be plain printable ASCII without `\ < > * | " : ?`; the
  firmware hides or rejects other names.
- Mfkey32 needs an external helper program (GPL licensed, not shipped with bFlipper): the Tools
  page downloads `mfkey_desktop_cli` after you agree, or you choose your own program.
- Security: a computer paired over Bluetooth can unlock a PIN-locked Flipper, the same as the
  Android app. Remove pairings you no longer use.
- No push notifications: bFlipper checks for new firmware when the Flipper connects and for
  its own updates when it starts and once a day (both can be turned off in Settings).
- WSL2 has no Bluetooth. macOS builds are untested, see Install.
- To recover a Flipper that does not boot (DFU mode), use qFlipper.

## Compared with the Flipper Android app

bFlipper follows the screens and behaviour of the official Flipper Android app (ported under the
MIT licence, see [NOTICE](NOTICE)). Differences: a sidebar instead of tabs, with Files as its own
section and Remote control on the Device page; no home-screen widgets, Wear OS or push
notifications; USB as well as Bluetooth; a Flipper that runs other firmware gets no update offer
(official firmware can still be installed over it, after a confirmation); bFlipper finds its own
updates on GitHub, downloads and checks them, and installs them or hands them to you (see
Updates). For qFlipper, see [bFlipper and qFlipper](#bflipper-and-qflipper).

## Where bFlipper keeps its files

Settings, Files and logs shows the folders and opens them: settings, local key archive and
remotes, downloads (firmware, apps, catalog) and logs (`bflipper.log`). "Export logs" saves
the logs and version details in a ZIP file for bug reports.

- Windows: settings in `%APPDATA%\Cir0cuit\bFlipper`; key archive and remotes in
  `%LOCALAPPDATA%\Cir0cuit\bFlipper`, downloads in its `Cache` folder, logs in its `Logs`
  folder.
- Linux: settings in `~/.config/bFlipper`, key archive and remotes in
  `~/.local/share/bFlipper`, downloads in `~/.cache/bFlipper`, logs in
  `~/.local/state/bFlipper/log`.
- macOS: settings, key archive and remotes in `~/Library/Application Support/bFlipper`,
  downloads in `~/Library/Caches/bFlipper`, logs in `~/Library/Logs/bFlipper`.

Setting the environment variable `BFLIPPER_HOME` puts all of them in that one folder
instead. Keep that folder outside the program folder: replacing or removing the program
would delete your keys.

## Development

To run from source, install [uv](https://docs.astral.sh/uv/) 0.13.7 or newer and git. uv
uses Python 3.13, the version the releases are built with, and downloads it when it is
missing. `uv sync --locked` installs the exact package versions of `uv.lock`, which the
releases are built from.

Linux and macOS:

```sh
git clone https://github.com/Cir0cuit/bFlipper && cd bFlipper && uv sync --locked && uv run bflipper
```

Windows (PowerShell):

```powershell
git clone https://github.com/Cir0cuit/bFlipper; cd bFlipper; uv sync --locked; uv run bflipper
```

bFlipper refuses to start on a Python older than 3.11 or newer than 3.13: on Python 3.15 the
Qt library breaks Bluetooth pairing.

A run from source on an X11 desktop cannot open its window when `libxcb-cursor` is not
installed; bFlipper then prints the missing library names in the terminal.

Debian / Ubuntu:

```sh
sudo apt install libxcb-cursor0
```

Fedora:

```sh
sudo dnf install xcb-util-cursor
```

Tests, lint and type check, on Linux and macOS:

```sh
uv sync --locked --extra test --extra dev && uv run pytest -q && uv run ruff check src tests scripts packaging && uv run mypy src
```

Windows (PowerShell):

```powershell
uv sync --locked --extra test --extra dev; uv run pytest -q; uv run ruff check src tests scripts packaging; uv run mypy src
```

Tests use a simulated Flipper (USB and Bluetooth) that is part of bFlipper and mocked web
services; they never touch real hardware, radio or Bluetooth. They run on Qt's "offscreen"
platform and open no window, whatever `QT_QPA_PLATFORM` is set to in your shell.
[CONTRIBUTING.md](CONTRIBUTING.md) has the rules for dependencies, supported Python versions
and releases.

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): layout, page registry, how pages use the device
  controller, release builds and updates, conventions.
- [CONTRIBUTING.md](CONTRIBUTING.md): setup, checks, dependencies, supported Python versions and
  how a release is made.

## License

Copyright (c) 2026 Cir0cuit. GPL-3.0-only, see [LICENSE](LICENSE). bFlipper includes the
Flipper Zero protocol definitions (flipperzero-protobuf, Flipper Devices Inc.), which are
GPL-3.0 as part of the Flipper Zero firmware. Parts are ported from the MIT-licensed Flipper
Android App, see [NOTICE](NOTICE). The glyph data of the font HaxrCorp 4089 (CC BY-SA 3.0)
that bFlipper includes keeps its own terms, see [NOTICE](NOTICE). The infrared remote data that
bFlipper downloads at runtime is partly licensed under the AGPL-3.0 (Mi Remote database);
bFlipper does not include it.

The release files also contain Python, Qt and PySide6 (LGPL-3.0) and the other libraries
bFlipper uses, each under its own licence. [NOTICE](NOTICE) lists them, and every release
file carries their licence texts in its `licenses` folder (Settings, About, Licences shows
where it is).
