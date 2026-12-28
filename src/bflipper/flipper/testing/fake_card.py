"""The SD card of a :class:`FakeFlipper` that runs a firmware profile.

:class:`FakeCard` is the ``fs`` dict of the fake (path -> content, ``None`` = folder) with the
rules of the firmware's storage service and of its FatFs (``applications/services/storage``,
``lib/fatfs/ff.c``):

* ``/int`` is the folder ``/ext/.int`` (storage_processing.c: ``storage_process_alias``) and
  ``/any`` is ``/ext``. The keys of the dict are always the ``/ext`` paths.
* Names are found whatever their letter case and keep the spelling they were created with.
* ``f_readdir`` returns the entries in the order of the folder's table. A new entry goes into the
  first gap that is large enough (``dir_alloc``), so the order is the order of creation until
  something is deleted.
* There is one timestamp for the whole card (storage_glue.c). Every open for writing, every mkdir
  and every remove, also one that fails, sets it to the clock, and so does every mount
  (:meth:`FakeCard.mount`: a restart, a card that is put in). The clock counts whole seconds: two
  changes in the same second leave the same timestamp.
* A write that does not fit is cut short and reported as a success with fewer bytes (``f_write``).
* A file that an app has open (:attr:`FakeCard.open_in_app`) can be neither opened again, also not
  for reading, nor removed (storage_processing.c: ``storage_path_already_open``).

The space is counted in bytes, not in clusters, and folders take none.

A test reads and changes the dict as before: ``fake.fs["/ext/nfc/Card.nfc"] = b"..."`` is a change
made on the Flipper, so it moves the timestamp too. Such a change is always seen: each one moves the
timestamp by a second at least, also when a test makes many of them in one second.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Final

from bflipper.flipper.proto import flipper_pb2

__all__ = ["CARD_SIZE", "FakeCard"]

#: Size of the card unless a test sets one.
CARD_SIZE: Final = 8 * 1024 * 1024 * 1024
_INT_DIR: Final = "/ext/.int"
_FORBIDDEN: Final = frozenset('"*:<>?|\x7f')  # ff.c: create_name()
_MISSING: Final = object()

OK: Final = int(flipper_pb2.OK)
NOT_READY: Final = int(flipper_pb2.ERROR_STORAGE_NOT_READY)
EXIST: Final = int(flipper_pb2.ERROR_STORAGE_EXIST)
NOT_EXIST: Final = int(flipper_pb2.ERROR_STORAGE_NOT_EXIST)
DENIED: Final = int(flipper_pb2.ERROR_STORAGE_DENIED)
INVALID_NAME: Final = int(flipper_pb2.ERROR_STORAGE_INVALID_NAME)
INTERNAL: Final = int(flipper_pb2.ERROR_STORAGE_INTERNAL)
ALREADY_OPEN: Final = int(flipper_pb2.ERROR_STORAGE_ALREADY_OPEN)


def _table_entries(name: str) -> int:
    """How many 32-byte entries of the folder's table a name takes (ff.c: create_name, dir_register)."""
    body, dot, ext = name.rpartition(".")
    if not dot:
        body, ext = name, ""
    fits = (
        0 < len(body) <= 8
        and len(ext) <= 3
        and not set(name) & set(" +,;=[]")
        and "." not in body
        and name.isascii()
        and body in (body.lower(), body.upper())
        and ext in (ext.lower(), ext.upper())
    )
    return 1 if fits else 1 + (len(name) + 12) // 13


