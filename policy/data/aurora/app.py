"""Aurora Store: an app store that can download without a Google account."""

from uiu.dsl import app, ensure, launch, wait
from uiu.workflows import tap_when_ready

APP = app(
    package="com.aurora.store",
    permissions={
        "android.permission.POST_NOTIFICATIONS": ("granted", "update notices"),
        "android.permission.READ_EXTERNAL_STORAGE": ("granted", "import an APK from storage"),
        "android.permission.WRITE_EXTERNAL_STORAGE": ("granted", "save an APK to storage"),
    },
    appops={
        "REQUEST_INSTALL_PACKAGES": ("allow", "install the apps it downloads"),
        "MANAGE_EXTERNAL_STORAGE": ("allow", "keep its download folder"),
    },
    # Only the first option stops both update checks and installs.
    setup=[
        launch("com.aurora.store/.ComposeActivity", clear=True),
        *tap_when_ready(desc="More"),
        *tap_when_ready(text="Settings"),
        *tap_when_ready(text="Updates"),
        *tap_when_ready(text="Automatic updates"),
        wait(text="Do not auto-update apps"),
        ensure(True, text="Do not auto-update apps"),
    ],
)
