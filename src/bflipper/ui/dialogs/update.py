"""Update dialog: offers a new bFlipper release, downloads it and hands it over.

One dialog for every kind of copy (:class:`bflipper.core.runtime.InstallKind`). What its main
button leads to follows :func:`bflipper.core.selfapply.action`: the installer is run, the
AppImage is replaced, a disk image or ZIP file is saved for the user, or only the release page
is opened (a source run, a self-built folder, a release without a file for this computer).

States::

    OFFER --Download--> DOWNLOADING --verified--> READY --action--> APPLYING --> bFlipper quits
      |                    |  ^                     |                  |
      |                    |  +--Try Again-- FAILED <--error-----------+--manual result--> DONE
      |                    +--Cancel--> OFFER
      +--Skip This Version / Remind Me in a Week / close--> closed

Closing the dialog in OFFER records nothing: the release is offered again later. The work
itself (requests, files, starting programs) is done by
:class:`bflipper.ui.updates.UpdateController`; this module only shows it.
"""

from __future__ import annotations

import enum
import os
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import shiboken6
from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent, QColor, QPalette
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLayout, QProgressBar, QPushButton, QVBoxLayout, QWidget

from bflipper.core import runtime, selfapply
from bflipper.core.qt_bridge import error_text
from bflipper.core.runtime import InstallKind
from bflipper.core.selfapply import ApplyResult
from bflipper.core.selfupdate import Downloaded, Release, SelfUpdateCancelled
from bflipper.ui.dialogs.changelog import show_changelog
from bflipper.ui.widgets.layout import label

if TYPE_CHECKING:
    from bflipper.ui.updates import UpdateController

__all__ = ["State", "UpdateDialog", "meaningful_notes", "update_heading", "update_summary"]

_TEXT_WIDTH = 480
# The line GitHub adds to generated release notes; alone it says nothing about the release.
_FULL_CHANGELOG = re.compile(r"^[ \t]*\*\*Full Changelog\*\*:.*$", re.IGNORECASE | re.MULTILINE)

_NO_PAGE = "Could not open the release page. Its address is below."


class State(enum.Enum):
    """Where the dialog is."""

    OFFER = "offer"
    DOWNLOADING = "downloading"
    READY = "ready"
    APPLYING = "applying"
    DONE = "done"
    FAILED = "failed"


def meaningful_notes(text: str) -> str:
    """Release notes without the generated "Full Changelog" line; ``""`` when nothing else is left."""
    return _FULL_CHANGELOG.sub("", text or "").strip()


def update_heading(release: Release) -> str:
    """``bFlipper X is available.``, with "(pre-release)" for one."""
    marker = " (pre-release)" if release.prerelease else ""
    return f"bFlipper {release.version}{marker} is available."


def update_summary(
    kind: InstallKind,
    release: Release,
    file_name: str | os.PathLike[str] | None = None,
    replaceable: bool = False,
) -> str:
    """What updating means for this kind of copy, in one or two sentences.

    Args:
        kind: the kind of copy that runs.
        release: the offered release; without a file for this computer only its page is named.
        file_name: the running AppImage file (its name and folder are named); ignored for other kinds.
        replaceable: the AppImage can be replaced where it is (``selfapply.can_replace_appimage``).
    """
    if kind is InstallKind.SOURCE:
        return "This copy runs from source code. Update it with git, or get an installer from the release page."
    if kind is InstallKind.FOLDER:
        return "This copy was not installed from a bFlipper release file. Get the new version from the release page."
    if release.asset is None:
        return "This release has no download for this computer. See the release page."
    if kind is InstallKind.WINDOWS_INSTALLER:
        return "bFlipper downloads the installer, checks it and runs it."
    if kind is InstallKind.MACOS_APP:
        return "bFlipper downloads the disk image and checks it. You then drag bFlipper to Applications."
    if kind is InstallKind.WINDOWS_PORTABLE:
        return "bFlipper downloads the ZIP file and checks it. You then unpack it yourself."
    image = Path(file_name) if file_name else None
    if replaceable and image is not None:
        return f"bFlipper downloads the new AppImage, checks it, tries it out and puts it in place of {image.name}."
    saved = "It downloads the new AppImage, checks it and saves it in your Downloads folder."
    if image is not None and os.access(image.parent, os.W_OK | os.X_OK):
        if not selfapply.staging_usable(image):
            return (
                f"The folder {selfapply.STAGING_DIR} next to {image.name} is not yours alone, so bFlipper "
                f"does not replace the file there. {saved}"
            )
        # The folder is fine, so the file itself is no longer the one that was started.
        return f"{image.name} was moved or replaced since bFlipper started. {saved}"
    folder = str(image.parent) if image is not None else "the folder of the AppImage"
    return f"bFlipper cannot write to {folder}. {saved}"


