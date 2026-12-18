"""Profile parsing, store routing, command builders and device parsers."""

from __future__ import annotations

import subprocess

import pytest
from support import REPO

from androidctl.adb import AdbError, ShellResult
from androidctl.commands import load_policy
from androidctl.profile import (
    DEVICE_CONFIG,
    KV,
    SETTINGS,
    AppLinksDomainStore,
    AppLinksSelectionStore,
    AppLinksStore,
    AppOpsStore,
    DeviceIdleStore,
    Entry,
    LocaleStore,
    PermissionsStore,
    ProfileError,
    RoleStore,
    SnapshotEntry,
    StandbyStore,
    State,
    Store,
    equivalent,
    key,
    packages,
    parse,
    quote,
    read_all,
    read_many,
    render,
    reset_ok,
    satisfied,
    section_names,
    section_store,
    store_for,
)
from androidctl.profile_parsers import (
    _parse_app_links,
    _parse_app_op,
    _parse_device_idle,
    _parse_domain_state,
    _parse_locales,
    _parse_permission,
    _parse_role,
    _parse_selection_state,
    _parse_standby,
)
from androidctl.profile_reads import _BULK_MARK


class FakeDevice:
    """Record each shell call but answer batched reads one command at a time."""

    serial = "fake"

    def __init__(
        self,
        answers: dict[str, str] | None = None,
        *,
        code: int = 0,
        out: str = "",
        err: str = "",
        read_error: str | None = None,
    ) -> None:
        self.answers = answers or {}
        self.result = ShellResult(code, out, err)
        self.read_error = read_error
        self.reads: list[str] = []
        self.shells: list[str] = []

    def run(self, *args: str) -> str:
        raise AssertionError(f"unexpected adb call: {args}")

    def shell(self, command: str) -> ShellResult:
        self.shells.append(command)
        return self.result

    def read(self, command: str) -> str:
        self.reads.append(command)
        if self.read_error is not None:
            raise AdbError(self.read_error)
        parts = command.split(f" && echo {_BULK_MARK} && ")
        return f"{_BULK_MARK}\n".join(self.answers.get(part, "") for part in parts)


APP = "com.example.app"
CAMERA = f"{APP}:android.permission.CAMERA"
DOMAIN = f"{APP}:foo-bar.example"
WILDCARD = f"{APP}:*.discord.com"
SMS = "android.app.role.SMS"
HOME = "android.app.role.HOME"


@pytest.mark.parametrize(
    ("text", "want"),
    [
        (
            '# leading\n[system]\na = "1"   # first\n\n[secure]\nb = "2"  # second\n',
            [Entry("system", "a", "1", "first"), Entry("secure", "b", "2", "second")],
        ),
        ('[system]\na = "1"   # why: because\n', [Entry("system", "a", "1", "because")]),
        ('[secure]\na = ""   # nothing\n', [Entry("secure", "a", "", "nothing")]),
    ],
    ids=["sections and comments", "why prefix is stripped", "empty value allowed"],
)
def test_parse(text: str, want: list[Entry]) -> None:
    assert want is not None
    assert parse(text) == want


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ('[system]\na = "1"\n', "no trailing # reason"),
        ("[system]\na = 1   # x\n", "must be quoted"),
        ('a = "1"   # x\n', "before any [namespace]"),
        ('[]\na = "1"   # x\n', "invalid namespace"),
        ('[system]\na = "1" tail   # x\n', "unexpected text"),
        ("# nothing\n", "profile is empty"),
        ('[system]\na = "1"   # first\na = "2"   # second\n', "duplicate system/a"),
        ('[system]\n = "1"   # x\n', "expected key"),
        ('[[system]]\na = "1"   # x\n', "invalid namespace"),
        ('[applink]\na = "1"   # x\n', "unknown section"),
        ('[system]\na; reboot = "1"   # x\n', "expected key"),
        ('[foo:bar]\na = "1"   # x\n', "invalid namespace"),
    ],
)
def test_parse_rejects_invalid_profiles(text: str, error: str) -> None:
    with pytest.raises(ProfileError) as caught:
        parse(text)
    assert error in str(caught.value)


STORES: dict[str, Store] = {
    "system": SETTINGS,
    "secure": SETTINGS,
    "global": SETTINGS,
    "telephony": DEVICE_CONFIG,
    "permissions": PermissionsStore(),
    "appops": AppOpsStore(),
    "role": RoleStore(),
    "deviceidle": DeviceIdleStore(),
    "standby": StandbyStore(),
    "locale": LocaleStore(),
    "applinks": AppLinksStore(),
    "applinks_domain": AppLinksDomainStore(),
    "applinks_selection": AppLinksSelectionStore(),
}


# Routing a typo to DeviceConfig would write a row nothing reads.
@pytest.mark.parametrize("namespace", [*STORES, "applink", "unknown"])
def test_section_store(namespace: str) -> None:
    assert (section_store(namespace) is not None) is (namespace in STORES)


@pytest.mark.parametrize(("namespace", "expected"), STORES.items())
def test_store_identity(namespace: str, expected: Store) -> None:
    store = section_store(namespace)
    assert store is not None
    assert type(store) is type(expected)
    if isinstance(expected, KV):
        assert store is expected


def test_section_names_are_sorted() -> None:
    assert section_names() == sorted(STORES)


@pytest.mark.parametrize(
    ("section", "name", "value", "reason"),
    [
        ("permissions", CAMERA, "granted", "camera"),
        ("appops", f"{APP}:RECORD_AUDIO", "ignore", "no mic"),
        ("role", SMS, "com.example.sms", "default sms"),
        ("standby", "com.example-app", "rare", "parked"),
        ("applinks_domain", DOMAIN, "approved", "links"),
        ("applinks_selection", WILDCARD, "enabled", "links"),
    ],
)
def test_parse_app_keys(section: str, name: str, value: str, reason: str) -> None:
    profile = parse(f'[{section}]\n{name} = "{value}"   # {reason}\n')
    assert len(profile) == 1
    assert profile[0].key == name


