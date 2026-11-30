"""Share keys as links: plain ``flpr.app/s`` links and encrypted ``flpr.app/sf`` uploads.

Port of the Android app (MIT): ``components/keyparser/impl/.../parsers/url/FFFUrlEncoder.kt``,
``FFFUrlDecoder.kt``, ``KeyParserImpl.kt`` (link building) and
``components/share/cryptostorage`` (AES-128-GCM upload to ``transfer.flpr.app``), see
``research/features-keys.md`` §7 and ``research/cloud-apis.md`` §5-6.

* Short link: ``https://flpr.app/s#path=<folder/name>&<Key>=<Value>...``, used when it is at most
  256 characters. No server sees the key: the data sits in the URL fragment.
* Long link: the file is encrypted with a fresh AES-128 key (12-byte IV, 16-byte tag), sent with
  ``PUT https://transfer.flpr.app/hakuna-matata``, and shared as
  ``https://flpr.app/sf#path=..&key=<base64url key>&id=<file id>``. The key never leaves the
  link. The upload sends data to a third party, so it only happens when the caller passes
  ``allow_upload=True`` after the user chose it.

Differences from the Android app, all deliberate:

* the short link and the upload carry the same content: an NFC key's ``.shd`` dump when it
  has one (Android uses the ``.shd`` only for uploads); an Infrared key always shares its
  ``.ir`` (Android uploads the ``.irui`` layout under the ``.ir`` name);
* the whole download is decrypted at once (Android decrypts per received packet).

No Qt here. Network calls block; run them from ``NetPool``.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from bflipper import __version__
from bflipper.core.keys.fff import parse_fff
from bflipper.core.keys.types import FlipperFilePath, KeyType

__all__ = [
    "LINK_HOST",
    "SHORT_LINK_SIZE",
    "TRANSFER_URL",
    "CryptoLink",
    "ShareError",
    "UploadRequired",
    "content_for_share",
    "crypto_link",
    "decrypt",
    "download",
    "encode_query",
    "encrypt",
    "make_share_link",
    "short_link",
    "upload",
]

LINK_HOST = "flpr.app"
#: Longest plain link that is shared as is (``UploaderViewModel.SHORT_LINK_SIZE``).
SHORT_LINK_SIZE = 256
TRANSFER_URL = "https://transfer.flpr.app/"
_STORAGE_NAME = "hakuna-matata"
_IV_LENGTH = 12
_KEY_BYTES = 16
_JAVA_SAFE = frozenset(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-*_")


class ShareError(Exception):
    """Sharing or receiving failed. ``kind`` is one of ``"no_internet"``, ``"server"``,
    ``"expired"``, ``"invalid"``; the message is short and meant for the user."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class UploadRequired(ShareError):
    """The key is too big for a plain link; sharing needs the encrypted upload."""

    def __init__(self) -> None:
        super().__init__("upload", "This key is too big for a plain link. Share it with an encrypted upload instead.")


# ---------------------------------------------------------------------------------------------- links


def _java_url_encode(text: str) -> str:
    """``java.net.URLEncoder.encode(text, "UTF-8")``: space becomes ``+``, only ``A-Za-z0-9.-*_`` stay."""
    out = []
    for byte in text.encode("utf-8"):
        if byte in _JAVA_SAFE:
            out.append(chr(byte))
        elif byte == 0x20:
            out.append("+")
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def encode_query(pairs: list[tuple[str, str]]) -> str:
    """``FFFUrlEncoder.encodeQuery``: drop blank pairs, trim, URL-encode, keep ``/`` readable."""
    parts = []
    for key, value in pairs:
        if not key.strip() or not value.strip():
            continue
        encoded_value = _java_url_encode(value.strip()).replace("%2F", "/")
        parts.append(f"{_java_url_encode(key.strip())}={encoded_value}")
    return "&".join(parts)


def content_for_share(key_type: KeyType, main: bytes, shadow: bytes | None = None) -> bytes:
    """The bytes to share: an NFC key's ``.shd`` dump if it has one, else the main file."""
    if key_type is KeyType.NFC and shadow is not None:
        return shadow
    return main


def short_link(path: FlipperFilePath, content: bytes) -> str:
    """``https://flpr.app/s#path=<folder/name>&<Key>=<Value>...`` (comments and blank values are lost)."""
    query = encode_query([("path", path.path_to_key), *parse_fff(content)])
    return f"https://{LINK_HOST}/s#{query}"


