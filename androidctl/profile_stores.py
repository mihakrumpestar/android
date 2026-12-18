"""Validated Android store commands and their single-entry reads and mutations."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass

from . import profile_parsers as parsers
from .adb import Device
from .profile_types import Entry, ProfileError, State, _q

_OP_RE = re.compile(r"[A-Z0-9_]+")
_ROLE_RE = re.compile(r"android\.app\.role\.[A-Z_]+")
_DOMAIN_RE = re.compile(r"(\*\.)?[a-z0-9]([a-z0-9.-]*[a-z0-9])?")
_LOCALE_RE = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]+)*")
_MODE_RE = re.compile(r"[a-z]+")
_PACKAGE_RE = re.compile(r"[A-Za-z0-9_.]+")
_GET_LINKS = ("pm", "get-app-links", "--user", "0")
_Query = tuple[str, Callable[[str], tuple[str, State]]]

# Values that need shell quoting. The device's sh parses the joined command.
_SHELL_SPECIALS = frozenset(" \t\n\"'$`\\|&;<>()*?[]{}~!#")


class _Readable(ABC):
    """Pair each command with its parser so bulk reads can share the same dump."""

    @abstractmethod
    def _query(self, entry: Entry) -> _Query: ...

    def read(self, device: Device, entry: Entry) -> tuple[str, State]:
        command, parse = self._query(entry)
        return parse(device.read(command))


class KV(_Readable):
    """A device key/value store reached by one command prefix."""

    def __init__(self, prefix: tuple[str, ...], namespaces: tuple[str, ...] = ()):
        self.prefix = prefix
        self.namespaces = namespaces

    def command(self, *parts: str) -> str:
        """One store invocation with every argument quoted."""
        return render(self.prefix, *parts)

    def _query(self, entry: Entry) -> _Query:
        return self.command("get", entry.namespace, entry.key), parsers._kv_value

    def write(self, device: Device, entry: Entry) -> tuple[bool, str]:
        return _mutate(device, self.command("put", entry.namespace, entry.key, entry.value))

    def reset(self, device: Device, entry: Entry) -> tuple[bool, str]:
        return _mutate(device, self.command("delete", entry.namespace, entry.key))


# The Settings provider and the separate device configuration store.
SETTINGS = KV(("settings",), ("system", "secure", "global"))
DEVICE_CONFIG = KV(("cmd", "device_config"), ("telephony",))


def render(prefix: tuple[str, ...], *parts: str) -> str:
    """Join a command prefix and its arguments, quoting every argument."""
    return " ".join([*prefix, *(quote(part) for part in parts)])


def quote(value: str) -> str:
    """Even an empty value needs quotes or `settings put` arrives one argument short."""
    if value and _SHELL_SPECIALS.isdisjoint(value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"


def _mutate(device: Device, command: str) -> tuple[bool, str]:
    """Run one mutation and return the device's own message, if any."""
    result = device.shell(command)
    return result.ok, result.out.strip() or result.err.strip()


@dataclass(frozen=True)
class _PackageKey:
    package: str
    name: str


def _split_package_key(key_value: str) -> _PackageKey:
    package, _, name = key_value.partition(":")
    if not package or not name:
        raise ProfileError(f"key {_q(key_value)} must be <package>:<name>")
    return _PackageKey(_package_key(package), name)


def _named_key(key_value: str, kind: str, pattern: re.Pattern[str]) -> _PackageKey:
    parts = _split_package_key(key_value)
    if not pattern.fullmatch(parts.name):
        raise ProfileError(f"invalid {kind} {_q(parts.name)}")
    return parts


def permission_key(key_value: str) -> _PackageKey:
    return _named_key(key_value, "permission", _PACKAGE_RE)


def app_op_key(key_value: str) -> _PackageKey:
    return _named_key(key_value, "app op", _OP_RE)


def role_key(key_value: str) -> str:
    if not _ROLE_RE.fullmatch(key_value):
        raise ProfileError(f"invalid role {_q(key_value)}")
    return key_value