@pytest.mark.parametrize(
    ("section", "target", "got", "state", "want"),
    [
        ("standby", "rare", "rare", State.EXPLICIT, True),
        ("standby", "rare", "never", State.EXPLICIT, False),
        ("appops", "allow", "", State.UNSET, False),
        ("standby", "exempted", "exempted", State.IMPLICIT, True),
        ("standby", "never", "exempted", State.IMPLICIT, False),
        ("appops", "default", "allow", State.IMPLICIT, True),
        ("appops", "default", "default", State.EXPLICIT, True),
        ("applinks_domain", "1", "verified", State.EXPLICIT, True),
        ("applinks_domain", "verified", "1", State.EXPLICIT, True),
        ("applinks_domain", "approved", "denied", State.EXPLICIT, False),
    ],
)
def test_satisfied(section: str, target: str, got: str, state: State, want: bool) -> None:
    assert satisfied(Entry(section, "", target), got, state) is want


@pytest.mark.parametrize(
    ("section", "name", "value", "state", "want"),
    [
        ("secure", "a", "", State.UNSET, True),
        ("telephony", "a", "", State.UNSET, True),
        ("telephony", "a", "", State.EXPLICIT, False),
        ("deviceidle", APP, "ignore", State.EXPLICIT, True),
        ("deviceidle", APP, "allow", State.IMPLICIT, True),
        ("role", SMS, "", State.EXPLICIT, True),
        ("locale", APP, "", State.EXPLICIT, True),
        ("permissions", CAMERA, "revoked", State.EXPLICIT, True),
        ("permissions", CAMERA, "granted", State.EXPLICIT, False),
        ("applinks_domain", f"{APP}:foo.example", "none", State.EXPLICIT, True),
        ("applinks_domain", f"{APP}:foo.example", "approved", State.EXPLICIT, False),
    ],
)
def test_reset_ok(section: str, name: str, value: str, state: State, want: bool) -> None:
    assert reset_ok(Entry(section, name), value, state) is want


def test_shipped_profile_parses() -> None:
    # Exercise the production merge of profile.conf with every policy/data/*/app.py.
    declaration = load_policy()
    assert len(declaration) >= 30, f"profiles have only {len(declaration)} entries"

    seen: set[str] = set()
    for entry in declaration:
        assert entry.reason != "", f"{entry.namespace}/{entry.key} has no reason"
        name = key(entry)
        assert name not in seen, f"{name} is declared twice"
        seen.add(name)

    # Every store must be exercised, or the merged command hides one of them.
    assert any(store_for(entry) is SETTINGS for entry in declaration)
    assert any(store_for(entry) is DEVICE_CONFIG for entry in declaration)
    for store_type in (PermissionsStore, AppOpsStore, RoleStore, DeviceIdleStore):
        assert any(isinstance(store_for(entry), store_type) for entry in declaration), (
            f"no entry exercises the {store_type.__name__} store"
        )


def test_shipped_profile_keeps_platform_traps_out() -> None:
    # Comments may mention these keys, but the firmware or another app owns them.
    profile = parse((REPO / "policy" / "profile.conf").read_text(encoding="utf-8"))
    forbidden = {
        "night_display": "Samsung uses blue_light_filter*",
        "alarm_vibration": "no such key on this firmware",
        "screen_off_timeout": "owned by Keep Screen On",
    }
    for entry in profile:
        assert entry.key not in forbidden, f"{entry.key} is in the profile: {forbidden[entry.key]}"
    for namespace in ("system", "secure", "global"):
        assert section_store(namespace) is SETTINGS
    assert section_store("telephony") is DEVICE_CONFIG
    assert section_store("applink") is None


@pytest.mark.parametrize(
    ("store", "parts", "want"),
    [
        (SETTINGS, ("put", "system", "a", "1"), "settings put system a 1"),
        (SETTINGS, ("get", "secure", "b"), "settings get secure b"),
        (SETTINGS, ("put", "secure", "b", ""), "settings put secure b ''"),
        (SETTINGS, ("put", "secure", "b", "two words"), "settings put secure b 'two words'"),
        (DEVICE_CONFIG, ("put", "telephony", "c", "2"), "cmd device_config put telephony c 2"),
        (DEVICE_CONFIG, ("get", "telephony", "d"), "cmd device_config get telephony d"),
        (
            DEVICE_CONFIG,
            ("get", "telephony", "a;reboot"),
            "cmd device_config get telephony 'a;reboot'",
        ),
        (SETTINGS, ("delete", "secure", "b"), "settings delete secure b"),
        (DEVICE_CONFIG, ("delete", "telephony", "c"), "cmd device_config delete telephony c"),
    ],
)
def test_store_commands(store: KV, parts: tuple[str, ...], want: str) -> None:
    assert store.command(*parts) == want


SET_LOCALES = "cmd locale set-app-locales com.example.app --locales"
SET_ALLOWED = "pm set-app-links-allowed --user 0 --package com.example.app"
SET_DOMAIN = "pm set-app-links --package com.example.app"
SET_SELECTION = "pm set-app-links-user-selection --user 0 --package com.example.app"


