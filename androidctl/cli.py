"""androidctl: parse device commands before loading the Android runtime."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from typing import NoReturn

from uiu import DEFAULT_STATE


class _Parser(argparse.ArgumentParser):
    """Argparse with the CLI's one-line error style instead of a usage block."""

    def error(self, message: str) -> NoReturn:
        print(f"androidctl: {message}", file=sys.stderr)
        raise SystemExit(2)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="androidctl",
        description="Apply declarative Android device state over adb.",
        allow_abbrev=False,
    )
    parser.add_argument("--serial", help="adb serial; defaults to the only attached device.")
    subcommands = parser.add_subparsers(dest="command", required=True)

    def subparser(name: str, help_text: str, *, state: str = "") -> argparse.ArgumentParser:
        child = subcommands.add_parser(name, help=help_text, allow_abbrev=False)
        # Allow --serial in either position without erasing the top-level value.
        child.add_argument("--serial", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        if state:
            child.add_argument("--state", default=DEFAULT_STATE, help=f"Directory for {state}.")
        return child

    reporting = subparser(
        "report", "List package states, roles and ratings.", state="cached ratings"
    )
    reporting.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON.")
    reporting.add_argument(
        "--enabled", dest="enabled_only", action="store_true", help="Only enabled packages."
    )

    disabling = subparser("disable", "Disable packages from a file or stdin.", state="snapshots")
    disabling.add_argument("list", nargs="?", help="File of package ids, one per line.")
    disabling.add_argument("--no-snapshot", action="store_true", help="Skip the pre-run snapshot.")

    restoring = subparser("restore", "Re-enable packages from a snapshot.", state="snapshots")
    for child in (disabling, restoring):
        child.add_argument("--dry-run", action="store_true", help="Print commands without changes.")

    subparser("health", "Check boot, launcher, keyboard, roles and crash buffer.")

    installing = subparser("install", "Install a checksum-verified release.", state="downloads")
    installing.add_argument("app", metavar="PACKAGE", help="Package id, e.g. dev.imranr.obtainium.")
    installing.add_argument("--asset", default="", help="Override the release asset name.")

    bootstrapping = subparser(
        "init", "Install bootstrap apps and start services.", state="downloads"
    )
    for child in (installing, bootstrapping):
        child.add_argument("--dry-run", action="store_true", help="Verify without installing.")

    applying = subparser(
        "apply", "Apply profiles and app settings. Dry run unless --yes.", state="snapshots"
    )
    applying.add_argument("--yes", action="store_true", help="Write the changes.")

    verifying = subparser("verify", "Report drift between the device and the declared state.")
    for child in (applying, verifying):
        child.add_argument("--files", action="append", help="Profile paths, in order. Repeatable.")

    reverting = subparser("revert", "Restore the settings saved before apply.", state="snapshots")
    for child in (restoring, reverting):
        child.add_argument(
            "--from", dest="from_path", help="Snapshot path; defaults to the newest."
        )

    syncing = subparser(
        "sync", "Preview or sync settings and app backups.", state="snapshots and undo files"
    )
    _sync(syncing)
    return parser


def _sync(parser: argparse.ArgumentParser) -> None:
    direction = parser.add_mutually_exclusive_group(required=True)
    direction.add_argument("--from-phone", action="store_true", help="Update repository files.")
    direction.add_argument("--to-phone", action="store_true", help="Apply repository values.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview only (default).")
    mode.add_argument("--yes", action="store_true", help="Write and verify the selected changes.")
    for option, metavar, description in (
        ("--key", "SECTION/KEY", "Limit profile sync to this key."),
        ("--app", "PACKAGE", "Compare a full app backup via the phone UI."),
        ("--allow-public-app", "ID", "Approve a new public Obtainium entry when pulling."),
    ):
        parser.add_argument(
            option, action="append", default=[], metavar=metavar, help=f"{description} Repeatable."
        )
    parser.add_argument("--profile", action="store_true", help="Also sync settings with --app.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="With --to-phone --yes, allow replacing differing app data.",
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Help and parse errors need neither the device drivers nor the policy engine.
    from . import dispatch

    try:
        try:
            status = dispatch.run(args)
        except KeyboardInterrupt:
            print("androidctl: interrupted", file=sys.stderr)
            status = 130
        except dispatch.ERRORS as error:
            print(f"androidctl: {error}", file=sys.stderr)
            status = 1
        sys.stdout.flush()
        return status
    except BrokenPipeError:
        # A command or its final flush can hit a closed pipe. Keep Python's
        # exit-time flush from printing another error.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
