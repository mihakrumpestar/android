"""Use the real CLI, policies, snapshots and runner with disposable phone state."""

import json
from pathlib import Path

import pytest
from support import ENVELOPE, VALID, FakeDevice, app_file, xml_screen

from androidctl import cli, sync, sync_policy
from androidctl.adb import ShellResult
from androidctl.profile_reads import _BULK_MARK
from uiu import commands, runner, spec, vault
from uiu.publication import OBTAINIUM
from uiu.store import Store

CONF = Path("policy/profile.conf")
APP = Path("policy/data/demo/app.py")
PACKAGE = "com.example.demo"
BACKUP = Path("secrets/demo/demo.json")
OVERLAY = BACKUP.with_name("demo.private.json")
PUBLIC = APP.with_name("demo.json")


class Phone(FakeDevice):
    serial = "test"

    def __init__(self):
        super().__init__(xml_screen())
        self.settings = {"one": "phone", "two": "other"}
        self.writes = []

    def read(self, command):
        if _BULK_MARK in command:
            parts = command.split(f" && echo {_BULK_MARK} && ")
            return f"{_BULK_MARK}\n".join(self.read(part) for part in parts)
        if command == "pm list packages --user 0":
            return f"package:{PACKAGE}\n"
        if command.startswith("settings get system "):
            return self.settings.get(command.split()[-1], "null")
        if command == f"dumpsys package {PACKAGE}":
            return "User 0:\n  runtime permissions:\n    android.permission.CAMERA: granted=false\n"
        raise AssertionError(command)

    def shell(self, command):
        if isinstance(command, str) and command.startswith("settings put system "):
            self.writes.append(command)
            self.settings[command.split()[3]] = command.split()[4]
            return ShellResult(0, "", "")
        return super().shell(command)

    def push(self, local, remote):
        super().push(local, remote)
        self.pull_body = local.read_bytes()


@pytest.fixture
def phone(tmp_path, monkeypatch, ui_clock):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ANDROID_SECRETS_DIR", raising=False)
    APP.parent.mkdir(parents=True)
    BACKUP.parent.mkdir(parents=True)
    CONF.write_text('[system]\none = "repo"   # keep this\ntwo = "repo" # other\n')
    APP.write_text(app_file())
    fake = Phone()
    monkeypatch.setattr(sync, "Adb", lambda serial: fake)
    monkeypatch.setattr(sync, "UiDevice", lambda serial: fake)
    return fake


def run(*args):
    return cli.main(["sync", *args])


@pytest.mark.parametrize(
    "flags", [[], ["--from-phone", "--to-phone"], ["--to-phone", "--dry-run", "--yes"]]
)
def test_invalid_direction_or_mode_never_opens_device(flags, monkeypatch):
    monkeypatch.setattr(sync, "Adb", lambda _: pytest.fail("device opened"))
    with pytest.raises(SystemExit) as exc:
        run(*flags)
    assert exc.value.code == 2


def test_profile_preview_and_selective_apply(phone, capsys):
    args = ("--to-phone", "--key", "system/one")
    assert run(*args) == 0
    assert "change  system/one" in capsys.readouterr().out
    assert not phone.writes and not Path(".state").exists()
    assert run(*args, "--yes") == run(*args, "--yes") == 0
    assert phone.settings == {"one": "repo", "two": "other"}
    assert phone.writes == ["settings put system one repo"]
    assert len(list(Path(".state/profile").glob("*.json"))) == 1
    assert not phone.unlocks


def test_profile_pull_preserves_comments_and_app_source(phone):
    APP.write_text(
        'from uiu.dsl import app\nAPP=app(package="com.example.demo", permissions={\n'
        '  "android.permission.CAMERA": ("granted", "cámara"),  # note\n})\n'
    )
    original = APP.read_bytes()
    assert run("--from-phone", "--dry-run") == 0
    assert APP.read_bytes() == original
    assert run("--from-phone", "--yes") == 0
    assert APP.read_bytes() == original.replace(b'"granted"', b'"revoked"')
    assert CONF.read_text() == '[system]\none = "phone"   # keep this\ntwo = "other" # other\n'
    assert not phone.writes


def test_push_snapshots_whole_multiline_values(phone):
    phone.settings["one"] = "repo\nother=extra"
    assert run("--to-phone", "--yes", "--key", "system/one") == 0
    (snapshot,) = Path(".state/profile").glob("*.json")
    assert (
        json.loads(snapshot.read_bytes())["entries"]["system/one"]["value"] == "repo\nother=extra"
    )


def test_unknown_unset_unrepresentable_and_computed_edits_are_refused(phone):
    before = CONF.read_bytes()
    assert run("--from-phone", "--yes", "--key", "system/typo") == 1
    for bad in ["null", 'bad"value', "first\nsecond=line"]:
        phone.settings["one"] = bad
        assert run("--from-phone", "--yes") == 1
    phone.settings["one"] = "valid"
    APP.write_text(
        app_file({**VALID, "permissions": {"android.permission.CAMERA": ["granted", "photos"]}})
    )
    assert run("--from-phone", "--yes") == 1
    assert CONF.read_bytes() == before


