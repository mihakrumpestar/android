"""Command output and safety ordering against an offline device and profile store."""

from __future__ import annotations

import io
import json
from collections.abc import Mapping
from dataclasses import replace
from types import SimpleNamespace

import pytest

from androidctl import apps, commands, dispatch, profile, profile_commands, ratings, snapshots
from androidctl.adb import ShellResult
from androidctl.commands import CommandError
from androidctl.profile import Entry, SnapshotEntry, State

ABI_QUERY = "getprop ro.product.cpu.abilist"
HOME_QUERY = (
    "cmd package query-activities --components "
    "-a android.intent.action.MAIN -c android.intent.category.HOME"
)


def success(output: str = "") -> ShellResult:
    return ShellResult(0, output, "")


@pytest.fixture
def out():
    return io.StringIO()


class FakeAdb:
    """A device whose replies are keyed by the exact command string."""

    serial = "SERIAL"

    def __init__(
        self,
        reads: dict[str, str] | None = None,
        shells: Mapping[str, ShellResult | list[ShellResult]] | None = None,
    ):
        self.reads = dict(reads or {})
        self.shells = dict(shells or {})
        self.calls: list[tuple[str, str]] = []
        self.runs: list[tuple[str, ...]] = []

    def read(self, command: str) -> str:
        self.calls.append(("read", command))
        return self.reads[command]

    def shell(self, command: str) -> ShellResult:
        self.calls.append(("shell", command))
        reply = self.shells.get(command, success())
        if isinstance(reply, list):
            # A sequence models one command that changes its answer, like pidof.
            return reply.pop(0) if len(reply) > 1 else reply[0]
        return reply

    def run(self, *args: str) -> str:
        self.runs.append(args)
        return ""


def states_reads(*, enabled=("com.a", "com.b"), disabled=("com.c",)):
    def packages(names):
        return "".join(f"package:{name}\n" for name in names)

    return {
        "pm list packages -e": packages(enabled),
        "pm list packages -d": packages(disabled),
        "pm list packages --user 0": packages((*enabled, *disabled)),
    }


def roles_shells(holder: str) -> dict[str, ShellResult]:
    # Other roles get the device's default empty reply.
    return {"cmd role get-role-holders android.app.role.HOME": success(holder + "\n")}


@pytest.fixture
def report_device():
    reads = states_reads()
    reads["dumpsys package"] = """Packages:
  Package [com.a] (2f3a1b):
    userId=10123
    sharedUser=SharedUserSetting{abc android.uid.system/1000}
    targetSdk=37
  Package [com.b] (3a4b5c):
    targetSdk=30
"""
    reads["pm list packages -f"] = (
        "package:/system/priv-app/A/A.apk=com.a\npackage:/data/app/~~x==/B/base.apk=com.b\n"
    )
    return FakeAdb(reads, roles_shells("com.launcher"))


@pytest.fixture(autouse=True)
def offline_ratings(monkeypatch):
    monkeypatch.setattr(
        ratings, "load_ratings", lambda state: ratings.Ratings({}, "cache", "offline")
    )


@pytest.mark.parametrize(
    "enabled_only, packages", [(False, ["com.a", "com.b", "com.c"]), (True, ["com.a", "com.b"])]
)
def test_sorted_report_marks_missing_facts_with_dashes(report_device, out, enabled_only, packages):
    assert commands.report(report_device, enabled_only=enabled_only, out=out) == 0
    text = out.getvalue()
    assert f"# SERIAL: {len(packages)} shown, 2 enabled" in text
    assert "# ratings: cache (offline) (main)" in text
    rows = [line for line in text.splitlines() if line.startswith(("enabled", "disabled"))]
    assert [line.split()[-1] for line in rows] == packages
    assert "android.uid.system" in rows[0]
    assert "-" in rows[1].split()


