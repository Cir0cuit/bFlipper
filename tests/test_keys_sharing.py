"""Share links, AES-128-GCM transfer and deep link parsing (HTTP is mocked)."""

from __future__ import annotations

import base64
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from bflipper.core import deeplink
from bflipper.core.cloud import sharing
from bflipper.core.cloud.sharing import ShareError, UploadRequired
from bflipper.core.keys import FlipperFilePath, KeyType

GATE = FlipperFilePath("subghz", "Gate.sub")
GATE_FILE = b"Filetype: Flipper SubGhz Key File\nVersion: 1\n# comment\nFrequency: 433920000\nKey: 00 95 D5 D4\n"


def mock_client(handler: httpx.MockTransport) -> httpx.Client:
    return httpx.Client(transport=handler)


# ---------------------------------------------------------------------------------------------- links


def test_short_link_matches_android_encoding() -> None:
    link = sharing.short_link(GATE, GATE_FILE)
    assert link == (
        "https://flpr.app/s#path=subghz/Gate.sub&Filetype=Flipper+SubGhz+Key+File&Version=1"
        "&Frequency=433920000&Key=00+95+D5+D4"
    )


def test_encode_query_java_rules() -> None:
    assert sharing.encode_query([("a b", "x/y~z*._-é"), ("blank", " "), (" ", "v")]) == "a+b=x/y%7Ez*._-%C3%A9"


def test_short_link_round_trips_through_deeplink() -> None:
    content = b"Filetype: Flipper NFC device\nUID: 04 A1\nNote: 50% & more+\n"
    path = FlipperFilePath("nfc", "Card.nfc")
    action = deeplink.parse(sharing.short_link(path, content))
    assert action == deeplink.SaveKey(path, content)


def test_content_for_share() -> None:
    assert sharing.content_for_share(KeyType.NFC, b"main", b"shadow") == b"shadow"
    assert sharing.content_for_share(KeyType.NFC, b"main") == b"main"
    assert sharing.content_for_share(KeyType.INFRARED, b"main", b"layout") == b"main"


def test_crypto_link() -> None:
    link = sharing.crypto_link("nfc/My Card.nfc", "abc-_", "c8llvE")
    assert link == "https://flpr.app/sf#path=nfc/My+Card.nfc&key=abc-_&id=c8llvE"


# ---------------------------------------------------------------------------------------------- crypto


def test_encrypt_layout_and_decrypt() -> None:
    raw_key = bytes(range(16))
    body, key = sharing.encrypt(b"secret key file", raw_key)
    assert key == base64.urlsafe_b64encode(raw_key).decode().rstrip("=") and "=" not in key
    assert len(body) == 12 + len(b"secret key file") + 16
    assert AESGCM(raw_key).decrypt(body[:12], body[12:], None) == b"secret key file"
    assert sharing.decrypt(body, key) == b"secret key file"


def test_encrypt_uses_a_fresh_key_and_iv() -> None:
    body1, key1 = sharing.encrypt(b"x")
    body2, key2 = sharing.encrypt(b"x")
    assert key1 != key2 and body1[:12] != body2[:12]
    assert len(base64.urlsafe_b64decode(key1 + "==")) == 16


@pytest.mark.parametrize("key", ["AAAAAAAAAAAAAAAAAAAAAA", "short", "!!!"])
def test_decrypt_rejects_wrong_keys(key: str) -> None:
    body, _ = sharing.encrypt(b"data")
    with pytest.raises(ShareError) as info:
        sharing.decrypt(body, key)
    assert info.value.kind == "invalid"


# ---------------------------------------------------------------------------------------------- transfer


