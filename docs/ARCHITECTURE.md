# bFlipper architecture

This document is the contract for everyone adding features. Read it before you change code.

## Layout

```
src/bflipper/
  __init__.py            __version__, the only place that names the version
  __main__.py            main(): every start (the bflipper command, python -m bflipper, the
                         release build); the command line options, then app.main()
  _preflight.py          the supported Python range and the refusal, before PySide6 is imported
  cli/                   bflipper-cli, the command line without a window; no Qt. _parser (options,
                         help), _commands, _session (which Flipper, the link, Ctrl+C), _console
                         (output, progress, questions), _errors (exit codes)
  selftest.py            --self-test: try this copy out without a window, report as JSON
  app.py                 main(): logging, start-up checks, QApplication, single instance,
                         settings, theme, controller, window, update controller, links and
                         files given on the command line
  flipper/               device layer; no Qt, imports nothing else from bFlipper
    transport.py         FlipperTransport: USB serial port, CLI and RPC on one port
    terminal.py          TerminalText: what the CLI prints as clean text while it arrives
    ble.py, ble_pair.py  BleTransport, scanning, pairing and bonds (bleak, BlueZ, WinRT)
    framing.py, proto/   RPC wire format and the generated protobuf messages (see NOTICE)
    device.py            FlipperDevice: the RPC protocol as Python calls, over either link
    screen.py            screen frames, pairing code and crash screen
    keyboard.py          the Flipper's on-screen keyboards
    forks.py             what differs between firmwares: fork_name(), Sub-GHz limits and protocols
    errors.py            FlipperError and its subclasses, RpcError
    testing/             FakeFlipper, FakeBlePeripheral and the firmware profiles (tests only,
                         not in the frozen build)
  core/                  no Qt imports, except core/qt_bridge.py; builds on flipper/
    runtime.py           what kind of copy runs (InstallKind), release file names, Windows
                         identifiers, the environment for programs bFlipper starts, Qt's
                         theme option on KDE Plasma
    paths.py             per-user folders (config, data, cache, log, Downloads); BFLIPPER_HOME
                         overrides
    settings.py          Settings, SavedDevice, SettingsStore (settings.json), Option and the
                         feature options (debug, firmware channel, clock sync, self-update)
    log.py               setup_logging(): rotating bflipper.log + uncaught exception hooks
    errors.py            NotConnected, UnsupportedFirmware, BleUnavailable; failure_text() (an error's
                         text for the user, with advice for a Flipper that does not answer)
    connection.py        ConnectionState (7 states), Status, derive_state(), unavailable() (shared wording)
    worker.py            OrderedWorker, Job, JobContext
    discovery.py         list_usb(), scan_ble(), pair(), unpair(), is_bonded(), open_device()
    running_window.py    which Flipper the running window uses: its answer, and how bflipper-cli asks
    http.py              SharedClient: an HTTP client that closes after its last request
    linklock.py          LinkLock: one bFlipper program at a time on a Bluetooth link
    device_service.py    DeviceService: one Flipper, one worker thread, reconnect, battery, frames
    qt_bridge.py         DeviceController, NetPool, GuiCaller (Qt signals on the GUI thread),
                         GuiCollector (Python's garbage collection on the GUI thread)
    clock.py             set_clock() device job
    keys/                key files: types, FFF parser, shadow files, local ArchiveStore, diff
    archive.py           3-way sync of the local archive with the Flipper (Synchronizer); its
                         docstring has the rules that keep a key from getting lost
    backup.py            back up and restore the SD card and /int as device jobs: plan(), create(),
                         compare(), restore(); its docstring has the rules
    backup_file.py       the backup file (.tgz): layout, the parts, writing, and reading one that is
                         not trusted (inspect())
    keyfiles.py          many key files at once: read folders, import into the archive, export
    emulate.py           Emulator: NFC/RFID/iButton emulation, Sub-GHz send, IR buttons
    launch.py            open a file of the Flipper on the Flipper: launch_target(), open_on_flipper();
                         start_by_name()
    deeplink.py          parse flpr.app / flipperkey: / lab.flipper.net/apps links and key files
    linkhandler.py       register bFlipper for flipperkey: links and key files (per user),
                         repair or remove the registration of this copy
    apps.py              install, update, uninstall and open catalog apps; app manifests;
                         backups of the firmware's own .fap files a catalog install replaced,
                         each with a record of what replaced it (<backup>.json)
    updater.py           firmware download, unpack, upload, region data, system update
    filemanager.py       file manager device jobs (list, upload, download, rename, delete)
    flipperfs.py         writes and renames that never lose a file: replace_file(), rename_path(),
                         check_space(), not_cancellable()
    screen.py            frames to RGB pictures, screenshots, GIF recording
    mfkey32.py           Mfkey32 reader data, the keys of a whole log, user dictionary
    crypto1.py           the key calculation of Mfkey32 (what mfkey32v2 calculates), standard
                         library only
    console.py           the command line for people: ConsoleSession (the job), Transcript (its text),
                         which commands are confirmed or refused, the history
    quickfind.py         Index: the search of quick open
    remotes.py           .ir / .irui files, saving remotes, sending IR signals
    selfupdate.py        SelfUpdater: bFlipper releases on GitHub, download and checksum
    updatestate.py       UpdateState: selfupdate.json in the data folder (skip, snooze, the
                         release found, an update being installed)
    selfapply.py         hand a download over: run Setup, replace the AppImage, save the file
    cloud/               web services: catalog, firmware, regions, infrared, sharing, changelog
  resources/             SVGs: icons/*.svg, app.svg, mockup/*.svg (see NOTICE)
  ui/
    main_window.py       sidebar from the page registry, status bar, tray icon, link routing
    theme.py             ThemeManager, Colors (LIGHT/DARK), the style sheet
    shortcuts.py         every keyboard shortcut: the pages take their keys from it, F1 lists it
    icons.py             icon(name, color), app_icon(), svg_icon()
    single_instance.py   one bFlipper per settings folder; later starts hand over their links,
                         and --quit asks the running one to quit
    desktop.py           web addresses, folders and files opened from a Linux release build
    updates.py           UpdateController: when to look for an update, when to offer it, the
                         hand-over and what is said after the restart
    pages/
      _base.py           Page, AppContext, register_page(), registered_pages()
      device.py          Device page; helpers device_common, device_info, device_update,
                         device_update_view (full-screen update), remote
      archive.py         Archive page; helpers archive_*, key_* (key screen, emulate, NFC editor)
      apps/              Apps page package (_model, _catalog, _installed, _detail, _widgets, _images,
                         _art, _dialogs, _screenshots)
      tools.py           Tools page; helpers tools_common, tools_mfkey32, tools_remotes,
                         tools_remote_setup, tools_remote_grid, tools_cli
      files.py           Files page; helpers files_view, files_editor, files_folders, files_launch
      settings/          Settings page package (_app, _device, _data, _logs, _debug, _stress,
                         _about, _licences, _widgets, _dialogs, _backup)
    dialogs/
      connect.py         ConnectDialog: USB ports or BLE scan, pairing
      pairing.py         PinDialog (closes by itself once the pairing was given up), ask_pin()
      backup.py          BackupDialog, RestoreDialog (opened by the Device page)
      changelog.py       ChangelogDialog, show_changelog()
      shortcuts.py       ShortcutsDialog, show_shortcuts(): the list behind F1
      update.py          UpdateDialog: offer, download, install or save a bFlipper release
    widgets/
      layout.py          page_layout(), card(), label() (plain=True for text from outside)
      connection_status.py  sidebar status widget
      flipper_mockup.py  FlipperMockup (device picture, live screen), frame_to_qimage()
      device_art.py      Picture, device_pixmap(), device_icon(): resources/device pictures
      battery.py         BatteryGauge (Android thresholds, charging bolt)
      toast.py           ToastHost: in-window notices with an action
      flow.py            FlowLayout: a row of buttons that wraps
      quick_open.py      QuickOpen: the Ctrl+K panel over the window's content
      search_keys.py     SearchKeys: Down, Enter and Esc in a search box above a list
      remote_text.py     RemoteTextBrowser, RemoteTextView, open_web_link(): text and links from outside
scripts/
  vector_drawable_to_svg.py   converter for the Android vector drawables in resources/
  build_icons.py         renders resources/app.svg into packaging/icons/ (--check: stale or not)
  capture_screenshots.py makes docs/screenshots/ from the real window, offscreen, on the
                         simulated Flipper and the mocked web services of the tests
  build_hero.py          makes docs/hero.png (the README header) from two
                         of the screenshots and resources/app.svg
packaging/
  bflipper.spec          PyInstaller one-folder build, the same spec on every system
  icons/                 rendered icons for the installers (PNG, .ico, .icns)
  windows/bflipper.iss   Inno Setup script of the Windows installer
  linux/                 build-appimage.sh, bflipper.desktop (the entry inside the AppImage)
  macos/build-dmg.sh     signs the bundle ad hoc and makes the disk image
  smoke_test.py          starts a build with --self-test and checks the report; its command line;
                         the installer and the portable ZIP on Windows
  host_libraries.py      Linux: which system libraries the bundle leaves to the desktop
  third_party.py         the licence texts a build carries for the software inside it
  licenses/              texts for software that ships none (LGPL, GPL, ICU, pyserial, PyObjC)
  requirements-uv.txt    the uv version of the workflows, with its hashes
.github/workflows/
  ci.yml                 tests on every supported Python, lint, the refusal of other Pythons
  release.yml            a pushed tag vX.Y.Z: tests, builds, starts every build, publishes
uv.lock, .python-version the exact package versions and the Python of the release builds
tests/                   pytest on the fake Flipper and fake BLE peripheral, no hardware
  flipper/               tests of the device layer (bflipper.flipper), with their own conftest.py
```

