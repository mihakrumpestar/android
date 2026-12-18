"""Values shared by the profile parser, device stores and snapshot readers."""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from .adb import Device


class ProfileError(ValueError):
    """A profile line, key or value a store refuses."""


class State(StrEnum):
    """Where a value came from.

    Explicit means somebody set it. Implicit means the platform derives it, so a
    write would not stick. Unset means the store has nothing to say for the key.
    """

    UNSET = "unset"
    IMPLICIT = "implicit"
    EXPLICIT = "explicit"


@dataclass(frozen=True)
class Entry:
    """One namespace/key/value triple plus the reason it is wanted."""

    namespace: str
    key: str
    value: str = ""
    reason: str = ""


Profile = list[Entry]


@dataclass(frozen=True)
class SnapshotEntry:
    """One key's state before a run, so the run can be undone."""

    state: State
    value: str = ""


class Store(Protocol):
    """One declarative store, with the three operations apply, verify and revert.

    A store with no unset state returns False from `reset`.
    """

    def read(self, device: Device, entry: Entry) -> tuple[str, State]: ...

    def write(self, device: Device, entry: Entry) -> tuple[bool, str]: ...

    def reset(self, device: Device, entry: Entry) -> tuple[bool, str]: ...


def key(entry: Entry) -> str:
    """Name an entry in output and in snapshots."""
    return f"{entry.namespace}/{entry.key}"


def _q(value: str) -> str:
    """Render a string for an error message, with JSON's escaping rules."""
    return json.dumps(value, ensure_ascii=False)
