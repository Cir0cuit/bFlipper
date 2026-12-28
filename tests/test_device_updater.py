"""Firmware updater: download, unpack and install, against mocked HTTP and the fake Flipper only."""

from __future__ import annotations

import hashlib
import io
import tarfile
import threading
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from bflipper.core import updater
from bflipper.core.cloud.firmware import Channel, DistributionFile, FirmwareVersion
from bflipper.core.cloud.regions import REGION_FILE, Band, RegionChoice, RegionSource, decode_region, encode_region
from bflipper.core.device_service import Battery, DeviceInfo
from bflipper.core.updater import FailureReason, Stage, UpdateError, UpdatePackage
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected, FlipperError, FlipperTimeout, RpcError
from bflipper.flipper.proto import flipper_pb2
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import FirmwareProfile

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
    dev = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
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


def test_download_cancel(tmp_path: Path) -> None:
    client, seen = client_for([httpx.Response(200, content=TGZ)])
    file = DistributionFile(URL, hashlib.sha256(TGZ).hexdigest())
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(FlipperCancelled):
        updater.download(client, file, tmp_path / "a.tgz", cancel=cancel)
    assert seen == [] and not (tmp_path / "a.tgz").exists()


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


@pytest.mark.parametrize(
    ("code", "reason", "text"),
    [  # update_operation.h: UpdatePrepareResult; system.proto has other names from 7 on
        (5, FailureReason.REFUSED, "loader is damaged"),
        (7, FailureReason.REFUSED, "SD card may be damaged"),
        (8, FailureReason.REFUSED, "for other hardware"),
        (9, FailureReason.REFUSED, "too old"),
        (10, FailureReason.INTERNAL_STORAGE_FULL, "not enough free space on the Flipper's SD card"),
        (11, FailureReason.REFUSED, "unknown error"),
        (99, FailureReason.REFUSED, "unknown error"),
    ],
)
def test_install_says_why_the_flipper_refused(
    device: FlipperDevice, fake: Any, package: UpdatePackage, code: int, reason: FailureReason, text: str
) -> None:
    fake.update_result = code
    with pytest.raises(UpdateError, match=text) as info:
        updater.install(device, ctx(), package, region=None, confirm=True)
    assert info.value.reason is reason
    assert "/ext/" not in str(info.value) or code == 99
    assert fake.reboots == []


def test_install_on_a_full_card(any_firmware: FirmwareProfile, package: UpdatePackage) -> None:
    fake = FakeFlipper(firmware=any_firmware)
    device = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
    try:
        updater._upload(device, ctx(), package, updater._files_to_copy(device, ctx(), package))
        fake.card_size = sum(len(data or b"") for data in fake.fs.values()) + 1024
        with pytest.raises(UpdateError) as info:
            updater.install(device, ctx(), package, region=None, confirm=True)
        assert info.value.reason is FailureReason.INTERNAL_STORAGE_FULL
    finally:
        device.close()
        fake.shutdown()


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


# ------------------------------------------------------------------ region data, space and old packages


OFFLINE = "Cannot reach the region server."


def test_without_the_region_server_the_flipper_keeps_its_region(
    device: FlipperDevice, fake: Any, package: UpdatePackage
) -> None:
    fake.fs[REGION_FILE] = encode_region(REGION.code, REGION.bands)
    notes = updater.install(device, ctx(), package, region=None, region_problem=OFFLINE, confirm=True)
    assert notes == ("Region data was not refreshed.",)
    assert decode_region(fake.fs[REGION_FILE])[0] == "NL" and len(fake.reboots) == 1


def test_without_the_region_server_and_region_data_the_update_is_refused(
    device: FlipperDevice, fake: Any, package: UpdatePackage
) -> None:
    with pytest.raises(UpdateError, match=OFFLINE) as info:
        updater.install(device, ctx(), package, region=None, region_problem=OFFLINE, confirm=True)
    assert info.value.reason is FailureReason.REGION
    assert package.remote_dir not in fake.fs and fake.reboots == []


def _writes(fake: Any) -> list[str]:
    requests = [m for m in fake.rpc_requests if m.WhichOneof("content") == "storage_write_request"]
    return [m.storage_write_request.path for m in requests]


def test_an_update_that_does_not_fit_is_refused_before_anything_is_written(
    device: FlipperDevice, fake: Any, package: UpdatePackage
) -> None:
    fake.card_size = 1024 * 1024
    with pytest.raises(UpdateError) as info:
        updater.install(device, ctx(), package, region=REGION, confirm=True)
    assert info.value.reason is FailureReason.SD_CARD_FULL
    assert str(info.value).startswith("Not enough space on the SD card: the update needs 1.0 MB, and ")
    assert str(info.value).endswith(" MB is free.")
    assert _writes(fake) == [] and package.remote_dir not in fake.fs and fake.reboots == []


def test_files_that_are_replaced_count_as_free_space(device: FlipperDevice, fake: Any, package: UpdatePackage) -> None:
    big = b"x" * 300_000
    fake.fs["/ext/update"] = None
    fake.fs[package.remote_dir] = None
    fake.fs[f"{package.remote_dir}/firmware.dfu"] = big
    fake.card_size = updater.SPARE_BYTES + len(big) + package.total_bytes  # fits only over the old file
    updater.install(device, ctx(), package, region=None, confirm=True)
    assert len(fake.reboots) == 1


