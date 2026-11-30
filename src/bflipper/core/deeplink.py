"""Parse links and files bFlipper is asked to open into actions.

Port of the Android app's ``components/deeplink/impl/.../parser/delegates/*`` and
``components/keyparser/impl/.../url/FFFUrlDecoder.kt`` (MIT), see ``research/features-keys.md``
§8 and ``research/cloud-apis.md`` §6-7:

=========================================================  ==============================
link                                                       action
=========================================================  ==============================
``https://flpr.app/s#path=nfc/Card.nfc&Key=Value...``      :class:`SaveKey` (content in the link)
``https://flpr.app/sf#path=..&key=..&id=..``               :class:`SaveSharedKey` (download first)
``flipperkey:?<url-encoded flpr.app link>``                as the decoded link
``https://flpr.app/o/mfkey32``                             :class:`OpenMfKey32`
``https://flpr.app/o/update``                              :class:`OpenUpdate`
``https://lab.flipper.net/?url=<tgz>&channel=&version=``   :class:`WebUpdate`
``https://lab.flipper.net/apps/<id>``                      :class:`OpenApp`
a local ``.sub .rfid .nfc .ir .ibtn`` file                 :class:`ImportKeyFile`
=========================================================  ==============================

``dev.flpr.app`` and ``my.flipp.dev`` are accepted like the Android app does. Parsing never
starts anything: the UI shows the action and the user confirms it (a :class:`WebUpdate` in
particular has no checksum).

Differences from the Android app, all deliberate: the ``/s`` fragment is URL-decoded once
(Android decodes it twice, which breaks values containing ``%`` or ``+``), and a key file opened
from disk goes to its type's folder (Android uses the extension as the folder).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, unquote, unquote_plus, urlsplit

from bflipper.core.keys.fff import Pairs, serialize_fff
from bflipper.core.keys.types import FlipperFilePath, KeyType

__all__ = [
    "DeepLinkAction",
    "ImportKeyFile",
    "OpenApp",
    "OpenMfKey32",
    "OpenUpdate",
    "SaveKey",
    "SaveSharedKey",
    "WebUpdate",
    "parse",
]

_SHARE_HOSTS = ("flpr.app", "dev.flpr.app")
_UPDATER_HOSTS = ("lab.flipper.net", "my.flipp.dev")
_APP_HOST = "lab.flipper.net"
_FLIPPERKEY = "flipperkey"


@dataclass(frozen=True)
class SaveKey:
    """Save a key whose content came in the link. ``path`` is in the type's folder."""

    path: FlipperFilePath
    content: bytes


@dataclass(frozen=True)
class SaveSharedKey:
    """Download (``cloud.sharing.download(file_id, key)``) and save an encrypted shared key."""

    path: FlipperFilePath
    file_id: str
    key: str


@dataclass(frozen=True)
class OpenMfKey32:
    """Open Tools > Mfkey32."""


@dataclass(frozen=True)
class OpenUpdate:
    """Open the firmware update on the Device page."""


@dataclass(frozen=True)
class WebUpdate:
    """Offer a firmware update from a URL (no checksum). ``name`` is ``"<channel> <version>"``."""

    url: str
    name: str


@dataclass(frozen=True)
class OpenApp:
    """Open an app of the catalog by its id or alias."""

    app_id: str


@dataclass(frozen=True)
class ImportKeyFile:
    """Import a key file from this computer into the archive."""

    file: Path


DeepLinkAction = SaveKey | SaveSharedKey | OpenMfKey32 | OpenUpdate | WebUpdate | OpenApp | ImportKeyFile


def _decode_fragment(fragment: str) -> Pairs:
    """``FFFUrlDecoder.decodeQuery``: split on ``&`` and the first ``=``, URL-decode both sides."""
    pairs = []
    for part in fragment.split("&"):
        key, _, value = part.partition("=")
        pairs.append((unquote_plus(key), unquote_plus(value)))
    return pairs


def _path_in_type_folder(raw_path: str) -> FlipperFilePath | None:
    """``KeyParserImpl.parseUri``: keep the file name, take the folder from the extension."""
    name = raw_path.replace("\\", "/").rsplit("/", 1)[-1].strip()
    key_type = FlipperFilePath("", name).key_type
    if not name or key_type is None:
        return None
    return FlipperFilePath(key_type.flipper_dir, name)


def _plain_key(fragment: str) -> SaveKey | None:
    path: str | None = None
    content: Pairs = []
    for key, value in _decode_fragment(fragment):
        if key.lower() == "path" and path is None:
            path = value
        elif key.strip() and value.strip():
            content.append((key, value))
    target = _path_in_type_folder(path) if path is not None else None
    if target is None:
        return None
    return SaveKey(target, serialize_fff(content))


def _shared_key(fragment: str) -> SaveSharedKey | None:
    values: dict[str, str] = {}
    for name, value in _decode_fragment(fragment):
        values.setdefault(name, value)
    path, secret, file_id = values.get("path"), values.get("key"), values.get("id")
    if not path or not secret or not file_id:
        return None
    target = _path_in_type_folder(path)
    if target is None:
        return None
    return SaveSharedKey(target, file_id, secret)


def _unwrap_flipperkey(text: str) -> str:
    """``flipperkey:<anything>?<encoded link>[#fragment]`` -> the decoded link."""
    rest = text.split(":", 1)[1]
    query, sep, fragment = rest.partition("#")
    query = query.split("?", 1)[1] if "?" in query else query.lstrip("/")
    if sep and fragment.strip():
        query += "#" + fragment
    return unquote_plus(query)


def _parse_url(text: str) -> DeepLinkAction | None:
    parts = urlsplit(text)
    host = (parts.hostname or "").lower()
    segments = [unquote(s) for s in parts.path.split("/") if s]
    if host in _SHARE_HOSTS:
        if parts.scheme in ("http", "https") and parts.path in ("/s", "/s/") and parts.fragment:
            action: DeepLinkAction | None = _plain_key(parts.fragment)
            if action is not None:
                return action
        if parts.fragment:
            shared = _shared_key(parts.fragment)
            if shared is not None:
                return shared
        if segments == ["o", "mfkey32"]:
            return OpenMfKey32()
        if segments == ["o", "update"]:
            return OpenUpdate()
        return None
    if host in _UPDATER_HOSTS:
        query = parse_qs(parts.query)
        url = (query.get("url") or [""])[0]
        if url:
            channel = (query.get("channel") or [""])[0]
            version = (query.get("version") or [""])[0]
            return WebUpdate(url, f"{channel} {version}")
    if host == _APP_HOST and len(segments) == 2 and segments[0] == "apps" and segments[1]:
        return OpenApp(segments[1])
    return None


def parse(text: str) -> DeepLinkAction | None:
    """Turn a link, or the path of a key file on this computer, into an action (``None`` if unknown)."""
    text = text.strip()
    if not text:
        return None
    scheme = text.split(":", 1)[0].lower() if ":" in text else ""
    if scheme == _FLIPPERKEY:
        return _parse_url(_unwrap_flipperkey(text))
    if scheme in ("http", "https"):
        return _parse_url(text)
    if scheme == "file":
        text = unquote(urlsplit(text).path)
        if len(text) > 2 and text[0] == "/" and text[2] == ":":  # file:///C:/x.nfc
            text = text[1:]
    file = Path(text)
    if KeyType.from_extension(file.suffix.lstrip(".")) is not None and file.is_file():
        return ImportKeyFile(file)
    return None
