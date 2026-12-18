"""Zero private fields and lift selected list entries into an overlay.

Always write even an empty overlay: absence means the private half was lost.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import artifacts


class SplitError(ValueError):
    pass


@dataclass(frozen=True)
class Selection:
    path: tuple[str, ...]
    key: str | None = None
    value: str | None = None

    @property
    def keyed(self) -> bool:
        return self.key is not None

    def __str__(self) -> str:
        joined = ".".join(self.path)
        return f"{joined}[{self.key}={self.value}]" if self.keyed else joined


def parse_selection(field: str) -> Selection:
    """Parse `path.to.value` or `path.to.list[key=value]` into its parts."""
    path, bracket, suffix = field.rpartition("[")
    if not bracket:
        return Selection(tuple(field.split(".")))
    if not suffix.endswith("]"):
        raise SplitError(f"{field!r}: an identity selector ends with ]")
    key, _, value = suffix[:-1].partition("=")
    if not key or not value:
        raise SplitError(f"{field!r}: an identity selector is written list[key=value]")
    return Selection(tuple(path.split(".")), key, value)


def value_at(value: Any, path: tuple[str, ...]) -> tuple[Any, bool]:
    """Distinguish a present JSON null from an absent path."""
    for parent, key in artifacts.fields_at(value, path):
        return parent[key], True
    return None, False


def put_at(value: Any, path: tuple[str, ...], taken: Any) -> None:
    """Create missing objects, never replace a list to restore a single value."""
    if not path or not isinstance(value, dict):
        raise SplitError(f"cannot write {'.'.join(path)}: its parent is not an object")
    if len(path) == 1:
        value[path[0]] = taken
        return
    key = path[0]
    if value.get(key) is None:
        value[key] = {}
    elif not isinstance(value[key], dict):
        raise SplitError(f"cannot write {'.'.join(path)}: it crosses a list")
    put_at(value[key], path[1:], taken)


def crosses_list(value: Any, path: tuple[str, ...]) -> bool:
    for segment in path[:-1]:
        if not isinstance(value, dict):
            break
        value = value.get(segment)
    return isinstance(value, list)


def is_zero(value: Any) -> bool:
    return value is None or (isinstance(value, (str, bool, int, float, list, dict)) and not value)


def identity(item: Any, key: str) -> str:
    found = item.get(key) if isinstance(item, dict) else None
    return found if isinstance(found, str) else ""


@dataclass(frozen=True)
class SplitResult:
    public: bytes
    private: bytes
    # Optional fields may be absent, but report these: a typo could expose data.
    unmatched: tuple[str, ...] = ()
    # Only comparison exports may lack selected identities (e.g. a new phone).
    missing_private: tuple[str, ...] = ()


def _load(body: bytes | str) -> Any:
    try:
        return artifacts.loads(body)
    except ValueError as error:
        raise artifacts.ArtifactError(f"artifact is not JSON: {error}") from error


def split_export(
    body: bytes | str, fields: list[str], *, allow_missing: bool = False
) -> SplitResult:
    value = _load(body)
    overlay: dict[str, Any] = {}
    unmatched: list[str] = []
    missing: list[str] = []
    for field in fields:
        chosen = parse_selection(field)
        if chosen.keyed:
            if not _lift_entry(value, overlay, chosen):
                if not allow_missing:
                    raise SplitError("a private identity selector matches nothing in this export")
                missing.append(field)
            continue
        taken, present = value_at(value, chosen.path)
        if not present:
            unmatched.append(field)
            continue
        if crosses_list(value, chosen.path):
            raise SplitError(
                f"{field}: a private path cannot cross a list;"
                " use list[key=value] to move one element into the overlay"
            )
        if not is_zero(taken):
            put_at(overlay, chosen.path, taken)
        artifacts.zero(value, list(chosen.path))
    return SplitResult(
        artifacts.dumps(value), artifacts.dumps(overlay), tuple(unmatched), tuple(missing)
    )


def _entry_index(items: list[Any], chosen: Selection) -> int | None:
    if chosen.key is None or chosen.value is None:
        raise SplitError(f"{chosen}: an identity selector needs a key and a value")
    match = None
    for index, item in enumerate(items):
        if identity(item, chosen.key) == chosen.value:
            if match is not None:
                raise SplitError("duplicate identity for a private selector")
            match = index
    return match


def _lift_entry(value: Any, overlay: dict[str, Any], chosen: Selection) -> bool:
    if crosses_list(value, chosen.path):
        raise SplitError("a private identity selector crosses a list")
    items, present = value_at(value, chosen.path)
    if not present:
        return False
    if not isinstance(items, list):
        raise SplitError("a private identity selector names a value, not a list")
    index = _entry_index(items, chosen)
    if index is None:
        return False
    existing, _ = value_at(overlay, chosen.path)
    if existing is None:
        existing = []
        put_at(overlay, chosen.path, existing)
    existing.append(items.pop(index))
    return True


def merge_export(public: bytes | str, private: bytes | str, fields: list[str]) -> bytes:
    value = _load(public)
    overlay = _load(private)
    for field in fields:
        chosen = parse_selection(field)
        if chosen.keyed:
            _restore_entry(value, overlay, chosen)
            continue
        taken, present = value_at(overlay, chosen.path)
        if not present:
            # Only zero values may be absent from an intact overlay.
            current, held = value_at(value, chosen.path)
            if held and not is_zero(current):
                raise SplitError(f"{field} needs the private overlay, and it holds no such value")
            continue
        if crosses_list(value, chosen.path):
            raise SplitError(
                f"{field}: the public half has a list where the overlay expects objects"
            )
        put_at(value, chosen.path, taken)
    return artifacts.dumps(value)


def _restore_entry(value: Any, overlay: Any, chosen: Selection) -> None:
    taken, present = value_at(overlay, chosen.path)
    if present and not isinstance(taken, list):
        raise SplitError("the overlay's selected field is not a list")
    index = _entry_index(taken, chosen) if present else None
    if index is None:
        raise SplitError(
            "an identity selector needs the private overlay, and it holds no such entry"
        )

    items, present = value_at(value, chosen.path)
    if not present:
        items = []
        put_at(value, chosen.path, items)
    if not isinstance(items, list) or crosses_list(value, chosen.path):
        raise SplitError("the public half needs a list at the selected path")
    current = _entry_index(items, chosen)
    if current is None:
        items.append(taken[index])
    else:
        items[current] = taken[index]
