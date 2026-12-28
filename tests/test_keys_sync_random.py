"""Archive sync under random changes on three sides: no key content may ever be lost.

One archive and two Flippers with the same firmware. Each run makes random changes here and on
both Flippers (add, edit, rename, delete, restore, shadow files, favourites, pinned settings, notes, files
that are too large, a new SD card, a lost manifest) and syncs in between, often with a link that breaks in
the middle. Every content is unique, so after every step the test can ask for each one: is it
still live, in Deleted or on a Flipper, unless the user deleted or replaced it? At the end all
three sides have to agree.

``BFLIPPER_SYNC_SEEDS=200`` tries more runs than the few of the normal suite. A failure names its
seed and prints the steps that led to it.
"""

from __future__ import annotations

import os
import random
from collections.abc import Callable
from typing import Any

import pytest

from bflipper.core import archive
from bflipper.core.archive import FAVORITES_PATH, ArchiveStore, Synchronizer, SyncResult
from bflipper.core.keys import FileType, FlipperFilePath, KeyType
from bflipper.core.keys.diff import group_identity
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperDisconnected
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import FirmwareProfile

SEEDS = range(int(os.environ.get("BFLIPPER_SYNC_SEEDS", "6")))
STEPS = 45
LIMIT = 2000  # stands for MAX_FILE_SIZE
TYPES = (KeyType.SUB_GHZ, KeyType.NFC, KeyType.INFRARED)
NAMES = ("Gate", "GATE", "Gate_1", "Card", "card", "Home.1", "Tv")
DEVICE_CALLS = (
    "storage_timestamp",
    "storage_list",
    "storage_md5",
    "storage_read",
    "storage_write",
    "storage_rename",
    "storage_delete",
    "storage_mkdir",
)


def group(path: str) -> str:
    """A key and its extra files, in any letter case."""
    return group_identity(FlipperFilePath.parse(path))


class Flipper:
    """One of the Flippers and what its user does with its own Archive."""

    def __init__(self, uid: str, firmware: FirmwareProfile) -> None:
        self.uid = uid
        self.fake = FakeFlipper(firmware=firmware)
        self.fs = self.fake.fs
        self.empty_card()
        self.device = FlipperDevice.open(uid, serial_factory=self.fake.open_port, stream_screen=False)
        self.pins: list[str] = []

    def empty_card(self) -> None:
        for path in sorted((p for p in self.fs if p != "/ext"), reverse=True):
            del self.fs[path]
        for key_type in KeyType:
            self.fs[key_type.folder_on_flipper] = None

    def files(self) -> dict[str, bytes]:
        """Path below /ext -> content of the files in the key folders, without hidden ones."""
        found = {}
        for path, data in self.fs.items():
            relative = path.removeprefix("/ext/")
            folder, _, name = relative.rpartition("/")
            if data is not None and KeyType.from_folder(folder) and not name.startswith("."):
                found[relative] = data
        return found

    def key_paths(self) -> list[str]:
        return [path for path in self.files() if FlipperFilePath.parse(path).file_type is FileType.KEY]

    def favorites(self) -> list[str]:
        return [line for line in (self.fs.get(FAVORITES_PATH) or b"").decode().split("\n") if line]

    def set_favorites(self, lines: list[str]) -> None:
        """As the firmware: an empty list has no file."""
        if lines:
            self.fs[FAVORITES_PATH] = "".join(f"{line}\n" for line in lines).encode()
        elif FAVORITES_PATH in self.fs:
            del self.fs[FAVORITES_PATH]


