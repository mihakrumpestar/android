"""Device operations via uiautomator2's app_process server, without installing an app.

On our Android 17 device `d.info` fails and `d.app_current()` takes about 10 s.
Use one shell round trip each for `dumpsys window` (focus) and `am start` (launch).
"""

from __future__ import annotations

import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .tree import Node, TreeError, parse_dump

# A wedged adbd must fail the backup, not hang it.
SHELL_TIMEOUT = 60


class DeviceError(RuntimeError):
    """A device that is unreachable, or a command that said no."""


@dataclass(frozen=True)
class ShellResult:
    code: int
    output: str

    @property
    def ok(self) -> bool:
        return self.code == 0


def first_line(text: str) -> str:
    return next((line for line in map(str.strip, text.splitlines()) if line), "")


@contextmanager
def _transport(action: str) -> Iterator[None]:
    # uiautomator2's transport raises many unrelated error types.
    try:
        yield
    except Exception as error:
        raise DeviceError(f"{action}: {error}") from error


def _parse_screen(body: str) -> list[Node]:
    try:
        return parse_dump(body)
    except TreeError as error:
        raise DeviceError(str(error)) from error


class UiDevice(Protocol):
    """The surface shared by Device and the runner's phone-free test double."""

    def dump(self) -> str: ...
    def tap(self, x: int, y: int) -> None: ...
    def long_press(self, x: int, y: int, millis: int) -> None: ...
    def swipe(self, x1: int, y1: int, x2: int, y2: int, millis: int = 300) -> None: ...
    def key(self, code: str) -> None: ...
    def set_text(self, text: str) -> None: ...
    def clear_text(self) -> None: ...
    def push(self, local: Path, remote: str) -> None: ...
    def pull(self, remote: str, local: Path) -> None: ...
    def shell(
        self, command: str | Sequence[str], timeout: float = SHELL_TIMEOUT
    ) -> ShellResult: ...
    def force_stop(self, package: str) -> None: ...
    def wait_gone(self, package: str, within: float = 3.0) -> None: ...
    def device_clock(self) -> int: ...
    def screen_size(self) -> tuple[int, int]: ...
    def launch(self, component: str, clear: bool = False) -> None: ...
    def unlock(self) -> None: ...
    def focus(self) -> str: ...


