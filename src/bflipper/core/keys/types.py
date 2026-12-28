"""Key types, file types and key paths of the Flipper archive.

Ported from the Android app (MIT): ``components/bridge/dao/api/.../model/FlipperKeyType.kt``,
``FlipperFileType.kt`` and ``FlipperFilePath.kt``, plus the name rules of
``components/bridge/connection/feature/storage/api/.../utils/FlipperSymbolFilter.kt`` and
``components/keyedit/impl/.../viewmodel/LengthFilter.kt``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, IntEnum

__all__ = [
    "MAX_KEY_NAME_LENGTH",
    "MAX_NOTE_LENGTH",
    "SHADOW_EXTENSION",
    "UI_INFRARED_EXTENSION",
    "FileType",
    "FlipperFilePath",
    "KeyType",
    "filter_key_name",
    "filter_note",
    "is_valid_key_name",
]

SHADOW_EXTENSION = "shd"
UI_INFRARED_EXTENSION = "irui"
#: Longest key name the key editor accepts (``LengthFilter.kt``).
MAX_KEY_NAME_LENGTH = 21
#: Longest note the key editor accepts.
MAX_NOTE_LENGTH = 1024
_NAME_SYMBOLS = frozenset("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz!#$%&'()-@^_`{}~ ")
_EXT_ROOT = "/ext/"


class KeyType(Enum):
    """The five key types. Declaration order is the order sync walks the folders in."""

    SUB_GHZ = ("Sub-GHz", "sub", "subghz", "Sub-GHz")
    RFID = ("RFID 125", "rfid", "lfrfid", "125 kHz RFID")
    NFC = ("NFC", "nfc", "nfc", "NFC")
    INFRARED = ("Infrared", "ir", "infrared", "Infrared")
    I_BUTTON = ("iButton", "ibtn", "ibutton", "iButton")

    def __init__(self, title: str, extension: str, flipper_dir: str, app_name: str) -> None:
        self.title = title
        self.extension = extension
        self.flipper_dir = flipper_dir
        #: Name passed to ``app_start`` to emulate a key of this type.
        self.app_name = app_name

    @property
    def folder_on_flipper(self) -> str:
        """``/ext/<flipper_dir>``."""
        return _EXT_ROOT + self.flipper_dir

    @classmethod
    def from_extension(cls, extension: str) -> KeyType | None:
        """The key type of a file extension (``"nfc"``, in any letter case as on the Flipper), or ``None``."""
        wanted = extension.lower()
        for key_type in cls:
            if key_type.extension == wanted:
                return key_type
        return None

    @classmethod
    def from_folder(cls, folder: str) -> KeyType | None:
        """The key type stored in a Flipper folder (``"lfrfid"``), or ``None``."""
        for key_type in cls:
            if key_type.flipper_dir == folder:
                return key_type
        return None


class FileType(IntEnum):
    """Kind of a file in a key folder. The order matters: sync applies keys before shadow files."""

    KEY = 0
    SHADOW_NFC = 1
    OTHER = 2
    UI_INFRARED = 3

    @classmethod
    def from_extension(cls, extension: str) -> FileType:
        """``SHADOW_NFC`` for ``shd``, ``UI_INFRARED`` for ``irui``, ``KEY`` for key extensions (any letter case)."""
        extension = extension.lower()
        if extension == SHADOW_EXTENSION:
            return cls.SHADOW_NFC
        if extension == UI_INFRARED_EXTENSION:
            return cls.UI_INFRARED
        return cls.KEY if KeyType.from_extension(extension) is not None else cls.OTHER

    @property
    def is_additional(self) -> bool:
        """``True`` for the shadow (``.shd``) and UI (``.irui``) files attached to a key."""
        return self in (FileType.SHADOW_NFC, FileType.UI_INFRARED)


@dataclass(frozen=True, order=True)
class FlipperFilePath:
    """A file in the archive: folder under ``/ext`` and file name with extension.

    ``folder`` never contains the storage (``"nfc"``, not ``"/ext/nfc"``). Paths compare by
    ``(folder, name)``, which is the identity sync works with.
    """

    folder: str
    name: str

    @classmethod
    def parse(cls, path_to_key: str) -> FlipperFilePath:
        """Split ``"nfc/Card.nfc"`` (or ``"/ext/nfc/Card.nfc"``) at the last ``/``."""
        text = path_to_key.strip()
        if text.startswith(_EXT_ROOT):
            text = text[len(_EXT_ROOT) :]
        folder, _, name = text.lstrip("/").rpartition("/")
        return cls(folder, name)

    @property
    def extension(self) -> str:
        """Text after the last dot (the whole name if there is none, like Kotlin's ``substringAfterLast``)."""
        return self.name.rsplit(".", 1)[-1]

    @property
    def stem(self) -> str:
        """Name without extension."""
        base = self.name.rsplit("/", 1)[-1]
        return base.rsplit(".", 1)[0] if "." in base else base

    @property
    def key_type(self) -> KeyType | None:
        """Key type from the extension."""
        return KeyType.from_extension(self.extension)

    @property
    def file_type(self) -> FileType:
        """File type from the extension."""
        return FileType.from_extension(self.extension)

    @property
    def path_to_key(self) -> str:
        """``"nfc/Card.nfc"`` (no leading slash)."""
        joined = f"{self.folder}/{self.name}" if self.folder else self.name
        return joined.lstrip("/")

    @property
    def path_on_flipper(self) -> str:
        """``"/ext/nfc/Card.nfc"``."""
        return _EXT_ROOT + self.path_to_key

    def with_stem(self, stem: str) -> FlipperFilePath:
        """Same folder and extension, other name."""
        return FlipperFilePath(self.folder, f"{stem}.{self.extension}")

    def with_extension(self, extension: str) -> FlipperFilePath:
        """Same folder and name, other extension (``Card.nfc`` -> ``Card.shd``)."""
        return FlipperFilePath(self.folder, f"{self.stem}.{extension}")

    def to_json(self) -> dict[str, str]:
        """``{"folder": ..., "name": ...}`` as in the Android manifest."""
        return {"folder": self.folder, "name": self.name}

    @classmethod
    def from_json(cls, data: dict[str, str]) -> FlipperFilePath:
        """Inverse of :meth:`to_json`."""
        return cls(str(data["folder"]), str(data["name"]))

    def __str__(self) -> str:
        return self.path_to_key


def filter_key_name(name: str, *, limit: int = MAX_KEY_NAME_LENGTH, keep: str = "") -> str:
    """Drop characters the Flipper's keyboard does not have and cut to ``limit`` characters.

    Files may have longer names and other characters: the Flipper itself names Sub-GHz captures
    ``SubGHz-2026_12_26-12_00``. For the name of such a key pass its length as ``limit`` and the
    name itself as ``keep`` (characters that stay allowed).
    """
    return "".join(ch for ch in name if ch in _NAME_SYMBOLS or ch in keep)[:limit]


def filter_note(note: str) -> str:
    """Cut a note to 1024 characters (notes stay in bFlipper and never reach the Flipper)."""
    return note[:MAX_NOTE_LENGTH]


def is_valid_key_name(name: str) -> bool:
    """``True`` if ``name`` (without extension) is non-blank and passes :func:`filter_key_name` unchanged."""
    return bool(name.strip()) and filter_key_name(name) == name
