"""Step execution against a fake device: caching, targeting, transfer, waiting."""

from __future__ import annotations

import io
import json
import stat
import zipfile
from pathlib import Path

import pytest
from support import ENVELOPE, VALID, FakeDevice, recipe_from, recipe_in, xml_node, xml_screen

from uiu import artifacts, publication, vault
from uiu.device import DeviceError, ShellResult
from uiu.recipe import Selector, Step
from uiu.runner import Runner, StepError, export_paths, merge_file, run
from uiu.vault import Vault, VaultError

pytestmark = pytest.mark.usefixtures("ui_clock")

_NEWEST_PREFIX = "/sdcard/Download/obtainium-export-"
_NEWEST_PATTERN = _NEWEST_PREFIX + "????-??-??T??-??-??.[0-9]*[0-9].json"
_NEWEST_MANUAL = _NEWEST_PREFIX + "2026-12-02T12-30-02.123.json"
REMOTE = "/sdcard/Download/demo.json"
PUSH = Step("push", source="demo.json", target=REMOTE)
PULL = Step("pull", source=REMOTE, target="demo.json")
TITLE = Selector(resource_id="android:id/title", class_name="android.widget.EditText")
SYNC = Selector(text="Sync")
BANK = {**VALID, "private": ["apps[id=bank]"]}
TOKEN = {**VALID, "private": ["settings.token"]}
PUBLIC = {"apps": [{"id": "a"}]}
OVERLAY = {"apps": [{"id": "bank", "name": "B"}]}
MERGED = {"apps": [{"id": "a"}, {"id": "bank", "name": "B"}]}


@pytest.fixture
def recipe(tmp_path):
    return recipe_in(tmp_path)


@pytest.fixture
def fake():
    return FakeDevice(xml_screen())


def on_screen(*screens):
    device = FakeDevice(screens)
    return Runner(device, recipe_in(Path("."))), device


def title_screen(text, bounds="[0,0,100,100]"):
    field = xml_node(id=TITLE.resource_id, cls=TITLE.class_name, text=text, bounds=bounds)
    return xml_screen(field)


def test_a_wait_that_matched_pays_for_one_dump():
    screen = xml_screen(xml_node(desc="Settings", clickable=True, bounds="[0,0,200,100]"))
    worker, fake = on_screen(screen)
    settings = Selector(desc="Settings")
    worker._wait(Step("wait", selector=settings, timeout=1))
    worker._tap(Step("tap", selector=settings))

    assert fake.dumps == 1
    assert fake.taps == [(100, 50)]


@pytest.mark.parametrize("kind", ["assert", "ensure", "if_absent", "wait"])
def test_a_label_without_a_checkable_control_is_not_unchecked(kind, recipe):
    fake = FakeDevice(xml_screen(xml_node(text="Sync", clickable=True)))
    step = Step(
        kind,
        selector=SYNC,
        checked=False,
        timeout=0.01,
        steps=(Step("key", code="BACK"),) if kind == "if_absent" else (),
    )
    with pytest.raises(StepError, match="checkable"):
        run(fake, recipe, [step])
    assert not fake.taps and not fake.keys


def test_ensure_waits_through_a_repaint_after_one_tap(recipe):
    label = xml_node(text="Sync", bounds="[0,0,200,100]")
    switch = xml_node(checkable=True, checked=True, bounds="[800,0,1000,100]")
    off = xml_node(checkable=True, bounds="[800,0,1000,100]")
    fake = FakeDevice(
        [
            xml_screen(label, switch),
            xml_screen(label),
            xml_screen(xml_node(text="Loading")),
            xml_screen(label, off),
        ]
    )
    run(fake, recipe, [Step("ensure", selector=SYNC, checked=False)])
    assert fake.taps == [(900, 50)]
    assert fake.dumps == 4


@pytest.mark.parametrize("optional", [True, False], ids=["optional", "required"])
def test_only_optional_taps_can_miss(optional):
    worker, fake = on_screen(xml_screen(xml_node(text="Home")))
    step = Step("tap", selector=Selector(desc="Dialog"), optional=optional)
    if optional:
        worker._tap(step)
    else:
        with pytest.raises(Exception, match="no matching node"):
            worker._tap(step)
    assert fake.taps == []


