"""Which system libraries a Linux build of bFlipper leaves to the computer it runs on.

PyInstaller copies every shared library that the build machine resolves for the program, also
the ones every Linux desktop has in its own, newer version. Inside the bundle those copies are
found first, by the program and by everything the desktop loads into it later:

- with the build machine's ``libstdc++``, the OpenGL drivers of a newer distribution do not
  load ("version GLIBCXX_3.4.32 not found");
- with the build machine's glib, the GTK libraries of a newer distribution do not load
  ("undefined symbol: g_once_init_leave_pointer");
- with the build machine's fontconfig, a newer font configuration is read with errors;
- the build machine's D-Bus library brings its ``libsystemd`` along, which the desktop's own
  libraries then get in place of theirs ("version LIBSYSTEMD_251 not found");
- with the build machine's ``libgbm``, the EGL driver of a newer distribution does not load
  ("libwayland-server.so.0 not found"). Only Qt's plugins for a screen without a desktop
  (eglfs, linuxfb) ask for it or for ``libdrm``.

Qt's GTK theme plugin (``platformthemes/libqgtk3.so``) is part of the bundle: on GNOME, Xfce
and the other GTK desktops Qt loads it, and bFlipper then shows the desktop's file dialogs.
The plugin needs GTK 3, and GTK is never copied: it has to be the desktop's own, with the
desktop's themes, modules and glib. Where GTK 3 is not installed the plugin does not load,
and Qt goes on with a theme it has built in.

What the bundle carries from the system would otherwise depend on what happens to be
installed on the build machine (GTK, for one). :func:`prune` makes the result the same
everywhere:

1. the libraries in :data:`HOST_LIBRARIES` are left out when they come from the system;
2. every system library that was only copied for one of those goes as well.

Qt comes from a wheel that is built against old versions of these libraries, so the newer
ones of any supported distribution fit. The spec file calls :func:`prune` on Linux; the
standard library is all it needs.
"""

from __future__ import annotations

import fnmatch
import os
import struct
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

__all__ = ["HOST_LIBRARIES", "SYSTEM_DIRECTORIES", "from_system", "needed", "prune"]

#: Libraries of the system that the bundle never carries (patterns for the file name). The
#: first group is on every Linux desktop. Most of it is in the list of libraries the AppImage
#: project tells packagers to leave out; glib must match the desktop's GTK, and the D-Bus
#: library is tied to the desktop's systemd. The second group is GTK 3 as Qt's GTK theme
#: plugin links it: only that plugin asks for it, and only a desktop that has GTK makes Qt
#: load the plugin. These are also the libraries a PySide6 installed with pip takes from the
#: system.
HOST_LIBRARIES = (
    "libstdc++.so.6*",
    "libgcc_s.so.1*",
    "libglib-2.0.so.0*",
    "libgobject-2.0.so.0*",
    "libgio-2.0.so.0*",
    "libgmodule-2.0.so.0*",
    "libgthread-2.0.so.0*",
    "libfontconfig.so.1*",
    "libfreetype.so.6*",
    "libharfbuzz.so.0*",
    "libz.so.1*",
    "libexpat.so.1*",
    "libX11.so.6*",
    "libX11-xcb.so.1*",
    "libdbus-1.so.3*",
    "libdrm.so.2*",
    "libgbm.so.1*",
    "libgtk-3.so.0*",
    "libgdk-3.so.0*",
    "libgdk_pixbuf-2.0.so.0*",
    "libatk-1.0.so.0*",
    "libpango-1.0.so.0*",
    "libpangocairo-1.0.so.0*",
    "libcairo.so.2*",
    "libcairo-gobject.so.2*",
)
#: Where a distribution keeps its own libraries.
SYSTEM_DIRECTORIES = ("/lib", "/lib64", "/usr/lib", "/usr/lib64", "/usr/local/lib", "/usr/local/lib64")

Entry = tuple[str, str, str]

_DT_NULL, _DT_NEEDED, _DT_STRTAB = 0, 1, 5
_PT_LOAD, _PT_DYNAMIC = 1, 2


