"""MIFARE Classic dump model behind the NFC editor (no Qt).

Port of the Android app's ``components/nfceditor`` (MIT): ``NfcEditorStateProducerHelper``
(sector layout, cell kinds, saving) and ``NfcEditorState.invalidateBcc``. A dump is 16-byte
blocks grouped in sectors; each byte is two hex digits or ``??`` (unknown).

Differences from the Android app, all deliberate:

* the block check character (BCC) after the UID is recomputed only for 4-byte UIDs; 7-byte UIDs
  have no BCC in block 0, so Android's recomputation overwrites a data byte there;
* editing the UID in the card header also updates block 0 (Android only goes the other way);
* a block with more than 16 bytes keeps 16 (Android keeps 15).
"""

from __future__ import annotations

import re
from enum import Enum

from bflipper.core.keys import ParsedKey, serialize_fff

__all__ = ["BLOCK_BYTES", "UNKNOWN", "CellKind", "NfcDump", "normalize_cell"]

BLOCK_BYTES = 16
UNKNOWN = "??"
HEADER_FIELDS = ("UID", "ATQA", "SAK")
#: ``Mifare Classic type`` -> ``(sector count, blocks per sector)`` groups.
_LAYOUTS = {
    "1K": ((16, 4),),
    "4K": ((32, 4), (8, 16)),
    "MINI": ((5, 4),),
}
_TITLES = {"1K": "MIFARE Classic 1K", "4K": "MIFARE Classic 4K", "MINI": "MIFARE Classic Mini"}
_CELL = re.compile(r"[0-9A-F]{2}|\?\?")


class CellKind(Enum):
    """What a byte holds; the editor colours it."""

    DATA = "Data"
    UID = "Manufacturer data"
    KEY_A = "Key A"
    ACCESS_BITS = "Access bits"
    KEY_B = "Key B"


def normalize_cell(text: str) -> str | None:
    """``"a1"`` -> ``"A1"``; ``None`` unless the text is two hex digits or ``??``."""
    value = text.strip().upper()
    return value if _CELL.fullmatch(value) else None


def _split_line(line: str | None) -> list[str]:
    """``parseLine``: up to 16 two-character cells, missing ones as ``??``."""
    if line is None:
        return [UNKNOWN] * BLOCK_BYTES
    cells = []
    for token in line.split():
        token = token[:2].upper()
        cells.append(token if len(token) == 2 else (token + "?")[:2])
    cells = cells[:BLOCK_BYTES]
    return cells + [UNKNOWN] * (BLOCK_BYTES - len(cells))


class NfcDump:
    """An editable MIFARE Classic dump.

    Build it with :meth:`from_key`. Rows are blocks; :attr:`sectors` lists the block numbers of
    each sector. Header fields (UID, ATQA, SAK) exist for 1K and 4K cards only, like Android.
    """

    def __init__(self, pairs: list[tuple[str, str]], card_type: str) -> None:
        self._pairs = list(pairs)
        self.card_type = card_type
        values = dict(pairs)
        self.sectors: list[list[int]] = []
        block = 0
        for count, size in _LAYOUTS[card_type]:
            for _ in range(count):
                self.sectors.append(list(range(block, block + size)))
                block += size
        self.blocks: dict[int, list[str]] = {
            number: _split_line(values.get(f"Block {number}")) for sector in self.sectors for number in sector
        }
        self.header: dict[str, list[str]] = {}
        if card_type in ("1K", "4K"):
            for name in HEADER_FIELDS:
                self.header[name] = [c.upper() for c in (values.get(name) or "").split()]
        self.modified = False

    @classmethod
    def from_key(cls, parsed: ParsedKey) -> NfcDump | None:
        """The dump of an NFC key (its ``.shd`` if it has one); ``None`` if the editor can't open it."""
        card_type = str(parsed.nfc.get("mifare_classic_type") or "")
        if not parsed.nfc_editable or card_type not in _LAYOUTS:
            return None
        return cls(parsed.pairs, card_type)

    @property
    def title(self) -> str:
        """``"MIFARE Classic 1K"``."""
        return _TITLES[self.card_type]

    @property
    def block_count(self) -> int:
        """Number of blocks."""
        return len(self.blocks)

    def sector_of(self, block: int) -> int:
        """Sector index of a block."""
        for index, sector in enumerate(self.sectors):
            if block in sector:
                return index
        raise IndexError(block)

    def kind(self, block: int, column: int) -> CellKind:
        """What byte ``column`` of ``block`` holds (block 0 is manufacturer data, trailers hold keys)."""
        if block == 0:
            return CellKind.UID
        sector = self.sectors[self.sector_of(block)]
        if block != sector[-1]:
            return CellKind.DATA
        if column <= 5:
            return CellKind.KEY_A
        if column <= 8:
            return CellKind.ACCESS_BITS
        if column >= 10:
            return CellKind.KEY_B
        return CellKind.DATA

    def set_cell(self, block: int, column: int, text: str) -> bool:
        """Change one byte; ``False`` if ``text`` is not a valid byte. UID bytes update the header and BCC."""
        value = normalize_cell(text)
        if value is None:
            return False
        if self.blocks[block][column] != value:
            self.blocks[block][column] = value
            self.modified = True
            uid = self.header.get("UID")
            if block == 0 and uid is not None and column < len(uid):
                uid[column] = value
                self._update_bcc()
        return True

    def set_header(self, name: str, index: int, text: str) -> bool:
        """Change one byte of UID, ATQA or SAK; ``False`` if invalid. UID bytes update block 0 and BCC."""
        value = normalize_cell(text)
        cells = self.header.get(name)
        if value is None or cells is None or not 0 <= index < len(cells):
            return False
        if cells[index] != value:
            cells[index] = value
            self.modified = True
            if name == "UID":
                self.blocks[0][index] = value
                self._update_bcc()
        return True

    def _update_bcc(self) -> None:
        uid = self.blocks[0][:4]
        if len(self.header.get("UID", [])) != 4 or UNKNOWN in uid:
            return
        bcc = 0
        for cell in uid:
            bcc ^= int(cell, 16)
        self.blocks[0][4] = f"{bcc:02X}"

    def content(self) -> bytes:
        """The file with the edited blocks and header (``newContent``): ``Key: Value`` lines."""
        ordered: dict[str, str] = {}
        for key, value in self._pairs:
            ordered[key] = value
        for number in sorted(self.blocks):
            ordered[f"Block {number}"] = " ".join(self.blocks[number])
        for name, cells in self.header.items():
            ordered[name] = " ".join(cells)
        return serialize_fff(list(ordered.items()))
