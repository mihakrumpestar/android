"""The commands: probe output, verify drift, and the restore guard."""

from __future__ import annotations

import io
import json
import re
import stat
import zipfile

import pytest
from support import (
    ENVELOPE,
    VALID,
    FakeDevice,
    app_file,
    recipe_from,
    recipe_in,
    screen,
    xml_node,
    xml_screen,
)

from uiu import artifacts, commands, publication, vault
from uiu.device import DeviceError
from uiu.recipe import RecipeError
from uiu.runner import StepError
from uiu.store import Store, state_digest
from uiu.tree import TreeError

PACKAGE = "com.example.demo"
PUSH_ONLY = {
    "package": PACKAGE,
    "artifact": "payload.zip",
    "restore": [{"push": {"from": "{{artifact}}", "to": "/sdcard/Download/payload.zip"}}],
}


def write_store(root, *, artifact=None, recipe=VALID):
    apps, secrets = root / "apps", root / "secrets"
    demo = apps / "demo"
    demo.mkdir(parents=True)
    secrets.mkdir()
    (demo / "app.py").write_text(app_file(recipe))
    if artifact is not None:
        (secrets / "demo").mkdir()
        (secrets / "demo" / recipe["artifact"]).write_bytes(artifact)
    return Store(apps=apps, secrets=secrets, state=root / "state")


def write_private_store(root, *, public: bytes, overlay: bytes, **fields):
    recipe = {**VALID, "private": ["settings.token"], **fields}
    store = write_store(root, recipe=recipe)
    (root / "apps/demo/demo.json").write_bytes(public)
    (root / "secrets/demo").mkdir()
    (root / "secrets/demo/demo.private.json").write_bytes(overlay)
    return store


class RestoringDevice(FakeDevice):
    """The next export reflects the bytes imported by the app."""

    def push(self, local, remote):
        super().push(local, remote)
        self.pull_body = self.pushed[-1][1]


def test_temp_artifact_keeps_the_extension():
    name = commands.temp_artifact("yamlauncher.json")
    assert re.fullmatch(r"yamlauncher\.verify-\d{8}T\d{6}\.json", name)
    assert re.fullmatch(r"export\.verify-\d{8}T\d{6}", commands.temp_artifact("export"))


def test_probe_prints_the_screen_and_the_controls():
    fake = FakeDevice(
        xml_screen(
            xml_node(desc="Settings", clickable=True, bounds="[0,0,400,100]"),
            xml_node(text="Import / export", cls="android.widget.Button", bounds="[0,100,400,200]"),
        )
    )
    out = io.StringIO()

    assert commands.probe(None, out=out, device=fake) == 0

    text = out.getvalue()
    assert text.splitlines()[0] == "screen  com.example.demo/.MainActivity"
    assert '{"desc": "Settings"}' in text
    assert '{"text": "Import / export"}' in text


def test_probe_taps_the_chain_before_reading(monkeypatch, ui_clock):
    monkeypatch.setattr(commands, "time", ui_clock)
    fake = FakeDevice(screen(desc="Settings", clickable=True, bounds="[0,0,400,100]"))
    commands.probe(None, chain=[("tap", '{"desc": "Settings"}')], out=io.StringIO(), device=fake)

    assert fake.taps == [(200, 50)]
    assert ui_clock.slept > 0


def test_probe_miss_prints_the_screen_and_fails_cleanly():
    fake = FakeDevice(screen("Home", clickable=True, bounds="[0,0,100,50]"))
    out = io.StringIO()

    with pytest.raises(TreeError, match="no matching node"):
        commands.probe(
            None,
            chain=[("step", '{"tap": {"selector": {"desc": "Settings"}}}')],
            out=out,
            device=fake,
        )

    text = out.getvalue()
    assert text.startswith("screen when it failed")
    assert '{"text": "Home"}' in text


def test_probe_replays_a_recipe_step_including_a_long_press():
    fake = FakeDevice(screen(id="app:id/clock", clickable=True))
    step = '{"tap": {"selector": {"id": "app:id/clock"}, "duration": 800}}'
    commands.probe(None, chain=[("step", step)], out=io.StringIO(), device=fake)

    assert fake.long_presses == [(50, 50, 800)]


