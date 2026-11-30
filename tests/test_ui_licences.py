"""The Licences dialog says where the licence texts of this copy really are. Offscreen."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from bflipper import selftest
from bflipper.ui.pages.settings import _licences
from bflipper.ui.pages.settings._licences import LicencesDialog, licences_folder, licences_markdown

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def app() -> QApplication:
    instance = QApplication.instance()
    return instance if isinstance(instance, QApplication) else QApplication([])


@pytest.fixture
def release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """This process looks like a release build; returns the folder of its licence texts."""
    bundle = tmp_path / "bFlipper program" / "_internal"
    (bundle / "licenses").mkdir(parents=True)
    (bundle / "licenses" / "LGPL-3.0.txt").write_text("GNU LESSER GENERAL PUBLIC LICENSE\n")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    return bundle / "licenses"


def test_a_run_from_source_promises_no_folder(app: QApplication) -> None:
    assert licences_folder() is None
    text = " ".join(licences_markdown().split())
    assert "This copy runs from source code: Python and the libraries are installed separately" in text
    assert "that come with bFlipper" not in text, "LICENSE and NOTICE never held the texts of the libraries"
    dialog = LicencesDialog()
    try:
        shown = " ".join(dialog.browser.toPlainText().split())
        assert "GNU Lesser General Public License version 3 (LGPL-3.0)" in shown
        assert "can be replaced by other builds" in shown and "download.qt.io" in shown
        assert "installed separately" in shown
    finally:
        dialog.deleteLater()


def test_a_release_names_its_folder(app: QApplication, release: Path) -> None:
    assert licences_folder() == release
    text = " ".join(licences_markdown().split())
    assert f"are in the folder [`{release}`](file://" in text
    assert "%20" in text.split("](file://")[1].split(")")[0], "the space in the path is encoded in the link"
    assert "The file NOTICE next to that folder lists all of it." in text
    dialog = LicencesDialog()
    try:
        assert str(release) in dialog.browser.toPlainText()
        assert dialog.browser.openExternalLinks()  # a click opens the folder
        link = re.search(r'href="(file://[^"]+)"', dialog.browser.toHtml())
        assert link is not None
    finally:
        dialog.deleteLater()


def test_a_windows_path_is_shown_as_it_is(app: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    """Backslashes are escapes in Markdown: ``\\_internal`` must not lose its backslash."""
    folder = Path(r"C:\Users\someone\AppData\Local\Programs\bFlipper\_internal\licenses")
    monkeypatch.setattr(_licences, "licences_folder", lambda: folder)
    dialog = LicencesDialog()
    try:
        assert str(folder) in dialog.browser.toPlainText()
    finally:
        dialog.deleteLater()


def test_a_release_without_the_folder_does_not_point_at_it(
    app: QApplication, release: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (release / "LGPL-3.0.txt").unlink()
    release.rmdir()
    assert licences_folder() is None
    assert "installed separately" in licences_markdown()


def test_folder_name_is_the_one_the_build_fills() -> None:
    module_spec = importlib.util.spec_from_file_location("bflipper_third_party", ROOT / "packaging" / "third_party.py")
    assert module_spec is not None and module_spec.loader is not None
    third_party = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(third_party)
    assert _licences.LICENCES_FOLDER == third_party.FOLDER == "licenses"
    assert [name for name in selftest.BUNDLED_FILES if name.startswith("licenses/")] == [
        "licenses/LGPL-3.0.txt",
        "licenses/GPL-3.0.txt",
        "licenses/Python/LICENSE.txt",
    ]


def test_font_entry_says_what_the_glyph_data_is_used_for() -> None:
    """The dialog and NOTICE name the same two uses: the pairing code and the crash reason."""
    shown = " ".join(_licences.LICENCES_MARKDOWN.split())
    assert (
        "The glyph data used to read the pairing code and the crash reason from the Flipper's screen comes from "
        "the font HaxrCorp 4089, Copyright (c) sahwar, licensed under Creative Commons Attribution-ShareAlike 3.0."
    ) in shown
    notice = " ".join((ROOT / "NOTICE").read_text(encoding="utf-8").split())
    entry = notice.split("Glyph data of the font HaxrCorp 4089")[1].split("qFlipper")[0]
    assert "to recognise the Bluetooth pairing code and the reason on the crash screen" in entry
    assert "Copyright (c) sahwar" in entry and "Creative Commons Attribution-ShareAlike 3.0" in entry


def test_notice_lists_every_library_the_dialog_names() -> None:
    notice = (ROOT / "NOTICE").read_text(encoding="utf-8")
    listed = _licences.LICENCES_MARKDOWN.split("## Libraries")[1]
    names = re.findall(r"^- ([A-Za-z0-9]+)", listed, re.M)
    assert names == ["Qt", "Python", "bleak", "httpx", "cryptography", "platformdirs", "Pillow", "protobuf", "pyserial"]
    inside = notice.split("Software inside the release files")[1]
    for name in names:
        assert re.search(rf"\b{name}\b", inside), name
    for text in ("LGPL-3.0.txt", "GPL-3.0.txt", "Python/LICENSE.txt", "pyserial.txt", "pyobjc.txt", "ICU.txt"):
        assert text in inside, text
    assert "https://download.qt.io/official_releases/QtForPython/pyside6/" in inside
    assert "Settings, About, Licences" in " ".join(inside.split())
