"""Fossify Phone: default dialer with silent dialpad buttons."""

from uiu.dsl import app, ensure, if_absent, scroll, shell, tap, wait

_PACKAGE = "org.fossify.phone"
_LAUNCHER = "-a android.intent.action.MAIN -c android.intent.category.LAUNCHER"
_SETTINGS = f"{_PACKAGE}:id/settings_nested_scrollview"
_TITLE = f"{_PACKAGE}:id/title"
_VIBRATION = f"{_PACKAGE}:id/settings_dialpad_vibration"
_BEEPS = f"{_PACKAGE}:id/settings_dialpad_beeps"

APP = app(
    package=_PACKAGE,
    roles={
        "android.app.role.DIALER": "Fossify Phone is the dialer",
    },
    setup=[
        # Fossify switches launcher aliases when its icon color changes.
        shell(
            f"component=$(cmd package resolve-activity --brief --user 0 "
            f"{_LAUNCHER} -p {_PACKAGE} | tail -n 1); "
            f'case "$component" in "{_PACKAGE}/"*) '
            f'am start -W --user 0 {_LAUNCHER} -n "$component";; '
            '*) echo "Fossify Phone has no launcher activity"; exit 1;; esac'
        ),
        if_absent(
            id=_SETTINGS,
            steps=[
                wait(desc="More options"),
                tap(desc="More options"),
                wait(id=_TITLE, text="Settings"),
                tap(id=_TITLE, text="Settings"),
            ],
        ),
        wait(id=_SETTINGS),
        if_absent(id=_VIBRATION, steps=[scroll("down", times=5, until={"id": _VIBRATION})]),
        ensure(False, id=_VIBRATION),
        if_absent(id=_BEEPS, steps=[scroll("down", times=5, until={"id": _BEEPS})]),
        ensure(False, id=_BEEPS),
    ],
)
