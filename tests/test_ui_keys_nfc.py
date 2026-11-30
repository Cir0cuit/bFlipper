"""NFC dump editor: the MIFARE Classic model and the editor screen (save as .shd, save as new key)."""

from __future__ import annotations

from PySide6.QtCore import Qt
from test_ui_keys_archive import CARD, Dialogs, Ui, app, click, dialogs, ui

from bflipper.core.keys import FlipperFilePath, parse_key
from bflipper.ui.pages.key_dialogs import KeyEditDialog
from bflipper.ui.pages.key_nfc_dump import UNKNOWN, CellKind, NfcDump, normalize_cell
from bflipper.ui.pages.key_nfc_editor import DumpModel, HeaderModel

__all__ = ["app", "dialogs", "ui"]  # shared fixtures

SHADOW = CARD.with_extension("shd")


def mifare(card_type: str = "1K", uid: str = "01 02 03 04", blocks: int = 64) -> bytes:
    lines = [
        "Filetype: Flipper NFC device",
        "Version: 4",
        "# comment",
        "Device type: Mifare Classic",
        f"UID: {uid}",
        "ATQA: 00 04",
        "SAK: 08",
        f"Mifare Classic type: {card_type}",
        "Data format version: 2",
    ]
    for number in range(blocks):
        lines.append(f"Block {number}: " + " ".join(f"{(number + i) % 256:02X}" for i in range(16)))
    return ("\n".join(lines) + "\n").encode()


def dump_of(content: bytes) -> NfcDump:
    dump = NfcDump.from_key(parse_key(CARD, content))
    assert dump is not None
    return dump


# ---------------------------------------------------------------------------------------------- model


def test_layouts() -> None:
    one_k = dump_of(mifare())
    assert len(one_k.sectors) == 16 and one_k.block_count == 64 and one_k.title == "MIFARE Classic 1K"
    four_k = dump_of(mifare("4K", blocks=256))
    assert len(four_k.sectors) == 40 and four_k.sectors[32] == list(range(128, 144))
    assert four_k.kind(143, 0) is CellKind.KEY_A and four_k.kind(142, 0) is CellKind.DATA
    mini = dump_of(mifare("MINI", blocks=20))
    assert len(mini.sectors) == 5 and mini.header == {}


def test_cell_kinds() -> None:
    dump = dump_of(mifare())
    assert dump.kind(0, 15) is CellKind.UID
    assert dump.kind(1, 0) is CellKind.DATA
    assert [dump.kind(3, c) for c in (0, 5, 6, 8, 9, 10, 15)] == [
        CellKind.KEY_A,
        CellKind.KEY_A,
        CellKind.ACCESS_BITS,
        CellKind.ACCESS_BITS,
        CellKind.DATA,
        CellKind.KEY_B,
        CellKind.KEY_B,
    ]


def test_missing_and_short_blocks() -> None:
    content = mifare(blocks=2).replace(b"Block 1: 01 02", b"Block 1: 1 02")
    dump = dump_of(content)
    assert dump.blocks[1][0] == "1?"
    assert dump.blocks[5] == [UNKNOWN] * 16


def test_normalize_cell() -> None:
    assert normalize_cell(" a1 ") == "A1"
    assert normalize_cell("??") == "??"
    assert normalize_cell("G1") is None and normalize_cell("1") is None and normalize_cell("123") is None


def test_unsupported_dumps() -> None:
    assert NfcDump.from_key(parse_key(CARD, b"Device type: NTAG216\nVersion: 4\n")) is None
    assert NfcDump.from_key(parse_key(CARD, mifare().replace(b"Version: 4", b"Version: 1"))) is None
    assert NfcDump.from_key(parse_key(CARD, mifare().replace(b"type: 1K", b"type: 2K"))) is None


def test_uid_edit_updates_header_and_bcc() -> None:
    dump = dump_of(mifare())
    assert dump.blocks[0][:5] == ["00", "01", "02", "03", "04"]
    assert dump.set_cell(0, 0, "aa")
    assert dump.header["UID"] == ["AA", "02", "03", "04"]
    assert dump.blocks[0][4] == f"{0xAA ^ 0x01 ^ 0x02 ^ 0x03:02X}"
    assert dump.set_header("UID", 3, "ff")
    assert dump.blocks[0][3] == "FF" and dump.blocks[0][4] == f"{0xAA ^ 0x01 ^ 0x02 ^ 0xFF:02X}"
    assert not dump.set_header("UID", 9, "00") and not dump.set_cell(1, 0, "zz")
    assert dump.modified


def test_seven_byte_uid_has_no_bcc() -> None:
    dump = dump_of(mifare(uid="04 11 22 33 44 55 66"))
    before = dump.blocks[0][7]
    dump.set_cell(0, 0, "05")
    assert dump.header["UID"][0] == "05" and dump.blocks[0][7] == before and dump.blocks[0][4] == "04"


