"""Firmware changelog formatting (port of ChangelogFormatterImpl)."""

from __future__ import annotations

from bflipper.core.cloud.changelog import format_changelog


def test_line_breaks() -> None:
    assert format_changelog("a\r\n\r\nb\r\nc") == "a\n\nb\nc"


def test_pull_request_link() -> None:
    text = "Fix NFC https://github.com/flipperdevices/flipperzero-firmware/pull/4123"
    assert format_changelog(text) == (
        "Fix NFC [#4123](https://github.com/flipperdevices/flipperzero-firmware/pull/4123) "
    )


def test_compare_link_at_start() -> None:
    text = "https://github.com/flipperdevices/flipperzero-firmware/compare/1.5.0...1.5.1"
    assert format_changelog(text) == (
        " [1.5.0...1.5.1](https://github.com/flipperdevices/flipperzero-firmware/compare/1.5.0...1.5.1) "
    )


def test_nickname() -> None:
    assert format_changelog("thanks @hedger") == "thanks **@hedger** "


def test_mentions_inside_words_stay() -> None:
    text = "mail me@example.com or see (https://github.com/x/y/pull/1)"
    assert format_changelog(text) == text