Keep `core/` free of Qt so the logic stays testable without a GUI and `bflipper-cli` starts
without it. Keep `flipper/` free of Qt
and of imports from the rest of bFlipper: `core/` and `ui/` import it, never the other way round.

## Device access

### The rule

Every call to the Flipper goes through **one worker thread** in `DeviceService`. Never call a
`FlipperDevice` method from the GUI thread and never keep your own reference to the device.
The firmware aborts a running upload when any other storage request arrives in the same session,
so parallel device access corrupts files.

### DeviceController (`core/qt_bridge.py`)

Pages get it as `self.ctx.controller`.

```python
class DeviceController(QObject):
    state_changed: Signal(Status)          # connection status changed
    info: Signal(DeviceInfo)               # after connect and after refresh_info()
    battery: Signal(Battery)               # polled every 30 s (BLE: GATT, USB: pwrinfo)
    frame: Signal(ScreenFrame)             # while a screen stream owner exists
    device_changed: Signal(SavedDevice | None)   # saved device changed (already in settings)
    exclusive_changed: Signal(str)         # `exclusive` or `occupied` changed
    error: Signal(str)                     # a job without on_error failed

    status: Status                         # properties: current values
    device_info: DeviceInfo | None
    last_battery: Battery | None
    saved_device: SavedDevice | None
    exclusive: str                         # what must not be cut off now ("Updating the firmware"), else ""

    occupied: str                          # what else jobs wait for ("the command line", "the backup"), else ""

    def submit(self, fn, on_done=None, on_error=None, on_progress=None, *,
               urgent=False, same_link=False, owner=None) -> Job: ...
    def connect_device(self, device: SavedDevice | None = None) -> None: ...
    def disconnect_device(self) -> None: ...           # status changes at once; cancels the running job
    def forget_device(self) -> Job: ...                # cancels the running job; returns the close job
    def set_exclusive(self, reason: str) -> None: ...  # "" clears it
    def set_occupied(self, by: str, on: bool = True) -> None: ...   # on=False: `by` gave it back
    def play_alert(self) -> None: ...                  # "Find my Flipper"
    def refresh_info(self) -> None: ...
    def set_screen_stream(self, owner: str, enabled: bool) -> None: ...
    def set_sync_progress(self, progress: float) -> None: ...   # 0.0-1.0, "Syncing p%"
    def end_sync(self, success: bool = True) -> None: ...       # "Synced" for 3 s
    def set_ignore_unsupported(self, ignore: bool) -> None: ...   # publishes the new status
```

### Jobs

```python
def read_favorites(device: FlipperDevice, ctx: JobContext) -> bytes:
    return device.storage_read("/ext/favorites.txt")

self.ctx.controller.submit(read_favorites, self._show, owner=self)
```

- `fn(device, ctx)` runs on the worker thread. `device` is a `bflipper.flipper.FlipperDevice`
  (USB or BLE, same API). Use only its public methods.
- `on_done(result)`, `on_error(exc)` and `on_progress(done, total)` run on the **GUI thread**.
- `owner=<widget>`: callbacks are dropped if the widget was deleted meanwhile. Always pass it
  from pages and dialogs.
- Without `on_error`, a failure shows in the status bar (`controller.error`); `FlipperCancelled`
  is silent.
- Progress: call `ctx(done, total)`, or pass `ctx` itself as the `progress=` argument of a
  device method (`device.storage_write(path, data, progress=ctx)`).
- What the user wanted at once and no longer waits for (a signal, an app start) is taken back with
  `job.withdraw()` when its screen is left: it cancels the job only if it has not started.
- Cancel: keep the returned `Job` and call `job.cancel()`. While the job runs, `ctx.cancel_event`
  is also the transport's `cancel_event`, so the device layer's loops and `device.sleep()` stop
  by themselves;
  your own loops call `ctx.check_cancelled()`. A job that has not started yet never runs.
  An upload stops after the part being sent and its incomplete file is deleted. A read can only
  be stopped by ending the RPC session: over USB a new one starts at once, over Bluetooth the
  link is closed (`transport.closed_by_cancel`) and the service makes it again before the jobs
  that wait, which then run (`status.message` is `RESTORING_TEXT` meanwhile). A cancelled read
  with little left to come is completed instead (`storage_read()`).
- `urgent=True` puts the job before waiting normal jobs (button presses, unlock, cancel paths).
  It never interrupts the running job.
- A job submitted while disconnected fails with `NotConnected`; on an unsupported protocol version
  with `UnsupportedFirmware` (unless the debug override is on). The same holds for a job that still
  waits when the user disconnects, forgets the Flipper or picks another one, also when a new link
  is up by the time its turn comes: a job never runs on a link made after the user left the one it
  was submitted for. The job running at that moment is cancelled (`FlipperCancelled`). A page must
  not show such a failure as its own error: by then `state_changed` has told it that the Flipper is
  gone.
- A link that breaks (the cable, the range, a restart) ends the waiting jobs as well: they fail
  with `NotConnected` at once and do not run on the link the service makes later. That can take
  minutes, and nobody expects a signal to be sent or a file to be deleted then. The one
  exception is the link that a cancelled Bluetooth read closed (above): it is made again at
  once, before the jobs that wait. `same_link=True` keeps a job off that link too (it ends with
  `FlipperCancelled`): for what the page forgets when the link goes, such as the start of an
  emulation, which nothing would show or stop then.
- `controller.status` is the state now; what a page was told with `state_changed` can be older when
  the GUI thread was busy, and a link can be gone and back before the page hears of either. Decide
  by the status you were given, not by asking again.
- Long transfers: split into steps only if every step leaves the Flipper consistent; the worker
  may run an urgent job between two of your jobs, never inside one.
- Replace, rename and move files on the Flipper with `core/flipperfs.py`: `replace_file()` for
  content, `rename_path()` for a name. `storage_write` cuts the old file off with its first
  part, and official firmware and Unleashed rename by copying: on a full card they cut the copy
  short, delete the source and answer OK. A copy that outlasts the wait for the answer raises
  `FlipperStillCopying`: show its text and call `wait_until_copied()` before the next request,
  because the Flipper answers nothing until it is done. Before an upload call
  `check_space(device, needed, root)`, which raises `NotEnoughSpace` with a text for the user.
- `job.wait(timeout)` exists for tests and core code; never call it on the GUI thread.

### Connection states (`core/connection.py`)

`NO_DEVICE` (nothing saved), `DISCONNECTED`, `CONNECTING`, `CONNECTED`, `SYNCHRONIZING`
(with `status.progress`), `SYNCHRONIZED` (3 s, then back to `CONNECTED`), `UNSUPPORTED`
(protobuf outside 0.3 <= v < 1.0). `status.is_connected` is true for the three connected states.
`status.text` is the label for the UI, `status.message` the last failure reason.

`Status` is the one source of truth about the connection. Nothing in the UI keeps its own idea
of it or its own words for it:

- `status.is_connected`: device jobs can run. `status.can_connect`: nothing is linked or being
  linked, so the action to offer is "Connect"; in every other state it is "Disconnect".
- `CONNECTING` covers the whole time the service tries to get a link: the open attempt and the
  waits between attempts after a failure or a dropped link (`status.message` holds the last
  failure). `DISCONNECTED` therefore always means that nobody is trying.