def test_report_json_uses_the_agent_field_names_and_omits_empty_ones(report_device, out):
    commands.report(report_device, as_json=True, out=out)
    rows = json.loads(out.getvalue())

    assert [row["pkg"] for row in rows] == ["com.a", "com.b", "com.c"]
    assert rows[0]["shared_user"] == "android.uid.system"
    assert rows[0]["target_sdk"] == 37
    assert rows[0]["tier"] == "system/priv-app"
    assert "shared_user" not in rows[1]
    assert rows[1]["target_sdk"] == 30
    assert "rating" not in rows[2]


def health_device(enabled, disabled, home, keyboard):
    replies = {
        **roles_shells(home),
        HOME_QUERY: success("com.a/.Main\n"),
        "settings get secure default_input_method": success(f"{keyboard}/.Ime\n"),
        "getprop sys.boot_completed": success("1\n"),
    }
    return FakeAdb(states_reads(enabled=enabled, disabled=disabled), replies)


def test_health_reports_each_check_and_fails_on_a_problem(out):
    device = health_device(["com.a"], ["com.c"], home="com.c", keyboard="com.c")
    device.shells["logcat -d -b crash"] = success("FATAL EXCEPTION\n")
    with pytest.raises(CommandError, match="health check failed"):
        commands.health(device, out=out)
    text = out.getvalue()
    assert "launcher   com.a" in text
    assert "keyboard   com.c" in text
    assert "crashes    1" in text
    assert "default keyboard com.c is disabled" in text
    assert "HOME role is held by disabled com.c" in text


def test_health_says_ok_when_every_check_passes(out):
    device = health_device(["com.a", "com.b"], [], home="com.a", keyboard="com.b")
    assert commands.health(device, out=out) == 0
    assert out.getvalue().rstrip().endswith("ok")


def test_disable_preview_shows_absent_skipped_and_would(tmp_path, report_device, out):
    packages = ["com.a", "com.c", "com.missing"]
    assert commands.disable(report_device, packages, tmp_path, dry_run=True, out=out) == 0
    text = out.getvalue()
    assert "absent    com.missing  not installed" in text
    assert "skipped   com.c  already disabled" in text
    assert "would     pm disable-user --user 0 com.a  [shares android.uid.system]" in text
    assert "snapshot:" not in text
    assert not (tmp_path / "snapshots").exists()


def test_disable_snapshots_before_writing_and_reports_refusal(tmp_path, report_device, out):
    refusal = ShellResult(255, "", "Failure [not allowed]")
    report_device.shells["pm disable-user --user 0 com.a"] = refusal
    with pytest.raises(CommandError, match="1 of 1 did not disable"):
        commands.disable(report_device, ["com.a"], tmp_path, out=out)

    text = out.getvalue()
    assert text.startswith("snapshot: ")
    assert "FAILED    com.a  Failure [not allowed]" in text
    assert len(list((tmp_path / "snapshots").glob("*.json"))) == 1


def test_disable_refuses_a_bad_package_before_touching_the_device(tmp_path):
    device = FakeAdb()
    with pytest.raises(CommandError, match="not a package name"):
        commands.disable(device, ["com.a;rm -rf /"], tmp_path)
    assert device.calls == []


def test_noop_disable_keeps_the_last_useful_snapshot(tmp_path, out):
    previous = snapshots.write_package_snapshot(tmp_path, "SERIAL", {"com.c": "enabled"})
    device = FakeAdb(states_reads())
    assert commands.disable(device, ["com.c", "com.missing"], tmp_path, out=out) == 0
    assert "snapshot:" not in out.getvalue()
    assert snapshots.newest_package_snapshot(tmp_path, "SERIAL") == previous
    assert commands.restore_packages(device, tmp_path, out=out) == 0
    assert ("shell", "pm enable --user 0 com.c") in device.calls


def test_restore_only_reenables_packages_disabled_since_snapshot(tmp_path, out):
    path = snapshots.write_package_snapshot(
        tmp_path, "SERIAL", {"a": "enabled", "b": "enabled", "c": "disabled"}
    )
    device = FakeAdb(states_reads(enabled=("b",), disabled=("a", "c")))
    assert commands.restore_packages(device, tmp_path, dry_run=True, out=out) == 0
    text = out.getvalue()
    assert f"snapshot {path.name}" in text
    assert "would     pm enable --user 0 a" in text
    assert "pm enable --user 0 b" not in text
    assert "pm enable --user 0 c" not in text