def test_long_press_uses_the_duration():
    screen = xml_screen(xml_node(id="app:id/clock", clickable=True, bounds="[0,0,100,100]"))
    worker, fake = on_screen(screen)
    worker._tap(Step("tap", selector=Selector(resource_id="app:id/clock"), duration=800))

    assert fake.long_presses == [(50, 50, 800)]
    assert fake.taps == []


def test_typing_taps_the_field_then_sets_its_text():
    worker, fake = on_screen(title_screen("old.txt", "[100,100,900,200]"))
    worker._type(Step("type", selector=TITLE, text="demo.json"))
    assert fake.taps == [(500, 150)]
    assert fake.texts == ["demo.json"]


def test_clearing_verifies_the_field_is_empty():
    worker, fake = on_screen(title_screen("old.txt"), title_screen(""))
    worker._clear(Step("clear", selector=TITLE))
    assert fake.cleared == 1
    assert fake.dumps == 2


def test_clearing_falls_back_to_deletes_and_reports_a_stuck_field():
    worker, fake = on_screen(title_screen("old.txt"))
    with pytest.raises(Exception, match="still holds"):
        worker._clear(Step("clear", selector=TITLE))

    assert ["input", "keyevent"] + ["KEYCODE_DEL"] * len("old.txt") in fake.shells


@pytest.fixture
def reserved(fake, recipe):
    worker = Runner(fake, recipe)
    pattern = "/sdcard/Download/demo-*.json"
    worker.reserve_newest_exports(newest_backup(pattern))
    return worker, pattern


def test_newest_takes_the_match_this_run_produced(reserved, fake):
    worker, pattern = reserved
    path = "/sdcard/Download/demo-7.json"
    fake.sizes[path] = 10
    fake.remote_times[path] = 1500
    assert worker.newest(pattern) == path


def test_newest_refuses_a_path_outside_sdcard(reserved, fake):
    worker, pattern = reserved
    fake.reply = lambda command: (
        ShellResult(0, "/data/local/tmp/demo-7.json\0") if command[0] == "find" else None
    )

    with pytest.raises(DeviceError, match="unexpected listing"):
        worker.newest(pattern)


def staged_runner(tmp_path, recipe):
    fake = FakeDevice(xml_screen(xml_node(text="x")))
    worker = Runner(fake, recipe)
    worker.tmp = tmp_path / "run"
    worker.tmp.mkdir()
    return worker, fake


def pull_private(tmp_path, data, private=BANK["private"]):
    worker, fake = staged_runner(tmp_path, recipe_in(tmp_path, {**VALID, "private": private}))
    fake.pull_body = artifacts.dumps(data)
    worker.await_file = lambda path: None
    worker._pull(PULL)


def test_pull_splits_the_private_half_into_a_private_file(tmp_path):
    pull_private(tmp_path, MERGED)
    assert json.loads((tmp_path / "demo.json").read_bytes()) == PUBLIC
    overlay = tmp_path / "demo.private.json"
    assert json.loads(overlay.read_bytes()) == OVERLAY
    assert stat.S_IMODE(overlay.stat().st_mode) == 0o600


def test_push_sends_the_merged_export_from_a_private_temp_file(tmp_path):
    (tmp_path / "demo.json").write_bytes(artifacts.dumps(PUBLIC))
    (tmp_path / "demo.private.json").write_bytes(artifacts.dumps(OVERLAY))
    worker, fake = staged_runner(tmp_path, recipe_in(tmp_path, BANK))
    worker._push(PUSH)
    sent, remote = fake.pushes[0]
    assert remote == REMOTE
    assert json.loads(sent.read_bytes()) == MERGED
    assert stat.S_IMODE(sent.stat().st_mode) == 0o600


def test_push_refuses_when_the_private_half_is_missing(tmp_path):
    (tmp_path / "demo.json").write_bytes(artifacts.dumps({"apps": []}))
    worker = Runner(FakeDevice(xml_screen(xml_node(text="x"))), recipe_in(tmp_path, BANK))
    with pytest.raises(Exception, match="needs it beside the artifact"):
        worker._push(PUSH)


@pytest.fixture
def app_dir(tmp_path):
    app_dir = tmp_path / "apps" / "demo"
    app_dir.mkdir(parents=True)
    return app_dir


@pytest.fixture
def export(tmp_path):
    export = tmp_path / "secrets" / "demo"
    export.mkdir(parents=True)
    return export