def test_role_assignment_and_derived_values_require_manual_resolution(phone, monkeypatch):
    APP.write_text(
        'from uiu.dsl import app\nAPP=app(package="com.example.demo", '
        'roles={"android.app.role.HOME":"launcher"}, doze=("ignore","save power"))\n'
    )
    read = phone.read
    replies = {
        "cmd deviceidle whitelist": f"system-excidle,{PACKAGE},123",
        "cmd role get-role-holders android.app.role.HOME": "com.other.home",
    }
    monkeypatch.setattr(phone, "read", lambda cmd: replies[cmd] if cmd in replies else read(cmd))
    before = sync_policy.sources()
    for key in ["role/android.app.role.HOME", f"deviceidle/{PACKAGE}"]:
        assert run("--from-phone", "--yes", "--key", key) == 1
    assert sync_policy.sources() == before


def test_multiple_literal_edits_keep_utf8_offsets_and_original_line_endings(phone):
    source = (
        'from uiu.dsl import app\r\nAPP=app(package="com.example.demo", '
        'doze=("ignore","économie"), appops={"CAMERA":("allow","camera")})\r\n'
    ).encode()
    edits = sync_policy.Policy.parse({APP: source}).edits_for(
        {f"deviceidle/{PACKAGE}": "allow", f"appops/{PACKAGE}:CAMERA": "deny"}
    )
    assert edits[APP] == source.replace(b"allow", b"deny").replace(b"ignore", b"allow")


def test_multi_file_conflict_rolls_back_earlier_writes(phone):
    before = sync_policy.sources()
    APP.write_text("changed by editor")
    with pytest.raises(sync.CommandError, match="changed"):
        sync_policy.publish(before, {CONF: b"new", APP: b"new"})
    assert CONF.read_bytes() == before[CONF]
    assert APP.read_text() == "changed by editor"


@pytest.fixture
def backup(phone, monkeypatch):
    # Keep the test envelopes opaque. No external key or real SOPS invocation.
    bodies = {}

    def seal(self, path, body):
        if not self.covers(path):
            return body
        envelope = ENVELOPE + b" " * len(bodies)
        bodies[envelope] = body
        return envelope

    def read(self, path):
        raw = path.read_bytes()
        return bodies[raw] if self.covers(path) else raw

    monkeypatch.setattr(vault.Vault, "read", read)
    monkeypatch.setattr(vault.Vault, "write", seal)
    BACKUP.write_bytes(seal(vault.Vault(Path("secrets")), BACKUP, b'{"a":"old"}'))
    phone.pull_body = b'{"a":"new"}'
    return bodies


def test_app_pull_verifies_before_publication_and_skips_unchanged(phone, backup, capsys):
    args = ("--from-phone", "--app", PACKAGE)
    assert run(*args) == 0 and BACKUP.read_bytes() == ENVELOPE
    phone.pull_bodies = [b'{"a":"first"}', b'{"a":"second"}']
    assert run(*args, "--yes") == 1 and BACKUP.read_bytes() == ENVELOPE
    phone.pull_bodies = None
    assert run(*args, "--yes") == 0
    envelope = BACKUP.read_bytes()
    assert backup[envelope] == phone.pull_body
    assert run(*args, "--yes") == 0 and BACKUP.read_bytes() == envelope
    assert not phone.pushes and not phone.writes and not phone.sizes
    assert '"new"' not in capsys.readouterr().out


def test_app_restore_requires_force_rechecks_phone_and_verifies_import(phone, backup):
    args = ("--to-phone", "--app", PACKAGE, "--yes")
    assert run(*args, "--profile") == 1
    assert not phone.writes and not phone.pushes
    phone.pull_bodies = [b'{"a":"new"}', b'{"a":"changed"}']
    assert run(*args, "--force") == 1 and not phone.pushes
    phone.pull_bodies = None
    assert run(*args, "--force") == 0
    assert phone.pull_body == backup[ENVELOPE]
    assert len(phone.pushes) == 1 and not phone.sizes
    (undo,) = Path(".state/ui").glob("*/*")
    assert json.loads(undo.read_bytes()) == {"a": "new"}


def test_refuse_push_only_before_device_access(phone, backup):
    APP.write_text(app_file({**VALID, "backup": []}))
    assert run("--to-phone", "--app", PACKAGE, "--yes", "--force") == 1
    assert not phone.unlocks and not phone.pushes


