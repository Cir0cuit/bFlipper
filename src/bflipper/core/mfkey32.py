"""Mfkey32: recover MIFARE Classic keys from the nonces the Flipper collected at a reader.

Port of the Android app's Mfkey32 tool (MIT): ``components/nfc/mfkey32/screen/.../KeyNonceParser.kt``,
``MfKey32ViewModel.kt`` and ``ExistedKeysStorage.kt`` (``research/features-keys.md`` §10).

The key recovery itself (crapto1) is GPL, so bFlipper never links it: it runs an external helper
program per nonce, either

* ``mfkey_desktop_cli`` (phntm-lab, GPL-3.0), downloaded from its GitHub release after the user
  agrees (:func:`download_helper`, checked against the release's ``SHA256SUMS``), or set by path;
* a ``mfkey32v2`` program (``flipperzero-nfc-tools`` / ``equipter``), set by path.

The flow is split so the device worker is never blocked by the calculation:

1. device job: :func:`read_reader_data` (log and both dictionaries);
2. background thread: :func:`recover_keys`, then :func:`classify`;
3. device job: :func:`save_new_keys` (appends only keys the user dictionary does not have yet);
4. device job, when the user asks: :func:`clear_log`.

Differences from Android, all deliberate: the user dictionary is re-read and appended to instead of
rewritten from a copy loaded earlier (a failed read can never wipe it), keys are compared without
regard to case and each new key is added once, and the log is deleted only on request.
"""

from __future__ import annotations

import enum
import hashlib
import logging
import os
import platform
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx

from bflipper import __version__
from bflipper.core import paths, runtime
from bflipper.core.flipperfs import replace_file
from bflipper.core.settings import Option, SettingsStore
from bflipper.core.worker import ProgressFn
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperError, RpcError
from bflipper.flipper.proto import flipper_pb2