@pytest.mark.parametrize(
    ("store", "name", "value", "command"),
    [
        (PermissionsStore, CAMERA, "granted", "pm grant com.example.app android.permission.CAMERA"),
        (
            PermissionsStore,
            CAMERA,
            "revoked",
            "pm revoke com.example.app android.permission.CAMERA",
        ),
        (AppOpsStore, f"{APP}:CAMERA", "allow", "cmd appops set com.example.app CAMERA allow"),
        (AppOpsStore, f"{APP}:RECORD_AUDIO", "ignore", f"cmd appops set {APP} RECORD_AUDIO ignore"),
        (RoleStore, SMS, "com.example.sms", f"cmd role add-role-holder {SMS} com.example.sms"),
        (RoleStore, SMS, "", "cmd role clear-role-holders android.app.role.SMS"),
        (DeviceIdleStore, APP, "allow", "cmd deviceidle whitelist +com.example.app"),
        (DeviceIdleStore, APP, "ignore", "cmd deviceidle whitelist -com.example.app"),
        (StandbyStore, APP, "active", "am set-standby-bucket com.example.app active"),
        (StandbyStore, APP, "never", "am set-standby-bucket com.example.app never"),
        (LocaleStore, APP, "en-US,sl-SI", f"{SET_LOCALES} en-US,sl-SI"),
        (LocaleStore, APP, "", f"{SET_LOCALES} ''"),
        (AppLinksStore, APP, "allowed", f"{SET_ALLOWED} true"),
        (AppLinksStore, APP, "disallowed", f"{SET_ALLOWED} false"),
        (AppLinksDomainStore, DOMAIN, "none", f"{SET_DOMAIN} 0 foo-bar.example"),
        (AppLinksDomainStore, DOMAIN, "verified", f"{SET_DOMAIN} 1 foo-bar.example"),
        (AppLinksDomainStore, DOMAIN, "1", f"{SET_DOMAIN} 1 foo-bar.example"),
        (AppLinksDomainStore, DOMAIN, "approved", f"{SET_DOMAIN} 2 foo-bar.example"),
        (AppLinksDomainStore, DOMAIN, "denied", f"{SET_DOMAIN} 3 foo-bar.example"),
        (AppLinksDomainStore, WILDCARD, "approved", f"{SET_DOMAIN} 2 '*.discord.com'"),
        (AppLinksSelectionStore, DOMAIN, "enabled", f"{SET_SELECTION} true foo-bar.example"),
        (AppLinksSelectionStore, DOMAIN, "disabled", f"{SET_SELECTION} false foo-bar.example"),
        (AppLinksSelectionStore, WILDCARD, "enabled", f"{SET_SELECTION} true '*.discord.com'"),
    ],
)
def test_write_command(store, name: str, value: str, command: str) -> None:
    assert store().write_command(Entry(store.section, name, value)) == command


@pytest.mark.parametrize(
    ("store", "name", "value", "error"),
    [
        (PermissionsStore, CAMERA, "on", "granted or revoked"),
        (PermissionsStore, APP, "granted", "<package>:<name>"),
        (PermissionsStore, f"{APP}:bad perm", "granted", "invalid permission"),
        (
            PermissionsStore,
            "bad package:android.permission.CAMERA",
            "granted",
            "not a package name",
        ),
        (AppOpsStore, f"{APP}:CAMERA", "ALLOW", "invalid app ops mode"),
        (AppOpsStore, f"{APP}:camera", "allow", "invalid app op"),
        (RoleStore, SMS, "com.example.sms,com.example.backup", "more than one package"),
        (RoleStore, "SMS", "com.example.sms", "invalid role"),
        (RoleStore, SMS, "com.example.sms;reboot", "not a package name"),
        (DeviceIdleStore, APP, "deny", "allow or ignore"),
        (DeviceIdleStore, "com.example/app", "allow", "not a package name"),
        (StandbyStore, APP, "exempted", "doze-whitelisted"),
        (StandbyStore, APP, "sleeping", "invalid standby bucket"),
        (LocaleStore, APP, "en_US", "invalid locale"),
        (LocaleStore, "bad package", "en-US", "not a package name"),
        (AppLinksStore, APP, "deny", "allowed or disallowed"),
        (
            AppLinksDomainStore,
            DOMAIN,
            "system_configured",
            "use none (0), verified (1), approved (2) or denied (3)",
        ),
        (AppLinksDomainStore, f"{APP}:Foo.example", "approved", "invalid domain"),
        (AppLinksSelectionStore, DOMAIN, "allowed", "enabled or disabled"),
        (AppLinksSelectionStore, f"{APP}:Foo.example", "enabled", "invalid domain"),
    ],
)
def test_write_command_rejects_invalid_entries(store, name: str, value: str, error: str) -> None:
    with pytest.raises(ProfileError) as caught:
        store().write_command(Entry(store.section, name, value))
    assert error in str(caught.value)


@pytest.mark.parametrize(
    ("store", "name", "command"),
    [
        (PermissionsStore, CAMERA, "pm revoke com.example.app android.permission.CAMERA"),
        (AppOpsStore, f"{APP}:CAMERA", "cmd appops set com.example.app CAMERA default"),
        (RoleStore, SMS, "cmd role clear-role-holders android.app.role.SMS"),
        (DeviceIdleStore, APP, "cmd deviceidle whitelist -com.example.app"),
        (LocaleStore, APP, f"{SET_LOCALES} ''"),
        (AppLinksDomainStore, DOMAIN, f"{SET_DOMAIN} 0 foo-bar.example"),
        (AppLinksDomainStore, WILDCARD, f"{SET_DOMAIN} 0 '*.discord.com'"),
    ],
)
def test_reset_command(store, name: str, command: str) -> None:
    assert store().reset_command(name) == command