def test_upload_and_download_round_trip() -> None:
    stored: dict[str, bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            assert str(request.url) == "https://transfer.flpr.app/hakuna-matata"
            stored["c8llvE"] = request.content
            return httpx.Response(200, text="https://transfer.flpr.app/c8llvE/hakuna-matata\n")
        assert request.method == "GET"
        file_id = request.url.path.split("/")[1]
        assert request.url.path == f"/{file_id}/hakuna-matata"
        return httpx.Response(200, content=stored[file_id]) if file_id in stored else httpx.Response(404)

    client = mock_client(httpx.MockTransport(handler))
    link = sharing.upload(b"big key file", GATE, client=client)
    assert link.file_id == "c8llvE" and link.path == "subghz/Gate.sub"
    assert b"big key file" not in stored["c8llvE"]  # only ciphertext leaves the computer
    assert link.url == f"https://flpr.app/sf#path=subghz/Gate.sub&key={link.key}&id=c8llvE"

    action = deeplink.parse(link.url)
    assert action == deeplink.SaveSharedKey(GATE, "c8llvE", link.key)
    assert isinstance(action, deeplink.SaveSharedKey)
    assert sharing.download(action.file_id, action.key, client=client) == b"big key file"
    with pytest.raises(ShareError) as info:
        sharing.download("gone", action.key, client=client)
    assert info.value.kind == "expired"


@pytest.mark.parametrize(
    ("response", "kind"),
    [(httpx.Response(500), "server"), (httpx.Response(200, text="nonsense"), "server")],
)
def test_upload_server_errors(response: httpx.Response, kind: str) -> None:
    client = mock_client(httpx.MockTransport(lambda _request: response))
    with pytest.raises(ShareError) as info:
        sharing.upload(b"x", GATE, client=client)
    assert info.value.kind == kind


def test_no_internet() -> None:
    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("name resolution failed", request=request)

    client = mock_client(httpx.MockTransport(offline))
    with pytest.raises(ShareError) as info:
        sharing.download("abc", "AAAAAAAAAAAAAAAAAAAAAA", client=client)
    assert info.value.kind == "no_internet"


def test_download_rejects_odd_ids() -> None:
    with pytest.raises(ShareError):
        sharing.download("../x", "k", client=mock_client(httpx.MockTransport(lambda r: httpx.Response(200))))


def test_make_share_link_prefers_the_short_link() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, text="https://transfer.flpr.app/abc123/hakuna-matata")

    client = mock_client(httpx.MockTransport(handler))
    assert sharing.make_share_link(GATE, GATE_FILE, allow_upload=False, client=client).startswith("https://flpr.app/s#")
    big = GATE_FILE + b"".join(f"RAW_Data: {i} -{i}\n".encode() for i in range(100))
    with pytest.raises(UploadRequired):
        sharing.make_share_link(GATE, big, allow_upload=False, client=client)
    assert calls == []
    link = sharing.make_share_link(GATE, big, allow_upload=True, client=client)
    assert link.startswith("https://flpr.app/sf#path=subghz/Gate.sub&key=") and link.endswith("&id=abc123")
    assert len(calls) == 1


# ---------------------------------------------------------------------------------------------- deep links


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://flpr.app/o/mfkey32", deeplink.OpenMfKey32()),
        ("https://dev.flpr.app/o/update", deeplink.OpenUpdate()),
        ("https://lab.flipper.net/apps/nfc_magic", deeplink.OpenApp("nfc_magic")),
        ("https://lab.flipper.net/apps/nfc_magic?url=https://e.org/f.tgz", deeplink.OpenApp("nfc_magic")),
        # links of the firmware web updaters: bFlipper installs no firmware from a link
        ("https://lab.flipper.net/?url=https%3A%2F%2Fexample.org%2Fx.tgz&channel=release&version=1.5.1", None),
        ("https://my.flipp.dev/?url=https://e.org/f.tgz", None),
        ("flipperkey:?https%3A%2F%2Flab.flipper.net%2F%3Furl%3Dhttps%3A%2F%2Fe.org%2Ff.tgz", None),
        ("https://lab.flipper.net/apps", None),
        ("https://flpr.app/other", None),
        ("https://example.com/s#path=nfc/a.nfc&UID=1", None),
        ("", None),
    ],
)
def test_links(url: str, expected: deeplink.DeepLinkAction | None) -> None:
    assert deeplink.parse(url) == expected


def test_plain_link_folder_comes_from_the_extension() -> None:
    action = deeplink.parse("https://flpr.app/s/#path=sub/../../evil/Gate.sub&Key=01")
    assert action == deeplink.SaveKey(GATE, b"Key: 01\n")
    assert deeplink.parse("https://flpr.app/s#path=x/readme.txt&A=1") is None
    assert deeplink.parse("https://flpr.app/s#Key=01") is None


def test_first_path_wins_and_blank_pairs_are_dropped() -> None:
    action = deeplink.parse("https://flpr.app/s#PATH=nfc/A.nfc&path=nfc/B.nfc&UID=&Version=4")
    assert action == deeplink.SaveKey(FlipperFilePath("nfc", "A.nfc"), b"path: nfc/B.nfc\nVersion: 4\n")


def test_shared_link_needs_all_parts() -> None:
    assert deeplink.parse("https://flpr.app/sf#path=nfc/A.nfc&key=k") is None
    assert deeplink.parse("https://flpr.app/sf#path=nfc/A.nfc&key=k&id=x") == deeplink.SaveSharedKey(
        FlipperFilePath("nfc", "A.nfc"), "x", "k"
    )


def test_flipperkey_scheme() -> None:
    inner = sharing.short_link(GATE, b"Key: 01\n")
    assert deeplink.parse("flipperkey:?" + quote(inner, safe="")) == deeplink.SaveKey(GATE, b"Key: 01\n")
    assert deeplink.parse("flipperkey://" + quote("https://flpr.app/o/mfkey32", safe="")) == deeplink.OpenMfKey32()


def test_key_files_from_disk(tmp_path: Path) -> None:
    file = tmp_path / "Gate.sub"
    file.write_bytes(GATE_FILE)
    assert deeplink.parse(str(file)) == deeplink.ImportKeyFile(file)
    assert deeplink.parse(file.as_uri()) == deeplink.ImportKeyFile(file)
    assert deeplink.parse(str(tmp_path / "missing.sub")) is None
    other = tmp_path / "notes.txt"
    other.write_text("x")
    assert deeplink.parse(str(other)) is None