def test_package_restore_refuses_another_devices_snapshot(tmp_path):
    path = snapshots.write_package_snapshot(tmp_path, "OTHER", {"a": "enabled"})
    with pytest.raises(CommandError, match="snapshot is for OTHER"):
        commands.restore_packages(FakeAdb(), tmp_path, from_path=path)


def test_disable_reports_the_device_message_on_success(tmp_path, report_device, out):
    report_device.shells["pm disable-user --user 0 com.a"] = success(
        "Package com.a new state: disabled"
    )
    assert commands.disable(report_device, ["com.a"], tmp_path, out=out) == 0
    assert "ok        com.a  Package com.a new state: disabled" in out.getvalue()


def test_package_restore_actual_enables_and_reports_failures(tmp_path, out):
    snapshots.write_package_snapshot(tmp_path, "SERIAL", {"a": "enabled", "b": "enabled"})
    device = FakeAdb(states_reads(enabled=(), disabled=("a", "b")))
    device.shells["pm enable --user 0 a"] = success("Package a new state: enabled")
    device.shells["pm enable --user 0 b"] = ShellResult(255, "", "Failure [not allowed]")
    with pytest.raises(CommandError, match="1 of 2 did not re-enable"):
        commands.restore_packages(device, tmp_path, out=out)
    assert "ok        a  Package a new state: enabled" in out.getvalue()
    assert "FAILED    b  Failure [not allowed]" in out.getvalue()


class FakeStore:
    """A profile store that keeps its values in memory."""

    def __init__(self):
        self.current: dict[str, tuple[str, State]] = {}
        self.writes: list[tuple[str, str]] = []

    def read(self, device, entry) -> tuple[str, State]:
        return self.current.get(profile.key(entry), ("", State.UNSET))

    def write(self, device, entry) -> tuple[bool, str]:
        key = profile.key(entry)
        self.current[key] = entry.value, State.EXPLICIT
        self.writes.append((key, entry.value))
        return True, ""

    def reset(self, device, entry) -> tuple[bool, str]:
        self.current.pop(profile.key(entry), None)
        return True, ""


@pytest.fixture
def files(tmp_path):
    path = tmp_path / "profile.conf"
    path.write_text('[system]\na = "1"   # first\nb = "2"   # second\n')
    return [str(path)]


@pytest.fixture
def device():
    return FakeAdb({"pm list packages --user 0": ""})


@pytest.fixture
def store(monkeypatch):
    store = FakeStore()
    monkeypatch.setattr(profile, "store_for", lambda entry: store)
    monkeypatch.setattr(profile, "section_store", lambda namespace: store)
    return store


def test_apply_preview_marks_same_and_would_without_writes(tmp_path, device, files, store, out):
    store.current["system/a"] = "1", State.EXPLICIT
    assert commands.apply(device, files, tmp_path, out=out) == 0
    text = out.getvalue()
    assert "  same   system/a = 1  (first)" in text
    assert "  would  system/b = 2  (second)" in text
    assert "dry run; re-run with --yes to write" in text
    assert store.writes == []


def test_apply_and_verify_use_only_preselected_entries(tmp_path, monkeypatch, device, store):
    monkeypatch.setattr(commands, "load_policy", lambda *args: pytest.fail("unexpected reload"))
    entries = [Entry("system", "b", "2")]
    assert commands.apply(device, state=tmp_path, entries=entries, yes=True) == 0
    assert store.writes == [("system/b", "2")]
    assert commands.verify(device, entries=entries) == 0
    assert commands.verify(device, entries=[]) == 0