@dataclass(frozen=True)
class CryptoLink:
    """The parts of an encrypted share link."""

    path: str
    key: str
    file_id: str

    @property
    def url(self) -> str:
        """``https://flpr.app/sf#path=..&key=..&id=..``."""
        return crypto_link(self.path, self.key, self.file_id)


def crypto_link(path_to_key: str, key: str, file_id: str) -> str:
    """``KeyParserImpl.cryptoKeyDataToUri``."""
    query = encode_query([("path", path_to_key), ("key", key), ("id", file_id)])
    return f"https://{LINK_HOST}/sf#{query}"


# ---------------------------------------------------------------------------------------------- crypto


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def encrypt(data: bytes, key: bytes | None = None) -> tuple[bytes, str]:
    """AES-128-GCM: return ``(IV || ciphertext || tag, base64url key without padding)``."""
    key = key if key is not None else AESGCM.generate_key(bit_length=128)
    iv = os.urandom(_IV_LENGTH)
    return iv + AESGCM(key).encrypt(iv, data, None), _b64url(key)


def decrypt(body: bytes, key: str) -> bytes:
    """Inverse of :func:`encrypt`.

    Raises:
        ShareError: ``"invalid"`` for a wrong key or damaged data.
    """
    try:
        raw_key = _b64url_decode(key)
        if len(raw_key) != _KEY_BYTES or len(body) < _IV_LENGTH + 16:
            raise ValueError("bad key or body length")
        return AESGCM(raw_key).decrypt(body[:_IV_LENGTH], body[_IV_LENGTH:], None)
    except (InvalidTag, ValueError) as exc:
        raise ShareError("invalid", "The shared key cannot be opened. The link may be damaged.") from exc


# ---------------------------------------------------------------------------------------------- transfer


def _client(client: httpx.Client | None) -> httpx.Client:
    return client or httpx.Client(timeout=30.0, headers={"User-Agent": f"bFlipper/{__version__}"})


def _network_error(exc: httpx.HTTPError) -> ShareError:
    if isinstance(exc, httpx.ConnectError):
        return ShareError("no_internet", "No internet connection.")
    return ShareError("server", "Can't connect to the server.")


def upload(data: bytes, path: FlipperFilePath, *, client: httpx.Client | None = None) -> CryptoLink:
    """Encrypt ``data``, upload it to transfer.flpr.app and return the ``/sf`` link parts.

    Raises:
        ShareError: ``"no_internet"`` or ``"server"``.
    """
    body, key = encrypt(data)
    http = _client(client)
    try:
        response = http.put(
            TRANSFER_URL + _STORAGE_NAME, content=body, headers={"Content-Type": "application/octet-stream"}
        )
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    finally:
        if client is None:
            http.close()
    if response.status_code != 200:
        raise ShareError("server", "Can't connect to the server.")
    # https://transfer.flpr.app/c8llvE/hakuna-matata -> c8llvE
    segments = response.text.strip().rstrip("/").split("/")
    if len(segments) < 2 or not segments[-2]:
        raise ShareError("server", "Can't connect to the server.")
    return CryptoLink(path.path_to_key, key, segments[-2])


def download(file_id: str, key: str, *, client: httpx.Client | None = None) -> bytes:
    """Fetch and decrypt a shared file (``GET https://transfer.flpr.app/<id>/hakuna-matata``).

    Raises:
        ShareError: ``"expired"`` (404), ``"no_internet"``, ``"server"`` or ``"invalid"``.
    """
    if not file_id or "/" in file_id or file_id in (".", ".."):
        raise ShareError("invalid", "The link is not a valid key link.")
    http = _client(client)
    try:
        response = http.get(f"{TRANSFER_URL}{file_id}/{_STORAGE_NAME}")
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    finally:
        if client is None:
            http.close()
    if response.status_code == 404:
        raise ShareError("expired", "The link has expired.")
    if response.status_code != 200:
        raise ShareError("server", "Can't connect to the server.")
    return decrypt(response.content, key)


def make_share_link(
    path: FlipperFilePath, content: bytes, *, allow_upload: bool, client: httpx.Client | None = None
) -> str:
    """The link to share a key: the plain link if it fits in 256 characters, else an encrypted upload.

    Raises:
        UploadRequired: the plain link is too long and ``allow_upload`` is ``False``.
        ShareError: the upload failed.
    """
    link = short_link(path, content)
    if len(link) <= SHORT_LINK_SIZE:
        return link
    if not allow_upload:
        raise UploadRequired()
    return upload(content, path, client=client).url
