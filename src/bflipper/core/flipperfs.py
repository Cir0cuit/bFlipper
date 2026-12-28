"""Writes and renames on the Flipper that never lose a file.

``storage_write`` opens the target with ``FSOM_CREATE_ALWAYS`` on its first part, so a cancel
or a dropped link mid-upload leaves it truncated (the device layer even deletes it after a
cancel, critic C6). :func:`replace_file` uploads to a temporary file next to the target and
renames it over the target in one request that cannot be cancelled, like the firmware does for
``favorites.txt`` (``favorites.tmp``, then rename).

A rename needs care as well. Official firmware and Unleashed copy the file and delete the source
(``storage_common_rename`` in ``storage_external_api.c``), and a copy that does not fit on the
card is cut short without an error (FatFs ``f_write`` reports success with fewer bytes). Without
a look at the free space first, both copies of the content are lost. A Flipper that loses power
in the middle of that copy can still leave a cut-off target, next to the whole temporary file.
Momentum and RogueMaster really rename: they move the directory entry
(``storage_process_common_rename``).
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING

from bflipper.flipper.device import MAX_PATH_LENGTH
from bflipper.flipper.errors import FlipperCancelled, FlipperError, FlipperStillCopying, FlipperTimeout, RpcError
from bflipper.flipper.forks import is_momentum, is_roguemaster
from bflipper.flipper.proto import flipper_pb2

if TYPE_CHECKING:
    from bflipper.flipper.device import FlipperDevice

__all__ = [
    "RENAME_OVERWRITES",
    "CutShort",
    "NotEnoughSpace",
    "check_rename_space",
    "check_space",
    "fork_renames_in_place",
    "format_size",
    "free_space",
    "internal_on_sd",
    "not_cancellable",
    "rename_over",
    "rename_path",
    "renames_in_place",
    "replace_file",
    "storage_root",
    "temp_path",
    "wait_until_copied",
    "write_new_file",
]

logger = logging.getLogger(__name__)

#: Protobuf version from which a rename replaces an existing file (``FapManifestAtomicMover.kt``).
RENAME_OVERWRITES = (0, 17)
#: On Momentum and RogueMaster a rename moves the directory entry. This is the protobuf version of
#: their oldest release that was checked (mntm-012); every other firmware counts as one that copies.
_IN_PLACE_SINCE = (0, 25)
#: Space a file takes beyond its size at most: the rest of its last cluster on the card.
_CLUSTER = 32 * 1024
_MAX_NAME = 254
_UNITS = ("B", "KB", "MB", "GB", "TB")


def format_size(size: int) -> str:
    """``"512 B"``, ``"1.5 KB"``, ``"12.3 MB"`` (1 KB = 1024 bytes)."""
    value = float(max(size, 0))
    for unit in _UNITS:
        if value < 1024 or unit == _UNITS[-1]:
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


class NotEnoughSpace(FlipperError):
    """The files do not fit on the Flipper; nothing was changed.

    Attributes:
        needed: free bytes the operation needs.
        free: free bytes there are.
    """

    def __init__(self, needed: int, free: int, root: str = "/ext") -> None:
        where = "in the internal storage" if root == "/int" else "on the SD card"
        super().__init__(f"Not enough space {where}: {format_size(needed)} needed, {format_size(free)} free.")
        self.needed = needed
        self.free = free


class CutShort(FlipperError):
    """The Flipper reported success, but the file it stored is not complete."""

    def __init__(self, path: str) -> None:
        name = path.rsplit("/", 1)[-1]
        super().__init__(f"The Flipper stored only a part of {name}. Check the free space on the SD card.")


# ---------------------------------------------------------------------- space


def storage_root(path: str) -> str:
    """``"/int"`` for a path in the internal storage, else ``"/ext"``."""
    return "/int" if path == "/int" or path.startswith("/int/") else "/ext"


def internal_on_sd(storage: Mapping[str, Mapping[str, int] | None]) -> bool:
    """``True`` when ``/int`` answers with the SD card's numbers, because it is a folder on the card.

    Every current firmware keeps ``/int`` in ``/ext/.int`` (``storage_process_alias`` in
    ``storage_processing.c``). ``storage`` is ``DeviceInfo.storage``.
    """
    internal, card = storage.get("/int"), storage.get("/ext")
    return bool(internal and card and (internal["total"], internal["free"]) == (card["total"], card["free"]))


def free_space(device: FlipperDevice, path: str = "/ext") -> int | None:
    """Free bytes in the storage ``path`` is in, or ``None`` when the Flipper does not tell."""
    try:
        return device.storage_info(storage_root(path))["free"]
    except RpcError as exc:
        logger.info("no free space for %s: %s", path, exc)
        return None


def check_space(device: FlipperDevice, needed: int, root: str = "/ext") -> None:
    """Refuse an upload that does not fit, before anything is sent.

    Args:
        needed: bytes the upload adds. Take off the size of files it replaces.
        root: ``"/ext"`` or ``"/int"``, or any path in it.

    Raises:
        NotEnoughSpace: fewer than ``needed`` bytes are free. A Flipper that does not tell its
            free space passes.
    """
    free = free_space(device, root)
    if free is not None and free < needed:
        raise NotEnoughSpace(needed, free, storage_root(root))


def fork_renames_in_place(fork: str, api: tuple[int, int]) -> bool:
    """``True`` for a firmware whose rename does not copy (``DeviceInfo.fork`` and ``api``)."""
    return (is_momentum(fork) or is_roguemaster(fork)) and api >= _IN_PLACE_SINCE


def renames_in_place(device: FlipperDevice) -> bool:
    """``True`` when this firmware's rename needs no free space, because it does not copy."""
    return fork_renames_in_place(device.firmware_fork(), device.protobuf_version())


