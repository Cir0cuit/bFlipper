"""Flipper File Format as the Android app reads it: an ordered list of ``key: value`` pairs.

Port of ``FlipperFileFormat.fromFileContent`` / ``generateFileContent``
(``components/bridge/dao/api/.../model/FlipperKeyContent.kt``, MIT). Like the original, it
drops comments and pairs with a blank key or value, so a round trip is lossy; use it for
display, short links and the NFC editor, never to rewrite a file in place.
"""

from __future__ import annotations

__all__ = ["Pairs", "decode_text", "parse_fff", "serialize_fff"]

Pairs = list[tuple[str, str]]


def decode_text(data: bytes) -> str:
    """Decode file bytes as UTF-8, replacing invalid bytes."""
    return data.decode("utf-8", errors="replace")


def parse_fff(text: str | bytes) -> Pairs:
    """Parse file content into ordered ``(key, value)`` pairs; duplicate keys are kept.

    Lines are split on ``\\n`` and ``\\r``; lines starting with ``#`` are dropped; each line is
    split at its first ``:`` and both sides trimmed. A line without ``:`` yields the line as
    both key and value, exactly like Kotlin's ``substringBefore``/``substringAfter``.
    """
    if isinstance(text, bytes):
        text = decode_text(text)
    pairs: Pairs = []
    for line in text.replace("\r", "\n").split("\n"):
        if line.startswith("#"):
            continue
        if ":" in line:
            key, _, value = line.partition(":")
        else:
            key = value = line
        key, value = key.strip(), value.strip()
        if key and value:
            pairs.append((key, value))
    return pairs


def serialize_fff(pairs: Pairs) -> bytes:
    """``"Key: Value\\n"`` per pair, UTF-8."""
    return "".join(f"{key}: {value}\n" for key, value in pairs).encode("utf-8")
