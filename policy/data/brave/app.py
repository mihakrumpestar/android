"""Brave: Android autofill, Shields, dark pages and no usage reports."""

from uiu.dsl import app, ensure, if_absent, launch, scroll, sleep, tap, wait
from uiu.workflows import scroll_and_tap, scroll_to, tap_when_ready

DAILY_PING = "Automatically send daily usage ping to Brave"
AGGRESSIVE = "Block trackers & ads (Aggressive)"
OTHER_SERVICE = "Autofill using another service"

# The tab switcher and menu share the same accessibility description.
OPEN_SETTINGS = (
    *tap_when_ready(id="{{package}}:id/menu_button_wrapper"),
    *tap_when_ready(text="Settings", id="{{package}}:id/menu_item_text"),
    wait(text="Brave Shields & privacy", id="android:id/title"),
)
AUTOFILL = "Autofill and passwords"
PASSWORD_MANAGER = "Brave Password Manager"
OPEN_SERVICES = (
    *tap_when_ready(text="Autofill services", id="android:id/title"),
    wait(text=OTHER_SERVICE),
)


def open_section(title, *, restarted=False):
    row = {"text": title, "id": "android:id/title"}
    # A restart resets the list to the top, with both sections below the fold.
    # The restart guard cannot contain another if_absent.
    if restarted:
        return scroll(times=6, until=row), tap(**row)
    return scroll_and_tap(times=6, **row)


def enable_with_restart(option, prompt, button, section, reopen=(), **control):
    """Only a change prompts for restart. Reopen the page to verify it stuck."""
    control = control or {"text": option}
    return (
        wait(**control),
        if_absent(
            **control,
            checked=True,
            steps=[
                tap(text=option),
                *tap_when_ready(text=prompt, id=button),
                *OPEN_SETTINGS,
                *open_section(section, restarted=True),
                *reopen,
            ],
        ),
        wait(**control, checked=True),
    )


APP = app(
    package="com.brave.browser",
    roles={"android.app.role.BROWSER": "Brave is the default browser"},
    setup=[
        launch("{{package}}/com.google.android.apps.chrome.Main"),
        *OPEN_SETTINGS,
        tap(text="Brave Shields & privacy", id="android:id/title"),
        *tap_when_ready(text="Block trackers & ads", id="android:id/title"),
        wait(text="Done", id="android:id/button2"),
        ensure(True, text=AGGRESSIVE),
        tap(text="Done", id="android:id/button2"),
        wait(text=AGGRESSIVE, id="android:id/summary"),
        *scroll_and_tap(text="Content Filtering", id="android:id/title", times=4),
        wait(text="Cookie notice blocker"),
        ensure(True, text="Cookie notice blocker"),
        ensure(True, text="Cookie notice supplemental resources"),
        tap(desc="Navigate up"),
        wait(text="Brave Shields & privacy"),
        scroll_to(text=DAILY_PING, times=12),
        # Bring the entire switch into view if only its title was visible.
        scroll("down"),
        ensure(False, text="Allow privacy-preserving product analytics (P3A)"),
        ensure(False, text="Automatically send diagnostic reports"),
        ensure(False, text=DAILY_PING),
        tap(desc="Navigate up"),
        wait(text="Brave Shields & privacy", id="android:id/title"),
        *open_section(AUTOFILL),
        *tap_when_ready(text=PASSWORD_MANAGER, id="android:id/title"),
        wait(text="Auto Sign-in"),
        ensure(False, text="Auto Sign-in"),
        ensure(False, text="Save passwords"),
        tap(desc="Navigate up"),
        *OPEN_SERVICES,
        # The radio buttons sit beside the descriptions, not the titles.
        *enable_with_restart(
            OTHER_SERVICE,
            "Restart Brave",
            "{{package}}:id/positive_button",
            AUTOFILL,
            OPEN_SERVICES,
            id="{{package}}:id/radio_button",
            index=1,
        ),
        tap(desc="Navigate up"),
        wait(text=PASSWORD_MANAGER, id="android:id/title"),
        tap(desc="Navigate up"),
        wait(text="Settings"),
        # Brave restores the list position after the Settings title appears.
        sleep(1),
        *open_section("Appearance"),
        *enable_with_restart("Night Mode", "RELAUNCH NOW", "android:id/button1", "Appearance"),
        tap(id="{{package}}:id/close_menu_id"),
    ],
)