- `connect_device()`, `disconnect_device()` and `forget_device()` publish the new status at once,
  before the worker gets to close or open the link, and `status.device` is always the saved device.
  `controller.device_info` and `last_battery` are `None` from that same moment. Connecting again
  while an earlier attempt is still opening the link keeps the link that attempt makes; connecting
  while already connected does nothing, and neither does choosing the connected Flipper again.
  Disconnecting, forgetting, picking another Flipper and quitting cancel an attempt that runs: the
  service passes the job's cancel event to its opener (`discovery.open_device(target,
  cancel_event)`), so nobody waits for a Bluetooth timeout.
- `SYNCHRONIZING` is published when the sync job starts on the worker, not when it is asked for,
  and it ends with the link, not with the cancelled sync job. A sync that still waits for its
  turn is worded "Waiting to sync" everywhere (`SyncRunner.phase`); `SyncRunner.running` keeps
  blocking changes to the archive until the job has really ended.
- A device job waits while the sync or a firmware update holds the Flipper.
  `ctx.waiting_text(text, status)` gives the text to show for a job that was submitted and has
  not reported anything yet: "Waiting for the sync to finish...", "Waiting for the firmware
  update to finish...", "Waiting for the command line to finish..." (or the backup, the restore) or
  `text`. Who sets `occupied` passes its own name as `waits=`, so it does not wait for itself. Draw
  the text at the submit and again on `state_changed` and
  `exclusive_changed`, because the sync often starts just after the job was submitted (at
  every connect). Buttons that send to the Flipper at once (Remote control, the infrared
  screens) are off during the sync and show `SYNC_BUSY_TEXT`.
- With the debug option "Ignore unsupported firmware" an unsupported Flipper is published as
  connected (jobs run, `status.message` keeps the reason); toggling it publishes at once.
- `unavailable(status, purpose)` returns a `Notice` (title, text, one-line form, action) for the
  states in which jobs cannot run: no Flipper, connecting (with the reason of the last failed
  attempt, as in the sidebar), unsupported firmware. Pages show it
  through `ctx.unavailable(purpose)` and `ctx.notice_button(notice)`; every "Connect" button
  calls `ctx.connect_flipper()` (connect the saved Flipper, else let the user pick one).
- `status.name`, `status.summary` and `status.transport_text` word the sidebar and the tray.
- `controller.exclusive` is set while a firmware update holds the Flipper; every place that
  offers Disconnect, Forget or another Flipper is disabled meanwhile.
- Connect to controller signals with bound methods of the widget, not lambdas: Qt drops a
  bound-method connection together with the widget, a lambda keeps running on a deleted one.

The service reconnects after a dropped link (1, 2, 5, then every 10 s) until `disconnect_device()`
or `forget_device()`. When the transport knows why it lost the link (`BleTransport.lost_text`:
Momentum and RogueMaster close the session on a PIN lock), that is the `status.message`. While it
waits for a Flipper on USB it looks at the ports once a second and tries at once when the Flipper
is plugged in; "Try now" in the sidebar and the tray calls `connect_device()`. A saved USB Flipper
is found by its name (`discovery.usb_ports()`); the saved port follows it, and a port that belongs
to another device is never opened. A job that leaves the transport closed (`reboot()`, the end of a
firmware update) counts as a dropped link, so pages never reconnect by themselves. On connect it
reads protobuf version, `devinfo` properties, storage space of `/int` and `/ext`, and the battery.
Firmware older than protobuf 0.14 has no `property_get`: the service then reads `device_info()` and
`legacy_power_info()` and maps their keys to the property names (`_modern_keys()`). A connect
attempt that fails after the link was opened ends in `_fail_attempt()`, which shows the failure and
schedules the retry only while that Flipper is still the one the user wants.

`DeviceInfo` fields: `name, transport ("usb"|"ble"), address, color ("black"|"white"|"transparent"|None),
api (major, minor), fork ("Momentum", "Official", ...), properties (devinfo keys such as
"firmware.version"), storage {"/int": {"total", "free"}, "/ext": ... or None}`.
On current firmware `/int` is a folder on the SD card and answers with the card's numbers;
`flipperfs.internal_on_sd(info.storage)` tells, and no page shows them as space of its own.
`info.fork` is what the firmware reports: RogueMaster says `RM`. Show `forks.fork_name(info.fork)`
(`flipper/forks.py`) and ask the functions there which features a fork cannot take; do not compare
the string yourself.

### Firmware updates

Firmware comes from the official update directory (`DIRECTORY_URL` in `core/cloud/firmware.py`:
Release, Release candidate and Development) or from a `.tgz` file on this computer. A Flipper that
runs other firmware, or names none, gets no update offer and no notice
(`UpdateCheck.other_firmware`, `should_offer`). The user can replace its firmware with official
firmware on the Device page, after a confirmation.

- `installed_version()` has the table of what each project's build scripts write as branch and
  version. Read `scripts/version.py` and the CI files of the firmware before you change it.
- `parse_directory()` leaves out a channel whose package has no valid SHA-256 or no https URL.
- `core/updater.py` installs a downloaded package and a local file the same way: packages of
  earlier updates go from `/ext/update`, the free space is checked, the files are copied, the
  Flipper checks them and restarts into its updater. Every failure leaves the firmware as it is,
  with two exceptions: after `FailureReason.REBOOT` the Flipper installs the update at its next
  restart, and after `NO_ANSWER` it may, because it records the update before it answers.
- `/int/.region_data` is written with the update. Official firmware and Momentum send nothing
  without it; Unleashed does not read it (`uses_region_data()`). When the region server cannot be
  reached, the update goes on if the Flipper has region data already, or if a local file is
  installed on Unleashed.

### Backup and restore

`core/backup.py` copies file by file with the normal storage requests; `core/backup_file.py` knows
the file. Read both docstrings before you change them. In short:

- Every file belongs to one `Part`. `part_of(path)` decides by the path; `plan()` moves unchanged
  files that `/ext/Manifest` lists to `Part.FIRMWARE`. A new kind of file goes into `part_of()`.
- `/ext/.int` is never listed: it is `/int`. The card's id of the sync is not in a backup either, so
  that the first sync on a restored card merges and deletes nothing. `inspect()` leaves the same out of
  an archive that somebody made of the card (`is_skipped()`).
- A backup is read back before it replaces a file, and names what it lacks (`missing`, `hidden`).
- `restore()` uses `flipperfs.replace_file()`, puts `/int` last, does not stop inside it and restarts
  the Flipper (`restart=False` leaves that to the caller). It deletes nothing.
- `objections()` says which parts do not fit the connected Flipper: pairings of another one,
  the files of other firmware, settings over Bluetooth. `restore()` leaves them out and says so in
  `left_out`; `force=True` overrides all but the last.
- A backup file is never unpacked to the disk, and names, types and sizes are checked before use.
- The dialogs set `controller.occupied` while a job of theirs runs, and the Device page reports the
  copying itself as its `busy_reason()`. They are modal, so the rest of the window cannot start
  anything. `bflipper-cli` calls the same functions and shows `missing`, `hidden`, `left_out` and
  `kept`.

### Screen stream

Streaming is off by default (it slows BLE down). A page that shows the live screen
calls `controller.set_screen_stream("<page section>", True)` in `on_show()` and `False` in
`on_hide()`, and connects to `controller.frame`. Use `widgets.flipper_mockup.frame_to_qimage()`
to draw a frame. The stream comes back by itself after a reconnect.

### Bluetooth

`core/discovery.py` imports `bflipper.flipper.ble` / `ble_pair` only when called. Without BLE
support the functions raise `BleUnavailable`; check `discovery.ble_available()` first. Never use
bleak directly in bFlipper. Over BLE there is no CLI: `device.cli()` and CLI-based helpers raise
`FlipperUnsupported`; check `self.ctx.controller.device_info.transport` and offer USB-only
features only on USB.

### Emulating and sending keys

`Emulator` (`core/emulate.py`) and `IrEmitter` (`core/remotes.py`) start the Flipper's own app in
RPC mode. Rules that came from what the firmwares do:

- A Sub-GHz file goes to the Flipper only after `forks.cannot_send_subghz()` was asked about its
  protocol: official firmware crashes on one it can only receive. The lists in `flipper/forks.py`
  name what cannot be sent; add to them from the firmware's `lib/subghz/protocols`.
- On Momentum and RogueMaster `device.subghz_tx_file()` sends with `subghz tx_from_file` (USB
  only). The call lasts as long as the transmission, so cancel its job to stop the radio. A rolling
  code keeps what the firmware wrote into the file; a fixed code that changed is put back.
- The Infrared app stays open between signals (`device.leave_app_open()`). `app_start()`, `cli()`
  and the like close it by themselves; the screen closes it with `device.close_idle_app()` when it
  is left or after a few seconds (`ui/pages/_idle_app.py`).
- An error the app gives itself is shown in its words (`app_error_text()`), read before the app is
  closed.

### Opening a file on the Flipper

`core/launch.py` starts the app for a file with the file's path as argument, as the Flipper's own
Archive does. `launch_target(path)` decides by the name; `open_on_flipper(device, ctx, path)` is the
device job. `start_by_name(device, ctx, app, args)` starts an app without a file, for
`bflipper-cli start`. With `apps.open_app()` for the Apps page these are the only ways an app is
started for the user, so checks and texts are the same everywhere. `ctx.show_remote()` is the only
way to the remote control. Rules that came from what the firmwares do:

- `JS Runner` is a name only official firmware knows. The forks have it as a file they start by path,
  and RogueMaster keeps it in another folder (`forks.script_runners()`).
- NFC, 125 kHz RFID and iButton keys are emulated as soon as they open, and Bad USB types on a
  computer: confirm when `LaunchTarget.warning` is not empty. Sub-GHz and Infrared files only open.
- Bad USB is opened over Bluetooth only. During a session over USB official firmware and Unleashed
  refuse, Momentum and RogueMaster take the USB port from bFlipper. When its app is set to type over
  Bluetooth, the link ends after the start.
- The forks ask on the Flipper's screen before they start an app for another API major, answer
  nothing until then, and "Cancel" crashes Momentum. `apps.open_fap()` therefore reads the `.fap`
  first there and refuses it. That can take minutes, so the Files page calls the start off when it is
  left meanwhile (`files_launch.Launch`, which uses `before_start=`).
- A locked Flipper is refused: the app would run behind the lock screen.
- The script runner stays open after a script has ended. `replace_script=True` ("Save and run")
  closes it with `loader close`, which needs USB, and closes no other app.
- The answer says that the app started, not that it could read the file.

A rename or move is a copy on official firmware and Unleashed: it takes as long as the file is
large and is not atomic. `storage_rename()` waits accordingly and raises `FlipperStillCopying`
when the Flipper is still at it.

### Command line

`core/console.py` and `ui/pages/tools_cli.py`. A command is one device job,
`FlipperDevice.shell()`, for as long as it runs: sync and every other job wait in the queue, and
`controller.set_occupied()` makes `waiting_text()` and the sidebar say so. Leaving the screen,
another page, closing the window to the tray and quitting cancel the job, which sends Ctrl+C.

- `device.cli()` is for bFlipper's own commands, with a time limit and the text at the end.
  `on_output` gives the text out while it comes. `answer` is one character, or a function that is
  asked for what to type now.
- `nfc` and `subshell_demo` open a shell of their own (`cli_shell_alloc()` in the firmware) that
  ends with `exit`. `shell()` finds its prompt and asks `next_line` for the next command; when the
  job is cancelled it leaves that shell first. `exit` must never reach the main shell: it ends the
  session until the port is opened again.
- What is typed while a command runs goes to it only when the command reads text
  (`console.typing_end()`) or asks `(y/n)`. Every other command leaves it to the shell, which would
  run it as the next command.
- A stop sends Ctrl+C three times, and again until the prompt is there: `subghz tx_from_file` plays a
  recording ten times and looks at Ctrl+C in three places, where each look takes one away. What the
  shell says to those that are left over is no output.
- A command that does not look at Ctrl+C (`storage md5` of a large file) gets 5 seconds. Then the
  port is reopened, and if the Flipper does not answer the link is given up and made again later.
- `on_output` runs on the worker and only stores the text. A timer of the page fetches it, and
  `Transcript.take_change()` names the first line to redraw.
- To add a command that needs care or cannot work here, add it to the tables in `console.py`.
  `bflipper-cli exec` uses the same tables (`refusal(command, terminal=True)`), with `--yes` in place
  of the dialog.

## Non-device background work: NetPool

`self.ctx.net.submit(fn, on_done=None, on_error=None, *, owner=None)` runs `fn()` on a thread pool
(HTTP, BLE scans, pairing, file hashing, the key calculation of Mfkey32) and calls back on the GUI
thread. Failures without `on_error` show in the status bar. Never block the GUI thread on the
network. The pool's threads are daemons: a task still running at quit is dropped with the process,
so a task must not leave anything half-done that matters (write to a temporary file and rename it).
An HTTP client that is closed while such a task may still use it is a `core.http.SharedClient`: a
plain `httpx.Client` closes the socket under the request, and TLS then writes into the next file
that gets its number.

To wait for the user from a background thread (for example a PIN prompt), use
`GuiCaller.call(fn)`: it runs `fn` on the GUI thread and returns its result to the waiting thread.
It raises `GuiClosed` once the caller was closed or deleted, or the event loop ended; a PIN
provider should then return `None`.

### Qt objects end on the GUI thread

Only the GUI thread may destroy a widget, a pixmap or a timer. Two things take care of it, and
neither needs help from a page:

- Python collects garbage in whichever thread creates an object, also in a worker, while the
  window paints. `app.main()` therefore makes a `GuiCollector` before the first thread starts. It
  switches the automatic collection off and collects from a timer, by the thresholds of `gc`.
  Never call `gc.collect()` or `gc.enable()` in a worker. `bflipper-cli` has no Qt objects and
  keeps Python's own way.
- The functions passed to `submit()`, their results and errors often refer to a dialog that is
  closed by the time the task ends. The bridge holds them until the worker has dropped its own
  references (`on_left`) and lets go of them on the GUI thread.

## Pages

### Page registry API (`ui/pages/_base.py`, re-exported by `bflipper.ui.pages`)

```python
@dataclass
class AppContext:
    controller: DeviceController
    net: NetPool
    settings: SettingsStore
    theme: ThemeManager
    navigate: Callable[[str], None]     # navigate("apps")
    notify: Callable[..., None]         # notify(text, action_text="", action=None, *, error=False): a notice
    open_action: Callable[[object], bool]   # hand a parsed link to the page that handles it
    choose_device: Callable[[], None] | None    # open the dialog to pick a Flipper
    def unavailable(self, purpose="use it", status=None) -> Notice | None: ...   # why jobs cannot run now
    def notice_button(self, notice) -> tuple[str, Callable | None]: ...          # its button: text, action
    def show_remote(self) -> None: ...                                           # the remote control
    def connect_flipper(self) -> None: ...                                       # every "Connect" button
    def waiting_text(self, text, status=None) -> str: ...                        # text of a job that still waits