@pytest.mark.parametrize(
    "step, error",
    [
        ('{"press": {}}', "unknown key"),
        ('{"tap": {}}', "tap needs selector"),
        ('{"capture": {"name": "main"}}', "cannot run capture"),
    ],
)
def test_probe_rejects_invalid_or_file_writing_steps(step, error):
    fake = FakeDevice(screen("x"))
    with pytest.raises(commands.CommandError, match=error):
        commands.probe(None, chain=[("step", step)], out=io.StringIO(), device=fake)
    assert not fake.unlocks


def test_probe_clear_needs_a_launch():
    with pytest.raises(commands.CommandError, match="needs --launch"):
        commands.probe(None, clear=True, out=io.StringIO(), device=FakeDevice(screen("x")))


def test_verify_reports_the_same_digest(tmp_path, ui_clock):
    stored = artifacts.dumps({"apps": [], "exportedAt": 5})
    store = write_store(tmp_path, artifact=stored)
    fake = FakeDevice(screen("x"))
    fake.pull_body = stored
    out = io.StringIO()

    assert commands.verify(store, PACKAGE, None, out=out, device=fake) == 0
    assert ui_clock.slept > 0  # Poll for a stable export size before pulling.
    assert out.getvalue().startswith("same     com.example.demo ")


def test_temporary_export_isolates_literal_and_extra_pull_targets(tmp_path, ui_clock):
    backup = [
        {"pull": {"from": "/sdcard/other.json", "to": "other.json"}},
        {"pull": {"from": "/sdcard/demo.json", "to": "demo.json"}},
    ]
    store = write_store(tmp_path, artifact=b'{"old":1}', recipe={**VALID, "backup": backup})
    app = tmp_path / "apps/demo"
    payload = app / "other.json"
    payload.write_bytes(b"untouched")
    recipe = store.load(PACKAGE).recipe
    assert recipe is not None
    fake = FakeDevice(xml_screen())
    fake.pull_bodies = [b'{"extra":1}', b'{"new":2}']
    with commands.export_temp(fake, recipe, io.StringIO(), False) as (digest, temp):
        path = temp.artifact_path()
        assert path.read_bytes() == b'{"new":2}'
        assert digest == state_digest(temp)
        assert recipe.artifact_path().read_bytes() == b'{"old":1}'
        assert payload.read_bytes() == b"untouched"
        assert not (app / "demo.json").exists()
    assert not path.parent.exists()


@pytest.mark.parametrize("old,live", [(b"1", b"2"), (b"1", b"1"), (b"2", b"3")])
def test_restore_refuses_stale_preflight_before_skipping_or_forcing(tmp_path, old, live, ui_clock):
    store = write_store(tmp_path, artifact=old)
    fake = FakeDevice(xml_screen())
    fake.pull_body = live
    out = io.StringIO()
    expected = (artifacts.digest(b"1\n"), artifacts.digest(b"3\n"))
    with pytest.raises(commands.CommandError, match="preflight"):
        commands.restore(store, PACKAGE, None, force=True, out=out, device=fake, expected=expected)
    assert not out.getvalue()
    assert not fake.pushes and not (tmp_path / "state").exists()


@pytest.mark.parametrize("changed", ["artifact", "overlay"])
@pytest.mark.parametrize("matching", [False, True])
def test_guarded_restore_refuses_changed_files_during_device_export(
    tmp_path, changed, matching, ui_clock
):
    store = write_private_store(
        tmp_path,
        public=b'{"settings":{"token":"","keep":1}}',
        overlay=b'{"settings":{"token":"old"}}',
    )
    recipe = store.load(PACKAGE).recipe
    assert recipe is not None
    live = artifacts.dumps({"settings": {"token": "old" if matching else "live", "keep": 1}})
    expected = (state_digest(recipe), artifacts.digest(live))

    class EditedDuringExport(FakeDevice):
        def pull(self, remote, local):
            super().pull(remote, local)
            if changed == "artifact":
                recipe.artifact_path().write_bytes(b'{"settings":{"token":"","keep":2}}')
            else:
                recipe.private_path().write_bytes(b'{"settings":{"token":"edited"}}')

    fake = EditedDuringExport(xml_screen())
    fake.pull_body = live
    out = io.StringIO()
    with pytest.raises(commands.CommandError, match="stored state changed"):
        commands.restore(store, PACKAGE, None, force=True, out=out, device=fake, expected=expected)
    assert not out.getvalue()
    assert not fake.pushes and not (tmp_path / "state").exists()