def test_push_sends_the_artifact_from_the_export_root(app_dir, export):
    (export / "demo.json").write_bytes(b'{"keep": 1}')
    recipe = recipe_in(app_dir)
    recipe.blob_dir = export
    fake = FakeDevice(xml_screen(xml_node(text="x")))
    Runner(fake, recipe)._push(PUSH)
    assert fake.pushes == [(export / "demo.json", REMOTE)]


def test_push_stages_a_covered_artifact_as_plaintext(tmp_path, export):
    (export / "demo.json").write_bytes(ENVELOPE)
    recipe = recipe_from(VALID)
    recipe.dir = tmp_path / "apps" / "demo"
    recipe.blob_dir = export
    recipe.vault = Vault(
        export.parent,
        identity=lambda: "AGE-SECRET-KEY-1",
        run=lambda argv, body: b'{"keep": 1}',
    )
    worker, fake = staged_runner(tmp_path, recipe)
    worker._push(PUSH)

    assert fake.pushed == [(REMOTE, b'{"keep": 1}')]
    staged = fake.pushes[0][0]
    assert staged.parent == tmp_path / "run"
    assert stat.S_IMODE(staged.stat().st_mode) == 0o600


@pytest.fixture
def sealed_pair(tmp_path):
    recipe = recipe_in(tmp_path, TOKEN)
    bodies: list[bytes] = []
    destinations: list[str] = []

    def run(argv, body):
        assert "encrypt" in argv
        bodies.append(body)
        destinations.append(argv[-2])
        return ENVELOPE

    recipe.vault = Vault(tmp_path, identity=lambda: "AGE-SECRET-KEY-1", run=run)
    return recipe, bodies, destinations


PUBLIC_TOKEN = artifacts.dumps({"settings": {"token": ""}})
PRIVATE_TOKEN = artifacts.dumps({"settings": {"token": "secret"}})


def test_publish_writes_envelopes_into_the_private_tree(sealed_pair):
    recipe, bodies, destinations = sealed_pair
    final, overlay = recipe.artifact_path(), recipe.private_path()
    publication.publish(recipe, final, PUBLIC_TOKEN, PRIVATE_TOKEN)
    assert vault.encrypted(final.read_bytes())
    assert vault.encrypted(overlay.read_bytes())
    assert stat.S_IMODE(final.stat().st_mode) == 0o644
    assert stat.S_IMODE(overlay.stat().st_mode) == 0o600
    assert bodies == [PUBLIC_TOKEN, PRIVATE_TOKEN]
    assert destinations == [str(final), str(overlay)]


def test_publish_renames_the_overlay_before_the_artifact(sealed_pair, monkeypatch):
    recipe, _, _ = sealed_pair
    final, overlay = recipe.artifact_path(), recipe.private_path()
    replaced: list[Path] = []
    overlay_seen: list[bytes] = []
    real = publication.os.replace

    def replace(source, target):
        replaced.append(Path(target))
        if Path(target) == final:
            # Readers must already see the overlay when the artifact appears.
            overlay_seen.append(overlay.read_bytes())
        real(source, target)

    monkeypatch.setattr(publication.os, "replace", replace)

    publication.publish(recipe, final, PUBLIC_TOKEN, PRIVATE_TOKEN)

    assert replaced == [overlay, final]
    assert overlay_seen == [ENVELOPE]
    assert vault.encrypted(final.read_bytes())


def test_a_failed_overlay_encryption_leaves_the_pair_untouched(tmp_path, app_dir, export):
    recipe = recipe_in(app_dir, TOKEN)
    recipe.data_dir = export
    final, overlay = recipe.artifact_path(), recipe.private_path()
    final.write_bytes(b"old artifact")
    overlay.write_bytes(b"old overlay")

    def run(argv, body):
        if str(argv[-2]) == str(overlay):
            raise VaultError("no identity matched any of the recipients")
        return ENVELOPE

    recipe.vault = Vault(export.parent, identity=lambda: "AGE-SECRET-KEY-1", run=run)

    with pytest.raises(VaultError, match="no identity matched"):
        publication.publish(recipe, final, b"new artifact", b"new overlay")

    assert final.read_bytes() == b"old artifact"
    assert overlay.read_bytes() == b"old overlay"
    assert not list(tmp_path.rglob("*.tmp"))


