"""Installed apps, install, update, uninstall and open against the fake Flipper."""

from __future__ import annotations

import base64
import dataclasses
import functools
import hashlib
import json
import struct
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from helpers import USB, Recorder

from bflipper.core import apps
from bflipper.core.apps import AppState, FapPackage, Manifest, NoSdCard
from bflipper.core.cloud.catalog import (
    ApiVersion,
    AppShort,
    AppVersion,
    BuildState,
    CatalogClient,
    Category,
    FirmwareNotSupported,
    Target,
)
from bflipper.core.connection import ConnectionState
from bflipper.core.device_service import DeviceService, ServiceEvents
from bflipper.core.emulate import FlipperBusy
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, RpcError
from bflipper.flipper.proto import flipper_pb2
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import FirmwareProfile

API = ApiVersion(87, 1)
F7 = Target("f7", API)
WHEN = datetime(2026, 1, 1, tzinfo=UTC)
FAP = b"\x7fELF" + bytes(range(256)) * 8  # 2052 bytes: several 512-byte parts
FAP_SHA = hashlib.sha256(FAP).hexdigest()
ICON = b"\x89PNG fake icon"
ICON_B64 = base64.b64encode(ICON).decode()
GAMES = Category("cat-games", "Games", 7, "#FF8200", "https://x/games.svg", 3)

SNAKE_FIM = (
    "Filetype: Flipper Application Installation Manifest\n"
    "Version: 1\n"
    "Full Name: Snake 2.0\n"
    f"Icon: {ICON_B64}\n"
    "Version Build API: 87.1\n"
    "UID: app-snake\n"
    "Version UID: ver-2\n"
    "Path: /ext/apps/Games/snake20.fap\n"
).encode()


def make_app(
    *,
    version: str = "ver-2",
    target: Target | None = F7,
    sha: str | None = FAP_SHA,
    sdk: ApiVersion | None = API,
    state: BuildState = BuildState.READY,
) -> AppShort:
    return AppShort(
        id="app-snake",
        alias="snake20",
        name="Snake 2.0",
        short_description="Snake",
        author="me",
        icon_url="https://x/icon.png",
        screenshots=(),
        category=GAMES,
        version=AppVersion(version, "2.4", state, sdk, sha, target),
        created_at=WHEN,
        updated_at=WHEN,
    )


