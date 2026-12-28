"""Mfkey32: recover MIFARE Classic keys from the nonces the Flipper collected at a reader.

Port of the Android app's Mfkey32 tool (MIT): ``components/nfc/mfkey32/screen/.../KeyNonceParser.kt``,
``MfKey32ViewModel.kt`` and ``ExistedKeysStorage.kt`` (``research/features-keys.md`` §10).

The keys are calculated by :mod:`bflipper.core.crypto1`, which stands in for the native library
of the Android app (``components/nfc/tools``, the ``mfkey32v2`` calculation). Up to version 0.1.1
bFlipper ran a program of the user for it; the settings of that (``tools/mfkey32_helper`` and
``tools/mfkey32_consent``) and a ``mfkey_desktop_cli`` it downloaded to the data folder are no
longer read and are left where they are.

The flow is split so the device worker is never blocked by the calculation:

1. device job: :func:`read_reader_data` (log and both dictionaries);
2. background thread: :func:`recover_keys` (seconds for every key no dictionary has), then
   :func:`classify`;
3. device job: :func:`save_new_keys` (appends only keys the user dictionary does not have yet);
4. device job: :func:`clear_log`. The screen runs it when a calculation has ended and its new keys
   are saved, unless the user turned that off, and when the user asks.

Differences from Android, all deliberate: the user dictionary is re-read and appended to instead of
rewritten from a copy loaded earlier (a failed read can never wipe it), keys are compared without
regard to case and each new key is added once, and the user can keep the log, which Android
always deletes.
"""

from __future__ import annotations

import enum
import logging
import re
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from bflipper.core import crypto1
from bflipper.core.flipperfs import replace_file
from bflipper.core.worker import ProgressFn
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperError, RpcError
from bflipper.flipper.proto import flipper_pb2

__all__ = [
    "NONCE_LOG_PATH",
    "SYSTEM_DICT_PATH",
    "USER_DICT_PATH",
    "FoundKey",
    "KeySource",
    "Mfkey32Result",
    "Nonce",
    "NoReaderData",
    "ReaderData",
    "classify",
    "clear_log",
    "log_exists",
    "parse_nonces",
    "read_reader_data",
    "recover_keys",
    "save_new_keys",
]

logger = logging.getLogger(__name__)

NONCE_LOG_PATH = "/ext/nfc/.mfkey32.log"
USER_DICT_PATH = "/ext/nfc/assets/mf_classic_dict_user.nfc"
SYSTEM_DICT_PATH = "/ext/nfc/assets/mf_classic_dict.nfc"
_ASSETS_DIR = "/ext/nfc/assets"

_HEX32 = re.compile(r"^[0-9a-f]{1,8}$")
_KEY = re.compile(r"^[0-9A-Fa-f]{12}$")
_NONCE_FIELDS = ("nt0", "nr0", "ar0", "nt1", "nr1", "ar1")


class NoReaderData(FlipperError):
    """There is no nonce log on the Flipper."""

    def __init__(self) -> None:
        super().__init__(
            "No reader data found. On the Flipper, open NFC > Extract MF Keys, hold it to the reader "
            "and collect nonces first."
        )


# ---------------------------------------------------------------------------------- nonces


@dataclass(frozen=True)
class Nonce:
    """One line of ``.mfkey32.log``: two authentications of one reader with one sector key."""

    sector: int
    key_type: str  # "A" or "B"
    uid: int
    nt0: int
    nr0: int
    ar0: int
    nt1: int
    nr1: int
    ar1: int


def parse_nonces(text: str) -> list[Nonce]:
    """Nonces of a ``.mfkey32.log``; lines missing a field or with a bad value are skipped.

    Each line is ``key value`` pairs (``KeyNonceParser.kt``), for example
    ``Sec 2 key A cuid 2a2a2a2a nt0 11111111 nr0 22222222 ar0 33333333 nt1 44444444 nr1 55555555 ar1 66666666``.
    """
    nonces: list[Nonce] = []
    for line in text.splitlines():
        words = line.lower().split()
        params = dict(zip(words[0::2], words[1::2], strict=False))
        sector, key_type, uid = params.get("sec", ""), params.get("key", ""), params.get("cuid", "")
        values = [params.get(name, "") for name in (*_NONCE_FIELDS, "cuid")]
        if not sector.isdigit() or key_type not in ("a", "b") or not all(_HEX32.match(v) for v in values):
            continue
        nt0, nr0, ar0, nt1, nr1, ar1 = (int(params[name], 16) for name in _NONCE_FIELDS)
        nonces.append(Nonce(int(sector), key_type.upper(), int(uid, 16), nt0, nr0, ar0, nt1, nr1, ar1))
    return nonces


# ------------------------------------------------------------------------------ device steps


@dataclass(frozen=True)
class ReaderData:
    """What :func:`read_reader_data` downloaded."""

    nonces: list[Nonce]
    system_keys: frozenset[str]
    user_keys: frozenset[str]


def log_exists(device: FlipperDevice) -> bool:
    """``True`` while the Flipper has collected nonces (the Tools badge)."""
    return device.storage_stat(NONCE_LOG_PATH) is not None