@pytest.mark.parametrize("failure", ["wrong-plaintext", "decryption-error", None])
def test_verified_publication_checks_both_staged_envelopes_before_replacement(tmp_path, failure):
    recipe = recipe_in(tmp_path, {**VALID, "private": ["token"]})
    final, overlay = recipe.artifact_path(), recipe.private_path()
    final.write_bytes(b"old artifact")
    overlay.write_bytes(b"old overlay")
    public, private = b'{"token":""}', b'{"token":"test-value"}'
    verified = []

    def invoke(argv, body):
        if "encrypt" in argv:
            return ENVELOPE
        staged = Path(argv[-1])
        assert staged.parent == tmp_path and staged not in (final, overlay)
        assert staged.read_bytes() == ENVELOPE
        assert final.read_bytes() == b"old artifact" and overlay.read_bytes() == b"old overlay"
        verified.append(staged)
        if overlay.name in staged.name:
            if failure == "decryption-error":
                raise VaultError("staged envelope not readable")
            return private if failure is None else b"wrong"
        return public

    recipe.vault = Vault(tmp_path, identity=lambda: "test-identity", run=invoke)
    if failure:
        with pytest.raises(VaultError):
            publication.publish(recipe, final, public, private, verify_seal=True)
        assert final.read_bytes() == b"old artifact" and overlay.read_bytes() == b"old overlay"
    else:
        publication.publish(recipe, final, public, private, verify_seal=True)
        assert final.read_bytes() == overlay.read_bytes() == ENVELOPE
    assert len(verified) == 2
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("existing", [True, False])
def test_failed_second_replace_restores_the_original_pair(tmp_path, monkeypatch, existing):
    recipe = recipe_in(tmp_path, TOKEN)
    final, overlay = recipe.artifact_path(), recipe.private_path()
    if existing:
        final.write_bytes(b"old artifact")
        overlay.write_bytes(b"old overlay")
    replace = publication.os.replace

    def fail_artifact(source, target):
        if target == final:
            assert overlay.read_bytes() == b"new overlay"
            raise OSError("second replace failed")
        replace(source, target)

    monkeypatch.setattr(publication.os, "replace", fail_artifact)
    with pytest.raises(OSError, match="second replace failed"):
        publication.publish(recipe, final, b"new artifact", b"new overlay")
    if existing:
        assert final.read_bytes() == b"old artifact"
        assert overlay.read_bytes() == b"old overlay"
    else:
        assert not final.exists() and not overlay.exists()
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("damage", ["not-zip", "truncated", "crc", "empty", "directory-only"])
def test_bad_zip_cannot_replace_the_last_backup(tmp_path, damage):
    recipe = recipe_in(tmp_path, {**VALID, "artifact": "demo.zip"})
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as file:
        file.writestr("first", b"one")
        file.writestr("second", b"two")
    good = archive.getvalue()
    recipe.artifact_path().write_bytes(good)
    empty = io.BytesIO()
    with zipfile.ZipFile(empty, "w") as file:
        if damage == "directory-only":
            file.mkdir("folder")
    fake = FakeDevice(xml_screen(xml_node(text="Home")))
    fake.pull_body = {
        "not-zip": b"not a zip",
        "truncated": good[:-12],
        "crc": good.replace(b"two", b"bad"),
    }.get(damage, empty.getvalue())

    with pytest.raises(StepError, match="ZIP"):
        run(fake, recipe, recipe.backup)
    assert recipe.artifact_path().read_bytes() == good


def test_merge_file_decrypts_both_halves(tmp_path):
    recipe = recipe_in(tmp_path, BANK)
    (tmp_path / "demo.json").write_bytes(ENVELOPE)
    (tmp_path / "demo.private.json").write_bytes(ENVELOPE)

    def run(argv, body):
        return artifacts.dumps(OVERLAY if str(argv[-1]).endswith(".private.json") else MERGED)

    recipe.vault = Vault(tmp_path, identity=lambda: "AGE-SECRET-KEY-1", run=run)

    assert json.loads(merge_file(recipe)) == MERGED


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
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert bodies and bodies[0].startswith(b"<hierarchy")
    assert sorted(entry.name for entry in path.parent.iterdir()) == ["home.xml"]


@pytest.mark.parametrize("private", [False, True], ids=["beside-app", "ignores-overlay"])
def test_push_sends_payload_from_beside_the_app_file(app_dir, export, private):
    remote = "/sdcard/Download/payload.json"
    (app_dir / "payload.json").write_bytes(b'{"keep": 1}')
    setup = [{"push": {"from": "payload.json", "to": remote}}]
    recipe = recipe_from(TOKEN if private else {"package": "com.example.demo", "setup": setup})
    recipe.dir = app_dir
    recipe.blob_dir = app_dir if private else export
    fake = FakeDevice(xml_screen(xml_node(text="x")))

    # No overlay exists here, so a merge attempt would fail instead of pushing.
    Runner(fake, recipe)._push(Step("push", source="payload.json", target=remote))
    assert fake.pushes == [(app_dir / "payload.json", remote)]