def test_content_keeps_other_lines() -> None:
    dump = dump_of(mifare())
    dump.set_cell(4, 2, "EE")
    dump.set_header("ATQA", 1, "44")
    text = dump.content().decode()
    lines = text.splitlines()
    assert lines[:3] == ["Filetype: Flipper NFC device", "Version: 4", "Device type: Mifare Classic"]
    assert "Block 4: 04 05 EE 07 08 09 0A 0B 0C 0D 0E 0F 10 11 12 13" in lines
    assert "ATQA: 00 44" in lines and "# comment" not in text


# ---------------------------------------------------------------------------------------------- editor


def open_editor(ui: Ui) -> None:
    ui.page.store.add_key(CARD, mifare(), note="office")
    ui.page.open_key(ui.key(CARD))
    screen = ui.page.key_screen
    assert screen.dump_button.isVisible()
    click(screen.dump_button)
    assert ui.page.stack.currentWidget() is ui.page.editor


def data_model(ui: Ui) -> DumpModel:
    model = ui.page.editor.data_view.model()
    assert isinstance(model, DumpModel)
    return model


def test_editor_shows_sectors_and_header(ui: Ui) -> None:
    open_editor(ui)
    editor = ui.page.editor
    model = data_model(ui)
    assert model.rowCount() == 64 + 16 and model.columnCount() == 16  # a title row per sector
    assert model.data(model.index(0, 0)) == "Sector: 0" and model.block_at(0) is None
    assert model.row_of(4) == 6 and model.headerData(6, Qt.Orientation.Vertical) == "Block 4"
    assert not model.flags(model.index(0, 0)) & Qt.ItemFlag.ItemIsEditable
    assert editor.data_view.columnSpan(0, 0) == 16
    assert model.data(model.index(model.row_of(0), 0)) == "00"
    table = editor.header_view
    assert table.height() == table.verticalHeader().length() + 2 * table.frameWidth()
    header = editor.header_view.model()
    assert isinstance(header, HeaderModel)
    assert header.rowCount() == 3 and header.data(header.index(0, 3)) == "04"
    assert editor.card_title.text() == "MIFARE Classic 1K" and editor.header_card.isVisible()


def test_edit_and_save_writes_shadow(ui: Ui) -> None:
    open_editor(ui)
    model = data_model(ui)
    assert not model.setData(model.index(0, 0), "ab")  # a sector title
    assert not model.setData(model.index(model.row_of(1), 0), "xyz")
    assert model.setData(model.index(model.row_of(1), 0), "ab")
    assert ui.page.editor.modified
    click(ui.page.editor.save_button)
    assert not ui.page.editor.modified
    shadow = ui.page.store.read(SHADOW).decode()
    assert "Block 1: AB 02 03" in shadow
    assert ui.page.store.read(CARD) == mifare()  # the .nfc itself is unchanged
    assert ui.key(CARD).extra_files == (SHADOW,)
    assert ui.notes[-1] == "Card: dump saved"


def test_back_with_unsaved_changes(ui: Ui, dialogs: Dialogs) -> None:
    open_editor(ui)
    model = data_model(ui)
    model.setData(model.index(model.row_of(2), 0), "CC")
    back = ui.page.editor.findChildren(type(ui.page.editor.save_button))[0]
    assert back.text() == "Back"
    dialogs.save_changes = "cancel"
    click(back)
    assert ui.page.stack.currentWidget() is ui.page.editor
    dialogs.save_changes = "discard"
    click(back)
    assert ui.page.stack.currentWidget() is ui.page.key_screen
    assert not ui.page.store.local_file(SHADOW).exists() and ui.key(CARD).extra_files == ()


def test_back_and_save(ui: Ui, dialogs: Dialogs) -> None:
    open_editor(ui)
    data_model(ui).setData(data_model(ui).index(data_model(ui).row_of(2), 0), "CC")
    dialogs.save_changes = "save"
    ui.page._leave_editor()
    assert ui.page.stack.currentWidget() is ui.page.key_screen
    assert "Block 2: CC" in ui.page.store.read(SHADOW).decode()


def test_save_dump_as_new_key(ui: Ui) -> None:
    open_editor(ui)
    data_model(ui).setData(data_model(ui).index(data_model(ui).row_of(5), 5), "55")
    click(ui.page.editor.save_as_button)
    dialog = ui.page.dialog
    assert isinstance(dialog, KeyEditDialog)
    assert dialog.windowTitle() == "Save dump as…" and dialog.name.text() == "Card_1"
    assert dialog.note.toPlainText() == "office"
    dialog.name.setText("Copy")
    click(dialog.save_button)
    copy = FlipperFilePath("nfc", "Copy.nfc")
    assert "Block 5: 05 06 07 08 09 55" in ui.page.store.read(copy).decode()
    assert not ui.page.store.local_file(SHADOW).exists()
    assert ui.page.stack.currentWidget() is ui.page.key_screen and ui.page.key_screen.name.text() == "Copy"
    assert ui.notes[-1] == "Copy saved to Archive"
