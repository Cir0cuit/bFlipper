"""Options and help texts. ``bflipper-cli --help`` lists the commands, ``bflipper-cli ls --help`` explains one."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from typing import Any, NoReturn

from bflipper import __version__
from bflipper.cli._errors import CliError, ExitCode

__all__ = ["build_parser"]

_DESCRIPTION = """\
Work with a Flipper Zero from a terminal or a script, without the bFlipper window.

Paths on the Flipper start with /ext, the SD card: /ext/nfc is the folder with the NFC cards.
Close the bFlipper window first, or choose Disconnect in it: only one program at a time can use
the Flipper."""

_EPILOG = """\
examples:
  %(prog)s devices                          which Flippers are there
  %(prog)s ls /ext/nfc                      what is in a folder on the Flipper
  %(prog)s get /ext/nfc Desktop/            copy a folder to this computer
  %(prog)s put my_app.fap /ext/apps/Tools/  copy a file to the Flipper
  %(prog)s start NFC                        open an app on the Flipper

"%(prog)s COMMAND --help" explains a command.

which Flipper:
  Without --port or --ble it is the one saved in bFlipper, else the only one on USB.
  Pair a Flipper once in the bFlipper window before you use it over Bluetooth.

exit codes:
  0 done   1 failed   2 wrong options, or a question that needs --yes   3 no Flipper found
  4 the Flipper is in use by another program   130 cancelled (Ctrl+C)"""


class _Parser(argparse.ArgumentParser):
    """Raises :class:`CliError` for a wrong option, so that ``--json`` covers that case, too."""

    def error(self, message: str) -> NoReturn:
        raise CliError(ExitCode.USAGE, f'{message[:1].upper()}{message[1:]}. See "{self.prog} --help".')


class _HelpFormatter(argparse.RawDescriptionHelpFormatter):
    def __init__(self, prog: str) -> None:
        super().__init__(prog, max_help_position=28, width=96)


def _positive(kind: type[int] | type[float], most: float) -> Any:
    def check(text: str) -> float:
        try:
            value = kind(text)
        except ValueError:
            value = kind(0)
        if not 0 < value <= most:  # also false for "nan"
            raise argparse.ArgumentTypeError(f"{text} is not a number from 1 to {most:g}")
        return value

    return check


def _common(*, top: bool) -> _Parser:
    """The options that count before and after the command.

    The copy after the command sets nothing when it is not used, so it does not undo the other one.
    """

    def default(value: Any) -> Any:
        return value if top else argparse.SUPPRESS

    parser = _Parser(add_help=False)
    group = parser.add_argument_group("options for every command")
    link = group.add_mutually_exclusive_group()
    link.add_argument(
        "--port",
        metavar="PORT",
        default=default(""),
        help="use the Flipper on this USB port (COM5, /dev/ttyACM0), or the one on USB with this name",
    )
    link.add_argument(
        "--ble",
        metavar="ADDRESS",
        default=default(""),
        help="use the Flipper with this Bluetooth address; it must be paired with this computer",
    )
    group.add_argument(
        "--json", action="store_true", default=default(False), help="write the result as JSON, for scripts"
    )
    group.add_argument(
        "-q", "--quiet", action="store_true", default=default(False), help="write only results and errors"
    )
    group.add_argument(
        "--verbose", action="store_true", default=default(False), help="write a log to standard error, for bug reports"
    )
    return parser


def build_parser(prog: str) -> argparse.ArgumentParser:
    """The parser for ``prog``."""
    parser = _Parser(
        prog=prog,
        description=_DESCRIPTION,
        epilog=_EPILOG,
        formatter_class=_HelpFormatter,
        parents=[_common(top=True)],
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"bFlipper {__version__}")
    commands = parser.add_subparsers(dest="command_name", metavar="COMMAND", title="commands", parser_class=_Parser)

    def command(name: str, summary: str, details: str = "", examples: Sequence[str] = ()) -> argparse.ArgumentParser:
        text = summary[:1].upper() + summary[1:] + "."
        return commands.add_parser(
            name,
            help=summary,
            description=f"{text}\n\n{details}".strip(),
            epilog="examples:\n" + "\n".join(f"  {prog} {line}" for line in examples) if examples else None,
            formatter_class=_HelpFormatter,
            parents=[_common(top=False)],
            allow_abbrev=False,
        )

    def ask_first(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("-y", "--yes", action="store_true", help="do it without asking; scripts need this")

    sub = command("devices", "list the Flippers bFlipper can use")
    sub.add_argument("--bluetooth", action="store_true", help="look for Flippers over Bluetooth as well")
    sub.add_argument(
        "--seconds",
        type=_positive(float, 60),
        default=5.0,
        metavar="N",
        help="how long to look over Bluetooth (default: 5)",
    )

    sub = command("info", "show the Flipper's name, firmware, battery and free space")
    sub.add_argument("--all", action="store_true", help="show everything the Flipper tells about itself")

    sub = command(
        "ls",
        "list a folder on the Flipper",
        "One name in each line; folders end with /.",
        ("ls", "ls -l /ext/subghz", "--json ls /ext/apps"),
    )
    sub.add_argument("path", nargs="?", default="/ext", metavar="PATH", help="folder on the Flipper (default: /ext)")
    sub.add_argument("-a", "--all", action="store_true", help="also list hidden names, which start with a dot")
    sub.add_argument("-l", "--long", action="store_true", help="show the size of each file in bytes")

    sub = command(
        "get",
        "copy a file or folder from the Flipper to this computer",
        "When DEST is a folder, the copy goes into it. Otherwise DEST is the name of the copy.\n"
        "A folder is copied with everything in it. Files that are there already are replaced.",
        ("get /ext/nfc/Card.nfc", "get /ext/subghz backups/", "get /ext/nfc/Card.nfc office.nfc"),
    )
    sub.add_argument("source", metavar="SOURCE", help="file or folder on the Flipper")
    sub.add_argument("dest", nargs="?", default=".", metavar="DEST", help="where to on this computer (default: here)")
    sub.add_argument("-n", "--no-overwrite", action="store_true", help="fail when the copy is already there")

    sub = command(
        "put",
        "copy files and folders from this computer to the Flipper",
        "When DEST is a folder on the Flipper, the copies go into it. End DEST with / to create that\n"
        "folder when it is missing. Otherwise DEST is the name of the copy.\n"
        "A folder is copied with everything in it. Files that are there already are replaced, each one\n"
        "only when its new content is complete.",
        ("put Card.nfc /ext/nfc", "put dist/my_app.fap /ext/apps/Tools/", "put remotes /ext/infrared/living_room"),
    )
    sub.add_argument("sources", nargs="+", metavar="SOURCE", help="file or folder on this computer")
    sub.add_argument("dest", metavar="DEST", help="where to on the Flipper")
    sub.add_argument("-n", "--no-overwrite", action="store_true", help="copy nothing when a file is already there")
    sub.add_argument("--skip-invalid", action="store_true", help="leave out files with names the Flipper cannot store")

    sub = command(
        "cat",
        "write the content of a file on the Flipper to standard output",
        examples=("cat /ext/nfc/Card.nfc", "cat /ext/subghz/Gate.sub > Gate.sub"),
    )
    sub.add_argument("path", metavar="PATH", help="file on the Flipper")

    sub = command(
        "rm",
        "delete files and folders on the Flipper",
        "There is no way to get them back. A folder needs --recursive, and is deleted only after a\n"
        "question or with --yes.",
        ("rm /ext/nfc/Old.nfc", "rm --recursive --yes /ext/apps_data/my_app"),
    )
    sub.add_argument("paths", nargs="+", metavar="PATH", help="file or folder on the Flipper")
    sub.add_argument("-r", "--recursive", action="store_true", help="delete folders with everything in them")
    sub.add_argument("--missing-ok", action="store_true", help="do not fail when a file is not there")
    ask_first(sub)

    sub = command(
        "mkdir",
        "create folders on the Flipper",
        "Folders above it that are missing are created as well. A folder that is there already is fine.",
        ("mkdir /ext/nfc/office",),
    )
    sub.add_argument("paths", nargs="+", metavar="PATH", help="folder on the Flipper")
    sub.add_argument("-p", "--parents", action="store_true", help=argparse.SUPPRESS)  # what it does anyway

    sub = command(
        "mv",
        "rename or move files and folders on the Flipper",
        "When DEST is a folder, everything goes into it. Otherwise DEST is the new name.\nNothing is ever replaced.",
        ("mv /ext/nfc/Card.nfc /ext/nfc/Office.nfc", "mv /ext/nfc/a.nfc /ext/nfc/b.nfc /ext/nfc/old/"),
    )
    sub.add_argument("sources", nargs="+", metavar="SOURCE", help="file or folder on the Flipper")
    sub.add_argument("dest", metavar="DEST", help="new name or folder on the Flipper")

    sub = command(
        "start",
        "start an app on the Flipper",
        "APP is the name in the Flipper's menu, a .fap file on the SD card, or a file such as an NFC card,\n"
        "which opens in its app. ARGS go to the app.",
        ('start "Sub-GHz"', "start /ext/apps/Games/snake_game.fap", "start /ext/nfc/Card.nfc"),
    )
    sub.add_argument("app", metavar="APP", help="name of an app, or a file on the Flipper")
    sub.add_argument("args", nargs="*", metavar="ARGS", help="arguments for the app")

    sub = command(
        "screenshot",
        "save a picture of the Flipper's screen",
        examples=("screenshot", "screenshot menu.png", "screenshot --scale 1 - > screen.png"),
    )
    sub.add_argument(
        "file",
        nargs="?",
        default="",
        metavar="FILE",
        help='PNG file or a folder on this computer (default: here, with the date as name); "-" is standard output',
    )
    sub.add_argument(
        "--scale",
        type=_positive(int, 32),
        default=8,
        metavar="N",
        help="picture points for each point of the screen (default: 8)",
    )

    sub = command(
        "exec",
        "run a command of the Flipper's own command line (USB only)",
        '"exec help" lists the commands. They depend on the firmware, and some send radio signals or change\n'
        "files without asking. Those that reset, format, restart or turn off the Flipper ask first.\n"
        "The output is written while the command runs; with --json it comes at the end.",
        ('exec "storage info /ext"', "exec uptime", "exec --for 10 log", "exec --yes power reboot"),
    )
    ask_first(sub)
    sub.add_argument("command", nargs="+", metavar="COMMAND", help="the command and its arguments")
    limit = sub.add_mutually_exclusive_group()
    limit.add_argument(
        "--timeout",
        type=_positive(float, 86400),
        default=30.0,
        metavar="SECONDS",
        help="stop the command and fail after this time (default: 30)",
    )
    limit.add_argument(
        "--for",
        dest="seconds",
        type=_positive(float, 86400),
        metavar="SECONDS",
        help="let a command that never ends run this long, then stop it",
    )

    only = "only this part, for example keys or settings; can be used more than once (default: everything)"
    sub = command(
        "backup",
        "save the Flipper's settings and files in one file",
        "It ends with exit code 1 when a file could not be read; the rest is saved. The Flipper does not\n"
        "give out names with accents or non-English letters: over USB a warning lists them.\n"
        "The file is not encrypted. Over Bluetooth a full backup can take hours: use USB, or --only.",
        examples=("backup flipper.tgz", "backup backups/", "backup --only keys --overwrite keys.tgz"),
    )
    sub.add_argument(
        "file", metavar="FILE", help="file to write on this computer, or a folder: then the name has the date"
    )
    sub.add_argument("--only", action="append", default=[], metavar="PART", help=only)
    sub.add_argument("--overwrite", action="store_true", help="replace a backup with the same name")

    sub = command(
        "restore",
        "copy the files of a backup back to the Flipper",
        "Files on the Flipper that are not in the backup stay. When settings were restored the Flipper\n"
        "restarts at the end; settings and pairings need USB. Pairings of another Flipper and files of\n"
        "another firmware are left out unless you add --force.",
        ("restore flipper.tgz", "restore --yes --keep-existing flipper.tgz", "restore --only keys,settings old.tgz"),
    )
    sub.add_argument("file", metavar="FILE", help="backup on this computer")
    sub.add_argument("--only", action="append", default=[], metavar="PART", help=only)
    sub.add_argument("--keep-existing", action="store_true", help="do not replace files that are on the Flipper")
    sub.add_argument(
        "--force", action="store_true", help="also restore what belongs to another Flipper or another firmware"
    )
    ask_first(sub)

    sub = command(
        "install",
        "install a firmware package (.tgz)",
        "bFlipper cannot tell whether the file is genuine: install only what you downloaded from the\n"
        "firmware's own site. It needs an SD card and a battery level of 10% or a charger, and gets the\n"
        "Sub-GHz region data from the internet. When the command ends, the Flipper restarts and installs\n"
        "the update by itself.",
        ("install flipper-z-f7-update-1.5.1.tgz",),
    )
    sub.add_argument("file", metavar="FILE", help="update package on this computer")
    ask_first(sub)
    return parser
