"""The command line: flags reach the store, and failures exit non-zero."""

from __future__ import annotations

import pytest
from support import app_file

from uiu import cli, commands


@pytest.fixture
def tree(tmp_path):
    apps = tmp_path / "apps"
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (apps / "demo").mkdir(parents=True)
    (apps / "demo" / "app.py").write_text(app_file())
    return ["--apps", str(apps), "--secrets", str(secrets)]


def test_main_lists_recipes(tree, tmp_path, capsys):
    assert cli.main(["list", *tree]) == 0
    output = capsys.readouterr().out
    assert "com.example.demo" in output
    assert str(tmp_path / "secrets") in output


def test_main_reports_a_recipe_error_on_stderr(tree, capsys):
    assert cli.main(["backup", "--app", "com.example.other", *tree]) == 1
    assert capsys.readouterr().err.startswith("uiu: ")


def test_probe_chain_keeps_the_order_of_tap_and_step():
    a, back, b = '{"text": "a"}', '{"key": {"code": "BACK"}}', '{"text": "b"}'
    argv = ["probe", "--tap", a, "--step", back, "--tap", b]
    assert cli.build_parser().parse_args(argv).chain == [("tap", a), ("step", back), ("tap", b)]


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["restore", "--app", "com.example.demo", "--fo"],
        ["probe", "--cle", "--launch", "com.example.demo/.Main"],
        ["backup", "--app", "com.example.demo", "--force"],
    ],
)
def test_requires_a_command_and_complete_command_specific_flags(argv):
    with pytest.raises(SystemExit) as caught:
        cli.build_parser().parse_args(argv)
    assert caught.value.code == 2


@pytest.mark.parametrize(
    "command,env,flags,expected",
    [
        ("backup", "0", ["--trace"], {"trace": True}),
        ("setup", "", [], {"trace": False}),
        ("verify", "1", [], {"trace": True}),
        ("restore", "false", [], {"trace": False, "force": False}),
        ("restore", "", ["--trace", "--force"], {"trace": True, "force": True}),
    ],
)
def test_recipe_dispatch(tmp_path, monkeypatch, command, env, flags, expected):
    seen = []

    def run(store, package, serial, **options):
        seen.append((store.apps, package, serial, options))
        return 7

    monkeypatch.setenv("UIU_TRACE", env)
    monkeypatch.setattr(commands, command, run)

    code = cli.main(
        [command, "--app", "com.example.demo", "--apps", str(tmp_path), "--serial", "A", *flags]
    )

    assert code == 7
    assert seen == [(tmp_path, "com.example.demo", "A", expected)]
