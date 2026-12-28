"""Licences dialog: bFlipper's licence, the ported Android code, the method of Mfkey32, the IR data,
the protocol and font data and the libraries.

A release build carries the libraries and their licence texts (``packaging/third_party.py``
puts the texts in the folder ``licenses`` of the bundle); the dialog names that folder. A run
from source has no such folder: there the libraries are installed separately.
"""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QTextBrowser, QVBoxLayout, QWidget

from bflipper.core import runtime

__all__ = ["LICENCES_FOLDER", "LICENCES_MARKDOWN", "LicencesDialog", "licences_folder", "licences_markdown"]

#: Name of the folder with the licence texts among the program files of a release build.
LICENCES_FOLDER = "licenses"

LICENCES_MARKDOWN = """\
## bFlipper

Copyright (c) 2026 Cir0cuit. GNU General Public License version 3 (GPL-3.0-only).

## Flipper Android App

bFlipper ports behaviour, texts and the device pictures of the
[Flipper Android App](https://github.com/flipperdevices/Flipper-Android-App),
Copyright (c) 2020 Flipper Zero, MIT License.

## Mfkey32

Mfkey32 calculates keys with the method of [mfkey32v2](https://github.com/equipter/mfkey32v2) and
its library crapto1, Copyright (C) 2008-2014 bla and the Proxmark3 contributors, GPL-3.0-or-later.
bFlipper's calculation is written anew in Python.

## Infrared remote data

The remote library is downloaded from infrared.flipperzero.one when you use it; bFlipper does not
include it. Parts of it come from the
[Mi Remote database](https://github.com/ysard/mi_remote_database) and are licensed under the
GNU Affero General Public License v3.0 (AGPL-3.0).

## Flipper Zero protocol and font data

The protocol definitions bFlipper uses to talk to the Flipper come from
[flipperzero-protobuf](https://github.com/flipperdevices/flipperzero-protobuf), Copyright (c)
Flipper Devices Inc., GPL-3.0 as part of the Flipper Zero firmware. The glyph data used to read
the pairing code and the crash reason from the Flipper's screen comes from the font HaxrCorp 4089,
Copyright (c) sahwar, licensed under Creative Commons Attribution-ShareAlike 3.0.

## Libraries

bFlipper uses these libraries. A release of bFlipper contains them; each keeps its own licence.

- Qt and PySide6 (Qt for Python): GNU Lesser General Public License version 3 (LGPL-3.0).
  bFlipper uses them unchanged. They are separate files among the program files and can be
  replaced by other builds; their source code is at
  [download.qt.io](https://download.qt.io/official_releases/QtForPython/pyside6/).
- Python: Python Software Foundation License
- bleak: MIT
- httpx: BSD-3-Clause
- cryptography: Apache-2.0 or BSD-3-Clause
- platformdirs: MIT
- Pillow: MIT-CMU
- protobuf: BSD-3-Clause
- pyserial: BSD-3-Clause
"""

# The path as code: a Windows path has backslashes, which Markdown would take for escapes.
_IN_A_RELEASE = (
    "The licence texts of everything this copy contains, the LGPL and the GPL among them, are in the folder "
    "[`{folder}`]({link}). The file NOTICE next to that folder lists all of it."
)
_FROM_SOURCE = (
    "This copy runs from source code: Python and the libraries are installed separately, each with its own "
    "licence. A release of bFlipper has the licence texts in the folder `licenses` among its program files, "
    "and its file NOTICE lists everything it contains."
)


def licences_folder() -> Path | None:
    """The folder with the licence texts of this release build; ``None`` for a run from source."""
    bundle = getattr(sys, "_MEIPASS", None)
    if not runtime.is_frozen() or not bundle:
        return None
    folder = Path(bundle) / LICENCES_FOLDER
    return folder if folder.is_dir() else None


def licences_markdown() -> str:
    """:data:`LICENCES_MARKDOWN`, ending with where the licence texts of this copy are."""
    folder = licences_folder()
    if folder is None:
        return f"{LICENCES_MARKDOWN}\n{_FROM_SOURCE}\n"
    link = QUrl.fromLocalFile(str(folder)).toString(QUrl.ComponentFormattingOption.FullyEncoded)
    return f"{LICENCES_MARKDOWN}\n{_IN_A_RELEASE.format(folder=folder, link=link)}\n"


class LicencesDialog(QDialog):
    """Shows :func:`licences_markdown`; the link to the folder opens it in the file manager."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Licences")
        self.resize(560, 520)
        layout = QVBoxLayout(self)
        self.browser = QTextBrowser()
        self.browser.setOpenExternalLinks(True)
        self.browser.setMarkdown(licences_markdown())
        layout.addWidget(self.browser, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