def test_scroll_is_a_swipe_of_the_screen_height(ui_clock):
    worker, fake = on_screen(xml_screen(xml_node(text="x")))
    worker._scroll(Step("scroll", direction="down", times=2))
    worker._scroll(Step("scroll", direction="up", times=1))

    assert ui_clock.slept == 3.0
    assert fake.swipes == [
        (540, 1755, 540, 585, 300),
        (540, 1755, 540, 585, 300),
        (540, 585, 540, 1755, 300),
    ]


def test_run_stops_the_app_and_cleans_the_device_paths(tmp_path, recipe):
    fake = FakeDevice(xml_screen(xml_node(text="Home", bounds="[0,0,10,10]")))
    (tmp_path / "demo.json").write_bytes(b"{}")
    run(fake, recipe, [Step("key", code="KEYCODE_HOME"), PUSH])

    assert fake.stopped == ["com.example.demo"]
    assert ["rm", "-f", "--", REMOTE] in fake.shells
    assert REMOTE not in fake.sizes
    assert fake.keys == ["KEYCODE_HOME"]
    assert fake.pushes == [(tmp_path / "demo.json", REMOTE)]


def assert_no_removals(fake):
    assert not any(isinstance(cmd, list) and cmd[0] == "rm" for cmd in fake.shells)


@pytest.mark.parametrize(
    "transfer,mode",
    [(PULL, stat.S_IFREG), (PULL, stat.S_IFLNK), (PUSH, stat.S_IFDIR)],
    ids=["pull-file", "pull-link", "push-dir"],
)
def test_run_refuses_an_existing_fixed_export_before_the_walk(recipe, fake, transfer, mode):
    fake.remote_modes[REMOTE] = mode
    with pytest.raises(DeviceError, match="already exists"):
        run(fake, recipe, [Step("push", source="demo.json", target="/sdcard/free"), transfer])

    assert fake.remote_modes[REMOTE] == mode
    assert fake.stopped == fake.launched == fake.pulls == fake.pushes == []
    assert_no_removals(fake)


@pytest.mark.parametrize(
    "path", ["/sdcard", "/sdcard/Download/", "/sdcard//demo", "/sdcard/../data/x", "/sdcard/a*"]
)
def test_run_validates_nested_fixed_paths_before_the_walk(recipe, fake, path):
    pull = Step("pull", source=path, target="demo.json")
    nested = Step("if_absent", selector=Selector(text="Skip"), steps=(pull,))
    with pytest.raises(DeviceError, match="not an exact file under /sdcard"):
        run(fake, recipe, [*recipe.backup, nested])

    assert fake.stopped == fake.launched == fake.pulls == fake.shells == []


class ExportingDevice(FakeDevice):
    """Create files only after preflight, optionally failing before the pull."""

    def __init__(self, *paths, failure=None, reply=None):
        super().__init__(xml_screen(), reply=reply)
        self.exports = {path: 2 for path in paths}
        self.failure = failure
        self.pull_body = b"{}"

    def launch(self, component, clear=False):
        super().launch(component, clear)
        self.sizes.update(self.exports)
        if self.failure is not None:
            raise self.failure


@pytest.mark.parametrize("failure", [None, StepError, KeyboardInterrupt])
def test_run_removes_new_fixed_export_even_if_the_walk_does_not_finish(recipe, failure):
    error = DeviceError("export UI failed after writing") if failure is StepError else failure
    fake = ExportingDevice(REMOTE, failure=error)
    if failure is None:
        run(fake, recipe, recipe.backup)
        assert recipe.artifact_path().read_bytes() == b"{}"
    else:
        with pytest.raises(failure):
            run(fake, recipe, recipe.backup)
        assert fake.pulls == []

    assert REMOTE not in fake.sizes
    assert fake.shells.count(["rm", "-f", "--", REMOTE]) == 1


