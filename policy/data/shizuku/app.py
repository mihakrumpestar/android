"""Shizuku-Next: the privileged backend other apps borrow adb from."""

from uiu.dsl import app, ensure, if_absent, key, launch, scroll, shell, sleep, tap, wait
from uiu.workflows import scroll_to, tap_when_ready

WITHOUT_WIFI = "Start without Wi-Fi (experimental)"
CLOSE_PORT = (
    "The TCP port will be closed immediately. "
    "You will need Wi-Fi to turn on TCP mode again. Continue?"
)
# WRITE_SECURE_SETTINGS is an install permission, not a runtime permission
# androidctl can read back. The experimental start switch needs it.
HAS_GRANT = (
    "dumpsys package {{package}} | "
    "grep -F 'android.permission.WRITE_SECURE_SETTINGS: granted=true' >/dev/null"
)

APP = app(
    package="moe.shizuku.privileged.api",
    install={
        "assets": {"universal": "shizuku-next.apk"},
        "checksum": "digest",
        "hint": (
            "finish the welcome screens, apply the profile, then run "
            "uv run uiu setup --app moe.shizuku.privileged.api"
        ),
        "release": "https://api.github.com/repos/rushiranpise/Shizuku-Next/releases/latest",
        "start": {"library": "libshizuku.so", "process": "shizuku_server"},
    },
    permissions={
        "android.permission.POST_NOTIFICATIONS": ("granted", "watchdog and startup notices"),
        "android.permission.ACCESS_LOCAL_NETWORK": ("granted", "local ADB on Android 17"),
        "android.permission.NEARBY_WIFI_DEVICES": (
            "granted",
            "find the wireless debugging service on the network",
        ),
    },
    appops={
        "GET_USAGE_STATS": ("allow", "hiding lists need the foreground app"),
        "RUN_ANY_IN_BACKGROUND": ("allow", "the server outlives the manager"),
    },
    doze=("allow", "the server must be up when the first ring arrives"),
    setup=[
        shell(
            f"{HAS_GRANT} || "
            "{ pm grant {{package}} android.permission.WRITE_SECURE_SETTINGS && "
            f"{HAS_GRANT}; }}"
        ),
        launch("{{package}}/moe.shizuku.manager.MainActivity"),
        *tap_when_ready(desc="Settings"),
        *tap_when_ready(text="Startup"),
        wait(text="Watchdog"),
        # 14.0.47 draws the switches as unlabelled Views, not checkable nodes.
        ensure(True, text="Start on boot", thumb=True),
        ensure(True, text="Watchdog", thumb=True),
        ensure(False, text="Disable USB debugging", thumb=True),
        ensure(False, text="Disable wireless debugging", thumb=True),
        ensure(False, text="Allow ADB fallback", thumb=True),
        ensure(False, text="Disable Developer options", thumb=True),
        scroll_to(times=3, text=WITHOUT_WIFI),
        # Check linked settings after selecting the startup method.
        ensure(True, text=WITHOUT_WIFI, thumb=True),
        ensure(False, text="Wait for Wi-Fi", thumb=True),
        scroll("up", times=2, until={"text": "Start on boot"}),
        wait(text="Default start method"),
        if_absent(
            text="Without Wi-Fi",
            steps=[
                *tap_when_ready(text="Default start method"),
                *tap_when_ready(text="Without Wi-Fi"),
                wait(text="Cancel", absent=True),
            ],
        ),
        wait(text="Without Wi-Fi"),
        key("BACK"),
        wait(text="Appearance"),
        if_absent(
            text="Wireless debugging",
            steps=[scroll("up", times=2, until={"text": "Wireless debugging"})],
        ),
        *tap_when_ready(text="Wireless debugging"),
        wait(text="TCP mode"),
        # Handle the optional confirmation dialog.
        if_absent(
            text="TCP mode",
            checked=False,
            thumb=True,
            steps=[tap(text="TCP mode"), sleep(0.5)],
        ),
        if_absent(text="TCP mode", steps=[wait(text=CLOSE_PORT), tap(text="OK")]),
        wait(text="TCP mode", checked=False, thumb=True),
    ],
)