def test_guarded_restore_pushes_the_checked_bytes_not_a_later_edit(tmp_path, ui_clock):
    stored = b'{"value":1}'
    store = write_store(tmp_path, artifact=stored)
    path = tmp_path / "secrets" / "demo" / "demo.json"

    class EditedAtImport(RestoringDevice):
        def force_stop(self, package):
            super().force_stop(package)
            if len(self.stopped) == 2:
                path.write_bytes(b'{"value":3}')

    fake = EditedAtImport(xml_screen())
    fake.pull_body = b'{"value":2}'
    assert commands.restore(store, PACKAGE, None, force=True, out=io.StringIO(), device=fake) == 0
    assert fake.pushed == [("/sdcard/Download/demo.json", stored)]
    assert not fake.pushes[0][0].exists()


@pytest.mark.parametrize("damage", ["truncated", "crc"])
def test_guarded_restore_rejects_bad_stored_zip_before_device_access(tmp_path, damage):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as file:
        file.writestr("payload", b"sample")
    raw = archive.getvalue()
    corrupt = raw[:-12] if damage == "truncated" else raw.replace(b"sample", b"broken")
    store = write_store(tmp_path, recipe={**VALID, "artifact": "payload.zip"}, artifact=corrupt)
    fake = FakeDevice(xml_screen())
    fake.pull_body = raw
    with pytest.raises(artifacts.ArtifactError, match="invalid ZIP"):
        commands.restore(store, PACKAGE, None, force=True, out=io.StringIO(), device=fake)
    assert not fake.unlocks and not fake.pulls and not fake.pushes
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("missing", [False, True])
def test_temp_digest_includes_matching_private_values_and_reports_missing_ones(
    tmp_path, missing, ui_clock
):
    recipe = recipe_in(
        tmp_path, {**VALID, "private": ["apps[id=a]", "apps[id=b]"], "sort": ["apps"]}
    )
    fake = FakeDevice(xml_screen())
    entries = [{"id": "a", "note": "nonpublic"}]
    if not missing:
        entries.append({"id": "b"})
    fake.pull_body = artifacts.dumps({"apps": entries})
    with commands.export_temp(fake, recipe, io.StringIO(), False) as (digest, temp):
        path = temp.artifact_path()
        assert temp.missing_private == (("apps[id=b]",) if missing else ())
        assert temp.private == recipe.private
        assert digest == state_digest(temp) == artifacts.digest(fake.pull_body)
        assert json.loads(path.read_bytes()) == {"apps": []}
        assert temp.private_path().read_bytes() == fake.pull_body
    assert temp.raw is None and not path.parent.exists()


@pytest.fixture(params=["public", "private"])
def drift(request, tmp_path, ui_clock):
    """Same commands, with either a public edit or a private-only edit."""
    fake = RestoringDevice(screen("x"))
    private = request.param == "private"
    if private:
        store = write_private_store(
            tmp_path,
            public=artifacts.dumps({"settings": {"token": "", "keep": 1}}),
            overlay=artifacts.dumps({"settings": {"token": "secret"}}),
        )
        stored = artifacts.dumps({"settings": {"token": "secret", "keep": 1}})
        fake.pull_body = artifacts.dumps({"settings": {"token": "live", "keep": 1}})
    else:
        stored = artifacts.dumps({"apps": [], "keep": "old"})
        store = write_store(tmp_path, artifact=stored)
        fake.pull_body = artifacts.dumps({"apps": [], "keep": "new"})
    return store, fake, stored, private


def test_verify_reports_drift_without_disclosing_private_values(drift):
    store, fake, _, private = drift
    out = io.StringIO()

    with pytest.raises(commands.CommandError, match="differs from the stored state"):
        commands.verify(store, PACKAGE, None, out=out, device=fake)

    text = out.getvalue()
    assert "drift    com.example.demo" in text
    if private:
        assert "private values differ" in text
        assert "secret" not in text and "live" not in text
    else:
        assert '- "keep": "old"' in text