@pytest.mark.parametrize("rm_status", [0, 1], ids=["unremoved", "permission-denied"])
def test_run_prioritizes_failed_fixed_cleanup_but_still_checks_other_paths(recipe, rm_status):
    other = "/sdcard/Download/other.json"

    def reply(command):
        if command == ["rm", "-f", "--", REMOTE]:
            return ShellResult(rm_status, "Permission denied" if rm_status else "")

    error = DeviceError("export UI failed after writing")
    fake = ExportingDevice(REMOTE, other, failure=error, reply=reply)
    steps = [*recipe.backup, Step("pull", source=other, target="other.json")]

    with pytest.raises(DeviceError, match="device file cleanup failed") as caught:
        run(fake, recipe, steps)

    assert REMOTE in str(caught.value)
    assert ("Permission denied" if rm_status else "still exists after rm") in str(caught.value)
    assert isinstance(caught.value.__cause__, StepError)
    assert "export UI failed after writing" in str(caught.value.__cause__)
    assert REMOTE in fake.sizes
    assert other not in fake.sizes


def test_run_reports_the_step_that_failed(recipe):
    fake = FakeDevice(xml_screen(xml_node(text="Home")))
    with pytest.raises(StepError, match=r"step 1 \(tap\): no matching node"):
        run(fake, recipe, [Step("tap", selector=Selector(desc="Missing"))])


def test_run_does_not_read_the_device_clock_without_a_newest_pull(recipe):
    fake = FakeDevice(xml_screen(xml_node(text="Home")))
    run(fake, recipe, [Step("key", code="KEYCODE_HOME")])
    assert fake.clock_reads == 0


def newest_backup(pattern: str = _NEWEST_PATTERN) -> list[Step]:
    return [
        Step("launch", component="com.example.demo/.MainActivity"),
        Step("pull", source=pattern, target="demo.json", newest=True),
    ]


def test_run_cleans_only_the_new_manual_export_before_publishing(recipe):
    old = _NEWEST_PREFIX + "2026-12-01T12-30-02.123.json"
    auto = _NEWEST_PREFIX + "2026-12-02T12-30-02.123-auto.json"

    class ManualExport(ExportingDevice):
        def launch(self, component, clear=False):
            super().launch(component, clear)
            self.remote_times[old] = self.clock + 1

    def reply(command):
        if command == ["rm", "-f", "--", _NEWEST_MANUAL]:
            assert not recipe.artifact_path().exists()

    fake = ManualExport(_NEWEST_MANUAL, reply=reply)
    fake.exports[auto] = 5
    fake.sizes[old] = 37
    fake.remote_times[old] = fake.clock - 5

    run(fake, recipe, newest_backup())

    assert fake.clock_reads == 1
    assert recipe.artifact_path().read_bytes() == b"{}"
    assert fake.sizes == {old: 37, auto: 5}
    assert [path for path, _ in fake.pulls] == [_NEWEST_MANUAL]


@pytest.mark.parametrize("fresh", [True, False], ids=["fresh", "stale"])
def test_run_cleans_newest_export_if_the_ui_fails_before_pull(recipe, fresh):
    fake = ExportingDevice(_NEWEST_MANUAL, failure=DeviceError("UI failed after writing"))
    fake.remote_times[_NEWEST_MANUAL] = fake.clock if fresh else fake.clock - 1
    with pytest.raises(StepError, match="UI failed after writing"):
        run(fake, recipe, newest_backup())

    assert (_NEWEST_MANUAL not in fake.sizes) == fresh
    assert fake.pulls == []


def test_run_cleans_claimed_newest_export_when_the_pull_is_interrupted(recipe):
    class Interrupted(ExportingDevice):
        def pull(self, remote, local):
            assert remote == _NEWEST_MANUAL
            raise KeyboardInterrupt

    fake = Interrupted(_NEWEST_MANUAL)
    with pytest.raises(KeyboardInterrupt):
        run(fake, recipe, newest_backup())

    assert _NEWEST_MANUAL not in fake.sizes
    assert not recipe.artifact_path().exists()


def test_run_does_not_publish_when_newest_cleanup_cannot_verify_absence(recipe):
    def reply(command):
        if command == ["rm", "-f", "--", _NEWEST_MANUAL]:
            return ShellResult(0, "")

    fake = ExportingDevice(_NEWEST_MANUAL, reply=reply)
    with pytest.raises(StepError, match="device file cleanup failed: still exists after rm"):
        run(fake, recipe, newest_backup())

    assert _NEWEST_MANUAL in fake.sizes
    assert not recipe.artifact_path().exists()


