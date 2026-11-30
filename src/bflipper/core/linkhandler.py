"""Register bFlipper for ``flipperkey:`` links and Flipper key files, for this user only.

The Android app gets these through intent filters (``components/deeplink``). On the desktop:

* Windows: ``HKCU\\Software\\Classes``: the ``flipperkey`` URL protocol, a ``bFlipper.Key``
  file type, and bFlipper in "Open with" of ``.sub .rfid .nfc .ir .ibtn`` (an existing default
  program for those files stays the default);
* Linux: a ``.desktop`` file for ``x-scheme-handler/flipperkey``, a MIME type for the key
  files and the icon of that entry, in ``$XDG_DATA_HOME`` (default ``~/.local/share``).

``https://flpr.app`` links open in the browser; bFlipper cannot take those over.

The system starts bFlipper as ``<command> -- <link or file>``: nothing after the ``--`` is read
as an option. A registration names the program it starts, so a copy can tell its own
registration from that of another copy (:func:`repair`, :func:`unregister_this_copy`).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from bflipper import resources
from bflipper.core import runtime

__all__ = [
    "KEY_EXTENSIONS",
    "SCHEME",
    "LinkHandlerError",
    "is_registered",
    "is_supported",
    "launch_command",
    "register",
    "repair",
    "unregister",
    "unregister_this_copy",
]

logger = logging.getLogger(__name__)

SCHEME = "flipperkey"
KEY_EXTENSIONS = (".sub", ".rfid", ".nfc", ".ir", ".ibtn")
PROG_ID = "bFlipper.Key"
MIME_TYPE = "application/x-flipper-key"
DESKTOP_FILE = "bflipper-links.desktop"
MIME_FILE = "bflipper-keys.xml"
ICON_FILE = "bflipper.svg"
_CLASSES = r"Software\Classes"
_MOVED = "The AppImage file was moved. Start bFlipper from its new place and turn this on again."


class LinkHandlerError(Exception):
    """Registering or unregistering failed (the message is meant for the user)."""


def is_supported() -> bool:
    """``True`` on Windows and Linux."""
    return sys.platform == "win32" or sys.platform.startswith("linux")


def launch_command() -> list[str]:
    """How the system should start bFlipper (``--`` and the link or file are added after it)."""
    if runtime.is_frozen():
        return runtime.launch_arguments()
    python = Path(sys.executable)
    windowless = python.with_name("pythonw.exe")
    if sys.platform == "win32" and windowless.is_file():
        python = windowless
    return [str(python), "-m", "bflipper"]


def _command_line(placeholder: str) -> str:
    """Windows command line: every part quoted, then ``-- "%1"``."""
    return " ".join([*(f'"{part}"' for part in launch_command()), "--", f'"{placeholder}"'])


def _same_program(first: str, second: str) -> bool:
    return os.path.normcase(os.path.normpath(first)) == os.path.normcase(os.path.normpath(second))


# ---------------------------------------------------------------------------------------------- Windows


def _winreg() -> Any:
    import winreg  # noqa: PLC0415 - Windows only

    return winreg


def _registry() -> Any | None:
    """The registry module on Windows, ``None`` elsewhere."""
    return _winreg() if sys.platform == "win32" else None


def _set(reg: Any, path: str, value: str, name: str = "") -> None:
    with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, path, 0, reg.KEY_WRITE) as key:
        reg.SetValueEx(key, name, 0, reg.REG_SZ, value)


def _get(reg: Any, path: str, name: str = "") -> str | None:
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, path) as key:
            value, _kind = reg.QueryValueEx(key, name)
    except OSError:
        return None
    return str(value)


def _delete_tree(reg: Any, path: str) -> None:
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, path, 0, reg.KEY_READ | reg.KEY_WRITE) as key:
            while True:
                try:
                    child = reg.EnumKey(key, 0)
                except OSError:
                    break
                _delete_tree(reg, f"{path}\\{child}")
        reg.DeleteKey(reg.HKEY_CURRENT_USER, path)
    except FileNotFoundError:
        pass


def _notify_shell() -> None:
    """Tell Explorer that file associations changed."""
    if sys.platform != "win32":
        return
    try:
        import ctypes  # noqa: PLC0415 - Windows only

        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)  # SHCNE_ASSOCCHANGED
    except (AttributeError, OSError):
        pass


def _register_windows(reg: Any) -> None:
    command = _command_line("%1")
    scheme = f"{_CLASSES}\\{SCHEME}"
    _set(reg, scheme, "URL:Flipper key link")
    _set(reg, scheme, "", "URL Protocol")
    _set(reg, f"{scheme}\\shell\\open\\command", command)
    prog = f"{_CLASSES}\\{PROG_ID}"
    _set(reg, prog, "Flipper key file")
    _set(reg, f"{prog}\\shell\\open\\command", command)
    for extension in KEY_EXTENSIONS:
        _set(reg, f"{_CLASSES}\\{extension}\\OpenWithProgids", "", PROG_ID)


def _unregister_windows(reg: Any) -> None:
    _delete_tree(reg, f"{_CLASSES}\\{SCHEME}")
    _delete_tree(reg, f"{_CLASSES}\\{PROG_ID}")
    for extension in KEY_EXTENSIONS:
        try:
            with reg.OpenKey(
                reg.HKEY_CURRENT_USER, f"{_CLASSES}\\{extension}\\OpenWithProgids", 0, reg.KEY_WRITE
            ) as key:
                reg.DeleteValue(key, PROG_ID)
        except FileNotFoundError:
            pass


def _registered_windows(reg: Any) -> bool:
    return _get(reg, f"{_CLASSES}\\{SCHEME}\\shell\\open\\command") == _command_line("%1")


def _registered_program_windows(reg: Any) -> str | None:
    match = re.match(r'\s*"([^"]+)"', _get(reg, f"{_CLASSES}\\{SCHEME}\\shell\\open\\command") or "")
    return match.group(1) if match else None


# ---------------------------------------------------------------------------------------------- Linux


def _data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


# Characters that make the Desktop Entry specification ask for a quoted argument in "Exec".
_EXEC_RESERVED = frozenset(" \t\n\"'\\><~|&;$*?#()`")
_VALUE_ESCAPES = {"\\": "\\\\", "\n": "\\n", "\t": "\\t", "\r": "\\r"}
_VALUE_UNESCAPES = {"\\": "\\", "n": "\n", "t": "\t", "r": "\r", "s": " "}


def _value(text: str) -> str:
    """``text`` as a desktop entry value of type string (a backslash is its escape character)."""
    escaped = "".join(_VALUE_ESCAPES.get(char, char) for char in text)
    return "\\s" + escaped[1:] if escaped.startswith(" ") else escaped  # a leading space would be cut


def _unvalue(text: str) -> str:
    """Undo :func:`_value`; an unknown escape keeps its backslash."""
    out = []
    chars = iter(text)
    for char in chars:
        if char == "\\":
            follower = next(chars, "")
            out.append(_VALUE_UNESCAPES.get(follower, "\\" + follower))
        else:
            out.append(char)
    return "".join(out)


def _exec_arg(argument: str) -> str:
    """One argument of an ``Exec`` line, quoted as the Desktop Entry specification asks.

    Inside double quotes a backslash goes before ``"``, a backtick, ``$`` and a backslash; a
    literal ``%`` is doubled, because a single one starts a field code. The result is then
    written as a string value, which doubles every backslash once more.
    """
    quoted = argument
    if not argument or _EXEC_RESERVED.intersection(argument):
        quoted = '"' + re.sub(r'(["`$\\])', r"\\\1", argument) + '"'
    return _value(quoted.replace("%", "%%"))


def _exec_args(line: str) -> list[str]:
    """The arguments of an ``Exec`` value; a field code such as ``%u`` stays as it is.

    Raises:
        ValueError: a quote is not closed.
    """
    arguments: list[str] = []
    word: list[str] | None = None  # None between two arguments
    quoted = False
    chars = iter(_unvalue(line))
    for char in chars:
        if char == '"':
            quoted, word = not quoted, word or []
        elif char in " \t\n" and not quoted:
            if word is not None:
                arguments.append("".join(word))
            word = None
        else:
            if char == "\\" and quoted:
                char = next(chars, "")
            elif char == "%":
                follower = next(chars, "")
                char = "%" if follower == "%" else "%" + follower
            word = [*(word or []), char]
    if quoted:
        raise ValueError("unclosed quote in the Exec line")
    if word is not None:
        arguments.append("".join(word))
    return arguments


def _desktop_text() -> str:
    command = launch_command()
    exec_line = " ".join(_exec_arg(part) for part in command)
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=bFlipper\n"
        "Comment=Open Flipper key links and key files\n"
        f"TryExec={_value(command[0])}\n"
        f"Exec={exec_line} -- %u\n"
        "Icon=bflipper\n"
        "Terminal=false\n"
        "NoDisplay=true\n"
        f"MimeType=x-scheme-handler/{SCHEME};{MIME_TYPE};\n"
    )


def _mime_text() -> str:
    globs = "".join(f'    <glob pattern="*{extension}"/>\n' for extension in KEY_EXTENSIONS)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<mime-info xmlns="http://www.freedesktop.org/standards/shared-mime-info">\n'
        f'  <mime-type type="{MIME_TYPE}">\n'
        "    <comment>Flipper key file</comment>\n"
        f"{globs}"
        "  </mime-type>\n"
        "</mime-info>\n"
    )


def _run(*command: str) -> None:
    """Run a desktop database tool if it is installed; failures are only logged."""
    if shutil.which(command[0]) is None:
        return
    try:
        subprocess.run(  # noqa: S603 - fixed tools
            command, check=False, capture_output=True, timeout=20, env=runtime.system_environment()
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("%s failed: %s", command[0], exc)


def _icon_path(data: Path) -> Path:
    return data / "icons" / "hicolor" / "scalable" / "apps" / ICON_FILE


def _touch_icon_theme(data: Path) -> None:
    """Icon caches are refreshed when the theme folder is newer than they are."""
    with contextlib.suppress(OSError):
        os.utime(data / "icons" / "hicolor")


def _write_icon(data: Path) -> None:
    """The picture for ``Icon=bflipper``; the registration works without it."""
    target = _icon_path(data)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(resources.app_icon_path(), target)
    except OSError as exc:
        logger.info("could not write %s: %s", target, exc)
        return
    _touch_icon_theme(data)


def _register_linux() -> None:
    data = _data_home()
    applications, packages = data / "applications", data / "mime" / "packages"
    applications.mkdir(parents=True, exist_ok=True)
    packages.mkdir(parents=True, exist_ok=True)
    (applications / DESKTOP_FILE).write_text(_desktop_text(), encoding="utf-8")
    (packages / MIME_FILE).write_text(_mime_text(), encoding="utf-8")
    _write_icon(data)
    _run("update-mime-database", str(data / "mime"))
    _run("update-desktop-database", str(applications))
    _run("xdg-mime", "default", DESKTOP_FILE, f"x-scheme-handler/{SCHEME}")


def _unregister_linux() -> None:
    data = _data_home()
    (data / "applications" / DESKTOP_FILE).unlink(missing_ok=True)
    (data / "mime" / "packages" / MIME_FILE).unlink(missing_ok=True)
    if _icon_path(data).is_file():
        _icon_path(data).unlink(missing_ok=True)
        _touch_icon_theme(data)
    _run("update-mime-database", str(data / "mime"))
    _run("update-desktop-database", str(data / "applications"))


def _registered_linux() -> bool:
    path = _data_home() / "applications" / DESKTOP_FILE
    try:
        return path.read_text(encoding="utf-8") == _desktop_text()
    except (OSError, ValueError):
        return False


def _registered_program_linux() -> str | None:
    try:
        lines = (_data_home() / "applications" / DESKTOP_FILE).read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return None
    for line in lines:
        if line.startswith("TryExec="):
            return _unvalue(line.partition("=")[2].strip()) or None
    for line in lines:  # written before the entry had "TryExec": the program is the first argument
        if line.startswith("Exec="):
            try:
                arguments = _exec_args(line.partition("=")[2])
            except ValueError:
                return None
            return arguments[0] or None if arguments else None
    return None


# ---------------------------------------------------------------------------------------------- API


def is_registered() -> bool:
    """``True`` when links and key files open this bFlipper (the current program path)."""
    reg = _registry()
    if reg is not None:
        return _registered_windows(reg)
    if sys.platform.startswith("linux"):
        return _registered_linux()
    return False


def _registered_program() -> str | None:
    """The program the registration starts; ``None`` without one, or when it cannot be read."""
    reg = _registry()
    if reg is not None:
        return _registered_program_windows(reg)
    if sys.platform.startswith("linux"):
        return _registered_program_linux()
    return None


def register() -> None:
    """Open ``flipperkey:`` links and key files with this bFlipper.

    Raises:
        LinkHandlerError: not supported here, the AppImage file is no longer where it was
            started from, or the system refused the change.
    """
    try:
        reg = _registry()
        if reg is None and not sys.platform.startswith("linux"):
            raise LinkHandlerError("Opening links with bFlipper is not supported on this system.")
        if not runtime.executable().exists():
            raise LinkHandlerError(_MOVED)  # the system would be told to start a file that is gone
        if reg is not None:
            _register_windows(reg)
            _notify_shell()
        else:
            _register_linux()
    except OSError as exc:
        raise LinkHandlerError(f"Could not register bFlipper: {exc.strerror or exc}") from exc


def unregister() -> None:
    """Undo :func:`register`.

    Raises:
        LinkHandlerError: the system refused the change.
    """
    try:
        reg = _registry()
        if reg is not None:
            _unregister_windows(reg)
            _notify_shell()
        elif sys.platform.startswith("linux"):
            _unregister_linux()
    except OSError as exc:
        raise LinkHandlerError(f"Could not unregister bFlipper: {exc.strerror or exc}") from exc


def repair() -> bool:
    """Write an outdated registration again; ``True`` when it did.

    Outdated is a registration whose program no longer exists (an AppImage that was renamed or
    replaced), and one that names this program in another form than :func:`register` writes
    now. The registration of another copy that still exists is left alone, and so is a system
    without a registration. Never raises; it works on files or the registry, so call it off
    the GUI thread.
    """
    try:
        program = _registered_program()
        if program is None or is_registered():
            return False
        if os.path.exists(program) and not _same_program(program, launch_command()[0]):
            return False
        register()
    except (LinkHandlerError, OSError, ValueError, IndexError) as exc:
        logger.info("the link registration was not repaired: %s", exc)
        return False
    logger.info("the link registration was written again (it named %s)", program)
    return True


def unregister_this_copy() -> bool:
    """Undo :func:`register` when the registration starts this copy; ``True`` when it did.

    For removing a copy: the registration of another copy stays.

    Raises:
        LinkHandlerError: the system refused the change.
    """
    program = _registered_program()
    if program is None or not _same_program(program, launch_command()[0]):
        return False
    unregister()
    return True
