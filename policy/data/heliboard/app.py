"""HeliBoard: restore only. The private zip includes learned words and clipboard history."""

from uiu.dsl import app, launch, shell, tap, wait
from uiu.workflows import pick_download, push_download, scroll_and_tap, tap_when_ready

APP = app(
    package="helium314.keyboard",
    permissions={
        "android.permission.READ_CONTACTS": ("granted", "suggest contact names"),
    },
    artifact="HeliBoard_backup.zip",
    restore=[
        # The wizard needs an enabled, current IME. `settings put` alone is ignored.
        shell("ime enable helium314.keyboard/.latin.LatinIME"),
        shell("ime set helium314.keyboard/.latin.LatinIME"),
        *push_download(),
        launch("helium314.keyboard/.settings.SettingsActivity"),
        tap(text="Finished", optional=True),
        *tap_when_ready(text="Advanced"),
        *scroll_and_tap(text="Backup and restore", times=2),
        *tap_when_ready(text="Restore"),
        *pick_download(),
        # Picking the file restores at once and returns to the Advanced screen.
        wait(text="Backup and restore"),
    ],
)