@pytest.mark.parametrize(
    ("store", "name", "error"),
    [
        (StandbyStore, APP, "a standby bucket cannot be unset"),
        (AppLinksStore, APP, "link handling has no unset state"),
        (AppLinksSelectionStore, DOMAIN, "no unset state"),
    ],
)
def test_reset_refuses(store, name: str, error: str) -> None:
    device = FakeDevice()
    ok, message = store().reset(device, Entry(store.section, name))
    assert ok is False
    if store is AppLinksSelectionStore:
        assert error in message
    else:
        assert message == error
    assert device.shells == []


@pytest.mark.parametrize(
    ("value", "want"),
    [
        ("1", "1"),
        ("opportunistic", "opportunistic"),
        ("0.0", "0.0"),
        ("", "''"),
        ("two words", "'two words'"),
        ("it's", "'it'\\''s'"),
        ("$HOME", "'$HOME'"),
    ],
)
def test_quote(value: str, want: str) -> None:
    assert quote(value) == want


def test_kv_read_null_is_unset() -> None:
    device = FakeDevice({"settings get secure a": "null\n"})
    assert SETTINGS.read(device, Entry("secure", "a")) == ("", State.UNSET)
    assert device.reads == ["settings get secure a"]


def test_kv_read_trims_and_is_explicit() -> None:
    device = FakeDevice({"settings get secure a": " 1 \n"})
    assert SETTINGS.read(device, Entry("secure", "a")) == ("1", State.EXPLICIT)


def test_kv_write_and_reset() -> None:
    device = FakeDevice(out="ok\n")
    assert SETTINGS.write(device, Entry("secure", "a", "1")) == (True, "ok")
    assert SETTINGS.reset(device, Entry("secure", "a")) == (True, "ok")
    assert device.shells == ["settings put secure a 1", "settings delete secure a"]


def test_kv_write_falls_back_to_stderr() -> None:
    device = FakeDevice(code=1, err="Error: bad\n")
    assert SETTINGS.write(device, Entry("secure", "a", "1")) == (False, "Error: bad")


def test_read_all_captures_each_store() -> None:
    device = FakeDevice(
        {
            "settings get secure a": "1\n",
            "cmd deviceidle whitelist": "user,com.example.app,10123\n",
        }
    )
    entries = [Entry("secure", "a"), Entry("deviceidle", "com.example.app")]
    before = read_all(device, entries)
    assert before == {
        "secure/a": SnapshotEntry(state=State.EXPLICIT, value="1"),
        "deviceidle/com.example.app": SnapshotEntry(state=State.EXPLICIT, value="allow"),
    }


def test_read_all_wraps_a_read_error() -> None:
    device = FakeDevice(read_error="offline")
    with pytest.raises(AdbError) as caught:
        read_all(device, [Entry("secure", "a")])
    assert str(caught.value) == "reading secure/a: offline"


DUMPSYS_PACKAGE = """Packages:
  Package [com.example.app] (2f3a1b):
    userId=10123
    install permissions:
      android.permission.INTERNET: granted=true
    User 10: ceDataInode=1
      runtime permissions:
        android.permission.CAMERA: granted=true
        android.permission.BODY_SENSORS: granted=true
    User 0: ceDataInode=2
      runtime permissions:
        android.permission.CAMERA: granted=false, flags=[ USER_SET ]
        android.permission.RECORD_AUDIO: granted=true, flags=[ USER_SET ]
"""


@pytest.mark.parametrize(
    ("permission", "want", "state"),
    [
        ("android.permission.CAMERA", "revoked", State.EXPLICIT),
        ("android.permission.RECORD_AUDIO", "granted", State.EXPLICIT),
        ("android.permission.BODY_SENSORS", "", State.UNSET),
        ("android.permission.INTERNET", "", State.UNSET),
        ("android.permission.POST_NOTIFICATIONS", "", State.UNSET),
        ("android.permission.CAM", "", State.UNSET),
    ],
    ids=[
        "revoked for user 0 though granted for user 10",
        "granted",
        "granted to another user only",
        "install permission outside the user block",
        "absent on this platform",
        "prefix of a listed permission",
    ],
)
def test_parse_permission(permission: str, want: str, state: State) -> None:
    assert _parse_permission(DUMPSYS_PACKAGE, permission) == (want, state)


APP_OPS_OUTPUT = """CAMERA: allow; time=+1h32m12s ago
Uid mode: RECORD_AUDIO: ignore; time=+3d2h ago
Default mode: deny
"""


@pytest.mark.parametrize(
    ("op", "want", "state"),
    [
        ("CAMERA", "allow", State.EXPLICIT),
        ("RECORD_AUDIO", "ignore", State.EXPLICIT),
        ("VIBRATE", "deny", State.IMPLICIT),
    ],
    ids=["stored row is explicit", "uid row is explicit", "default is implicit"],
)
def test_parse_app_op(op: str, want: str, state: State) -> None:
    assert _parse_app_op(APP_OPS_OUTPUT, op) == (want, state)


def test_parse_app_op_unknown_operation() -> None:
    out = "Error: Unknown operation string: NOPE"
    assert _parse_app_op(out, "NOPE") == ("", State.UNSET)


@pytest.mark.parametrize(
    ("out", "want"),
    [
        ("com.example.sms\n", "com.example.sms"),
        ("com.example.sms;com.example.backup\n", "com.example.sms,com.example.backup"),
        ("\n", ""),
        ("", ""),
    ],
    ids=["single holder", "semicolon separated", "unheld prints an empty line", "empty output"],
)
def test_parse_role(out: str, want: str) -> None:
    assert _parse_role(out) == want


DEVICE_IDLE_OUTPUT = """system-excidle,com.example.app,10123
system,com.example.other,1000
user,com.example.allowed,10124
"""


