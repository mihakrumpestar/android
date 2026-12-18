"""Reusable screen walks, built entirely from ordinary recipe steps."""

from .dsl import clear, if_absent, pull, push, scroll, shell, sleep, tap, type_text, wait
from .recipe import Step


def tap_when_ready(*, timeout: float = 10, **selector: str) -> tuple[Step, Step]:
    return wait(timeout=timeout, **selector), tap(**selector)


def scroll_to(*, times: int, **selector: str) -> Step:
    """A plain scroll always swipes, even when the target is already visible."""
    return if_absent(**selector, steps=[scroll(times=times, until=selector)])


def scroll_and_tap(*, times: int, **selector: str) -> tuple[Step, Step]:
    return scroll_to(times=times, **selector), tap(**selector)


def push_download(name: str = "{{artifact}}") -> tuple[Step, Step]:
    # A push writes the file but not the MediaStore row DocumentsUI lists.
    return (
        push(name, "/sdcard/Download/" + name),
        shell("content call --uri content://media --method scan_volume --arg external_primary"),
    )


_ROOTS = "com.google.android.documentsui:id/roots_list"
_SHOW_ROOTS = tap_when_ready(desc="Show roots")
_FILENAME = {"id": "android:id/title", "class_name": "android.widget.EditText"}


def _downloads(open_roots: tuple[Step, ...] = _SHOW_ROOTS) -> tuple[Step, ...]:
    # The picker remembers its folder. A Downloads toolbar can be visible behind
    # the drawer, so only the roots list tells us whether the drawer is open.
    return (
        if_absent(id=_ROOTS, steps=open_roots),
        wait(id=_ROOTS),
        sleep(1),  # Rows move while the drawer slides in, even after they match.
        wait(id=_ROOTS),
        tap(text="Downloads", id="android:id/title"),
        wait(id=_ROOTS, absent=True),
    )


def pick_download(
    name: str = "{{artifact}}", *, open_roots: tuple[Step, ...] = _SHOW_ROOTS
) -> tuple[Step, ...]:
    # Search can include other folders. Match only the exact row in Downloads.
    return (*_downloads(open_roots), *scroll_and_tap(times=8, text=name, id="android:id/title"))


def export_to_downloads(**save: str) -> tuple[Step, ...]:
    """Name the export at the exact path the runner reserves and removes."""
    return (
        *_downloads(),
        wait(**_FILENAME),
        clear(**_FILENAME),
        type_text("{{artifact}}", **_FILENAME),
        wait(text="{{artifact}}", **_FILENAME),
        *tap_when_ready(**save),
        pull("/sdcard/Download/{{artifact}}", "{{artifact}}"),
    )
