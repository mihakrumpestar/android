"""Command line entry point for the recipe runner."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

from . import DEFAULT_APPS, DEFAULT_STATE


class _Chain(argparse.Action):
    """Keep interleaved --tap and --step arguments in execution order."""

    def __call__(self, parser, namespace, values, option_string=None):
        if namespace.chain is None:
            namespace.chain = []
        namespace.chain.append(((option_string or "").lstrip("-"), values))


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--apps",
        default=DEFAULT_APPS,
        metavar="DIR",
        help="public app tree (default: %(default)s); private apps are included too",
    )
    common.add_argument(
        "--secrets",
        metavar="DIR",
        help="private exports and apps (default: $ANDROID_SECRETS_DIR or secrets)",
    )
    common.add_argument(
        "--state", default=DEFAULT_STATE, metavar="DIR", help="undo copies (default: %(default)s)"
    )
    common.add_argument("--serial", help="device serial; defaults to the only attached device")

    parser = argparse.ArgumentParser(
        prog="uiu",
        description="Replay declarative Android UI recipes through uiautomator2.",
        allow_abbrev=False,
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    def subparser(name: str, help_text: str) -> argparse.ArgumentParser:
        return subcommands.add_parser(
            name, parents=[common], help=help_text, description=help_text, allow_abbrev=False
        )

    subparser("list", "list app files and whether each one has a stored export")
    probing = subparser("probe", "print the screen as ready-to-paste selectors, tapping as it goes")
    probing.add_argument(
        "--launch", default="", metavar="COMPONENT", help="activity component to start first"
    )
    probing.add_argument("--clear", action="store_true", help="stop the app before launching")
    for option, description in (
        ("--tap", """tap a selector, e.g. '{"desc": "Settings"}'; repeat to chain"""),
        ("--step", """replay a step, e.g. '{"tap": {"selector": {"text": "Settings"}}}'"""),
    ):
        probing.add_argument(option, dest="chain", action=_Chain, metavar="JSON", help=description)
    probing.add_argument(
        "--all", action="store_true", help="also print structural nodes that carry only an id"
    )

    for name, description in (
        ("backup", "run a recipe's backup steps and report the artifact's hash"),
        ("setup", "apply in-app settings that have no export"),
        ("verify", "compare a fresh export with the stored artifact"),
        ("restore", "restore a stored artifact without silently overwriting unexported state"),
    ):
        child = subparser(name, description)
        child.add_argument("--app", required=True, metavar="PACKAGE", help="recipe package id")
        child.add_argument(
            "--trace",
            action="store_true",
            default=os.environ.get("UIU_TRACE", "") not in ("", "0", "false"),
            help="print step timings to stderr (also enabled by UIU_TRACE=1)",
        )
        if name == "restore":
            child.add_argument("--force", action="store_true", help="overwrite differing app data")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Keep --help and argument errors independent of the recipe engine.
    from . import commands
    from .store import Store

    store = Store(apps=args.apps, secrets=args.secrets, state=args.state)
    try:
        if args.command == "list":
            return commands.list_recipes(store)
        if args.command == "probe":
            return commands.probe(
                args.serial,
                launch=args.launch,
                clear=args.clear,
                chain=args.chain or [],
                show_all=args.all,
            )
        if args.command == "restore":
            return commands.restore(
                store, args.app, args.serial, force=args.force, trace=args.trace
            )
        run = {"backup": commands.backup, "setup": commands.setup, "verify": commands.verify}
        return run[args.command](store, args.app, args.serial, trace=args.trace)
    except BrokenPipeError:
        # A closed pipe is how `| head` ends, not a failure of the command.
        return 0
    except KeyboardInterrupt:
        print("uiu: interrupted", file=sys.stderr)
        return 130
    except commands.ERRORS as error:
        print(f"uiu: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