def wait_until_copied(device: FlipperDevice, timeout: float = 3600.0) -> None:
    """Wait after :class:`FlipperStillCopying` until the Flipper answers again: it then has ended the copy.

    Raises:
        FlipperStillCopying: it did not within ``timeout`` seconds.
        FlipperCancelled: the job was cancelled (noticed between two requests).
    """
    end = time.monotonic() + timeout
    while True:
        device.check_cancelled()
        try:
            device.storage_info("/ext")
        except FlipperTimeout as exc:
            if time.monotonic() >= end:
                raise FlipperStillCopying("The Flipper is still copying. Leave it on until it is done.") from exc
        except RpcError:
            return  # it answered, whatever it said
        else:
            return


def check_rename_space(device: FlipperDevice, size: int, target: str, *, pending: int = 0) -> None:
    """Refuse to rename a file of ``size`` bytes to ``target`` where the Flipper would cut it short.

    An existing ``target`` counts as free: the firmware deletes it before it copies. ``pending``
    are bytes that will be written before the rename.

    Raises:
        NotEnoughSpace: the copy does not fit.
    """
    free = free_space(device, target)
    if free is None or free >= pending + size or renames_in_place(device):
        return
    needed = pending + size - _file_size(device, target)
    if free < needed:
        raise NotEnoughSpace(needed, free, storage_root(target))


def _file_size(device: FlipperDevice, path: str) -> int:
    stat = device.storage_stat(path)
    return int(stat["size"]) if stat is not None and stat["type"] == "file" else 0


def _tree_space(device: FlipperDevice, folder: str) -> int:
    """Bytes a copy of ``folder`` takes at most, with everything in it."""
    space = _CLUSTER
    for entry in device.storage_list(folder):
        child = f"{folder}/{entry['name']}"
        space += _tree_space(device, child) if entry["type"] == "dir" else int(entry["size"]) + _CLUSTER
    return space


# ---------------------------------------------------------------------- writes and renames


@contextlib.contextmanager
def not_cancellable(device: FlipperDevice) -> Iterator[None]:
    """Hide the job's cancel flag from the transport for a few requests that must all run."""
    transport = device.transport
    previous = transport.cancel_event
    transport.cancel_event = threading.Event()
    try:
        yield
    finally:
        transport.cancel_event = previous


def temp_path(path: str) -> str:
    """The temporary file :func:`replace_file` uploads to: ``/ext/nfc/.Card.nfc.tmp``.

    The leading dot hides it in the Flipper's browser and keeps sync from treating a leftover
    as a key. A name that would get too long is shortened.
    """
    folder, _, name = path.rpartition("/")
    room = min(_MAX_NAME, MAX_PATH_LENGTH - len(folder) - 1) - len("..tmp")
    if room < 1:
        return f"{storage_root(path)}/.bflipper.tmp"
    return f"{folder}/.{name[:room]}.tmp"


