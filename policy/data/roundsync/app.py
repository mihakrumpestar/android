"""Round Sync: remotes, tasks and triggers. Keep the zip private because
its rclone.conf contains the WebDAV password.
"""

from uiu.dsl import app, launch, sleep
from uiu.workflows import export_to_downloads, pick_download, push_download, tap_when_ready

OPEN_SETTINGS = (
    launch("{{package}}/ca.pkay.rcloneexplorer.Activities.MainActivity", clear=True),
    *tap_when_ready(desc="Navigate up"),
    sleep(1),  # The drawer rows move after the first dump that matches them.
    *tap_when_ready(text="Settings"),
)

APP = app(
    package="de.felixnuesse.extract",
    permissions={
        "android.permission.POST_NOTIFICATIONS": ("granted", "sync notices"),
        "android.permission.READ_EXTERNAL_STORAGE": ("granted", "read folders to copy"),
        "android.permission.WRITE_EXTERNAL_STORAGE": ("granted", "write restored files"),
    },
    appops={
        "MANAGE_EXTERNAL_STORAGE": ("allow", "copy any folder"),
        "SCHEDULE_EXACT_ALARM": ("allow", "run the scheduled sync"),
    },
    doze=("allow", "Round Sync copies backups on a schedule"),
    artifact="roundsync.zip",
    # Each export gives every archive member a fresh timestamp.
    backup=[
        *OPEN_SETTINGS,
        *tap_when_ready(text="Export config"),
        *export_to_downloads(text="SAVE"),
    ],
    restore=[
        *push_download(),
        *OPEN_SETTINGS,
        *tap_when_ready(text="Import config"),
        *tap_when_ready(text="Continue"),
        *pick_download(),
        sleep(6),  # Allow the archive import to finish before cleanup.
    ],
)