def test_restore_refuses_drift_without_force_and_keeps_an_undo_copy(tmp_path, drift):
    store, fake, _, private = drift
    fresh = fake.pull_body
    with pytest.raises(commands.CommandError, match="re-run with --force"):
        commands.restore(store, PACKAGE, None, out=io.StringIO(), device=fake)

    (undo,) = (tmp_path / "state/ui" / PACKAGE).iterdir()
    assert undo.read_bytes() == fresh
    if private:
        assert json.loads(undo.read_bytes())["settings"]["token"] == "live"
    assert stat.S_IMODE(undo.stat().st_mode) == 0o600
    assert fake.pushes == []


def test_restore_force_pushes_the_stored_artifact(drift):
    store, fake, stored, _ = drift
    out = io.StringIO()

    assert commands.restore(store, PACKAGE, None, force=True, out=out, device=fake) == 0

    assert fake.pushed[0] == ("/sdcard/Download/demo.json", stored)
    assert "restored com.example.demo" in out.getvalue()


def test_restore_says_nothing_to_do_when_the_device_matches(tmp_path, ui_clock):
    stored = artifacts.dumps({"apps": [], "keep": "old"})
    store = write_store(tmp_path, artifact=stored)
    fake = FakeDevice(screen("x"))
    fake.pull_body = stored
    out = io.StringIO()

    assert commands.restore(store, PACKAGE, None, out=out, device=fake) == 0

    assert out.getvalue().startswith("already matches")
    assert fake.pushes == []


def test_restore_without_a_backup_pushes_the_stored_file_and_never_exports(tmp_path):
    store = write_store(tmp_path, recipe=PUSH_ONLY, artifact=b"stored zip")
    fake = FakeDevice(screen("x"))
    out = io.StringIO()

    assert commands.restore(store, PACKAGE, None, out=out, device=fake) == 0

    stored = tmp_path / "secrets" / "demo" / "payload.zip"
    assert out.getvalue() == (
        f"restoring com.example.demo from {stored} (no export to compare against)\n"
        f"restored com.example.demo from {stored}\n"
    )
    assert fake.pushed == [("/sdcard/Download/payload.zip", b"stored zip")]
    # No export: nothing was pulled and no undo copy was written.
    assert fake.pulls == []
    assert not (tmp_path / "state").exists()


def test_restore_without_a_backup_refuses_a_missing_stored_file(tmp_path):
    store = write_store(tmp_path, recipe=PUSH_ONLY)
    fake = FakeDevice(screen("x"))

    with pytest.raises(commands.CommandError, match="payload.zip does not exist") as caught:
        commands.restore(store, PACKAGE, None, out=io.StringIO(), device=fake)

    stored = tmp_path / "secrets" / "demo" / "payload.zip"
    assert str(stored) in str(caught.value)
    assert fake.pushes == []


@pytest.mark.parametrize(
    "command,recipe,artifact,error",
    [
        (commands.backup, PUSH_ONLY, b"stored zip", "has no backup flow"),
        (commands.backup, {"package": PACKAGE}, None, "has no screen walk"),
        (commands.setup, VALID, None, "has no setup walk"),
        (
            commands.verify,
            {"package": PACKAGE, "backup": [{"capture": {"name": "main"}}]},
            None,
            "capture-only",
        ),
    ],
)
def test_missing_flow_fails_before_device_access(tmp_path, command, recipe, artifact, error):
    store = write_store(tmp_path, recipe=recipe, artifact=artifact)
    fake = FakeDevice(screen("x"))
    with pytest.raises(commands.CommandError, match=error):
        command(store, PACKAGE, None, device=fake)
    assert not fake.unlocks
    assert fake.stopped == []


def test_list_prints_each_recipe_and_the_secrets_root(tmp_path):
    store = write_store(tmp_path, artifact=b"{}")
    out = io.StringIO()

    assert commands.list_recipes(store, out=out) == 0

    text = out.getvalue()
    assert "demo" in text
    assert "com.example.demo" in text
    assert f"secrets  {tmp_path / 'secrets'}" in text