def _button(text: str, on_click: Callable[[], object], tooltip: str = "") -> QPushButton:
    button = QPushButton(text)
    button.setAutoDefault(False)  # Enter belongs to the main button alone
    button.clicked.connect(lambda _checked=False: on_click())
    if tooltip:
        button.setToolTip(tooltip)
    return button


class UpdateDialog(QDialog):
    """Offers ``release`` and takes it as far as this kind of copy allows.

    Open it with ``open()``: it is modal for its window only, so a dialog that must be answered
    meanwhile (the Bluetooth PIN) still gets its input. It deletes itself when closed.

    Args:
        controller: does the work and knows the kind of copy.
        release: the release to offer.
        parent: the window it belongs to.
        answers: show "Skip This Version" and "Remind Me in a Week" (the automatic offer). A
            dialog the user asked for has neither.
    """

    def __init__(
        self,
        controller: UpdateController,
        release: Release,
        parent: QWidget | None = None,
        *,
        answers: bool = True,
    ) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowTitle("Update bFlipper")
        self._controller = controller
        self._release = release
        self._answers = answers
        self._kind = controller.kind
        self._image = runtime.appimage_path() if self._kind is InstallKind.APPIMAGE else None
        #: What the main button leads to: "install", "replace", "open", "reveal" or "page".
        self.mode = "page" if release.asset is None else selfapply.action(self._kind)
        self._state = State.OFFER
        self._tone = "info"
        self._cancel: threading.Event | None = None
        self._download: object = None  # names the running download; callbacks of an earlier one are dropped
        self._downloaded: Downloaded | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 14)
        layout.setSpacing(8)
        # The dialog always has the size its content needs: the texts change with the state.
        layout.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)
        self.heading = label(update_heading(release), "subtitle", wrap=True)
        layout.addWidget(self.heading)
        self.current = label(f"This computer has bFlipper {controller.updater.current_version}.", "muted", wrap=True)
        layout.addWidget(self.current)
        self.summary = label(update_summary(self._kind, release, self._image, self.mode == "replace"), wrap=True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setMinimumWidth(_TEXT_WIDTH)
        layout.addWidget(self.summary)
        self.status = label("", wrap=True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status.setVisible(False)
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setVisible(False)
        layout.addWidget(self.progress)
        self.page_note = label(_NO_PAGE, wrap=True)
        self.page_note.setVisible(False)
        layout.addWidget(self.page_note)
        self.page_address = label(controller.page_address(release), "muted", wrap=True)
        self.page_address.setTextFormat(Qt.TextFormat.PlainText)
        self.page_address.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.page_address.setToolTip("The release page on GitHub")
        layout.addWidget(self.page_address)
        layout.addSpacing(6)
        layout.addLayout(self._build_buttons())

        controller.handover_failed.connect(self._on_handover_failed)
        controller.theme.changed.connect(self._recolor)
        self._set_state(State.OFFER)

    def _build_buttons(self) -> QHBoxLayout:
        version = self._release.version
        self.skip_button = _button(
            "Skip This Version", self._skip, f"Do not offer {version} again. Later versions are still offered."
        )
        self.remind_button = _button("Remind Me in a Week", self._remind, "Do not ask about updates for seven days.")
        self.notes_button = _button("What's New", self.show_notes)
        self.page_button = _button("Release Page", self._open_page)
        self.folder_button = _button("Show in Folder", self._show_file)
        self.later_button = _button("Not Now", self.reject)
        self.retry_button = _button("Try Again", self._start_download)
        self.cancel_button = _button("Cancel", self._cancel_download)
        self.close_button = _button("Close", self.reject)
        self.primary_button = _button("", self._on_primary)
        self.primary_button.setProperty("primary", True)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.skip_button)
        row.addWidget(self.remind_button)
        row.addStretch(1)
        for button in (
            self.notes_button,
            self.page_button,
            self.folder_button,
            self.later_button,
            self.retry_button,
            self.cancel_button,
            self.close_button,
            self.primary_button,
        ):
            row.addWidget(button)
        return row

    # ------------------------------------------------------------------ state

    @property
    def state(self) -> State:
        """Where the dialog is."""
        return self._state

    @property
    def release(self) -> Release:
        """The offered release."""
        return self._release

    def _primary_text(self, state: State) -> str:
        if self.mode == "page":
            return "Open Release Page"
        if state is State.OFFER:
            return "Download"
        return {"install": "Install and Restart", "replace": "Install and Restart", "open": "Open Disk Image"}.get(
            self.mode, "Show in Folder"
        )

    def _set_state(self, state: State, text: str = "", tone: str = "info") -> None:
        """Enter ``state``: its buttons, its progress bar and ``text`` in the status line."""
        self._state = state
        offer, ready, applying = state is State.OFFER, state is State.READY, state is State.APPLYING
        failed = state is State.FAILED
        working = ready or applying
        self.skip_button.setVisible(offer and self._answers)
        self.remind_button.setVisible(offer and self._answers)
        self.notes_button.setVisible(offer and bool(meaningful_notes(self._release.notes)))
        self.page_button.setVisible(not (offer and self.mode == "page") and state is not State.DOWNLOADING)
        self.folder_button.setVisible(failed and self._file_exists())
        self.later_button.setVisible(working)
        self.retry_button.setVisible(failed and self.mode != "page")
        self.cancel_button.setVisible(state is State.DOWNLOADING)
        self.cancel_button.setEnabled(True)
        self.close_button.setVisible(failed or state is State.DONE)
        self.primary_button.setVisible(offer or working)
        self.primary_button.setText(self._primary_text(state))
        self.primary_button.setDefault(offer or ready)
        for button in (self.page_button, self.later_button, self.primary_button):
            button.setEnabled(not applying)
        self.progress.setVisible(applying or state is State.DOWNLOADING)
        if applying:
            self.progress.setRange(0, 0)  # busy: how long the hand-over takes is not known
        self._show_status(text, tone)

    def _show_status(self, text: str, tone: str = "info") -> None:
        self._tone = tone
        self.status.setText(text)
        self.status.setVisible(bool(text))
        self._recolor()

    def _recolor(self, _colors: object = None) -> None:
        colors = self._controller.theme.colors
        for widget, tone in ((self.status, self._tone), (self.page_note, "error")):
            value = {"error": colors.danger, "success": colors.success}.get(tone, colors.text_muted)
            palette = widget.palette()
            palette.setColor(QPalette.ColorRole.WindowText, QColor(value))
            widget.setPalette(palette)

    @property
    def status_tone(self) -> str:
        """``"info"``, ``"success"`` or ``"error"``: how the status line is coloured."""
        return self._tone

    def _file_exists(self) -> bool:
        return self._downloaded is not None and self._downloaded.path.is_file()

    def _guarded(self, callback: Callable[..., None], token: object = None) -> Callable[..., None]:
        """``callback``, dropped once the dialog is gone or (with ``token``) that download is not the running one."""

        def run(*args: Any) -> None:
            if shiboken6.isValid(self) and (token is None or self._download is token):
                callback(*args)

        return run

    # ------------------------------------------------------------------ offer

    def _skip(self) -> None:
        self._controller.skip(self._release)
        self.reject()

    def _remind(self) -> None:
        self._controller.snooze()
        self.reject()

    def show_notes(self) -> None:
        """Open the release notes."""
        release = self._release
        show_changelog(self, f"bFlipper {release.version}", meaningful_notes(release.notes), subtitle=release.name)

    def _open_page(self) -> bool:
        opened = self._controller.open_release_page(self._release)
        self.page_note.setVisible(not opened)
        if not opened:
            self.page_address.setSelection(0, len(self.page_address.text()))
        return opened

    def _on_primary(self) -> None:
        if self._state is State.OFFER:
            if self.mode != "page":
                self._start_download()
            elif self._open_page():
                self.accept()  # stays open when no browser started: the address is on the dialog
        elif self._state is State.READY:
            self._apply()

    # ------------------------------------------------------------------ download

    def _start_download(self) -> None:
        asset = self._release.asset
        if asset is None or self._state is State.DOWNLOADING:
            return
        self._downloaded = None
        size = f" ({asset.size / 1024**2:.1f} MB)" if asset.size else ""
        self._set_state(State.DOWNLOADING, f"Downloading {asset.name}{size}...")
        self.progress.setRange(0, 0)
        token = self._download = object()
        self._cancel = self._controller.download(
            self._release,
            self._guarded(self._on_progress, token),
            self._guarded(self._on_downloaded, token),
            self._guarded(self._on_download_failed, token),
        )

    def _cancel_download(self) -> None:
        """Ask the running download to stop; the dialog goes back to OFFER when it has."""
        if self._cancel is not None:
            self._cancel.set()
            self.cancel_button.setEnabled(False)

    def _on_progress(self, done: int, total: int) -> None:
        if self._state is not State.DOWNLOADING:
            return
        if total > 0:
            self.progress.setRange(0, 100)
            self.progress.setValue(min(100, int(done * 100 / total)))
        else:
            self.progress.setRange(0, 0)

    def _on_downloaded(self, downloaded: Downloaded) -> None:
        self._cancel = self._download = None
        self._downloaded = downloaded
        if self.mode == "install":
            text = (
                "Downloaded and checked. The installer closes bFlipper, installs the new version and starts it again."
            )
        elif self.mode == "replace" and self._image is not None:
            text = f"Downloaded and checked. bFlipper replaces {self._image.name} and starts again."
        else:
            text = "Downloaded and checked."
        self._set_state(State.READY, text, "success")

    def _on_download_failed(self, exc: BaseException) -> None:
        self._cancel = self._download = None
        if isinstance(exc, SelfUpdateCancelled):
            self._set_state(State.OFFER, "Download cancelled.")
        else:
            self._set_state(State.FAILED, error_text(exc), "error")

    # ------------------------------------------------------------------ hand-over

    def _apply(self) -> None:
        downloaded = self._downloaded
        if downloaded is None:
            return
        refusal = self._controller.refusal()
        if refusal:  # a firmware update runs: the file stays, the button can be pressed again later
            self._show_status(refusal, "error")
            return
        text = {"install": "Starting the installer...", "replace": "Trying out the new version..."}.get(
            self.mode, "Saving the new version..."
        )
        self._set_state(State.APPLYING, text)
        self._controller.apply(downloaded, self._guarded(self._on_applied), self._guarded(self._on_apply_failed))

    def _on_applied(self, result: ApplyResult) -> None:
        if result.outcome == "manual":
            self._set_state(State.DONE, result.message, "success")
        # "handover" and "restart": bFlipper is about to quit; the dialog stays as it is.

    def _on_apply_failed(self, exc: BaseException) -> None:
        self._set_state(State.FAILED, error_text(exc), "error")

    def _on_handover_failed(self, message: str) -> None:
        if self._state is State.APPLYING:
            self._set_state(State.FAILED, message, "error")

    def _show_file(self) -> None:
        if self._downloaded is not None:
            self._controller.reveal(self._downloaded.path)

    # ------------------------------------------------------------------ closing

    def reject(self) -> None:
        """Close (Esc, the window's close button, "Not Now", "Close"), except while an update is handed over."""
        if self._state is State.APPLYING:
            return
        if self._cancel is not None:
            self._cancel.set()  # the download stops; its file is not kept
            self._cancel = self._download = None
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt override
        if self._state is State.APPLYING:
            event.ignore()
            return
        super().closeEvent(event)
