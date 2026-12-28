"""Client of the infrared remotes library (``infrared.flipperzero.one``) and the setup wizard.

Ported from the Android app (MIT): ``components/remote-controls/api-backend`` (endpoints and
models), ``brands`` (search and letter sections) and ``setup`` (``HistoryViewModel``, the
"does this button work?" loop). See ``research/features-ir.md`` sections 2-3.

The remote files come from the Mi Remote database and are AGPL-3.0 (:data:`DATA_NOTICE`).

No Qt here. Every method blocks; call it from ``NetPool``, never the GUI thread.
"""

from __future__ import annotations

import base64
import binascii
import enum
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

import httpx

from bflipper import __version__
from bflipper.core.http import SharedClient
from bflipper.core.remotes import ButtonData, IrSignal

__all__ = [
    "DATA_NOTICE",
    "DEV_HOST",
    "PROD_HOST",
    "Answer",
    "Brand",
    "Category",
    "InfraredApi",
    "InfraredApiError",
    "IrFile",
    "SetupWizard",
    "SignalResult",
    "SignalStep",
    "brand_sections",
]

logger = logging.getLogger(__name__)
T = TypeVar("T")

PROD_HOST = "https://infrared.flipperzero.one"
DEV_HOST = "https://infrared.dev.flipp.dev"
DATA_NOTICE = "Remote files come from the Mi Remote database and are licensed under AGPL-3.0."

_MESSAGES = {
    "CATEGORY_NOT_FOUND": "This device type is no longer in the library.",
    "CATEGORY_META_NOT_FOUND": "This device type is no longer in the library.",
    "BRAND_NOT_FOUND": "This brand is no longer in the library.",
    "IR_FILE_NOT_FOUND": "This remote is no longer in the library.",
    "NO_SIGNAL": "No signal found for your answers.",
}


class InfraredApiError(Exception):
    """The library could not be reached or answered with an error.

    Attributes:
        error_type: the server's ``error_type`` (``BRAND_NOT_FOUND``...), ``"NETWORK"`` when the
            server could not be reached, ``"BAD_RESPONSE"`` for an answer that makes no sense.
    """

    def __init__(self, error_type: str, message: str) -> None:
        super().__init__(message)
        self.error_type = error_type


@dataclass(frozen=True)
class Category:
    """A device type (``DeviceCategory``). ``singular_name`` is used in remote names."""

    id: int
    folder_name: str
    name: str
    singular_name: str
    icon_png: bytes
    icon_svg: bytes


@dataclass(frozen=True)
class Brand:
    """A brand within a category (``BrandModel``); names use ``_`` for spaces."""

    id: int
    name: str
    category_id: int


@dataclass(frozen=True)
class IrFile:
    """A remote file of a brand (``IfrFileModel``)."""

    id: int
    brand_id: int
    file_name: str
    folder_name: str
    signal_count: int | None = None


@dataclass(frozen=True)
class SignalStep:
    """The next signal the wizard wants tested (``SignalResponse``).

    Attributes:
        signal_id: id to report back with the answer.
        signal: the signal to send (write it with :func:`bflipper.core.remotes.upload_signal`).
        message: the question to ask, e.g. "Does the TV turn on/off?".
        category_name: e.g. "TV".
        button: how to draw the test button.
    """

    signal_id: int
    signal: IrSignal
    message: str
    category_name: str
    button: ButtonData


@dataclass(frozen=True)
class SignalResult:
    """Answer of ``POST /signal``: a signal to test, a matching remote, or neither (not found)."""

    step: SignalStep | None = None
    remote: IrFile | None = None


class Answer(enum.Enum):
    """The user's answer to "does the device react?" (Yes / No / Skip)."""

    SUCCESS = "success_results"
    FAILED = "failed_results"
    SKIPPED = "skipped_results"


