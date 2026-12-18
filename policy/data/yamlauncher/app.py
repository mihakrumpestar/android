"""Yam Launcher: the home screen, and the role that makes it one."""

from uiu.dsl import app, key, sleep, tap, wait
from uiu.workflows import export_to_downloads, pick_download, push_download, scroll_and_tap

OPEN_SETTINGS = (
    key("KEYCODE_HOME"),
    wait(id="{{package}}:id/textClock"),
    tap(id="{{package}}:id/textClock", duration=800),
    wait(text="Set Default Home"),
)

APP = app(
    package="eu.ottop.yamlauncher",
    roles={"android.app.role.HOME": "Yam Launcher is the home screen"},
    artifact="yamlauncher.json",
    backup=[
        *OPEN_SETTINGS,
        *scroll_and_tap(text="Backup", times=2),
        *export_to_downloads(id="android:id/button1"),
    ],
    restore=[
        *push_download(),
        *OPEN_SETTINGS,
        *scroll_and_tap(text="Restore", times=2),
        *pick_download(),
        sleep(3),  # Let the launcher read the file before cleanup.
    ],
    volatile=["created_at"],
    private=["data.location.value", "data.locationRegion.value"],
)
