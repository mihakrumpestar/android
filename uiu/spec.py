"""Load APP from <app>/app.py: install policy, device state and optional recipe."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .recipe import APP_FILE, Recipe, RecipeError, build_recipe, valid_package

_POLICY_NAME_RE = re.compile(r"[A-Za-z0-9_.*]+")
_MODE_RE = re.compile(r"[a-z]+")
_ROLE_RE = re.compile(r"android\.app\.role\.[A-Z_]+")
_FOLDER_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
_INSTALL_KEYS = ("assets", "checksum", "hint", "release", "start")


@dataclass(frozen=True)
class App:
    name: str
    package: str
    install: dict[str, Any] | None = None
    # Permission or app op name -> (device value, why it is wanted).
    permissions: dict[str, tuple[str, str]] = field(default_factory=dict)
    appops: dict[str, tuple[str, str]] = field(default_factory=dict)
    roles: dict[str, str] = field(default_factory=dict)
    doze: tuple[str, str] | None = None
    recipe: Recipe | None = None
    dir: Path | None = None

    @property
    def path(self) -> Path:
        return (self.dir / APP_FILE) if self.dir is not None else Path(APP_FILE)

    def rows(self) -> list[tuple[str, str, str, str]]:
        """Return profile rows in (namespace, key, value, reason) order."""
        rows: list[tuple[str, str, str, str]] = []
        for namespace, entries in (("permissions", self.permissions), ("appops", self.appops)):
            for name, (value, reason) in entries.items():
                rows.append((namespace, f"{self.package}:{name}", value, reason))
        rows.extend(("role", role, self.package, reason) for role, reason in self.roles.items())
        if self.doze is not None:
            rows.append(("deviceidle", self.package, *self.doze))
        return rows


def _reason(reason: Any, where: str) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise RecipeError(f"{where} needs a reason")
    return reason.strip()


def _pair(pair: Any, where: str, *allowed: str) -> tuple[str, str]:
    if not isinstance(pair, tuple) or len(pair) != 2:
        raise RecipeError(f'{where} is (value, reason), e.g. ("granted", "why")')
    value, reason = pair
    if not isinstance(value, str) or not _MODE_RE.fullmatch(value):
        raise RecipeError(f"{where} has invalid value {value!r}")
    if allowed and value not in allowed:
        raise RecipeError(f"{where} is one of {', '.join(allowed)}, got {value!r}")
    return value, _reason(reason, where)


def _map(raw: Any, where: str, *allowed: str) -> dict[str, tuple[str, str]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise RecipeError(f"{where} is an object of name: (value, reason)")
    found: dict[str, tuple[str, str]] = {}
    for name, pair in raw.items():
        if not isinstance(name, str) or not _POLICY_NAME_RE.fullmatch(name):
            raise RecipeError(f"{where}: invalid name {name!r}; letters, digits, dot, asterisk")
        found[name] = _pair(pair, f"{where}: {name}", *allowed)
    return found


def _roles(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise RecipeError("roles is an object of role: reason")
    found: dict[str, str] = {}
    for role, reason in raw.items():
        if not isinstance(role, str) or not _ROLE_RE.fullmatch(role):
            raise RecipeError(f"roles: {role!r} is not an android.app.role name")
        found[role] = _reason(reason, f"roles: {role}")
    return found


def _install(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise RecipeError("install is an object: release, checksum, assets, optional hint, start")
    for key in raw:
        if key not in _INSTALL_KEYS:
            raise RecipeError(f'install: unknown field "{key}"')
    return dict(raw)


def build(
    *,
    package: Any,
    install: Any = None,
    permissions: Any = None,
    appops: Any = None,
    roles: Any = None,
    doze: Any = None,
    artifact: Any = "",
    backup: Any = (),
    restore: Any = (),
    setup: Any = (),
    volatile: Any = (),
    omit: Any = (),
    redact: Any = (),
    private: Any = (),
    sort: Any = (),
) -> App:
    """Use one package ID for both policy and screen steps."""
    if not isinstance(package, str) or not valid_package(package):
        raise RecipeError(f"package: {package!r} is not an Android package id")
    return App(
        name="",
        package=package,
        install=_install(install),
        permissions=_map(permissions, "permissions", "granted", "revoked"),
        appops=_map(appops, "appops"),
        roles=_roles(roles),
        doze=None if doze is None else _pair(doze, "doze: doze", "allow", "ignore"),
        recipe=build_recipe(
            package=package,
            artifact=artifact,
            backup=backup,
            restore=restore,
            setup=setup,
            volatile=volatile,
            omit=omit,
            redact=redact,
            private=private,
            sort=sort,
        )
        if backup or restore or setup or artifact
        else None,
    )


def parse(path: Path) -> App:
    """Execute trusted local policy, not downloaded plugins."""
    if path.name != APP_FILE:
        raise RecipeError(f"{path}: an app file must be named {APP_FILE}")
    try:
        body = path.read_bytes().decode()
    except UnicodeDecodeError as error:
        raise RecipeError(f"{path}: not UTF-8: {error}") from error
    except OSError as error:
        raise RecipeError(f"reading {path}: {error.strerror or error}") from error
    return parse_source(path, body)


def parse_source(path: Path, body: str) -> App:
    """Validate an on-disk declaration or a proposed edit before replacing it."""
    name = path.parent.name
    namespace: dict[str, Any] = {"__file__": str(path), "__name__": f"uiu_app_{name}"}
    try:
        exec(compile(body, str(path), "exec"), namespace)  # noqa: S102
    except RecipeError as error:
        raise RecipeError(f"{path}: {error}") from error
    except Exception as error:
        raise RecipeError(f"{path}: {type(error).__name__}: {error}") from error
    found = namespace.get("APP")
    if not isinstance(found, App):
        raise RecipeError(f"{path}: set APP = app(...) at module level")
    if not _FOLDER_RE.fullmatch(name):
        raise RecipeError(
            f'{path}: folder "{name}" is not a normalized app name; use lowercase letters,'
            " digits, dot, dash or underscore"
        )
    return replace(found, name=name, dir=path.parent)