@pytest.mark.parametrize(
    ("package", "want", "state"),
    [
        ("com.example.allowed", "allow", State.EXPLICIT),
        ("com.example.app", "allow", State.IMPLICIT),
        ("com.example.other", "ignore", State.EXPLICIT),
        ("com.example.absent", "ignore", State.EXPLICIT),
    ],
    ids=[
        "user row is explicit",
        "system-excidle row is implicit",
        "system row ignores",
        "absent package ignores",
    ],
)
def test_parse_device_idle(package: str, want: str, state: State) -> None:
    assert _parse_device_idle(DEVICE_IDLE_OUTPUT, package) == (want, state)


@pytest.mark.parametrize(
    ("out", "want", "state"),
    [
        ("5", "exempted", State.IMPLICIT),
        ("10\n", "active", State.EXPLICIT),
        ("20", "working_set", State.EXPLICIT),
        ("30", "frequent", State.EXPLICIT),
        ("40", "rare", State.EXPLICIT),
        ("45", "restricted", State.EXPLICIT),
        ("50", "never", State.EXPLICIT),
    ],
)
def test_parse_standby(out: str, want: str, state: State) -> None:
    assert _parse_standby(out) == (want, state)


def test_parse_standby_unknown_number() -> None:
    with pytest.raises(ProfileError):
        _parse_standby("99")


@pytest.mark.parametrize(
    ("out", "want"),
    [
        ("Locales for com.example.app for user 0 are [en-US]", "en-US"),
        ("Locales for com.example.app for user 0 are [en-US,sl-SI]", "en-US,sl-SI"),
        ("Locales for com.example.app for user 0 are []", ""),
    ],
    ids=["one locale", "locale list", "system default"],
)
def test_parse_locales(out: str, want: str) -> None:
    assert _parse_locales(out) == want


def test_parse_locales_unknown_package() -> None:
    with pytest.raises(ProfileError) as caught:
        _parse_locales("Unknown package com.example.notinstalled for userId 0")
    assert "Unknown package com.example.notinstalled" in str(caught.value)


LINK_HANDLING = "com.example.app:\n  User 0:\n    Verification link handling allowed:"


@pytest.mark.parametrize(
    ("out", "want", "state"),
    [
        (f"{LINK_HANDLING} true\n", "allowed", State.EXPLICIT),
        (f"{LINK_HANDLING} false\n", "disallowed", State.EXPLICIT),
        ("com.morphe.android.youtube:\n  User 0:\n    Selection state:\n", "", State.UNSET),
        ("", "", State.UNSET),
    ],
    ids=["allowed", "disallowed", "declares no web links", "empty output"],
)
def test_parse_app_links(out: str, want: str, state: State) -> None:
    assert _parse_app_links(out) == (want, state)


DOMAIN_OUTPUT = """com.example.app:
  User 0:
    Verification link handling allowed: true
    Selection state:
      Enabled:
        foo-bar.example
    Domain verification state:
      foo-bar.example: approved
      other.example: denied
      configured.example: system_configured
      old.example: migrated
      failure.example: legacy_failure
      coded.example: 1024
      plain.example: none
"""


@pytest.mark.parametrize(
    ("domain", "want", "state"),
    [
        ("foo-bar.example", "approved", State.EXPLICIT),
        ("other.example", "denied", State.EXPLICIT),
        ("plain.example", "none", State.EXPLICIT),
        ("configured.example", "system_configured", State.IMPLICIT),
        ("old.example", "migrated", State.IMPLICIT),
        ("failure.example", "legacy_failure", State.IMPLICIT),
        ("coded.example", "1024", State.IMPLICIT),  # Codes from 1024 up are derived.
        ("absent.example", "", State.UNSET),
    ],
)
def test_parse_domain_state(domain: str, want: str, state: State) -> None:
    assert _parse_domain_state(DOMAIN_OUTPUT, domain) == (want, state)


# Each raw token the platform prints, with the state it implies.
@pytest.mark.parametrize(
    ("token", "state"),
    [
        ("none", State.EXPLICIT),
        ("verified", State.EXPLICIT),
        ("approved", State.EXPLICIT),
        ("denied", State.EXPLICIT),
        ("0", State.EXPLICIT),
        ("1", State.EXPLICIT),
        ("2", State.EXPLICIT),
        ("3", State.EXPLICIT),
        ("system_configured", State.IMPLICIT),
        ("pre_verified", State.IMPLICIT),
        ("migrated", State.IMPLICIT),
        ("restored", State.IMPLICIT),
        ("legacy_failure", State.IMPLICIT),
        ("1024", State.IMPLICIT),
        ("4096", State.IMPLICIT),
    ],
)
def test_parse_domain_state_tokens(token: str, state: State) -> None:
    out = f"Domain verification state:\n  foo-bar.example: {token}\n"
    assert _parse_domain_state(out, "foo-bar.example") == (token, state)


SELECTION_OUTPUT = """com.example.app:
  User 0:
    Verification link handling allowed: true
    Selection state:
      Enabled:
        *.discord.com
        foo-bar.example
      Disabled:
        disabled.example
    Domain verification state:
      foo-bar.example: approved
"""


@pytest.mark.parametrize(
    ("domain", "want", "state"),
    [
        ("*.discord.com", "enabled", State.EXPLICIT),
        ("foo-bar.example", "enabled", State.EXPLICIT),
        ("disabled.example", "disabled", State.EXPLICIT),
        ("absent.example", "", State.UNSET),
    ],
    ids=["enabled wildcard", "enabled", "disabled", "absent from both lists"],
)
def test_parse_selection_state(domain: str, want: str, state: State) -> None:
    assert _parse_selection_state(SELECTION_OUTPUT, domain) == (want, state)


