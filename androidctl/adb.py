"""One adbutils connection per phone. Device refusals retain their exit code and message."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import adbutils

# A wedged adbd must fail instead of hanging a command forever.
SHELL_TIMEOUT = 120


class AdbError(RuntimeError):
    """adb could not run, or the device answered with a non-zero exit."""


@dataclass(frozen=True)
class ShellResult:
    code: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.code == 0


class Device(Protocol):
    """The device surface shared by Adb and offline fakes."""

    serial: str

    def run(self, *args: str) -> str: ...

    def shell(self, command: str) -> ShellResult: ...

    def read(self, command: str) -> str: ...


class Adb:
    """Open the handle lazily and reuse it for the life of this device."""

    def __init__(self, serial: str | None = None, adb: str = "adb"):
        # Kept for callers; adbutils locates the binary itself.
        self.adb = adb
        self.serial = serial or _only_device()
        self._memo: dict[str, str] = {}
        self._handle: adbutils.AdbDevice | None = None
        self._features: str | None = None

    def run(self, *args: str) -> str:
        self._memo.clear()
        if len(args) != 3 or args[:2] != ("install", "-r"):
            raise AdbError(f"adb {' '.join(args)}: only `install -r <path>` is supported")
        try:
            # Match `adb install -r`: no implicit launch or progress output.
            self._device().install(args[2], nolaunch=True, silent=True, flags=["-r"])
        except (adbutils.AdbError, OSError) as error:
            # adbutils carries the install refusal in the exception.
            raise AdbError(f"adb {' '.join(args)}: {error}: exit 1") from error
        return ""

    def shell(self, command: str) -> ShellResult:
        """Invalidate cached reads so a read after a write sees the device."""
        self._memo.clear()
        return self._shell(command)

    def _shell(self, command: str) -> ShellResult:
        try:
            device = self._device()
            v2 = self._shell_v2(device)
            result = device.shell2(command, timeout=SHELL_TIMEOUT, v2=v2)
        except (adbutils.AdbError, OSError) as error:
            # Reserve -1 for transport failures, distinct from device refusals.
            return ShellResult(-1, "", str(error))
        if v2:
            return ShellResult(result.returncode, result.stdout, result.stderr)
        # Without shell_v2 the two streams arrive merged in `output`.
        return ShellResult(result.returncode, result.output, "")

    def read(self, command: str) -> str:
        """Share large dumps across parsers until the next write."""
        if command in self._memo:
            return self._memo[command]
        # Bypass shell() so interleaved reads do not invalidate each other.
        result = self._shell(command)
        if not result.ok:
            raise AdbError(f"{command}: {result.err.strip() or result.out.strip()}")
        self._memo[command] = result.out
        return result.out

    def _device(self) -> adbutils.AdbDevice:
        if self._handle is None:
            self._handle = _client(self.serial)
        return self._handle

    def _shell_v2(self, device: adbutils.AdbDevice) -> bool:
        if self._features is None:
            self._features = device.get_features()
        return "shell_v2" in self._features.split(",")


def _devices() -> list[adbutils.AdbDevice]:
    return adbutils.adb.device_list()


def _client(serial: str) -> adbutils.AdbDevice:
    return adbutils.adb.device(serial)


def _only_device() -> str:
    try:
        attached = [
            device.serial
            for device in _devices()
            if device.serial is not None and device.get_state() == "device"
        ]
    except (adbutils.AdbError, OSError) as error:
        raise AdbError(f"adb devices: {error}") from error
    if len(attached) != 1:
        raise AdbError(f"found {len(attached)}; pass --serial: expected exactly one device")
    return attached[0]
