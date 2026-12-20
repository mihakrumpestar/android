"""Validate both DSL recipes and individual probe steps before device access."""

import re

from .model import APP_FILE, Recipe, RecipeError, Step
from .split import SplitError, parse_selection
from .tree import Selector

_ARTIFACT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_KEY_RE = re.compile(r"^[A-Za-z0-9_]+$")
# Package IDs also become undo paths. Require at least two nonempty identifiers.
_PACKAGE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$")
_DEVICE_NEWEST_RE = re.compile(r"^/sdcard/[A-Za-z0-9._/*?\[\]-]+$")


def text(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise RecipeError(f"{where}: a string")
    return value


def whole(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RecipeError(f"{where}: a whole number")
    return value


def number(value: object, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RecipeError(f"{where}: a number")
    return float(value)


def flag(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        raise RecipeError(f"{where}: true or false")
    return value


def validate_selector(selector: Selector) -> None:
    if selector.empty:
        raise RecipeError("selector names no field")
    if selector.index < 0:
        raise RecipeError("selector index is negative")


def valid_package(name: str) -> bool:
    """Whether a package id is safe to use as an id and as a path component."""
    return bool(_PACKAGE_RE.fullmatch(name))


def _validate_field(name: str, value: str) -> None:
    if not value or any(char in value for char in " \t/"):
        raise RecipeError(f'invalid {name} field "{value}"')


def _valid_name(value: str) -> bool:
    return bool(_ARTIFACT_RE.match(value)) and value not in (".", "..")


def validate(recipe: Recipe) -> None:
    """Check paths before expansion, then validate the steps as they will run."""
    if not valid_package(recipe.package):
        raise RecipeError(f'invalid package "{recipe.package}"')
    if recipe.artifact and not _valid_name(recipe.artifact):
        raise RecipeError(
            f'invalid artifact "{recipe.artifact}": use only letters, digits, dot, dash, underscore'
        )
    for name in ("volatile", "omit", "redact", "sort"):
        for value in getattr(recipe, name):
            _validate_field(name, value)
    if recipe.is_private and not recipe.artifact.endswith(".json"):
        # A binary export would publish private fields along with the rest.
        raise RecipeError("private fields need a JSON artifact")
    if recipe.private_file and recipe.private:
        raise RecipeError('"private" is either a list or a file name, not both')
    validate_private_paths(recipe)
    if not recipe.backup and not recipe.setup and not recipe.restore:
        raise RecipeError("backup is empty")
    expanded = recipe.expand()
    _validate_flow("backup", expanded.backup)
    _validate_flow("setup", expanded.setup)
    _validate_flow("restore", expanded.restore)

    pulls = {step.target for step in expanded.backup if step.kind == "pull"}
    if not recipe.restore:
        # Without restore, allow only setup and captures.
        if recipe.artifact:
            raise RecipeError("artifact is set but there is no restore flow")
        if pulls:
            raise RecipeError("restore is empty but backup exports an artifact")
        if recipe.backup and not any(step.kind == "capture" for step in expanded.backup):
            raise RecipeError("backup neither exports nor captures anything")
        return
    if not recipe.artifact:
        raise RecipeError("restore is set but artifact is empty")
    if not any(step.kind == "push" and step.source == recipe.artifact for step in expanded.restore):
        raise RecipeError(f'restore never pushes the artifact "{recipe.artifact}"')
    # Import-only apps push a stored file without pulling one.
    if recipe.backup and recipe.artifact not in pulls:
        raise RecipeError(f'backup never pulls the artifact "{recipe.artifact}"')


def validate_private_paths(recipe: Recipe) -> None:
    """Validate inline selectors or a list loaded after recipe parsing."""
    if len(set(recipe.private)) != len(recipe.private):
        raise RecipeError("a private selector is listed twice")
    for value in recipe.private:
        _validate_field("private", value)
        try:
            parse_selection(value)
        except SplitError as error:
            raise RecipeError(str(error)) from error
        if value in recipe.redact:
            raise RecipeError(
                f'"{value}" is both redacted and private: a value is thrown away or kept, not both'
            )


def _validate_flow(flow: str, steps: list[Step] | tuple[Step, ...]) -> None:
    for position, step in enumerate(steps, 1):
        if flow == "if_absent" and step.kind in ("pull", "push", "capture", "if_absent"):
            raise RecipeError(f"if_absent may not contain {step.kind}")
        try:
            validate_step(step)
            if flow == "backup" and step.kind == "push":
                raise RecipeError("push belongs in restore, not backup")
            if flow == "restore" and step.kind == "pull":
                raise RecipeError("pull belongs in backup, not restore")
        except RecipeError as error:
            raise RecipeError(f"{flow} step {position}: {error}") from error


def validate_step(step: Step) -> None:
    kind = step.kind
    if step.optional and kind != "tap":
        raise RecipeError("optional is only valid on tap")
    if step.thumb and step.checked is None:
        raise RecipeError(f"{kind}: thumb requires checked")
    if kind in ("tap", "clear", "wait", "assert", "ensure", "if_absent") and step.selector is None:
        raise RecipeError(f"{kind} needs selector")
    if kind == "launch":
        if not step.component:
            raise RecipeError("launch needs component")
        if "/" not in step.component:
            raise RecipeError(f'component "{step.component}" is not package/activity')
    elif kind == "tap":
        if step.duration < 0:
            raise RecipeError("tap duration is negative")
    elif kind == "type":
        if not step.text:
            raise RecipeError("type needs text")
    elif kind in ("assert", "ensure"):
        if step.checked is None:
            raise RecipeError(f"{kind} needs checked")
    elif kind == "wait":
        if step.checked is not None and step.absent:
            raise RecipeError("wait is either absent or checked, not both")
        if step.timeout <= 0:
            raise RecipeError("wait timeout must be positive")
    elif kind == "key":
        if not _KEY_RE.match(step.code):
            raise RecipeError(f'invalid key code "{step.code}"')
    elif kind == "shell":
        if not step.command:
            raise RecipeError("shell needs command")
        if not step.command.strip():
            raise RecipeError("shell command is empty")
        if "\n" in step.command:
            raise RecipeError("shell command spans lines")
    elif kind == "scroll":
        if step.direction not in ("up", "down"):
            raise RecipeError(f'scroll direction "{step.direction}" is not up or down')
        if step.times < 1:
            raise RecipeError("scroll times must be at least 1")
    elif kind == "sleep":
        if step.seconds <= 0:
            raise RecipeError("sleep seconds must be positive")
    elif kind in ("pull", "push"):
        if not step.source or not step.target:
            raise RecipeError(f"{kind} needs from and to")
        if step.newest and kind != "pull":
            raise RecipeError("newest is only valid on pull")
        local = step.source if kind == "push" else step.target
        label = f'{kind} local path "{local}"'
        if local.startswith("/"):
            raise RecipeError(f"{label} must be relative to the export directory")
        parts = local.split("/")
        if ".." in parts:
            raise RecipeError(f"{label} leaves the export directory")
        if parts[-1] == APP_FILE:
            raise RecipeError(f"{label} would overwrite the app file")
        if step.newest and (not _DEVICE_NEWEST_RE.match(step.source) or ".." in step.source):
            raise RecipeError(f'newest needs a plain glob under /sdcard, got "{step.source}"')
    elif kind == "capture":
        if not _valid_name(step.name):
            raise RecipeError(f'invalid capture name "{step.name}"')
    elif kind == "if_absent":
        if not step.steps:
            raise RecipeError("if_absent needs at least one step")
        _validate_flow(kind, step.steps)
    elif kind != "clear":
        raise RecipeError(f'unknown step "{kind}"')
    if step.selector is not None:
        validate_selector(step.selector)
