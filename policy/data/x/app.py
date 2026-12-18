"""X: keep Piko settings on one line. The importer ignores everything after it."""

from uiu.dsl import app, shell, sleep
from uiu.workflows import pick_download, push_download, tap_when_ready

SETTINGS = "x-piko.json"

APP = app(
    package="com.twitter.android",
    permissions={
        "android.permission.POST_NOTIFICATIONS": ("revoked", "notifications kept off"),
    },
    setup=[
        *push_download(SETTINGS),
        shell("am start -a android.intent.action.VIEW -d https://x.com/i/piko com.twitter.android"),
        *tap_when_ready(text="Backup and restore", id="android:id/title"),
        *tap_when_ready(text="Import Piko settings", id="android:id/title"),
        *pick_download(SETTINGS),
        *tap_when_ready(text="OK", id="android:id/button1"),
        sleep(6),
    ],
)
