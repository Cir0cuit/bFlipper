"""Every keyboard shortcut of bFlipper in one list.

The pages take their keys from here (:func:`sequences`, :func:`first`), and the list that F1 shows
(:mod:`bflipper.ui.dialogs.shortcuts`) is made from it, so the two cannot differ. A new shortcut
is one more entry in :data:`SHORTCUTS`; a test walks through the built window and fails for a
shortcut that is not listed.

A key has another name on a Mac (Ctrl+F is the key ⌘F there), so no other module spells one: a text
that names a key gets it from :func:`with_keys` or :func:`key_name`.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from PySide6.QtGui import QKeySequence

__all__ = [
    "GROUPS",
    "SHORTCUTS",
    "Shortcut",
    "first",
    "groups",
    "key_name",
    "key_text",
    "key_texts",
    "sequences",
    "with_keys",
]

_Key = QKeySequence.StandardKey

#: Titles of the groups, in the order of the list.
GROUPS = {
    "window": "Everywhere",
    "search": "Search boxes",
    "device": "Device",
    "remote": "Remote control",
    "archive": "Archive",
    "key": "Key",
    "dump": "NFC dump editor",
    "apps": "Apps",
    "tools": "Tools",
    "command_line": "Command line",
    "files": "Files",
    "editor": "Text editor of Files",
}


@dataclass(frozen=True)
class Shortcut:
    """One line of the list.

    Attributes:
        text: what it does.
        keys: the keys, each as text (``"Ctrl+K"``) or as Qt's name for a key that differs between systems.
        span: ``keys`` is a row such as Ctrl+1 to Ctrl+9: the list names the first and the last.
    """

    text: str
    keys: tuple[str | QKeySequence.StandardKey, ...]
    span: bool = False


#: By id: the group (a key of :data:`GROUPS`) and a name.
SHORTCUTS: dict[str, Shortcut] = {
    "window.quick_open": Shortcut("Quick open: pages, actions, keys and installed apps", ("Ctrl+K",)),
    "window.shortcuts": Shortcut("This list", ("F1",)),
    "window.section": Shortcut(
        "Open a page, in the order of the sidebar", tuple(f"Ctrl+{number}" for number in range(1, 10)), span=True
    ),
    "window.settings": Shortcut("Open Settings", ("Ctrl+,", _Key.Preferences)),
    "search.down": Shortcut("Go to the list", ("Down",)),
    "search.open": Shortcut("Open the first or current result", ("Return",)),
    "search.clear": Shortcut("Clear the text", ("Esc",)),
    "device.refresh": Shortcut("Read the device info again", ("F5",)),
    "device.remote": Shortcut("Remote control", ("Ctrl+R",)),
    "device.full_info": Shortcut("Full info", ("Ctrl+I",)),
    "device.copy_info": Shortcut("Copy the selected rows of the full info", (_Key.Copy,)),
    "remote.move": Shortcut("Direction buttons; hold for a long press", ("Up", "Down", "Left", "Right")),
    "remote.ok": Shortcut("OK button", ("Return", "Space")),
    "remote.back": Shortcut("Back button", ("Backspace", "Esc")),
    "remote.save": Shortcut("Save the screen as a picture", ("Ctrl+S",)),
    "remote.copy": Shortcut("Copy the screen", ("Ctrl+C",)),
    "archive.search": Shortcut("Search", ("Ctrl+F",)),
    "archive.open_link": Shortcut("Open a link or a key file", ("Ctrl+L",)),
    "archive.import": Shortcut("Import key files", ("Ctrl+O",)),
    "archive.open": Shortcut("Open the current key", ("Return",)),
    "archive.select_all": Shortcut("Select every key", (_Key.SelectAll,)),
    "archive.rename": Shortcut("Rename the selected key", ("F2",)),
    "archive.delete": Shortcut("Delete the selected keys", (_Key.Delete,)),
    "archive.clear_selection": Shortcut("Select no key", ("Esc",)),
    "key.back": Shortcut("Back to the keys", ("Esc", "Alt+Left")),
    "key.rename": Shortcut("Rename, edit the note", ("F2",)),
    "key.delete": Shortcut("Delete", (_Key.Delete,)),
    "dump.back": Shortcut("Back to the key", ("Alt+Left",)),
    "dump.save": Shortcut("Save", (_Key.Save,)),
    "apps.search": Shortcut("Search the catalog", (_Key.Find,)),
    "apps.refresh": Shortcut("Load again", ("F5",)),
    "apps.back": Shortcut("Back to the list", ("Esc", "Alt+Left")),
    "tools.back": Shortcut("Back", ("Esc", "Alt+Left")),
    "tools.search": Shortcut("Search brands and remotes", (_Key.Find,)),
    "tools.copy": Shortcut("Copy the selected Mfkey32 keys", (_Key.Copy,)),
    "command_line.run": Shortcut("Run the command", ("Return",)),
    "command_line.history": Shortcut("Commands typed before", ("Up", "Down")),
    "command_line.stop": Shortcut("Stop the running command", (_Key.Copy,)),
    "files.open": Shortcut("Open", ("Return",)),
    "files.launch": Shortcut("Open on Flipper", ("Ctrl+Return", "Ctrl+Enter")),
    "files.up": Shortcut("Folder above", ("Alt+Up",)),
    "files.up_in_list": Shortcut("Folder above, from the list", ("Backspace",)),
    "files.search": Shortcut("Search below this folder", (_Key.Find,)),
    "files.type_path": Shortcut("Type a path", ("Ctrl+L",)),
    "files.refresh": Shortcut("Read the folder again", (_Key.Refresh,)),
    "files.new_folder": Shortcut("New folder", (_Key.New,)),
    "files.rename": Shortcut("Rename", ("F2",)),
    "files.delete": Shortcut("Delete", (_Key.Delete,)),
    "files.copy_path": Shortcut("Copy the path", (_Key.Copy,)),
    "editor.run": Shortcut("Save a script and run it", ("Ctrl+Return",)),
}


def sequences(name: str) -> list[QKeySequence]:
    """The keys of the shortcut ``name``; one that this system does not have is left out."""
    found: list[QKeySequence] = []
    for key in SHORTCUTS[name].keys:
        sequence = QKeySequence(key)
        if not sequence.isEmpty() and sequence not in found:
            found.append(sequence)
    return found


def first(name: str) -> QKeySequence:
    """The first of :func:`sequences`, empty when there is none."""
    return next(iter(sequences(name)), QKeySequence())


def key_name(key: str | QKeySequence.StandardKey) -> str:
    """``key`` as this system writes it: ``"Ctrl+F"``, on a Mac ``"⌘F"``; empty when the system has no such key."""
    text = QKeySequence(key).toString(QKeySequence.SequenceFormat.NativeText)
    return text.replace("Return", "Enter")


def key_texts(name: str) -> list[str]:
    """The name of each key of the shortcut ``name``."""
    return list(dict.fromkeys(key_name(key) for key in SHORTCUTS[name].keys if not QKeySequence(key).isEmpty()))


def with_keys(text: str, *names: str) -> str:
    """``text`` with the first key of each of the shortcuts ``names`` behind it: ``"Save (Ctrl+S)"``."""
    keys = [found[0] for name in names if (found := key_texts(name))]
    return f"{text} ({', '.join(keys)})" if keys else text


def key_text(name: str, count: int | None = None) -> str:
    """The keys of ``name`` as the user knows them: ``"Esc or Alt+Left"``, ``"Ctrl+1 to Ctrl+6"``.

    ``count``: how many keys of a :attr:`Shortcut.span` are used.
    """
    texts = key_texts(name)
    if SHORTCUTS[name].span:
        texts = texts[:count]
    if SHORTCUTS[name].span and len(texts) > 1:
        return f"{texts[0]} to {texts[-1]}"
    return ", ".join(texts[:-1]) + " or " + texts[-1] if len(texts) > 1 else "".join(texts)


def groups(pages: int = 9) -> Iterator[tuple[str, list[tuple[str, str]]]]:
    """The list for the user: title of a group, and its lines as ``(what it does, keys)``.

    ``pages``: how many pages the sidebar has.
    """
    for group, title in GROUPS.items():
        lines = [
            (shortcut.text, text)
            for name, shortcut in SHORTCUTS.items()
            if name.startswith(f"{group}.") and (text := key_text(name, pages))
        ]
        yield title, lines
