"""Whole-file writes on the Flipper that never leave a half-written file in place.

``storage_write`` opens the target with ``FSOM_CREATE_ALWAYS`` on its first part, so a cancel
or a dropped link mid-upload leaves it truncated (the device layer even deletes it after a
cancel, critic C6). :func:`replace_file` uploads to a temporary file next to the target and
renames it over the target in one request that cannot be cancelled, like the firmware does for
``favorites.txt`` (``favorites.tmp``, then rename).
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from bflipper.flipper.errors import RpcError
from bflipper.flipper.proto import flipper_pb2

if TYPE_CHECKING:
    from bflipper.flipper.device import FlipperDevice

__all__ = ["RENAME_OVERWRITES", "not_cancellable", "replace_file", "temp_path"]

#: Protobuf version from which a rename replaces an existing file (``FapManifestAtomicMover.kt``).
RENAME_OVERWRITES = (0, 17)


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
    as a key.
    """
    folder, _, name = path.rpartition("/")
    return f"{folder}/.{name}.tmp"


def replace_file(
    device: FlipperDevice,
    path: str,
    data: bytes,
    *,
    progress: Callable[[int, int], None] | None = None,
    api: tuple[int, int] | None = None,
) -> None:
    """Write ``data`` to ``path`` so that ``path`` is either the old or the new file, never a part.

    The upload to :func:`temp_path` can be cancelled or cut off; ``path`` is untouched then. The
    rename that swaps it in cannot be cancelled. ``api`` is the protobuf version if already known
    (below 0.17 the old file is deleted before the rename).
    """
    tmp = temp_path(path)
    device.storage_write(tmp, data, progress=progress)
    with not_cancellable(device):
        if (api or device.protobuf_version()) < RENAME_OVERWRITES:
            try:
                device.storage_delete(path)
            except RpcError as exc:
                if exc.status != flipper_pb2.ERROR_STORAGE_NOT_EXIST:
                    raise
        device.storage_rename(tmp, path, overwrite=True)