__all__ = [
    "HELPER_CONSENT",
    "HELPER_NOTICE",
    "HELPER_PATH",
    "HELPER_VERSION",
    "NONCE_LOG_PATH",
    "SYSTEM_DICT_PATH",
    "USER_DICT_PATH",
    "ConsentRequired",
    "FoundKey",
    "Helper",
    "HelperError",
    "HelperKind",
    "KeySource",
    "Mfkey32Result",
    "Nonce",
    "NoReaderData",
    "ReaderData",
    "classify",
    "clear_log",
    "configured_helper",
    "download_helper",
    "downloaded_helper",
    "helper_asset",
    "helper_kind",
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

HelperKind = Literal["mfkey_desktop_cli", "mfkey32v2"]

HELPER_VERSION = "v1.0.8"
_RELEASE_URL = f"https://github.com/phntm-lab/mfkey_desktop_cli/releases/download/{HELPER_VERSION}"
# SHA-256 of the v1.0.8 assets as published in its SHA256SUMS (checked 2026-11-22). The download
# must match both this list and the SHA256SUMS file served with the release.
_HELPER_SHA256 = {
    "mfkey_desktop_cli_linux_x86_64": "b59890b381442307282502e1452ab1f88586b2642f1401f79564f88c0f88e51b",
    "mfkey_desktop_cli_macos_aarch64": "c72a92738dd4d1943107a4e5bd1cded65f5cce1e3b99e4cb70a6068cebae8771",
    "mfkey_desktop_cli_macos_x86_64": "54c6df573f50275c51a2e60171ec259053115b6645b429177d3028d01e41d4b1",
    "mfkey_desktop_cli_windows_x86_64.exe": "753d4a5e80e38d5c67ce5420fa778b65b00ec0d561f7311a13b40a9ce37795e9",
}

HELPER_NOTICE = (
    "bFlipper uses mfkey_desktop_cli, a separate program by phntm-lab (GPL-3.0), to calculate the "
    f"keys. It will be downloaded from github.com/phntm-lab/mfkey_desktop_cli ({HELPER_VERSION}) "
    "and checked before use. Use it only on cards and readers you own or may test. Some antivirus "
    "programs flag key recovery tools."
)
"""Text to show before the user agrees to download and run the helper."""

HELPER_PATH: Option[str] = Option("tools", "mfkey32_helper", "")
"""Path of a helper the user picked; empty means the downloaded one."""
HELPER_CONSENT: Option[bool] = Option("tools", "mfkey32_consent", False)
"""The user agreed to :data:`HELPER_NOTICE`."""

_HELPER_TIMEOUT_S = 600.0
_HEX32 = re.compile(r"^[0-9a-f]{1,8}$")
_KEY = re.compile(r"^[0-9A-Fa-f]{12}$")
_FOUND_KEY = re.compile(r"Found Key: \[([0-9A-Fa-f]{12})\]")
_NONCE_FIELDS = ("nt0", "nr0", "ar0", "nt1", "nr1", "ar1")


class NoReaderData(FlipperError):
    """There is no nonce log on the Flipper."""

    def __init__(self) -> None:
        super().__init__(
            "No reader data found. On the Flipper, open NFC > Extract MF Keys, hold it to the reader "
            "and collect nonces first."
        )


class HelperError(FlipperError):
    """The key recovery helper is missing, broken or failed."""


class ConsentRequired(HelperError):
    """The user has not agreed to download and run the helper."""

    def __init__(self) -> None:
        super().__init__("Agree to use mfkey_desktop_cli first.")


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

    def helper_args(self) -> list[str]:
        """``uid nt0 nr0 ar0 nt1 nr1 ar1`` in hex, the ``mfkey32v2`` argument order."""
        values = (self.uid, self.nt0, self.nr0, self.ar0, self.nt1, self.nr1, self.ar1)
        return [f"{v:08x}" for v in values]

    def log_line(self) -> str:
        """The line as the firmware writes it (``mfkey32_logger.c``)."""
        return (
            f"Sec {self.sector} key {self.key_type} cuid {self.uid:08x} nt0 {self.nt0:08x} nr0 {self.nr0:08x} "
            f"ar0 {self.ar0:08x} nt1 {self.nt1:08x} nr1 {self.nr1:08x} ar1 {self.ar1:08x}"
        )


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


# --------------------------------------------------------------------------------- helper


@dataclass(frozen=True)
class Helper:
    """An external key recovery program.

    Attributes:
        kind: ``"mfkey_desktop_cli"`` or ``"mfkey32v2"`` (their arguments and output differ).
        command: program and leading arguments, e.g. ``("C:/tools/mfkey32v2.exe",)``.
        timeout: seconds one nonce may take.
    """

    kind: HelperKind
    command: tuple[str, ...]
    timeout: float = _HELPER_TIMEOUT_S

    def recover(self, nonce: Nonce, cancel_event: threading.Event | None = None) -> str | None:
        """The key for ``nonce`` (12 upper-case hex digits) or ``None`` if there is none.

        Raises:
            HelperError: the program could not run, failed or timed out.
            FlipperCancelled: ``cancel_event`` was set (the program is stopped).
        """
        with tempfile.TemporaryDirectory(prefix="bflipper-mfkey-") as tmp:
            if self.kind == "mfkey32v2":
                out = _run([*self.command, *nonce.helper_args()], tmp, self.timeout, cancel_event)
                match = _FOUND_KEY.search(out) or re.search(r"(?m)^\s*([0-9A-Fa-f]{12})\s*$", out)
                return match.group(1).upper() if match else None
            log, keys = Path(tmp, "mfkey32.log"), Path(tmp, "keys.nfc")
            log.write_text(nonce.log_line() + "\n", encoding="ascii")
            Path(tmp, "dicts").mkdir()
            args = ["--plain", "--accept-disclaimer", str(log), str(keys), str(Path(tmp, "dicts"))]
            _run([*self.command, *args], tmp, self.timeout, cancel_event)
            found = _dict_keys(keys.read_bytes()) if keys.is_file() else []
            return found[0] if found else None


def recover_keys(
    nonces: Sequence[Nonce],
    helper: Helper,
    *,
    workers: int | None = None,
    progress: ProgressFn | None = None,
    cancel_event: threading.Event | None = None,
) -> list[FoundKey]:
    """Run ``helper`` for every nonce in parallel (one per CPU, like Android); results in log order.

    ``progress(done, total)`` counts finished nonces. Call it off the device worker.

    Raises:
        HelperError: the helper failed on a nonce (the other runs are stopped).
        FlipperCancelled: ``cancel_event`` was set.
    """
    stop = threading.Event()  # set on cancel or on the first failure; stops every helper run
    total = len(nonces)
    keys: list[str | None] = [None] * total
    done = 0
    lock = threading.Lock()

    def one(index: int) -> None:
        nonlocal done
        if stop.is_set():
            raise FlipperCancelled("cancelled")
        keys[index] = helper.recover(nonces[index], stop)
        with lock:
            done += 1
            if progress is not None:
                progress(done, total)

    with ThreadPoolExecutor(max_workers=workers or os.cpu_count() or 1, thread_name_prefix="mfkey") as pool:
        futures = [pool.submit(one, i) for i in range(total)]
        pending = set(futures)
        while pending:
            finished, pending = wait(pending, timeout=0.2, return_when=FIRST_EXCEPTION)
            cancelled = cancel_event is not None and cancel_event.is_set()
            if cancelled or any(f.exception() is not None for f in finished):
                stop.set()
                wait(pending)
                break
    if cancel_event is not None and cancel_event.is_set():
        raise FlipperCancelled("cancelled")
    errors = [exc for f in futures if (exc := f.exception()) is not None]
    if errors:
        raise next((e for e in errors if not isinstance(e, FlipperCancelled)), errors[0])
    return [FoundKey(n.sector, n.key_type, keys[i]) for i, n in enumerate(nonces)]


def helper_kind(path: str | Path) -> HelperKind:
    """``"mfkey_desktop_cli"`` when the file name says so, else ``"mfkey32v2"``."""
    return "mfkey_desktop_cli" if "mfkey_desktop_cli" in Path(path).name.lower() else "mfkey32v2"


def configured_helper(store: SettingsStore) -> Helper | None:
    """The helper to use: the path the user set, else the downloaded one; ``None`` if there is none.

    ``mfkey_desktop_cli`` is only returned after the user agreed (:data:`HELPER_CONSENT`),
    because bFlipper accepts its disclaimer for the user.
    """
    raw = HELPER_PATH.get(store)
    path = Path(raw) if raw else downloaded_helper()
    if path is None or not path.is_file():
        return None
    kind = helper_kind(path)
    if kind == "mfkey_desktop_cli" and not HELPER_CONSENT.get(store):
        return None
    return Helper(kind, (str(path),))


def helper_asset(system: str | None = None, machine: str | None = None) -> str | None:
    """Release file name for this computer, ``None`` when there is no build for it."""
    system = (system or sys.platform).lower()
    machine = (machine or platform.machine()).lower()
    x64 = machine in ("amd64", "x86_64", "x64")
    if system.startswith("win") and x64:
        return "mfkey_desktop_cli_windows_x86_64.exe"
    if system.startswith("linux") and x64:
        return "mfkey_desktop_cli_linux_x86_64"
    if system == "darwin":
        arm = machine in ("arm64", "aarch64")
        return "mfkey_desktop_cli_macos_aarch64" if arm else "mfkey_desktop_cli_macos_x86_64"
    return None


def downloaded_helper() -> Path | None:
    """Path of the downloaded helper, ``None`` if it was not downloaded (or not for this computer)."""
    asset = helper_asset()
    if asset is None:
        return None
    path = _helper_dir() / asset
    return path if path.is_file() else None


def download_helper(
    *,
    consent: bool,
    client: httpx.Client | None = None,
    asset: str | None = None,
    progress: ProgressFn | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Download ``mfkey_desktop_cli`` and check it; returns its path. Call it off the GUI thread.

    Args:
        consent: the user agreed to :data:`HELPER_NOTICE` (store it in :data:`HELPER_CONSENT`).
        client: HTTP client (tests pass one with ``httpx.MockTransport``).
        asset: release file to get; default :func:`helper_asset`.

    Raises:
        ConsentRequired: ``consent`` is false.
        HelperError: no build for this computer, a network error or a checksum mismatch.
        FlipperCancelled: ``cancel_event`` was set.
    """
    if not consent:
        raise ConsentRequired()
    asset = asset or helper_asset()
    if asset is None or asset not in _HELPER_SHA256:
        raise HelperError("There is no mfkey_desktop_cli build for this computer. Set the path to a helper instead.")
    http = client or httpx.Client(
        timeout=60.0, follow_redirects=True, headers={"User-Agent": f"bFlipper/{__version__}"}
    )
    target = _helper_dir() / asset
    partial = target.with_name(target.name + ".part")
    try:
        expected = _published_sha256(http, asset)
        sha = hashlib.sha256()
        with http.stream("GET", f"{_RELEASE_URL}/{asset}") as response:
            response.raise_for_status()
            total = int(response.headers.get("content-length") or 0)
            done = 0
            with partial.open("wb") as out:
                for chunk in response.iter_bytes(65536):
                    if cancel_event is not None and cancel_event.is_set():
                        raise FlipperCancelled("cancelled")
                    out.write(chunk)
                    sha.update(chunk)
                    done += len(chunk)
                    if progress is not None:
                        progress(done, max(total, done))
        if sha.hexdigest() != expected:
            raise HelperError("The downloaded mfkey_desktop_cli failed the checksum check. It was not saved.")
        if not asset.endswith(".exe"):
            partial.chmod(0o755)
        os.replace(partial, target)
    except httpx.HTTPError as exc:
        raise HelperError(f"Could not download mfkey_desktop_cli: {exc}") from exc
    finally:
        partial.unlink(missing_ok=True)
        if client is None:
            http.close()
    logger.info("mfkey_desktop_cli %s saved to %s", HELPER_VERSION, target)
    return target


def _published_sha256(http: httpx.Client, asset: str) -> str:
    """The asset's hash from the release ``SHA256SUMS``; it must equal the pinned one."""
    response = http.get(f"{_RELEASE_URL}/SHA256SUMS")
    response.raise_for_status()
    sums: dict[str, str] = {}
    for line in response.text.splitlines():
        parts = line.split()
        if len(parts) == 2:
            sums[parts[1].lstrip("*")] = parts[0].lower()
    published = sums.get(asset)
    if published is None or published != _HELPER_SHA256[asset]:
        raise HelperError("The mfkey_desktop_cli checksum list does not match the expected release. Nothing was saved.")
    return published


def _helper_dir() -> Path:
    path = paths.data_dir() / "tools" / f"mfkey_desktop_cli-{HELPER_VERSION}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _run(argv: list[str], cwd: str, timeout: float, cancel_event: threading.Event | None) -> str:
    """Run a helper without a console window; returns its standard output."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = runtime.popen(  # the helper is not part of bFlipper: it gets the system's environment
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            creationflags=flags,
        )
    except OSError as exc:
        raise HelperError(f"Could not start the key recovery helper: {exc}") from exc
    deadline = time.monotonic() + timeout
    while True:
        try:
            out, err = proc.communicate(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            stop = cancel_event is not None and cancel_event.is_set()
            if stop or time.monotonic() > deadline:
                proc.kill()
                proc.communicate()
                if stop:
                    raise FlipperCancelled("cancelled") from None
                raise HelperError("The key recovery helper took too long and was stopped.") from None
    if proc.returncode != 0:
        detail = (err or out).strip().splitlines()[-1:] or [f"exit code {proc.returncode}"]
        raise HelperError(f"The key recovery helper failed: {detail[0]}")
    return out
