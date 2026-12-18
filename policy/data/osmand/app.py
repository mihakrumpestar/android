"""OsmAnd: restore profiles, favorites, history and voices from a private export."""

from uiu.dsl import app, launch, shell, sleep, tap
from uiu.workflows import pick_download, push_download, scroll_and_tap, tap_when_ready

APP = app(
    package="net.osmand.plus",
    artifact="osmand.osf",
    permissions={
        "android.permission.ACCESS_FINE_LOCATION": ("granted", "navigation"),
        "android.permission.ACCESS_COARSE_LOCATION": ("granted", "approximate position"),
        "android.permission.POST_NOTIFICATIONS": ("granted", "navigation notices"),
    },
    appops={"MANAGE_EXTERNAL_STORAGE": ("allow", "read maps from any folder")},
    restore=[
        *push_download(),
        launch("net.osmand.plus/.activities.MapActivity", clear=True),
        sleep(4),
        # Skip the first-run local map offer.
        tap(text="Close", optional=True),
        *tap_when_ready(desc="Back to menu"),
        sleep(1),
        *scroll_and_tap(text="Settings", times=3),
        sleep(1),
        *scroll_and_tap(text="Import/export", times=3),
        *tap_when_ready(text="Import from file"),
        # This picker's roots icon is unlabelled. Let the toolbar settle before
        # tapping its top-left corner on the 1080x2340 screen.
        sleep(2),
        *pick_download(open_roots=(shell("input tap 79 168"),)),
        # One tap on a section title selects everything under it.
        *tap_when_ready(text="Settings"),
        tap(text="My Places"),
        tap(text="Resources"),
        tap(text="Continue"),
        sleep(3),
        # Prefer the export over any same-name profiles already on the phone.
        tap(text="Replace all", optional=True),
        sleep(5),
        tap(text="Restart", optional=True),
        sleep(6),
    ],
)