def test_read_current_separates_missing_packages_without_reading_their_entries():
    device = FakeAdb({**states_reads(), "settings get system a": "1\n"})
    entries = [Entry("system", "a"), Entry("locale", "com.missing")]
    current, skipped = profile_commands.read_current(device, entries)
    assert current == {"system/a": ("1", State.EXPLICIT)}
    assert skipped == {"locale/com.missing": "com.missing"}


def test_verify_detects_and_apply_snapshots_the_entire_multiline_setting(tmp_path):
    entries = [Entry("secure", "one", "first"), Entry("secure", "other", "second")]
    first, other = "settings get secure one", "settings get secure other"
    device = FakeAdb(
        {
            **states_reads(),
            "settings list secure": "one=first\nother=second\n",
            f"{first} && echo __androidctl_bulk_mark__ && {other}": (
                "first\nother=second\n__androidctl_bulk_mark__\nnull\n"
            ),
            # Individual readbacks after the writes.
            first: "first\n",
            other: "second\n",
        }
    )
    with pytest.raises(CommandError, match="2 entr"):
        commands.verify(device, entries=entries)
    assert commands.apply(device, state=tmp_path, entries=entries, yes=True) == 0
    snapshot = snapshots.read_profile_snapshot(next((tmp_path / "profile").glob("*.json")))
    assert snapshot.before() == {
        "secure/one": SnapshotEntry(State.EXPLICIT, "first\nother=second"),
        "secure/other": SnapshotEntry(State.UNSET),
    }


def test_apply_snapshots_and_reads_back_only_changes(tmp_path, device, files, store, out):
    store.current["system/a"] = "1", State.EXPLICIT
    assert commands.apply(device, files, tmp_path, yes=True, out=out) == 0
    assert store.writes == [("system/b", "2")]
    snapshot = snapshots.read_profile_snapshot(next((tmp_path / "profile").glob("*.json")))
    assert set(snapshot.before()) == {"system/b"}
    assert "applied 1 entries" in out.getvalue()


def test_noop_apply_skips_the_snapshot(tmp_path, device, files, store, out):
    store.current = {"system/a": ("1", State.EXPLICIT), "system/b": ("2", State.EXPLICIT)}
    assert commands.apply(device, files, tmp_path, yes=True, out=out) == 0
    assert "nothing to do" in out.getvalue()
    assert not (tmp_path / "profile").exists()


def test_verify_reports_ok_unset_and_drift(device, files, store, out):
    store.current["system/a"] = "1", State.EXPLICIT
    with pytest.raises(CommandError, match="1 entr"):
        commands.verify(device, files, out=out)
    text = out.getvalue()
    assert "  ok      system/a = 1" in text
    assert '  unset   system/b (want "2")' in text


def test_load_profiles_refuses_a_key_declared_twice(tmp_path):
    first = tmp_path / "one.conf"
    second = tmp_path / "two.conf"
    first.write_text('[system]\na = "1"   # one\n')
    second.write_text('[system]\na = "2"   # two\n')
    with pytest.raises(CommandError, match="also declared"):
        commands.load_profiles([str(first), str(second)])


def test_revert_writes_explicit_values_resets_implicit_and_unsets_missing(tmp_path, store, out):
    store.current = {
        "system/a": ("9", State.EXPLICIT),
        "system/b": ("9", State.IMPLICIT),
        "system/c": ("9", State.EXPLICIT),
    }
    before = {
        "system/a": SnapshotEntry(State.EXPLICIT, "1"),
        "system/b": SnapshotEntry(State.IMPLICIT, "5"),
        "system/c": SnapshotEntry(State.UNSET),
    }
    path = snapshots.write_profile_snapshot(tmp_path, "SERIAL", before)
    assert commands.revert(FakeAdb(), tmp_path, from_path=path, out=out) == 0
    text = out.getvalue()
    assert "  restore system/a = 1" in text
    assert "  reset   system/b (was 5)" in text
    assert "  unset   system/c" in text
    assert "reverted 3 entr(ies)" in text
    assert store.writes == [("system/a", "1")]


