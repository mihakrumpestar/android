"""Resolve local inputs before opening a device, then run one command."""

import argparse
import json
import sys
from pathlib import Path

from uiu.store import StoreError

from . import apps, commands, debloat, profile, sync
from .adb import Adb, AdbError
from .ratings import RatingsError
from .snapshots import SnapshotError

ERRORS = (
    commands.CommandError,
    AdbError,
    SnapshotError,
    StoreError,
    RatingsError,
    apps.AppError,
    profile.ProfileError,
)


def run(args: argparse.Namespace) -> int:
    match args.command:
        case "sync":
            try:
                return sync.run(args)
            except (OSError, ValueError) as error:
                raise commands.CommandError(f"sync failed: {error}") from error
        case "report":
            return commands.report(
                Adb(args.serial), args.state, as_json=args.as_json, enabled_only=args.enabled_only
            )
        case "health":
            return commands.health(Adb(args.serial))
        case "disable":
            packages = _packages(args.list)
            return commands.disable(
                Adb(args.serial),
                packages,
                args.state,
                dry_run=args.dry_run,
                no_snapshot=args.no_snapshot,
            )
        case "restore":
            return commands.restore_packages(
                Adb(args.serial), args.state, from_path=args.from_path, dry_run=args.dry_run
            )
        case "install":
            spec = apps.load(args.app)
            return commands.install_app(
                Adb(args.serial), spec, args.state, asset=args.asset, dry_run=args.dry_run
            )
        case "init":
            specs = apps.load_many(_packages(commands.INIT_FILE))
            return commands.init_device(Adb(args.serial), specs, args.state, dry_run=args.dry_run)
        case "apply" | "verify":
            entries = commands.load_policy(_files(args.files))
            client = Adb(args.serial)
            if args.command == "apply":
                return commands.apply(client, state=args.state, yes=args.yes, entries=entries)
            return commands.verify(client, entries=entries)
        case "revert":
            return commands.revert(Adb(args.serial), args.state, from_path=args.from_path)
        case _:
            raise commands.CommandError(f"unknown command: {args.command}")


def _files(values: list[str] | None) -> list[str] | None:
    """Accept repeated flags and comma-separated paths."""
    if not values:
        return None
    return [part for value in values for part in value.split(",") if part]


def _packages(path: str | None) -> list[str]:
    """Read package IDs from a file or stdin, skipping blanks and comments."""
    try:
        text = sys.stdin.read() if path is None else Path(path).read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise commands.CommandError(f"reading {path}: not UTF-8: {error}") from error
    except OSError as error:
        raise commands.CommandError(f"reading {path}: {error}") from error
    lines = (line.strip() for line in text.splitlines())
    packages = [line for line in lines if line and not line.startswith("#")]
    for package in packages:
        if not debloat.valid_package(package):
            raise commands.CommandError(f"not a package name: {json.dumps(package)}")
    return packages