class Page(QWidget):
    section: ClassVar[str]   # unique id
    title: ClassVar[str]     # sidebar text
    icon: ClassVar[str]      # resources/icons/<icon>.svg
    order: ClassVar[int]     # sidebar position
    def __init__(self, ctx: AppContext, parent: QWidget | None = None): ...
    def on_show(self) -> None: ...   # became visible
    def on_hide(self) -> None: ...   # another page became visible
    def shutdown(self) -> None: ...  # app quits
    def busy_reason(self) -> str: ...  # what quitting would cut off ("Uploading files"), else ""
    def open_action(self, action: object) -> bool: ...  # a parsed link, ShowFolder(path), ShowRemote(); False if not ours
    def commands(self) -> list[Command]: ...  # what quick open (Ctrl+K) offers of this page

def register_page(cls) -> cls          # class decorator; ValueError on a duplicate section
def registered_pages() -> list[type[Page]]   # imports every ui/pages module not starting with "_"
```

Current sections and orders: device 10, archive 20, apps 30, tools 40, files 50, settings 90.

### How to add or replace a page

1. Replace `ui/pages/<section>.py` (or turn it into a package `ui/pages/<section>/__init__.py`;
   delete the module then). Nothing else changes: the main window builds the sidebar from the
   registry.
2. Subclass `Page`, set `section`, `title`, `icon`, `order`, decorate with `@register_page`.
3. Build the UI in `__init__` with `page_layout(self, self.title, subtitle)` and `card()`.
4. Read device data with `controller.submit(..., owner=self)`; react to `state_changed`
   (refresh when `status.is_connected` becomes true, clear when it becomes false). Draw what
   the page shows from the status delivered last plus the page's own state, in one place, and
   never leave what an earlier state put on screen: not connected shows `ctx.unavailable(...)`
   with `ctx.notice_button(...)`; connected with the first job still out shows a waiting state
   (`ctx.waiting_text`), since that job may queue behind the sync for minutes; a job result that
   arrives after the link went away (`NotConnected`, or a cancel caused by the disconnect) is
   not an error of the page.
5. Start streams and timers in `on_show()`, stop them in `on_hide()`; cancel jobs in `shutdown()`.
   At quit the job running at that moment is cancelled first; jobs queued afterwards, and those
   still waiting, run before the link closes (jobs not started within 5 s are cancelled), so
   `shutdown()` can queue the job that stops a transmission. The GUI does not wait: `main()`
   waits for the worker after the event loop ended and closes the link under a job still stuck
   at the deadline (`transport.abort()`, the one call that does not wait for the running request).
   Long jobs must call `ctx.check_cancelled()` between steps.
   Closing the window and the tray's Quit go through `MainWindow.request_quit()`, which asks
   first while `controller.exclusive` is set or a page's `busy_reason()` is not empty.
   `quit_app()` never asks: updates, `--quit`, signals and the end of the event loop use it.
6. Sub-screens (Remote Control, Full Info, app details) live inside your page, for example in a
   `QStackedWidget`; put shared widgets in `ui/widgets/`, dialogs in `ui/dialogs/`.
7. New icons: 24 x 24 SVG line icons drawn with `#000000` (recoloured at runtime) in
   `resources/icons/`.
