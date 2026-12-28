"""Page base class, the services pages get, and the page registry.

Every module (or package) in ``bflipper.ui.pages`` whose name does not start with ``_`` is
imported by :func:`registered_pages`; it registers its page with :func:`register_page`. The
main window builds the sidebar from the registry, so adding or replacing a page never needs
a change outside its own module.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar, TypeVar

from PySide6.QtCore import Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QWidget

from bflipper.core.connection import Notice, NoticeAction, Status, unavailable, waiting_text
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import SettingsStore
from bflipper.ui.theme import ThemeManager

__all__ = [
    "AppContext",
    "Command",
    "Page",
    "ShowFolder",
    "ShowRemote",
    "register_page",
    "registered_pages",
]

P = TypeVar("P", bound="type[Page]")


@dataclass
class AppContext:
    """Services injected into every page.

    Attributes:
        controller: device connection and device jobs (``controller.submit``).
        net: thread pool for HTTP and other blocking non-device work.
        settings: settings store; pages keep their values in ``settings.get/set(<section>, ...)``.
        theme: colours and theme changes.
        navigate: ``navigate(section)`` shows another page.
        notify: ``notify(text, action_text="", action=None, *, error=False)`` shows a short notice in the
            window, with a button when there is an action ("Undo"), and in the tray while the window is hidden.
        open_action: ``open_action(action)`` shows the page that handles a parsed link
            (:mod:`bflipper.core.deeplink`) and passes it on; ``False`` if no page took it.
        choose_device: opens the dialog to pick a Flipper (``None``: send the user to the Device page).

    Pages word and gate everything about the connection through :meth:`unavailable`,
    :meth:`notice_button`, :meth:`connect_flipper` and :meth:`waiting_text`, so the same state
    reads and acts the same on every page (see :mod:`bflipper.core.connection`).
    """

    controller: DeviceController
    net: NetPool
    settings: SettingsStore
    theme: ThemeManager
    navigate: Callable[[str], None]
    notify: Callable[..., None]
    open_action: Callable[[object], bool] = lambda _action: False
    choose_device: Callable[[], None] | None = None

    def unavailable(self, purpose: str = "use it", status: Status | None = None) -> Notice | None:
        """Why the Flipper cannot be used (``None`` when it can); see :func:`connection.unavailable`.

        A ``state_changed`` handler passes the ``status`` it was given; otherwise the current one is used.
        """
        return unavailable(status or self.controller.status, purpose)

    def waiting_text(self, text: str, status: Status | None = None, *, waits: str = "") -> str:
        """Text for a device job that was submitted and has not reported anything yet.

        ``text`` when nothing holds the Flipper, else what the job waits for: the archive sync, a
        firmware update (``controller.exclusive``), the command line or a backup
        (``controller.occupied``; whoever sets that passes its own name as ``waits``).
        Draw it again on ``state_changed`` and on ``exclusive_changed``; a ``state_changed``
        handler passes the ``status`` it was given.
        """
        controller = self.controller
        occupied = controller.occupied if controller.occupied != waits else ""
        return waiting_text(status or controller.status, text, controller.exclusive, occupied)

    def notice_button(self, notice: Notice | None) -> tuple[str, Callable[[], None] | None]:
        """Text and action of the button that goes with ``notice`` (``("", None)`` for no button)."""
        if notice is not None and notice.action is NoticeAction.CONNECT:
            return "Connect", self.connect_flipper
        if notice is not None and notice.action is NoticeAction.DEVICE:
            return "Open Device page", lambda: self.navigate("device")
        return "", None

    def show_remote(self) -> None:
        """Show the remote control of the Device page, the screen and buttons of the Flipper."""
        if not self.open_action(ShowRemote()):
            self.navigate("device")

    def connect_flipper(self) -> None:
        """What every "Connect" button does: connect the saved Flipper, or let the user pick one."""
        if not self.controller.status.can_connect:
            return
        if self.controller.saved_device is not None:
            self.controller.connect_device()
        elif self.choose_device is not None:
            self.choose_device()
        else:
            self.navigate("device")


@dataclass(frozen=True)
class ShowFolder:
    """For ``ctx.open_action``: show the folder ``path`` of the Flipper on the Files page."""

    path: str


@dataclass(frozen=True)
class ShowRemote:
    """For ``ctx.open_action``: show the remote control on the Device page."""


@dataclass(frozen=True)
class Command:
    """Something of a page that quick open (Ctrl+K) offers. See :meth:`Page.commands`.

    Attributes:
        title: what the user reads and types.
        run: does it, on the GUI thread, after the page was shown. It must not send a signal,
            emulate or delete anything: it opens the place where the user can do that.
        kind: what it is: ``"Action"``, ``"Key"`` or ``"App"``.
        detail: small text beside the title (a folder, a file type).
        keywords: other words it is found by.
        disabled: why it cannot be used now, for the user; ``""`` when it can.
        shortcut: name in :mod:`bflipper.ui.shortcuts` of the key that does the same.
        show_page: show the page first.
        favorite: comes before the others of its kind.
        icon: picture, else the one of the page.
    """

    title: str
    run: Callable[[], None]
    kind: str = "Action"
    detail: str = ""
    keywords: str = ""
    disabled: str = ""
    shortcut: str = ""
    show_page: bool = True
    favorite: bool = False
    icon: QIcon | None = None


class Page(QWidget):
    """One sidebar section.

    Subclasses set the class attributes, build their widgets in ``__init__`` and decorate the
    class with :func:`register_page`.

    Class attributes:
        section: unique id, e.g. ``"device"`` (used by ``navigate`` and in settings).
        title: sidebar and window title text.
        icon: icon name in ``bflipper/resources/icons``.
        order: sidebar position (lower first).
    """

    section: ClassVar[str] = ""
    title: ClassVar[str] = ""
    icon: ClassVar[str] = "device"
    order: ClassVar[int] = 100

    #: Emit ``True`` to put a dot on the page's sidebar icon (something wants attention), ``False`` to remove it.
    badge_changed = Signal(bool)

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx

    def on_show(self) -> None:
        """Called when the page becomes the visible page (start streams, refresh data)."""

    def on_hide(self) -> None:
        """Called when another page becomes visible (stop streams)."""

    def shutdown(self) -> None:
        """Called once when the app quits (cancel jobs, close files)."""

    def busy_reason(self) -> str:
        """What quitting would cut off, e.g. ``"Uploading files"``; ``""`` when nothing is lost.

        The window asks before it quits while a page has a reason. A sync has none: the next one
        makes up for it. A firmware update is ``controller.exclusive``, not a page's reason.
        """
        return ""

    def open_action(self, action: object) -> bool:
        """Handle a parsed link (:mod:`bflipper.core.deeplink`), :class:`ShowFolder` or :class:`ShowRemote`.

        ``False`` if it is not for this page.
        """
        return False

    def commands(self) -> list[Command]:
        """What quick open (Ctrl+K) offers of this page, besides the page itself. Asked each time it opens."""
        return []

    def reset(self) -> None:
        """The open section was clicked again: go back to the page's first screen (Android re-tap)."""


_REGISTRY: dict[str, type[Page]] = {}


def register_page(cls: P) -> P:
    """Class decorator: add a :class:`Page` subclass to the sidebar.

    Raises:
        ValueError: no ``section``, or another class already uses the section.
    """
    if not cls.section:
        raise ValueError(f"{cls.__name__} has no section")
    existing = _REGISTRY.get(cls.section)
    if existing is not None and existing.__qualname__ != cls.__qualname__:
        raise ValueError(f"section {cls.section!r} already used by {existing.__module__}.{existing.__qualname__}")
    _REGISTRY[cls.section] = cls
    return cls


def registered_pages() -> list[type[Page]]:
    """Import every page module and return the page classes in sidebar order."""
    package = importlib.import_module("bflipper.ui.pages")
    for module in pkgutil.iter_modules(package.__path__):
        if not module.name.startswith("_"):
            importlib.import_module(f"{package.__name__}.{module.name}")
    return sorted(_REGISTRY.values(), key=lambda cls: (cls.order, cls.title))
