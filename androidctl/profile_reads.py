"""Bulk reads shared by profile application and verification."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping

from . import profile_stores as stores
from .adb import Device
from .profile_types import Entry, Profile, State, Store, key

_BULK_MARK = "__androidctl_bulk_mark__"
_LINK_STORES = (stores.AppLinksStore, stores.AppLinksDomainStore, stores.AppLinksSelectionStore)
_Values = dict[str, tuple[str, State]]


def read_entries(device: Device, entries: Profile, store_for: Callable[[Entry], Store]) -> _Values:
    """Group by store, sharing one dump across the three app-link sections."""
    groups: dict[stores._Readable, Profile] = {}
    links: dict[Entry, stores._Readable] = {}
    values: _Values = {}
    for entry in entries:
        store = store_for(entry)
        if isinstance(store, _LINK_STORES):
            links[entry] = store
        elif isinstance(store, stores._Readable):
            groups.setdefault(store, []).append(entry)
        else:
            values[key(entry)] = store.read(device, entry)

    for source, group in groups.items():
        if isinstance(source, (stores.StandbyStore, stores.LocaleStore)):
            for entry in group:
                values[key(entry)] = source.read(device, entry)
        elif isinstance(source, stores.KV):
            # Batch gets: `list` can mistake a continuation for another key=value.
            namespaces: dict[str, Profile] = {}
            for entry in group:
                namespaces.setdefault(entry.namespace, []).append(entry)
            for rows in namespaces.values():
                values.update(_read_batch(device, dict.fromkeys(rows, source)))
        else:
            values.update(_read_batch(device, dict.fromkeys(group, source)))
    values.update(_read_batch(device, links))
    return {key(entry): values[key(entry)] for entry in entries}


def _read_batch(device: Device, group: Mapping[Entry, stores._Readable]) -> _Values:
    queries = {
        entry: store._query(entry, table=True)
        if isinstance(store, stores.AppOpsStore)
        else store._query(entry)
        for entry, store in group.items()
    }
    outputs = _batch(device, (command for command, _ in queries.values()))
    values: _Values = {}
    for entry, (command, parse) in queries.items():
        row = parse(outputs[command])
        # Only a single-op read gives the derived default for a missing row.
        if isinstance(group[entry], stores.AppOpsStore) and row[1] is not State.EXPLICIT:
            row = group[entry].read(device, entry)
        values[key(entry)] = row
    return values


def _batch(device: Device, commands: Iterable[str]) -> dict[str, str]:
    """Chain unique reads so a failed member, not the next echo, sets the exit status."""
    unique = dict.fromkeys(commands)
    if len(unique) > 1:
        command = f" && echo {_BULK_MARK} && ".join(unique)
        parts = device.read(command).split(_BULK_MARK)
        if len(parts) == len(unique):
            return dict(zip(unique, parts, strict=True))
    # A single read needs no delimiter. Also retry ambiguous framing individually.
    return {command: device.read(command) for command in unique}