def needed(path: str | os.PathLike[str]) -> list[str]:
    """The names of the shared libraries an ELF file asks for (its ``DT_NEEDED`` entries).

    An empty list for a file that is no ELF file, cannot be read or is not linked dynamically.
    """
    try:
        data = Path(path).read_bytes()
    except OSError:
        return []
    if len(data) < 64 or data[:4] != b"\x7fELF" or data[4] not in (1, 2) or data[5] not in (1, 2):
        return []
    wide = data[4] == 2
    order = "<" if data[5] == 1 else ">"
    try:
        if wide:
            program_offset, entry_size, count = (
                struct.unpack_from(order + "Q", data, 32)[0],
                *struct.unpack_from(order + "HH", data, 54),
            )
        else:
            program_offset, entry_size, count = (
                struct.unpack_from(order + "I", data, 28)[0],
                *struct.unpack_from(order + "HH", data, 42),
            )
        loads: list[tuple[int, int, int]] = []  # address, offset in the file, size in the file
        dynamic: tuple[int, int] | None = None
        for index in range(count):
            at = program_offset + index * entry_size
            if wide:
                kind, _flags, offset, address, _physical, size = struct.unpack_from(order + "IIQQQQ", data, at)
            else:
                kind, offset, address, _physical, size = struct.unpack_from(order + "IIIII", data, at)
            if kind == _PT_LOAD:
                loads.append((address, offset, size))
            elif kind == _PT_DYNAMIC:
                dynamic = (offset, size)
        if dynamic is None:
            return []
        step, pair = (16, order + "qQ") if wide else (8, order + "iI")
        names: list[int] = []
        table = None
        for at in range(dynamic[0], dynamic[0] + dynamic[1], step):
            tag, value = struct.unpack_from(pair, data, at)
            if tag == _DT_NULL:
                break
            if tag == _DT_NEEDED:
                names.append(value)
            elif tag == _DT_STRTAB:
                table = value
        if table is None:
            return []
        start = next(offset + table - address for address, offset, size in loads if address <= table < address + size)
        return [data[start + name : data.index(b"\0", start + name)].decode("utf-8", "replace") for name in names]
    except (struct.error, StopIteration, ValueError):
        return []


def from_system(source: str, directories: Sequence[str] = SYSTEM_DIRECTORIES) -> bool:
    """``source`` is a file of the distribution, not of the Python environment or the interpreter."""
    real = os.path.realpath(source)
    return any(real == folder or real.startswith(folder.rstrip("/") + "/") for folder in directories)


def _matches(name: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def prune(
    binaries: Sequence[Entry],
    *,
    needed: Callable[[str], list[str]] = needed,
    system_directories: Sequence[str] = SYSTEM_DIRECTORIES,
) -> tuple[list[Entry], list[str], list[str]]:
    """Take the libraries of the host out of PyInstaller's list of binaries.

    Args:
        binaries: ``(name in the bundle, source file, kind)`` entries, as in ``Analysis.binaries``.
        needed: gives the library names a file asks for.
        system_directories: a source file below one of these belongs to the system.

    Returns:
        The entries that stay, the names that were left out by rule (:data:`HOST_LIBRARIES`),
        and the names of system libraries that went because only something left out needed
        them. Both lists are sorted.
    """
    files = [entry for entry in binaries if entry[2] != "SYMLINK"]
    by_name = {os.path.basename(entry[0]): entry for entry in files}

    def requirements(entry: Entry) -> list[Entry]:
        return [by_name[name] for name in needed(entry[1]) if name in by_name]

    def closure(start: Iterable[Entry], allowed: Callable[[Entry], bool]) -> set[Entry]:
        found: set[Entry] = set()
        pending = list(start)
        while pending:
            entry = pending.pop()
            if entry in found:
                continue
            found.add(entry)
            pending.extend(other for other in requirements(entry) if other not in found and allowed(other))
        return found

    by_rule = {
        entry
        for entry in files
        if _matches(os.path.basename(entry[0]), HOST_LIBRARIES) and from_system(entry[1], system_directories)
    }
    # System libraries that something left out asks for, directly or through other libraries.
    behind = {
        entry for entry in closure(by_rule, lambda _entry: True) - by_rule if from_system(entry[1], system_directories)
    }
    # What the rest of the bundle needs, without going through anything that was left out.
    roots = [entry for entry in files if entry not in by_rule and entry not in behind]
    still_needed = closure(roots, lambda entry: entry not in by_rule)
    orphans = behind - still_needed
    gone = by_rule | orphans
    gone_names = {entry[0] for entry in gone}

    def stays(entry: Entry) -> bool:
        if entry[2] != "SYMLINK":
            return entry not in gone
        # A link goes with the file it points at.
        target = os.path.normpath(os.path.join(os.path.dirname(entry[0]), entry[1]))
        return target not in gone_names and entry[0] not in gone_names

    kept = [entry for entry in binaries if stays(entry)]
    return kept, sorted(entry[0] for entry in by_rule), sorted(entry[0] for entry in orphans)
