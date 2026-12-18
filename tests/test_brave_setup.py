"""Replay Brave's actual setup on first run and after both restarts persisted."""

import pytest
from support import REPO, FakeDevice, xml_node, xml_screen

from uiu import runner, spec

BRAVE = "com.brave.browser:id/"
TITLE = "android:id/title"
SHIELDS = "Brave Shields & privacy"
AGGRESSIVE = "Block trackers & ads (Aggressive)"
OTHER = "Autofill using another service"


def row(text="", *, y=0, checked=None, **attrs):
    return xml_node(
        text=text.replace("&", "&amp;"),
        bounds=f"[0,{y},100,{y + 100}]",
        checkable=checked is not None,
        checked=bool(checked),
        **attrs,
    )


UP = row(desc="Navigate up", y=500)
MENU = [
    xml_screen(row(id=BRAVE + "menu_button_wrapper")),
    xml_screen(row("Settings", id=BRAVE + "menu_item_text")),
]
SETTINGS = xml_screen(
    row(SHIELDS, id=TITLE),
    row("Autofill and passwords", id=TITLE, y=100),
    row("Appearance", id=TITLE, y=200),
    row("Settings", y=300),
)
AUTOFILL = xml_screen(
    row("Brave Password Manager", id=TITLE), row("Autofill services", id=TITLE, y=100), UP
)


def services(enabled):
    # The radios are aligned with descriptions, not with the option titles.
    return xml_screen(
        row(id=BRAVE + "radio_button", checked=not enabled),
        row(OTHER, y=600),
        row(id=BRAVE + "radio_button", checked=enabled, y=700),
        UP,
    )


def appearance(enabled):
    return xml_screen(row("Night Mode", y=800, checked=enabled), row(id=BRAVE + "close_menu_id"))


def screens(configured):
    yield from MENU
    yield SETTINGS
    yield xml_screen(row("Block trackers & ads", id=TITLE))
    for checked in [True] if configured else [False, True]:
        yield xml_screen(
            row(AGGRESSIVE, checked=checked, y=900), row("Done", id="android:id/button2")
        )
    yield xml_screen(row(AGGRESSIVE, id="android:id/summary"), row("Content Filtering", id=TITLE))
    yield xml_screen(
        row("Cookie notice blocker", checked=True),
        row("Cookie notice supplemental resources", checked=True, y=100),
        UP,
    )
    yield xml_screen(row(SHIELDS))
    yield xml_screen(row("Automatically send daily usage ping to Brave"))
    yield xml_screen(
        row("Allow privacy-preserving product analytics (P3A)", checked=False),
        row("Automatically send diagnostic reports", checked=False, y=100),
        row("Automatically send daily usage ping to Brave", checked=False, y=200),
        UP,
    )
    yield SETTINGS
    yield AUTOFILL
    yield xml_screen(
        row("Auto Sign-in", checked=False), row("Save passwords", checked=False, y=100), UP
    )
    yield AUTOFILL
    if not configured:
        yield services(False)
        yield xml_screen(row("Restart Brave", id=BRAVE + "positive_button", y=1000))
        yield from MENU
        yield xml_screen(row(SHIELDS, id=TITLE))
        yield SETTINGS
        yield AUTOFILL
    yield services(True)
    yield AUTOFILL
    yield SETTINGS
    yield SETTINGS  # Restored scroll position.
    if not configured:
        yield appearance(False)
        yield xml_screen(row("RELAUNCH NOW", id="android:id/button1", y=1100))
        yield from MENU
        yield xml_screen(row(SHIELDS, id=TITLE))
        yield SETTINGS
    yield appearance(True)


@pytest.mark.parametrize("configured", [False, True], ids=["first", "repeat"])
def test_brave_only_changes_and_restarts_when_needed(configured, ui_clock):
    recipe = spec.parse(REPO / "policy/data/brave/app.py").recipe
    assert recipe is not None
    device = FakeDevice(list(screens(configured)))

    runner.run(device, recipe, recipe.setup)

    changes = [y for _, y in device.taps if y >= 650]
    assert changes == ([] if configured else [950, 650, 1050, 850, 1150])
