# Contributing to bFlipper

How to set bFlipper up for development, what a change has to pass, and how a release is made.
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) describes the code itself: layout, device access,
pages, and the rules for release builds and updates.

## Setup and checks

Install [uv](https://docs.astral.sh/uv/) 0.13.7 or newer and git. uv uses Python 3.13 and
downloads it when it is missing.

Linux and macOS:

```sh
git clone https://github.com/Cir0cuit/bFlipper && cd bFlipper && uv sync --locked --extra test --extra dev
```

Windows (PowerShell):

```powershell
git clone https://github.com/Cir0cuit/bFlipper; cd bFlipper; uv sync --locked --extra test --extra dev
```

Run the checks before every commit. Linux and macOS:

```sh
uv run pytest -q && uv run ruff check src tests scripts packaging && uv run mypy src
```

Windows (PowerShell):

```powershell
uv run pytest -q; uv run ruff check src tests scripts packaging; uv run mypy src
```

The tests use a simulated Flipper and mocked web services. They never touch real hardware,
radio, Bluetooth or the network. They run on Qt's "offscreen" platform and open no window,
whatever `QT_QPA_PLATFORM` is set to in your shell.

Work on the `dev` branch. A push to `dev` and every pull request start the CI workflow
(`.github/workflows/ci.yml`), unless they change only documentation. A push to `main` starts no run: `main` only moves forward to a
commit that `dev` already has ("Releasing", step 5), and a second run would test that commit
again. "Run workflow" on the Actions page starts it by hand for any other branch. The workflow
has these jobs:

- `test` runs the tests on Ubuntu and Windows with Python 3.11, 3.12 and 3.13. A macOS row
  with Python 3.13 reports its result and does not block. Ubuntu on ARM64 has one row, with
  Python 3.13. The `plan` job chooses these rows (fewer in a private fork, see "Private
  forks"). Each row ends its log with the tests that failed and the tests it skipped, with
  the reason for every skip: tests written for one system are skipped on the others.
- `lint` runs ruff, mypy and `python scripts/build_icons.py --check` with the Python of the
  release builds.
- `guard` starts bFlipper on Python 3.10 and 3.14 and expects the refusal described under
  "Supported Python".

After changing `src/bflipper/resources/app.svg`, run `uv run python scripts/build_icons.py`
and commit `packaging/icons/`: the installers take their icons from there.

The pictures in `docs/screenshots/` come from `scripts/capture_screenshots.py`. It builds the
real window on Qt's "offscreen" platform at twice the pixel density, connects it to the
simulated Flipper of the tests, and serves the app catalog and the firmware from the mocked
web services of the tests. All names, keys and apps in the pictures are invented, and the
script never reads your own settings or keys. After a change to what a picture shows, run it
and commit the new pictures:

```sh
uv run python scripts/capture_screenshots.py
```

The text in the pictures is Noto Sans (`fonts-noto-core` on Debian / Ubuntu,
`google-noto-sans-fonts` on Fedora); the script stops when it is missing. Other Qt, FreeType
or Noto Sans versions can move a pixel here and there, so a run on another computer can
change pictures that show nothing new; commit only the pictures your change is about.

After new screenshots, `uv run python scripts/build_hero.py` redraws `docs/hero.png`, the wide
picture at the top of the README, from `archive.png`, `apps.png` and the app icon.

## Dependencies

- `pyproject.toml` gives lower bounds. `uv.lock` holds one exact version of every package for
  Windows, Linux and macOS, and only packages from PyPI. Development, CI and the release
  builds all install it with `uv sync --locked`, which fails when the lock no longer matches
  `pyproject.toml`.
- To move a package to a newer version, run `uv lock --upgrade-package <name>`. Then copy the
  new versions to `TESTED_VERSIONS` in `src/bflipper/core/runtime.py`, run the checks, and
  repeat the hardware checks of "Releasing", step 4, with a real Flipper.
- Packages with compiled code are listed under `no-build-package` in `pyproject.toml`: a
  missing wheel stops the install instead of starting a local compile.
- `tests/test_project_meta.py` holds these rules. When `test_lock_has_a_wheel_for_intel_macos`
  fails after `uv lock`, the named package no longer publishes a wheel for Intel Macs. Keep it
  on its last version with such a wheel for that system only, the way `pyproject.toml` does it
  for `cryptography`.
- `dbus-fast` is a dependency on Linux only. The `test` extra adds it on Apple silicon macOS so
  that the pairing agent can be tested there; on Windows and Intel macOS that test is skipped.
- PyInstaller is pinned to one exact version in the `build` extra, because it decides what a
  release build contains.
- A release file contains every package bFlipper needs, so it also carries their licence
  texts (`packaging/third_party.py`). For a new package, or a new version that drops its
  licence file, `test_every_bundled_package_has_a_licence_text` fails: put the text under
  `packaging/licenses`, name it in `WITHOUT_OWN_TEXT`, and add the package to `NOTICE` and,
  when users should see it, to the Licences dialog. Do not add a package under a licence that
  does not allow shipping it inside a GPL-3.0-only program.
- The tools the workflows download are pinned by SHA-256: uv in
  `packaging/requirements-uv.txt`, appimagetool and the AppImage runtime in
  `.github/workflows/release.yml`. When such a check fails because the file changed upstream,
  the release stays blocked until someone has looked at the new file and updated the pin.

## Supported Python

bFlipper runs from source on Python 3.11 to 3.13 and refuses every other version with exit
code 2, before PySide6 is imported (`src/bflipper/_preflight.py`). The reason is a real
failure: PySide6 up to 6.12.0 breaks Bluetooth pairing on Python 3.15, although its package
metadata allows that Python. Release builds bring Python 3.13 and are never refused.

- The range is written in four places that the tests keep equal: `MIN_PYTHON` and `MAX_PYTHON`
  in `_preflight.py`, `requires-python` in `pyproject.toml`, the list `supported` in the
  `plan` job and the `guard` matrix in `ci.yml`.
- To add a version: on a branch, raise `MAX_PYTHON` and `requires-python`, add the version to
  `supported` in the `plan` job, move the upper `guard` row one version up, run `uv lock`,
  and let CI run on all systems.
- `BUILD_PYTHON`, `.python-version` and `build` in the `plan` job of `ci.yml` name the Python
  of the release builds. Change them only after the hardware checks of "Releasing", step 4,
  passed on the new version.
- `BFLIPPER_ALLOW_UNTESTED_PYTHON=1` starts bFlipper from source on a Python newer than the
  range, for such trials. It does not help on an older Python, and it does not switch off the
  check for the Python 3.15 failure itself (`runtime.lazy_imports_broken()`), which runs after
  PySide6 is loaded.
- `_preflight.py` and `__main__.py` use no syntax newer than Python 3.8 and import only the
  standard library at the top, so an old interpreter prints the refusal and not a
  `SyntaxError`.

## Release builds

A release build is a PyInstaller folder that carries its own Python and Qt. It is wrapped as
a Windows installer and a portable ZIP, two Linux AppImages (x86_64 and ARM64) and two macOS
disk images. Code that is fine from source can fail there, so:

- Ask `bflipper.core.runtime.install_kind()` what kind of copy runs. Do not test `sys.frozen`
  yourself.
- Write files only to the folders of `bflipper.core.paths`, never next to the program.
- Start other programs with `runtime.popen()`. It gives them the system's environment and
  not the one that points into the bundle.
- Open web addresses, folders and files with `QDesktopServices.openUrl()`, or with
  `runtime.open_external()` when you need to know whether a program started.
- The command that starts bFlipper again is `runtime.launch_arguments()`, not
  `sys.executable`: inside an AppImage that path is gone after exit.
- A new kind of resource file needs its pattern under `package-data` in `pyproject.toml`.
- `bFlipper --self-test=FILE` must pass. From source, `uv run python -m bflipper --self-test`
  prints the same report.

The release workflow builds the folder with these two commands, on each system:

```sh
uv sync --locked --extra build && uv run --no-sync pyinstaller --noconfirm --clean packaging/bflipper.spec
```

The spec file stops on any Python other than 3.13. A release build (the workflow sets
`BFLIPPER_RELEASE_BUILD=1`) needs exactly the version in `.python-version`.

On Linux, PyInstaller copies the system libraries that Qt loads from the build machine, so
the AppImage is built on the oldest supported system: Ubuntu 22.04 for x86_64, and Ubuntu 24.04
for ARM64, because the PySide6 wheels for ARM64 are built there and tagged for its glibc
(`test_arm64_image_takes_the_pyside6_wheel` fails when that changes). Three rules decide what
stays in the folder, and `build-appimage.sh` stops when one is broken:

- The xcb-util libraries and libxkbcommon-x11 must be in it: Qt needs them to open an X11
  window, and they are not installed everywhere. The workflow installs them on the build
  machine first.
- The libraries every desktop has in its own version must not be in it: the C++ runtime,
  glib, fontconfig, FreeType, zlib, expat, X11 and D-Bus. GTK 3 must not be in it either.
  The spec file takes them out (`packaging/host_libraries.py`), with every system library
  that only they needed. A copy from the build machine would be loaded before the desktop's
  own, and the OpenGL drivers and GTK of a newer distribution do not work with it. PyInstaller
  itself never copies OpenGL or the Wayland client libraries.
- The Qt plugins that fit bFlipper into a desktop must be in it. They come with PySide6, so
  the build machine needs nothing for them: the GTK theme plugin (`libqgtk3.so`), the portal
  theme plugin, the Wayland shell and window frame plugins, the OpenGL plugins for X11, the
  compose key and IBus input plugins and the OpenSSL plugin.

The script also reads what every file in the folder asks of the system. The newest glibc symbol
version among them goes into `AppRun`, which says "This bFlipper needs glibc 2.38 or newer" on an
older system instead of leaving the user with an error of the loader, and which knows a 32-bit
system as well. On ARM64 the build stops when a library is aligned to less than 16 KiB: such a
file does not load on Raspberry Pi 5 and Apple silicon, whose kernels use pages of that size.

On GNOME, Xfce, Cinnamon, MATE and the other GTK desktops Qt picks the GTK theme plugin by
itself: it loads the GTK 3 of the desktop and gives bFlipper the desktop's file dialogs. No
other desktop has a theme plugin that fits: the one of KDE Plasma belongs to the desktop's
own Qt. There, and on a GTK desktop without GTK 3, a release build asks Qt for the portal
theme (`runtime.qt_theme_arguments()`), which shows the desktop's file dialogs through
xdg-desktop-portal. It asks only when the portal answers within 3 seconds
(`runtime.portal_answers()`): Qt's portal theme waits for the portal while the program
starts, about 25 seconds when the portal hangs. Without GTK 3 and without a portal Qt goes on
with a theme it has built in and its own file dialogs. `QT_QPA_PLATFORMTHEME` counts when it
names `gtk3` or `xdgdesktopportal`, the two theme plugins in the AppImage; no other theme can
be loaded.

The workflow starts each AppImage on three more systems. A container with the Ubuntu it was
built on has an X server, the libraries of the second rule and nothing else of Qt's needs: the
AppImage must open an X11 window with what it carries. The container says it is a GNOME desktop
and has no GTK: the self-test must pass and report no theme plugin. A container with the
current Fedora has GTK 3 and shows that the AppImage fits newer libraries: the self-test must
report `libqgtk3.so` as the loaded theme plugin and print no loader or fontconfig error, and
Fedora's OpenGL drivers, its GTK and the theme plugin must find every symbol next to the
libraries in the AppImage. A Debian container older than the AppImage allows (11 for x86_64, 12
for ARM64) must get the message about glibc. Add a library to `HOST_LIBRARIES` only when every
desktop has it, or when nothing but Qt's GTK theme plugin asks for it.

`packaging/smoke_test.py` starts a build with `--self-test` and compares the report with the
checkout. Its `installer` mode installs, updates and uninstalls for real, so it refuses to run
on a computer where bFlipper is installed or running. It is meant for the build machine.

## Releasing

1. `git switch dev`. The tree is clean and level with `origin/dev`, and CI is green for that
   commit.
2. Set `__version__` in `src/bflipper/__init__.py` to three plain numbers, for example
   `0.2.0`. It is the only place that names the version. bFlipper compares these numbers
   alone, so there are no `rc` or `beta` versions.
3. Optionally write `docs/releases/X.Y.Z.md`. It becomes the text of the release on GitHub
   and "What's New" in bFlipper. Without it GitHub generates the text from the merged pull
   requests.
4. Run the checks. With a real Flipper: pair over Bluetooth, connect over USB, sync the
   archive, open the remote control. This is required when `uv.lock` or the Bluetooth code
   changed.
5. Commit as `Release X.Y.Z`, then move `main` to that commit and push both branches:

   ```sh
   git switch main && git merge --ff-only dev && git push origin main dev && git switch dev
   ```

6. For the first release, and after a change under `packaging/`, `.github/` or to the
   updater: start the Release workflow by hand ("Run workflow" on GitHub, which is offered
   only for a workflow file that is on `main`). It builds and tests everything and publishes
   nothing. Download the files from the run and start them: GitHub deletes the files of a
   run after 3 days (`retention-days` in `release.yml`). Start the AppImage on a GNOME
   desktop and on KDE Plasma, and open a file dialog there (Archive, "Import file…"): the
   build machines have no desktop. On GNOME it must be the GTK dialog, on Plasma the one of
   Plasma.
7. Tag the commit on `main` and push the tag:

   ```sh
   git tag vX.Y.Z && git push origin vX.Y.Z
   ```

   The workflow checks that the tag equals `v` plus `__version__`, that the commit is on
   `main` and that the version is above every published one. It runs the tests, builds the
   six files, starts each of them, and creates the release with the files and
   `SHA256SUMS.txt`. Do not create the release on the GitHub page first: the newest release
   would have no files for as long as the build takes.
8. For a release that changes the updater, the installer or `core/runtime.py`: before step 7,
   set the repository variable `RELEASE_AS_PRERELEASE` to `true` (repository settings,
   Secrets and variables, Actions, Variables). The release is then published as a
   pre-release, which bFlipper offers only with "Offer bFlipper pre-releases" on (Settings,
   Debug). Update from the previous version on every system that way. Then untick "Set as a
   pre-release" on the release page and delete the variable.
9. Check each kind of copy: the previous version offers the new one and hands over as the
   README describes under "Updates", also the Windows installer while bFlipper sits in the
   tray.

### Private forks

Both workflows read `github.event.repository.private` at every run. In a private repository
GitHub's runners count against a monthly allowance, and a minute on macOS takes about ten times
as much of it as a minute on Linux, a minute on Windows almost twice as much. There CI runs the
tests on Linux with every supported Python (on ARM64, where a minute costs no more than on
x86_64, with Python 3.13) and on Windows with Python 3.13 only, and the Release workflow starts
no macOS runner: it builds the Windows installer, the portable ZIP and the two AppImages, and a
release has these four files and `SHA256SUMS.txt`. A copy of bFlipper on a Mac does not offer
such a release by itself; after "Check for updates" it says "This release has no download for
this computer. See the release page."

A copy of bFlipper asks the repository named by `REPO` in `src/bflipper/core/selfupdate.py`
for updates, and a private repository answers it with 404. A copy with a GitHub token in the
environment variable `BFLIPPER_GITHUB_TOKEN` reads its releases. Create a fine-grained token
on GitHub (Settings, Developer settings, Personal access tokens, Fine-grained tokens) with a
short expiration, for that one repository, with the repository permission "Contents" set to
read-only. Quit bFlipper, also from the tray, and start it from a terminal with the variable,
on Windows (PowerShell) for a copy in the folder Setup proposes:

```powershell
$env:BFLIPPER_GITHUB_TOKEN = "github_pat_..."; & "$env:LOCALAPPDATA\Programs\bFlipper\bFlipper.exe"
```

On Linux, in the folder of the AppImage:

```sh
BFLIPPER_GITHUB_TOKEN=github_pat_... ./bFlipper.AppImage
```

bFlipper sends the token only with its own requests for those releases on `api.github.com`
and writes it to no file. "GitHub did not accept the token in BFLIPPER_GITHUB_TOKEN." means
that the token is mistyped or has expired.

## Rules for published releases

- The files of a published version are never replaced: copies of bFlipper may have downloaded
  and checked them. A fix gets a new version number.
- To withdraw a release, mark it as a pre-release. GitHub's "latest release" is then the one
  before it. Do not delete it.
- Shipped copies depend on these, so they never change: the six file names
  (`bFlipper-<version>-windows-setup.exe`, `-windows-portable.zip`, `-x86_64.AppImage`,
  `-aarch64.AppImage`, `-macos-arm64.dmg`, `-macos-x86_64.dmg`) and `SHA256SUMS.txt`; the
  installer switches `/RELAUNCH` and `/WAITAPP`; the options `--quit`, `--after-update` and
  `--self-test`; the report keys `ok`, `problems`, `version`, `frozen`, `python`, `pyside6`
  and `resources`; the repository address `Cir0cuit/bFlipper`, which every copy asks for updates.
- Commit messages, tag messages and release notes describe the change and nothing else.