8. Add tests: core logic in `tests/test_<module>.py` with the fake Flipper, and at least one
   offscreen construction test of the page.

Helper modules that are not pages go in `ui/pages/_<name>.py` (leading underscore, not imported
by the registry), inside the page's package, or next to the page with a name that starts like
the page's (`tools_common.py`, `key_screen.py`). The registry imports those too, so they must
never call `register_page`.

### Quick open and keyboard shortcuts

Ctrl+K lists the pages and what each page returns from `commands()`, read each time it opens: a
`Command` has a title, `run()`, other words it is found by, and in `disabled` why it cannot be used
now (`ctx.unavailable(...)`). `run()` opens the place where something can be done. It never sends
a signal, emulates or deletes, and "Open on Flipper" asks before it starts anything. The list can
have thousands of keys, so `commands()` starts no device job and no request. The panel keeps the
keyboard until it closes, so a widget that acts while a key is held lets go in `focusOutEvent()`
(buttons do that by themselves).

A shortcut gets an entry in `ui/shortcuts.py`, and the page takes its keys from there
(`shortcuts.first("files.search")`, `shortcuts.sequences(...)`). A key that `keyPressEvent()`
handles gets an entry too. `tests/test_ui_quick_open.py` fails for a `QShortcut` or `QAction` of
the window that is not in the list.

A text that names a key takes the name from the same list: `shortcuts.with_keys("Save", "dump.save")` is
"Save (Ctrl+S)", and "Save (⌘S)" on a Mac; `shortcuts.key_name("Return")` is the name of any other
key. A test fails for a text in `ui/` that spells a key itself.

### Links

`MainWindow.open_link(text)` parses a link or key file path (`core.deeplink.parse`) and passes
the action to `ctx.open_action(action)`, which offers it to each page's `open_action(action)`
until one returns `True`, then shows that page. Archive takes key links and files, Tools
`OpenMfKey32`, Device `OpenUpdate`, Apps `OpenApp`. Links and files given on
the command line (`bflipper <link or file>`) are opened at start; "Command line and single
instance" below has the rules.

## Settings

`SettingsStore` (`self.ctx.settings`) writes `settings.json` in the user config folder on every
change. Core fields: `theme`, `auto_connect`, `saved_device`, `ignore_unsupported_version`,
`last_section`, `minimize_to_tray` (change them with `settings.update(field=value)`). Feature
values go in a namespace named after the section: `settings.get("apps", "sort", "newest")`,
`settings.set("apps", "sort", "updated")`. Values must be JSON-serialisable. Do not add core
fields for one feature. `update()` and `set()` do not raise when the file cannot be written: the
value counts at once, the next change or the quit saves it, and the window shows one notice. A
settings file that cannot be read is not overwritten, and a damaged one is kept as
`settings.json.bad`. A value that more than one page reads is an `Option` in
`core/settings.py` (`FIRMWARE_CHANNEL.get(store)`, `SYNC_CLOCK.set(store, True)`); a stored value
of the wrong type reads as the default.

The notes and favorites of the archive (`archive/index.json`, `core/keys/index.py`) follow the same
rules, because they are nowhere else on the computer. While they cannot be read, sync leaves the
Flipper's favorites alone; when they are lost, it takes them from the Flipper again.

Folders: `core.paths.config_dir()`, `data_dir()` (local key archive, remotes), `cache_dir()`
(catalog, firmware downloads), `log_dir()`, and `downloads_dir()` (the user's Downloads
folder, for a file the user has to handle). Tests set `BFLIPPER_HOME` to a temp folder.
`settings.json` is in the roaming profile on Windows; what belongs to one computer goes in the
data folder (the update state, `selfupdate.json`).

## Theme

`ThemeManager` applies Fusion, a palette and one style sheet; it follows the OS light/dark
scheme unless the user picked one. The colours and widgets are bFlipper's own on every
system; file dialogs are the system's (on Linux see "Rules for release builds"). Do not set
colours in widget style sheets. Use:

- `QPushButton` with `setProperty("primary", True)`: orange main action (one per view);
- `QFrame` with `setProperty("card", True)` (or `widgets.layout.card()`): panel;
- `QLabel` with `role` `"title"`, `"subtitle"` or `"muted"` (`widgets.layout.label()`).

Custom painting reads `self.ctx.theme.colors` (`Colors`: window, surface, surface_alt, text,
text_muted, border, accent `#FF8200`, accent_text, accent_soft, success, warning, danger) and
repaints on `theme.changed`.

## Runtime and packaging

### Supported Python

bFlipper runs from source on Python 3.11 to 3.13. `_preflight.py` holds the range
(`MIN_PYTHON`, `MAX_PYTHON`) and `BUILD_PYTHON`, the Python of the release builds;
`tests/test_project_meta.py` keeps them equal to `requires-python`, `.python-version` and the
CI matrix.

- `_preflight.require_supported_python()` is called in two places: first thing in
  `__main__.main()`, and at the top of `app.py` above the PySide6 imports, for a launcher that
  starts at `bflipper.app:main`. On another Python it writes its message to standard error (a
  message box on Windows without a console) and exits with code 2. A release build is never
  refused.
- The reason is PYSIDE-3471: importing PySide6 up to 6.12.0 breaks the lazy imports of
  Python 3.15, and `asyncio`'s default executor fails with it, which stops Bluetooth pairing.
  The package metadata of PySide6 does not exclude that Python, so bFlipper keeps its own list.
- `app.main()` also calls `runtime.lazy_imports_broken()` after PySide6 is loaded and does not
  start when it is true, also with `BFLIPPER_ALLOW_UNTESTED_PYTHON=1` set.
- The same goes for `runtime.pyside_loses_references()`. PySide6 6.12.0 returns `None` and
  `True` without counting the reference. On Python 3.11 that ends the process with
  "deallocating None" after some 200 page changes; from 3.12 on these objects are immortal.
  `pyproject.toml` leaves 6.12.0 out, and the check finds an environment that still has it.
- `_preflight.py` and `__main__.py` use no syntax newer than Python 3.8 and import only the
  standard library (and `_preflight`) at the top. Everything else is imported inside
  `main()`, after the check.

[CONTRIBUTING.md](../CONTRIBUTING.md) has the steps for adding a Python version.

### Kinds of copies

`core.runtime.install_kind()` says how the running copy got onto the computer. The update
flow and the About page ask it.

| `InstallKind` | When | Update |
|---|---|---|
| `SOURCE` | not a PyInstaller build | release page |
| `WINDOWS_INSTALLER` | the registry entry of Setup names the program's folder | Setup |
| `WINDOWS_PORTABLE` | any other Windows build | ZIP to Downloads |
| `APPIMAGE` | `APPIMAGE` names a file and the program is inside `APPDIR` | file replaced |
| `MACOS_APP` | the program is inside an `.app` bundle | disk image opened |
| `FOLDER` | any other build on Linux or macOS (a `dist/` folder) | release page |

`runtime.ASSET_SUFFIX` maps a kind and a processor architecture to the release file
`bFlipper-<version>-<suffix>`. The architecture is that of the program and not of the kernel
(`runtime.build_arch()`): `arm64` for the file that ends in `aarch64.AppImage`. The release
workflow writes the same six names and `tests/test_packaging.py` compares them. Shipped copies
look for the exact name, so a name is never changed. "Updates" below says what a copy does with
a release that lacks its file (a private fork builds no macOS files, see CONTRIBUTING.md,
"Private forks").

### Rules for release builds

A release build is a PyInstaller folder (`packaging/bflipper.spec`) whose launcher points the
dynamic loader and Qt at the libraries inside the bundle.

- Ask `runtime.install_kind()` or `runtime.is_frozen()`. Do not test `sys.frozen` yourself.
- Write only through `core.paths`. The program folder is replaced by an update.
- Start other programs with `runtime.popen()`. It passes `runtime.system_environment()`,
  the environment without the bundle's library paths; a program started with the inherited
  one loads bFlipper's copies of Qt, glib and libstdc++ and fails without a message. For
  `subprocess.run`, pass `env=runtime.system_environment()`.
- Open web addresses, folders and files with `QDesktopServices.openUrl()` as usual. In a
  Linux release build `ui/desktop.py` routes it through `runtime.open_external()`; when
  nothing starts, the address is copied to the clipboard and a notice says so. Call
  `runtime.open_external()` yourself when the caller must know whether a program started.
- The command that starts bFlipper again is `runtime.launch_arguments()`: the AppImage file
  (with `--appimage-extract-and-run` when it runs unpacked), else `sys.executable`. The link
  handler stores it, and `core.linkhandler.repair()` rewrites a registration at start whose
  program is gone or is this copy in an older form. `repair()` runs desktop database tools,
  so it stays off the GUI thread.