def test_list_returns_one_when_a_recipe_does_not_parse(tmp_path):
    store = write_store(tmp_path)
    (tmp_path / "apps" / "broken").mkdir()
    (tmp_path / "apps" / "broken" / "app.py").write_text("APP = 1")
    out = io.StringIO()

    assert commands.list_recipes(store, out=out) == 1
    text = out.getvalue()
    assert "error    " in text
    assert "com.example.demo" in text


def test_list_does_not_need_the_private_selectors(tmp_path, monkeypatch):
    store = write_store(tmp_path, recipe={**VALID, "private": "private.json"})
    (tmp_path / "secrets/demo").mkdir()
    (tmp_path / "secrets/demo/private.json").write_bytes(ENVELOPE)
    # Any attempt to resolve the key would fail: the manifest does not exist.
    monkeypatch.setenv("SECRETSPEC_FILE", str(tmp_path / "missing.toml"))
    out = io.StringIO()

    assert commands.list_recipes(store, out=out) == 0
    assert "com.example.demo" in out.getvalue()


def test_export_temp_removes_its_directory_after_an_interrupt(tmp_path, monkeypatch):
    monkeypatch.setattr(commands.tempfile, "tempdir", str(tmp_path))

    class Interrupted(FakeDevice):
        def shell(self, command, timeout=60):
            assert list(tmp_path.glob("uiu-verify-*"))
            raise KeyboardInterrupt

    device = Interrupted(screen("x"))
    with (
        pytest.raises(KeyboardInterrupt),
        commands.export_temp(device, recipe_from(VALID), io.StringIO(), False),
    ):
        pytest.fail("the interrupted export must not be used")
    assert not list(tmp_path.iterdir())


def test_backup_refuses_encrypted_selector_policy_before_touching_the_device(tmp_path, monkeypatch):
    public = artifacts.dumps({"settings": {"token": "", "keep": 1}})
    store = write_private_store(tmp_path, public=public, overlay=ENVELOPE, private="selectors.json")
    app = tmp_path / "apps" / "demo"
    private = tmp_path / "secrets" / "demo"
    selectors = private / "selectors.json"
    selectors.write_bytes(ENVELOPE)

    def refuse_secret(**_kwargs):
        pytest.fail("backup tried to decrypt the selector policy")

    monkeypatch.setattr(vault.secretspec, "resolve", refuse_secret)
    fake = FakeDevice(xml_screen())
    fake.pull_body = artifacts.dumps({"settings": {"token": "private value"}})

    with pytest.raises(
        RecipeError, match="backup requires a plaintext JSON selector list"
    ) as caught:
        commands.backup(store, PACKAGE, None, out=io.StringIO(), device=fake)

    assert str(selectors) in str(caught.value)
    assert fake.unlocks == 0
    assert fake.pulls == []
    assert (app / "demo.json").read_bytes() == public
    assert (private / "demo.private.json").read_bytes() == ENVELOPE


@pytest.mark.parametrize("command", [commands.verify, commands.restore])
def test_obtainium_drift_never_displays_unclassified_apps(tmp_path, command, ui_clock):
    store = write_private_store(
        tmp_path,
        public=b'{"apps":[]}',
        overlay=b'{"apps":[{"id":"hidden"}]}',
        package=publication.OBTAINIUM,
        private=["apps[id=hidden]"],
    )
    fake = FakeDevice(xml_screen())
    fake.pull_body = b'{"apps":[{"id":"hidden"},{"id":"sensitive.app","name":"Secret name"}]}'
    out = io.StringIO()
    with pytest.raises(commands.CommandError, match="differs from the stored state"):
        command(store, publication.OBTAINIUM, None, out=out, device=fake)
    text = out.getvalue()
    assert "unclassified" in text
    assert "sensitive.app" not in text and "Secret name" not in text
    assert not re.search(r"[0-9a-f]{64}", text)
    assert not fake.pushes


