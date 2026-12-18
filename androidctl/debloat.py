"""Inspect packages and reversibly disable or enable them for the owner (user 0).

Removing an app can delete an APK from /data/app that `cmd package install-existing`
cannot restore.
"""

from __future__ import annotations

import json
import re

from androidctl.adb import AdbError, Device, ShellResult

ENABLED = "enabled"
DISABLED = "disabled"
ABSENT = "absent"

# Partitions hold APKs in these subdirectories. Anything else directly under a
# partition is a package path in its own right, e.g. /apex/<name>@<version>.
APP_SLOTS = frozenset({"app", "priv-app", "overlay"})

# Deliberately narrow: the name is pasted into `adb shell`, so a wider grammar
# would be a shell-injection hole.
_PACKAGE = re.compile(r"[A-Za-z0-9_.]+")

_HEADER = re.compile(r"^  Package \[([A-Za-z0-9_.]+)\] \([0-9a-f]+\):", re.MULTILINE)
_SHARED_USER = re.compile(r"sharedUser=SharedUserSetting\{[0-9a-f]+ ([^/]+)/\d+\}")
_TARGET_SDK = re.compile(r"targetSdk=(\d+)")

_LAUNCHER_QUERY = (
    "cmd package query-activities --components "
    "-a android.intent.action.MAIN -c android.intent.category.HOME"
)


def valid_package(name: str) -> bool:
    return _PACKAGE.fullmatch(name) is not None


def tier(path: str) -> str:
    """The partition that shipped an APK, e.g. "system/priv-app"."""
    if path in ("", "null"):
        return "unknown"
    parts = [part for part in path.split("/") if part]
    if not parts:
        return "unknown"
    if len(parts) > 1 and parts[1] in APP_SLOTS:
        return f"{parts[0]}/{parts[1]}"
    return parts[0]


def parse_tiers(out: str) -> dict[str, str]:
    """Split `package:<path>=<name>` at the last `=` because /data/app paths contain `==`."""
    found: dict[str, str] = {}
    for line in out.split("\n"):
        body = line.strip()
        if not body.startswith("package:"):
            continue
        path, separator, name = body.removeprefix("package:").rpartition("=")
        if separator and valid_package(name):
            found[name] = tier(path)
    return found


def states(device: Device) -> dict[str, str]:
    found: dict[str, str] = {}
    for flag, state in (("-e", ENABLED), ("-d", DISABLED)):
        out = device.read(f"pm list packages {flag}")
        for line in out.split("\n"):
            if line.startswith("package:"):
                found[line.removeprefix("package:").strip()] = state
    return found


def installed(device: Device) -> set[str]:
    """Exclude work-profile-only apps: they would pass a skip check but fail for user 0."""
    out = device.read("pm list packages --user 0")
    lines = map(str.strip, out.split("\n"))
    return {line.removeprefix("package:") for line in lines if line.startswith("package:")}


def state_of(states: dict[str, str], package: str) -> str:
    """Never preview a change to an absent package."""
    state = states.get(package, "")
    return state if state in (ENABLED, DISABLED) else ABSENT


def tiers(device: Device) -> dict[str, str]:
    return parse_tiers(device.read("pm list packages -f"))


def package_facts(device: Device) -> tuple[dict[str, str], dict[str, int]]:
    """Read shared UIDs and target SDKs together to avoid a second large dump."""
    out = device.read("dumpsys package")
    matches = list(_HEADER.finditer(out))
    uids: dict[str, str] = {}
    sdks: dict[str, int] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(out)
        body = out[match.end() : end]
        if shared := _SHARED_USER.search(body):
            uids[match.group(1)] = shared.group(1)
        if target := _TARGET_SDK.search(body):
            sdks[match.group(1)] = int(target.group(1))
    return uids, sdks


def _shell(device: Device, command: str, action: str = "") -> ShellResult:
    """Only transport failures raise. Device refusals may carry useful output."""
    result = device.shell(command)
    if result.code == -1:
        raise AdbError(f"{action or command}: {result.err.strip()}")
    return result


def role_holders(device: Device) -> dict[str, str]:
    """Unknown roles and roles without a holder both read as empty."""
    holders: dict[str, str] = {}
    for role in ("HOME", "DIALER", "SMS", "BROWSER", "ASSISTANT", "EMERGENCY", "WALLET"):
        command = f"cmd role get-role-holders android.app.role.{role}"
        result = _shell(device, command, f"reading {role} role")
        holders[role] = result.out.strip().partition("\n")[0].strip() if result.ok else ""
    return holders


def launchers(device: Device) -> list[str]:
    lines = _shell(device, _LAUNCHER_QUERY, "querying launchers").out.split("\n")
    return [line.partition("/")[0] for line in lines if "/" in line and not line.startswith(" ")]


def keyboard(device: Device) -> str:
    command = "settings get secure default_input_method"
    out = _shell(device, command, "reading default keyboard").out.strip()
    return "" if out == "null" else out.partition("/")[0]


def crashes(device: Device) -> int:
    """FATAL EXCEPTION entries in the crash buffer, which is historical."""
    out = _shell(device, "logcat -d -b crash", "reading crash buffer").out
    return out.count("FATAL EXCEPTION")


def boot_completed(device: Device) -> bool:
    result = _shell(device, "getprop sys.boot_completed", "reading sys.boot_completed")
    return result.out.strip() == "1"


def mutate(device: Device, verb: str, package: str) -> tuple[bool, str]:
    """Success means the command was accepted, not that the state changed."""
    if not valid_package(package):
        raise ValueError(f"not a package name: {json.dumps(package)}")
    result = _shell(device, f"pm {verb} --user 0 {package}")
    return result.ok, explain(result.out + result.err)


def explain(raw: str) -> str:
    """Prefer the exception or Failure message over a generic prefix or Binder frame."""
    prefix = ""
    for line in raw.split("\n"):
        line = line.strip()
        if not line or line.startswith("at "):
            continue
        if line.startswith("Exception occurred while executing"):
            prefix = line
        elif "Failure [" in line or "Exception" in line:
            return line
        elif not prefix:
            prefix = line
    return prefix


def disable(device: Device, package: str) -> tuple[bool, str]:
    return mutate(device, "disable-user", package)


def enable(device: Device, package: str) -> tuple[bool, str]:
    return mutate(device, "enable", package)
