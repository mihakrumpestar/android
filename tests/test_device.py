"""Device parsing, fallbacks and aborts against a scripted client."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import pytest
from support import FakeClock, xml_node, xml_screen

import uiu.device
from uiu.device import Device, DeviceError


@dataclass
class Reply:
    exit_code: int = 0
    output: str = ""


@dataclass
class Field:
    client: Client

    def set_text(self, text, timeout=None):
        self.client.record("set_text", text, timeout)

    def clear_text(self, timeout=None):
        self.client.record("clear_text", timeout)


class Client:
    """Answer commands by substring, recording shell and focused-field calls."""

    def __init__(self, *answers: tuple[str, Reply | str]):
        self.answers = answers
        self.shells: list[tuple[str | Sequence[str], float]] = []
        self.field_calls: list[tuple] = []
        self.field_error: Exception | None = None
        self.hierarchy = xml_screen()
        self.shell_error: Exception | None = None
        self.window: tuple[int, int] | Exception = RuntimeError("no window size")
        self.window_reads = 0

    def window_size(self) -> tuple[int, int]:
        self.window_reads += 1
        if isinstance(self.window, Exception):
            raise self.window
        return self.window

    def shell(self, command: str | Sequence[str], timeout: float = 60) -> Reply:
        self.shells.append((command, timeout))
        if self.shell_error is not None:
            raise self.shell_error
        text = command if isinstance(command, str) else " ".join(command)
        for needle, answer in self.answers:
            if needle in text:
                return answer if isinstance(answer, Reply) else Reply(output=answer)
        return Reply()

    def __call__(self, **kwargs) -> Field:
        assert kwargs == {"focused": True}, kwargs
        return Field(self)

    def record(self, *call):
        self.field_calls.append(call)
        if self.field_error is not None:
            raise self.field_error

    def dump_hierarchy(self, compressed: bool = False) -> str:
        return self.hierarchy


@pytest.fixture
def fast_time(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(uiu.device, "time", clock)
    return clock


def list_shells(client: Client) -> list[list[str]]:
    return [list(command) for command, _ in client.shells if isinstance(command, list)]


def test_shell_turns_a_transport_error_into_a_device_error():
    client = Client()
    client.shell_error = OSError("device offline")
    with pytest.raises(DeviceError, match="device offline"):
        Device(client=client).shell(["date", "+%s"])

    assert client.shells == [(["date", "+%s"], 60)]


@pytest.mark.parametrize(
    "window,component",
    [("Window{abc u0 pkg/pkg.MainActivity}", "pkg/pkg.MainActivity"), ("null", "")],
)
def test_focus_reads_the_component_if_present(window, component):
    client = Client(("mCurrentFocus", f"mCurrentFocus={window}"))
    assert Device(client=client).focus() == component


PHYSICAL = "Physical size: 1080x2340\n"


@pytest.mark.parametrize(
    "window,output,expected",
    [
        ((2340, 1080), PHYSICAL, (2340, 1080)),
        (RuntimeError("no display yet"), PHYSICAL, (1080, 2340)),
        (RuntimeError("no window size"), PHYSICAL, (1080, 2340)),
        (RuntimeError("no window size"), "Override size: 720x1560\n", (720, 1560)),
    ],
    ids=["rotated", "no-display", "physical", "override"],
)
def test_screen_size_prefers_window_then_wm(window, output, expected):
    client = Client(("wm size", output))
    client.window = window
    assert Device(client=client).screen_size() == expected
    if not isinstance(window, Exception):
        assert client.shells == []


def test_screen_size_refuses_garbage_from_both_reads():
    client = Client(("wm size", "something else\n"))
    client.window = RuntimeError("no display yet")
    with pytest.raises(DeviceError, match="cannot parse wm size"):
        Device(client=client).screen_size()


def test_screen_size_is_read_once():
    client = Client()
    client.window = (2340, 1080)
    device = Device(client=client)

    device.screen_size()
    device.screen_size()

    assert client.window_reads == 1
    assert client.shells == []


def test_device_clock_returns_the_device_epoch():
    client = Client(("date", "1712345678\n"))
    assert Device(client=client).device_clock() == 1712345678


def test_device_clock_refuses_an_unreadable_date():
    client = Client(("date", "not-a-number\n"))
    with pytest.raises(DeviceError, match="reading the device clock: 'not-a-number'"):
        Device(client=client).device_clock()


CLEAR_KEYS = [
    ["input", "keyevent", "KEYCODE_MOVE_END"],
    ["input", "keyevent"] + ["KEYCODE_DEL"] * 64,
]


def test_set_text_clears_then_uses_input_text_for_ascii():
    client = Client()
    Device(client=client).set_text("a b")

    assert list_shells(client) == [*CLEAR_KEYS, ["input", "text", "a%sb"]]
    assert client.field_calls == []


def test_set_text_uses_the_focused_field_for_non_ascii():
    client = Client()
    Device(client=client).set_text("é")

    assert client.field_calls == [("set_text", "é", 2)]
    assert client.shells == []


def test_set_text_falls_back_to_the_focused_field_when_input_text_fails():
    client = Client(("input text", Reply(1, "Error: not a text field")))
    Device(client=client).set_text("a b")

    assert client.field_calls == [("set_text", "a b", 2)]
    assert list_shells(client)[-1] == ["input", "text", "a%sb"]


def test_set_text_reports_both_causes_when_both_routes_fail():
    client = Client(("input text", Reply(1, "Error: nothing is focused")))
    client.field_error = RuntimeError("ACTION_SET_TEXT refused")
    with pytest.raises(DeviceError) as caught:
        Device(client=client).set_text("a b")

    message = str(caught.value)
    assert "ACTION_SET_TEXT refused" in message
    assert "nothing is focused" in message


def test_clear_text_falls_back_to_move_end_and_one_delete_burst():
    client = Client()
    client.field_error = RuntimeError("no field is focused")
    Device(client=client).clear_text()

    assert client.field_calls == [("clear_text", 2)]
    assert list_shells(client) == CLEAR_KEYS


def test_close_foreign_treats_an_unresolvable_home_and_empty_focus_as_nothing_to_do():
    client = Client(
        ("resolve-activity", Reply(1, "Error: Activity not found")),
        ("mCurrentFocus", "mCurrentFocus=null"),
    )

    Device(client=client).close_foreign("com.example.demo")

    assert ["input", "keyevent", "KEYCODE_BACK"] not in list_shells(client)


def test_launch_starts_the_component_even_when_focus_never_matches(fast_time):
    client = Client(("mCurrentFocus", "mCurrentFocus=Window{abc u0 com.other/.Main}"))
    Device(client=client).launch("com.example.demo/.MainActivity")

    starts = [command for command in list_shells(client) if command[:2] == ["am", "start"]]
    assert starts == [["am", "start", "-n", "com.example.demo/.MainActivity"]] * 2
    assert fast_time.slept > 0


AWAKE = ("mWakefulness=", "mWakefulness=Awake")


def test_unlock_returns_after_waking_when_no_keyguard_is_showing():
    client = Client(AWAKE, ("isKeyguardShowing", "isKeyguardShowing=false"))

    Device(client=client).unlock()

    assert not [command for command in list_shells(client) if command[:2] == ["input", "swipe"]]


def test_unlock_refuses_a_secure_lock_screen(fast_time):
    client = Client(AWAKE, ("isKeyguardShowing", "isKeyguardShowing=true"), ("wm size", PHYSICAL))
    client.hierarchy = xml_screen(xml_node(id="com.android.systemui:id/passwordEntry"))
    with pytest.raises(DeviceError, match="unlock it by hand"):
        Device(client=client).unlock()

    assert fast_time.slept > 0