- A new kind of resource file needs its pattern under `package-data` in `pyproject.toml`
  (the spec collects every data file of the package; a test compares both).
- The spec writes `build_info.json` into the bundle (version, commit, Python, package
  versions). `runtime.TESTED_VERSIONS` must equal `uv.lock`; `runtime.dependency_drift()` is
  logged at start and is a failed check in a release build's self-test.
- `bflipper.flipper.testing` is not in a release build.
- A Linux build carries Python, Qt and the xcb-util and libxkbcommon libraries, which are
  not installed everywhere. What every desktop has in its own version stays out
  (`packaging/host_libraries.py`): the C++ runtime, glib, fontconfig, FreeType, zlib, expat,
  X11 and D-Bus, GTK 3, and every system library that only those needed. Copies from the
  build machine would be loaded before the desktop's own, and the desktop's OpenGL drivers
  and GTK do not work with older ones. The result does not depend on what the build machine
  has installed.
- The first program in an AppImage is the shell script `AppRun`, which `build-appimage.sh`
  writes. It ends with exit code 1 and a message on a system with 32-bit programs, without
  glibc or with an older one than the bundle needs, and shows the message in a window as well
  when there is no terminal and no option was given. On a computer with another processor it
  checks nothing: there an emulator (box64, QEMU) brings the loader and the C library.
- A Linux build carries two of Qt's theme plugins. On GNOME, Xfce, Cinnamon, MATE and the
  other GTK desktops Qt picks the GTK one from `XDG_CURRENT_DESKTOP`; it uses the GTK 3 of
  the desktop and shows the desktop's file dialogs. On every other desktop, and on a GTK
  desktop without GTK 3, `app.main()` passes `runtime.qt_theme_arguments()` to
  `QApplication`: the portal theme, which shows the desktop's file dialogs through
  xdg-desktop-portal. Plasma's own theme plugin is built for the desktop's Qt and cannot be
  loaded, and the other desktops have none. The portal theme is asked for only after
  `runtime.portal_answers()` got an answer from the portal within 3 seconds: Qt's portal
  theme waits for the portal while `QApplication` is created, about 25 seconds when the
  portal hangs. Without GTK 3 and without a portal Qt uses a built-in theme and its own file
  dialogs. `QT_QPA_PLATFORMTHEME` counts when it names `gtk3` or `xdgdesktopportal`; no
  other theme is in the bundle. Name a theme in an option for `QApplication`, never in that
  variable: programs bFlipper starts would inherit it.
- Every build carries the licence texts of the software inside it in the folder `licenses`
  of the bundle (`packaging/third_party.py`): from each package's metadata, from
  `packaging/licenses` for packages that ship none, the interpreter's, and on Linux the
  copyright files of the Ubuntu packages the copied libraries come from. A release build
  stops when a text is missing. `NOTICE` names the same software for a reader, and
  Settings, About, Licences shows where the folder is.

### Self-test

`bFlipper --self-test=FILE` (`selftest.py`) tries the copy out and writes a JSON report; the
exit code is 0 when every required check passed, else 1. Without `=FILE` the report goes to
standard output. `packaging/smoke_test.py` runs it on every build of the release workflow,
and `core.selfapply` runs it on a downloaded AppImage before that replaces the running one.

- Checks, in order: interpreter, qt, executor (the PYSIDE-3471 failure), modules (every
  `bflipper` module imports), bluetooth, serial, https, crypto, pillow, resources, pages,
  window (a `MainWindow` is built, never shown, with an opener that refuses every device),
  dependencies, and on Linux "platform plugins" (not required: Qt's X11 and Wayland plugins
  load).
- It works in a temporary `BFLIPPER_HOME` of its own and opens no window, Flipper, Bluetooth
  adapter or network connection. Qt runs on `offscreen`, or on the platform
  `BFLIPPER_SELFTEST_PLATFORM` names.
- The report file is written before every check with `ok: false` and the name of that check,
  and the process ends itself after 120 s, so a crash or a hang leaves a report that says
  where it stopped.
- The keys `ok`, `problems`, `version`, `frozen`, `python`, `pyside6` and `resources` keep
  their meaning: older copies and the build read them.
- `theme_plugins` lists the theme plugins Qt loaded for the desktop (Linux): `libqgtk3.so`
  under an X server on a GTK desktop with GTK 3, nothing on `offscreen`. The release
  workflow checks it in its containers (`smoke_test.py report --theme-plugin`). The
  self-test does not pass `runtime.qt_theme_arguments()` to Qt.

### Command line and single instance

`bFlipper [OPTION] [--] [LINK ...]`, handled by `__main__.main()`. An option counts only as
the first argument.

| Option | What it does | Exit code |
|---|---|---|
| `--version` | writes `bFlipper X.Y.Z` to standard output | 0 |
| `--self-test[=FILE]` | the self-test above | 0 passed, 1 failed |
| `--quit` | asks the running copy with the same settings folder to quit | 0 quit or none runs, 2 busy, 1 no answer |
| `--unregister-links` | removes the link registration when it starts this copy | 0, 1 when the system refused |
| `--cli COMMAND ...` | the command line, "bflipper-cli" below; everything after it belongs to that | see there |
| `--after-update` | a normal start by Setup; waits up to 60 s for Setup to end | as a normal start |

- The first five end before `bflipper.app` is imported: nothing is shown, and no log file or
  mutex is made.
- Links are what `runtime.link_arguments()` returns: the items after a `--` when there is
  one, else all items, and never an item that starts with `--`. The path of a file becomes
  absolute, because the running copy has another working folder. `QApplication` gets only the
  program name, so no link text reaches Qt's own options.
- The system starts bFlipper for a link as `"<exe>" -- "%1"` (Windows registry) and
  `Exec=<command> -- %u` (Linux desktop entry).
- While Setup runs (it holds `WINDOWS_SETUP_MUTEX`), a start without `--after-update` shows
  "bFlipper is being updated. Start it again when the installer has finished." and returns 3.
- Ctrl+C in the terminal and SIGTERM quit through `window.quit_app()`; a second one ends the
  process at once.
- A release build ends with `os._exit` after `main()` returns, so a thread that hangs cannot
  keep the process, and on Windows the mutex Setup waits for, alive.

`ui/single_instance.py` keeps one bFlipper per settings folder. The running copy listens on a
local socket named after that folder.

- A message is one JSON array of strings and a newline.
- `["--quit"]` gets one line back, `ok` or `busy:<reason>`. `app.py` answers busy while
  `window.busy_reason()` has a reason (a firmware update, a file transfer, an app install) or an
  AppImage is being replaced, and then shows the window with the reason; on `ok` it quits through
  `window.quit_app()`.
- An installed copy on Windows holds `WINDOWS_MUTEX` before it listens, because the window
  comes first. `--quit` from the installed program therefore waits for a copy that holds the
  mutex and does not listen yet (`runtime.installed_copy_running()`), and returns 1 when that
  copy never listens. Setup takes the mutex for "bFlipper runs" and exit code 0 for "it is
  closed"; without the wait it would install under a copy that is still starting.
- Setup and Uninstall end on exit code 2 with "bFlipper is busy ... and was not closed". The
  advice to end bFlipper in Task Manager is only for a copy that gave no answer.
- `["--flipper"]` asks which Flipper the window uses. The answer is one line of JSON
  (`core/running_window.py`); `bflipper-cli` asks before it connects.
- In any other message the items that start with `--` are dropped and the rest are links
  to open. The answer is the line `taken`; a sender counts the message as handed over only
  when it has read it.

### bflipper-cli

`src/bflipper/cli/` is the program for terminals and scripts. Nothing on its way imports PySide6
(`tests/test_cli.py` checks that in a process of its own), and a command imports what only it needs
when it runs, so that a start stays short.

- **Starts:** the command `bflipper-cli` (`__main__.command_line`), `bFlipper --cli`, and
  `bflipper-cli.exe` in the Windows build. A Windows program either has a console or it has not, so
  the spec builds two from the same analysis; `__main__.main()` tells them apart by the name of the
  program. PyInstaller's start-up script for PySide6 loads QtCore before any code of bFlipper runs:
  the spec leaves it out of `bflipper-cli.exe`, but `bFlipper --cli` starts with it.
  `bFlipper.exe --cli` writes to the console it was started from, but that console does
  not wait for it: scripts use `bflipper-cli.exe`.
- **Device access** follows the rule above: one `OrderedWorker` and the functions of `core/` the
  pages use. The main thread waits, so it can take a Ctrl+C at any time (`Session.wait`): the first
  one cancels the job, which cleans up as after Cancel in the window, a second one closes the link
  (`Cancelled.aborted`: a part of a file may be left, and the text must say so).
  SIGTERM and a closed terminal count as Ctrl+C. There is one connection attempt and no reconnect;
  only a Flipper that another program has is tried again for 3 seconds, because the window says "not
  connected" at once after Disconnect and closes the link when its job has ended.
