"""Undo records for package and profile changes. UTC filenames sort by creation time."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from uiu import artifacts

from .profile import SnapshotEntry, State


class SnapshotError(RuntimeError):
    """A snapshot file that is missing, unreadable, or the wrong shape."""


@dataclass(frozen=True)
class PackageSnapshot:
    created: str
    serial: str
    packages: dict[str, str]

    def enabled_in(self) -> list[str]:
        return sorted(name for name, state in self.packages.items() if state == "enabled")

    def summary(self, path: Path) -> str:
        return f"snapshot {path.name} ({self.created})"


def _write_snapshot(directory: Path, serial: str, **data: Any) -> Path:
    """Keep the original filename unless another snapshot has the same second."""
    timestamp, created = stamp()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise SnapshotError(f"creating {directory}: {error}") from error
    try:
        body = artifacts.dumps({"created": created, "serial": serial, **data})
    except Exception as error:  # the encoder refuses values JSON cannot hold
        raise SnapshotError(f"encoding {directory}: {error}") from error
    sequence = 0
    while True:
        # "." sorts after "-" so the first collision sorts after the original.
        suffix = f".{sequence:06d}" if sequence else ""
        path = directory / f"{timestamp}{suffix}-{serial}.json"
        try:
            with path.open("xb") as file:
                file.write(body)
            return path
        except FileExistsError:
            sequence += 1
        except OSError as error:
            raise SnapshotError(f"writing {path}: {error}") from error


def read_json(path: Path) -> Any:
    try:
        body = path.read_bytes()
    except OSError as error:
        raise SnapshotError(f"reading {path}: {error}") from error
    try:
        return artifacts.loads(body)
    except (ValueError, json.JSONDecodeError) as error:
        raise SnapshotError(f"parsing {path}: {error}") from error


def write_package_snapshot(state: Path | str, serial: str, states: dict[str, str]) -> Path:
    return _write_snapshot(Path(state) / "snapshots", serial, packages=states)


def read_package_snapshot(path: Path | str) -> PackageSnapshot:
    body = read_json(Path(path))
    packages = body.get("packages") if isinstance(body, dict) else None
    if not isinstance(packages, dict) or not all(
        isinstance(name, str) and state in {"enabled", "disabled"}
        for name, state in packages.items()
    ):
        # Never turn corruption into "nothing to restore".
        raise SnapshotError(f"{path} is not a package snapshot")
    return PackageSnapshot(
        str(body.get("created", "")), str(body.get("serial", "")), dict(packages)
    )


def newest_package_snapshot(state: Path | str, serial: str) -> Path:
    return newest_file(Path(state) / "snapshots", serial)


def newest_file(directory: Path, serial: str) -> Path:
    newest = max(directory.glob(f"*-{serial}.json"), default=None)
    if newest is None:
        raise SnapshotError(f"no snapshots for {serial} under {directory}")
    return newest


def stamp() -> tuple[str, str]:
    """The filename stamp and the RFC3339 timestamp for one instant."""
    now = datetime.now(UTC).replace(microsecond=0)
    return now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class ProfileSnapshot:
    created: str
    serial: str
    entries: dict[str, SnapshotEntry] | None = None
    values: dict[str, str | None] | None = None

    def before(self) -> dict[str, SnapshotEntry]:
        """The entries to restore, including the older values-only shape."""
        if self.entries is not None:
            return self.entries
        if self.values is None:
            raise SnapshotError("not a profile snapshot")
        return {
            key: SnapshotEntry(State.EXPLICIT if value is not None else State.UNSET, value or "")
            for key, value in self.values.items()
        }


def write_profile_snapshot(
    state: Path | str, serial: str, entries: dict[str, SnapshotEntry]
) -> Path:
    rows = {key: {"state": item.state.value, "value": item.value} for key, item in entries.items()}
    return _write_snapshot(Path(state) / "profile", serial, entries=rows)


def _value(path: Path | str, key: str, value: Any) -> str | None:
    if value is not None and not isinstance(value, str):
        raise SnapshotError(f"{path}: {key}: value is not a string")
    return value


def _entry(path: Path | str, key: str, item: Any) -> SnapshotEntry:
    if not isinstance(item, dict):
        raise SnapshotError(f"{path}: malformed entry {key!r}")
    raw = item.get("state")
    try:
        # Only omitted or null states default to Unset, not arbitrary falsey values.
        state = State.UNSET if raw is None else State(raw)
    except ValueError as error:
        raise SnapshotError(f"{path}: {key}: {error}") from error
    return SnapshotEntry(state, _value(path, key, item.get("value")) or "")


def read_profile_snapshot(path: Path | str) -> ProfileSnapshot:
    body = read_json(Path(path))
    if not isinstance(body, dict):
        raise SnapshotError(f"{path} is not a profile snapshot")
    entries, values = body.get("entries"), body.get("values")
    if entries is not None and not isinstance(entries, dict):
        raise SnapshotError(f"{path}: entries is not an object")
    if values is not None and not isinstance(values, dict):
        raise SnapshotError(f"{path}: values is not an object")
    if entries is None and values is None:
        raise SnapshotError(f"{path} is not a profile snapshot")
    if entries is not None:
        entries = {key: _entry(path, key, item) for key, item in entries.items()}
    if values is not None:
        values = {key: _value(path, key, value) for key, value in values.items()}
    return ProfileSnapshot(
        str(body.get("created", "")), str(body.get("serial", "")), entries, values
    )
