"""Package inspection, disable and restore commands."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TextIO, TypedDict

from uiu import artifacts

from . import debloat, ratings, snapshots
from .adb import Device
from .command_support import CommandError


class ReportBase(TypedDict):
    pkg: str
    state: str
    tier: str


class ReportRow(ReportBase, total=False):
    """One package row: the JSON field names are a contract for agent prompts."""

    shared_user: str
    target_sdk: int
    rating: str
    rating_list: str
    description: str
    role: str


def report(
    device: Device,
    state: Path | str = ".state",
    *,
    as_json: bool = False,
    enabled_only: bool = False,
    out: TextIO | None = None,
) -> int:
    """One row per package with the facts that decide a keep or remove call."""
    stream = out or sys.stdout
    states = debloat.states(device)
    uids, sdks = debloat.package_facts(device)
    tiers = debloat.tiers(device)
    upstream = ratings.load_ratings(state)
    holders = debloat.role_holders(device)

    role_of = {holder: role for role, holder in sorted(holders.items()) if holder}

    enabled = sum(state == debloat.ENABLED for state in states.values())
    rows: list[ReportRow] = []
    for name, current in sorted(states.items()):
        if enabled_only and current != debloat.ENABLED:
            continue
        rating = upstream.by_package.get(name, ratings.Rating())
        description = rating.description.split("\n", 1)[0]
        row: ReportRow = {"pkg": name, "state": current, "tier": tiers.get(name, "")}
        if uids.get(name):
            row["shared_user"] = uids[name]
        if sdks.get(name):
            row["target_sdk"] = sdks[name]
        if rating.removal:
            row["rating"] = rating.removal
        if rating.list:
            row["rating_list"] = rating.list
        if description:
            row["description"] = description[:120]
        if role_of.get(name):
            row["role"] = role_of[name]
        rows.append(row)

    if as_json:
        stream.write(artifacts.dumps(rows).decode())
        return 0

    print(f"# {device.serial}: {len(rows)} shown, {enabled} enabled", file=stream)
    print(f"# ratings: {upstream} ({ratings.UAD_BRANCH})", file=stream)
    header = ["state", "tier", "shared uid", "sdk", "rating", "role", "package"]
    fields = ("tier", "shared_user", "target_sdk", "rating", "role")
    table = []
    for row in rows:
        cells = [str(row.get(field, "") or "-") for field in fields]
        table.append([row["state"], *cells, row["pkg"]])
    _table(header, table, stream)
    return 0


def _table(header: list[str], rows: list[list[str]], out: TextIO) -> None:
    """Print columns padded to their widest cell, two spaces apart."""
    table = [header, *rows]
    widths = [max(map(len, column)) for column in zip(*table, strict=True)]
    for row in table:
        line = "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True))
        print(line.rstrip(), file=out)


def health(device: Device, *, out: TextIO | None = None) -> int:
    stream = out or sys.stdout
    states = debloat.states(device)
    roles = sorted(debloat.role_holders(device).items())
    launchers = debloat.launchers(device)
    keyboard = debloat.keyboard(device)
    crashes = debloat.crashes(device)
    booted = debloat.boot_completed(device)

    active = [pkg for pkg in launchers if states.get(pkg) != debloat.DISABLED]

    problems = []
    if not booted:
        problems.append("boot not completed")
    if not active:
        problems.append("no enabled launcher: no home screen")
    if keyboard and states.get(keyboard) == debloat.DISABLED:
        problems.append(f"default keyboard {keyboard} is disabled")
    for role, holder in roles:
        if holder and states.get(holder) == debloat.DISABLED:
            problems.append(f"{role} role is held by disabled {holder}")

    print(f"launcher   {', '.join(active) or 'none'}", file=stream)
    print(f"keyboard   {keyboard or 'unset'}", file=stream)
    for role, holder in roles:
        print(f"{role.lower():<10} {holder or 'unset'}", file=stream)
    print(f"crashes    {crashes}", file=stream)

    if problems:
        print(f"\n{len(problems)} problem(s):", file=stream)
        for problem in problems:
            print(f"  {problem}", file=stream)
        raise CommandError("health check failed")
    print("\nok", file=stream)
    return 0


def _validate_packages(packages: list[str]) -> None:
    """Validate the entire list before issuing the first write."""
    for pkg in packages:
        if not debloat.valid_package(pkg):
            raise CommandError(f"not a package name: {json.dumps(pkg)}")


def _print_result(out: TextIO, pkg: str, result: tuple[bool, str], note: str = "") -> bool:
    ok, message = result
    verdict = "ok" if ok else "FAILED"
    print(f"{verdict:<8}  {pkg}  {message}{note}", file=out)
    return ok


def disable(
    device: Device,
    packages: list[str],
    state: Path | str = ".state",
    *,
    dry_run: bool = False,
    no_snapshot: bool = False,
    out: TextIO | None = None,
) -> int:
    """Disable the named packages for user 0, snapshotting first."""
    stream = out or sys.stdout
    if not packages:
        raise CommandError("no packages to disable")
    _validate_packages(packages)

    states = debloat.states(device)
    actionable = any(states.get(pkg) == debloat.ENABLED for pkg in packages)
    uids = debloat.package_facts(device)[0] if actionable else {}
    if actionable and not dry_run and not no_snapshot:
        path = snapshots.write_package_snapshot(state, device.serial, states)
        print(f"snapshot: {path}", file=stream)

    failed = 0
    absent = 0
    for pkg in packages:
        note = f"  [shares {uids[pkg]}]" if pkg in uids else ""
        current = debloat.state_of(states, pkg)
        # Check absence first so a preview never promises an impossible change.
        if current == debloat.ABSENT:
            print(f"absent    {pkg}  not installed", file=stream)
            absent += 1
        elif current == debloat.DISABLED:
            print(f"skipped   {pkg}  already disabled", file=stream)
        elif dry_run:
            print(f"would     pm disable-user --user 0 {pkg}{note}", file=stream)
        elif not _print_result(stream, pkg, debloat.disable(device, pkg), note):
            failed += 1

    if failed:
        raise CommandError(f"{failed} of {len(packages)} did not disable; read the messages above")
    if absent:
        print(
            f"\n{absent} package(s) are not on this device; trim the list if they are gone for good",
            file=stream,
        )
    return 0


def restore_packages(
    device: Device,
    state: Path | str = ".state",
    *,
    from_path: Path | str | None = None,
    dry_run: bool = False,
    out: TextIO | None = None,
) -> int:
    """Re-enable what the newest snapshot saw enabled and the device disabled."""
    stream = out or sys.stdout
    path = Path(from_path) if from_path else snapshots.newest_package_snapshot(state, device.serial)
    snapshot = snapshots.read_package_snapshot(path)
    if snapshot.serial != device.serial:
        raise CommandError(f"snapshot is for {snapshot.serial}, device is {device.serial}")

    states = debloat.states(device)
    print(snapshot.summary(path), file=stream)

    to_enable = [pkg for pkg in snapshot.enabled_in() if states.get(pkg) == debloat.DISABLED]
    if not to_enable:
        print("nothing to restore", file=stream)
        return 0
    _validate_packages(to_enable)

    failed = 0
    for pkg in to_enable:
        if dry_run:
            print(f"would     pm enable --user 0 {pkg}", file=stream)
        elif not _print_result(stream, pkg, debloat.enable(device, pkg)):
            failed += 1

    if failed:
        raise CommandError(f"{failed} of {len(to_enable)} did not re-enable")
    return 0
