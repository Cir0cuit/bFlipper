"""The page registry."""

from __future__ import annotations

import pytest

from bflipper.ui.pages import Page, _base, register_page, registered_pages


def test_duplicate_section_is_rejected() -> None:
    registered_pages()

    class Other(Page):
        section = "device"
        title = "Other"

    with pytest.raises(ValueError, match="already used"):
        register_page(Other)


def test_section_is_required() -> None:
    class NoSection(Page):
        title = "x"

    with pytest.raises(ValueError, match="no section"):
        register_page(NoSection)


def test_new_page_is_listed_by_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_base, "_REGISTRY", dict(_base._REGISTRY))

    @register_page
    class Extra(Page):
        section = "extra"
        title = "Extra"
        order = 35

    sections = [cls.section for cls in registered_pages()]
    assert sections.index("extra") == sections.index("apps") + 1
