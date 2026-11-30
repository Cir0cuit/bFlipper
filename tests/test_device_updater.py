"""Firmware updater: download, unpack and install, against mocked HTTP and the fake Flipper only."""

from __future__ import annotations

import hashlib
import io
import tarfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from bflipper.core import updater
from bflipper.core.cloud.firmware import Channel, DistributionFile, FirmwareVersion
from bflipper.core.cloud.regions import REGION_FILE, Band, RegionChoice, RegionSource, decode_region
from bflipper.core.device_service import Battery, DeviceInfo
from bflipper.core.updater import FailureReason, Stage, UpdateError, UpdatePackage
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, RpcError
from bflipper.flipper.proto import flipper_pb2

PACKAGE_FILES = {
    "update.fuf": b"Filetype: Flipper firmware upgrade configuration\nVersion: 2\nInfo: test\n",
    "firmware.dfu": bytes(range(256)) * 9,  # 2304 bytes, several 512-byte parts
    "resources.tar.gz": b"\x1f\x8b" + b"r" * 1500,
}
REGION = RegionChoice("NL", (Band(433050000, 434790000, 12, 50),), RegionSource.SETTING)


def make_tgz(
    files: dict[str, bytes], *, folder: str = "f7-update-test", extra: list[tarfile.TarInfo] | None = None
) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        info = tarfile.TarInfo(folder)
        info.type = tarfile.DIRTYPE
        tar.addfile(info)
        for name, data in files.items():
            info = tarfile.TarInfo(f"{folder}/{name}" if folder else name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for member in extra or []:
            tar.addfile(member, io.BytesIO(b"x" * member.size) if member.isfile() else None)
    return out.getvalue()


TGZ = make_tgz(PACKAGE_FILES)
URL = "https://update.example/builds/flipper-z-f7-update-test.tgz"


def ctx(progress: list[tuple[int, int]] | None = None, cancel: threading.Event | None = None) -> JobContext:
    report = (lambda d, t: progress.append((d, t))) if progress is not None else None
    return JobContext(cancel or threading.Event(), report)


def client_for(responses: list[httpx.Response]) -> tuple[httpx.Client, list[str]]:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return responses.pop(0) if len(responses) > 1 else responses[0]

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


@pytest.fixture
def device(fake: Any) -> Iterator[FlipperDevice]:
    dev = FlipperDevice.open("fake", serial_factory=lambda _port: fake, stream_screen=False)
    try:
        yield dev
    finally:
        dev.close()


@pytest.fixture
def package(tmp_path: Path) -> UpdatePackage:
    archive = tmp_path / "pkg.tgz"
    archive.write_bytes(TGZ)
    return updater.unpack(archive, tmp_path / "unpacked", version=FirmwareVersion(Channel.RELEASE, "1.5.1"))


# ------------------------------------------------------------------ download


def test_download_checks_sha256_and_reports_progress(tmp_path: Path) -> None:
    client, seen = client_for([httpx.Response(200, content=TGZ)])
    progress: list[tuple[int, int]] = []
    target = updater.download(
        client,
        DistributionFile(URL, hashlib.sha256(TGZ).hexdigest().upper()),
        tmp_path / "a.tgz",
        progress=lambda d, t: progress.append((d, t)),
    )
    assert target.read_bytes() == TGZ
    assert progress[-1] == (len(TGZ), len(TGZ))
    assert seen == [URL]
    # A cached file with the right hash is not downloaded again.
    updater.download(client, DistributionFile(URL, hashlib.sha256(TGZ).hexdigest()), target)
    assert seen == [URL]


def test_download_retries_then_succeeds(tmp_path: Path) -> None:
    responses = [httpx.Response(503), httpx.Response(200, content=b"bad"), httpx.Response(200, content=TGZ)]
    client, seen = client_for(responses)
    updater.download(client, DistributionFile(URL, hashlib.sha256(TGZ).hexdigest()), tmp_path / "a.tgz")
    assert len(seen) == 3


def test_download_gives_up_on_wrong_hash(tmp_path: Path) -> None:
    client, seen = client_for([httpx.Response(200, content=TGZ)])
    with pytest.raises(UpdateError) as info:
        updater.download(client, DistributionFile(URL, "00" * 32), tmp_path / "a.tgz")
    assert info.value.reason is FailureReason.DOWNLOAD
    assert len(seen) == updater.DOWNLOAD_ATTEMPTS
    assert not (tmp_path / "a.tgz").exists() and not (tmp_path / "a.tgz.part").exists()


def test_download_without_hash_and_cancel(tmp_path: Path) -> None:
    client, _ = client_for([httpx.Response(200, content=TGZ)])
    assert updater.download(client, DistributionFile(URL), tmp_path / "a.tgz").read_bytes() == TGZ
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(FlipperCancelled):
        updater.download(client, DistributionFile(URL), tmp_path / "b.tgz", cancel=cancel)


def test_prepare_honours_cancel_with_a_cached_archive_and_while_unpacking(
    bflipper_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, seen = client_for([httpx.Response(200, content=TGZ)])
    file = DistributionFile(URL, hashlib.sha256(TGZ).hexdigest())
    updater.prepare(client, file)  # caches the archive
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(FlipperCancelled):
        updater.prepare(client, file, cancel=cancel)
    assert len(seen) == 1

    late = threading.Event()
    unpack = updater.unpack

    def unpack_then_cancel(*args: Any, **kwargs: Any) -> updater.UpdatePackage:
        package = unpack(*args, **kwargs)
        late.set()  # Cancel clicked while unpacking
        return package

    monkeypatch.setattr(updater, "unpack", unpack_then_cancel)
    with pytest.raises(FlipperCancelled):
        updater.prepare(client, file, cancel=late)


def test_prepare_downloads_into_the_cache(bflipper_home: Path) -> None:
    client, _ = client_for([httpx.Response(200, content=TGZ)])
    stages: list[Stage] = []
    version = FirmwareVersion(Channel.RELEASE, "1.5.1")
    package = updater.prepare(
        client, DistributionFile(URL, hashlib.sha256(TGZ).hexdigest()), version=version, stage=stages.append
    )
    assert stages == [Stage.DOWNLOADING, Stage.UNPACKING]
    assert package.folder.is_relative_to(bflipper_home)
    assert package.name == "f7-update-test" and package.version == version
    assert {p.name for p in package.files} == set(PACKAGE_FILES)


# ------------------------------------------------------------------ unpack


def test_unpack(package: UpdatePackage) -> None:
    assert package.remote_dir == "/ext/update/f7-update-test"
    assert package.manifest_path == "/ext/update/f7-update-test/update.fuf"
    assert package.total_bytes == sum(len(v) for v in PACKAGE_FILES.values())
    assert all(p.read_bytes() == PACKAGE_FILES[p.name] for p in package.files)


def _member(name: str, kind: bytes = tarfile.REGTYPE, size: int = 1) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.size = size if kind == tarfile.REGTYPE else 0
    if kind == tarfile.SYMTYPE:
        info.linkname = "/etc/passwd"
    return info


@pytest.mark.parametrize(
    "data",
    [
        make_tgz(PACKAGE_FILES, extra=[_member("../evil.txt")]),
        make_tgz(PACKAGE_FILES, extra=[_member("/abs.txt")]),
        make_tgz(PACKAGE_FILES, extra=[_member("f7-update-test/link", tarfile.SYMTYPE)]),
        make_tgz({"firmware.dfu": b"x"}),  # no update.fuf
        make_tgz(PACKAGE_FILES, folder="bad:name"),
        b"not a tgz at all",
    ],
)
def test_unpack_refuses_bad_packages(tmp_path: Path, data: bytes) -> None:
    archive = tmp_path / "bad.tgz"
    archive.write_bytes(data)
    with pytest.raises(UpdateError) as info:
        updater.unpack(archive, tmp_path / "out")
    assert info.value.reason is FailureReason.BAD_PACKAGE
    assert not (tmp_path / "evil.txt").exists()


def test_unpack_refuses_huge_packages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(updater, "MAX_PACKAGE_BYTES", 100)
    archive = tmp_path / "big.tgz"
    archive.write_bytes(TGZ)
    with pytest.raises(UpdateError, match="too large"):
        updater.unpack(archive, tmp_path / "out")


def test_package_from_file(tmp_path: Path) -> None:
    archive = tmp_path / "custom.tgz"
    archive.write_bytes(TGZ)
    package = updater.package_from_file(archive)
    assert package.name == "f7-update-test" and package.version is None
    wrong = tmp_path / "custom.zip"
    wrong.write_bytes(TGZ)
    with pytest.raises(UpdateError):
        updater.package_from_file(wrong)


# ------------------------------------------------------------------ checks


def _info(ext: dict[str, int] | None) -> DeviceInfo:
    storage = {"/int": {"total": 1, "free": 1}, "/ext": ext}
    return DeviceInfo("Fakey", "usb", "fake", None, (0, 25), "Official", {}, storage)


def test_preflight() -> None:
    sd = {"total": 10, "free": 5}
    updater.preflight(_info(sd), Battery(10, False))
    updater.preflight(_info(sd), Battery(3, True))
    updater.preflight(_info(sd), None)
    with pytest.raises(UpdateError) as info:
        updater.preflight(_info(sd), Battery(9, False))
    assert info.value.reason is FailureReason.LOW_BATTERY
    with pytest.raises(UpdateError) as info:
        updater.preflight(_info(None), Battery(100, True))
    assert info.value.reason is FailureReason.NO_SD_CARD


def test_update_needed_reasons(device: FlipperDevice, fake: Any) -> None:
    reasons = updater.update_needed_reasons(device, "NL")
    assert len(reasons) == 2  # no /ext/Manifest, no region data
    fake.fs["/ext/Manifest"] = b"V:0\n"
    from bflipper.core.cloud.regions import write_region

    write_region(device, REGION)
    assert updater.update_needed_reasons(device, "NL") == []
    assert updater.update_needed_reasons(device, None) == []
    assert updater.update_needed_reasons(device, "DE") == ["The region data is for NL, not DE."]


def test_is_installed() -> None:
    props = {"firmware.origin.fork": "Official", "firmware.branch.name": "1.5.1"}
    assert updater.is_installed(FirmwareVersion(Channel.RELEASE, "1.5.1"), props)
    assert not updater.is_installed(FirmwareVersion(Channel.RELEASE, "1.5.2"), props)
    assert not updater.is_installed(FirmwareVersion(Channel.DEV, "abc"), props)


# ------------------------------------------------------------------ install (fake Flipper only)


def test_install_requires_confirmation(device: FlipperDevice, fake: Any, package: UpdatePackage) -> None:
    for confirm in (False, "yes", 1):
        with pytest.raises(UpdateError) as info:
            updater.install(device, ctx(), package, region=REGION, confirm=confirm)  # type: ignore[arg-type]
        assert info.value.reason is FailureReason.NOT_CONFIRMED
    assert REGION_FILE not in fake.fs and package.remote_dir not in fake.fs
    assert fake.reboots == []


def test_install_full_flow(device: FlipperDevice, fake: Any, package: UpdatePackage) -> None:
    progress: list[tuple[int, int]] = []
    stages: list[Stage] = []
    updater.install(device, ctx(progress), package, region=REGION, confirm=True, stage=stages.append)
    assert stages == [Stage.REGION, Stage.UPLOADING, Stage.INSTALLING, Stage.REBOOTING]
    assert decode_region(fake.fs[REGION_FILE])[0] == "NL"
    for name, data in PACKAGE_FILES.items():
        assert fake.fs[f"{package.remote_dir}/{name}"] == data
    total = package.total_bytes
    assert progress[0] == (0, total) and progress[-1] == (total, total)
    assert all(a[0] <= b[0] for a, b in zip(progress, progress[1:], strict=False))
    kinds = [m.WhichOneof("content") for m in fake.rpc_requests]
    assert "system_update_request" in kinds
    assert kinds.index("system_update_request") < kinds.index("system_reboot_request")
    reboot = next(m for m in fake.rpc_requests if m.WhichOneof("content") == "system_reboot_request")
    assert reboot.system_reboot_request.mode == 2  # UPDATE
    assert len(fake.reboots) == 1


def test_install_skips_files_already_on_the_flipper(device: FlipperDevice, fake: Any, package: UpdatePackage) -> None:
    fake.fs["/ext/update/f7-update-test"] = None
    fake.fs["/ext/update/f7-update-test/firmware.dfu"] = PACKAGE_FILES["firmware.dfu"]
    fake.fs["/ext/update/f7-update-test/resources.tar.gz"] = b"\x1f\x8b" + b"X" * 1500  # same size, other content
    updater.install(device, ctx(), package, region=None, confirm=True)
    writes = [m for m in fake.rpc_requests if m.WhichOneof("content") == "storage_write_request"]
    written = {m.storage_write_request.path for m in writes}
    assert written == {"/ext/update/f7-update-test/update.fuf", "/ext/update/f7-update-test/resources.tar.gz"}
    assert fake.fs["/ext/update/f7-update-test/resources.tar.gz"] == PACKAGE_FILES["resources.tar.gz"]
    assert REGION_FILE not in fake.fs


def test_install_aborts_when_the_flipper_refuses(
    device: FlipperDevice, fake: Any, package: UpdatePackage, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(path: str) -> None:
        raise RpcError(flipper_pb2.ERROR_INVALID_PARAMETERS, f"update {path} refused: StageIntegrityError (5)")

    monkeypatch.setattr(device, "update", refuse)
    with pytest.raises(UpdateError) as info:
        updater.install(device, ctx(), package, region=REGION, confirm=True)
    assert info.value.reason is FailureReason.REFUSED
    assert "StageIntegrityError" in str(info.value)
    assert fake.reboots == []


def test_install_reports_full_internal_storage(
    device: FlipperDevice, fake: Any, package: UpdatePackage, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(path: str) -> None:
        raise RpcError(flipper_pb2.ERROR_INVALID_PARAMETERS, f"update {path} refused: IntFull (9)")

    monkeypatch.setattr(device, "update", full)
    with pytest.raises(UpdateError) as info:
        updater.install(device, ctx(), package, region=None, confirm=True)
    assert info.value.reason is FailureReason.INTERNAL_STORAGE_FULL
    assert fake.reboots == []


def test_install_aborts_on_upload_error(
    device: FlipperDevice, fake: Any, package: UpdatePackage, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(path: str, data: bytes, **_kw: Any) -> None:
        raise RpcError(flipper_pb2.ERROR_STORAGE_INTERNAL, path)

    monkeypatch.setattr(device, "storage_write", broken)
    with pytest.raises(UpdateError) as info:
        updater.install(device, ctx(), package, region=None, confirm=True)
    assert info.value.reason is FailureReason.UPLOAD
    assert not any(m.WhichOneof("content") == "system_update_request" for m in fake.rpc_requests)
    assert fake.reboots == []


def test_install_region_error(device: FlipperDevice, fake: Any, package: UpdatePackage) -> None:
    bad = RegionChoice("NLD", (), RegionSource.SETTING)
    with pytest.raises(UpdateError) as info:
        updater.install(device, ctx(), package, region=bad, confirm=True)
    assert info.value.reason is FailureReason.REGION
    assert fake.reboots == []


def test_install_cancel(device: FlipperDevice, fake: Any, package: UpdatePackage) -> None:
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(FlipperCancelled):
        updater.install(device, ctx(cancel=cancel), package, region=None, confirm=True)
    assert not any(m.WhichOneof("content") == "system_update_request" for m in fake.rpc_requests)
    assert fake.reboots == []