class Catalog:
    """A catalog server for installs: serves the .fap, the icon and a detail answer."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.icon_status = 200
        self.detail_api = "87.0"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/build/compatible"):
            return httpx.Response(200, content=FAP, headers={"content-length": str(len(FAP))})
        if path == "/icon.png":
            return httpx.Response(self.icon_status, content=ICON)
        if path == "/api/v0/0/category":
            return httpx.Response(
                200,
                json=[
                    {
                        "_id": "cat-games",
                        "priority": 7,
                        "name": "Games",
                        "color": "FF8200",
                        "icon_uri": "",
                        "applications": 3,
                    }
                ],
            )
        if path == "/api/v0/0/application/app-snake":
            return httpx.Response(
                200,
                json={
                    "_id": "app-snake",
                    "created_at": 1,
                    "updated_at": 2,
                    "category_id": "cat-games",
                    "alias": "snake20",
                    "current_version": {
                        "_id": "ver-2",
                        "status": "READY",
                        "name": "Snake 2.0",
                        "version": "2.4",
                        "current_build": {"sdk": {"api": self.detail_api}},
                        "links": {},
                    },
                },
            )
        return httpx.Response(404)


@pytest.fixture
def server() -> Catalog:
    return Catalog()


@pytest.fixture
def catalog(server: Catalog) -> CatalogClient:
    return CatalogClient(client=httpx.Client(transport=httpx.MockTransport(server)))


@pytest.fixture
def device(fake: Any) -> Iterator[FlipperDevice]:
    dev = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
    try:
        yield dev
    finally:
        dev.close()


def ctx(progress: Recorder | None = None, cancel: threading.Event | None = None) -> JobContext:
    return JobContext(cancel or threading.Event(), (lambda d, t: progress((d, t))) if progress else None)


def put(fake: Any, path: str, data: bytes) -> None:
    """Create a file (and its folders) on the fake."""
    parts = path.split("/")
    for depth in range(3, len(parts)):
        fake.fs.setdefault("/".join(parts[:depth]), None)
    fake.fs[path] = data


def rpc_count(fake: Any, kind: str) -> int:
    return sum(1 for r in fake.rpc_requests if r.WhichOneof("content") == kind)


# ---------------------------------------------------------------------------------------------- manifest


def test_manifest_encode_matches_android_order() -> None:
    manifest = Manifest(
        "snake20", "app-snake", "ver-2", "/ext/apps/Games/snake20.fap", "Snake 2.0", ICON_B64, ApiVersion(87, 1)
    )
    assert manifest.encode() == SNAKE_FIM
    dev = Manifest("a", "u", "v", "/ext/apps/Tools/a.fap", "A", dev_catalog=True).encode().decode()
    assert dev == (
        "Filetype: Flipper Application Installation Manifest\nVersion: 1\nFull Name: A\nUID: u\n"
        "Version UID: v\nPath: /ext/apps/Tools/a.fap\nDevCatalog: true\n"
    )


def test_manifest_parse_round_trip() -> None:
    manifest = Manifest.parse(SNAKE_FIM, "snake20.fim")
    assert manifest == Manifest(
        "snake20", "app-snake", "ver-2", "/ext/apps/Games/snake20.fap", "Snake 2.0", ICON_B64, ApiVersion(87, 1), False
    )
    assert manifest is not None
    assert manifest.file_path == "/ext/apps_manifests/snake20.fim"
    assert manifest.category == "Games"
    assert manifest.icon_png == ICON


def test_manifest_parse_like_flipper_file_format() -> None:
    text = (
        b"# comment: ignored\r\nUID: u1\r\nVersion UID:   v1  \r\nPath: /ext/apps/USB/x.fap\r\n"
        b"Full Name:\r\nIcon: not base64!\r\nVersion Build API: junk\r\nDevCatalog: TRUE\r\nUID: u2\r\n"
    )
    manifest = Manifest.parse(text, "/ext/apps_manifests/my.app.fim")
    assert manifest is not None
    assert (manifest.alias, manifest.uid, manifest.version_uid) == ("my.app", "u2", "v1")
    assert manifest.full_name == "my.app"  # blank value is skipped, the alias is the default
    assert manifest.sdk_api is None
    assert manifest.dev_catalog is False  # strict "true" only
    assert manifest.icon_png is None


@pytest.mark.parametrize("missing", ["UID", "Version UID", "Path"])
def test_manifest_without_required_key_is_ignored(missing: str) -> None:
    lines = [line for line in SNAKE_FIM.decode().splitlines() if not line.startswith(missing + ":")]
    assert Manifest.parse("\n".join(lines).encode(), "snake20.fim") is None


# ---------------------------------------------------------------------------------------------- states


def installed(version_uid: str = "ver-2", sdk: ApiVersion | None = API) -> Manifest:
    return Manifest("snake20", "app-snake", version_uid, "/ext/apps/Games/snake20.fap", "Snake 2.0", None, sdk)


@pytest.mark.parametrize(
    ("manifest", "target", "state", "expected"),
    [
        (None, None, BuildState.READY, AppState.NOT_CONNECTED),
        (installed(), None, BuildState.READY, AppState.NOT_CONNECTED),
        (None, Target("f7", None), BuildState.READY, AppState.FLIPPER_OUTDATED),
        (None, F7, BuildState.READY, AppState.READY_TO_INSTALL),
        (None, F7, BuildState.BUILD_RUNNING, AppState.BUILD_RUNNING),
        (None, F7, BuildState.UNSUPPORTED_APP, AppState.UNSUPPORTED_APP),
        (None, F7, BuildState.FLIPPER_OUTDATED, AppState.FLIPPER_OUTDATED),
        (None, F7, BuildState.UNSUPPORTED_SDK, AppState.UNSUPPORTED_SDK),
        (installed(), F7, BuildState.READY, AppState.INSTALLED),
        (installed("ver-1"), F7, BuildState.READY, AppState.READY_TO_UPDATE),
        (installed("ver-1"), F7, BuildState.BUILD_RUNNING, AppState.INSTALLED),
        (installed(sdk=None), F7, BuildState.READY, AppState.READY_TO_UPDATE),
        (installed(sdk=ApiVersion(86, 0)), F7, BuildState.READY, AppState.READY_TO_UPDATE),
        (installed(sdk=ApiVersion(87, 2)), F7, BuildState.READY, AppState.READY_TO_UPDATE),
        (installed(sdk=ApiVersion(87, 0)), F7, BuildState.READY, AppState.INSTALLED),
    ],
)
def test_app_state(manifest: Manifest | None, target: Target | None, state: BuildState, expected: AppState) -> None:
    assert apps.app_state(make_app(state=state).version, manifest, target) is expected


def test_find_updates() -> None:
    other = Manifest("x", "app-other", "v", "/ext/apps/Tools/x.fap", "X")
    current = make_app()
    assert apps.find_updates([installed(), other], [current], F7) == []
    old = installed("ver-1")
    assert apps.find_updates([old, other], [current], F7) == [(old, current)]


# ---------------------------------------------------------------------------------------------- reading


def test_read_target(device: FlipperDevice) -> None:
    assert apps.read_target(device) == F7


def test_read_target_without_property_get(device: FlipperDevice, monkeypatch: pytest.MonkeyPatch) -> None:
    def old_firmware(_key: str) -> dict[str, str]:
        raise RpcError(flipper_pb2.ERROR_NOT_IMPLEMENTED)

    monkeypatch.setattr(device, "property_get", old_firmware)
    assert apps.read_target(device) == Target("f7", None)


def test_load_installed(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    put(fake, "/ext/apps/Games/snake20.fap", FAP)
    put(fake, "/ext/apps_manifests/snake20.fim", SNAKE_FIM)
    gone = SNAKE_FIM.replace(b"snake20.fap", b"gone.fap").replace(b"app-snake", b"app-gone")
    fake.fs["/ext/apps_manifests/gone.fim"] = gone  # .fap missing
    dev = SNAKE_FIM.replace(b"app-snake", b"app-dev") + b"DevCatalog: true\n"
    fake.fs["/ext/apps_manifests/dev.fim"] = dev
    fake.fs["/ext/apps_manifests/.hidden.fim"] = SNAKE_FIM
    fake.fs["/ext/apps_manifests/notes.txt"] = SNAKE_FIM
    fake.fs["/ext/apps_manifests/broken.fim"] = b"Filetype: nothing useful\n"
    fake.fs["/ext/apps_manifests/folder.fim"] = None
    cache = tmp_path / "cache"
    progress = Recorder()

    result = apps.load_installed(device, ctx(progress), cache=cache)

    assert [m.uid for m in result] == ["app-snake"]
    assert progress.items[-1] == (4, 4)  # broken, dev, gone, snake20
    assert sorted(p.name for p in cache.iterdir()) == [hashlib.md5(SNAKE_FIM).hexdigest()]
    assert [m.uid for m in apps.load_installed(device, ctx(), dev_catalog=True, cache=cache)] == ["app-dev"]


def test_load_installed_uses_the_cache(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    put(fake, "/ext/apps/Games/snake20.fap", FAP)
    put(fake, "/ext/apps_manifests/snake20.fim", SNAKE_FIM)
    cache = tmp_path / "cache"
    (cache).mkdir()
    (cache / "stale").write_bytes(b"old")
    apps.load_installed(device, ctx(), cache=cache)
    reads = rpc_count(fake, "storage_read_request")
    assert reads == 1
    again = apps.load_installed(device, ctx(), cache=cache)
    assert [m.uid for m in again] == ["app-snake"]
    assert rpc_count(fake, "storage_read_request") == reads  # served from the cache
    assert not (cache / "stale").exists()


def test_load_installed_default_cache_folder(device: FlipperDevice, fake: Any, bflipper_home: Path) -> None:
    put(fake, "/ext/apps/Games/snake20.fap", FAP)
    put(fake, "/ext/apps_manifests/snake20.fim", SNAKE_FIM)
    apps.load_installed(device, ctx())
    assert (bflipper_home / "cache" / "fap_manifests" / hashlib.md5(SNAKE_FIM).hexdigest()).is_file()


def test_load_installed_md5_fallback(
    device: FlipperDevice, fake: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(fake, "/ext/apps/Games/snake20.fap", FAP)
    put(fake, "/ext/apps_manifests/snake20.fim", SNAKE_FIM)
    real_list = device.storage_list

    def list_without_md5(path: str, **kw: Any) -> list[dict[str, Any]]:  # protobuf < 0.20
        return [{k: v for k, v in e.items() if k != "md5"} for e in real_list(path, **kw)]

    monkeypatch.setattr(device, "storage_list", list_without_md5)
    assert [m.uid for m in apps.load_installed(device, ctx(), cache=tmp_path)] == ["app-snake"]
    assert rpc_count(fake, "storage_md5sum_request") == 1


def test_load_installed_without_manifest_folder(device: FlipperDevice, tmp_path: Path) -> None:
    assert apps.load_installed(device, ctx(), cache=tmp_path) == []


def test_load_installed_without_sd_card(device: FlipperDevice, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def no_sd(_path: str = "/ext") -> dict[str, int]:
        raise RpcError(flipper_pb2.ERROR_STORAGE_NOT_READY)

    monkeypatch.setattr(device, "storage_info", no_sd)
    with pytest.raises(NoSdCard):
        apps.load_installed(device, ctx(), cache=tmp_path)


def test_load_installed_cancel(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    put(fake, "/ext/apps_manifests/snake20.fim", SNAKE_FIM)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(FlipperCancelled):
        apps.load_installed(device, ctx(cancel=cancel), cache=tmp_path)


# ---------------------------------------------------------------------------------------------- install


def test_install(device: FlipperDevice, fake: Any, catalog: CatalogClient, server: Catalog) -> None:
    progress = Recorder()
    manifest = apps.install(device, ctx(progress), catalog=catalog, app=make_app())

    assert fake.fs["/ext/apps/Games/snake20.fap"] == FAP
    assert fake.fs["/ext/apps_manifests/snake20.fim"] == SNAKE_FIM
    assert manifest == Manifest.parse(SNAKE_FIM, "snake20.fim")
    assert "/ext/.tmp/bflipper/tmp.fap" not in fake.fs and "/ext/.tmp/bflipper/tmp.fim" not in fake.fs
    download = next(r for r in server.requests if r.url.path.endswith("/build/compatible"))
    assert download.url.path == "/api/v0/0/application/version/ver-2/build/compatible"
    assert dict(download.url.params) == {"target": "f7", "api": "87.1"}
    assert not any(r.url.path.startswith("/api/v0/0/application/app-") for r in server.requests)  # sdk known
    values = [done for done, _ in progress.items]
    assert values == sorted(values) and values[-1] == 1000
    assert all(total == 1000 for _, total in progress.items)
    assert any(v == 100 for v in values) and any(100 < v <= 990 for v in values)


def test_install_from_a_list_fetched_for_another_target(
    device: FlipperDevice, fake: Any, catalog: CatalogClient, server: Catalog
) -> None:
    app = make_app(target=None, sha="00" * 32, sdk=ApiVersion(86, 0))  # hash and sdk are not ours
    manifest = apps.install(device, ctx(), catalog=catalog, app=app)
    assert fake.fs["/ext/apps/Games/snake20.fap"] == FAP  # hash of another build was not checked
    assert manifest.sdk_api == ApiVersion(87, 0)  # from a fresh detail request
    assert any(r.url.path == "/api/v0/0/application/app-snake" for r in server.requests)


def test_install_sdk_falls_back_to_the_flipper_api(
    device: FlipperDevice, catalog: CatalogClient, server: Catalog
) -> None:
    server.detail_api = ""
    manifest = apps.install(device, ctx(), catalog=catalog, app=make_app(target=None, sha=None))
    assert manifest.sdk_api == ApiVersion(87, 1)


def test_install_without_icon(device: FlipperDevice, fake: Any, catalog: CatalogClient, server: Catalog) -> None:
    server.icon_status = 500
    manifest = apps.install(device, ctx(), catalog=catalog, app=make_app())
    assert manifest.icon_base64 is None
    assert b"Icon:" not in fake.fs["/ext/apps_manifests/snake20.fim"]


def test_update_keeps_path_alias_and_old_icon(
    device: FlipperDevice, fake: Any, catalog: CatalogClient, server: Catalog
) -> None:
    put(fake, "/ext/apps/Old/legacy.fap", b"old build")
    previous = Manifest("legacy", "app-snake", "ver-1", "/ext/apps/Old/legacy.fap", "Old name", "T0xE", None, True)
    put(fake, previous.file_path, previous.encode())
    server.icon_status = 404

    manifest = apps.install(device, ctx(), catalog=catalog, app=make_app(), previous=previous)

    assert manifest == Manifest(
        "legacy", "app-snake", "ver-2", "/ext/apps/Old/legacy.fap", "Snake 2.0", "T0xE", ApiVersion(87, 1), True
    )
    assert fake.fs["/ext/apps/Old/legacy.fap"] == FAP
    assert fake.fs["/ext/apps_manifests/legacy.fim"] == manifest.encode()
    assert "/ext/apps/Games/snake20.fap" not in fake.fs


def test_install_replaces_an_existing_install(device: FlipperDevice, fake: Any, catalog: CatalogClient) -> None:
    put(fake, "/ext/apps/Games/snake20.fap", b"old")
    put(fake, "/ext/apps_manifests/snake20.fim", b"old manifest")
    apps.install(device, ctx(), catalog=catalog, app=make_app())
    assert fake.fs["/ext/apps/Games/snake20.fap"] == FAP
    assert fake.fs["/ext/apps_manifests/snake20.fim"] == SNAKE_FIM


def test_install_on_outdated_firmware(
    device: FlipperDevice, catalog: CatalogClient, monkeypatch: pytest.MonkeyPatch, server: Catalog
) -> None:
    monkeypatch.setattr(device, "property_get", lambda _key: {"firmware.target": "7"})
    with pytest.raises(FirmwareNotSupported):
        apps.install(device, ctx(), catalog=catalog, app=make_app())
    assert server.requests == []


def test_install_package_on_old_protobuf_deletes_first(
    device: FlipperDevice, fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(fake, "/ext/apps/Games/snake20.fap", b"old")
    put(fake, "/ext/apps_manifests/snake20.fim", b"old manifest")
    deleted: list[str] = []
    real_delete = device.storage_delete

    def spy_delete(path: str, **kw: Any) -> None:
        deleted.append(path)
        real_delete(path, **kw)

    monkeypatch.setattr(device, "protobuf_version", lambda: (0, 16))
    monkeypatch.setattr(device, "storage_delete", spy_delete)
    package = FapPackage(installed(), FAP)
    apps.install_package(device, ctx(), package)
    assert deleted == ["/ext/apps/Games/snake20.fap", "/ext/apps_manifests/snake20.fim"]
    assert fake.fs["/ext/apps/Games/snake20.fap"] == FAP


def test_install_package_cancelled_before_the_move(device: FlipperDevice, fake: Any) -> None:
    cancel = threading.Event()
    job = JobContext(cancel, lambda _d, _t: cancel.set())  # cancel while the .fap uploads
    with pytest.raises(FlipperCancelled):
        apps.install_package(device, job, FapPackage(installed(), FAP))
    assert "/ext/apps/Games/snake20.fap" not in fake.fs
    assert "/ext/apps_manifests/snake20.fim" not in fake.fs


def test_moves_ignore_the_cancel_flag(device: FlipperDevice, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cancel = threading.Event()
    device.transport.cancel_event = cancel
    real_rename = device.storage_rename
    seen: list[threading.Event | None] = []

    def rename(old: str, new: str, **kw: Any) -> None:
        seen.append(device.transport.cancel_event)
        cancel.set()  # a cancel arriving between the two moves
        real_rename(old, new, **kw)

    monkeypatch.setattr(device, "storage_rename", rename)
    apps.install_package(device, JobContext(cancel, None), FapPackage(installed(), FAP))
    assert len(seen) == 2 and all(e is not cancel for e in seen)
    assert device.transport.cancel_event is cancel
    assert fake.fs["/ext/apps_manifests/snake20.fim"] == installed().encode()


def test_install_package_keeps_a_bundled_fap_without_a_backup(device: FlipperDevice, fake: Any) -> None:
    put(fake, "/ext/apps/Games/snake20.fap", b"firmware build")
    with pytest.raises(apps.AppExists):
        apps.install_package(device, ctx(), FapPackage(installed(), FAP))
    assert fake.fs["/ext/apps/Games/snake20.fap"] == b"firmware build"
    assert "/ext/apps_manifests/snake20.fim" not in fake.fs


def test_bundled_fap_is_backed_up_and_restored(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    put(fake, "/ext/apps/Games/snake20.fap", b"firmware build")
    backup = apps.backup_file("uid:1234", "/ext/apps/Games/snake20.fap", tmp_path)
    assert backup == tmp_path / "uid_1234" / "ext" / "apps" / "games" / "snake20.fap"
    apps.install_package(device, ctx(), FapPackage(installed(), FAP), backup=backup)
    assert fake.fs["/ext/apps/Games/snake20.fap"] == FAP and backup.read_bytes() == b"firmware build"

    apps.install_package(device, ctx(), FapPackage(installed(), FAP + b"2"), backup=backup)  # an update
    assert backup.read_bytes() == b"firmware build"

    assert apps.uninstall(device, ctx(), installed(), backup=backup) is True
    assert fake.fs["/ext/apps/Games/snake20.fap"] == b"firmware build"
    assert "/ext/apps_manifests/snake20.fim" not in fake.fs
    assert not backup.exists()
    assert apps.uninstall(device, ctx(), installed(), backup=backup) is False  # no backup: plain delete


def test_failed_restore_keeps_the_app_and_the_backup(
    device: FlipperDevice, fake: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(fake, "/ext/apps/Games/snake20.fap", FAP)
    put(fake, "/ext/apps_manifests/snake20.fim", SNAKE_FIM)
    backup = tmp_path / "snake20.fap"
    backup.write_bytes(b"firmware build")

    def denied(*_args: Any, **_kw: Any) -> None:
        raise RpcError(flipper_pb2.ERROR_STORAGE_DENIED)

    monkeypatch.setattr(device, "storage_rename", denied)
    with pytest.raises(RpcError):
        apps.uninstall(device, ctx(), installed(), backup=backup)
    assert fake.fs["/ext/apps_manifests/snake20.fim"] == SNAKE_FIM and backup.is_file()


# After a firmware update: it unpacks the firmware's own .fap files again and leaves the manifests alone.

SNAKE = "/ext/apps/Games/snake20.fap"
SNAKE_MANIFEST = "/ext/apps_manifests/snake20.fim"


def fap_for(major: int, minor: int, content: bytes = b"") -> bytes:
    """A .fap with the start of a real manifest (``application_manifest.h``)."""
    return b"\x7fELF" + b"\0" * 60 + struct.pack("<IIHHH", 0x52474448, 1, minor, major, 7) + content


@pytest.fixture
def replaced(device: FlipperDevice, fake: Any, tmp_path: Path) -> Path:
    """The catalog's Snake replaced the firmware's one, built for API 87.1; returns the backup."""
    put(fake, SNAKE, fap_for(87, 1, b"firmware"))
    backup = tmp_path / "snake20.fap"
    apps.install_package(device, ctx(), FapPackage(installed(), FAP), backup=backup)
    return backup


def test_an_app_the_firmware_update_brought_back_is_kept(device: FlipperDevice, fake: Any, replaced: Path) -> None:
    new = fap_for(87, 3, b"newer firmware")
    fake.fs[SNAKE] = new
    assert apps.uninstall(device, ctx(), installed(), backup=replaced) is True
    assert fake.fs[SNAKE] == new and SNAKE_MANIFEST not in fake.fs
    assert list(replaced.parent.iterdir()) == []  # neither the backup nor its record is left


def test_a_backup_for_another_api_is_not_put_back(
    device: FlipperDevice, fake: Any, replaced: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(apps, "read_target", lambda _device: Target("f7", ApiVersion(88, 0)))
    assert apps.backup_outdated(replaced, Target("f7", ApiVersion(88, 0)))
    assert not apps.backup_outdated(replaced, Target("f7", ApiVersion(87, 9)))
    assert apps.uninstall(device, ctx(), installed(), backup=replaced) is False
    assert SNAKE not in fake.fs and SNAKE_MANIFEST not in fake.fs and not replaced.exists()


def test_a_backup_of_an_earlier_bflipper_has_no_record(
    device: FlipperDevice, fake: Any, replaced: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = replaced.read_bytes()
    replaced.with_name(replaced.name + ".json").unlink()
    fake.fs[SNAKE] = b"nobody knows whose this is"
    assert apps.uninstall(device, ctx(), installed(), backup=replaced) is True  # as before
    assert fake.fs[SNAKE] == old
    # Its API is in the file itself, so an outdated one is known without a record.
    put(fake, SNAKE_MANIFEST, SNAKE_FIM)
    replaced.write_bytes(old)
    monkeypatch.setattr(apps, "read_target", lambda _device: Target("f7", ApiVersion(88, 0)))
    assert apps.uninstall(device, ctx(), installed(), backup=replaced) is False


def test_an_update_by_the_mobile_app_is_not_taken_for_the_firmwares(
    device: FlipperDevice, fake: Any, replaced: Path
) -> None:
    phone = dataclasses.replace(installed(), version_uid="ver-3")
    fake.fs[SNAKE], fake.fs[SNAKE_MANIFEST] = FAP + b"3", phone.encode()
    assert apps.uninstall(device, ctx(), phone, backup=replaced) is True
    assert fake.fs[SNAKE] == fap_for(87, 1, b"firmware")


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "old record"])
def test_a_rebuild_of_the_same_version_by_the_mobile_app_is_the_catalogs(
    device: FlipperDevice, fake: Any, replaced: Path, monkeypatch: pytest.MonkeyPatch, recorded: bool
) -> None:
    """The catalog builds a version again for a new API and keeps its id."""
    rebuilt = dataclasses.replace(installed(), sdk_api=ApiVersion(88, 0))
    fake.fs[SNAKE], fake.fs[SNAKE_MANIFEST] = fap_for(88, 0, b"catalog"), rebuilt.encode()
    monkeypatch.setattr(apps, "read_target", lambda _device: Target("f7", ApiVersion(88, 0)))
    if not recorded:  # one of an earlier bFlipper has no API: then the content decides, as before
        record = replaced.with_name(replaced.name + ".json")
        record.write_text(json.dumps({k: v for k, v in json.loads(record.read_text()).items() if k != "sdk_api"}))
    assert apps.uninstall(device, ctx(), rebuilt, backup=replaced) is not recorded
    assert (SNAKE in fake.fs) is not recorded and SNAKE_MANIFEST not in fake.fs and not replaced.exists()


def test_updating_an_app_after_a_firmware_update_renews_the_backup(
    device: FlipperDevice, fake: Any, replaced: Path
) -> None:
    new = fap_for(87, 3, b"newer firmware")
    fake.fs[SNAKE] = new
    update = dataclasses.replace(installed(), version_uid="ver-3")
    apps.install_package(device, ctx(), FapPackage(update, FAP + b"3"), backup=replaced)
    assert replaced.read_bytes() == new and fake.fs[SNAKE] == FAP + b"3"
    # The next update finds its own file, so the backup stays.
    apps.install_package(device, ctx(), FapPackage(update, FAP + b"4"), backup=replaced)
    assert replaced.read_bytes() == new
    assert apps.uninstall(device, ctx(), update, backup=replaced) is True
    assert fake.fs[SNAKE] == new


def test_an_app_without_a_backup_gets_none_from_an_update(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    backup = tmp_path / "snake20.fap"
    apps.install_package(device, ctx(), FapPackage(installed(), FAP), backup=backup)
    apps.install_package(device, ctx(), FapPackage(installed(), FAP + b"2"), backup=backup)
    assert list(tmp_path.iterdir()) == []


def test_load_apps_finds_bundled_faps(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    put(fake, "/ext/apps/Games/snake20.fap", FAP)
    put(fake, "/ext/apps_manifests/snake20.fim", SNAKE_FIM)
    put(fake, "/ext/apps/Tools/DTMF_Dolphin.fap", b"firmware build")
    put(fake, "/ext/apps/Tools/readme.txt", b"x")
    put(fake, "/ext/apps/.hidden/x.fap", b"x")
    found = apps.load_apps(device, ctx(), cache=tmp_path)
    assert [m.alias for m in found.manifests] == ["snake20"]
    assert found.bundled == {"/ext/apps/tools/dtmf_dolphin.fap"}
    assert apps.load_apps(device, ctx(), cache=tmp_path, bundled=False).bundled == frozenset()


# ---------------------------------------------------------------------------------------------- uninstall, open


def test_uninstall(device: FlipperDevice, fake: Any) -> None:
    put(fake, "/ext/apps/Games/snake20.fap", FAP)
    put(fake, "/ext/apps_manifests/snake20.fim", SNAKE_FIM)
    apps.uninstall(device, ctx(), installed())
    assert "/ext/apps/Games/snake20.fap" not in fake.fs
    assert "/ext/apps_manifests/snake20.fim" not in fake.fs
    assert "/ext/apps/Games" in fake.fs
    apps.uninstall(device, ctx(), installed())  # already gone: no error


def test_uninstall_logs_errors(device: FlipperDevice, monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(_path: str, **_kw: Any) -> None:
        raise RpcError(flipper_pb2.ERROR_STORAGE_DENIED)

    monkeypatch.setattr(device, "storage_delete", denied)
    apps.uninstall(device, ctx(), installed())


def test_open_app(device: FlipperDevice, fake: Any) -> None:
    put(fake, "/ext/apps/Games/snake20.fap", FAP)
    apps.open_app(device, ctx(), installed())
    assert fake.ui.running_app == "/ext/apps/Games/snake20.fap"
    with pytest.raises(FlipperBusy):
        apps.open_app(device, ctx(), installed())


@pytest.mark.parametrize("built", ["86.0", "88.0", "87.2"])
def test_an_app_for_another_api_is_not_started(device: FlipperDevice, fake: Any, built: str) -> None:
    put(fake, SNAKE, FAP)
    with pytest.raises(apps.AppOutdated, match="built for another firmware version"):
        apps.open_app(device, ctx(), dataclasses.replace(installed(), sdk_api=ApiVersion.parse(built)))
    assert not any(m.WhichOneof("content") == "app_start_request" for m in fake.rpc_requests)


@pytest.mark.parametrize("with_backup", [True, False], ids=["backup", "no backup"])
def test_the_firmwares_own_app_under_an_old_manifest_is_started(
    device: FlipperDevice, fake: Any, replaced: Path, monkeypatch: pytest.MonkeyPatch, with_backup: bool
) -> None:
    """A firmware update wrote its own app for the new API over the one from the catalog."""
    backup = replaced if with_backup else None
    monkeypatch.setattr(apps, "read_target", lambda _device: Target("f7", ApiVersion(88, 0)))
    with pytest.raises(apps.AppOutdated):
        apps.open_app(device, ctx(), installed(), backup=backup)
    fake.fs[SNAKE] = fap_for(87, 1, b"firmware")  # an app that this firmware does not start either
    with pytest.raises(apps.AppOutdated):
        apps.open_app(device, ctx(), installed(), backup=backup)
    fake.fs[SNAKE] = fap_for(88, 0, b"newer firmware")
    apps.open_app(device, ctx(), installed(), backup=backup)
    assert fake.ui.running_app == SNAKE


def test_an_outdated_app_with_a_record_is_not_read(
    device: FlipperDevice, replaced: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(apps, "read_target", lambda _device: Target("f7", ApiVersion(88, 0)))
    monkeypatch.setattr(device, "storage_read", lambda *_a: pytest.fail("reads the whole app"))
    with pytest.raises(apps.AppOutdated):
        apps.open_app(device, ctx(), installed(), backup=replaced)


def test_open_on_every_firmware(any_firmware: FirmwareProfile, monkeypatch: pytest.MonkeyPatch) -> None:
    """Momentum and the other forks ask before they start an app for another API; "Cancel" crashes Momentum."""
    monkeypatch.setattr(apps, "_APP_START_TIMEOUT", 0.5)
    major, minor = any_firmware.api
    fake = FakeFlipper(firmware=any_firmware)
    fake.install_fap(SNAKE, api=(major - 1, minor))
    device = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
    try:
        with pytest.raises(apps.AppOutdated):
            apps.open_app(device, ctx(), dataclasses.replace(installed(), sdk_api=ApiVersion(major - 1, minor)))
        assert fake.ui.screen != "dialog"
        # A manifest that does not name the API: only the Flipper knows, and it may ask.
        asks = any_firmware.api_mismatch != "error"
        with pytest.raises(apps.AppNotStarted if asks else RpcError) as info:
            apps.open_app(device, ctx(), dataclasses.replace(installed(), sdk_api=None))
        assert (fake.ui.screen == "dialog") is asks
        assert ("Look at its screen" in str(info.value)) is asks and "LEFT + BACK" not in str(info.value)
        assert not fake.crashes
    finally:
        device.close()
        fake.shutdown()


def test_open_missing_app(device: FlipperDevice) -> None:
    with pytest.raises(apps.AppGone, match="not on the Flipper any more"):
        apps.open_app(device, ctx(), installed())


# ---------------------------------------------------------------------------------------------- as device jobs


def test_install_as_a_device_job(fake_opener: Any, fake: Any, catalog: CatalogClient) -> None:
    states = Recorder()
    service = DeviceService(ServiceEvents(state=states), opener=fake_opener, battery_interval=0)
    try:
        service.connect(USB)
        states.wait_for(lambda s: s.state is ConnectionState.CONNECTED)
        job = service.submit(functools.partial(apps.install, catalog=catalog, app=make_app()))
        assert job.wait(10).alias == "snake20"
        found = service.submit(functools.partial(apps.load_installed)).wait(10)
        assert [m.uid for m in found] == ["app-snake"]
        service.submit(functools.partial(apps.uninstall, manifest=found[0])).wait(10)
        assert service.submit(apps.load_installed).wait(10) == []
    finally:
        service.shutdown()
    assert "/ext/apps/Games/snake20.fap" not in fake.fs