def _split_domain_key(key_value: str) -> _PackageKey:
    return _named_key(key_value, "domain", _DOMAIN_RE)


def _package_key(key_value: str) -> str:
    if not _PACKAGE_RE.fullmatch(key_value):
        raise ProfileError(f"not a package name: {_q(key_value)}")
    return key_value


def _role_holder(value: str) -> str:
    value = value.strip()
    if "," in value:
        raise ProfileError(
            f"role value {_q(value)} names more than one package; "
            "a role holds one holder and the platform evicts the previous one"
        )
    return _package_key(value) if value else ""


def _choice(kind: str, value: str, options: dict[str, str]) -> str:
    if value not in options:
        raise ProfileError(f"{kind} value must be {' or '.join(options)}, got {_q(value)}")
    return options[value]


class _AppStore(_Readable):
    """A reset writes the same neutral value that readback expects."""

    section: str
    reset_value: str | None = None
    reset_error: str

    @abstractmethod
    def write_command(self, entry: Entry) -> str: ...

    def reset_command(self, key_value: str) -> str:
        if self.reset_value is None:
            raise ProfileError(self.reset_error)
        return self.write_command(Entry(self.section, key_value, self.reset_value))

    def write(self, device: Device, entry: Entry) -> tuple[bool, str]:
        return self._apply(device, entry, reset=False)

    def reset(self, device: Device, entry: Entry) -> tuple[bool, str]:
        return self._apply(device, entry, reset=True)

    def _apply(self, device: Device, entry: Entry, *, reset: bool) -> tuple[bool, str]:
        try:
            command = self.reset_command(entry.key) if reset else self.write_command(entry)
        except ProfileError as error:
            return False, str(error)
        return _mutate(device, command)


class PermissionsStore(_AppStore):
    section = "permissions"
    reset_value = "revoked"

    def _query(self, entry: Entry) -> _Query:
        parts = permission_key(entry.key)
        command = render(("dumpsys", "package"), parts.package)
        return command, lambda out: parsers._parse_permission(out, parts.name)

    def write_command(self, entry: Entry) -> str:
        parts = permission_key(entry.key)
        action = _choice("permission", entry.value, {"granted": "grant", "revoked": "revoke"})
        return render(("pm", action), parts.package, parts.name)


class AppOpsStore(_AppStore):
    section = "appops"
    reset_value = "default"

    def _query(self, entry: Entry, *, table: bool = False) -> _Query:
        parts = app_op_key(entry.key)
        args = (parts.package,) if table else (parts.package, parts.name)
        command = render(("cmd", "appops", "get"), *args)
        return command, lambda out: parsers._parse_app_op(out, parts.name)

    def write_command(self, entry: Entry) -> str:
        parts = app_op_key(entry.key)
        if not _MODE_RE.fullmatch(entry.value):
            raise ProfileError(f"invalid app ops mode {_q(entry.value)}")
        return render(("cmd", "appops", "set"), parts.package, parts.name, entry.value)


class RoleStore(_AppStore):
    section = "role"
    reset_value = ""

    def _query(self, entry: Entry) -> _Query:
        command = render(("cmd", "role", "get-role-holders"), role_key(entry.key))
        return command, lambda out: (parsers._parse_role(out), State.EXPLICIT)

    def write_command(self, entry: Entry) -> str:
        role_key(entry.key)
        holder = _role_holder(entry.value)
        if holder == "":
            return render(("cmd", "role", "clear-role-holders"), entry.key)
        return render(("cmd", "role", "add-role-holder"), entry.key, holder)


class DeviceIdleStore(_AppStore):
    section = "deviceidle"
    reset_value = "ignore"

    def _query(self, entry: Entry) -> _Query:
        package = _package_key(entry.key)
        return "cmd deviceidle whitelist", lambda out: parsers._parse_device_idle(out, package)

    def write_command(self, entry: Entry) -> str:
        _package_key(entry.key)
        sign = _choice(self.section, entry.value, {"allow": "+", "ignore": "-"})
        return render(("cmd", "deviceidle", "whitelist"), sign + entry.key)