@pytest.mark.parametrize(
    ("entry", "want"),
    [
        (Entry("global", "window_animation_scale"), []),
        (Entry("permissions", CAMERA), [APP]),
        (Entry("appops", f"{APP}:CAMERA"), [APP]),
        (Entry("role", SMS, "com.example.sms"), ["com.example.sms"]),
        (Entry("role", SMS, ""), []),
        (Entry("deviceidle", APP), [APP]),
        (Entry("standby", APP), [APP]),
        (Entry("locale", APP), [APP]),
        (Entry("applinks", APP), [APP]),
        (Entry("applinks_domain", DOMAIN), [APP]),
        (Entry("applinks_selection", WILDCARD), [APP]),
    ],
    ids=lambda arg: key(arg) if isinstance(arg, Entry) else None,
)
def test_packages(entry: Entry, want: list[str]) -> None:
    assert packages(entry) == want


@pytest.mark.parametrize(
    ("entry", "error"),
    [
        (Entry("permissions", APP), "<package>:<name>"),
        (Entry("standby", "not a package"), "not a package name"),
        (Entry("role", SMS, "a.b,c.d"), "more than one package"),
    ],
)
def test_packages_rejects_malformed_entries(entry: Entry, error: str) -> None:
    with pytest.raises(ProfileError) as caught:
        packages(entry)
    assert error in str(caught.value)


@pytest.mark.parametrize(
    ("prefix", "parts", "want"),
    [
        (("cmd", "locale", "set-app-locales"), (APP, "--locales", ""), f"{SET_LOCALES} ''"),
        (("pm", "grant"), (APP, "two words"), "pm grant com.example.app 'two words'"),
        (
            ("pm", "set-app-links", "--package"),
            (APP, "0", "foo-bar.example"),
            f"{SET_DOMAIN} 0 foo-bar.example",
        ),
        (
            ("pm", "set-app-links-user-selection", "--user", "0", "--package"),
            (APP, "true", "*.discord.com"),
            f"{SET_SELECTION} true '*.discord.com'",
        ),
    ],
    ids=["empty value", "value with a space", "domain with a hyphen", "wildcard domain"],
)
def test_mutated_commands_quote_every_part(
    prefix: tuple[str, ...], parts: tuple[str, ...], want: str
) -> None:
    assert render(prefix, *parts) == want


def test_equivalent_rejects_unknown_domain_value() -> None:
    assert equivalent(Entry("applinks_domain", "", "bogus"), "none") is False
    assert equivalent(Entry("applinks_domain", "", "none"), "bogus") is False


def test_a_domain_verification_user_block_does_not_hide_the_runtime_block() -> None:
    dump = """\
Domain verification status:
  com.example.app:
    User 0:
      Verification link handling allowed: true
      Selection state:
        Disabled:
          example.com

  User 0: ceDataInode=2
    runtime permissions:
      android.permission.POST_NOTIFICATIONS: granted=true, flags=[ USER_SET ]
"""
    assert _parse_permission(dump, "android.permission.POST_NOTIFICATIONS") == (
        "granted",
        State.EXPLICIT,
    )


OTHER_PACKAGE_DUMP = """Packages:
  Package [com.other.app] (9c8b7a):
    User 0: ceDataInode=3
      runtime permissions:
        android.permission.POST_NOTIFICATIONS: granted=true, flags=[ USER_SET ]
        android.permission.CAMERA: granted=true, flags=[ USER_SET ]
"""

APP_LINKS_OUTPUT = """Domain verification status:
  com.example.app:
    ID: 4efb5a31-be8e-46a5-9722-f00474442875
    Domain verification state:
      example.com: verified
    User 0:
      Verification link handling allowed: true
      Selection state:
        Enabled:
          example.com
"""

# Compare bulk and individual reads against the same device output.
BULK_ANSWERS: dict[str, str] = {
    "settings get system clock": "24\n",
    "settings get system empty": "\n",
    "settings get system name": "two=parts\n",
    "settings get system missing": "null\n",
    "settings get secure nulled": "null\n",
    "settings get global private_dns_mode": "opportunistic\n",
    "cmd device_config get telephony ramping_ringer_enabled": "true\n",
    "cmd device_config get telephony missing": "null\n",
    "dumpsys package com.example.app": DUMPSYS_PACKAGE,
    "dumpsys package com.other.app": OTHER_PACKAGE_DUMP,
    "cmd appops get com.example.app": APP_OPS_OUTPUT,
    "cmd appops get com.example.app CAMERA": "CAMERA: allow; time=+1h32m12s ago\n",
    "cmd appops get com.example.app RECORD_AUDIO": "RECORD_AUDIO: ignore; time=+3d2h ago\n",
    "cmd appops get com.example.app VIBRATE": "No operations.\nDefault mode: deny\n",
    "cmd appops get com.example.app POST_NOTIFICATION": "No operations.\nDefault mode: deny\n",
    "cmd role get-role-holders android.app.role.SMS": "org.fossify.messages\n",
    "cmd role get-role-holders android.app.role.HOME": "\n",
    "cmd deviceidle whitelist": ("user,com.example.app,10123\nsystem-excidle,com.other.app,1000\n"),
    "am get-standby-bucket com.example.app": "10\n",
    "cmd locale get-app-locales com.example.app": (
        "Locales for com.example.app for user 0 are [en-US]\n"
    ),
    "pm get-app-links --user 0 com.example.app": APP_LINKS_OUTPUT,
}


def bulk_device() -> FakeDevice:
    return FakeDevice(dict(BULK_ANSWERS))


def batch(*commands: str) -> str:
    return " && echo __androidctl_bulk_mark__ && ".join(commands)