@pytest.mark.parametrize("error", ["", "bad key in the store"], ids=["ignored", "read-error"])
def test_apply_counts_failed_readback(tmp_path, monkeypatch, device, files, store, out, error):
    store.current["system/a"] = "1", State.EXPLICIT
    if not error:
        store.current["system/b"] = "9", State.EXPLICIT
    read = store.read

    def failed_readback(device, entry):
        if store.writes and profile.key(entry) == "system/b":
            if error:
                raise profile.ProfileError(error)
            return "9", State.EXPLICIT
        return read(device, entry)

    monkeypatch.setattr(store, "read", failed_readback)
    err = io.StringIO()
    with pytest.raises(CommandError, match="1 of 1 writes did not take effect"):
        commands.apply(device, files, tmp_path, yes=True, out=out, err=err)
    assert f"IGNORED system/b  {error}" in err.getvalue()


def test_revert_reports_a_failed_write(tmp_path, monkeypatch, store):
    monkeypatch.setattr(store, "write", lambda device, entry: (False, "read-only store"))
    before = {"system/a": SnapshotEntry(State.EXPLICIT, "1")}
    path = snapshots.write_profile_snapshot(tmp_path, "SERIAL", before)
    err = io.StringIO()
    with pytest.raises(CommandError, match="1 of 1 could not be restored"):
        commands.revert(FakeAdb(), tmp_path, from_path=path, err=err)
    assert "FAILED  system/a  read-only store" in err.getvalue()


def test_revert_counts_failed_resets_and_continues_to_device_config(tmp_path, out):
    before = {
        "appops/com.a:CAMERA": SnapshotEntry(State.IMPLICIT, "allow"),
        "system/a": SnapshotEntry(State.UNSET),
        "telephony/b": SnapshotEntry(State.UNSET),
    }
    snapshots.write_profile_snapshot(tmp_path, "SERIAL", before)
    device = FakeAdb(
        {"cmd device_config get telephony b": "null\n"},
        {
            "cmd appops set com.a CAMERA default": ShellResult(1, "", "op refused"),
            "settings delete system a": ShellResult(1, "", "delete refused"),
        },
    )
    err = io.StringIO()
    with pytest.raises(CommandError, match="2 of 3 could not be restored"):
        commands.revert(device, tmp_path, out=out, err=err)
    assert "FAILED  appops/com.a:CAMERA  op refused" in err.getvalue()
    assert "FAILED  system/a  delete refused" in err.getvalue()
    assert "unset   telephony/b" in out.getvalue()
    assert ("shell", "cmd device_config delete telephony b") in device.calls


DEMO = apps.AppSpec(
    name="demo",
    package="com.example.demo",
    release="https://example.invalid/release",
    assets={"arm64-v8a": "app-arm64-v8a-release.apk", "universal": "app-release.apk"},
    checksum="asset",
)
TWO = replace(DEMO, name="two", package="com.example.two", assets={"universal": "two.apk"})
SHIZUKU = apps.AppSpec(
    name="shizuku",
    package="moe.shizuku.privileged.api",
    release=DEMO.release,
    assets={"universal": "shizuku-next.apk"},
    checksum="digest",
    start=apps.StartSpec("libshizuku.so", "shizuku_server"),
)


def mock_release(monkeypatch, spec, filename):
    asset = apps.Asset(spec.assets["arm64-v8a"], f"https://x/{filename}", 10)
    checksum = apps.Asset(asset.name + ".sha256", asset.url + ".sha256", 64)
    release = apps.Release("v1.2.3", (asset, checksum))
    monkeypatch.setattr(apps, "latest_release", lambda spec: release)
    monkeypatch.setattr(apps, "expected_hash", lambda spec, release, apk: "a" * 64)