class Device:
    """One attached device, or an injected client for tests."""

    def __init__(self, serial: str | None = None, client: Any = None):
        self.serial: str | None = serial
        self._client: Any = client
        self._screen: tuple[int, int] | None = None

    @property
    def client(self) -> Any:
        if self._client is None:
            # Listing recipes and using a simulated device need no Android transport.
            import uiautomator2

            # The serial is resolved once, here, and never guessed per call.
            self._client = (
                uiautomator2.connect(self.serial) if self.serial else uiautomator2.connect()
            )
        return self._client

    def shell(self, command: str | Sequence[str], timeout: float = SHELL_TIMEOUT) -> ShellResult:
        with _transport(f"shell {command}"):
            response = self.client.shell(command, timeout=timeout)
        return ShellResult(code=int(response.exit_code), output=response.output)

    def shell_ok(self, command: str | Sequence[str], what: str = "") -> str:
        result = self.shell(command)
        if not result.ok:
            raise DeviceError(f"{what or command}: {first_line(result.output)}")
        return result.output

    # Screen

    def dump(self) -> str:
        with _transport("reading the screen"):
            return self.client.dump_hierarchy(compressed=False)

    def nodes(self) -> list[Node]:
        return _parse_screen(self.dump())

    def focus(self) -> str:
        """A missing focus window is a normal transient state, not an error."""
        result = self.shell("dumpsys window | grep -m1 mCurrentFocus")
        line = first_line(result.output).removesuffix("}")
        _, marker, window = line.rpartition("Window{")
        fields = window.split() if marker else []
        return fields[-1] if fields else ""

    def focused_package(self) -> str:
        return self.focus().partition("/")[0]

    def home_package(self) -> str:
        output = self.shell_ok(
            [
                "cmd",
                "package",
                "resolve-activity",
                "--brief",
                "-a",
                "android.intent.action.MAIN",
                "-c",
                "android.intent.category.HOME",
            ]
        )
        return first_line(output).partition("/")[0]

    def screen_size(self) -> tuple[int, int]:
        """Prefer the rotated window size: `wm size` can aim landscape swipes off screen."""
        if self._screen is not None:
            return self._screen
        try:
            width, height = self.client.window_size()
            self._screen = (int(width), int(height))
        except Exception:  # noqa: BLE001
            self._screen = self._wm_size()
        return self._screen

    def _wm_size(self) -> tuple[int, int]:
        output = self.shell_ok("wm size", "reading the screen size")
        for line in output.splitlines():
            _, sep, size = line.partition(":")
            width, _, height = size.strip().partition("x")
            if sep and width.isdigit() and height.isdigit():
                return int(width), int(height)
        raise DeviceError(f"cannot parse wm size output {output.strip()!r}")

    def device_clock(self) -> int:
        """The phone's own clock in seconds; file timestamps on it use the same base."""
        output = self.shell(["date", "+%s"]).output.strip()
        try:
            return int(output)
        except ValueError as error:
            raise DeviceError(f"reading the device clock: {output!r}") from error

    # Gestures

    def tap(self, x: int, y: int) -> None:
        with _transport(f"tap at {x},{y}"):
            self.client.click(x, y)

    def long_press(self, x: int, y: int, millis: int) -> None:
        with _transport(f"long press at {x},{y}"):
            self.client.long_click(x, y, duration=millis / 1000)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, millis: int = 300) -> None:
        with _transport(f"swipe {x1},{y1} to {x2},{y2}"):
            self.client.swipe(x1, y1, x2, y2, duration=millis / 1000)

    def key(self, code: str) -> None:
        self.shell_ok(["input", "keyevent", code], f"input keyevent {code}")

    def set_text(self, text: str) -> None:
        """Prefer keyboard input because accessibility is unreliable behind a keyboard.

        `input text` only handles ASCII and appends at the cursor, so clear first.
        """
        prefix = ""
        if text.isascii():
            try:
                self._clear_via_keys()
                self.shell_ok(["input", "text", text.replace(" ", "%s")], "input text")
                return
            except DeviceError as error:
                prefix = f"{error}; "
        with _transport(prefix + "setting the field directly said"):
            self.client(focused=True).set_text(text, timeout=2)

    def _clear_via_keys(self) -> None:
        self.shell_ok(["input", "keyevent", "KEYCODE_MOVE_END"], "input keyevent")
        # Bound the argument list while avoiding a round trip per character.
        self.shell_ok(["input", "keyevent"] + ["KEYCODE_DEL"] * 64, "input keyevent")

    def clear_text(self) -> None:
        try:
            self.client(focused=True).clear_text(timeout=2)
            return
        except Exception as error:  # noqa: BLE001
            # uiautomator2 raises several unrelated error types here.
            refused = error
        try:
            self._clear_via_keys()
        except DeviceError as error:
            raise DeviceError(f"{error}; clearing the field directly said: {refused}") from error

    # Files

    def push(self, local: Any, remote: str) -> None:
        with _transport(f"push {local} to {remote}"):
            self.client.push(str(local), remote)

    def pull(self, remote: str, local: Any) -> None:
        with _transport(f"pull {remote} to {local}"):
            self.client.pull(remote, str(local))

    # Lifecycle

    def force_stop(self, package: str) -> None:
        self.shell(["am", "force-stop", package])

    def start(self, component: str, clear: bool = False) -> None:
        command = ["am", "start"] + (["-S"] if clear else []) + ["-n", component]
        self.shell_ok(command, f"am start {component}")

    def launch(self, component: str, clear: bool = False) -> None:
        """`am start` can succeed behind a stale picker or dialog, so back out and retry.

        The second wait is best effort; the recipe's `wait` gates the actual screen.
        """
        package = component.split("/", 1)[0]
        if clear:
            self.force_stop(package)
        self.start(component, clear)
        if self.wait_focus(package, 2.0):
            return
        self.close_foreign(package)
        self.start(component, clear)
        self.wait_focus(package, 6.0)

    def wait_focus(self, package: str, within: float) -> bool:
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            if self.focus().startswith(package + "/"):
                return True
            time.sleep(0.15)
        return False

    def close_foreign(self, package: str) -> None:
        """Back out of a window another app left on top, up to three times."""
        try:
            home = self.home_package()
        except DeviceError:
            # A phone whose HOME cannot be resolved has no home to protect.
            home = ""
        for _ in range(3):
            try:
                focus = self.focused_package()
            except DeviceError:
                return
            if not focus or focus in (package, home):
                return
            self.shell(["input", "keyevent", "KEYCODE_BACK"])
            time.sleep(0.4)

    def wait_gone(self, package: str, within: float = 3.0) -> None:
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            result = self.shell(["pidof", package])
            if not result.ok or not result.output.strip():
                return
            time.sleep(0.1)

    # Unlocking

    def awake(self) -> bool:
        result = self.shell("dumpsys power | grep -m1 mWakefulness=")
        return "mWakefulness=Awake" in result.output

    def wake(self) -> None:
        for _ in range(30):
            if self.awake():
                return
            self.shell(["input", "keyevent", "224"])
            time.sleep(0.1)
        raise DeviceError("the screen did not turn on; wake the device and re-run")

    def keyguard_showing(self) -> bool:
        command = "dumpsys window | grep -m1 isKeyguardShowing"
        output = self.shell_ok(command, "reading keyguard state")
        return "isKeyguardShowing=true" in output

    def secure_locked(self) -> bool:
        # A separate `uiautomator dump` process would fight the server for accessibility.
        try:
            nodes = self.nodes()
        except DeviceError:
            return False
        return any("passwordEntry" in node.resource_id for node in nodes)

    def unlock(self) -> None:
        """Never risk locking with the power key. This ROM ignores `wm dismiss-keyguard`."""
        self.wake()
        if not self.keyguard_showing():
            return
        width, height = self.screen_size()
        x, near, far = width // 2, height * 3 // 4, height // 4
        # The panel can drop swipes while waking, so verify each attempt.
        for _ in range(4):
            self.shell(["input", "keyevent", "224"])
            time.sleep(0.3)
            self.shell(["input", "swipe", str(x), str(near), str(x), str(far), "200"])
            for _ in range(12):
                if not self.keyguard_showing():
                    return
                time.sleep(0.1)
        if self.secure_locked():
            raise DeviceError("the device has a secure lock screen; unlock it by hand and re-run")
        raise DeviceError("keyguard is still showing after 4 attempts")