def test_run_does_not_pull_or_remove_a_newest_symlink(recipe):
    class SymlinkDevice(FakeDevice):
        def launch(self, component, clear=False):
            self.remote_modes[_NEWEST_MANUAL] = stat.S_IFLNK

    fake = SymlinkDevice(xml_screen())
    with pytest.raises(StepError, match="not a regular file"):
        run(fake, recipe, newest_backup())

    assert fake.remote_modes[_NEWEST_MANUAL] == stat.S_IFLNK
    assert fake.pulls == []
    assert_no_removals(fake)


@pytest.mark.parametrize("late", [False, True], ids=["before-pull", "during-pull"])
def test_run_refuses_ambiguous_newest_matches_without_removing_either(recipe, late):
    other = _NEWEST_PREFIX + "2026-12-02T12-30-03.123.json"

    class Ambiguous(ExportingDevice):
        def pull(self, remote, local):
            super().pull(remote, local)
            self.sizes[other] = 4

    fake = Ambiguous(_NEWEST_MANUAL)
    if not late:
        fake.exports[other] = 4
    with pytest.raises(StepError, match="multiple new files"):
        run(fake, recipe, newest_backup())

    assert fake.sizes == {_NEWEST_MANUAL: 2, other: 4}
    assert not recipe.artifact_path().exists()
    assert_no_removals(fake)


def test_run_does_not_try_to_attribute_newest_again_after_listing_fails(recipe):
    def reply(command):
        if command[0] == "find" and fake.launched:
            listing_count = sum(cmd[0] == "find" for cmd in fake.shells)
            if listing_count == 2:
                return ShellResult(1, "Permission denied")

    fake = ExportingDevice(_NEWEST_MANUAL, reply=reply)
    with pytest.raises(StepError, match="listing .*Permission denied"):
        run(fake, recipe, newest_backup())

    assert _NEWEST_MANUAL in fake.sizes
    assert fake.pulls == []
    assert_no_removals(fake)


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
def test_run_rejects_an_invalid_expanded_newest_glob_before_device_mutation(recipe, fake, pattern):
    with pytest.raises(DeviceError, match="needs a literal directory and safe basename"):
        run(fake, recipe.with_artifact("demo;bad-*.json"), newest_backup(pattern))

    assert fake.clock_reads == 0
    assert fake.stopped == fake.launched == fake.pulls == fake.shells == []


def test_export_paths_skips_a_newest_source(recipe):
    newest = Step("pull", source="/sdcard/Download/demo-*.json", target="demo.json", newest=True)
    assert export_paths([newest, PULL, PUSH], recipe) == [REMOTE, REMOTE]


def test_type_invalidates_the_screen_read(recipe):
    alpha = xml_screen(xml_node(text="Delete", clickable=True, bounds="[0,0,100,50]"))
    beta = xml_screen(xml_node(text="Other", clickable=True, bounds="[0,0,100,50]"))
    fake = FakeDevice([alpha, beta])
    worker = Runner(fake, recipe)
    delete = Selector(text="Delete")
    worker._wait(Step("wait", selector=delete, timeout=1))
    worker._type(Step("type", text="new"))
    with pytest.raises(Exception, match="no matching node"):
        worker._tap(Step("tap", selector=delete))

    assert fake.dumps == 2
    assert fake.taps == []


def test_failed_split_leaves_the_previous_artifact_untouched(tmp_path):
    old = artifacts.dumps(PUBLIC)
    (tmp_path / "demo.json").write_bytes(old)
    with pytest.raises(Exception, match="matches nothing"):
        pull_private(tmp_path, {"apps": [{"id": "renamed"}]})

    assert (tmp_path / "demo.json").read_bytes() == old
    assert not (tmp_path / "demo.private.json").exists()
    assert list((tmp_path / "run").iterdir())


def test_pull_warns_about_a_private_path_the_export_lacks(tmp_path, capsys):
    pull_private(tmp_path, {"keep": 1}, ["data.location.value"])
    assert "data.location.value matches nothing" in capsys.readouterr().err
    assert json.loads((tmp_path / "demo.json").read_bytes()) == {"keep": 1}


def test_pull_refuses_a_private_file_without_loaded_selectors(tmp_path):
    with pytest.raises(Exception, match="selectors were not loaded"):
        pull_private(tmp_path, {"token": "secret"}, "private.json")

    assert not (tmp_path / "demo.json").exists()
