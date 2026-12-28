"""bFlipper updates in the running app: when to look, when to ask, and the hand-over.

:class:`UpdateController` owns the one :class:`~bflipper.core.selfupdate.SelfUpdater` of the
app. The automatic check (at start, then once a day) and "Check for updates" in Settings both
use it, so they share the HTTP client and what is remembered between runs.

Automatic offers:

- A release is offered with :class:`~bflipper.ui.dialogs.update.UpdateDialog`, once per version
  and run. While bFlipper stays open the same version is offered again after a day at the
  earliest; "Remind Me in a Week" clears that memory.
- The dialog waits while the window is hidden or minimised, another dialog is being answered,
  or the Flipper is held for a firmware update. Meanwhile one notice says that the release is
  there.
- Closing the dialog records nothing.

After a restart that an update asked for, :meth:`UpdateController.start` says whether the new
version runs. When it does not, the release is not offered on top of that notice: the offer
is modal and would cover it. Requests and file work run on the ``NetPool``; everything else on the GUI thread.
"""

from __future__ import annotations

import contextlib
import logging
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import shiboken6
from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from bflipper.core import paths, runtime, selfapply
from bflipper.core.qt_bridge import NetPool
from bflipper.core.runtime import InstallKind
from bflipper.core.selfapply import ApplyError, ApplyResult
from bflipper.core.selfupdate import RELEASES_PAGE, REPO, Downloaded, Release, SelfUpdater, parse_version
from bflipper.core.settings import SELF_UPDATE_ON_START, SettingsStore
from bflipper.ui.dialogs.changelog import show_changelog
from bflipper.ui.dialogs.update import UpdateDialog, meaningful_notes
from bflipper.ui.theme import ThemeManager

if TYPE_CHECKING:
    from bflipper.ui.main_window import MainWindow

__all__ = [
    "CHECK_INTERVAL_S",
    "CHECK_TICK_MS",
    "FAILED_NOTICE_MS",
    "HANDOVER_TIMEOUT_S",
    "REPROMPT_S",
    "UpdateController",
]

logger = logging.getLogger(__name__)

#: How often the timer looks whether a check is due. Hourly, because a timer of a whole day
#: does not count the time the computer sleeps; a check runs when the last one is 24 h old by
#: the wall clock.
CHECK_TICK_MS = 3600 * 1000
CHECK_INTERVAL_S = 24 * 3600
#: The same version is offered again in one run no sooner than this after the last offer.
REPROMPT_S = 24 * 3600
#: How long Setup may take to ask bFlipper to quit before the hand-over counts as failed.
HANDOVER_TIMEOUT_S = 90
_HANDOVER_POLL_MS = 500
_DEFER_POLL_MS = 2000
_CLEANUP_DELAY_MS = 10_000
#: How long the notice of an update that was not installed stays. It is the only sign of the
#: failure, so it gets more time than a notice with an action usually has.
FAILED_NOTICE_MS = 60_000

_BUSY_SWAP = "Installing an update"
_VERSION_IN_NAME = re.compile(r"\d+\.\d+\.\d+")


def _no_notice(*_args: Any, **_kwargs: Any) -> None:
    """Stands in when nobody wants the notices."""


def _page_address(url: object) -> str:
    """``url`` when it is a page of the bFlipper repository on GitHub, else the releases page."""
    if isinstance(url, str) and url.lower().startswith(f"https://github.com/{REPO.lower()}/"):
        return url
    return RELEASES_PAGE


def _same_version(first: str, second: str) -> bool:
    one, two = parse_version(first), parse_version(second)
    return first == second if one is None or two is None else one == two


def _kept_name(record: dict[str, Any], current: str) -> str:
    """The name of an AppImage that was updated in place and still names another version, or ``""``."""
    executable = record.get("executable")
    if record.get("kind") != InstallKind.APPIMAGE.value or not isinstance(executable, str):
        return ""
    name = Path(executable).name
    named = _VERSION_IN_NAME.search(name)
    return name if named and not _same_version(named.group(), current) else ""


