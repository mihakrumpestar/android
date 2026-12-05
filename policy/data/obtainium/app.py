"""Obtainium: the installer, and the app list it exports."""

from urllib.parse import quote

from uiu.dsl import (
    app,
    assert_checked,
    if_absent,
    key,
    launch,
    pull,
    push,
    scroll,
    shell,
    sleep,
    tap,
    wait,
)

_EXPORT_FOLDER = "uiu-backup-tmp/obtainium"
_EXPORT_URI = "content://com.android.externalstorage.documents/tree/" + quote(
    f"primary:{_EXPORT_FOLDER}", safe=""
)

APP = app(
    package="dev.imranr.obtainium",
    install={
        "assets": {
            "arm64-v8a": "app-arm64-v8a-release.apk",
            "armeabi-v7a": "app-armeabi-v7a-release.apk",
            "universal": "app-release.apk",
            "x86_64": "app-x86_64-release.apk",
        },
        "checksum": "asset",
        "hint": "open Obtainium and import your export (Settings > Import/Export)",
        "release": "https://api.github.com/repos/ImranR98/Obtainium/releases/latest",
    },
    artifact="obtainium.json",
    backup=[
        # Refuse to tap Export unless the watched folder is the only SAF tree
        # Obtainium can write. The app can retain read access to old folders.
        shell(
            "grants=$(dumpsys activity -a -p {{package}} permissions) && "
            'printf "%s\\n" "$grants" | '
            f"awk -v tree='{_EXPORT_URI}' -v folder='{_EXPORT_FOLDER}' "
            "-v target='targetPkg={{package}}' '"
            "$1 ~ /^UriPermission[{]/ {"
            '  is_tree = index($2, "content://") == 1 && index($2, "/tree/") != 0; '
            "  trees += is_tree; "
            "  expected = ($2 == tree); owned = writable = 0 "
            "} "
            "is_tree { for (i = 1; i <= NF; i++) {"
            "  if ($i == target) owned = 1; "
            "  if ($i ~ /^mode=0x[0-3]$/) {"
            "    modes++; writable = ($i ~ /[23]$/); writers += writable "
            "  } "
            '  if (expected && owned && writable && $i == "persisted=0x3") allowed++ '
            "}} "
            "END { if (trees != modes || writers != 1 || allowed != 1) {"
            '  print "Obtainium backup requires " folder " as its only writable export folder"; '
            "  exit 1 "
            "}}'"
        ),
        key("KEYCODE_HOME"),
        launch("dev.imranr.obtainium/.MainActivity", clear=True),
        wait(desc="Settings"),
        tap(desc="Settings"),
        wait(desc="Import/export", class_name="android.widget.Button"),
        tap(desc="Import/export", class_name="android.widget.Button"),
        wait(desc="Obtainium export", class_name="android.widget.Button"),
        # A partial export can erase the private overlay. Require a full manual
        # export without changing any persisted settings.
        wait(text="All"),
        assert_checked(
            False, desc="Automatically export on changes", class_name="android.widget.Switch"
        ),
        assert_checked(
            False, desc="Export installed apps only", class_name="android.widget.Switch"
        ),
        tap(desc="Obtainium export", class_name="android.widget.Button"),
        wait(desc="Continue"),
        tap(desc="Continue"),
        pull(
            # Match timestamped manual exports, not the -auto suffix.
            f"/sdcard/{_EXPORT_FOLDER}/obtainium-export-????-??-??T??-??-??.[0-9]*[0-9].json",
            "{{artifact}}",
            newest=True,
        ),
    ],
    restore=[
        key("KEYCODE_HOME"),
        push("{{artifact}}", "/sdcard/Download/{{artifact}}"),
        # A push writes the file but no MediaStore row, and the picker lists
        # folders from the store, so the volume is rescanned first.
        shell("content call --uri content://media --method scan_volume --arg external_primary"),
        launch("dev.imranr.obtainium/.MainActivity", clear=True),
        wait(desc="Settings", timeout=30),
        tap(desc="Settings"),
        wait(desc="Import/export", class_name="android.widget.Button"),
        tap(desc="Import/export", class_name="android.widget.Button"),
        wait(desc="Obtainium import", class_name="android.widget.Button"),
        tap(desc="Obtainium import", class_name="android.widget.Button"),
        # The picker opens at the last used folder and keeps a search box open
        # between runs, so the walk goes through the roots list to Download.
        sleep(2),
        tap(desc="Show roots"),
        sleep(1),
        if_absent(text="Downloads", steps=[tap(desc="Show roots"), sleep(1)]),
        wait(text="Downloads"),
        tap(text="Downloads"),
        sleep(1),
        if_absent(
            text_contains="{{artifact}}",
            steps=[scroll("down", times=8, until={"text_contains": "{{artifact}}"})],
        ),
        tap(id="android:id/title", text_contains="{{artifact}}"),
        wait(desc="Continue", timeout=20),
        tap(desc="Continue"),
        sleep(3),
    ],
    omit=[
        "appVersion",
        "exportedAt",
        "settings.exportDir",
        "settings.lastCompletedBGCheckTime",
        "settings.updateHealthFilteredReleasesCount",
        "apps.lastUpdateCheck",
        "apps.latestVersionChangedAt",
        "apps.installedVersion",
        "apps.releaseDate",
        "apps.releaseUrl",
        "apps.otherAssetUrls",
        "apps.apkSizeBytes",
        "apps.changeLog",
        "apps.consecutiveFailedChecks",
        "apps.newerReleasesFilteredOut",
        "apps.updateHealthDismissedVersion",
        "apps.isArchived",
        "apps.pendingRepoRenameUrl",
    ],
    private="private.json",
    sort=["apps"],
)