def test_fresh_device_recovery_keeps_raw_undo_and_does_not_print_missing_identities(
    tmp_path, ui_clock
):
    public = b'{"apps":[],"token":""}'
    overlay = b'{"apps":[{"id":"private","value":"stored"}],"token":"original"}'
    store = write_private_store(
        tmp_path,
        public=public,
        overlay=overlay,
        private=["apps[id=private]", "token"],
        omit=["stamp"],
        redact=["reset"],
        sort=["apps"],
    )
    app = tmp_path / "apps" / "demo"
    raw = b'{"stamp":7, "token":"sensitive","reset":"keep","apps":[{"id":"z"},{"id":"a"}]}'
    fake = FakeDevice(screen("Home"))
    fake.pull_body = raw
    out = io.StringIO()
    with pytest.raises(commands.CommandError, match="differs from the stored state"):
        commands.verify(store, PACKAGE, None, out=out, device=fake)
    assert not (tmp_path / "state").exists()
    with pytest.raises(StepError, match="matches nothing"):
        commands.backup(store, PACKAGE, None, out=out, device=fake)
    fake.pull_bodies = [raw, overlay]
    assert commands.restore(store, PACKAGE, None, force=True, out=out, device=fake) == 0
    assert json.loads(fake.pushed[0][1]) == json.loads(overlay)
    (undo,) = (tmp_path / "state/ui" / PACKAGE).iterdir()
    assert undo.read_bytes() == raw
    assert stat.S_IMODE(undo.stat().st_mode) == 0o600
    assert (app / "demo.json").read_bytes() == public
    assert (tmp_path / "secrets" / "demo" / "demo.private.json").read_bytes() == overlay
    assert "sensitive" not in out.getvalue() and '"z"' not in out.getvalue()


def action(kind, text, **options):
    return {kind: {"selector": {"text": text}, **options}}


def run_setup(root, fake, *steps):
    store = write_store(root, recipe={"package": PACKAGE, "setup": steps})
    out = io.StringIO()
    assert commands.setup(store, PACKAGE, None, out=out, device=fake) == 0
    return out.getvalue()


def test_setup_runs_the_walk_in_order_and_prints_the_summary(tmp_path):
    fake = FakeDevice(screen("On", checkable=True, checked=True))
    summary = run_setup(
        tmp_path,
        fake,
        {"shell": {"command": "cmd statusbar add-tile x"}},
        action("assert", "On", checked=True),
    )
    assert fake.shells == ["cmd statusbar add-tile x"]
    assert summary == "setup com.example.demo (2 steps)\n"


def test_setup_pushes_a_payload_committed_beside_the_app_file(tmp_path):
    remote = "/sdcard/Download/payload.json"
    step = {"push": {"from": "payload.json", "to": remote}}
    store = write_store(tmp_path, recipe={"package": PACKAGE, "setup": [step]})
    payload = tmp_path / "apps/demo/payload.json"
    payload.write_bytes(b'{"keep": 1}')
    fake = FakeDevice(screen("x"))
    assert commands.setup(store, PACKAGE, None, out=io.StringIO(), device=fake) == 0
    assert fake.pushes == [(payload, remote)]


def test_setup_needs_no_artifact(tmp_path):
    fake = FakeDevice(screen("On", checkable=True, checked=True))
    summary = run_setup(tmp_path, fake, action("assert", "On", checked=True))
    assert not (tmp_path / "secrets/demo/demo.json").exists()
    assert "artifact" not in summary


@pytest.mark.parametrize("states,taps", [([True], []), ([False, True], [(50, 50)])])
def test_ensure_taps_only_mismatches_and_checks_the_result(tmp_path, states, taps):
    fake = FakeDevice([screen("Dark theme", checkable=True, checked=on) for on in states])
    run_setup(tmp_path, fake, action("ensure", "Dark theme", checked=True))
    assert fake.taps == taps
    assert fake.dumps == len(states)


def switch_screen(*, checked: bool) -> str:
    """A settings row whose TextView label sits left of a sibling switch."""
    return xml_screen(
        xml_node(text="Sync", bounds="[0,0,200,100]"),
        xml_node(
            cls="android.widget.Switch",
            checkable=True,
            checked=checked,
            bounds="[800,0,1000,100]",
        ),
    )