class UpdateController(QObject):
    """Looks for bFlipper updates, offers them and hands a download over.

    Signals:
        available(object): a :class:`~bflipper.core.selfupdate.Release` the automatic check
            found; Settings > About shows it.
        handover_failed(str): Setup was started but did not take over; text for the user.

    Args:
        net: thread pool for the requests and the file work.
        settings: store with the "check automatically" and pre-release switches.
        theme: colours for the dialog.
        parent_widget: the window the dialog belongs to; its visibility decides whether an
            automatic offer can be shown now.
        notify: ``notify(text, action_text="", action=None, *, error=False, duration_ms=0)``, the
            window's notices.
        quit_app: quits bFlipper in the normal way (after an AppImage was replaced).
        exclusive: what a restart of bFlipper would cut off now (a firmware update, a file transfer, an
            app install), or ``""``.
        updater: the updater to use; one is created when left out.
        kind: the kind of copy; defaults to the updater's.
        clock: seconds since the epoch, for "once a day".
        parent: Qt parent.
    """

    available = Signal(object)
    handover_failed = Signal(str)

    def __init__(
        self,
        net: NetPool,
        settings: SettingsStore,
        theme: ThemeManager,
        *,
        parent_widget: QWidget | None = None,
        notify: Callable[..., None] = _no_notice,
        quit_app: Callable[[], None] | None = None,
        exclusive: Callable[[], str] = lambda: "",
        updater: SelfUpdater | None = None,
        kind: InstallKind | None = None,
        clock: Callable[[], float] = time.time,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._net = net
        self._settings = settings
        self.theme = theme
        self._parent_widget = parent_widget
        self._notify = notify
        self._quit_app = quit_app
        self._exclusive = exclusive
        if updater is None:
            updater = SelfUpdater(settings, kind=kind, clock=clock)
        self._updater = updater
        self._kind = updater.kind if kind is None else kind
        self._clock = clock
        #: The command that starts the new version; set after an AppImage was replaced, read by ``main()``.
        self.relaunch: tuple[str, ...] = ()

        self._started = False
        self._closed = False
        self._checking = False
        self._last_check: float | None = None
        self._prompted: dict[str, float] = {}  # version -> when it was last offered in this run
        self._waiting: Release | None = None  # an automatic offer that cannot be shown yet
        self._noticed = ""  # the version the "is available" notice was sent for
        self._dialog: UpdateDialog | None = None
        self._downloads: set[threading.Event] = set()
        self._download_lock = threading.Lock()  # one download at a time: they share the file name
        self._swapping = False
        self._handover_process: Any = None
        self._handover_deadline = 0.0

        self._tick = QTimer(self)
        self._tick.timeout.connect(self._on_tick)
        self._defer = QTimer(self)
        self._defer.timeout.connect(self._try_prompt)
        self._cleanup = QTimer(self)
        self._cleanup.setSingleShot(True)
        self._cleanup.timeout.connect(self._clean_up)
        self._handover = QTimer(self)
        self._handover.timeout.connect(self._poll_handover)

    @classmethod
    def for_window(cls, window: MainWindow) -> UpdateController:
        """The controller of the app: wired to ``window`` and attached to the page that shows updates."""
        controller = cls(
            window.net,
            window.settings,
            window.theme,
            parent_widget=window,
            notify=window.notify,
            quit_app=window.quit_app,
            exclusive=window.busy_reason,
            parent=window,
        )
        for page in window.pages:
            attach = getattr(page, "attach_updates", None)
            if callable(attach):
                attach(controller)
        return controller

    # ------------------------------------------------------------------ properties

    @property
    def updater(self) -> SelfUpdater:
        """The updater every check and download goes through."""
        return self._updater

    @property
    def kind(self) -> InstallKind:
        """The kind of copy that runs."""
        return self._kind

    @property
    def checking(self) -> bool:
        """An automatic check is running."""
        return self._checking

    @property
    def dialog(self) -> UpdateDialog | None:
        """The update dialog while one is open."""
        dialog = self._dialog
        if dialog is None or not shiboken6.isValid(dialog) or not dialog.isVisible():
            return None
        return dialog

    # ------------------------------------------------------------------ start, checks

    def start(self) -> None:
        """Report a finished update, schedule the clean-up, check now and then once a day."""
        if self._started or self._closed:
            return
        self._started = True
        try:
            failed = self._report_installing()
        except Exception:
            logger.exception("could not report the last update")
            failed = ""
        if failed:
            # The notice just sent says that this version was not installed and where its
            # installer is. The offer for the same version would open over the window right
            # away and leave the notice out of reach until it has expired.
            self._prompted[failed] = self._clock()
        self._cleanup.start(_CLEANUP_DELAY_MS)
        self.check_automatic()
        self._tick.start(CHECK_TICK_MS)

    def check_automatic(self) -> None:
        """Look for a release in the background and offer it when the rules above allow it.

        Does nothing while "Check for updates automatically" is off or a check runs. Errors stay
        silent; the updater then falls back to the release an earlier check found.
        """
        if self._closed or self._checking or not SELF_UPDATE_ON_START.get(self._settings):
            return
        self._checking = True
        self._last_check = self._clock()
        self._net.submit(self._updater.check_automatic, self._on_automatic, self._on_automatic_failed, owner=self)

    def _on_tick(self) -> None:
        last = self._last_check
        if last is None or not 0 <= self._clock() - last < CHECK_INTERVAL_S:  # also after the clock was set back
            self.check_automatic()

    def _on_automatic_failed(self, exc: BaseException) -> None:
        self._checking = False
        logger.info("automatic update check failed: %s", exc)

    def _on_automatic(self, release: Release | None) -> None:
        self._checking = False
        if release is None or self._closed:
            return
        self.available.emit(release)
        last = self._prompted.get(release.version)
        if last is not None and 0 <= self._clock() - last < REPROMPT_S:
            return
        if self.dialog is not None:  # an update is being looked at, or installed, right now
            return
        self._waiting = release
        self._try_prompt()

    # ------------------------------------------------------------------ automatic offer

    def _blocked(self) -> bool:
        """An automatic offer would be missed or would get in the way now."""
        window = self._parent_widget
        if window is not None and shiboken6.isValid(window) and (not window.isVisible() or window.isMinimized()):
            return True
        return QApplication.activeModalWidget() is not None or bool(self._exclusive())

    def _stop_waiting(self) -> None:
        self._waiting = None
        self._defer.stop()

    def _try_prompt(self) -> None:
        release = self._waiting
        if release is None or self._closed or not SELF_UPDATE_ON_START.get(self._settings):
            self._stop_waiting()  # nothing to offer, or the switch was turned off meanwhile
            return
        if self._blocked():
            if self._noticed != release.version:
                self._noticed = release.version
                self._notify(f"bFlipper {release.version} is available.", "Show", self._show_waiting)
            if not self._defer.isActive():
                self._defer.start(_DEFER_POLL_MS)
            return
        self._stop_waiting()
        self.offer(release)

    def _show_waiting(self) -> None:
        """The notice's "Show": bring the window up and offer the release now."""
        release = self._waiting
        if release is None:
            return
        window = self._parent_widget
        show = getattr(window, "show_window", None) if window is not None and shiboken6.isValid(window) else None
        if callable(show):
            show()
        if QApplication.activeModalWidget() is None:  # else it follows as soon as that dialog is answered
            self._stop_waiting()
            self.offer(release)

    def offer(self, release: Release, *, answers: bool = True) -> UpdateDialog | None:
        """Open the update dialog for ``release``.

        Args:
            release: the release to offer.
            answers: with "Skip This Version" and "Remind Me in a Week" (the automatic offer).

        Returns:
            The dialog, or ``None`` when one is open already (it is brought to the front) or
            the controller was shut down.
        """
        if self._closed:
            return None
        current = self.dialog
        if current is not None:
            current.raise_()
            current.activateWindow()
            return None
        self._prompted[release.version] = self._clock()
        self._noticed = ""
        if self._waiting is not None and self._waiting.version == release.version:
            self._stop_waiting()
        window = self._parent_widget
        dialog = UpdateDialog(
            self, release, window if window is not None and shiboken6.isValid(window) else None, answers=answers
        )
        self._dialog = dialog
        dialog.open()
        return dialog

    def skip(self, release: Release) -> None:
        """ "Skip This Version": do not offer exactly this version automatically again."""
        self._updater.skip_version(release.version)
        if self._waiting is not None and self._waiting.version == release.version:
            self._stop_waiting()

    def snooze(self) -> None:
        """ "Remind Me in a Week": no automatic check or offer for seven days."""
        self._updater.snooze()
        self._prompted.clear()  # the first check after the week offers again
        self._stop_waiting()

    # ------------------------------------------------------------------ pages and files

    def page_address(self, release: Release) -> str:
        """The web page of ``release``; the releases page when its own is not in the bFlipper repository."""
        return _page_address(release.page_url)

    def open_release_page(self, release: Release) -> bool:
        """Open the release page in the web browser; ``False`` when no program started."""
        return runtime.open_external(self.page_address(release))

    def reveal(self, path: Path) -> bool:
        """Show the folder of ``path`` in the file manager; ``False`` when no program started."""
        return runtime.open_external(str(path.parent))

    # ------------------------------------------------------------------ download

    def download(
        self,
        release: Release,
        on_progress: Callable[[int, int], None],
        on_done: Callable[[Downloaded], None],
        on_error: Callable[[BaseException], None],
    ) -> threading.Event:
        """Download and check the file of ``release`` in the background.

        Args:
            release: the release to download.
            on_progress: ``on_progress(done, total)`` in bytes, on the GUI thread; ``total`` is 0 when unknown.
            on_done: gets the :class:`~bflipper.core.selfupdate.Downloaded` file.
            on_error: gets the error; a ``SelfUpdateCancelled`` after a cancel.

        Returns:
            Set it to cancel the download.
        """
        cancel = threading.Event()
        self._downloads.add(cancel)
        gui = self._net.gui
        last = [-2]

        def progress(done: int, total: int) -> None:
            step = int(done * 100 / total) if total > 0 else -1
            if step != last[0]:
                last[0] = step
                with contextlib.suppress(RuntimeError):  # the app quit under the download
                    gui.post(lambda: on_progress(done, total))

        def work() -> Downloaded:
            with self._download_lock:  # a cancelled download ends before the next one touches the file
                return self._updater.download(release, progress=progress, cancel=cancel)

        def done(downloaded: Downloaded) -> None:
            self._downloads.discard(cancel)
            on_done(downloaded)

        def failed(exc: BaseException) -> None:
            self._downloads.discard(cancel)
            on_error(exc)

        self._net.submit(work, done, failed, owner=self)
        return cancel

    # ------------------------------------------------------------------ hand-over

    def refusal(self) -> str:
        """Why an update that restarts bFlipper cannot be installed now, or ``""``."""
        reason = self._exclusive()
        if reason and selfapply.action(self._kind) in ("install", "replace"):
            return f"bFlipper is busy ({reason}). Install the update when that is done."
        return ""

    def busy_reason(self) -> str:
        """Why bFlipper must not be closed now: ``"Installing an update"`` while an AppImage is replaced."""
        return _BUSY_SWAP if self._swapping else ""

    def apply(
        self,
        downloaded: Downloaded,
        on_done: Callable[[ApplyResult], None],
        on_error: Callable[[BaseException], None],
    ) -> None:
        """Hand ``downloaded`` over in the background (``selfapply.apply_update``).

        ``on_done(result)`` runs first, then :meth:`finish`. Before Setup is started or the
        AppImage is replaced, the update is noted for the next start.
        """
        refusal = self.refusal()
        if refusal:
            on_error(ApplyError(refusal))
            return
        kind, state = self._kind, self._updater.state
        restarts = selfapply.action(kind) in ("install", "replace")
        self._swapping = restarts and kind is InstallKind.APPIMAGE
        if self._swapping:
            self._cleanup.stop()  # the swap works in the folder the clean-up removes

        def work() -> ApplyResult:
            if restarts:
                selfapply.record_installing(state, downloaded, kind)
            try:
                result = selfapply.apply_update(downloaded, kind)
            except BaseException:
                if restarts:
                    selfapply.clear_installing(state)
                raise
            if restarts and result.outcome == "manual":  # the AppImage went to the Downloads folder instead
                selfapply.clear_installing(state)
            return result

        def swap_ended(replaced: bool) -> None:
            if self._swapping:
                self._swapping = False
                # After a swap the folder holds the previous version, which stays until the
                # new one has started; otherwise the clean-up that was put off runs now.
                if not replaced and not self._closed:
                    self._cleanup.start(_CLEANUP_DELAY_MS)

        def done(result: ApplyResult) -> None:
            swap_ended(result.outcome == "restart")
            on_done(result)
            self.finish(result, downloaded)

        def failed(exc: BaseException) -> None:
            swap_ended(False)
            on_error(exc)

        self._net.submit(work, done, failed, owner=self)

    def finish(self, result: ApplyResult, downloaded: Downloaded) -> None:
        """Act on what the hand-over did.

        - ``"handover"``: Setup runs and will ask bFlipper to quit. If Setup ends first, or does
          not ask in :data:`HANDOVER_TIMEOUT_S`, :attr:`handover_failed` is emitted.
        - ``"restart"``: the AppImage was replaced; :attr:`relaunch` is set and bFlipper quits.
        - ``"manual"``: the saved file is shown in its folder. The dialog has the message;
          without a dialog it goes out as a notice.
        """
        if result.outcome == "handover":
            self._handover_process = result.process
            self._handover_deadline = time.monotonic() + HANDOVER_TIMEOUT_S
            self._handover.start(_HANDOVER_POLL_MS)
        elif result.outcome == "restart":
            logger.info("update: restarting as bFlipper %s", downloaded.release.version)
            self.relaunch = tuple(result.relaunch)
            if self._quit_app is not None:
                self._quit_app()
        else:
            if result.reveal is not None:
                self.reveal(result.reveal)
            if result.message and self.dialog is None:
                self._notify(result.message)

    def _poll_handover(self) -> None:
        process = self._handover_process
        code = process.poll() if process is not None else None
        if code is not None:
            log = paths.log_dir() / selfapply.INSTALL_LOG_NAME
            self._fail_handover(f"The installer stopped before it changed anything (code {code}). The log is {log}.")
        elif time.monotonic() >= self._handover_deadline:
            self._fail_handover("The installer did not take over. bFlipper was not changed.")

    def _fail_handover(self, message: str) -> None:
        self._handover.stop()
        self._handover_process = None
        selfapply.clear_installing(self._updater.state)
        logger.warning("update: %s", message)
        if self.dialog is None:
            self._notify(message, error=True)
        self.handover_failed.emit(message)

    # ------------------------------------------------------------------ after a restart

    def _report_installing(self) -> str:
        """Say whether the update that restarted bFlipper worked.

        Returns:
            The version that was to be installed and is not running, or ``""``.
        """
        current = self._updater.current_version
        record = selfapply.take_installing(self._updater.state, current)
        if record is None:
            return ""
        target = str(record.get("to") or "")
        if _same_version(target, current):
            notes = record.get("notes")
            text = meaningful_notes(notes) if isinstance(notes, str) else ""
            message = f"bFlipper was updated to {current}."
            if name := _kept_name(record, current):
                message += f" The file is still named {name}."
            if text:
                self._notify(message, "What's new", lambda: self._show_notes(current, text))
            else:
                self._notify(message)
            return ""
        message = f"bFlipper {target} was not installed. This is still bFlipper {current}."
        kept = record.get("file")
        installer = Path(kept) if isinstance(kept, str) and kept else None
        if record.get("kind") == InstallKind.WINDOWS_INSTALLER.value and installer is not None and installer.is_file():
            log = record.get("log")
            self._notify(
                message,
                "Show installer",
                lambda: self._show_installer(installer, log if isinstance(log, str) else "", target),
                error=True,
                duration_ms=FAILED_NOTICE_MS,
            )
        else:
            page = _page_address(record.get("page_url"))
            self._notify(
                message,
                "Release page",
                lambda: runtime.open_external(page),
                error=True,
                duration_ms=FAILED_NOTICE_MS,
            )
        return target

    def _dialog_parent(self) -> QWidget | None:
        window = self._parent_widget
        return window if window is not None and shiboken6.isValid(window) else None

    def _show_notes(self, version: str, notes: str) -> None:
        show_changelog(self._dialog_parent(), f"bFlipper {version}", notes)

    def _show_installer(self, installer: Path, log: str, version: str) -> None:
        """Where the installer that did not finish is kept, and its log."""
        box = QMessageBox(
            QMessageBox.Icon.Information,
            "Update bFlipper",
            f"The installer of bFlipper {version} is still on this computer. Run it again to install the update.",
            QMessageBox.StandardButton.Close,
            self._dialog_parent(),
        )
        details = f"Installer: {installer}"
        if log:
            details += f"\nLog of the last attempt: {log}"
        box.setInformativeText(details)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        folder = box.addButton("Show in Folder", QMessageBox.ButtonRole.ActionRole)
        folder.clicked.connect(lambda _checked=False: self.reveal(installer))
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        box.open()

    def _clean_up(self) -> None:
        """Remove what an update left behind (the old AppImage, stale downloads), off the GUI thread.

        Not while this copy replaces its AppImage: the staging folder is in use then, and
        :meth:`apply` starts the timer again when the swap has ended.
        """
        if self._swapping:
            return
        self._net.submit(
            selfapply.cleanup_after_start,
            lambda _done: None,
            lambda exc: logger.info("update cleanup failed: %s", exc),
            owner=self,
        )

    # ------------------------------------------------------------------ shutdown

    def shutdown(self) -> None:
        """Cancel a running download, stop the timers and close the HTTP client."""
        if self._closed:
            return
        self._closed = True
        for cancel in list(self._downloads):
            cancel.set()
        if shiboken6.isValid(self):  # main() also calls this after the window is gone
            self._stop_waiting()
            for timer in (self._tick, self._cleanup, self._handover):
                timer.stop()
        self._updater.close()
