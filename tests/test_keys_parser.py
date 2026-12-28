"""Key types, paths, the Flipper File Format and the display fields of key files."""

from __future__ import annotations

import pytest

from bflipper.core.keys import (
    FileType,
    FlipperFilePath,
    KeyType,
    filter_key_name,
    filter_note,
    is_valid_key_name,
    parse_fff,
    parse_key,
    raw_total_time_ms,
    serialize_fff,
)

SUB_KEY = (
    b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
    b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: Princeton\nBit: 24\nKey: 00 00 00 00 00 95 D5 D4\nTE: 400\n"
)
SUB_RAW = (
    b"Filetype: Flipper SubGhz RAW File\nVersion: 1\nFrequency: 433920000\nProtocol: RAW\n"
    b"RAW_Data: 500 -1500 500 -1500\nRAW_Data: 1000000 -2000000 x\n"
)
NFC_CLASSIC = (
    b"Filetype: Flipper NFC device\nVersion: 4\n# comment\nDevice type: Mifare Classic\nUID: 01 02 03 04\n"
    b"ATQA: 00 04\nSAK: 08\nMifare Classic type: 1K\nData format version: 2\n"
    b"Block 0: 01 02 03 04 04 08 04 00 00 00 00 00 00 00 00 00\n"
    b"Block 3: FF FF FF FF FF FF FF 07 80 69 FF FF FF FF FF FF\n"
)
IR = (
    b"Filetype: IR signals file\nVersion: 1\n#\nname: Power\ntype: parsed\nprotocol: NEC\naddress: 04 00 00 00\n"
    b"#\nname: Vol_up\ntype: parsed\nprotocol: NECext\n"
)


def test_key_type_table_matches_android() -> None:
    assert [(t.title, t.extension, t.flipper_dir, t.app_name) for t in KeyType] == [
        ("Sub-GHz", "sub", "subghz", "Sub-GHz"),
        ("RFID 125", "rfid", "lfrfid", "125 kHz RFID"),
        ("NFC", "nfc", "nfc", "NFC"),
        ("Infrared", "ir", "infrared", "Infrared"),
        ("iButton", "ibtn", "ibutton", "iButton"),
    ]
    assert KeyType.from_extension("ibtn") is KeyType.I_BUTTON
    assert KeyType.from_extension("NFC") is KeyType.NFC  # as in the Flipper's file browser
    assert KeyType.from_extension("txt") is None
    assert KeyType.from_folder("lfrfid") is KeyType.RFID
    assert KeyType.RFID.folder_on_flipper == "/ext/lfrfid"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("a.nfc", FileType.KEY),
        ("a.shd", FileType.SHADOW_NFC),
        ("a.irui", FileType.UI_INFRARED),
        ("a.txt", FileType.OTHER),
    ],
)
def test_file_type(name: str, expected: FileType) -> None:
    assert FlipperFilePath("nfc", name).file_type is expected


def test_file_type_order_puts_keys_first() -> None:
    assert sorted([FileType.UI_INFRARED, FileType.OTHER, FileType.SHADOW_NFC, FileType.KEY]) == [
        FileType.KEY,
        FileType.SHADOW_NFC,
        FileType.OTHER,
        FileType.UI_INFRARED,
    ]


def test_flipper_file_path() -> None:
    path = FlipperFilePath("nfc", "My.Card.nfc")
    assert path.path_to_key == "nfc/My.Card.nfc"
    assert path.path_on_flipper == "/ext/nfc/My.Card.nfc"
    assert path.stem == "My.Card"
    assert path.extension == "nfc"
    assert path.key_type is KeyType.NFC
    assert path.with_stem("New") == FlipperFilePath("nfc", "New.nfc")
    assert path.with_extension("shd") == FlipperFilePath("nfc", "My.Card.shd")
    assert FlipperFilePath.parse("/ext/nfc/Card.nfc") == FlipperFilePath("nfc", "Card.nfc")
    assert FlipperFilePath.parse("apps/Games/x.fap") == FlipperFilePath("apps/Games", "x.fap")
    assert FlipperFilePath("", "favorites.txt").path_on_flipper == "/ext/favorites.txt"
    assert FlipperFilePath.from_json(path.to_json()) == path
    assert path.to_json() == {"folder": "nfc", "name": "My.Card.nfc"}


def test_name_filter() -> None:
    assert filter_key_name("Gar/age:Door*2026 é!") == "GarageDoor2026 !"
    assert filter_key_name("x" * 30) == "x" * 21
    assert filter_key_name("Gate+v1.2*" + "x" * 30, limit=34, keep="Gate+v1.2") == "Gate+v1.2" + "x" * 25
    assert is_valid_key_name("Door 1")
    assert not is_valid_key_name("Door/1")
    assert not is_valid_key_name("   ")
    assert len(filter_note("n" * 2000)) == 1024


def test_fff_parse_drops_comments_and_blank_values() -> None:
    pairs = parse_fff(b"# head\r\nA: 1\r\nB:\n: x\nC : two: parts\n\rnocolon\n")
    assert pairs == [("A", "1"), ("C", "two: parts"), ("nocolon", "nocolon")]
    assert serialize_fff([("A", "1"), ("C", "x")]) == b"A: 1\nC: x\n"