def _old_package(fake: Any, name: str, size: int = 700_000) -> None:
    folder = f"/ext/update/{name}"
    fake.fs["/ext/update"] = fake.fs[folder] = None
    fake.fs[f"{folder}/update.fuf"] = b"Filetype: x\n"
    fake.fs[f"{folder}/resources.tar.gz"] = b"r" * size


def test_packages_of_earlier_updates_are_deleted(device: FlipperDevice, fake: Any, package: UpdatePackage) -> None:
    _old_package(fake, "f7-update-1.4.2")
    _old_package(fake, "f7-update-1.4.3")
    fake.fs["/ext/update/notes"] = None
    fake.fs["/ext/update/notes/readme.txt"] = b"mine"
    fake.fs["/ext/update/loose.tgz"] = b"mine"
    fake.fs[package.remote_dir] = None
    fake.fs[f"{package.remote_dir}/firmware.dfu"] = PACKAGE_FILES["firmware.dfu"]
    # The old packages have to go first: the new one does not fit beside them.
    fake.card_size = updater.SPARE_BYTES + 1_000_000
    notes = updater.install(device, ctx(), package, region=None, confirm=True)
    assert notes == ("2 older update packages were deleted from the SD card (1.3 MB).",)
    left = {path for path in fake.fs if path.startswith("/ext/update/")}
    assert left == {
        "/ext/update/notes",
        "/ext/update/notes/readme.txt",
        "/ext/update/loose.tgz",
        package.remote_dir,
        *(f"{package.remote_dir}/{name}" for name in PACKAGE_FILES),
    }
    assert f"{package.remote_dir}/firmware.dfu" not in _writes(fake)  # it was there already


def test_a_package_the_flipper_is_about_to_install_stays(
    device: FlipperDevice, fake: Any, package: UpdatePackage
) -> None:
    _old_package(fake, "f7-update-1.5.0", 10)
    fake.fs["/ext/.fupdate"] = b"/ext/update/f7-update-1.5.0/update.fuf"
    assert updater.install(device, ctx(), package, region=None, confirm=True) == ()
    assert "/ext/update/f7-update-1.5.0/update.fuf" in fake.fs


def test_an_accepted_update_is_pending_until_the_restart(device: FlipperDevice, fake: Any) -> None:
    assert not updater.update_pending(device)
    fake.fs["/ext/.fupdate"] = b"/ext/update/f7-update-1.5.0/update.fuf"
    assert updater.update_pending(device)


def test_a_failed_cleanup_does_not_stop_the_update(
    device: FlipperDevice, fake: Any, package: UpdatePackage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old_package(fake, "f7-update-1.4.2", 10)

    def denied(_path: str, **_kw: Any) -> None:
        raise RpcError(flipper_pb2.ERROR_STORAGE_DENIED)

    monkeypatch.setattr(device, "storage_delete", denied)
    assert updater.install(device, ctx(), package, region=None, confirm=True) == ()
    assert "/ext/update/f7-update-1.4.2/update.fuf" in fake.fs and len(fake.reboots) == 1


def test_a_failed_restart_says_that_the_update_is_ready(
    device: FlipperDevice, fake: Any, package: UpdatePackage, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_mode: str) -> None:
        raise FlipperError("write failed")

    monkeypatch.setattr(device, "reboot", broken)
    with pytest.raises(UpdateError, match="accepted the update but did not restart") as info:
        updater.install(device, ctx(), package, region=None, confirm=True)
    assert info.value.reason is FailureReason.REBOOT


@pytest.mark.parametrize("error", [FlipperDisconnected("cable"), FlipperTimeout("no answer")])
def test_no_answer_about_the_update_is_no_refusal(
    device: FlipperDevice, package: UpdatePackage, monkeypatch: pytest.MonkeyPatch, error: FlipperError
) -> None:
    """The Flipper records the update before it answers, so it may be ready to install it."""

    def broken(_path: str) -> None:
        raise error

    monkeypatch.setattr(device, "update", broken)
    with pytest.raises(UpdateError, match="It may install it at its next restart") as info:
        updater.install(device, ctx(), package, region=None, confirm=True)
    assert info.value.reason is FailureReason.NO_ANSWER


def test_install_on_every_firmware(any_firmware: FirmwareProfile, tmp_path: Path) -> None:
    """The real checks of ``update_operation_prepare()`` accept the copied package."""
    loader = b"\x00\x20" * 600
    crc = " ".join(f"{b:02X}" for b in zlib.crc32(loader).to_bytes(4, "little"))
    manifest = (
        "Filetype: Flipper firmware upgrade configuration\nVersion: 2\nInfo: new\nTarget: 7\n"
        f"Loader: updater.bin\nLoader CRC: {crc}\nFirmware: firmware.dfu\n"
    )
    archive = tmp_path / "pkg.tgz"
    archive.write_bytes(make_tgz({"update.fuf": manifest.encode(), "updater.bin": loader, "firmware.dfu": b"F" * 900}))
    package = updater.unpack(archive, tmp_path / "unpacked")
    fake = FakeFlipper(firmware=any_firmware)
    device = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
    try:
        updater.install(device, ctx(), package, region=REGION, confirm=True)
    finally:
        device.close()
        fake.shutdown()
    assert fake.armed_update == package.manifest_path and not fake.crashes
    assert decode_region(fake.fs[REGION_FILE])[0] == "NL"
