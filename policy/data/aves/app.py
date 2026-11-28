"""Aves: the gallery and the default photo viewer on Samsung."""

from uiu.dsl import app, shell, tap, wait
from uiu.recipe import Step

ALWAYS = "android:id/button_always"
CHOOSER = "android/com.android.internal.app.ResolverActivity"

# Exercise Android's content intent without opening or creating a real photo.
OPEN_PHOTO = (
    "am start -W --user 0 -a android.intent.action.VIEW -t 'image/*' "
    "-d content://media/external/images/media/9223372036854775807"
)

# In One UI, tapping a row opens it once. On reopening the chooser, Always
# commits the last choice, which need not be the first app shown in the grid.
LAST_CHOICE_IS_AVES = (
    "dumpsys package preferred-xml --full | awk '"
    "/<item / { item = $0; view = image = 0 } "
    'index($0, "<action name=\\"android.intent.action.VIEW\\"") { view = 1 } '
    'index($0, "<staticType name=\\"image/*\\"") { image = 1 } '
    'index($0, "</item>") && view && image && index(item, "always=\\"false\\"") { '
    'if (index(item, "name=\\"{{package}}/")) aves = 1; else other = 1 } '
    "END { exit !(aves && !other) }'"
)


def open_photo(on_chooser: str) -> Step:
    return shell(
        f"activity=$({OPEN_PHOTO} | sed -n 's/^Activity: //p'); "
        'case "$activity" in "{{package}}/"*) ;; '
        f"{CHOOSER}) {on_chooser} ;; "
        '*) echo "Photo open did not launch Aves Libre or the chooser"; exit 1 ;; esac'
    )


APP = app(
    package="deckers.thibault.aves.libre",
    permissions={
        "android.permission.READ_MEDIA_IMAGES": ("granted", "show photos in the gallery"),
        "android.permission.READ_MEDIA_VIDEO": ("granted", "show videos in the gallery"),
    },
    setup=[
        open_photo(":"),
        tap(id="android:id/text1", text="Aves Libre", optional=True),
        wait(id=ALWAYS, absent=True, timeout=5),
        open_photo(
            f'{LAST_CHOICE_IS_AVES} || {{ echo "Aves Libre is not the chooser selection"; exit 1; }}'
        ),
        tap(id=ALWAYS, optional=True),
        open_photo('echo "Aves Libre was not saved as the default photo viewer"; exit 1'),
    ],
)
