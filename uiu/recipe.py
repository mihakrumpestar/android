"""Parse probe actions and load an app's private selector policy."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import Any

from .model import APP_FILE, Recipe, RecipeError, Step, _join
from .tree import Selector
from .validation import (
    flag,
    number,
    text,
    valid_package,
    validate,
    validate_private_paths,
    validate_step,
    whole,
)
from .vault import encrypted
from .vault import read as vault_read

__all__ = [
    "APP_FILE",
    "Recipe",
    "RecipeError",
    "Selector",
    "Step",
    "build_recipe",
    "load_private",
    "parse_private",
    "parse_selector",
    "parse_step",
    "selector_from",
    "steps",
    "valid_package",
    "validate",
    "validate_private_paths",
    "validate_step",
]


def load_private(recipe: Recipe, *, decrypt: bool = True) -> Recipe:
    """Fail closed: a missing or empty selector list would expose private fields."""
    if not recipe.private_file:
        return recipe
    path = _join(recipe.data_dir, recipe.private_file)
    try:
        body = vault_read(recipe, path) if decrypt else path.read_bytes()
    except OSError as error:
        raise RecipeError(f"reading {path}: {error.strerror or error}") from error
    if not decrypt and encrypted(body):
        raise RecipeError(f"{path}: backup requires a plaintext JSON selector list")
    try:
        raw = json.loads(body.decode())
    except UnicodeDecodeError as error:
        raise RecipeError(f"{path}: not UTF-8: {error}") from error
    except ValueError as error:
        raise RecipeError(f"{path}: not JSON: {error}") from error
    if not _string_list(raw):
        raise RecipeError(f"{path}: a list of selectors in the private tree")
    if not raw:
        raise RecipeError(f"{path}: no selectors, so the recipe would publish every field")
    loaded = replace(recipe, private=raw)
    validate_private_paths(loaded)
    return loaded


def _string_list(raw: Any) -> bool:
    return isinstance(raw, list) and all(isinstance(item, str) for item in raw)


def parse_private(raw: Any) -> tuple[list[str], str]:
    """Split `private` into an inline list and a file name, or reject it."""
    if raw is None:
        return [], ""
    if _string_list(raw):
        return list(raw), ""
    if not isinstance(raw, str):
        raise RecipeError('"private" is a list of selectors, or the name of a file holding one')
    if not raw or any(part in raw for part in ("/", " ", "\t", "..")):
        raise RecipeError(f'invalid private file "{raw}": a bare name inside the export directory')
    if not raw.endswith(".json"):
        raise RecipeError(f'invalid private file "{raw}": a JSON file')
    return [], raw


def steps(values: Iterable[Step], where: str) -> list[Step]:
    result = list(values)
    for position, step in enumerate(result, 1):
        if not isinstance(step, Step):
            raise RecipeError(f"{where} step {position}: a DSL step, not {type(step).__name__}")
    return result


def build_recipe(
    *,
    package: str,
    backup: Iterable[Step],
    artifact: str = "",
    restore: Iterable[Step] = (),
    setup: Iterable[Step] = (),
    volatile: Iterable[str] = (),
    omit: Iterable[str] = (),
    redact: Iterable[str] = (),
    private: Iterable[str] | str = (),
    sort: Iterable[str] = (),
) -> Recipe:
    """Build both standalone recipes and walks declared as part of an app."""
    fields, private_file = parse_private(private or None)
    built = Recipe(
        package=text(package, "package"),
        artifact=text(artifact, "artifact"),
        backup=steps(backup, "backup"),
        restore=steps(restore, "restore"),
        setup=steps(setup, "setup"),
        private=fields,
        private_file=private_file,
        volatile=[text(item, "volatile") for item in volatile],
        omit=[text(item, "omit") for item in omit],
        redact=[text(item, "redact") for item in redact],
        sort=[text(item, "sort") for item in sort],
    )
    validate(built)
    return built


def parse_step(body: Any) -> Step:
    if not isinstance(body, dict):
        raise RecipeError("not an object")
    kind = ""
    for key in sorted(body):
        if key not in _ARGUMENTS:
            raise RecipeError(f'unknown key "{key}"')
        if kind:
            raise RecipeError(f'two actions: "{kind}" and "{key}"')
        kind = key
    if not kind:
        raise RecipeError("no action key")

    args = {} if body[kind] is None else body[kind]
    if not isinstance(args, dict):
        raise RecipeError(f"{kind}: argument block is an object")
    checks = _ARGUMENTS[kind]
    values: dict[str, Any] = {}
    for key in sorted(args):
        if key not in _KNOWN_KEYS:
            raise RecipeError(f'{kind}: unknown key "{key}"')
        if key not in checks:
            raise RecipeError(f'{kind}: key "{key}" is not an argument of {kind}')
        if key != "checked" or args[key] is not None:
            values[_ATTRIBUTES.get(key, key)] = checks[key](args[key], f"{kind}: {key}")
    if kind == "wait" and not values.get("timeout"):
        values["timeout"] = 10.0
    if kind == "scroll" and not values.get("times"):
        values["times"] = 1
    return Step(kind, **values)


def _children(value: Any, where: str) -> tuple[Step, ...]:
    if not isinstance(value, list):
        raise RecipeError(f"{where}: a list of steps")
    children: list[Step] = []
    for position, child in enumerate(value, 1):
        try:
            children.append(parse_step(child))
        except RecipeError as error:
            raise RecipeError(f"{where} {position}: {error}") from error
    return tuple(children)


def _selector(value: Any, where: str) -> Selector:
    if not isinstance(value, dict):
        raise RecipeError(f"{where}: a selector object")
    return selector_from(value, where)


# The DSL shares the scalar checks, but accepts Python selectors and built steps.
_ARGUMENTS: dict[str, dict[str, Callable[[Any, str], Any]]] = {
    "assert": {"checked": flag, "selector": _selector},
    "capture": {"name": text},
    "clear": {"selector": _selector},
    "ensure": {"checked": flag, "selector": _selector, "thumb": flag},
    "if_absent": {"checked": flag, "selector": _selector, "steps": _children, "thumb": flag},
    "key": {"code": text},
    "launch": {"clear": flag, "component": text},
    "pull": {"from": text, "newest": flag, "to": text},
    "push": {"from": text, "to": text},
    "scroll": {"direction": text, "selector": _selector, "times": whole},
    "shell": {"command": text},
    "sleep": {"seconds": number},
    "tap": {"duration": whole, "optional": flag, "selector": _selector},
    "type": {"selector": _selector, "text": text},
    "wait": {
        "absent": flag,
        "checked": flag,
        "selector": _selector,
        "timeout": number,
        "thumb": flag,
    },
}
_KNOWN_KEYS = {key for checks in _ARGUMENTS.values() for key in checks}
_ATTRIBUTES = {"from": "source", "to": "target"}
_SELECTOR_KEYS = {"text": "text", "id": "resource_id", "desc": "desc", "index": "index"}
_PROBE_KEYS = {**_SELECTOR_KEYS, "textContains": "text_contains", "class": "class_name"}
_DSL_KEYS = {**_SELECTOR_KEYS, "text_contains": "text_contains", "class_name": "class_name"}


def selector_from(raw: dict[str, Any], where: str, *, python: bool = False) -> Selector:
    keys = _DSL_KEYS if python else _PROBE_KEYS
    values: dict[str, Any] = {}
    for key in sorted(raw):
        if key not in keys:
            raise RecipeError(f'{where}: unknown selector key "{key}"')
        check = whole if key == "index" else text
        values[keys[key]] = check(raw[key], f"{where}: {key}")
    return Selector(**values)


def parse_selector(raw: dict[str, Any]) -> Selector:
    """A selector written on a command line, as `probe --tap` takes it."""
    return selector_from(raw, "selector")