def test_install_preview_verifies_asset_without_downloading(monkeypatch, tmp_path, out):
    mock_release(monkeypatch, DEMO, "app.apk")
    monkeypatch.setattr(apps, "download", lambda *args: pytest.fail("unexpected download"))
    device = FakeAdb(shells={ABI_QUERY: success("arm64-v8a,armeabi-v7a\n")})
    assert commands.install_app(device, DEMO, tmp_path, dry_run=True, out=out) == 0
    text = out.getvalue()
    assert "v1.2.3 app-arm64-v8a-release.apk" in text
    assert "sha256 " + "a" * 64 in text
    assert "dry run" in text
    assert device.runs == []


def mock_install(monkeypatch, apk, spec, enabled):
    mock_release(monkeypatch, spec, apk.name)
    apk.write_bytes(b"apk")
    monkeypatch.setattr(apps, "download", lambda asset, want, where: apk)
    reads = states_reads(enabled=enabled, disabled=())
    return FakeAdb(reads, {ABI_QUERY: success("arm64-v8a\n")})


def test_install_runs_adb_and_checks_the_package_is_enabled(monkeypatch, tmp_path, out):
    spec = replace(TWO, assets={"arm64-v8a": "two-arm64.apk", "universal": "two.apk"})
    apk = tmp_path / "two.apk"
    device = mock_install(monkeypatch, apk, spec, enabled=["com.example.two"])
    assert commands.install_app(device, spec, tmp_path, out=out) == 0
    assert device.runs == [("install", "-r", str(apk))]
    assert "installed com.example.two" in out.getvalue()


def test_install_refuses_a_successful_install_that_is_not_enabled(monkeypatch, tmp_path, out):
    device = mock_install(monkeypatch, tmp_path / "app.apk", DEMO, enabled=[])
    with pytest.raises(CommandError, match="not enabled"):
        commands.install_app(device, DEMO, tmp_path, out=out)


APP_DIR = "/data/app/~~h==/moe.shizuku.privileged.api-x=="
STARTER = f"{APP_DIR}/lib/arm64/libshizuku.so"
LS_STARTER = f"ls {STARTER}"


def start_device(*, pidof: ShellResult | list[ShellResult], library: str = "") -> FakeAdb:
    shells: dict[str, ShellResult | list[ShellResult]] = {
        "pidof shizuku_server": pidof,
        "pm path moe.shizuku.privileged.api": success(f"package:{APP_DIR}/base.apk\n"),
        ABI_QUERY: success("arm64-v8a,armeabi-v7a\n"),
    }
    if library:
        shells[LS_STARTER] = success(library + "\n")
    return FakeAdb(shells=shells)


@pytest.mark.parametrize(
    "pidof", [success("4242\n"), [success("15129\n"), success("4242\n")]], ids=["new", "replace"]
)
def test_starter_runs_even_for_an_already_running_process(pidof, out):
    device = start_device(pidof=pidof, library=STARTER)
    commands.start_app(device, SHIZUKU, out=out)
    assert ("shell", LS_STARTER) in device.calls
    assert ("shell", STARTER) in device.calls
    assert "started   shizuku (shizuku_server)" in out.getvalue()


def test_start_app_reports_a_missing_library(out):
    with pytest.raises(CommandError, match="could not find libshizuku.so"):
        commands.start_app(start_device(pidof=success()), SHIZUKU, out=out)


def test_start_app_times_out_without_sleeping(monkeypatch, out):
    def no_sleep(seconds):
        raise AssertionError("timeout=0 must fail without sleeping")

    clock = SimpleNamespace(monotonic=commands.time.monotonic, sleep=no_sleep)
    monkeypatch.setattr(commands, "time", clock)
    device = start_device(pidof=success(), library=STARTER)
    with pytest.raises(CommandError, match="is not running"):
        commands.start_app(device, SHIZUKU, out=out, timeout=0)


def test_init_installs_then_starts_each_spec_in_order(monkeypatch, out):
    calls: list[tuple[str, str]] = []

    def install(device, spec, state, **kwargs):
        calls.append(("install", spec.name))
        return 0

    def start(device, spec, **kwargs):
        calls.append(("start", spec.name))

    monkeypatch.setattr(commands, "install_app", install)
    monkeypatch.setattr(commands, "start_app", start)
    assert commands.init_device(FakeAdb(), [DEMO, TWO], "state", out=out) == 0
    assert calls == [("install", "demo"), ("start", "demo"), ("install", "two"), ("start", "two")]


