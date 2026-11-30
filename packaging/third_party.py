"""The licence texts a release build carries for the software inside it.

A release file holds much more than bFlipper: Python, Qt and PySide6 (LGPL-3.0), the Python
packages bFlipper uses and, on Linux, libraries copied from the build machine. Their licences
ask for the notice and the licence text to travel with every copy. The spec file calls
:func:`collect` and puts the result in the folder ``licenses`` of the bundle:

- ``licenses/<package>/...``: the licence files each Python package ships in its metadata;
- ``licenses/<file>``: the texts in ``packaging/licenses`` for what ships none (the LGPL and
  the GPL for Qt and PySide6, ICU for the Unicode libraries inside the Qt wheel, pyserial,
  PyObjC);
- ``licenses/Python/LICENSE.txt``: the licence of the interpreter;
- ``licenses/system/<package>/copyright``: on Linux, the copyright file of every system
  package a library was copied from, with the common licence texts those files refer to.

NOTICE at the top of the repository names the components for a reader; keep the two in step.
A release build stops when a package has no text. Needs only the standard library and
``packaging``, which PyInstaller installs.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Sequence
from importlib import metadata
from pathlib import Path

__all__ = [
    "ALWAYS",
    "FOLDER",
    "TEXTS",
    "WITHOUT_OWN_TEXT",
    "MissingLicence",
    "canonical",
    "collect",
    "distributions",
    "licence_files",
    "python_licence",
    "system_notices",
]

#: Folder of the licence texts inside the bundle.
FOLDER = "licenses"
#: The texts kept in the repository for software that ships none.
TEXTS = Path(__file__).resolve().parent / "licenses"

_QT = ("LGPL-3.0.txt", "GPL-3.0.txt")
#: Packages without a licence file in their metadata, and the texts in :data:`TEXTS` for them.
WITHOUT_OWN_TEXT: dict[str, tuple[str, ...]] = {
    "pyside6": _QT,
    "pyside6-essentials": _QT,
    "pyside6-addons": _QT,
    "pyside6-pdf": _QT,
    "pyside6-webengine": _QT,
    "shiboken6": _QT,
    "pyserial": ("pyserial.txt",),
    "pyobjc-core": ("pyobjc.txt",),
    "pyobjc-framework-libdispatch": ("pyobjc.txt",),
}
#: Texts every bundle carries: Qt and PySide6 are in each of them, and the LGPL refers to
#: the GPL. ICU is inside the Qt wheel for Linux.
ALWAYS = (*_QT, "ICU.txt")

_LICENCE_NAME = re.compile(r"^(LICEN[CS]E|COPYING|NOTICE|AUTHORS)", re.IGNORECASE)
_COMMON = re.compile(r"/usr/share/common-licenses/([A-Za-z0-9.+-]+[A-Za-z0-9+])")
_COMMON_DIR = Path("/usr/share/common-licenses")
_DOC_DIR = Path("/usr/share/doc")


class MissingLicence(Exception):
    """Something in the bundle has no licence text to go with it."""


def canonical(name: str) -> str:
    """A package name the way package indexes compare it: lower case, runs of ``-_.`` as one ``-``."""
    return re.sub(r"[-_.]+", "-", name).lower()


def distributions(root: str = "bflipper") -> list[metadata.Distribution]:
    """Every installed package that ``root`` needs on this system, directly or not, without ``root``.

    The environment markers of the requirements are honoured, so the result is what a build
    on this system puts into the bundle (``winrt`` on Windows, ``pyobjc`` on macOS, ``dbus-fast``
    on Linux). Sorted by name.
    """
    from packaging.requirements import Requirement  # noqa: PLC0415 - the library, not this folder

    found: dict[str, metadata.Distribution] = {}

    def visit(name: str) -> None:
        key = canonical(name)
        if key in found:
            return
        try:
            distribution = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            return
        found[key] = distribution
        for line in distribution.requires or []:
            requirement = Requirement(line)
            if requirement.marker is None or requirement.marker.evaluate({"extra": ""}):
                visit(requirement.name)

    visit(root)
    found.pop(canonical(root), None)
    return [found[key] for key in sorted(found)]


def licence_files(distribution: metadata.Distribution) -> list[Path]:
    """The licence files a package carries in its metadata folder."""
    result = []
    for file in distribution.files or []:
        parts = file.parts
        if not any(part.endswith(".dist-info") for part in parts[:-1]):
            continue
        if "licenses" in parts[:-1] or "license_files" in parts[:-1] or _LICENCE_NAME.match(file.name):
            path = Path(str(distribution.locate_file(file)))
            if path.is_file():
                result.append(path)
    return sorted(result)


def python_licence() -> Path | None:
    """The licence file of the running interpreter, found the way ``license()`` finds it."""
    here = Path(os.__file__).resolve().parent
    for folder in (here.parent, here):
        for name in ("LICENSE.txt", "LICENSE"):
            if (folder / name).is_file():
                return folder / name
    return None


def _package_of(library: str) -> str | None:
    """The Debian package that owns ``library``, or ``None``."""
    real = os.path.realpath(library)
    candidates = []
    for path in (library, real):
        candidates.append(path)
        # With a merged /usr the package may have registered the file under the other name.
        candidates.append(path[4:] if path.startswith("/usr/") else "/usr" + path)
    for path in dict.fromkeys(candidates):
        done = subprocess.run(  # noqa: S603 - a fixed program
            ["dpkg-query", "-S", path],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode == 0 and ":" in done.stdout:
            return done.stdout.split(":", 1)[0].split(",", 1)[0].strip()
    return None


def system_notices(libraries: Iterable[str], *, strict: bool = False) -> list[tuple[str, str]]:
    """Copyright files of the system packages that ``libraries`` were copied from (Debian / Ubuntu).

    Args:
        libraries: source paths of the system libraries in the bundle.
        strict: raise when a library has no package or no copyright file.

    Returns:
        ``(path in the bundle, source file)`` pairs: ``licenses/system/<package>/copyright``, and
        ``licenses/system/common-licenses/<name>`` for every common licence text such a file
        names. Empty where ``dpkg-query`` is missing and ``strict`` is off.
    """
    libraries = sorted(set(libraries))
    if not libraries:
        return []
    if shutil.which("dpkg-query") is None:
        if strict:
            raise MissingLicence(
                "the copyright files of the copied system libraries are found with dpkg-query, which is "
                "missing here; a Linux release is built on Debian / Ubuntu"
            )
        print("third_party: no dpkg-query, so no copyright files for the copied system libraries")
        return []
    result: dict[str, str] = {}
    missing: list[str] = []
    for library in libraries:
        package = _package_of(library)
        copyright_file = _DOC_DIR / (package or "") / "copyright"
        if package is None or not copyright_file.is_file():
            missing.append(library)
            continue
        result[f"{FOLDER}/system/{package}/copyright"] = str(copyright_file)
        for name in _COMMON.findall(copyright_file.read_text(encoding="utf-8", errors="replace")):
            if (_COMMON_DIR / name).is_file():
                result[f"{FOLDER}/system/common-licenses/{name}"] = str((_COMMON_DIR / name).resolve())
    if missing:
        text = "no copyright file for the system libraries " + ", ".join(missing)
        if strict:
            raise MissingLicence(text)
        print(f"third_party: {text}")
    return sorted(result.items())


def collect(
    *,
    strict: bool = False,
    root: str = "bflipper",
    system_libraries: Sequence[str] = (),
) -> list[tuple[str, str]]:
    """Every licence text for the bundle, as ``(path in the bundle, source file)`` pairs.

    Args:
        strict: a release build. Raise :class:`MissingLicence` when a package, the interpreter
            or a copied system library has no text, instead of printing a warning.
        root: the package whose requirements are in the bundle.
        system_libraries: source paths of the libraries copied from the system (Linux).
    """
    result: dict[str, str] = {}
    missing: list[str] = []
    for name in ALWAYS:
        result[f"{FOLDER}/{name}"] = str(TEXTS / name)
    for distribution in distributions(root):
        name = distribution.metadata["Name"]
        files = licence_files(distribution)
        for file in files:
            result[f"{FOLDER}/{canonical(name)}/{file.name}"] = str(file)
        stand_in = WITHOUT_OWN_TEXT.get(canonical(name), ())
        for text in stand_in:
            result[f"{FOLDER}/{text}"] = str(TEXTS / text)
        if not files and not stand_in:
            missing.append(name)
    interpreter = python_licence()
    if interpreter is None:
        missing.append(f"Python ({sys.base_prefix})")
    else:
        result[f"{FOLDER}/Python/LICENSE.txt"] = str(interpreter)
    absent = [source for source in result.values() if not Path(source).is_file()]
    if absent:
        raise MissingLicence("these licence texts are missing: " + ", ".join(absent))
    if missing:
        text = (
            "no licence text for " + ", ".join(missing) + "; add it under packaging/licenses and name it in "
            "WITHOUT_OWN_TEXT (packaging/third_party.py) and in NOTICE"
        )
        if strict:
            raise MissingLicence(text)
        print(f"third_party: {text}")
    result.update(system_notices(system_libraries, strict=strict))
    return sorted(result.items())