class InfraredApi:
    """Blocking client of the remotes library.

    Args:
        host: :data:`PROD_HOST` (what the Android app always uses) or :data:`DEV_HOST`.
        client: HTTP client to use (tests pass one with ``httpx.MockTransport``).
    """

    def __init__(self, host: str = PROD_HOST, *, client: httpx.Client | None = None) -> None:
        self.host = host.rstrip("/")
        self._own_client = client is None
        self._http = client or SharedClient(
            timeout=30.0,
            headers={"User-Agent": f"bFlipper/{__version__}"},
            transport=httpx.HTTPTransport(retries=3),
            follow_redirects=True,
        )

    def close(self) -> None:
        """Close the HTTP client if this object created it."""
        if self._own_client:
            self._http.close()

    def __enter__(self) -> InfraredApi:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def categories(self) -> list[Category]:
        """All device types (``GET /categories``)."""
        return _parse(self._call("GET", "/categories"), "categories", _category)

    def brands(self, category_id: int) -> list[Brand]:
        """Brands of a device type (``GET /brands``), in server order (alphabetical)."""
        raw = self._call("GET", "/brands", params={"category_id": category_id})
        return _parse(raw, "brands", lambda b: Brand(int(b["id"]), str(b["name"]), int(b["category_id"])))

    def remotes(self, brand_id: int) -> list[IrFile]:
        """Every remote file of a brand (``GET /infrareds``; Android's hidden "Select File" list)."""
        return _parse(self._call("GET", "/infrareds", params={"brand_id": brand_id}), "infrared_files", _ir_file)

    def remote_file(self, ir_file_id: int) -> str:
        """The ``.ir`` file text of a remote (``GET /key``)."""
        raw = self._call("GET", "/key", params={"ifr_file_id": ir_file_id})
        content = raw.get("content") if isinstance(raw, Mapping) else None
        if not isinstance(content, str):
            raise _bad_response()
        return content

    def remote_layout(self, ir_file_id: int) -> dict[str, Any]:
        """The button grid of a remote (``GET /ui``), to save as ``.irui``."""
        raw = self._call("GET", "/ui", params={"ifr_file_id": ir_file_id})
        if not isinstance(raw, dict) or not isinstance(raw.get("pages"), list):
            raise _bad_response()
        return raw

    def signal(
        self, brand_id: int, success: Sequence[int] = (), failed: Sequence[int] = (), skipped: Sequence[int] = ()
    ) -> SignalResult:
        """Next wizard step for the answers so far (``POST /signal``)."""
        body = {
            Answer.SUCCESS.value: [{"signal_id": i} for i in success],
            Answer.FAILED.value: [{"signal_id": i} for i in failed],
            Answer.SKIPPED.value: [{"signal_id": i} for i in skipped],
            "brand_id": brand_id,
        }
        raw = self._call("POST", "/signal", json=body)
        if not isinstance(raw, Mapping):
            raise _bad_response()
        try:
            step = _signal_step(raw["signal_response"]) if raw.get("signal_response") else None
            remote = _ir_file(raw["ifr_file_model"]) if raw.get("ifr_file_model") else None
        except (KeyError, TypeError, ValueError) as exc:
            raise _bad_response() from exc
        return SignalResult(step, remote)

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self._http.request(method, f"{self.host}{path}", **kwargs)
        except httpx.HTTPError as exc:
            logger.warning("remotes library %s %s: %s", method, path, exc)
            message = "Could not reach the remotes library. Check the internet connection."
            raise InfraredApiError("NETWORK", message) from exc
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.is_success and body is not None:
            return body
        error_type = body.get("error_type") if isinstance(body, Mapping) else None
        logger.warning("remotes library %s %s: HTTP %d %s", method, path, response.status_code, error_type)
        failed = "The remotes library failed. Try again later."
        if isinstance(error_type, str):
            raise InfraredApiError(error_type, _MESSAGES.get(error_type, failed))
        raise InfraredApiError("BAD_RESPONSE", failed)


def brand_sections(brands: Sequence[Brand], query: str = "") -> list[tuple[str, list[Brand]]]:
    """Brands whose name contains ``query`` (any case), grouped by first letter, ``#`` for others.

    Sections are sorted; brands keep their order (``BrandsDecomposeComponent``, ``ModelExt.kt``).
    """
    groups: dict[str, list[Brand]] = {}
    needle = query.strip().casefold()
    for brand in brands:
        if needle in brand.name.casefold():
            first = brand.name[:1]
            section = first.upper() if first.isalpha() else "#"
            groups.setdefault(section, []).append(brand)
    return sorted(groups.items())


