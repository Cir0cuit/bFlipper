"""Firmware changelog formatting.

The changelog text comes from the firmware directory (``versions[].changelog``, Markdown). Port
of the Android ``ChangelogFormatterImpl`` (``components/changelog/impl/.../ChangelogFormatterImpl.kt``):
line breaks are normalised, GitHub pull-request and compare links become short Markdown links and
``@nick`` mentions become bold.
"""

from __future__ import annotations

import re

__all__ = ["format_changelog"]

_PR = re.compile(r"(^| )(https://github\.com/\S+/pull/([0-9]+))")
_COMPARE = re.compile(r"(^| )(https://github\.com/\S+/compare/(\S+))")
_NICKNAME = re.compile(r"(^| )@(\S+)")


def format_changelog(text: str) -> str:
    """Return ``text`` ready for a Markdown viewer.

    * ``\\r\\n\\r\\n`` becomes ``\\n\\n`` and every other ``\\r`` is dropped;
    * ``https://github.com/<repo>/pull/<n>`` becomes `` [#n](url) ``;
    * ``https://github.com/<repo>/compare/<tags>`` becomes `` [tags](url) ``;
    * ``@nick`` becomes `` **@nick** ``.

    Like the Android app, a link or mention is only matched at the start of the text or after a
    space.
    """
    text = text.replace("\r\n\r\n", "\n\n").replace("\r", "")
    text = _PR.sub(lambda m: f" [#{m.group(3)}]({m.group(2)}) ", text)
    text = _COMPARE.sub(lambda m: f" [{m.group(3)}]({m.group(2)}) ", text)
    return _NICKNAME.sub(lambda m: f" **@{m.group(2)}** ", text)
