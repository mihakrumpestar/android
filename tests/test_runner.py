"""Step execution against a fake device: caching, targeting, transfer, waiting."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from support import ENVELOPE, VALID, FakeDevice, recipe_from, recipe_in, xml_node, xml_screen

from uiu import artifacts, runner, vault
from uiu.device import DeviceError, ShellResult
from uiu.recipe import Selector, Step
from uiu.runner import Runner, StepError, export_paths, merge_file, run
from uiu.vault import Vault, VaultError

_NEWEST_PREFIX = "/sdcard/Download/obtainium-export-"
_NEWEST_PATTERN = _NEWEST_PREFIX + "????-??-??T??-??-??.[0-9]*[0-9].json"
_NEWEST_MANUAL = _NEWEST_PREFIX + "2026-12-02T12-30-02.123.json"


def test_a_wait_that_matched_pays_for_one_dump():
    screen = xml_screen(xml_node(desc="Settings", clickable=True, bounds="[0,0,200,100]"))
    fake = FakeDevice(screen)
    recipe = recipe_in(Path("."))
    worker = Runner(fake, recipe)

    worker._wait(Step(kind="wait", selector=Selector(desc="Settings"), timeout=1))
    worker._tap(Step(kind="tap", selector=Selector(desc="Settings")))

    assert fake.dumps == 1
    assert fake.taps == [(100, 50)]


def test_optional_tap_that_misses_is_not_an_error():
    fake = FakeDevice(xml_screen(xml_node(text="Home")))
    worker = Runner(fake, recipe_in(Path(".")))

    worker._tap(Step(kind="tap", selector=Selector(desc="Dialog"), optional=True))

    assert fake.taps == []


def test_required_tap_that_misses_says_so():
    fake = FakeDevice(xml_screen(xml_node(text="Home")))
    worker = Runner(fake, recipe_in(Path(".")))

    with pytest.raises(Exception, match="no matching node"):
        worker._tap(Step(kind="tap", selector=Selector(desc="Dialog")))


def test_long_press_uses_the_duration():
    screen = xml_screen(xml_node(id="app:id/clock", clickable=True, bounds="[0,0,100,100]"))
    fake = FakeDevice(screen)
    worker = Runner(fake, recipe_in(Path(".")))

    worker._tap(Step(kind="tap", selector=Selector(resource_id="app:id/clock"), duration=800))

    assert fake.long_presses == [(50, 50, 800)]
    assert fake.taps == []


def test_typing_taps_the_field_then_sets_its_text():
    screen = xml_screen(
        xml_node(
            id="android:id/title",
            cls="android.widget.EditText",
            text="old.txt",
            bounds="[100,100,900,200]",
        )
    )
    fake = FakeDevice(screen)
    worker = Runner(fake, recipe_in(Path(".")))

    worker._type(
        Step(
            kind="type",
            selector=Selector(resource_id="android:id/title", class_name="android.widget.EditText"),
            text="demo.json",
        )
    )

    assert fake.taps == [(500, 150)]
    assert fake.texts == ["demo.json"]


def test_clearing_verifies_the_field_is_empty():
    dirty = xml_screen(
        xml_node(id="android:id/title", cls="android.widget.EditText", text="old.txt")
    )
    empty = xml_screen(xml_node(id="android:id/title", cls="android.widget.EditText", text=""))
    fake = FakeDevice([dirty, empty])
    worker = Runner(fake, recipe_in(Path(".")))

    worker._clear(
        Step(
            kind="clear",
            selector=Selector(resource_id="android:id/title", class_name="android.widget.EditText"),
        )
    )

    assert fake.cleared == 1
    assert fake.dumps == 2


def test_clearing_falls_back_to_deletes_and_reports_a_stuck_field():
    dirty = xml_screen(
        xml_node(id="android:id/title", cls="android.widget.EditText", text="old.txt")
    )
    fake = FakeDevice(dirty)
    worker = Runner(fake, recipe_in(Path(".")))

    with pytest.raises(Exception, match="still holds"):
        worker._clear(
            Step(
                kind="clear",
                selector=Selector(
                    resource_id="android:id/title", class_name="android.widget.EditText"
                ),
            )
        )

    assert ["input", "keyevent"] + ["KEYCODE_DEL"] * len("old.txt") in fake.shells


def test_newest_takes_the_match_this_run_produced(tmp_path):
    fake = FakeDevice(xml_screen())
    worker = Runner(fake, recipe_in(tmp_path))
    pattern = "/sdcard/Download/demo-*.json"
    worker.reserve_newest_exports(newest_backup(pattern))
    fake.sizes["/sdcard/Download/demo-7.json"] = 10
    fake.remote_times["/sdcard/Download/demo-7.json"] = 1500

    assert worker.newest(pattern) == "/sdcard/Download/demo-7.json"


def test_newest_refuses_a_path_outside_sdcard(tmp_path):
    fake = FakeDevice(xml_screen())
    worker = Runner(fake, recipe_in(tmp_path))
    pattern = "/sdcard/Download/demo-*.json"
    worker.reserve_newest_exports(newest_backup(pattern))
    fake.reply = lambda command: (
        ShellResult(0, "/data/local/tmp/demo-7.json\0") if command[0] == "find" else None
    )

    with pytest.raises(DeviceError, match="unexpected listing"):
        worker.newest(pattern)


def test_pull_splits_the_private_half_into_a_private_file(tmp_path):
    body = artifacts.dumps({"apps": [{"id": "a"}, {"id": "bank", "name": "B"}]})
    fake = FakeDevice(xml_screen(xml_node(text="x")))
    fake.pull_body = body
    recipe = recipe_in(tmp_path, {**VALID, "private": ["apps[id=bank]"]})
    worker = Runner(fake, recipe)
    run_dir = tmp_path / "run"
    worker.tmp = run_dir
    run_dir.mkdir()
    worker.await_file = lambda path: None

    worker._pull(Step(kind="pull", source="/sdcard/Download/demo.json", target="demo.json"))

    assert json.loads((tmp_path / "demo.json").read_bytes()) == {"apps": [{"id": "a"}]}
    overlay = tmp_path / "demo.private.json"
    assert json.loads(overlay.read_bytes()) == {"apps": [{"id": "bank", "name": "B"}]}
    assert stat.S_IMODE(overlay.stat().st_mode) == 0o600


def test_push_sends_the_merged_export_from_a_private_temp_file(tmp_path):
    (tmp_path / "demo.json").write_bytes(artifacts.dumps({"apps": [{"id": "a"}]}))
    (tmp_path / "demo.private.json").write_bytes(
        artifacts.dumps({"apps": [{"id": "bank", "name": "B"}]})
    )
    recipe = recipe_in(tmp_path, {**VALID, "private": ["apps[id=bank]"]})
    fake = FakeDevice(xml_screen(xml_node(text="x")))
    worker = Runner(fake, recipe)
    run_dir = tmp_path / "run"
    worker.tmp = run_dir
    run_dir.mkdir()

    worker._push(Step(kind="push", source="demo.json", target="/sdcard/Download/demo.json"))

    (sent, remote) = fake.pushes[0]
    assert remote == "/sdcard/Download/demo.json"
    assert json.loads(sent.read_bytes()) == {"apps": [{"id": "a"}, {"id": "bank", "name": "B"}]}
    assert stat.S_IMODE(sent.stat().st_mode) == 0o600


def test_push_refuses_when_the_private_half_is_missing(tmp_path):
    (tmp_path / "demo.json").write_bytes(artifacts.dumps({"apps": []}))
    recipe = recipe_in(tmp_path, {**VALID, "private": ["apps[id=bank]"]})
    worker = Runner(FakeDevice(xml_screen(xml_node(text="x"))), recipe)

    with pytest.raises(Exception, match="needs it beside the artifact"):
        worker._push(Step(kind="push", source="demo.json", target="/sdcard/Download/demo.json"))


def test_push_sends_the_artifact_from_the_export_root(tmp_path):
    app_dir = tmp_path / "apps" / "demo"
    app_dir.mkdir(parents=True)
    export = tmp_path / "secrets" / "demo"
    export.mkdir(parents=True)
    (export / "demo.json").write_bytes(b'{"keep": 1}')
    recipe = recipe_in(app_dir)
    recipe.blob_dir = export
    fake = FakeDevice(xml_screen(xml_node(text="x")))
    worker = Runner(fake, recipe)

    worker._push(Step(kind="push", source="demo.json", target="/sdcard/Download/demo.json"))

    assert fake.pushes == [(export / "demo.json", "/sdcard/Download/demo.json")]


def test_push_stages_a_covered_artifact_as_plaintext(tmp_path):
    export = tmp_path / "secrets" / "demo"
    export.mkdir(parents=True)
    (export / "demo.json").write_bytes(ENVELOPE)
    recipe = recipe_from(VALID)
    recipe.dir = tmp_path / "apps" / "demo"
    recipe.blob_dir = export
    recipe.vault = Vault(
        export.parent,
        identity=lambda: "AGE-SECRET-KEY-1",
        run=lambda argv, body: b'{"keep": 1}',
    )
    fake = FakeDevice(xml_screen(xml_node(text="x")))
    worker = Runner(fake, recipe)
    run_dir = tmp_path / "run"
    worker.tmp = run_dir
    run_dir.mkdir()

    worker._push(Step(kind="push", source="demo.json", target="/sdcard/Download/demo.json"))

    assert fake.pushed == [("/sdcard/Download/demo.json", b'{"keep": 1}')]
    staged = fake.pushes[0][0]
    assert staged.parent == run_dir
    assert stat.S_IMODE(staged.stat().st_mode) == 0o600


def test_publish_writes_envelopes_into_the_private_tree(tmp_path):
    recipe = recipe_in(tmp_path, {**VALID, "private": ["settings.token"]})
    bodies: list[bytes] = []
    destinations: list[str] = []

    def run(argv, body):
        assert "encrypt" in argv
        bodies.append(body)
        destinations.append(argv[-2])
        return ENVELOPE

    recipe.vault = Vault(tmp_path, identity=lambda: "AGE-SECRET-KEY-1", run=run)
    worker = Runner(FakeDevice(xml_screen(xml_node(text="x"))), recipe)
    public = artifacts.dumps({"settings": {"token": ""}})
    private = artifacts.dumps({"settings": {"token": "secret"}})

    worker.publish(recipe.artifact_path(), public, private)

    assert vault.encrypted(recipe.artifact_path().read_bytes())
    assert vault.encrypted(recipe.private_path().read_bytes())
    assert bodies == [public, private]
    assert destinations == [str(recipe.artifact_path()), str(recipe.private_path())]


def test_publish_renames_the_overlay_before_the_artifact(tmp_path, monkeypatch):
    recipe = recipe_in(tmp_path, {**VALID, "private": ["settings.token"]})

    def run(argv, _body):
        assert "encrypt" in argv
        return ENVELOPE

    recipe.vault = Vault(tmp_path, identity=lambda: "AGE-SECRET-KEY-1", run=run)
    worker = Runner(FakeDevice(xml_screen(xml_node(text="x"))), recipe)
    replaced: list[Path] = []
    overlay_seen: list[bytes] = []
    real = os.replace

    def replace(source, target):
        replaced.append(Path(target))
        if Path(target) == recipe.artifact_path():
            # The artifact rename must not be the first time a reader can see
            # the pair: the overlay is already in place when it happens.
            overlay_seen.append(recipe.private_path().read_bytes())
        real(source, target)

    monkeypatch.setattr(runner.os, "replace", replace)

    worker.publish(
        recipe.artifact_path(),
        artifacts.dumps({"settings": {"token": ""}}),
        artifacts.dumps({"settings": {"token": "secret"}}),
    )

    assert replaced == [recipe.private_path(), recipe.artifact_path()]
    assert overlay_seen == [ENVELOPE]
    assert vault.encrypted(recipe.artifact_path().read_bytes())


def test_a_failed_overlay_encryption_leaves_the_pair_untouched(tmp_path):
    app_dir = tmp_path / "apps" / "demo"
    app_dir.mkdir(parents=True)
    export = tmp_path / "secrets" / "demo"
    export.mkdir(parents=True)
    recipe = recipe_from({**VALID, "private": ["settings.token"]})
    recipe.dir = app_dir
    recipe.data_dir = export
    recipe.blob_dir = app_dir
    final = recipe.artifact_path()
    overlay = recipe.private_path()
    final.write_bytes(b"old artifact")
    overlay.write_bytes(b"old overlay")

    def run(argv, body):
        if str(argv[-2]) == str(overlay):
            raise VaultError("no identity matched any of the recipients")
        return ENVELOPE

    recipe.vault = Vault(export.parent, identity=lambda: "AGE-SECRET-KEY-1", run=run)
    worker = Runner(FakeDevice(xml_screen(xml_node(text="x"))), recipe)

    with pytest.raises(VaultError, match="no identity matched"):
        worker.publish(final, b"new artifact", b"new overlay")

    assert final.read_bytes() == b"old artifact"
    assert overlay.read_bytes() == b"old overlay"
    assert sorted(entry.name for entry in tmp_path.rglob("*.tmp")) == []


def test_merge_file_decrypts_both_halves(tmp_path):
    recipe = recipe_in(tmp_path, {**VALID, "private": ["apps[id=bank]"]})
    public = artifacts.dumps({"apps": [{"id": "a"}, {"id": "bank", "name": "B"}]})
    private = artifacts.dumps({"apps": [{"id": "bank", "name": "B"}]})
    (tmp_path / "demo.json").write_bytes(ENVELOPE)
    (tmp_path / "demo.private.json").write_bytes(ENVELOPE)

    def run(argv, body):
        return private if str(argv[-1]).endswith(".private.json") else public

    recipe.vault = Vault(tmp_path, identity=lambda: "AGE-SECRET-KEY-1", run=run)

    assert json.loads(merge_file(recipe)) == {"apps": [{"id": "a"}, {"id": "bank", "name": "B"}]}


def test_capture_writes_an_envelope_into_the_private_tree(tmp_path):
    export = tmp_path / "secrets" / "demo"
    recipe = recipe_from(VALID)
    recipe.dir = tmp_path / "apps" / "demo"
    recipe.data_dir = export
    recipe.blob_dir = export
    bodies: list[bytes] = []

    def run(argv, body):
        assert "encrypt" in argv
        bodies.append(body)
        return ENVELOPE

    recipe.vault = Vault(export.parent, identity=lambda: "AGE-SECRET-KEY-1", run=run)
    worker = Runner(FakeDevice(xml_screen(xml_node(text="Home"))), recipe)

    worker._capture(Step(kind="capture", name="home"))

    path = export / "demo.d" / "home.xml"
    assert vault.encrypted(path.read_bytes())
    assert bodies and bodies[0].startswith(b"<hierarchy")
    assert sorted(entry.name for entry in path.parent.iterdir()) == ["home.xml"]


def test_push_sends_a_payload_from_beside_the_app_file(tmp_path):
    app_dir = tmp_path / "apps" / "demo"
    app_dir.mkdir(parents=True)
    (app_dir / "payload.json").write_bytes(b'{"keep": 1}')
    export = tmp_path / "secrets" / "demo"
    export.mkdir(parents=True)
    recipe = recipe_from(
        {
            "package": "com.example.demo",
            "setup": [{"push": {"from": "payload.json", "to": "/sdcard/Download/payload.json"}}],
        }
    )
    recipe.dir = app_dir
    recipe.blob_dir = export
    fake = FakeDevice(xml_screen(xml_node(text="x")))
    worker = Runner(fake, recipe)

    worker._push(Step(kind="push", source="payload.json", target="/sdcard/Download/payload.json"))

    assert fake.pushes == [(app_dir / "payload.json", "/sdcard/Download/payload.json")]


def test_push_of_a_payload_ignores_a_private_recipe_overlay(tmp_path):
    app_dir = tmp_path / "apps" / "demo"
    app_dir.mkdir(parents=True)
    (app_dir / "payload.json").write_bytes(b'{"keep": 1}')
    recipe = recipe_from({**VALID, "private": ["settings.token"]})
    recipe.dir = app_dir
    recipe.blob_dir = app_dir
    fake = FakeDevice(xml_screen(xml_node(text="x")))
    worker = Runner(fake, recipe)

    # No overlay exists here, so a merge attempt would fail instead of pushing.
    worker._push(Step(kind="push", source="payload.json", target="/sdcard/Download/payload.json"))

    assert fake.pushes == [(app_dir / "payload.json", "/sdcard/Download/payload.json")]


def test_scroll_is_a_swipe_of_the_screen_height():
    fake = FakeDevice(xml_screen(xml_node(text="x")))
    worker = Runner(fake, recipe_in(Path(".")))

    worker._scroll(Step(kind="scroll", direction="down", times=2))
    worker._scroll(Step(kind="scroll", direction="up", times=1))

    assert fake.swipes == [
        (540, 1755, 540, 585, 300),
        (540, 1755, 540, 585, 300),
        (540, 585, 540, 1755, 300),
    ]


def test_run_stops_the_app_and_cleans_the_device_paths(tmp_path):
    fake = FakeDevice(xml_screen(xml_node(text="Home", bounds="[0,0,10,10]")))
    recipe = recipe_in(tmp_path)
    (tmp_path / "demo.json").write_bytes(b"{}")
    steps = [
        Step(kind="key", code="KEYCODE_HOME"),
        Step(kind="push", source="demo.json", target="/sdcard/Download/demo.json"),
    ]

    run(fake, recipe, steps)

    assert fake.stopped == ["com.example.demo"]
    assert ["rm", "-f", "--", "/sdcard/Download/demo.json"] in fake.shells
    assert "/sdcard/Download/demo.json" not in fake.sizes
    assert fake.keys == ["KEYCODE_HOME"]
    assert fake.pushes == [(tmp_path / "demo.json", "/sdcard/Download/demo.json")]


@pytest.mark.parametrize(
    ("kind", "mode"),
    [("pull", stat.S_IFREG), ("pull", stat.S_IFLNK), ("push", stat.S_IFDIR)],
)
def test_run_refuses_an_existing_fixed_export_before_the_walk(tmp_path, kind, mode):
    remote = "/sdcard/Download/demo.json"
    fake = FakeDevice(xml_screen())
    fake.remote_modes[remote] = mode
    recipe = recipe_in(tmp_path)
    transfer = Step(
        kind=kind,
        source=remote if kind == "pull" else "demo.json",
        target="demo.json" if kind == "pull" else remote,
    )

    with pytest.raises(DeviceError, match="already exists"):
        run(fake, recipe, [Step(kind="push", source="demo.json", target="/sdcard/free"), transfer])

    assert fake.remote_modes[remote] == mode
    assert fake.stopped == fake.launched == fake.pulls == fake.pushes == []
    assert not any(isinstance(cmd, list) and cmd[0] == "rm" for cmd in fake.shells)


@pytest.mark.parametrize(
    "path", ["/sdcard", "/sdcard/Download/", "/sdcard//demo", "/sdcard/../data/x", "/sdcard/a*"]
)
def test_run_validates_nested_fixed_paths_before_the_walk(tmp_path, path):
    fake = FakeDevice(xml_screen())
    recipe = recipe_in(tmp_path)
    nested = Step(
        kind="if_absent",
        selector=Selector(text="Skip"),
        steps=(Step(kind="pull", source=path, target="demo.json"),),
    )

    with pytest.raises(DeviceError, match="not an exact file under /sdcard"):
        run(fake, recipe, [*recipe.backup, nested])

    assert fake.stopped == fake.launched == fake.pulls == fake.shells == []


@pytest.mark.parametrize("failure", [None, StepError, KeyboardInterrupt])
def test_run_removes_new_fixed_export_even_if_the_walk_does_not_finish(tmp_path, failure):
    remote = "/sdcard/Download/demo.json"
    recipe = recipe_in(tmp_path)

    class ExportingDevice(FakeDevice):
        def launch(self, component, clear=False):
            super().launch(component, clear)
            self.sizes[remote] = 2
            if failure is KeyboardInterrupt:
                raise KeyboardInterrupt
            if failure is StepError:
                raise DeviceError("export UI failed after writing")

    fake = ExportingDevice(xml_screen())
    fake.pull_body = b"{}"
    if failure is None:
        run(fake, recipe, recipe.backup)
        assert recipe.artifact_path().read_bytes() == b"{}"
    else:
        with pytest.raises(failure):
            run(fake, recipe, recipe.backup)
        assert fake.pulls == []

    assert remote not in fake.sizes
    assert fake.shells.count(["rm", "-f", "--", remote]) == 1


@pytest.mark.parametrize("rm_status", [0, 1], ids=["unremoved", "permission-denied"])
def test_run_prioritizes_failed_fixed_cleanup_but_still_checks_other_paths(tmp_path, rm_status):
    remote = "/sdcard/Download/demo.json"
    other = "/sdcard/Download/other.json"
    recipe = recipe_in(tmp_path)

    class ExportingDevice(FakeDevice):
        def launch(self, component, clear=False):
            self.sizes.update({remote: 2, other: 2})
            raise DeviceError("export UI failed after writing")

    def reply(command):
        if command == ["rm", "-f", "--", remote]:
            return ShellResult(rm_status, "Permission denied" if rm_status else "")
        return None

    fake = ExportingDevice(xml_screen(), reply=reply)
    steps = [*recipe.backup, Step(kind="pull", source=other, target="other.json")]

    with pytest.raises(DeviceError, match="device file cleanup failed") as caught:
        run(fake, recipe, steps)

    assert remote in str(caught.value)
    assert ("Permission denied" if rm_status else "still exists after rm") in str(caught.value)
    assert isinstance(caught.value.__cause__, StepError)
    assert "export UI failed after writing" in str(caught.value.__cause__)
    assert remote in fake.sizes
    assert other not in fake.sizes


def test_run_reports_the_step_that_failed(tmp_path):
    fake = FakeDevice(xml_screen(xml_node(text="Home")))
    recipe = recipe_in(tmp_path)

    with pytest.raises(StepError, match=r"step 1 \(tap\): no matching node"):
        run(fake, recipe, [Step(kind="tap", selector=Selector(desc="Missing"))])


def test_run_does_not_read_the_device_clock_without_a_newest_pull(tmp_path):
    fake = FakeDevice(xml_screen(xml_node(text="Home")))
    recipe = recipe_in(tmp_path)
    run(fake, recipe, [Step(kind="key", code="KEYCODE_HOME")])
    assert fake.clock_reads == 0


def newest_backup(pattern: str = _NEWEST_PATTERN) -> list[Step]:
    return [
        Step(kind="launch", component="com.example.demo/.MainActivity"),
        Step(kind="pull", source=pattern, target="demo.json", newest=True),
    ]


def test_run_cleans_only_the_new_manual_export_before_publishing(tmp_path):
    old = _NEWEST_PREFIX + "2026-12-01T12-30-02.123.json"
    auto = _NEWEST_PREFIX + "2026-12-02T12-30-02.123-auto.json"
    recipe = recipe_in(tmp_path)

    class ExportingDevice(FakeDevice):
        def launch(self, component, clear=False):
            self.sizes.update({_NEWEST_MANUAL: 2, auto: 5})
            self.remote_times[old] = self.clock + 1

    def reply(command):
        if command == ["rm", "-f", "--", _NEWEST_MANUAL]:
            assert not recipe.artifact_path().exists()

    fake = ExportingDevice(xml_screen(), reply=reply)
    fake.sizes[old] = 37
    fake.remote_times[old] = fake.clock - 5
    fake.pull_body = b"{}"

    run(fake, recipe, newest_backup())

    assert fake.clock_reads == 1
    assert recipe.artifact_path().read_bytes() == b"{}"
    assert fake.sizes == {old: 37, auto: 5}
    assert [path for path, _ in fake.pulls] == [_NEWEST_MANUAL]


@pytest.mark.parametrize("fresh", [True, False], ids=["fresh", "stale"])
def test_run_cleans_newest_export_if_the_ui_fails_before_pull(tmp_path, fresh):
    class ExportingDevice(FakeDevice):
        def launch(self, component, clear=False):
            self.sizes[_NEWEST_MANUAL] = 2
            self.remote_times[_NEWEST_MANUAL] = self.clock if fresh else self.clock - 1
            raise DeviceError("UI failed after writing")

    fake = ExportingDevice(xml_screen())

    with pytest.raises(StepError, match="UI failed after writing"):
        run(fake, recipe_in(tmp_path), newest_backup())

    assert (_NEWEST_MANUAL not in fake.sizes) == fresh
    assert fake.pulls == []


def test_run_cleans_claimed_newest_export_when_the_pull_is_interrupted(tmp_path):
    class ExportingDevice(FakeDevice):
        def launch(self, component, clear=False):
            self.sizes[_NEWEST_MANUAL] = 2

        def pull(self, remote, local):
            assert remote == _NEWEST_MANUAL
            raise KeyboardInterrupt

    fake = ExportingDevice(xml_screen())
    recipe = recipe_in(tmp_path)

    with pytest.raises(KeyboardInterrupt):
        run(fake, recipe, newest_backup())

    assert _NEWEST_MANUAL not in fake.sizes
    assert not recipe.artifact_path().exists()


def test_run_does_not_publish_when_newest_cleanup_cannot_verify_absence(tmp_path):
    class ExportingDevice(FakeDevice):
        def launch(self, component, clear=False):
            self.sizes[_NEWEST_MANUAL] = 2

    def reply(command):
        if command == ["rm", "-f", "--", _NEWEST_MANUAL]:
            return ShellResult(0, "")
        return None

    fake = ExportingDevice(xml_screen(), reply=reply)
    fake.pull_body = b"{}"
    recipe = recipe_in(tmp_path)

    with pytest.raises(StepError, match="device file cleanup failed: still exists after rm"):
        run(fake, recipe, newest_backup())

    assert _NEWEST_MANUAL in fake.sizes
    assert not recipe.artifact_path().exists()


def test_run_does_not_pull_or_remove_a_newest_symlink(tmp_path):
    class ExportingDevice(FakeDevice):
        def launch(self, component, clear=False):
            self.remote_modes[_NEWEST_MANUAL] = stat.S_IFLNK

    fake = ExportingDevice(xml_screen())

    with pytest.raises(StepError, match="not a regular file"):
        run(fake, recipe_in(tmp_path), newest_backup())

    assert fake.remote_modes[_NEWEST_MANUAL] == stat.S_IFLNK
    assert fake.pulls == []
    assert not any(isinstance(cmd, list) and cmd[0] == "rm" for cmd in fake.shells)


@pytest.mark.parametrize("late", [False, True], ids=["before-pull", "during-pull"])
def test_run_refuses_ambiguous_newest_matches_without_removing_either(tmp_path, late):
    other = _NEWEST_PREFIX + "2026-12-02T12-30-03.123.json"
    recipe = recipe_in(tmp_path)

    class ExportingDevice(FakeDevice):
        def launch(self, component, clear=False):
            self.sizes[_NEWEST_MANUAL] = 2
            if not late:
                self.sizes[other] = 4

        def pull(self, remote, local):
            super().pull(remote, local)
            self.sizes[other] = 4

    fake = ExportingDevice(xml_screen())
    fake.pull_body = b"{}"

    with pytest.raises(StepError, match="multiple new files"):
        run(fake, recipe, newest_backup())

    assert fake.sizes == {_NEWEST_MANUAL: 2, other: 4}
    assert not recipe.artifact_path().exists()
    assert not any(isinstance(cmd, list) and cmd[0] == "rm" for cmd in fake.shells)


def test_run_does_not_try_to_attribute_newest_again_after_listing_fails(tmp_path):
    recipe = recipe_in(tmp_path)

    def reply(command):
        if command[0] == "find" and fake.launched:
            listing_count = sum(cmd[0] == "find" for cmd in fake.shells)
            if listing_count == 2:
                return ShellResult(1, "Permission denied")
        return None

    class ExportingDevice(FakeDevice):
        def launch(self, component, clear=False):
            super().launch(component, clear)
            self.sizes[_NEWEST_MANUAL] = 2

    fake = ExportingDevice(xml_screen(), reply=reply)
    fake.pull_body = b"{}"

    with pytest.raises(StepError, match="listing .*Permission denied"):
        run(fake, recipe, newest_backup())

    assert _NEWEST_MANUAL in fake.sizes
    assert fake.pulls == []
    assert not any(isinstance(cmd, list) and cmd[0] == "rm" for cmd in fake.shells)


@pytest.mark.parametrize(
    "pattern",
    [
        "/data/local/tmp/demo-*.json",
        "/sdcard/d*/demo-*.json",
        "/sdcard/../Download/demo-*.json",
        "/sdcard/Download/demo-[a.json",
        "/sdcard/Download/{{artifact}}",
    ],
)
def test_run_rejects_an_invalid_expanded_newest_glob_before_device_mutation(tmp_path, pattern):
    fake = FakeDevice(xml_screen())
    recipe = recipe_in(tmp_path).with_artifact("demo;bad-*.json")

    with pytest.raises(DeviceError, match="needs a literal directory and safe basename"):
        run(fake, recipe, newest_backup(pattern))

    assert fake.clock_reads == 0
    assert fake.stopped == fake.launched == fake.pulls == fake.shells == []


def test_export_paths_skips_a_newest_source(tmp_path):
    recipe = recipe_in(tmp_path)
    steps = [
        Step(kind="pull", source="/sdcard/Download/demo-*.json", target="demo.json", newest=True),
        Step(kind="pull", source="/sdcard/Download/demo.json", target="demo.json"),
        Step(kind="push", source="demo.json", target="/sdcard/Download/demo.json"),
    ]
    assert export_paths(steps, recipe) == [
        "/sdcard/Download/demo.json",
        "/sdcard/Download/demo.json",
    ]


def test_type_invalidates_the_screen_read(tmp_path):
    alpha = xml_screen(xml_node(text="Delete", clickable=True, bounds="[0,0,100,50]"))
    beta = xml_screen(xml_node(text="Other", clickable=True, bounds="[0,0,100,50]"))
    fake = FakeDevice([alpha, beta])
    worker = Runner(fake, recipe_in(tmp_path))

    worker._wait(Step(kind="wait", selector=Selector(text="Delete"), timeout=1))
    worker._type(Step(kind="type", text="new"))
    with pytest.raises(Exception, match="no matching node"):
        worker._tap(Step(kind="tap", selector=Selector(text="Delete")))

    assert fake.dumps == 2
    assert fake.taps == []


def test_failed_split_leaves_the_previous_artifact_untouched(tmp_path):
    old = artifacts.dumps({"apps": [{"id": "a"}]})
    (tmp_path / "demo.json").write_bytes(old)
    fake = FakeDevice(xml_screen(xml_node(text="x")))
    fake.pull_body = artifacts.dumps({"apps": [{"id": "renamed"}]})
    recipe = recipe_in(tmp_path, {**VALID, "private": ["apps[id=bank]"]})
    worker = Runner(fake, recipe)
    run_dir = tmp_path / "run"
    worker.tmp = run_dir
    run_dir.mkdir()
    worker.await_file = lambda path: None

    with pytest.raises(Exception, match="matches nothing"):
        worker._pull(Step(kind="pull", source="/sdcard/Download/demo.json", target="demo.json"))

    assert (tmp_path / "demo.json").read_bytes() == old
    assert not (tmp_path / "demo.private.json").exists()
    assert list(run_dir.iterdir())


def test_pull_warns_about_a_private_path_the_export_lacks(tmp_path, capsys):
    fake = FakeDevice(xml_screen(xml_node(text="x")))
    fake.pull_body = artifacts.dumps({"keep": 1})
    recipe = recipe_in(tmp_path, {**VALID, "private": ["data.location.value"]})
    worker = Runner(fake, recipe)
    run_dir = tmp_path / "run"
    worker.tmp = run_dir
    run_dir.mkdir()
    worker.await_file = lambda path: None

    worker._pull(Step(kind="pull", source="/sdcard/Download/demo.json", target="demo.json"))

    assert "data.location.value matches nothing" in capsys.readouterr().err
    assert json.loads((tmp_path / "demo.json").read_bytes()) == {"keep": 1}


def test_pull_refuses_a_private_file_without_loaded_selectors(tmp_path):
    fake = FakeDevice(xml_screen(xml_node(text="x")))
    fake.pull_body = artifacts.dumps({"token": "secret"})
    recipe = recipe_in(tmp_path, {**VALID, "private": "private.json"})
    worker = Runner(fake, recipe)
    run_dir = tmp_path / "run"
    worker.tmp = run_dir
    run_dir.mkdir()
    worker.await_file = lambda path: None

    with pytest.raises(Exception, match="selectors were not loaded"):
        worker._pull(Step(kind="pull", source="/sdcard/Download/demo.json", target="demo.json"))

    assert not (tmp_path / "demo.json").exists()
