"""Ordered profile entries, routed by section to Settings, DeviceConfig or an app store."""

from __future__ import annotations

import re
from dataclasses import replace

from .adb import AdbError, Device
from .profile_parsers import _DOMAIN_CODES
from .profile_reads import read_entries
from .profile_stores import (
    DEVICE_CONFIG,
    KV,
    SETTINGS,
    AppLinksDomainStore,
    AppLinksSelectionStore,
    AppLinksStore,
    AppOpsStore,
    DeviceIdleStore,
    LocaleStore,
    PermissionsStore,
    RoleStore,
    StandbyStore,
    _AppStore,
    _package_key,
    _role_holder,
    _split_domain_key,
    _split_package_key,
    quote,
    render,
)
from .profile_types import Entry, Profile, ProfileError, SnapshotEntry, State, Store, _q, key

__all__ = [
    "DEVICE_CONFIG",
    "KV",
    "SETTINGS",
    "AppLinksDomainStore",
    "AppLinksSelectionStore",
    "AppLinksStore",
    "AppOpsStore",
    "DeviceIdleStore",
    "Entry",
    "LocaleStore",
    "PermissionsStore",
    "Profile",
    "ProfileError",
    "RoleStore",
    "SnapshotEntry",
    "StandbyStore",
    "State",
    "Store",
    "equivalent",
    "key",
    "neutral",
    "packages",
    "parse",
    "quote",
    "read_all",
    "read_many",
    "render",
    "reset_ok",
    "satisfied",
    "section_names",
    "section_store",
    "store_for",
]

# Namespaces reach the device's shell, so a wider grammar would be syntax there.
_NAME_RE = re.compile(r"[A-Za-z0-9_.]+")
# Keys may carry the colon, hyphen and wildcard the app-scoped stores split on.
# Each store validates the parts it splits out before they reach a command.
_KEY_RE = re.compile(r"[A-Za-z0-9_.:*-]+")

_STORES: dict[str, Store] = {
    store.section: store
    for store in (
        PermissionsStore(),
        AppOpsStore(),
        RoleStore(),
        DeviceIdleStore(),
        StandbyStore(),
        LocaleStore(),
        AppLinksStore(),
        AppLinksDomainStore(),
        AppLinksSelectionStore(),
    )
}
for _store in (SETTINGS, DEVICE_CONFIG):
    _STORES.update(dict.fromkeys(_store.namespaces, _store))


def section_store(namespace: str) -> Store | None:
    """Never route a typo to DeviceConfig: it would write a row nothing reads."""
    return _STORES.get(namespace)


def store_for(entry: Entry) -> Store:
    store = section_store(entry.namespace)
    if store is None:
        raise ProfileError(f"unknown section [{entry.namespace}]")
    return store


def section_names() -> list[str]:
    return sorted(_STORES)


def read_all(device: Device, entries: Profile) -> dict[str, SnapshotEntry]:
    """Snapshot in profile order, stopping at the first read error."""
    before: dict[str, SnapshotEntry] = {}
    for entry in entries:
        try:
            value, state = store_for(entry).read(device, entry)
        except AdbError as error:
            raise AdbError(f"reading {key(entry)}: {error}") from error
        except ProfileError as error:
            raise ProfileError(f"reading {key(entry)}: {error}") from error
        before[key(entry)] = SnapshotEntry(state=state, value=value)
    return before


def read_many(device: Device, entries: Profile) -> dict[str, tuple[str, State]]:
    """Batch reads without changing the value or state of an individual read."""
    return read_entries(device, entries, store_for)


def neutral(entry: Entry) -> Entry | None:
    """A reset target, if the store writes a value rather than deleting the key."""
    store = _STORES.get(entry.namespace)
    if isinstance(store, _AppStore) and store.reset_value is not None:
        return replace(entry, value=store.reset_value)
    return None


def equivalent(entry: Entry, got: str) -> bool:
    """A domain state can be a token or its numeric code."""
    if entry.namespace != "applinks_domain":
        return got == entry.value
    code = _DOMAIN_CODES.get(got)
    return code is not None and code == _DOMAIN_CODES.get(entry.value)


def satisfied(entry: Entry, value: str, state: State) -> bool:
    """Unset is not evidence that a write stuck. Derived values can still match."""
    if state is State.UNSET:
        return False
    # Resetting an op removes its row, so Android reports the derived mode instead.
    if entry.namespace == "appops" and entry.value == "default" and state is State.IMPLICIT:
        return True
    return equivalent(entry, value)


def reset_ok(entry: Entry, value: str, state: State) -> bool:
    """Only KV deletes a row. Other resets must read back the neutral value."""
    # Android won't remove a system-excidle row.
    if state is State.IMPLICIT and entry.namespace == "deviceidle":
        return True
    if state is State.UNSET:
        return isinstance(_STORES.get(entry.namespace), KV)
    wanted = neutral(entry)
    return wanted is not None and satisfied(wanted, value, state)


def packages(entry: Entry) -> list[str]:
    """Skip uninstalled packages for user 0, but never exempt a malformed key."""
    if entry.namespace == "role":
        holder = _role_holder(entry.value)
        return [holder] if holder else []
    if entry.namespace in ("permissions", "appops"):
        return [_split_package_key(entry.key).package]
    if entry.namespace in ("applinks_domain", "applinks_selection"):
        return [_split_domain_key(entry.key).package]
    if entry.namespace in ("deviceidle", "standby", "locale", "applinks"):
        return [_package_key(entry.key)]
    return []


def parse(text: str) -> Profile:
    """Read `[section]` blocks of `key = "value" # reason` so changes stay explainable."""
    profile: Profile = []
    namespace = ""
    seen: set[str] = set()
    for line, raw in enumerate(text.split("\n"), start=1):
        raw = raw.strip()
        if raw == "" or raw.startswith("#"):
            continue
        if raw.startswith("[") and raw.endswith("]"):
            namespace = raw[1:-1]
            if not _NAME_RE.fullmatch(namespace):
                raise ProfileError(f"line {line}: invalid namespace {_q(namespace)}")
            if section_store(namespace) is None:
                known = ", ".join(section_names())
                raise ProfileError(
                    f"line {line}: unknown section [{namespace}]; known sections: {known}"
                )
            continue
        if namespace == "":
            raise ProfileError(f"line {line}: entry before any [namespace]")
        entry_key, separator, rest = raw.partition("=")
        entry_key = entry_key.strip()
        if not separator or not _KEY_RE.fullmatch(entry_key):
            raise ProfileError(f'line {line}: expected key = "value"')
        try:
            value, reason = _split_value_and_reason(rest)
        except ProfileError as error:
            raise ProfileError(f"line {line}: {error}") from error
        if reason == "":
            raise ProfileError(f"line {line}: {entry_key} has no trailing # reason")
        entry = Entry(namespace, entry_key, value, reason)
        name = key(entry)
        if name in seen:
            raise ProfileError(f"line {line}: duplicate {name}")
        seen.add(name)
        profile.append(entry)
    if not profile:
        raise ProfileError("profile is empty")
    return profile


def _split_value_and_reason(rest: str) -> tuple[str, str]:
    rest = rest.strip()
    if not rest.startswith('"'):
        raise ProfileError('value must be quoted, e.g. "90"')
    value, closed, tail = rest[1:].partition('"')
    if not closed:
        raise ProfileError("unterminated value")
    tail = tail.strip()
    if tail and not tail.startswith("#"):
        raise ProfileError("unexpected text after the value")
    note = tail[1:].strip()
    if note.lower().startswith(("why:", "why ")):
        note = note[4:].strip()
    return value, note