class SetupWizard:
    """The "does this button work?" loop of one brand (``SetupComponentImpl`` + ``HistoryViewModel``).

    Call :meth:`start`, send ``result.step.signal`` to the device, then :meth:`answer` with the
    user's reply until ``result.remote`` is set (a match) or both fields are ``None`` (no match).
    Answers live in memory only. A request that fails changes nothing: the answers and the step
    stay as they were, and :meth:`retry` asks again.
    """

    def __init__(self, api: InfraredApi, brand_id: int) -> None:
        self.api = api
        self.brand_id = brand_id
        self._history: list[tuple[int, Answer]] = []
        self.step: SignalStep | None = None

    @property
    def answered(self) -> int:
        """How many answers were given."""
        return len(self._history)

    def start(self) -> SignalResult:
        """Forget all answers and ask for the first signal."""
        return self._request([])

    def answer(self, answer: Answer) -> SignalResult:
        """Record the answer for the current signal and ask for the next step.

        Raises:
            RuntimeError: there is no current signal.
        """
        if self.step is None:
            raise RuntimeError("no signal to answer")
        return self._request([*self._history, (self.step.signal_id, answer)])

    def back(self) -> SignalResult | None:
        """Undo the last answer and ask again; ``None`` when there is nothing to undo (leave the screen)."""
        if not self._history:
            return None
        return self._request(self._history[:-1])

    def retry(self) -> SignalResult:
        """Ask again with the current answers (after a request failed)."""
        return self._request(list(self._history))

    def _request(self, history: list[tuple[int, Answer]]) -> SignalResult:
        ids = {kind: [sid for sid, a in history if a is kind] for kind in Answer}
        result = self.api.signal(self.brand_id, ids[Answer.SUCCESS], ids[Answer.FAILED], ids[Answer.SKIPPED])
        self._history, self.step = history, result.step
        return result


def _bad_response() -> InfraredApiError:
    return InfraredApiError("BAD_RESPONSE", "The remotes library sent an unexpected answer.")


def _parse(raw: Any, key: str, parse: Callable[[Mapping[str, Any]], T]) -> list[T]:
    """Parse the list ``raw[key]``; a malformed answer raises ``BAD_RESPONSE``."""
    items = raw.get(key) if isinstance(raw, Mapping) else None
    if not isinstance(items, list):
        raise _bad_response()
    try:
        return [parse(item) for item in items]
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise _bad_response() from exc


def _b64(value: Any) -> bytes:
    try:
        return base64.b64decode(value) if isinstance(value, str) else b""
    except (binascii.Error, ValueError):
        return b""


def _category(item: Mapping[str, Any]) -> Category:
    meta = item.get("meta") or {}
    manifest = meta.get("manifest_content") or {}
    name = str(manifest.get("display_name") or item.get("folder_name", ""))
    return Category(
        id=int(item["id"]),
        folder_name=str(item.get("folder_name", "")),
        name=name,
        singular_name=str(manifest.get("singular_display_name") or name),
        icon_png=_b64(meta.get("icn_png_base64")),
        icon_svg=_b64(meta.get("icn_svg_base64")),
    )


def _ir_file(item: Mapping[str, Any]) -> IrFile:
    count = item.get("signal_count")
    return IrFile(
        id=int(item["id"]),
        brand_id=int(item["brand_id"]),
        file_name=str(item["file_name"]),
        folder_name=str(item["folder_name"]),
        signal_count=int(count) if isinstance(count, int) else None,
    )


def _signal_step(item: Mapping[str, Any]) -> SignalStep:
    model = item["signal_model"]
    remote = model["remote"]

    def opt(key: str) -> str | None:
        value = remote.get(key)
        return str(value) if value is not None else None

    signal = IrSignal(
        name=str(remote["name"]),
        type=str(remote["type"]),
        protocol=opt("protocol"),
        address=opt("address"),
        command=opt("command"),
        frequency=opt("frequency"),
        duty_cycle=opt("duty_cycle"),
        data=opt("data"),
    )
    return SignalStep(
        signal_id=int(model["id"]),
        signal=signal,
        message=str(item.get("message", "")),
        category_name=str(item.get("category_name", "")),
        button=ButtonData.from_json(item.get("data")),
    )
