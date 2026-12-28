"""Key files on this computer, many at once: read what a folder brings, import it, export keys.

A single file goes through the "Add key" preview; this module is for a downloaded collection. It
reads the files twice (once to describe them, once to save them) instead of keeping them in
memory, and is meant to run off the GUI thread: every function takes a ``stop`` event and reports
its progress.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from bflipper.core.cloud.sharing import content_for_share
from bflipper.core.keys import FileType, FlipperFilePath, KeyType, parse_fff, parse_key
from bflipper.core.keys.store import ArchiveError, ArchiveKey, ArchiveStore, storable_name

__all__ = [
    "ExportResult",
    "FileState",
    "ImportItem",
    "ImportResult",
    "archive_path",
    "existing_files",
    "export_keys",
    "find_key_files",
    "import_items",
    "inspect_files",
    "shared_content",
]

logger = logging.getLogger(__name__)

Progress = Callable[[int, int], None]


def _no_progress(_done: int, _total: int) -> None:
    return None


class FileState(Enum):
    """What an import can do with a file."""

    NEW = "new"
    DUPLICATE = "duplicate"  # a key with the same content is there already
    INVALID = "invalid"  # not a key file, or it cannot be read


@dataclass(frozen=True)
class ImportItem:
    """One file of an import.

    Attributes:
        file: the file on this computer.
        path: the path it gets in the archive (``None`` for :attr:`FileState.INVALID`).
        protocol: protocol, card or key type, as in the key lists.
        state: what can be done with it.
        detail: what the user has to know about it, or ``""``.
    """

    file: Path
    path: FlipperFilePath | None
    protocol: str
    state: FileState
    detail: str = ""


@dataclass
class ImportResult:
    """What :func:`import_items` did."""

    keys: list[ArchiveKey] = field(default_factory=list)
    #: ``(file name, reason)`` of the files that could not be saved.
    failed: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class ExportResult:
    """What :func:`export_keys` did."""

    count: int = 0
    #: ``(file name, reason)`` of the files that could not be written.
    failed: list[tuple[str, str]] = field(default_factory=list)


def archive_path(file: Path) -> FlipperFilePath | None:
    """Where ``file`` goes in the archive, by its name; ``None`` when it is no key file.

    The extension counts in any letter case, and the name loses what cannot be stored.
    """
    key_type = KeyType.from_extension(file.suffix[1:].lower())
    if key_type is None:
        return None
    return FlipperFilePath(key_type.flipper_dir, f"{storable_name(file.stem)}.{key_type.extension}")


def _order(name: str) -> tuple[str, str]:
    """Letter case counts only between names that are the same without it, so the order is always the same."""
    return name.casefold(), name


def find_key_files(paths: Iterable[Path], *, stop: threading.Event | None = None) -> list[Path]:
    """The files among ``paths`` as given, and the key files in the folders among them, in order.

    Hidden files and folders (``.git``, the ``._name`` files of macOS) are left out, links to
    folders are not followed.
    """
    found: dict[Path, None] = {}  # a file dropped together with its folder counts once
    for path in paths:
        if not path.is_dir():
            found[path] = None
            continue
        for folder, folders, names in os.walk(path):
            if stop is not None and stop.is_set():
                return list(found)
            folders[:] = sorted((name for name in folders if not name.startswith(".")), key=_order)
            for name in sorted(names, key=_order):
                if not name.startswith(".") and archive_path(Path(name)) is not None:
                    found[Path(folder, name)] = None
    return list(found)


def _os_text(exc: OSError) -> str:
    return exc.strerror or str(exc)


def inspect_files(
    store: ArchiveStore,
    files: list[Path],
    *,
    stop: threading.Event | None = None,
    progress: Progress = _no_progress,
) -> list[ImportItem]:
    """Describe ``files`` for an import into ``store``; nothing is written.

    A file with the content of a key in the archive, or of an earlier file of the list, is a
    :attr:`FileState.DUPLICATE`. The others get free names, also among each other.
    """
    known: dict[str, str] = {}  # content hash -> what has it
    taken: set[tuple[str, str]] = set()
    for key_type in KeyType:
        for item in store.hashes(key_type):  # also the dump of an NFC card: that is what an export holds
            known[item.hash] = f"Already in the archive as {item.path.stem}"
            taken.add((item.path.folder, item.path.stem.casefold()))
    result: list[ImportItem] = []
    for number, file in enumerate(files):
        if stop is not None and stop.is_set():
            break
        progress(number, len(files))
        result.append(_inspect(file, known, taken))
    return result


def _inspect(file: Path, known: dict[str, str], taken: set[tuple[str, str]]) -> ImportItem:
    path = archive_path(file)
    if path is None:
        return ImportItem(file, None, "", FileState.INVALID, "Not a Flipper key file")
    try:
        content = file.read_bytes()
    except OSError as exc:
        return ImportItem(file, None, "", FileState.INVALID, f"Can't read the file. {_os_text(exc)}")
    if not parse_fff(content):
        return ImportItem(file, None, "", FileState.INVALID, "Not a Flipper key file")
    protocol = parse_key(path, content).protocol or ""
    digest = hashlib.md5(content, usedforsecurity=False).hexdigest()  # as the archive's own hashes
    if digest in known:
        return ImportItem(file, path, protocol, FileState.DUPLICATE, known[digest])
    known[digest] = f"The same as {file.name}"
    target, number = path, 1
    while (target.folder, target.stem.casefold()) in taken:
        target = path.with_stem(f"{path.stem}_{number}")
        number += 1
    taken.add((target.folder, target.stem.casefold()))
    detail = "" if target.stem == file.stem else f"Saved as {target.stem}"
    return ImportItem(file, target, protocol, FileState.NEW, detail)


def import_items(
    store: ArchiveStore,
    items: list[ImportItem],
    *,
    stop: threading.Event | None = None,
    progress: Progress = _no_progress,
) -> ImportResult:
    """Save ``items`` to the archive. One that fails does not end the import; ``stop`` keeps what is saved."""
    result = ImportResult()
    for number, item in enumerate(items):
        if stop is not None and stop.is_set():
            break
        progress(number, len(items))
        if item.path is None:
            continue
        try:
            result.keys.append(store.receive_key(item.path, item.file.read_bytes()))
        except ArchiveError as exc:
            result.failed.append((item.file.name, str(exc)))
        except OSError as exc:
            logger.warning("cannot import %s: %s", item.file, exc)
            result.failed.append((item.file.name, _os_text(exc)))
    return result


def shared_content(store: ArchiveStore, key: ArchiveKey) -> bytes:
    """The one file that stands for ``key`` elsewhere: its content, or the edited dump of an NFC card."""
    shadow = next((p for p in key.extra_files if p.file_type is FileType.SHADOW_NFC), None)
    return content_for_share(
        key.key_type,
        store.read(key.path, deleted=key.deleted),
        store.read(shadow, deleted=key.deleted) if shadow is not None else None,
    )


def existing_files(keys: list[ArchiveKey], folder: Path) -> list[str]:
    """Names of the files in ``folder`` an export of ``keys`` would replace."""
    return [key.path.name for key in keys if (folder / key.path.name).exists()]


def export_keys(store: ArchiveStore, keys: list[ArchiveKey], folder: Path) -> ExportResult:
    """Write ``keys`` as files into ``folder``. One that fails does not end the export."""
    result = ExportResult()
    for key in keys:
        try:
            (folder / key.path.name).write_bytes(shared_content(store, key))
            result.count += 1
        except ArchiveError as exc:
            result.failed.append((key.path.name, str(exc)))
        except OSError as exc:
            logger.warning("cannot export %s: %s", key.path.name, exc)
            result.failed.append((key.path.name, _os_text(exc)))
    return result