def test_init_dry_run_starts_nothing(monkeypatch):
    started: list[apps.AppSpec] = []
    monkeypatch.setattr(commands, "install_app", lambda device, spec, state, **kwargs: 0)
    monkeypatch.setattr(commands, "start_app", lambda device, spec, **kwargs: started.append(spec))

    assert commands.init_device(FakeAdb(), [DEMO], "state", dry_run=True) == 0
    assert started == []


def test_the_bootstrap_list_names_apps_that_load():
    packages = dispatch._packages(commands.INIT_FILE)
    assert packages == ["moe.shizuku.privileged.api", "dev.imranr.obtainium"]
    assert [apps.load(package).name for package in packages] == ["shizuku", "obtainium"]


def test_restore_refuses_a_snapshot_package_name_that_is_not_a_package(tmp_path):
    path = tmp_path / "snapshots" / "20260101T000000Z-SERIAL.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"created": "x", "serial": "SERIAL", "packages": {"com.a;reboot": "enabled"}}')
    device = FakeAdb(states_reads(enabled=(), disabled=("com.a;reboot",)))
    with pytest.raises(CommandError, match="not a package name"):
        commands.restore_packages(device, tmp_path, from_path=path)


def test_a_profile_that_is_not_utf8_is_a_clean_error(tmp_path):
    path = tmp_path / "bad.conf"
    path.write_bytes(b'[system]\na = "\xff"   # bad\n')
    with pytest.raises(CommandError, match="not UTF-8"):
        commands.load_profiles([str(path)])


def test_revert_continues_when_a_reset_readback_fails(tmp_path, monkeypatch, store, out):
    read = store.read

    def broken_reset(device, entry):
        if profile.key(entry) == "system/a":
            raise profile.ProfileError("device offline")
        return read(device, entry)

    monkeypatch.setattr(store, "read", broken_reset)
    store.current["system/b"] = "9", State.EXPLICIT
    before = {
        "system/a": SnapshotEntry(State.IMPLICIT, "5"),
        "system/b": SnapshotEntry(State.EXPLICIT, "2"),
    }
    path = snapshots.write_profile_snapshot(tmp_path, "SERIAL", before)
    err = io.StringIO()
    with pytest.raises(CommandError, match="1 of 2 could not be restored"):
        commands.revert(FakeAdb(), tmp_path, from_path=path, out=out, err=err)
    assert "FAILED  system/a  device offline" in err.getvalue()
    assert "restore system/b = 2" in out.getvalue()


def test_revert_reports_an_empty_namespace_and_continues(tmp_path, monkeypatch, store, out):
    store.current["secure/b"] = "9", State.EXPLICIT
    monkeypatch.setattr(profile, "section_store", lambda namespace: store if namespace else None)
    before = {
        "/secure/a": SnapshotEntry(State.EXPLICIT, "1"),
        "secure/b": SnapshotEntry(State.EXPLICIT, "2"),
    }
    path = snapshots.write_profile_snapshot(tmp_path, "SERIAL", before)
    err = io.StringIO()
    with pytest.raises(CommandError, match="1 of 2 could not be restored"):
        commands.revert(FakeAdb(), tmp_path, from_path=path, out=out, err=err)
    assert "FAILED  /secure/a  unknown section []" in err.getvalue()
    assert "restore secure/b = 2" in out.getvalue()


def test_a_starter_path_may_hold_the_app_directory_hash_padding():
    assert commands._starter_path(STARTER, "libshizuku.so")


@pytest.mark.parametrize(
    "candidate", ["/data/app/x;reboot/libshizuku.so", "/data/app/../libshizuku.so"]
)
def test_a_starter_path_with_shell_syntax_is_refused(candidate):
    assert not commands._starter_path(candidate, "libshizuku.so")
