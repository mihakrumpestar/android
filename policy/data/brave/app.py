"""Brave: Android autofill, Shields, dark pages and no usage reports."""

from uiu.dsl import app, ensure, if_absent, launch, scroll, sleep, tap, wait

DAILY_PING = "Automatically send daily usage ping to Brave"
AGGRESSIVE = "Block trackers & ads (Aggressive)"
OTHER_SERVICE = "Autofill using another service"

# The tab switcher and menu share the same accessibility description.
OPEN_SETTINGS = (
    wait(id="{{package}}:id/menu_button_wrapper"),
    tap(id="{{package}}:id/menu_button_wrapper"),
    wait(text="Settings", id="{{package}}:id/menu_item_text"),
    tap(text="Settings", id="{{package}}:id/menu_item_text"),
    wait(text="Brave Shields & privacy", id="android:id/title"),
)
OPEN_AUTOFILL = (
    scroll("down", times=6, until={"text": "Autofill and passwords"}),
    tap(text="Autofill and passwords", id="android:id/title"),
    wait(text="Brave Password Manager", id="android:id/title"),
)
OPEN_SERVICES = (
    wait(text="Autofill services", id="android:id/title"),
    tap(text="Autofill services", id="android:id/title"),
    wait(text=OTHER_SERVICE),
)
OPEN_APPEARANCE = (
    wait(text="Appearance", id="android:id/title"),
    tap(text="Appearance", id="android:id/title"),
    wait(text="Night Mode"),
)

APP = app(
    package="com.brave.browser",
    roles={"android.app.role.BROWSER": "Brave is the default browser"},
    setup=[
        launch("{{package}}/com.google.android.apps.chrome.Main"),
        *OPEN_SETTINGS,
        tap(text="Brave Shields & privacy", id="android:id/title"),
        wait(text="Block trackers & ads", id="android:id/title"),
        tap(text="Block trackers & ads", id="android:id/title"),
        wait(text="Done", id="android:id/button2"),
        ensure(True, text=AGGRESSIVE),
        tap(text="Done", id="android:id/button2"),
        wait(text=AGGRESSIVE, id="android:id/summary"),
        scroll("down", times=4, until={"text": "Content Filtering"}),
        tap(text="Content Filtering", id="android:id/title"),
        wait(text="Cookie notice blocker"),
        ensure(True, text="Cookie notice blocker"),
        ensure(True, text="Cookie notice supplemental resources"),
        tap(desc="Navigate up"),
        wait(text="Brave Shields & privacy"),
        scroll("down", times=12, until={"text": DAILY_PING}),
        # Bring the entire switch into view if only its title was visible.
        scroll("down"),
        ensure(False, text="Allow privacy-preserving product analytics (P3A)"),
        ensure(False, text="Automatically send diagnostic reports"),
        ensure(False, text=DAILY_PING),
        tap(desc="Navigate up"),
        wait(text="Brave Shields & privacy", id="android:id/title"),
        *OPEN_AUTOFILL,
        tap(text="Brave Password Manager", id="android:id/title"),
        wait(text="Auto Sign-in"),
        ensure(False, text="Auto Sign-in"),
        ensure(False, text="Save passwords"),
        tap(desc="Navigate up"),
        *OPEN_SERVICES,
        # The radio buttons sit beside the descriptions, not the titles.
        # Both this setting and Night Mode restart Brave only when changed.
        if_absent(
            id="{{package}}:id/radio_button",
            index=1,
            checked=True,
            steps=[
                tap(text=OTHER_SERVICE),
                wait(text="Restart Brave"),
                tap(text="Restart Brave", id="{{package}}:id/positive_button"),
                *OPEN_SETTINGS,
                *OPEN_AUTOFILL,
                *OPEN_SERVICES,
            ],
        ),
        wait(id="{{package}}:id/radio_button", index=1, checked=True),
        tap(desc="Navigate up"),
        wait(text="Brave Password Manager", id="android:id/title"),
        tap(desc="Navigate up"),
        wait(text="Settings"),
        # Brave restores the list position after the Settings title appears.
        sleep(1),
        if_absent(
            text="Appearance",
            steps=[scroll("down", times=6, until={"text": "Appearance"})],
        ),
        *OPEN_APPEARANCE,
        if_absent(
            text="Night Mode",
            checked=True,
            steps=[
                tap(text="Night Mode"),
                wait(text="RELAUNCH NOW"),
                tap(text="RELAUNCH NOW", id="android:id/button1"),
                *OPEN_SETTINGS,
                scroll("down", times=6, until={"text": "Appearance"}),
                *OPEN_APPEARANCE,
            ],
        ),
        wait(text="Night Mode", checked=True),
        tap(id="{{package}}:id/close_menu_id"),
    ],
)