@pytest.mark.parametrize(
    ("entries", "calls"),
    [
        pytest.param(
            [
                Entry("system", "clock"),
                Entry("secure", "nulled"),
                Entry("system", "empty"),
                Entry("system", "name"),
                Entry("system", "missing"),
                Entry("global", "private_dns_mode"),
            ],
            [
                batch(
                    "settings get system clock",
                    "settings get system empty",
                    "settings get system name",
                    "settings get system missing",
                ),
                "settings get secure nulled",
                "settings get global private_dns_mode",
            ],
            id="interleaved settings: one get batch per namespace",
        ),
        pytest.param(
            [Entry("telephony", "ramping_ringer_enabled"), Entry("telephony", "missing")],
            [
                batch(
                    "cmd device_config get telephony ramping_ringer_enabled",
                    "cmd device_config get telephony missing",
                )
            ],
            id="device config",
        ),
        pytest.param(
            [
                Entry("permissions", CAMERA, "revoked"),
                Entry("permissions", f"{APP}:android.permission.RECORD_AUDIO", "granted"),
                Entry("permissions", f"{APP}:android.permission.BODY_SENSORS", "granted"),
                Entry(
                    "permissions", "com.other.app:android.permission.POST_NOTIFICATIONS", "granted"
                ),
            ],
            [batch("dumpsys package com.example.app", "dumpsys package com.other.app")],
            id="permissions: one dump per package in one invocation",
        ),
        pytest.param(
            [Entry("permissions", CAMERA, "revoked")],
            ["dumpsys package com.example.app"],
            id="permissions: one package needs no marker",
        ),
        pytest.param(
            [
                Entry("appops", f"{APP}:CAMERA", "allow"),
                Entry("appops", f"{APP}:RECORD_AUDIO", "ignore"),
                Entry("appops", f"{APP}:VIBRATE", "deny"),
                Entry("appops", f"{APP}:POST_NOTIFICATION", "deny"),
            ],
            [
                "cmd appops get com.example.app",
                "cmd appops get com.example.app VIBRATE",
                "cmd appops get com.example.app POST_NOTIFICATION",
            ],
            id="app ops: one list per package, a get for an op it does not hold",
        ),
        pytest.param(
            [Entry("role", SMS), Entry("role", HOME)],
            [
                batch(
                    "cmd role get-role-holders android.app.role.SMS",
                    "cmd role get-role-holders android.app.role.HOME",
                )
            ],
            id="roles: batched into one invocation",
        ),
        pytest.param(
            [Entry("role", SMS)],
            ["cmd role get-role-holders android.app.role.SMS"],
            id="role: one role needs no marker",
        ),
        pytest.param(
            [Entry("deviceidle", APP), Entry("deviceidle", "com.other.app")],
            ["cmd deviceidle whitelist"],
            id="device idle: one whitelist shared",
        ),
        pytest.param(
            [Entry("standby", APP)],
            ["am get-standby-bucket com.example.app"],
            id="standby: one read per entry",
        ),
        pytest.param(
            [Entry("locale", APP)],
            ["cmd locale get-app-locales com.example.app"],
            id="locale: one read per entry",
        ),
        pytest.param(
            [
                Entry("applinks", APP),
                Entry("applinks_domain", f"{APP}:example.com"),
                Entry("applinks_selection", f"{APP}:example.com"),
            ],
            ["pm get-app-links --user 0 com.example.app"],
            id="app links: three stores share one read",
        ),
    ],
)
def test_read_many_agrees_with_the_per_entry_read(entries: list[Entry], calls: list[str]) -> None:
    device = bulk_device()
    got = read_many(device, entries)

    assert device.reads == calls
    assert device.shells == []
    for entry in entries:
        assert got[key(entry)] == store_for(entry).read(device, entry), key(entry)


def test_read_many_batches_package_tables_and_only_rechecks_missing_ops() -> None:
    entries = [
        Entry("applinks_selection", "com.other.app:example.com"),
        Entry("appops", "com.example.app:CAMERA"),
        Entry("applinks", "com.empty"),
        Entry("appops", "com.empty:CAMERA"),
        Entry("applinks_domain", "com.example.app:example.com"),
        Entry("appops", "com.other.app:CAMERA"),
        Entry("applinks", "com.other.app"),
        Entry("appops", "com.example.app:VIBRATE"),
        Entry("applinks_selection", "com.example.app:example.com"),
    ]
    device = bulk_device()
    ops = "cmd appops get"
    links = "pm get-app-links --user 0"
    device.answers.update(
        {
            f"{ops} com.empty": "",
            f"{ops} com.empty CAMERA": "No operations.\nDefault mode: ignore\n",
            f"{ops} com.other.app": "  Uid mode: CAMERA: deny; time=+1h  ",
            f"{ops} com.other.app CAMERA": "CAMERA: deny",
            f"{ops} com.example.app VIBRATE": "Default mode: allow\n",
            f"{links} com.other.app": (
                "  Verification link handling allowed: false\n"
                "  Selection state:\n    Disabled:\n      example.com"
            ),
            f"{links} com.empty": "",
        }
    )
    got = read_many(device, entries)
    assert device.reads == [
        batch(f"{ops} com.example.app", f"{ops} com.empty", f"{ops} com.other.app"),
        f"{ops} com.empty CAMERA",
        f"{ops} com.example.app VIBRATE",
        batch(f"{links} com.other.app", f"{links} com.empty", f"{links} com.example.app"),
    ]
    assert list(got.items()) == [(key(e), store_for(e).read(device, e)) for e in entries]


