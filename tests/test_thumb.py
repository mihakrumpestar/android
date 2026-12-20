"""Opt-in state reads for Compose switches without a checkable XML node."""

import pytest
from support import VALID, FakeDevice, recipe_from, xml_node, xml_screen

from uiu.device import ShellResult
from uiu.dsl import ensure
from uiu.runner import StepError, run

pytestmark = pytest.mark.usefixtures("ui_clock")

VIEW = "android.view.View"
SWITCH = "[870,255,1016,345]"


def screen(*controls, package=VALID["package"]):
    row = xml_node(cls=VIEW, clickable=True, package=package, bounds="[0,200,1080,400]")
    label = xml_node(text="Sync", package=package, bounds="[64,260,400,340]")
    switches = "".join(xml_node(cls=VIEW, package=package, bounds=b) for b in controls)
    return xml_screen(row.removesuffix("/>") + ">" + label + switches + "</node>")


def capture(checked, header="1080 2340 1 1"):
    left, right = (0.58, 0.82) if checked else (0.18, 0.42)
    pixels = [
        "ff999999" if checked is not None and left <= x / 146 <= right else "ff101010"
        for x in range(146)
    ]
    return ShellResult(0, header + "\n" + " ".join(pixels) + "\n")


def switch_device(xml, initial, after_tap=None):
    reads = []

    def reply(command):
        if isinstance(command, str) and command.startswith("screencap |"):
            reads.append(len(fake.taps))
            return after_tap if fake.taps and after_tap is not None else initial

    fake = FakeDevice(xml, reply=reply)
    return fake, reads


@pytest.mark.parametrize("checked", [True, False])
def test_matching_thumb_needs_no_tap(checked):
    fake, reads = switch_device(screen(SWITCH), capture(checked))
    run(fake, recipe_from(VALID), [ensure(checked, thumb=True, text="Sync")])
    assert reads and not fake.taps


def test_turning_off_verifies_the_thumb_after_one_tap():
    fake, reads = switch_device(screen(SWITCH), capture(True), after_tap=capture(False))
    run(fake, recipe_from(VALID), [ensure(False, thumb=True, text="Sync")])
    assert len(fake.taps) == 1
    assert reads[0] == 0 and reads[-1] == 1


def test_stuck_thumb_fails_without_a_second_tap():
    fake, reads = switch_device(screen(SWITCH), capture(False))
    with pytest.raises(StepError):
        run(fake, recipe_from(VALID), [ensure(True, thumb=True, text="Sync")])
    assert len(fake.taps) == 1
    assert reads[0] == 0 and reads[-1] == 1


@pytest.mark.parametrize(
    "xml",
    [screen(), screen("[700,255,846,345]", SWITCH), screen(SWITCH, package="com.example.other")],
    ids=["missing", "ambiguous", "wrong-package"],
)
def test_requires_one_switch_in_the_recipe_package_before_capture(xml):
    fake, reads = switch_device(xml, capture(True))
    with pytest.raises(StepError):
        run(fake, recipe_from(VALID), [ensure(False, thumb=True, text="Sync")])
    assert not reads and not fake.taps


@pytest.mark.parametrize(
    "result",
    [capture(True, header="1080 2340 0 1"), capture(None)],
    ids=["invalid-header", "featureless-track"],
)
def test_unreadable_thumb_is_not_an_unchecked_switch(result):
    fake, reads = switch_device(screen(SWITCH), result)
    with pytest.raises(StepError):
        run(fake, recipe_from(VALID), [ensure(False, thumb=True, text="Sync")])
    assert reads and not fake.taps