class FakeCard(dict[str, "bytes | None"]):
    """A FAT volume; see the module docstring.

    Args:
        clock: The Flipper's clock in seconds (the timestamps are in its local time).

    Attributes:
        present: ``False``: no card in the slot. The dict keeps its content.
        size: Capacity in bytes, or ``None`` for :data:`CARD_SIZE` without a limit on writes.
        timestamp: The card's one timestamp.
        open_in_app: Paths of files that an app on the Flipper has open.
    """

    def __init__(self, clock: Callable[[], int]) -> None:
        super().__init__()
        self.present = True
        self.size: int | None = None
        self.timestamp = 0
        self.open_in_app: set[str] = set()
        self._clock = clock
        self._keys: dict[str, str] = {}  # folded path -> key
        self._mtimes: dict[str, int] = {}  # folded path -> seconds
        self._tables: dict[str, list[str | None]] = {}  # folded folder -> folded child per entry

    def touch(self) -> None:
        """``storage_data_timestamp()``: the firmware is about to change something."""
        self.timestamp = self._clock()

    def mount(self) -> None:
        """``sd_mount_card()``: the Flipper starts with a card, or one is put in."""
        self.touch()

    def _changed_by_test(self) -> None:
        self.timestamp = max(self._clock(), self.timestamp + 1)

    # ------------------------------------------------------------------ paths

    @staticmethod
    def _expand(path: str) -> str:
        if path.startswith("/int"):
            return _INT_DIR + path[4:]
        if path == "/any" or path.startswith("/any/"):
            return "/ext" + path[4:]
        return path

    def _key(self, path: object) -> str:
        """The key that stands for ``path``, whether or not there is such an entry."""
        if not isinstance(path, str):
            raise TypeError(f"a path must be a string, not {path!r}")
        path = self._expand(path)
        key = self._keys.get(path.casefold())
        if key is not None:
            return key
        parent, slash, name = path.rpartition("/")
        return f"{self._key(parent)}/{name}" if slash and parent else path  # the folder's own spelling

    def resolve(self, path: str) -> tuple[int, str]:
        """``(status, key)`` of a path as the firmware reads it.

        The status is NOT_READY without a card and INVALID_NAME for a path outside the storages
        or with a name FAT does not know. Trailing dots and spaces of a name are dropped.
        """
        if not (path.startswith("/int") or path.startswith(("/ext/", "/any/")) or path in ("/ext", "/any")):
            return INVALID_NAME, path
        if not self.present:
            return NOT_READY, path
        if path.startswith("/int") and _INT_DIR not in self:
            self.touch()
            self.store(_INT_DIR, None)  # storage_process_alias() creates it on first use
        rest = self._expand(path)[len("/ext") :].replace("\\", "/")
        while "//" in rest:
            rest = rest.replace("//", "/")
        if rest in ("", "/"):
            return OK, "/ext"
        parts = []
        for part in rest[1:].split("/"):
            name = part.rstrip(" .")
            if not name or len(part) > 255 or set(name) & _FORBIDDEN or any(ord(c) < 0x20 for c in name):
                return INVALID_NAME, path
            parts.append(name)
        return OK, self._key("/ext/" + "/".join(parts))

    def _is_open(self, key: str) -> bool:
        """``storage_path_already_open()``."""
        return key.casefold() in {self._key(path).casefold() for path in self.open_in_app}

    @staticmethod
    def _parent(key: str) -> str:
        return key.rsplit("/", 1)[0]

    # ------------------------------------------------------------------ dict

    def __contains__(self, path: object) -> bool:
        return isinstance(path, str) and super().__contains__(self._key(path))

    def __getitem__(self, path: str) -> bytes | None:
        return super().__getitem__(self._key(path))

    def get(self, path: str, default: Any = None) -> Any:
        return super().get(self._key(path), default)

    def __setitem__(self, path: str, content: bytes | None) -> None:
        self.store(path, content)
        self._changed_by_test()

    def __delitem__(self, path: str) -> None:
        self.discard(path)
        self._changed_by_test()

    def store(self, path: str, content: bytes | None) -> None:
        """Set an entry without moving the timestamp."""
        key = self._key(path)
        folded = key.casefold()
        if folded not in self._keys:
            self._keys[folded] = key
            if key != "/ext":
                self._add_entry(folded, key.rsplit("/", 1)[1])
        super().__setitem__(key, content)
        if content is not None or folded not in self._mtimes:
            self._mtimes[folded] = self._clock() & ~1  # get_fattime() counts in steps of 2 s

    def discard(self, path: str) -> None:
        """Remove an entry without moving the timestamp."""
        key = self._key(path)
        super().__delitem__(key)
        folded = key.casefold()
        del self._keys[folded], self._mtimes[folded]
        self._tables.pop(folded, None)
        table = self._tables.get(self._parent(folded), [])
        table[:] = [None if child == folded else child for child in table]

    def mtime(self, path: str) -> int:
        """When a file was written or a folder was made, in seconds of the Flipper's clock."""
        return self._mtimes[self._key(path).casefold()]

    def pop(self, path: str, default: Any = _MISSING) -> Any:
        if path not in self:
            if default is _MISSING:
                raise KeyError(path)
            return default
        content = self[path]
        del self[path]
        return content

    def setdefault(self, path: str, default: Any = None) -> Any:
        if path not in self:
            self[path] = default
        return self[path]

    def update(self, *args: Any, **kwargs: Any) -> None:
        for path, content in dict(*args, **kwargs).items():
            self[path] = content

    def clear(self) -> None:
        super().clear()
        self._keys.clear()
        self._mtimes.clear()
        self._tables.clear()

    def _add_entry(self, folded: str, name: str) -> None:
        table = self._tables.setdefault(self._parent(folded), [])
        need = _table_entries(name)
        free = 0
        for index, child in enumerate(table):
            free = free + 1 if child is None else 0
            if free == need:
                table[index - need + 1 : index + 1] = [folded] * need
                return
        del table[len(table) - free :]
        table += [folded] * need

    # ------------------------------------------------------------------ space

    @property
    def total_space(self) -> int:
        """Capacity in bytes."""
        return CARD_SIZE if self.size is None else self.size

    @property
    def free_space(self) -> int:
        """Bytes not taken by files."""
        return max(0, self.total_space - sum(len(content) for content in self.values() if content))

    # ------------------------------------------------------------------ operations (ff.c)

    def children(self, key: str) -> list[str]:
        """Keys of a folder's entries in the order of ``f_readdir``."""
        seen = dict.fromkeys(child for child in self._tables.get(key.casefold(), []) if child is not None)
        return [self._keys[child] for child in seen]

    def _check_parent(self, key: str) -> int:
        parent = self._parent(key)
        return OK if parent in self and self[parent] is None else NOT_EXIST  # FR_NO_PATH

    def open_read(self, path: str) -> tuple[int, str]:
        """``f_open`` for reading: a folder counts as "no such file"."""
        status, key = self.resolve(path)
        if status == OK and self._is_open(key):
            status = ALREADY_OPEN
        elif status == OK and key == "/ext":
            status = INVALID_NAME
        elif status == OK and self.get(key) is None:
            status = NOT_EXIST
        return status, key

    def open_write(self, path: str, *, keep: bool = False, new: bool = False) -> tuple[int, str]:
        """``f_open`` for writing. ``keep``: append to an existing file. ``new``: it must not exist."""
        status, key = self.resolve(path)
        if status != OK:
            return status, key
        if self._is_open(key):
            return ALREADY_OPEN, key
        self.touch()
        if key == "/ext":
            return INVALID_NAME, key
        if key in self:
            if self[key] is None:
                return DENIED, key
            if new:
                return EXIST, key
        else:
            status = self._check_parent(key)
            if status != OK:
                return status, key
        if not keep or key not in self:
            self.store(key, b"")
        return OK, key

    def append(self, key: str, data: bytes) -> int:
        """``f_write`` at the end of an open file. Returns how many bytes fit."""
        fits = len(data) if self.size is None else min(len(data), self.free_space)
        self.store(key, (self.get(key) or b"") + data[:fits])
        return fits

    def mkdir(self, path: str) -> int:
        """``f_mkdir``."""
        status, key = self.resolve(path)
        if status != OK:
            return status
        self.touch()
        if key in self:
            return EXIST
        status = self._check_parent(key)
        if status == OK:
            self.store(key, None)
        return status

    def remove(self, path: str) -> int:
        """``f_unlink``: DENIED for a folder with something in it."""
        status, key = self.resolve(path)
        if status != OK:
            return status
        if self._is_open(key):
            return ALREADY_OPEN
        self.touch()
        if key == "/ext":
            return INVALID_NAME
        if key not in self:
            return NOT_EXIST
        if self[key] is None and self.children(key):
            return DENIED
        self.discard(key)
        return OK

    def remove_tree(self, key: str) -> None:
        """``storage_simply_remove_recursive``."""
        for child in self.children(key):
            self.remove_tree(child)
        self.discard(key)

    def stat(self, path: str) -> tuple[int, str]:
        """``f_stat``: the root of the card has no entry of its own."""
        status, key = self.resolve(path)
        if status == OK and key == "/ext":
            status = INVALID_NAME
        elif status == OK and key not in self:
            status = NOT_EXIST
        return status, key

    def read_dir(self, path: str) -> tuple[int, list[str]]:
        """``f_opendir`` and ``f_readdir``: the keys in a folder."""
        status, key = self.resolve(path)
        if status != OK:
            return status, []
        if key not in self or self[key] is not None:
            return NOT_EXIST, []
        return OK, self.children(key)

    def move_entry(self, old: str, new: str) -> int:
        """``f_rename``: the entry moves, with everything below it."""
        status, target = self.resolve(new)
        if status != OK:
            return status
        self.touch()
        if target in self and target != old:
            return EXIST
        status = self._check_parent(target)
        if status != OK:
            return status
        moved = [(key[len(old) :], self[key], self.mtime(key)) for key in self._walk(old)]
        for below, _, _ in reversed(moved):
            self.discard(old + below)
        for below, content, mtime in moved:
            self.store(target + below, content)
            self._mtimes[(target + below).casefold()] = mtime
        return OK

    def copy_tree(self, old: str, new: str) -> int:
        """``storage_common_copy``: a file that does not fit is cut short without an error."""
        content = self[old]
        if content is not None:
            status, target = self.open_write(new, new=True)
            if status == OK:
                self.append(target, content)
            return status
        status = self.mkdir(new)
        for child in self.children(old):
            if status != OK:
                break
            status = self.copy_tree(child, new + child[len(old) :])
        return status

    def _walk(self, key: str) -> list[str]:
        """``key`` and everything below it, a folder before its content."""
        return [key, *(below for child in self.children(key) for below in self._walk(child))]