class World:
    """The archive, two Flippers and the contents that must not get lost."""

    def __init__(self, firmware: FirmwareProfile, seed: int) -> None:
        self.rng = random.Random(seed)
        self.store = ArchiveStore()
        self.sync = Synchronizer(self.store)
        self.flippers = [Flipper("uid1", firmware), Flipper("uid2", firmware)]
        self.counter = 0
        self.required: set[bytes] = set()
        self.notes: set[str] = set()
        self.log: list[str] = []

    def close(self) -> None:
        for flipper in self.flippers:
            flipper.device.close()
            flipper.fake.shutdown()

    # -------------------------------------------------------------- contents

    def content(self) -> bytes:
        self.counter += 1
        size = LIMIT if self.rng.random() < 0.04 else self.rng.randrange(20, 700)
        data = f"Filetype: Flipper file\nContent: {self.counter}\n".encode() + b"#" * size
        self.required.add(data)
        return data

    def replaced(self, data: bytes | None) -> None:
        """The user replaced or deleted this content."""
        self.required.discard(data or b"")

    def archive_files(self, deleted: bool) -> dict[str, bytes]:
        keys = self.store.list_keys(deleted=deleted)
        paths = [path for key in keys for path in (key.path, *key.extra_files)]
        return {str(path): self.store.read(path, deleted=deleted) for path in paths}

    def check(self) -> None:
        here = {*self.archive_files(False).values(), *self.archive_files(True).values()}
        there = {data for flipper in self.flippers for data in flipper.files().values()}
        lost = self.required - here - there
        assert not lost, f"lost: {[data[:40] for data in lost]}"
        notes = {key.note for deleted in (False, True) for key in self.store.list_keys(deleted=deleted)}
        assert self.notes <= notes, f"lost notes: {self.notes - notes}"
        for flipper in self.flippers:
            assert [line for line in flipper.favorites() if line.startswith("/app:")] == flipper.pins

    # -------------------------------------------------------------- the user, on this computer

    def local_key(self) -> FlipperFilePath | None:
        keys = [key.path for key in self.store.list_keys()]
        return self.rng.choice(keys) if keys else None

    def new_path(self) -> FlipperFilePath:
        key_type = self.rng.choice(TYPES)
        return FlipperFilePath(key_type.flipper_dir, f"{self.rng.choice(NAMES)}.{key_type.extension}")

    def here_add(self) -> str:
        path = self.new_path()
        if self.store.find_available_path(path) != path:
            return ""
        self.store.add_key(path, self.content())
        return str(path)

    def here_import(self, flipper: Flipper) -> str:
        """Import a key under a name that the Flipper has and this archive has not (yet)."""
        paths = [FlipperFilePath.parse(path) for path in flipper.key_paths()]
        free = [path for path in paths if self.store.find_available_path(path) == path]
        if not free:
            return ""
        path = self.rng.choice(free)
        self.store.add_key(path, self.content())
        return str(path)

    def here_edit(self) -> str:
        path = self.local_key()
        if path is None:
            return ""
        self.replaced(self.store.read(path))
        self.store.update_key(path, content=self.content())
        return str(path)

    def here_note(self) -> str:
        path = self.local_key()
        key = self.store.get(path) if path is not None else None
        if path is None or key is None or key.note:
            return ""
        self.counter += 1
        self.notes.add(f"note {self.counter}")
        self.store.update_key(path, note=f"note {self.counter}")
        return str(path)

    def here_rename(self) -> str:
        path = self.local_key()
        if path is None:
            return ""
        new = path.with_stem(self.rng.choice((*NAMES, path.stem.swapcase())))
        if str(new).casefold() != str(path).casefold() and self.store.find_available_path(new) != new:
            return ""
        self.store.update_key(path, name=new.stem)
        return f"{path} -> {new}"

    def here_delete(self) -> str:
        path = self.local_key()
        if path is not None:
            self.store.mark_deleted(path)
        return str(path or "")

    def here_restore(self) -> str:
        keys = self.store.list_keys(deleted=True)
        return str(self.store.restore(self.rng.choice(keys).path)) if keys else ""

    def here_extra(self) -> str:
        """The NFC editor writes the shadow file, the remote editor the layout."""
        keys = [k for k in self.store.list_keys() if k.key_type in (KeyType.NFC, KeyType.INFRARED)]
        if not keys:
            return ""
        key = self.rng.choice(keys)
        for extra in key.extra_files:
            self.replaced(self.store.read(extra))
        self.store.set_extra_file(key.path, self.content())
        return str(key.path)

    def here_favorite(self) -> str:
        path = self.local_key()
        key = self.store.get(path) if path is not None else None
        if key is not None:
            self.store.set_favorite(key.path, not key.favorite)
        return str(path or "")

    # -------------------------------------------------------------- the user, on a Flipper

    def there_add(self, flipper: Flipper, stem: str = "") -> str:
        path = self.new_path()
        if stem:
            path = path.with_stem(stem)
        if path.path_on_flipper in flipper.fs:
            return ""
        # A shadow left behind by a deleted card is replaced, as after reading a card.
        if path.with_extension("shd").path_on_flipper in flipper.fs or path.with_extension("irui").path_on_flipper in (
            flipper.fs
        ):
            return ""
        flipper.fs[path.path_on_flipper] = self.content()
        return str(path)

    def there_edit(self, flipper: Flipper) -> str:
        files = list(flipper.files())
        if not files:
            return ""
        path = self.rng.choice(files)
        if FlipperFilePath.parse(path).file_type.is_additional and not self.owner(flipper, path):
            return ""
        self.replaced(flipper.fs[f"/ext/{path}"])
        flipper.fs[f"/ext/{path}"] = self.content()
        return path

    @staticmethod
    def owner(flipper: Flipper, path: str) -> bool:
        return any(group(key) == group(path) for key in flipper.key_paths())

    def there_rename(self, flipper: Flipper) -> str:
        """The Flipper's Archive renames the key, not its shadow file, and the favourite with it."""
        if not (keys := flipper.key_paths()):
            return ""
        path = FlipperFilePath.parse(self.rng.choice(keys))
        new = path.with_stem(self.rng.choice(NAMES))
        taken = [new.path_on_flipper, *(new.with_extension(e).path_on_flipper for e in ("shd", "irui"))]
        if any(name in flipper.fs for name in taken):
            return ""
        flipper.fs[new.path_on_flipper] = flipper.fs[path.path_on_flipper]
        del flipper.fs[path.path_on_flipper]
        lines = flipper.favorites()
        flipper.set_favorites([new.path_on_flipper if line == path.path_on_flipper else line for line in lines])
        return f"{path} -> {new}"

    def there_delete(self, flipper: Flipper) -> str:
        """The Flipper's Archive deletes the key and its favourite, and leaves the shadow file."""
        if not (keys := flipper.key_paths()):
            return ""
        path = FlipperFilePath.parse(self.rng.choice(keys))
        for name in (path, path.with_extension("shd"), path.with_extension("irui")):
            self.replaced(flipper.fs.get(name.path_on_flipper))
        del flipper.fs[path.path_on_flipper]
        flipper.set_favorites([line for line in flipper.favorites() if line != path.path_on_flipper])
        return str(path)

    def there_shadow(self, flipper: Flipper) -> str:
        cards = [FlipperFilePath.parse(path) for path in flipper.key_paths() if path.endswith(".nfc")]
        if not cards:
            return ""
        shadow = self.rng.choice(cards).with_extension("shd").path_on_flipper
        self.replaced(flipper.fs.get(shadow))
        flipper.fs[shadow] = self.content()
        return shadow

    def there_favorite(self, flipper: Flipper) -> str:
        if not (keys := flipper.key_paths()):
            return ""
        line = f"/ext/{self.rng.choice(keys)}"
        lines = flipper.favorites()
        flipper.set_favorites([item for item in lines if item != line] if line in lines else [*lines, line])
        return line

    def there_pin(self, flipper: Flipper) -> str:
        line = f"/app:setting/Page {self.rng.randrange(3)}"
        lines = flipper.favorites()
        flipper.set_favorites([item for item in lines if item != line] if line in lines else [*lines, line])
        flipper.pins = [item for item in flipper.favorites() if item.startswith("/app:")]
        return line

    def there_new_card(self, flipper: Flipper) -> str:
        """What was only on the old card is gone with it."""
        flipper.empty_card()
        flipper.pins = []
        others = {data for other in self.flippers for data in other.files().values()}
        self.required &= {*self.archive_files(False).values(), *self.archive_files(True).values(), *others}
        return flipper.uid

    # -------------------------------------------------------------- steps

    def step(self) -> None:
        flipper = self.rng.choice(self.flippers)
        flipper.fake.advance_clock(self.rng.randrange(1, 20))
        here = self.rng.choice(
            (
                self.here_add,
                self.here_edit,
                self.here_note,
                self.here_rename,
                self.here_delete,
                self.here_restore,
                self.here_extra,
                self.here_favorite,
            )
        )
        there: tuple[Callable[[Flipper], str], ...] = (
            self.there_add,
            self.there_edit,
            self.there_rename,
            self.there_delete,
            self.there_shadow,
            self.there_favorite,
            self.there_pin,
        )
        chance = self.rng.random()
        if chance < 0.32:
            self.log.append(f"here {here.__name__} {here()}")
        elif chance < 0.68:
            action = self.rng.choice(there)
            self.log.append(f"{flipper.uid} {action.__name__} {action(flipper)}")
        elif chance < 0.70:
            self.log.append(f"{flipper.uid} new card {self.there_new_card(flipper)}")
        elif chance < 0.71:
            self.store.manifest_file(flipper.uid).unlink(missing_ok=True)
            self.log.append(f"{flipper.uid} manifest lost")
        else:
            self.sync_with(flipper, breaks=self.rng.random() < 0.4)

    def sync_with(self, flipper: Flipper, *, breaks: bool = False) -> SyncResult | None:
        """Sync; with ``breaks`` a file is added meanwhile, and mostly the link is lost at some request.

        That request has done its work or not. A short sync ends before either happens.
        """
        flipper.fake.advance_clock(20)
        with pytest.MonkeyPatch.context() as patch:
            if breaks:
                self.break_link(patch, flipper)
            try:
                result = self.sync.run(flipper.device, device_id=flipper.uid)
            except FlipperDisconnected:
                self.log.append(f"{flipper.uid} sync, link lost")
                return None
            finally:
                flipper.fake.advance_clock(20)
        self.log.append(f"{flipper.uid} sync {result}")
        assert not result.skipped_folders, result
        # A key changed here in the middle of the sync waits for the next one.
        assert all("on this computer during the sync" in result.reasons[name] for name in result.failed), result
        assert result.ok or breaks, result
        return result

    def break_link(self, patch: pytest.MonkeyPatch, flipper: Flipper) -> None:
        left = self.rng.choice((self.rng.randrange(8, 60), self.rng.randrange(8, 60), 10**6))
        meanwhile = self.rng.randrange(5, 60)
        after = self.rng.random() < 0.5
        here = self.rng.choice((None, self.here_extra, lambda: self.here_import(flipper)))

        def wrap(name: str) -> Callable[..., Any]:
            real = getattr(flipper.device, name)

            def call(*args: Any, **kw: Any) -> Any:
                nonlocal left, meanwhile
                left -= 1
                meanwhile -= 1
                if meanwhile == 0 and here is not None:  # an import, or a dump saved in the editor
                    self.log.append(f"here during the sync: {here()}")
                elif meanwhile == 0:  # somebody saves a key on the Flipper while the sync runs
                    self.counter += 1
                    added = self.there_add(flipper, f"During {self.counter}")
                    self.log.append(f"{flipper.uid} added during the sync: {added}")
                if left > 0:
                    return real(*args, **kw)
                if after:
                    real(*args, **kw)
                elif name == "storage_write":
                    real(args[0], args[1][: len(args[1]) // 2])
                raise FlipperDisconnected("link lost")

            return call

        for name in DEVICE_CALLS:
            patch.setattr(flipper.device, name, wrap(name))

    def check_agreement(self) -> None:
        """After syncing until nothing changes, all sides have the same keys and favourites."""
        for _ in range(3):
            for flipper in self.flippers:
                self.sync_with(flipper)
                self.check()
        for flipper in self.flippers:
            result = self.sync_with(flipper)
            assert result is not None and result.changes == -1, "not at rest"
        local = self.archive_files(False)
        sides = [local, *(self.without_orphans(flipper) for flipper in self.flippers)]
        large = {group(path) for side in sides for path in side if len(side[path]) > LIMIT}
        same = [{path.casefold(): data for path, data in side.items() if group(path) not in large} for side in sides]
        assert same[0] == same[1] == same[2]
        # On this computer is everything but what cannot be synced: large files and shadows without their card.
        kept = {*local.values(), *self.archive_files(True).values()}
        orphans = {
            data
            for flipper in self.flippers
            for path, data in flipper.files().items()
            if group(path) in large or not self.owner(flipper, path)
        }
        assert self.required <= kept | orphans
        favorites = {str(key.path).casefold() for key in self.store.favorites() if group(str(key.path)) not in large}
        for flipper in self.flippers:
            # The firmware drops a line without a file when the user opens Favorites.
            shown = [line for line in flipper.favorites() if line.startswith("/ext/") and line in flipper.fs]
            lines = [line.removeprefix("/ext/").casefold() for line in shown]
            assert {line for line in lines if group(line) not in large} == favorites

    def without_orphans(self, flipper: Flipper) -> dict[str, bytes]:
        return {path: data for path, data in flipper.files().items() if self.owner(flipper, path)}


@pytest.mark.parametrize("seed", SEEDS)
def test_no_key_content_is_ever_lost(any_firmware: FirmwareProfile, seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive, "MAX_FILE_SIZE", LIMIT)
    world = World(any_firmware, seed)
    try:
        for _ in range(STEPS):
            world.step()
            world.check()
        world.check_agreement()
    except BaseException:
        print("\n".join(world.log))
        raise
    finally:
        world.close()