- **Which Flipper:** `choose_device()`. The saved Flipper is never replaced by another one that
  happens to be plugged in, also not on the same port: a name that differs from the saved one ends
  the command. Texts and file names have the name the connected Flipper gives (`Session.name()`).
- **The window has the Flipper:** the command line asks the window (above) before it connects. On
  USB the second program would only get "port busy"; over Bluetooth the system would let both use
  the same link, and each would read the other's answers. A window that starts while a command runs
  is covered by `core/linklock.py`: `discovery.open_device()` takes a lock file for a Bluetooth link
  and the closed link (or the end of the process) gives it back. The second program gets
  `FlipperPortBusy`; the window shows that and tries again.
- **Settings** are read and never written, and a damaged file stays where it is for the window to
  find (`SettingsStore(read_only=True)`). A command then needs `--port` or `--ble`.
  No log file is written: it belongs to the window. `--verbose` logs to standard error.
- **Installed copy on Windows:** a command holds `WINDOWS_MUTEX` while it runs, so Setup does not
  replace the program under it, and does not start while Setup runs. `--quit` cannot end it.
- **Stable for scripts:** the exit codes (`ExitCode`), the names of commands and options, and the
  keys of `--json`. Add, never rename or remove.

| Exit code | `error.code` | When |
|---|---|---|
| 0 | | done |
| 1 | `failed` | the command, or a part of it (`failed` has the paths), did not work |
| 2 | `usage` | wrong options or paths, or a question that needs `--yes` |
| 3 | `no_flipper` | no Flipper found |
| 4 | `in_use` | another program uses the Flipper |
| 130 | `cancelled` | Ctrl+C, or "no" to a question |

With `--json` standard output has exactly one object: `ok`, `command`, then `error` (`code`,
`message`) when `ok` is false, and these keys. Sizes are bytes, paths are strings.

| Command | Keys |
|---|---|
| `devices` | `devices`: list of `transport` (`usb`, `ble`), `address`, `name`, `found`, `saved`, `used_by_window` |
| `info` | `name`, `transport`, `address`, `color`, `firmware` (`name`, `version`, `channel`), `api`, `battery` (`level`, `charging`), `storage` (`ext`, `int`: `total` and `free`, or null), `properties` |
| `ls` | `path`, `entries`: list of `name`, `path`, `type` (`dir`, `file`), `size` (null for a folder) |
| `get` | `path` (the copy), `files` (how many), `bytes` |
| `put` | `files` (paths on the Flipper), `bytes`, `skipped` (name: reason) |
| `cat` | `path`, `size`, `base64` |
| `rm` | `deleted`, and `failed` (path: reason) |
| `mkdir` | `folders` |
| `mv` | `moved` (old path: new path), and `failed` |
| `start` | `app`, `args` |
| `screenshot` | `path`, `size` |
| `exec` | `command`, `output` |
| `backup` | `path`, `size`, `files`, `parts`, `hidden` (names the Flipper does not give out), `names_checked` (false when that is not known), and `failed` (files that are not in it) |
| `restore` | `path`, `files`, `same`, `parts`, `left_out` (part: reason), `kept` (path: reason), `missing` (path: reason) and `hidden` (what the backup itself lacks), `restarted`, and `failed` (also files that are damaged in the backup) |
| `install` | `package`, `notes` |

A new command is a function in `_commands.py` (parsed options, `Session`, `Console`; returns a
`Reply`), an entry in `COMMANDS`, its options and help in `_parser.py`, and a row above. Results go
to standard output, everything else to standard error, progress and questions only to a terminal.

### Updates

`ui/updates.py` (`UpdateController`, made by `app.main()` after the window is shown) owns the
one `core.selfupdate.SelfUpdater`. Settings, About uses the same controller through
`attach_updates()`.

- **Checks:** at start, and when an hourly timer finds the last automatic check 24 h old by
  the wall clock: `check_automatic()` on the `NetPool`. It sends nothing while "Check for
  updates automatically" is off or a snooze runs, stays silent on errors and then falls back
  to the release an earlier check found. "Check for updates" in About calls `check()`, which
  ignores skip and snooze and shows errors.
- **State:** `core/updatestate.py` keeps `skipped_version`, `snoozed_until`, `pending` (the
  newest release found) and `installing` in `<data folder>/selfupdate.json`. A missing or
  broken file reads as empty, and a failed write is only logged.
- **Offer:** `ui/dialogs/update.py`, once per version and run, again after 24 h at the
  earliest. It waits while the window is hidden or minimised, another modal dialog is open or
  `window.busy_reason()` has a reason; one notice says meanwhile that the release is there. A
  release that lacks the file for this kind of copy is not offered automatically. Closing the
  dialog records nothing.
- **Release notes** are text from outside: GitHub builds them from pull request titles when
  no notes file exists. `ui/widgets/remote_text.py` (`RemoteTextBrowser`) shows them and the
  firmware changelog. It loads no picture or other file the text names and opens `http` and
  `https` links only. The Apps page shows an app's description and changelog, which the app's
  developer writes, in the same kind of view (`RemoteTextView`), and opens the repository and
  manifest addresses from the catalog by the same rule (`open_web_link()`).
- **Names and other short texts from outside** (an app's name, author and summary, a category,
  an error text that quotes a server or a file name) go into labels made with
  `label(..., plain=True)` (`ui/widgets/layout.py`): a label left on Qt's automatic format takes
  text that looks like HTML for HTML and reads the pictures it names. The notices of
  `ToastHost` are plain text for the same reason.
- **Download** (`SelfUpdater.download`): the file must have the exact name
  `runtime.asset_name()` gives and come from the release downloads of the repository on
  github.com. Its SHA-256 comes from `SHA256SUMS.txt` and from the digest in GitHub's answer;
  without either, or when they differ, nothing is downloaded. Redirects are followed by hand,
  `https` only. The file is written as `<name>.part`, checked for size and checksum and then
  renamed; `verify_downloaded()` hashes it again right before it is run, copied or opened.
- **Token:** with a GitHub token in the environment variable `BFLIPPER_GITHUB_TOKEN`
  (`selfupdate.TOKEN_ENV`) the updater reads the releases of a private fork (CONTRIBUTING.md,
  "Private forks"). `SelfUpdater._authorization()` adds the token only
  to requests the updater builds itself for `api.github.com/repos/<repo>/releases`. With a
  token every redirect is followed by hand and without it, and a file is streamed from
  `/releases/assets/<id>` with `Accept: application/octet-stream`, because the download
  address of a private repository needs a signed-in browser. The id comes from GitHub's
  answer and is not kept in the state file. Name, download address and checksum are checked
  as without a token, and without the variable no request changes.
- **Hand-over** (`core.selfapply.apply_update`, off the GUI thread), by kind:
  - Installer: Setup is started detached with `INSTALLER_ARGS` and a log in the log folder,
    and bFlipper stays up. Setup runs `bFlipper.exe --quit`, waits for `WINDOWS_MUTEX` to
    disappear, installs and starts `bFlipper.exe --after-update`. If Setup ends first or does
    not ask within 90 s, the dialog shows the failure.
  - AppImage: a file for another processor is refused by its ELF header, because an installed
    emulator could make its self-test pass. The download is copied to
    `.bflipper-update/staged` beside the running file, hashed again and started once with
    `--self-test`. Then the old file is kept as `.bflipper-update/previous`, the new one
    takes its place with `os.replace`, bFlipper shuts down normally and `selfapply.relaunch()`
    replaces the process with `os.execve`. When the folder is not writable or the file is
    no longer the one bFlipper started from (`runtime.appimage_identity()`), the new file goes to
    the Downloads folder instead.
    `.bflipper-update` is made with mode 0700. One that is there already is used only when it
    is a real folder of this user that nobody else can write to; otherwise the new file goes
    to the Downloads folder as well. The self-test gets a temporary folder of its own as
    `TMPDIR`, which is removed afterwards: the AppImage runtime mounts or unpacks there, under
    a name others could work out in the shared temporary folder.
  - Portable ZIP and disk image: the file is moved to the Downloads folder; the disk image is
    opened.
  - Source run and self-built folder: only the release page is offered.
- **Busy:** "Install and Restart" is refused while `window.busy_reason()` has a reason.
- **After the restart:** `installing` (written before a hand-over that restarts bFlipper) is
  read by the copy with the same kind and program file. That copy says "bFlipper was updated
  to X." or "bFlipper X was not installed. This is still bFlipper Y.". A record older than a
  day is dropped. After the second notice the same version is not offered automatically in
  that run: the offer is modal and would cover the notice, which names the kept installer.
  Ten seconds after every start, `selfapply.cleanup_after_start()` removes
  `.bflipper-update/` beside a running AppImage, stale `.part` files and downloads that are
  not newer than this copy. It waits while this copy replaces its AppImage, and leaves a
  folder in which another bFlipper staged a file a moment ago.

