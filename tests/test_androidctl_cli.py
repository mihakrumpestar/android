"""The androidctl CLI: flags, defaults, error mapping and the profile preflight."""

from __future__ import annotations

import io
import sys

import pytest

from androidctl import apps, cli, commands, dispatch, profile


def test_serial_is_accepted_before_and_after_the_subcommand():
    before = cli.build_parser().parse_args(["--serial", "A", "report"])
    after = cli.build_parser().parse_args(["report", "--serial", "B"])
    assert before.serial == "A"
    assert after.serial == "B"


def test_files_are_none_by_default_and_split_on_commas_when_given():
    assert dispatch._files(None) is None
    assert dispatch._files([]) is None
    assert dispatch._files(["a,b", "c"]) == ["a", "b", "c"]


def test_packages_come_from_a_file_or_stdin(tmp_path, monkeypatch):
    path = tmp_path / "packages.txt"
    path.write_text("# comment\ncom.a\n\ncom.b\n")
    assert dispatch._packages(str(path)) == ["com.a", "com.b"]

    monkeypatch.setattr(sys, "stdin", io.StringIO("com.c\n# skip\ncom.d\n"))
    assert dispatch._packages(None) == ["com.c", "com.d"]


@pytest.mark.parametrize(
    "command,fn,error",
    [
        ("report", "report", commands.CommandError("no snapshots for SERIAL")),
        ("apply", "load_policy", profile.ProfileError("line 2: unknown section [nope]")),
    ],
)
def test_command_error_prints_one_line_and_exits_one(monkeypatch, capsys, command, fn, error):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(dispatch, "Adb", lambda serial: object())
    monkeypatch.setattr(commands, fn, fail)
    assert cli.main([command, "--serial", "SERIAL"]) == 1
    stderr = capsys.readouterr().err
    assert stderr == f"androidctl: {error}\n"
    assert "Traceback" not in stderr


@pytest.fixture
def no_device(monkeypatch):
    monkeypatch.setattr(
        dispatch, "Adb", lambda serial: pytest.fail("opened device before preflight")
    )


@pytest.mark.parametrize(
    "argv,module,loader,error",
    [
        (["apply", "--serial", "SERIAL"], commands, "load_policy", profile.ProfileError),
        (["install", "dev.imranr.obtainium"], apps, "load", apps.AppError),
        (["init"], apps, "load_many", apps.AppError),
    ],
)
def test_validates_inputs_before_opening_device(
    no_device, monkeypatch, argv, module, loader, error
):
    def fail(*args, **kwargs):
        raise error("invalid input")

    monkeypatch.setattr(module, loader, fail)
    assert cli.main(argv) == 1


def test_a_parse_error_is_one_line_and_exit_two(capsys):
    with pytest.raises(SystemExit) as caught:
        cli.main(["nope"])
    assert caught.value.code == 2
    assert capsys.readouterr().err.startswith("androidctl: ")


@pytest.mark.parametrize("command", ["apply", "verify"])
def test_policy_is_loaded_once_before_opening_the_device(command, monkeypatch):
    policy = [profile.Entry("system", "one", "value", "reason")]
    calls = []

    def load(files):
        calls.append(("load", files))
        return policy

    def open_device(serial):
        calls.append(("open", serial))
        return object()

    def run(device, entries, *args, **kwargs):
        assert entries is policy
        calls.append(("run", command))
        return 0

    monkeypatch.setattr(dispatch, "Adb", open_device)
    monkeypatch.setattr(commands, "load_policy", load)
    monkeypatch.setattr(commands.profile_commands, command, run)

    assert cli.main([command, "--files", "a,b", "--files", "c", "--serial", "S"]) == 0
    assert calls == [("load", ["a", "b", "c"]), ("open", "S"), ("run", command)]


def spec(name, package, apk, checksum="asset"):
    return apps.AppSpec(
        name, package, f"https://example.invalid/{name}", {"universal": apk}, checksum
    )


def record_installs(monkeypatch, command):
    calls = []

    def install(device, loaded, state, **kwargs):
        calls.append((loaded, state, kwargs))
        return 0

    monkeypatch.setattr(dispatch, "Adb", lambda serial: object())
    monkeypatch.setattr(commands, command, install)
    return calls


def test_install_dispatches_the_loaded_spec(monkeypatch):
    installs = record_installs(monkeypatch, "install_app")
    demo = spec("demo", "com.example.demo", "app.apk")

    def load(package):
        assert package == demo.package
        return demo

    monkeypatch.setattr(apps, "load", load)
    assert cli.main(["install", "com.example.demo", "--asset", "app.apk", "--dry-run"]) == 0
    assert installs == [(demo, ".state", {"asset": "app.apk", "dry_run": True})]
    assert installs[0][0] is demo


def test_init_dispatches_the_specs(monkeypatch):
    installs = record_installs(monkeypatch, "init_device")
    specs = [
        spec("shizuku", "moe.shizuku.privileged.api", "shizuku-next.apk", "digest"),
        spec("obtainium", "dev.imranr.obtainium", "app-release.apk"),
    ]
    by_id = {app.package: app for app in specs}
    monkeypatch.setattr(dispatch, "_packages", lambda path: list(by_id))
    monkeypatch.setattr(apps, "load_many", lambda packages: [by_id[p] for p in packages])

    assert cli.main(["init", "--dry-run"]) == 0
    assert installs == [(specs, ".state", {"dry_run": True})]


@pytest.mark.parametrize("argv", [["disable", "--no-snap", "list.txt"], ["apply", "--ye"]])
def test_abbreviated_safety_flags_are_refused(argv):
    with pytest.raises(SystemExit) as caught:
        cli.build_parser().parse_args(argv)
    assert caught.value.code == 2


def test_a_bad_package_is_rejected_before_the_device_is_opened(tmp_path, no_device):
    path = tmp_path / "packages.txt"
    path.write_text("com.a\ncom.b;reboot\n")

    assert cli.main(["disable", str(path), "--dry-run"]) == 1
