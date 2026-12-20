"""Build app.py declarations with the same argument checks as JSON probes."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .recipe import _ARGUMENTS, _ATTRIBUTES, RecipeError, Selector, Step, selector_from, steps
from .recipe import build_recipe as recipe
from .spec import App, build
from .validation import validate_selector

__all__ = [
    "app",
    "assert_checked",
    "capture",
    "clear",
    "ensure",
    "if_absent",
    "key",
    "launch",
    "pull",
    "push",
    "recipe",
    "scroll",
    "shell",
    "sleep",
    "tap",
    "type_text",
    "wait",
]
_PROBE_NAMES = {attribute: key for key, attribute in _ATTRIBUTES.items()}


def _step(kind: str, **fields: Any) -> Step:
    for key, value in fields.items():
        if key == "selector":
            where = "scroll: until" if kind == "scroll" else kind
            selector: Selector | None = None
            if value:
                selector = selector_from(value, where, python=True)
                validate_selector(selector)
            fields[key] = selector
        elif key == "steps":
            fields[key] = tuple(steps(value, kind))
        elif key == "checked" and value is None and kind in ("wait", "if_absent"):
            continue
        else:
            name = _PROBE_NAMES.get(key, key)
            fields[key] = _ARGUMENTS[kind][name](value, f"{kind}: {name}")
    return Step(kind, **fields)


def tap(*, duration: int = 0, optional: bool = False, **selector: Any) -> Step:
    return _step("tap", selector=selector, duration=duration, optional=optional)


def wait(
    *,
    timeout: float = 10.0,
    checked: bool | None = None,
    absent: bool = False,
    thumb: bool = False,
    **selector: Any,
) -> Step:
    return _step(
        "wait", selector=selector, timeout=timeout, checked=checked, absent=absent, thumb=thumb
    )


def type_text(text: str, **selector: Any) -> Step:
    return _step("type", text=text, selector=selector)


def clear(**selector: Any) -> Step:
    return _step("clear", selector=selector)


def assert_checked(checked: bool, **selector: Any) -> Step:
    return _step("assert", checked=checked, selector=selector)


def ensure(checked: bool, *, thumb: bool = False, **selector: Any) -> Step:
    return _step("ensure", checked=checked, thumb=thumb, selector=selector)


def launch(component: str, *, clear: bool = False) -> Step:
    return _step("launch", component=component, clear=clear)


def key(code: str) -> Step:
    return _step("key", code=code)


def scroll(direction: str = "down", *, times: int = 1, until: Any = None) -> Step:
    if until is not None and not isinstance(until, dict):
        raise RecipeError("scroll: until is an object of selector keys")
    return _step("scroll", selector=until, direction=direction, times=times)


def shell(command: str) -> Step:
    return _step("shell", command=command)


def sleep(seconds: float) -> Step:
    return _step("sleep", seconds=seconds)


def pull(source: str, target: str, *, newest: bool = False) -> Step:
    return _step("pull", source=source, target=target, newest=newest)


def push(source: str, target: str) -> Step:
    return _step("push", source=source, target=target)


def capture(name: str) -> Step:
    return _step("capture", name=name)


def if_absent(
    *, steps: Iterable[Any], checked: bool | None = None, thumb: bool = False, **selector: Any
) -> Step:
    return _step("if_absent", selector=selector, checked=checked, steps=steps, thumb=thumb)


def app(**facts: Any) -> App:
    """Validate install facts, device state and screen steps before device access."""
    return build(**facts)
