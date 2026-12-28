"""Parse key files into the fields the archive shows.

Port of ``components/keyparser/impl/.../parsers/impl/*Parser.kt`` and
``components/archive/shared/.../utils/ExtractKeyMetaInformation.kt`` (Android app, MIT).
Like Kotlin's ``toMap()``, a repeated key keeps its last value.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from bflipper.core.keys.fff import Pairs, parse_fff
from bflipper.core.keys.types import FlipperFilePath, KeyType

__all__ = [
    "MIFARE_CLASSIC",
    "ParsedKey",
    "parse_key",
    "raw_total_time_ms",
]

MIFARE_CLASSIC = "Mifare Classic"
_NFC_EDITABLE_VERSIONS = (2, 3, 4)
_SUBGHZ_PRESET_PREFIX = "FuriHalSubGhzPreset"
#: Sub-GHz modulation as the Flipper's own menus name it, by the preset in the file.
_SUBGHZ_PRESETS = {
    "Ook270Async": "AM270",
    "Ook650Async": "AM650",
    "2FSKDev238Async": "FM238",
    "2FSKDev12KAsync": "FM12K",
    "2FSKDev476Async": "FM476",
}


@dataclass(frozen=True)
class ParsedKey:
    """What the archive shows about one key.

    Attributes:
        name: key name without extension.
        key_type: ``None`` for a file that is not a key.
        protocol: the short label of archive cards (Sub-GHz/IR protocol, NFC device type,
            RFID/iButton key type).
        fields: ``(label, value)`` rows of the key screen, in display order; every pair of the
            file for unrecognised files.
        pairs: every parsed ``(key, value)`` pair of the file used.
        total_time_ms: Sub-GHz ``RAW`` files only: total signal length (minimum send time).
        ir_buttons: Infrared only: the ``name:`` entries (button names) in file order.
        nfc: NFC only: ``uid``, ``atqa``, ``sak``, ``device_type``, ``mifare_classic_type``,
            ``version``, ``data_format_version`` and ``blocks`` (``{number: "hex bytes"}``).
    """

    name: str
    key_type: KeyType | None
    protocol: str | None
    fields: list[tuple[str, str]]
    pairs: Pairs
    total_time_ms: int | None = None
    ir_buttons: list[str] = field(default_factory=list)
    nfc: dict[str, object] = field(default_factory=dict)

    @property
    def nfc_editable(self) -> bool:
        """``True`` for Mifare Classic dumps the Android NFC editor can open (format version 2-4)."""
        return (
            self.key_type is KeyType.NFC
            and self.nfc.get("device_type") == MIFARE_CLASSIC
            and self.nfc.get("version") in _NFC_EDITABLE_VERSIONS
        )


def raw_total_time_ms(pairs: Pairs) -> int:
    """Sum of ``|n|`` over every integer of every ``RAW_Data`` line, in microseconds, as whole ms."""
    total_us = 0
    for key, value in pairs:
        if key != "RAW_Data":
            continue
        for token in value.split(" "):
            try:
                total_us += abs(int(token))
            except ValueError:
                continue
    return total_us // 1000


def _int(value: str | None) -> int:
    try:
        return int(value) if value is not None else 0
    except ValueError:
        return 0


def _rows(*items: tuple[str, str | None]) -> list[tuple[str, str]]:
    return [(label, value) for label, value in items if value is not None]


def _frequency(value: str | None) -> str | None:
    """``"433.92 MHz"`` for ``"433920000"``; other text as it is."""
    if value is None or not (value.isascii() and value.isdigit()):
        return value
    return f"{f'{int(value) / 1_000_000:.6f}'.rstrip('0').rstrip('.')} MHz"


def _preset(value: str | None) -> str | None:
    """``"AM650"`` for ``"FuriHalSubGhzPresetOok650Async"``, without the prefix for presets we do not know."""
    if value is None:
        return None
    short = value.removeprefix(_SUBGHZ_PRESET_PREFIX)
    return _SUBGHZ_PRESETS.get(short, short)


def parse_key(path: FlipperFilePath, content: bytes, *, shadow: bytes | None = None) -> ParsedKey:
    """Parse a key file.

    Args:
        path: the key's path (gives name and type).
        content: the main file.
        shadow: NFC only: the ``.shd`` file, used instead of ``content`` when present (it holds
            the edited dump).
    """
    key_type = path.key_type
    use_shadow = key_type is KeyType.NFC and shadow is not None
    pairs = parse_fff(shadow if use_shadow and shadow is not None else content)
    values = dict(pairs)
    name = path.stem

    if key_type is KeyType.SUB_GHZ:
        protocol = values.get("Protocol")
        total = raw_total_time_ms(pairs) if (protocol or "").lower() == "raw" else None
        rows = _rows(
            ("Protocol", protocol),
            ("Key", values.get("Key")),
            ("Bits", values.get("Bit")),
            ("Frequency", _frequency(values.get("Frequency"))),
            ("Modulation", _preset(values.get("Preset"))),
        )
        return ParsedKey(name, key_type, protocol, rows, pairs, total_time_ms=total)
    if key_type in (KeyType.RFID, KeyType.I_BUTTON):
        # iButton files of version 2, which every current firmware writes, name the kind "Protocol"
        # and the number of Dallas keys "Rom Data" (lib/ibutton/ibutton_protocols.c).
        key_kind = values.get("Key type") or values.get("Protocol")
        rows = _rows(("Key Type", key_kind), ("Data", values.get("Data") or values.get("Rom Data")))
        return ParsedKey(name, key_type, key_kind, rows, pairs)
    if key_type is KeyType.INFRARED:
        protocol = values.get("protocol")
        buttons = [value for key, value in pairs if key == "name"]
        return ParsedKey(name, key_type, protocol, _rows(("Protocol", protocol)), pairs, ir_buttons=buttons)
    if key_type is KeyType.NFC:
        blocks: dict[int, str] = {}
        for key, value in values.items():
            if key.startswith("Block"):
                number = key.replace("Block", "", 1).strip()
                if number.isdigit():
                    blocks[int(number)] = value
        nfc: dict[str, object] = {
            "device_type": values.get("Device type"),
            "uid": values.get("UID"),
            "version": _int(values.get("Version")),
            "atqa": values.get("ATQA"),
            "sak": values.get("SAK"),
            "mifare_classic_type": values.get("Mifare Classic type"),
            "data_format_version": _int(values.get("Data format version")),
            "blocks": blocks,
        }
        device_type = values.get("Device type")
        rows = _rows(("Device Type", device_type), ("Uid", values.get("UID")))
        return ParsedKey(name, key_type, device_type, rows, pairs, nfc=nfc)
    return ParsedKey(name, None, None, list(pairs), pairs)
