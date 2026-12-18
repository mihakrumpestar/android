"""Apply, verify and roll back a selection of profile entries."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TextIO

from . import debloat, profile, snapshots
from .adb import AdbError, Device
from .command_support import CommandError, quote


def read_current(
    device: Device, entries: profile.Profile
) -> tuple[dict[str, tuple[str, profile.State]], dict[str, str]]:
    """Read only applicable entries, retaining missing packages for ordered reporting."""
    installed = debloat.installed(device) if entries else set()
    applicable: profile.Profile = []
    skipped: dict[str, str] = {}
    for entry in entries:
        try:
            packages = profile.packages(entry)
        except ValueError as error:
            raise CommandError(f"{profile.key(entry)}: {error}") from error
        missing = next((pkg for pkg in packages if pkg not in installed), None)
        if missing:
            skipped[profile.key(entry)] = missing
        else:
            applicable.append(entry)
    return profile.read_many(device, applicable), skipped


def apply(
    device: Device,
    entries: profile.Profile,
    state: Path | str = ".state",
    *,
    yes: bool = False,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Report every profile entry, and write the ones that differ with --yes."""
    stream: TextIO = out or sys.stdout
    errors: TextIO = err or sys.stderr
    before, skipped = read_current(device, entries)
    changed: dict[str, profile.SnapshotEntry] = {}
    for entry in entries:
        key = profile.key(entry)
        if key in skipped:
            print(f"  {'skip':<6} {key}  ({skipped[key]} not installed)", file=stream)
            continue
        current, previous_state = before[key]
        same = profile.satisfied(entry, current, previous_state)
        marker = "same" if same else ("write" if yes else "would")
        if yes and not same:
            changed[key] = profile.SnapshotEntry(previous_state, current)
        print(f"  {marker:<6} {key} = {entry.value}  ({entry.reason})", file=stream)

    note = _skip_note(len(skipped))
    if not yes:
        print(f"\ndry run; re-run with --yes to write{note}", file=stream)
        return 0
    if not changed:
        print(f"\nnothing to do; every applicable entry already matches{note}", file=stream)
        return 0

    path = snapshots.write_profile_snapshot(state, device.serial, changed)
    print(f"\nsnapshot: {path}", file=stream)

    failed = 0
    for entry in entries:
        if profile.key(entry) not in changed:
            continue
        store = profile.store_for(entry)
        ok, message = store.write(device, entry)
        if not ok:
            failed += 1
            print(f"  FAILED  {profile.key(entry)}  {message}", file=errors)
            continue
        ok, message = _readback(device, store, entry)
        if not ok:
            failed += 1
            print(f"  IGNORED {profile.key(entry)}  {message}", file=errors)
    if failed:
        raise CommandError(f"{failed} of {len(changed)} writes did not take effect")
    print(f"applied {len(changed)} entries{note}", file=stream)
    return 0


def verify(
    device: Device,
    entries: profile.Profile,
    *,
    out: TextIO | None = None,
) -> int:
    """Report where the device differs from the profiles. Writes nothing."""
    stream: TextIO = out or sys.stdout
    current_values, skipped = read_current(device, entries)

    drift = 0
    for entry in entries:
        key = profile.key(entry)
        if key in skipped:
            print(f"  {'skip':<6} {key}  ({skipped[key]} not installed)", file=stream)
            continue
        current, state = current_values[key]
        if state == profile.State.UNSET:
            print(f"  unset   {key} (want {quote(entry.value)})", file=stream)
            drift += 1
        elif profile.satisfied(entry, current, state):
            print(f"  ok      {key} = {current}", file=stream)
        else:
            print(
                f"  drift   {key} is {quote(current)} ({state.value}), want {quote(entry.value)}",
                file=stream,
            )
            drift += 1
    if drift:
        raise CommandError(f"{drift} entr(ies) differ from the profile")
    print(f"\nall entries match{_skip_note(len(skipped))}", file=stream)
    return 0


def revert(
    device: Device,
    state: Path | str = ".state",
    *,
    from_path: Path | str | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Write back the values captured before the last apply."""
    stream: TextIO = out or sys.stdout
    errors: TextIO = err or sys.stderr
    path = (
        Path(from_path)
        if from_path
        else snapshots.newest_file(Path(state) / "profile", device.serial)
    )
    snapshot = snapshots.read_profile_snapshot(path)
    before = snapshot.before()
    if snapshot.serial != device.serial:
        raise CommandError(f"snapshot is for {snapshot.serial}, device is {device.serial}")

    print(f"snapshot {path.name} ({snapshot.created})", file=stream)
    failed = 0
    for key in sorted(before):
        if "/" not in key:
            raise CommandError(f"malformed snapshot key {key!r}")
        namespace, _, name = key.partition("/")
        store = profile.section_store(namespace)
        if store is None:
            failed += 1
            print(f"  FAILED  {key}  unknown section [{namespace}]", file=errors)
            continue
        previous = before[key]
        # A derived value must be restored by removing the explicit override.
        reset = previous.state is not profile.State.EXPLICIT
        entry = profile.Entry(namespace, name, "" if reset else previous.value)
        ok, message = store.reset(device, entry) if reset else store.write(device, entry)
        if ok:
            ok, message = _readback(device, store, entry, reset=reset)
        if not ok:
            failed += 1
            print(f"  FAILED  {key}  {message}", file=errors)
        elif previous.state is profile.State.EXPLICIT:
            print(f"  restore {key} = {previous.value}", file=stream)
        elif previous.state is profile.State.IMPLICIT:
            print(f"  reset   {key} (was {previous.value})", file=stream)
        else:
            print(f"  unset   {key}", file=stream)

    if failed:
        raise CommandError(f"{failed} of {len(before)} could not be restored")
    print(f"reverted {len(before)} entr(ies)", file=stream)
    return 0


def _readback(
    device: Device, store: profile.Store, entry: profile.Entry, *, reset: bool = False
) -> tuple[bool, str]:
    try:
        got, state = store.read(device, entry)
    except (AdbError, profile.ProfileError) as error:
        return False, str(error)
    matches = profile.reset_ok if reset else profile.satisfied
    if matches(entry, got, state):
        return True, ""
    detail = " after the reset" if reset else f', want "{entry.value}"'
    return False, f'device holds "{got}" ({state.value}){detail}'


def _skip_note(count: int) -> str:
    return f" ({count} skipped)" if count else ""