def write_new_file(
    device: FlipperDevice, path: str, data: bytes, *, progress: Callable[[int, int], None] | None = None
) -> None:
    """Write a file that is not there yet. A card that gets full leaves no part of it behind.

    Raises:
        NotEnoughSpace: the card was full.
    """
    try:
        device.storage_write(path, data, progress=progress)
    except RpcError as exc:
        # "Internal error" is how the firmware reports that fewer bytes were written than sent.
        if exc.status != flipper_pb2.ERROR_STORAGE_INTERNAL:
            raise
        with not_cancellable(device):
            _delete_quietly(device, path)
            free = free_space(device, path)
        if free is not None and free < len(data):
            raise NotEnoughSpace(len(data), free, storage_root(path)) from exc
        raise


def _is_complete(device: FlipperDevice, path: str, size: int, md5: str) -> bool:
    """``path`` is a file of ``size`` bytes, or has the content ``md5`` where that is given."""
    if not md5:
        return _file_size(device, path) == size
    try:
        return device.storage_md5(path) == md5
    except RpcError as exc:
        if exc.status != flipper_pb2.ERROR_STORAGE_NOT_EXIST:
            raise
        return False


def rename_over(device: FlipperDevice, source: str, target: str, size: int, *, md5: str = "") -> None:
    """Rename the file ``source`` (``size`` bytes, just written) to ``target``, replacing it, and look at the result.

    Check the space first with :func:`check_rename_space`. With ``md5`` (hex) the content is
    compared and not only the size: one request either way, but the Flipper reads the file for it.

    Raises:
        CutShort: ``target`` is not complete. ``source`` is gone.
        FlipperStillCopying: no answer yet; the text names ``target`` and not the temporary file.
    """
    try:
        device.storage_rename(source, target, overwrite=True, size=size)
    except FlipperStillCopying as exc:
        name = target.rsplit("/", 1)[-1]
        raise FlipperStillCopying(
            f"The Flipper is still writing {name}. Leave it on until it is done, then look again."
        ) from exc
    if not _is_complete(device, target, size, md5):
        raise CutShort(target)


def rename_path(device: FlipperDevice, old: str, new: str) -> None:
    """Rename or move a file or folder. An existing ``new`` is never replaced.

    Official firmware and Momentum answer OK to a new letter case of a file's name and do nothing
    (``storage_common_equivalent_path()``), so such a file goes through another name.

    Raises:
        NotEnoughSpace: this firmware copies, and the copy does not fit. Nothing was changed.
        CutShort: the Flipper did not store all of the file.
    """
    stat = device.storage_stat(old)
    size = int(stat["size"]) if stat is not None and stat["type"] == "file" else None
    if stat is not None:
        _check_copy(device, old, new, size)
    device.storage_rename(old, new, size=size)
    if size is not None and old.casefold() == new.casefold() and not _is_listed(device, new):
        _change_case(device, old, new, size)
    if size is not None and _file_size(device, new) != size:
        raise CutShort(new)


def _is_listed(device: FlipperDevice, path: str) -> bool:
    """``True`` if the card has the name of ``path`` in exactly this spelling."""
    folder, _, name = path.rpartition("/")
    return any(entry["name"] == name for entry in device.storage_list(folder))


def _change_case(device: FlipperDevice, old: str, new: str, size: int) -> None:
    """Rename the file ``old`` to another name and then to ``new``, which differs in letter case only.

    The name in between can be seen on the Flipper, in case the link is lost there.
    """
    folder, _, name = new.rpartition("/")
    room = min(_MAX_NAME, MAX_PATH_LENGTH - len(folder) - 1) - len(".renamed0")
    names = (f"{folder}/{name[:room]}.renamed{number}" for number in range(10))
    between = next((path for path in names if device.storage_stat(path) is None), "")
    if not between:
        raise RpcError(flipper_pb2.ERROR_STORAGE_EXIST, f"no free name to rename {old}")

    def rename(source: str, target: str) -> None:
        try:
            device.storage_rename(source, target, size=size)
        except FlipperStillCopying:
            wait_until_copied(device)

    with not_cancellable(device):
        rename(old, between)
        if _file_size(device, between) != size:
            raise CutShort(between)
        try:
            rename(between, new)
        except RpcError:
            rename(between, old)
            raise


