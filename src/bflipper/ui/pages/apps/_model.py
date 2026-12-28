"""State shared by the Apps views: the catalog, the Flipper's target, installed apps and the queue.

The queue follows the Android app (``faphub/installation/queue``, ``FapQueueRunner.kt``): one
entry per app. An install or update downloads on the net pool first, so the network never holds
the device worker, then writes to the Flipper as a device job (device jobs run in order).
Cancel drops a download or a waiting job and stops a running one. Button states follow
``FapInstallationStateManagerImpl.kt`` through :func:`bflipper.core.apps.app_state`.

Install stays clickable without a Flipper or without an SD card and explains why in a dialog
(``ComposableFapButtons.kt``). Hidden apps (``FapScreenViewModel.onPressHide``) are uids kept in
the settings (``apps.hidden``) and left out of the catalog lists.

An app whose ``.fap`` came with the firmware (Momentum and other forks) shows as "Included with
your firmware". Replacing it needs ``install(app, replace_bundled=True)``; the original is kept
on this computer and :meth:`AppsModel.uninstall` puts it back.
"""

from __future__ import annotations

import functools
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

import shiboken6
from PySide6.QtCore import QObject, QTimer, Signal

from bflipper.core import apps
from bflipper.core.apps import AppState, FapPackage, InstalledApps, Manifest, NoSdCard
from bflipper.core.cloud.catalog import AppShort, CatalogClient, CatalogError, Category, Target
from bflipper.core.connection import unavailable, waiting_text
from bflipper.core.emulate import FlipperBusy
from bflipper.core.qt_bridge import DeviceController, NetPool, error_text
from bflipper.core.settings import SettingsStore
from bflipper.core.worker import Job, JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled

__all__ = ["NOT_CONNECTED", "NO_SD", "ActionView", "AppsModel", "InstalledRow", "QueueEntry", "Task"]

logger = logging.getLogger(__name__)

#: Protobuf version from which the loader starts apps from the SD card (``OpenFapHelper.kt``).
OPEN_MIN_API = (0, 18)
#: Progress share of the download in an install; the upload is the rest (``PrepareFapActionExecutor.kt``).
_DOWNLOAD_SHARE = 0.10
#: How long the Flipper may take to open an app before the page says where to look.
_SLOW_OPEN_MS = 3000
_SLOW_OPEN_NOTE = "Check the Flipper's screen: it may be asking a question."
_BACKUP_OUTDATED = "The version included with your firmware stays, or comes back with the next firmware update."
BUNDLED_TEXT = "Included with your firmware"
NO_SD_TEXT = "No SD card in the Flipper."
#: :attr:`ActionView.dialog` values: Install explains in a dialog instead of installing.
NOT_CONNECTED = "not_connected"
NO_SD = "no_sd"
_BUNDLED_NOTE = "Your Flipper's firmware already has this app. You can replace it with the catalog version."

_UNAVAILABLE = {
    AppState.FLIPPER_OUTDATED: "Update the Flipper firmware to install apps.",
    AppState.UNSUPPORTED_SDK: "There is no build for your firmware version.",
    AppState.BUILD_RUNNING: "A new version is being built. Try again later.",
    AppState.UNSUPPORTED_APP: "This app is outdated and does not run on current firmware.",
}


class Task(Enum):
    """What a queue entry does."""

    INSTALL = "Installing"
    UPDATE = "Updating"
    DELETE = "Deleting"
    OPEN = "Opening"


@dataclass(eq=False)
class QueueEntry:
    """One queued or running action.

    Attributes:
        task: what it does.
        app: the catalog app (``None`` for actions on apps the catalog no longer lists).
        job: the device job (``None`` while an install still downloads).
        progress: 0.0-1.0 once the download or the job reports progress.
        cancelling: cancel was asked while the device job runs.
        cancel_event: stops the download of an install or update.
        started: the device job has started.
        slow: opening an app takes so long that the Flipper may be waiting for its user.
        note: a sentence to add to the result.
    """

    task: Task
    app: AppShort | None = None
    job: Job[Any] | None = None
    progress: float | None = None
    cancelling: bool = False
    cancel_event: threading.Event = field(default_factory=threading.Event)
    started: bool = False
    slow: bool = False
    note: str = ""


