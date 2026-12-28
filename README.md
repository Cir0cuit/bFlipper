# bFlipper

![bFlipper, a desktop companion app for the Flipper Zero](docs/hero.png)

[![Latest release](https://img.shields.io/github/v/release/Cir0cuit/bFlipper)](https://github.com/Cir0cuit/bFlipper/releases)
[![Licence: GPL-3.0](https://img.shields.io/badge/license-GPL--3.0-blue)](LICENSE)
[![Platforms: Windows | Linux](https://img.shields.io/badge/platforms-Windows%20%7C%20Linux-blue)](#install)
[![Build status](https://img.shields.io/github/actions/workflow/status/Cir0cuit/bFlipper/ci.yml?branch=dev&event=push&label=build&logo=github&logoColor=white)](https://github.com/Cir0cuit/bFlipper/actions/workflows/ci.yml)

Project page: https://cir0cuit.dev/bflipper

Desktop companion app for the Flipper Zero on Windows and Linux, over USB and Bluetooth.
It brings the features of the official Flipper Android app to the desktop, written in Python
with PySide6. The macOS builds are untested, and the build for Linux on ARM64 is untested on
real hardware.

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
| Back up and restore the Flipper | Settings and pairings (internal storage) | Settings, pairings and the SD card; reads qFlipper's backups |
| Program for the terminal and scripts | Yes (backup, restore, firmware) | Yes, `bflipper-cli` (files, apps, screenshots, backup, firmware and more) |
| Firmware updates | Official channels; `.tgz` or `.dfu` file | Official channels; `.tgz` file |
| Key archive, sync, share links | No | Yes |
| App catalog | No | Yes |
| Mfkey32, infrared Remotes Library | No | Yes |
| Live screen and control | Yes, PNG screenshots | Yes, PNG and GIF |
| Opens `flipperkey:` links and key files (.nfc, .sub...) | No | Yes (not on macOS) |
| Tray icon, "Find my Flipper" | No | Yes |
| The Flipper's own command line in a window | No | Yes, over USB |

Use qFlipper to repair a Flipper that does not boot; use bFlipper for Bluetooth, the key archive,
backups that include the SD card, the app catalog and the tools.

## Features

- **Device**: the Flipper's picture in its colour, connection and battery state, firmware and
  storage details, full device info (save to a file), "Find my Flipper" (beep and blink).
  Official firmware updates (Release, Release candidate, Development) with the changelog and
  Sub-GHz region setup, or an installation from a `.tgz` file you choose.
- **Remote control** (on the Device page): the live Flipper screen with buttons and keyboard
  control, screenshots, GIF recording, unlock.
- **Backup** (on the Device page): "Back up..." saves the SD card and the settings, or the parts
  you choose, in one `.tgz` file, checks it and says what is missing. "Restore..." copies back what
  is not on the Flipper, asks before it replaces changed files and deletes nothing. It reads
  backups of qFlipper, too. Pairings and U2F keys are left out when the backup comes from another
  Flipper, unless you choose them.
- **Archive**: keys on the Flipper (Sub-GHz, NFC, RFID, Infrared, iButton) mirrored to the
  computer, two-way sync, favourites, edit, share links (flpr.app) and emulation. Drop files or
  whole folders on it to import them; select several keys with Ctrl+click, Shift+click or Ctrl+A
  to delete, restore, export or favourite them together.
- **Apps**: the Flipper app catalog: browse, search, install, update and remove apps.
- **Tools**: Mfkey32 (calculate MIFARE Classic keys from the nonces the Flipper collected at a
  reader), the infrared Remotes Library and the Flipper's command line.
- **Command line** (in Tools, over USB): run the Flipper's own commands (`help`, `log`,
  `subghz rx`, `storage`, `js`...) and read the output while they run. It has a history
  (Up and Down), Stop, copy and save, and buttons for questions such as "Are you sure (y/n)?".
  It keeps the last 5000 lines. The shell that `nfc` opens works too, with its own prompt and
  "Exit shell". Commands that reset, format, restart or turn off the Flipper ask first. While a
  command runs, sync and the other pages wait; going to another page or closing the window to the tray stops it.
- **Files**: browse, upload, download, rename and delete files on the Flipper. "Open on Flipper"
  (Ctrl+Enter) starts an app (`.fap`), runs a script (`.js`) or opens a key from any folder on the
  Flipper itself; a Bad USB script needs a Bluetooth connection for that, because it uses the USB
  port. "Save and run" in the text editor saves a script and runs it in one step.
- **In a terminal** (`bflipper-cli`): copy files, start apps, take screenshots, back up, restore and
  install firmware from a terminal or a script, without a window. See
  [bflipper-cli](#bflipper-cli-in-a-terminal).
- **Settings**: theme, start-up and tray behaviour, default firmware channel, setting the
  Flipper's clock on connect, forgetting the Flipper and its Bluetooth pairing, log export,
  bFlipper update check, debug options (unlocked by clicking the version row eleven times)
  with a transfer stress test.
- **Quick open** (Ctrl+K, or the magnifier at the top left): type a few letters to go to a page,
  an action, a key of the archive or an installed app. It opens the place and never sends or
  emulates by itself. F1 shows every keyboard shortcut.
- A tray icon with "Find my Flipper"; bFlipper can keep running in the tray.
- Closing bFlipper during a firmware update, a backup or restore, a file transfer or an app install
  asks first.
- **Links**: `flpr.app` key links, `flipperkey:` links, `lab.flipper.net` app links and
  key files (`.sub .rfid .nfc .ir .ibtn`) open in the right place, from Archive, Open link... or a
  terminal: `bflipper "https://flpr.app/s#path=..."`. Archive > ... > "Open flipperkey:
  links and key files with bFlipper" registers it for the current user (Windows: `flipperkey:`
  protocol and "Open with" for key files; Linux: a `.desktop` handler and MIME type). A second
  start hands its links to the running bFlipper.

## Screenshots

The pictures show a simulated Flipper with invented keys and apps.

Device page in the light theme: connection, battery, firmware update, storage and backup. Remote
control in the dark theme: the live screen and the Flipper's buttons.

<p>
<img src="docs/screenshots/device-light.png" width="49%" alt="Device page in the light theme with the Flipper's picture, battery level, firmware update card, device info and the Backup card">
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

### Linux (x86_64 and ARM64)

There is one AppImage for each processor; `uname -m` prints which one yours is:

- `bFlipper-<version>-x86_64.AppImage`, for `x86_64`, is built on Ubuntu 22.04, for
  distributions with glibc 2.35 or newer (Ubuntu 22.04, Debian 12, Fedora 36, or later).
- `bFlipper-<version>-aarch64.AppImage`, for `aarch64` (Raspberry Pi 4 and 5, ARM laptops,
  virtual machines on Apple silicon), is built on Ubuntu 24.04, for distributions with glibc
  2.38 or newer (Ubuntu 24.04, Debian 13, Raspberry Pi OS "trixie", Fedora 39, or later). See
  [ARM64](#arm64) for older and 32-bit systems.

An AppImage carries Python, Qt and a few small X11 libraries (xcb-util, libxkbcommon) that are
not installed everywhere. It takes from your system what every desktop has: the C and C++
runtime, glib, fontconfig, FreeType, zlib, D-Bus, OpenGL and the X11 or Wayland client
libraries. File dialogs are those of your desktop: on GNOME, Xfce, Cinnamon and MATE the GTK 3
dialogs, and on KDE Plasma and every other desktop the dialogs that xdg-desktop-portal offers.
A desktop that has neither GTK 3 nor such a portal gets Qt's own file dialog. In the folder you
downloaded it to:

```sh
mv bFlipper-*-"$(uname -m)".AppImage bFlipper.AppImage && chmod +x bFlipper.AppImage && ./bFlipper.AppImage
```

The file keeps that name when bFlipper updates itself. An AppImage mounts itself with FUSE;
on a system without FUSE, `./bFlipper.AppImage --appimage-extract-and-run` unpacks it into a
temporary folder and runs it from there. On a computer that other people use too, give it a
temporary folder of your own for that, because the name of the unpacked folder can be worked
out by anyone. The unpacked copy, about 200 MB, stays in that folder:

```sh
mkdir -p -m 700 ~/.cache/bflipper-tmp && TMPDIR=~/.cache/bflipper-tmp ./bFlipper.AppImage --appimage-extract-and-run
```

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

#### ARM64

The ARM64 AppImage is built and started automatically for every release, but nobody has used it
with a Flipper on a real ARM computer yet: USB and Bluetooth there are untested.

- It needs a 64-bit system. On the 32-bit Raspberry Pi OS `uname -m` can print `aarch64` too;
  `getconf LONG_BIT` then prints `32`, and bFlipper does not run there.
- It does not run on Debian 12, on Raspberry Pi OS "bookworm" or on Ubuntu 22.04, and says so
  when it is started there: the Qt libraries for ARM64 need glibc 2.38, and `uv` and `pip` find
  no other ones for bFlipper. Update the system, or run bFlipper from source with the Qt of
  conda-forge, see [Development](#development).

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

## bflipper-cli in a terminal

`bflipper-cli` does the everyday jobs without a window: in a terminal, over SSH, or in a script.
It comes with bFlipper:

| Installed as | Command |
|---|---|
| Windows installer | `%LOCALAPPDATA%\Programs\bFlipper\bflipper-cli.exe` |
| Portable ZIP | `bflipper-cli.exe` in the unpacked folder |
| AppImage | `./bFlipper.AppImage --cli` |
| From source | `uv run bflipper-cli` |

`bflipper-cli --help` lists the commands, `bflipper-cli put --help` explains one. Paths on the
Flipper start with `/ext`, the SD card:

```sh
bflipper-cli devices                      # which Flippers are there
bflipper-cli info                         # firmware, battery, free space
bflipper-cli ls -l /ext/subghz            # list a folder
bflipper-cli get /ext/nfc backups/        # copy a folder to this computer
bflipper-cli put remotes /ext/infrared    # copy a folder to the Flipper
bflipper-cli rm --recursive /ext/old      # delete a folder (asks first)
bflipper-cli screenshot menu.png          # a picture of the screen
bflipper-cli exec "storage info /ext"     # the Flipper's own command line (USB only)
bflipper-cli start /ext/apps/hello.js     # start an app, run a script or open a key
bflipper-cli backup flipper.tgz           # the SD card and the settings in one file
bflipper-cli restore flipper.tgz          # copy the files of a backup back (asks first)
bflipper-cli install update.tgz           # install a firmware package (asks first)
```

The others are `cat`, `mv` and `mkdir`.

Build an app, copy it to the Flipper and start it:

```sh
ufbt && bflipper-cli put dist/my_app.fap /ext/apps/Tools/ && bflipper-cli start /ext/apps/Tools/my_app.fap
```

A backup every night at three. The name of the file gets the date; this is a line for `crontab -e`
on Linux:

```text
0 3 * * * $HOME/bFlipper.AppImage --cli backup $HOME/flipper-backups/
```

The same on Windows (PowerShell):

```powershell
$cli = "$env:LOCALAPPDATA\Programs\bFlipper\bflipper-cli.exe"
New-Item -ItemType Directory -Force "$HOME\Documents\Flipper" | Out-Null
$job = New-ScheduledTaskAction -Execute $cli -Argument "backup `"$HOME\Documents\Flipper`""
Register-ScheduledTask "Flipper backup" -Action $job -Trigger (New-ScheduledTaskTrigger -Daily -At 3am)
```

Good to know:

- **Which Flipper:** the one saved in bFlipper, else the only one on USB. With several, choose one
  with `--port` (a port or the Flipper's name) or `--ble ADDRESS`. Pair over Bluetooth in the
  window first.
- **Only one program at a time can use the Flipper.** While the bFlipper window is connected,
  `bflipper-cli` ends with exit code 4 and says so: choose Disconnect in the window or its tray menu.
  A window that starts while a command runs connects when the command has ended.
- **Questions:** deleting a folder, `restore`, `install` and `exec` with a command that resets,
  formats, restarts or turns off the Flipper ask first. A script agrees with `--yes`.
- **`exec`** writes the output while the command runs. Ctrl+C, `--for SECONDS` or `--timeout SECONDS`
  stops a command that does not end by itself, such as `log`.
- **`backup`** ends with exit code 1 when a file could not be read; the rest is saved. `restore`
  leaves out what belongs to another Flipper or another firmware, and says so; `--force` restores it.
- **Exit codes:** 0 done, 1 failed, 2 wrong options or a question that needs `--yes`, 3 no Flipper
  found, 4 the Flipper is in use, 130 cancelled.
- **`--json`** writes one JSON object with the result. `ok` says whether all of it worked; if not,
  `error` has a `code` and a `message`.
- **Ctrl+C** stops cleanly: a file that was being copied is removed, and an old one stays whole.
- In Git Bash on Windows write `//ext/nfc`, because it changes paths that start with one slash.

## Limitations

- Over Bluetooth the Flipper offers only its RPC protocol, not the text command line. Features
  that need the command line (heap and uptime figures, some app checks, Tools > Command line)
  work over USB only.
- Bluetooth is slow: expect a few KB/s. Install firmware updates over USB; over Bluetooth an
  update can take tens of minutes. The live screen also slows other Bluetooth transfers, so it
  runs only while the Remote control screen is open. Cancelling a large download over Bluetooth
  closes the connection, the only way to stop the Flipper; bFlipper reconnects by itself.
- bFlipper updates official firmware only. A Flipper that runs other firmware gets no update offer;
  bFlipper can replace that firmware with official firmware, after a confirmation, or install a
  `.tgz` file you choose.
- A firmware update deletes the packages of earlier updates from `/ext/update` on the SD card.
- On Momentum and RogueMaster firmware, sending Sub-GHz keys over Bluetooth is turned off: the
  only remote send path crashes that firmware. Use USB. Holding Send sends the key once there.
- Some Sub-GHz keys can be received but not sent (on official firmware Somfy, Nice FloR-S, CAME
  Atomo and others). bFlipper does not send them: official firmware crashes when it is asked to.
- Only one program at a time can use the Flipper over Bluetooth. Another program (qFlipper,
  for example) can use USB while bFlipper uses Bluetooth.
- Backups: restoring settings and pairings needs USB and ends with a restart of the Flipper. A full
  backup over Bluetooth can take hours, so apps and firmware files are not chosen at first there.
  Files with accents or non-English letters in their names are not in a backup, because the Flipper
  does not give them out; over USB bFlipper names them. Backups are not encrypted, and qFlipper
  cannot restore those of bFlipper.
- "Open on Flipper" says that the app started. What the app finds wrong with the file is shown on
  the Flipper only.
- `bflipper-cli exec` and Tools > Command line take printable ASCII only.
- Archive syncs the keys that lie directly in the Flipper's key folders, up to 10 MB each. It
  names what it leaves out: folders you made inside them (their files are in Files), larger files
  and names this computer cannot store.
- File names on the Flipper must be plain printable ASCII without `\ < > * | " : ?`; the
  firmware hides or rejects other names.
- Mfkey32 takes a few seconds for every key that is in neither key dictionary on the Flipper.
- Security: on official and Unleashed firmware, a computer paired over Bluetooth can unlock a
  PIN-locked Flipper, the same as the Android app. Remove pairings you no longer use.
- While a Flipper is locked with a PIN its USB port is off. Momentum and RogueMaster firmware also
  refuse Bluetooth access then, unless "Allow BLE RPC While Locked" is on in their Lockscreen
  settings. bFlipper connects again after you unlock the Flipper.
- No push notifications: bFlipper checks for new official firmware when the Flipper connects and for
  its own updates when it starts and once a day (both can be turned off in Settings).
- WSL2 has no Bluetooth. macOS builds are untested, and so is the build for Linux on ARM64 on
  real hardware, see Install.
- To recover a Flipper that does not boot (DFU mode), use qFlipper.

## Compared with the Flipper Android app

bFlipper follows the screens and behaviour of the official Flipper Android app (ported under the
MIT licence, see [NOTICE](NOTICE)). Differences: a sidebar instead of tabs, with Files as its own
section and Remote control on the Device page; no home-screen widgets, Wear OS or push
notifications; USB as well as Bluetooth; bFlipper finds its own updates on GitHub, downloads and
checks them, and installs them or hands them to you (see Updates).
For qFlipper, see [bFlipper and qFlipper](#bflipper-and-qflipper).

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

On Linux for ARM64 this needs glibc 2.39 or newer (Ubuntu 24.04, Debian 13, Raspberry Pi OS
"trixie", Fedora 40, or later). On an older 64-bit system, such as Debian 12 or Raspberry Pi OS
"bookworm", take Python and Qt from conda-forge with
[micromamba](https://mamba.readthedocs.io/en/latest/installation/micromamba-installation.html).
These packages can be newer than the ones the releases are tested with:

```sh
git clone https://github.com/Cir0cuit/bFlipper && cd bFlipper
micromamba create -n bflipper -c conda-forge python=3.13 pyside6
micromamba run -n bflipper pip install -e . && micromamba run -n bflipper bflipper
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

Copyright (c) 2026 Cir0cuit. GPL-3.0-only, see [LICENSE](LICENSE). bFlipper includes the Flipper
Zero protocol definitions (flipperzero-protobuf, Flipper Devices Inc.), which are GPL-3.0 as
part of the Flipper Zero firmware. Parts are ported from the MIT-licensed Flipper Android App,
see [NOTICE](NOTICE). Mfkey32 calculates keys with the method of mfkey32v2 and crapto1
(GPL-3.0-or-later), written anew for bFlipper, see [NOTICE](NOTICE). The glyph data of the font
HaxrCorp 4089 (CC BY-SA 3.0) that bFlipper includes keeps its own terms, see [NOTICE](NOTICE).
The infrared remote data that bFlipper downloads at runtime is partly licensed under the
AGPL-3.0 (Mi Remote database); bFlipper does not include it.

The release files also contain Python, Qt and PySide6 (LGPL-3.0) and the other libraries
bFlipper uses, each under its own licence. [NOTICE](NOTICE) lists them, and every release
file carries their licence texts in its `licenses` folder (Settings, About, Licences shows
where it is).
