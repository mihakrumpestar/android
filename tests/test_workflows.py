"""Exercise committed walks with synthetic files and DocumentsUI screens."""

import io
import zipfile
from dataclasses import replace

import pytest
from support import REPO, FakeDevice, screen, xml_node, xml_screen

from uiu import runner, spec

TITLE = "android:id/title"
BUTTON = "android.widget.Button"
ROOTS = "com.google.android.documentsui:id/roots_list"


def walk(app, tmp_path):
    recipe = spec.parse(REPO / "policy/data" / app / "app.py").recipe
    assert recipe is not None
    # Exercise the actual walks without opening any real payload or overlay.
    return replace(recipe.with_data_dir(tmp_path), dir=tmp_path, private=[], private_file="")


def screens(*labels, **attrs):
    return [screen(label, **attrs) for label in labels]


YAM = [screen(id="eu.ottop.yamlauncher:id/textClock"), screen("Set Default Home")]
ROUND_SYNC = [screen(desc="Navigate up"), screen("Settings")]
PICKER = screen(desc="Show roots")
DRAWER = xml_screen(
    xml_node(text="Downloads", bounds="[0,0,100,100]"),  # toolbar behind the drawer
    xml_node(id=ROOTS),
    xml_node(text="Downloads", id=TITLE, bounds="[0,100,100,200]"),
)


@pytest.mark.parametrize(
    ("app", "before", "after"),
    [
        ("yamlauncher", [*YAM, screen("Restore")], []),
        ("roundsync", [*ROUND_SYNC, screen("Import config"), screen("Continue")], []),
        (
            "obtainium",
            [
                screen(desc="Settings"),
                screen(desc="Import/export", cls=BUTTON),
                screen(desc="Obtainium import", cls=BUTTON),
            ],
            [screen(desc="Continue", bounds="[0,400,100,500]")],
        ),
        (
            "heliboard",
            screens("Advanced", "Backup and restore", "Restore"),
            [screen("Backup and restore")],
        ),
        (
            "x",
            screens("Backup and restore", "Import Piko settings", id=TITLE),
            [screen("OK", id="android:id/button1")],
        ),
        (
            "youtube",
            [
                screen(desc="You"),
                screen(desc="You"),
                screen(desc="Settings"),
                *screens("Settings", "Miscellaneous", "Import / Export", id=TITLE),
                screen("Import from file"),
            ],
            screens("Save", "Restart"),
        ),
        (
            "osmand",
            [
                screen(desc="Back to menu"),
                *screens("Settings", "Import/export", "Import from file"),
            ],
            screens("Settings", "My Places", "Resources", "Continue", "Replace all", "Restart"),
        ),
    ],
)
def test_import_picks_exact_download_even_when_old_copy_is_first(
    app, before, after, tmp_path, ui_clock
):
    recipe = walk(app, tmp_path)
    name = recipe.artifact or {"x": "x-piko.json", "youtube": "youtube-revanced.json"}[app]
    (tmp_path / name).write_bytes(b"fixture")
    files = xml_screen(
        xml_node(text="old-" + name, id=TITLE, bounds="[0,200,100,300]"),
        xml_node(text=name, id=TITLE, bounds="[0,300,100,400]"),
    )
    background = screen("Downloads", id=TITLE, bounds="[0,600,100,700]")
    device = FakeDevice([*before, PICKER, background, DRAWER, DRAWER, files, *after])

    runner.run(device, recipe, recipe.restore or recipe.setup)

    assert device.pushed == [(f"/sdcard/Download/{name}", b"fixture")]
    assert (50, 650) not in device.taps
    assert (50, 150) in device.taps
    assert (50, 250) not in device.taps
    assert (50, 350) in device.taps
    if app == "obtainium":
        assert device.taps[-1] == (50, 450)
    if app != "yamlauncher":  # Yam scrolls through its own settings.
        assert not device.swipes
    assert not device.sizes


def test_open_drawer_hides_a_file_and_only_exact_title_ends_scroll(tmp_path, ui_clock):
    recipe = walk("yamlauncher", tmp_path)
    name = recipe.artifact
    (tmp_path / name).write_bytes(b"fixture")
    behind = xml_screen(
        xml_node(id=ROOTS),
        xml_node(id=TITLE, text=name, bounds="[0,600,100,700]"),
    )
    device = FakeDevice(
        [
            *YAM,
            screen("Restore"),
            DRAWER,
            DRAWER,
            behind,
            screen("old-" + name, id=TITLE),
            screen(name, id="android:id/summary"),
            screen(name, id=TITLE, bounds="[0,300,100,400]"),
        ]
    )

    runner.run(device, recipe, recipe.restore)

    assert (50, 650) not in device.taps
    assert device.taps[-1] == (50, 350)


@pytest.mark.parametrize(
    ("app", "before", "save"),
    [
        ("yamlauncher", [*YAM, screen("Backup")], xml_node(id="android:id/button1")),
        ("roundsync", [*ROUND_SYNC, screen("Export config")], xml_node(text="SAVE")),
    ],
)
def test_backup_names_and_pulls_the_reserved_download(app, before, save, tmp_path, ui_clock):
    recipe = walk(app, tmp_path)
    field = {"id": TITLE, "cls": "android.widget.EditText", "bounds": "[0,200,100,300]"}
    device = FakeDevice(
        [
            *before,
            PICKER,
            DRAWER,
            DRAWER,
            screen("suggested", **field),
            screen(**field),
            xml_screen(xml_node(text=recipe.artifact, **field), save),
        ]
    )
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as file:
        file.writestr("rclone.conf", b"fixture")
    device.pull_body = archive.getvalue() if app == "roundsync" else b'{"data": {}}'

    runner.run(device, recipe, recipe.backup)

    assert device.cleared == 1
    assert device.texts == [recipe.artifact]
    assert device.taps[-1] == (50, 50)
    assert [path for path, _ in device.pulls] == ["/sdcard/Download/" + recipe.artifact]
    assert recipe.artifact_path().read_bytes() == device.pull_body
    assert not device.sizes