def _check_copy(device: FlipperDevice, old: str, new: str, size: int | None) -> None:
    """:func:`check_rename_space` for :func:`rename_path`; ``size`` is ``None`` for a folder."""
    root = storage_root(new)
    try:
        info = device.storage_info(root)
    except RpcError as exc:
        logger.info("no free space for %s: %s", new, exc)
        return
    free = info["free"]
    # No folder is larger than everything on the card, so a card that is half empty needs no counting.
    enough = size if size is not None else info["total"] - free
    if (free >= enough and (size is not None or storage_root(old) == root)) or renames_in_place(device):
        return
    needed = size if size is not None else _tree_space(device, old)
    if free < needed:
        raise NotEnoughSpace(needed, free, root)


def replace_file(
    device: FlipperDevice,
    path: str,
    data: bytes,
    *,
    progress: Callable[[int, int], None] | None = None,
    api: tuple[int, int] | None = None,
    verify: bool = False,
) -> None:
    """Write ``data`` to ``path`` so that a cancel or a lost link leaves the old or the new file, never a part.

    The upload to :func:`temp_path` can be cancelled or cut off; ``path`` is untouched then. The
    rename that swaps it in cannot be cancelled. ``api`` is the protobuf version if already known
    (below 0.17 the old file is deleted before the rename). The size of the result is always
    checked; ``verify`` checks its MD5 instead, so the caller need not do that afterwards.

    Raises:
        NotEnoughSpace: the new file does not fit next to the old one, or (where a rename copies)
            not twice. ``path`` is untouched.
        CutShort: the Flipper stored a part only, twice. The old file is gone, and ``path`` is
            incomplete or missing.
    """
    size = len(data)
    md5 = hashlib.md5(data, usedforsecurity=False).hexdigest() if verify else ""
    free = free_space(device, path)
    if free is not None and free < size:
        raise NotEnoughSpace(size, free, storage_root(path))
    tight = free is not None and free < 2 * (size + _CLUSTER)
    if tight:
        check_rename_space(device, size, path, pending=size)
    tmp = temp_path(path)
    write_new_file(device, tmp, data, progress=progress)
    try:
        device.check_cancelled()  # over USB a cancel does not stop a file that is on its way
    except FlipperCancelled:
        with not_cancellable(device):
            _delete_quietly(device, tmp)
        raise
    with not_cancellable(device):
        try:
            if tight:  # again with the exact numbers: the card stores whole clusters
                check_rename_space(device, size, path)
            if (api or device.protobuf_version()) < RENAME_OVERWRITES:
                _delete_existing(device, path)
            rename_over(device, tmp, path, size, md5=md5)
        except NotEnoughSpace:
            _delete_quietly(device, tmp)
            raise
        except CutShort:
            logger.warning("%s was cut short by the rename; writing it again", path)
            try:
                write_new_file(device, path, data)  # the temporary file is gone, so there is room
            except NotEnoughSpace as exc:
                raise CutShort(path) from exc
            if md5 and not _is_complete(device, path, size, md5):
                raise
        except RpcError as exc:
            if exc.status in (flipper_pb2.ERROR_STORAGE_EXIST, flipper_pb2.ERROR_STORAGE_ALREADY_OPEN):
                # The firmware could not delete the old file: an app has it open. It is still whole.
                _delete_quietly(device, tmp)
                raise RpcError(flipper_pb2.ERROR_STORAGE_ALREADY_OPEN, str(exc)) from exc
            raise


def _delete_existing(device: FlipperDevice, path: str) -> None:
    try:
        device.storage_delete(path)
    except RpcError as exc:
        if exc.status != flipper_pb2.ERROR_STORAGE_NOT_EXIST:
            raise


def _delete_quietly(device: FlipperDevice, path: str) -> None:
    """Remove a leftover; a failure is only logged."""
    try:
        device.storage_delete(path)
    except FlipperError as exc:
        logger.warning("could not delete %s: %s", path, exc)
