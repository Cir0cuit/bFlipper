"""Key files of the Flipper archive: types, paths, the Flipper File Format and display fields.

No Qt and no device access here.
"""

from bflipper.core.keys.fff import Pairs, parse_fff, serialize_fff
from bflipper.core.keys.parser import ParsedKey, parse_key, raw_total_time_ms
from bflipper.core.keys.types import (
    MAX_KEY_NAME_LENGTH,
    MAX_NOTE_LENGTH,
    SHADOW_EXTENSION,
    UI_INFRARED_EXTENSION,
    FileType,
    FlipperFilePath,
    KeyType,
    filter_key_name,
    filter_note,
    is_valid_key_name,
)

__all__ = [
    "MAX_KEY_NAME_LENGTH",
    "MAX_NOTE_LENGTH",
    "SHADOW_EXTENSION",
    "UI_INFRARED_EXTENSION",
    "FileType",
    "FlipperFilePath",
    "KeyType",
    "Pairs",
    "ParsedKey",
    "filter_key_name",
    "filter_note",
    "is_valid_key_name",
    "parse_fff",
    "parse_key",
    "raw_total_time_ms",
    "serialize_fff",
]