def test_fff_keeps_duplicate_keys() -> None:
    assert [v for k, v in parse_fff(IR) if k == "name"] == ["Power", "Vol_up"]


def test_parse_sub_ghz_key() -> None:
    parsed = parse_key(FlipperFilePath("subghz", "Gate.sub"), SUB_KEY)
    assert parsed.name == "Gate"
    assert parsed.key_type is KeyType.SUB_GHZ
    assert parsed.protocol == "Princeton"
    assert parsed.fields == [
        ("Protocol", "Princeton"),
        ("Key", "00 00 00 00 00 95 D5 D4"),
        ("Bits", "24"),
        ("Frequency", "433.92 MHz"),
        ("Modulation", "AM650"),
    ]
    assert parsed.total_time_ms is None


@pytest.mark.parametrize(
    ("frequency", "preset", "expected"),
    [
        ("433920000", "FuriHalSubGhzPresetOok650Async", ("433.92 MHz", "AM650")),
        ("868000000", "FuriHalSubGhzPreset2FSKDev476Async", ("868 MHz", "FM476")),
        ("315000001", "FuriHalSubGhzPresetCustom", ("315.000001 MHz", "Custom")),
        ("?", "Own", ("?", "Own")),
    ],
)
def test_sub_ghz_radio_settings(frequency: str, preset: str, expected: tuple[str, str]) -> None:
    content = f"Frequency: {frequency}\nPreset: {preset}\nProtocol: Princeton\nBit: 24\nKey: 00 01\nTE: 400\n"
    parsed = parse_key(FlipperFilePath("subghz", "Gate.sub"), content.encode())
    assert parsed.fields == [
        ("Protocol", "Princeton"),
        ("Key", "00 01"),
        ("Bits", "24"),
        ("Frequency", expected[0]),
        ("Modulation", expected[1]),
    ]


@pytest.mark.parametrize(("kind", "label"), [("DS1990", "Rom Data"), ("Cyfral", "Data"), ("Metakom", "Data")])
def test_parse_ibutton_version_2(kind: str, label: str) -> None:
    """What every current firmware writes; version 1 is in the test below."""
    content = f"Filetype: Flipper iButton key\nVersion: 2\nProtocol: {kind}\n{label}: 01 02\n".encode()
    parsed = parse_key(FlipperFilePath("ibutton", "Door.ibtn"), content)
    assert parsed.protocol == kind and parsed.fields == [("Key Type", kind), ("Data", "01 02")]


def test_parse_sub_ghz_raw_total_time() -> None:
    parsed = parse_key(FlipperFilePath("subghz", "Raw.sub"), SUB_RAW)
    # 500+1500+500+1500 + 1000000+2000000 microseconds, the bad token ignored
    assert parsed.total_time_ms == 3004
    assert raw_total_time_ms([("RAW_Data", "999")]) == 0


def test_parse_rfid_and_ibutton() -> None:
    content = b"Filetype: Flipper RFID key\nVersion: 1\nKey type: EM4100\nData: 01 02 03 04 05\n"
    rfid = parse_key(FlipperFilePath("lfrfid", "Tag.rfid"), content)
    assert rfid.fields == [("Key Type", "EM4100"), ("Data", "01 02 03 04 05")]
    assert rfid.protocol == "EM4100"
    ibtn = parse_key(FlipperFilePath("ibutton", "D.ibtn"), b"Key type: Dallas\nData: AA\n")
    assert ibtn.fields == [("Key Type", "Dallas"), ("Data", "AA")]


def test_parse_infrared() -> None:
    parsed = parse_key(FlipperFilePath("infrared", "TV.ir"), IR)
    assert parsed.ir_buttons == ["Power", "Vol_up"]
    assert parsed.protocol == "NECext"  # like Kotlin toMap(): the last value wins
    assert parsed.fields == [("Protocol", "NECext")]


def test_parse_nfc_prefers_shadow() -> None:
    path = FlipperFilePath("nfc", "Card.nfc")
    parsed = parse_key(path, NFC_CLASSIC)
    assert parsed.fields == [("Device Type", "Mifare Classic"), ("Uid", "01 02 03 04")]
    assert parsed.nfc["blocks"] == {
        0: "01 02 03 04 04 08 04 00 00 00 00 00 00 00 00 00",
        3: "FF FF FF FF FF FF FF 07 80 69 FF FF FF FF FF FF",
    }
    assert parsed.nfc["data_format_version"] == 2
    assert parsed.nfc_editable
    shadow = NFC_CLASSIC.replace(b"UID: 01 02 03 04", b"UID: AA BB CC DD")
    assert parse_key(path, NFC_CLASSIC, shadow=shadow).nfc["uid"] == "AA BB CC DD"


def test_nfc_not_editable_for_other_types() -> None:
    parsed = parse_key(FlipperFilePath("nfc", "U.nfc"), b"Version: 4\nDevice type: NTAG216\nUID: 04\n")
    assert not parsed.nfc_editable
    assert parsed.protocol == "NTAG216"


def test_unrecognized_file_shows_all_pairs() -> None:
    parsed = parse_key(FlipperFilePath("nfc", "x.txt"), b"A: 1\nB: 2\n")
    assert parsed.key_type is None
    assert parsed.protocol is None
    assert parsed.fields == [("A", "1"), ("B", "2")]