@pytest.mark.parametrize(
    "dump,step",
    [
        (screen("Home"), action("wait", "Dialog", absent=True)),
        (switch_screen(checked=True), action("wait", "Sync", checked=True, timeout=1)),
    ],
    ids=["absent", "sibling-switch"],
)
def test_wait_stops_on_first_match(tmp_path, dump, step):
    fake = FakeDevice(dump)
    run_setup(tmp_path, fake, step)
    assert fake.dumps == 1


class BlindDevice(FakeDevice):
    def dump(self) -> str:
        raise DeviceError("dump failed")


@pytest.mark.parametrize(
    "device,dump,label,options,error",
    [
        (FakeDevice, screen("Dialog"), "Dialog", {"absent": True}, "is still on screen"),
        (
            FakeDevice,
            switch_screen(checked=False),
            "Sync",
            {"checked": True},
            "checked is still false, want true",
        ),
        (BlindDevice, screen("Home"), "Dialog", {"absent": True}, "dump failed"),
    ],
    ids=["still-present", "switch-off", "failed-read-is-not-absence"],
)
def test_wait_times_out(tmp_path, ui_clock, device, dump, label, options, error):
    with pytest.raises(StepError, match=error):
        run_setup(tmp_path, device(dump), action("wait", label, timeout=0.2, **options))
    assert ui_clock.slept >= 0.2


def test_scroll_until_returns_after_the_swipe_that_reveals_it(tmp_path, ui_clock):
    fake = FakeDevice([screen("Top"), screen("Target")])
    run_setup(tmp_path, fake, action("scroll", "Target", direction="down", times=3))
    assert len(fake.swipes) == 2


def test_scroll_until_fails_after_the_swipes_it_was_allowed(tmp_path, ui_clock):
    fake = FakeDevice(screen("Top"))
    with pytest.raises(StepError, match=r"scrolled 2 time\(s\) down without finding"):
        run_setup(tmp_path, fake, action("scroll", "Target", direction="down", times=2))
    assert len(fake.swipes) == 2


@pytest.mark.parametrize(
    "options,labels,taps,dumps",
    [
        ({}, ["A", "B"], [(50, 50), (150, 50)], 2),
        ({"checked": False}, ["A", "B"], [(50, 50), (150, 50)], 2),
        ({}, ["Brave", "A", "B"], [], 1),
    ],
    ids=["selector absent", "unchecked target absent", "selector present"],
)
def test_if_absent_runs_its_children_only_when_the_selector_misses(
    tmp_path, options, labels, taps, dumps
):
    nodes = [
        xml_node(text=label, clickable=True, bounds=f"[{i * 100},0,{i * 100 + 100},100]")
        for i, label in enumerate(labels)
    ]
    fake = FakeDevice(xml_screen(*nodes))
    steps = [action("tap", "A"), action("tap", "B")]
    run_setup(tmp_path, fake, action("if_absent", "Brave", steps=steps, **options))
    assert fake.taps == taps
    assert fake.dumps == dumps


@pytest.mark.parametrize(
    ("initial", "wanted", "taps"),
    [
        (True, True, []),
        (False, False, []),
        (True, False, [(900, 50), (50, 50)]),
        (False, True, [(900, 50), (50, 50)]),
    ],
)
def test_if_absent_only_toggles_and_confirms_a_mismatched_switch(tmp_path, initial, wanted, taps):
    steps = [action("tap", "Sync"), action("tap", "Confirm")]
    toggle = action("if_absent", "Sync", checked=wanted, steps=steps)
    screens = [switch_screen(checked=initial)]
    if taps:
        screens.extend([screen("Confirm"), switch_screen(checked=wanted)])
    fake = FakeDevice(screens)
    run_setup(tmp_path, fake, toggle, action("assert", "Sync", checked=wanted))
    assert fake.taps == taps
    assert fake.dumps == len(screens)


def test_a_failed_dump_inside_an_if_absent_block_is_not_an_absence(tmp_path):
    fake = BlindDevice(screen("A"))
    with pytest.raises(StepError, match="dump failed"):
        run_setup(tmp_path, fake, action("if_absent", "Brave", steps=[action("tap", "A")]))
    assert fake.taps == []