def read_reader_data(device: FlipperDevice, progress: ProgressFn | None = None) -> ReaderData:
    """Download the nonce log and the key dictionaries (device job).

    Raises:
        NoReaderData: the Flipper has no nonce log.
    """
    if device.storage_stat(NONCE_LOG_PATH) is None:
        raise NoReaderData()
    log = device.storage_read(NONCE_LOG_PATH, progress=progress)
    return ReaderData(
        nonces=parse_nonces(log.decode("utf-8", "replace")),
        system_keys=frozenset(_dict_keys(_read_optional(device, SYSTEM_DICT_PATH))),
        user_keys=frozenset(_dict_keys(_read_optional(device, USER_DICT_PATH))),
    )


def save_new_keys(device: FlipperDevice, keys: Sequence[str], progress: ProgressFn | None = None) -> list[str]:
    """Append the keys the user dictionary lacks to it (device job); returns the keys added.

    The dictionary is read again first, so keys added meanwhile are not duplicated and its
    existing lines stay as they are. Nothing is written when there is nothing new. The new
    file goes to a temporary file first, so a cancel or a lost link keeps the old dictionary.
    """
    current = _read_optional(device, USER_DICT_PATH)
    known = set(_dict_keys(current))
    added: list[str] = []
    for key in keys:
        norm = key.upper()
        if _KEY.match(norm) and norm not in known:
            known.add(norm)
            added.append(norm)
    if not added:
        return []
    data = current if not current or current.endswith(b"\n") else current + b"\n"
    data += "".join(f"{key}\n" for key in added).encode("ascii")
    device.storage_mkdir(_ASSETS_DIR)
    replace_file(device, USER_DICT_PATH, data, progress=progress)
    return added


def clear_log(device: FlipperDevice) -> None:
    """Delete the nonce log (device job); a missing log is fine."""
    try:
        device.storage_delete(NONCE_LOG_PATH)
    except RpcError as exc:
        if exc.status != flipper_pb2.ERROR_STORAGE_NOT_EXIST:
            raise


def _read_optional(device: FlipperDevice, path: str) -> bytes:
    """File content, ``b""`` when it does not exist."""
    try:
        return device.storage_read(path)
    except RpcError as exc:
        if exc.status == flipper_pb2.ERROR_STORAGE_NOT_EXIST:
            return b""
        raise


def _dict_keys(data: bytes) -> list[str]:
    """Upper-case keys of a ``.nfc`` dictionary (``#`` comments and other lines skipped)."""
    lines = (line.strip() for line in data.decode("utf-8", "replace").splitlines())
    return [line.upper() for line in lines if _KEY.match(line)]


# --------------------------------------------------------------------------------- results


class KeySource(enum.Enum):
    """Which dictionary already had a found key."""

    FLIPPER = "flipper"
    USER = "user"


@dataclass(frozen=True)
class FoundKey:
    """Result for one nonce; ``key`` is 12 upper-case hex digits or ``None`` (not found)."""

    sector: int
    key_type: str
    key: str | None


@dataclass(frozen=True)
class Mfkey32Result:
    """All results, like Android's "Calculated Keys", "Unique" and "Duplicated" lists.

    Attributes:
        keys: one entry per nonce, in log order.
        unique: found keys in neither dictionary, each once (to pass to :func:`save_new_keys`).
        duplicated: found keys already in a dictionary, each once.
    """

    keys: list[FoundKey]
    unique: list[str]
    duplicated: list[tuple[str, KeySource]]


def classify(found: Sequence[FoundKey], data: ReaderData) -> Mfkey32Result:
    """Split found keys into new ones and ones a dictionary already has (``ExistedKeysStorage.onNewKey``)."""
    unique: list[str] = []
    duplicated: list[tuple[str, KeySource]] = []
    seen: set[str] = set()
    for item in found:
        if item.key is None or item.key in seen:
            continue
        seen.add(item.key)
        if item.key in data.system_keys:
            duplicated.append((item.key, KeySource.FLIPPER))
        elif item.key in data.user_keys:
            duplicated.append((item.key, KeySource.USER))
        else:
            unique.append(item.key)
    return Mfkey32Result(list(found), unique, duplicated)


# ------------------------------------------------------------------------------ calculation


def recover_keys(
    nonces: Sequence[Nonce],
    *,
    known_keys: Iterable[str] = (),
    progress: ProgressFn | None = None,
    cancel_event: threading.Event | None = None,
) -> list[FoundKey]:
    """Calculate the key of every nonce; results in log order.

    A key of ``known_keys`` (the dictionaries) or of an earlier nonce is recognised at once. Any
    other key takes seconds of one processor, so call this off the device worker and off the
    window's thread. ``progress(done, total)`` counts steps, :data:`crypto1.STEPS` for each nonce.

    Raises:
        FlipperCancelled: ``cancel_event`` was set.
    """
    total = len(nonces) * crypto1.STEPS
    done = 0

    def tick() -> None:
        nonlocal done
        if cancel_event is not None and cancel_event.is_set():
            raise FlipperCancelled("cancelled")
        if progress is not None:
            progress(done, total)
        done += 1

    known = dict.fromkeys(int(key, 16) for key in known_keys)  # in the order given, each once
    found: list[FoundKey] = []
    for index, nonce in enumerate(nonces):
        done = index * crypto1.STEPS
        tick()
        answers = (nonce.uid, nonce.nt0, nonce.nr0, nonce.ar0, nonce.nt1, nonce.nr1, nonce.ar1)
        key = crypto1.matching_key(list(known), *answers)
        if key is None:
            key = crypto1.recover_key(*answers, tick=tick)
            if key is not None:
                known[key] = None
        found.append(FoundKey(nonce.sector, nonce.key_type, None if key is None else f"{key:012X}"))
    done = total
    tick()
    return found