@pytest.mark.parametrize(
    ("section", "prefix", "suffix", "out", "want"),
    [
        ("appops", "cmd appops get", ":CAMERA", "CAMERA: allow", "allow"),
        ("applinks", "pm get-app-links --user 0", "", APP_LINKS_OUTPUT, "allowed"),
    ],
)
def test_ambiguous_package_dumps_retry_individually(section, prefix, suffix, out, want):
    first, second = f"{prefix} com.a", f"{prefix} com.b"
    device = FakeDevice({first: f"{_BULK_MARK}\n{out}", second: out})
    entries = [Entry(section, f"com.a{suffix}"), Entry(section, f"com.b{suffix}")]
    assert read_many(device, entries) == {key(e): (want, State.EXPLICIT) for e in entries}
    assert device.reads == [batch(first, second), first, second]


@pytest.mark.parametrize(
    ("entry", "want"),
    [
        (Entry("system", "clock"), ("24", State.EXPLICIT)),
        (Entry("system", "empty"), ("", State.EXPLICIT)),
        (Entry("system", "name"), ("two=parts", State.EXPLICIT)),
        (Entry("system", "missing"), ("", State.UNSET)),
        (Entry("secure", "nulled"), ("", State.UNSET)),
        (Entry("permissions", CAMERA), ("revoked", State.EXPLICIT)),
        (Entry("permissions", f"{APP}:android.permission.BODY_SENSORS"), ("", State.UNSET)),
        (Entry("appops", f"{APP}:VIBRATE"), ("deny", State.IMPLICIT)),
        (Entry("appops", f"{APP}:POST_NOTIFICATION"), ("deny", State.IMPLICIT)),
        (Entry("role", HOME), ("", State.EXPLICIT)),
        (Entry("deviceidle", "com.other.app"), ("allow", State.IMPLICIT)),
    ],
    ids=lambda arg: key(arg) if isinstance(arg, Entry) else None,
)
def test_read_many_states(entry: Entry, want: tuple[str, State]) -> None:
    assert read_many(bulk_device(), [entry])[key(entry)] == want


@pytest.mark.parametrize(
    "entries",
    [
        [Entry("permissions", "com.a:CAMERA"), Entry("permissions", "com.b:CAMERA")],
        [Entry("appops", "com.a:CAMERA"), Entry("appops", "com.b:CAMERA")],
        [Entry("applinks", "com.a"), Entry("applinks_domain", "com.b:example.com")],
        [Entry("role", "android.app.role.SMS"), Entry("role", "android.app.role.HOME")],
        [Entry("secure", "one"), Entry("secure", "two")],
        [Entry("telephony", "one"), Entry("telephony", "two")],
    ],
)
@pytest.mark.parametrize("fail_at", [1, 2])
def test_read_many_propagates_a_failed_batch_member(entries, fail_at):
    class LocalShell(FakeDevice):
        def read(self, command: str) -> str:
            # Use real shell exit semantics, but only local stub functions.
            script = (
                f"PATH=; n=0; check() {{ n=$((n+1)); [ $n != {fail_at} ]; }}; "
                "dumpsys() { check; }; cmd() { check; }; pm() { check; }; "
                "settings() { check; }; " + command
            )
            result = subprocess.run(
                ["sh", "-c", script], check=False, capture_output=True, text=True
            )
            if result.returncode:
                raise AdbError(f"exit {result.returncode}")
            return result.stdout

    with pytest.raises(AdbError, match="exit 1"):
        read_many(LocalShell(), entries)


def test_a_second_packages_permission_is_not_answered_by_the_first_packages_dump() -> None:
    # Only the second package grants both permissions. Don't leak across dumps.
    entries = [
        Entry("permissions", "com.example.app:android.permission.POST_NOTIFICATIONS", "granted"),
        Entry("permissions", "com.other.app:android.permission.CAMERA", "revoked"),
        Entry("permissions", "com.other.app:android.permission.POST_NOTIFICATIONS", "granted"),
        Entry("permissions", "com.example.app:android.permission.CAMERA", "granted"),
    ]
    got = read_many(bulk_device(), entries)

    assert got["permissions/com.example.app:android.permission.POST_NOTIFICATIONS"] == (
        "",
        State.UNSET,
    )
    assert got["permissions/com.example.app:android.permission.CAMERA"] == (
        "revoked",
        State.EXPLICIT,
    )
    assert got["permissions/com.other.app:android.permission.CAMERA"] == ("granted", State.EXPLICIT)
    assert got["permissions/com.other.app:android.permission.POST_NOTIFICATIONS"] == (
        "granted",
        State.EXPLICIT,
    )


@pytest.mark.parametrize(
    ("namespace", "prefix"), [("secure", "settings"), ("telephony", "cmd device_config")]
)
def test_read_many_never_confuses_a_continuation_for_another_key(namespace, prefix):
    device = FakeDevice(
        {
            f"{prefix} list {namespace}": "one=first\nother=second\n",
            f"{prefix} get {namespace} one": "first\nother=second\n",
            f"{prefix} get {namespace} other": "null\n",
        }
    )
    entries = [Entry(namespace, "one"), Entry(namespace, "other")]
    assert read_many(device, entries) == {
        f"{namespace}/one": ("first\nother=second", State.EXPLICIT),
        f"{namespace}/other": ("", State.UNSET),
    }


def test_ambiguous_marker_in_a_setting_retries_individual_gets():
    first, second = "settings get secure one", "settings get secure two"
    value = f"first\n{_BULK_MARK}\nsecond"
    device = FakeDevice({first: value + "\n", second: "2\n"})
    assert read_many(device, [Entry("secure", "one"), Entry("secure", "two")]) == {
        "secure/one": (value, State.EXPLICIT),
        "secure/two": ("2", State.EXPLICIT),
    }
    assert device.reads == [batch(first, second), first, second]


def test_read_many_reads_nothing_for_an_empty_profile() -> None:
    device = bulk_device()
    assert read_many(device, []) == {}
    assert device.reads == []
    assert device.shells == []