@dataclass(frozen=True)
class ActionView:
    """What the action buttons show for one app.

    Attributes:
        text: main button text, or the busy text.
        enabled: the main button can be clicked.
        primary: the main button is the orange main action.
        note: why the app cannot be installed (empty when it can), or what to do while ``busy``.
        busy: an action runs: show progress (and Cancel) instead of the button.
        progress: 0.0-1.0, ``None`` for an unknown amount.
        cancellable: Cancel can be clicked.
        installed: the app is on the Flipper (offer Open and Delete).
        bundled: the firmware's own copy is on the Flipper (the main button replaces it).
        update: the main button updates the app (green, like the Android app).
        dialog: :data:`NOT_CONNECTED` or :data:`NO_SD`: the main button shows why it can't install.
    """

    text: str
    enabled: bool = False
    primary: bool = False
    note: str = ""
    busy: bool = False
    progress: float | None = None
    cancellable: bool = False
    installed: bool = False
    bundled: bool = False
    update: bool = False
    dialog: str = ""


@dataclass(frozen=True)
class InstalledRow:
    """One line of the Installed tab: an installed app, or one waiting to be installed."""

    uid: str
    name: str
    manifest: Manifest | None
    app: AppShort | None


class AppsModel(QObject):
    """Shared state of the Apps page.

    Signals:
        target_changed(): the connected Flipper (or its firmware) changed; lists need reloading.
        installed_changed(): installed apps, their catalog entries or the loading state changed.
        app_changed(str): queue state, progress or error of the app with this uid changed.
        message(str): a short note for the status bar.
        opened(str): the app with this uid was started on the Flipper.
        open_busy(str): the app could not start: another app is open on the Flipper.
        categories_changed(): :attr:`categories` changed.
        hidden_changed(str, bool): the app with this uid was hidden (``True``) or shown again.

    Args:
        controller: the device controller.
        net: the thread pool for catalog requests.
        catalog: the catalog client.
        settings: where hidden apps are kept (none: hiding lasts for the session).
    """

    target_changed = Signal()
    installed_changed = Signal()
    app_changed = Signal(str)
    message = Signal(str)
    opened = Signal(str)
    open_busy = Signal(str)
    categories_changed = Signal()
    hidden_changed = Signal(str, bool)

    def __init__(
        self,
        controller: DeviceController,
        net: NetPool,
        catalog: CatalogClient,
        parent: QObject | None = None,
        *,
        settings: SettingsStore | None = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self.net = net
        self.catalog = catalog
        self._settings = settings
        stored = settings.get("apps", "hidden", []) if settings is not None else []
        #: Uids of hidden apps.
        self.hidden: set[str] = {str(uid) for uid in stored} if isinstance(stored, list) else set()
        #: Catalog categories by name (folder), once the catalog sent them.
        self.categories: dict[str, Category] = {}
        self.target: Target | None = None
        #: Installed manifests; ``None`` until loaded (or while disconnected).
        self.manifests: list[Manifest] | None = None
        #: Case-folded paths of the ``.fap`` files that came with the firmware.
        self.bundled: frozenset[str] = frozenset()
        #: Catalog entries of the installed apps, by uid.
        self.installed_apps: dict[str, AppShort] = {}
        #: Why the installed apps could not be read ("" when they could).
        self.installed_error = ""
        #: The installed apps could not be read because the SD card is missing.
        self.no_sd = False
        #: Why the catalog entries of installed apps are missing ("" when they are there).
        self.offline_reason = ""
        self.loading_installed = False
        self._queue: dict[str, QueueEntry] = {}
        self._errors: dict[str, str] = {}
        self._generation = 0
        self._phase: object = None
        controller.state_changed.connect(self._sync_target)
        controller.exclusive_changed.connect(self._sync_target)
        controller.info.connect(self._sync_target)
        self._sync_target()

    # ------------------------------------------------------------------ reading state

    def wait_text(self, text: str) -> str:
        """``text``, or what a device job submitted now waits for (the sync, a firmware update)."""
        return waiting_text(self.controller.status, text, self.controller.exclusive, self.controller.occupied)

    @property
    def can_open(self) -> bool:
        """The connected Flipper can start apps from the SD card."""
        info = self.controller.device_info
        return self.target is not None and info is not None and tuple(info.api) >= OPEN_MIN_API

    def manifest(self, uid: str) -> Manifest | None:
        """The installed manifest of an app, if installed."""
        return next((m for m in self.manifests or () if m.uid == uid), None)

    def is_bundled(self, app: AppShort) -> bool:
        """The firmware's own copy of ``app`` is where an install would put it."""
        return self.manifest(app.id) is None and apps.install_path(app).casefold() in self.bundled

    def has_backup(self, manifest: Manifest) -> bool:
        """Deleting this app puts the firmware's own copy back."""
        backup = self._backup(manifest.path)
        return backup is not None and backup.is_file() and not apps.backup_outdated(backup, self.target)

    def delete_note(self, manifest: Manifest) -> str:
        """What deleting this app does to the firmware's own copy ("" when there is none)."""
        if self.has_backup(manifest):
            return "The version included with your firmware will be put back."
        backup = self._backup(manifest.path)
        return _BACKUP_OUTDATED if backup is not None and backup.is_file() else ""

    def _backup(self, path: str) -> Path | None:
        info = self.controller.device_info
        return apps.backup_file(info.device_id, path) if info is not None else None

    def category_icon_url(self, name: str) -> str:
        """Icon of the category called ``name`` ("" while unknown)."""
        category = self.categories.get(name)
        return category.icon_url if category else ""

    def set_categories(self, categories: list[Category]) -> None:
        """Remember the catalog's categories (for icons of apps the lists don't show)."""
        self.categories = {category.name: category for category in categories}
        self.categories_changed.emit()

    def is_hidden(self, uid: str) -> bool:
        """The user hid this app from the catalog lists."""
        return uid in self.hidden

    def set_hidden(self, uid: str, hidden: bool) -> None:
        """Hide an app from the catalog lists, or show it again."""
        if (uid in self.hidden) == hidden:
            return
        if hidden:
            self.hidden.add(uid)
        else:
            self.hidden.discard(uid)
        if self._settings is not None:
            self._settings.set("apps", "hidden", sorted(self.hidden))
        self.hidden_changed.emit(uid, hidden)

    def entry(self, uid: str) -> QueueEntry | None:
        """The queued or running action of an app."""
        return self._queue.get(uid)

    def error(self, uid: str) -> str:
        """The last failure of an action on an app ("" if none)."""
        return self._errors.get(uid, "")

    def updates(self) -> list[tuple[Manifest, AppShort]]:
        """Installed apps with an update, not already queued ("Update all")."""
        found = apps.find_updates(self.manifests or (), self.installed_apps.values(), self.target)
        return [(m, a) for m, a in found if a.id not in self._queue]

    def updating(self) -> list[str]:
        """Uids of apps being installed or updated."""
        return [uid for uid, e in self._queue.items() if e.task in (Task.INSTALL, Task.UPDATE)]

    def installed_rows(self) -> list[InstalledRow]:
        """Installed and queued apps: running first, then updates, installed, offline; then by name."""
        rows = [
            InstalledRow(
                m.uid,
                self.installed_apps[m.uid].name if m.uid in self.installed_apps else m.full_name,
                m,
                self.installed_apps.get(m.uid),
            )
            for m in self.manifests or ()
        ]
        known = {row.uid for row in rows}
        rows += [
            InstalledRow(uid, e.app.name, None, e.app)
            for uid, e in self._queue.items()
            if e.app is not None and uid not in known
        ]

        def rank(row: InstalledRow) -> tuple[int, str]:
            if row.uid in self._queue:
                group = 0
            elif row.app is None:
                group = 3
            elif apps.app_state(row.app.version, row.manifest, self.target) is AppState.READY_TO_UPDATE:
                group = 1
            else:
                group = 2
            return group, row.name.casefold()

        return sorted(rows, key=rank)

    def action_view(self, uid: str, app: AppShort | None) -> ActionView:
        """Button state of an app (``app`` is ``None`` for apps the catalog does not list)."""
        entry = self._queue.get(uid)
        if entry is not None:
            return _busy_view(entry)
        manifest = self.manifest(uid)
        if app is None:
            return ActionView("Installed", installed=manifest is not None)
        if self.target is not None and self.manifests is None:
            if self.no_sd:
                return ActionView("Install", enabled=True, primary=True, note=NO_SD_TEXT, dialog=NO_SD)
            if self.installed_error:
                return ActionView("Install", note=self.installed_error)
            # Reading the installed apps is a device job: during the sync it waits, and the note says so.
            return ActionView("Checking...", note=self.wait_text(""))
        state = apps.app_state(app.version, manifest, self.target)
        if state is AppState.NOT_CONNECTED:
            # No Flipper, still connecting or unsupported firmware: the wording every page uses for it.
            notice = unavailable(self.controller.status, "install apps")
            note = notice.line if notice is not None else "Reading the Flipper's info..."
            return ActionView("Install", enabled=True, primary=True, note=note, dialog=NOT_CONNECTED)
        if self.is_bundled(app):
            if state is AppState.READY_TO_INSTALL:
                return ActionView(BUNDLED_TEXT, enabled=True, note=_BUNDLED_NOTE, bundled=True)
            return ActionView(BUNDLED_TEXT, note=_UNAVAILABLE.get(state, ""), bundled=True)
        if state is AppState.READY_TO_INSTALL:
            return ActionView("Install", enabled=True, primary=True)
        if state is AppState.READY_TO_UPDATE:
            return ActionView("Update", enabled=True, primary=True, installed=True, update=True)
        if state is AppState.INSTALLED:
            return ActionView("Installed", installed=True)
        return ActionView("Install", note=_UNAVAILABLE[state])

    # ------------------------------------------------------------------ target and installed apps

    def _sync_target(self, *_args: object) -> None:
        info = self.controller.device_info
        status = self.controller.status
        target = None
        if info is not None and status.is_connected:
            target = Target.from_properties(info.properties)
        # What the views word besides the target: which not-connected state it is, and whether the
        # first read of the installed apps waits (behind the sync or a firmware update). Not the sync progress.
        waiting = self.wait_text("") if self.manifests is None else ""
        phase, before = (status.state if target is None else waiting), self._phase
        self._phase = phase
        if target == self.target:
            if phase != before:
                self.installed_changed.emit()  # only the texts change; nothing is read again
            return
        self.target = target
        self._generation += 1
        self.manifests = None
        self.bundled = frozenset()
        self.installed_apps = {}
        self.installed_error = self.offline_reason = ""
        self.no_sd = False
        self.loading_installed = False
        self.target_changed.emit()
        if target is None:
            self.installed_changed.emit()
        else:
            self.reload_installed()

    def reload_installed(self) -> None:
        """Read the installed apps from the Flipper, then their catalog entries."""
        if self.target is None:
            return
        self._generation += 1
        generation = self._generation
        self.loading_installed = True
        self.installed_error = ""
        self.no_sd = False
        self.installed_changed.emit()
        self.controller.submit(
            functools.partial(apps.load_apps, dev_catalog=self.catalog.is_dev),
            on_done=lambda found: self._manifests_loaded(generation, found),
            on_error=lambda exc: self._installed_failed(generation, exc),
            owner=self,
        )

    def _manifests_loaded(self, generation: int, found: InstalledApps) -> None:
        if generation != self._generation:
            return
        manifests = self.manifests = found.manifests
        self.bundled = found.bundled
        if not manifests:
            self._catalog_loaded(generation, [])
            return
        self.installed_changed.emit()
        catalog, target, uids = self.catalog, self.target, [m.uid for m in manifests]
        self.net.submit(
            lambda: catalog.apps_by_ids(target, uids),
            on_done=lambda found: self._catalog_loaded(generation, found),
            on_error=lambda exc: self._catalog_failed(generation, exc),
            owner=self,
        )

    def _catalog_loaded(self, generation: int, found: list[AppShort]) -> None:
        if generation != self._generation:
            return
        self.installed_apps = {app.id: app for app in found}
        self.offline_reason = ""
        self.loading_installed = False
        self.installed_changed.emit()

    def _catalog_failed(self, generation: int, exc: BaseException) -> None:
        if generation != self._generation:
            return
        logger.info("catalog entries of installed apps not loaded: %s", exc)
        # Like the Android Installed tab: without the catalog the apps show from their manifests
        # only, so no stale Update button stays clickable.
        self.installed_apps = {}
        self.offline_reason = error_text(exc)
        self.loading_installed = False
        self.installed_changed.emit()

    def _installed_failed(self, generation: int, exc: BaseException) -> None:
        if generation != self._generation:
            return
        logger.info("installed apps not loaded: %s", exc)
        self.manifests = None
        self.bundled = frozenset()
        self.installed_apps = {}
        self.no_sd = isinstance(exc, NoSdCard)
        self.installed_error = NO_SD_TEXT if self.no_sd else error_text(exc)
        self.loading_installed = False
        self.installed_changed.emit()

    # ------------------------------------------------------------------ actions

    def install(self, app: AppShort, *, replace_bundled: bool = False) -> None:
        """Queue an install, or an update when the app is installed.

        An app that came with the firmware is replaced only with ``replace_bundled`` (after the
        user said yes); its original is kept for :meth:`uninstall`. The download runs on the net
        pool; only writing to the Flipper is a device job.
        """
        target, info = self.target, self.controller.device_info
        if app.id in self._queue or target is None or info is None:
            return
        if self.is_bundled(app) and not replace_bundled:
            return
        device_id = info.device_id
        previous = self.manifest(app.id)
        if previous is not None:  # keeps an existing backup in step with the update
            backup = self._backup(previous.path)
        else:
            backup = apps.backup_file(device_id, apps.install_path(app)) if replace_bundled else None
        uid, entry = app.id, QueueEntry(Task.UPDATE if previous else Task.INSTALL, app)
        self._errors.pop(uid, None)
        self._queue[uid] = entry
        catalog, cancel, gui = self.catalog, entry.cancel_event, self.net.gui

        def report(done: int, total: int) -> None:  # on the net thread
            def show() -> None:
                if shiboken6.isValid(self):
                    self._progress(uid, entry, round(done * _DOWNLOAD_SHARE), total)

            if total:
                gui.post(show)

        def download() -> FapPackage:
            if cancel.is_set():
                raise FlipperCancelled("cancelled")
            return apps.prepare_package(catalog, app, target, previous=previous, progress=report, cancel=cancel)

        self.net.submit(
            download,
            on_done=lambda package: self._downloaded(uid, entry, package, target, device_id, backup),
            on_error=lambda exc: self._failed(uid, entry, exc),
            owner=self,
        )
        self.app_changed.emit(uid)
        self.installed_changed.emit()

    def _downloaded(
        self,
        uid: str,
        entry: QueueEntry,
        package: FapPackage,
        target: Target,
        device_id: str,
        backup: Path | None,
    ) -> None:
        if self._queue.get(uid) is not entry:
            return
        if entry.cancel_event.is_set():
            self._failed(uid, entry, FlipperCancelled("cancelled"))
            return
        same_flipper = self._same_flipper(device_id)

        def write(device: FlipperDevice, ctx: JobContext) -> Manifest:
            entry.started = True
            same_flipper()
            if apps.read_target(device) != target:
                raise apps.FlipperChanged("The Flipper firmware changed. Try again.")
            upload = JobContext(ctx.cancel_event, apps.scaled_progress(ctx, _DOWNLOAD_SHARE, 1.0))
            return apps.install_package(device, upload, package, backup=backup)

        entry.job = self.controller.submit(
            write,
            on_done=lambda result: self._done(uid, entry, result),
            on_error=lambda exc: self._failed(uid, entry, exc),
            on_progress=lambda done, total: self._progress(uid, entry, done, total),
            owner=self,
        )

    def update_all(self) -> int:
        """Queue every available update; returns how many."""
        found = self.updates()
        for _manifest, app in found:
            self.install(app)
        return len(found)

    def uninstall(self, manifest: Manifest) -> None:
        """Queue deleting an installed app (the firmware's own copy comes back if it was kept)."""
        info = self.controller.device_info
        if info is None:
            return
        backup, same_flipper = self._backup(manifest.path), self._same_flipper(info.device_id)

        def delete(device: FlipperDevice, ctx: JobContext) -> bool:
            same_flipper()
            return apps.uninstall(device, ctx, manifest, backup=backup)

        entry = QueueEntry(Task.DELETE, self.installed_apps.get(manifest.uid))
        if not self.has_backup(manifest):
            entry.note = self.delete_note(manifest)
        self._run(manifest.uid, entry, delete)

    def _same_flipper(self, device_id: str) -> Callable[[], None]:
        """A check for the device worker: the Flipper an action was queued for is still connected."""
        controller = self.controller

        def check() -> None:
            info = controller.device_info
            if info is None or info.device_id != device_id:
                raise apps.FlipperChanged("Another Flipper is connected now. Try again.")

        return check

    def open(self, manifest: Manifest) -> None:
        """Start an installed app on the Flipper."""
        uid, entry, gui = manifest.uid, QueueEntry(Task.OPEN), self.net.gui
        backup = self._backup(manifest.path)

        def slow() -> None:
            if self._queue.get(uid) is entry:
                entry.slow = True
                self.app_changed.emit(uid)

        def started() -> None:
            if shiboken6.isValid(self):
                QTimer.singleShot(_SLOW_OPEN_MS, self, slow)

        def start(device: FlipperDevice, ctx: JobContext) -> None:
            gui.post(started)  # not from the click: the job may wait behind a sync for minutes
            apps.open_app(device, ctx, manifest, backup=backup)

        self._run(uid, entry, start)

    def cancel(self, uid: str) -> None:
        """Cancel the install or update of an app."""
        entry = self._queue.get(uid)
        if entry is None or entry.task not in (Task.INSTALL, Task.UPDATE):
            return
        entry.cancel_event.set()
        if entry.job is not None:
            entry.job.cancel()
        if not entry.started:  # downloading or waiting: it will not write, so drop it now
            del self._queue[uid]
        else:
            entry.cancelling = True
        self.app_changed.emit(uid)
        self.installed_changed.emit()

    def cancel_all(self) -> None:
        """Cancel every install and update."""
        for uid in self.updating():
            self.cancel(uid)

    def shutdown(self) -> None:
        """Cancel every queued action (the app quits)."""
        for entry in self._queue.values():
            entry.cancel_event.set()
            if entry.job is not None:
                entry.job.cancel()
        self._queue.clear()

    def _run(self, uid: str, entry: QueueEntry, fn: Any) -> None:
        if uid in self._queue:
            return
        self._errors.pop(uid, None)
        self._queue[uid] = entry
        entry.job = self.controller.submit(
            fn,
            on_done=lambda result: self._done(uid, entry, result),
            on_error=lambda exc: self._failed(uid, entry, exc),
            owner=self,
        )
        self.app_changed.emit(uid)

    def _progress(self, uid: str, entry: QueueEntry, done: int, total: int) -> None:
        if self._queue.get(uid) is not entry or not total:
            return
        entry.progress = min(1.0, done / total)
        self.app_changed.emit(uid)

    def _done(self, uid: str, entry: QueueEntry, result: Any) -> None:
        if self._queue.get(uid) is entry:
            del self._queue[uid]
        name = entry.app.name if entry.app else self._name(uid)
        if entry.task in (Task.INSTALL, Task.UPDATE) and isinstance(result, Manifest):
            self.manifests = [m for m in self.manifests or () if m.uid != uid] + [result]
            self.bundled = self.bundled - {result.path.casefold()}
            if entry.app is not None:
                self.installed_apps[uid] = entry.app
            self.message.emit(f"{name} {'updated' if entry.task is Task.UPDATE else 'installed'}.")
        elif entry.task is Task.DELETE:
            removed = self.manifest(uid)
            self.manifests = [m for m in self.manifests or () if m.uid != uid]
            if result is True and removed is not None:
                self.bundled = self.bundled | {removed.path.casefold()}
                self.message.emit(f"{name} deleted. The version included with your firmware is back.")
            else:
                self.message.emit(f"{name} deleted. {entry.note}".rstrip())
        elif entry.task is Task.OPEN:
            self.message.emit(f"{name} is open on your Flipper.")
            self.opened.emit(uid)
        self.app_changed.emit(uid)
        self.installed_changed.emit()

    def _failed(self, uid: str, entry: QueueEntry, exc: BaseException) -> None:
        if self._queue.get(uid) is entry:
            del self._queue[uid]
        if entry.task is Task.OPEN and isinstance(exc, FlipperBusy):
            self.open_busy.emit(uid)
        elif not isinstance(exc, FlipperCancelled):
            logger.info("%s %s failed: %s", entry.task.value, uid, exc)
            self._errors[uid] = _failure_text(entry.task, exc)
            if isinstance(exc, apps.AppOutdated) and not self._can_update(uid):
                self._errors[uid] += " The catalog has no update for it yet."
        self.app_changed.emit(uid)
        self.installed_changed.emit()

    def _can_update(self, uid: str) -> bool:
        app = self.installed_apps.get(uid)
        return app is not None and (
            apps.app_state(app.version, self.manifest(uid), self.target) is AppState.READY_TO_UPDATE
        )

    def _name(self, uid: str) -> str:
        manifest = self.manifest(uid)
        return manifest.full_name if manifest else "The app"


def _busy_view(entry: QueueEntry) -> ActionView:
    if entry.task in (Task.DELETE, Task.OPEN):
        return ActionView(f"{entry.task.value}...", busy=True, note=_SLOW_OPEN_NOTE if entry.slow else "")
    if entry.cancelling:
        return ActionView("Cancelling...", busy=True, progress=entry.progress)
    if entry.progress is None:
        return ActionView("Waiting...", busy=True, cancellable=True)
    return ActionView(
        f"{entry.task.value} {round(entry.progress * 100)}%", busy=True, progress=entry.progress, cancellable=True
    )


def _failure_text(task: Task, exc: BaseException) -> str:
    verb = {Task.INSTALL: "install", Task.UPDATE: "update", Task.DELETE: "delete", Task.OPEN: "open"}[task]
    about_app = (apps.AppExists, apps.AppGone, apps.AppNotStarted, apps.AppOutdated)
    if isinstance(exc, (*about_app, FlipperBusy, apps.FlipperChanged, NoSdCard, CatalogError)):
        return str(exc)
    return f"Could not {verb} the app: {error_text(exc)}"