class StandbyStore(_AppStore):
    section = "standby"
    reset_error = "a standby bucket cannot be unset"

    def _query(self, entry: Entry) -> _Query:
        package = _package_key(entry.key)
        return render(("am", "get-standby-bucket"), package), parsers._parse_standby

    def write_command(self, entry: Entry) -> str:
        package = _package_key(entry.key)
        if entry.value == "exempted":
            raise ProfileError(
                "standby bucket exempted is the platform's floor for a "
                "doze-whitelisted app; use active, working_set, frequent, rare, "
                "restricted or never"
            )
        for _, name, _ in parsers._STANDBY_BUCKETS:
            if name == entry.value:
                return render(("am", "set-standby-bucket"), package, name)
        raise ProfileError(f"invalid standby bucket {_q(entry.value)}")


class LocaleStore(_AppStore):
    """An empty override returns the app to the system language."""

    section = "locale"
    reset_value = ""

    def _query(self, entry: Entry) -> _Query:
        package = _package_key(entry.key)
        command = render(("cmd", "locale", "get-app-locales"), package)
        return command, lambda out: (parsers._parse_locales(out), State.EXPLICIT)

    def write_command(self, entry: Entry) -> str:
        _package_key(entry.key)
        if entry.value != "":
            for locale in entry.value.split(","):
                if not _LOCALE_RE.fullmatch(locale):
                    raise ProfileError(f"invalid locale {_q(locale)}")
        return render(("cmd", "locale", "set-app-locales"), entry.key, "--locales", entry.value)


class AppLinksStore(_AppStore):
    """An app that declares no web link has no line to compare and reads Unset."""

    section = "applinks"
    reset_error = "link handling has no unset state"

    def _query(self, entry: Entry) -> _Query:
        return render(_GET_LINKS, _package_key(entry.key)), parsers._parse_app_links

    def write_command(self, entry: Entry) -> str:
        _package_key(entry.key)
        allowed = _choice(self.section, entry.value, {"allowed": "true", "disallowed": "false"})
        prefix = ("pm", "set-app-links-allowed", "--user", "0", "--package")
        return render(prefix, entry.key, allowed)


class AppLinksDomainStore(_AppStore):
    section = "applinks_domain"
    reset_value = "none"

    def _query(self, entry: Entry) -> _Query:
        parts = _split_domain_key(entry.key)
        command = render(_GET_LINKS, parts.package)
        return command, lambda out: parsers._parse_domain_state(out, parts.name)

    def write_command(self, entry: Entry) -> str:
        parts = _split_domain_key(entry.key)
        state = parsers._DOMAIN_CODES.get(entry.value)
        if state is None:
            raise ProfileError(
                f"applinks_domain value {_q(entry.value)} is not writable; "
                "use none (0), verified (1), approved (2) or denied (3)"
            )
        return render(("pm", "set-app-links", "--package"), parts.package, state, parts.name)


class AppLinksSelectionStore(_AppStore):
    """The user's per-domain choice between the app's links and the browser."""

    section = "applinks_selection"
    reset_error = (
        "the platform shows every declared domain as disabled until it is "
        "chosen, so there is no unset state to restore"
    )

    def _query(self, entry: Entry) -> _Query:
        parts = _split_domain_key(entry.key)
        command = render(_GET_LINKS, parts.package)
        return command, lambda out: parsers._parse_selection_state(out, parts.name)

    def write_command(self, entry: Entry) -> str:
        parts = _split_domain_key(entry.key)
        selected = _choice(self.section, entry.value, {"enabled": "true", "disabled": "false"})
        prefix = ("pm", "set-app-links-user-selection", "--user", "0", "--package")
        return render(prefix, parts.package, selected, parts.name)
