"""Install Nextcloud Sync in the open vault. Its name must match the desktop
vault's remote folder. Sync supplies notes, attachments and plugin settings.
"""

from uiu.dsl import app, if_absent, launch, shell, sleep, tap, type_text, wait
from uiu.workflows import tap_when_ready

# Unlabelled webview controls on a 1080x2340 screen.
GEAR = "input tap 800 2230"  # bottom right of the drawer: the settings gear
SEARCH = "input tap 470 365"  # the plugin browser's search field
BACK = "input keyevent KEYCODE_BACK"
BUTTON = "android.widget.Button"
OPEN_PLUGINS = (tap(desc="Expand"), shell(GEAR), *tap_when_ready(text="Community plugins"))

APP = app(
    package="md.obsidian",
    setup=[
        launch("md.obsidian/md.obsidian.MainActivity", clear=True),
        wait(desc="Expand"),
        # The settings page survives a restart; the vault tolerates extra backs.
        *(shell(BACK) for _ in range(4)),
        # Those backs may also have left the app, so it is started again.
        launch("md.obsidian/md.obsidian.MainActivity"),
        wait(desc="Expand"),
        *OPEN_PLUGINS,
        # Leaving restricted mode can reload the vault and close Settings.
        tap(text="Exit Restricted mode", optional=True),
        sleep(4),
        tap(text="Trust author and enable plugins", class_name=BUTTON, optional=True),
        if_absent(text="Browse", steps=OPEN_PLUGINS),
        tap(text="Browse"),
        wait(text="Show installed only"),
        shell(SEARCH),
        type_text("nextcloud"),
        sleep(3),
        # A missing plugin says Install; an installed one says INSTALLED, and the
        # list row behind the browser carries its version, so it cannot collide.
        tap(text="Nextcloud Sync", optional=True),
        tap(text_contains="Nextcloud SyncINSTALLED", optional=True),
        sleep(2),
        tap(text="Install", class_name=BUTTON, optional=True),
        sleep(4),
        tap(text="Enable", class_name=BUTTON, optional=True),
        tap(text="Trust author and enable plugins", class_name=BUTTON, optional=True),
    ],
)