def test_new_public_app_requires_explicit_classification(phone, backup, capsys):
    APP.write_text(app_file({**VALID, "package": OBTAINIUM, "private": ["token"]}))
    BACKUP.unlink()
    phone.pull_body = b'{"apps":[{"id":"com.new"}],"token":"sensitive"}'
    args = ("--from-phone", "--app", OBTAINIUM, "--yes")
    with pytest.raises(runner.StepError, match="unclassified"):
        commands.backup(Store(), OBTAINIUM, None, device=phone)
    assert run(*args) == 1
    assert run(*args, "--allow-public-app", "com.other") == 1
    assert not PUBLIC.exists()
    assert run(*args, "--allow-public-app", "com.new") == 0
    public = PUBLIC.read_bytes()
    assert b"sensitive" not in public and b"com.new" in public
    assert b"sensitive" in backup[OVERLAY.read_bytes()]
    captured = capsys.readouterr()
    assert "sensitive" not in captured.out + captured.err


def test_missing_private_identity_blocks_pull_but_not_guarded_recovery(phone, backup, capsys):
    APP.write_text(app_file({**VALID, "private": ["apps[id=hidden]"]}))
    BACKUP.unlink()
    phone.pull_body = b'{"apps":[{"id":"hidden","token":"sensitive"}]}'
    args = ("--app", PACKAGE, "--yes")
    assert run("--from-phone", *args) == 0
    stored = OVERLAY.read_bytes()
    phone.pull_body = b'{"apps":[]}'
    assert run("--from-phone", *args) == 1
    assert OVERLAY.read_bytes() == stored
    assert run("--to-phone", *args, "--force") == 0
    assert json.loads(phone.pull_body)["apps"][0]["id"] == "hidden"
    captured = capsys.readouterr()
    assert "hidden" not in captured.out + captured.err
    assert "sensitive" not in captured.out + captured.err


def test_add_private_selectors_without_losing_old_entries_or_approving_public_ids(phone, backup):
    def select(*names):
        selectors = [f"apps[id={name}]" for name in names]
        policy = {**VALID, "package": OBTAINIUM, "sort": ["apps"], "private": selectors}
        APP.write_text(app_file(policy))

    BACKUP.unlink()
    select("old")
    args = ("--from-phone", "--app", OBTAINIUM, "--yes")
    phone.pull_body = b'{"apps":[{"id":"old"},{"id":"shared"}]}'
    assert run(*args, "--allow-public-app", "shared") == 0
    assert json.loads(PUBLIC.read_bytes())["apps"] == [{"id": "shared"}]
    select("old", "shared")
    assert run(*args) == 0
    assert json.loads(PUBLIC.read_bytes())["apps"] == []
    select("old", "shared", "new")
    phone.pull_body = b'{"apps":[{"id":"old"},{"id":"shared"},{"id":"new"}]}'
    assert run(*args) == 0
    saved = OVERLAY.read_bytes()
    assert json.loads(backup[saved])["apps"] == [{"id": "new"}, {"id": "old"}, {"id": "shared"}]
    select("new", "shared")
    phone.pull_body = b'{"apps":[{"id":"shared"},{"id":"new"}]}'
    assert run(*args) == 1
    assert OVERLAY.read_bytes() == saved


@pytest.fixture
def second_app(phone):
    other = APP.parent.parent / "second" / "app.py"
    other.parent.mkdir()
    other.write_text(app_file({**VALID, "package": "com.example.second"}))
    return other


@pytest.mark.parametrize("extra", [[], ["--profile"]])
def test_multi_app_preview_parses_each_declaration_once(
    phone, backup, second_app, monkeypatch, extra
):
    parsed = []
    parse = spec.parse_source

    def counted(path, body):
        parsed.append(path)
        return parse(path, body)

    monkeypatch.setattr(spec, "parse_source", counted)
    both = ["--app", PACKAGE, "--app", "com.example.second"]
    assert run("--from-phone", *both, "--app", PACKAGE, *extra) == 0
    assert parsed == [APP, second_app]
    assert phone.unlocks == 2


def test_late_app_conflict_blocks_all_pulls_including_policy(phone, backup, second_app):
    before = CONF.read_bytes()
    phone.pull_bodies = [b'{"a":1}', b'{"a":2}', b'{"a":1}', b'{"a":3}']
    assert (
        run("--from-phone", "--profile", "--app", PACKAGE, "--app", "com.example.second", "--yes")
        == 1
    )
    assert CONF.read_bytes() == before and BACKUP.read_bytes() == ENVELOPE
    assert not Path("secrets/second/demo.json").exists()
    assert not phone.sizes


def test_selector_change_during_export_aborts_publication(phone, backup, monkeypatch):
    pull = phone.pull

    def update_policy(remote, local):
        pull(remote, local)
        APP.write_text(app_file({**VALID, "private": ["a"]}))

    monkeypatch.setattr(phone, "pull", update_policy)
    assert run("--from-phone", "--app", PACKAGE, "--yes") == 1
    assert BACKUP.read_bytes() == ENVELOPE
    assert not PUBLIC.exists()