### Identity

These names tie the program, the installer and shipped copies together and never change.
`core/runtime.py` holds them, `packaging/windows/bflipper.iss` and `packaging/smoke_test.py`
repeat them, and tests compare the copies.

- `APP_USER_MODEL_ID` (`Cir0cuit.bFlipper`): the Windows taskbar identity, also on the
  installer's shortcuts.
- `WINDOWS_APP_ID`: the Inno Setup AppId, which names the installed copy in the registry.
- `WINDOWS_MUTEX`: held by an installed copy while it runs; Setup and Uninstall wait for it.
  A portable copy and a source run do not take it.
- `WINDOWS_SETUP_MUTEX`: held by Setup while it runs.
- `DESKTOP_FILE_ID` (`bflipper`): the name of the desktop entry inside the AppImage and the
  Wayland app id.
- `selfupdate.REPO` (`Cir0cuit/bFlipper`): where every copy asks for updates and the only
  place it downloads from.
- `bflipper-cli`, the command and the Windows program: scripts name it.
- The installer switches `/RELAUNCH` and `/WAITAPP`, and the options `--quit` and
  `--after-update` that Setup uses.

## Conventions

- Python 3.11 to 3.13 (`_preflight.py`), typed, `from __future__ import annotations`,
  docstrings on every public class and function, small modules. `ruff check` and `mypy src`
  must pass (config in pyproject).
- User-facing text: plain, short, sentence case, no jargon (say "Bluetooth", not "BLE").
- Never transmit radio, NFC, RFID, iButton or IR from tests; never start a firmware update
  against a real Flipper. Tests use only the fake Flipper and mocked HTTP.
- Ported Android behaviour is MIT: credit it in NOTICE when you port assets or substantial
  logic.
- Logging: `logging.getLogger(__name__)`; no prints (`cli/_console.py` writes what bflipper-cli says).
- Commits: imperative subject, one logical change per commit, work on `dev`.

## Tests

```sh
uv run pytest -q
```

`tests/conftest.py` sets Qt's `offscreen` platform, also when `QT_QPA_PLATFORM` names another
one in your shell, so no window opens.

Fixtures (`tests/conftest.py`): `bflipper_home` (autouse, isolated folders),
`no_dialog_left_open` (autouse: a test that leaves a modal dialog or a menu open fails, because it
would block tests that run after it in the same process; it also deletes the windows of the test),
`fake` (a
`bflipper.flipper.testing.fake_flipper.FakeFlipper` named "Fakey"), `fake_opener` (opens any
`SavedDevice` on the fake over the USB transport; pass it as
`DeviceController(settings, opener=fake_opener)`), `any_firmware` (see below), plus pytest-qt's `qtbot`/`qapp`.
Once a test made the `QApplication`, the tests run with a `GuiCollector` like the window.
`tests/helpers.py` has `USB` (a saved device for the fake) and `Recorder` (thread-safe event
list with `wait_for`).

Bluetooth tests use `bflipper.flipper.testing.fake_ble.FakeBlePeripheral`:
`FlipperDevice.open_ble(address, client_factory=peripheral.client_factory)` (see
`tests/test_ble_service.py`). `tests/test_app_end_to_end.py` drives the whole window through one
session on the fake Flipper.

### Firmware profiles

`FakeFlipper()` is a generic Flipper; `fork="Momentum"` changes its name and little else. A
profile of `bflipper.flipper.testing.firmware` makes it behave like one firmware:

```python
from bflipper.flipper.testing.firmware import MOMENTUM

fake = FakeFlipper(firmware=MOMENTUM)
peripheral = FakeBlePeripheral(firmware=MOMENTUM)
```

- The released builds are `OFFICIAL` (1.5.1), `MOMENTUM` (mntm-012), `UNLEASHED` (unlshd-098)
  and `ROGUEMASTER`. The fixture `any_firmware` runs a test once with each of them. `OFFICIAL_DEV`,
  `MOMENTUM_DEV` and `UNLEASHED_DEV` are the development branches; `ALL_FIRMWARE` has all seven.
- A release and its development branch can differ. The end of a Sub-GHz transmission over RPC
  crashes `MOMENTUM_DEV` and `ROGUEMASTER`, but not `MOMENTUM`: test it with `ALL_FIRMWARE`.
  `fake.crashes` says what made the firmware stop. Official firmware also crashes when the button
  is pressed for a protocol it can only receive, and every firmware when a storage request that
  needs a path has none.
- A profile is data, read by hand from the firmware sources, with the file named next to the
  value. It never asks the code under test. To change a profile, look it up in the firmware
  first; `fake_firmware.py`, `fake_card.py` and `fake_keyboard.py` hold the rules behind it.
- With a profile `fake.fs` is a FAT card: `/int` is its folder `/ext/.int`, letter case does not
  count, a list comes in the order of creation, and the whole card has one timestamp
  (`fake.fs.timestamp`; `fake.mtimes` is not used). A change made by a request, a restart and a
  card that is put in set it to the Flipper's clock in whole seconds, so two changes in one second
  look like one. Setting `fake.fs[path]` in a test always moves it. Paths in `fake.fs.open_in_app`
  are open in an app and cannot be read, written or deleted.
- A `.sub` file must be a good one: a known `Preset`, a `Key` of 8 bytes, `TE` for Princeton, the
  right `Bit` for KeeLoq, Princeton and Somfy Telis. Otherwise it does not load, as on the Flipper.
- The radio takes as long as the real one. `fake.tx_time_scale = 0.1` makes it ten times faster;
  `fake.transmissions` says what was sent. On the command line one Ctrl+C ends one replay of a
  recording, and three at once end the command.
- `fake.bad_usb_over_ble = True` sets the Bad USB app to type over Bluetooth, which ends the link
  when a script opens. `profile.path_apps` are apps the loader starts by path and not by name.
- `storage_delay` is how long a `storage` command of the command line runs without looking at
  Ctrl+C.
- With and without a profile: `rename_delay`, `app_start_delay`, `response_delay`, `write_rate`
  and `card_size` (arguments), `sd_card`, `update_result` (attributes), `advance_clock(seconds)`
  and `clock_stopped` for the Flipper's clock, `pin_lock()` and `pin_unlock()`. On Bluetooth call
  the last two on the peripheral.

`tests/test_firmware_matrix.py` drives one session through the device service, the sync, files,
emulation, "Open on Flipper", an app install, the update offer, the command line, backup and restore
and `bflipper-cli`, for each released firmware over USB and Bluetooth. A new feature that talks to
the Flipper gets a step there, and a firmware release a line in `EXPECTED`.

`tests/flipper/` holds the tests of `bflipper.flipper` with its own `conftest.py`: `fake` there
is a `FakeFlipper` with its default name and replaces the fixture above inside that folder;
`transport`, `device`, `peripheral`, `ble` and `ble_device` are bound to the fakes;
`bflipper_home` still applies. The test folders are not packages, so a test file name must be
unique across `tests/` and `tests/flipper/`.

`tests/test_keys_sync_random.py` syncs one archive with two Flippers of every firmware through random
changes on all sides and broken links, and asks after every step whether any key content got
lost. The suite runs a few seeds; after a change to sync run more with
`BFLIPPER_SYNC_SEEDS=300 uv run pytest -q tests/test_keys_sync_random.py`.

When a UI test waits for a device job, process events with short `time.sleep()` pauses instead
of `QTest.qWait()`: `qWait` keeps the Python lock and slows the device worker down several times.

A test deletes the window or page it made (`deleteLater()`), or it fails: each new `ThemeManager`
styles every widget there is, so one main window that stays makes all later tests slow. Fonts
differ: on Windows the offscreen platform has none and draws every letter as a wide box, so a test
that shortens a text says how much of it stays, not how many pixels it gets.

No request leaves the machine: `tests/conftest.py` refuses it and fails the test that sent it. A test
that connects the main window uses the fixture `mocked_web`.

A test that calls `linkhandler.register()` or `repair()` sets `XDG_DATA_HOME` and
`XDG_CONFIG_HOME` to folders of its own and replaces `linkhandler._run`, so nothing is
registered for the user who runs the tests. Nothing in the tests starts `app.main()` in the
test process; `tests/test_app_startup.py` starts the program in a subprocess with private
folders and the update check off.

`tests/test_project_meta.py` and `tests/test_packaging.py` read the
project files (`pyproject.toml`, `uv.lock`, the workflows, the installer script, the
documents) and compare the values that have to agree. On a system with bash they also run
the short workflow scripts that choose the test and build rows and check the files of a
release, once as for a private and once as for a public repository. They build and install
nothing.
