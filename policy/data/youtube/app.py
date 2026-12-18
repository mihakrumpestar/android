"""YouTube: import Morphe settings and restart to apply changes."""

from uiu.dsl import app, launch, sleep, tap, wait
from uiu.workflows import pick_download, push_download, scroll_and_tap, tap_when_ready

SETTINGS = "youtube-revanced.json"

APP = app(
    package="app.morphe.android.youtube",
    permissions={
        "android.permission.POST_NOTIFICATIONS": ("granted", "update and download notices"),
        "android.permission.GET_ACCOUNTS": ("granted", "add the Google account to MicroG"),
    },
    setup=[
        *push_download(SETTINGS),
        launch("app.morphe.android.youtube/.morphe_original_5", clear=True),
        wait(desc="You"),
        sleep(2),  # Early taps on the bottom bar are swallowed as the feed loads.
        tap(desc="You"),
        *tap_when_ready(desc="Settings", timeout=20),
        *tap_when_ready(text="Settings", id="android:id/title"),
        *tap_when_ready(id="android:id/title", text_contains="Miscellaneous"),
        *scroll_and_tap(text="Import / Export", id="android:id/title", times=2),
        *tap_when_ready(text="Import from file"),
        *pick_download(SETTINGS),
        # Save is available only after the file has been read.
        *tap_when_ready(text="Save"),
        # The restart prompt appears only after a change.
        sleep(3),
        tap(text="Restart", optional=True),
        sleep(6),
    ],
)
